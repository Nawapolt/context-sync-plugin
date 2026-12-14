#!/usr/bin/env python3
"""The plugin's login to the context-sync server (re-design PR 3a): OAuth once in the browser, then one token for
both MCP (`.mcp.json` headersHelper runs `header`) and the hooks (`token`, or access_token() when imported).

  login   register this machine as an OAuth client, open the consent page, keep the tokens
  header  print {"Authorization": "Bearer ..."} for Claude Code's headersHelper
  token   print the access token (hooks); nothing and exit 1 when not logged in, exit 3 when logged in but
          no token can be had now (offline)
          --refused: the token on stdin got a 401, refresh now (forgets the login if that is refused too)
  logout  revoke (best effort) and forget the tokens
  status  logged in or not, and until when; never the token
  guide   print the server's first-run guide (GET /guide, the web's own words): the plugin's help command
          (re-design PR 18). A login that works prints the guide's intro once, until the server's guide version rises.

Measured 8 Dec 2026 (CLI 2.1.339, prod), and what each fact decided here:
- A helper that prints no Authorization makes Claude Code offer its OWN OAuth, whose token the hooks never see.
  So when not logged in, `header` prints a placeholder Bearer: the server refuses it and nothing else logs in.
- Claude Code gives the helper about 10 s, then drops it. One refresh is one request with HTTP_SECONDS.
- Every refresh rotates the refresh token, and a second use of the old one makes the server delete the whole
  token family (user logged out). Hooks and MCP run at the same time, so read, refresh and write happen under one
  file lock, and the token is read again once the lock is held.
- The token must be issued for the server's MCP resource. It is read from the protected-resource metadata, not
  built from the URL: the server answers on more than one host, and a token for another host is refused.
- macOS keychain: `security -i` with the command on stdin keeps a long value whole and out of argv (`-w` on stdin
  cuts at 128 characters; `-w <value>` shows in `ps`). The value is hex, so it needs no quoting.

Python standard library only: the plugin has no install step.
"""
import base64
import contextlib
import hashlib
import http.server
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows (spec X40 E4)
    fcntl = None
    import msvcrt


def lock_file(f, wait=True):
    """An exclusive lock on an open file, held until it is closed. Spec X40 E4: flock on POSIX, msvcrt on Windows.
    With wait=False, False when someone else holds it."""
    if fcntl:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            return True
        except OSError:
            if wait:
                raise
            return False
    f.seek(0)
    while True:
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            if not wait:
                return False
            time.sleep(0.05)


def replace(src, dst):
    """os.replace, tried again for a second: on Windows it fails while another program has dst open (spec X40
    E5b), and a credentials save that fails after a refresh would lose the new refresh token."""
    for i in range(20):
        try:
            return os.replace(src, dst)
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.05)

SERVER = 'https://ctx.nawapolt.com'  # plugin.json's url default; an unset option arrives empty
USER_AGENT = 'context-sync-plugin'  # Cloudflare refuses Python's own (error 1010, measured 5 Dec 2026)
SCOPE = 'context:read context:write context:promote offline_access'
PLACEHOLDER = 'login-required'  # what `header` sends when there is no token: see the module docstring
HTTP_SECONDS = 4
REFRESH_BEFORE = 60  # refresh when the access token has less than this many seconds left
LOGIN_SECONDS = int(os.environ.get('CTXSYNC_LOGIN_SECONDS') or 300)  # how long login waits for the browser; tests shorten it
SERVICE = 'context-sync'  # keychain service name; the account is the server URL


def version():
    """This plugin's version, from its own manifest (spec X38 B: the server says when a newer one is out); '' if unreadable."""
    try:
        got = json.loads((Path(__file__).resolve().parent.parent / '.claude-plugin' / 'plugin.json').read_text()).get('version')
    except (OSError, ValueError, AttributeError):
        return ''
    return got if isinstance(got, str) else ''


class Dead(Exception):
    """The server refused the refresh token: it is used up or revoked, so logging in again is the only way."""


def server():
    return (os.environ.get('CLAUDE_PLUGIN_OPTION_URL') or SERVER).rstrip('/')


def device_file(data_dir):
    """Where this installation's id is kept (spec X40 D1, decided 12 Dec 2026): one per plugin data dir, so two Claude
    profiles on one computer are two holders of files; under the home folder, so clearing the data dir keeps it."""
    key = hashlib.sha256(str(Path(data_dir).resolve()).encode()).hexdigest()[:16]
    return Path.home() / '.config' / 'context-sync' / f'device-{key}'


def device_id(data_dir):
    """This installation's id for the server's queue: made once, kept through logout and forget, not a secret. It
    names which installation holds the files a person approved on the web."""
    f = device_file(data_dir)
    try:
        got = f.read_text(encoding='utf-8').strip()
        if re.fullmatch(r'[A-Za-z0-9_-]{8,64}', got):
            return got
    except OSError:
        pass
    f.parent.mkdir(parents=True, exist_ok=True)
    new = secrets.token_urlsafe(16)
    f.write_text(new, encoding='utf-8')
    return new


# --- storage: one JSON object per server URL

def _file():
    return Path(os.environ.get('CTXSYNC_CREDENTIALS_FILE') or Path.home() / '.config' / 'context-sync' / 'credentials.json')


def _clients_file():
    """This computer's registration per server URL (client ids are not secrets): kept through logout and a refused
    refresh, so logging in again is the same connection on the web, not one more (14 Dec 2026)."""
    f = _file()
    return f.with_name(f'{f.stem}.clients.json')


# What a registration asks for. A later plugin asking for more (a scope, a grant type) registers anew rather than
# reusing a client the server registered for less: that login adds one connection on the web, on purpose.
REGISTRATION = {'application_type': 'native', 'token_endpoint_auth_method': 'none',
                'grant_types': ['authorization_code', 'refresh_token'], 'response_types': ['code'], 'scope': SCOPE}
_FINGERPRINT = hashlib.sha256(json.dumps(REGISTRATION, sort_keys=True).encode()).hexdigest()[:16]


def _known_client(srv):
    try:
        got = json.loads(_clients_file().read_text(encoding='utf-8')).get(srv)
        ok = isinstance(got, dict) and got.get('fp') == _FINGERPRINT and isinstance(got.get('id'), str) and got['id']
        return got['id'] if ok else None
    except (OSError, ValueError, AttributeError):
        return None


def _remember_client(srv, cid):
    """Best effort, under the auth lock, written whole: a file that cannot be written costs only the reuse."""
    f = _clients_file()
    with contextlib.suppress(OSError), locked():
        try:
            allc = json.loads(f.read_text(encoding='utf-8'))
            allc = allc if isinstance(allc, dict) else {}
        except (OSError, ValueError):
            allc = {}
        allc[srv] = {'id': cid, 'fp': _FINGERPRINT}
        tmp = f.with_name(f.name + '.tmp')
        tmp.write_text(json.dumps(allc), encoding='utf-8')
        replace(tmp, f)


def _client_gone(md, cid, redirect, resource):
    """Whether the server no longer knows this registration. A token request with a made-up code is answered
    invalid_client for an unknown client and invalid_grant for a known one (measured, test/contract/oauth.ts).
    Anything else (offline, another answer) keeps the registration: the login then fails as it would have."""
    try:
        _request(md['token_endpoint'], form={
            'grant_type': 'authorization_code', 'code': 'probe', 'redirect_uri': redirect, 'client_id': cid,
            'code_verifier': 'x' * 43, 'resource': resource})
    except urllib.error.HTTPError as e:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            return json.loads(e.read().decode() or '{}').get('error') == 'invalid_client'
    except (OSError, ValueError):
        pass
    return False


def _keychain():
    return sys.platform == 'darwin' and not os.environ.get('CTXSYNC_CREDENTIALS_FILE')


def load(srv):
    if _keychain():
        try:  # a slow keychain, or an entry this script did not write, reads as no login
            r = subprocess.run(['security', 'find-generic-password', '-s', SERVICE, '-a', srv, '-w'],
                               capture_output=True, text=True, timeout=5)
            return json.loads(bytes.fromhex(r.stdout.strip()).decode()) if r.returncode == 0 else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
    try:
        return json.loads(_file().read_text(encoding='utf-8')).get(srv)
    except (OSError, ValueError):
        return None


def save(srv, cred):
    if _keychain():
        value = json.dumps(cred).encode().hex()
        subprocess.run(['security', '-i'], input=f'add-generic-password -U -s "{SERVICE}" -a "{srv}" -w {value}\n',
                       capture_output=True, text=True, timeout=5)
        if load(srv) != cred:  # `security -i` exits 0 whatever its commands did
            raise RuntimeError('could not write the keychain')
        return
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        allc = json.loads(f.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        allc = {}
    if cred is None:
        allc.pop(srv, None)
    else:
        allc[srv] = cred
    tmp = f.with_name(f.name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as out:
        json.dump(allc, out)
    replace(tmp, f)


def forget(srv):
    if _keychain():
        subprocess.run(['security', 'delete-generic-password', '-s', SERVICE, '-a', srv],
                       capture_output=True, timeout=5)
    else:
        save(srv, None)


@contextlib.contextmanager
def locked():
    d = _file().parent
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(d / 'auth.lock', 'a') as f:
        lock_file(f)
        yield  # closing the file releases the lock


# --- HTTP

def _request(url, form=None, body=None):
    headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
    data = None
    if form is not None:
        data, headers['Content-Type'] = urllib.parse.urlencode(form).encode(), 'application/x-www-form-urlencoded'
    elif body is not None:
        data, headers['Content-Type'] = json.dumps(body).encode(), 'application/json'
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=HTTP_SECONDS) as r:
        return json.loads(r.read().decode() or '{}')


def _tokens(cred, answer):
    """The stored credential after a token answer; the refresh token is kept when the answer has none."""
    return {**cred, 'access_token': answer['access_token'],
            'refresh_token': answer.get('refresh_token') or cred.get('refresh_token'),
            'expires_at': int(time.time()) + int(answer.get('expires_in', 3600))}


def refresh(cred):
    if not cred.get('refresh_token'):
        raise Dead('no refresh token')
    try:
        answer = _request(cred['token_endpoint'], form={
            'grant_type': 'refresh_token', 'refresh_token': cred['refresh_token'], 'client_id': cred['client_id']})
    except urllib.error.HTTPError as e:
        if e.code in (400, 401):  # invalid_grant / invalid_client: the token or the client is gone
            raise Dead(f'refresh refused ({e.code})') from e
        raise
    return _tokens(cred, answer)


def access_token(refused=None):
    """A usable access token, refreshed when it is about to expire; None when not logged in or it cannot be had.
    `refused`: a token the server just answered 401 to (revoked on the web while unexpired): refresh now, and a
    refresh the server also refuses forgets the login, so the next session asks to log in again."""
    srv = server()
    cred = load(srv)
    if not cred:
        return None
    fresh = lambda c: c['expires_at'] - time.time() > REFRESH_BEFORE and c['access_token'] != refused
    if fresh(cred):
        return cred['access_token']
    with locked():
        cred = load(srv)  # another process may have refreshed while this one waited
        if not cred:
            return None
        if fresh(cred):
            return cred['access_token']
        try:
            new = refresh(cred)
        except Dead:
            forget(srv)
            return None
        except (OSError, ValueError):  # offline or a bad answer: keep the tokens, use the access token while it lasts
            return cred['access_token'] if cred['expires_at'] > time.time() and cred['access_token'] != refused else None
        save(srv, new)
        return new['access_token']


# --- login

def _metadata(srv):
    pr = _request(f'{srv}/.well-known/oauth-protected-resource/mcp')
    issuer = urllib.parse.urlsplit(pr['authorization_servers'][0])
    md = _request(f'{issuer.scheme}://{issuer.netloc}/.well-known/oauth-authorization-server{issuer.path}')
    return pr['resource'], md


class _Callback(http.server.BaseHTTPRequestHandler):
    got = None
    state = None  # this login's state: only its own answer with a code is shown as approved
    done = None  # the web's page for the browser, on the consent page's host (it shares the theme chosen there)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path != '/callback':
            self.send_response(404)
            self.end_headers()
            return
        got = dict(urllib.parse.parse_qsl(url.query))
        type(self).got = got
        ok = 'code' in got and got.get('state') == type(self).state
        self.send_response(302)
        self.send_header('Location', f'{type(self).done}?ok={1 if ok else 0}')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()

    def log_message(self, *args):
        pass


def login():
    srv = server()
    resource, md = _metadata(srv)
    httpd = http.server.HTTPServer(('127.0.0.1', 0), _Callback)
    redirect = f'http://127.0.0.1:{httpd.server_address[1]}/callback'
    # One registration per computer and server: a native client may come back on any loopback port (RFC 8252), so
    # the next login reuses it. Registered again only when the server no longer knows it.
    cid = _known_client(srv)
    if cid and _client_gone(md, cid, redirect, resource):
        cid = None
    if not cid:
        cid = _request(md['registration_endpoint'], body={
            'client_name': f'Claude Code ({socket.gethostname().split(".")[0]})', 'redirect_uris': [redirect],
            **REGISTRATION})['client_id']
        _remember_client(srv, cid)
    client = {'client_id': cid}
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    state = secrets.token_urlsafe(24)
    url = md['authorization_endpoint'] + '?' + urllib.parse.urlencode({
        'response_type': 'code', 'client_id': client['client_id'], 'redirect_uri': redirect, 'scope': SCOPE,
        'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256', 'resource': resource})
    print(f'กำลังเปิดเบราว์เซอร์ให้อนุมัติเครื่องนี้ ถ้าไม่เปิดเอง ให้เปิดที่อยู่นี้:\n{url}', flush=True)
    authz = urllib.parse.urlsplit(md['authorization_endpoint'])
    _Callback.got, _Callback.state = None, state
    _Callback.done = f'{authz.scheme}://{authz.netloc}/app/connect/done'
    deadline = time.time() + LOGIN_SECONDS

    def serve():
        while _Callback.got is None and time.time() < deadline:
            httpd.timeout = min(1, max(0.1, deadline - time.time()))
            httpd.handle_request()
    # Listening before the browser opens, on its own thread: a BROWSER command that blocks until its page loads
    # (webbrowser waits for one) would otherwise wait on a callback nobody serves.
    listener = threading.Thread(target=serve, daemon=True)
    listener.start()

    def open_browser():
        with contextlib.suppress(Exception):  # no browser here: the printed address is the way
            webbrowser.open(url)
    # webbrowser waits for a BROWSER command to exit, and one that never does would hold the login past the deadline.
    threading.Thread(target=open_browser, daemon=True).start()
    listener.join(max(0, deadline - time.time()))
    httpd.server_close()
    got = _Callback.got
    if got is None:
        raise SystemExit('No answer from the browser within 5 minutes. Run the login again.')
    if got.get('state') != state:
        raise SystemExit('The answer from the browser did not match this login. Run the login again.')
    if 'code' not in got:
        raise SystemExit(f'The server did not approve the login ({got.get("error", "no code")}).')
    answer = _request(md['token_endpoint'], form={
        'grant_type': 'authorization_code', 'code': got['code'], 'redirect_uri': redirect,
        'client_id': client['client_id'], 'code_verifier': verifier, 'resource': resource})
    cred = _tokens({'client_id': client['client_id'], 'token_endpoint': md['token_endpoint'],
                    'revocation_endpoint': md.get('revocation_endpoint')}, answer)
    with locked():
        save(srv, cred)
    print('เข้าสู่ระบบ context-sync แล้ว session ใหม่ใช้ได้เลย ใน session นี้ให้พิมพ์ /mcp แล้วเชื่อมต่อ context-sync ใหม่')


def _guide(part=None, refresh=True):
    """(text, version) of the server's guide; None when not logged in or no token can be had now.
    A 401 (the login revoked on the web while the token is unexpired) refreshes once, as `token --refused` does;
    not with refresh=False (right after a login, where a refused refresh would forget the login just made)."""
    url = server() + '/guide' + (f'?part={part}' if part else '')
    tok = access_token()
    for retry in (refresh, False):
        if not tok:
            return None
        req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Authorization': f'Bearer {tok}'})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_SECONDS) as r:
                return r.read().decode(), r.headers.get('X-Guide-Version') or '1'
        except urllib.error.HTTPError as e:
            if e.code != 401 or not retry:
                raise
            tok = access_token(refused=tok)


def _seen():
    """{server URL: guide version seen}. Anything else, 0.15.0's bare number among it (it named no server), is not seen."""
    try:
        raw = (_file().parent / 'intro-seen').read_text().strip()
    except (OSError, ValueError):  # missing, or not text: not seen
        return {}
    try:
        got = json.loads(raw)
    except ValueError:
        return {}
    return {k: v for k, v in got.items() if isinstance(v, int)} if isinstance(got, dict) else {}


def intro():
    """After a login: the intro, unless this computer has seen this version of it from this server. Never fails
    the login: anything that goes wrong here (offline, a damaged intro-seen) only means no welcome."""
    with contextlib.suppress(Exception):
        _intro()


def _intro():
    got = _guide('intro', refresh=False)
    if not got:
        return
    text, version = got
    srv, seen = server(), _seen()
    # A version that is not a whole number cannot be compared or kept: show the welcome rather than none at all.
    version = int(version) if version.isdecimal() else None
    if version is not None and seen.get(srv, 0) >= version:
        return
    print('\n' + text)
    if version is not None:
        with contextlib.suppress(OSError):
            (_file().parent / 'intro-seen').write_text(json.dumps({**seen, srv: version}))


def guide():
    try:
        got = _guide()
    except urllib.error.HTTPError as e:
        # Retrying will not help either: this login may not read it (403), or the server has no guide (404: older
        # than /guide, or the plugin's server address points somewhere else).
        if e.code == 403:
            print('Tell the user the context-sync server does not give this guide to this login (HTTP 403); trying '
                  'again will not help. In Thai, say: "server ของ context-sync ไม่ให้คำแนะนำนี้กับบัญชีนี้ ลองใหม่ก็ไม่ช่วย"')
            return
        if e.code == 401:  # still refused after a refresh that worked: the login itself is no good, not the network
            print('Tell the user the context-sync server still refuses this computer\'s login after renewing it '
                  '(HTTP 401): the account may no longer be a member of this organization. Tell them to type '
                  '/context-sync:login once; if it is still refused, to ask the project\'s owner. In Thai, say: '
                  '"server ของ context-sync ยังไม่รับการเข้าสู่ระบบของเครื่องนี้แม้ต่ออายุแล้ว บัญชีนี้อาจไม่ได้เป็นสมาชิกขององค์กรนี้แล้ว '
                  'ลองพิมพ์ /context-sync:login หนึ่งครั้ง ถ้ายังไม่ได้ ให้ถามเจ้าของโปรเจค"')
            return
        if e.code == 404:
            print('Tell the user this context-sync server has no guide (HTTP 404): it is older than the guide, or the '
                  'plugin points at another address; trying again will not help. In Thai, say: '
                  '"server ของ context-sync ที่ต่ออยู่ยังไม่มีคำแนะนำนี้ หรือที่อยู่ server ในปลั๊กอินไม่ถูก ลองใหม่ก็ไม่ช่วย"')
            return
        got = False
    except Exception:
        got = False
    if got:
        print(got[0])
    elif got is None and not load(server()):
        print('Tell the user they are not logged in to context-sync. In Thai, say: '
              '"ยังไม่ได้เข้าสู่ระบบ context-sync พิมพ์ /context-sync:login ก่อน แล้วขอความช่วยเหลืออีกครั้ง"')
    else:
        print('Tell the user the context-sync server cannot be reached now. In Thai, say: '
              '"ตอนนี้ต่อ server ของ context-sync ไม่ได้ ลองใหม่อีกครั้งภายหลัง"')


def logout():
    srv = server()
    with locked():
        cred = load(srv)
        if cred and cred.get('revocation_endpoint') and cred.get('refresh_token'):
            # Best effort: the server's metadata does not list public clients for revocation.
            with contextlib.suppress(OSError, ValueError):
                _request(cred['revocation_endpoint'], form={
                    'token': cred['refresh_token'], 'token_type_hint': 'refresh_token', 'client_id': cred['client_id']})
        forget(srv)
    print(f'ออกจากระบบ {srv} บนเครื่องนี้แล้ว')


def status():
    srv = server()
    cred = load(srv)
    if not cred:
        print(f'ยังไม่ได้เข้าสู่ระบบ {srv} พิมพ์ /context-sync:login')
    else:
        print(f'เข้าสู่ระบบ {srv} อยู่ รหัสเข้าใช้ต่ออายุเอง ถ้าไม่ได้ใช้เลย จะอยู่ได้ราว 30 วัน')


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ''
    if cmd == 'header':
        try:
            tok = access_token()
        except Exception:  # the helper must always answer: a crash here reads as "no header" to Claude Code
            tok = None
        ver = version()
        print(json.dumps({'Authorization': f'Bearer {tok or PLACEHOLDER}', **({'X-Ctxsync-Plugin': ver} if ver else {})}))
    elif cmd == 'token':
        # `token --refused`: the token the server just answered 401 to comes on stdin, never in argv.
        try:
            tok = access_token(refused=sys.stdin.read().strip() or None if '--refused' in argv else None)
        except Exception:  # a lock or keychain that fails is not a lost login
            tok = None
        if not tok:
            # 3: logged in, but no token can be had now (offline); 1: not logged in
            return 3 if load(server()) else 1
        print(tok)
    elif cmd == 'login':
        try:
            login()
        except Exception as e:  # network, server answers, keychain: one line for the slash command to relay
            raise SystemExit(f'The login did not finish ({e}). Run /context-sync:login again.') from None
        intro()
    elif cmd == 'guide':
        guide()
    elif cmd == 'logout':
        logout()
    elif cmd == 'status':
        status()
    else:
        print(__doc__.split('\n\n')[1], file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
