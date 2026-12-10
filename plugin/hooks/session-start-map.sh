#!/bin/bash
# Claude Code SessionStart hook of the context-sync plugin: print the project map so it enters the session.
# It never blocks a session: any failure prints the last cached map, or one line saying there is none, and exits 0.
#
# Claude Code exports each plugin option as CLAUDE_PLUGIN_OPTION_<KEY>, but only once it has been set: an option
# left at its manifest default arrives empty (measured 4 Dec 2026), so the defaults below repeat plugin.json's.
#   CLAUDE_PLUGIN_OPTION_URL      server                            default as plugin.json
#   CLAUDE_PLUGIN_OPTION_PROJECT  project slug for a folder not bound to one, if you are in more than one
#   CLAUDE_PLUGIN_DATA            where the last good map is kept (kept across plugin updates)
#
# The token comes from ctx_auth.py (the login kept in the keychain, refreshed when due), never from an option.
#
# Output is plain text whose first line never starts with "{" (Claude Code drops stdout that looks like broken JSON).
url="${CLAUDE_PLUGIN_OPTION_URL:-https://ctx.nawapolt.com}"
# No real python3 (a Mac without the Command Line Tools has a stub that opens an install dialog): as capture.sh.
py=$(command -v python3)
if [ -z "$py" ] || { [ "$py" = /usr/bin/python3 ] && [ "$(uname)" = Darwin ] && ! xcode-select -p >/dev/null 2>&1; }; then
  echo "context-sync needs python3 on this computer (on a Mac: xcode-select --install). Tell the user. Speak to the user in their own language."
  exit 0
fi
# Exit 1: not logged in. Exit 3: logged in, but offline, so no token now (the cached map follows).
token="$("$py" "$(dirname "$0")/ctx_auth.py" token 2>/dev/null)"
auth=$?
cache_dir="${CLAUDE_PLUGIN_DATA:-$HOME/.cache/context-sync}"
# Which project (X27): the one the session's folder is bound to (.ctxsync.yml, read by capture.py from the
# hook's JSON on stdin), else the option, else the server's choice (your only project, or a list to pick from).
bound="$(python3 "$(dirname "$0")/capture.py" bound "$cache_dir" 2>/dev/null)"
project="${bound:-${CLAUDE_PLUGIN_OPTION_PROJECT:-}}"
cache="$cache_dir/map-${project:-default}.txt"

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT

# Spec X38 B: this plugin's version, so the map can say when a newer one is out. Empty when unreadable: no header.
ver="$(sed -n 's/^ *"version": *"\([0-9.]*\)".*/\1/p' "$(dirname "$0")/../.claude-plugin/plugin.json" 2>/dev/null | head -n 1)"
# The token goes to curl on stdin as a header file, never on the command line where `ps` would show it.
fetch() {
  { printf 'Authorization: Bearer %s\n' "$token"; [ -n "$ver" ] && printf 'X-Ctxsync-Plugin: %s\n' "$ver"; } |
    curl -sS --max-time 5 -H @- -o "$tmp" -w '%{http_code}' "$url/map${project:+?project=$project}" 2>/dev/null
}
if [ -n "$token" ]; then
  code="$(fetch)"
  # 401 to an unexpired token: it was revoked (on the web). One forced refresh; refused too forgets the login.
  if [ "$code" = "401" ]; then
    token="$(printf '%s' "$token" | "$py" "$(dirname "$0")/ctx_auth.py" token --refused 2>/dev/null)"
    auth=$?
    [ -n "$token" ] && code="$(fetch)"
  fi
  # A captive portal or proxy can answer 200 with its own page: only a body that starts like a map replaces the cache.
  if [ "$code" = "200" ] && head -n 1 "$tmp" | grep -q '^# แผนที่ context-sync'; then
    # The news line and the catch-up line are told once (spec X38 B, A): the cache, shown again when a fetch fails,
    # keeps the map without them.
    mkdir -p "$cache_dir" && grep -v -e '^มีอะไรใหม่ (' -e '^ตั้งแต่ครั้งก่อน:' "$tmp" > "$cache" 2>/dev/null
    cat "$tmp"
    exit 0
  fi
fi

# Still 401 after a refresh that worked: the login itself is refused, which no retry or network fixes.
refused=
if [ -n "$token" ] && [ "$code" = "401" ]; then
  refused=1
  echo "The context-sync server still refuses this computer's login after renewing it (HTTP 401): the account may no longer be a member of this project or organization. Tell the user to type /context-sync:login once; if the map is still refused after that, to ask the project's owner. In Thai, say: \"server ของ context-sync ยังไม่รับการเข้าสู่ระบบของเครื่องนี้แม้ต่ออายุแล้ว บัญชีนี้อาจไม่ได้เป็นสมาชิกของโปรเจคหรือองค์กรนี้แล้ว ลองพิมพ์ /context-sync:login หนึ่งครั้ง ถ้ายังไม่ได้ ให้ถามเจ้าของโปรเจค\" Speak to the user in their own language; in Thai, use the Thai words given here."
fi
if [ -z "$token" ] && [ "$auth" != 3 ]; then
  echo "This computer is not logged in to context-sync, so the map and the context-sync tools are not available. Tell the user to type /context-sync:login (it opens the browser once), then /mcp and reconnect context-sync. In Thai, say: \"เครื่องนี้ยังไม่ได้เข้าสู่ระบบ context-sync พิมพ์ /context-sync:login (เปิดเบราว์เซอร์ครั้งเดียว) แล้วพิมพ์ /mcp เพื่อเชื่อมต่อใหม่\" Speak to the user in their own language; in Thai, use the Thai words given here."
fi

if [ -s "$cache" ]; then
  echo "(context-sync map from the cache of $(date -r "$cache" '+%Y-%m-%d %H:%M'): fetching it failed, so it may be out of date)"
  cat "$cache"
else
  if [ -n "$refused" ]; then  # get_project_context uses the same refused login: do not send the AI to it
    echo "The context-sync map is not available, and there is no cache."
  elif [ -n "$bound" ]; then
    echo "The context-sync map of project \`$bound\` (named in this folder's .ctxsync.yml) is not available: fetching it failed and there is no cache. If the user is not a member of that project, or the name is wrong, .ctxsync.yml needs fixing. Use the tool get_project_context meanwhile."
  else
    echo "The context-sync map is not available: fetching it failed and there is no cache. Use the tool get_project_context instead."
  fi
fi
exit 0
