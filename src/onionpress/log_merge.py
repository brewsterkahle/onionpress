# SPDX-License-Identifier: AGPL-3.0-or-later
"""One view of every OnionPress log on the host.

Each process keeps its own file (two processes never write one
RotatingLog): the daemon's `logs/onionpress-*.log`, the launcher's flat
`onionpress.log` (every start's steps and ERRORs, Colima's own output),
the menubar's `logs/menubar-*.log` or the tray's `tray.log`, and on a Mac
the app entry script's `logs/launcher-*.log` (the MenubarApp's stdout and
stderr too). A reason was therefore often in a file other than the one a
person looked at or sent: a failed start's ERROR is the launcher's, the
"start failed" line the menubar's.

`MergedTail` reads them as one log: every line tagged with its source,
ordered by its timestamp (a line without one belongs to the stamped line
before it in the same file: a traceback, Colima's output). It writes
nothing. `onionpress logs --all`, the menubar's View Logs and the tray's
log viewer all show it. Stdlib only.
"""

import heapq
import os
import re

from .log_rotation import extract_log_type

# "[2026-12-11 18:30:19] ..." (RotatingLog, the launchers) and
# "2026-12-11 18:30:19 INFO ..." (the tray's logging.Formatter): local
# time in all of them, so the text compares as time.
_STAMP = re.compile(r"^\[?(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")

TAG_WIDTH = 8


def sources(data_dir, os_name):
    """[(tag, kind, where)]: kind "rotating" (where: the log type under
    logs/) or "file" (where: a path). The order breaks a tie between two
    lines of one second."""
    found = [
        ("daemon", "rotating", "onionpress"),
        ("launcher", "file", os.path.join(data_dir, "onionpress.log")),
    ]
    if os_name == "linux":
        found.append(("tray", "file", os.path.join(data_dir, "tray.log")))
    else:
        found.append(("menubar", "rotating", "menubar"))
        found.append(("app", "rotating", "launcher"))
    return found


def _rotating_files(logs_dir, log_type):
    """A log type's uncompressed files, oldest first."""
    try:
        names = [n for n in os.listdir(logs_dir)
                 if n.endswith(".log") and extract_log_type(n) == log_type
                 and n != "launcher.log"]
    except OSError:
        return []
    return [os.path.join(logs_dir, n) for n in sorted(names)]


def _read_from(path, offset):
    """(the whole lines after *offset*, the new offset). A line still
    being written (no newline yet) is left for the next read."""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if size < offset:        # truncated or replaced
                offset = 0
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n") + 1
    text = data[:end].decode("utf-8", errors="replace")
    return text.splitlines(), offset + end


class _Source:
    def __init__(self, tag, kind, where, logs_dir):
        self.tag, self.kind, self.where, self.logs_dir = tag, kind, where, logs_dir
        self.path = ""
        self.offset = 0
        self.stamp = ""

    def _files(self):
        if self.kind == "rotating":
            return _rotating_files(self.logs_dir, self.where)
        return [self.where] if os.path.exists(self.where) else []

    def _entries(self, lines):
        prefix = f"{self.tag:<{TAG_WIDTH}}| "
        out = []
        for line in lines:
            m = _STAMP.match(line)
            if m:
                self.stamp = m.group(1)
            out.append((self.stamp, prefix + line))
        return out

    def initial(self, lines):
        """The last *lines* entries (all for lines <= 0), from as many of
        the newest files as that takes; later reads start at the end."""
        files = self._files()
        taken = []
        for path in reversed(files):
            got, end = _read_from(path, 0)
            if path == files[-1]:
                self.path, self.offset = path, end
            taken = got + taken
            if 0 < lines <= len(taken):
                break
        if lines > 0:
            taken = taken[-lines:]
        self.stamp = ""
        return self._entries(taken)

    def new(self):
        """What was written since the last read, a rolled-over file's
        last lines first."""
        files = self._files()
        if not files:
            return []
        lines = []
        if self.path != files[-1]:
            if self.path in files:
                lines, _ = _read_from(self.path, self.offset)
                later = files[files.index(self.path) + 1:-1]
            else:
                later = []
            for path in later:
                lines += _read_from(path, 0)[0]
            self.path, self.offset = files[-1], 0
        got, self.offset = _read_from(self.path, self.offset)
        return self._entries(lines + got)


class MergedTail:
    """The merged log of one data dir: `initial(lines)` once, then
    `poll()` for what was written since. Both return text ("" for
    nothing), each line `<tag>   | <the line as its file has it>`."""

    def __init__(self, data_dir, os_name):
        logs_dir = os.path.join(data_dir, "logs")
        self._sources = [_Source(tag, kind, where, logs_dir)
                         for tag, kind, where in sources(data_dir, os_name)]

    @staticmethod
    def _text(per_source, lines=0):
        # heapq.merge keeps each file's own order whatever its stamps say.
        merged = [line for _stamp, line in
                  heapq.merge(*per_source, key=lambda entry: entry[0])]
        if lines > 0:
            merged = merged[-lines:]
        return "".join(f"{line}\n" for line in merged)

    def initial(self, lines=500):
        return self._text([s.initial(lines) for s in self._sources], lines)

    def poll(self):
        return self._text([s.new() for s in self._sources])
