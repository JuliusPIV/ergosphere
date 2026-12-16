#!/usr/bin/env python3
# Copyright (C) 2026 Julius Perkins
# Licensed under the GNU Affero General Public License v3.0 only.
# SPDX-License-Identifier: AGPL-3.0-only
"""Browser terminal over an interactive grok TUI.

/ is the session list. /chat is one xterm on a PTY. The PTY stays up when
the socket closes so a second window can attach to the same grok process.
Bytes both ways are a WebSocket. There is no grok agent serve child.
"""

import argparse
import atexit
import base64
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import hmac
import html
import ipaddress
import json
import os
import pty
import queue
import re
import secrets
import select
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import uuid
import fcntl
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
try:
    import tomllib
except ImportError:  # Python < 3.11: saved defaults unknown, flags passed as picked.
    tomllib = None
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# GitHub builds release archives with `git archive`, which fills this in from
# .gitattributes export-subst (e.g. "v0.1.3"). A git checkout keeps the literal
# placeholder and reports "dev", as does an archive where describe found no tag
# (it expands to ""). No hand-edited version, so a release can't drift.
_ARCHIVE_DESCRIBE = "$Format:%(describe:tags=true,match=v[0-9]*)$"
VERSION = _ARCHIVE_DESCRIBE.lstrip("v") if _ARCHIVE_DESCRIBE[:1] not in ("", "$") else "dev"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9241
SESSION_CAP = 50
OLDER_WINDOW = 20
OLDER_STEP = 50
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FRAME_MAX = 4 * 1024 * 1024
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
EFFORT_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
# grok models rows are "* id (default)" or "- id". Efforts are whatever
# level words that row actually prints. No efforts means the /effort four.
DEFAULT_EFFORTS = ("low", "medium", "high", "xhigh")
_MODEL_ROW_RE = re.compile(r"^[ \t]*([*-])[ \t]+(\S+)[ \t]*(.*)$")
_LISTED_EFFORT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(minimal|xhigh|medium|none|high|low|max)(?![A-Za-z0-9_-])"
)
# \Z, not $: $ also matches before a trailing newline.
SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
# Session directory names are 8-4-4-4-12 hexadecimal digits.
SID_TOKEN_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)
VENDOR_FILES = {
    "/vendor/xterm.js": ("xterm.js", "text/javascript; charset=utf-8"),
    "/vendor/xterm.css": ("xterm.css", "text/css; charset=utf-8"),
    "/vendor/addon-fit.js": ("addon-fit.js", "text/javascript; charset=utf-8"),
}

# One live grok per CLI session id. Closing a browser socket does not remove it.
LIVE = {}
LIVE_LOCK = threading.Lock()
# Session ids whose grok is being spawned, with LIVE_LOCK released: a cwd on a
# hung mount must not block every other launch. Guarded by LIVE_LOCK.
STARTING = set()
STOP = threading.Event()
# Set by the SIGTERM/SIGINT handler, which does nothing else (#132). The
# handler runs in the main thread wherever that thread was, maybe holding
# LIVE_LOCK; a handler that took a lock could wait on itself forever. The
# serve loop turns this flag into STOP and the stop.
STOP_SIGNALED = False
# Set once a restart is accepted. No new grok starts after that.
RESTART = threading.Event()
SCREEN_CAP = 2 * 1024 * 1024
FRAME_CHUNK = 64 * 1024
# Output queued for one /term client that is not reading. Past this the client
# is dropped: the page reconnects and resyncs from the replay (SCREEN_CAP).
CLIENT_QUEUE_CAP = 2 * SCREEN_CAP
# A stalled sessions folder keeps a summary scan forever. Four are enough for
# normal concurrent exits; later page loads detect sessions whose scan skipped.
SUMMARY_SCAN_THREADS = 4
summary_scan_slots = threading.BoundedSemaphore(SUMMARY_SCAN_THREADS)
# grok coalesces SIGWINCH. Two resizes closer than this read as one, and the
# same final size does not repaint.
REPAINT_PAUSE = 0.25
# Where grok's BROWSER helper (--open-link) posts a clicked link (#34). Set by
# serve() once listening. None: grok gets no BROWSER, as in tests.
LINK_URL = None
LINK_MAX = 2048
# Closer opens than this from one session are dropped.
LINK_PAUSE = 0.5
# xterm.js 5.5.0 applies these DEC private modes and then sends the drag to
# the PTY. grok treats that as its own copy. Drop set and reset so the
# browser keeps the selection. 1004 and 2004 stay. A click that never
# changes cell is synthesized later as the SGR press and release xterm
# would have sent. Tracking stays off.
MOUSE_DEC_MODES = frozenset((1000, 1002, 1003, 1005, 1006, 1015))
# Once the replay buffer is trimmed, the head that set these modes is gone.
# Without them a reattached xterm draws on the main screen, shows the cursor,
# and pastes without bracketing, so a multi-line paste submits line by line.
# 1049 first: switching screens resets the cursor and must lead.
REPLAY_DEC_MODES = (1049, 25, 1004, 2004)
DEC_MODE_RE = re.compile(rb"\x1b\[\?([0-9;]+)([hl])")
# grok wraps every frame in synchronized output. A trim that starts here
# never begins inside an escape sequence.
FRAME_START = b"\x1b[?2026h"


def strip_mouse_tracking(data, hold=b""):
    """Remove DEC mouse-tracking set/reset. hold is an unfinished ESC [ ? prefix."""
    raw = hold + (data or b"")
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] != 0x1B:
            out.append(raw[i])
            i += 1
            continue
        if i + 2 >= n or raw[i + 1] != 0x5B or raw[i + 2] != 0x3F:
            if n - i < 3 and raw[i:i + 2] in (b"\x1b", b"\x1b["):
                return bytes(out), raw[i:]
            out.append(raw[i])
            i += 1
            continue
        j = i + 3
        params = []
        cur = None
        final = None
        while j < n:
            b = raw[j]
            if 48 <= b <= 57:
                if cur is None:
                    cur = 0
                cur = cur * 10 + (b - 48)
                if cur > 9999:
                    cur = None
                    break
                j += 1
                continue
            if b == 0x3B and cur is not None:
                params.append(cur)
                cur = None
                j += 1
                continue
            if b in (0x68, 0x6C) and cur is not None:
                params.append(cur)
                final = b
                j += 1
            break
        if final is None:
            tail = raw[i + 3:]
            if j >= n and (n - i) <= 48 and all(c in b"0123456789;" for c in tail):
                return bytes(out), raw[i:]
            out.append(raw[i])
            i += 1
            continue
        kept = [p for p in params if p not in MOUSE_DEC_MODES]
        if kept:
            body = b";".join(str(p).encode("ascii") for p in kept)
            out.extend(b"\x1b[?" + body + bytes((final,)))
        i = j
    return bytes(out), b""


def agents_root():
    raw = os.environ.get("GROK_AGENTS_DIR") or os.path.expanduser("~/.grok/agents")
    return Path(raw).expanduser().resolve()


def sessions_root():
    return Path(os.path.expanduser("~/.grok/sessions"))


def frontmatter_name(path):
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    try:
        end = lines[1:].index("---") + 1
    except ValueError:
        return None
    name = None
    for line in lines[1:end]:
        if not line.startswith("name:"):
            continue
        value = line[5:].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1].strip()
        name = value
    if not name or not NAME_RE.match(name):
        return None
    return name


def list_agents():
    root = agents_root()
    found = {}
    if not root.is_dir():
        return []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        # Direct child only. A symlink stays a child; its target may be outside.
        if entry.parent.resolve() != root or not entry.is_file():
            continue
        name = frontmatter_name(entry)
        if not name:
            continue
        found.setdefault(name, []).append(entry)
    names = []
    for name in sorted(found):
        if len(found[name]) != 1:
            continue
        names.append(name)
    return names


def iter_summary_paths():
    root = sessions_root()
    try:
        groups = list(os.scandir(root))
    except OSError:
        return
    for group in groups:
        if not group.is_dir(follow_symlinks=False):
            continue
        try:
            kids = list(os.scandir(group.path))
        except OSError:
            continue
        for kid in kids:
            if not kid.is_dir(follow_symlinks=False):
                continue
            summary = os.path.join(kid.path, "summary.json")
            if os.path.isfile(summary):
                yield summary


def _summary_str(data, key):
    value = data.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return ""


def read_summary(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    info = data.get("info") if isinstance(data.get("info"), dict) else {}
    sid = info.get("id") or Path(path).parent.name
    if not isinstance(sid, str) or not SID_RE.match(sid):
        return None
    # /rename stores the manual name in generated_title and sets
    # title_is_manual. /rename --auto removes both. There is no other
    # text key. A manual name must not fall through to an older summary.
    manual = data.get("title_is_manual") is True
    generated = _summary_str(data, "generated_title")
    if manual:
        title = generated
    else:
        title = (
            generated
            or _summary_str(data, "title")
            or _summary_str(data, "session_summary")
            or _summary_str(data, "last_turn_summary")
        )
    title = " ".join(title.split())[:180]
    cwd = info.get("cwd") if isinstance(info.get("cwd"), str) else ""
    model = data.get("current_model_id") if isinstance(data.get("current_model_id"), str) else ""
    updated = data.get("updated_at") if isinstance(data.get("updated_at"), str) else ""
    return {
        "id": sid,
        "title": title,
        "cwd": cwd,
        "model": model,
        "updated": updated,
    }


def load_sessions(limit=SESSION_CAP):
    rows = []
    total = 0
    for path in iter_summary_paths():
        total += 1
        row = read_summary(path)
        if row:
            rows.append(row)
    rows.sort(key=lambda row: row["updated"], reverse=True)
    if limit is not None:
        rows = rows[:limit]
    return total, rows


def find_session(sid):
    # The same id can sit in more than one group, and a group may hold an
    # incomplete folder with no summary.json. Keep going until one has a summary,
    # or load_sessions would list a session that resume then reports as unknown.
    for folder in _session_dirs_for(sid):
        row = read_summary(os.path.join(folder, "summary.json"))
        if row and row["id"] == sid:
            return row
    return None


def summary_state(sid):
    # "missing": the sessions folder was listed and no group has this
    # session's summary.json, so grok never saved it (#44).  "found": a
    # summary.json is there (readable or not).  "error": the lookup failed,
    # which proves nothing: callers keep Resume instead of saying unsaved.
    if not isinstance(sid, str) or not SID_RE.match(sid):
        return "missing"
    try:
        groups = list(os.scandir(sessions_root()))
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "error"
    for group in groups:
        try:
            if not group.is_dir(follow_symlinks=False):
                continue
            os.stat(os.path.join(group.path, sid, "summary.json"))
        except FileNotFoundError:
            continue
        except OSError:
            return "error"
        return "found"
    return "missing"


def session_dir_for(sid):
    return next(_session_dirs_for(sid), None)


def _session_dirs_for(sid):
    if not isinstance(sid, str) or not SID_RE.match(sid):
        return
    # Every session path is built from this folder. realpath + startswith is
    # the guard: a session folder that is a symlink out of the root is refused.
    root = os.path.realpath(sessions_root())
    try:
        groups = list(os.scandir(root))
    except OSError:
        return
    for group in groups:
        if not group.is_dir(follow_symlinks=False):
            continue
        path = os.path.realpath(os.path.join(group.path, sid))
        if not path.startswith(root + os.sep):
            continue
        if os.path.isdir(path):
            yield path


def session_updates_path(sid):
    folder = session_dir_for(sid)
    if not folder:
        return None
    path = os.path.join(folder, "updates.jsonl")
    if os.path.isfile(path):
        return path
    return None


BUTTON_LABEL = "Quit that CLI and resume here"
ORPHAN_BUTTON_LABEL = "Quit that grok and resume here"
TAKEOVER_LABEL = "Take over here"


def read_proc_cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % int(pid), "rb") as handle:
            return handle.read()
    except (OSError, ValueError):
        return b""


def grok_cmdline(raw):
    args = [part for part in raw.split(b"\0") if part]
    if not args:
        return False
    return os.path.basename(args[0]) == b"grok"


def cmdline_contains_sid(raw, sid):
    # NUL-separated argv, not open files. A path only in /proc/pid/fd does not count.
    # Whole argv element only: a substring would match an unrelated path.
    # grok also takes the id attached: --resume=<id> and -r<id>.
    if not raw or not isinstance(sid, str) or not sid:
        return False
    want = sid.encode("ascii")
    forms = (want, b"--resume=" + want, b"-r" + want)
    return any(part in forms for part in raw.split(b"\0"))


def proc_stat_int(pid, index):
    """Integer field after comm in /proc/<pid>/stat: 1 ppid, 3 session, 4 tty_nr.

    comm can contain spaces and parentheses, so split after the last ')'.
    """
    try:
        raw = open("/proc/%s/stat" % int(pid), "rb").read()
    except (OSError, ValueError):
        return None
    cut = raw.rfind(b")")
    if cut < 0:
        return None
    fields = raw[cut + 2:].split()
    if len(fields) <= index:
        return None
    try:
        return int(fields[index])
    except ValueError:
        return None


def proc_stat_ppid(pid):
    """ppid from /proc/<pid>/stat."""
    return proc_stat_int(pid, 1)


def is_ergosphere_server(pid):
    """True for a python process whose argv runs a script named ergosphere.py."""
    args = [part for part in read_proc_cmdline(pid).split(b"\0") if part]
    if len(args) < 2 or not os.path.basename(args[0]).startswith(b"python"):
        return False
    return any(os.path.basename(arg) == b"ergosphere.py" for arg in args[1:])


def is_orphan_grok(pid):
    """True for a session leader with no controlling terminal.

    That is how a grok looks after the Ergosphere server that started it
    was killed (start_new_session; the PTY is only its stdio). So does a
    `setsid grok` or a grok run by a service: this does not tell them
    apart. A grok typed in a shell has the shell's terminal and is not a
    session leader: the shell is.
    """
    return proc_stat_int(pid, 3) == int(pid) and proc_stat_int(pid, 4) == 0


def proc_ancestors(pid):
    """Parent pids from /proc/<pid>/stat, nearest first, up to init. Bounded."""
    seen = {pid}
    for _ in range(64):
        pid = proc_stat_ppid(pid)
        if pid is None or pid <= 0 or pid in seen:
            return
        yield pid
        seen.add(pid)


def holder_kind(pid):
    """web, orphan or cli for a grok that holds a session: the name it is shown under.

    web: the nearest grok-or-server ancestor is a python process running
    ergosphere.py, so another Ergosphere server runs it. A grok met first
    means a grok session started this one (from its shell, or directly):
    that is named a CLI, even when an Ergosphere server is further up. A
    wrapper on PATH can fork, so the real grok's parent is the shell, not
    the server.
    orphan: no grok or server above it, and it is a session leader with no
    controlling terminal (is_orphan_grok): there is no terminal to quit it in.
    """
    for ppid in proc_ancestors(pid):
        if is_ergosphere_server(ppid):
            return "web"
        if grok_cmdline(read_proc_cmdline(ppid)):
            return "cli"
    return "orphan" if is_orphan_grok(pid) else "cli"


def under_server(pid):
    """True when any ancestor is an Ergosphere server, however far up.

    Such a grok is part of a web session (the session's own grok, or one
    started inside it) and is never quit from another page.
    """
    return any(is_ergosphere_server(ppid) for ppid in proc_ancestors(pid))


def holder_can_quit(holder):
    return bool(
        isinstance(holder, dict)
        and holder.get("via") == "cmdline"
        and not under_server(holder["pid"])
    )


def holder_server(holder):
    """pid of the other Ergosphere server whose own grok holds the session, or None.

    Only a cmdline holder of kind web: its nearest grok-or-server ancestor
    is an ergosphere.py that is not this process. A grok started from a web
    session's shell is a CLI (a grok is met first) and gets None.
    """
    if not isinstance(holder, dict) or holder.get("via") != "cmdline" or holder.get("kind") != "web":
        return None
    for ppid in proc_ancestors(holder["pid"]):
        if is_ergosphere_server(ppid):
            return None if ppid == os.getpid() else ppid
        if grok_cmdline(read_proc_cmdline(ppid)):
            return None
    return None


def _proc_net_addr(text, v6):
    # The kernel prints the address as 32-bit words in host order (%08X each);
    # packing them little-endian gives the bytes in network order.
    words = [int(text[i:i + 8], 16) for i in range(0, len(text), 8)]
    raw = struct.pack("<%dI" % len(words), *words)
    return str(ipaddress.IPv6Address(raw) if v6 else ipaddress.IPv4Address(raw))


def server_address(spid):
    """{host, port, tls} the Ergosphere server spid listens on, or None.

    Its listening TCP socket: socket inodes from /proc/<spid>/fd matched
    against LISTEN rows of /proc/net/tcp and tcp6. TLS is on only through
    --tls-cert on its command line.
    """
    inodes = set()
    fd_dir = "/proc/%d/fd" % spid
    try:
        names = os.listdir(fd_dir)
    except OSError:
        return None
    for name in names:
        try:
            target = os.readlink(os.path.join(fd_dir, name))
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            inodes.add(target[8:-1])
    if not inodes:
        return None
    args = read_proc_cmdline(spid).split(b"\0")
    tls = any(arg == b"--tls-cert" or arg.startswith(b"--tls-cert=") for arg in args)
    for path, v6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
        try:
            with open(path) as fh:
                rows = fh.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) < 10 or fields[3] != "0A" or fields[9] not in inodes:
                continue
            addr, _sep, port = fields[1].rpartition(":")
            try:
                return {"host": _proc_net_addr(addr, v6), "port": int(port, 16), "tls": tls}
            except ValueError:
                continue
    return None


def host_port(host, port):
    return ("[%s]:%s" if ":" in host else "%s:%s") % (host, port)


def held_server(holder):
    """What the page shows for another server's grok: {pid, host, port, tls}, or None.

    host and port are None when its listening socket was not found.
    """
    spid = holder_server(holder)
    if spid is None:
        return None
    out = {"pid": spid, "host": None, "port": None, "tls": False}
    out.update(server_address(spid) or {})
    return out


def holder_button(holder):
    if isinstance(holder, dict) and holder.get("kind") == "orphan":
        return ORPHAN_BUTTON_LABEL
    return BUTTON_LABEL


def holder_state(holder):
    """M1 state name for a session another grok holds."""
    if holder.get("kind") == "cli":
        return "held-by-cli"
    return "held-by-other-server"


class ProcScan:
    """One pass over /proc, shared by every session a list render looks at.

    cmd: pid -> argv bytes, ppids: pid -> ppid, groks: sorted pids whose
    argv[0] is grok (not this process). own and fd targets are filled on
    first use. A single-session lookup builds its own.
    """

    def __init__(self):
        self.cmd = {}
        self.ppids = {}
        try:
            names = os.listdir("/proc")
        except OSError:
            names = []
        me = os.getpid()
        for name in names:
            if not name.isdigit():
                continue
            pid = int(name)
            ppid = proc_stat_ppid(pid)
            if ppid is None:
                continue
            self.ppids[pid] = ppid
            self.cmd[pid] = read_proc_cmdline(pid)
        self.groks = sorted(
            pid for pid, raw in self.cmd.items()
            if pid != me and raw and grok_cmdline(raw)
        )
        self._own = None
        self._fds = {}

    def cmdline(self, pid):
        raw = self.cmd.get(pid)
        return read_proc_cmdline(pid) if raw is None else raw

    def own(self):
        if self._own is None:
            self._own = own_grok_pids(self)
        return self._own

    def fd_targets(self, pid):
        if pid not in self._fds:
            out = []
            fd_dir = "/proc/%d/fd" % pid
            try:
                names = os.listdir(fd_dir)
            except OSError:
                names = []
            for name in names:
                try:
                    out.append((int(name), os.readlink(os.path.join(fd_dir, name))))
                except (OSError, ValueError):
                    continue
            out.sort()
            self._fds[pid] = out
        return self._fds[pid]


def own_grok_pids(scan=None):
    """PIDs of the grok terminals this server runs.

    Each tracked child, and when that child is a wrapper, the first grok
    under it. The walk stops at any grok and at any ergosphere.py server:
    a grok or an Ergosphere started from a web session's shell holds its
    own session, and Resume must still see it.
    """
    with LIVE_LOCK:
        roots = []
        for live in LIVE.values():
            proc = getattr(live, "proc", None)
            if proc is not None and proc.pid:
                roots.append(proc.pid)
    own = set(roots)
    if not roots:
        return own
    if scan is None:
        scan = ProcScan()
    children = {}
    for child, parent in scan.ppids.items():
        children.setdefault(parent, []).append(child)
    stack = [root for root in roots if not grok_cmdline(scan.cmdline(root))]
    seen = set()
    while stack and len(seen) < 4096:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        for child in children.get(pid, ()):
            if is_ergosphere_server(child):
                continue
            if grok_cmdline(scan.cmdline(child)):
                own.add(child)
                continue
            stack.append(child)
    return own


def session_holder(sid, scan=None):
    """Grok that already owns this session, or None.

    via=cmdline: the id is on that grok's command line (Ergosphere resume, or
    `grok -r <id>`). via=openfile: a grok has `<session>/` open and the id
    is not on its command line. kind is web, orphan or cli (holder_kind).
    Only a cmdline holder with no Ergosphere server above it may be
    signalled (holder_can_quit). This server's own PTY grok, including a
    wrapper's child, is not a holder. Only a UUID-shaped session id is looked up.
    """
    if not isinstance(sid, str) or not SID_TOKEN_RE.match(sid):
        return None
    marker = "/" + sid + "/"
    if scan is None:
        scan = ProcScan()
    own = scan.own()
    cmdline_pid = None
    file_pid = None
    for pid in scan.groks:
        if pid in own:
            continue
        raw = scan.cmdline(pid)
        if cmdline_contains_sid(raw, sid):
            cmdline_pid = pid
            break
        if file_pid is not None:
            continue
        for _num, target in scan.fd_targets(pid):
            if marker in target:
                file_pid = pid
                break
    if cmdline_pid is not None:
        return {"pid": cmdline_pid, "via": "cmdline", "kind": holder_kind(cmdline_pid)}
    if file_pid is not None:
        return {"pid": file_pid, "via": "openfile", "kind": holder_kind(file_pid)}
    return None


def busy_notice(sid, holder):
    pid = holder["pid"]
    if holder.get("kind") == "orphan" and holder_can_quit(holder):
        return (
            "This session is open in a grok on this machine that has no terminal. "
            "This page checks once a second and offers Resume when it exits. "
            "A button can quit it and open the session here.\n"
            "session id: %s\n"
            "holder pid: %s\n"
            "%s\n"
        ) % (sid, pid, ORPHAN_BUTTON_LABEL)
    server = held_server(holder) if holder.get("kind") == "web" else None
    if server:
        where = "on this machine"
        if server["port"]:
            where = "at %s on this machine" % host_port(server["host"], server["port"])
        return (
            "This session is open in another Ergosphere server %s. "
            "This page cannot attach to that terminal. "
            "Open it there, or take it over here: that quits its grok, which ends "
            "the session on that server and on every device using it there. "
            "Resume is offered here when that grok exits.\n"
            "session id: %s\n"
            "holder pid: %s\n"
            "server pid: %s\n"
        ) % (where, sid, pid, server["pid"])
    if holder.get("kind") == "web":
        return (
            "This session is already open in a web dashboard on this machine. "
            "This page cannot attach to that terminal. "
            "Resume is offered here when that grok exits.\n"
            "session id: %s\n"
            "holder pid: %s\n"
        ) % (sid, pid)
    if holder_can_quit(holder):
        return (
            "This session is open in a Grok CLI on this machine. "
            "This page checks once a second and offers Resume when that CLI exits. "
            "A button can quit that CLI and open the session here.\n"
            "session id: %s\n"
            "holder pid: %s\n"
            "%s\n"
        ) % (sid, pid, BUTTON_LABEL)
    if holder["via"] == "cmdline":
        why = "That CLI was started inside a web dashboard session"
    else:
        why = (
            "The holder was detected from an open file, and its command line "
            "does not contain the session id"
        )
    return (
        "This session is open in a Grok CLI on this machine. "
        "This page checks once a second and offers Resume when that CLI exits. "
        "%s, so this page will not quit it.\n"
        "session id: %s\n"
        "holder pid: %s\n"
    ) % (why, sid, pid)


def pid_gone(pid):
    if not os.path.exists("/proc/%d" % pid):
        return True
    # A zombie still has a /proc entry. Its command line is empty, and the
    # holder scan skips that, so the resume is not blocked.
    return read_proc_cmdline(pid) == b""


def release_holder(sid):
    """SIGTERM a cmdline holder (a CLI or an orphan) and wait until that pid is gone.

    Returns (ok, info). Does not signal a holder with an Ergosphere server
    anywhere above it (under_server: a web session's grok, or a grok
    started inside one), an open-file holder, a non-grok process, or a pid
    whose command line no longer contains the session id.
    """
    holder = session_holder(sid)
    if not holder:
        return False, {"ok": False, "error": "no holder"}
    pid = holder["pid"]
    if pid <= 1 or pid == os.getpid():
        return False, {"ok": False, "error": "refusing that pid", "pid": pid}
    raw = read_proc_cmdline(pid)
    if under_server(pid) and not pid_gone(pid):
        print(
            "take refuse pid=%s sid=%s via=%s under a server" % (pid, sid, holder["via"]),
            flush=True,
        )
        return False, {
            "ok": False,
            "error": "web session is not quit",
            "pid": pid,
            "via": holder["via"],
            "kind": holder["kind"],
        }
    return term_holder(sid, holder, raw)


def open_pidfd(pid):
    """A pidfd for pid, or None where pidfds are unavailable (Python < 3.9, Linux < 5.3).

    Raises ProcessLookupError when pid is gone.
    """
    opener = getattr(os, "pidfd_open", None)
    if opener is None or not hasattr(signal, "pidfd_send_signal"):
        return None
    try:
        return opener(pid)
    except ProcessLookupError:
        raise
    except OSError:
        # ENOSYS on an old kernel, or a seccomp filter: the os.kill path.
        return None


def pidfd_exited(pidfd):
    """True once the process behind pidfd has exited (it polls readable then); never waits."""
    poller = select.poll()
    poller.register(pidfd, select.POLLIN)
    return bool(poller.poll(0))


def term_holder(sid, holder, raw):
    """SIGTERM the holder grok after checking raw (its command line) names sid; wait for exit."""
    pid = holder["pid"]
    if pid_gone(pid):
        return True, {"ok": True, "pid": pid, "already": "gone"}
    if not grok_cmdline(raw) or not cmdline_contains_sid(raw, sid):
        print("take refuse pid=%s sid=%s via=%s" % (pid, sid, holder["via"]), flush=True)
        return False, {
            "ok": False,
            "error": "command line does not contain the session id",
            "pid": pid,
            "via": holder["via"],
        }
    # raw was read earlier, and the pid can be reused since.  A pidfd pins
    # the process: the command line read after it opens is that process's
    # (while it lives), and a signal through it never reaches a new one.
    try:
        pidfd = open_pidfd(pid)
    except ProcessLookupError:
        return True, {"ok": True, "pid": pid, "already": "gone"}
    try:
        again = read_proc_cmdline(pid)
        if not again:
            return True, {"ok": True, "pid": pid, "already": "gone"}
        if not grok_cmdline(again) or not cmdline_contains_sid(again, sid):
            print("take refuse pid=%s sid=%s changed before the signal" % (pid, sid), flush=True)
            return False, {"ok": False, "error": "that grok changed; try again", "pid": pid}
        # A pidfd turns readable once its process exits.  Still unreadable
        # after the re-read: that read was of the pinned grok.  Readable: the
        # checked grok is gone and the read may be of a new grok at the
        # reused pid (#191).  Signal nothing; a grok on sid there now is new.
        if pidfd is not None and pidfd_exited(pidfd):
            now = read_proc_cmdline(pid)
            if grok_cmdline(now) and cmdline_contains_sid(now, sid):
                print("take refuse pid=%s sid=%s relaunched at that pid" % (pid, sid), flush=True)
                return False, {"ok": False, "error": "that grok changed; try again", "pid": pid}
            return True, {"ok": True, "pid": pid, "already": "gone"}
        via = "kill"
        if pidfd is not None:
            try:
                signal.pidfd_send_signal(pidfd, signal.SIGTERM)
                via = "pidfd"
            except OSError as exc:
                # ENOSYS or EPERM here can be a seccomp filter on this one
                # syscall.  os.kill, right after the re-read, then does what
                # main did: it signals, or a holder of another user stays
                # EPERM and is refused below.
                if exc.errno not in (errno.ENOSYS, errno.EPERM):
                    raise
        if via == "kill":
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True, {"ok": True, "pid": pid}
    except (PermissionError, OSError) as exc:
        return False, {"ok": False, "error": "cannot signal that pid: %s" % exc, "pid": pid}
    finally:
        if pidfd is not None:
            os.close(pidfd)
    print("take sigterm pid=%s sid=%s via=%s" % (pid, sid, via), flush=True)
    deadline = time.time() + 12
    while time.time() < deadline:
        if pid_gone(pid) or not cmdline_contains_sid(read_proc_cmdline(pid), sid):
            print("take gone pid=%s sid=%s" % (pid, sid), flush=True)
            return True, {"ok": True, "pid": pid}
        time.sleep(0.1)
    return False, {
        "ok": False,
        "error": "holder still running after SIGTERM",
        "pid": pid,
    }


def take_from_server(sid):
    """Quit another Ergosphere server's own grok on sid (take-over) and wait until it is gone.

    Signals only a cmdline holder whose nearest grok-or-server ancestor is
    another ergosphere.py (holder_server), read twice so a pid reused in
    between is not signalled. Never the other server itself.
    """
    holder = session_holder(sid)
    if not holder:
        return False, {"ok": False, "error": "no holder"}
    pid = holder["pid"]
    spid = holder_server(holder)
    if spid is None or pid <= 1 or pid == os.getpid():
        print("take refuse pid=%s sid=%s kind=%s not another server's grok" % (pid, sid, holder.get("kind")),
              flush=True)
        return False, {"ok": False, "error": "not another Ergosphere server's grok", "pid": pid,
                       "kind": holder.get("kind")}
    raw = read_proc_cmdline(pid)
    if holder_server(holder) != spid:
        return False, {"ok": False, "error": "that grok changed; try again", "pid": pid}
    print("take over pid=%s sid=%s from server pid=%s" % (pid, sid, spid), flush=True)
    return term_holder(sid, holder, raw)


def apply_session_update(state, upd, owner):
    """Fold one updates.jsonl record into subagent rows.

    Live files have no field named progress. subagent_spawned carries
    description. The line that changes while the child runs is tool_call
    title. A parent tool title counts only when it names that subagent.
    Returns True when the visible row changed.
    """
    if not isinstance(upd, dict):
        return False
    kind = upd.get("sessionUpdate")
    if owner is None and kind == "subagent_spawned":
        sid = upd.get("subagent_id")
        if not isinstance(sid, str) or not sid:
            sid = upd.get("child_session_id")
        if not isinstance(sid, str) or not sid:
            return False
        desc = upd.get("description") if isinstance(upd.get("description"), str) else ""
        child = upd.get("child_session_id") if isinstance(upd.get("child_session_id"), str) else sid
        row = state["rows"].get(sid)
        if row is None:
            state["rows"][sid] = {
                "id": sid,
                "description": desc,
                "status": "running",
                "title": "",
                "child": child,
            }
            state["order"].append(sid)
            return True
        changed = False
        if desc and row["description"] != desc:
            row["description"] = desc
            changed = True
        if child and row.get("child") != child:
            row["child"] = child
            changed = True
        if row.get("status") != "running":
            row["status"] = "running"
            changed = True
        return changed
    if owner is None and kind == "subagent_finished":
        sid = upd.get("subagent_id")
        if not isinstance(sid, str):
            return False
        row = state["rows"].get(sid)
        if row is None:
            return False
        status = upd.get("status") if isinstance(upd.get("status"), str) and upd.get("status") else "finished"
        if row["status"] == status:
            return False
        row["status"] = status
        return True
    if kind not in ("tool_call", "tool_call_update"):
        return False
    title = upd.get("title")
    if not isinstance(title, str) or not title:
        return False
    targets = []
    if owner is not None:
        for row in state["rows"].values():
            if row.get("child") == owner or row.get("id") == owner:
                targets.append(row)
    else:
        for row in state["rows"].values():
            if row.get("status") != "running":
                continue
            named = bool(row.get("id")) and row["id"] in title
            described = bool(row.get("description")) and row["description"] in title
            if named or described:
                targets.append(row)
    changed = False
    for row in targets:
        if row.get("title") != title:
            row["title"] = title
            changed = True
    return changed


CONFIG_NAME = "ergosphere.json"
LEGACY_AGENTS_NAME = "cwd-defaults.json"
# One read-modify-write of ergosphere.json at a time.
CONFIG_LOCK = threading.Lock()


def config_path():
    # ERGOSPHERE_CONFIG lets the code folder stay read-only.
    raw = os.environ.get("ERGOSPHERE_CONFIG")
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent / CONFIG_NAME


def check_agents_map(data, label):
    # Same rules cwd-defaults.json always had: a name and an absolute path.
    if not isinstance(data, dict):
        raise ValueError("%s agents must be a JSON object" % label)
    out = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key:
            raise ValueError("%s has a bad agent name" % label)
        if not isinstance(value, str) or not os.path.isabs(value):
            raise ValueError("%s path for %s must be absolute" % (label, key))
        out[key] = value
    return out


def valid_bind(value):
    if not isinstance(value, str) or not value:
        return False
    if value == "localhost":
        return True
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def valid_port(value):
    return type(value) is int and 1 <= value <= 65535


def check_config(data, label):
    """Validated copy of an ergosphere.json object. Unknown keys are kept."""
    if not isinstance(data, dict):
        raise ValueError("%s must be a JSON object" % label)
    out = dict(data)
    if "bind" in out and not valid_bind(out["bind"]):
        raise ValueError("%s bind must be an IP address or localhost" % label)
    if "port" in out and not valid_port(out["port"]):
        raise ValueError("%s port must be a whole number from 1 to 65535" % label)
    out["agents"] = check_agents_map(out.get("agents", {}), label)
    last = out.get("last", {})
    if not isinstance(last, dict):
        raise ValueError("%s last must be a JSON object" % label)
    model = last.get("model", "")
    effort = last.get("effort", "")
    if not isinstance(model, str) or (model and not MODEL_ID_RE.match(model)):
        raise ValueError("%s last.model is not a model id" % label)
    if not isinstance(effort, str) or (effort and not EFFORT_ID_RE.match(effort)):
        raise ValueError("%s last.effort is not an effort level" % label)
    out["last"] = {"model": model, "effort": effort}
    # Sessions hidden from the list (#208). Only ids: grok's files stay as they are.
    if "hidden" in out:
        hidden = out["hidden"]
        if not isinstance(hidden, list) or not all(isinstance(x, str) and SID_RE.match(x) for x in hidden):
            raise ValueError("%s hidden must be a list of session ids" % label)
        out["hidden"] = sorted(set(hidden))
    return out


def hidden_ids(server):
    # A server built without a config (some tests) hides nothing.
    config = getattr(server, "config", None)
    return set(config.get("hidden") or ()) if isinstance(config, dict) else set()


def visible_sessions(sessions, server, owners):
    # The list leaves out sessions hidden in Settings. A hidden session that a
    # live grok still runs keeps its Working/Idle row, so it stays in the rows
    # and in the list tag (#208).
    hidden = hidden_ids(server)
    return [row for row in sessions if row["id"] not in hidden or row["id"] in owners]


def read_json_file(path):
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError("%s cannot be read (%s)" % (path, exc.strerror or exc))
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ValueError("%s is not valid JSON (%s)" % (path, exc))


def atomic_write(path, data):
    # Temp file in the same directory, fsync, rename, then fsync the directory.
    folder = path.parent
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(folder))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(str(folder), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def write_config(data):
    """Write ergosphere.json atomically and keep the old content as .bak."""
    path = config_path()
    text = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    try:
        old = path.read_bytes()
    except FileNotFoundError:
        old = None
    if old == text:
        return
    if old is not None:
        atomic_write(path.with_name(path.name + ".bak"), old)
    atomic_write(path, text)
    print("config saved %s" % path, flush=True)


def load_config(migrate=True):
    """ergosphere.json, or agents migrated once from cwd-defaults.json.

    Neither file means defaults and no agents. A bad file raises SystemExit
    naming the file and the problem.
    """
    path = config_path()
    if path.exists():
        try:
            return check_config(read_json_file(path), str(path))
        except ValueError as exc:
            raise SystemExit("bad config: %s" % exc)
    legacy = path.with_name(LEGACY_AGENTS_NAME)
    if not legacy.exists():
        # stderr, so --check output stays the same lines as before.
        print("config: no %s, using defaults and no agents" % path, file=sys.stderr, flush=True)
        return check_config({}, str(path))
    try:
        agents = check_agents_map(read_json_file(legacy), str(legacy))
    except ValueError as exc:
        raise SystemExit("bad config: %s" % exc)
    data = check_config({"agents": agents, "last": {"model": "", "effort": ""}}, str(path))
    if migrate:
        try:
            write_config(data)
        except OSError as exc:
            raise SystemExit("cannot write %s (%s)" % (path, exc.strerror or exc))
        print("config: copied %d agents from %s into %s" % (len(agents), legacy, path), flush=True)
    return data


def vendor_dir():
    return Path(__file__).resolve().parent / "vendor"


# The vendor files as read at startup, by URL path. A running server serves
# these, not newer files an installer wrote while it kept running (#64): the
# page script it serves is the one it loaded too. A restart reads both again.
VENDOR_DATA = {}


def require_vendor():
    missing = []
    root = vendor_dir()
    for path, (name, _ctype) in VENDOR_FILES.items():
        try:
            VENDOR_DATA[path] = (root / name).read_bytes()
        except OSError:
            missing.append(name)
    if missing:
        raise SystemExit("missing vendor file: %s" % ", ".join(missing))


def read_token_file():
    raw = os.environ.get("ERGOSPHERE_TOKEN")
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_file():
        raise SystemExit("ERGOSPHERE_TOKEN is not a file")
    token = path.read_text(encoding="utf-8").strip()
    if not token or "\n" in token or "\r" in token:
        raise SystemExit("ERGOSPHERE_TOKEN file is empty or not a single line")
    return token


def grok_bin():
    return shutil.which("grok")


def existing_dir(path):
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        return False
    if "\x00" in path or len(path) > 4096:
        return False
    return os.path.isdir(path)


# A stat on a hung mount never returns. GET / and the 4 s /list-rows poll call
# folder_missing, so wait only this long; a slow folder reads as present. One
# check per folder is outstanding at a time, so polls do not pile up threads.
# A hung check keeps its thread forever, so at most FOLDER_CHECK_THREADS run at
# once. A folder with no slot in time reads as present (#43 review: a list of
# hundreds of stalled folders must not exhaust the thread budget).
FOLDER_CHECK_WAIT = 0.5
FOLDER_CHECK_THREADS = 16
folder_checks = {}
folder_checks_lock = threading.Lock()
folder_check_slots = threading.BoundedSemaphore(FOLDER_CHECK_THREADS)


def folder_missing(cwd):
    # A saved session whose folder was deleted: Resume can never start it (#43).
    return cwd in missing_folders([cwd])


def missing_folders(cwds):
    # The given folders that do not exist. All share one FOLDER_CHECK_WAIT, so
    # many stalled folders in one list do not add up.
    deadline = time.monotonic() + FOLDER_CHECK_WAIT
    started = []
    for cwd in set(c for c in cwds if isinstance(c, str) and c):
        check = start_folder_check(cwd, deadline)
        if check is not None:
            started.append((cwd, check))
    out = set()
    for cwd, check in started:
        if check["done"].wait(max(0, deadline - time.monotonic())) and not check["exists"]:
            out.add(cwd)
    return out


def start_folder_check(cwd, deadline):
    # A check already outstanding is joined, not started again: 50 rows on one
    # stuck folder cost one thread. None means no slot came free in time, so
    # the folder reads as present for this render.
    with folder_checks_lock:
        check = folder_checks.get(cwd)
    if check is not None:
        return check
    if not folder_check_slots.acquire(timeout=max(0, deadline - time.monotonic())):
        return None
    with folder_checks_lock:
        check = folder_checks.get(cwd)
        if check is not None:
            folder_check_slots.release()
            return check
        check = {"done": threading.Event(), "exists": False}
        folder_checks[cwd] = check
    try:
        threading.Thread(target=check_folder, args=(cwd, check), daemon=True).start()
    except RuntimeError:
        # The process is out of threads anyway. Forget this check, so the next
        # render retries it, and read the folder as present rather than fail the list.
        with folder_checks_lock:
            folder_checks.pop(cwd, None)
        folder_check_slots.release()
        return None
    return check


def check_folder(cwd, check):
    try:
        check["exists"] = existing_dir(cwd)
    finally:
        check["done"].set()
        with folder_checks_lock:
            folder_checks.pop(cwd, None)
        folder_check_slots.release()


def one_query(qs, key):
    values = qs.get(key)
    if not values:
        return ""
    value = values[0]
    if not isinstance(value, str):
        return ""
    return value


def dim_arg(raw, default):
    if not raw:
        return default
    try:
        n = int(raw)
    except ValueError:
        return default
    if n < 2:
        return 2
    if n > 500:
        return 500
    return n


def body_dims(obj):
    # The page's fitted terminal size from a /launch or /resume body, so grok
    # starts at it (#58).  Bounded as /term's query is; a missing or
    # non-integer value keeps 80x24.
    def one(key, default):
        value = obj.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return default
        return dim_arg(str(value), default)
    return one("cols", 80), one("rows", 24)


def new_launch(agent, approval, cwd, cwd_defaults, fallback_cwd):
    # A blank agent starts grok with no --agent flag. Any other name must be
    # one list_agents() returns. A blank agent and a blank cwd is refused
    # and does not use the server process cwd. An agent with a blank cwd
    # uses that agent's default, then the process cwd. The directory must
    # already exist.
    if not isinstance(agent, str):
        agent = ""
    agent = agent.strip()
    if agent and (not NAME_RE.match(agent) or agent not in list_agents()):
        raise ValueError("unknown agent")
    if approval not in ("ask", "auto", "always-approve"):
        raise ValueError("approval must be ask, auto, or always-approve")
    if not isinstance(cwd, str):
        cwd = ""
    cwd = cwd.strip()
    if not cwd and not agent:
        raise ValueError("Choose a working directory.")
    if not cwd:
        mapped = ""
        if isinstance(cwd_defaults, dict):
            mapped = cwd_defaults.get(agent) or ""
        if not isinstance(mapped, str):
            mapped = ""
        cwd = mapped or fallback_cwd
    if not existing_dir(cwd):
        raise ValueError("cwd must be an existing absolute directory")
    return agent, cwd


def grok_argv(agent, approval, cwd, resume, session_id=None, model="", effort=""):
    # grok 1.0.70 rejects --permission-mode ask. The guide calls `default` ask.
    # --always-approve, --permission-mode, --agent, --resume, --session-id,
    # -m/--model, and --reasoning-effort (alias --effort) are in grok --help.
    # --agent-profile is not a flag on this build.
    # A blank agent omits --agent. Resume never passes it.
    # A blank model omits -m. A blank effort omits --reasoning-effort.
    binary = grok_bin()
    if not binary:
        raise RuntimeError("grok not on PATH")
    cmd = [binary, "--cwd", cwd]
    if resume:
        # Grok otherwise reapplies the account default, which can escalate Ask.
        cmd.extend(["--resume", resume, "--permission-mode", "default"])
        return cmd
    if session_id:
        cmd.extend(["--session-id", session_id])
    if agent:
        cmd.extend(["--agent", agent])
    if model:
        cmd.extend(["-m", model])
    if effort:
        cmd.extend(["--reasoning-effort", effort])
    if approval == "always-approve":
        cmd.append("--always-approve")
    elif approval == "auto":
        cmd.extend(["--permission-mode", "auto"])
    elif approval == "ask":
        cmd.extend(["--permission-mode", "default"])
    else:
        raise ValueError("approval must be ask, auto, or always-approve")
    return cmd


def parse_grok_models(text):
    # `grok models` prints a bullet list and exits. A row that also names
    # effort levels keeps those. A row that does not leaves efforts empty.
    models = []
    seen = set()
    if not isinstance(text, str):
        return models
    for raw in text.splitlines():
        match = _MODEL_ROW_RE.match(raw)
        if not match:
            continue
        model_id = match.group(2)
        if not MODEL_ID_RE.match(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        rest = re.sub(r"\(default\)", " ", match.group(3) or "", flags=re.IGNORECASE)
        efforts = []
        for word in _LISTED_EFFORT_RE.findall(rest):
            level = word.lower()
            if level not in efforts:
                efforts.append(level)
        models.append({"id": model_id, "efforts": efforts})
    return models


# One successful `grok models` run serves every request for MODELS_TTL
# seconds. After that the last good list is still served at once and one
# background run refreshes it, so the dialog and /launch never wait on grok.
# Only a request with no good list yet waits, and the lock makes concurrent
# first requests share that one run. A failed refresh keeps the old list.
MODELS_TTL = 60
_MODELS_LOCK = threading.Lock()
_MODELS_CACHE = {"at": 0.0, "value": None, "refreshing": False}


def grok_models_list():
    with _MODELS_LOCK:
        cached = _MODELS_CACHE["value"]
        if cached is not None:
            stale = time.monotonic() - _MODELS_CACHE["at"] >= MODELS_TTL
            if stale and not _MODELS_CACHE["refreshing"]:
                _MODELS_CACHE["refreshing"] = True
                try:
                    threading.Thread(target=_refresh_models, name="grok-models", daemon=True).start()
                except RuntimeError as exc:
                    # No thread, no refresh: clear the flag so a later request retries.
                    _MODELS_CACHE["refreshing"] = False
                    print("models: could not start a refresh, keeping the last list: %s" % exc, file=sys.stderr, flush=True)
            return cached
        value = run_grok_models()
        # Errors are not cached: a fixed login must show on the next request.
        if not value[1]:
            _MODELS_CACHE["at"] = time.monotonic()
            _MODELS_CACHE["value"] = value
        return value


def _refresh_models():
    value = ([], "grok models failed")
    try:
        value = run_grok_models()
    finally:
        with _MODELS_LOCK:
            if not value[1]:
                _MODELS_CACHE["at"] = time.monotonic()
                _MODELS_CACHE["value"] = value
            _MODELS_CACHE["refreshing"] = False
    if value[1]:
        print("models: refresh failed, keeping the last list: %s" % value[1], file=sys.stderr, flush=True)


def _models_cwd():
    home = os.path.expanduser("~")
    return home if os.path.isdir(home) else None


def run_grok_models():
    # `grok models` lists models and exits. It is not a TUI. 15s then stop.
    binary = grok_bin()
    if not binary:
        return [], "grok not on PATH"
    try:
        proc = subprocess.run(
            [binary, "models"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # The user's home, not the service folder (may be a slow share).
            cwd=_models_cwd(),
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return [], "grok models timed out"
    except OSError:
        return [], "grok models failed"
    out = proc.stdout.decode("utf-8", "replace") if proc.stdout else ""
    err = proc.stderr.decode("utf-8", "replace") if proc.stderr else ""
    if proc.returncode != 0:
        line = ""
        for raw in (err or out).splitlines():
            raw = raw.strip()
            if raw:
                line = raw
                break
        if not line:
            line = "grok models failed"
        return [], line[:160]
    models = parse_grok_models(out)
    if not models:
        return [], "grok models returned no models"
    return models, ""


def effort_choices(model, models):
    if model:
        for row in models:
            levels = row.get("efforts") or []
            if row.get("id") == model and levels:
                return tuple(levels)
    return DEFAULT_EFFORTS


def validate_model_effort(model, effort, models, err):
    if not isinstance(model, str):
        model = ""
    if not isinstance(effort, str):
        effort = ""
    model = model.strip()
    effort = effort.strip()
    if model and not MODEL_ID_RE.match(model):
        raise ValueError("unknown model")
    if effort and not EFFORT_ID_RE.match(effort):
        raise ValueError("unknown effort")
    if err:
        allowed = DEFAULT_EFFORTS
    else:
        ids = []
        for row in models:
            mid = row.get("id")
            if isinstance(mid, str):
                ids.append(mid)
        if model and model not in ids:
            raise ValueError("unknown model")
        allowed = effort_choices(model, models)
    if effort and effort not in allowed:
        raise ValueError("unknown effort")
    return model, effort


def checked_model_effort(model, effort):
    # A launch never waits on `grok models`.  With a good list (fresh or
    # stale) grok_models_list answers at once.  With none yet, check the
    # format only and let grok itself reject a model it does not know.
    # Returns (model, effort, listed): listed is False when the model was
    # only format-checked.
    if _MODELS_CACHE["value"] is None:
        model, effort = validate_model_effort(model, effort, [], "no model list yet")
        return model, effort, False
    models, err = grok_models_list()
    model, effort = validate_model_effort(model, effort, models, err)
    # An error means no list checked this model either.
    return model, effort, not err


def grok_config_defaults():
    # grok saves -m as [models] default and --reasoning-effort as
    # default_reasoning_effort in ~/.grok/config.toml.  Read only, never write.
    # None when the file is missing or unreadable, or on Python < 3.11 (no
    # tomllib): then the flags are passed as picked, as before.
    if tomllib is None:
        return None
    path = os.path.expanduser("~/.grok/config.toml")
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError):
        return None
    models = data.get("models")
    if not isinstance(models, dict):
        models = {}
    model = models.get("default")
    effort = models.get("default_reasoning_effort")
    return {
        "model": model if isinstance(model, str) else "",
        "effort": effort if isinstance(effort, str) else "",
    }


LAUNCH_FIELDS = ("model", "effort")


def launch_touched(obj):
    # Which of model/effort the user actually changed in the dialog.  A
    # request without "touched" (an older page or a script) counts both as
    # chosen, as before.
    raw = obj.get("touched") if isinstance(obj, dict) else None
    if raw is None:
        return set(LAUNCH_FIELDS)
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ValueError("invalid request")
    return {x for x in raw if x in LAUNCH_FIELDS}


def launch_model_effort(model, effort, touched=LAUNCH_FIELDS):
    # grok saves what it is started with, so pass -m / --reasoning-effort only
    # for a field the user chose and only when it differs from grok's saved
    # default read now.  An untouched field passes nothing: grok uses its own
    # current default, even one changed outside this page.
    if "model" not in touched:
        model = ""
    if "effort" not in touched:
        effort = ""
    defaults = grok_config_defaults()
    if defaults is None:
        return model, effort
    if model and model == defaults["model"]:
        model = ""
    if effort and effort == defaults["effort"]:
        effort = ""
    return model, effort


def kill_proc(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            return
    try:
        proc.wait(timeout=3)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass


def kill_all():
    # Take the running groks first: on STOP their readers leave LIVE.
    with LIVE_LOCK:
        lives = list(LIVE.values())
        LIVE.clear()
    for live in lives:
        live.shutdown()
    # A spawn in flight has no LIVE entry, and its child can be stuck before exec
    # on a hung mount. Wait for it: its open_live sees STOP and kills the child.
    # Returning first lets the server exit with that child unowned.
    while True:
        with LIVE_LOCK:
            if not STARTING:
                lives = list(LIVE.values())
                LIVE.clear()
                break
        time.sleep(0.1)
    # Without STOP (main's finally after serve_forever) such a spawn added its
    # grok to LIVE instead.
    for live in lives:
        live.shutdown()


class SessionBusy(RuntimeError):
    """A start refused because the session already has a grok (M1 state)."""

    def __init__(self, state, message):
        RuntimeError.__init__(self, message)
        self.state = state


def spawn_grok(cmd, cwd, cols, rows):
    master, slave = pty.openpty()
    winsz = struct.pack("HHHH", rows, cols, 0, 0)
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, winsz)
        env = os.environ.copy()
        # Ergosphere is often started inside a grok session. Inheriting those
        # would nest this TUI in the parent's session instead of a new one.
        env.pop("GROK_SESSION_ID", None)
        env.pop("GROK_AGENT", None)
        # systemd's notify variables are for this server only: a session that
        # inherited them could send READY=1 or WATCHDOG=1 in its place.
        for name in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID"):
            env.pop(name, None)
        # A link grok opens must reach the user's browser, not this machine's
        # desktop or browser (#34). grok runs BROWSER with the URL; the helper
        # posts it here with this grok's token, and the page opens it.
        # A server started inside another grok inherits that grok's link
        # variables; its own groks must never get them.
        for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER",
                     "ERGOSPHERE_LINK_URL", "ERGOSPHERE_LINK_TOKEN"):
            env.pop(name, None)
        token = secrets.token_urlsafe(32)
        helper = link_browser()
        if helper:
            env["BROWSER"] = helper
            env["ERGOSPHERE_LINK_URL"] = LINK_URL
            env["ERGOSPHERE_LINK_TOKEN"] = token
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        env["COLUMNS"] = str(cols)
        env["LINES"] = str(rows)
        proc = subprocess.Popen(
            cmd,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    except Exception:
        os.close(slave)
        os.close(master)
        raise
    os.close(slave)
    # On the process object, so the token lives and dies with this Live's proc.
    proc.link_token = token if helper else None
    return proc, master


def link_browser():
    # grok's webbrowser crate splits BROWSER on ":" and whitespace, no quoting.
    if not LINK_URL:
        return None
    exe = sys.executable or ""
    script = os.path.abspath(__file__)
    if not exe or any(ch.isspace() or ch in ":%" for ch in exe + script):
        return None
    return "%s -B %s --open-link %%s" % (exe, script)


def link_url_ok(url, bound_host=None):
    if not isinstance(url, str) or not url or len(url) > LINK_MAX:
        return False
    # A browser reads "\" as "/" and decodes %xx in a host; Python does
    # neither, so such a URL could name another host here than in the page.
    if any(ord(ch) <= 32 or ord(ch) == 127 or ch == "\\" for ch in url):
        return False
    try:
        parsed = urlparse(url)
        parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname or "%" in parsed.netloc:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return not link_host_is_self(parsed.hostname, bound_host)


def link_host_is_self(host, bound_host):
    # This server, its loopback names and its bound address: a tab opened
    # there is same-origin with the page and passes the Sec-Fetch-Site guard
    # on the GETs that start grok (#34 review).
    try:
        # idna maps fullwidth digits and case the way a browser does.
        name = host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        return True
    if not name or name == "localhost" or name.endswith(".localhost"):
        return True
    if name in listener_names(bound_host):
        return True
    try:
        addr = ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        try:
            # inet_aton reads the short forms a browser also takes (127.1, 0x7f.1, 2130706433).
            addr = ipaddress.IPv4Address(socket.inet_aton(name))
        except OSError:
            return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return addr.is_loopback or addr.is_unspecified or str(addr) in listener_names(bound_host)


def live_for_link(token):
    if not isinstance(token, str) or not token:
        return None
    with LIVE_LOCK:
        lives = list(LIVE.values())
    given = token.encode("utf-8", "replace")
    for live in lives:
        mine = getattr(live.proc, "link_token", None)
        if mine and hmac.compare_digest(given, mine.encode("ascii")) and live.alive():
            return live
    return None


def link_endpoint(host, port, tls):
    # A wildcard listener is reached on loopback; the Host check allows it.
    if host in ("", "0.0.0.0"):
        host = "127.0.0.1"
    return "%s://%s:%d/open-link" % ("https" if tls else "http", host, port)


def open_link_main(url):
    # grok's BROWSER helper: hand the URL to the server and exit. No browser.
    endpoint = os.environ.get("ERGOSPHERE_LINK_URL", "")
    token = os.environ.get("ERGOSPHERE_LINK_TOKEN", "")
    if not endpoint or not token:
        print("ergosphere --open-link: no ERGOSPHERE_LINK_URL/TOKEN", file=sys.stderr)
        return 1
    body = json.dumps({"token": token, "url": url}).encode("utf-8")
    parsed = urlparse(endpoint)
    if parsed.scheme == "https":
        # The server's own address from its env; its cert is often self-signed.
        conn = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=5,
                                           context=ssl._create_unverified_context())
    else:
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn.request("POST", parsed.path, body, {"Content-Type": "application/json"})
        status = conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        print("ergosphere --open-link: %s" % exc, file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0 if status == 200 else 1


def resize_pty(master, proc, cols, rows):
    cols = dim_arg(str(cols), 80)
    rows = dim_arg(str(rows), 24)
    # -1 is a closed master (see Live._close_master). ioctl raises ValueError
    # for a negative fd, not OSError, so check it here.
    if master < 0:
        return
    try:
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        return
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGWINCH)
        except OSError:
            pass


def close_fd(fd):
    if fd < 0:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def write_master(master, data):
    view = data
    while view:
        n = os.write(master, view)
        if n <= 0:
            raise OSError("pty write failed")
        view = view[n:]


class Live:
    """One grok PTY. Sockets attach and leave. The process stays either way."""

    def __init__(self, sid, proc, master, cwd):
        self.sid = sid
        self.proc = proc
        self.master = master
        self.cwd = cwd
        self.started = time.time()
        self.buffer = bytearray()
        self.trimmed = False
        self.modes = {}
        self.clients = []
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        # master is the fd, or -1 once closed; only _close_master changes it.
        # fd_users counts calls between taking the fd and ending their syscall
        # (_master_fd); a close they would race waits in fd_doomed (#227).
        self.fd_lock = threading.Lock()
        self.fd_users = 0
        self.fd_doomed = -1
        self.reader = None
        self.watcher = None
        self.closed = False
        self.ended_sent = False
        # grok exited before it wrote summary.json: nothing to resume (#44).
        self.unsaved = False
        # The thread that looks for summary.json once grok has ended.
        self.scan = None
        self.sub_state = {"rows": {}, "order": []}
        self.sub_lock = threading.Lock()
        self.last_link = 0.0

    def alive(self):
        return self.proc is not None and self.proc.poll() is None and not self.closed

    def start(self):
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.watcher = threading.Thread(target=self._watch_updates, daemon=True)
        self.watcher.start()

    def _append(self, data):
        # strip_mouse_tracking holds a split ESC [ ? prefix, so a mode set
        # never straddles two chunks here.
        for params, final in DEC_MODE_RE.findall(data):
            for part in params.split(b";"):
                if part.isdigit() and int(part) in REPLAY_DEC_MODES:
                    self.modes[int(part)] = final
        self.buffer.extend(data)
        extra = len(self.buffer) - SCREEN_CAP
        if extra > 0:
            # A byte cut can land inside an escape sequence. xterm then prints
            # its tail as text (";20;20;20m"), and grok never redraws those
            # cells because it believes they already hold what it drew.
            start = self.buffer.find(FRAME_START, extra)
            if start < 0:
                start = self.buffer.find(b"\x1b", extra)
            if start < 0:
                start = extra
            del self.buffer[:start]
            self.trimmed = True

    def _replay(self):
        if not self.buffer:
            return b""
        if not self.trimmed:
            return bytes(self.buffer)
        head = b"".join(
            b"\x1b[?%d%s" % (mode, self.modes[mode])
            for mode in REPLAY_DEC_MODES
            if mode in self.modes
        )
        return head + bytes(self.buffer)

    def _enqueue(self, client, data, opcode=2):
        if not client.alive:
            return
        with client.lock:
            if client.queued + len(data) > CLIENT_QUEUE_CAP:
                client.queued = 0
                client.alive = False
                client.dropped = True
                overflow = True
            else:
                client.queued += len(data)
                overflow = False
        if overflow:
            # The sender may be blocked in a write that never finishes.
            # Shutting the socket down wakes it and the read loop, and _term
            # detaches as for any close.
            while True:
                try:
                    client.queue.get_nowait()
                except queue.Empty:
                    break
            client.queue.put(None)
            try:
                client.handler.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        # Binary terminal bytes can split. A text frame must stay one message.
        if opcode != 2:
            client.queue.put((opcode, data))
            return
        for i in range(0, len(data), FRAME_CHUNK):
            client.queue.put((opcode, data[i:i + FRAME_CHUNK]))

    def subagent_rows(self):
        with self.sub_lock:
            rows = []
            for key in self.sub_state["order"]:
                row = self.sub_state["rows"].get(key)
                if not row:
                    continue
                rows.append({
                    "id": row["id"],
                    "description": row["description"],
                    "status": row["status"],
                    "title": row["title"],
                })
            return rows

    def _subagent_frame(self):
        payload = {"type": "subagents", "subagents": self.subagent_rows()}
        return json.dumps(payload).encode("utf-8")

    def _publish_subagents(self):
        frame = self._subagent_frame()
        with self.lock:
            clients = list(self.clients)
        for client in clients:
            self._enqueue(client, frame, 1)

    def _publish_ended(self):
        # Every attached client, once: the reader (grok exited) and
        # shutdown (Quit from one tab) both call this.
        with self.lock:
            if self.ended_sent:
                return
            self.ended_sent = True
            clients = list(self.clients)
            frame = self._ended_frame()
        for client in clients:
            self._enqueue(client, frame, 1)
        # The summary scan runs on its own thread: on a stalled sessions folder
        # it would hold up the reader's cleanup and kill_all (stopping every
        # other grok).  Ended goes out now; "unsaved" follows if it applies.
        if not summary_scan_slots.acquire(blocking=False):
            return
        self.scan = threading.Thread(target=self._publish_unsaved, daemon=True)
        try:
            self.scan.start()
        except RuntimeError:
            self.scan = None
            summary_scan_slots.release()

    def _publish_unsaved(self):
        # grok has exited, so a missing summary will never appear: say so
        # instead of offering Resume (#44).  No lock held during the scan.
        try:
            if summary_state(self.sid) != "missing":
                return
            with self.lock:
                self.unsaved = True
                clients = list(self.clients)
                frame = self._ended_frame()
            for client in clients:
                self._enqueue(client, frame, 1)
        finally:
            summary_scan_slots.release()

    def open_link(self, url):
        # Every attached page gets it and shows it as a link in its bar; only
        # the user's click on that link opens a tab.
        now = time.monotonic()
        with self.lock:
            if now - self.last_link < LINK_PAUSE:
                return False
            self.last_link = now
            clients = list(self.clients)
        frame = json.dumps({"type": "open", "url": url}).encode("utf-8")
        for client in clients:
            self._enqueue(client, frame, 1)
        return True

    def _ended_frame(self):
        msg = {"type": "ended"}
        if self.unsaved:
            msg["unsaved"] = True
        return json.dumps(msg).encode("utf-8")

    def attach(self, handler):
        client = _Client(handler)
        sender = threading.Thread(target=self._send_loop, args=(client,), daemon=True)
        client.sender = sender
        sender.start()
        with self.lock:
            self.clients.append(client)
            snap = self._replay()
            if snap:
                client.replayed = True
                self._enqueue(client, snap)
            # Read with the client added, under the lock: a later "unsaved"
            # from _publish_unsaved reaches this client either way.
            late = self._ended_frame() if self.ended_sent else None
        self._enqueue(client, self._subagent_frame(), 1)
        if late:
            # Attached after the ended frame went out (Quit raced this attach).
            self._enqueue(client, late, 1)
        return client

    def detach(self, client):
        if client is None:
            return
        with self.lock:
            try:
                self.clients.remove(client)
            except ValueError:
                pass
        # alive stays true: the sender still sends what was queued before
        # this None (the ended frame from Quit, #212). _term joins it, then
        # marks the client dead and shuts the socket.
        client.queue.put(None)

    def write(self, data):
        # A click after exit raises EIO, the handler closes the socket, and
        # the page starts another grok. Ignore that write. The ended frame
        # is what tells the browser the process is gone.
        if self.proc is None or self.proc.poll() is not None or self.closed:
            return
        with self.write_lock:
            if self.proc.poll() is not None or self.closed:
                return
            try:
                with self._master_fd() as fd:
                    write_master(fd, data)
            except OSError:
                if self.proc.poll() is not None or self.closed:
                    return
                raise

    def resize(self, cols, rows):
        with self._master_fd() as fd:
            resize_pty(fd, self.proc, cols, rows)

    def repaint(self, cols, rows, replayed=True):
        # The replay is only an approximation of the screen: it can be trimmed,
        # and it was drawn for whatever size the PTY had then. grok redraws
        # only cells it changed and ignores a SIGWINCH at the same size, so
        # step one row away and back to make it clear and paint every cell.
        # With nothing replayed the client gets every byte grok writes from
        # now on: only set the size.  A grok still starting (the attach right
        # after Create or Resume) would otherwise read the stepped size and
        # start one row short of the page (#252).
        if not replayed:
            self.resize(cols, rows)
            return
        rows = dim_arg(str(rows), 24)
        bump = rows - 1 if rows > 1 else rows + 1
        self.resize(cols, bump)
        time.sleep(REPAINT_PAUSE)
        self.resize(cols, rows)

    def _read(self):
        hold = b""
        try:
            # poll, not select: select() raises ValueError for an fd >= 1024.
            poller = select.poll()
            if self.master >= 0:
                poller.register(self.master, select.POLLIN)
            while not STOP.is_set() and not self.closed:
                ready = poller.poll(400)
                if not ready:
                    if self.proc.poll() is not None:
                        break
                    continue
                try:
                    with self._master_fd() as fd:
                        data = os.read(fd, 32768)
                except OSError:
                    if self.proc.poll() is not None or self.closed:
                        break
                    continue
                if not data:
                    if self.proc.poll() is not None:
                        break
                    continue
                data, hold = strip_mouse_tracking(data, hold)
                if not data:
                    continue
                with self.lock:
                    self._append(data)
                    clients = list(self.clients)
                    for client in clients:
                        self._enqueue(client, data)
        finally:
            # A client leaving does not get here. This thread only ends when
            # the PTY closes or the server is stopping. Closing a live master
            # would SIGHUP grok, so do that only once the process is gone.
            exited = self.proc.poll() is not None
            dead = exited or STOP.is_set()
            if dead:
                if exited:
                    self._publish_ended()
                self.closed = True
                with LIVE_LOCK:
                    if LIVE.get(self.sid) is self:
                        LIVE.pop(self.sid, None)
                self._close_master()
                print("term end sid=%s poll=%s" % (self.sid, self.proc.poll()), flush=True)

    def _send_loop(self, client):
        while True:
            item = client.queue.get()
            if item is None or not client.alive:
                return
            opcode, payload = item
            with client.lock:
                client.queued -= len(payload)
            try:
                client.handler._send_frame(opcode, payload)
            except (EOFError, OSError, RuntimeError, ValueError):
                client.alive = False
                return

    def _watch_updates(self):
        offsets = {}
        seen = set()
        while not STOP.is_set() and not self.closed:
            changed = self._pull_updates(offsets, seen)
            if changed:
                self._publish_subagents()
            if self.proc.poll() is not None:
                break
            time.sleep(0.25)
        if self._pull_updates(offsets, seen):
            self._publish_subagents()

    def _pull_updates(self, offsets, seen):
        paths = []
        parent = session_updates_path(self.sid)
        if parent:
            paths.append((parent, None))
        with self.sub_lock:
            children = []
            for row in self.sub_state["rows"].values():
                if row.get("status") == "running" and row.get("child"):
                    children.append(row["child"])
        for child in children:
            path = session_updates_path(child)
            if path:
                paths.append((path, child))
        changed = False
        for path, owner in paths:
            if self._consume_updates(path, owner, offsets):
                changed = True
        with self.sub_lock:
            current = set(self.sub_state["order"])
        for key in current - seen:
            row = None
            with self.sub_lock:
                raw = self.sub_state["rows"].get(key)
                if raw:
                    row = (raw["id"], raw.get("child"), raw.get("description"))
            if row:
                print(
                    "subagent sid=%s child=%s desc=%s" % (row[0], row[1], row[2]),
                    flush=True,
                )
        seen.update(current)
        return changed

    def _consume_updates(self, path, owner, offsets):
        try:
            size = os.path.getsize(path)
        except OSError:
            return False
        pos, pending = offsets.get(path, (0, b""))
        if size < pos:
            pos = 0
            pending = b""
        if size == pos:
            return False
        try:
            handle = open(path, "rb")
        except OSError:
            return False
        with handle:
            try:
                handle.seek(pos)
                data = handle.read(1024 * 1024)
            except OSError:
                return False
        if not data:
            return False
        pos += len(data)
        pending += data
        parts = pending.split(b"\n")
        pending = parts[-1]
        if len(pending) > 8 * 1024 * 1024:
            pending = b""
        offsets[path] = (pos, pending)
        changed = False
        for raw in parts[:-1]:
            raw = raw.strip()
            if not raw or b"sessionUpdate" not in raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            params = obj.get("params")
            upd = params.get("update") if isinstance(params, dict) else None
            with self.sub_lock:
                if apply_session_update(self.sub_state, upd, owner):
                    changed = True
        return changed

    def shutdown(self):
        # STOPPING until kill_proc returns: the entry stays in LIVE, so a
        # Resume in that window is refused instead of starting a second grok.
        self.closed = True
        kill_proc(self.proc)
        # The reader left its loop on `closed`, before grok exited, so it
        # did not tell the other tabs. Do it here.
        self._publish_ended()
        if self.proc.poll() is None:
            # grok outlived SIGKILL + 3 s: the entry stays until it is gone.
            threading.Thread(target=self._release_on_exit, daemon=True).start()
        self._close_master()

    def _close_master(self):
        # shutdown and the reader's exit both get here. A second os.close
        # would close whatever file reused the number since (#218); the -1
        # also keeps a later read off that file.
        # A call still using the fd (_master_fd) keeps the number open
        # until it ends, so nothing can reuse it under that call.
        with self.fd_lock:
            fd, self.master = self.master, -1
            if fd >= 0 and self.fd_users:
                fd, self.fd_doomed = -1, fd
        close_fd(fd)

    @contextlib.contextmanager
    def _master_fd(self):
        # The fd for one syscall, or -1 once closed. The lock is held only to
        # take and give back the fd, never across the call: a write blocked
        # on a full PTY must not hold up shutdown (#227).
        with self.fd_lock:
            fd = self.master
            self.fd_users += 1
        try:
            yield fd
        finally:
            with self.fd_lock:
                self.fd_users -= 1
                doomed = -1
                if not self.fd_users:
                    doomed, self.fd_doomed = self.fd_doomed, -1
            close_fd(doomed)

    def _release_on_exit(self):
        # grok outlived the kill: the entry stays (state stopping) until grok
        # is gone; then leave LIVE as the reader would.
        try:
            self.proc.wait()
        except Exception:
            return
        with LIVE_LOCK:
            if LIVE.get(self.sid) is self:
                LIVE.pop(self.sid, None)


class _Client:
    def __init__(self, handler):
        self.handler = handler
        self.queue = queue.Queue()
        self.alive = True
        # Bytes in queue. Over CLIENT_QUEUE_CAP the client is dropped.
        self.queued = 0
        self.dropped = False
        # Set by Live.attach: this client was sent a replay of earlier output.
        self.replayed = False
        self.lock = threading.Lock()


def open_live(sid, cmd, cwd, cols, rows):
    with LIVE_LOCK:
        if RESTART.is_set():
            raise RuntimeError("Ergosphere is restarting")
        live = LIVE.get(sid)
        if live is not None and live.alive():
            return live, True
    # A grok can hold the session without this server knowing: a CLI, another
    # server's, or one a killed server left. Looking for it reads /proc, which
    # is slow on a busy box, and LIVE_LOCK gates every launch, resume and
    # reattach, so it runs before the lock is taken. A grok started after this
    # look is missed.
    holder = session_holder(sid)
    with LIVE_LOCK:
        if RESTART.is_set():
            raise RuntimeError("Ergosphere is restarting")
        if STOP.is_set():
            raise RuntimeError("Ergosphere is stopping")
        live = LIVE.get(sid)
        if live is not None and live.alive():
            return live, True
        if live is not None and live_state(live) == "stopping":
            raise SessionBusy("stopping", "session is still stopping; try again in a moment")
        if sid in STARTING:
            raise SessionBusy("starting", "session is still starting; try again in a moment")
        if holder:
            raise SessionBusy(holder_state(holder), "session is already open in another grok")
        if live is not None:
            LIVE.pop(sid, None)
        STARTING.add(sid)
    try:
        proc, master = spawn_grok(cmd, cwd, cols, rows)
    except BaseException:
        with LIVE_LOCK:
            STARTING.discard(sid)
        raise
    with LIVE_LOCK:
        stopping = STOP.is_set()
        if not stopping:
            STARTING.discard(sid)
            live = Live(sid, proc, master, cwd)
            LIVE[sid] = live
            live.start()
    if stopping:
        # kill_all is waiting on STARTING: this grok must die before sid leaves it.
        kill_proc(proc)
        os.close(master)
        with LIVE_LOCK:
            STARTING.discard(sid)
        raise RuntimeError("Ergosphere is stopping")
    # Log after release: a stalled log write must not block other launches.
    print("term pid=%s sid=%s cmd=%s" % (proc.pid, sid, " ".join(cmd)), flush=True)
    return live, False


def list_live():
    with LIVE_LOCK:
        lives = list(LIVE.values())
    rows = []
    for live in lives:
        rows.append({
            "id": live.sid,
            "pid": live.proc.pid,
            "cwd": live.cwd,
            "alive": live.proc.poll() is None,
            "started": live.started,
        })
    rows.sort(key=lambda row: row["started"], reverse=True)
    return rows


def live_info():
    # Settings polls this. "running" is the restart gate's count, so a spawn
    # still in STARTING (no LIVE row yet) is counted on the page too.
    return {"sessions": list_live(), "running": running_sessions()}


_TURN_MARK = b"agent turn in progress"


def _turn_in_children(pid, ppids, cmd=None):
    # Direct or deeper. The mark is on systemd-inhibit, not on grok itself.
    cmd = cmd or {}
    children = {}
    for child, parent in ppids.items():
        children.setdefault(parent, []).append(child)
    stack = list(children.get(pid, []))
    seen = set()
    while stack:
        child = stack.pop()
        if child in seen or child == pid:
            continue
        seen.add(child)
        raw = cmd.get(child)
        if raw is None:
            raw = read_proc_cmdline(child)
        if raw and _TURN_MARK in raw.replace(b"\0", b" "):
            return True
        stack.extend(children.get(child, []))
    return False


# events.jsonl path -> (st_dev, st_ino, bytes read, unix time of the open
# turn_started or None, True while skipping the rest of an oversized line).
# Each read starts where the last one stopped.
_TURN_EVENTS = {}
_TURN_EVENTS_LOCK = threading.Lock()
# turn_started ts is cut to whole seconds and boot time is whole seconds.
TURN_START_SLACK = 2.0
# Turn events are a few dozen bytes. Longer lines are other events (tool output),
# skipped in chunks so one huge line never sits in memory during a poll.
TURN_LINE_MAX = 64 << 10


def _open_turn_since(path):
    """Unix time of a turn_started with no turn_ended after it, else None.

    grok appends one JSON object per line to events.jsonl: turn_started when
    a turn begins, turn_ended (any outcome) when it ends. A line still being
    written is read on the next call. A replaced or shorter file is read
    again from the start.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    with _TURN_EVENTS_LOCK:
        dev, ino, offset, since, skipping = _TURN_EVENTS.get(path, (None, None, 0, None, False))
    if (dev, ino) != (st.st_dev, st.st_ino) or st.st_size < offset:
        offset, since, skipping = 0, None, False
    if st.st_size > offset:
        # Line by line, each read capped: a long history or a huge line must not be loaded whole.
        try:
            with open(path, "rb") as handle:
                handle.seek(offset)
                while offset < st.st_size:
                    raw = handle.readline(TURN_LINE_MAX)
                    if not raw:
                        break
                    if skipping:
                        # Still inside an oversized line: discard until its newline.
                        offset += len(raw)
                        skipping = not raw.endswith(b"\n")
                        continue
                    if not raw.endswith(b"\n"):
                        if len(raw) < TURN_LINE_MAX:
                            break
                        # Oversized: no turn event is this long, so skip it.
                        offset += len(raw)
                        skipping = True
                        continue
                    offset += len(raw)
                    if b'"turn_' not in raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    kind = obj.get("type") if isinstance(obj, dict) else None
                    if kind == "turn_started":
                        _shown, stamp = dashboard_stamp(obj.get("ts"))
                        since = float(stamp) if stamp else 0.0
                    elif kind == "turn_ended":
                        since = None
        except OSError:
            return None
    # Two polls may both read; each stored entry is consistent on its own.
    with _TURN_EVENTS_LOCK:
        _TURN_EVENTS[path] = (st.st_dev, st.st_ino, offset, since, skipping)
    return since


def proc_start_time(pid):
    """Unix time a process started, from /proc/<pid>/stat and /proc/stat btime."""
    ticks = proc_stat_int(pid, 19)
    if ticks is None:
        return None
    try:
        with open("/proc/stat", "rb") as handle:
            for raw in handle:
                if raw.startswith(b"btime "):
                    return int(raw.split()[1]) + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        pass
    return None


def _turn_in_events(sid, pid):
    # Where systemd-inhibit cannot run grok has no turn-mark child (#41).
    # A turn_started from before this grok started was left by a grok that
    # died mid-turn: it does not count.
    folder = session_dir_for(sid) if sid else None
    if not folder:
        return False
    since = _open_turn_since(os.path.join(folder, "events.jsonl"))
    if since is None:
        return False
    started = proc_start_time(pid)
    return started is not None and since >= started - TURN_START_SLACK


def grok_turn(pid, scan=None, sid=None):
    """working or idle for a live grok: its "agent turn in progress" child,
    or a turn open in the session's events.jsonl."""
    if scan is None:
        scan = ProcScan()
    if _turn_in_children(pid, scan.ppids, scan.cmd) or _turn_in_events(sid, pid):
        return "working"
    return "idle"


def live_state(live):
    """This server's own entry: starting, running, stopping, or None.

    None: no entry, or grok already exited (the reader pops it).
    stopping: Quit was asked (closed) and grok has not exited yet.
    starting: grok runs and has printed nothing yet.
    """
    if live is None or live.proc.poll() is not None:
        return None
    if live.closed:
        return "stopping"
    if not live.buffer and not live.trimmed:
        return "starting"
    return "running"


def session_state(sid, with_turn=True, scan=None):
    """The one answer to "who runs this session", for every handler and page.

    state: stopped, folder-missing (stopped, and its saved folder is gone),
    starting, running-idle, running-working, stopping, held-by-cli or
    held-by-other-server. pid: the grok it names.
    holder: another grok on this session (session_holder). Any holder makes
    the state held-by-*, also when this server runs a grok on it too. here:
    this server's own grok is starting or running. With here, pid and turn
    are this server's grok, pages attach to it as usual and show the holder
    only as a warning (chat status, list row note); without it pid and turn
    are the holder's and it refuses Resume. turn: working or idle for any
    state with a live grok except stopping, when with_turn.
    """
    with LIVE_LOCK:
        live = LIVE.get(sid)
        spawning = sid in STARTING
    here = live_state(live)
    if scan is None:
        scan = ProcScan()
    holder = session_holder(sid, scan)
    out = {"id": sid, "state": "stopped", "pid": None, "turn": None, "holder": holder,
           "here": here in ("starting", "running")}
    if spawning and not here:
        out["state"] = "starting"
        return out
    if here == "stopping":
        out["state"] = "stopping"
        out["pid"] = live.proc.pid
        return out
    if here:
        out["pid"] = live.proc.pid
        turn = grok_turn(live.proc.pid, scan, sid) if with_turn and here == "running" else "idle"
        out["turn"] = turn
        out["state"] = "starting" if here == "starting" else "running-" + turn
        if holder:
            out["state"] = holder_state(holder)
        return out
    if holder:
        out["state"] = holder_state(holder)
        out["pid"] = holder["pid"]
        if with_turn:
            out["turn"] = grok_turn(holder["pid"], scan, sid)
        return out
    row = find_session(sid)
    if row is not None and folder_missing(row.get("cwd")):
        out["state"] = "folder-missing"
    return out


def wait_for_spawn(sid):
    # A spawn in flight has no LIVE entry, and it runs with LIVE_LOCK released.
    # An attach that asks now would see the session as ended. Wait here, with no
    # lock held, as attach did when the spawn held LIVE_LOCK. STOP ends the wait:
    # open_live then drops sid from STARTING.
    while True:
        with LIVE_LOCK:
            if sid not in STARTING:
                return
        time.sleep(0.05)


def settled_state(sid, with_turn=True):
    """session_state once no start of sid is in flight.

    Every reply that could say "ended" (chat page, /term, /holder, /resume)
    reads this: a start that began after wait_for_spawn reads "starting" with
    nothing here yet, so wait for it too and look again.
    """
    while True:
        wait_for_spawn(sid)
        state = session_state(sid, with_turn=with_turn)
        if state["state"] != "starting" or state["here"]:
            return state


UNSAVED_TEXT = "This session was never saved, so it cannot be resumed."
# No summary.json: grok exited before it saved this session (#44), or the id
# was never a session. Resume can never work for it.
UNSAVED_REPLY = {"ok": False, "unsaved": True, "state": "unsaved", "error": UNSAVED_TEXT}


def resume_reply(sid, cols=80, rows=24):
    # /resume reply (code, body), or None when a start of sid began after this
    # request looked (open_live: SessionBusy "starting"): look again once done.
    state = settled_state(sid, with_turn=False)
    if running_here(state):
        return (200, {"ok": True, "id": sid})
    if state["state"] == "stopping":
        return (409, {"ok": False, "stopping": True, "state": "stopping",
                      "error": "session is still stopping; try again in a moment"})
    if state["holder"]:
        return (409, {"ok": False, "held": True, "state": state["state"],
                      "error": "session is already running"})
    row = find_session(sid)
    if row is None:
        if summary_state(sid) == "missing":
            return (404, UNSAVED_REPLY)
        # A summary that cannot be read now, or a sessions folder that cannot
        # be listed: no proof it was never saved, so a later Resume may work.
        return (404, {"ok": False, "error": "unknown session"})
    cwd = row.get("cwd")
    # Also a folder deleted after session_state looked.
    if folder_missing(cwd):
        return (409, {"ok": False, "state": "folder-missing", "cwd": cwd,
                      "error": folder_missing_text(cwd)})
    if not existing_dir(cwd):
        return (400, {"ok": False, "error": "session cwd is not an existing absolute directory"})
    try:
        cmd = grok_argv(None, None, cwd, sid)
        open_live(sid, cmd, cwd, cols, rows)
    except SessionBusy as exc:
        if exc.state == "starting":
            return None
        return (409, {"ok": False, "state": exc.state, "held": exc.state != "stopping",
                      "stopping": exc.state == "stopping", "error": str(exc)})
    except (RuntimeError, OSError) as exc:
        return (400, {"ok": False, "error": str(exc)[:300]})
    return (200, {"ok": True, "id": sid})


def folder_missing_text(cwd):
    return ("The folder this session ran in no longer exists:\n%s\n\n"
            "grok resumes a session in its own folder, so Resume cannot work "
            "until that folder is back." % cwd)


def running_here(state):
    """This server's own grok is starting or running (alone, or beside a holder)."""
    return bool(state.get("here"))


def _cmdline_session(raw):
    # First argv token that is a session id on disk. That grok owns no other.
    for part in raw.split(b"\0"):
        if not part:
            continue
        try:
            token = part.decode("ascii")
        except UnicodeDecodeError:
            continue
        if not SID_TOKEN_RE.match(token) or not SID_RE.match(token):
            continue
        if session_dir_for(token):
            return token
    return None


def _fd_session(pid, scan):
    # Lowest fd number, not lexical order. Other session files do not count.
    root = os.path.abspath(str(sessions_root()))
    prefix = root + os.sep
    for _num, target in scan.fd_targets(pid):
        if not target.endswith("/events.jsonl") or not target.startswith(prefix):
            continue
        sid = os.path.basename(os.path.dirname(target))
        if not SID_TOKEN_RE.match(sid) or not SID_RE.match(sid):
            continue
        if not session_dir_for(sid):
            continue
        return sid
    return None


def dashboard_owners(scan=None):
    """Session id -> pid for a live grok that owns it (discovery only).

    Command-line session id wins and blocks every other file that grok has
    open. With no such argument, the session is the one in the lowest
    events.jsonl fd under the sessions directory. The state of each comes
    from session_state (list_states). Does not start or signal a process,
    and does not read environ.
    """
    if scan is None:
        scan = ProcScan()
    groks = [(pid, scan.cmdline(pid)) for pid in scan.groks]
    owned = {}
    need_fd = []
    for pid, raw in groks:
        sid = _cmdline_session(raw)
        if sid:
            if sid not in owned:
                owned[sid] = pid
            continue
        need_fd.append(pid)
    for pid in need_fd:
        sid = _fd_session(pid, scan)
        if not sid or sid in owned:
            continue
        owned[sid] = pid
    return owned


def list_states(scan=None):
    """Session id -> session_state for each session with a live grok here or on this host.

    One /proc pass (ProcScan) serves every session in the list.
    """
    if scan is None:
        scan = ProcScan()
    sids = set(dashboard_owners(scan))
    with LIVE_LOCK:
        sids.update(LIVE)
    out = {}
    for sid in sids:
        state = session_state(sid, scan=scan)
        if state["state"] not in ("stopped", "folder-missing"):
            out[sid] = state
    return out


POLL_SCAN_MAX_AGE = 15.0
_POLL_SCAN_LOCK = threading.Lock()
_POLL_SCAN = {}


def _turn_marked(raw):
    return bool(raw) and _TURN_MARK in raw.replace(b"\0", b" ")


def _proc_ident(pid):
    """(ppid, start time) from one read of /proc/<pid>/stat, or None.

    The start time (field 22) tells a reused pid from the process the
    snapshot saw, even when the new process has the same argv.
    """
    try:
        raw = open("/proc/%d/stat" % int(pid), "rb").read()
    except (OSError, ValueError):
        return None
    fields = raw[raw.rfind(b")") + 2:].split()
    if len(fields) < 20:
        return None
    return fields[1], fields[19]


def _poll_snapshot(scan):
    # Watched: every grok, every turn-mark process, and their ancestors, by
    # argv, ppid and start time. A grok quitting, a turn ending, a pid taken
    # by another process (even with the same argv), or a reparent changes one.
    watch = {}
    for pid in list(scan.groks) + [p for p, raw in scan.cmd.items() if _turn_marked(raw)]:
        for _ in range(64):
            if pid in watch or pid not in scan.ppids:
                break
            ident = _proc_ident(pid)
            if ident is not None and ident[0] != str(scan.ppids[pid]).encode():
                ident = None  # changed since the scan read it: the next check rescans
            watch[pid] = (scan.cmd.get(pid, b""), ident)
            pid = scan.ppids[pid]
    return {"scan": scan, "at": time.monotonic(), "watch": watch}


def _poll_snapshot_valid(snap):
    # Every argv is read again (a process can exec into grok at any time);
    # stat is read only for watched pids, not for every pid as ProcScan does.
    if time.monotonic() - snap["at"] > POLL_SCAN_MAX_AGE:
        return False
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    watch = snap["watch"]
    me = os.getpid()
    seen = 0
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        raw = read_proc_cmdline(pid)
        if pid in watch:
            argv, ident = watch[pid]
            if raw != argv or ident is None or _proc_ident(pid) != ident:
                return False
            seen += 1
        elif pid != me and (grok_cmdline(raw) or _turn_marked(raw)):
            return False
    return seen == len(watch)


def poll_scan():
    """ProcScan for the two polls (/session-info?id=, /list-rows) only (#42).

    Reuses the last full /proc pass while nothing it depends on changed
    (_poll_snapshot_valid), so an unchanged poll reads each argv but no
    stat. own() and open files are read again per call.
    Every action and page load keeps its own fresh ProcScan. No lock is
    held while scanning.
    """
    with _POLL_SCAN_LOCK:
        snap = _POLL_SCAN.get("snap")
    if snap is None or not _poll_snapshot_valid(snap):
        snap = _poll_snapshot(ProcScan())
        with _POLL_SCAN_LOCK:
            _POLL_SCAN["snap"] = snap
    view = copy.copy(snap["scan"])
    view._own = None
    view._fds = {}
    return view


# summary.json updated_at is ISO-8601, for example
# 2026-11-02T16:42:52.714510437Z. The fraction is optional. The zone is Z or a numeric offset.
_UPDATED_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?([Zz]|[+-]\d{2}:\d{2}(?::\d{2})?)$"
)


def dashboard_stamp(value):
    """Local yyyy-mm-dd hh:mm:ss and unix seconds, or blanks.

    Only the ISO-8601 shape above converts. A missing or other value stays
    blank so the page does not invent a clock time.
    """
    if not isinstance(value, str):
        return "", ""
    match = _UPDATED_RE.match(value.strip())
    if not match:
        return "", ""
    year, month, day, hour, minute, second, frac, zone = match.groups()
    try:
        micro = int(((frac or "") + "000000")[:6])
        if zone in ("Z", "z"):
            tz = timezone.utc
        else:
            sign = 1 if zone[0] == "+" else -1
            parts = zone[1:].split(":")
            offset = timedelta(
                hours=int(parts[0]),
                minutes=int(parts[1]),
                seconds=int(parts[2]) if len(parts) > 2 else 0,
            )
            tz = timezone(sign * offset)
        moment = datetime(
            int(year), int(month), int(day),
            int(hour), int(minute), int(second), micro,
            tzinfo=tz,
        )
    except (ValueError, OverflowError):
        return "", ""
    local = moment.astimezone()
    return local.strftime("%Y-%m-%d %H:%M:%S"), str(int(moment.timestamp()))


def dashboard_sort_key(row):
    _shown, stamp = dashboard_stamp(row.get("updated") or "")
    if not stamp:
        return (1, 0, row.get("id") or "")
    return (0, -int(stamp), row.get("id") or "")


def dashboard_head(section):
    cols = (
        ("updated", "last update"),
        ("title", "session title"),
        ("sid", "session id"),
        ("cwd", "working directory"),
    )
    buttons = []
    for key, label in cols:
        text = label + " ↓" if key == "updated" else label
        buttons.append(
            '<button type="button" data-col="%s" data-label="%s">%s</button>'
            % (key, label, text)
        )
    return '<div class="head" data-section="%s">%s</div>' % (section, "".join(buttons))


def conflict_note(state):
    """List marker: a stopping session, or two groks on one session (this server's and a holder)."""
    if state["state"] == "stopping":
        return "stopping"
    if not state.get("here") or not state.get("holder"):
        return ""
    kind = state["holder"].get("kind")
    if kind == "cli":
        return "also open in a CLI"
    if kind == "web":
        return "also open in another Ergosphere server"
    return "also open in a grok with no terminal"


def dashboard_session_row(section, seq, row, pid, hidden=False, note=""):
    title = row.get("title") if isinstance(row.get("title"), str) else ""
    sid = row.get("id") if isinstance(row.get("id"), str) else ""
    cwd = row.get("cwd") if isinstance(row.get("cwd"), str) else ""
    shown, stamp = dashboard_stamp(row.get("updated") or "")
    href = "/chat?resume=" + sid
    esc_href = html.escape(href, quote=True)
    pid_attr = ""
    if pid is not None:
        pid_attr = ' data-pid="%d"' % int(pid)
    hide_attr = " hidden" if hidden else ""
    inner = (
        '<span class="c-updated">%s</span><span class="c-title">%s</span>'
        '<span class="c-sid">%s</span><span class="c-cwd">%s</span>'
    ) % (
        html.escape(shown),
        html.escape(title or "(no title)") + (" [%s]" % html.escape(note) if note else ""),
        html.escape(sid),
        html.escape(cwd),
    )
    return (
        '<a class="row session" href="%s" data-open="%s" data-kind="session" '
        'data-section="%s" data-seq="%d" data-updated="%s" data-title="%s" '
        'data-sid="%s" data-cwd="%s"%s%s>%s</a>'
    ) % (
        esc_href,
        esc_href,
        section,
        seq,
        html.escape(stamp, quote=True),
        html.escape(title, quote=True),
        html.escape(sid, quote=True),
        html.escape(cwd, quote=True),
        pid_attr,
        hide_attr,
        inner,
    )


def script_json(value):
    # JSON text inside a script element. Escape so a path cannot close the tag.
    text = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def dashboard_cwd_choices(cwd_defaults):
    # Directory choices for the form. Not agents, and not written into
    # ergosphere.json.
    ordered = []
    if isinstance(cwd_defaults, dict):
        ordered.extend(cwd_defaults.values())
    choices = []
    seen = set()
    for path in ordered:
        if not isinstance(path, str) or not path or path in seen:
            continue
        seen.add(path)
        choices.append(path)
    return choices


def list_rows_tag(sessions, owners=None):
    """Change tag of the list rows, from the same inputs, without the HTML."""
    if owners is None:
        owners = list_states()
    missing = missing_folders(row.get("cwd") for row in sessions)
    key = [
        sorted([sid, st["turn"] == "working", st["pid"], conflict_note(st)] for sid, st in owners.items()),
        [[row.get(k) for k in ("id", "title", "cwd", "updated")] + [row.get("cwd") in missing]
         for row in sessions],
    ]
    text = json.dumps(key, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def dashboard_rows(sessions, owners=None):
    # summary.json has updated_at, not Working or Idle. Those come from
    # session_state of the live groks. A session with no live grok stays
    # under Older sessions. Every older summary is in the page; the script
    # shows 20, then 50 more. The page polls /list-rows for this HTML.
    if owners is None:
        owners = list_states()
    by_id = {}
    for row in sessions:
        by_id[row["id"]] = row

    def owned_row(sid):
        row = by_id.get(sid)
        if row:
            return row
        extra = find_session(sid)
        if extra:
            return extra
        return {"id": sid, "title": "", "cwd": "", "updated": ""}

    work = []
    idle = []
    for sid in owners:
        info = owners[sid]
        row = owned_row(sid)
        item = (row, info["pid"], conflict_note(info))
        if info["turn"] == "working":
            work.append(item)
        else:
            idle.append(item)
    work.sort(key=lambda item: dashboard_sort_key(item[0]))
    idle.sort(key=lambda item: dashboard_sort_key(item[0]))
    older = [row for row in sessions if row["id"] not in owners]
    older.sort(key=dashboard_sort_key)
    blocks = [
        '<a class="row selected" href="#new-agent" data-kind="new">+ New Agent</a>',
        '<div class="bar"></div>',
        '<h2 class="group" id="count-working">Working now: %d</h2>' % len(work),
        dashboard_head("working"),
        '<div class="sec" id="sec-working">',
        '<div class="empty"%s>- none -</div>' % ("" if not work else " hidden"),
    ]
    for seq, (row, pid, note) in enumerate(work):
        blocks.append(dashboard_session_row("working", seq, row, pid, note=note))
    blocks.append("</div>")
    blocks.append('<div class="bar"></div>')
    blocks.append('<h2 class="group" id="count-idle">Idle Sessions: %d</h2>' % len(idle))
    blocks.append(dashboard_head("idle"))
    blocks.append('<div class="sec" id="sec-idle">')
    blocks.append('<div class="empty"%s>- none -</div>' % ("" if not idle else " hidden"))
    for seq, (row, pid, note) in enumerate(idle):
        blocks.append(dashboard_session_row("idle", seq, row, pid, note=note))
    blocks.append("</div>")
    blocks.append('<div class="bar"></div>')
    blocks.append('<h2 class="group">Older Sessions</h2>')
    blocks.append(dashboard_head("older"))
    blocks.append('<div class="sec" id="sec-older">')
    blocks.append('<div class="empty"%s>- none -</div>' % ("" if not older else " hidden"))
    missing = missing_folders(row.get("cwd") for row in older)
    for seq, row in enumerate(older):
        blocks.append(dashboard_session_row(
            "older", seq, row, None, seq >= OLDER_WINDOW,
            note="folder missing" if row.get("cwd") in missing else "",
        ))
    if len(older) > OLDER_WINDOW:
        blocks.append(
            '<a class="more" id="load-more" href="#load-more" data-kind="more">[load more]</a>'
        )
    blocks.append("</div>")
    return "\n".join(blocks)


def dashboard_page(sessions, agents, cwd_defaults, owners=None):
    rows_html = dashboard_rows(sessions, owners)
    body = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ergosphere</title>
<link rel="stylesheet" href="/vendor/xterm.css">
<style>
body { background: #000; color: #fff; font: 14px/1.45 ui-monospace, monospace; margin: 0; padding: 0.6rem 0.8rem 3rem; }
a, a:visited, a:hover, a:active { color: #fff; }
h2.group { font-size: 14px; font-weight: normal; color: #fff; margin: 0.4rem 0; }
input, button, select { font: inherit; color: #fff; background: #000; border: 1px solid #fff; }
input:focus, button:focus, select:focus, a:focus { outline: 1px solid #fff; }
#find-bar { display: flex; align-items: center; width: 36rem; max-width: 100%; margin: 0 0 0.6rem; box-sizing: border-box; background: #000; color: #fff; border: 1px solid #fff; font: inherit; }
#find-bar .find-mark { flex: 0 0 auto; display: flex; align-items: center; padding: 0 0.45rem; background: #000; color: #fff; line-height: 0; }
#find { display: block; flex: 1 1 auto; width: auto; min-width: 0; margin: 0; border: 0; background: #000; color: #fff; font: inherit; }
#find:focus { outline: none; }
#find-bar:focus-within { outline: 1px solid #fff; }
.bar { height: 1px; background: #fff; width: 100%; margin: 0.35rem 0; }
.head, a.row.session { display: grid; grid-template-columns: 19ch minmax(0, 1.3fr) minmax(0, 1.6fr) minmax(0, 2fr); column-gap: 0.8rem; align-items: baseline; }
.head { margin: 0.15rem 0; }
.head button { border: 0; text-align: left; padding: 0.12rem 0.35rem; cursor: pointer; }
a.row { display: block; padding: 0.12rem 0.35rem; color: #fff; text-decoration: none; scroll-margin-bottom: 2.6rem; }
a.row[data-kind="new"], a.more { display: inline-block; width: auto; }
a.more { color: #fff; text-decoration: none; padding: 0.12rem 0.35rem; }
a.more.selected, a.more.selected:visited, a.more.selected:hover { background: #fff; color: #000; }
a.more[hidden] { display: none; }
a.row.session span { overflow-wrap: anywhere; }
a.row[hidden] { display: none; }
a.row.selected, a.row.selected:visited, a.row.selected:hover { background: #fff; color: #000; }
a.row.selected span { color: #000; }
.empty { color: #fff; padding: 0.12rem 0.35rem; text-align: center; }
#corner { position: absolute; top: 0.6rem; right: 0.8rem; font-size: 11px; line-height: 1.45; color: #fff; }
footer { position: fixed; left: 0; right: 0; bottom: 0; width: 100%; box-sizing: border-box; background: #000; color: #fff; padding: 0.4rem 0.8rem; z-index: 4; }
#new-agent { position: fixed; z-index: 3; left: 50%; top: 18%; transform: translateX(-50%); width: 36rem; max-width: calc(100% - 2rem); box-sizing: border-box; background: #000; color: #fff; border: 1px solid #fff; padding: 0.8rem 1rem; }
#new-agent[hidden] { display: none; }
#new-agent label { display: block; margin: 0.45rem 0; }
#new-agent input, #new-agent select { display: block; width: 100%; box-sizing: border-box; margin-top: 0.15rem; }
#new-agent input:focus, #new-agent select:focus, #new-agent button:focus { background: #fff; color: #000; }
#new-agent button { margin-top: 0.6rem; }
#new-agent .pair { display: flex; gap: 0.8rem; margin: 0.45rem 0; }
#new-agent .pair label { display: flex; align-items: center; gap: 0.45rem; flex: 1 1 0; min-width: 0; margin: 0; }
#new-agent .pair select { display: block; width: auto; flex: 1 1 auto; min-width: 0; margin-top: 0; }
#new-agent .line { display: flex; align-items: center; flex-wrap: nowrap; gap: 0.75rem; margin: 0.45rem 0; }
#new-agent .line label { display: flex; align-items: center; gap: 0.35rem; margin: 0; white-space: nowrap; }
#new-agent .line input[type="radio"] { appearance: none; -webkit-appearance: none; display: inline-block; width: 0.95rem; height: 0.95rem; min-width: 0.95rem; margin: 0; padding: 0; flex: 0 0 auto; border: 1px solid #fff; border-radius: 50%; background: #000; color: #fff; box-sizing: border-box; }
#new-agent .line input[type="radio"]:focus { outline: 1px solid #fff; background: #000; color: #fff; }
#new-agent .line input[type="radio"]:checked, #new-agent .line input[type="radio"]:checked:focus { background: radial-gradient(circle, #000 0 28%, #fff 32% 100%); color: #fff; }
#new-agent .na-error[hidden] { display: none; }
#new-agent .na-note { font-size: 0.85em; opacity: 0.8; margin: 0.2rem 0; }
#new-agent .combo { position: relative; display: block; }
#new-agent .combo-list { position: absolute; z-index: 6; left: 0; right: 0; top: 100%; margin: 0; padding: 0; max-height: 14rem; overflow: auto; background: #000; color: #fff; border: 1px solid #fff; font: inherit; }
#new-agent .combo-list[hidden] { display: none; }
#new-agent .combo-list .opt { font: inherit; color: #fff; background: #000; padding: 0 2px; line-height: 1.45; margin: 0; cursor: pointer; overflow-wrap: anywhere; }
#new-agent .combo-list .opt.hi { background: #fff; color: #000; }
@media (max-width: 40rem) {
#corner { position: static; text-align: right; margin: 0 0 0.4rem; }
.head, a.row.session { grid-template-columns: 19ch minmax(0, 1fr); }
.head button[data-col="sid"], a.row.session .c-sid { display: none; }
.head button[data-col="cwd"], a.row.session .c-cwd { grid-column: 1 / -1; }
a.row.session .c-cwd { padding-left: 2ch; }
footer { display: none; }
}
</style>
</head>
<body>
<div id="corner"><a id="settings-link" href="/settings">Settings</a> | <span id="version">v@@VERSION@@</span></div>
<div id="find-bar"><span class="find-mark" aria-hidden="true"><svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="#fff" stroke-width="1.6" aria-hidden="true" focusable="false"><circle cx="6.5" cy="6.5" r="4.25" fill="none"/><path d="M9.8 9.8 L13.2 13.2" fill="none" stroke="#fff" stroke-linecap="round"/></svg></span><input id="find" type="search" autocomplete="off" aria-label="Filter sessions"></div>
<div class="rows" id="rows">
@@ROWS@@
</div>
<div id="new-agent" hidden>
<form id="new-form" action="#new-agent">
<label>Agent <span class="combo"><input id="na-agent" name="agent" autocomplete="off"><div class="combo-list" id="na-agent-list" hidden></div></span></label>
<label>Working directory <span class="combo"><input id="na-cwd" name="cwd" autocomplete="off"><div class="combo-list" id="na-cwd-list" hidden></div></span></label>
<div class="pair">
<label>Model <select id="na-model" name="model"><option value="" selected>grok default</option></select></label>
<label>Effort <select id="na-effort" name="effort"><option value="" selected>grok default</option><option value="low">low</option><option value="medium">medium</option><option value="high">high</option><option value="xhigh">xhigh</option></select></label>
</div>
<div class="na-note">grok saves a model or effort you choose as its new default.</div>
<div id="na-error" class="na-error" hidden></div>
<div class="line">Approval
<label><input type="radio" name="approval" value="ask" checked> ask</label>
<label><input type="radio" name="approval" value="auto"> auto</label>
<label><input type="radio" name="approval" value="always-approve"> always approve</label>
</div>
<button type="submit" id="na-create">Create</button>
</form>
</div>
<footer>↑/↓ select | Enter: open | Ctrl+Enter: new tab | Alt+N new agent</footer>
<script src="/vendor/xterm.js"></script>
<script src="/vendor/addon-fit.js"></script>
<script>
var cwdDefaults = @@CWD@@;
var agentNames = @@AGENTS@@;
var cwdChoices = @@CWDS@@;
// grok's saved defaults (~/.grok/config.toml), known before /models answers.
var savedDefaults = @@SAVED@@;
var rows = [];
var selectedEl = null;
var listState = {
  "na-agent": {q: "", hi: -1, items: []},
  "na-cwd": {q: "", hi: -1, items: []}
};
if (!agentNames || typeof agentNames.length !== "number") agentNames = [];
if (!cwdChoices || typeof cwdChoices.length !== "number") cwdChoices = [];
if (!savedDefaults || typeof savedDefaults !== "object") savedDefaults = {};
var defaultEfforts = ["low", "medium", "high", "xhigh"];
var modelRows = [];
var modelFetch = 0;
// One launch at a time: "idle" or "launching".  While launching the dialog
// stays open and says so; Escape and a second Create never act silently.
var launchState = "idle";
// True once the user changes the effort / the model in this dialog opening.
// Only a field the user changed is sent as chosen ("touched"); the server
// passes no flag for the others, so grok keeps its own current defaults.
var effortPicked = false;
var modelPicked = false;
var sortState = {
  working: {col: "updated", dir: "desc"},
  idle: {col: "updated", dir: "desc"},
  older: {col: "updated", dir: "desc"}
};
var olderLimit = @@OLDER_WINDOW@@;
var olderStep = @@OLDER_STEP@@;
function rowClass(el, on) {
  var base = el.getAttribute("data-kind") === "session" ? "row session" : "row";
  return on ? base + " selected" : base;
}
function visibleRows() {
  var all = document.querySelectorAll("a.row, a.more");
  var out = [];
  var i;
  for (i = 0; i < all.length; i++) {
    if (!all[i].hidden) out.push(all[i]);
  }
  return out;
}
function paint() {
  var all = document.querySelectorAll("a.row, a.more");
  var i;
  for (i = 0; i < all.length; i++) {
    if (all[i].getAttribute("data-kind") === "more") {
      all[i].className = all[i] === selectedEl ? "more selected" : "more";
    } else {
      all[i].className = rowClass(all[i], all[i] === selectedEl);
    }
  }
  if (selectedEl && selectedEl.scrollIntoView && !refreshing) {
    selectedEl.scrollIntoView({block: "nearest"});
  }
}
function sync() {
  // swapRows sorts and filters the new rows in several steps: pick the
  // selection once, after all of them, not while older rows are still hidden.
  if (swapping) return;
  rows = visibleRows();
  var i, found = false;
  for (i = 0; i < rows.length; i++) {
    if (rows[i] === selectedEl) found = true;
  }
  if (!found) selectedEl = rows.length ? rows[0] : null;
  paint();
}
function dialogOpen() {
  var el = document.getElementById("new-agent");
  return el && !el.hidden;
}
function comboSource(inputId) {
  if (inputId === "na-agent") return agentNames;
  return cwdChoices;
}
function renderList(inputId) {
  var st = listState[inputId];
  var src = comboSource(inputId);
  var q = (st.q || "").toLowerCase();
  var items = [];
  var i;
  var text;
  var box = document.getElementById(inputId + "-list");
  if (!q) {
    st.items = [];
    st.hi = -1;
    if (box) {
      box.textContent = "";
      box.hidden = true;
    }
    return;
  }
  for (i = 0; i < src.length; i++) {
    text = src[i];
    if (typeof text !== "string") continue;
    if (text.toLowerCase().indexOf(q) !== -1) items.push(text);
  }
  st.items = items;
  if (st.hi >= items.length) st.hi = items.length ? items.length - 1 : -1;
  if (!box) return;
  box.textContent = "";
  if (!items.length) {
    box.hidden = true;
    return;
  }
  for (i = 0; i < items.length; i++) {
    var opt = document.createElement("div");
    opt.className = i === st.hi ? "opt hi" : "opt";
    opt.setAttribute("data-value", items[i]);
    opt.textContent = items[i];
    box.appendChild(opt);
  }
  box.hidden = false;
  if (st.hi >= 0 && box.children[st.hi] && box.children[st.hi].scrollIntoView) {
    box.children[st.hi].scrollIntoView({block: "nearest"});
  }
}
function hideList(inputId) {
  var box = document.getElementById(inputId + "-list");
  if (box) box.hidden = true;
}
function showList(inputId) {
  listState[inputId].q = document.getElementById(inputId).value;
  listState[inputId].hi = -1;
  renderList(inputId);
}
function applyChoice(inputId, value) {
  document.getElementById(inputId).value = value;
  if (inputId === "na-agent") fillNewCwd();
}
function moveList(inputId, dir) {
  var st = listState[inputId];
  var box = document.getElementById(inputId + "-list");
  if (!box || box.hidden || !st.items.length) return false;
  var next = st.hi;
  var n = st.items.length;
  if (next < 0) next = dir > 0 ? 0 : n - 1;
  else next += dir;
  if (next < 0) next = 0;
  if (next >= n) next = n - 1;
  st.hi = next;
  applyChoice(inputId, st.items[next]);
  renderList(inputId);
  return true;
}
function onComboInput(inputId) {
  listState[inputId].q = document.getElementById(inputId).value;
  listState[inputId].hi = -1;
  renderList(inputId);
  if (inputId === "na-agent") fillNewCwd();
}
function pickOption(opt) {
  var box = opt.parentNode;
  if (!box || !box.id || box.id.slice(-5) !== "-list") return;
  var inputId = box.id.slice(0, -5);
  if (!listState[inputId]) return;
  var value = opt.getAttribute("data-value");
  if (value === null) return;
  applyChoice(inputId, value);
  var st = listState[inputId];
  var i;
  st.hi = -1;
  for (i = 0; i < st.items.length; i++) {
    if (st.items[i] === value) st.hi = i;
  }
  renderList(inputId);
}
function setModelError(text) {
  var el = document.getElementById("na-error");
  if (!el) return;
  if (text) {
    el.hidden = false;
    el.textContent = text;
  } else {
    el.hidden = true;
    el.textContent = "";
  }
}
function fillSelect(id, values, keep, prefer) {
  var sel = document.getElementById(id);
  var current = keep ? sel.value : "";
  var i, opt, found = false, first = "", hasPrefer = false;
  sel.textContent = "";
  if (!prefer) {
    opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "";
    sel.appendChild(opt);
  }
  for (i = 0; i < values.length; i++) {
    if (typeof values[i] !== "string" || !values[i]) continue;
    if (!first) first = values[i];
    if (prefer && values[i] === prefer) hasPrefer = true;
    opt = document.createElement("option");
    opt.value = values[i];
    opt.textContent = values[i];
    if (current && values[i] === current) found = true;
    sel.appendChild(opt);
  }
  if (found) sel.value = current;
  else if (prefer && hasPrefer) sel.value = prefer;
  else if (prefer) sel.value = first;
  else sel.value = "";
}
function effortsFor(modelId) {
  var i, row, levels;
  for (i = 0; i < modelRows.length; i++) {
    row = modelRows[i];
    if (!row || row.id !== modelId) continue;
    levels = row.efforts;
    if (levels && typeof levels.length === "number" && levels.length) return levels;
  }
  return defaultEfforts;
}
function applyModelList(data) {
  var rows = [];
  var i, row, levels, j, level;
  modelRows = [];
  if (data && data.models && typeof data.models.length === "number") {
    for (i = 0; i < data.models.length; i++) {
      row = data.models[i];
      if (!row || typeof row.id !== "string" || !row.id) continue;
      levels = [];
      if (row.efforts && typeof row.efforts.length === "number") {
        for (j = 0; j < row.efforts.length; j++) {
          level = row.efforts[j];
          if (typeof level === "string" && level) levels.push(level);
        }
      }
      rows.push(row.id);
      modelRows.push({id: row.id, efforts: levels});
    }
  }
  if (data && data.efforts && typeof data.efforts.length === "number" && data.efforts.length) {
    defaultEfforts = [];
    for (i = 0; i < data.efforts.length; i++) {
      if (typeof data.efforts[i] === "string" && data.efforts[i]) defaultEfforts.push(data.efforts[i]);
    }
    if (!defaultEfforts.length) defaultEfforts = ["low", "medium", "high", "xhigh"];
  }
  // Never preselect a value that would not be sent.  Untouched fields show
  // "grok default" (value "", no flag; grok uses its saved value, named in
  // the label when known).  Only the user's own pick is kept.
  if (data && data.defaults && typeof data.defaults === "object") savedDefaults = data.defaults;
  var effortSel = document.getElementById("na-effort");
  var picked = effortPicked ? effortSel.value : "";
  fillSelect("na-model", rows, false);
  var levels = effortsFor(document.getElementById("na-model").value || savedDefaults.model);
  fillSelect("na-effort", levels, false);
  if (picked && levels.indexOf(picked) !== -1) effortSel.value = picked;
  else effortPicked = false;
  labelDefaults();
  if (data && data.agents && typeof data.agents.length === "number") {
    agentNames = [];
    for (i = 0; i < data.agents.length; i++) {
      if (typeof data.agents[i] === "string") agentNames.push(data.agents[i]);
    }
    var box = document.getElementById("na-agent-list");
    if (box && !box.hidden) renderList("na-agent");
  }
  if (data && data.ok === false) {
    setModelError((typeof data.error === "string" && data.error) ? data.error : "model list failed");
  } else {
    setModelError("");
  }
}
// The blank option of each select means "no flag": grok's own default.
function labelDefaults() {
  var pairs = [["na-model", savedDefaults.model], ["na-effort", savedDefaults.effort]];
  var i, sel, saved;
  for (i = 0; i < pairs.length; i++) {
    sel = document.getElementById(pairs[i][0]);
    saved = typeof pairs[i][1] === "string" ? pairs[i][1] : "";
    if (sel.options.length && sel.options[0].value === "") {
      sel.options[0].textContent = saved ? "grok default (" + saved + ")" : "grok default";
    }
  }
}
function loadModels() {
  modelFetch += 1;
  var token = modelFetch;
  setModelError("");
  fillSelect("na-model", [], false);
  fillSelect("na-effort", defaultEfforts, false);
  labelDefaults();
  fetch("/models", {cache: "no-store"}).then(function (resp) {
    if (!resp.ok) throw new Error("model list failed");
    return resp.json();
  }).then(function (data) {
    if (token !== modelFetch || !dialogOpen()) return;
    applyModelList(data);
  }).catch(function () {
    if (token !== modelFetch || !dialogOpen()) return;
    modelRows = [];
    fillSelect("na-model", [], false);
    fillSelect("na-effort", defaultEfforts, true);
    if (!document.getElementById("na-effort").value) effortPicked = false;
    labelDefaults();
    setModelError("model list failed");
  });
}
function openNew() {
  if (launchState === "launching") return;
  effortPicked = false;
  modelPicked = false;
  document.getElementById("na-agent").value = "";
  document.getElementById("na-cwd").value = "";
  setApproval("ask");
  listState["na-agent"].q = "";
  listState["na-agent"].hi = -1;
  listState["na-cwd"].q = "";
  listState["na-cwd"].hi = -1;
  hideList("na-agent");
  hideList("na-cwd");
  document.getElementById("new-agent").hidden = false;
  document.getElementById("na-agent").focus();
  loadModels();
}
function closeNew() {
  if (launchState === "launching") {
    setModelError("Starting a session…");
    return;
  }
  hideList("na-agent");
  hideList("na-cwd");
  document.getElementById("new-agent").hidden = true;
}
function fillNewCwd() {
  var agent = document.getElementById("na-agent").value;
  if (Object.prototype.hasOwnProperty.call(cwdDefaults, agent)) {
    document.getElementById("na-cwd").value = cwdDefaults[agent];
  }
}
function approvalValue() {
  var nodes = document.querySelectorAll('#new-form input[name="approval"]');
  var i;
  for (i = 0; i < nodes.length; i++) {
    if (nodes[i].checked) return nodes[i].value;
  }
  return "ask";
}
function setApproval(value) {
  var nodes = document.querySelectorAll('#new-form input[name="approval"]');
  var i, matched = false;
  for (i = 0; i < nodes.length; i++) {
    nodes[i].checked = nodes[i].value === value;
    if (nodes[i].checked) matched = true;
  }
  if (!matched && nodes.length) nodes[0].checked = true;
}
function openBlank(href) {
  var a = document.createElement("a");
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
}
function setLaunch(state) {
  launchState = state;
  var btn = document.getElementById("na-create");
  if (!btn) return;
  btn.disabled = state === "launching";
  btn.textContent = state === "launching" ? "Starting…" : "Create";
}
// grok starts at the size the chat page's terminal will fit to (#58): the
// same xterm, font and size, in a hidden box where the chat page puts it (the
// window less its 28px bar, 56px at 40rem wide or less), measured and
// dropped.  Any failure sends no size, so grok starts at 80x24.
function chatTermSize() {
  if (typeof Terminal === "undefined" || typeof FitAddon === "undefined") return null;
  var n = NaN;
  try { n = parseInt(localStorage.getItem("ergosphere.fontSize"), 10); } catch (err) {}
  var fontSize = isNaN(n) ? 14 : Math.max(8, Math.min(28, n));
  var narrow = window.matchMedia && window.matchMedia("(max-width: 40rem)").matches;
  var box = document.createElement("div");
  box.style.cssText = "position: fixed; left: 0; top: 0; visibility: hidden; width: " +
    window.innerWidth + "px; height: " + Math.max(0, window.innerHeight - (narrow ? 56 : 28)) + "px";
  document.body.appendChild(box);
  var t = null;
  try {
    t = new Terminal({fontFamily: "monospace", fontSize: fontSize, scrollback: 5000});
    var f = new FitAddon.FitAddon();
    t.loadAddon(f);
    t.open(box);
    // As the chat page's dropScrollBarGutter: its bar is hidden, so no width.
    if (t._core && t._core.viewport) t._core.viewport.scrollBarWidth = 0;
    var d = f.proposeDimensions();
    return d && d.cols > 0 && d.rows > 0 ? {cols: d.cols, rows: d.rows} : null;
  } catch (err) {
    return null;
  } finally {
    try { if (t) t.dispose(); } catch (err) {}
    box.remove();
  }
}
function launchNew(blank) {
  if (launchState === "launching") {
    setModelError("Already starting a session.");
    return;
  }
  var agent = document.getElementById("na-agent").value.trim();
  var cwd = document.getElementById("na-cwd").value.trim();
  if (!agent && !cwd) {
    setModelError("Choose a working directory.");
    return;
  }
  var payload = {
    agent: agent,
    cwd: cwd,
    approval: approvalValue(),
    model: document.getElementById("na-model").value,
    effort: document.getElementById("na-effort").value,
    touched: []
  };
  if (modelPicked) payload.touched.push("model");
  if (effortPicked) payload.touched.push("effort");
  var size = chatTermSize();
  if (size) {
    payload.cols = size.cols;
    payload.rows = size.rows;
  }
  setLaunch("launching");
  setModelError("");
  fetch("/launch", {
    method: "POST",
    cache: "no-store",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  }).then(function (resp) {
    return resp.json().then(function (data) {
      return {ok: resp.ok, data: data};
    }, function () {
      return {ok: false, data: null};
    });
  }).then(function (res) {
    var data = res.data || {};
    if (!res.ok || typeof data.id !== "string" || !data.id) {
      setLaunch("idle");
      setModelError(typeof data.error === "string" && data.error ? data.error : "could not start");
      return;
    }
    // grok saves what it was started with, so the page's copy of the saved
    // defaults must follow, or a reopened dialog preselects stale values.
    if (modelPicked && payload.model) savedDefaults.model = payload.model;
    if (effortPicked && payload.effort) savedDefaults.effort = payload.effort;
    var href = "/chat?resume=" + encodeURIComponent(data.id);
    if (blank) {
      setLaunch("idle");
      openBlank(href);
      return;
    }
    // Stay "launching" until the page unloads, so no second Create slips in.
    location.href = href;
  }).catch(function () {
    setLaunch("idle");
    setModelError("could not start");
  });
}
function openSelected(blank) {
  if (!selectedEl) return;
  if (selectedEl.getAttribute("data-kind") === "more") {
    revealOlder();
    return;
  }
  if (selectedEl.getAttribute("data-kind") === "new") {
    openNew();
    return;
  }
  var href = selectedEl.getAttribute("data-open");
  if (!href) return;
  if (blank) {
    openBlank(href);
    return;
  }
  location.href = href;
}
function paintSort(section) {
  var st = sortState[section];
  if (!st) return;
  var head = document.querySelector('.head[data-section="' + section + '"]');
  if (!head) return;
  var buttons = head.querySelectorAll("button");
  var i, col, label;
  for (i = 0; i < buttons.length; i++) {
    col = buttons[i].getAttribute("data-col");
    label = buttons[i].getAttribute("data-label") || "";
    if (col === st.col) {
      buttons[i].textContent = label + (st.dir === "asc" ? " ↑" : " ↓");
    } else {
      buttons[i].textContent = label;
    }
  }
}
function sortSection(section, col) {
  var st = sortState[section];
  if (!st) return;
  if (st.col === col) st.dir = st.dir === "asc" ? "desc" : "asc";
  else {
    st.col = col;
    st.dir = col === "updated" ? "desc" : "asc";
  }
  applySort(section);
}
function applySort(section) {
  var st = sortState[section];
  var col = st.col;
  var box = document.getElementById("sec-" + section);
  if (!box) return;
  var items = Array.prototype.slice.call(box.querySelectorAll("a.row"));
  items.sort(function (a, b) {
    var av = a.getAttribute("data-" + col) || "";
    var bv = b.getAttribute("data-" + col) || "";
    var c = 0;
    if (col === "updated") {
      if (!av && !bv) c = 0;
      else if (!av) return 1;
      else if (!bv) return -1;
      else {
        var an = parseInt(av, 10);
        var bn = parseInt(bv, 10);
        c = an === bn ? 0 : (an < bn ? -1 : 1);
        if (st.dir === "desc") c = -c;
      }
    } else {
      av = av.toLowerCase();
      bv = bv.toLowerCase();
      if (av < bv) c = -1;
      else if (av > bv) c = 1;
      if (st.dir === "desc") c = -c;
    }
    if (c) return c;
    return parseInt(a.getAttribute("data-seq") || "0", 10) - parseInt(b.getAttribute("data-seq") || "0", 10);
  });
  var i;
  for (i = 0; i < items.length; i++) box.appendChild(items[i]);
  if (section === "older") paintOlder();
  paintSort(section);
  sync();
}
function olderBlob(node) {
  return ((node.getAttribute("data-title") || "") + "\\n" +
    (node.getAttribute("data-sid") || "") + "\\n" +
    (node.getAttribute("data-cwd") || "")).toLowerCase();
}
function paintOlder() {
  var q = document.getElementById("find").value.toLowerCase();
  var box = document.getElementById("sec-older");
  if (!box) return;
  var nodes = box.querySelectorAll("a.row.session");
  var more = document.getElementById("load-more");
  var i, node, last, remain;
  if (q) {
    for (i = 0; i < nodes.length; i++) {
      nodes[i].hidden = olderBlob(nodes[i]).indexOf(q) === -1;
    }
    if (more) more.hidden = true;
    return;
  }
  remain = false;
  last = null;
  for (i = 0; i < nodes.length; i++) {
    node = nodes[i];
    if (i < olderLimit) {
      node.hidden = false;
      last = node;
    } else {
      node.hidden = true;
      remain = true;
    }
  }
  if (!more) return;
  if (!remain) {
    more.remove();
    return;
  }
  more.hidden = false;
  if (last && last.nextSibling) box.insertBefore(more, last.nextSibling);
  else box.appendChild(more);
}
function revealOlder() {
  olderLimit += olderStep;
  paintOlder();
  paintCounts();
  sync();
}
function paintCounts() {
  var specs = [["working", "Working now"], ["idle", "Idle Sessions"]];
  var s, i, nodes, n, box, empty, el;
  for (s = 0; s < specs.length; s++) {
    box = document.getElementById("sec-" + specs[s][0]);
    nodes = box ? box.querySelectorAll("a.row.session") : [];
    n = 0;
    for (i = 0; i < nodes.length; i++) if (!nodes[i].hidden) n++;
    el = document.getElementById("count-" + specs[s][0]);
    if (el) el.textContent = specs[s][1] + ": " + n;
    empty = box ? box.querySelector(".empty") : null;
    if (empty) empty.hidden = n !== 0;
  }
  box = document.getElementById("sec-older");
  if (!box) return;
  nodes = box.querySelectorAll("a.row.session");
  n = 0;
  for (i = 0; i < nodes.length; i++) if (!nodes[i].hidden) n++;
  empty = box.querySelector(".empty");
  if (empty) empty.hidden = n !== 0;
}
function applyFilter() {
  var q = document.getElementById("find").value.toLowerCase();
  var nodes = document.querySelectorAll("#sec-working a.row.session, #sec-idle a.row.session");
  var i;
  for (i = 0; i < nodes.length; i++) {
    nodes[i].hidden = q !== "" && olderBlob(nodes[i]).indexOf(q) === -1;
  }
  paintOlder();
  paintCounts();
  sync();
}
// The list refreshes itself: every few seconds it fetches the rows from the
// server (the same session state the chat page and Settings read) and swaps
// them in when they changed, keeping the selection, sort, filter and scroll.
var refreshing = false;
var swapping = false;
var rowsTag = "";
// Replacing the rows drops keyboard focus from a sort button or link inside
// them, so swapRows notes which control had it and focuses its replacement.
function focusKey() {
  var el = document.activeElement;
  if (!el || !el.getAttribute || !document.getElementById("rows").contains(el)) return null;
  return {
    tag: el.tagName,
    col: el.getAttribute("data-col"),
    section: el.parentNode ? el.parentNode.getAttribute("data-section") : null,
    sid: el.getAttribute("data-sid"),
    kind: el.getAttribute("data-kind")
  };
}
function restoreFocus(key) {
  if (!key) return;
  var nodes = document.querySelectorAll("#rows button, #rows a");
  var i, n;
  for (i = 0; i < nodes.length; i++) {
    n = nodes[i];
    if (n.tagName !== key.tag) continue;
    if (key.col ? (n.getAttribute("data-col") === key.col &&
                   n.parentNode.getAttribute("data-section") === key.section)
        : (n.getAttribute("data-sid") === key.sid && n.getAttribute("data-kind") === key.kind)) {
      n.focus();
      return;
    }
  }
}
function swapRows(text) {
  var keepSid = selectedEl ? selectedEl.getAttribute("data-sid") : null;
  var keepKind = selectedEl ? selectedEl.getAttribute("data-kind") : null;
  var keepFocus = focusKey();
  document.getElementById("rows").innerHTML = text;
  var all = document.querySelectorAll("a.row, a.more");
  var i;
  selectedEl = null;
  for (i = 0; i < all.length; i++) {
    if (keepSid ? all[i].getAttribute("data-sid") === keepSid
        : (keepKind && all[i].getAttribute("data-kind") === keepKind)) {
      selectedEl = all[i];
      break;
    }
  }
  refreshing = true;
  swapping = true;
  try {
    applySort("working");
    applySort("idle");
    applySort("older");
    applyFilter();
  } finally {
    swapping = false;
    sync();
    refreshing = false;
  }
  // After the sort: moving a row in the document drops its focus too.
  restoreFocus(keepFocus);
}
function refreshRows() {
  if (document.hidden || dialogOpen()) return;
  fetch("/list-rows", {cache: "no-store", headers: {"X-Rows-Tag": rowsTag}}).then(function (resp) {
    if (resp.status !== 200) return null;
    var tag = resp.headers.get("X-Rows-Tag") || "";
    return resp.text().then(function (text) { return {tag: tag, text: text}; });
  }).then(function (res) {
    if (!res || dialogOpen() || res.tag === rowsTag) return;
    rowsTag = res.tag;
    swapRows(res.text);
  }).catch(function () {});
}
setInterval(refreshRows, 4000);
refreshRows();
document.addEventListener("keydown", function (ev) {
  var idx = -1;
  var i;
  if (ev.altKey && !ev.ctrlKey && !ev.metaKey && !ev.shiftKey &&
      (ev.key === "n" || ev.key === "N" || ev.code === "KeyN")) {
    ev.preventDefault();
    if (!dialogOpen()) openNew();
    return;
  }
  if (dialogOpen()) {
    var comboId = "";
    var active = document.activeElement;
    if (active && (active.id === "na-agent" || active.id === "na-cwd")) comboId = active.id;
    if (ev.key === "Escape") {
      ev.preventDefault();
      closeNew();
    } else if ((ev.key === "ArrowDown" || ev.key === "ArrowUp") && comboId) {
      ev.preventDefault();
      moveList(comboId, ev.key === "ArrowDown" ? 1 : -1);
    } else if (ev.key === "Enter") {
      ev.preventDefault();
      if (ev.shiftKey) return;
      if (ev.ctrlKey && (ev.altKey || ev.metaKey)) return;
      if (active && (active.id === "na-model" || active.id === "na-effort")) return;
      launchNew(ev.ctrlKey);
    }
    return;
  }
  if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
    ev.preventDefault();
    rows = visibleRows();
    for (i = 0; i < rows.length; i++) {
      if (rows[i] === selectedEl) idx = i;
    }
    if (ev.key === "ArrowDown" && idx < rows.length - 1) selectedEl = rows[idx + 1];
    if (ev.key === "ArrowUp" && idx > 0) selectedEl = rows[idx - 1];
    paint();
    return;
  }
  if (ev.key === "Enter") {
    if (document.activeElement && document.activeElement.id === "settings-link") return;
    ev.preventDefault();
    if (ev.shiftKey) return;
    if (ev.ctrlKey && (ev.altKey || ev.metaKey)) return;
    openSelected(ev.ctrlKey);
  }
});
document.addEventListener("click", function (ev) {
  var node = ev.target;
  while (node && node !== document) {
    if (node.getAttribute && node.getAttribute("data-kind") === "more") {
      ev.preventDefault();
      revealOlder();
      return;
    }
    if (node.getAttribute && node.getAttribute("data-kind") === "new") {
      ev.preventDefault();
      openNew();
      return;
    }
    node = node.parentNode;
  }
  var btn = ev.target;
  if (!btn || !btn.getAttribute) return;
  var col = btn.getAttribute("data-col");
  if (!col || !btn.parentNode || !btn.parentNode.getAttribute) return;
  var section = btn.parentNode.getAttribute("data-section");
  if (!section) return;
  sortSection(section, col);
});
document.getElementById("find").addEventListener("input", applyFilter);
function bindCombo(inputId) {
  var input = document.getElementById(inputId);
  input.addEventListener("input", function () { onComboInput(inputId); });
  input.addEventListener("blur", function () { hideList(inputId); });
}
bindCombo("na-agent");
bindCombo("na-cwd");
document.getElementById("na-agent").addEventListener("change", fillNewCwd);
document.getElementById("na-effort").addEventListener("change", function () {
  effortPicked = true;
});
// Back from a session restores this page from the cache: start idle again.
window.addEventListener("pageshow", function (ev) {
  if (ev.persisted) setLaunch("idle");
});
document.getElementById("na-model").addEventListener("change", function () {
  modelPicked = true;
  // Keep the effort if the new model offers it; otherwise fall back to
  // "grok default" (no flag), never to a substitute the user did not pick.
  fillSelect("na-effort", effortsFor(document.getElementById("na-model").value || savedDefaults.model), true);
  if (!document.getElementById("na-effort").value) effortPicked = false;
  labelDefaults();
});
document.addEventListener("mousedown", function (ev) {
  var node = ev.target;
  while (node && node !== document) {
    if (node.getAttribute && node.getAttribute("data-value") !== null &&
        node.parentNode && node.parentNode.id && node.parentNode.id.slice(-5) === "-list") {
      ev.preventDefault();
      pickOption(node);
      return;
    }
    node = node.parentNode;
  }
});
document.getElementById("new-form").addEventListener("submit", function (ev) {
  ev.preventDefault();
  launchNew(false);
});
(function () {
  var all = document.querySelectorAll("a.row");
  var i;
  selectedEl = all.length ? all[0] : null;
  for (i = 0; i < all.length; i++) {
    if (all[i].className.indexOf("selected") !== -1) selectedEl = all[i];
  }
  paintSort("working");
  paintSort("idle");
  paintSort("older");
  paintOlder();
  paintCounts();
  sync();
})();
</script>
</body>
</html>
"""
    choices = dashboard_cwd_choices(cwd_defaults)
    # One pass: a value that itself contains "@@NAME@@" (an agent or folder
    # name) must not be substituted again.
    values = {
        "AGENTS": script_json(list(agents)),
        "CWDS": script_json(choices),
        "SAVED": script_json(grok_config_defaults() or {}),
        "CWD": script_json(cwd_defaults),
        "OLDER_WINDOW": str(OLDER_WINDOW),
        "OLDER_STEP": str(OLDER_STEP),
        "VERSION": html.escape(VERSION),
        "ROWS": rows_html,
    }
    return re.sub(r"@@([A-Z_]+)@@", lambda m: values.get(m.group(1), m.group(0)), body)


def bind_choices():
    # The addresses the Host check already treats as this machine. IPv4
    # only: the listener is an AF_INET socket.
    out = ["127.0.0.1", "0.0.0.0"]
    for addr in sorted(interface_ipv4s()):
        if addr not in out:
            out.append(addr)
    return out


def running_sessions():
    # This server's groks that have not exited: starting, running or
    # stopping (live_state). The restart gate counts the same way.
    with LIVE_LOCK:
        lives = list(LIVE.values())
        spawning = len(STARTING)
    return spawning + sum(1 for live in lives if live_state(live))


def settings_overrides(args):
    notes = []
    if args is None:
        return notes
    if getattr(args, "cli_bind", None):
        notes.append("--bind %s on the command line wins over the saved bind." % args.cli_bind)
    if getattr(args, "cli_port", None) is not None:
        notes.append("--port %s on the command line wins over the saved port." % args.cli_port)
    elif getattr(args, "env_port", None) is not None:
        notes.append("ERGOSPHERE_PORT=%s wins over the saved port." % args.env_port)
    return notes


def settings_state(server, config):
    agents = dict(server.cwd_defaults)
    host, port = server.server_address[0], server.server_address[1]
    return {
        "bind": config.get("bind") or "",
        "port": config.get("port") or "",
        "runningBind": host,
        "runningPort": port,
        "binds": bind_choices(),
        "agents": agents,
        "names": sorted(set(list_agents()) | set(agents)),
        "sessions": running_sessions(),
        "overrides": settings_overrides(getattr(server, "args", None)),
        "hidden": hidden_rows(config.get("hidden") or ()),
    }


def hidden_rows(ids):
    # Settings lists hidden sessions so each can be shown again (#208).
    rows = []
    for sid in ids:
        row = find_session(sid) or {}
        rows.append({"id": sid, "title": row.get("title") or "", "cwd": row.get("cwd") or ""})
    return rows


def settings_page(state):
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Settings - Ergosphere</title>
<style>
body { background: #000; color: #fff; font: 14px/1.45 ui-monospace, monospace; margin: 0; padding: 0.6rem 0.8rem 3rem; }
a, a:visited, a:hover, a:active { color: #fff; }
h2 { font-size: 14px; font-weight: normal; margin: 0.4rem 0; }
input, button, select { font: inherit; color: #fff; background: #000; border: 1px solid #fff; }
input:focus, button:focus, select:focus, a:focus { outline: 1px solid #fff; }
button { cursor: pointer; padding: 0 0.5rem; }
button:hover, button:focus { background: #fff; color: #000; }
button:disabled, button:disabled:hover { color: #777; border-color: #777; background: #000; cursor: default; }
.bar { height: 1px; background: #fff; width: 100%; margin: 0.6rem 0; }
#corner { position: absolute; top: 0.6rem; right: 0.8rem; font-size: 11px; line-height: 1.45; color: #fff; }
.line { display: flex; flex-wrap: wrap; align-items: center; gap: 0.6rem; margin: 0.45rem 0; }
.note { margin: 0.3rem 0; }
.note:empty { display: none; }
table { border-collapse: collapse; width: 100%; max-width: 60rem; }
td, th { text-align: left; padding: 0.15rem 0.6rem 0.15rem 0; font-weight: normal; vertical-align: middle; }
td.path input { width: 100%; box-sizing: border-box; }
#port { width: 7ch; }
#add-path { flex: 1 1 24rem; min-width: 12rem; }
</style>
</head>
<body>
<div id="corner"><span id="version">v@@VERSION@@</span></div>
<div><a href="/">&larr; Session List</a></div>
<h2>Server</h2>
<div class="note" id="running"></div>
<div class="line"><label>Bind <select id="bind"></select></label><label>Port <input id="port" type="number" min="1" max="65535"></label><button type="button" id="save-server">Save</button></div>
<div class="note">0.0.0.0 or a network address lets anyone who can reach this port run grok as this user. There is no login.</div>
<div class="note" id="overrides"></div>
<div class="note" id="server-msg"></div>
<div class="bar"></div>
<h2>Agents</h2>
<table><thead><tr><th>Agent</th><th>Working directory</th><th></th></tr></thead><tbody id="agents"></tbody></table>
<div class="line"><select id="add-name"></select><input id="add-path" placeholder="/absolute/existing/directory" autocomplete="off"><button type="button" id="add">Add</button></div>
<div class="note" id="agent-msg"></div>
<div class="bar"></div>
<h2>Hidden sessions</h2>
<table><tbody id="hidden"></tbody></table>
<div class="note" id="hidden-msg"></div>
<div class="bar"></div>
<h2>Restart</h2>
<div class="note" id="sessions"></div>
<div class="line"><button type="button" id="restart">Restart Ergosphere</button></div>
<div class="note" id="restart-msg"></div>
<script>
var state = @@STATE@@;
var shownPort = "";
function el(id) { return document.getElementById(id); }
function say(id, text) { el(id).textContent = text || ""; }
function post(body) {
  return fetch("/settings", {
    method: "POST",
    cache: "no-store",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)
  }).then(function (resp) {
    return resp.json().then(function (data) {
      return {ok: resp.ok, status: resp.status, data: data || {}};
    }, function () {
      return {ok: false, status: resp.status, data: {}};
    });
  }, function () {
    return {ok: false, status: 0, data: {error: "request failed"}};
  });
}
function fillOptions(sel, values, current) {
  var i, opt;
  sel.textContent = "";
  for (i = 0; i < values.length; i++) {
    opt = document.createElement("option");
    opt.value = values[i];
    opt.textContent = values[i];
    sel.appendChild(opt);
  }
  if (current) sel.value = current;
}
function renderServer() {
  var binds = state.binds.slice();
  if (state.bind && binds.indexOf(state.bind) === -1) binds.push(state.bind);
  fillOptions(el("bind"), binds, state.bind || "127.0.0.1");
  // No saved port: show the one in use, and do not save it unless changed.
  el("port").value = String(state.port || state.runningPort);
  shownPort = el("port").value;
  say("running", "Running on " + state.runningBind + ":" + state.runningPort + ".");
  say("overrides", state.overrides.join(" "));
}
function renderAgents() {
  var body = el("agents");
  var names = Object.keys(state.agents).sort();
  var free = [];
  var i, tr, td, input, save, remove;
  body.textContent = "";
  for (i = 0; i < names.length; i++) {
    tr = document.createElement("tr");
    td = document.createElement("td");
    td.textContent = names[i];
    tr.appendChild(td);
    td = document.createElement("td");
    td.className = "path";
    input = document.createElement("input");
    input.value = state.agents[names[i]];
    input.setAttribute("autocomplete", "off");
    input.setAttribute("data-name", names[i]);
    td.appendChild(input);
    tr.appendChild(td);
    td = document.createElement("td");
    save = document.createElement("button");
    save.type = "button";
    save.textContent = "Save";
    save.setAttribute("data-act", "set");
    save.setAttribute("data-name", names[i]);
    remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "Remove";
    remove.setAttribute("data-act", "remove");
    remove.setAttribute("data-name", names[i]);
    td.appendChild(save);
    td.appendChild(document.createTextNode(" "));
    td.appendChild(remove);
    tr.appendChild(td);
    body.appendChild(tr);
  }
  for (i = 0; i < state.names.length; i++) {
    if (!Object.prototype.hasOwnProperty.call(state.agents, state.names[i])) free.push(state.names[i]);
  }
  fillOptions(el("add-name"), free, "");
  el("add").disabled = !free.length;
}
var restarting = false;
// pollSeq numbers each poll.  appliedSeq is the newest poll whose reply was
// applied, or the last poll sent before a Restart click: a reply at or below
// it is older than what the page shows and is dropped.  A slow reply that
// lands in order is still applied (#155).
var pollSeq = 0;
var appliedSeq = 0;
function renderRestart() {
  say("sessions", "Running in this server: " + state.sessions + ". Restart needs zero.");
  el("restart").disabled = restarting || state.sessions !== 0;
}
// /session-info with no id reads only this server's tables (no /proc scan),
// so a 2 s poll is cheap. "running" is the restart gate's own count.
function pollSessions() {
  if (restarting || document.hidden) return;
  var seq = ++pollSeq;
  fetch("/session-info", {cache: "no-store"}).then(function (resp) {
    return resp.ok ? resp.json() : null;
  }).then(function (data) {
    if (seq <= appliedSeq || restarting || !data || typeof data.running !== "number") return;
    appliedSeq = seq;
    var n = data.running;
    if (n !== state.sessions) {
      state.sessions = n;
      say("restart-msg", "");
      renderRestart();
    }
  }).catch(function () {});
}
function agentResult(res) {
  if (res.ok && res.data.agents) {
    state.agents = res.data.agents;
    if (res.data.names) state.names = res.data.names;
    renderAgents();
    say("agent-msg", "Saved. New sessions use it now.");
  } else {
    say("agent-msg", res.data.error || "could not save");
  }
}
function setAgent(name, path) {
  return post({action: "agent-set", name: name, path: path}).then(agentResult);
}
el("agents").addEventListener("click", function (ev) {
  var btn = ev.target;
  if (!btn || !btn.getAttribute) return;
  var act = btn.getAttribute("data-act");
  var name = btn.getAttribute("data-name");
  if (!act || !name) return;
  if (act === "remove") {
    post({action: "agent-remove", name: name}).then(agentResult);
    return;
  }
  var inputs = el("agents").querySelectorAll("input");
  var i;
  for (i = 0; i < inputs.length; i++) {
    if (inputs[i].getAttribute("data-name") === name) setAgent(name, inputs[i].value.trim());
  }
});
el("add").addEventListener("click", function () {
  var name = el("add-name").value;
  var path = el("add-path").value.trim();
  if (!name) return;
  setAgent(name, path).then(function () {
    if (Object.prototype.hasOwnProperty.call(state.agents, name)) el("add-path").value = "";
  });
});
el("save-server").addEventListener("click", function () {
  var body = {action: "server", bind: el("bind").value};
  var raw = el("port").value;
  var port;
  if (state.port || raw !== shownPort) {
    port = parseInt(raw, 10);
    body.port = isNaN(port) ? 0 : port;
  }
  post(body).then(function (res) {
    if (res.ok) {
      state.bind = res.data.bind;
      state.port = res.data.port;
      say("server-msg", "Saved. Applies after restart.");
    } else {
      say("server-msg", res.data.error || "could not save");
    }
  });
});
function waitFor(origin, oldStart, tries) {
  var url = origin + "/health";
  var same = origin === location.origin;
  fetch(url, same ? {cache: "no-store"} : {cache: "no-store", mode: "no-cors"}).then(function (resp) {
    if (!same) return true;
    return resp.json().then(function (data) { return data && data.started !== oldStart; });
  }).then(function (up) {
    if (up) {
      location.href = origin + "/settings";
      return;
    }
    throw new Error("old");
  }).catch(function () {
    if (tries <= 0) {
      say("restart-msg", "Ergosphere did not come back at " + origin + ".");
      return;
    }
    if (same) {
      setTimeout(function () { waitFor(origin, oldStart, tries - 1); }, 500);
      return;
    }
    // The new port may have been taken; the server then falls back here.
    fetch("/health", {cache: "no-store"}).then(function (resp) { return resp.json(); }).then(function (data) {
      if (data && data.started !== oldStart) {
        location.href = location.origin + "/settings";
        return;
      }
      throw new Error("old");
    }).catch(function () {
      setTimeout(function () { waitFor(origin, oldStart, tries - 1); }, 500);
    });
  });
}
el("restart").addEventListener("click", function () {
  restarting = true;
  appliedSeq = pollSeq;
  el("restart").disabled = true;
  say("restart-msg", "Restarting...");
  fetch("/health", {cache: "no-store"}).then(function (resp) { return resp.json(); }).then(function (health) {
    return post({action: "restart"}).then(function (res) {
      if (!res.ok) {
        restarting = false;
        say("restart-msg", res.data.error || "could not restart");
        if (typeof res.data.sessions === "number") state.sessions = res.data.sessions;
        renderRestart();
        return;
      }
      var host = location.hostname;
      var bind = res.data.bind;
      if (bind && bind !== "0.0.0.0" && bind !== state.runningBind) host = bind;
      if (host.indexOf(":") !== -1) host = "[" + host + "]";
      waitFor(location.protocol + "//" + host + ":" + res.data.port, health.started, 60);
    });
  }).catch(function () {
    restarting = false;
    say("restart-msg", "could not restart");
    renderRestart();
  });
});
// Unhide only changes Ergosphere's settings (#208).
function renderHidden() {
  var body = el("hidden");
  var i, tr, td, link, btn;
  if (!state.hidden) state.hidden = [];
  body.textContent = "";
  for (i = 0; i < state.hidden.length; i++) {
    tr = document.createElement("tr");
    td = document.createElement("td");
    link = document.createElement("a");
    link.href = "/chat?resume=" + encodeURIComponent(state.hidden[i].id);
    link.textContent = state.hidden[i].title || state.hidden[i].id;
    td.appendChild(link);
    tr.appendChild(td);
    td = document.createElement("td");
    td.textContent = state.hidden[i].cwd;
    tr.appendChild(td);
    td = document.createElement("td");
    btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = "Unhide";
    btn.setAttribute("data-id", state.hidden[i].id);
    td.appendChild(btn);
    tr.appendChild(td);
    body.appendChild(tr);
  }
  say("hidden-msg", state.hidden.length ? "" : "None.");
}
el("hidden").addEventListener("click", function (ev) {
  var id = ev.target && ev.target.getAttribute && ev.target.getAttribute("data-id");
  if (!id) return;
  ev.target.disabled = true;
  fetch("/hide", {
    method: "POST",
    cache: "no-store",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({id: id, hidden: false})
  }).then(function (resp) {
    if (!resp.ok) throw new Error("could not unhide");
    state.hidden = state.hidden.filter(function (row) { return row.id !== id; });
    renderHidden();
  }).catch(function (err) {
    ev.target.disabled = false;
    say("hidden-msg", String(err && err.message || err));
  });
});
renderServer();
renderAgents();
renderHidden();
renderRestart();
setInterval(pollSessions, 2000);
</script>
</body>
</html>
""".replace("@@VERSION@@", html.escape(VERSION)).replace("@@STATE@@", script_json(state))


def chat_pick_page():
    # A visit without an existing session does not open a terminal and does not start grok.
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ergosphere</title>
<style>
html, body { height: 100%; margin: 0; background: #111; color: #ddd; font: 14px sans-serif; }
#bar { height: 28px; display: flex; gap: 0.8rem; align-items: center; padding: 0 0.6rem; }
#bar a { color: #ddd; }
#pick { margin: 0.8rem 1rem; }
#version { position: absolute; top: 0; right: 0.6rem; height: 28px; line-height: 28px; font-size: 11px; color: #ddd; }
</style>
</head>
<body>
<div id="bar"><a href="/">← Session List</a></div>
<div id="version">v@@VERSION@@</div>
<p id="pick">The session list is where a session is chosen.</p>
<script>
document.getElementById("pick").hidden = false;
</script>
</body>
</html>
""".replace("@@VERSION@@", html.escape(VERSION))


def chat_page(resume="", holder=None, running=False, title="", ask=False, gone="", unsaved=False, hidden=False):
    # Full-height xterm. Leaving this page drops the socket and does not
    # ask the server to kill grok. A reload or a second window reattaches.
    # running: this server already has the grok process. Only then does the
    # page connect on load. A stopped session waits for the Resume action.
    # A resume that already has a holder must show the notice in this HTML.
    # The quit button cannot wait for a websocket frame to learn the id.
    held = isinstance(holder, dict)
    server = held_server(holder) if held else None
    can_quit = bool(held and (holder_can_quit(holder) or server))
    sid_js = resume if isinstance(resume, str) and SID_TOKEN_RE.match(resume) else ""
    if held:
        busy_css = (
            "#busy { display: block; flex: 1; overflow: auto; "
            "padding: 0.8rem 1rem; white-space: pre-wrap; }"
        )
        term_css = "#term { flex: 0 0 0; height: 0; min-height: 0; overflow: hidden; }"
        status = "session is already running"
        notice = busy_notice(sid_js, holder)
        visible_sid = sid_js
    else:
        busy_css = "#busy { display: none; padding: 0.8rem 1rem; white-space: pre-wrap; }"
        term_css = "#term { flex: 1; min-height: 0; }"
        status = "connecting" if running else ("folder missing" if gone else "Ended")
        notice = ""
        visible_sid = "" if running else sid_js
    button_attr = "" if can_quit else " hidden"
    # A held page owns no grok: nothing for Quit to stop (#134).
    stop_attr = " hidden" if held else ""
    hold_js = "true" if held else "false"
    button = TAKEOVER_LABEL if server else holder_button(holder)
    run_js = "true" if running and not held else "false"
    if not isinstance(title, str):
        title = ""
    title = " ".join(title.split())[:180]
    title_attr = "" if title else " hidden"
    gap_attr = "" if title else " hidden"
    doc_title = (title + " - Ergosphere") if title else "Ergosphere"
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>@@DOC_TITLE@@</title>
<link rel="stylesheet" href="/vendor/xterm.css">
<style>
html, body { height: 100%; margin: 0; background: #111; color: #ddd; font: 14px sans-serif; }
#bar { height: 28px; display: flex; gap: 0.8rem; align-items: center; padding: 0 0.6rem; }
#bar a { color: #ddd; }
#version { position: absolute; top: 0; right: 0.6rem; height: 28px; line-height: 28px; font-size: 11px; color: #ddd; }
#bar { padding-right: 4rem; }
#stop, #find-open, #find-box button { font: 14px/1.45 ui-monospace, monospace; color: #fff; background: #000; border: 1px solid #fff; padding: 0 0.5rem; cursor: pointer; }
/* The find box (#76) floats over the terminal's top right corner, so it
   never changes the terminal's size. */
#find-box { position: absolute; z-index: 7; top: 0.4rem; right: 0.6rem; max-width: calc(100% - 1.2rem); box-sizing: border-box; display: flex; gap: 0.4rem; align-items: center; background: #000; color: #fff; border: 1px solid #fff; padding: 0.3rem 0.5rem; font: 14px/1.45 ui-monospace, monospace; }
#find-box[hidden] { display: none; }
#find-q { font: inherit; color: #fff; background: #111; border: 1px solid #888; width: 14rem; min-width: 0; flex: 1 1 auto; }
#find-count { white-space: nowrap; }
#find-box button:hover, #find-box button:focus { background: #fff; color: #000; outline: none; }
#stop:hover, #stop:focus, #find-open:hover, #find-open:focus { background: #fff; color: #000; outline: none; }
#resume-ask { position: absolute; z-index: 6; left: 50%; top: 50%; transform: translate(-50%, -50%); width: 36rem; max-width: calc(100% - 2rem); box-sizing: border-box; background: #000; color: #fff; border: 1px solid #fff; padding: 0.8rem 1rem; font: 14px/1.45 ui-monospace, monospace; }
#resume-ask[hidden] { display: none; }
#resume-ask button { font: inherit; color: #fff; background: #000; border: 1px solid #fff; margin: 0.6rem 0.6rem 0 0; }
#resume-ask button:focus { background: #fff; color: #000; }
#wrap { height: calc(100vh - 28px); display: flex; }
#stage { position: relative; flex: 1; min-width: 0; height: 100%; display: flex; flex-direction: column; }
@@BUSY_CSS@@
#busy button { font: 14px/1.45 ui-monospace, monospace; color: #fff; background: #000; border: 1px solid #fff; padding: 0 0.5rem; cursor: pointer; margin-top: 0.6rem; }
#busy button:hover, #busy button:focus { background: #fff; color: #000; outline: none; }
#busy a { color: #ddd; margin-right: 0.8rem; }
#busy a[hidden] { display: none; }
@@TERM_CSS@@
/* grok draws on the alternate screen, which has no scrollback: xterm's
   scroll bar can never move, and the page itself must never scroll. The
   normal screen keeps its scrollback (the wheel, or a touch drag). */
html, body { overflow: hidden; overscroll-behavior: none; }
#wrap { height: calc(var(--vvh, 100dvh) - 28px); }
/* The page sits on the visible part of the screen: the script sets --vvh
   and --vv-top from visualViewport, which a phone keyboard shrinks and iOS
   pans. Fixed boxes are placed against the layout viewport. */
body { position: fixed; left: 0; right: 0; top: var(--vv-top, 0px); }
#term .xterm-viewport { overflow-y: hidden; }
/* At a device scale that is not a whole number (2.625 on a Pixel, 1.25 or
   1.5 on a scaled desktop) xterm's row height is a fraction of a device
   pixel, and two coloured rows met at a half-covered pixel: a faint dark
   line between them (#69).  Each run's background reaches 1px into the next
   row, which paints over it, so the shared pixel is fully covered.  At a
   whole-number scale rows meet on a pixel edge: left as xterm draws it. */
#term .xterm-rows > div { overflow: clip !important; overflow-clip-margin: 1px; }
#term .xterm-rows span:not(.xterm-cursor) { padding-bottom: 1px; }
@media (resolution: 1x), (resolution: 2x), (resolution: 3x), (resolution: 4x) {
#term .xterm-rows > div { overflow: hidden !important; }
#term .xterm-rows span:not(.xterm-cursor) { padding-bottom: 0; }
}
/* The browser neither pans nor zooms on the terminal: a one-finger drag is
   grok scrolling and a pinch changes the terminal text size (the script). */
#term { touch-action: none; }
@media (max-width: 40rem) {
#bar { height: 56px; flex-wrap: wrap; align-content: center; column-gap: 0.6rem; row-gap: 0.2rem; padding-right: 0.6rem; white-space: nowrap; overflow: hidden; font-size: 0; }
#bar > * { font-size: 14px; }
#bar::after { content: ""; flex: 0 0 100%; order: 1; height: 0; }
#status, #title { order: 2; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
#status { flex: 0 1 auto; }
#title { flex: 1 1 0; min-width: 7.5rem; }
#title::before { content: "| "; }
#version, #sid, #title-gap { display: none; }
#wrap { height: calc(100vh - 56px); height: calc(var(--vvh, 100dvh) - 56px); }
}
</style>
</head>
<body>
<div id="bar"><a href="/">← Session List</a> | <button id="find-open" type="button" title="Find (Ctrl+Shift+F)">Find</button> | <button id="stop" type="button"@@STOP_ATTR@@>Quit</button> | <span id="status">@@STATUS@@</span><span id="link" hidden></span> <a id="fresh" href="/" hidden>Start a new session</a> | <span id="title"@@TITLE_ATTR@@>@@TITLE@@</span><span id="title-gap"@@GAP_ATTR@@> | </span><span id="sid">Session ID: @@SID_TEXT@@</span></div>
<div id="version">v@@VERSION@@</div>
<div id="wrap"><div id="stage"><div id="resume-ask" hidden><div>Resume this session?</div><button type="button" id="resume-yes">Resume</button><button type="button" id="resume-no">Cancel</button></div><div id="busy"><div id="busy-text">@@NOTICE@@</div><a id="open-there" hidden>Open it there</a><button id="take" type="button"@@BUTTON_ATTR@@>@@BUTTON_LABEL@@</button> <button id="hide" type="button" hidden>Hide</button> <a id="busy-back" href="/" hidden>Back</a></div><div id="find-box" hidden><input id="find-q" type="text" placeholder="Find" autocomplete="off" spellcheck="false" aria-label="Find in this session"><span id="find-count"></span><button type="button" id="find-prev" title="Previous (Shift+Enter)">&uarr;</button><button type="button" id="find-next" title="Next (Enter)">&darr;</button><button type="button" id="find-close" title="Close (Esc)">&times;</button></div><div id="term"></div></div></div>
<script src="/vendor/xterm.js"></script>
<script src="/vendor/addon-fit.js"></script>
<script>
// Pinch sets the font size; it is kept per browser for the next session.
// 8 px is about the smallest legible size; 28 px still leaves a phone about
// 24 columns. Storage can throw (private mode, blocked site data).
var FONT_MIN = 8;
var FONT_MAX = 28;
var FONT_KEY = "ergosphere.fontSize";
function clampFontSize(n) {
  return Math.max(FONT_MIN, Math.min(FONT_MAX, n));
}
function savedFontSize() {
  var n = NaN;
  try { n = parseInt(localStorage.getItem(FONT_KEY), 10); } catch (err) {}
  return isNaN(n) ? 14 : clampFontSize(n);
}
function saveFontSize(n) {
  try { localStorage.setItem(FONT_KEY, String(n)); } catch (err) {}
}
var term = new Terminal({cursorBlink: true, fontFamily: "monospace", fontSize: savedFontSize(), scrollback: 5000});
// The fit addon takes _core.viewport.scrollBarWidth off the columns whenever
// scrollback is on. xterm 5.5 sets it once, when the terminal opens, to
// "offsetWidth - scrollArea.offsetWidth || 15": 15 for a hidden bar, which
// left an empty strip. Nothing else reads it. The bar is hidden, so no width.
function dropScrollBarGutter() {
  var core = term._core;
  if (core && core.viewport) core.viewport.scrollBarWidth = 0;
}
// Ctrl+V is xterm's clipboard chord (byte 0x16). Returning false skips that
// and leaves the event so the browser paste, the same path as Ctrl+Shift+V,
// supplies text/plain. clipboard.read is refused on this HTTP page. A frozen
// session or the resume dialog still swallows the key.
var swallowCopy = false;
var suppressSend = false;
function copyTermText(text) {
  if (window.isSecureContext && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      var pending = navigator.clipboard.writeText(text);
      if (pending && typeof pending.catch === "function") pending.catch(function () {});
      return;
    } catch (err) {}
  }
  // execCommand copies the textarea only while it is focused. xterm would
  // report that focus change to grok. Hold those bytes; this key is a copy.
  suppressSend = true;
  var area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.left = "0";
  area.style.top = "0";
  area.style.width = "1px";
  area.style.height = "1px";
  area.style.opacity = "0";
  document.body.appendChild(area);
  try {
    area.focus();
    area.select();
    try { document.execCommand("copy"); } catch (err) {}
  } finally {
    document.body.removeChild(area);
    try { term.focus(); } catch (err) {}
    suppressSend = false;
  }
}
// Ctrl+C copies when text is selected and is not sent. No selection returns
// true so xterm sends 0x03. Ctrl+Shift+C copies the same way. Ctrl+V is
// unchanged: returning false skips xterm's 0x16 and the browser pastes.
term.attachCustomKeyEventHandler(function (ev) {
  if (!ev || (ev.type !== "keydown" && ev.type !== "keypress")) return true;
  // ev.code is the physical key, so a non-Latin layout still copies. A Latin
  // layout uses the letter it prints: Dvorak's KeyC is j, and Ctrl+J is sent.
  var isC = ev.key === "c" || ev.key === "C" ||
    (ev.code === "KeyC" && !/^[A-Za-z]$/.test(ev.key || ""));
  if (ev.type === "keydown") swallowCopy = false;
  if (isC && ev.ctrlKey && !ev.altKey && !ev.metaKey) {
    if (ev.type === "keypress" && swallowCopy) {
      swallowCopy = false;
      ev.preventDefault();
      return false;
    }
    // A selection of blank cells has nothing to copy, so it interrupts.
    var copied = "";
    try { if (term.hasSelection()) copied = term.getSelection(); } catch (err) { copied = ""; }
    if (typeof copied !== "string") copied = "";
    if (copied.trim()) {
      if (ev.type === "keydown") {
        copyTermText(copied);
        try { term.clearSelection(); } catch (err) {}
        swallowCopy = true;
      }
      ev.preventDefault();
      return false;
    }
  }
  if (!ev.ctrlKey || ev.shiftKey || ev.altKey || ev.metaKey) return true;
  if (ev.key !== "v" && ev.key !== "V") return true;
  if (ended || resumeAskOpen()) ev.preventDefault();
  return false;
});
var fit = new FitAddon.FitAddon();
var sock = null;
var opened = false;
var stopping = false;
var ended = false;
var sid = @@SID_JS@@;
var hold = @@HOLD_JS@@;
// Another Ergosphere server's own grok holds it: {pid, host, port, tls}, or null.
var heldServer = @@SERVER_JS@@;
var running = @@RUN_JS@@;
// Stopped and its folder exists: ask to resume on load (#52). A missing
// folder makes every Resume fail (#43), so that page does not ask.
var askOnLoad = @@ASK_JS@@;
// grok exited before it saved this session (#44): no Resume, ever.
var unsaved = @@UNSAVED_JS@@;
// Stopped and its folder was deleted: why Resume cannot work, or "" (#43).
var goneText = @@GONE_JS@@;
// Hidden from the session list in Ergosphere's settings (#208).
var hiddenNow = @@HIDDEN_JS@@;
var termOpened = false;
var sawOutput = false;
var sessionReady = false;
var failText = "";
var waitTimer = null;
var waitGen = 0;
function showTerm() {
  var termEl = document.getElementById("term");
  termEl.style.flex = "1 1 auto";
  termEl.style.height = "";
  termEl.style.minHeight = "0";
  termEl.style.overflow = "hidden";
}
function ensureTerm() {
  showTerm();
  if (termOpened) return;
  termOpened = true;
  term.loadAddon(fit);
  term.open(document.getElementById("term"));
  dropScrollBarGutter();
  // Edge draws a writing-hint dot on the focused field's caret; xterm's
  // hidden helper textarea sits at the terminal cursor, so turn hints off.
  if (term.textarea) term.textarea.setAttribute("writingsuggestions", "false");
  armEndedPrompt();
}
function hideTerm() {
  var termEl = document.getElementById("term");
  termEl.style.flex = "0 0 0px";
  termEl.style.height = "0";
}
term.onData(function (data) {
  if (suppressSend || ended || !sock || sock.readyState !== 1) return;
  sock.send(new TextEncoder().encode(data));
});
term.onResize(function (size) {
  if (!sock || sock.readyState !== 1 || !size) return;
  sock.send(JSON.stringify({type: "resize", cols: size.cols, rows: size.rows}));
});
// A match the find box selects is not copied: term.select fires this
// synchronously while findSelecting is set.
var findSelecting = false;
term.onSelectionChange(function () {
  if (findSelecting) return;
  var text = "";
  try { text = term.getSelection(); } catch (err) { return; }
  if (!text) return;
  try {
    var clip = navigator.clipboard;
    if (!clip || typeof clip.writeText !== "function") return;
    var pending = clip.writeText(text);
    if (pending && typeof pending.catch === "function") pending.catch(function () {});
  } catch (err) {}
});
// Find (#76): the browser's own find cannot see xterm's text. The box
// searches the active buffer: what is on screen and, on the normal screen,
// xterm's scrollback. grok's alternate screen has no scrollback; its history
// is grok's to scroll. Ctrl+Shift+F opens it, since grok binds Ctrl+F.
var findBox = document.getElementById("find-box");
var findInput = document.getElementById("find-q");
var findCount = document.getElementById("find-count");
var findAt = null;
// Every match, top to bottom, case-insensitive, as {row, col, len} in buffer
// cells. A wrapped line is searched as one, so a match may cross its edge.
function findMatches(q) {
  var out = [];
  if (!q || !termOpened) return out;
  var needle = q.toLowerCase();
  var buf = term.buffer.active;
  var cols = term.cols;
  var cell = buf.getNullCell();
  var y = 0;
  while (y < buf.length) {
    var text = "";
    var cells = [];
    var row = y;
    var next = null;
    do {
      var line = buf.getLine(row);
      if (!line) break;
      var width = Math.min(cols, line.length);
      for (var x = 0; x < width; x++) {
        line.getCell(x, cell);
        var w = cell.getWidth();
        // 0 is the right half of a wide character, drawn by the cell before.
        if (!w) continue;
        var ch = (cell.getChars() || " ").toLowerCase();
        for (var k = 0; k < ch.length; k++) {
          text += ch[k];
          cells.push({row: row, col: x, w: w});
        }
      }
      row++;
      next = buf.getLine(row);
    } while (next && next.isWrapped);
    var from = 0;
    var i;
    while ((i = text.indexOf(needle, from)) !== -1) {
      var a = cells[i];
      var z = cells[i + needle.length - 1];
      out.push({row: a.row, col: a.col, len: (z.row - a.row) * cols + z.col + z.w - a.col});
      from = i + 1;
    }
    y = Math.max(row, y + 1);
  }
  return out;
}
function findAfter(m, at) {
  return m.row > at.row || (m.row === at.row && m.col > at.col);
}
// Selects the next match (dir 1) or the one before (dir -1) and scrolls it
// into view. A new search starts at the top of what is on screen.
function findGo(dir) {
  var q = findInput.value;
  var all = findMatches(q);
  if (!all.length) {
    findAt = null;
    try { term.clearSelection(); } catch (err) {}
    findCount.textContent = q ? "No matches" : "";
    return;
  }
  var buf = term.buffer.active;
  var pick = -1;
  var i;
  if (!findAt) {
    for (i = 0; i < all.length && pick < 0; i++) if (all[i].row >= buf.viewportY) pick = i;
    if (pick < 0) pick = all.length - 1;
  } else if (dir > 0) {
    for (i = 0; i < all.length && pick < 0; i++) if (findAfter(all[i], findAt)) pick = i;
    if (pick < 0) pick = 0;
  } else {
    for (i = all.length - 1; i >= 0 && pick < 0; i--) if (findAfter(findAt, all[i])) pick = i;
    if (pick < 0) pick = all.length - 1;
  }
  var m = all[pick];
  findAt = {row: m.row, col: m.col};
  findSelecting = true;
  try { term.select(m.col, m.row, m.len); } finally { findSelecting = false; }
  if (m.row < buf.viewportY || m.row >= buf.viewportY + term.rows) {
    term.scrollToLine(Math.max(0, m.row - Math.floor(term.rows / 2)));
  }
  findCount.textContent = (pick + 1) + " of " + all.length;
}
function openFind() {
  findBox.hidden = false;
  findInput.focus();
  findInput.select();
}
// Closing drops the match's selection, so Ctrl+C reaches grok again. An
// ended page keeps focus off the terminal: focusing it asks to resume.
function closeFind() {
  findBox.hidden = true;
  findAt = null;
  findCount.textContent = "";
  if (!termOpened) return;
  try { term.clearSelection(); } catch (err) {}
  if (!ended) term.focus();
}
// The capture phase sees the key before xterm's textarea, so grok never gets
// it (it would read Ctrl+Shift+F as Ctrl+F). Letters as the Ctrl+C check.
window.addEventListener("keydown", function (ev) {
  if (!ev.ctrlKey || !ev.shiftKey || ev.altKey || ev.metaKey) return;
  var isF = ev.key === "f" || ev.key === "F" ||
    (ev.code === "KeyF" && !/^[A-Za-z]$/.test(ev.key || ""));
  if (!isF) return;
  ev.preventDefault();
  ev.stopPropagation();
  openFind();
}, true);
findInput.addEventListener("input", function () {
  findAt = null;
  findGo(1);
});
findInput.addEventListener("keydown", function (ev) {
  if (ev.key === "Enter") {
    ev.preventDefault();
    findGo(ev.shiftKey ? -1 : 1);
  } else if (ev.key === "Escape") {
    ev.preventDefault();
    closeFind();
  }
});
document.getElementById("find-open").addEventListener("click", openFind);
document.getElementById("find-next").addEventListener("click", function () { findGo(1); });
document.getElementById("find-prev").addEventListener("click", function () { findGo(-1); });
document.getElementById("find-close").addEventListener("click", closeFind);
// Mouse modes are stripped, so xterm never encodes the wheel. A notch is
// still the SGR report mode 1006 would have produced: button 64 up, 65 down.
// A left click that stays in one cell is the same encoder's press (M) and
// release (m). A cell change is a drag: no bytes, so the browser keeps it.
var wheelPartial = 0;
function wheelReport(deltaY, col, row, ctrl, alt, shift) {
  var action = deltaY < 0 ? 0 : 1;
  var code = 0;
  if (ctrl) code |= 16;
  if (shift) code |= 4;
  if (alt) code |= 8;
  code |= 64;
  code |= action;
  return String.fromCharCode(27) + "[<" + code + ";" + col + ";" + row + "M";
}
function sgrClick(button, action, col, row, ctrl, alt, shift) {
  var code = 0;
  if (ctrl) code |= 16;
  if (shift) code |= 4;
  if (alt) code |= 8;
  if (button === 4) {
    code |= 64;
    code |= action;
  } else {
    code |= button & 3;
    if (action === 32) code |= 32;
  }
  var finalCh = (action === 0 && button !== 4) ? "m" : "M";
  return String.fromCharCode(27) + "[<" + code + ";" + col + ";" + row + finalCh;
}
function clickReports(down, up) {
  if (!down || !up || down.moved) return "";
  if (down.button !== 0 || up.button !== 0) return "";
  if (down.shift || up.shift || down.alt || up.alt) return "";
  if (down.col !== up.col || down.row !== up.row) return "";
  if (!(down.col >= 1) || !(down.row >= 1)) return "";
  return sgrClick(0, 1, down.col, down.row, down.ctrl, false, false) + sgrClick(0, 0, up.col, up.row, up.ctrl, false, false);
}
function wheelLines(ev) {
  if (!ev || !ev.deltaY || ev.shiftKey) return 0;
  var amount = ev.deltaY;
  var rows = term.rows || 24;
  if (ev.deltaMode === 2) return amount * rows;
  if (ev.deltaMode === 0) {
    var screen = document.querySelector("#term .xterm-screen");
    var rowH = 17;
    if (screen) {
      var rect = screen.getBoundingClientRect();
      if (rect.height > 0 && rows > 0) rowH = rect.height / rows;
    }
    amount = amount / rowH;
    wheelPartial += amount;
    var lines = Math.floor(Math.abs(wheelPartial));
    if (wheelPartial < 0) lines = -lines;
    wheelPartial = wheelPartial % 1;
    return lines;
  }
  return amount;
}
function wheelCell(ev) {
  var cols = term.cols || 80;
  var rows = term.rows || 24;
  var col = 0;
  var row = 0;
  var screen = document.querySelector("#term .xterm-screen");
  if (screen && ev && typeof ev.clientX === "number") {
    var rect = screen.getBoundingClientRect();
    if (rect.width > 0) col = Math.floor((ev.clientX - rect.left) / (rect.width / cols));
    if (rect.height > 0) row = Math.floor((ev.clientY - rect.top) / (rect.height / rows));
  }
  if (col < 0) col = 0;
  if (row < 0) row = 0;
  if (col >= cols) col = cols - 1;
  if (row >= rows) row = rows - 1;
  return {col: col + 1, row: row + 1};
}
document.getElementById("term").addEventListener("wheel", function (ev) {
  // On the normal screen (before grok draws, or after it exits) xterm scrolls
  // its own scrollback: the scroll bar is hidden, so this is the way back.
  if (termOpened && term.buffer.active.type === "normal") return;
  if (!wheelLines(ev)) return;
  ev.preventDefault();
  ev.stopPropagation();
  if (ended || !sock || sock.readyState !== 1) return;
  var cell = wheelCell(ev);
  sock.send(new TextEncoder().encode(wheelReport(ev.deltaY, cell.col, cell.row, ev.ctrlKey, ev.altKey, ev.shiftKey)));
}, {capture: true, passive: false});
// Touch: xterm 5.5 scrolls only its own scrollback on touch, and grok's
// alternate screen has none. A vertical drag becomes the same SGR wheel
// reports a mouse wheel sends. A move under TOUCH_SLOP stays a tap, so the
// click that focuses the terminal (and opens the keyboard) still happens.
var TOUCH_SLOP = 10;
var TOUCH_ROWS_PER_REPORT = 3;
// Fling speed kept per 16 ms frame. 0.95 stopped too soon.
var FLING_DECAY = 0.975;
var touch = null;
var fling = null;
function rowPx() {
  var screen = document.querySelector("#term .xterm-screen");
  var rows = term.rows || 24;
  if (screen) {
    var rect = screen.getBoundingClientRect();
    if (rect.height > 0) return rect.height / rows;
  }
  return 17;
}
function sendWheelSteps(steps, cell) {
  if (!steps || ended || !sock || sock.readyState !== 1) return;
  var one = wheelReport(steps < 0 ? -1 : 1, cell.col, cell.row, false, false, false);
  var out = "";
  for (var i = 0; i < Math.abs(steps); i++) out += one;
  sock.send(new TextEncoder().encode(out));
}
// px > 0 means the finger moved up: show later lines (wheel down). On the
// normal screen (before grok draws, or after it exits) the drag scrolls
// xterm's own scrollback instead, since that is where the history is.
function touchScrollBy(state, px) {
  state.acc += px / (rowPx() * TOUCH_ROWS_PER_REPORT);
  var steps = state.acc < 0 ? Math.ceil(state.acc) : Math.floor(state.acc);
  state.acc -= steps;
  if (!steps) return;
  if (term.buffer.active.type === "normal") {
    term.scrollLines(steps * TOUCH_ROWS_PER_REPORT);
    return;
  }
  sendWheelSteps(steps, state.cell);
}
function stopFling() {
  if (fling) fling.stopped = true;
  fling = null;
}
var termBox = document.getElementById("term");
// xterm's DOM renderer replaces the row a finger started on as soon as grok
// redraws. Touch events keep going to that detached node and no longer reach
// #term, so the move and end listeners sit on the touch target itself.
function endTouch() {
  if (touch && touch.target) {
    touch.target.removeEventListener("touchmove", onTouchMove, {passive: false});
    touch.target.removeEventListener("touchend", onTouchEnd, {passive: false});
    touch.target.removeEventListener("touchcancel", endTouch, {passive: true});
  }
  touch = null;
}
termBox.addEventListener("touchstart", function (ev) {
  stopFling();
  endTouch();
  if (ev.touches.length !== 1) return;
  var t = ev.touches[0];
  var target = ev.target;
  touch = {target: target, y0: t.clientY, y: t.clientY, scrolling: false, acc: 0, v: 0, t: Date.now(), cell: wheelCell(t)};
  target.addEventListener("touchmove", onTouchMove, {passive: false});
  target.addEventListener("touchend", onTouchEnd, {passive: false});
  target.addEventListener("touchcancel", endTouch, {passive: true});
}, {capture: true, passive: true});
function onTouchMove(ev) {
  if (!touch || ev.touches.length !== 1) return;
  var y = ev.touches[0].clientY;
  // touch.y is still the start point here, so the first scrolling move counts
  // all the travel since touchstart: a flick can arrive as one move event.
  if (!touch.scrolling) {
    if (Math.abs(y - touch.y0) < TOUCH_SLOP) return;
    touch.scrolling = true;
  }
  ev.preventDefault();
  ev.stopPropagation();
  var now = Date.now();
  var dy = touch.y - y;
  var dt = Math.max(1, now - touch.t);
  touch.v = 0.8 * (dy / dt) + 0.2 * touch.v;
  touch.y = y;
  touch.t = now;
  touchScrollBy(touch, dy);
}
function onTouchEnd(ev) {
  var done = touch;
  endTouch();
  if (!done || !done.scrolling) return;
  ev.preventDefault();
  ev.stopPropagation();
  // Momentum: keep scrolling at the release speed, decaying each frame.
  if (Date.now() - done.t > 80 || Math.abs(done.v) < 0.3) return;
  var state = {v: done.v, acc: done.acc, cell: done.cell, last: performance.now(), stopped: false};
  fling = state;
  function step(now) {
    if (state.stopped) return;
    var dt = now - state.last;
    state.last = now;
    touchScrollBy(state, state.v * dt);
    state.v *= Math.pow(FLING_DECAY, dt / 16);
    if (Math.abs(state.v) < 0.05) { fling = null; return; }
    requestAnimationFrame(step);
  }
  requestAnimationFrame(step);
}
// Pinch: two fingers scale the font size and refit, so the text reflows and
// grok gets the new cols and rows. Passive: touch-action none already stops
// the page zoom, and the one-finger handler leaves two fingers alone.
var pinch = null;
function pinchDist(touches) {
  var dx = touches[0].clientX - touches[1].clientX;
  var dy = touches[0].clientY - touches[1].clientY;
  return Math.sqrt(dx * dx + dy * dy);
}
function endPinch() {
  if (!pinch) return;
  for (var i = 0; i < pinch.targets.length; i++) {
    pinch.targets[i].removeEventListener("touchmove", onPinchMove, {passive: true});
    pinch.targets[i].removeEventListener("touchend", onPinchEnd, {passive: true});
    pinch.targets[i].removeEventListener("touchcancel", onPinchEnd, {passive: true});
  }
  pinch = null;
  saveFontSize(term.options.fontSize);
}
termBox.addEventListener("touchstart", function (ev) {
  endPinch();
  if (ev.touches.length !== 2) return;
  var d = pinchDist(ev.touches);
  if (d < 1) return;
  // Each finger's own target, for the same detached-row reason as endTouch.
  var targets = [];
  for (var i = 0; i < 2; i++) {
    var tg = ev.touches[i].target;
    if (targets.indexOf(tg) < 0) targets.push(tg);
  }
  pinch = {d0: d, size0: term.options.fontSize, targets: targets};
  for (var j = 0; j < targets.length; j++) {
    targets[j].addEventListener("touchmove", onPinchMove, {passive: true});
    targets[j].addEventListener("touchend", onPinchEnd, {passive: true});
    targets[j].addEventListener("touchcancel", onPinchEnd, {passive: true});
  }
}, {capture: true, passive: true});
function onPinchMove(ev) {
  if (!pinch || ev.touches.length !== 2) return;
  var size = clampFontSize(Math.round(pinch.size0 * pinchDist(ev.touches) / pinch.d0));
  if (size === term.options.fontSize) return;
  term.options.fontSize = size;
  // xterm 5.5's cell width is the row width, rounded to a whole pixel, over
  // the columns it has. Right after a font change those are the old columns,
  // so the first fit can land one column (or row) short, or 1px over (#117).
  // The second fit measures at the new size; it does nothing when that agrees.
  try { fit.fit(); fit.fit(); } catch (err) {}
}
function onPinchEnd(ev) {
  if (ev.touches.length >= 2) return;
  endPinch();
}
// A phone keyboard shrinks only the visual viewport (Chrome on Android
// since 108, Safari on iOS), and iOS pans it to show the focused field. The
// page follows it and refits, so grok redraws its input line above the
// keyboard and again at full height when the keyboard closes. A pinch zoom
// of the page (outside the terminal) also shrinks the visual viewport, but
// by its scale: zoomed, the page uses the height the screen shows at scale
// 1 (height times scale), so a zoom alone leaves grok's terminal, shared by
// every viewer, at its size (#158), while a real resize such as turning the
// phone or a keyboard still refits.  Zoomed, panning keeps the page's top so
// the whole page can be panned to; when the height changes, the page's
// bottom (grok's input line) goes to the bottom of what is on screen.
var followedVvh = 0;
function followViewport() {
  var vv = window.visualViewport;
  if (vv) {
    var root = document.documentElement.style;
    var h = vv.height;
    var top = vv.offsetTop;
    if (Math.abs(vv.scale - 1) > 0.001) {
      h = vv.height * vv.scale;
      // Rounding in height times scale must not cost a row.
      if (Math.abs(h - followedVvh) < 1) h = followedVvh;
      top = h === followedVvh ? null : Math.max(0, vv.offsetTop + vv.height - h);
    }
    followedVvh = h;
    if (top !== null) root.setProperty("--vv-top", top + "px");
    root.setProperty("--vvh", h + "px");
  }
  if (!termOpened) return;
  try { fit.fit(); } catch (err) {}
}
window.addEventListener("resize", followViewport);
if (window.visualViewport) {
  window.visualViewport.addEventListener("resize", followViewport);
  window.visualViewport.addEventListener("scroll", followViewport);
}
function resumeAskOpen() {
  return !document.getElementById("resume-ask").hidden;
}
function openResumeAsk() {
  if (unsaved) return;
  var box = document.getElementById("resume-ask");
  if (!box.hidden || goneText) return;
  box.hidden = false;
  document.getElementById("resume-yes").focus();
}
function closeResumeAsk() {
  document.getElementById("resume-ask").hidden = true;
}
function armEndedPrompt() {
  var helper = document.querySelector("#term .xterm-helper-textarea");
  if (!helper || helper.getAttribute("data-resume-ask") === "1") return;
  helper.setAttribute("data-resume-ask", "1");
  function openFromHelper(ev) {
    if (!ended || resumeAskOpen()) return;
    ev.preventDefault();
    ev.stopPropagation();
    openResumeAsk();
  }
  helper.addEventListener("click", openFromHelper, true);
  helper.addEventListener("focus", openFromHelper, true);
}
document.getElementById("resume-ask").addEventListener("keydown", function (ev) {
  if (ev.key !== "Escape") return;
  ev.preventDefault();
  ev.stopPropagation();
  closeResumeAsk();
}, true);
document.getElementById("resume-yes").addEventListener("click", function () {
  if (!resumeAskOpen()) return;
  closeResumeAsk();
  resumeSession();
});
document.getElementById("resume-no").addEventListener("click", function () {
  closeResumeAsk();
});
document.getElementById("term").addEventListener("click", function (ev) {
  if (!ended) {
    if (termOpened) term.focus();
    return;
  }
  if (resumeAskOpen()) return;
  ev.preventDefault();
  ev.stopPropagation();
  openResumeAsk();
}, true);
// grok draws its own scroll bar in the last column, sized and placed from
// its own view. A drag that starts there on grok's screen goes to grok as
// the SGR press, drag motion and release it asked for, so grok scrolls and
// redraws the thumb. Registered before the click handler below, which it
// stops; a drag anywhere else stays a browser text selection.
var barDrag = null;
function sendBarReport(action, col, row) {
  if (ended || !sock || sock.readyState !== 1) return;
  sock.send(new TextEncoder().encode(sgrClick(0, action, col, row, false, false, false)));
}
document.getElementById("term").addEventListener("mousedown", function (ev) {
  barDrag = null;
  if (ev.button !== 0 || ev.shiftKey || ev.altKey || ev.ctrlKey || ended) return;
  if (!termOpened || term.buffer.active.type !== "alternate") return;
  var cell = wheelCell(ev);
  if (cell.col !== (term.cols || 80)) return;
  ev.preventDefault();
  ev.stopImmediatePropagation();
  barDrag = {col: cell.col, row: cell.row};
  sendBarReport(1, cell.col, cell.row);
  term.focus();
}, true);
// A release the page never saw (let go outside the window, or the window
// lost focus) still ends the drag, with the release grok is waiting for.
function endBarDrag(row) {
  var drag = barDrag;
  barDrag = null;
  sendBarReport(0, drag.col, row);
}
document.addEventListener("mousemove", function (ev) {
  if (!barDrag) return;
  ev.preventDefault();
  var row = wheelCell(ev).row;
  if ((ev.buttons & 1) === 0) {
    endBarDrag(row);
    return;
  }
  if (row === barDrag.row) return;
  barDrag.row = row;
  sendBarReport(32, barDrag.col, row);
}, true);
document.addEventListener("mouseup", function (ev) {
  if (!barDrag || ev.button !== 0) return;
  endBarDrag(wheelCell(ev).row);
}, true);
window.addEventListener("blur", function () {
  if (barDrag) endBarDrag(barDrag.row);
});
var clickDown = null;
document.getElementById("term").addEventListener("mousedown", function (ev) {
  clickDown = null;
  if (ev.button !== 0 || ev.shiftKey || ev.altKey) return;
  var cell = wheelCell(ev);
  clickDown = {col: cell.col, row: cell.row, button: 0, ctrl: !!ev.ctrlKey, alt: false, shift: false, moved: false};
}, true);
document.addEventListener("mousemove", function (ev) {
  if (!clickDown || clickDown.moved || (ev.buttons & 1) === 0) return;
  var cell = wheelCell(ev);
  if (cell.col !== clickDown.col || cell.row !== clickDown.row) clickDown.moved = true;
}, true);
document.addEventListener("mouseup", function (ev) {
  var down = clickDown;
  clickDown = null;
  if (!down || ev.button !== 0) return;
  var termEl = document.getElementById("term");
  if (!termEl || !termEl.contains(ev.target)) return;
  var cell = wheelCell(ev);
  var bytes = clickReports(down, {col: cell.col, row: cell.row, button: 0, ctrl: !!ev.ctrlKey, alt: !!ev.altKey, shift: !!ev.shiftKey});
  if (!bytes || ended || stopping || !sock || sock.readyState !== 1) return;
  sock.send(new TextEncoder().encode(bytes));
}, true);
// A link grok was asked to open (#34). Only http and https, never this
// server. The page never opens a tab itself: any process under grok can ask
// for a link, and no timing tells its request from the user's click. The
// latest link goes in the bar; the user's own click on it opens it.
// The link must not change under the user: while the pointer is on the bar
// link or it has focus, a new one waits; for a moment after a change (a tap
// has no hover) a click on it does nothing.
var LINK_SWAP_MS = 1000;
var linkBox = document.getElementById("link");
var linkPending = null;
var linkChangedAt = -Infinity;
function linkHeld(next) {
  return linkBox.matches(":hover") || linkBox.contains(next === undefined ? document.activeElement : next);
}
function openLink(u) {
  var parsed;
  try { parsed = new URL(u); } catch (err) { return; }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return;
  if (parsed.hostname === location.hostname) return;
  if (linkHeld()) {
    linkPending = parsed.href;
    return;
  }
  showLink(parsed.href);
}
function showLink(href) {
  linkPending = null;
  var a = document.createElement("a");
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  a.style.textDecoration = "underline";
  // Host and tail both show, so two long links with one prefix look different.
  a.textContent = href.length > 72 ? href.slice(0, 40) + "..." + href.slice(-30) : href;
  a.title = "Open " + href + " in a new tab";
  linkBox.textContent = " | Open link: ";
  linkBox.appendChild(a);
  linkBox.hidden = false;
  linkChangedAt = performance.now();
}
linkBox.addEventListener("mouseleave", function () {
  if (linkPending && !linkHeld()) showLink(linkPending);
});
linkBox.addEventListener("focusout", function (ev) {
  // activeElement is not yet the new focus here; relatedTarget is.
  if (linkPending && !linkHeld(ev.relatedTarget)) showLink(linkPending);
});
function linkTooNew(ev) {
  if (performance.now() - linkChangedAt < LINK_SWAP_MS) ev.preventDefault();
}
linkBox.addEventListener("click", linkTooNew, true);
linkBox.addEventListener("auxclick", linkTooNew, true);
function setStatus(text, active) {
  var el = document.getElementById("status");
  el.textContent = text;
  el.style.color = active ? "#00ff00" : "";
}
function setTitle(text) {
  var el = document.getElementById("title");
  var gap = document.getElementById("title-gap");
  var title = "";
  if (typeof text === "string") title = text;
  if (title.length > 180) title = title.slice(0, 180);
  if (!title) {
    el.hidden = true;
    gap.hidden = true;
    el.textContent = "";
    document.title = "Ergosphere";
    return;
  }
  el.hidden = false;
  gap.hidden = false;
  el.textContent = title;
  document.title = title + " - Ergosphere";
}
// Status from the server's session state: "Running" when idle, "Working
// now" mid-turn. A grok that is gone (the ended frame was missed) ends the page.
var runText = "Running";
// "also open in another grok": kept until a state reply shows no holder.
var holdWarn = "";
function showRun() {
  if (holdWarn) setStatus(holdWarn, false);
  else setStatus(runText, true);
}
// connect() bumps this. A reply asked for before it can predate a Resume
// and would end a session that runs again.
var stateGen = 0;
function applyState(data) {
  if (!data || typeof data.state !== "string") return;
  if (hold || ended || stopping || !sawOutput) return;
  if (data.state === "stopped" || data.state === "folder-missing") {
    showEnded();
    return;
  }
  holdWarn = data.holder && data.holder.pid ? "also open in another grok (pid " + data.holder.pid + ")" : "";
  var mine = data.here && data.state !== "starting";
  if (mine && data.turn === "working") runText = "Working now";
  else if (mine && data.turn === "idle") runText = "Running";
  else if (!holdWarn) return;
  showRun();
}
function pollTitle() {
  if (!sid) return;
  var gen = stateGen;
  fetch("/session-info?id=" + encodeURIComponent(sid), {cache: "no-store"}).then(function (resp) {
    if (!resp.ok) return null;
    return resp.json();
  }).then(function (data) {
    if (!data) return;
    if (gen === stateGen) applyState(data);
    if (typeof data.title !== "string") return;
    setTitle(data.title);
  }).catch(function () {});
}
// The title poll runs only while the session is not Ended.
var titleTimer = null;
function startTitlePoll() {
  if (!titleTimer) titleTimer = setInterval(pollTitle, 5000);
}
function stopTitlePoll() {
  if (titleTimer) { clearInterval(titleTimer); titleTimer = null; }
}
function setSid(id) {
  if (!id) return;
  document.getElementById("sid").textContent = "Session ID: " + id;
  pollTitle();
}
// Quit is hidden while another grok holds the session: this page owns no grok
// and no terminal socket, so a Quit there could never end (#134).
function syncStop() {
  // An unsaved or gone page keeps Quit hidden: there is nothing to resume.
  document.getElementById("stop").hidden = (hold && !ended) || unsaved || !!goneText;
}
function showEnded() {
  ended = true;
  stopTitlePoll();
  waitGen += 1;
  if (waitTimer) { clearTimeout(waitTimer); waitTimer = null; }
  setStatus("Ended", false);
  // SGR 2 on "Loading session". This xterm's dim of default #ffffff is #ffffff80.
  // Over the default background #000000 that paints #808080.
  document.getElementById("status").style.color = "#808080";
  document.getElementById("stop").textContent = "Resume";
  syncStop();
  // grok's last screen would still look live, and a page loaded ended shows a
  // blank terminal: clear it so both look the same (#55).  Text from a grok
  // that never got going (sawOutput false) stays: it says why.
  if (sawOutput && termOpened) {
    try { term.reset(); } catch (err) {}
  }
  // A later showEnded (the socket's close) keeps the unsaved notice.
  if (!unsaved) return;
  closeResumeAsk();
  setStatus(@@UNSAVED_TEXT@@, false);
  document.getElementById("stop").hidden = true;
  document.getElementById("fresh").hidden = false;
}
function showUnsaved() {
  unsaved = true;
  showEnded();
}
// The folder is gone: say so and offer no Resume, which would always fail.
function showGone(text) {
  goneText = text;
  showEnded();
  closeResumeAsk();
  hideTerm();
  document.getElementById("stop").hidden = true;
  document.getElementById("busy").style.display = "block";
  document.getElementById("busy-text").textContent = text;
  document.getElementById("busy-back").hidden = false;
  setStatus("folder missing", false);
  showHide();
}
// Hide only changes Ergosphere's settings; grok's session files stay.
function showHide() {
  var btn = document.getElementById("hide");
  btn.textContent = hiddenNow ? "Unhide" : "Hide";
  btn.hidden = false;
}
document.getElementById("hide").addEventListener("click", function () {
  var btn = document.getElementById("hide");
  var want = !hiddenNow;
  btn.disabled = true;
  fetch("/hide", {
    method: "POST",
    cache: "no-store",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({id: sid, hidden: want})
  }).then(function (resp) {
    return resp.json().catch(function () { return {}; }).then(function (data) {
      if (!resp.ok || !data.ok) throw new Error(data.error || "could not save");
      hiddenNow = want;
      showHide();
      setStatus(want ? "hidden from the session list" : "shown in the session list", false);
    });
  }).catch(function (err) {
    setStatus(String(err && err.message || err), false);
  }).then(function () { btn.disabled = false; });
});
var retryTimer = null;
function resumeSession(tries) {
  tries = tries || 0;
  closeResumeAsk();
  ended = false;
  // A hold left by a Quit during an earlier Resume is stale here: the poll is
  // blocked while stopping. Clear it so Quit works during this Resume; a reply
  // that says held sets it again.
  hold = false;
  syncStop();
  document.getElementById("busy").style.display = "none";
  startTitlePoll();
  stopping = false;
  sawOutput = false;
  sessionReady = false;
  failText = "";
  waitGen += 1;
  if (waitTimer) { clearTimeout(waitTimer); waitTimer = null; }
  document.getElementById("stop").textContent = "Quit";
  setStatus("starting", false);
  // Nothing of an earlier screen stays up until the new grok draws: the old
  // frame, then grok's clear, then its first frame flashed black (#55).
  try { if (termOpened) term.reset(); } catch (err) {}
  var old = sock;
  sock = null;
  if (old) {
    old.onclose = function () {};
    if (old.readyState < 2) {
      try { old.close(); } catch (err) {}
    }
  }
  // Only this request starts a stopped session. /term attaches only.
  // held: another grok owns it; connect so /term shows that notice.
  // grok starts at this terminal's fitted size, not 80x24 (#58).
  ensureTerm();
  try { fit.fit(); } catch (err) {}
  fetch("/resume", {
    method: "POST",
    cache: "no-store",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({id: sid, cols: term.cols, rows: term.rows})
  }).then(function (resp) {
    return resp.json().then(function (data) {
      return {ok: resp.ok, data: data};
    }, function () {
      return {ok: false, data: null};
    });
  }).then(function (res) {
    var data = res.data || {};
    if (res.ok || data.held === true) {
      connect();
      return;
    }
    // The last grok has not exited yet: wait for it, never start a second.
    // Quit pressed meanwhile (stopping) gives the attempt up.
    if (data.stopping === true && tries < 40 && !stopping) {
      setStatus("waiting for the last grok to exit", false);
      retryTimer = setTimeout(function () { retryTimer = null; resumeSession(tries + 1); }, 250);
      return;
    }
    if (data.unsaved === true) {
      showUnsaved();
      return;
    }
    if (data.state === "folder-missing" && typeof data.error === "string") {
      showGone(data.error);
      return;
    }
    showEnded();
    setStatus(typeof data.error === "string" && data.error ? data.error : "could not resume", false);
  }).catch(function () {
    showEnded();
    setStatus("could not resume", false);
  });
}
function markOutput() {
  if (hold || !sessionReady || ended) return;
  sawOutput = true;
  waitGen += 1;
  if (waitTimer) { clearTimeout(waitTimer); waitTimer = null; }
  if (!stopping) showRun();
}
function armOutputWait() {
  if (sawOutput || hold || waitTimer) return;
  var gen = waitGen;
  waitTimer = setTimeout(function () {
    waitTimer = null;
    if (gen !== waitGen || sawOutput || hold || stopping || ended) return;
    var why = failText;
    if (!why) {
      var open = sock && sock.readyState === 1;
      why = open ? "grok sent no output within 15 seconds" : "terminal socket failed";
    }
    setStatus(why, false);
  }, 15000);
}
function frameText(data) {
  if (typeof data === "string") return data;
  try { return new TextDecoder().decode(new Uint8Array(data)); } catch (err) { return ""; }
}
function oneLine(text) {
  var out = "";
  var pending = false;
  for (var i = 0; i < text.length; i++) {
    var code = text.charCodeAt(i);
    if (code === 32 || code === 9 || code === 10 || code === 13) {
      pending = true;
      continue;
    }
    if (pending && out) out += " ";
    pending = false;
    out += text.charAt(i);
  }
  return out;
}
function writeTerm(data) {
  if (typeof data === "string") term.write(data);
  else term.write(new Uint8Array(data));
}
function connect() {
  ensureTerm();
  try { fit.fit(); } catch (err) {}
  sessionReady = false;
  failText = "";
  stateGen += 1;
  armOutputWait();
  var cols = term.cols || 80;
  var rows = term.rows || 24;
  var q = new URLSearchParams();
  q.set("cols", String(cols));
  q.set("rows", String(rows));
  if (sid) q.set("resume", sid);
  var url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/term?" + q.toString();
  var current = new WebSocket(url);
  current.binaryType = "arraybuffer";
  sock = current;
  current.onopen = function () {
    if (sock !== current) return;
    opened = true;
    if (stopping) {
      setStatus("quitting", false);
      current.send(JSON.stringify({type: "stop"}));
      return;
    }
    if (sawOutput && !ended) showRun();
    term.focus();
  };
  current.onmessage = function (ev) {
    if (sock !== current) return;
    if (typeof ev.data === "string") {
      try {
        var msg = JSON.parse(ev.data);
        if (msg && msg.type === "ended") {
          if (msg.unsaved === true) showUnsaved();
          else showEnded();
          return;
        }
        if (msg && msg.type === "open") {
          openLink(msg.url);
          return;
        }
        if (msg && msg.type === "session" && msg.id) {
          sessionReady = true;
          sid = msg.id;
          setSid(msg.id);
          return;
        }
        if (msg && msg.type === "status" && msg.text) {
          setStatus(msg.text, false);
          if (msg.text === "session is already running") {
            hold = true;
            // A Quit pressed before this frame stays asked (stopping): onclose ends
            // the page, and a Resume reply that still starts grok here (the holder
            // exited meanwhile) connects with stopping, so onopen quits it.
            syncStop();
            waitGen += 1;
            if (waitTimer) { clearTimeout(waitTimer); waitTimer = null; }
            if (msg.id) sid = msg.id;
            var busy = document.getElementById("busy");
            document.getElementById("busy-text").textContent = msg.notice || msg.text;
            var btn = document.getElementById("take");
            showHeldServer(msg.server);
            if (msg.canQuit) {
              btn.hidden = false;
              btn.disabled = false;
              btn.textContent = msg.button || "Quit that CLI and resume here";
            } else {
              btn.hidden = true;
            }
            busy.style.display = "block";
            hideTerm();
          }
          if (msg.id) setSid(msg.id);
          return;
        }
        if (msg && msg.type) return;
      } catch (err) {}
    }
    if (!sessionReady || hold) {
      var early = oneLine(frameText(ev.data));
      if (early && !hold) {
        failText = early.slice(0, 300);
        setStatus(failText, false);
      }
      writeTerm(ev.data);
      return;
    }
    markOutput();
    writeTerm(ev.data);
  };
  current.onerror = function () {
    if (sock !== current) return;
    if (!failText) failText = "terminal socket failed";
    if (!hold) setStatus(failText, false);
  };
  current.onclose = function () {
    if (sock !== current) return;
    if (ended) {
      showEnded();
      return;
    }
    if (stopping) {
      showEnded();
      return;
    }
    if (hold) {
      setStatus("session is already running", false);
      return;
    }
    if (!sawOutput) {
      setStatus(failText || "terminal socket failed", false);
      return;
    }
    if (sid) {
      setStatus("reconnecting", false);
      setTimeout(connect, 400);
      return;
    }
    setStatus("detached", false);
  };
}
document.getElementById("stop").addEventListener("click", function () {
  if (unsaved) return;
  if (hold && !ended) return;
  if (ended) {
    resumeSession();
    return;
  }
  if (retryTimer) {
    // Waiting to retry Resume: nothing was started, so there is nothing to quit.
    clearTimeout(retryTimer);
    retryTimer = null;
    showEnded();
    return;
  }
  stopping = true;
  setStatus("quitting", false);
  if (sock && sock.readyState === 1) sock.send(JSON.stringify({type: "stop"}));
  // A closed socket (failed before grok's first output) has no onclose left to
  // end "quitting": attach again so onopen sends the stop, or onclose ends it.
  // /term only attaches. A held page never gets here (#134).
  else if (!sock || sock.readyState > 1) connect();
});
// A link to the other server's page, only where this page's own host reaches it.
function serverUrl(info) {
  if (!info || !info.host || !info.port || !sid) return "";
  var page = location.hostname.replace(/^\\[|\\]$/g, "");
  function loop(h) { return h === "localhost" || h === "::1" || /^127\\./.test(h); }
  var host = info.host;
  if (host === "0.0.0.0" || host === "::") host = page;
  else if (!(loop(host) && loop(page)) && host !== page) return "";
  if (host.indexOf(":") >= 0) host = "[" + host + "]";
  return (info.tls ? "https://" : "http://") + host + ":" + info.port + "/chat?resume=" + encodeURIComponent(sid);
}
function showHeldServer(info) {
  heldServer = info || null;
  var link = document.getElementById("open-there");
  var url = serverUrl(heldServer);
  link.hidden = !url;
  if (url) link.href = url;
  document.getElementById("busy-back").hidden = !heldServer;
}
document.getElementById("take").addEventListener("click", function () {
  if (!sid || !hold) return;
  var server = heldServer;
  if (server && !confirm("Take over this session here?\\n\\nThis quits its grok on the other Ergosphere server" +
      (server.port ? " (port " + server.port + ")" : "") +
      ". That ends the session on that server and on every device using it there, then resumes it here.")) return;
  var btn = document.getElementById("take");
  btn.disabled = true;
  taking = true;
  var failed = server ? "could not end it on the other server" : "could not quit that CLI";
  setStatus(server ? "ending it on the other server" : "quitting that CLI", false);
  fetch("/take?id=" + encodeURIComponent(sid) + (server ? "&server=1" : ""), {method: "POST", cache: "no-store"}).then(function (resp) {
    return resp.json().then(function (data) {
      return {ok: resp.ok, data: data};
    });
  }).then(function (res) {
    if (!res.ok || !res.data || !res.data.ok) {
      var why = (res.data && res.data.error) || failed;
      setStatus(why, false);
      document.getElementById("busy-text").textContent =
        document.getElementById("busy-text").textContent + "\\n" + why;
      btn.disabled = false;
      taking = false;
      return;
    }
    taking = false;
    openAfterHolder(true);
  }).catch(function () {
    setStatus(failed, false);
    btn.disabled = false;
    taking = false;
  });
});
var taking = false;
function openAfterHolder(start) {
  if (!hold) return;
  hold = false;
  syncStop();
  document.getElementById("busy").style.display = "none";
  try { if (termOpened) term.reset(); } catch (err) {}
  if (start) {
    resumeSession();
    return;
  }
  ensureTerm();
  // As the load path does (#52): only connect() and resize fit otherwise (#186).
  try { fit.fit(); } catch (err) {}
  showEnded();
}
function pollHold() {
  if (!hold || !sid || stopping || taking) return;
  fetch("/holder?id=" + encodeURIComponent(sid), {cache: "no-store"}).then(function (resp) {
    return resp.json();
  }).then(function (data) {
    if (!hold || stopping || taking) return;
    if (!data || data.held !== false) return;
    // This server still runs it (the other grok was the extra one): attach.
    openAfterHolder(data.here === true);
  }).catch(function () {});
}
setInterval(pollHold, 1000);
startTitlePoll();
if (sid) pollTitle();
if (hold) { showHeldServer(heldServer); pollHold(); }
if (!hold && running) { ensureTerm(); requestAnimationFrame(connect); }
// A stopped session: fit the terminal to the page (only connect() and resize
// fit otherwise) and ask to resume at once, not only on a click (#52).
else if (!hold) {
  ensureTerm();
  try { fit.fit(); } catch (err) {}
  setSid(sid);
  if (unsaved) showUnsaved();
  else {
    showEnded();
    if (goneText) showGone(goneText);
    else if (askOnLoad) openResumeAsk();
  }
}
</script>
</body>
</html>
""".replace("@@BUSY_CSS@@", busy_css).replace("@@TERM_CSS@@", term_css).replace(
        "@@STATUS@@", html.escape(status)
    ).replace("@@TITLE_ATTR@@", title_attr).replace(
        "@@GAP_ATTR@@", gap_attr
    ).replace("@@SID_TEXT@@", html.escape(visible_sid)).replace(
        "@@NOTICE@@", html.escape(notice)
    ).replace("@@BUTTON_ATTR@@", button_attr).replace("@@STOP_ATTR@@", stop_attr).replace(
        "@@BUTTON_LABEL@@", html.escape(button)
    ).replace(
        "@@SERVER_JS@@", json.dumps(server)
    ).replace(
        "@@SID_JS@@", json.dumps(sid_js)
    ).replace("@@HOLD_JS@@", hold_js).replace("@@RUN_JS@@", run_js).replace(
        "@@ASK_JS@@", "true" if ask else "false"
    ).replace(
        "@@UNSAVED_JS@@", "true" if unsaved and not held and not running else "false"
    ).replace(
        "@@UNSAVED_TEXT@@", script_json(UNSAVED_TEXT)
    ).replace(
        "@@GONE_JS@@", script_json(gone)
    ).replace(
        "@@HIDDEN_JS@@", "true" if hidden else "false"
    ).replace(
        "@@TITLE@@", html.escape(title)
    ).replace("@@DOC_TITLE@@", html.escape(doc_title)).replace(
        "@@VERSION@@", html.escape(VERSION)
    )


# Linux SIOCGIFADDR from linux/sockios.h. One IPv4 address per interface.
_SIOCGIFADDR = 0x8915


def interface_ipv4s():
    """Configured IPv4 addresses. Names are not resolved."""
    found = set()
    try:
        ifaces = socket.if_nameindex()
    except OSError:
        return found
    for _index, name in ifaces:
        if not isinstance(name, str) or not name:
            continue
        sock = None
        try:
            encoded = name.encode("utf-8")[:15]
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            res = fcntl.ioctl(sock.fileno(), _SIOCGIFADDR, struct.pack("256s", encoded))
            found.add(socket.inet_ntoa(res[20:24]))
        except (OSError, UnicodeError):
            continue
        finally:
            if sock is not None:
                sock.close()
    return found


def interface_ipv6s():
    """Configured IPv6 addresses from the kernel table. Names are not resolved."""
    found = set()
    try:
        raw = Path("/proc/net/if_inet6").read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return found
    for line in raw.splitlines():
        parts = line.split()
        if not parts or len(parts[0]) != 32:
            continue
        try:
            packed = bytes.fromhex(parts[0])
            found.add(socket.inet_ntop(socket.AF_INET6, packed))
        except (ValueError, OSError):
            continue
    return found


def listener_names(bound_host):
    names = {"localhost", "127.0.0.1", "::1"}
    if isinstance(bound_host, str) and bound_host:
        names.add(bound_host.lower())
        # A wildcard listener is reached by this machine's own addresses.
        # A DNS name is still not resolved, and a specific bind stays narrow.
        if bound_host.strip().lower() == "0.0.0.0":
            for addr in interface_ipv4s():
                names.add(addr.lower())
            for addr in interface_ipv6s():
                names.add(addr.lower())
    return names


def split_host_port(value):
    """Return (name, port) from a Host header. The port is required.

    The name is not resolved. A rebinding DNS name must not become allowed
    just because it points at this machine.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or any(ch in raw for ch in " \t\r\n,\\@"):
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end < 2:
            return None
        host = raw[1:end]
        rest = raw[end + 1:]
        if not host or "/" in host or not rest.startswith(":"):
            return None
        port_text = rest[1:]
    else:
        if raw.count(":") != 1:
            return None
        host, port_text = raw.split(":", 1)
        if not host or "/" in host:
            return None
    if not port_text.isdigit() or len(port_text) > 5:
        return None
    port = int(port_text)
    if port < 1 or port > 65535:
        return None
    return host, port


class WsReject(RuntimeError):
    """A client frame or message is refused. Close with this code and reason."""

    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def handle_one_request(self):
        # Every response write (_json, _html, _vendor, _redirect, frames) runs
        # inside this. A client that resets mid-response is normal; log one
        # line instead of a traceback and let the server keep serving.
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError) as exc:
            self.close_connection = True
            print(
                "client gone %s %s: %s" % (
                    getattr(self, "command", None) or "-",
                    urlparse(getattr(self, "path", "") or "").path or "-",
                    exc.__class__.__name__,
                ),
                flush=True,
            )

    def _authorized(self):
        token = self.server.token
        if not token:
            return True
        header = self.headers.get("Authorization", "")
        prefix = "Bearer "
        if not header.startswith(prefix):
            return False
        # http.server decodes header bytes as latin-1; compare raw bytes.
        # compare_digest raises TypeError on non-ASCII str, so never pass str.
        try:
            given = header[len(prefix):].encode("latin-1")
        except UnicodeEncodeError:
            return False
        return hmac.compare_digest(given, token.encode("utf-8"))

    def _json(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _html(self, body):
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        # No framing: a foreign page must not overlay clicks on Resume/Start.
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _list_rows(self):
        # The list page polls this. Unchanged rows cost one short reply.
        _total, sessions = load_sessions(None)
        owners = list_states(poll_scan())
        sessions = visible_sessions(sessions, getattr(self, "server", None), owners)
        tag = list_rows_tag(sessions, owners)
        if self.headers.get("X-Rows-Tag", "") == tag:
            self.send_response(204)
            self.send_header("X-Rows-Tag", tag)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = dashboard_rows(sessions, owners).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Rows-Tag", tag)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _bound_endpoint(self):
        addr = self.server.server_address
        if not isinstance(addr, tuple) or len(addr) < 2:
            return "", 0
        host, port = addr[0], addr[1]
        if not isinstance(host, str) or type(port) is not int:
            return "", 0
        return host, port

    def _name_allowed(self, host):
        bound_host, _port = self._bound_endpoint()
        if not isinstance(host, str) or not host:
            return False
        return host.lower() in listener_names(bound_host)

    def _host_allowed(self):
        # Loopback names and the bound address only. Do not trust
        # X-Forwarded-* and do not treat "Origin host equals Host" as proof.
        values = self.headers.get_all("Host") or []
        if len(values) != 1:
            return False
        parsed = split_host_port(values[0])
        if parsed is None:
            return False
        host, port = parsed
        _bound_host, bound_port = self._bound_endpoint()
        if port != bound_port:
            return False
        return self._name_allowed(host)

    def _origin_allowed(self):
        values = self.headers.get_all("Origin") or []
        if len(values) != 1 or not isinstance(values[0], str):
            return False
        origin = values[0].strip()
        if not origin or origin.lower() == "null":
            return False
        if any(ch in origin for ch in "\r\n\t ,"):
            return False
        try:
            parsed = urlparse(origin)
            oport = parsed.port
        except ValueError:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        scheme = "https" if self.server.tls else "http"
        if parsed.scheme != scheme:
            return False
        if parsed.path not in ("",) or parsed.params or parsed.query or parsed.fragment:
            return False
        _bound_host, bound_port = self._bound_endpoint()
        if oport != bound_port:
            return False
        return self._name_allowed(parsed.hostname)

    def _foreign_fetch(self):
        # A GET that spawns a process must not be triggerable from another
        # page (an <img> or no-cors fetch sends no Origin). Browsers label
        # those with Sec-Fetch-Site; another port on the same host is
        # "same-site", so only same-origin and none (typed URL) pass.
        # Header-free clients such as curl pass. A present Origin must match.
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site not in ("same-origin", "none"):
            return True
        if self.headers.get_all("Origin") and not self._origin_allowed():
            return True
        return False

    def _guard(self, state_change=False, spawn_get=False):
        if not self._host_allowed():
            self._json(403, {"error": "forbidden"})
            return False
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return False
        if state_change and not self._origin_allowed():
            self._json(403, {"error": "forbidden"})
            return False
        if spawn_get and self._foreign_fetch():
            self._json(403, {"error": "forbidden"})
            return False
        return True

    def do_GET(self):
        path = urlparse(self.path).path
        if not self._guard(path == "/term", path == "/models"):
            return
        if path == "/health":
            bound = self.server.server_address
            self._json(200, {
                "ok": True,
                "port": bound[1],
                "tls": self.server.tls,
                "product": "ergosphere",
                "pid": os.getpid(),
                "bind": bound[0],
                "code_sha256": getattr(self.server, "code_sha256", None),
                "version": VERSION,
                # A restart keeps the pid (exec), so this tells the new
                # process from the old one.
                "started": getattr(self.server, "started", None),
            })
            return
        if path == "/":
            _total, sessions = load_sessions(None)
            owners = list_states()
            sessions = visible_sessions(sessions, getattr(self, "server", None), owners)
            self._html(dashboard_page(sessions, list_agents(), self.server.cwd_defaults, owners))
            return
        if path == "/list-rows":
            self._list_rows()
            return
        if path == "/dashboard":
            self._redirect("/")
            return
        if path == "/settings":
            try:
                with CONFIG_LOCK:
                    saved = self._saved_config()
            except ValueError as exc:
                print("settings: %s; showing the values in memory" % exc, flush=True)
                saved = self.server.config
            self._html(settings_page(settings_state(self.server, saved)))
            return
        if path == "/models":
            models, err = grok_models_list()
            self._json(200, {
                "ok": not err,
                "error": err,
                "models": models,
                "efforts": list(DEFAULT_EFFORTS),
                "agents": list_agents(),
                "last": self.server.config.get("last") or {},
                "defaults": grok_config_defaults() or {},
            })
            return
        if path == "/session-info":
            self._session_info()
            return
        if path == "/subagents":
            self._subagents()
            return
        if path == "/holder":
            self._holder()
            return
        if path == "/chat":
            # approval, agent, and cwd on this URL are not a launch.
            qs = parse_qs(urlparse(self.path).query, keep_blank_values=False)
            resume = one_query(qs, "resume")
            if not isinstance(resume, str) or not SID_TOKEN_RE.match(resume):
                self._html(chat_pick_page())
                return
            state = settled_state(resume, with_turn=False)
            running = running_here(state)
            holder = None if running else state["holder"]
            saved = find_session(resume)
            page_title = saved.get("title") if isinstance(saved, dict) else ""
            if not isinstance(page_title, str):
                page_title = ""
            # The same folder check /resume makes: only a stopped session it
            # could start gets the resume prompt on load (#52, #43).
            ask = isinstance(saved, dict) and existing_dir(saved.get("cwd"))
            gone = ""
            if state["state"] == "folder-missing" and isinstance(saved, dict):
                gone = folder_missing_text(saved.get("cwd"))
            unsaved = (saved is None and state["state"] == "stopped" and not running and not holder
                       and summary_state(resume) == "missing")
            hidden = resume in hidden_ids(getattr(self, "server", None))
            self._html(chat_page(resume, holder, running, page_title, ask, gone, unsaved, hidden))
            return
        if path in VENDOR_FILES:
            self._vendor(path)
            return
        if path == "/term":
            self._term()
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/open-link":
            self._open_link()
            return
        if not self._guard(path in ("/take", "/launch", "/resume", "/settings", "/hide")):
            return
        if path == "/settings":
            self._settings()
            return
        if path == "/hide":
            self._hide()
            return
        if path == "/take":
            self._take()
            return
        if path == "/launch":
            self._launch()
            return
        if path == "/resume":
            self._resume()
            return
        self._json(404, {"error": "not found"})

    def _saved_config(self):
        # The file as it is now: the installer or a hand edit may have
        # changed it while the server runs. Call with CONFIG_LOCK held.
        path = config_path()
        if path.exists():
            return check_config(read_json_file(path), str(path))
        return check_config(copy.deepcopy(self.server.config), str(path))

    def _change_config(self, change):
        # Re-read the file so an edit made while the server runs is kept.
        with CONFIG_LOCK:
            path = config_path()
            data = self._saved_config()
            change(data)
            data = check_config(data, str(path))
            write_config(data)
            self.server.config = data
            self.server.cwd_defaults = dict(data["agents"])
            return data

    def _settings(self):
        # Origin and Host were checked before this. Nothing here runs a command.
        obj = self._json_object()
        if obj is None:
            self._json(400, {"ok": False, "error": "invalid request"})
            return
        action = obj.get("action")
        if action == "restart":
            self._settings_restart()
            return
        try:
            if action == "server":
                bind = obj.get("bind")
                port = obj.get("port")
                if bind not in bind_choices():
                    raise ValueError("bind must be one of " + ", ".join(bind_choices()))
                # A missing port leaves the saved port (or its absence) alone.
                if port is not None and not valid_port(port):
                    raise ValueError("port must be a whole number from 1 to 65535")
                problem = self._endpoint_problem(bind, port)
                if problem:
                    self._json(409, {"ok": False, "error": problem + "; not saved"})
                    return

                def change(data):
                    data["bind"] = bind
                    if port is not None:
                        data["port"] = port
                data = self._change_config(change)
                self._json(200, {"ok": True, "bind": data["bind"], "port": data.get("port") or ""})
                return
            if action in ("agent-set", "agent-remove"):
                name = obj.get("name")
                if not isinstance(name, str) or not NAME_RE.match(name):
                    raise ValueError("unknown agent")
                if action == "agent-set":
                    path = obj.get("path")
                    if name not in list_agents() and name not in self.server.cwd_defaults:
                        raise ValueError("unknown agent")
                    if not existing_dir(path):
                        raise ValueError("path must be an existing absolute directory")

                    def change(data):
                        data["agents"][name] = path
                else:
                    if name not in self.server.cwd_defaults:
                        raise ValueError("unknown agent")

                    def change(data):
                        data["agents"].pop(name, None)
                data = self._change_config(change)
                print("settings %s %s" % (action, name), flush=True)
                self._json(200, {
                    "ok": True,
                    "agents": data["agents"],
                    "names": sorted(set(list_agents()) | set(data["agents"])),
                })
                return
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)[:300]})
            return
        except OSError as exc:
            self._json(500, {"ok": False, "error": "cannot write %s (%s)" % (CONFIG_NAME, exc.strerror or exc)})
            return
        self._json(400, {"ok": False, "error": "unknown action"})

    def _endpoint_problem(self, bind, port):
        # Our own listener holds the running port, so only another port is
        # probed. A port taken later is still covered by the exec fallback.
        _host, running_port = self._bound_endpoint()
        if port is None or port == running_port:
            return ""
        return endpoint_problem(bind, port)

    def _settings_restart(self):
        # Only with zero grok sessions. RESTART stops new launches until exec.
        # One owner: the request that sets RESTART is the only one that may
        # clear it, or a second request that fails cancels a restart already
        # shutting down (PR #172 r2-1).
        with LIVE_LOCK:
            pending = RESTART.is_set()
            busy = len(STARTING) + sum(1 for live in LIVE.values() if live_state(live))
            if not busy and not pending:
                RESTART.set()
        if pending:
            self._json(409, {"ok": False, "error": "a restart is already under way"})
            return
        if busy:
            self._json(409, {
                "ok": False,
                "sessions": busy,
                "error": "%d grok %s running; restart needs zero" % (busy, "session" if busy == 1 else "sessions"),
            })
            return
        # Until the shutdown thread starts, any failure (EMFILE in the probe)
        # must clear RESTART, or the server serves on refusing every launch.
        try:
            # The restarted server reads the file, so the reply must too.
            try:
                with CONFIG_LOCK:
                    saved = self._saved_config()
            except ValueError as exc:
                problem = ("bad config: %s" % exc)[:300]
            else:
                nxt = resolve_endpoint(argparse.Namespace(**vars(self.server.args)), saved)
                problem = self._endpoint_problem(nxt.bind, nxt.port)
                if not problem:
                    print("restart requested; next %s:%s" % (nxt.bind, nxt.port), flush=True)
        except BaseException:
            RESTART.clear()
            raise
        if problem:
            RESTART.clear()
            self._json(409, {"ok": False, "error": problem + "; not restarting"})
            return
        # RESTART is set: the restart must go ahead even if the client is
        # gone and the reply raises, or the server serves on refusing launches.
        try:
            self._json(200, {"ok": True, "bind": nxt.bind, "port": nxt.port})
        finally:
            self.close_connection = True
            threading.Thread(target=self.server.shutdown, daemon=True).start()

    def _drain_body(self):
        raw = self.headers.get("Content-Length")
        if not raw:
            return
        try:
            n = int(raw)
        except ValueError:
            return
        if n <= 0 or n > 65536:
            return
        try:
            self._exact(n)
        except (EOFError, OSError):
            return

    def _field_str(self, obj, key):
        if key not in obj or obj[key] is None:
            return ""
        value = obj[key]
        if not isinstance(value, str):
            raise ValueError("invalid request")
        return value

    def _open_link(self):
        # From grok's BROWSER helper, not a page: its proof is this grok's
        # link token, so the bearer token (never given to grok) is not asked.
        if not self._host_allowed():
            self._json(403, {"ok": False, "error": "forbidden"})
            return
        obj = self._json_object()
        if obj is None:
            self._json(400, {"ok": False, "error": "invalid request"})
            return
        live = live_for_link(obj.get("token"))
        if live is None:
            self._json(404, {"ok": False, "error": "no live session for this token"})
            return
        url = obj.get("url")
        if not link_url_ok(url, self._bound_endpoint()[0]):
            self._json(400, {"ok": False, "error": "only http and https links open"})
            return
        if not live.open_link(url):
            self._json(429, {"ok": False, "error": "too many links"})
            return
        self._json(200, {"ok": True})

    def _json_object(self):
        raw_len = self.headers.get("Content-Length")
        if not isinstance(raw_len, str) or not raw_len.isdigit() or len(raw_len) > 5:
            return None
        n = int(raw_len)
        if n < 2 or n > 65536:
            return None
        try:
            raw = self._exact(n)
        except (EOFError, OSError):
            return None
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            return None
        if not isinstance(obj, dict):
            return None
        return obj

    def _launch(self):
        # The new-session action. Host and Origin were checked before this.
        # A page load does not call it. The returned id is an existing process.
        obj = self._json_object()
        if obj is None:
            self._json(400, {"ok": False, "error": "invalid request"})
            return
        try:
            agent = self._field_str(obj, "agent")
            cwd = self._field_str(obj, "cwd")
            approval = self._field_str(obj, "approval")
            model = self._field_str(obj, "model")
            effort = self._field_str(obj, "effort")
            touched = launch_touched(obj)
            agent, cwd = new_launch(
                agent,
                approval,
                cwd,
                self.server.cwd_defaults,
                os.getcwd(),
            )
            model, effort, listed = checked_model_effort(model, effort)
            argv_model, argv_effort = launch_model_effort(model, effort, touched)
            sid = str(uuid.uuid4())
            cmd = grok_argv(agent, approval, cwd, None, sid, argv_model, argv_effort)
            cols, rows = body_dims(obj)
            live, _reattach = open_live(sid, cmd, cwd, cols, rows)
        except (ValueError, RuntimeError, OSError) as exc:
            self._json(400, {"ok": False, "error": str(exc)[:300]})
            return
        if (model and "model" in touched) or (effort and "effort" in touched):
            self._remember_last(model, effort, listed, touched)
        self._json(200, {"ok": True, "id": live.sid})

    def _remember_last(self, model, effort, listed=True, touched=LAUNCH_FIELDS):
        # The launch already happened; a failed save is logged, not returned.
        # Only fields the user chose are remembered.  A model that was only
        # format-checked (no list yet) may not exist: keep the previous one.
        def change(data):
            prev = data.get("last")
            if not isinstance(prev, dict):
                prev = {}
            keep_model = prev.get("model") if isinstance(prev.get("model"), str) else ""
            keep_effort = prev.get("effort") if isinstance(prev.get("effort"), str) else ""
            if "model" in touched and listed:
                keep_model = model
            if "effort" in touched:
                keep_effort = effort
            data["last"] = {"model": keep_model, "effort": keep_effort}
        try:
            self._change_config(change)
        except (ValueError, OSError) as exc:
            print("could not save last model and effort: %s" % exc, flush=True)

    def _hide(self):
        # Hide or show a session in the list (#208). Only ergosphere.json
        # changes; nothing under ~/.grok is moved or deleted.
        obj = self._json_object()
        sid = obj.get("id") if obj is not None else None
        hide = obj.get("hidden") if obj is not None else None
        if not isinstance(sid, str) or not SID_RE.match(sid) or not isinstance(hide, bool):
            self._json(400, {"ok": False, "error": "invalid request"})
            return
        # Unhide works for any id, so one whose grok files are gone can leave the list.
        if hide and find_session(sid) is None:
            self._json(404, {"ok": False, "error": "unknown session"})
            return

        def change(data):
            ids = set(data.get("hidden") or ())
            if hide:
                ids.add(sid)
            else:
                ids.discard(sid)
            data["hidden"] = sorted(ids)
        try:
            self._change_config(change)
        except (ValueError, OSError) as exc:
            self._json(500, {"ok": False, "error": ("cannot save: %s" % exc)[:300]})
            return
        print("session %s %s" % (sid, "hidden" if hide else "shown"), flush=True)
        self._json(200, {"ok": True, "id": sid, "hidden": hide})

    def _resume(self):
        # The Resume action for a saved session. Host and Origin were checked
        # before this. Loading /chat or opening /term never starts one.
        obj = self._json_object()
        sid = obj.get("id") if obj is not None else None
        if not isinstance(sid, str) or not SID_RE.match(sid):
            self._json(400, {"ok": False, "error": "unknown session"})
            return
        # One state answers it (session_state). Reply after LIVE_LOCK is
        # released: a slow client must not hold it.
        cols, rows = body_dims(obj)
        reply = None
        while reply is None:
            reply = resume_reply(sid, cols, rows)
        self._json(*reply)

    def _take(self):
        # The button posts this. It does not run on connect. Quit only a
        # cmdline holder (a CLI or an orphan). A grok with an ergosphere.py
        # ancestor belongs to a web session and is not signalled, except
        # with server=1: the take-over of another server's own grok, asked
        # for after a confirm on the page. The page then posts /resume.
        # Only a UUID-shaped id with a session directory on disk is taken.
        self._drain_body()
        qs = parse_qs(urlparse(self.path).query, keep_blank_values=False)
        sid = one_query(qs, "id") or one_query(qs, "resume")
        if not SID_TOKEN_RE.match(sid) or session_dir_for(sid) is None:
            self._json(400, {"ok": False, "error": "unknown session"})
            return
        if one_query(qs, "server") == "1":
            ok, info = take_from_server(sid)
        else:
            ok, info = release_holder(sid)
        if not ok and info.get("error") == "no holder":
            self._json(404, info)
            return
        self._json(200 if ok else 409, info)

    def _session_info(self):
        qs = parse_qs(urlparse(self.path).query, keep_blank_values=False)
        want = one_query(qs, "id")
        if not want:
            self._json(200, live_info())
            return
        if not SID_TOKEN_RE.match(want):
            self._json(400, {"error": "unknown session"})
            return
        saved = find_session(want)
        live_row = None
        for item in list_live():
            if item.get("id") == want:
                live_row = item
                break
        if saved is None and live_row is None:
            self._json(404, {"error": "not found"})
            return
        state = session_state(want, scan=poll_scan())
        if saved is None:
            body = dict(live_row)
            body["title"] = ""
        else:
            body = dict(saved)
            if live_row is not None:
                body["pid"] = live_row.get("pid")
                body["alive"] = live_row.get("alive")
                body["started"] = live_row.get("started")
        body["state"] = state["state"]
        body["turn"] = state["turn"]
        body["here"] = state["here"]
        holder = state["holder"]
        body["holder"] = {"pid": holder["pid"], "kind": holder.get("kind")} if holder else None
        self._json(200, body)

    def _holder(self):
        qs = parse_qs(urlparse(self.path).query, keep_blank_values=False)
        sid = one_query(qs, "id") or one_query(qs, "resume")
        if not SID_TOKEN_RE.match(sid):
            self._json(400, {"ok": False, "error": "unknown session"})
            return
        state = settled_state(sid, with_turn=False)
        holder = state["holder"]
        here = running_here(state)
        if not holder:
            self._json(200, {"ok": True, "held": False, "id": sid, "state": state["state"], "here": here})
            return
        self._json(200, {
            "ok": True,
            "held": True,
            "id": sid,
            "state": state["state"],
            "here": here,
            "pid": holder["pid"],
            "via": holder["via"],
            "kind": holder.get("kind") or "cli",
        })

    def _subagents(self):
        qs = parse_qs(urlparse(self.path).query, keep_blank_values=False)
        sid = one_query(qs, "id")
        with LIVE_LOCK:
            live = LIVE.get(sid)
        if live is None:
            self._json(404, {"error": "not found"})
            return
        self._json(200, {
            "id": sid,
            "pid": live.proc.pid,
            "alive": live.proc.poll() is None,
            "subagents": live.subagent_rows(),
        })

    def _vendor(self, path):
        data = VENDOR_DATA.get(path)
        if data is None:
            self._json(404, {"error": "not found"})
            return
        ctype = VENDOR_FILES[path][1]
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _exact(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.rfile.read(n - len(buf))
            if not chunk:
                raise EOFError("closed")
            buf += chunk
        return bytes(buf)

    def _send_frame(self, opcode, payload):
        n = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if n < 126:
            header.append(n)
        elif n < 65536:
            header.append(126)
            header += struct.pack("!H", n)
        else:
            header.append(127)
            header += struct.pack("!Q", n)
        with self.ws_lock:
            if self.ws_closed:
                raise EOFError("closed")
            self.wfile.write(header + payload)
            self.wfile.flush()

    def _read_frame(self):
        hdr = self._exact(2)
        b0, b1 = hdr[0], hdr[1]
        opcode = b0 & 0x0F
        fin = (b0 & 0x80) != 0
        masked = (b1 & 0x80) != 0
        if not masked:
            # RFC 6455 5.1: a server must close on an unmasked client frame.
            raise WsReject(1002, "client frames must be masked")
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._exact(8))[0]
        if length > FRAME_MAX:
            raise WsReject(1009, "frame too large")
        mask = self._exact(4) if masked else b""
        payload = self._exact(length) if length else b""
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return opcode, payload, fin

    def _resolve_attach(self):
        # Query approval, agent, and cwd are not a launch. POST /launch starts
        # a new session and POST /resume a saved one. /term only attaches.
        qs = parse_qs(urlparse(self.path).query, keep_blank_values=False)
        cols = dim_arg(one_query(qs, "cols"), 80)
        rows = dim_arg(one_query(qs, "rows"), 24)
        sid = one_query(qs, "resume")
        if not SID_RE.match(sid):
            raise ValueError("unknown session")
        with LIVE_LOCK:
            live = LIVE.get(sid)
            have = live is not None and live.alive()
        if not have and find_session(sid) is None:
            raise ValueError("unknown session")
        return sid, cols, rows

    def _term(self):
        # Upgrade does not set Connection: close. Do not read a second request.
        # The socket stays open with no idle timeout. Closing it detaches only.
        # An unknown id is rejected before the upgrade. This never starts grok:
        # a stopped saved session gets an ended frame and waits for /resume.
        self.close_connection = True
        try:
            sid, cols, rows = self._resolve_attach()
        except ValueError as exc:
            self._json(404, {"error": str(exc)[:300]})
            return
        key = self.headers.get("Sec-WebSocket-Key", "")
        version = self.headers.get("Sec-WebSocket-Version", "")
        if not key or version != "13":
            self._json(400, {"error": "websocket required"})
            return
        accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True
        try:
            self.connection.settimeout(None)
        except OSError:
            pass
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self.ws_lock = threading.Lock()
        self.ws_closed = False
        live = None
        client = None
        try:
            state = settled_state(sid, with_turn=False)
            holder = state["holder"]
            if running_here(state):
                with LIVE_LOCK:
                    live = LIVE.get(sid)
                if live is None:
                    self._send_frame(1, json.dumps({"type": "ended", "id": sid}).encode("utf-8"))
                    return
            else:
                if holder:
                    notice = busy_notice(sid, holder)
                    server = held_server(holder)
                    can_quit = holder_can_quit(holder) or server is not None
                    self._send_frame(2, notice.replace("\n", "\r\n").encode("utf-8"))
                    note = json.dumps({
                        "type": "status",
                        "text": "session is already running",
                        "id": sid,
                        "pid": holder["pid"],
                        "via": holder["via"],
                        "kind": holder.get("kind") or "cli",
                        "canQuit": can_quit,
                        "button": (TAKEOVER_LABEL if server else holder_button(holder)) if can_quit else "",
                        "server": server,
                        "notice": notice,
                    })
                    self._send_frame(1, note.encode("utf-8"))
                    print(
                        "term busy sid=%s holder=%s via=%s" % (sid, holder["pid"], holder["via"]),
                        flush=True,
                    )
                    return
                self._send_frame(1, json.dumps({"type": "ended", "id": sid}).encode("utf-8"))
                print("term stopped sid=%s not started" % sid, flush=True)
                return
            print("term reattach pid=%s sid=%s" % (live.proc.pid, sid), flush=True)
            note = json.dumps({"type": "session", "id": sid, "reattach": True})
            self._send_frame(1, note.encode("utf-8"))
            client = live.attach(self)
            live.repaint(cols, rows, client.replayed)
            self._read_input(live)
        finally:
            if live is not None:
                live.detach(client)
            if client is not None and client.dropped:
                print("term drop slow client sid=%s" % sid, flush=True)
            if client is not None and client.sender is not None:
                client.sender.join(timeout=2)
            # Only now: closing first dropped frames the sender had queued (#212).
            self.ws_closed = True
            if client is not None:
                client.alive = False
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _read_input(self, live):
        frag_op = None
        frag = b""
        try:
            while not STOP.is_set():
                opcode, payload, fin = self._read_frame()
                if opcode == 9:
                    self._send_frame(0xA, payload)
                    continue
                if opcode == 10:
                    continue
                if opcode == 8:
                    break
                if opcode in (1, 2):
                    frag_op = opcode
                    frag = payload
                elif opcode == 0 and frag_op is not None:
                    # Continuations count toward one message; cap the total.
                    if len(frag) + len(payload) > FRAME_MAX:
                        raise WsReject(1009, "message too large")
                    frag += payload
                else:
                    continue
                if not fin:
                    continue
                data = frag
                op = frag_op
                frag_op = None
                frag = b""
                if op == 1:
                    self._on_text(live, data)
                else:
                    live.write(data)
        except WsReject as exc:
            print("term close sid=%s code=%s: %s" % (live.sid, exc.code, exc), flush=True)
            try:
                self._send_frame(8, struct.pack("!H", exc.code) + str(exc).encode("utf-8"))
            except (EOFError, OSError):
                pass
            # Nothing may follow a close frame: the sender stops here.
            self.ws_closed = True
            return
        except (EOFError, OSError, RuntimeError, ValueError):
            return

    def _on_text(self, live, data):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            live.write(data)
            return
        try:
            msg = json.loads(text)
        except ValueError:
            live.write(data)
            return
        if isinstance(msg, dict) and msg.get("type") == "stop":
            # Stop is the only client message that kills this PTY.
            live.shutdown()
            # Pop only once grok is gone; a grok that outlived the kill stays
            # in LIVE as stopping until _release_on_exit sees it exit.
            if live.proc.poll() is not None:
                with LIVE_LOCK:
                    if LIVE.get(live.sid) is live:
                        LIVE.pop(live.sid, None)
            print("term stop pid=%s sid=%s" % (live.proc.pid, live.sid), flush=True)
            raise EOFError("stopped")
        if isinstance(msg, dict) and msg.get("type") == "resize":
            live.resize(msg.get("cols"), msg.get("rows"))
            return
        live.write(data)


def bound_is_loopback(addr):
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


def bind_identity(host):
    """Loopback names the socket treats as 127.0.0.1.

    0.0.0.0 is not an alias of 127.0.0.1. A wildcard request must not
    count as a loopback server, or the reverse.
    """
    if not isinstance(host, str):
        return ""
    text = host.strip().lower()
    if text == "localhost":
        return "127.0.0.1"
    return text


def _health_body_ok(data, host, port, tls):
    if not isinstance(data, dict):
        return False
    if data.get("ok") is not True:
        return False
    if type(data.get("product")) is not str or data.get("product") != "ergosphere":
        return False
    # bool is a subclass of int. JSON true must not count as port 1 or pid 1.
    if type(data.get("port")) is not int or data.get("port") != port:
        return False
    if data.get("tls") is not (True if tls else False):
        return False
    if type(data.get("bind")) is not str or bind_identity(data.get("bind")) != bind_identity(host):
        return False
    pid = data.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    return True


def inspect_health(host, port, tls, token=None, timeout=1):
    # 0.0.0.0 is not a URL host that reaches the listener.
    # The bearer stays in the header. "match" is this server at this exposure.
    # "down" means nothing accepted the connection. Anything else answered,
    # or failed an authenticated probe, and is not already running.
    probe = "127.0.0.1" if host == "0.0.0.0" else host
    conn = None
    try:
        if tls:
            ctx = ssl._create_unverified_context()
            conn = http.client.HTTPSConnection(probe, port, timeout=timeout, context=ctx)
        else:
            conn = http.client.HTTPConnection(probe, port, timeout=timeout)
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        conn.request("GET", "/health", headers=headers)
        resp = conn.getresponse()
        status = resp.status
        raw = resp.read(8192)
    except ConnectionRefusedError:
        return "down"
    except TimeoutError:
        return "reject"
    except http.client.HTTPException:
        return "reject"
    except OSError as exc:
        if exc.errno == errno.ECONNREFUSED:
            return "down"
        if exc.errno in (errno.ECONNRESET, errno.EPIPE, errno.ETIMEDOUT):
            return "reject"
        return "error"
    except (ValueError, UnicodeError):
        return "error"
    finally:
        if conn is not None:
            conn.close()
    if status != 200:
        return "reject"
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return "reject"
    if _health_body_ok(data, host, port, tls):
        return "match"
    return "reject"


def health_matches(host, port, tls, token=None):
    return inspect_health(host, port, tls, token) == "match"


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Ergosphere")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--bind", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--tls-cert", default=None)
    parser.add_argument("--tls-key", default=None)
    args = parser.parse_args(argv)
    if (args.tls_cert is None) != (args.tls_key is None):
        parser.error("--tls-cert and --tls-key are both required")
    # Remember what the command line and environment set, so ergosphere.json
    # only fills the gaps and the settings page can say what overrides it.
    args.cli_bind = args.bind
    args.cli_port = args.port
    args.env_port = None
    if args.port is None:
        raw = os.environ.get("ERGOSPHERE_PORT")
        if raw:
            try:
                args.env_port = int(raw)
            except ValueError:
                parser.error("ERGOSPHERE_PORT is not an integer")
            if not valid_port(args.env_port):
                parser.error("port out of range")
    elif not valid_port(args.port):
        parser.error("port out of range")
    return args


def resolve_endpoint(args, config):
    # --bind/--port, then ERGOSPHERE_PORT, then ergosphere.json, then defaults.
    args.bind = args.cli_bind or config.get("bind") or DEFAULT_HOST
    if args.cli_port is not None:
        args.port = args.cli_port
    elif args.env_port is not None:
        args.port = args.env_port
    else:
        args.port = config.get("port") or DEFAULT_PORT
    return args


def require_grok():
    """grok path, or None after printing the error. Shared by --check and start."""
    binary = grok_bin()
    if not binary:
        print("grok not on PATH", file=sys.stderr, flush=True)
    return binary


def cmd_check(args, binary):
    tls = 1 if args.tls_cert else 0
    total, _rows = load_sessions(limit=None)
    print("bind=%s:%s" % (args.bind, args.port), flush=True)
    print("tls=%s" % tls, flush=True)
    print("agents=%s" % len(list_agents()), flush=True)
    print("sessions=%s" % total, flush=True)
    print("vendor=%s" % len(VENDOR_FILES), flush=True)
    print("grok=%s" % binary, flush=True)
    return 0


# A client gets this long to finish the TLS handshake before it is dropped.
TLS_HANDSHAKE_TIMEOUT = 10


class StopSignaled(Exception):
    """Ends serve_forever after SIGTERM/SIGINT (raised by service_actions)."""


class ErgosphereServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    tls_context = None

    def service_actions(self):
        # Called by serve_forever between requests (at least every 0.5 s), in
        # the main thread with no lock held: the safe place to act on a stop
        # signal (#132).
        super().service_actions()
        if STOP_SIGNALED:
            STOP.set()
            raise StopSignaled()

    def finish_request(self, request, client_address):
        # The handshake runs here, in the connection's own thread, not in the
        # accept loop: a client that never sends a ClientHello holds only itself.
        if self.tls_context is None:
            return super().finish_request(request, client_address)
        request.settimeout(TLS_HANDSHAKE_TIMEOUT)
        try:
            conn = self.tls_context.wrap_socket(request, server_side=True)
        except (OSError, ssl.SSLError) as exc:
            print("tls: handshake from %s failed: %s" % (client_address[0], exc), file=sys.stderr, flush=True)
            return None
        try:
            conn.settimeout(None)
            super().finish_request(conn, client_address)
        finally:
            self.shutdown_request(conn)
        return None


def runtime_fingerprint():
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for name in ("ergosphere.py", "vendor/addon-fit.js", "vendor/xterm.css", "vendor/xterm.js"):
        digest.update(hashlib.sha256((root / name).read_bytes()).digest())
    return digest.hexdigest()


RESTART_FALLBACK_ENV = "ERGOSPHERE_RESTART_FALLBACK"


def endpoint_problem(bind, port):
    """"" if bind/port can be bound now, else why not. Same options as the server."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind, port))
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            return "%s:%s is already in use by another program" % (bind, port)
        return "cannot listen on %s:%s (%s)" % (bind, port, exc.strerror or exc)
    finally:
        sock.close()
    return ""


# listen() result when this server already answers there; a second start exits 0.
ALREADY_RUNNING = "already running"


def listen(args, tls, token):
    """The bound server, ALREADY_RUNNING, or None after printing why not."""
    seen = inspect_health(args.bind, args.port, tls, token)
    if seen == "match":
        print("already running", file=sys.stderr, flush=True)
        return ALREADY_RUNNING
    if seen == "reject":
        print(
            "not starting: %s:%s is in use and did not validate as ergosphere; left that listener running"
            % (args.bind, args.port),
            file=sys.stderr,
            flush=True,
        )
        return None
    try:
        return ErgosphereServer((args.bind, args.port), Handler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(
                "not starting: %s:%s is in use and did not validate as ergosphere; left that listener running"
                % (args.bind, args.port),
                file=sys.stderr,
                flush=True,
            )
        else:
            print(
                "not starting: cannot listen on %s:%s (%s)"
                % (args.bind, args.port, exc.strerror or exc.errno),
                file=sys.stderr,
                flush=True,
            )
        return None


# Deploy scripts grep for this line to know the code sends READY=1 and watchdog pings.
SYSTEMD_NOTIFY = 1


def sd_notify(message):
    """Send one systemd notification. False when NOTIFY_SOCKET is unset or the send failed.

    Protocol (sd_notify(3)): one datagram to the AF_UNIX socket in
    NOTIFY_SOCKET; a leading "@" names the Linux abstract namespace.
    """
    addr = os.environ.get("NOTIFY_SOCKET", "")
    if not addr or addr[0] not in "/@":
        return False
    if addr[0] == "@":
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sock:
            sock.connect(addr)
            sock.sendall(message.encode("ascii"))
    except OSError:
        return False
    return True


def watchdog_interval():
    """Seconds between WATCHDOG=1 pings (a quarter of WATCHDOG_USEC), or None when not asked.

    sd_watchdog_enabled(3) asks for at least every half; a quarter leaves room
    for a busy LIVE_LOCK or a slow check before systemd's deadline.
    """
    if not os.environ.get("NOTIFY_SOCKET"):
        return None
    raw = os.environ.get("WATCHDOG_USEC", "")
    if not raw.isdigit() or int(raw) <= 0:
        return None
    # WATCHDOG_PID names the process systemd expects pings from.
    pid = os.environ.get("WATCHDOG_PID", "")
    if pid and pid != str(os.getpid()):
        return None
    return int(raw) / 4e6


def can_serve(httpd, timeout=2, health_timeout=1):
    """True only when LIVE_LOCK is free within timeout and our own /health answers."""
    if not LIVE_LOCK.acquire(timeout=timeout):
        return False
    LIVE_LOCK.release()
    host, port = httpd.server_address[:2]
    return inspect_health(host, port, httpd.tls, httpd.token, timeout=health_timeout) == "match"


def start_watchdog(httpd):
    """Ping the systemd watchdog only while the server can serve, so a hang is restarted."""
    interval = watchdog_interval()
    if interval is None:
        return None

    # After a failed check, retry soon instead of waiting a full interval, so
    # a slow miss or a busy LIVE_LOCK still ends in a ping before the deadline.
    retry = min(1.0, interval / 4)
    # One check (lock wait + /health) must fit well inside the deadline, even
    # with a short WatchdogSec: each part gets at most a quarter interval. No
    # minimum here: a floor longer than that quarter eats the deadline's margin.
    lock_wait = min(2.0, interval / 4)
    health_wait = min(1.0, interval / 4)

    def loop():
        # Check and ping at once: READY=1 does not reset the watchdog timer, so
        # after a restart (exec, same pid) the first ping must not wait a full interval.
        healthy = True
        while True:
            ok = can_serve(httpd, timeout=lock_wait, health_timeout=health_wait)
            if ok:
                sd_notify("WATCHDOG=1")
            if ok != healthy:
                print("watchdog: %s" % ("healthy again, pinging" if ok else "self-check failed, ping skipped, retrying"), flush=True)
                healthy = ok
            if STOP.wait(interval if ok else retry):
                return

    thread = threading.Thread(target=loop, name="watchdog", daemon=True)
    thread.start()
    print("watchdog: on, self-check and ping every %.1fs" % interval, flush=True)
    return thread


# Log lines waiting for the writer thread. Past this a line is dropped and counted.
LOG_QUEUE_MAX = 1000
# How long a stop or restart waits for queued log lines to reach the log.
LOG_DRAIN_WAIT = 2.0
LOG_QUEUE = queue.Queue(LOG_QUEUE_MAX)


class QueuedLog:
    """Stands in for sys.stdout/sys.stderr: a stalled log never blocks the caller (#70).

    Callers only put whole lines on LOG_QUEUE; one writer thread writes them.
    print() writes text and "\\n" separately, so each thread keeps its partial
    line until the newline and two threads' lines never interleave.
    """

    dropped = 0

    def __init__(self, stream):
        self.stream = stream
        self.partial = {}  # thread id -> text written after its last newline

    def write(self, text):
        me = threading.get_ident()
        *lines, rest = (self.partial.pop(me, "") + text).split("\n")
        if rest:
            self.partial[me] = rest
        for line in lines:
            self._put(line + "\n")
        return len(text)

    def flush(self):
        rest = self.partial.pop(threading.get_ident(), "")
        if rest:
            self._put(rest)

    def _put(self, text):
        try:
            LOG_QUEUE.put_nowait((self.stream, text))
        except queue.Full:
            QueuedLog.dropped += 1

    def __getattr__(self, name):
        return getattr(self.stream, name)


def _log_writer():
    while True:
        item = LOG_QUEUE.get()
        if isinstance(item, threading.Event):
            item.set()
            continue
        stream, text = item
        try:
            if QueuedLog.dropped:
                count, QueuedLog.dropped = QueuedLog.dropped, 0
                stream.write("log: dropped %d lines while the log was blocked\n" % count)
            stream.write(text)
            stream.flush()
        except (OSError, ValueError):
            QueuedLog.dropped += 1


def start_log_writer():
    if isinstance(sys.stdout, QueuedLog):
        return
    sys.stdout, sys.stderr = QueuedLog(sys.stdout), QueuedLog(sys.stderr)
    threading.Thread(target=_log_writer, name="log", daemon=True).start()
    atexit.register(drain_log)


def drain_log(timeout=LOG_DRAIN_WAIT):
    """Wait, at most timeout seconds, until the lines queued so far are written."""
    if not isinstance(sys.stdout, QueuedLog):
        return True
    sys.stdout.flush()
    sys.stderr.flush()
    done = threading.Event()
    try:
        LOG_QUEUE.put(done, timeout=timeout)
    except queue.Full:
        return False
    return done.wait(timeout)


def serve(args, config):
    tls = bool(args.tls_cert)
    # Unset ERGOSPHERE_TOKEN means no bearer check, including --bind 0.0.0.0.
    # A set value is a path to a one-line token file such as ergosphere.token,
    # not the token itself. The file is read once here, at startup.
    if os.environ.get("ERGOSPHERE_TOKEN"):
        token = read_token_file()
    else:
        token = None
    httpd = listen(args, tls, token)
    # After a restart the previous endpoint is the fallback, so a port that
    # was taken between Save and Restart does not leave nothing listening.
    fallback = os.environ.pop(RESTART_FALLBACK_ENV, "")
    if httpd is None and fallback:
        host, _sep, port_text = fallback.rpartition(":")
        if valid_bind(host) and port_text.isdigit() and valid_port(int(port_text)):
            print(
                "restart: %s:%s is not available; falling back to %s:%s"
                % (args.bind, args.port, host, port_text),
                file=sys.stderr,
                flush=True,
            )
            args.bind, args.port = host, int(port_text)
            httpd = listen(args, tls, token)
    if httpd is ALREADY_RUNNING:
        # Under systemd this start failed: another Ergosphere holds the port,
        # and exit 0 before READY=1 would read as a protocol error.
        if os.environ.get("NOTIFY_SOCKET"):
            print(
                "not starting under systemd: another Ergosphere already serves %s:%s; "
                "stop it, then start this unit again" % (args.bind, args.port),
                file=sys.stderr,
                flush=True,
            )
            return 1
        return 0
    if httpd is None:
        return 1
    start_log_writer()
    httpd.token = token
    httpd.tls = tls
    httpd.args = args
    httpd.started = int(time.time() * 1000)
    httpd.config = config
    # The agent map the launch path and the session list read. Settings
    # replaces this dict (never mutates it) so a reader sees old or new.
    httpd.cwd_defaults = dict(config["agents"])
    # Keep the fingerprint of the loaded code, not a later on-disk version.
    httpd.code_sha256 = runtime_fingerprint()
    global LINK_URL
    LINK_URL = link_endpoint(httpd.server_address[0], httpd.server_address[1], tls)
    if not token and not bound_is_loopback(httpd.server_address[0]):
        print(
            "warning: %s:%s is not loopback and has no token; anyone who can reach "
            "this port can run grok as this user" % (httpd.server_address[0], args.port),
            file=sys.stderr,
            flush=True,
        )
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(args.tls_cert, args.tls_key)
        httpd.tls_context = ctx
    print("ERGOSPHERE_READY port=%s tls=%s" % (args.port, 1 if tls else 0), flush=True)

    def _stop(_signum, _frame):
        # Only the flag (#132): no lock, no print, no thread start. A second
        # signal while the main thread held LIVE_LOCK in kill_all left one
        # thread waiting on that lock forever, deaf to every later SIGTERM.
        global STOP_SIGNALED
        STOP_SIGNALED = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    # Under systemd Type=notify: ready once listening (also after a restart,
    # which keeps the pid), then watchdog pings while it can serve.
    sd_notify("READY=1")
    start_watchdog(httpd)
    try:
        httpd.serve_forever()
    except StopSignaled:
        pass
    finally:
        # Also when the signal came as serve_forever was already returning
        # (a Settings restart): STOP before kill_all, so a spawn in flight
        # kills its child, and the stop wins over the restart below.
        if STOP_SIGNALED:
            STOP.set()
        kill_all()
        httpd.server_close()
    # A stop request wins over a pending restart: a service manager or the
    # installer that sent SIGTERM must see the process exit. The flag too: a
    # signal during the kill_all or server_close above set only the flag.
    if RESTART.is_set() and not STOP.is_set() and not STOP_SIGNALED:
        return restart_self(httpd.server_address[0], httpd.server_address[1])
    return 0


def restart_self(old_bind, old_port):
    # Same interpreter and the same command line, so new settings apply.
    # The listener is already closed and sockets are not inherited.
    argv = list(getattr(sys, "orig_argv", None) or [sys.executable] + sys.argv)
    env = dict(os.environ)
    env[RESTART_FALLBACK_ENV] = "%s:%s" % (old_bind, old_port)
    print("restarting: %s (fallback %s:%s)" % (" ".join(argv), old_bind, old_port), flush=True)
    sys.stderr.flush()
    drain_log()
    # A fresh watchdog interval for the new process to come up in.
    if watchdog_interval() is not None:
        sd_notify("WATCHDOG=1")
    # A stop that arrived after serve's check (during the drain above) wins
    # (#96). From here on SIGTERM/SIGINT take their default action, so one that
    # lands before execve ends the process instead of being lost in the exec.
    # signal.signal runs a handler still pending first; the wakeup fd catches
    # a signal the C-level handler took between that check and the switch.
    # No free descriptor (EMFILE) must not cost the restart: switch without it.
    try:
        wake_r, wake_w = os.pipe()
    except OSError:
        wake_r = wake_w = -1
    if wake_w >= 0:
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        old_wake = signal.set_wakeup_fd(wake_w)
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
    finally:
        if wake_w >= 0:
            signal.set_wakeup_fd(old_wake)
    caught = b""
    if wake_r >= 0:
        try:
            caught = os.read(wake_r, 64)
        except BlockingIOError:
            pass
        os.close(wake_r)
        os.close(wake_w)
    if STOP_SIGNALED or caught:
        print("restart: stop signal received; exiting instead", flush=True)
        return 0
    try:
        os.execve(sys.executable, argv, env)
    except OSError as exc:
        print("restart failed: %s" % (exc.strerror or exc), file=sys.stderr, flush=True)
        return 1


def main(argv):
    if len(argv) == 2 and argv[0] == "--open-link":
        return open_link_main(argv[1])
    args = parse_args(argv)
    # --check only reports. It does not write the migrated config.
    config = load_config(migrate=not args.check)
    resolve_endpoint(args, config)
    require_vendor()
    # Before binding: a server without grok would listen but never open a terminal.
    binary = require_grok()
    if not binary:
        return 1
    if args.check:
        return cmd_check(args, binary)
    return serve(args, config)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
