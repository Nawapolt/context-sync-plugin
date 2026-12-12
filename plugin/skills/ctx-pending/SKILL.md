---
name: ctx-pending
description: Review the context-sync capture queue (items noted when a conversation was compacted or ended, and files made or changed in the bound folder) and send the ones the user approves to the team. Use when the session start said items are waiting ("ค้างจาก session ก่อน"), or the user asks what is waiting to be shared ("มีอะไรค้างส่งบ้าง", "ctx pending").
allowed-tools: Bash(sh "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" capture list *)
---

# The capture queue

!`sh "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" capture list "${CLAUDE_PLUGIN_DATA}" "${CLAUDE_SESSION_ID}"`

The numbered items above, if any, have not left this machine. They go to the team only when the user says so.

## The team queue on the server

If a line above says this folder sends what is noted to the team queue on the server, that queue is where most items wait: call `review_queue` with `action: list` and the project it names, show the list in the user's language (these are on the server already, seen only by the user until they choose), and ask once which to keep for the team. Send the ones they choose with `review_queue` `action: send` and their ids, drop the ones they decline with `action: reject`. Never send on your own reading. A file sent this way is uploaded by this computer in the background; its result comes at the next session start. Items numbered in the list above, if any, are older ones kept on this computer: handle them as below.

## What to do with the list above

1. If a line says conversations were left out by the session gate, tell the user in one line, with the reason given: nothing from them was queued.
2. If the folder is not bound or the queue is empty, say so in one line and stop. In a hub folder the list is grouped by project (`-> <project>`): show it grouped, with its numbers; each item goes to its own project.
3. Show the numbered list above to the user, in their language, and ask once which to send. The list's own lines are already in the words to use with a Thai speaker. They answer in Thai or English, in numbers or plain words:
   - `ส่งหมด`, `ส่งทั้งหมด` / `send all`: send all.
   - `ส่ง 1,3`, `ส่งอันแรกกับอันที่สาม`, `ส่งข้อ 1 และ 3` / `send 1,3`, `send the first and third`: send those. The rest are dropped.
   - `ส่งหมด ยกเว้น 2`, `ส่งทั้งหมดยกเว้นอันที่สอง` / `send all but 2`: send all but those. Those are dropped.
   - `ส่ง 2 ไป <project>` / `send 2 to <project>`: send those to another of the user's projects. The rest stay in the queue.
   - `ไม่ต้อง` / "none": send nothing and drop them all.
4. A hook reads the answer, not you. It drops what was not chosen and adds a line `The user answered the context-sync queue` with a `SEND_JSON` list. Send exactly those items with `submit_batch`: one call per `session_id` and `source` (use each item's own `source`), at most 20 items a call, each item `{folder_id, frontmatter: {type, title}, body}`. An item with a project field goes to that project: take the root folder from `get_project_context(project)`; if the server refuses, say so. Another hook removes them from the queue after the call. Never edit the queue yourself.
5. If the answer was in other words, a line says the hook could not read it: tell the user the words to type for what they meant (for example "พิมพ์ `ส่งอันแรกกับอันที่สาม`"). The list stands for their next message only. Never send on your own reading.
6. An item ending `(อาจไม่ใช่งานของโปรเจค …)` was noted from a conversation that did not say whose it is. Point it out when you show the list: everyone in the project will see it if sent.
7. Items marked `[file]` are files: in the bound folder, or in a hub a file the session made in a folder named after its project. When chosen, a hook converts and uploads them itself in the background and says so in a line `The user chose … files to send`: never upload them yourself. Their result comes at the next session start. A file goes only to the project it is listed under: `ส่ง N ไป X` does not move it.
8. Report in one or two lines: how many were sent, which already existed, and for a `secret` refusal which item it was and the kind, never the value.
