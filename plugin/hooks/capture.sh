#!/bin/sh
# Runs capture.py, or nothing when there is no real python3. On a Mac without the Command Line Tools,
# /usr/bin/python3 is a stub that opens an install dialog, and this runs on every prompt.
py=$(command -v python3) || exit 0
if [ "$py" = /usr/bin/python3 ] && [ "$(uname)" = Darwin ] && ! xcode-select -p >/dev/null 2>&1; then exit 0; fi
exec "$py" "$(dirname "$0")/capture.py" "$@"
