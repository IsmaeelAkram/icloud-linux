#!/usr/bin/env python3
"""Status file for icloud-linux: the writer, the hardened reader and the state logic.

The driver (driver.py) runs a StatusPublisher that writes what it knows to a
private status.json about once a second. Readers -- './icloudctl status', the
menu bar icon and any other bar or script -- read it with read_snapshot() and
combine it with systemd's view of icloud.service in derive_state(), which
decides the one headline every reader shows.

The file is the only contract between the driver and its readers. It flows one
way, holds facts rather than wording, and is described in README.md ("Status
file"). Readers must treat every field as optional: coerce_snapshot() turns
missing, unknown or wrong-typed values into None.

Standard library only, Python 3.8+, so the tray can use the system Python.

Usage:
  python3 icloud_status.py --summary [--path STATUS_JSON]
"""

import argparse
import collections
import errno
import json
import logging
import math
import os
import queue
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time


SCHEMA_VERSION = 1
STATUS_DIR_NAME = "icloud-linux"
STATUS_FILE_NAME = "status.json"
REAUTH_PID_NAME = "reauth.pid"
UNIT_NAME = "icloud.service"

# Writer timing and limits.
TICK_SECONDS = 1.0
HEARTBEAT_SECONDS = 5.0
QUEUE_LIMIT = 50000
# The last this many queue entries are kept for events that clear problems or
# add an activity row (see _PRIORITY_EVENTS), so a flood of other events can't
# crowd them out.
QUEUE_RESERVED = 5000
# How long stop() waits for a tick in progress before it writes the final
# snapshot from the last one.
STOP_LOCK_SECONDS = 1.5
MAX_TRANSFERS = 10
FOLDER_CHECK_STATES = ("checking", "checked", "failed")
CHECKING_HEADLINE = "Checking iCloud for changes\u2026"
MAX_ACTIVITY = 30
MAX_PROBLEMS = 20
PROBLEM_EXPIRY_SECONDS = 15 * 60  # Where nothing says whether it is solved (_drop_old_problems()).
BACKGROUND_FOLD_SECONDS = 10 * 60
STRAY_TMP_SECONDS = 60
WRITE_ERROR_LOG_SECONDS = 10 * 60
PENDING_RECOUNT_SECONDS = 60
PENDING_RECOUNT_MIN_SECONDS = 5
DISK_CHECK_SECONDS = 10
# Below this much free space on the cache's disk, downloads and saves fail.
DISK_FULL_BYTES = 64 * 1024 * 1024
DISK_ERROR_SECONDS = 5 * 60
NETWORK_WINDOW_SECONDS = 120
NETWORK_ERROR_THRESHOLD = 3
SERVER_WINDOW_SECONDS = 5 * 60
SERVER_ERROR_THRESHOLD = 5
SUMMARY_LIMIT = 120

# Reader limits and trust rules.
MAX_STATUS_BYTES = 1024 * 1024
TRUST_HEARTBEAT_SECONDS = 30.0
STARTUP_GRACE_SECONDS = 30.0
# A parse error keeps the last good snapshot for this long (two heartbeats).
PARSE_ERROR_GRACE_SECONDS = 2 * HEARTBEAT_SECONDS
KEEPS_STOPPING_WINDOW_SECONDS = 10 * 60
KEEPS_STOPPING_RESTARTS = 2
SYNCING_ON_SECONDS = 1.0
SYNCING_OFF_SECONDS = 5.0
STUCK_DOWNLOAD_SECONDS = 15 * 60
STUCK_DOWNLOAD_BYTES_PER_SECOND = 200 * 1000
PROBLEM_FAILING_SECONDS = 10 * 60
PROBLEM_FAILING_ATTEMPTS = 3

PHASES = ("starting", "signing_in", "preparing", "mounting", "running", "stopping", "stopped")
STARTUP_PHASES = ("starting", "signing_in", "preparing", "mounting")
PHASE_DETAILS = ("waiting_for_network", "reconciling", "first_crawl")
AUTH_STATES = ("unknown", "ok", "expired", "signed_out")
# server_error and environment_error are the driver's SIGN_IN_ADVICE keys for
# a sign-in that failed for those reasons; readers that don't know a reason
# treat it as "unknown".
AUTH_REASONS = (
    "session_expired",
    "reauth_required",
    "terms_required",
    "bad_credentials",
    "account_locked",
    "offline_at_startup",
    "server_error",
    "environment_error",
    "unknown",
)
CRAWL_REASONS = ("initial", "startup", "scheduled", "manual")
TRANSFER_KINDS = ("download", "upload", "folder", "delete")
TRANSFER_STATES = ("waiting", "active")
TRANSFER_CAUSES = ("background", "open", "revalidate", "sync")
ACTIVITY_OPS = (
    "uploaded",
    "downloaded",
    "deleted",
    "moved",
    "renamed",
    "folder_created",
    "remote_changes",
    "conflict",
    "refreshed_on_open",
)
PROBLEM_OPS = ("download", "upload", "delete", "move", "folder", "open", "enumerate", "apply")
PROBLEM_CATEGORIES = (
    "server",
    "network",
    "throttled",
    "disk",
    "auth",
    "environment",
    "stalled",
    "blocked",
    "other",
)
# The driver's operation names (ICloudSyncEngine._note_api_error) for the
# per-item problems they can cause. Failures without a path, or of a crawl or
# an open-time revalidation, only feed the conditions.
_PROBLEM_OP_FOR = {
    "download": "download",
    "upload": "upload",
    "delete": "delete",
    "move": "move",
    "folder": "folder",
    "open": "open",
    "read": "open",
    "write": "open",
    "truncate": "open",
    "enumerate": "enumerate",
    "apply": "apply",
}
# Problems that a check of iCloud finds: they stay until one doesn't any more.
_CHECK_OPS = ("enumerate", "apply")
# Problems with a change made here: they stay until it is sent or undone,
# however long the driver waits before it tries again.
_UNSENT_OPS = ("upload", "delete", "folder", "move")
# Which op's success clears which problems for the same path.
_CLEARS = {
    "hydrate-complete": ("download", "open"),
    "download-complete": ("download",),
    "file-sync-complete": ("upload",),
    "file-already-uploaded": ("upload",),
    "directory-create-complete": ("folder", "upload"),
    "directory-sync-complete": ("folder", "upload"),
    "delete-complete": ("delete",),
    "move-complete": ("move",),
    "apply-complete": ("apply",),
}
# Rare events that clear problems or add activity rows: they get the queue's
# reserved space (StatusHandler).
_PRIORITY_EVENTS = frozenset(_CLEARS) | frozenset(("revalidate-refreshed", "conflict", "folder-refreshed"))
# After these, what waits to be sent may have changed. Local file operations count too.
_PENDING_EVENTS = frozenset((
    "file-sync-complete", "file-already-uploaded", "directory-create-complete", "directory-sync-complete",
    "delete-complete", "delete-undone", "move-complete", "upload-blocked", "conflict", "remote-detach",
    "folder-refreshed", "refresh-complete",
))
# These show that iCloud answers. So does "delete-complete" if iCloud had the item.
_ICLOUD_ANSWERED_EVENTS = frozenset((
    "file-sync-complete", "file-already-uploaded", "directory-create-complete", "move-complete",
))
# What SyncState.ASIDE_PREFIX is: such a path is made up, and never shown.
SET_ASIDE_PREFIX = "/.icloud-linux-deleted-"
# High-rate file operations: the driver doesn't queue these (ICloudFS.local_change_at).
UNQUEUED_FILE_OPS = ("write", "truncate", "utime")
UNIT_PROPERTIES = (
    "LoadState",
    "ActiveState",
    "SubState",
    "Result",
    "MainPID",
    "NRestarts",
    "ExecMainStatus",
    "ActiveEnterTimestampMonotonic",
)
AUTO_RESTART_SUBSTATES = (
    "auto-restart",
    "auto-restart-queued",
    "dead-before-auto-restart",
    "failed-before-auto-restart",
)

logger = logging.getLogger("icloud")


# -- Where the file lives ------------------------------------------------------


def runtime_dir(environ=None, uid=None):
    """Return the private per-user directory for status.json and reauth.pid.

    $XDG_RUNTIME_DIR/icloud-linux, else /run/user/<uid>/icloud-linux when that
    directory exists and belongs to the user, else
    ~/.local/state/icloud-linux. icloudctl uses the same rule.
    """
    environ = os.environ if environ is None else environ
    uid = os.getuid() if uid is None else uid
    xdg = environ.get("XDG_RUNTIME_DIR")
    if xdg and os.path.isabs(xdg):
        return os.path.join(xdg, STATUS_DIR_NAME)
    run_user = "/run/user/%d" % uid
    try:
        info = os.stat(run_user)
        if stat.S_ISDIR(info.st_mode) and info.st_uid == uid:
            return os.path.join(run_user, STATUS_DIR_NAME)
    except OSError:
        pass
    home = environ.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".local", "state", STATUS_DIR_NAME)


def status_path(environ=None, uid=None):
    """Return where status.json is written: $ICLOUD_STATUS_PATH, else runtime_dir()."""
    environ = os.environ if environ is None else environ
    override = environ.get("ICLOUD_STATUS_PATH")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(runtime_dir(environ, uid), STATUS_FILE_NAME)


def reauth_pid_path(environ=None, uid=None):
    """Return the file './icloudctl reauth' holds its pid in while it runs."""
    return os.path.join(runtime_dir(environ, uid), REAUTH_PID_NAME)


# -- Driver side: events --------------------------------------------------------
#
# The driver's threads report events with note() and note_error(), and log
# lines can carry an event with extra={"icloud_event": ..., "icloud_fields":
# {...}}. Both only put a tuple on the running publisher's queue; with no
# publisher they do nothing.

_sink = None
_cause_local = threading.local()


class cause:
    """Context manager: downloads on this thread are reported with *name* as their cause.

    Used where the thread name can't tell, for example for the download an
    open-time revalidation does on a FUSE thread.
    """

    def __init__(self, name):
        self.name = name
        self.previous = None

    def __enter__(self):
        self.previous = getattr(_cause_local, "value", None)
        _cause_local.value = self.name
        return self

    def __exit__(self, *exc_info):
        _cause_local.value = self.previous
        return False


def current_cause():
    """Return why the current thread transfers a file: background, sync, open or revalidate."""
    override = getattr(_cause_local, "value", None)
    if override:
        return override
    name = threading.current_thread().name
    if name.startswith("warmup") or name == "icloud-warmup-resume":
        return "background"
    if name in ("icloud-upload", "icloud-manual"):
        return "sync"
    return "open"


def note(event, fields=None, level=logging.INFO):
    """Report a driver event (the same names as its "sync <event>" log lines)."""
    sink = _sink
    if sink is None or level < logging.INFO:
        return
    sink.push(("event", time.time(), event, fields or {}, current_cause()))


def note_error(op, path, category, exc):
    """Report a failed iCloud request. *category* is classify_icloud_error()'s."""
    sink = _sink
    if sink is None:
        return
    try:
        text = str(exc)[:2000]
        code = getattr(exc, "code", None)
        code = int(code) if isinstance(code, int) or (isinstance(code, str) and code.isdigit()) else None
    except Exception:
        text, code = type(exc).__name__, None
    sink.push(("error", time.time(), op, path, category, text, code))


class StatusHandler(logging.Handler):
    """Bounded queue between the driver's threads and the publisher thread.

    Attached to the 'icloud' logger, it takes log records that carry an
    icloud_event; note() and note_error() push to it directly. Neither ever
    blocks or raises. Past QUEUE_LIMIT entries, events are counted in
    *dropped* and discarded; the last *reserved* entries take only the
    events in _PRIORITY_EVENTS.

    High-rate file operations (write, truncate, utime) never come here: the
    driver records them in ICloudFS.local_change_at instead.
    """

    def __init__(self, limit=QUEUE_LIMIT, reserved=QUEUE_RESERVED):
        super().__init__(level=logging.INFO)
        self.queue = queue.SimpleQueue()
        self.limit = limit
        self.reserved = min(reserved, limit)
        self.dropped = 0

    def push(self, item):
        try:
            size = self.queue.qsize()
            if size >= self.limit or (size >= self.limit - self.reserved and not _is_priority(item)):
                self.dropped += 1
                return
            self.queue.put_nowait(item)
        except Exception:
            self.dropped += 1

    def handle(self, record):
        # No handler lock: emit() is one put_nowait.
        if record.levelno >= self.level:
            self.emit(record)
        return True

    def emit(self, record):
        try:
            event = getattr(record, "icloud_event", None)
            if event is None:
                return
            fields = getattr(record, "icloud_fields", None)
            self.push(("event", record.created, event, fields if isinstance(fields, dict) else {}, current_cause()))
        except Exception:
            self.dropped += 1

    def drain(self, limit=None):
        """Yield queued items without blocking (at most *limit*)."""
        count = 0
        while limit is None or count < limit:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                return
            count += 1
            yield item


def _is_priority(item):
    try:
        return item[0] == "event" and item[2] in _PRIORITY_EVENTS
    except Exception:
        return False


# -- Driver side: the publisher ---------------------------------------------------


_CONTROL_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
# A URL's path and query can carry account ids (dsid=...): keep only its host.
_URL = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://)(?:[^\s/?#@]*@)?([^\s/?#:]+)(?::\d+)?([/?#]\S*)?")


def strip_controls(text):
    """Remove control and bidi formatting characters from *text*."""
    return _CONTROL_CHARS.sub("", text)


def sanitize_summary(text, apple_id=None, limit=SUMMARY_LIMIT):
    """Return an error message as one short, safe line for status.json.

    Cut at the first " {" or "<html" (pyicloud appends response bodies), with
    whitespace collapsed, control and bidi characters removed, URLs cut to
    their host, the configured Apple ID replaced with "<apple-id>" and any
    other e-mail address with "<email>", and at most *limit* characters.
    """
    try:
        text = " ".join(strip_controls(str(text)).split())
    except Exception:
        return ""
    lowered = text.lower()
    cut = len(text)
    for marker in (" {", "<html", "<!doctype"):
        index = lowered.find(marker)
        if index != -1:
            cut = min(cut, index)
    text = text[:cut].rstrip(" :;,")
    text = _URL.sub(lambda match: match.group(1) + match.group(2) + ("/\u2026" if match.group(3) else ""), text)
    if apple_id:
        text = re.sub(re.escape(str(apple_id)), "<apple-id>", text, flags=re.IGNORECASE)
    text = _EMAIL.sub("<email>", text)
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "\u2026"
    return text


def problem_summary(category, text, code=None, apple_id=None):
    """Return the one-line reason shown for a problem row."""
    if category == "network":
        return "iCloud didn't respond"
    if category == "throttled":
        return "iCloud is limiting requests"
    if category == "server":
        return "iCloud server error (%d)" % code if code else "iCloud server error"
    if category == "auth":
        return "iCloud session expired"
    if category == "disk":
        return "the disk is full"
    if category == "environment":
        return "program files changed; restart needed"
    if category == "stalled":
        return "iCloud took too long to respond"
    return sanitize_summary(text, apple_id) or "unknown error"


def _is_under(path, prefix):
    if not isinstance(path, str) or not isinstance(prefix, str):
        return False
    return prefix == "/" or path == prefix or path.startswith(prefix.rstrip("/") + "/")


def write_status_file(path, data):
    """Atomically replace *path* with *data* as JSON: file 0600 in a 0700 directory.

    The directory is made private only when it is an icloud-linux directory
    or was just created: a $ICLOUD_STATUS_PATH elsewhere (say $HOME) keeps
    its mode. The file itself is always 0600.
    """
    directory = os.path.dirname(path) or "."
    created = False
    try:
        os.mkdir(directory, 0o700)
        created = True
    except FileExistsError:
        pass
    except FileNotFoundError:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        created = True
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(errno.ENOTDIR, "status directory is not a directory", directory)
    ours = created or os.path.basename(directory) == STATUS_DIR_NAME
    if info.st_uid == os.getuid():
        if ours and stat.S_IMODE(info.st_mode) != 0o700:
            os.chmod(directory, 0o700)
    elif os.path.basename(directory) == STATUS_DIR_NAME:
        raise OSError(errno.EPERM, "status directory belongs to another user", directory)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".status-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            json.dump(data, handle, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def remove_stray_tmp_files(directory, now=None, older_than=STRAY_TMP_SECONDS):
    """Remove .status-*.tmp files a killed writer left behind in *directory*."""
    now = time.time() if now is None else now
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    removed = 0
    for name in names:
        if not (name.startswith(".status-") and name.endswith(".tmp")):
            continue
        full = os.path.join(directory, name)
        try:
            info = os.lstat(full)
            if stat.S_ISREG(info.st_mode) and now - info.st_mtime > older_than:
                os.unlink(full)
                removed += 1
        except OSError:
            pass
    return removed


class StatusPublisher:
    """Writes the driver's status to status.json from its 'icloud-status' thread.

    Every TICK_SECONDS it drains the event queue (folding events into activity
    rows, problems and counters), reads the engine's attributes, and writes
    the file if anything changed, or every HEARTBEAT_SECONDS regardless. A
    phase change writes at once. Each step is wrapped: an error is counted in
    publisher_errors and the heartbeat goes on.

    It never takes a per-path lock. It reads the engine's downloads_lock and
    transfers_lock for a moment each, and the sync database only through
    occasional pending-upload counts. Those counts and the free-space check
    can block (on the database lock, or a hung disk), so they run outside
    _tick_lock, and stop() never waits on them: it gives a tick in progress
    STOP_LOCK_SECONDS, then writes phase=stopped from the last snapshot.
    """

    def __init__(
        self,
        fs,
        path=None,
        apple_id=None,
        config=None,
        paths=None,
        mountpoint=None,
        clock=time.time,
        monotonic=time.monotonic,
        interval=TICK_SECONDS,
        statvfs=os.statvfs,
    ):
        self.fs = fs
        self.path = path or status_path()
        self.apple_id = apple_id
        self.config = dict(config or {})
        self.paths = dict(paths or {})
        self.mountpoint = mountpoint
        self.clock = clock
        self.monotonic = monotonic
        self.interval = interval
        self.statvfs = statvfs
        self.handler = StatusHandler()
        self.pid = os.getpid()
        self.started_at = clock()
        self.phase = "starting"
        self.phase_detail = None
        self.seq = 0
        self.publisher_errors = 0
        self._phase_lock = threading.Lock()
        self._tick_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._stopped = False
        self.thread = None
        self._last_text = None
        self._last_content = None
        self._last_auth = None
        self._last_write_mono = None
        self._last_error_log_mono = None
        # Folded state.
        self.activity = collections.deque(maxlen=MAX_ACTIVITY)
        self.problems = collections.OrderedDict()
        self.suppressed_open_failures = 0
        self.local_change_at = None
        self.background_done = 0
        self._background_row = None
        # {name that an item got on iCloud to make way until it is sent: its own}
        self._renamed_aside = {}
        self._next_activity_id = 1
        self._network_errors = collections.deque(maxlen=64)
        self._server_errors = collections.deque(maxlen=64)
        self._answered_at = None
        self._delete_is_remote = False
        self._network_since = None
        self._network_summary = None
        self._server_since = None
        self._server_summary = None
        self._disk_error_at = None
        self._disk_since = None
        self._disk_free = None
        self._disk_checked_mono = None
        self._environment_since = None
        self._auth_category = None
        self._reported_crawl = None
        self._pending = None
        self._pending_at = None
        # What engine.unsent_changes() said, and when.
        self._unsent = None
        self._unsent_at = None
        self._pending_counted_mono = None
        self._pending_dirty = True
        self._fs_local_change_at = None

    # -- lifecycle --

    def start(self):
        """Write the first snapshot and start the 'icloud-status' thread."""
        global _sink
        remove_stray_tmp_files(os.path.dirname(self.path), self.clock())
        self.tick(force=True)
        self.thread = threading.Thread(target=self._run, name="icloud-status", daemon=True)
        self.thread.start()
        # Only once the thread runs, so a failed start leaves nothing queueing events.
        logging.getLogger("icloud").addHandler(self.handler)
        _sink = self.handler
        return self

    def set_phase(self, phase, detail=None):
        """Record the driver's startup or shutdown phase; written at once."""
        with self._phase_lock:
            if self._stopped:
                return
            self.phase = phase
            self.phase_detail = detail
        self._wake.set()

    def stop(self, final=True):
        """Stop the thread; with *final*, write phase=stopped. Safe to call more than once."""
        global _sink
        with self._phase_lock:
            if self._stopped:
                return
            self._stopped = True
            if final:
                self.phase = "stopped"
                self.phase_detail = None
        self._stop.set()
        self._wake.set()
        logging.getLogger("icloud").removeHandler(self.handler)
        if _sink is self.handler:
            _sink = None
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)
        if final:
            self._final_tick()

    def _final_tick(self):
        """Write phase=stopped without waiting long for a tick in progress (see stop())."""
        if self._tick_lock.acquire(timeout=STOP_LOCK_SECONDS):
            try:
                # No pending-upload count or free-space check: they may block.
                now, mono = self.clock(), self.monotonic()
                self._drain_safely(now)
                self._collect_and_write(now, mono, force=True)
            finally:
                self._tick_lock.release()
            return
        # A tick is stuck (on an engine lock, say): write what it last wrote.
        try:
            content = dict(self._last_content or {})
            content.update(phase="stopped", phase_detail=None, publisher_errors=self.publisher_errors)
            self._write(content, self.clock(), self.monotonic())
        except Exception as exc:
            self._count_error("writing %s" % self.path, exc)

    def _run(self):
        while not self._stop.is_set():
            woken = self._wake.wait(self.interval)
            self._wake.clear()
            if self._stop.is_set():
                return
            self.tick(force=woken)

    # -- one tick --

    def tick(self, force=False):
        """Fold queued events, collect the engine's state and write if needed. Never raises."""
        now = self.clock()
        mono = self.monotonic()
        with self._tick_lock:
            self._drain_safely(now)
        # Outside the lock: these may block (see the class docstring).
        self._sample(mono)
        with self._tick_lock:
            if self._stopped and threading.current_thread() is self.thread:
                return  # stop() writes the last one
            self._collect_and_write(now, mono, force)

    def _drain_safely(self, now):
        try:
            self._drain(now)
        except Exception as exc:
            self._count_error("folding events", exc)

    def _collect_and_write(self, now, mono, force):
        try:
            content = self._collect(now, mono)
        except Exception as exc:
            self._count_error("collecting status", exc)
            content = dict(self._last_content or {"phase": self.phase})
            content["publisher_errors"] = self.publisher_errors
        try:
            text = json.dumps(content, sort_keys=True, allow_nan=False, default=str)
            auth = json.dumps(content.get("auth"), sort_keys=True, default=str)
            due = self._last_write_mono is None or mono - self._last_write_mono >= HEARTBEAT_SECONDS
            if force or due or text != self._last_text or auth != self._last_auth:
                self._write(content, now, mono)
                self._last_text = text
                self._last_auth = auth
                self._last_content = content
        except Exception as exc:
            self._count_error("writing %s" % self.path, exc)

    def _sample(self, mono):
        """Check free space and count pending uploads when due; skipped once stopping."""
        if self._stop.is_set():
            return
        try:
            self._check_disk(mono)
        except Exception as exc:
            self._count_error("checking free space", exc)
        if self._stop.is_set():
            return
        self._note_fs_change()
        try:
            self._count_pending(getattr(self.fs, "sync_engine", None), mono)
        except Exception as exc:
            self._count_error("counting pending uploads", exc)

    def _count_error(self, what, exc):
        self.publisher_errors += 1
        mono = self.monotonic()
        if self._last_error_log_mono is None or mono - self._last_error_log_mono >= WRITE_ERROR_LOG_SECONDS:
            self._last_error_log_mono = mono
            try:
                logger.warning("Status file: error %s: %s", what, exc)
            except Exception:
                pass

    def _write(self, content, now, mono):
        self.seq += 1
        data = dict(content)
        data.update(
            schema_version=SCHEMA_VERSION,
            pid=self.pid,
            started_at=self.started_at,
            updated_at=now,
            heartbeat_mono=mono,
            seq=self.seq,
        )
        # Counted before the write, so a failed write still advances the heartbeat clock.
        self._last_write_mono = mono
        write_status_file(self.path, data)

    # -- folding events --

    def _drain(self, now):
        for item in self.handler.drain(limit=QUEUE_LIMIT):
            try:
                if item[0] == "event":
                    _, at, event, fields, cause_name = item
                    self._fold_event(event, fields, at, cause_name)
                elif item[0] == "error":
                    _, at, op, path, category, text, code = item
                    self._fold_error(op, path, category, text, code, at)
            except Exception as exc:
                self._count_error("folding an event", exc)

    def _fold_event(self, event, fields, at, cause_name):
        path = fields.get("path")
        path = path if isinstance(path, str) else None
        target = fields.get("target_path")
        target = target if isinstance(target, str) else None
        for op in _CLEARS.get(event, ()):
            self._clear_problem(op, path)
        if event in _PENDING_EVENTS:
            self._pending_dirty = True
        if event == "delete-start":
            self._delete_is_remote = bool(fields.get("remote"))
        if event in _ICLOUD_ANSWERED_EVENTS or (event == "delete-complete" and self._delete_is_remote):
            self._answered_at = at
        if event == "hydrate-complete":
            if fields.get("source") != "remote":
                return
            if cause_name in ("background", "sync"):
                self.background_done += 1
                self._fold_background_download(path, at)
            elif cause_name != "revalidate":  # reported as refreshed_on_open
                self._add_activity("downloaded", path, at)
        elif event == "revalidate-refreshed":
            self._add_activity("refreshed_on_open", path, at)
        elif event in ("file-sync-complete", "file-already-uploaded"):  # The latter if iCloud's answer got lost.
            self._add_activity("uploaded", path, at)
        elif event == "directory-create-complete":
            self._add_activity("folder_created", path, at)
        elif event == "rename-aside":
            self._renamed_aside[target] = self._renamed_aside.pop(path, path)
        elif event == "delete-complete":
            path = self._renamed_aside.pop(path, path)
            self._add_activity("deleted", path, at)
        elif event == "move-complete":
            path = self._renamed_aside.pop(path, path)
            same_parent = path and target and os.path.dirname(path) == os.path.dirname(target)
            self._add_activity("renamed" if same_parent else "moved", path, at, to=target)
        elif event == "upload-blocked":
            if fields.get("reason") != "folder-deleted":
                self._upsert_problem("upload", path, "blocked", "its folder isn't on iCloud yet", at)
            elif path and not path.startswith(SET_ASIDE_PREFIX):
                # The driver has started a check, and creates the folder again after it.
                self._upsert_problem("upload", path, "other", "its folder was deleted on iCloud", at)
        elif event in ("remote-rename", "remote-remove"):
            self._clear_problems_under(path)
        elif event == "conflict":
            self._add_activity("conflict", path, at, to=target)
        elif event == "folder-refreshed":
            self._add_remote_changes(fields, fields.get("samples"), at)
        elif event.startswith("file-op:"):
            op = event[len("file-op:"):]
            if op in ("chmod", "chown", "open", "read", "readdir") or "reason" in fields:
                return
            self.local_change_at = at
            self._pending_dirty = True
            if op in ("unlink", "rmdir", "rename", "trash"):
                self._clear_problems_under(path)

    def _fold_error(self, op, path, category, text, code, at):
        if category in ("auth", "terms"):
            # The first one is what marked the session expired.
            self._auth_category = self._auth_category or category
            category = "auth"
        if category not in PROBLEM_CATEGORIES:
            category = "other"
        summary = problem_summary(category, text, code, self.apple_id)
        if category == "network":
            self._network_errors.append(at)
            self._network_summary = summary
        elif category in ("server", "throttled"):
            self._server_errors.append(at)
            self._server_summary = summary
        elif category == "disk":
            self._disk_error_at = at
        elif category == "environment" and self._environment_since is None:
            self._environment_since = at
        problem_op = _PROBLEM_OP_FOR.get(op)
        if problem_op is None or not isinstance(path, str):
            return
        if problem_op == "open" and category == "auth":
            self.suppressed_open_failures += 1
            return
        self._upsert_problem(problem_op, path, category, summary, at)

    def _upsert_problem(self, op, path, category, summary, at):
        if not path:
            return
        key = "%s:%s" % (op, path)
        row = self.problems.pop(key, None)
        if row is None:
            row = {"key": key, "op": op, "path": path, "count": 0, "first_at": at}
        row.update(category=category, summary=summary, last_at=at)
        row["count"] += 1
        self.problems[key] = row
        while len(self.problems) > 500:
            self.problems.popitem(last=False)

    def _drop_old_problems(self, engine, now):
        """Remove the problems that are solved, and those that nothing is known about any more.

        Not everything that solves one is an event with the path it has here: a
        file may have been renamed or deleted since, here or on iCloud.
        """
        scheduled = set()
        if engine is not None:
            with engine.downloads_lock:
                scheduled = {row["path"] for row in self.problems.values() if row["path"] in engine.scheduled_downloads}
        for key, row in list(self.problems.items()):
            if row["op"] in _CHECK_OPS:
                continue  # Until the next check (_report_crawl()).
            if row["op"] in _UNSENT_OPS and self._unsent is not None:
                # One newer than the last count is looked at after the next.
                gone = row["last_at"] <= self._unsent_at and (row["op"] == "delete", row["path"]) not in self._unsent
            else:
                waits = row["op"] == "download" and row["path"] in scheduled
                gone = not waits and row["last_at"] < now - PROBLEM_EXPIRY_SECONDS
            if gone:
                del self.problems[key]
            elif row["op"] in _UNSENT_OPS:
                self._pending_dirty = True

    def _clear_problem(self, op, path):
        if path:
            self.problems.pop("%s:%s" % (op, path), None)

    def _clear_problems_under(self, path):
        """Remove the problems of what was at *path*, and in it, until now.

        Not those with deletes: they are of what was there before
        (_drop_old_problems() knows when they are solved).
        """
        if not path:
            return
        for key, row in list(self.problems.items()):
            if _is_under(row["path"], path) and (row["op"] != "delete" or self._unsent is None):
                del self.problems[key]

    def _add_activity(self, op, path, at, to=None, count=None, sample=None, detail=None):
        row = {
            "id": self._next_activity_id,
            "at": at,
            "op": op,
            "path": path,
            "to": to,
            "count": count,
            "sample": sample,
            "detail": detail,
        }
        self._next_activity_id += 1
        self.activity.appendleft(row)
        return row

    def _fold_background_download(self, path, at):
        """Background downloads share one "Downloaded N files" row per BACKGROUND_FOLD_SECONDS."""
        row = self._background_row
        if row is not None and at - row["started"] < BACKGROUND_FOLD_SECONDS and row in self.activity:
            self.activity.remove(row)
            row.update(at=at, path=path, count=row["count"] + 1)
            self.activity.appendleft(row)
            return
        row = self._add_activity("downloaded", path, at, count=1)
        row["started"] = at
        self._background_row = row

    # -- collecting --

    def _collect(self, now, mono):
        fs = self.fs
        engine = getattr(fs, "sync_engine", None)
        with self._phase_lock:
            phase, detail = self.phase, self.phase_detail
        stopping = getattr(fs, "stopping", None)
        if phase not in ("stopping", "stopped") and stopping is not None and stopping.is_set():
            phase = "stopping"
        attempt = getattr(fs, "network_wait_attempt", None)
        crawl_status = getattr(engine, "crawl_status", None) if engine is not None else None
        crawl_status = crawl_status if isinstance(crawl_status, dict) else {}
        if phase == "signing_in" and attempt:
            detail = "waiting_for_network"
        elif phase == "preparing" and engine is not None:
            initial = crawl_status.get("running") and crawl_status.get("reason") == "initial"
            detail = "first_crawl" if initial else "reconciling"
        control = getattr(fs, "control_thread", None)
        capabilities = ["refresh-signal"] if control is not None and control.is_alive() else []

        content = {
            "dropped_events": self.handler.dropped,
            "publisher_errors": self.publisher_errors,
            "phase": phase,
            "phase_detail": detail,
            "startup_attempt": attempt,
            "mounted": getattr(fs, "mounted_at", None) is not None,
            "mountpoint": self.mountpoint,
            "capabilities": capabilities,
            "config": self.config,
            "paths": self.paths,
        }
        auth = self._collect_auth(engine, phase)
        content["auth"] = auth
        conditions = self._collect_conditions(engine, now, mono)
        content["conditions"] = conditions
        content["crawl"] = self._collect_crawl(engine, crawl_status, now)
        check = getattr(engine, "folder_check", None)
        content["folder_check"] = dict(check) if isinstance(check, dict) else None
        transfers = self._collect_transfers(engine)
        content["transfers"] = transfers[:MAX_TRANSFERS]
        content["transfers_total"] = len(transfers)
        content["queue"] = self._collect_queue(engine, transfers, now, mono)

        self._drop_old_problems(engine, now)
        if auth["state"] == "ok":
            self.suppressed_open_failures = 0
        explained = (
            auth["state"] in ("expired", "signed_out")
            or conditions["network"]["state"] != "ok"
            or conditions["server"]["state"] != "ok"
            or conditions["environment"] is not None
        )
        problems = [] if explained else sorted(self.problems.values(), key=lambda row: -row["last_at"])
        content["problems"] = [
            {key: row[key] for key in ("key", "op", "path", "category", "summary", "count", "first_at", "last_at")}
            for row in problems[:MAX_PROBLEMS]
        ]
        content["problems_total"] = len(problems)
        content["problems_hidden"] = len(self.problems) if explained else 0
        content["suppressed_open_failures"] = self.suppressed_open_failures
        content["activity"] = [
            {key: row.get(key) for key in ("id", "at", "op", "path", "to", "count", "sample", "detail")}
            for row in self.activity
        ]
        return content

    def _collect_auth(self, engine, phase):
        fs = self.fs
        failure = getattr(fs, "auth_failure", None)
        if engine is not None:
            expired = getattr(engine, "auth_expired_since", None)
            last_ok = getattr(engine, "last_api_ok_at", None)
            if expired is not None:
                reason = "terms_required" if self._auth_category == "terms" else "session_expired"
                return {"state": "expired", "reason": reason, "since": expired, "last_ok_at": last_ok}
            self._auth_category = None
            return {"state": "ok", "reason": None, "since": None, "last_ok_at": last_ok}
        if isinstance(failure, dict):
            reason = failure.get("reason")
            return {
                "state": "signed_out",
                "reason": reason if reason in AUTH_REASONS else "unknown",
                "since": failure.get("at"),
                "last_ok_at": None,
            }
        if phase in ("preparing", "mounting", "running") and getattr(fs, "api", None) is None:
            return {"state": "signed_out", "reason": "unknown", "since": None, "last_ok_at": None}
        return {"state": "unknown", "reason": None, "since": None, "last_ok_at": None}

    def _collect_conditions(self, engine, now, mono):
        last_ok = getattr(engine, "last_api_ok_at", None) if engine is not None else None
        if self._answered_at is not None:
            # The engine doesn't note every request that worked.
            last_ok = max(last_ok or 0, self._answered_at)

        def condition(errors, since, window, threshold):
            if since is not None and (last_ok is None or last_ok < since):
                return since
            recent = [at for at in errors if at >= now - window and (last_ok is None or at > last_ok)]
            return recent[0] if len(recent) >= threshold else None

        self._network_since = condition(
            self._network_errors, self._network_since, NETWORK_WINDOW_SECONDS, NETWORK_ERROR_THRESHOLD
        )
        self._server_since = condition(
            self._server_errors, self._server_since, SERVER_WINDOW_SECONDS, SERVER_ERROR_THRESHOLD
        )
        network = {"state": "ok", "since": None, "summary": None}
        if self._network_since is not None:
            network = {"state": "unreachable", "since": self._network_since, "summary": self._network_summary}
        server = {"state": "ok", "since": None, "summary": None}
        if self._server_since is not None:
            server = {"state": "degraded", "since": self._server_since, "summary": self._server_summary}

        full = (self._disk_free is not None and self._disk_free < DISK_FULL_BYTES) or (
            self._disk_error_at is not None and now - self._disk_error_at < DISK_ERROR_SECONDS
        )
        if full:
            self._disk_since = self._disk_since or now
        else:
            self._disk_since = None
        disk_full = {"since": self._disk_since, "free_bytes": self._disk_free} if full else None

        environment = None
        summary = getattr(engine, "environment_error", None) if engine is not None else None
        failure = getattr(self.fs, "auth_failure", None)
        if summary is None and isinstance(failure, dict) and failure.get("reason") == "environment_error":
            summary = failure.get("exc_type") or "program files changed"
            self._environment_since = self._environment_since or failure.get("at")
        if summary is not None:
            self._environment_since = self._environment_since or now
            environment = {"since": self._environment_since, "summary": sanitize_summary(summary, self.apple_id)}
        return {"network": network, "server": server, "disk_full": disk_full, "environment": environment}

    def _check_disk(self, mono):
        cache_dir = getattr(self.fs, "cache_dir", None)
        if cache_dir and (self._disk_checked_mono is None or mono - self._disk_checked_mono >= DISK_CHECK_SECONDS):
            self._disk_checked_mono = mono
            try:
                info = self.statvfs(cache_dir)
                self._disk_free = int(info.f_bavail * info.f_frsize)
            except (OSError, AttributeError, TypeError, ValueError):
                self._disk_free = None

    def _collect_crawl(self, engine, status, now):
        fs = self.fs
        last = getattr(engine, "crawl_last", None) if engine is not None else None
        last = last if isinstance(last, dict) else None
        if last is not None and last.get("generation") != self._reported_crawl:
            self._reported_crawl = last.get("generation")
            self._report_crawl(last)
        requested = getattr(fs, "sync_requested", None)
        manual_pending = bool(
            getattr(fs, "manual_sync_running", False) or (requested is not None and requested.is_set())
        )
        running = bool(status.get("running"))
        if last is not None:
            last = dict(last)
            if last.get("error") is not None:
                last["error"] = sanitize_summary(last["error"], self.apple_id) or "unknown error"
        next_due = None
        if (
            not running
            and last is not None
            and self.config.get("auto_sync")
            and isinstance(self.config.get("refresh_interval_s"), (int, float))
            and isinstance(last.get("completed_at"), (int, float))
        ):
            # The engine waits longer after iCloud throttled a crawl.
            factor = _num(getattr(engine, "refresh_interval_factor", 1), 1)
            next_due = last["completed_at"] + self.config["refresh_interval_s"] * factor
        return {
            "running": running,
            "reason": status.get("reason") if running else None,
            "generation": status.get("generation") or (last or {}).get("generation"),
            "started_at": status.get("started_at") if running else None,
            "folders_scanned": status.get("folders_scanned") if running else None,
            "entries_found": status.get("entries_found") if running else None,
            "manual_pending": manual_pending,
            "next_due_at": next_due,
            "last": None if last is None else {
                key: last.get(key)
                for key in (
                    "completed_at", "duration_s", "complete", "cancelled", "folders",
                    "folders_failed", "entries", "applied", "error", "reason",
                )
            },
        }

    def _report_crawl(self, last):
        if last.get("error") is None and not last.get("cancelled"):
            # It looked at everything; what went wrong again was reported since it started.
            started = _num(last.get("started_at"), 0) or 0
            for key, row in list(self.problems.items()):
                if row["op"] in _CHECK_OPS and row["last_at"] < started:
                    del self.problems[key]
        applied = last.get("applied") if isinstance(last.get("applied"), dict) else {}
        self._add_remote_changes(applied, last.get("samples"), last.get("completed_at") or self.clock())

    def _add_remote_changes(self, applied, samples, at):
        """Add a "From iCloud" row for what a crawl or a folder refresh changed, if anything."""
        counts = [(name, applied.get(name) or 0) for name in ("added", "changed", "removed", "detached", "conflicts")]
        total = sum(count for _, count in counts)
        if not total:
            return
        detail = ", ".join("%d %s" % (count, name) for name, count in counts if count)
        samples = samples if isinstance(samples, list) else []
        self._add_activity(
            "remote_changes",
            None,
            at,
            count=total,
            sample=[name for name in samples if isinstance(name, str)][:3],
            detail=detail,
        )

    def _collect_transfers(self, engine):
        if engine is None or not hasattr(engine, "transfers_lock"):
            return []
        with engine.transfers_lock:
            entries = [dict(entry) for entry in engine.transfers.values()]
        entries.sort(key=lambda entry: (entry.get("state") != "active", entry.get("started_at") or 0))
        return entries

    def _collect_queue(self, engine, transfers, now, mono):
        queued = retrying = 0
        if engine is not None:
            with engine.downloads_lock:
                scheduled = len(engine.scheduled_downloads)
                retrying = len(engine.download_retry_timers)
            queued = max(0, scheduled - retrying)
        downloading = any(entry.get("kind") == "download" for entry in transfers)
        if not queued and not downloading:
            self.background_done = 0
        self._note_fs_change()
        pending = self._pending
        if pending:
            self._pending_at = self._pending_at or now
        else:
            self._pending_at = None
        blocked = sum(
            1 for row in self.problems.values() if row["op"] == "upload" and row["category"] == "blocked"
        )
        return {
            "downloads_queued": queued,
            "downloads_retrying": retrying,
            "background": {"done": self.background_done, "queued": queued},
            "uploads_pending": pending,
            "uploads_blocked": blocked,
            "uploads_pending_at": self._pending_at,
            "uploads_paused_until": self._paused_until(engine, "requests_pause", now, mono),
            "downloads_paused_until": self._paused_until(engine, "downloads_pause", now, mono),
            "local_change_at": self.local_change_at,
            "last_upload_scan_at": getattr(engine, "last_upload_scan_at", None) if engine is not None else None,
        }

    @staticmethod
    def _paused_until(engine, name, now, mono):
        """Return when one of the engine's pauses after iCloud throttled a request ends, or None if it isn't on."""
        until = _num(getattr(getattr(engine, name, None), "until", None), mono)
        return None if until is None else round(now + until - mono)

    def _note_fs_change(self):
        """Pick up fs.local_change_at, where the driver records local writes, truncates and mtime changes.

        Those are too frequent to queue one event per call.
        """
        fs_change = getattr(self.fs, "local_change_at", None)
        if isinstance(fs_change, bool) or not isinstance(fs_change, (int, float)):
            return
        if fs_change != self._fs_local_change_at:
            self._fs_local_change_at = fs_change
            self._pending_dirty = True
            if self.local_change_at is None or fs_change > self.local_change_at:
                self.local_change_at = fs_change

    def _count_pending(self, engine, mono):
        """Update and return how many local changes wait to upload, or None when unknown.

        Recounted at most every PENDING_RECOUNT_MIN_SECONDS after a local change
        or an upload, and every PENDING_RECOUNT_SECONDS otherwise. If nothing
        was waiting, it is recounted at once after these, and always every
        PENDING_RECOUNT_MIN_SECONDS, as a check can also find something that
        has to be sent again, and "up to date" must be true. The cheap
        indexed count runs first; only a non-zero count lists the entries.
        Runs outside _tick_lock: it waits for the sync database's lock.
        """
        if engine is None:
            return self._pending
        since = None if self._pending_counted_mono is None else mono - self._pending_counted_mono
        soon = self._pending_dirty or not self._pending
        due = (
            since is None
            or since >= (PENDING_RECOUNT_MIN_SECONDS if soon else PENDING_RECOUNT_SECONDS)
            or (self._pending_dirty and not self._pending)
        )
        if not due:
            return self._pending
        self._pending_counted_mono = mono
        self._pending_dirty = False
        at = self.clock()
        unsent = engine.unsent_changes() if engine.state.count_dirty() else []
        self._pending, self._unsent, self._unsent_at = len(unsent), set(unsent), at
        return self._pending


def start_publisher(fs, **kwargs):
    """Create and start a StatusPublisher; return None (and log why) if that fails."""
    try:
        return StatusPublisher(fs, **kwargs).start()
    except Exception as exc:
        logger.warning("Status file disabled: could not start the status publisher: %s", exc)
        return None


# -- Reader side -------------------------------------------------------------------


def _num(value, minimum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if minimum is not None and value < minimum:
        return None
    return value


def _int(value, minimum=None):
    value = _num(value, minimum)
    if value is None or (isinstance(value, float) and not value.is_integer()):
        return None
    return int(value)


def _str(value, limit=4096):
    if not isinstance(value, str) or not value:
        return None
    return value[:limit]


def _bool(value):
    return value if isinstance(value, bool) else None


def _enum(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value, convert, cap):
    if not isinstance(value, list):
        return []
    result = []
    for item in value[: cap * 4]:
        item = convert(item)
        if item is not None:
            result.append(item)
        if len(result) >= cap:
            break
    return result


def _path(value):
    value = _str(value)
    return value if value is not None and value.startswith("/") else None


def _coerce_transfer(raw):
    if not isinstance(raw, dict):
        return None
    path = _path(raw.get("path"))
    kind = _enum(raw.get("kind"), TRANSFER_KINDS)
    if path is None or kind is None:
        return None
    return {
        "kind": kind,
        "state": _enum(raw.get("state"), TRANSFER_STATES) or "waiting",
        "cause": _enum(raw.get("cause"), TRANSFER_CAUSES),
        "path": path,
        "started_at": _num(raw.get("started_at")),
        "active_since": _num(raw.get("active_since")),
        "size": _int(raw.get("size"), 0),
    }


def _coerce_activity(raw):
    if not isinstance(raw, dict):
        return None
    op = _enum(raw.get("op"), ACTIVITY_OPS)
    if op is None:
        return None
    return {
        "id": _int(raw.get("id")),
        "at": _num(raw.get("at")),
        "op": op,
        "path": _path(raw.get("path")),
        "to": _path(raw.get("to")),
        "count": _int(raw.get("count"), 0),
        "sample": _list(raw.get("sample"), lambda item: _str(item, 255), 3),
        "detail": _str(raw.get("detail"), 200),
    }


def _coerce_folder_check(raw):
    raw = _dict(raw)
    state, path, at = _enum(raw.get("state"), FOLDER_CHECK_STATES), _path(raw.get("path")), _num(raw.get("at"))
    if state is None or path is None or at is None:
        return None
    return {"path": path, "count": max(1, _int(raw.get("count"), 0) or 1), "state": state, "at": at}


def _coerce_problem(raw):
    if not isinstance(raw, dict):
        return None
    op = _enum(raw.get("op"), PROBLEM_OPS)
    path = _path(raw.get("path"))
    if op is None or path is None:
        return None
    return {
        "key": _str(raw.get("key")) or "%s:%s" % (op, path),
        "op": op,
        "path": path,
        "category": _enum(raw.get("category"), PROBLEM_CATEGORIES) or "other",
        "summary": _str(raw.get("summary"), SUMMARY_LIMIT),
        "count": _int(raw.get("count"), 0) or 0,
        "first_at": _num(raw.get("first_at")),
        "last_at": _num(raw.get("last_at")),
    }


def _coerce_condition(raw, states):
    raw = _dict(raw)
    return {
        "state": _enum(raw.get("state"), states) or states[0],
        "since": _num(raw.get("since")),
        "summary": _str(raw.get("summary"), SUMMARY_LIMIT),
    }


def coerce_snapshot(raw):
    """Return status.json's content with every field checked and typed, or None.

    None means the data is not a status snapshot at all. Inside one, a
    missing, unknown or wrong-typed value becomes None (or an empty list), so
    readers never need to check types again. Unknown keys are dropped.
    """
    if not isinstance(raw, dict):
        return None
    version = _int(raw.get("schema_version"), 1)
    if version is None:
        return None
    config = _dict(raw.get("config"))
    paths = _dict(raw.get("paths"))
    auth = _dict(raw.get("auth"))
    conditions = _dict(raw.get("conditions"))
    disk = conditions.get("disk_full")
    environment = conditions.get("environment")
    crawl = _dict(raw.get("crawl"))
    last = crawl.get("last")
    queue_raw = _dict(raw.get("queue"))
    background = _dict(queue_raw.get("background"))
    transfers = _list(raw.get("transfers"), _coerce_transfer, MAX_TRANSFERS)
    activity = _list(raw.get("activity"), _coerce_activity, MAX_ACTIVITY)
    problems = _list(raw.get("problems"), _coerce_problem, MAX_PROBLEMS)
    snapshot = {
        "schema_version": version,
        "newer_schema": version > SCHEMA_VERSION,
        "pid": _int(raw.get("pid"), 1),
        "started_at": _num(raw.get("started_at")),
        "updated_at": _num(raw.get("updated_at")),
        "heartbeat_mono": _num(raw.get("heartbeat_mono")),
        "seq": _int(raw.get("seq"), 0),
        "dropped_events": _int(raw.get("dropped_events"), 0),
        "publisher_errors": _int(raw.get("publisher_errors"), 0),
        "phase": _enum(raw.get("phase"), PHASES),
        "phase_detail": _enum(raw.get("phase_detail"), PHASE_DETAILS),
        "startup_attempt": _int(raw.get("startup_attempt"), 0),
        "mounted": _bool(raw.get("mounted")),
        "mountpoint": _path(raw.get("mountpoint")),
        "capabilities": _list(raw.get("capabilities"), lambda item: _str(item, 64), 20),
        "config": {
            "auto_sync": _bool(config.get("auto_sync")),
            "warmup_mode": _str(config.get("warmup_mode"), 32),
            "refresh_interval_s": _num(config.get("refresh_interval_s"), 0),
            "upload_interval_s": _num(config.get("upload_interval_s"), 0),
        },
        "paths": {"config": _path(paths.get("config")), "log": _path(paths.get("log"))},
        "auth": {
            "state": _enum(auth.get("state"), AUTH_STATES) or "unknown",
            "reason": _enum(auth.get("reason"), AUTH_REASONS) or (
                "unknown" if isinstance(auth.get("reason"), str) else None
            ),
            "since": _num(auth.get("since")),
            "last_ok_at": _num(auth.get("last_ok_at")),
        },
        "conditions": {
            "network": _coerce_condition(conditions.get("network"), ("ok", "unreachable")),
            "server": _coerce_condition(conditions.get("server"), ("ok", "degraded")),
            "disk_full": None if not isinstance(disk, dict) else {
                "since": _num(disk.get("since")),
                "free_bytes": _int(disk.get("free_bytes"), 0),
            },
            "environment": None if not isinstance(environment, dict) else {
                "since": _num(environment.get("since")),
                "summary": _str(environment.get("summary"), SUMMARY_LIMIT),
            },
        },
        "crawl": {
            "running": _bool(crawl.get("running")) or False,
            "reason": _enum(crawl.get("reason"), CRAWL_REASONS),
            "generation": _int(crawl.get("generation"), 0),
            "started_at": _num(crawl.get("started_at")),
            "folders_scanned": _int(crawl.get("folders_scanned"), 0),
            "entries_found": _int(crawl.get("entries_found"), 0),
            "manual_pending": _bool(crawl.get("manual_pending")) or False,
            "next_due_at": _num(crawl.get("next_due_at")),
            "last": None if not isinstance(last, dict) else {
                "completed_at": _num(last.get("completed_at")),
                "duration_s": _num(last.get("duration_s"), 0),
                "complete": _bool(last.get("complete")),
                "cancelled": _bool(last.get("cancelled")),
                "folders": _int(last.get("folders"), 0),
                "folders_failed": _int(last.get("folders_failed"), 0),
                "entries": _int(last.get("entries"), 0),
                "applied": {
                    name: _int(_dict(last.get("applied")).get(name), 0)
                    for name in ("added", "changed", "removed", "detached", "conflicts")
                },
                "error": _str(last.get("error"), SUMMARY_LIMIT),
            },
        },
        "folder_check": _coerce_folder_check(raw.get("folder_check")),
        "transfers": transfers,
        "transfers_total": max(_int(raw.get("transfers_total"), 0) or 0, len(transfers)),
        "queue": {
            "downloads_queued": _int(queue_raw.get("downloads_queued"), 0),
            "downloads_retrying": _int(queue_raw.get("downloads_retrying"), 0),
            "background": {
                "done": _int(background.get("done"), 0),
                "queued": _int(background.get("queued"), 0),
            },
            "uploads_pending": _int(queue_raw.get("uploads_pending"), 0),
            "uploads_blocked": _int(queue_raw.get("uploads_blocked"), 0),
            "uploads_pending_at": _num(queue_raw.get("uploads_pending_at")),
            "uploads_paused_until": _num(queue_raw.get("uploads_paused_until")),
            "downloads_paused_until": _num(queue_raw.get("downloads_paused_until")),
            "local_change_at": _num(queue_raw.get("local_change_at")),
            "last_upload_scan_at": _num(queue_raw.get("last_upload_scan_at")),
        },
        "activity": activity,
        "problems": problems,
        "problems_total": max(_int(raw.get("problems_total"), 0) or 0, len(problems)),
        "suppressed_open_failures": _int(raw.get("suppressed_open_failures"), 0) or 0,
    }
    return snapshot


def load_snapshot(path=None):
    """Read and coerce status.json. Returns (snapshot or None, problem or None).

    The file is opened without following symlinks and must be a regular file
    owned by this user, not readable or writable by anyone else, and at most
    MAX_STATUS_BYTES. Never raises.
    """
    path = path or status_path()
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "is a symlink"
        return None, "unreadable (%s)" % (exc.strerror or exc)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "not a regular file"
        if info.st_uid != os.getuid():
            return None, "owned by another user"
        if stat.S_IMODE(info.st_mode) & 0o077:
            return None, "readable or writable by other users"
        if info.st_size > MAX_STATUS_BYTES:
            return None, "too large"
        chunks = []
        remaining = MAX_STATUS_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > MAX_STATUS_BYTES:
            return None, "too large"
    except OSError as exc:
        return None, "unreadable (%s)" % (exc.strerror or exc)
    finally:
        os.close(fd)
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "not valid JSON"
    snapshot = coerce_snapshot(raw)
    if snapshot is None:
        return None, "not a status file"
    return snapshot, None


def read_snapshot(path=None):
    """Return the coerced status snapshot at *path*, or None. Never raises."""
    return load_snapshot(path)[0]


class SnapshotReader:
    """Reads status.json repeatedly, riding out a torn or garbled read.

    A file that exists but doesn't parse keeps the last good snapshot for up
    to PARSE_ERROR_GRACE_SECONDS. (The writer replaces the file atomically, so
    this guards against other writers and odd filesystems.)
    """

    def __init__(self, path=None, monotonic=time.monotonic):
        self.path = path
        self.monotonic = monotonic
        self.last = None
        self.last_good_mono = None
        self.problem = None

    def read(self):
        snapshot, problem = load_snapshot(self.path)
        self.problem = problem
        now = self.monotonic()
        if snapshot is not None:
            self.last, self.last_good_mono = snapshot, now
            return snapshot
        if problem in ("not valid JSON",) and self.last is not None:
            if now - self.last_good_mono <= PARSE_ERROR_GRACE_SECONDS:
                return self.last
        self.last = None
        return None


def parse_unit_properties(text):
    """Parse 'systemctl show -p ...' output into a dict (numbers as ints)."""
    unit = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if not sep or key not in UNIT_PROPERTIES:
            continue
        if key in ("MainPID", "NRestarts", "ExecMainStatus", "ActiveEnterTimestampMonotonic"):
            value = int(value) if value.strip().isdigit() else None
        unit[key] = value
    return unit


def coerce_unit(unit):
    """Return a systemd unit-property dict with known types, or None if unknown."""
    if not isinstance(unit, dict):
        return None
    result = {}
    for key in ("LoadState", "ActiveState", "SubState", "Result"):
        result[key] = _str(unit.get(key), 64)
    for key in ("MainPID", "NRestarts", "ExecMainStatus", "ActiveEnterTimestampMonotonic"):
        result[key] = _int(unit.get(key), 0)
    if result["LoadState"] is None and result["ActiveState"] is None:
        return None
    return result


def query_unit(unit_name=UNIT_NAME, run=subprocess.run, timeout=5):
    """Return icloud.service's properties from the user manager, or None."""
    try:
        result = run(
            ["systemctl", "--user", "show", unit_name, "-p", ",".join(UNIT_PROPERTIES)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return coerce_unit(parse_unit_properties(result.stdout))


def pid_alive(pid):
    """Return True if a process with *pid* exists."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


_CLOCK_TICKS = None


def process_start_time(pid, proc="/proc"):
    """Return when process *pid* started (Unix time), or None if unknown (no /proc)."""
    global _CLOCK_TICKS
    try:
        with open(os.path.join(proc, str(pid), "stat"), "rb") as handle:
            text = handle.read().decode("ascii", "replace")
        # The command name (field 2) may contain spaces and parentheses.
        fields = text[text.rindex(")") + 2:].split()
        ticks = int(fields[19])  # field 22, starttime, in clock ticks after boot
        boot = None
        with open(os.path.join(proc, "stat"), "rb") as handle:
            for line in handle.read().decode("ascii", "replace").splitlines():
                if line.startswith("btime "):
                    boot = int(line.split()[1])
        if boot is None:
            return None
        if _CLOCK_TICKS is None:
            _CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
        return boot + ticks / float(_CLOCK_TICKS)
    except (OSError, ValueError, IndexError):
        return None


def is_icloudctl_process(pid, proc="/proc"):
    """Return False if /proc shows that *pid* isn't an icloudctl process; True if it is or /proc can't tell."""
    try:
        with open(os.path.join(proc, str(pid), "cmdline"), "rb") as handle:
            argv = handle.read().split(b"\0")
    except FileNotFoundError:
        return not os.path.isdir(os.path.join(proc, "self"))  # no /proc at all: can't tell
    except OSError:
        return True
    # "bash /path/to/icloudctl reauth" through the script's #! line.
    return any(os.path.basename(arg) == b"icloudctl" for arg in argv[:3])


def reauth_running(path=None, proc="/proc"):
    """Return True while './icloudctl reauth' runs.

    Its reauth.pid must name a live icloudctl process that started before the
    file was written: a pid file left behind by a killed reauth, whose pid a
    later process reuses, doesn't count.
    """
    path = path or reauth_pid_path()
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return False
        text = os.read(fd, 64).decode("ascii", "replace").strip()
    except OSError:
        return False
    finally:
        os.close(fd)
    if not text.isdigit() or not pid_alive(int(text)):
        return False
    pid = int(text)
    if not is_icloudctl_process(pid, proc):
        return False
    started = process_start_time(pid, proc)
    # A second of slack: btime and starttime are rounded.
    return started is None or info.st_mtime >= started - 1


# -- State -------------------------------------------------------------------------


class StateHistory:
    """What derive_state() needs to remember between calls (the tray keeps one).

    observe_unit() records NRestarts; a decrease counts as a reset.
    debounce_syncing() turns "Syncing" on after SYNCING_ON_SECONDS and off after
    SYNCING_OFF_SECONDS of quiet; the first call shows the state as it is.
    """

    def __init__(self):
        self.restarts = collections.deque(maxlen=64)
        self.last_restarts = None
        # None until the first call, which shows the state as it is.
        self.syncing = None
        self._changed_since = None

    def observe_unit(self, unit, now_mono):
        unit = coerce_unit(unit)
        count = unit.get("NRestarts") if unit else None
        if count is None:
            return
        if self.last_restarts is not None:
            if count < self.last_restarts:
                self.restarts.clear()
            else:
                for _ in range(min(count - self.last_restarts, 64)):
                    self.restarts.append(now_mono)
        self.last_restarts = count

    def keeps_stopping(self, now_mono):
        while self.restarts and now_mono - self.restarts[0] > KEEPS_STOPPING_WINDOW_SECONDS:
            self.restarts.popleft()
        return len(self.restarts) >= KEEPS_STOPPING_RESTARTS

    def debounce_syncing(self, raw, now_mono):
        if self.syncing is None:
            self.syncing = raw
        if raw == self.syncing:
            self._changed_since = None
            return self.syncing
        if self._changed_since is None:
            self._changed_since = now_mono
        needed = SYNCING_ON_SECONDS if raw else SYNCING_OFF_SECONDS
        if now_mono - self._changed_since >= needed:
            self.syncing = raw
            self._changed_since = None
        return self.syncing


ERROR_ICON = "dialog-error-symbolic"
WARNING_ICON = "dialog-warning-symbolic"
SYNC_ICON = "emblem-synchronizing-symbolic"
IDLE_ICON = "weather-overcast-symbolic"
PAUSE_ICON = "media-playback-pause-symbolic"
OFFLINE_ICON = "network-offline-symbolic"

# reason -> (headline, detail) for state 11, "Sign-in needed".
SIGN_IN_HEADLINES = {
    "session_expired": (
        "iCloud session expired",
        "Downloaded files still open; edits stay on this computer.",
    ),
    "terms_required": ("Apple's iCloud terms changed", "Accept the updated terms to keep syncing."),
    "bad_credentials": (
        "Apple ID or password not accepted",
        "Fix it with ./icloudctl configure, then sign in again.",
    ),
    "account_locked": (
        "Your Apple Account is locked",
        "Unlock it at iforgot.apple.com, then sign in again.",
    ),
    "server_error": (
        "Couldn't sign in to iCloud",
        "Apple's servers returned an error; restart iCloud Drive later.",
    ),
    "reauth_required": (
        "iCloud sign-in required",
        "iCloud Drive started without a valid session; the folder is read-only.",
    ),
    "unknown": (
        "iCloud sign-in required",
        "iCloud Drive started without a valid session; the folder is read-only.",
    ),
}


def _state(state_id, row, icon, headline, detail=None, attention=False, **extra):
    result = {
        "id": state_id,
        "row": row,
        "icon": icon,
        "attention": attention,
        "headline": headline,
        "detail": detail,
        "trusted": False,
        "reason": None,
        "count": None,
    }
    result.update(extra)
    return result


def _plural(count, singular, plural=None):
    return "%s %s" % (format_count(count), singular if count == 1 else (plural or singular + "s"))


def format_count(count):
    return "{:,}".format(count)


def _syncing_count(snapshot):
    """Return (raw syncing flag, item count) for the syncing state."""
    queue_info = snapshot["queue"]
    auto_sync = snapshot["config"]["auto_sync"] is not False
    downloads = (queue_info["downloads_queued"] or 0) + (queue_info["downloads_retrying"] or 0)
    foreground = sum(
        1 for entry in snapshot["transfers"] if entry["kind"] == "download" and entry["cause"] != "background"
    )
    uploads = 0
    if auto_sync:
        uploads = max(0, (queue_info["uploads_pending"] or 0) - (queue_info["uploads_blocked"] or 0))
    local_change = queue_info["local_change_at"]
    scanned = queue_info["last_upload_scan_at"]
    unscanned = bool(auto_sync and local_change is not None and (scanned is None or local_change > scanned))
    crawl = snapshot["crawl"]
    manual = crawl["manual_pending"] or (crawl["running"] and crawl["reason"] == "manual")
    transfers = snapshot["transfers_total"] > 0
    count = downloads + foreground + uploads
    raw = bool(transfers or downloads or uploads or unscanned or manual)
    return raw, count


def _paused(snapshot, now):
    """Return when things go on if all that waits does so because iCloud throttled such requests, or None."""
    queue_info = snapshot["queue"]
    uploads = downloads = None
    if snapshot["config"]["auto_sync"] is not False:
        uploads = (queue_info["uploads_pending"] or 0) > (queue_info["uploads_blocked"] or 0)
    downloads = bool(queue_info["downloads_queued"] or queue_info["downloads_retrying"])
    if snapshot["transfers_total"]:
        return None
    parts = []
    for waits, what, until in (
        (uploads, "uploads", queue_info["uploads_paused_until"]),
        (downloads, "background downloads", queue_info["downloads_paused_until"]),
    ):
        if waits and (until is None or until <= now):
            return None
        if waits:
            parts.append("%s in %s" % (what, format_duration(max(60, until - now))))
    text = " and ".join(parts)
    return "It goes on with %s." % text if text else None


def _not_uploaded(snapshot):
    """Return the headline for changes that wait for you, as automatic sync is off, or None."""
    queue_info = snapshot["queue"]
    if snapshot["config"]["auto_sync"] is not False:
        return None
    pending = queue_info["uploads_pending"]
    if pending:
        return "%s %s uploaded" % (_plural(pending, "change"), "isn't" if pending == 1 else "aren't")
    return None


def _stuck_download(snapshot, now):
    for entry in snapshot["transfers"]:
        if entry["kind"] != "download" or entry["state"] != "active" or entry["active_since"] is None:
            continue
        limit = max(STUCK_DOWNLOAD_SECONDS, (entry["size"] or 0) / STUCK_DOWNLOAD_BYTES_PER_SECOND)
        if now - entry["active_since"] > limit:
            return entry
    return None


def _failing_problems(snapshot, now):
    failing = []
    for row in snapshot["problems"]:
        if row["category"] == "blocked" or row["op"] == "apply":
            failing.append(row)
        elif (
            row["first_at"] is not None
            and now - row["first_at"] >= PROBLEM_FAILING_SECONDS
            and row["count"] >= PROBLEM_FAILING_ATTEMPTS
        ):
            failing.append(row)
    return failing


def _liveness(snapshot, unit, now_mono, is_alive):
    """Return trusted, missing, foreign, newer or stale (see README "Status file")."""
    if snapshot is None:
        return "missing"
    if snapshot["newer_schema"]:
        return "newer"
    pid = snapshot["pid"]
    if unit is not None:
        main_pid = unit["MainPID"]
        if not main_pid or pid != main_pid:
            return "foreign"
    elif is_alive is not None and not is_alive(pid):
        return "foreign"
    heartbeat = snapshot["heartbeat_mono"]
    if heartbeat is None:
        return "stale"
    age = now_mono - heartbeat
    if age < 0:
        return "foreign"  # from before a reboot, or another clock
    return "trusted" if age <= TRUST_HEARTBEAT_SECONDS else "stale"


def derive_state(snapshot, unit, now_mono, history=None, now=None, reauth=False, is_alive=None):
    """Decide what every reader shows: the first matching row of README's state table.

    *snapshot* is status.json's content (coerced here, so raw data is fine) or
    None; *unit* is icloud.service's properties (see query_unit()) or None
    when systemd can't be asked; *now_mono* is time.monotonic() and *now*
    time.time(). *history* is a StateHistory, which the caller feeds with
    observe_unit(); this function updates its syncing debounce. *reauth* is
    True while './icloudctl reauth' runs. With no *unit*, *is_alive(pid)*
    decides whether the file's writer still runs.

    Returns a dict: id, row, icon, attention, headline, detail, trusted,
    reason and count. Never raises; bad input gives a neutral state.
    """
    try:
        return _derive_state(snapshot, unit, now_mono, history, now, reauth, is_alive)
    except Exception:
        return _state("status_unavailable", 8, IDLE_ICON, "iCloud Drive is running", "Status couldn't be read.")


def _derive_state(snapshot, unit, now_mono, history, now, reauth, is_alive):
    now = time.time() if now is None else now
    snapshot = coerce_snapshot(snapshot) if snapshot is not None else None
    unit = coerce_unit(unit)
    liveness = _liveness(snapshot, unit, now_mono, is_alive)
    trusted = liveness == "trusted"

    raw_syncing, sync_count = _syncing_count(snapshot) if trusted else (False, 0)
    syncing = history.debounce_syncing(raw_syncing, now_mono) if history is not None else raw_syncing

    active = load = sub = result = None
    if unit is not None:
        active, load, sub, result = unit["ActiveState"], unit["LoadState"], unit["SubState"], unit["Result"]
        if load == "not-found":
            return _state(
                "not_set_up", 1, ERROR_ICON, "iCloud Drive isn't set up",
                "Run ./icloudctl quickstart in a terminal.", attention=True,
            )
    if reauth:
        return _state(
            "signing_in", 2, SYNC_ICON, "Signing in\u2026 finish in the terminal",
            "iCloud Drive is stopped while you sign in and starts again when you're done.",
        )
    exit_status = unit["ExecMainStatus"] if unit is not None else None
    exit_text = " (exit code %d)" % exit_status if exit_status else ""
    if history is not None and unit is not None and history.keeps_stopping(now_mono):
        return _state(
            "keeps_stopping", 3, ERROR_ICON, "iCloud Drive keeps stopping",
            "It restarted %d times in 10 minutes%s." % (len(history.restarts), exit_text), attention=True,
            count=len(history.restarts),
        )
    if unit is not None:
        if sub in AUTO_RESTART_SUBSTATES:
            return _state(
                "restarting", 4, WARNING_ICON, "Restarting after an error\u2026",
                "It stopped%s and restarts on its own." % exit_text,
            )
        if active == "failed" and result != "timeout":
            return _state(
                "failed", 5, ERROR_ICON, "iCloud Drive stopped with an error",
                "It won't restart by itself%s." % exit_text, attention=True,
            )
        if active in ("inactive", "deactivating", "failed"):
            detail = "The iCloud Drive folder isn't available."
            if active == "failed":
                detail = "It took too long to stop and was ended."
            return _state("stopped", 6, PAUSE_ICON, "iCloud Drive is stopped", detail)
    elif trusted and snapshot["phase"] == "stopped":
        return _state("stopped", 6, PAUSE_ICON, "iCloud Drive is stopped", "The iCloud Drive folder isn't available.")

    running_unit = unit is None or active in ("active", "activating", "reloading")
    if running_unit:
        in_grace = False
        if unit is not None:
            entered = unit["ActiveEnterTimestampMonotonic"]
            in_grace = active == "activating" or (
                bool(entered) and 0 <= now_mono - entered / 1e6 <= STARTUP_GRACE_SECONDS
            )
        if (not trusted and in_grace) or (trusted and snapshot["phase"] in STARTUP_PHASES):
            return _state(
                "starting", 7, SYNC_ICON, "Starting\u2026",
                _starting_detail(snapshot) if trusted else None, trusted=trusted,
            )
    if liveness in ("missing", "foreign", "newer"):
        if liveness == "newer":
            detail = "Update the status icon to see more."
        elif unit is None:
            # Nothing says it runs: systemd couldn't be asked (over ssh with no
            # user bus, say), and the file is missing or its writer is gone.
            detail = "Couldn't ask systemd and no status file was found."
            if liveness == "foreign":
                detail = "Couldn't ask systemd and the status file is from a process that has ended."
            return _state("status_unavailable", 8, IDLE_ICON, "iCloud Drive status unavailable", detail)
        elif liveness == "missing":
            detail = "No status file was found."
            if active in ("active", "reloading"):
                detail = "Detailed status is off (status_file: false) or not supported by this version."
        else:
            detail = "The status file is from an earlier run or another program."
        return _state("status_unavailable", 8, IDLE_ICON, "iCloud Drive is running", detail)
    if liveness == "stale":
        return _state(
            "not_responding", 9, ERROR_ICON, "iCloud Drive isn't responding",
            "No status update for over 30 s; opening files may hang.", attention=True,
        )

    auth = snapshot["auth"]
    conditions = snapshot["conditions"]
    base = {"trusted": True}
    if conditions["environment"] is not None or auth["reason"] == "environment_error":
        return _state(
            "needs_restart", 10, ERROR_ICON, "iCloud Drive needs a restart",
            "Its program files were moved or changed while it was running.", attention=True, **base
        )
    if auth["state"] in ("expired", "signed_out") and auth["reason"] != "offline_at_startup":
        reason = auth["reason"] or ("session_expired" if auth["state"] == "expired" else "unknown")
        if auth["state"] == "expired" and reason not in ("session_expired", "terms_required"):
            reason = "session_expired"
        headline, detail = SIGN_IN_HEADLINES.get(reason, SIGN_IN_HEADLINES["unknown"])
        return _state("sign_in", 11, WARNING_ICON, headline, detail, attention=True, reason=reason, **base)
    if conditions["disk_full"] is not None:
        free = conditions["disk_full"]["free_bytes"]
        detail = "Downloads and saves fail until space is freed"
        detail += " (%s free)." % format_bytes(free) if free is not None else "."
        return _state(
            "disk_full", 12, ERROR_ICON, "The disk holding iCloud Drive's cache is full", detail,
            attention=True, **base
        )
    if auth["reason"] == "offline_at_startup":
        return _state(
            "offline", 13, OFFLINE_ICON, "iCloud Drive started offline",
            "It couldn't reach iCloud at startup; the folder is read-only until it reconnects.",
            reason="offline_at_startup", **base
        )
    if conditions["network"]["state"] == "unreachable":
        return _state(
            "offline", 13, OFFLINE_ICON, "Can't reach iCloud \u2014 retrying",
            "Downloaded files still open; changes are queued.", reason="network", **base
        )
    if conditions["server"]["state"] == "degraded":
        return _state(
            "icloud_errors", 14, WARNING_ICON, "iCloud is responding with errors \u2014 retrying",
            "Transfers resume on their own.", **base
        )
    paused = _paused(snapshot, now)
    if paused:
        return _state(
            "throttled", 15, WARNING_ICON, "iCloud is limiting requests \u2014 waiting", paused, **base
        )
    stuck = _stuck_download(snapshot, now)
    if stuck is not None:
        return _state(
            "download_stuck", 16, WARNING_ICON, "A download is stuck",
            "%s has been downloading for %s; other downloads and file opens wait behind it."
            % (file_label(stuck["path"]), format_duration(now - stuck["active_since"])), **base
        )
    failing = _failing_problems(snapshot, now)
    if failing:
        return _state(
            "problems", 17, WARNING_ICON, "%s can't sync" % _plural(len(failing), "item"),
            count=len(failing), **base
        )
    # A check that has found nothing to sync yet is neither syncing nor up to date.
    checking = (snapshot["crawl"]["running"] or snapshot["crawl"]["manual_pending"]) and not (
        snapshot["transfers_total"] or sync_count
    )
    if syncing:
        headline = "Syncing %s" % _plural(sync_count, "item") if sync_count else "Syncing\u2026"
        if checking:
            headline = CHECKING_HEADLINE
        return _state("syncing", 18, SYNC_ICON, headline, count=sync_count, **base)
    if not checking and _not_uploaded(snapshot):
        return _state("not_uploaded", 19, IDLE_ICON, _not_uploaded(snapshot), **base)
    return _state(
        "up_to_date", 20, IDLE_ICON, CHECKING_HEADLINE if checking else "iCloud Drive is up to date", **base
    )


def _starting_detail(snapshot):
    phase, detail = snapshot["phase"], snapshot["phase_detail"]
    if detail == "waiting_for_network":
        attempt = snapshot["startup_attempt"]
        return "Waiting for the network%s\u2026" % (" (attempt %d)" % attempt if attempt else "")
    if phase == "signing_in":
        return "Signing in to iCloud"
    if detail == "first_crawl":
        found = snapshot["crawl"]["folders_scanned"]
        if found:
            return "Getting your file list from iCloud: %s so far" % _plural(found, "folder")
        return "Getting your file list from iCloud"
    if phase == "preparing":
        return "Checking the local cache \u2014 the folder appears when this finishes (usually 1\u20133 min)"
    if phase == "mounting":
        return "Mounting the folder"
    return None


# -- Wording helpers (shared with the tray) --------------------------------------------


def shorten_middle(text, limit=48):
    if len(text) <= limit:
        return text
    keep = limit - 1
    head = (keep + 1) // 2
    return text[:head] + "\u2026" + text[len(text) - (keep - head):]


def file_label(path, limit=48):
    """Return "name \u2014 parent folder" for an iCloud path, safe to print."""
    if not isinstance(path, str) or not path:
        return "a file"
    path = strip_controls(path)
    name = shorten_middle(os.path.basename(path.rstrip("/")) or "/", limit)
    parent = os.path.dirname(path.rstrip("/")).lstrip("/")
    if not parent:
        return name
    return "%s \u2014 %s" % (name, shorten_middle(parent, limit))


def format_bytes(count):
    value = float(count)
    for unit_name in ("bytes", "kB", "MB", "GB", "TB"):
        if value < 1000 or unit_name == "TB":
            return ("%d %s" if unit_name == "bytes" else "%.0f %s") % (value, unit_name)
        value /= 1000.0
    return "%d bytes" % count


def format_duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "%d s" % seconds
    minutes = seconds // 60
    if minutes < 60:
        return "%d min" % minutes
    hours, minutes = divmod(minutes, 60)
    return "%d h %d min" % (hours, minutes) if minutes else "%d h" % hours


def format_ago(at, now):
    """Return "just now", "4 min ago" or "at 14:02" for an epoch time."""
    if at is None:
        return None
    age = now - at
    if age < 60:
        return "just now"
    if age < 3600:
        return "%d min ago" % (age // 60)
    local = time.localtime(at)
    if time.localtime(now)[:3] == local[:3]:
        return time.strftime("at %H:%M", local)
    return time.strftime("on %b %d", local)


def auth_line(snapshot, now, headline=None):
    """Return the line under *headline*: sign-in state and the last check."""
    crawl = snapshot["crawl"]
    last = crawl["last"]
    config = snapshot["config"]
    queue_info = snapshot["queue"]
    if config["auto_sync"] is False and queue_info["uploads_pending"] and not crawl["running"]:
        pending = queue_info["uploads_pending"]
        return "Automatic sync is off \u00b7 %s %s when you check iCloud for changes" % (
            _plural(pending, "change"), "uploads" if pending == 1 else "upload")
    if crawl["running"]:
        total = last["folders"] if last else None
        progress = format_count(crawl["folders_scanned"] or 0)
        if total:
            progress = "%s of ~%s folders" % (progress, format_count(total))
        else:
            progress = _plural(crawl["folders_scanned"] or 0, "folder")
        if headline == CHECKING_HEADLINE:
            return "Signed in \u00b7 checked %s" % progress
        return "Signed in \u00b7 checking iCloud for changes (%s)" % progress
    failed = last is not None and last["error"] is not None and not last["cancelled"]
    if failed or (last is not None and last["complete"] is False and last["folders_failed"]):
        line = "Last check failed"
        if not failed:
            line = "Last check incomplete: %s couldn't be listed" % _plural(last["folders_failed"], "folder")
        if crawl["next_due_at"] is not None:
            line += " \u00b7 will retry in %s" % format_duration(max(60, crawl["next_due_at"] - now))
        return line
    if last is not None and last["completed_at"] is not None:
        return "Signed in \u00b7 last checked %s" % format_ago(last["completed_at"], now)
    return "Signed in"


def transfer_line(entry, now):
    arrow = "\u2191" if entry["kind"] in ("upload", "folder") else "\u2193"
    if entry["kind"] == "delete":
        arrow = "\u2715"
    verbs = {"download": "Downloading", "upload": "Uploading", "folder": "Syncing folder", "delete": "Deleting"}
    label = file_label(entry["path"])
    if entry["state"] == "active":
        since = entry["active_since"] or entry["started_at"]
        tail = " \u00b7 %s" % format_duration(now - since) if since is not None else ""
        return "%s %s %s%s" % (arrow, verbs[entry["kind"]], label, tail)
    why = "an app is waiting for this file" if entry["cause"] in ("open", "revalidate") else "waiting"
    return "%s %s \u00b7 %s" % (arrow, label, why)


def queue_line(snapshot):
    queue_info = snapshot["queue"]
    parts = []
    if queue_info["downloads_queued"]:
        parts.append("%s waiting" % _plural(queue_info["downloads_queued"], "download"))
    if queue_info["background"]["done"]:
        parts.append("%s done" % format_count(queue_info["background"]["done"]))
    pending = (queue_info["uploads_pending"] or 0) - (queue_info["uploads_blocked"] or 0)
    if pending > 0 and snapshot["config"]["auto_sync"] is not False:
        parts.append("%s waiting to upload" % _plural(pending, "change"))
    return " \u00b7 ".join(parts) or None


def problem_line(row, now):
    verbs = {
        "download": "Couldn't download",
        "upload": "Couldn't upload",
        "delete": "Couldn't delete",
        "move": "Couldn't move",
        "folder": "Couldn't sync folder",  # It may have been moved or renamed.
        "open": "Couldn't open",
        "enumerate": "Couldn't list",
        "apply": "Couldn't update",
    }
    if row["category"] == "blocked":
        return "Can't upload %s \u00b7 %s" % (file_label(row["path"]), row["summary"] or "blocked")
    line = "%s %s" % (verbs.get(row["op"], "Couldn't sync"), file_label(row["path"]))
    if row["summary"]:
        line += " \u00b7 " + strip_controls(row["summary"])
    if row["count"] > 1:
        line += " \u00b7 %d tries" % row["count"]
    return line


def summary_lines(state, snapshot, now):
    """Return the lines './icloudctl status' prints under the headline."""
    snapshot = coerce_snapshot(snapshot) if state.get("trusted") and snapshot is not None else None
    if snapshot is None or state["row"] < 10:
        # The service-level states say all there is in their detail.
        return [state["detail"]] if state.get("detail") else []
    lines = []
    if state["row"] <= 16:
        if state.get("detail"):
            lines.append(state["detail"])
    else:
        lines.append(auth_line(snapshot, now, state["headline"]))
    transfers = snapshot["transfers"]
    for entry in transfers[:3]:
        lines.append(transfer_line(entry, now))
    more = snapshot["transfers_total"] - min(3, len(transfers))
    if more > 0:
        lines.append("%s more" % format_count(more))
    line = queue_line(snapshot)
    if line:
        lines.append(line)
    if snapshot["problems"]:
        lines.append(
            "Problems: %d (%s)" % (snapshot["problems_total"], problem_line(snapshot["problems"][0], now))
        )
    if state["id"] == "sign_in" and snapshot["suppressed_open_failures"]:
        lines.append(
            "Couldn't open %s that aren't downloaded yet"
            % _plural(snapshot["suppressed_open_failures"], "file")
        )
    return lines


def summary(path=None, unit=None, now=None, now_mono=None, reauth=None):
    """Return the text './icloudctl status' prints before systemctl's status."""
    now = time.time() if now is None else now
    now_mono = time.monotonic() if now_mono is None else now_mono
    snapshot, problem = load_snapshot(path)
    reauth = reauth_running() if reauth is None else reauth
    state = derive_state(snapshot, unit, now_mono, now=now, reauth=reauth, is_alive=pid_alive)
    lines = ["iCloud Drive: " + state["headline"]]
    lines.extend("  " + strip_controls(line) for line in summary_lines(state, snapshot, now))
    if problem not in (None, "missing"):
        lines.append("  (status file %s)" % problem)
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Show iCloud Drive's status from status.json.")
    parser.add_argument("--summary", action="store_true", help="print the headline and details")
    parser.add_argument("--path", help="status.json to read (default: %s)" % status_path())
    args = parser.parse_args(argv)
    if not args.summary:
        parser.print_help()
        return 2
    text = summary(path=args.path, unit=query_unit())
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
