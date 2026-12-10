# context-sync for Claude Code

Shared project context for a team's AI sessions. Your team's notes, decisions and handoffs live on the context-sync server ([ctx.nawapolt.com](https://ctx.nawapolt.com)), and this plugin brings them into Claude Code.

What the plugin adds:

- **MCP tools.** Claude can read and write the projects you belong to: search, get, keep a note, hand work to a teammate.
- **The project map at session start.** One short block that tells Claude what the project holds, so it looks there before guessing.
- **Quiet capture (optional).** In a folder bound to a project, when a conversation is compacted or ends, a small model notes what the team should know. It also notes the files you made or changed. **Nothing is sent until you approve it.** It is on by default; turn it off in `/plugin`.
- **Three commands.** `/context-sync:login`, `/context-sync:logout`, and `/context-sync:help` (or just ask "help" / "ช่วยด้วย"), which goes through the same guide as the website's first-run tour. The first login on a computer also shows its welcome once.

## Install

In Claude Code:

```
/plugin marketplace add Nawapolt/context-sync-plugin
/plugin install context-sync@context-sync
/reload-plugins
/context-sync:login
```

Installed it before from `Nawapolt/context-sync`? Run `/plugin marketplace remove context-sync` first.

`/context-sync:login` opens your browser once. Sign in, approve, then type `/mcp` and reconnect context-sync. You need an account on the server, and a project you belong to, or an invite to one.

Requirements: Claude Code, and `python3` (on a Mac without it, run `xcode-select --install`).

## Bind a folder (optional)

Put a `.ctxsync.yml` at the root of a work folder, so the map and quiet capture use that project:

```
project: <project slug>
folder_id: <folder id>
```

The web app writes this file for you: **Connect Claude > Bind a work folder**.

## What goes where

- **Your login.** On macOS it is kept in the Keychain (service `context-sync`). Elsewhere it goes in `~/.config/context-sync/credentials.json`, readable only by you. It never appears in a command line or a log. The access token refreshes by itself. Without use, the login lasts about 30 days.
- **What reaches the server.** Only what you or Claude send through the tools, and the capture items you approve.
- **Quiet capture.** It runs a small model through your own Claude Code (`claude -p`), on your plan.
- **Privacy policy.** [ctx.nawapolt.com/en/privacy/](https://ctx.nawapolt.com/en/privacy/)

## Sign out and uninstall

```
/context-sync:logout
/plugin uninstall context-sync@context-sync
```

To cut access from the web instead, go to **การเชื่อมต่อของฉัน (My connections)** and disconnect this computer.

## ภาษาไทย

ปลั๊กอินนี้ทำให้ Claude Code อ่านและเขียนความรู้ของโปรเจคที่ทีมใช้ร่วมกันได้ ติดตั้งด้วยบรรทัดข้างบน พิมพ์ทีละบรรทัด แล้วพิมพ์ `/context-sync:login` เบราว์เซอร์จะเปิดขึ้นครั้งเดียว ล็อกอินและกดอนุญาต จากนั้นพิมพ์ `/mcp` แล้ว reconnect context-sync ถ้าอยากรู้ว่าใช้ยังไง พิมพ์ "ช่วยด้วย" ได้ทุกเมื่อ ปลั๊กอินจะไม่ส่งอะไรออกไปจนกว่าคุณจะกดยืนยัน

## License

MIT. See [LICENSE](LICENSE).
