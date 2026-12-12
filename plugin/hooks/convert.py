#!/usr/bin/env python3
"""A file in a bound folder as Markdown, for search on the server (spec F3, X24).

MarkItDown runs through `uvx` at a pinned version, so nothing is installed into the user's Python; the
first run downloads it into uv's cache (about 12 seconds, measured 5 Dec 2026), later runs take about
half a second. Then the defects measured on 0.1.10 are repaired:

  - a DOCX table without header styling comes out with an empty header row and its real header as
    the first body row: the empty row is dropped
  - `|` inside a DOCX cell is not escaped, so the row gets an extra cell: it is escaped in the
    document before conversion, the one place it can still be told apart from a cell border
  - XLSX and PPTX chart cells say `NaN` for empty and `3.0` for 3
  - in a Thai PDF, a tone mark or an upper or lower vowel is put after a line break, away from its
    letter (330 times in one real file), so a search for the word does not find it

No converter, or an empty result (a PDF of scanned pages), gives None: the original is still uploaded.

  convert.py <file>   print the Markdown (for trying it by hand)
  convert.py repair   repair Markdown read from stdin (for the tests)
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

MARKITDOWN = 'markitdown[docx,pptx,xlsx,pdf]==0.1.10'
CONVERT_SECONDS = 180
MAX_BYTES = 500 * 1024  # the server's limit for converted text
AS_TEXT = ('.md', '.csv', '.txt')

THAI_MARK = '[ัิ-ฺ็-๎]'
ROW = re.compile(r'^\|.*\|$')
EMPTY_ROW = re.compile(r'^\|(\s*\|)+$')
SEPARATOR = re.compile(r'^\|(\s*:?-+:?\s*\|)+$')


def repair(md, ext=''):
    md = re.sub(r'\s+(?=' + THAI_MARK + ')', '', md)
    numbers = ext in ('.xlsx', '.pptx')  # where NaN and 3.0 come from; a Word table's "2.0" is text
    lines = md.split('\n')
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        starts = i == 0 or not ROW.match(lines[i - 1].strip())
        if starts and EMPTY_ROW.match(line.strip()) and i + 2 < len(lines) and SEPARATOR.match(lines[i + 1].strip()) \
                and ROW.match(lines[i + 2].strip()):
            # The header is the first body row: put it above the separator, and drop the empty one.
            out += [cells(lines[i + 2]) if numbers else lines[i + 2], lines[i + 1]]
            i += 3
            continue
        out.append(cells(line) if numbers and ROW.match(line.strip()) else line)
        i += 1
    return '\n'.join(out)


def cells(row):
    row = re.sub(r'(?<=\|) NaN (?=\|)', '  ', row)
    return re.sub(r'(?<=\| )(-?\d+)\.0(?= \|)', r'\1', row)


def escaped_docx(path, folder):
    """A copy of the document with `|` escaped in its text, so a cell keeps it as text."""
    copy = os.path.join(folder, 'in.docx')
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(copy, 'w', zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == 'word/document.xml':
                # In table cells only: elsewhere a | is plain text and must stay searchable as it is.
                data = re.sub(rb'<w:tc[ >].*?</w:tc>', lambda c: re.sub(
                    rb'(<w:t(?:\s[^>]*)?>)([^<]*)(</w:t>)',
                    lambda m: m.group(1) + m.group(2).replace(b'|', b'\\|') + m.group(3), c.group(0)), data, flags=re.S)
            dst.writestr(info, data)
    return copy


def to_markdown(path):
    """(markdown or None, a note for the user or '')."""
    path = os.path.abspath(path)  # MarkItDown runs in a temporary folder
    ext = os.path.splitext(path)[1].lower()
    if ext in AS_TEXT:
        with open(path, encoding='utf-8', errors='replace') as f:
            return cut(f.read())
    tool = shutil.which('uvx')
    if not tool:
        return None, 'uv is not installed, so it was not converted: its text is not searchable'
    with tempfile.TemporaryDirectory() as folder:
        try:
            src = escaped_docx(path, folder) if ext == '.docx' else path
            r = subprocess.run([tool, '-q', '--from', MARKITDOWN, 'markitdown', src], capture_output=True, text=True,
                               # No console window from the detached upload worker on Windows (spec X40 E5).
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                               encoding='utf-8', errors='replace', timeout=CONVERT_SECONDS, cwd=folder)
        except Exception as e:  # whatever fails here, the original still goes up
            return None, f'conversion failed ({type(e).__name__}): its text is not searchable'
    if r.returncode != 0:
        return None, 'conversion failed: its text is not searchable'
    md = repair(r.stdout, ext).strip()
    if not md:
        return None, 'no text in the file (a scan?): its text is not searchable'
    return cut(md)


def cut(md):
    data = md.encode()
    if len(data) <= MAX_BYTES:
        return md, ''
    return data[:MAX_BYTES].decode(errors='ignore'), 'longer than 500KB: only its start is searchable'


if __name__ == '__main__':
    if sys.argv[1:2] == ['repair']:
        sys.stdout.write(repair(sys.stdin.read(), *sys.argv[2:3]))
    elif len(sys.argv) == 2:
        md, note = to_markdown(sys.argv[1])
        print(md or '', note, sep='\n' if md else '')
