#!/usr/bin/env python3
"""The local capture queue (spec X22) and the extractor that fills it when a session ends (X23).

Run as `capture.py <command> <data dir> [session id]` (the session id only for `list`). The data dir is always an argument: hooks get
CLAUDE_PLUGIN_DATA in their environment, but a skill's shell command does not, so the skill passes the
text Claude Code substitutes for ${CLAUDE_PLUGIN_DATA} (measured 5 Dec 2026, CLI 2.1.336).

Nothing is captured outside a folder bound to a project by a `.ctxsync.yml` (project + folder_id)
in it or above it, or a hub folder (`hub: true`, spec X34): one folder used for the work of several projects,
where each conversation is gated and read once per project the user chose, with the prompts measured for
one project, word for word. Nothing leaves the machine here: items wait in <data dir>/pending.jsonl until the
user approves them with /context-sync:ctx-pending, which sends them with submit_batch.

The queue is kept by hooks, never by the AI running a command: a skill's allowed-tools only last
the turn it was invoked in, and the user answers in the next one (measured), so a command run then
would ask for permission every time.

  precompact    (PreCompact) print instructions that make the summary end with a shareable section
  postcompact   (PostCompact) read that section from compact_summary and add its lines to the queue
  sessionstart  (SessionStart) say the folder is bound, and how many items other sessions left
  list          (the skill) the queue, numbered; remembers what it showed to this session, so the
                session's next prompt can be read against it
  prompt        (UserPromptSubmit) the first prompt after a list, read once: if it answers the list,
                drop what was not chosen and tell the AI which items to send
  posttool      (PostToolUse on submit_batch) drop the items the server took, already had, or refused
  sessionend    (SessionEnd, also on /clear) note the transcript as a job and start the extractor
  extract       (the extractor, detached) for each job, send the part of the transcript not read yet
                to a small model with `claude -p` and queue what it lists
  scan          (detached at session end; inline at session start) queue the files in the bound folder
                made or changed since the folder was last scanned (X24)
  upload        (detached, after the user chose files) convert each file and attach it on the server

Files: the folder is scanned rather than watched through PostToolUse, which sees only files the AI
writes with Write or Edit, not a .docx a script made or one the user saved from Word. Each folder
keeps the time it was last scanned, so a session that never ended (a machine that died) loses
nothing: the next session start in that folder scans it. Uploads are done here, not by the AI: the
token is reached by the hooks (ctx_auth) and not by a skill's shell, and converted text up to 500KB would
otherwise pass through the AI's context.

The extractor runs with `--setting-sources ""`: it then loads no user plugin or hook, so it cannot
start itself again (measured). A plugin's SessionEnd hook gets 1.5 seconds, so the work is detached;
a detached worker outlives the session (measured). A job that fails stays and is retried by the next
session start, at most MAX_ATTEMPTS times.
"""
import convert
import ctx_auth
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Everything a non-developer may want to change is here.
BIND_FILE = '.ctxsync.yml'
HEADING = '## ctx-sync: แชร์ได้'
TYPES = ('decision', 'action_item', 'fact', 'open_question', 'status_change')
MAX_ITEMS = 10
KEEP_DAYS = 7
ANSWER_MINUTES = 30  # an answer typed later than this after the list is not read
# The answers to the list, as the user types them, in Thai or English, any case. Numbers may be separated
# by commas or spaces, and a polite ending or punctuation may follow (`ส่งหมดครับ`, `send all, thanks`).
# Read by a hook, not the AI: only what the user typed can choose what leaves the machine (X22).
POLITE = r'(?:\s|[.!,]|ครับ|ค่ะ|คะ|ค่า|นะ|จ้า|จ้ะ|(?<![a-z0-9_-])(?:please|thanks|thank you))*'  # not the end of a slug
ALL = r'(?:ส่งหมด|send all)'
ALL_BUT = r'(?:ส่งหมด\s*ยกเว้น|send all (?:but|except))\s*([\d,\s]+)'
# `ส่ง 2 ไป acme` / `send 2 to acme`: those items go to another project of the user's; the rest stay queued.
SOME = r'(?:ส่ง|send)\s*([\d,\s]+?)(?:\s*(?:ไป(?:ที่)?\s*|(?<![a-z])to\s+)([a-z][a-z0-9_-]*))?'  # `to` a word: not `tomorrow`
NONE = r'(?:ไม่ต้อง(?:ส่ง)?|none|nothing|send none|don\'t send)'  # not a bare "no": too often the answer to something else
# Plain words for the same answers (re-design PR 17, F-26): `ส่งอันแรกกับอันที่สาม`, `ส่งทั้งหมดยกเว้นข้อสอง`,
# `send the first and last`. They are turned into the forms above, which still must match the whole message.
# A number word counts only after อัน/ข้อ/ชิ้น/รายการ, so `ส่งสามชิ้นพรุ่งนี้` stays a sentence about something else; an
# English one only after `the` (`send first` may answer something else); `พอ`/`แค่นั้น` only right after a number
# (`ไม่ต้องส่งแค่นั้น` is not `ไม่ต้องส่ง`). No `หนึ่ง`: `อันหนึ่ง` is "one of them", not the first.
PICK = r'(?:อัน|ข้อ|ชิ้น|รายการ)\s*(?:ที่)?\s*'
NUMBER_WORDS = {'แรก': 1, 'สอง': 2, 'สาม': 3, 'สี่': 4, 'ห้า': 5, 'หก': 6, 'เจ็ด': 7, 'แปด': 8, 'เก้า': 9, 'สิบ': 10,
                'first': 1, 'second': 2, 'third': 3, 'fourth': 4, 'fifth': 5, 'sixth': 6, 'seventh': 7, 'eighth': 8,
                'ninth': 9, 'tenth': 10}
LAST_WORDS = ('สุดท้าย', 'last')
EVERY = r'(?:ทั้งหมด|ทุก(?:อัน|ข้อ|ชิ้น|รายการ))'  # `ส่งทั้งหมด` is `ส่งหมด`
AND = r'(?:กับ|และ|แล้วก็|and)'  # read only between two numbers
# A send result that ends the item's wait: taken, already on the server, or refused for its content.
DONE_RESULTS = ('exists', 'secret', 'invalid')
# The extractor (X23). Sessions shorter than MIN_CHARS of conversation text are not sent at all.
EXTRACT_MODEL = 'haiku'
MIN_CHARS = 1000
MAX_CHARS = 120_000  # only the end of a longer conversation is read (about 45k tokens of Thai)
EXTRACT_SECONDS = 180
SETTLE_SECONDS = 3  # the transcript is written after the hook fires; wait until it stops growing
MAX_ATTEMPTS = 3
# The session gate (spec X30): one short call reads only the user's messages and says whether the
# session is the bound project's work. Measured on 100 real sessions x 4 runs and 150 made-up ones x 3
# (5 Dec 2026): personal items 7 -> 0 and 21 -> 1-2, good items lost 2.2-3.6% (see CLAUDE.md). Longer user text is cut
# to its first and last GATE_CHARS / 2, as measured.
GATE_CHARS = 40_000
SKIPPED_KEEP = 200  # lines kept in skipped.jsonl
SKIPPED_SHOW_DAYS = 7  # the queue list names sessions the gate skipped this recently
# Files in a bound folder (X24).
FILE_TYPES = ('.docx', '.pptx', '.xlsx', '.pdf', '.md', '.csv', '.txt')
MAX_FILE_BYTES = 25 * 1024 * 1024  # the server's limit
MAX_FILES_PER_SCAN = 20
MAX_WALK = 20_000  # entries looked at in one scan; a folder bigger than this is not a project folder
SKIP_DIRS = ('node_modules', '__pycache__')  # and every folder whose name starts with a dot
# Sessions that ended without SessionEnd (a machine that died): their transcripts, unread past their
# offset, are handed to the extractor by the next session start in the same folder.
SWEEP_HOURS = 48
IDLE_MINUTES = 30  # a transcript written to more recently than this may be a session still open
MAX_SWEEP = 3
SERVER = ctx_auth.SERVER
USER_AGENT = 'context-sync-plugin'  # Cloudflare refuses Python's own (error 1010, measured 5 Dec 2026)
CALL_SECONDS = 60
NEVER = -1  # the offset of a session held with capture off
# Hub folders (X34): one folder, the user's projects. Measured 6 Dec 2026 on 100 real sessions read for two
# projects each: the gate cannot tell two projects run by the same people apart, and the same facts were queued
# for both; keeping only the project with the most lines from a session took the wrong ones from 10.1% to 6.5%.
HUB_MAX_PROJECTS = 10  # projects read per conversation; each costs one gate call and maybe one extractor call
MAP_FRESH_HOURS = 24  # a project's map (its `about:` line, for the gate) older than this is fetched again
HUB_KEEP = r'(?:(ไม่|don\'t |do not )?(?:เก็บ|capture)\s*(ทั้งหมด|all|[a-z][a-z0-9_-]*))'  # เก็บ acme / ไม่เก็บ docs
OFFSET_KEEP_DAYS = 30  # how long a session's read offset is kept, for a session resumed much later
# Each line names whose it is, and the code drops what belongs elsewhere (X28): asked to leave another
# project's matters out, Haiku listed them anyway in 5 runs of 6, marked unsure; asked to name the
# project, it named it right in 8 of 8 (measured 5 Dec 2026).
UNKNOWN = {'', 'unknown', 'none', 'n a', 'na', 'unsure', 'not stated', 'ไม่ระบุ', 'ไม่ทราบ', 'ไม่รู้', 'ไม่ชัด', 'ไม่แน่ใจ'}
WHOSE = ("<whose> is the project or client the line is about: exactly '{project}' when it is that project's "
         "work, the name the conversation uses when it is another project or client, or '?' when the "
         "conversation does not say.")
# What is not the team's (X28, PR #31): one folder holds many kinds of conversation, and a prompt that opened with
# "the folder belongs to X" got X written on 76% of the wrong lines (100 real sessions, 5 Dec 2026).
SCOPE = (
    " The folder is bound to '{project}', but people use one folder for many things: most of what is said in "
    "it is not '{project}' work. A line is '{project}' only when it is about that project's own work (its "
    "deliverables, its people, its decisions, its dates). Any other client, organisation or project the "
    "conversation names is another project: write its name as <whose>. The work decides whose it is, not "
    "the people: work for another client by the same people, or a document of another project that "
    "mentions '{project}', is that other project's. If the conversation is mainly about something else, list nothing unless '{project}' work was "
    "itself done or decided in it; a passing mention or a reminder is not. Never list: the user's personal "
    "life (money, personal finances, investments, purchases, what the user pays for tools or services: "
    "subscriptions, plans, fees, refunds, even for '{project}' work; health, legal cases, accidents, family, "
    "feelings); the working process of the user and the AI (the AI itself, its notes, memory, knowledge "
    "base, task lists and reminders about them, files and folders, artifacts, other AI sessions, the steps "
    "of writing, running, fixing or checking code and scripts, triggers, git, branches, pull requests, commits, previews, merges, tests, code review, servers, "
    "ports, hosting, deploys, plans and accounts of tools, hooks, prompts, transcripts, context-sync and "
    "its queue), unless building that tool is '{project}' work; secrets (passwords, keys, tokens, card, "
    "bank or ID numbers); anything the user called private. "
    f"Nothing is a normal answer, and most conversations have nothing or a few lines: never add lines to "
    f"reach {MAX_ITEMS}, and never write a line to say there is nothing."
)
EXTRACT_PROMPT = (
    "You read a conversation between a user and an AI assistant. List only what the team of the project "
    "'{project}' should know from it. Output only lines of the form "
    f"'- <type> | <title> | <one line> | <whose>'. <type> is one of {', '.join(TYPES)}. " + WHOSE +
    f" At most {MAX_ITEMS} lines about '{{project}}' or '?'; lines about others do not count. "
    "If there is nothing, output nothing." + SCOPE + " Write in the conversation's language."
)
ALREADY_NOTED = ' Already noted from this conversation, do not list again: {titles}.'
# Word for word as measured (spec X30): changing it a little changed the results of a whole run.
GATE_PROMPT = (
    "You decide whether a conversation between a user and an AI assistant should be mined for notes for the team "
    "of the project '{p}'. The project: {profile}. You see only the user's messages. Answer on the first line with one word: "
    "ON if the conversation is mainly '{p}' work; MIXED if real '{p}' work is done or decided in it and it also covers other things; "
    "OFF if no '{p}' work is done or decided in it, for example it is about the user's private life (money, investing, trading, "
    "health, legal matters, family, feelings), about another project or client, or about the AI's own tools and setup. "
    "A passing mention of '{p}' is not work. Then one short line with the reason.")
INSTRUCTION = (
    f"At the very end of the summary, add a section headed exactly '{HEADING}'. Under it, one line per "
    "thing a project team should know from this conversation: '- <type> | <title> | <one line> | <whose>'. "
    f"<type> is one of {', '.join(TYPES)}. " + WHOSE +
    f" At most {MAX_ITEMS} lines about '{{project}}' or '?'; lines about others do not count. If there is nothing, write the "
    "heading with no lines." + SCOPE
)
# What the hooks tell the AI is in English, for whatever language the team speaks; the AI answers the user
# in theirs (X27). What it should say to a Thai speaker comes with it in fixed Thai words, the web's, so it is
# not translated afresh each time (re-design PR 17, F-25).
REPLY = ' Speak to the user in their own language; in Thai, use the Thai words given here.'
SAY = ' In Thai, say: "{}"'
# What `list` prints (the queue the skill ctx-pending shows) and the upload results, word for word.
LIST_EMPTY = 'คิวของโปรเจค {project} ว่าง'
LIST_HEAD = 'คิวของโปรเจค {project}: {n} ชิ้น'
LIST_UNSURE = ' (อาจไม่ใช่งานของโปรเจค {project})'
LIST_UNBOUND = 'โฟลเดอร์นี้ยังไม่ผูกกับโปรเจค (ไม่มี {bind} ที่นี่หรือในโฟลเดอร์ที่ครอบอยู่) จึงไม่มีคิว'
LIST_SKIPPED = 'ใน {days} วันที่ผ่านมา มี {n} บทสนทนาที่ไม่ได้เข้าคิว เพราะดูไม่ใช่งานของโปรเจค {project}'
# The gate's reason, in whatever language it wrote it: a line of its own, for the AI to say in the user's language.
LIST_SKIPPED_REASON = "(The gate's latest reason; say it in the user's language: {reason})"
LIST_HUB_EMPTY = 'คิวของโฟลเดอร์รวมนี้ว่าง (อ่านให้โปรเจค: {on})'
LIST_HUB_NONE = 'ยังไม่มี'
LIST_HUB_HEAD = 'คิวของโฟลเดอร์รวมนี้: {n} ชิ้น แยกตามโปรเจค\n(Show them grouped the same way.)'
SENT, NOT_SENT = 'ส่งแล้ว', 'ส่งไม่สำเร็จ'
# Told a bound folder was archived, the AI wrote to the project's root instead, unasked (X26, 5 Dec 2026).
GONE = (' If a write to a folder_id answers not_found, that folder was archived or removed: stop and tell the user '
        '(for the bound folder, `.ctxsync.yml` needs another folder_id). Never write to another folder instead.')
BOUND_LINE = (
    'This folder is bound to the context-sync project `{project}` (folder_id `{folder_id}`). When the user ends '
    'the work ("พอแค่นี้", "ปิดงาน", "wrap up", or the like), offer once a numbered list of what the team should '
    'know from this conversation, as the skill context-sync says under "A folder bound to a project". If nothing '
    'is worth sharing, say nothing.' + GONE + REPLY
)
PENDING_LINE = (
    'Waiting from earlier sessions: {n} items ({kinds}). Ask the user once, at a natural pause, whether to send '
    'them, then use /context-sync:ctx-pending.' + SAY.format('มีของค้างจาก session ก่อน {n} ชิ้น จะส่งให้ทีมไหม') + REPLY
)
SEND_LINE = (
    'The user answered the context-sync queue: {dropped} items were dropped from it. Send these {n} items with '
    'submit_batch (each item\'s own source; one call per session_id and source). An item with a `project` goes '
    'to that project instead: get its root folder with get_project_context(project) and use that folder_id; if that project cannot be '
    'found, send those items nowhere else: tell the user the name was not found and they stay queued. Do '
    'not remove anything yourself: a hook removes what was sent.' + GONE + REPLY + '\nSEND_JSON {json}'
)
OFF_LINE = ('The user has turned quiet capture off (the plugin\'s capture option), so nothing is noted from this '
            'session on its own. Keeping things on request, the end-of-work offer and the waiting queue still '
            'work. It is turned back on in /plugin.' + REPLY)
FILES_LINE = ('The user chose {n} files to send: a hook is converting and uploading them in the background. Call '
              'no tool. The result comes at the next session start. Tell the user briefly.'
              + SAY.format('กำลังส่งไฟล์ {n} ไฟล์อยู่เบื้องหลัง ผลจะแจ้งตอนเปิด session ครั้งถัดไป') + REPLY)
FILES_ELSEWHERE_LINE = ('{n} of the chosen items are files: a file goes only to the project it was queued for, so '
                        'they stay in the queue. Tell the user briefly.'
                        + SAY.format('{n} ชิ้นเป็นไฟล์ ไฟล์ส่งได้เฉพาะโปรเจคที่เข้าคิวไว้ จึงยังอยู่ในคิว') + REPLY)
STUCK_LINE = ('{n} items noted for the team queue could not be sent to the server for over a day ({why}). They are kept '
              'and sent once it can be reached. Tell the user briefly, once.' + SAY.format('มี {n} เรื่องยังส่งเข้าคิวไม่ได้ ({why})') + REPLY)
LOST_LINE = ('{n} items noted for the team queue were not kept: {why}. Tell the user briefly, once.'
             + SAY.format('ทิ้งไป {n} เรื่องที่ส่งเข้าคิวไม่ได้: {why}') + REPLY)
SERVER_QUEUE_LINE = ('This folder sends what is noted to the team queue on the server: list it with the review_queue tool '
                     '(project={project}) and send what the user chooses with review_queue send.')
RESULTS_LINE = ('Results of the last context-sync file uploads: {lines}. Tell the user briefly, once.'
                + SAY.format('ผลส่งไฟล์รอบก่อน: {lines}') + REPLY)
NONE_LINE = ('The user answered the context-sync queue: send nothing. All {dropped} items were dropped. Tell the '
             'user briefly; call no tool.' + SAY.format('ไม่ส่งอะไร เอาออกจากคิวแล้ว {dropped} ชิ้น') + REPLY)
# Spec X40 C1 C2: setting up a folder in the chat. The AI runs the bind command the hook prints; it never writes the file.
BIND_OFFER_LINE = (
    'This folder ({root}) is not set up for context-sync, and the user can add to these projects: {names}. Before '
    'answering, ask once, briefly, how this folder is used: (1) for the work of one project (which one), (2) for the '
    'work of several projects (a hub), or (3) leave it as it is. If the context-sync map has a `ตั้งค่า:` line, ask '
    'this first and its questions after, one at a time. Then run the answer with the Bash tool, exactly: (1) `{cmd} '
    '<project slug>`, (2) `{cmd} --hub`, (3) `{cmd} --none` (in PowerShell put `& ` before it), and do what it '
    'prints. Never write .ctxsync.yml yourself. This is asked once for this folder.'
    + SAY.format('โฟลเดอร์นี้ใช้ทำอะไร: (1) งานของโปรเจคเดียว บอกชื่อโปรเจค (2) งานของหลายโปรเจค (3) ไม่ต้องผูก') + REPLY
)
BOUND_NEW_LINE = 'The folder {root} is now bound to the context-sync project {project}. Tell the user in one or two lines: {where}'
BOUND_SERVER = ('From now on what is noted from conversations here, and the files made or changed here, wait in the '
                'user\'s own queue on the server, seen only by them until they approve it. `queue: local` in .ctxsync.yml '
                'keeps them on this computer instead.' + SAY.format(
                    'ผูกโฟลเดอร์นี้กับ {project} แล้ว ต่อจากนี้เรื่องที่จดจากบทสนทนาและไฟล์ที่สร้างหรือแก้ในโฟลเดอร์นี้จะรอในคิว'
                    'ส่วนตัวบน server เห็นเฉพาะคุณจนกว่าจะอนุมัติ') + REPLY)
BOUND_LOCAL = ('What is noted here stays on this computer until the user approves it.'
               + SAY.format('ผูกโฟลเดอร์นี้กับ {project} แล้ว เรื่องที่จดไว้จะอยู่ในเครื่องนี้จนกว่าคุณจะอนุมัติ') + REPLY)
HUB_NEW_LINE = ('The folder {root} is now a context-sync hub: from the next session, the session start asks which '
                'projects its conversations are read for. Tell the user briefly.'
                + SAY.format('ตั้งโฟลเดอร์นี้เป็นที่ทำงานของหลายโปรเจคแล้ว session หน้าจะถามว่าให้อ่านบทสนทนาให้โปรเจคไหน') + REPLY)
NOT_BOUND_LINE = 'This folder stays as it is; context-sync does not ask about it again. Go on with the user\'s message.'
SETUP_ASK_LINE = 'The project map has this setup line; ask its questions now, one at a time, and follow it: {line}'
IMPORT_ASK_LINE = (
    'Files already in this folder were not added by themselves. After the setup questions, ask once whether to add '
    'any of them to the project now; the user answers with numbers or "all". Then run `{cmd} <numbers, or all>` (in '
    'PowerShell put `& ` before it) and do what it prints. If they want none, run nothing.'
    + SAY.format('มีไฟล์เดิมในโฟลเดอร์นี้ {n} ไฟล์ จะนำเข้าโปรเจคตอนนี้ไหม ตอบเป็นเลข หรือ "ทั้งหมด"') + REPLY
)
IMPORT_LINE = ('{n} files are being converted and uploaded to the project in the background; their results are said '
               'at the next session start, and a file holding a secret is refused. Tell the user briefly.'
               + SAY.format('กำลังแปลงและอัปโหลด {n} ไฟล์อยู่เบื้องหลัง ผลจะบอกตอนเริ่ม session หน้า') + REPLY)
BIND_REFUSED = {
    'usage': 'usage: bind <data dir> <folder> (<project slug> [folder_id] | --hub | --none) [--local]',
    'home': 'the home folder, or a folder above it, is never bound: ask the user for their work folder',
    'login': 'the server does not take this computer\'s login: tell the user to type /context-sync:login, then run this '
             'again; if it is refused after that, the account may no longer be in the organization: ask the project\'s owner',
    'member': 'the user is not a member of a project with that slug: ask them which project, from the map',
    'offline': 'the server could not be reached: try again in a moment',
    'root': 'the project map names no root folder: give a folder_id after the slug',
    'import': 'no list of files for this folder: run bind first',
    'picks': 'answer with the numbers in the list, or all',
}
HUB_LINE = (
    'This folder is a context-sync hub: when a conversation here ends, it is read once for each project the user '
    'chose, and what each project\'s team should know waits in the queue until the user approves it. Read for: '
    '{on}. Not read for: {off}. The user changes this by typing `เก็บ <project>` / `capture <project>` or '
    '`ไม่เก็บ <project>` / `don\'t capture <project>`; a hook reads it.' + REPLY
)
HUB_ASK_LINE = (
    'Ask the user once, at a natural pause, whether conversations in this folder should be read for these '
    'context-sync projects: {names}. They answer by typing `เก็บ <project>`, `เก็บทั้งหมด` / `capture all`, or '
    '`ไม่เก็บ <project>`; a hook reads that. Change nothing yourself.' + REPLY
)
HUB_SET_LINE = ('A hook recorded it: conversations in this folder are now {state} for {names}. Tell the user in one '
                'line; call no tool.' + SAY.format('บันทึกแล้ว: บทสนทนาในโฟลเดอร์นี้{th_state}ให้โปรเจค {names}') + REPLY)
UNREAD_LINE = (
    'A context-sync queue list was shown in this session, and the hook could not read this message as an answer '
    'to it. If the user meant to answer it, do not send anything yourself: tell them, in their language, the '
    'words to type for what they want: `ส่งหมด` / `send all`, `ส่ง 1,3` or `ส่งอันแรกกับอันที่สาม` / `send 1,3` or '
    '`send the first and third`, `ส่งหมด ยกเว้น 2` / `send all but 2`, `ส่ง 2 ไป <project>` / `send 2 to <project>`, '
    '`ไม่ต้อง` / `none`. The list stands for their '
    'next message only. '
    'If the message is about something else, do not mention the queue.'
)


def binding(cwd):
    """The project and folder this directory is bound to, from the nearest .ctxsync.yml, or None."""
    here = Path(cwd).resolve()
    for d in (here, *here.parents):
        f = d / BIND_FILE
        if f.is_file():
            kv = {}
            for line in f.read_text(encoding='utf-8-sig').splitlines():
                key, sep, value = line.partition(':')
                if sep:
                    kv[key.strip()] = value.split('#')[0].strip().strip('"\'')
            # Spec X40 D7: `queue: local` keeps what is noted here on this computer; nothing of it goes to the server.
            # Any other value written there is read as local too: a promise to keep things here fails closed.
            local = kv.get('queue', 'server').lower() != 'server'
            if kv.get('project') and kv.get('folder_id'):
                return {'project': kv['project'], 'folder_id': kv['folder_id'], 'extract': kv.get('extract', 'on') != 'off',
                        'root': str(d), 'local': local}
            if kv.get('hub', '').lower() in ('true', 'yes', 'on'):
                return {'hub': True, 'extract': kv.get('extract', 'on') != 'off', 'root': str(d), 'local': local}
            return None
    return None


def item_id(project, type_, title):
    """The same thing captured twice gets the same id, so it is queued once."""
    return hashlib.sha256(f'{project}\n{type_}\n{title.strip().lower()}'.encode()).hexdigest()[:12]


def parse(summary, project, dropped=None):
    """The lines under the last exact heading line: the summary's own analysis may name the heading too."""
    lines = summary.splitlines()
    starts = [i for i, l in enumerate(lines) if l.strip() == HEADING]
    return items(lines[starts[-1] + 1:], project, stop=True, dropped=dropped) if starts else []


def words(text):
    """Lower case, markdown and punctuation out. The Thai block is kept whole: \\w drops its vowel and tone marks."""
    return re.sub(r'[^\w\u0e00-\u0e7f]+|_', ' ', text.lower()).strip()


def items(lines, project, stop, dropped=None):
    """This project's item lines, at most MAX_ITEMS; with stop, the first line that is not one ends the list.

    A line ends with whose it is. Another project's or client's is dropped: it must not reach this
    project's team. One that does not say, or names no one, is kept marked unsure, for the user to decide.
    What was dropped goes into `dropped` (the names only), so a name the model spelled some other way shows
    in the log.
    """
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if not line.startswith('- '):
            if stop:
                break
            continue
        parts = [p.strip() for p in line[2:].split('|')]
        if len(parts) < 2 or parts[0] not in TYPES or not parts[1]:
            continue
        whose = words(parts.pop()) if len(parts) > 3 else ''
        mine = f' {words(project)} ' in f' {whose} '  # 'acme', '**Acme** project', 'context sync' for context-sync
        if not mine and whose not in UNKNOWN:
            if dropped is not None:
                dropped.append(whose)
            continue
        body = ' | '.join(parts[2:]) or parts[1]
        out.append({'type': parts[0], 'title': parts[1], 'body': body, **({} if mine else {'unsure': True})})
        if len(out) == MAX_ITEMS:
            break
    return out


class Queue:
    """pending.jsonl, read and rewritten under one lock: several sessions can end at once.

    decided.json holds the ids the user already sent or declined, for KEEP_DAYS: a later compact
    summary of the same conversation repeats its earlier section, and those must not queue again.
    """

    def __init__(self, data_dir):
        self.dir = Path(data_dir)
        self.path = self.dir / 'pending.jsonl'
        self.decided_path = self.dir / 'decided.json'

    def __enter__(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = open(self.dir / 'pending.lock', 'w')
        ctx_auth.lock_file(self.lock)
        self.items = []
        if self.path.exists():
            for line in self.path.read_text(encoding='utf-8').splitlines():
                try:
                    self.items.append(json.loads(line))
                except ValueError:
                    pass
        cutoff = time.time() - KEEP_DAYS * 86400
        # An entry for the server's queue not sent yet is the sync worker's to drop, which tells the user (spec X40 D2).
        kept = [i for i in self.items if i.get('at', 0) >= cutoff or (i.get('queue') == 'server' and not i.get('synced'))]
        self.changed = len(kept) != len(self.items)
        self.items = kept
        try:
            decided = json.loads(self.decided_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            decided = {}
        self.decided = {k: v for k, v in decided.items() if v >= cutoff}
        self.decided_changed = len(self.decided) != len(decided)
        try:
            offsets = json.loads((self.dir / 'offsets.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            offsets = {}
        # How far each session's transcript has been read: {session_id: [byte offset, when]}.
        keep = time.time() - OFFSET_KEEP_DAYS * 86400
        self.offsets = {k: v for k, v in offsets.items() if isinstance(v, list) and len(v) == 2 and v[1] >= keep}
        self.offsets_changed = len(self.offsets) != len(offsets)
        return self

    def add(self, found, project, folder_id, session_id, source, server=False):
        """Queue what was found, skipping what is queued or decided already. `server`: for the server's queue (spec X40
        D2), sent by the sync worker; an item the extractor was unsure of has no place there and is left out."""
        have = {i['id'] for i in self.items} | set(self.decided)
        for f in found:
            if server and f.get('unsure'):
                continue
            iid = item_id(project, f['type'], f['title'])
            if iid in have:
                continue
            have.add(iid)
            self.items.append({'id': iid, 'at': int(time.time()), 'project': project, 'folder_id': folder_id,
                               'session_id': session_id, 'source': source, **f, **({'queue': 'server'} if server else {})})
            self.changed = True

    def add_file(self, f, project, folder_id, server=False):
        """Queue a file at its current content: an earlier entry for the same path is replaced. `server`: for the
        server's queue, f carrying its `rel_path` (spec X40 D3)."""
        iid = item_id(project, 'file', f'{f["path"]}\n{f["sha256"]}')
        if iid in self.decided or any(i['id'] == iid for i in self.items):
            return False
        self.items = [i for i in self.items if not (i['type'] == 'file' and i.get('path') == f['path'])]
        self.items.append({'id': iid, 'at': int(time.time()), 'project': project, 'folder_id': folder_id, 'session_id': None,
                           'source': 'file', 'type': 'file', 'title': f['title'], 'body': size_text(f['size']), **f,
                           **({'queue': 'server'} if server else {})})
        self.changed = True
        return True

    def read_to(self, session_id, offset):
        """Never backwards: a compact may have moved it on while the extractor was running. A session
        held with capture off stays unread for good."""
        held = self.offsets.get(session_id, [0])[0]
        if held != NEVER:
            self.offsets[session_id] = [max(offset, held), int(time.time())]
            self.offsets_changed = True

    def never(self, session_id):
        """This session was held with capture off: no extractor ever reads it, even after it is back on."""
        self.offsets[session_id] = [NEVER, int(time.time())]
        self.offsets_changed = True

    def finish(self, ids):
        """Take these items out of the queue and remember them as decided."""
        before = len(self.items)
        self.items = [i for i in self.items if i['id'] not in ids]
        self.changed = self.changed or len(self.items) != before
        now = int(time.time())
        for i in ids:
            self.decided[i] = now
        self.decided_changed = self.decided_changed or bool(ids)
        return before - len(self.items)

    def __exit__(self, *exc):
        if not exc[0]:
            if self.changed:
                write(self.path, ''.join(json.dumps(i, ensure_ascii=False) + '\n' for i in self.items))
            if self.decided_changed:
                write(self.decided_path, json.dumps(self.decided))
            if self.offsets_changed:
                write(self.dir / 'offsets.json', json.dumps(self.offsets))
        self.lock.close()


def size_text(n):
    return f'{n / 1024 / 1024:.1f} MB' if n >= 1024 * 1024 else f'{max(1, round(n / 1024))} KB'


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def folder_files(data_dir, root):
    """(mtime, path, size) of the files under a bound folder that are offered: the types the converter reads, up to
    the server's size, outside hidden folders, dependencies, and folders bound on their own."""
    found, seen = [], 0
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith('.') and x not in SKIP_DIRS and not (Path(d) / x / BIND_FILE).exists()]
        seen += len(dirs) + len(files)
        if seen > MAX_WALK:
            log(data_dir, f'scan {root}: more than {MAX_WALK} entries, stopped')
            break
        for name in files:
            if name.startswith(('.', '~$')) or not name.lower().endswith(FILE_TYPES):
                continue
            path = os.path.join(d, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if 0 < st.st_size <= MAX_FILE_BYTES:
                found.append((st.st_mtime, path, st.st_size))
    return found


def scan(data_dir, bound, queue=True):
    """Queue the files under the bound folder made or changed since its last scan; returns how many.

    The first scan of a folder only notes the time: files from before it was bound are not offered.
    Without queue (capture off) it only moves the time on, so nothing from that time is offered later.
    """
    root = bound['root']
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    lock = open(Path(data_dir) / 'scan.lock', 'w')
    ctx_auth.lock_file(lock)
    try:
        marks = read_json(Path(data_dir) / 'scan.json', {})
        started = time.time()
        since = marks.get(root)
        found = [f for f in folder_files(data_dir, root) if since < f[0]] if since is not None and queue else []
        found.sort(reverse=True)
        if len(found) > MAX_FILES_PER_SCAN:
            log(data_dir, f'scan {root}: {len(found)} files changed, queued the newest {MAX_FILES_PER_SCAN}')
        sent = read_json(Path(data_dir) / 'files.json', {})
        added = 0
        with Queue(data_dir) as q:
            for _, path, size in found[:MAX_FILES_PER_SCAN]:
                title = os.path.relpath(path, root)
                try:
                    digest = sha256(path)
                except OSError as e:  # unreadable (an iCloud placeholder, no permission, gone): next scan
                    log(data_dir, f'scan {root}: {title} not read ({type(e).__name__})')
                    continue
                if sent.get(f'{bound["folder_id"]}\n{title}', {}).get('sha256') == digest:
                    continue  # saved again without a change
                # Spec X40 D3: under the bound folder's own name, so two folders of one project on this computer differ.
                rel = '/'.join((Path(root).name, *Path(title).parts))
                added += q.add_file({'path': path, 'title': title, 'size': size, 'sha256': digest, 'rel_path': rel},
                                    bound['project'], bound['folder_id'], server=not bound.get('local'))
        marks[root] = started
        write(Path(data_dir) / 'scan.json', json.dumps(marks))
        return added
    finally:
        lock.close()


def sweep(data_dir, fields, hook):
    """Hand the extractor the transcripts of this folder that no SessionEnd covered; `fields` say whose they are."""
    transcript, sid = hook.get('transcript_path'), hook.get('session_id')
    if not transcript:
        return 0
    now, todo = time.time(), Path(data_dir) / 'todo'
    with Queue(data_dir) as q:
        offsets = dict(q.offsets)
    n = 0
    found = []
    for t in Path(transcript).parent.glob('*.jsonl'):
        try:
            found.append((t.stat(), t))
        except OSError:
            continue
    for st, t in sorted(found, key=lambda x: x[0].st_mtime, reverse=True):
        if n == MAX_SWEEP or now - st.st_mtime > SWEEP_HOURS * 3600:
            break
        if t.stem == sid or not plain(t.stem) or now - st.st_mtime < IDLE_MINUTES * 60:
            continue
        held = offsets.get(t.stem, [0])[0]
        if held == NEVER or st.st_size <= held or any(todo.glob(f'{t.stem}-*.json')):
            continue
        todo.mkdir(parents=True, exist_ok=True)
        write(todo / f'{t.stem}-{time.time_ns()}.json', json.dumps({'session_id': t.stem, 'transcript_path': str(t), **fields}))
        n += 1
    return n


class Refused(Exception):
    """The server's refusal of a call, by its error code."""

    def __init__(self, code, detail):
        super().__init__(code)
        self.code, self.detail = code, detail


def call(name, args):
    """One MCP tool call on the server; the result's data, or Refused."""
    token = ctx_auth.access_token()
    if not token:
        raise RuntimeError('not logged in (/context-sync:login)')
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}}).encode()
    req = urllib.request.Request(server() + '/mcp', body, {
        'Authorization': f'Bearer {token}', 'Content-Type': 'application/json',
        'Accept': 'application/json, text/event-stream', 'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=CALL_SECONDS) as r:
        raw = r.read().decode()
    if not raw.lstrip().startswith('{'):  # an event stream: the last data line is the answer
        raw = [l[5:] for l in raw.splitlines() if l.startswith('data:')][-1]
    result = json.loads(raw)['result']
    out = json.loads(''.join(c.get('text', '') for c in result.get('content', [])))
    if out.get('resultType') == 'error':
        raise Refused(out.get('error'), out)
    return out.get('data', out)


def server():
    return (os.environ.get('CLAUDE_PLUGIN_OPTION_URL') or SERVER).rstrip('/')


def rest(data_dir, method, path, body=None):
    """One call to the server's queue routes (spec X40 D1): (status, answer). Status 0 is no answer (offline, not logged
    in). A 401 refreshes the token once, as a token that expired in between is not a reason to wait a session."""
    token = ctx_auth.access_token()
    for again in (True, False):
        if not token:
            return 0, {'error': 'not logged in'}
        req = urllib.request.Request(server() + path, None if body is None else json.dumps(body).encode(), {
            'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'User-Agent': USER_AGENT,
            'X-Ctx-Device': ctx_auth.device_id(data_dir), 'X-Ctxsync-Plugin': ctx_auth.version()}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=CALL_SECONDS) as r:
                return r.status, json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as e:
            if e.code == 401 and again:
                token = ctx_auth.access_token(refused=token)
                continue
            try:
                return e.code, json.loads(e.read() or b'{}')
            except ValueError:
                return e.code, {}
        except (OSError, ValueError) as e:
            return 0, {'error': type(e).__name__}
    return 0, {}


SYNC_BATCH = 20  # the server's SUBMIT_BATCH_MAX, per list


def settle(data_dir, done=(), errors=None, index=None, gave_up=(), drop=()):
    """One call's outcome, written at once under the queue's lock (index.json and lost.json with it): a worker that
    stops after this never sends those entries again (review round 1)."""
    now = int(time.time())
    with Queue(data_dir) as q:
        q.items = [i for i in q.items if i['id'] not in drop]
        for i in q.items:
            if i['id'] in done:
                i['synced'] = now
                i.pop('sync_error', None)
            elif i['id'] in (errors or {}):
                i['sync_error'] = errors[i['id']]
        q.changed = True
        if index:
            path = Path(data_dir) / 'index.json'
            write(path, json.dumps({**read_json(path, {}), **index}, ensure_ascii=False))
        if gave_up:
            # Said once at the next session start: nothing given up on goes unsaid (decision a).
            log(data_dir, f'queue: {len(gave_up)} not kept ({"; ".join(sorted({w for _, w in gave_up}))})')
            path = Path(data_dir) / 'lost.json'
            write(path, json.dumps(read_json(path, []) + [{'project': i['project'], 'why': w} for i, w in gave_up], ensure_ascii=False))


def send_queue(data_dir):
    """Spec X40 D2 D3: what was noted for the server's queue goes up, per project and session, at most 20 a call.
    Sent entries stay, marked synced, for KEEP_DAYS: their ids keep a later summary of the same talk out."""
    now = int(time.time())
    with Queue(data_dir) as q:
        todo = [dict(i) for i in q.items if i.get('queue') == 'server' and not i.get('synced')]
    old = [i for i in todo if i['at'] < now - KEEP_DAYS * 86400]
    if old:
        settle(data_dir, gave_up=[(i, f'not sent for {KEEP_DAYS} days') for i in old], drop={i['id'] for i in old})
    groups = {}
    for i in todo:
        if i not in old:
            groups.setdefault((i['project'], i.get('session_id') or '', i['type'] == 'file'), []).append(i)
    for (project, sid, files), entries in groups.items():
        for k in range(0, len(entries), SYNC_BATCH):
            chunk = entries[k:k + SYNC_BATCH]
            body = {'project': project, **({'session_id': sid} if sid else {})}
            if files:
                body['files'] = [{'folder_id': i['folder_id'], 'name': os.path.basename(i['path']), 'size': i['size'],
                                  'sha256': i['sha256'], 'rel_path': i['rel_path']} for i in chunk]
            else:
                body['items'] = [{**({'folder_id': i['folder_id']} if i.get('folder_id') else {}),
                                  'frontmatter': {'type': i['type'], 'title': i['title']}, 'body': i['body']} for i in chunk]
            status, out = rest(data_dir, 'POST', '/queue', body)
            ids = {i['id'] for i in chunk}
            if status == 200:
                index, gave_up, answered = {}, [], set()
                for r in out.get('files' if files else 'results') or []:
                    i = chunk[r['index']]
                    answered.add(i['id'])
                    if r.get('ok') and files:
                        index[r['id']] = {'path': i['path'], 'title': i['title'], 'sha256': i['sha256']}
                    elif not r.get('ok') and r.get('error') != 'replaced':
                        gave_up.append((i, f'refused by the server ({r.get("error")})'))
                settle(data_dir, answered, index=index, gave_up=gave_up)  # one not answered for is sent again
            elif status == 400 and out.get('error') == 'queue_full':
                # The map tells the user the queue is full (S6): these are not kept for later.
                settle(data_dir, ids, gave_up=[(i, 'the team queue was full') for i in chunk])
            elif status in (400, 403, 404) and out.get('error'):
                # The server's own refusal (not a member, not allowed to write, not a shape it takes): waiting will
                # not change it. A 4xx without its JSON error is a proxy or an older server: kept, as offline is.
                settle(data_dir, ids, gave_up=[(i, f'refused by the server ({out["error"]})') for i in chunk])
            else:
                why = ('not logged in' if status == 401 or out.get('error') == 'not logged in'
                       else 'the server could not be reached' if status == 0 else f'server error {status}')
                settle(data_dir, errors={i: why for i in ids})


def take_uploads(data_dir):
    """Spec X40 D4: the files the user approved (on the web or in a chat) that this computer holds become upload jobs.
    The server knows only rel_path; the full path is in index.json, kept when the file was queued."""
    if not ctx_auth.device_file(data_dir).exists():
        return  # this installation never sent the server's queue anything, so no file there is waiting for it
    status, out = rest(data_dir, 'GET', '/queue/uploads')
    if status != 200:
        return
    index, jobs = read_json(Path(data_dir) / 'index.json', {}), Path(data_dir) / 'uploads'
    for u in out.get('uploads') or []:
        job = jobs / f'q-{u["id"]}.json'
        if job.exists():
            continue
        known = index.get(u['id'])
        if known and 'report' in known:
            report(data_dir, {'queue_id': u['id']}, known['report'])  # uploaded already; only its outcome was not heard
            continue
        if not known or not os.path.isfile(known['path']):
            report(data_dir, {'queue_id': u['id']}, {'ok': False, 'reason': 'missing'})
            continue
        jobs.mkdir(parents=True, exist_ok=True)
        write(job, json.dumps({'path': known['path'], 'title': known['title'], 'folder_id': u['folder_id'],
                               'project': u['project'], 'queue_id': u['id'], 'sha256': known['sha256']}))


def sync(data_dir):
    """The queue worker: send what waits, take the approved files, upload them. One at a time."""
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    lock = open(Path(data_dir) / 'sync.lock', 'w')
    if not ctx_auth.lock_file(lock, wait=False):
        return
    try:
        send_queue(data_dir)
        take_uploads(data_dir)
    finally:
        lock.close()
    extract(data_dir, 'uploads', run_upload)


def report(data_dir, job, body):
    """The outcome of an approved file, for the server's queue (spec X40 S4); a job of the old kind has none. Heard
    (a 2xx, or the server's own JSON refusal), the file's line in index.json has done its work. Not heard, the
    outcome is kept on that line and the next sync sends only it: the file is never uploaded twice."""
    if not job.get('queue_id'):
        return
    qid = job['queue_id']
    status, out = rest(data_dir, 'POST', f'/queue/uploads/{qid}', body)
    if body['ok'] and out.get('error') == 'invalid' and out.get('field') == 'attachment_id':
        # attach_file said unchanged with a teammate's version: the server takes only a version this user uploaded.
        status, out = rest(data_dir, 'POST', f'/queue/uploads/{qid}', {'ok': False, 'reason': 'refused:unchanged'})
    heard = 200 <= status < 300 or (400 <= status < 500 and status != 401 and out.get('error'))
    with Queue(data_dir):  # the lock settle() writes index.json under
        path = Path(data_dir) / 'index.json'
        index = read_json(path, {})
        if heard:
            index.pop(qid, None)
        else:
            index[qid] = {**index.get(qid, {}), 'report': body}
        write(path, json.dumps(index, ensure_ascii=False))


def run_upload(data_dir, path):
    job = json.loads(path.read_text(encoding='utf-8'))
    file, folder_id, title = job['path'], job['folder_id'], job['title']
    if not os.path.isfile(file):
        result(data_dir, job, False, 'the file is no longer there')
        report(data_dir, job, {'ok': False, 'reason': 'missing'})
        path.unlink()
        return
    md, note = convert.to_markdown(file)
    with open(file, 'rb') as f:
        data = f.read()
    key = f'{folder_id}\n{title}'
    known = read_json(Path(data_dir) / 'files.json', {}).get(key)
    target = {'attachment_id': known['attachment_id'], 'base_version': known['version']} if known else {}
    up = call('request_upload', {'folder_id': folder_id, 'size': len(data)})
    put = urllib.request.Request(up['upload_url'], data, {'User-Agent': USER_AGENT}, method='PUT')
    with urllib.request.urlopen(put, timeout=CALL_SECONDS):
        pass
    args = {'upload_ref': up['upload_ref'], 'folder_id': folder_id, 'name': title.replace(os.sep, ' - '),
            'mime': MIMES.get(os.path.splitext(file)[1].lower(), 'application/octet-stream')}
    if md is not None:
        args['converted_md'] = md
    # Enough for the longest way through: not_found, then exists, then conflict, then done.
    for _ in range(4):
        try:
            done = call('attach_file', {**args, **target})
            break
        except Refused as e:
            if e.code == 'secret':
                result(data_dir, job, False, f'refused by the server: it holds a secret ({", ".join(e.detail.get("kinds") or [])})')
                report(data_dir, job, {'ok': False, 'reason': 'secret'})
                path.unlink()
                return
            if e.code == 'unchanged':
                done = {'id': target['attachment_id'], 'version': e.detail['version']}
                break
            if e.code == 'exists' and e.detail.get('existing_id'):
                # The same name is on the server already (sent another way): this is its next version.
                target = {'attachment_id': e.detail['existing_id'], 'base_version': 0}
            elif e.code == 'conflict' and target:
                target['base_version'] = e.detail['current']['version']
            elif e.code == 'not_found' and target:
                target = {}  # the attachment was removed or moved: a new one
            else:
                raise
    else:
        raise RuntimeError('attach kept being refused')
    files = read_json(Path(data_dir) / 'files.json', {})
    digest = hashlib.sha256(data).hexdigest()
    files[key] = {'attachment_id': done['id'], 'version': done['version'], 'sha256': digest}
    write(Path(data_dir) / 'files.json', json.dumps(files, ensure_ascii=False))
    if job.get('sha256') and job['sha256'] != digest:
        # Approved as it was; changed since. The latest is what went up (spec X40 set 1 leftover "changed").
        note = '; '.join(x for x in (note, 'it changed after it was approved, the latest version was sent') if x)
    report(data_dir, job, {'ok': True, 'attachment_id': done['id'], 'version': done['version']})
    result(data_dir, job, True, note)
    path.unlink()


MIMES = {
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.pdf': 'application/pdf', '.md': 'text/markdown', '.csv': 'text/csv', '.txt': 'text/plain',
}


def result(data_dir, job, ok, note):
    with results_lock(data_dir), open(Path(data_dir) / 'results.jsonl', 'a', encoding='utf-8') as f:
        f.write(json.dumps({'project': job['project'], 'title': job['title'], 'ok': ok, 'note': note}, ensure_ascii=False) + '\n')


class results_lock:
    """results.jsonl is appended by upload workers while a session start reads and empties it."""

    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'results.lock'

    def __enter__(self):
        self.f = open(self.path, 'w')
        ctx_auth.lock_file(self.f)

    def __exit__(self, *exc):
        self.f.close()


def write(path, text):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(text, encoding='utf-8')
    ctx_auth.replace(tmp, path)


def plain(session):
    return bool(re.fullmatch(r'[A-Za-z0-9-]+', session or ''))


def shown_path(data_dir, session):
    """Where a list shown to this session is remembered; None for a session id that is not plain."""
    return Path(data_dir) / 'shown' / f'{session}.json' if plain(session) else None


def conversation(path, start, end=None, user_only=False):
    """The user's and the AI's words after byte `start`, the offset read up to, and how many user or AI
    entries there were (a compaction writes large entries with no words in them; zero entries in a
    long stretch is what a changed format looks like).

    Only whole lines count, so a line still being written is read next time. The format is Claude
    Code's own and may change: lines that do not parse, and entry types not known here, are skipped.
    """
    out, seen = [], 0
    with open(path, 'rb') as f:
        f.seek(start)
        data = f.read() if end is None else f.read(max(0, end - start))
    end = start + data.rfind(b'\n') + 1
    for raw in data[:end - start].splitlines():
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get('type') not in ('user', 'assistant'):
            continue
        seen += 1
        if e.get('isMeta') or e.get('isCompactSummary'):
            continue
        c = (e.get('message') or {}).get('content')
        parts = [c] if isinstance(c, str) else [b.get('text', '') for b in c if isinstance(b, dict) and b.get('type') == 'text'] if isinstance(c, list) else []
        text = '\n'.join(p for p in parts if isinstance(p, str) and p.strip()).strip()
        if not text or text.startswith(('<command-', '<local-command')) or (user_only and e['type'] != 'user'):
            continue
        out.append(('USER: ' if e['type'] == 'user' else 'AI: ') + text)
    return '\n\n'.join(out), end, seen


def whole_lines(path):
    """The file's size up to its last complete line: the line after it may still be being written."""
    with open(path, 'rb') as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - 1_000_000))
        tail = f.read()
    return size - len(tail) + tail.rfind(b'\n') + 1


# Spec X40 E5: the extractor outlives the hook. POSIX: its own session. Windows: detached, its own process group,
# and no console window for `claude -p`. It runs where no project's settings apply: / on POSIX, the home folder on
# Windows (a drive root may not be readable).
WINDOWS = os.name == 'nt'
DETACH = ({'creationflags': subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS
          else {'start_new_session': True})
# Claude Code's runtime may hold its children in a job that is killed when it exits; leave it where it allows that
# (T6b confirms). Where it does not, CreateProcess refuses the flag and the plain DETACH is used.
BREAKAWAY = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0)
NO_WINDOW = {'creationflags': subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
QUIET_DIR = os.path.expanduser('~') if WINDOWS else '/'


def detach(*args):
    """Run a command of this script detached from the hook, which has 1.5 seconds at session end."""
    run = lambda flags: subprocess.Popen([sys.executable, os.path.abspath(__file__), *args], cwd=QUIET_DIR, **flags,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if WINDOWS:
        try:
            return run({'creationflags': DETACH['creationflags'] | BREAKAWAY})
        except OSError:
            pass
    run(DETACH)


def start_extractor(data_dir):
    detach('extract', data_dir)


def log(data_dir, message):
    with open(Path(data_dir) / 'extract.log', 'a', encoding='utf-8') as f:
        f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + message + '\n')


def extract(data_dir, folder='todo', run=None):
    """Work through todo/ (or uploads/), each job once per run; another worker on the same folder already
    running means this one stops.

    After the lock is let go, todo/ is looked at once more: a job written while this run was finishing
    started an extractor that found the lock taken and stopped.
    """
    tried = set()
    todo = Path(data_dir) / folder
    while True:
        lock = open(Path(data_dir) / f'{folder}.lock' if folder != 'todo' else Path(data_dir) / 'extract.lock', 'w')
        if not ctx_auth.lock_file(lock, wait=False):
            return
        while True:
            jobs = sorted(p for p in todo.glob('*.json') if p.name not in tried)
            if not jobs:
                break
            tried.add(jobs[0].name)
            try:
                (run or run_job)(data_dir, jobs[0])
            except Exception as e:  # one bad job must not stop the others, or escape MAX_ATTEMPTS
                failed(data_dir, jobs[0], f'{type(e).__name__}: {e}')
        lock.close()
        if not any(p.name not in tried for p in todo.glob('*.json')):
            return


def failed(data_dir, path, reason):
    """Count a failed attempt; the last one drops the job. A job file that cannot be read is dropped."""
    try:
        job = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        log(data_dir, f'{path.name}: unreadable job dropped ({reason})')
        path.unlink(missing_ok=True)
        return
    job['attempts'] = job.get('attempts', 0) + 1
    log(data_dir, f'{job.get("session_id") or job.get("title")}: attempt {job["attempts"]} failed ({reason})')
    if job['attempts'] >= MAX_ATTEMPTS:
        path.unlink(missing_ok=True)
        if 'title' in job:
            result(data_dir, job, False, 'upload failed 3 times, see extract.log')
            report(data_dir, job, {'ok': False, 'reason': 'refused:upload_failed'})
        elif job.get('kind') == 'compact':
            # Its part was marked read by postcompact; what came after is still the session end's to read.
            log(data_dir, f'{job.get("session_id")}: gate failed {MAX_ATTEMPTS} times, {len(job.get("items", []))} compact items left out')
        elif os.path.isfile(job.get('transcript_path', '')):
            # Given up on: marked as read, or every session start would hand it back again.
            with Queue(data_dir) as q:
                q.read_to(job['session_id'], whole_lines(job['transcript_path']))
    else:
        write(path, json.dumps(job))


def ask(prompt, text, seconds=EXTRACT_SECONDS):
    """One `claude -p` call with no tools, settings or MCP. (stdout, None), or (None, why it failed)."""
    # Windows (spec X40 E5): the running claude.exe first, as a claude.cmd on PATH goes through cmd.exe and mangles
    # the empty and multi-line arguments.
    claude = ((os.environ.get('CLAUDE_CODE_EXECPATH') or shutil.which('claude')) if WINDOWS
              else (shutil.which('claude') or os.environ.get('CLAUDE_CODE_EXECPATH')))
    try:
        r = subprocess.run([claude, '-p', '--model', EXTRACT_MODEL, '--setting-sources', '', '--strict-mcp-config',
                            '--tools', '', '--no-session-persistence', '--system-prompt', prompt],
                           input=text, capture_output=True, text=True, encoding='utf-8', timeout=seconds, cwd=QUIET_DIR,
                           **NO_WINDOW)
    except (OSError, TypeError, subprocess.TimeoutExpired) as e:
        return None, f'{type(e).__name__}'
    return (r.stdout, None) if r.returncode == 0 else (None, f'exit {r.returncode}: {r.stderr.strip()[:200]}')


def held_off(data_dir, project):
    """Spec X40 D5: the map says `capture: off` (a viewer or guest): nothing is noted or scanned for this project."""
    try:
        return 'capture: off' in (Path(data_dir) / f'map-{project}.txt').read_text(encoding='utf-8').splitlines()
    except OSError:
        return False


def about(data_dir, project):
    """What the gate is told the project is: the map's `about:` line (describe_project), else its name
    from the map's first line, else the slug. Read from the map the SessionStart hook cached."""
    try:
        lines = (Path(data_dir) / f'map-{project}.txt').read_text(encoding='utf-8').splitlines()
    except OSError:
        return project
    for line in lines:
        if line.startswith('about: ') and line[7:].strip():
            return line[7:].strip()
    m = re.match(r'# แผนที่ context-sync: (.+) \(([^()]+)\)$', lines[0]) if lines else None
    return m.group(1).strip() if m and m.group(2) == project else project


# Spec X38 A: the person's never-note rules, as the server puts them in the head of their map. The extractor obeys
# them in every project. Their style line is how their AI talks to them; what is noted is for the team, so it stays
# in the conversation's language.
CARD_PREFIX = 'ห้ามเก็บ ('
CARD_PROMPT = " The user set these never-note rules for their own AI: list nothing they cover. {lines}."


def card(data_dir, project):
    """The never-note line of the project's cached map (in its head, before the rules), as a sentence for the
    extractor's prompt, or ''."""
    try:
        lines = (Path(data_dir) / f'map-{project}.txt').read_text(encoding='utf-8').splitlines()
    except OSError:
        return ''
    head = lines[:lines.index('กฎ:')] if 'กฎ:' in lines else lines
    mine = [l.strip() for l in head if l.startswith(CARD_PREFIX)]
    return CARD_PROMPT.format(lines=' / '.join(mine)) if mine else ''


VIEW_ROLES = ('ผู้อ่าน', 'แขก')  # the pick list's role words (src/core/config.ts roles) of those who cannot add


def projects(data_dir):
    """[(slug, name, can add)] from the map cached for a folder bound to nothing (spec X40 A1b C1): the pick list's
    ` · <role>`, or a one-project map's `capture: off` (a viewer's or guest's)."""
    option = os.environ.get('CLAUDE_PLUGIN_OPTION_PROJECT', '').strip()
    try:
        lines = (Path(data_dir) / f'map-{option or "default"}.txt').read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    m = re.match(r'# แผนที่ context-sync: (.+) \(([a-z0-9_-]+)\)$', lines[0]) if lines else None
    if m:
        return [(m.group(2), m.group(1).strip(), 'capture: off' not in lines)]
    return [(x.group(1), x.group(2).strip(), x.group(3) not in VIEW_ROLES)
            for x in (re.match(r'- ([a-z0-9_-]+): (.*?)(?: · ([^·]+))?$', l) for l in lines[1:]) if x]


def members(data_dir):
    """The user's projects as [(slug, name)] (see projects): a project joined since that map was fetched shows
    from the next session on."""
    return [(p, n) for p, n, _ in projects(data_dir)]


class hub_state:
    """hub.json, {hub root: {slug: 'on' | 'off' | 'asked'}}, read and written under one lock."""

    def __init__(self, data_dir, root):
        self.path, self.root = Path(data_dir) / 'hub.json', root

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = open(self.path.with_suffix('.lock'), 'w')
        ctx_auth.lock_file(self.lock)
        self.all = read_json(self.path, {})
        self.projects = dict(self.all.get(self.root) or {})
        return self

    def __exit__(self, *exc):
        if not exc[0] and self.projects != (self.all.get(self.root) or {}):
            write(self.path, json.dumps({**self.all, self.root: self.projects}, ensure_ascii=False))
        self.lock.close()



def hub_on(data_dir, root):
    with hub_state(data_dir, root) as h:
        return [p for p, v in h.projects.items() if v == 'on'][:HUB_MAX_PROJECTS]


def cache_map(path, body):
    """Keep a map for later: without the lines acted on once (the news, the catch-up, the setup line; spec X38 A B,
    X40 C3), as session-start-map.sh keeps its cache, which it shows again when a fetch fails."""
    path.parent.mkdir(parents=True, exist_ok=True)
    once = ('มีอะไรใหม่ (', 'ตั้งแต่ครั้งก่อน:', 'ตั้งค่า:')
    write(path, ''.join(l for l in body.splitlines(keepends=True) if not l.startswith(once)))


def get_map(project, seconds=CALL_SECONDS):
    """(status, map text) from the server; status 0 is no answer or not logged in. None is the map of a folder bound
    to nothing: the user's only project, or the list to pick from (a project may be named `default`)."""
    try:
        token = ctx_auth.access_token()
    except Exception:  # a keychain or lock that fails: as for a network failure
        return 0, ''
    if not token:
        return 0, ''
    # quiet=1: kept, never shown, so it must not use up the map's once-only release notices (spec X38 B).
    query = 'quiet=1' if project is None else f'project={urllib.parse.quote(project)}&quiet=1'
    req = urllib.request.Request(f'{server()}/map?{query}', headers={'Authorization': f'Bearer {token}', 'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=seconds) as r:
            body = r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ''
    except (OSError, ValueError):
        return 0, ''
    # A captive portal or proxy can answer 200 with its own page: only a body that starts like a map is one.
    return (200, body) if body.startswith('# แผนที่ context-sync') else (0, '')


def fetch_map(data_dir, project):
    """Fetch a project's map for the gate's `about:` line when the cached one is missing or old. A failure keeps
    what is there: the gate then has the project's name, or its slug."""
    f = Path(data_dir) / f'map-{project}.txt'
    if f.exists() and time.time() - f.stat().st_mtime < MAP_FRESH_HOURS * 3600:
        return
    status, body = get_map(project)
    if status == 200:
        cache_map(f, body)


def gate(data_dir, project, transcript, start, end):
    """The session gate (spec X30): ('ON' | 'MIXED' | 'OFF', reason), or (None, why it failed)."""
    text = conversation(transcript, start, end, user_only=True)[0]
    if not text and start > 0:
        # Nothing typed since the last read (a second compaction while the AI worked on its own): the
        # session so far says whose work it is.
        text = conversation(transcript, 0, end, user_only=True)[0]
    if not text:
        return 'OFF', 'no message from the user'
    if len(text) > GATE_CHARS:
        text = text[:GATE_CHARS // 2] + '\n\n[...]\n\n' + text[-(GATE_CHARS // 2):]
    out, why = ask(GATE_PROMPT.format(p=project, profile=about(data_dir, project)), text)
    if out is None:
        return None, why
    lines = out.strip().splitlines() or ['']
    # Only the word the line starts with: "None of this is…" or "OFF, not MIXED" must not read as ON or MIXED.
    m = re.match(r'\W*(ON|MIXED|OFF)\b', lines[0].strip().upper())
    return (m.group(1), ' '.join(lines[1:2]).strip()[:200]) if m else (None, f'gate answered {lines[0][:80]!r}')


def skipped(data_dir, sid, project, reason):
    """Remember a session the gate kept out, for the queue list; keeps the last SKIPPED_KEEP."""
    f = Path(data_dir) / 'skipped.jsonl'
    old = f.read_text(encoding='utf-8').splitlines() if f.exists() else []
    line = json.dumps({'session_id': sid, 'project': project, 'at': int(time.time()), 'reason': reason}, ensure_ascii=False)
    write(f, '\n'.join([*old[-(SKIPPED_KEEP - 1):], line]) + '\n')


def run_compact(data_dir, path, job):
    """Items a compact summary named (postcompact) reach the queue only if the gate lets the part of the
    conversation the summary covered through."""
    transcript = Path(job['transcript_path'])
    if held_off(data_dir, job['project']):  # spec X40 D5: the role changed since the job was written
        path.unlink()
        return
    if not transcript.is_file():
        log(data_dir, f'{job["session_id"]}: transcript gone, {len(job["items"])} compact items left out')
        path.unlink()
        return
    verdict, reason = gate(data_dir, job['project'], transcript, job['start'], job['end'])
    if verdict is None:
        failed(data_dir, path, reason)
        return
    if verdict == 'OFF':
        skipped(data_dir, job['session_id'], job['project'], reason)
    else:
        with Queue(data_dir) as q:
            q.add(job['items'], job['project'], job['folder_id'], job['session_id'], 'postcompact', bool(job.get('server')))
    path.unlink()


def run_job(data_dir, path):
    job = json.loads(path.read_text(encoding='utf-8'))
    if job.get('kind') == 'compact':
        run_compact(data_dir, path, job)
        return
    transcript = Path(job['transcript_path'])
    if not transcript.is_file():
        path.unlink()
        return
    size, still = -1, 0
    for _ in range(30):
        now = transcript.stat().st_size
        still = still + 1 if now == size else 0
        if still >= SETTLE_SECONDS:
            break
        size = now
        time.sleep(1)
    sid = job['session_id']
    with Queue(data_dir) as q:
        start = q.offsets.get(sid, [0])[0]
        noted = [i['title'] for i in q.items if i.get('session_id') == sid]
    if start == NEVER:
        path.unlink()
        return
    if start > transcript.stat().st_size:
        log(data_dir, f'{sid}: transcript is shorter than what was read; reading it from the start')
        start = 0
    text, end, seen = conversation(transcript, start)
    if len(text) < MIN_CHARS:
        if not seen and end - start > 50_000:
            # A long unread part with no words in it: the transcript format may have changed.
            log(data_dir, f'{sid}: {end - start} bytes and no conversation text; not marked as read')
        else:
            with Queue(data_dir) as q:
                q.read_to(sid, end)
        path.unlink()
        return
    if 'projects' in job:
        run_hub(data_dir, path, job, transcript, text, start, end)
        return
    if held_off(data_dir, job['project']):  # spec X40 D5: the role changed since the job was written
        with Queue(data_dir) as q:
            q.read_to(sid, end)
        path.unlink()
        return
    verdict, reason = gate(data_dir, job['project'], transcript, start, end)
    if verdict is None:
        failed(data_dir, path, reason)
        return
    if verdict == 'OFF':
        skipped(data_dir, sid, job['project'], reason)
        with Queue(data_dir) as q:
            q.read_to(sid, end)
        path.unlink()
        return
    prompt = EXTRACT_PROMPT.format(project=job['project']) + card(data_dir, job['project']) + (ALREADY_NOTED.format(titles='; '.join(noted)) if noted else '')
    out, reason = ask(prompt, text[-MAX_CHARS:])
    if out is None:
        failed(data_dir, path, reason)
        return
    with Queue(data_dir) as q:
        dropped = []
        q.add(items(out.splitlines(), job['project'], stop=False, dropped=dropped), job['project'], job['folder_id'], sid, 'stop',
              bool(job.get('server')))
        if dropped:
            log(data_dir, f'{sid}: left out {len(dropped)} lines named as another project ({", ".join(sorted(set(dropped)))})')
        q.read_to(sid, end)
    path.unlink()


def run_hub(data_dir, path, job, transcript, text, start, end):
    """A hub folder's conversation (X34): the gate and the extractor once per project, with the one-project
    prompts word for word, keeping only the lines that name that project. A line that names no one is dropped
    here (decided 6 Dec 2026): in a hub there is no project it could default to. Nothing is queued until every
    project was read: a failure retries the whole job."""
    sid, found, counts = job['session_id'], {}, []
    with Queue(data_dir) as q:
        noted = [(i['project'], i['title']) for i in q.items if i.get('session_id') == sid]
    for p in job['projects'][:HUB_MAX_PROJECTS]:
        fetch_map(data_dir, p)
        if held_off(data_dir, p):  # spec X40 D5, read from the map just fetched
            counts.append(f'{p} capture off')
            continue
        verdict, reason = gate(data_dir, p, transcript, start, end)
        if verdict is None:
            failed(data_dir, path, f'{p}: {reason}')
            return
        if verdict == 'OFF':
            skipped(data_dir, sid, p, reason)
            counts.append(f'{p} OFF')
            continue
        mine = [t for q_, t in noted if q_ == p]
        out, reason = ask(EXTRACT_PROMPT.format(project=p) + card(data_dir, p) + (ALREADY_NOTED.format(titles='; '.join(mine)) if mine else ''),
                          text[-MAX_CHARS:])
        if out is None:
            failed(data_dir, path, f'{p}: {reason}')
            return
        found[p] = [i for i in items(out.splitlines(), p, stop=False) if not i.get('unsure')]
        counts.append(f'{p} {verdict} {len(found[p])}')
    # The same facts queued for two projects is the error measured most: the project with the most lines keeps
    # them, a tie keeps none.
    full = {p: v for p, v in found.items() if v}
    if len(full) > 1:
        top = max(map(len, full.values()))
        keep = [p for p, v in full.items() if len(v) == top]
        log(data_dir, f'{sid}: hub, lines for {len(full)} projects; kept {keep[0] if len(keep) == 1 else "none (a tie)"}')
        full = {keep[0]: full[keep[0]]} if len(keep) == 1 else {}
    log(data_dir, f'{sid}: hub {"; ".join(counts) or "no project"}')
    with Queue(data_dir) as q:
        for p, v in full.items():
            q.add(v, p, None, sid, job.get('source', 'stop'), bool(job.get('server')))
        q.read_to(sid, end)
    path.unlink()


def print_results(data_dir, projects):
    """Tell the AI how the last file uploads for these projects went, once: they are taken out of results.jsonl."""
    results = Path(data_dir) / 'results.jsonl'
    if not results.exists():
        return
    mine = []
    with results_lock(data_dir):
        rest = []
        for line in results.read_text(encoding='utf-8').splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            (mine if r.get('project') in projects else rest).append(r)
        if mine:
            write(results, ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rest))
    if mine:
        print(RESULTS_LINE.format(lines=' · '.join(
            f'{r["title"]} {SENT if r["ok"] else NOT_SENT}{": " + r["note"] if r["note"] else ""}' for r in mine)))


def local_items(q):
    """What waits on this computer for the user's answer: not the entries for the server's queue (spec X40 D6 D7)."""
    return [i for i in q.items if i.get('queue') != 'server']


def print_server_queue(data_dir, projects):
    """Spec X40 D2: entries the server has not taken for over a day, and those given up on, said once."""
    day = time.time() - 86400
    path = Path(data_dir) / 'lost.json'
    with Queue(data_dir) as q:
        stuck = [i for i in q.items if i.get('queue') == 'server' and not i.get('synced') and i['project'] in projects and i['at'] < day]
        gone = read_json(path, [])
        mine = [g for g in gone if g.get('project') in projects]
        if mine:
            write(path, json.dumps([g for g in gone if g not in mine], ensure_ascii=False))
    if stuck:
        print(STUCK_LINE.format(n=len(stuck), why=stuck[-1].get('sync_error') or 'not tried yet'))
    if mine:
        print(LOST_LINE.format(n=len(mine), why='; '.join(sorted({g['why'] for g in mine}))))


def print_pending(waiting):
    if waiting:
        kinds = {}
        for i in waiting:
            kinds[i['type']] = kinds.get(i['type'], 0) + 1
        print(PENDING_LINE.format(n=len(waiting), kinds=', '.join(f'{k} {v}' for k, v in kinds.items())))


def hub_job(data_dir, hub, hook):
    """A job for the worker: this session's transcript, read from where it was left, for the hub's projects."""
    sid, transcript = hook.get('session_id'), hook.get('transcript_path')
    on = hub_on(data_dir, hub['root'])
    if not plain(sid) or not transcript or not os.path.isfile(transcript):
        return
    if not hub['extract'] or not on:
        # Held while no project was read here: never read later, when one is.
        with Queue(data_dir) as q:
            q.read_to(sid, whole_lines(transcript))
        return
    todo = Path(data_dir) / 'todo'
    todo.mkdir(parents=True, exist_ok=True)
    write(todo / f'{sid}-{time.time_ns()}.json', json.dumps({'session_id': sid, 'transcript_path': transcript, 'projects': on,
                                                            'server': not hub.get('local')}))
    start_extractor(data_dir)


# A path in a tool's input or output: from the start of a word, or the whole of a quoted one (names with spaces).
PATH_WORD = re.compile(r"(?<![\w./~-])(~?/[^\s'\"`<>|;()]+)")
PATH_QUOTED = re.compile(r"[\"'](~?/[^\"'\n]+)[\"']")


WRITE_TOOLS = ('Write', 'Edit', 'MultiEdit')


def stamp(d):
    try:
        return datetime.fromisoformat(d['timestamp'].replace('Z', '+00:00')).timestamp()
    except (KeyError, AttributeError, ValueError):
        return None


def session_files(transcript):
    """(time of the session's first message, every path its tools wrote, or named in a Bash command or any tool's
    output). A document a script made through Bash is seen only in the command or its output (measured on 100
    sessions, 7 Dec 2026)."""
    start, paths = None, set()
    with open(transcript, encoding='utf-8', errors='replace') as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            t = stamp(d)
            if start is None and t is not None:
                start = t
            content = (d.get('message') or {}).get('content') if isinstance(d.get('message'), dict) else None
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                text = ''
                if b.get('type') == 'tool_use':
                    i = b.get('input') or {}
                    if not isinstance(i, dict):
                        continue
                    if b.get('name') in WRITE_TOOLS and isinstance(i.get('file_path'), str):
                        paths.add(i['file_path'])
                    text = i.get('command') if isinstance(i.get('command'), str) else ''
                elif b.get('type') == 'tool_result':
                    c = b.get('content')
                    text = c if isinstance(c, str) else ' '.join(x.get('text', '') for x in c if isinstance(x, dict)) if isinstance(c, list) else ''
                for rx in (PATH_WORD, PATH_QUOTED):
                    paths.update(m.rstrip('.,:') for m in rx.findall(text))
    return start, paths


def map_root(data_dir, project):
    """The project's root folder id, from its cached map (the line put_item's folder_id is named on)."""
    f = Path(data_dir) / f'map-{project}.txt'
    m = re.search(r'^โฟลเดอร์ราก \(.*\): (\S+)$', f.read_text(encoding='utf-8'), re.M) if f.exists() else None
    return m.group(1) if m else None


def hub_files(data_dir, job):
    """Queue the files a hub session made or changed (PR 3.2), each for the project its folder is named after: a
    folder in its path is the slug of a project read in this hub, the deepest one if several are. Nothing else is
    offered (decided 7 Dec 2026): the hub holds personal notes and other clients' work beside the projects'."""
    root, transcript = job['root'], job['transcript_path']
    on = hub_on(data_dir, root)
    if not on or not os.path.isfile(transcript):
        return 0
    start, paths = session_files(transcript)
    found = {}
    for raw in paths:
        # Not realpath: a folder inside the hub may be a link to cloud storage, and its files are the work (review round 2).
        path = os.path.normpath(os.path.expanduser(raw))
        rel = os.path.relpath(path, root)
        parts = rel.split(os.sep)
        if rel.startswith('..') or any(x.startswith('.') or x in SKIP_DIRS for x in parts[:-1]) \
                or parts[-1].startswith(('.', '~$')) or not parts[-1].lower().endswith(FILE_TYPES):
            continue
        hits = [n for n, x in enumerate(parts[:-1]) if x in on]
        if not hits or any((Path(root, *parts[:n]) / BIND_FILE).exists() for n in range(1, len(parts))):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        if start is None or st.st_mtime < start - 60 or not 0 < st.st_size <= MAX_FILE_BYTES:
            continue
        # Titled by the path below the hub, as a bound folder's files are below their root: two files of one
        # project in different places (two folders holding the same tree) never become one attachment.
        found[path] = (st.st_mtime, parts[hits[-1]], '/'.join(parts), st.st_size)
    newest = sorted(found.items(), key=lambda x: -x[1][0])
    if len(newest) > MAX_FILES_PER_SCAN:
        log(data_dir, f'hub files {job["session_id"]}: {len(newest)} files, queued the newest {MAX_FILES_PER_SCAN}')
    newest = newest[:MAX_FILES_PER_SCAN]
    # The maps first, outside the queue's lock: a fetch may wait on the server.
    roots = {}
    for p in {v[1] for _, v in newest}:
        fetch_map(data_dir, p)
        roots[p] = None if held_off(data_dir, p) else map_root(data_dir, p)  # spec X40 D5: no folder, not queued
    sent = read_json(Path(data_dir) / 'files.json', {})
    added = 0
    with Queue(data_dir) as q:
        for path, (_, project, title, size) in newest:
            folder = roots[project]
            if not folder:
                log(data_dir, f'hub files: no root folder known for {project}; {title} not queued')
                continue
            try:
                digest = sha256(path)
            except OSError as e:
                log(data_dir, f'hub files: {title} not read ({type(e).__name__})')
                continue
            if sent.get(f'{folder}\n{title}', {}).get('sha256') == digest:
                continue
            rel = f'{Path(root).name}/{title}'
            added += q.add_file({'path': path, 'title': title, 'size': size, 'sha256': digest, 'rel_path': rel}, project, folder,
                                server=bool(job.get('server')))
    return added


def hub_start(data_dir, hub, hook, capture):
    """Session start in a hub: which projects are read, the ones not asked about yet, and what waits."""
    known = members(data_dir)
    with hub_state(data_dir, hub['root']) as h:
        new = [(p, n) for p, n in known if p not in h.projects]
        for p, _ in new:
            h.projects[p] = 'asked'
        on = [p for p, v in h.projects.items() if v == 'on'][:HUB_MAX_PROJECTS]
        off = [p for p, v in h.projects.items() if v == 'off']
    print(HUB_LINE.format(on=', '.join(on) or 'none yet', off=', '.join(off) or 'none'))
    if not capture:
        print(OFF_LINE)
    if new:
        print(HUB_ASK_LINE.format(names=', '.join(f'`{p}` ({n})' for p, n in new)))
    print_results(data_dir, set(on))
    with Queue(data_dir) as q:
        print_pending([i for i in local_items(q) if i['project'] in on and i.get('session_id') != hook.get('session_id')])
    print_server_queue(data_dir, set(on))


def never_bound(here):
    """The home folder, one above it, or a drive's root: a binding there would cover every folder under it."""
    home = Path.home().resolve()
    return here == home or here in home.parents or here == Path(here.anchor)


def mark_offered(data_dir, here):
    f = Path(data_dir) / 'offered.json'
    offered = read_json(f, [])
    if str(here) not in offered:
        f.parent.mkdir(parents=True, exist_ok=True)
        write(f, json.dumps([*offered, str(here)][-500:], ensure_ascii=False))


def command(data_dir, here, cmd):
    """The command the AI runs, in full: it knows neither this Python (often no `python3` on Windows) nor these paths."""
    return f'"{sys.executable}" "{os.path.abspath(__file__)}" {cmd} "{data_dir}" "{here}"'


def offer_bind(data_dir, hook, capture):
    """Spec X40 C1: at the first message in a folder set up for nothing, for someone who can add to a project, offer
    once to bind it. Not at session start: the map hook runs beside this one, so its map is not cached yet."""
    here = Path(hook.get('cwd') or os.getcwd()).resolve()
    if not capture or never_bound(here) or str(here) in read_json(Path(data_dir) / 'offered.json', []):
        return
    # Spec X40 C1: fetched only when there is no map yet (the map hook keeps it fresh), and briefly: this hook runs
    # on every message and has 10 seconds.
    which = os.environ.get('CLAUDE_PLUGIN_OPTION_PROJECT', '').strip() or 'default'
    f = Path(data_dir) / f'map-{which}.txt'
    if not f.exists():
        status, body = get_map(None if which == 'default' else which, seconds=3)
        if status == 200:
            cache_map(f, body)
    mine = [(p, n) for p, n, writes in projects(data_dir) if writes]
    if not mine:
        return  # not marked: asked once they are in a project they can add to
    mark_offered(data_dir, here)
    print(BIND_OFFER_LINE.format(root=here, names=', '.join(f'`{p}` ({n})' for p, n in mine), cmd=command(data_dir, here, 'bind')))


def set_bind(root, keys, drop):
    """Write .ctxsync.yml keeping the lines it already has (an `extract: off`, a comment): only `keys` change."""
    f = Path(root) / BIND_FILE
    try:
        lines = f.read_text(encoding='utf-8-sig').splitlines()
    except OSError:
        lines = []
    out, seen = [], set()
    for line in lines:
        key, sep, _ = line.partition(':')
        key = key.strip()
        if sep and key in drop:
            continue
        if sep and key in keys:
            if key not in seen:
                out.append(f'{key}: {keys[key]}')
                seen.add(key)
            continue
        out.append(line)
    write(f, '\n'.join(out + [f'{k}: {v}' for k, v in keys.items() if k not in seen]) + '\n')


def run_bind(data_dir, args):
    """Spec X40 C2: `bind <data dir> <folder> (<slug> [folder_id] | --hub | --none) [--local]`. Exit 1 with the reason
    when it refuses, so the AI says why."""
    def refused(why):
        print(f'context-sync bind: {BIND_REFUSED[why]}')
        return 1
    rest = [a for a in args[1:] if a != '--local']
    if not args or not rest:
        return refused('usage')
    here, local = Path(args[0]).expanduser().resolve(), '--local' in args
    if never_bound(here):
        return refused('home')
    if rest[0] == '--none':
        mark_offered(data_dir, here)
        print(NOT_BOUND_LINE)
        return 0
    queue = {'queue': 'local'} if local else {}
    if rest[0] == '--hub':
        set_bind(here, {'hub': 'true', **queue}, drop=('project', 'folder_id'))
        mark_offered(data_dir, here)
        print(HUB_NEW_LINE.format(root=here))
        return 0
    slug = rest[0]
    if not ctx_auth.access_token():
        return refused('login')
    status, text = get_map(slug)
    if status == 401:
        return refused('login')
    if status in (403, 404):
        return refused('member')
    if status != 200:
        return refused('offline')
    # The server also finds a project by another spelling or an alias: the file and every hook use its own slug.
    m = re.match(r'# แผนที่ context-sync: .+ \(([a-z0-9_-]+)\)$', text.splitlines()[0])
    slug = m.group(1) if m else slug
    cache_map(Path(data_dir) / f'map-{slug}.txt', text)  # read by held_off and map_root
    folder_id = rest[1] if len(rest) > 1 else map_root(data_dir, slug)
    if not folder_id:
        return refused('root')
    set_bind(here, {'project': slug, 'folder_id': folder_id, **queue}, drop=('hub',))
    mark_offered(data_dir, here)
    bound = binding(here)
    scan(data_dir, bound, queue=False)  # files from before the binding are not queued (they may be imported below)
    print(BOUND_NEW_LINE.format(root=here, project=slug, where=(BOUND_LOCAL if bound['local'] else BOUND_SERVER).format(project=slug)))
    lines = text.splitlines()
    setup = [l for l in lines if l.startswith('ตั้งค่า:')]
    if setup:
        print(SETUP_ASK_LINE.format(line=setup[0]))
    # Spec X40 C4: the files already here, offered once, for one project the user can add to.
    files = sorted(folder_files(data_dir, str(here)), reverse=True)[:MAX_FILES_PER_SCAN] if 'capture: off' not in lines else []
    if files:
        write(Path(data_dir) / 'import.json', json.dumps({'root': str(here), 'project': slug, 'folder_id': folder_id,
                                                           'at': int(time.time()), 'files': [p for _, p, _ in files]}, ensure_ascii=False))
        print(IMPORT_ASK_LINE.format(cmd=command(data_dir, here, 'import'), n=len(files)))
        for n, (_, path, size) in enumerate(files, 1):
            print(f'{n}. {os.path.relpath(path, here)} ({max(1, round(size / 1024))} KB)')
    return 0


def run_import(data_dir, args):
    """Spec X40 C4: `import <data dir> <folder> <numbers… | all>`: the chosen files of the list bind gave go up through
    the upload worker (converted, scanned for secrets), not through the queue: the user chose them in the chat."""
    def refused(why):
        print(f'context-sync import: {BIND_REFUSED[why]}')
        return 1
    here = Path(args[0]).expanduser().resolve() if args else None
    job = read_json(Path(data_dir) / 'import.json', {})
    if not here or job.get('root') != str(here) or time.time() - job.get('at', 0) > 86400:
        return refused('import')
    files, words = job['files'], ' '.join(args[1:]).lower()
    if 'all' in words or 'ทั้งหมด' in words:
        chosen = files
    else:
        nums = [int(n) for n in re.findall(r'\d+', words)]
        if not nums or any(not 1 <= n <= len(files) for n in nums):
            return refused('picks')
        chosen = [files[n - 1] for n in dict.fromkeys(nums)]
    uploads = Path(data_dir) / 'uploads'
    uploads.mkdir(parents=True, exist_ok=True)
    for path in chosen:
        name = hashlib.sha256(path.encode()).hexdigest()[:12]
        write(uploads / f'import-{name}.json', json.dumps({'path': path, 'title': os.path.relpath(path, here),
                                                            'folder_id': job['folder_id'], 'project': job['project']}, ensure_ascii=False))
    (Path(data_dir) / 'import.json').unlink()
    detach('upload', data_dir)
    print(IMPORT_LINE.format(n=len(chosen)))
    return 0


def main(cmd, data_dir, session, stdin):
    if not data_dir:
        return
    hook = json.loads(stdin.read() or '{}') if cmd not in ('list', 'extract', 'scan', 'upload', 'hubfiles', 'sync') else {}
    bound = binding(hook.get('cwd') or os.getcwd())
    # A hub folder takes its own paths below; everything written for one bound project stays as it was.
    hub = bound if bound and bound.get('hub') else None
    if hub:
        bound = None
    # The capture option (X25). Claude Code passes it only once the user has set it (measured: unset
    # means no variable at all, whatever the manifest's default), so only an explicit false turns it off.
    capture = os.environ.get('CLAUDE_PLUGIN_OPTION_CAPTURE', '').strip().lower() != 'false'
    # Spec X40 D5: a project whose map says `capture: off` is held as the option holds it, without saying the option is off.
    held = bool(bound) and held_off(data_dir, bound['project'])
    capture = capture and not held
    server = not (bound or hub or {}).get('local')

    if cmd == 'precompact':
        if bound and capture:
            with Queue(data_dir) as q:
                noted = [i['title'] for i in q.items if i.get('session_id') == hook.get('session_id')]
            # The extractor may have read this conversation already, if the session was resumed.
            print(INSTRUCTION.format(project=bound['project']) + (ALREADY_NOTED.format(titles='; '.join(noted)) if noted else ''))

    elif cmd == 'postcompact':
        if hub and capture:
            # The compact prompt is written for one project: here the worker reads the part not read yet from the
            # transcript instead, once per project, as at the session's end.
            hub_job(data_dir, hub, hook)
            return
        if not bound or not capture:
            return
        dropped = []
        found = parse(hook.get('compact_summary') or '', bound['project'], dropped)
        transcript, sid = hook.get('transcript_path'), hook.get('session_id')
        if not transcript or not os.path.isfile(transcript) or not plain(sid):
            return  # nothing to gate the items against, so none reach the queue
        end = whole_lines(transcript)
        with Queue(data_dir) as q:
            start = q.offsets.get(sid, [0])[0]
            if dropped:  # inside: the queue makes the data folder
                log(data_dir, f'{sid}: compact summary, left out {len(dropped)} lines named as another project ({", ".join(sorted(set(dropped)))})')
            # What the summary covered is not sent to the extractor again when the session ends.
            q.read_to(sid, end)
        if found and start != NEVER:
            # The gate needs a claude call, too slow for the hook: the worker runs it, then queues the items.
            todo = Path(data_dir) / 'todo'
            todo.mkdir(parents=True, exist_ok=True)
            write(todo / f'{sid}-{time.time_ns()}.json', json.dumps({
                'kind': 'compact', 'session_id': sid, 'transcript_path': transcript, 'project': bound['project'],
                'folder_id': bound['folder_id'], 'start': max(0, start), 'end': end, 'items': found, 'server': server}))
            start_extractor(data_dir)

    elif cmd == 'sessionend':
        sid, transcript = hook.get('session_id'), hook.get('transcript_path')
        if hub:
            if capture:
                hub_job(data_dir, hub, hook)
                if plain(sid) and transcript:
                    jobs = Path(data_dir) / 'hubfiles'
                    jobs.mkdir(parents=True, exist_ok=True)
                    write(jobs / f'{sid}.json', json.dumps({'session_id': sid, 'transcript_path': transcript, 'root': hub['root'],
                                                             'server': server}))
                    detach('hubfiles', data_dir)
            elif plain(sid):
                with Queue(data_dir) as q:
                    q.never(sid)
            return
        if not capture:
            if bound:
                scan(data_dir, bound, queue=False)
                if hook.get('session_id'):
                    with Queue(data_dir) as q:
                        q.never(hook['session_id'])
            return
        if bound:
            detach('scan', data_dir, hook.get('cwd') or os.getcwd())
        if not bound or not bound['extract'] or not plain(sid) or not transcript:
            return
        todo = Path(data_dir) / 'todo'
        todo.mkdir(parents=True, exist_ok=True)
        # One file per ending: a session resumed and ended again while its last job runs gets a new job.
        write(todo / f'{sid}-{time.time_ns()}.json', json.dumps({'session_id': sid, 'transcript_path': transcript,
                                               'project': bound['project'], 'folder_id': bound['folder_id'], 'server': server}))
        start_extractor(data_dir)

    elif cmd == 'bound':
        # For the map hook: the project this session's folder is bound to, or nothing.
        if bound:
            print(bound['project'])

    elif cmd == 'extract':
        extract(data_dir)
        sync(data_dir)  # what the extractor just noted goes to the server's queue now, not at the next session

    elif cmd == 'scan':
        # Detached from SessionEnd, with the session's folder as the third argument.
        found = binding(session) if session else None
        if found and not found.get('hub') and not held_off(data_dir, found['project']):
            scan(data_dir, found)
        sync(data_dir)

    elif cmd == 'upload':
        extract(data_dir, 'uploads', run_upload)

    elif cmd == 'sync':
        sync(data_dir)

    elif cmd == 'hubfiles':
        # Detached from a hub's SessionEnd: one job per session, taken out once its files are queued.
        for f in sorted((Path(data_dir) / 'hubfiles').glob('*.json')):
            try:
                hub_files(data_dir, json.loads(f.read_text(encoding='utf-8')))
            except Exception as e:  # one bad job must not hold the ones after it
                log(data_dir, f'hub files {f.name}: {type(e).__name__}: {e}')
            f.unlink(missing_ok=True)
        sync(data_dir)

    elif cmd == 'sessionstart':
        if bound and capture:
            scan(data_dir, bound)
            if bound['extract']:
                sweep(data_dir, {'project': bound['project'], 'folder_id': bound['folder_id'], 'server': server}, hook)
        elif hub and capture and hub['extract'] and hub_on(data_dir, hub['root']):
            sweep(data_dir, {'projects': hub_on(data_dir, hub['root']), 'server': server}, hook)
        elif hub and not capture and hook.get('session_id'):
            with Queue(data_dir) as q:
                q.never(hook['session_id'])
        elif bound:
            # Held with capture off: nothing from this time is offered or read once it is back on.
            scan(data_dir, bound, queue=False)
            if hook.get('session_id'):
                with Queue(data_dir) as q:
                    q.never(hook['session_id'])
        # Jobs a closed laptop or a failed run left behind, from any folder. Uploads the user chose go on
        # whatever the option says; extraction waits until it is turned back on.
        if capture and any((Path(data_dir) / 'todo').glob('*.json')):
            start_extractor(data_dir)
        if any((Path(data_dir) / 'uploads').glob('*.json')):
            detach('upload', data_dir)
        # Spec X40 D2 D4: what waits for the server's queue, and the files approved since. Not waited for.
        if (bound or hub) and server:
            detach('sync', data_dir)
        if hub:
            hub_start(data_dir, hub, hook, capture)
            return
        if not bound:
            return
        print(BOUND_LINE.format(**{k: bound[k] for k in ('project', 'folder_id')}))
        if not capture and not held:
            print(OFF_LINE)
        print_results(data_dir, {bound['project']})
        with Queue(data_dir) as q:
            mine = [i for i in local_items(q) if i['project'] == bound['project'] and i.get('session_id') != hook.get('session_id')]
        print_pending(mine)
        print_server_queue(data_dir, {bound['project']})

    elif cmd == 'list':
        if hub:
            on = hub_on(data_dir, hub['root'])
            with Queue(data_dir) as q:
                mine = [i for p in on for i in local_items(q) if i['project'] == p]
            if server:
                for p in on:
                    print(SERVER_QUEUE_LINE.format(project=p))
            if not mine:
                print(LIST_HUB_EMPTY.format(on=', '.join(on) or LIST_HUB_NONE))
                return
            print(LIST_HUB_HEAD.format(n=len(mine)))
            for n, i in enumerate(mine, 1):
                if n == 1 or i['project'] != mine[n - 2]['project']:
                    print(f'-> {i["project"]}')
                print(f'{n}. [file] {i["title"]} ({i["body"]})' if i['type'] == 'file' else f'{n}. [{i["type"]}] {i["title"]}: {i["body"]}')
            path = shown_path(data_dir, session)
            if path:
                path.parent.mkdir(parents=True, exist_ok=True)
                write(path, json.dumps({'at': int(time.time()), 'hub': hub['root'], 'ids': [i['id'] for i in mine]}))
            return
        if not bound:
            print(LIST_UNBOUND.format(bind=BIND_FILE))
            return
        if server:
            print(SERVER_QUEUE_LINE.format(project=bound['project']))
        with Queue(data_dir) as q:
            mine = [i for i in local_items(q) if i['project'] == bound['project']]
        skip = Path(data_dir) / 'skipped.jsonl'
        recent = [x for x in map(json.loads, skip.read_text(encoding='utf-8').splitlines() if skip.exists() else [])
                  if x.get('project') == bound['project'] and x.get('at', 0) > time.time() - SKIPPED_SHOW_DAYS * 86400]
        if recent:
            print(LIST_SKIPPED.format(days=SKIPPED_SHOW_DAYS, n=len(recent), project=bound['project']))
            if recent[-1]['reason']:
                print(LIST_SKIPPED_REASON.format(reason=recent[-1]['reason']))
        if not mine:
            print(LIST_EMPTY.format(project=bound['project']))
            return
        print(LIST_HEAD.format(project=bound['project'], n=len(mine)))
        for n, i in enumerate(mine, 1):
            print(f'{n}. [file] {i["title"]} ({i["body"]})' if i['type'] == 'file' else f'{n}. [{i["type"]}] {i["title"]}: {i["body"]}'
                  + (LIST_UNSURE.format(project=bound['project']) if i.get('unsure') else ''))
        path = shown_path(data_dir, session)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            write(path, json.dumps({'at': int(time.time()), 'project': bound['project'], 'ids': [i['id'] for i in mine]}))

    elif cmd == 'prompt':
        if not bound and not hub:
            offer_bind(data_dir, hook, capture)
        if hub and keep_answer(data_dir, hub, ' '.join((hook.get('prompt') or '').split())):
            return
        path = shown_path(data_dir, hook.get('session_id'))
        if not path or not path.exists():
            return
        shown = json.loads(path.read_text(encoding='utf-8'))
        mine = shown.get('hub') == hub['root'] if hub else bound and shown.get('project') == bound['project']
        if not mine or time.time() - shown.get('at', 0) > ANSWER_MINUTES * 60:
            path.unlink()
            return
        got = answer(' '.join((hook.get('prompt') or '').split()), len(shown['ids']))
        if got is None:
            # Not a form the hook reads: the list stands for one more message, the answer typed again, and the
            # AI is told which words to suggest. It never sends on its own reading. After that the list goes,
            # so a later "ไม่ต้อง" said to something else cannot drop the queue.
            if shown.get('hinted'):
                path.unlink()
            else:
                write(path, json.dumps({**shown, 'hinted': True}))
                print(UNREAD_LINE)
            return
        chosen, elsewhere = got
        if shown.get('hinted') and not chosen:
            # The message after an unreadable one may answer what the AI asked in between: it only sends.
            path.unlink()
            return
        path.unlink()
        if bound and elsewhere == bound['project'].lower():
            elsewhere = None
        send_ids = {shown['ids'][n - 1] for n in chosen}
        with Queue(data_dir) as q:
            send = [i for i in q.items if i['id'] in send_ids]
            # To another project, only what was named moves; the rest of the list stays for later.
            dropped = 0 if elsewhere else q.finish(set(shown['ids']) - send_ids)
        files = [i for i in send if i['type'] == 'file']
        send = [i for i in send if i['type'] != 'file']
        # A file stays with the project it was queued for; naming that same project sends it.
        held = [i for i in files if elsewhere and i['project'].lower() != elsewhere]
        if held:
            print(FILES_ELSEWHERE_LINE.format(n=len(held)))
            files = [i for i in files if i not in held]
        if send and elsewhere:
            send = [{**i, 'project': elsewhere, 'folder_id': None} for i in send]
        if files:
            uploads = Path(data_dir) / 'uploads'
            uploads.mkdir(parents=True, exist_ok=True)
            for i in files:
                write(uploads / f'{i["id"]}.json', json.dumps({k: i[k] for k in ('path', 'title', 'folder_id', 'project')}, ensure_ascii=False))
            with Queue(data_dir) as q:
                q.finish({i['id'] for i in files})
            detach('upload', data_dir)
            print(FILES_LINE.format(n=len(files)))
        if not send and not files and not elsewhere:
            print(NONE_LINE.format(dropped=dropped))
        if send:
            print(SEND_LINE.format(dropped=dropped, n=len(send), json=json.dumps(
                [{k: i[k] for k in ('project', 'session_id', 'source', 'folder_id', 'type', 'title', 'body') if k in i
                  and (k != 'project' or not i['folder_id'])} for i in send], ensure_ascii=False)))

    elif cmd == 'posttool':
        if (hook.get('tool_name') or '').endswith('__review_queue'):
            # Spec X40 D4: a file approved in the chat goes up now; the worker asks the server what was approved.
            detach('sync', data_dir)
            return
        if not bound and not hub:
            return
        try:
            text = ''.join(b.get('text', '') for b in hook.get('tool_response') or [] if isinstance(b, dict))
            results = json.loads(text)['data']['results']
        except (ValueError, KeyError, TypeError):
            return
        items = (hook.get('tool_input') or {}).get('items') or []
        done = set()
        for r in results:
            i = r.get('index')
            if isinstance(i, int) and 0 <= i < len(items) and (r.get('ok') or r.get('error') in DONE_RESULTS):
                fm = items[i].get('frontmatter') if isinstance(items[i], dict) else None
                if isinstance(fm, dict) and isinstance(fm.get('type'), str) and isinstance(fm.get('title'), str):
                    done.add(item_id(bound['project'], fm['type'], fm['title']) if bound else (fm['type'], fm['title'].strip().lower()))
        if hub and done:
            # A hub's items go to their own projects' roots: matched by type and title among the projects read here.
            # Known gap: two of those projects with the same queued type and title both leave on one send.
            on = set(hub_on(data_dir, hub['root']))
            with Queue(data_dir) as q:
                done = {i['id'] for i in q.items if i['project'] in on and (i['type'], i['title'].strip().lower()) in done}
        if done:
            with Queue(data_dir) as q:
                q.finish(done)


def keep_answer(data_dir, hub, text):
    """`เก็บ acme`, `ไม่เก็บ docs`, `เก็บทั้งหมด`: which projects a hub is read for. True when it was one."""
    m = re.fullmatch(HUB_KEEP, re.sub(POLITE + '$', '', text.lower()))
    if not m:
        return False
    known = [p for p, _ in members(data_dir)]
    with hub_state(data_dir, hub['root']) as h:
        names = [*{*known, *h.projects}] if m.group(2) in ('ทั้งหมด', 'all') else [m.group(2)]
        if not all(n in known or n in h.projects for n in names):
            return False  # not a project of theirs: some other sentence
        for n in names:
            h.projects[n] = 'off' if m.group(1) else 'on'
    print(HUB_SET_LINE.format(state='not read' if m.group(1) else 'read', th_state='ไม่ถูกอ่าน' if m.group(1) else 'ถูกอ่าน',
                              names=', '.join(sorted(names))))
    return True


def plain_answer(text, count):
    """The plain words of an answer (PICK, NUMBER_WORDS, EVERY, AND) as the numbered form. The `ไป <project>` /
    `to <project>` at the end is left as typed, so a slug holding "and" or "first" is not read as a number."""
    to = re.search(r'\s*(?:ไป(?:ที่)?\s*|(?<![a-z])to\s+)[a-z][a-z0-9_-]*$', text)
    head, tail = (text[:to.start()], to.group()) if to else (text, '')
    head = head.translate(str.maketrans('๐๑๒๓๔๕๖๗๘๙', '0123456789'))
    head = re.sub(EVERY, 'หมด', head)
    word = lambda w: count if w in LAST_WORDS else NUMBER_WORDS.get(w) or int(w)
    words = '|'.join((*LAST_WORDS, *NUMBER_WORDS))
    head = re.sub(r'ข้อ\s*(?:ที่)?\s*หนึ่ง', ' 1 ', head)  # ข้อหนึ่ง is the first; อันหนึ่ง is "one of them"
    head = re.sub(PICK + f'({words}|\\d+)', lambda m: f' {word(m.group(1))} ', head)
    english = '|'.join(w for w in (*LAST_WORDS, *NUMBER_WORDS) if w.isascii())
    head = re.sub(rf'(?<![a-z])the\s+({english})(?:\s+one)?(?![a-z])', lambda m: f' {word(m.group(1))} ', head)
    while (m := re.search(rf'(?<=\d)\s+and\s+(?:the\s+)?({english})(?:\s+one)?(?![a-z])', head)):  # `the first and third`
        head = head[:m.start()] + f', {word(m.group(1))} ' + head[m.end():]
    head = re.sub(rf'(?<=\d)\s*{AND}\s*(?=\d)', ',', head)
    head = re.sub(r'(?:(?<=\d)|(?<=หมด))\s*(?:พอ|แค่นั้น|แค่นี้)\s*$', '', head.strip())  # ส่งทุกอันพอ is ส่งหมด
    return ' '.join(head.split()) + tail


def answer(text, count):
    """(numbers chosen, 1-based; another project's slug or None) for an answer to the list; ([], None) for
    none; None when it is not such an answer."""
    text = re.sub(POLITE + '$', '', plain_answer(re.sub(POLITE + '$', '', text.lower()), count))
    if re.fullmatch(NONE, text):
        return [], None
    if re.fullmatch(ALL, text):
        return list(range(1, count + 1)), None
    but = re.fullmatch(ALL_BUT, text)
    m = but or re.fullmatch(SOME, text)
    if not m:
        return None
    nums = {int(x) for x in re.findall(r'\d+', m.group(1))}
    if not nums or any(n < 1 or n > count for n in nums):
        return None
    if but:
        return [n for n in range(1, count + 1) if n not in nums], None
    return sorted(nums), m.group(2)


if __name__ == '__main__':
    try:
        args = sys.argv[1:] + ['', '', '']
        if args[0] in ('bind', 'import') and args[1]:
            # Run by the AI, not a hook: it fails with its reason and exit 1, so the AI tells the user.
            Path(args[1]).mkdir(parents=True, exist_ok=True)
            # Not through run.sh, so not under its PYTHONUTF8: Thai on a cp1252 or cp874 console must still print, and
            # the upload worker and converter started from here get it as a hook-run one does.
            os.environ['PYTHONUTF8'] = '1'
            for stream in (sys.stdout, sys.stderr):
                stream.reconfigure(encoding='utf-8', errors='backslashreplace')
            sys.exit((run_bind if args[0] == 'bind' else run_import)(args[1], sys.argv[3:]))
        main(args[0], args[1], args[2], sys.stdin)
    except Exception as e:  # a hook must never break the session; the reason goes to stderr
        print(f'context-sync capture: {type(e).__name__}: {e}', file=sys.stderr)
        if sys.argv[1:2] in (['bind'], ['import']):
            sys.exit(1)
