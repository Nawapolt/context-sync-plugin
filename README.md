# context-sync for Claude Code

Shared project context for a team's AI sessions. Your team's notes, decisions and handoffs live on the context-sync server ([ctx.nawapolt.com](https://ctx.nawapolt.com)), and this plugin brings them into Claude Code.

What the plugin adds:

- **MCP tools.** Claude can read and write the projects you belong to: search, get, keep a note, hand work to a teammate.
- **The project map at session start.** One short block that tells Claude what the project holds, so it looks there before guessing.
- **Quiet capture (optional).** In a folder bound to a project, when a conversation is compacted or ends, a small model notes what the team should know. It also notes the files you made or changed. What is noted, and each file's name, size, path (starting with the folder's own name) and fingerprint (a hash), wait in **your own queue on the server, seen only by you** until you approve them, on the web or in a chat; a file's content stays on this computer until then. Put `queue: local` in a folder's `.ctxsync.yml` to keep it all on this computer. It is on by default; turn it off in `/plugin`.
- **Three commands.** `/context-sync:login`, `/context-sync:logout`, and `/context-sync:help` (or just ask "help" / "ช่วยด้วย"). The first login on a computer also shows its welcome once.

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

Requirements: Claude Code, and Python 3.9 or later (on a Mac without it, run `xcode-select --install`). On Windows (beta) also Git for Windows, whose bash runs the hooks: `winget install Git.Git Python.Python.3.13`, then open a new window. The login is kept in `%USERPROFILE%\.config\context-sync\credentials.json`; only your Windows user folder's permissions keep others from reading it.

## Bind a folder (optional)

The first time you write in a work folder, Claude asks how the folder is used: for one project, for several (a hub), or neither. It then writes a `.ctxsync.yml` at the folder's root for you, so the map and quiet capture use that project, and offers to add the files already there. You can also ask "ผูกโฟลเดอร์นี้กับโปรเจค X" ("bind this folder to project X") at any time.

```
project: <project slug>
folder_id: <folder id>
queue: local        # optional: keep what is noted here on this computer
```

## What goes where

- **Your login.** On macOS it is kept in the Keychain (service `context-sync`). Elsewhere it goes in `~/.config/context-sync/credentials.json`, readable only by you. It never appears in a command line or a log. The access token refreshes by itself. Without use, the login lasts about 30 days.
- **What reaches the server.** What you or Claude send through the tools; in a bound folder, what quiet capture notes and the name, size, path (starting with the folder's own name) and fingerprint (a hash) of each new or changed file, into your own queue (seen only by you; it can be approved for 14 days, and every row is deleted after 30); and a file's content once you approve it. A folder with `queue: local` sends nothing until you approve it.
- **Quiet capture.** It runs a small model through your own Claude Code (`claude -p`), on your plan.
- **Privacy policy.** [ctx.nawapolt.com/en/privacy/](https://ctx.nawapolt.com/en/privacy/)

## Sign out and uninstall

```
/context-sync:logout
/plugin uninstall context-sync@context-sync
```

To cut access from the web instead, go to **การเชื่อมต่อของฉัน (My connections)** and disconnect this computer.

## ภาษาไทย

ปลั๊กอินนี้ทำให้ Claude Code อ่านและเขียนความรู้ของโปรเจคที่ทีมใช้ร่วมกันได้ ติดตั้งด้วยบรรทัดข้างบน พิมพ์ทีละบรรทัด แล้วพิมพ์ `/context-sync:login` เบราว์เซอร์จะเปิดขึ้นครั้งเดียว ล็อกอินและกดอนุญาต จากนั้นพิมพ์ `/mcp` แล้ว reconnect context-sync ถ้าอยากรู้ว่าใช้ยังไง พิมพ์ "ช่วยด้วย" ได้ทุกเมื่อ ในโฟลเดอร์ที่ผูกกับโปรเจค เรื่องที่จดจากบทสนทนา และชื่อ ขนาด path (ขึ้นต้นด้วยชื่อโฟลเดอร์) และลายนิ้วมือ (hash) ของไฟล์ที่สร้างหรือแก้ จะรอในคิวส่วนตัวของคุณบน server เห็นเฉพาะคุณ เนื้อไฟล์อยู่ในเครื่องจนกว่าคุณจะอนุมัติ ถ้าอยากเก็บทุกอย่างไว้ในเครื่อง ใส่ `queue: local` ใน `.ctxsync.yml` ของโฟลเดอร์นั้น

## License

MIT. See [LICENSE](LICENSE).
