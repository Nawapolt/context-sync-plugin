#!/bin/sh
# Spec X40 E2: hooks and commands run the plugin's Python through here, trying each name by running it (a Mac stub, a
# Windows Store alias fail), with UTF-8 pipes (Windows cp874 broke Thai). run.sh capture|auth|convert|check ARGS...
# No usable Python: a hook does nothing; `check` and what a person ran say how to get one, exit 1 (E7c).
task=$1; shift
for c in python3 python 'py -3'; do
  command -v ${c%% *} >/dev/null || continue
  [ "$c" = python3 ] && [ "$(command -v python3)" = /usr/bin/python3 ] && [ "$(uname)" = Darwin ] && ! xcode-select -p >/dev/null 2>&1 && continue
  $c -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1 || continue
  [ "$task" = check ] && exit 0; [ "$task" = auth ] && task=ctx_auth
  PYTHONUTF8=1 exec $c "$(dirname "$0")/$task.py" "$@"
done
case $(uname) in Darwin) h='xcode-select --install' ;; MINGW*|MSYS*|CYGWIN*) h='winget install Python.Python.3.13' ;; *) h='install python3' ;; esac
case "$task $1" in check*|'auth login'|'auth logout'|'auth guide'|'capture list') echo "context-sync needs Python on this computer ($h). Tell the user. Speak to the user in their own language."; exit 1 ;; esac
