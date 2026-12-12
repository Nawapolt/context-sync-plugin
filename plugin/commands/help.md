---
description: How context-sync works (ช่วยด้วย, help, context-sync ใช้ยังไง)
allowed-tools: Bash(sh "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" auth guide)
---
Run this command with the Bash tool and wait for it to finish:

sh "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" auth guide

If it printed the guide, say it to the user word for word, in the language it is written in, keeping its numbered steps. If it printed one line telling you what to say, say that instead. Add nothing of your own before or after it except, if the user asked about one thing in particular, one line pointing at the step that answers it. Never print, ask for, or store a token yourself.
