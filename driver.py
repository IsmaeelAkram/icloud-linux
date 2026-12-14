#!/usr/bin/env python3

import atexit
import datetime
import errno
import hashlib
import io
import json
import logging
import math
import os
import re
import signal
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
from contextlib import closing, contextmanager
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, wait as wait_for_futures
from urllib.parse import urlsplit

import fuse
import pyicloud.exceptions
import yaml
from fuse import Fuse
from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloud2SARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudFailedLoginException,
)
from pyicloud.services.drive import DriveNode
from requests.adapters import HTTPAdapter
from requests.exceptions import ConnectTimeout

try:  # Both ship with pyicloud; classify_icloud_error() copes without them.
    import requests.exceptions as requests_exceptions
    import urllib3.exceptions as urllib3_exceptions
except ImportError:
    requests_exceptions = urllib3_exceptions = None

import icloud_status


if not hasattr(fuse, "__version__"):
    fuse.__version__ = "0.2"

fuse.fuse_python_api = (0, 2)


ROOT_DRIVEWSID = "FOLDER::com.apple.CloudDocs::root"
# What iCloud gives as the parent of an item in Recently Deleted.
TRASH_PARENT_ID = "TRASH_ROOT"
DIRECTORY_NODE_TYPES = {"folder", "app_library"}
IO_CHUNK_SIZE = 1024 * 1024


def normalize_icloud_path(path):
    """Return an absolute, normalized iCloud Drive path."""
    normalized = os.path.normpath("/" + path.lstrip("/"))
    return "/" if normalized == "." else normalized


def normalize_icloud_paths(paths):
    """Normalize configured path prefixes, preserving an empty allow-list."""
    if not paths:
        return []
    return [normalize_icloud_path(path) for path in paths]


def is_desktop_trash_path(path):
    """Return True for a freedesktop.org trash directory at the mount root.

    Linux file managers (GNOME Files, Dolphin, Thunar, ...) trash files on a
    mounted filesystem by moving them into ``$topdir/.Trash/$uid`` or
    ``$topdir/.Trash-$uid``. Any uid is matched; nothing is hard-coded.

    These directories are kept local-only: they live in the local mirror,
    are never uploaded, and are ignored when crawling iCloud. Moving a file
    into one counts as deleting it from iCloud Drive.
    """
    parts = normalize_icloud_path(path).split("/")
    if len(parts) < 2:
        return False
    top = parts[1]
    return top == ".Trash" or top.startswith(".Trash-")


def path_allowed(path, sync_paths, exclude_paths):
    """Return whether a path is within the configured synchronization boundary."""
    path = normalize_icloud_path(path)

    if is_desktop_trash_path(path):
        return False

    for prefix in exclude_paths:
        if prefix == "/" or path == prefix or path.startswith(prefix + "/"):
            return False

    if sync_paths is None:
        return True
    return any(
        prefix == "/" or path == prefix or path.startswith(prefix + "/")
        for prefix in sync_paths
    )


def _exception_types(module, *names):
    """Return the named exception classes that *module* defines, skipping missing ones."""
    found = (getattr(module, name, None) for name in names)
    return tuple(cls for cls in found if isinstance(cls, type))


# PyiCloudAccountLockedException subclasses PyiCloudFailedLoginException.
_AUTH_ERRORS = (
    PyiCloud2FARequiredException,
    PyiCloud2SARequiredException,
    PyiCloudAuthRequiredException,
    PyiCloudFailedLoginException,
)
# Older pyicloud releases do not define every class looked up here.
_TERMS_ERRORS = _exception_types(pyicloud.exceptions, "PyiCloudAcceptTermsException")
# PyiCloudConnectionException subclasses PyiCloudAPIResponseException, so this
# check has to run before the status-code rules. The builtin TimeoutError is
# left out: since Python 3.11 it is also what a concurrent.futures wait raises.
_NETWORK_ERRORS = (
    _exception_types(pyicloud.exceptions, "PyiCloudConnectionException")
    + _exception_types(requests_exceptions, "ConnectionError", "Timeout")
    + _exception_types(urllib3_exceptions, "HTTPError")
    + (ConnectionError,)
)


def _error_status_code(exc):
    """Return the numeric status code pyicloud attached to *exc*, or None."""
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return int(code)
    if isinstance(code, str) and code.strip().isdigit():
        return int(code)
    return None


def _classify_one(exc):
    """Return the classify_icloud_error() category of *exc*, ignoring its cause.

    An expired web session arrives as a generic PyiCloudAPIResponseException
    with code 421 (or 450), not as a typed exception. pyicloud gives 409 and
    500 the same "Authentication required for Account." reason, but those
    also mean a deleted document or a transient server error, so only the
    code and the missing-token message count as auth.
    """
    if isinstance(exc, _AUTH_ERRORS):
        return "auth"
    if isinstance(exc, _TERMS_ERRORS):
        return "terms"
    if isinstance(exc, _NETWORK_ERRORS):
        return "network"
    code = _error_status_code(exc)
    message = str(exc).lower()
    if code in (421, 450) or "x-apple-webauth-token" in message:
        return "auth"
    if code in (429, 503) or "throttl" in message:
        return "throttled"
    if (code is not None and code >= 500) or "<html" in message or "<!doctype html" in message:
        return "server"
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return "disk"
    if isinstance(exc, ImportError) or "could not find a suitable tls ca certificate bundle" in message:
        return "environment"
    return "other"


def classify_icloud_error(exc):
    """Sort an error from an iCloud request into a coarse category.

    Returns "auth", "terms", "network", "throttled", "server", "disk",
    "environment" or "other". An error that is "other" by itself but was
    raised from another one ("raise ... from exc") gets the category of that
    cause, so wrappers such as pyicloud's "Request failed to iCloud" keep the
    reason underneath. The implicit __context__ is not followed: it is set for
    any error raised while another one was being handled, related or not.
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        category = _classify_one(exc)
        if category != "other":
            return category
        exc = getattr(exc, "__cause__", None)
    return "other"


def _error_summary(exc, limit=200):
    """Return *exc* as one line, without any JSON or HTML body pyicloud appended."""
    text = " ".join(str(exc).split())
    for marker in ("{", "<"):
        text = text.split(marker, 1)[0]
    return text.rstrip(" :")[:limit] or type(exc).__name__


class ICloudAdapter(HTTPAdapter):
    """Sends pyicloud's requests, and doesn't wait for an answer forever.

    Without a timeout, a connection that died silently, for example while the
    computer was asleep, can block the thread that uses it until a restart.
    """

    # Seconds for connecting and for each wait for data, unless a request has its own.
    TIMEOUT = (15, 60)
    # While something is sent, the first one is for each piece of it.
    UPLOAD_TIMEOUT = (300, 300)
    # After failing to connect in time, how long further requests to that
    # server fail at once, so that they don't each wait in turn.
    UNREACHABLE_SECONDS = 10
    # How often a request is sent again if iCloud asks for that, and the longest wait before it.
    RETRIES = 2
    RETRY_SECONDS = 5
    # But not these: if iCloud did what it was asked for nonetheless, a repeated
    # one might add a number to a name. See ICloudSyncEngine._send_once().
    NOT_REPEATED = ("/renameItems", "/update/documents")

    def __init__(self):
        super().__init__()
        self.unreachable = {}  # {server: when connecting to it timed out (monotonic)}

    def send(self, request, stream=False, timeout=None, **kwargs):
        server = urlsplit(request.url).netloc
        failed_at = self.unreachable.get(server)
        if failed_at is not None and time.monotonic() - failed_at < self.UNREACHABLE_SECONDS:
            raise ConnectTimeout(f"Could not connect to {server} a moment ago", request=request)
        is_upload = request.headers.get("Content-Type", "").startswith("multipart/form-data")
        timeout = timeout or (self.UPLOAD_TIMEOUT if is_upload else self.TIMEOUT)
        retries = 0 if urlsplit(request.url).path.endswith(self.NOT_REPEATED) else self.RETRIES
        for retries_left in reversed(range(retries + 1)):
            sent = request
            if is_upload and isinstance(request.body, bytes):
                # Bytes are sent in one piece, so a large file would have to be
                # sent within the timeout. A file object is sent in small ones.
                # In a copy, as the request may be sent again, also after a redirect.
                sent = request.copy()
                sent.body = io.BytesIO(request.body)
            try:
                response = super().send(sent, stream=stream, timeout=timeout, **kwargs)
            except ConnectTimeout:
                self.unreachable[server] = time.monotonic()
                raise
            self.unreachable.pop(server, None)
            wait = self._retry_after(response) if retries_left else None
            if wait is None:
                return response
            response.close()
            time.sleep(wait)

    def _retry_after(self, response):
        """Return how long to wait if iCloud only stumbled over this one request, or None.

        Like throttling, that is a 503, but there is no need to pause anything.
        """
        if response.status_code != 503:
            return None
        try:
            answer = response.json()
            if answer["errorReason"] != "RETRY":
                return None
            seconds = max([1, *(error["retryAfterSeconds"] for error in answer["errors"])])
        except (ValueError, TypeError, KeyError):
            return None
        return seconds if seconds <= self.RETRY_SECONDS else None


class ReauthRequired(RuntimeError):
    """Signing in needs a person at a terminal, for example to enter a 2FA code."""


# Older pyicloud releases do not define this one. It subclasses
# PyiCloudFailedLoginException, so _sign_in_failure_reason() checks it first.
_ACCOUNT_LOCKED_ERRORS = _exception_types(pyicloud.exceptions, "PyiCloudAccountLockedException")

# A service started at boot often runs before DNS or Wi-Fi is up, so it keeps
# trying to reach iCloud for this long before it gives up. When each attempt
# fails quickly, they start at 0, 5, 15, 35, 75 and 120 s.
STARTUP_NETWORK_WAIT_SECONDS = 120

# What to do about each ICloudFS.auth_failure reason. ICloudFS._sign_in_advice()
# fills in {config_path}.
SIGN_IN_ADVICE = {
    "offline_at_startup": (
        "Couldn't reach iCloud at startup; serving cached files read-only. "
        "Run './icloudctl restart' once the network is back."
    ),
    "terms_required": "Apple's iCloud terms changed. Run './icloudctl reauth --accept-terms'.",
    "account_locked": (
        "The Apple Account is locked. Unlock it at iforgot.apple.com, then run './icloudctl reauth'."
    ),
    # pyicloud also reports some failures of Apple's sign-in service this way.
    "bad_credentials": (
        "Apple did not accept the Apple ID or password, or its sign-in service failed (see the error "
        "above). Correct the username or password in {config_path} if needed, then run "
        "'./icloudctl reauth'."
    ),
    "reauth_required": "iCloud needs you to sign in again. Run './icloudctl reauth'.",
    "server_error": "Apple's servers returned an error; try './icloudctl restart' later.",
    "environment_error": (
        "This program's files are missing or changed. Run './icloudctl restart'; "
        "if the checkout was moved, run './icloudctl init' from its new location first."
    ),
    "unknown": "See the error above; if it persists, run './icloudctl reauth'.",
}


def _sign_in_failure_reason(exc):
    """Return the SIGN_IN_ADVICE key for an error that stopped ICloudFS.init_icloud()."""
    category = classify_icloud_error(exc)
    if category == "network":
        return "offline_at_startup"
    if category == "terms":
        return "terms_required"
    if isinstance(exc, _ACCOUNT_LOCKED_ERRORS):
        return "account_locked"
    if isinstance(exc, PyiCloudFailedLoginException):
        return "bad_credentials"
    if isinstance(exc, ReauthRequired) or category == "auth":
        return "reauth_required"
    if category in ("throttled", "server"):
        return "server_error"
    if category == "environment":
        return "environment_error"
    return "unknown"


class Stat(fuse.Stat):
    def __init__(self):
        self.st_mode = 0
        self.st_ino = 0
        self.st_dev = 0
        self.st_nlink = 0
        self.st_uid = 0
        self.st_gid = 0
        self.st_size = 0
        self.st_atime = 0
        self.st_mtime = 0
        self.st_ctime = 0


class IgnoreIcdrsWarning(logging.Filter):
    def filter(self, record):
        return "ICDRS is not disabled; requestWebAccessState=" not in record.getMessage()


# What remote_stamp has in place of the size of a file if a listing doesn't give it.
NO_SIZE = "?"


def parse_remote_time(value):
    """Return a time that iCloud gives, such as 2026-01-31T12:00:00Z, in seconds, or None."""
    try:
        parsed = datetime.datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)).timestamp())


def sha256_chunks(chunks):
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk)
    return digest.hexdigest()


def sha256_handle(handle):
    return sha256_chunks(iter(lambda: handle.read(1024 * 1024), b""))


def sha256_file(path):
    with open(path, "rb") as handle:
        return sha256_handle(handle)


def row_to_dict(row):
    return dict(row) if row is not None else None


_TRUE_WORDS = ("true", "yes", "on")
_FALSE_WORDS = ("false", "no", "off")


def config_flag(config, key, default, logger=None):
    """Return config[key] as a boolean: true/false, or yes/no/on/off as text.

    A quoted "false" counts as false. Anything else logs a warning and gives
    *default*.
    """
    value = config.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in _TRUE_WORDS + _FALSE_WORDS:
        return value.strip().lower() in _TRUE_WORDS
    if logger is not None:
        logger.warning("Config: %s should be true or false, not %r; using %s", key, value, str(default).lower())
    return default


def is_placeholder(entry):
    """Return True for a file that has no contents here, only zeros of the right size.

    That is so whenever it isn't hydrated, even if it is dirty: then it was
    only renamed or touched. It must not be read, kept or uploaded like that.
    """
    return entry["type"] == "file" and not entry["hydrated"] and not entry["tombstone"]


def is_empty_there(item):
    """Say whether a file that isn't downloaded, or one in a listing, is empty on iCloud.

    If a listing doesn't say how large it is, that shows in its remote_stamp.
    """
    return not item["size"] and not (item.get("remote_stamp") or "").startswith(NO_SIZE)


def contents_version(etag):
    """Return the part of an etag that changes with the contents, and not with the name or folder."""
    return (etag or "").split("::")[-1]


def short_error(exc, limit=200):
    """Return a one-line description of *exc*, at most *limit* characters."""
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text if len(text) <= limit else text[: limit - 3] + "..."


# Result of the last "Sync Now" (SIGUSR1), read by 'icloudctl sync' (sync.py).
SYNC_MARKER_PATH = os.path.expanduser("~/.local/state/icloud-linux/sync_done")


def write_sync_marker(path, result, started_at, started_monotonic):
    """Atomically write the result of a "Sync Now" run for 'icloudctl sync'.

    The *_monotonic fields are time.monotonic() readings. CLOCK_MONOTONIC is
    system-wide on Linux and does not step with the wall clock, so sync.py
    compares them with its own readings.
    """
    marker = {
        "started_at": started_at,
        "completed_at": time.time(),
        "started_monotonic": started_monotonic,
        "completed_monotonic": time.monotonic(),
        "ok": bool(result.get("ok")),
        "refresh_ok": bool(result.get("refresh_ok")),
        "uploads_remaining": int(result.get("uploads_remaining") or 0),
        "folders_failed": int(result.get("folders_failed") or 0),
        "error": result.get("error"),
    }
    if result.get("advice"):
        # What to do about the error; sync.py prints it instead of its own hint.
        marker["advice"] = result["advice"]
    if result.get("files_being_written"):
        marker["files_being_written"] = int(result["files_being_written"])  # Part of uploads_remaining.
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".sync_done.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(marker, handle)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


class NamedFileStream:
    def __init__(self, handle, name):
        self._handle = handle
        self.name = name

    # Defined explicitly (not via __getattr__) so the object satisfies
    # requests' `isinstance(fp, _SupportsRead)` check. That check is a
    # runtime_checkable Protocol, which on Python 3.12+ inspects the class
    # rather than __getattr__; without a real method requests treats the
    # stream as raw data and the upload fails with "a bytes-like object is
    # required, not 'NamedFileStream'".
    def read(self, *args, **kwargs):
        return self._handle.read(*args, **kwargs)

    def __getattr__(self, attr):
        return getattr(self._handle, attr)


class SyncState:
    # The size and mtime of a file that is downloaded are those it has in the
    # mirror, so that the start can tell if it was changed without reading it.
    # iCloud's can differ: its time is that of the upload, and the size of a
    # package isn't that of its download. Of other files, they are iCloud's.
    # remote_stamp has the size and time that iCloud has of any file, also if it
    # doesn't give a size: then the size of one that isn't downloaded is 0.
    #
    # The local_sha256 of a file that iCloud has is that of the contents it has
    # there, in the version that remote_etag stands for. It is unset as soon as
    # they are changed here, so a dirty file that has one was only renamed, moved
    # or touched, unless it has a sent_sha256 too: then iCloud may have that.

    # Queries for what is in a folder ask for the paths in the range that
    # _inside() gives, for which there is an index. LIKE would treat "_" and "%"
    # in names as wildcards, and ignore case. A "+" before the name of a column
    # keeps SQLite from using the index on dirty and tombstone instead: after
    # deleting a large folder, it would go through all of that each time.

    # An entry with tombstone set is a delete that iCloud has yet to get. It is
    # sent by id, so when its path is used again, the entry gets a path that
    # starts with this. Its synced_path still says where iCloud has the item.
    ASIDE_PREFIX = "/.icloud-linux-deleted-"

    def __init__(self, db_path):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        # Held while something in the mirror and its entry are changed, with the
        # entry read again first. So what a program writes, what a check found
        # on iCloud and what was downloaded never overwrite one another.
        #
        # Always the last lock to take: whoever holds it must not wait for a
        # path lock, the engine's apply_lock or iCloud, nor read a whole file.
        self.lock = threading.RLock()
        # What the latest items moved to the local trash were: trash path ->
        # their entries, the moved item first. Only a quick undo needs them.
        self.trashed_entries = {}
        # What is being sent to iCloud now, as {"path": ..., "remote_drivewsid":
        # ...}. The path follows the entry when that is renamed: a new item has
        # no iCloud id to find it by afterwards. Changed only while holding the lock.
        self.sending = []
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.transaction_depth = 0
        self._init_db()

    def _init_db(self):
        with self.transaction():
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS entries (
                    path TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    parent_path TEXT NOT NULL,
                    remote_drivewsid TEXT,
                    remote_docwsid TEXT,
                    remote_etag TEXT,
                    remote_zone TEXT,
                    remote_shareid TEXT,
                    size INTEGER NOT NULL DEFAULT 0,
                    mtime INTEGER NOT NULL DEFAULT 0,
                    hydrated INTEGER NOT NULL DEFAULT 0,
                    dirty INTEGER NOT NULL DEFAULT 0,
                    tombstone INTEGER NOT NULL DEFAULT 0,
                    local_sha256 TEXT,
                    last_synced_at INTEGER,
                    synced_path TEXT,
                    sent_sha256 TEXT,
                    remote_stamp TEXT,
                    remote_owner TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_entries_remote_drivewsid
                    ON entries(remote_drivewsid);
                CREATE INDEX IF NOT EXISTS idx_entries_parent_path
                    ON entries(parent_path);
                CREATE INDEX IF NOT EXISTS idx_entries_dirty
                    ON entries(dirty, tombstone);
                CREATE INDEX IF NOT EXISTS idx_entries_synced_path
                    ON entries(synced_path);
                CREATE TABLE IF NOT EXISTS pending_ops (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    op TEXT NOT NULL,
                    path TEXT NOT NULL,
                    target_path TEXT,
                    queued_at INTEGER NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT
                );
                CREATE TABLE IF NOT EXISTS unfinished_renames (
                    oldpath TEXT NOT NULL,
                    newpath TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pending_ops_path
                    ON pending_ops(path);
                CREATE INDEX IF NOT EXISTS idx_pending_ops_target_path
                    ON pending_ops(target_path);
                """
            )
            columns = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(entries)").fetchall()
            }
            if "remote_shareid" not in columns:
                self.conn.execute("ALTER TABLE entries ADD COLUMN remote_shareid TEXT")
            if "sent_sha256" not in columns:
                # The checksum of contents that were sent, until it is known that iCloud has them.
                self.conn.execute("ALTER TABLE entries ADD COLUMN sent_sha256 TEXT")
                # Older versions also kept the checksum of contents that were changed here.
                self.conn.execute("UPDATE entries SET local_sha256 = NULL WHERE dirty = 1")
            if "remote_stamp" not in columns:
                self.conn.execute("ALTER TABLE entries ADD COLUMN remote_stamp TEXT")
                # A guess for files that were uploaded: the first check corrects those.
                self.conn.execute(
                    "UPDATE entries SET remote_stamp = size || ' ' || mtime"
                    " WHERE type = 'file' AND dirty = 0 AND remote_etag IS NOT NULL"
                )
            if "remote_owner" not in columns:
                self.conn.execute("ALTER TABLE entries ADD COLUMN remote_owner TEXT")
            if not self.count_entries():
                self.set_current()

    def is_from_older_version(self):
        """Say whether this was written by a version that could leave it different from what is in the mirror."""
        return self.conn.execute("PRAGMA user_version").fetchone()[0] < 1

    def set_current(self):
        with self.transaction():
            self.conn.execute("PRAGMA user_version = 1")

    @contextmanager
    def transaction(self):
        """Hold the lock, and write everything that is changed in the block at once, or nothing if it raises.

        Each one waits for the disk, so a step with many changes is put in one:
        in a block within another one, the outer one writes them.
        """
        with self.lock:
            self.transaction_depth += 1
            try:
                yield
                if self.transaction_depth == 1:
                    self.conn.commit()
            except BaseException:
                if self.transaction_depth == 1:
                    self.conn.rollback()
                raise
            finally:
                self.transaction_depth -= 1

    @staticmethod
    def _inside(folder):
        """Return the range of the paths in *folder*: the first possible one, and the first one after them."""
        prefix = folder.rstrip("/")
        return prefix + "/", prefix + "0"  # "0" is the character after "/".

    def upsert_entry(self, entry):
        payload = {
            "path": entry["path"],
            "type": entry["type"],
            "parent_path": entry["parent_path"],
            "remote_drivewsid": entry.get("remote_drivewsid"),
            "remote_docwsid": entry.get("remote_docwsid"),
            "remote_etag": entry.get("remote_etag"),
            "remote_zone": entry.get("remote_zone"),
            "remote_shareid": self._encode_shareid(entry.get("remote_shareid")),
            "size": int(entry.get("size", 0) or 0),
            "mtime": int(entry.get("mtime", 0) or 0),
            "hydrated": int(bool(entry.get("hydrated", False))),
            "dirty": int(bool(entry.get("dirty", False))),
            "tombstone": int(bool(entry.get("tombstone", False))),
            "local_sha256": entry.get("local_sha256"),
            "last_synced_at": entry.get("last_synced_at"),
            "synced_path": entry.get("synced_path", entry["path"]),
            "sent_sha256": entry.get("sent_sha256"),
            "remote_stamp": entry.get("remote_stamp"),
            "remote_owner": entry.get("remote_owner"),
        }
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO entries (
                    path, type, parent_path, remote_drivewsid, remote_docwsid, remote_etag,
                    remote_zone, remote_shareid, size, mtime, hydrated, dirty, tombstone, local_sha256,
                    last_synced_at, synced_path, sent_sha256, remote_stamp, remote_owner
                ) VALUES (
                    :path, :type, :parent_path, :remote_drivewsid, :remote_docwsid, :remote_etag,
                    :remote_zone, :remote_shareid, :size, :mtime, :hydrated, :dirty, :tombstone, :local_sha256,
                    :last_synced_at, :synced_path, :sent_sha256, :remote_stamp, :remote_owner
                )
                ON CONFLICT(path) DO UPDATE SET
                    type = excluded.type,
                    parent_path = excluded.parent_path,
                    remote_drivewsid = excluded.remote_drivewsid,
                    remote_docwsid = excluded.remote_docwsid,
                    remote_etag = excluded.remote_etag,
                    remote_zone = excluded.remote_zone,
                    remote_shareid = excluded.remote_shareid,
                    size = excluded.size,
                    mtime = excluded.mtime,
                    hydrated = excluded.hydrated,
                    dirty = excluded.dirty,
                    tombstone = excluded.tombstone,
                    local_sha256 = excluded.local_sha256,
                    last_synced_at = excluded.last_synced_at,
                    synced_path = excluded.synced_path,
                    sent_sha256 = excluded.sent_sha256,
                    remote_stamp = excluded.remote_stamp,
                    remote_owner = excluded.remote_owner
                """,
                payload,
            )

    def get_entry(self, path):
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM entries WHERE path = ?",
                (path,),
            ).fetchone()
        return self._decode_entry(row_to_dict(row))

    def get_entry_by_remote_id(self, remote_drivewsid):
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM entries WHERE remote_drivewsid = ?",
                (remote_drivewsid,),
            ).fetchone()
        return self._decode_entry(row_to_dict(row))

    def list_entries(self):
        with self.lock:
            rows = self.conn.execute("SELECT * FROM entries ORDER BY path").fetchall()
        return [self._decode_entry(dict(row)) for row in rows]

    def list_children(self, parent_path):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM entries WHERE parent_path = ? ORDER BY path", (parent_path,)
            ).fetchall()
        return [self._decode_entry(row_to_dict(row)) for row in rows]

    def count_entries(self):
        with self.lock:
            row = self.conn.execute("SELECT COUNT(*) AS count FROM entries").fetchone()
        return int(row["count"])

    def count_dirty(self):
        """Count entries with local changes or deletions not yet uploaded (uses the index)."""
        with self.lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS count FROM entries WHERE dirty = 1 OR tombstone = 1"
            ).fetchone()
        return int(row["count"])

    def list_unhydrated_paths(self):
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT path FROM entries
                WHERE type = 'file' AND tombstone = 0 AND hydrated = 0
                ORDER BY path
                """
            ).fetchall()
        return [row["path"] for row in rows]

    def list_dirty_entries(self):
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT * FROM entries
                WHERE dirty = 1 OR tombstone = 1
                ORDER BY path
                """
            ).fetchall()
        return [self._decode_entry(dict(row)) for row in rows]

    def list_moved_out(self, folder):
        """Return what iCloud still has in the deleted *folder*, but was moved out of it here."""
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT * FROM entries
                WHERE synced_path >= ? AND synced_path < ?
                    AND +dirty = 1 AND +tombstone = 0 AND remote_drivewsid IS NOT NULL
                ORDER BY LENGTH(path), path
                """,
                self._inside(folder["synced_path"] or folder["path"]),
            ).fetchall()
        return [self._decode_entry(dict(row)) for row in rows]

    def list_synced_in(self, folder):
        """Return the entries of what iCloud has in the folder that it has at *folder*."""
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM entries WHERE synced_path >= ? AND synced_path < ?", self._inside(folder)
            ).fetchall()
        return [self._decode_entry(dict(row)) for row in rows]

    def get_entry_by_synced_path(self, synced_path, other_than=None):
        """Return the entry of the item that iCloud has at *synced_path*, if it isn't the item *other_than*."""
        with self.lock:
            row = self.conn.execute(
                """
                SELECT * FROM entries
                WHERE synced_path = ? AND remote_drivewsid IS NOT NULL AND remote_drivewsid IS NOT ?
                LIMIT 1
                """,
                (synced_path, other_than),
            ).fetchone()
        return self._decode_entry(row_to_dict(row))

    def has_unsynced_descendants(self, path):
        """Return True if anything below *path* has local changes not yet uploaded.

        Local deletions (tombstones) don't count.
        """
        with self.lock:
            row = self.conn.execute(
                "SELECT 1 FROM entries WHERE path >= ? AND path < ? AND +dirty = 1 AND +tombstone = 0 LIMIT 1",
                self._inside(path),
            ).fetchone()
        return row is not None

    def send_again(self, folder, since):
        """Make what is in *folder*, which was deleted on iCloud, new if it was sent *since* then or later.

        iCloud accepts changes in a deleted folder, but nobody sees them there.
        What was moved into or out of it here, and not yet there, goes by where
        iCloud has it.
        """
        with self.transaction():
            entry = self.get_entry(folder)
            synced_path = entry and entry["synced_path"] or folder
            for row in self.conn.execute(
                """
                SELECT path FROM entries
                WHERE synced_path >= ? AND synced_path < ? AND remote_drivewsid IS NOT NULL AND +tombstone = 0
                    AND (type != 'file' OR hydrated = 1) AND last_synced_at BETWEEN ? AND ?
                """,
                (*self._inside(synced_path), since, int(time.time())),
            ).fetchall():
                self.clear_remote_identity(row["path"])

    def mark_hydrated(self, path, local_sha256=None, size=None, mtime=None):
        with self.transaction():
            self.conn.execute(
                """
                UPDATE entries
                SET hydrated = 1,
                    local_sha256 = COALESCE(?, local_sha256),
                    size = COALESCE(?, size),
                    mtime = COALESCE(?, mtime)
                WHERE path = ?
                """,
                (local_sha256, size, mtime, path),
            )

    def mark_dirty(self, path, size=None, mtime=None, new_contents=False):
        with self.transaction():
            self.conn.execute(
                """
                UPDATE entries
                SET dirty = 1,
                    tombstone = 0,
                    size = COALESCE(?, size),
                    mtime = COALESCE(?, mtime),
                    hydrated = CASE WHEN ? THEN 1 ELSE hydrated END,
                    local_sha256 = CASE WHEN ? THEN NULL ELSE local_sha256 END
                WHERE path = ?
                """,
                (size, mtime, new_contents, new_contents, path),
            )

    def mark_tombstone(self, path):
        with self.transaction():
            self.conn.execute(
                """
                UPDATE entries
                SET tombstone = 1,
                    dirty = 1
                WHERE path = ?
                """,
                (path,),
            )

    def mark_clean(self, path, remote_meta=None, local_sha256=None, synced_path=None):
        remote_meta = remote_meta or {}
        with self.transaction():
            self.conn.execute(
                """
                UPDATE entries
                SET dirty = 0,
                    tombstone = 0,
                    hydrated = CASE
                        WHEN type = 'file' THEN hydrated
                        ELSE 1
                    END,
                    remote_drivewsid = COALESCE(?, remote_drivewsid),
                    remote_docwsid = COALESCE(?, remote_docwsid),
                    remote_etag = COALESCE(?, remote_etag),
                    remote_stamp = COALESCE(?, remote_stamp),
                    remote_zone = COALESCE(?, remote_zone),
                    local_sha256 = COALESCE(?, local_sha256),
                    last_synced_at = ?,
                    synced_path = ?,
                    sent_sha256 = NULL
                WHERE path = ?
                """,
                (
                    remote_meta.get("remote_drivewsid"),
                    remote_meta.get("remote_docwsid"),
                    remote_meta.get("remote_etag"),
                    remote_meta.get("remote_stamp"),
                    remote_meta.get("remote_zone"),
                    local_sha256,
                    int(time.time()),
                    synced_path or self.remote_path(path),
                    path,
                ),
            )
            self.conn.execute(
                "DELETE FROM pending_ops WHERE path = ? OR target_path = ?",
                (path, path),
            )

    def note_sent(self, path, remote_meta, synced_path):
        """Record what iCloud has for an entry that was changed, renamed or deleted since: that is still to be sent."""
        with self.transaction():
            entry = self.get_entry(path)
            identity = {key: remote_meta.get(key) or entry[key] for key in self.REMOTE_IDENTITY}
            self.upsert_entry(
                {
                    **entry,
                    **identity,
                    "last_synced_at": int(time.time()),
                    "synced_path": synced_path,
                    "sent_sha256": None,
                }
            )

    def set_sent_checksum(self, path, checksum):
        with self.transaction():
            self.conn.execute("UPDATE entries SET sent_sha256 = ? WHERE path = ?", (checksum, path))

    def _follow(self, oldpath, newpath):
        for sent in self.sending:
            if sent["path"] == oldpath or sent["path"].startswith(oldpath.rstrip("/") + "/"):
                sent["path"] = newpath.rstrip("/") + sent["path"][len(oldpath.rstrip("/")) :]

    def remove_entry(self, path):
        with self.transaction():
            self.conn.execute("DELETE FROM entries WHERE path = ?", (path,))
            self.conn.execute(
                "DELETE FROM pending_ops WHERE path = ? OR target_path = ?",
                (path, path),
            )

    def remove_subtree(self, path):
        """Forget *path* and what is below it, except deletes of items that are elsewhere on iCloud."""
        with self.transaction():
            root = self.get_entry(path)
            self.set_aside_deletes(path, root if root and root["remote_drivewsid"] else None)
            self.conn.execute(
                "DELETE FROM entries WHERE path = ? OR (path >= ? AND path < ?)",
                (path, *self._inside(path)),
            )
            self.conn.execute(
                """
                DELETE FROM pending_ops
                WHERE path = ? OR target_path = ? OR (path >= ? AND path < ?) OR (target_path >= ? AND target_path < ?)
                """,
                (path, path, *self._inside(path), *self._inside(path)),
            )

    def finish_delete(self, deleted, with_contents=True):
        """Forget *deleted*, a tombstone whose iCloud item is now in iCloud's trash.

        It may have been restored or created again while iCloud was working on
        that. Whatever is there now is kept, and what still points into the
        trashed item becomes new, so that it is uploaded again. Returns the
        paths that were kept.
        """
        remote_id = deleted["remote_drivewsid"]
        with self.transaction():
            # An undone delete may also have been renamed since, and one still
            # to be sent may have been set aside.
            current = self.get_entry_by_remote_id(remote_id) if remote_id else self.get_entry(deleted["path"])
            if current is None:
                return []
            old_root = (current if remote_id else deleted)["synced_path"] or deleted["path"]
            if remote_id and with_contents:
                # iCloud deleted what was in it too.
                self.conn.execute(
                    "DELETE FROM entries WHERE synced_path >= ? AND synced_path < ? AND +dirty = 1 AND +tombstone = 1",
                    self._inside(old_root),
                )
            if current["tombstone"]:
                if with_contents:
                    self.remove_subtree(current["path"])
                else:
                    self.remove_entry(current["path"])
                return []
            kept = [entry for entry in self._fetch_subtree(current["path"]) if not entry["tombstone"]]
            for entry in kept:
                synced_path = entry["synced_path"] or ""
                if entry["remote_drivewsid"] and (
                    entry["remote_drivewsid"] == remote_id or synced_path.startswith(old_root + "/")
                ):
                    self.clear_remote_identity(entry["path"])
            return [entry["path"] for entry in kept]

    def deleted_with(self, folder):
        """Return a function that tells if iCloud deletes an item when it is sent the delete of *folder*.

        Not if iCloud has it elsewhere, or in a folder that was moved out of
        *folder* here: that move is sent first, and takes the item along.
        """
        inside = (folder["synced_path"] or folder["path"]).rstrip("/") + "/"
        moved_out = tuple(
            entry["synced_path"] + "/"
            for entry in self.list_moved_out(folder)
            if not entry["path"].startswith(folder["path"] + "/")
        )

        def is_deleted(entry):
            synced_path = entry["synced_path"] or entry["path"]
            return synced_path.startswith(inside) and not synced_path.startswith(moved_out)

        return is_deleted

    def set_aside_deletes(self, path, except_in=None):
        """Free *path*, and every path below it, of deletes that iCloud has yet to get.

        Leaves the delete of *except_in*, a folder, and those of what iCloud deletes with it.
        """
        with self.transaction():
            deleted_too = self.deleted_with(except_in) if except_in else None
            for entry in self.conn.execute(
                """
                SELECT rowid, path, synced_path, remote_drivewsid FROM entries
                WHERE (path = ? OR (path >= ? AND path < ?)) AND +dirty = 1 AND +tombstone = 1
                """,
                (path, *self._inside(path)),
            ).fetchall():
                synced_path = entry["synced_path"] or entry["path"]
                if except_in and (entry["path"] == except_in["path"] or deleted_too(entry)):
                    continue
                if not entry["remote_drivewsid"]:
                    self.conn.execute("DELETE FROM entries WHERE rowid = ?", (entry["rowid"],))
                    continue
                self.conn.execute(
                    "UPDATE entries SET path = ?, parent_path = '/', synced_path = ? WHERE rowid = ?",
                    (self.ASIDE_PREFIX + uuid.uuid4().hex, synced_path, entry["rowid"]),
                )

    def rename_tree(self, oldpath, newpath, root_dirty=True, update_synced=False):
        """Move the entry at *oldpath*, and those below it, to *newpath*: all of them, or none if that fails."""
        prefix = oldpath.rstrip("/") + "/"
        with self.transaction():
            self.set_aside_deletes(newpath)
            for entry in self._fetch_subtree(oldpath):
                current = entry["path"]
                suffix = "" if current == oldpath else current[len(prefix) :]
                updated = newpath if not suffix else newpath.rstrip("/") + "/" + suffix
                updated_parent = os.path.dirname(updated) or "/"
                dirty = 1 if (root_dirty and current == oldpath) else entry["dirty"]
                self.conn.execute(
                    """
                    UPDATE entries
                    SET path = ?,
                        parent_path = ?,
                        dirty = ?
                    WHERE path = ?
                    """,
                    (
                        updated,
                        updated_parent,
                        dirty,
                        current,
                    ),
                )
            self.conn.execute(
                """
                UPDATE pending_ops
                SET path = CASE
                    WHEN path = ? THEN ?
                    WHEN substr(path, 1, ?) = ? THEN ? || substr(path, ?)
                    ELSE path
                END,
                target_path = CASE
                    WHEN target_path = ? THEN ?
                    WHEN substr(target_path, 1, ?) = ? THEN ? || substr(target_path, ?)
                    ELSE target_path
                END
                """,
                (
                    oldpath,
                    newpath,
                    len(prefix),
                    prefix,
                    newpath.rstrip("/") + "/",
                    len(prefix) + 1,
                    oldpath,
                    newpath,
                    len(prefix),
                    prefix,
                    newpath.rstrip("/") + "/",
                    len(prefix) + 1,
                ),
            )
            if update_synced:
                self.note_remote_moved(newpath, oldpath, newpath)
            self._follow(oldpath, newpath)

    def remote_path(self, path):
        """Return where iCloud has an item that is in the right folder there.

        That isn't *path* while its folder, or one further up, is yet to be moved.
        """
        parent = self.get_entry(os.path.dirname(path))
        if not parent or not parent["synced_path"]:
            return path
        return parent["synced_path"] + "/" + os.path.basename(path)

    def mark_synced_subtree(self, path, remote_drivewsid):
        """Record that the folder *remote_drivewsid*, sent as *path*, has nothing more to send.

        It may have been renamed again or deleted since. What was moved into it,
        deleted in it or added to it has its own changes to send.
        """
        with self.transaction():
            self.conn.execute(
                """
                UPDATE entries SET dirty = 0, synced_path = COALESCE(synced_path, ?)
                WHERE path = ? AND remote_drivewsid = ? AND tombstone = 0
                """,
                (self.remote_path(path), path, remote_drivewsid),
            )
            self.note_synced_now(path)

    def note_synced_now(self, path):
        with self.transaction():
            self.conn.execute(
                "UPDATE entries SET last_synced_at = ? WHERE path = ? OR (path >= ? AND path < ?)",
                (int(time.time()), path, *self._inside(path)),
            )

    def detach_subtree_as_conflict(self, oldpath, newpath):
        """Move *oldpath*, and what is in it, to *newpath* as new items.

        A file that isn't downloaded can't be uploaded as a new one, so it
        stays the iCloud item it is and is only moved. Deletes that have yet
        to be sent stay deletes.
        """
        prefix = oldpath.rstrip("/") + "/"
        with self.transaction():
            self.set_aside_deletes(oldpath)
            for entry in self._fetch_subtree(oldpath):
                current = entry["path"]
                suffix = "" if current == oldpath else current[len(prefix) :]
                updated = newpath if not suffix else newpath.rstrip("/") + "/" + suffix
                updated_parent = os.path.dirname(updated) or "/"
                if is_placeholder(entry):
                    self.conn.execute(
                        "UPDATE entries SET path = ?, parent_path = ?, dirty = 1 WHERE path = ?",
                        (updated, updated_parent, current),
                    )
                    continue
                self.conn.execute(
                    """
                    UPDATE entries
                    SET path = ?,
                        parent_path = ?,
                        remote_drivewsid = NULL,
                        remote_docwsid = NULL,
                        remote_etag = NULL,
                        remote_stamp = NULL,
                        remote_zone = NULL,
                        remote_shareid = NULL,
                        remote_owner = NULL,
                        synced_path = NULL,
                        sent_sha256 = NULL,
                        dirty = 1,
                        tombstone = 0
                    WHERE path = ?
                    """,
                    (updated, updated_parent, current),
                )
            self._follow(oldpath, newpath)

    def note_remote_moved(self, path, old, new):
        """Record that iCloud now has the item at *path*, and what is in it, at *new* instead of *old*.

        On iCloud, that still includes what was moved out of it or deleted here
        if those changes have yet to be sent.
        """
        prefix = old.rstrip("/") + "/"
        with self.transaction():
            rows = self.conn.execute(
                """
                SELECT path, synced_path FROM entries
                WHERE synced_path >= ? AND synced_path < ?
                ORDER BY LENGTH(path)
                """,
                self._inside(old),
            ).fetchall()
            moved = {path}
            for row in rows:
                # Another folder may have the old name by now, and what is in
                # place belongs to that one.
                if os.path.dirname(row["path"]) in moved or not self.is_in_place(row["path"], row["synced_path"]):
                    moved.add(row["path"])
            self.conn.execute("UPDATE entries SET synced_path = ? WHERE path = ? AND synced_path = ?", (new, path, old))
            self.conn.executemany(
                "UPDATE entries SET synced_path = ? || substr(synced_path, ?) WHERE path = ?",
                [(new.rstrip("/"), len(prefix), row["path"]) for row in rows if row["path"] in moved],
            )

    def is_in_place(self, path, synced_path):
        """Return True if an item that iCloud has at *synced_path* is in the right folder there for *path*."""
        parent, name = os.path.split(path)
        if parent == "/":
            return synced_path == path
        folder = self.get_entry(parent)
        return bool(folder and folder["remote_drivewsid"] and synced_path == "%s/%s" % (folder["synced_path"], name))

    REMOTE_IDENTITY = (
        "remote_drivewsid", "remote_docwsid", "remote_etag", "remote_stamp", "remote_zone", "remote_shareid",
        "remote_owner",
    )

    def inherit_identity(self, entry):
        """Let a new file take over the iCloud item of *entry*, which was saved over and is going away.

        Editors replace a file in several steps, for example: rename the old
        one, write a new one under its name, delete the old one. The new file
        is the next version of the same item. Returns whether one took over.
        """
        with self.transaction():
            heir = self.get_entry(entry["synced_path"] or entry["path"])
            if (
                not entry["remote_drivewsid"]
                or not heir
                or heir["path"] == entry["path"]
                or heir["type"] != "file"
                or entry["type"] != "file"
                or heir["tombstone"]
                or heir["remote_drivewsid"]
            ):
                return False
            identity = {key: entry[key] for key in (*self.REMOTE_IDENTITY, "sent_sha256")}
            if heir["local_sha256"] != entry["local_sha256"]:
                identity["local_sha256"] = None
            self.remove_entry(entry["path"])
            self.upsert_entry({**heir, **identity, "dirty": True, "synced_path": heir["path"]})
            return True

    def replace_file(self, oldpath, newpath, size, mtime, checksum):
        """Record that the file at *oldpath* was renamed over the one at *newpath*.

        *newpath* stays the same iCloud item, with new contents. A copy of
        *oldpath* on iCloud has to be deleted.
        """
        with self.transaction():
            source, target = self.get_entry(oldpath), self.get_entry(newpath)
            self.remove_entry(oldpath)
            if not target["remote_drivewsid"]:
                # Nothing to keep: the renamed file is the only iCloud item.
                target = {**source, "path": newpath, "parent_path": target["parent_path"]}
                source = {**source, "remote_drivewsid": None}
                self._follow(oldpath, newpath)
            self.upsert_entry(
                {
                    **target,
                    "type": "file",
                    "size": size,
                    "mtime": mtime,
                    "hydrated": True,
                    "dirty": True,
                    "tombstone": False,
                    "local_sha256": checksum if checksum == target["local_sha256"] else None,
                }
            )
            if source["remote_drivewsid"] and not self.inherit_identity(source):
                self.upsert_entry({**source, "dirty": True, "tombstone": True})
                self.queue_op("delete", oldpath)

    def set_remote_version(self, meta):
        """Record the version that iCloud has of an item, wherever that is here."""
        version = {key: meta[key] for key in ("remote_etag", "remote_stamp")}
        with self.transaction():
            self.conn.execute(
                "UPDATE entries SET remote_etag = ?, remote_stamp = ? WHERE remote_drivewsid = ?",
                (*version.values(), meta["remote_drivewsid"]),
            )
            for trashed in self.trashed_entries.values():
                for entry in trashed:
                    if entry["remote_drivewsid"] == meta["remote_drivewsid"]:
                        entry.update(version)

    def clear_remote_identity(self, path):
        with self.transaction():
            self.conn.execute(
                """
                UPDATE entries
                SET remote_drivewsid = NULL,
                    remote_docwsid = NULL,
                    remote_etag = NULL,
                    remote_stamp = NULL,
                    remote_zone = NULL,
                    remote_shareid = NULL,
                    remote_owner = NULL,
                    synced_path = NULL,
                    dirty = 1,
                    tombstone = 0
                WHERE path = ?
                """,
                (path,),
            )

    def queue_op(self, op, path, target_path=None):
        now = int(time.time())
        with self.transaction():
            if op == "delete":
                existing_create = self.conn.execute(
                    "SELECT id FROM pending_ops WHERE path = ? AND op IN ('create', 'mkdir')",
                    (path,),
                ).fetchone()
                if existing_create:
                    self.conn.execute("DELETE FROM pending_ops WHERE path = ?", (path,))
                    return
            self.conn.execute(
                """
                INSERT INTO pending_ops (op, path, target_path, queued_at)
                VALUES (?, ?, ?, ?)
                """,
                (op, path, target_path, now),
            )

    def begin_rename(self, oldpath, newpath):
        """Note a rename in the mirror that is about to begin, so that the next start can undo it if it isn't finished."""
        with self.transaction():
            self.conn.execute("INSERT INTO unfinished_renames VALUES (?, ?)", (oldpath, newpath))

    def end_rename(self):
        with self.transaction():
            self.conn.execute("DELETE FROM unfinished_renames")

    def unfinished_renames(self):
        with self.lock:
            return [tuple(row) for row in self.conn.execute("SELECT oldpath, newpath FROM unfinished_renames").fetchall()]

    def _fetch_subtree(self, path):
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT * FROM entries
                WHERE path = ? OR (path >= ? AND path < ?)
                ORDER BY LENGTH(path) ASC, path ASC
                """,
                (path, *self._inside(path)),
            ).fetchall()
        return [self._decode_entry(dict(row)) for row in rows]

    def _encode_shareid(self, shareid):
        if not shareid:
            return None
        return json.dumps(shareid, sort_keys=True)

    def _decode_entry(self, entry):
        if entry is None:
            return None
        shareid = entry.get("remote_shareid")
        if isinstance(shareid, str) and shareid:
            try:
                entry["remote_shareid"] = json.loads(shareid)
            except json.JSONDecodeError:
                entry["remote_shareid"] = None
        return entry


# write_atomic_bytes() and write_temporary() write to a temporary file in
# <cache_dir>/tmp, which is then moved into the mirror. A process killed in
# between leaves the file behind, and LocalMirror removes those at startup.
# Older versions used mkstemp()'s default names. cache_dir is configurable,
# so other files in tmp/ are left alone.
PARTIAL_FILE_PREFIX = ".icloud-partial-"
LEGACY_PARTIAL_FILE_NAME = re.compile(r"^tmp[a-z0-9_]{8}$")


class LocalMirror:
    def __init__(self, cache_dir):
        self.cache_dir = cache_dir
        self.root = os.path.join(cache_dir, "mirror")
        self.tmp_dir = os.path.join(cache_dir, "tmp")
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(self.tmp_dir, exist_ok=True)
        self._remove_leftover_tmp_files()

    def _remove_leftover_tmp_files(self):
        try:
            entries = list(os.scandir(self.tmp_dir))
        except OSError:
            return
        for entry in entries:
            if not (
                entry.name.startswith(PARTIAL_FILE_PREFIX)
                or LEGACY_PARTIAL_FILE_NAME.match(entry.name)
            ):
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    os.unlink(entry.path)
            except OSError:
                pass

    def local_path(self, path):
        normalized = os.path.normpath(path)
        if normalized == ".":
            normalized = "/"
        if not normalized.startswith("/"):
            normalized = "/" + normalized
        relative = normalized.lstrip("/")
        local = os.path.abspath(os.path.join(self.root, relative))
        if local != self.root and not local.startswith(self.root + os.sep):
            raise ValueError(f"Path escapes mirror root: {path}")
        return local

    def ensure_dir(self, path):
        """Make the folder *path*, also where there is a file without contents, but not in place of any other file."""
        local = self.local_path(path)
        if os.path.isfile(local) and (not os.path.getsize(local) or self.has_only_zeros(path)):
            os.unlink(local)
        os.makedirs(local, exist_ok=True)

    def ensure_parent(self, path):
        parent = os.path.dirname(path) or "/"
        os.makedirs(self.local_path(parent), exist_ok=True)

    def materialize_placeholder(self, path, size, mtime):
        local = self.local_path(path)
        self.ensure_parent(path)
        if os.path.isdir(local):
            shutil.rmtree(local)
        with open(local, "wb") as handle:
            handle.truncate(int(size or 0))
        os.utime(local, (mtime, mtime))

    def write_atomic_bytes(self, path, content, mtime=None):
        self.ensure_parent(path)
        local = self.local_path(path)
        fd, tmp_path = tempfile.mkstemp(dir=self.tmp_dir, prefix=PARTIAL_FILE_PREFIX)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            os.replace(tmp_path, local)
            if mtime is not None:
                os.utime(local, (mtime, mtime))
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def write_temporary(self, chunks):
        """Write *chunks* to a temporary file and return its real path, for install()."""
        fd, tmp_path = tempfile.mkstemp(dir=self.tmp_dir, prefix=PARTIAL_FILE_PREFIX)
        try:
            with os.fdopen(fd, "wb") as handle:
                for chunk in chunks:
                    if chunk:
                        handle.write(chunk)
        except BaseException:
            os.unlink(tmp_path)
            raise
        return tmp_path

    def install(self, tmp_path, path, mtime):
        """Put a file from write_temporary() at *path*."""
        os.utime(tmp_path, (mtime, mtime))
        self.ensure_parent(path)
        os.replace(tmp_path, self.local_path(path))

    def read(self, path, size, offset):
        local = self.local_path(path)
        with open(local, "rb") as handle:
            handle.seek(offset)
            return handle.read(size)

    def write(self, path, buf, offset):
        self.ensure_parent(path)
        local = self.local_path(path)
        mode = "r+b" if os.path.exists(local) else "w+b"
        with open(local, mode) as handle:
            handle.seek(offset)
            handle.write(buf)
            handle.flush()
        return len(buf)

    def truncate(self, path, length):
        self.ensure_parent(path)
        local = self.local_path(path)
        mode = "r+b" if os.path.exists(local) else "w+b"
        with open(local, mode) as handle:
            handle.truncate(length)

    def create_file(self, path):
        self.ensure_parent(path)
        local = self.local_path(path)
        with open(local, "ab"):
            pass

    def listdir(self, path):
        return os.listdir(self.local_path(path))

    def exists(self, path):
        return os.path.exists(self.local_path(path))

    def is_dir(self, path):
        return os.path.isdir(self.local_path(path))

    def remove_file(self, path):
        os.unlink(self.local_path(path))

    def remove_dir(self, path):
        os.rmdir(self.local_path(path))

    def remove_tree(self, path):
        local = self.local_path(path)
        if os.path.isdir(local):
            shutil.rmtree(local)
        elif os.path.exists(local):
            os.unlink(local)

    def rename_path(self, oldpath, newpath):
        self.ensure_parent(newpath)
        os.replace(self.local_path(oldpath), self.local_path(newpath))

    def stat_local(self, path):
        return os.lstat(self.local_path(path))

    def statvfs(self):
        return os.statvfs(self.root)

    def set_mtime(self, path, mtime):
        local = self.local_path(path)
        os.utime(local, (mtime, mtime))

    def file_sha256(self, path):
        return sha256_file(self.local_path(path))

    def has_only_zeros(self, path):
        """Return True for a file like a placeholder: not empty, but without anything in it."""
        with open(self.local_path(path), "rb") as handle:
            chunks = iter(lambda: handle.read(IO_CHUNK_SIZE), b"")
            return os.fstat(handle.fileno()).st_size > 0 and not any(chunk.strip(b"\0") for chunk in chunks)


class RemoteCrawlError(RuntimeError):
    """The crawl could not read the remote root, so nothing from it may be applied."""


class CrawlAborted(RuntimeError):
    """The crawl stopped before it finished (for example because the engine is stopping)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Pause:
    """For how long requests of one kind wait after iCloud has throttled one, which holds up no other kind."""

    def __init__(self):
        self.until = 0  # monotonic
        self.seconds = 0  # How long the last one was.

    def is_on(self):
        return time.monotonic() < self.until


class ICloudSyncEngine:
    # How long the remote crawl waits for one folder listing before skipping it.
    CRAWL_FOLDER_TIMEOUT_SECONDS = 60
    # An upload whose remote parent folder is missing is skipped on every
    # pass; this is how often that is logged per path.
    UPLOAD_BLOCKED_LOG_SECONDS = 300
    # A change that iCloud refused is sent again in the next upload pass, then
    # after this many seconds, and after twice as long each time up to the
    # limit. It is sent at once when something about it changes.
    UPLOAD_RETRY_SECONDS = 60
    UPLOAD_RETRY_LIMIT_SECONDS = 3600
    # How long to wait before one that got a 503 is repeated at once (see _send_once()).
    REPEAT_SECONDS = 1
    # iCloud lists several folders per request. The crawl sends this many
    # requests at once, each for this many folders.
    CRAWL_PARALLEL_REQUESTS = 4
    FOLDERS_PER_REQUEST = 25
    # How long to use pyicloud's drive object before asking for it again (see drive).
    DRIVE_RENEW_SECONDS = 600
    DRIVE_RETRY_SECONDS = 60  # The same after that failed.
    # Wait this long before repeating a request that iCloud throttled.
    THROTTLED_RETRY_SECONDS = 3
    # If that doesn't help, a crawl pauses this long once and then gives up.
    # Each crawl that ends that way doubles the wait for the next one, up to
    # this many times the configured interval.
    THROTTLED_CRAWL_PAUSE_SECONDS = 60
    THROTTLED_MAX_INTERVAL_FACTOR = 4
    # Background downloads pause this long after iCloud throttled a download,
    # and uploads and checks of opened files after it throttled any other
    # request. That is twice as long each time that the first request after a
    # pause is throttled too, up to the limit.
    THROTTLED_PAUSE_SECONDS = 60
    THROTTLED_PAUSE_LIMIT_SECONDS = 1800
    # Opening files that aren't downloaded fails at once for this long after
    # iCloud throttled such a download or refused the session.
    DOWNLOAD_REFUSED_SECONDS = 30
    # How long opened folders are not checked after iCloud throttled a check.
    THROTTLED_FOLDER_PAUSE_SECONDS = 300
    # With revalidate_on_open, a folder is re-listed when it is opened, and
    # then this often while it stays active (opened in the last half hour).
    ACTIVE_FOLDER_SECONDS = 1800
    ACTIVE_FOLDER_INTERVAL_SECONDS = 60
    ACTIVE_FOLDER_LIMIT = 50
    ACTIVE_FOLDER_POLL_SECONDS = 10
    # A folder opened again this soon after a check is not checked again.
    FOLDER_FRESH_SECONDS = 10
    # Opening a folder waits this long for its check, so that the listing is
    # current. Only a few opens in a row wait, so that a program walking many
    # folders isn't held up, and none do for a while after a check was too slow.
    # iCloud needs about a second for a folder it wasn't asked about recently.
    FOLDER_WAIT_SECONDS = 2.0
    FOLDER_WAITS_LIMIT = 4
    FOLDER_WAITS_WINDOW_SECONDS = 10
    FOLDER_SLOW_SECONDS = 30
    FOLDER_QUICK_SECONDS = 5
    # How long opening a file doesn't check it after iCloud didn't answer such a check.
    REVALIDATE_PAUSE_SECONDS = 30
    # A program that walks the whole drive opens every folder. Past this many
    # waiting folders, the rest are left to the next full crawl.
    OPENED_FOLDER_LIMIT = 200
    # A file that was written this recently, and not closed since, is left alone
    # when iCloud has another version. Not every close can be seen.
    WRITING_SECONDS = 60
    # It isn't uploaded until then either, as it may be half a file, unless
    # that goes on for longer than this.
    WRITING_LIMIT_SECONDS = 600
    # How long to remember which files were sent, to notice that another device
    # replaced one without knowing of it, and how long before it can have saved that.
    REPLACED_MEMORY_SECONDS = 24 * 3600
    OVERLAP_SECONDS = 300
    # How long to remember when items were listed or retired, beyond the start
    # of the latest crawl: longer than any folder refresh takes.
    LISTING_MEMORY_SECONDS = 600
    # Read by the status publisher (icloud_status.py). Each crawl replaces
    # crawl_status whole, so a reader never sees a half-updated dict.
    crawl_status = None
    crawl_last = None
    crawl_generation = 0
    last_upload_scan_at = None

    def __init__(
        self,
        api,
        mirror,
        state,
        logger,
        warmup_mode="background",
        conflict_mode="copy",
        upload_interval_seconds=30,
        remote_refresh_interval_seconds=300,
        warmup_workers=1,
        sync_paths=None,
        exclude_paths=None,
        auto_sync=True,
        revalidate_on_open=False,
        revalidate_ttl_seconds=30,
        revalidate_timeout_seconds=10,
    ):
        self.api = api
        self.mirror = mirror
        self.state = state
        self.logger = logger
        self.warmup_mode = warmup_mode if warmup_mode in {"background", "lazy"} else "background"
        self.conflict_mode = conflict_mode if conflict_mode in {"copy"} else "copy"
        self.upload_interval_seconds = upload_interval_seconds
        self.remote_refresh_interval_seconds = remote_refresh_interval_seconds
        self.warmup_workers = max(1, int(warmup_workers))
        self.auto_sync = bool(auto_sync)
        # An empty sync_paths value preserves unrestricted syncing.
        self.sync_paths = normalize_icloud_paths(sync_paths) or None
        self.exclude_paths = normalize_icloud_paths(exclude_paths)
        self.executor = ThreadPoolExecutor(max_workers=self.warmup_workers, thread_name_prefix="warmup")
        self.stop_event = threading.Event()
        self.refresh_now_event = threading.Event()
        # Held around a whole remote crawl + apply, so a manual sync never
        # overlaps the startup or scheduled crawl.
        self.crawl_lock = threading.Lock()
        # Held around an upload pass, so the upload thread and a manual sync
        # never upload the same entry at the same time.
        self.upload_lock = threading.Lock()
        # Held around the download of a file, so that it is downloaded once at a
        # time. Nothing else waits for these.
        self.path_locks = {}
        self.path_locks_lock = threading.Lock()
        self.scheduled_downloads = set()
        self.downloads_lock = threading.Lock()
        self.download_retry_attempts = {}
        self.download_retry_timers = {}
        self.threads = []
        self.hydration_total = 0
        self.hydration_completed = 0
        self.hydration_progress_lock = threading.Lock()
        # Session health, shared by the sync threads and FUSE threads. The
        # monotonic twin orders the expiry against request start times.
        self.api_state_lock = threading.Lock()
        self.auth_expired_since = None
        self.auth_expired_since_mono = None
        self.last_api_ok_at = None
        self.environment_error = None
        # shutdown() can be called from the icloud-control thread (stop
        # signal), from main()'s finally after fs.main() and from the atexit
        # hook, sometimes at the same time. The lock serializes those calls,
        # and only the first one does the work.
        self.shutdown_lock = threading.RLock()
        self.is_shutdown = False
        # PyiCloud downloads appear sensitive to concurrent use of one session.
        self.download_semaphore = threading.Semaphore(1)
        # Transfers waiting or running, for the status file. transfers_lock is
        # a leaf: nothing else is acquired while it is held.
        self.transfers = {}
        self.transfers_lock = threading.Lock()
        self.upload_blocked_logged = {}
        # Open-time revalidation: when enabled, opening an already-hydrated,
        # clean file first asks iCloud for that file's parent folder listing
        # (one request) and re-downloads the file if the remote copy changed.
        self.revalidate_on_open = bool(revalidate_on_open)
        self.revalidate_ttl_seconds = max(0, int(revalidate_ttl_seconds))
        self.revalidate_timeout_seconds = max(1, int(revalidate_timeout_seconds))
        self.revalidated_at = {}
        self.revalidate_paused_until = 0
        # {drivewsid: when} for remote items this driver deleted or replaced, or
        # saw replaced. A crawl that was already running may have listed them.
        self.retired_remote_ids = {}
        # {drivewsid: when} the newest applied listing of an item was requested,
        # so that an older listing applied later can't undo it.
        self.listed_at = {}
        # {drivewsid: contents version} of files whose complete download is
        # empty, whatever size iCloud reports.
        self.empty_downloads = {}
        # Ids of folders that the last complete crawl did not find, although iCloud still had them.
        self.folders_not_found = set()
        # {drivewsid: (path, etag)} of items that could not be applied here.
        self.not_applied = {}
        # Ids of deleted folders that kept the last upload pass from sending what is in them.
        self.folders_found_deleted = set()
        # {iCloud id: {"since": when it was sent, "ask_at": not before
        # (monotonic), "replaced": whether it is a file that got new contents}}
        # of what was sent since it was last checked that neither that file nor
        # a folder above it was deleted. Protected by state.lock.
        self.sent_unchecked = {}
        # {iCloud id: (version, when iCloud had it)} of files that got new contents from here.
        self.replaced_at = {}
        # {iCloud id: (how often, when to ask again (monotonic))} of folders that
        # iCloud gave no answer about when it was asked whether they were deleted.
        self.unanswered = {}
        self.retired_lock = threading.Lock()
        # Held while listings are applied, so a crawl and a folder refresh
        # never interleave. Taken before state.lock, and never held during a
        # request to iCloud or while waiting for a path lock.
        self.apply_lock = threading.Lock()
        # Paths being uploaded, created or moved right now: iCloud may already
        # list the result before it is recorded here.
        self.syncing_paths = set()
        # While iCloud throttles downloads, and while it throttles other requests.
        self.downloads_pause = Pause()
        self.requests_pause = Pause()
        self.no_downloads_until = 0
        # What was in folders when a download failed: {path: (when (monotonic), when, {name: meta})}.
        self.folder_lookups = {}
        # Changes that could not be sent: {iCloud id or path: {"state": what was
        # to be sent, "failures": how often, "until": when to try again
        # (monotonic), "pass": in which pass, "put_off": whether it stopped that
        # one, so that all others are to be sent first}}.
        self.failed_uploads = {}
        self.upload_pass = 0  # Counts them.
        self.upload_pass_stopped = False
        # {path: when a program first and last wrote to it since it was sent (monotonic)}, until it closes the file.
        self.writing = {}
        # Folders to re-list: {path: when last opened}, {path: when last listed}
        # (both monotonic), and those waiting for their first listing.
        # folder_check tells the status file about the folder opened last.
        self.folder_check = None
        self.active_folders = {}
        self.folder_listed_at = {}
        self.opened_folders = {}
        # Held while asking for the drive object, so only waited for if there is
        # none yet. May be taken while holding any lock that may be held during
        # a request; nothing else is taken while holding it.
        self.drive_lock = threading.Lock()
        self.known_drive = None
        self.drive_renew_at = 0
        self.folders_lock = threading.Lock()
        # Folders being checked now; folders_checked is notified when they are done.
        self.folders_checking = set()
        self.folders_checked = threading.Condition(self.folders_lock)
        self.folder_waits = deque()  # When recent opens waited (monotonic).
        self.folder_no_wait_until = 0
        self.folder_checks_paused_until = 0
        # The scheduled crawl's interval is multiplied by this (see _refresh_loop()).
        self.refresh_interval_factor = 1
        self.folder_opened_event = threading.Event()
        self.revalidate_lock = threading.Lock()
        self.revalidate_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="icloud-revalidate")

    @property
    def drive(self):
        """pyicloud's drive object.

        Use this, not api.drive: every read of that sends at least one request
        to iCloud, to check that the session may still use iCloud Drive. Here
        that happens now and then, and after the session was refused.
        """
        drive = self.known_drive
        if drive is not None and time.monotonic() < self.drive_renew_at:
            return drive
        # One thread asks, which can take minutes; the others go on with the known one.
        if not self.drive_lock.acquire(blocking=drive is None):
            return drive
        try:
            if self.known_drive is None or time.monotonic() >= self.drive_renew_at:
                self._renew_drive()
            return self.known_drive
        finally:
            self.drive_lock.release()

    def _renew_drive(self):
        """Ask pyicloud for its drive object; raise if there is none or iCloud refuses the session."""
        try:
            self.known_drive = self.api.drive
            self.drive_renew_at = time.monotonic() + self.DRIVE_RENEW_SECONDS
        except Exception as exc:
            self.drive_renew_at = time.monotonic() + self.DRIVE_RETRY_SECONDS
            if self.known_drive is None or classify_icloud_error(exc) in ("auth", "terms"):
                raise
            self.logger.warning("Could not check the iCloud session, going on with it: %s", _error_summary(exc))

    def _log_sync(self, event, level=logging.INFO, **fields):
        icloud_status.note(event, fields, level)
        details = " ".join(f"{key}={value!r}" for key, value in fields.items() if value is not None)
        if details:
            self.logger.log(level, "sync %s %s", event, details)
            return
        self.logger.log(level, "sync %s", event)

    @contextmanager
    def _transfer(self, kind, path, size=None, state="active", cause=None):
        """Show a transfer in the status file while the block runs.

        *cause* defaults to icloud_status.current_cause(). Yields the entry;
        the caller may set "state" and "active_since" under transfers_lock.
        Removed on exit, whatever the outcome.
        """
        now = time.time()
        entry = {
            "kind": kind,
            "state": state,
            "cause": cause or icloud_status.current_cause(),
            "path": path,
            "started_at": now,
            "active_since": now if state == "active" else None,
            "size": size,
        }
        key = object()
        with self.transfers_lock:
            self.transfers[key] = entry
        try:
            yield entry
        finally:
            with self.transfers_lock:
                self.transfers.pop(key, None)

    def unsent_changes(self):
        """Return (is it a delete, the path to show for it) of every change that the uploader would try to send."""
        return [
            (bool(entry["tombstone"]), (entry["tombstone"] and entry["synced_path"]) or entry["path"])
            for entry in self.state.list_dirty_entries()
            if self._entry_allowed_to_sync(entry, warn=False)
        ]

    @contextmanager
    def _download_slot(self, path, size):
        """Take the one download slot, showing the download as waiting until it is free."""
        with self._transfer("download", path, size, state="waiting") as entry:
            with self.download_semaphore:
                with self.transfers_lock:
                    entry["state"] = "active"
                    entry["active_since"] = time.time()
                yield

    def _crawl_begin(self, reason):
        self.crawl_generation += 1
        self.crawl_status = {
            "running": True,
            "reason": reason,
            "generation": self.crawl_generation,
            "started_at": time.time(),
            "folders_scanned": 0,
            "entries_found": 0,
        }

    def _crawl_progress(self, folders_scanned, entries_found):
        status = self.crawl_status
        if status and status.get("running"):
            self.crawl_status = dict(status, folders_scanned=folders_scanned, entries_found=entries_found)

    def _crawl_end(self, crawl, applied=None, error=None, cancelled=False):
        status = self.crawl_status or {}
        now = time.time()
        started = status.get("started_at") or now
        applied = applied if isinstance(applied, dict) else {}
        counts = {}
        for name in ("added", "changed", "removed", "detached", "conflicts"):
            value = applied.get(name, 0)
            counts[name] = value if isinstance(value, int) else 0
        samples = applied.get("samples")
        self.crawl_last = {
            "generation": status.get("generation"),
            "reason": status.get("reason"),
            "started_at": started,
            "completed_at": now,
            "duration_s": round(now - started, 1),
            "complete": bool(crawl.get("complete", True)) and error is None and not cancelled,
            "cancelled": cancelled,
            "folders": crawl.get("folders", status.get("folders_scanned")),
            "folders_failed": crawl.get("folders_failed"),
            "entries": crawl.get("entries", status.get("entries_found")),
            "applied": counts,
            "samples": [name for name in samples if isinstance(name, str)] if isinstance(samples, list) else [],
            "error": error,
        }
        self.crawl_status = {"running": False, "generation": status.get("generation")}

    @contextmanager
    def _tracking_crawl(self, reason, crawl):
        """Publish a crawl's progress and outcome. The block sets tracked["applied"]."""
        self._crawl_begin(reason)
        tracked = {}
        try:
            yield tracked
        except CrawlAborted as exc:
            self._crawl_end(crawl, tracked.get("applied"), error=str(exc), cancelled=True)
            raise
        except BaseException as exc:
            self._crawl_end(crawl, tracked.get("applied"), error=short_error(exc))
            raise
        self._crawl_end(crawl, tracked.get("applied"))

    def start(self):
        if self.has_persistent_cache():
            self.logger.info("Using persistent local cache from %s", self.mirror.root)
            self._reconcile_persistent_cache()
            if self.warmup_mode == "background":
                self._schedule_all_unhydrated()
        else:
            self.logger.info("Persistent cache not initialized yet; performing first remote crawl")
            first_crawl_ok = True
            try:
                self.initial_scan()
            except CrawlAborted as exc:
                # A stop was requested: start nothing.
                self.logger.info("First remote crawl stopped: %s", exc)
                return
            except Exception as exc:
                self._note_api_error(exc, "first crawl")
                # Exiting here makes systemd restart the service, which signs
                # in to Apple again every RestartSec (15s) for as long as the
                # crawl keeps failing. Keep running with what was applied.
                first_crawl_ok = False
                self.logger.exception(
                    "First remote crawl failed; %s",
                    "the background refresh will retry it"
                    if self.auto_sync
                    else "auto_sync is off, so restart the service to retry it",
                )
            # A failed crawl that applied nothing leaves nothing to warm up.
            if self.warmup_mode == "background" and (first_crawl_ok or self.state.count_entries()):
                self._schedule_all_unhydrated()
        if self.auto_sync:
            self._start_background_threads()
        else:
            self.logger.info(
                "auto_sync disabled — background upload/refresh threads not started. "
                "Use 'icloudctl sync' to upload local changes and check iCloud for changes on demand."
            )

    def _start_background_threads(self):
        upload_thread = threading.Thread(target=self._upload_loop, name="icloud-upload", daemon=True)
        refresh_thread = threading.Thread(target=self._refresh_loop, name="icloud-refresh", daemon=True)
        upload_thread.start()
        refresh_thread.start()
        self.threads.extend([upload_thread, refresh_thread])
        if self.revalidate_on_open:
            for name, loop in (
                ("icloud-folder-refresh", self._opened_folders_loop),
                ("icloud-active-folders", self._active_folders_loop),
            ):
                folder_thread = threading.Thread(target=loop, name=name, daemon=True)
                folder_thread.start()
                self.threads.append(folder_thread)

    def shutdown(self):
        with self.shutdown_lock:
            if self.is_shutdown:
                return
            self.is_shutdown = True
            self.stop_event.set()
            self.refresh_now_event.set()
            self.folder_opened_event.set()
            with self.downloads_lock:
                timers = list(self.download_retry_timers.values())
                self.download_retry_timers.clear()
                self.scheduled_downloads.clear()
            for timer in timers:
                timer.cancel()
            for pool in (self.executor, self.revalidate_executor):
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    pool.shutdown(wait=False)
            for thread in list(self.threads):
                thread.join(timeout=1)

    def has_persistent_cache(self):
        return self.state.count_entries() > 0 and os.path.isdir(self.mirror.root)

    def initial_scan(self):
        crawl_started_at = int(time.time())
        crawl = {}
        with self._tracking_crawl("initial", crawl) as tracked:
            snapshot = self._crawl_remote_snapshot(result=crawl)
            tracked["applied"] = self._apply_remote_snapshot(
                snapshot, crawl_started_at=crawl_started_at, crawl=crawl
            )

    def _forget_desktop_trash_entries(self):
        """Stop tracking anything under a root desktop trash dir.

        Older versions synced ``/.Trash-<uid>`` like any other folder. Those
        entries are dropped from the sync state (so they stop uploading); the
        local files stay in place as the local trash. A copy already uploaded
        to iCloud is left there untouched. What iCloud still has at the place
        it was trashed from is deleted there, as it would be now.
        """
        entries = [entry for entry in self.state.list_entries() if is_desktop_trash_path(entry["path"])]
        # These, and the folders they are in, can't be deleted on iCloud: it
        # has the only copy, or they are excluded.
        kept = [
            entry["path"] for entry in entries
            if is_placeholder(entry) or (entry["synced_path"] and not self._path_allowed(entry["synced_path"]))
        ]
        # What is in a folder comes before it, as set_aside_deletes() takes all of it.
        for entry in reversed(entries):
            path = entry["path"]
            if (
                entry["dirty"]
                and entry["remote_drivewsid"]
                and entry["synced_path"]
                and not any(other == path or other.startswith(path + "/") for other in kept)
            ):
                self.state.mark_tombstone(path)
                self.state.set_aside_deletes(path)
                continue
            if is_placeholder(entry):
                self.mirror.remove_tree(path)
                self.logger.warning(
                    "%s was never downloaded, so it is no longer in the local trash. iCloud Drive still has it as %s",
                    path,
                    entry["synced_path"] or path,
                )
            self.state.remove_entry(path)
        if entries:
            self.logger.info("Stopped syncing %s entries under local desktop trash", len(entries))

    def _report_untracked(self, tracked):
        """Log what is in the mirror but not in the sync state, which nothing would ever upload.

        It is only reported: the user may have meant to delete it.
        """
        found = []

        def look_in(folder):
            for name in self.mirror.listdir(folder):
                path = folder.rstrip("/") + "/" + name
                if not self._path_allowed(path):
                    continue
                if path not in tracked:
                    found.append(path)
                elif self.mirror.is_dir(path) and not os.path.islink(self.mirror.local_path(path)):
                    look_in(path)

        try:
            look_in("/")
        except OSError as exc:
            self.logger.warning("Could not look for items that are not being synced: %s", exc)
        if found:
            self.logger.warning(
                "%s items in the iCloud folder are not being synced (rename or copy them to upload them): %s",
                len(found),
                ", ".join(found[:20]),
            )
        return found

    def track_untracked(self, path, with_contents=True):
        """Track what the mirror has at *path* as something new, and return its entry.

        A crash, or a save that older versions failed to finish, can leave
        something there without one. If that is only a placeholder, it stays
        untracked. The caller holds state.lock.
        """
        found = [path]
        while found:
            current = found.pop()
            if self.state.get_entry(current) or not self.mirror.exists(current):
                continue
            stats = self.mirror.stat_local(current)
            is_folder = self.mirror.is_dir(current)
            if not is_folder and self.mirror.has_only_zeros(current):
                continue
            self.state.upsert_entry(
                {
                    "path": current,
                    "type": "folder" if is_folder else "file",
                    "parent_path": os.path.dirname(current),
                    "size": 0 if is_folder else stats.st_size,
                    "mtime": int(stats.st_mtime),
                    "hydrated": True,
                    "dirty": True,
                    "synced_path": None,
                }
            )
            if is_folder and with_contents:
                found += [current + "/" + name for name in self.mirror.listdir(current)]
        return self.state.get_entry(path)

    def _track_in_the_way(self, meta, is_new):
        """Track what the mirror has at the path that *meta*, an item on iCloud, is to get, so that it isn't lost."""
        path = meta["path"]
        if not self.mirror.exists(path):
            return None
        if meta["type"] == "file" and int(self.mirror.stat_local(path).st_mtime) == meta["mtime"]:
            return None  # That is a placeholder or a download of this very file.
        if is_new and self.mirror.is_dir(path) and self._is_directory_type(meta["type"]):
            return None
        tracked = self.track_untracked(path)
        if tracked is None:
            self.mirror.remove_file(path)  # Only a placeholder, but a folder can't be renamed over it.
        return tracked

    def _reconcile_persistent_cache(self):
        self._undo_unfinished_renames()
        if self.state.is_from_older_version():
            self._for_each_entry(self._recover_from_older_version)
            self.state.set_current()
        self._forget_desktop_trash_entries()
        made = self._for_each_entry(self._reconcile_entry)
        self.logger.info(
            "Persistent cache ready: %s entries, %s directories recreated, %s files queued for hydration",
            len(made),
            made.count("folder"),
            made.count("file"),
        )
        self._report_untracked({entry["path"] for entry in self.state.list_entries()})

    def _for_each_entry(self, action):
        """Return what *action* returns for each entry. One that can't be put in order must not stop the start."""
        results = []
        for path in [entry["path"] for entry in self.state.list_entries()]:
            entry = self.state.get_entry(path)
            if entry is None:
                continue
            try:
                results.append(action(entry))
            except Exception as exc:
                if self._affects_every_item(exc):
                    raise
                self.logger.warning("Could not compare %s with what is on this computer: %s", path, short_error(exc))
                if isinstance(exc, (FileExistsError, NotADirectoryError, IsADirectoryError)):
                    # It is below a file, or has the wrong type. If iCloud has it, the next check adds it again.
                    self.state.remove_entry(path)
        return results

    def _recover_from_older_version(self, entry):
        """Go by what the mirror has where the entry says something else.

        Older versions could fail in the middle of a save by renaming, or of a
        rename. The new contents were then in the mirror, but not in the state.
        They could also take the new contents of a file for those iCloud has,
        when it was renamed and then saved. The size in the entry is iCloud's.
        """
        path = entry["path"]
        if not self.mirror.exists(path):
            return
        stats = self.mirror.stat_local(path)
        found = {"size": stats.st_size, "mtime": int(stats.st_mtime), "hydrated": True, "dirty": True}
        is_folder, was_folder = self.mirror.is_dir(path), self._is_directory_type(entry["type"])
        if is_folder and was_folder and not entry["tombstone"]:
            return
        if not is_folder and not entry["hydrated"]:
            if not entry["dirty"] and entry["mtime"] == found["mtime"]:
                return
            if not found["size"] or self.mirror.has_only_zeros(path):
                return
        if is_folder or was_folder:
            with self.state.transaction():
                if entry["dirty"] and all(below["tombstone"] for below in self.state._fetch_subtree(path)[1:]):
                    # It was deleted here, and this has taken its place.
                    self.state.mark_tombstone(path)
                    self.state.set_aside_deletes(path)
                else:
                    self.state.remove_entry(path)
                self.track_untracked(path)
        elif entry["tombstone"] or (entry["dirty"] and not entry["hydrated"]):
            self.state.upsert_entry({**entry, **found, "tombstone": False, "local_sha256": None})
        elif not entry["dirty"] and self._path_allowed(path) and not (
            entry["hydrated"] and entry["size"] == found["size"]
        ):
            # This may not be the version that the entry is for. Have the next
            # upload pass compare them, and keep both if they differ.
            self.state.upsert_entry({
                **entry, **found,
                "remote_etag": (entry["remote_etag"] or "").split("::")[0] + "::unknown",
                "remote_stamp": None,
                "local_sha256": None,
                "sent_sha256": self.mirror.file_sha256(path),
            })

    def _reconcile_entry(self, entry):
        """Bring the mirror in line with *entry*; return the type of what had to be made for that."""
        path = entry["path"]
        if entry["tombstone"]:
            return None
        if self._is_directory_type(entry["type"]):
            if self.mirror.is_dir(path):
                return None
            self.mirror.ensure_dir(path)
            return "folder"

        exists = self.mirror.exists(path)
        if not entry["remote_drivewsid"] and not (entry["hydrated"] and exists):
            self.logger.warning("Forgetting %s: neither iCloud nor this computer has its contents", path)
            if exists:
                self.mirror.remove_file(path)
            self.state.remove_entry(path)
            return None
        if exists:
            if entry["hydrated"]:
                self._check_downloaded_file(entry)
            return None
        self.mirror.materialize_placeholder(path, entry["size"], entry["mtime"])
        self.state.upsert_entry({**entry, "hydrated": is_empty_there(entry)})
        return "file"

    def _check_downloaded_file(self, entry):
        """Find out at the start whether a file was changed while nobody recorded that."""
        path = entry["path"]
        stats = self.mirror.stat_local(path)
        found = {"size": stats.st_size, "mtime": int(stats.st_mtime)}
        changed = any(entry[key] != value for key, value in found.items())
        known = entry["local_sha256"]
        if entry["dirty"]:
            if changed:
                found["local_sha256"] = None  # The upload computes it.
        elif changed or not known:
            # Only then, as reading every file would take minutes.
            found["local_sha256"] = self.mirror.file_sha256(path)
            if known and known != found["local_sha256"] and entry["remote_drivewsid"] and self._path_allowed(path):
                # A change that was cut short, for example by a crash, or a
                # damaged file: keep it, but not in place of what iCloud has.
                with self.state.lock:
                    self._resolve_conflict(entry)
                    self._materialize_remote_entry(entry)
                return
        # Each write is its own disk transaction, and nearly all files are unchanged.
        if any(entry[key] != value for key, value in found.items()):
            self.state.upsert_entry({**entry, **found})

    def _is_directory_type(self, node_type):
        return (node_type or "").lower() in DIRECTORY_NODE_TYPES

    def _needs_download(self, entry):
        return bool(
            entry
            and entry["type"] == "file"
            and not entry["tombstone"]
            and not (entry["hydrated"] and self.mirror.exists(entry["path"]))
        )

    def ensure_local_file(self, path):
        """Download the file at *path* if only a placeholder is here; raise if that can't be done."""
        if not self._needs_download(self.state.get_entry(path)):
            return
        if not self._path_allowed(path):
            raise PermissionError(errno.EACCES, "Not downloaded, as it is outside what is synced", path)

        with self._path_lock(path):
            # Once is enough unless the file changes on iCloud meanwhile.
            for _ in range(3):
                entry = self.state.get_entry(path)
                if not self._needs_download(entry):
                    return
                if not entry["remote_drivewsid"]:
                    raise RuntimeError("neither iCloud nor this computer has its contents")
                if time.monotonic() < self.no_downloads_until:
                    raise RuntimeError("iCloud has just refused to send files")
                try:
                    self._download(entry)
                except Exception as exc:
                    category = classify_icloud_error(exc)
                    if category in ("auth", "terms", "throttled"):
                        self.no_downloads_until = time.monotonic() + self.DOWNLOAD_REFUSED_SECONDS
                    if category != "other" or not self._find_replacement(entry):
                        raise
            if self._needs_download(self.state.get_entry(path)):
                raise RuntimeError("it keeps changing on iCloud while it is downloaded")

    def _find_replacement(self, entry):
        """Point the undownloaded file *entry* at the item that has taken its place on iCloud; return False if none has.

        Many apps on other devices save a file as a new one that replaces the
        old, which then can't be downloaded any more.
        """
        path, synced_path = entry["path"], entry["synced_path"]
        if not synced_path or not self.state.is_in_place(path, synced_path):
            return False  # Not sent yet: iCloud may have another file with this name.
        try:
            listed_at, files = self._look_up_folder(os.path.dirname(path))
        except Exception as exc:
            self.logger.debug("Could not look for a new version of %s: %s", path, exc)
            return False
        meta = files.get(os.path.basename(path))
        if meta is None or meta["type"] != "file" or meta["remote_drivewsid"] == entry["remote_drivewsid"]:
            return False
        with self.state.lock:
            current = self.state.get_entry(path)
            if (
                not current
                or not is_placeholder(current)
                or current["remote_drivewsid"] != entry["remote_drivewsid"]
                or current["synced_path"] != synced_path
            ):
                return True  # It was changed here or by a check meanwhile, so look at it again.
            if self.state.get_entry_by_remote_id(meta["remote_drivewsid"]):
                return False  # Another file here was renamed to this name: the next listing moves it.
            self._log_sync("hydrate-replaced", path=path, new_drivewsid=meta["remote_drivewsid"])
            self._retire_remote_id(entry["remote_drivewsid"], listed_at)
            self._note_listed(meta["remote_drivewsid"], listed_at)
            self._refresh_moved_placeholder(current, {**meta, "path": synced_path})
        return True

    def _look_up_folder(self, path):
        """Return when the folder at *path* was listed, and what was in it: {name: meta}.

        One listing does for all the files in it that a program opens one after the other.
        """
        looked_at, listed_at, found = self.folder_lookups.get(path, (None, None, None))
        if looked_at is None or time.monotonic() - looked_at >= self.DOWNLOAD_REFUSED_SECONDS:
            listed_at, found = time.time(), {}

            def note(children):
                found.update((child.name, self._node_to_meta(child, path.rstrip("/") + "/" + child.name)) for child in children)
                return next(iter(children), None)

            if len(self.folder_lookups) > 100:
                self.folder_lookups.clear()
            self._refresh_child_meta(path, "", find=note)
            self.folder_lookups[path] = (time.monotonic(), listed_at, found)
        return listed_at, found

    @staticmethod
    def _contents(node, size):
        """Yield the contents that iCloud has of a file; *size* is None if iCloud didn't list any."""
        if size is not None and not int(size):
            # iCloud refuses to send nothing, and pyicloud asks for what iCloud only says of folders then.
            return
        try:
            response = node.open(stream=True)
        except Exception as exc:
            if size is None and _error_status_code(exc) == 400:
                return  # That is how it refuses to send nothing.
            raise
        with closing(response):
            # pyicloud reads the body itself for application/json responses
            # (to look for Apple error payloads), which drains response.raw.
            # iter_content() replays already-read content and decodes gzip.
            yield from response.iter_content(IO_CHUNK_SIZE)

    def _download(self, entry):
        """Download the file *entry*, and keep that unless it was deleted, replaced or changed meanwhile."""
        path = entry["path"]
        self._log_sync(
            "hydrate-start",
            level=logging.INFO,
            path=path,
            drivewsid=entry.get("remote_drivewsid"),
            size=entry.get("size"),
        )
        self.logger.debug("Hydrating %s", path)
        with self._download_slot(path, entry.get("size")):
            self.logger.debug(
                "Hydrating file path=%s drivewsid=%s docwsid=%s zone=%s size=%s",
                path,
                entry.get("remote_drivewsid"),
                entry.get("remote_docwsid"),
                entry.get("remote_zone"),
                entry.get("size"),
            )
            request_started = time.monotonic()
            size = entry["size"] if entry["size"] or is_empty_there(entry) else None
            tmp_path = self.mirror.write_temporary(self._contents(self._node_from_entry(entry), size))
        try:
            size = os.path.getsize(tmp_path)
            checksum = sha256_file(tmp_path)
            if not is_empty_there(entry):
                self._note_api_ok(request_started, self.downloads_pause)
            with self.state.lock:
                current = self.state.get_entry(path)
                if not current or current["remote_drivewsid"] != entry["remote_drivewsid"]:
                    # It, or a folder it is in, may have been renamed.
                    current = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
                if not self._needs_download(current) or not self._same_contents(entry, current):
                    self._log_sync("hydrate-outdated", level=logging.INFO, path=path)
                    return
                path = current["path"]
                self.mirror.install(tmp_path, path, current["mtime"])
                self.state.mark_hydrated(path, checksum, size)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        expected_size = current["size"]
        if size != expected_size:
            self.logger.warning("Hydrated %s with %s bytes, remote reports %s", path, size, expected_size)
        if not size:
            self.empty_downloads[current["remote_drivewsid"]] = contents_version(current["remote_etag"])
        self._log_sync("hydrate-complete", level=logging.INFO, path=path, source="remote", size=size)

    def revalidate_file(self, path):
        """Re-check one hydrated file against iCloud before it is served.

        If the remote copy changed, the new version is downloaded (atomically
        replacing the local file) before returning. Returns True if the file
        was refreshed, False otherwise. Never raises: on any failure the
        existing local copy keeps being served and the regular metadata crawl
        picks the change up later.
        """
        if not self.revalidate_on_open or self.is_shutdown:
            return False
        if not self._path_allowed(path):
            return False
        if self.auth_expired_since is not None or self.requests_pause.is_on():
            # Every request would fail the same way.
            return False
        entry = self.state.get_entry(path)
        if (
            not entry
            or entry["type"] != "file"
            or entry["tombstone"]
            or entry["dirty"]
            or not entry["hydrated"]
            or not entry["remote_drivewsid"]
        ):
            return False

        def listed_recently():
            age = time.time() - self.listed_at.get(entry["remote_drivewsid"], 0)
            # If it is listed under another name, something else may have this one.
            return 0 <= age < self.revalidate_ttl_seconds and self.state.is_in_place(path, entry["synced_path"])

        now = time.monotonic()
        # If another program is writing to it, the rest would end up in the new version.
        if now < self.revalidate_paused_until or path in self._being_written() or listed_recently():
            return False
        with self.revalidate_lock:
            last = self.revalidated_at.get(path)
            if last is not None and now - last < self.revalidate_ttl_seconds:
                return False
            self.revalidated_at[path] = now

        parent_path = os.path.dirname(path) or "/"
        name = os.path.basename(path)
        request_started = time.monotonic()
        listed_at = time.time()

        def find(children):
            # Other files in the folder that this shows to be current don't each need such a check.
            known = {entry["remote_drivewsid"]: entry for entry in self.state.list_children(parent_path)}
            for child in children:
                meta = self._node_to_meta(child, parent_path.rstrip("/") + "/" + child.name)
                if self._is_unchanged_file(meta, known.get(meta["remote_drivewsid"])):
                    self._note_listed(meta["remote_drivewsid"], listed_at)
            return next((child for child in children if child.name == name), None)

        def check():
            # The check of another file in the folder may have been waiting before this one.
            return None if listed_recently() else self._refresh_child_meta(parent_path, name, find=find)

        try:
            future = self.revalidate_executor.submit(check)
            meta = future.result(timeout=self.revalidate_timeout_seconds)
        except KeyError:
            # Gone (or renamed) remotely; the next metadata crawl handles that.
            self._log_sync("revalidate-missing", level=logging.INFO, path=path)
            return False
        except Exception as exc:
            category = self._note_api_error(exc, "revalidate", path)
            if isinstance(exc, FuturesTimeoutError):
                future.cancel()
            if isinstance(exc, FuturesTimeoutError) or category in ("network", "server"):
                self._pause_revalidation()
            self._log_sync(
                "revalidate-failed",
                level=logging.DEBUG if category in ("auth", "terms") else logging.WARNING,
                path=path,
                error=str(exc) or type(exc).__name__,
            )
            return False
        if meta is None:
            return False
        self._note_api_ok(request_started)

        with self.state.lock:
            fresh = self.state.get_entry(path)
            if not fresh or fresh["dirty"] or not fresh["hydrated"] or not self.mirror.exists(path):
                return False
            if path in self._being_written():
                return False
            if meta["type"] != "file":
                return False
            # Apps that "safe save" (e.g. Microsoft Word, many editors) write a
            # new document and swap it into place, so iCloud reports a new item
            # id at the same path. Treat that as a content change.
            replaced = fresh["remote_drivewsid"] != meta["remote_drivewsid"]
            if replaced and self.state.get_entry_by_remote_id(meta["remote_drivewsid"]):
                return False  # Another file here was renamed to this name: the next listing moves it.
            if replaced:
                self._log_sync(
                    "revalidate-replaced",
                    level=logging.INFO,
                    path=path,
                    old_drivewsid=fresh["remote_drivewsid"],
                    new_drivewsid=meta["remote_drivewsid"],
                )
                self._retire_remote_id(fresh["remote_drivewsid"])
            changed = (
                replaced
                or self._remote_file_changed(fresh, meta)
            )
            if not changed:
                self._log_sync("revalidate-fresh", level=logging.DEBUG, path=path)
                return False
            self._log_sync(
                "revalidate-stale",
                level=logging.INFO,
                path=path,
                old_etag=fresh["remote_etag"],
                new_etag=meta["remote_etag"],
            )
            self._note_listed(meta["remote_drivewsid"], listed_at)
            old_version = self._file_version(path)
            # Point the entry at the new remote version but leave the old bytes
            # on disk; ensure_local_file replaces them atomically on success.
            self.state.upsert_entry(
                {
                    **meta,
                    "path": path,
                    "hydrated": False,
                    "dirty": False,
                    "tombstone": False,
                    "local_sha256": None,
                    # A crawl already running can't know the new item id, and
                    # must not take that for a remote deletion.
                    "last_synced_at": int(time.time()) if replaced else fresh.get("last_synced_at"),
                    "synced_path": self._beside(fresh["synced_path"] or path, name),
                }
            )

        try:
            # Runs on the FUSE thread; the status file reports it as a refresh.
            with icloud_status.cause("revalidate"):
                self.ensure_local_file(path)
        except Exception as exc:
            if classify_icloud_error(exc) == "network":
                self._pause_revalidation()
            with self.state.lock:
                current = self.state.get_entry(path)
                if (
                    current
                    and not current["dirty"]
                    and not current["hydrated"]
                    and self.mirror.exists(path)
                    and self._file_version(path) == old_version
                ):
                    # Roll back so the previous local copy keeps being served.
                    self.state.upsert_entry(dict(fresh))
            self._log_sync("revalidate-download-failed", level=logging.WARNING, path=path, error=str(exc) or type(exc).__name__)
            return False
        self._log_sync("revalidate-refreshed", level=logging.INFO, path=path)
        return True

    def _pause_revalidation(self):
        self.revalidate_paused_until = time.monotonic() + self.REVALIDATE_PAUSE_SECONDS

    def _crawl_remote_snapshot(self, result=None):
        """Return {drivewsid: meta} for every remote entry the crawl could list.

        If *result* is a dict it is filled with a summary of the crawl. Its
        "complete" key is False when a folder below the root could not be
        listed: entries missing from such a snapshot may still exist remotely.
        Raises RemoteCrawlError if the root cannot be read or listed, and
        CrawlAborted if the engine stops during the crawl.
        """
        # Used for one folder at a time, but a listing that hangs keeps its worker.
        crawl_executor = ThreadPoolExecutor(max_workers=32, thread_name_prefix="icloud-crawl")
        batch_executor = ThreadPoolExecutor(
            max_workers=self.CRAWL_PARALLEL_REQUESTS, thread_name_prefix="icloud-crawl-batch"
        )
        try:
            return self._crawl_folders(crawl_executor, result, batch_executor)
        finally:
            # Don't wait: a listing that timed out may still be running.
            for pool in (crawl_executor, batch_executor):
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    pool.shutdown(wait=False)

    def _list_folders(self, nodes):
        """List several folders in one request.

        Returns {drivewsid: children} for the folders iCloud answered for; a
        folder it could not list is left out. Raises if the request failed.
        """
        return self._folder_children(self._request_folders(nodes))

    def _folder_children(self, answers):
        return {
            remote_id: [DriveNode(self.drive, item) for item in data["items"]]
            for remote_id, data in answers.items()
            if data.get("drivewsid") == remote_id and isinstance(data.get("items"), list)
        }

    @staticmethod
    def _answer_says_gone(data):
        """Return True if iCloud's answer for a folder says it was deleted."""
        return data.get("parentId") == TRASH_PARENT_ID or data.get("status") == "ID_INVALID"

    def _request_folders(self, nodes):
        """Ask iCloud about several folders at once; return {drivewsid: its answer}."""
        payload = []
        for node in nodes:
            item = {"drivewsid": node.data["drivewsid"], "partialData": False}
            if node.data.get("shareID"):
                item["shareID"] = node.data["shareID"]
            payload.append(item)
        drive = self.drive

        def request():
            response = drive.session.post(
                drive.service_root + "/retrieveItemDetailsInFolders",
                params=drive.params,
                json=payload,
                allow_redirects=False,
                timeout=self.CRAWL_FOLDER_TIMEOUT_SECONDS,
            )
            drive._raise_if_error(response)
            return response

        try:
            response = request()
        except PyiCloudAPIResponseException as exc:
            if _error_status_code(exc) not in (429, 503) or self.stop_event.wait(self.THROTTLED_RETRY_SECONDS):
                raise
            response = request()
        data = response.json()
        # Answers come in the order asked; one for an unknown id doesn't repeat it.
        if not isinstance(data, list) or len(data) != len(nodes):
            return {item["drivewsid"]: item for item in data if isinstance(item, dict) and item.get("drivewsid")}
        return {
            node.data["drivewsid"]: item for node, item in zip(nodes, data)
            if isinstance(item, dict) and item.get("drivewsid") in (None, node.data["drivewsid"])
        }

    def _list_ahead(self, batch_executor, queue, parallel):
        """List the next folders in *queue*, *parallel* batches at once.

        Returns ({drivewsid: (children, requested at)}, trouble), where trouble
        is the error if iCloud throttled a batch, True if one was too slow,
        and otherwise None. Folders missing from it,
        for whatever reason, are for the caller to list one at a time, which
        also decides how a failure is handled.
        """
        nodes = []
        for node, _path in queue:
            if len(nodes) >= parallel * self.FOLDERS_PER_REQUEST:
                break
            if isinstance(node, DriveNode):
                nodes.append(node)
        if len(nodes) < 2:
            return {}, None

        def request(batch):
            listed_at, started = time.time(), time.monotonic()
            children = self._list_folders(batch)
            self._note_api_ok(started)
            return {remote_id: (items, listed_at) for remote_id, items in children.items()}

        size = self.FOLDERS_PER_REQUEST
        futures = [
            batch_executor.submit(request, nodes[start:start + size]) for start in range(0, len(nodes), size)
        ]
        # The request has its own timeout, but that only limits each wait for data.
        deadline = time.monotonic() + self.CRAWL_FOLDER_TIMEOUT_SECONDS + 5
        while not all(future.done() for future in futures) and time.monotonic() < deadline:
            if self.stop_event.is_set():
                raise CrawlAborted("stopping")
            wait_for_futures(futures, timeout=0.5)
        ahead, trouble = {}, None
        for future in futures:
            if not future.done():
                trouble = trouble or True
                self.logger.warning("Timed out listing a batch of folders; listing them one at a time")
            elif future.exception() is not None:
                if classify_icloud_error(future.exception()) == "throttled":
                    trouble = future.exception()
                    continue
                self.logger.warning(
                    "Could not list a batch of folders (%s); listing them one at a time",
                    _error_summary(future.exception()),
                )
            else:
                ahead.update(future.result())
        return ahead, trouble

    def _list_ahead_gently(self, batch_executor, queue, parallel):
        """Like _list_ahead(), but stop the crawl if iCloud keeps throttling it.

        Returns the listings, how many folders were tried and how many
        batches to send at once from now on.
        """
        tried = min(len(queue), parallel * self.FOLDERS_PER_REQUEST)
        ahead, trouble = self._list_ahead(batch_executor, queue, parallel)
        if isinstance(trouble, Exception):
            self.logger.warning(
                "iCloud is throttling requests; pausing the crawl for %ss", self.THROTTLED_CRAWL_PAUSE_SECONDS
            )
            if self.stop_event.wait(self.THROTTLED_CRAWL_PAUSE_SECONDS):
                raise CrawlAborted("stopping")
            tried = min(len(queue), self.FOLDERS_PER_REQUEST)
            again, trouble = self._list_ahead(batch_executor, queue, 1)
            ahead.update(again)
            # A first crawl (empty cache) keeps going, one folder at a time.
            if isinstance(trouble, Exception) and self.has_persistent_cache():
                raise RemoteCrawlError(f"iCloud is throttling requests: {trouble}") from trouble
            parallel = 1
        return ahead, tried, 1 if trouble else parallel

    def _crawl_wants(self, path):
        """Return True if the crawl should list the folder at *path*.

        If sync_paths is set, only folders on the way to or inside one of them
        are listed, not the whole iCloud Drive.
        """
        if self.sync_paths is None or path == "/":
            return True
        path = path.rstrip("/")
        for sync_path in self.sync_paths:
            sync_path = sync_path.rstrip("/")
            if sync_path == path or sync_path.startswith(path + "/") or path.startswith(sync_path + "/"):
                return True
        return False

    def _crawl_folders(self, crawl_executor, result, batch_executor):
        self.logger.info("Starting remote metadata crawl")
        snapshot = {}
        queue = deque()
        try:
            root = self.drive.root
        except Exception as exc:
            raise RemoteCrawlError(f"Could not read the iCloud Drive root: {exc}") from exc
        queue.append((root, "/"))
        started_at = time.time()
        last_progress_log = started_at
        scanned_folders = 0
        failed_folders = []
        FOLDER_TIMEOUT = self.CRAWL_FOLDER_TIMEOUT_SECONDS
        ahead = {}
        # Folders at the front of the queue that a batch has already been tried for.
        tried_ahead = 0
        parallel = self.CRAWL_PARALLEL_REQUESTS

        while queue:
            if self.stop_event.is_set():
                raise CrawlAborted("stopping")
            if not tried_ahead:
                listed, tried_ahead, parallel = self._list_ahead_gently(batch_executor, queue, parallel)
                ahead.update(listed)
            tried_ahead -= 1
            node, path = queue.popleft()
            scanned_folders += 1
            listing_started = time.monotonic()
            listed_at = time.time()
            batched = ahead.pop(node.data["drivewsid"], None) if isinstance(node, DriveNode) else None
            try:
                if batched is not None:
                    children, listed_at = batched
                else:
                    future = crawl_executor.submit(node.get_children, True)
                    children = future.result(timeout=FOLDER_TIMEOUT)
            except (TimeoutError, FuturesTimeoutError) as exc:
                # Before Python 3.11, Future.result() raises
                # concurrent.futures.TimeoutError, not the builtin TimeoutError.
                if path == "/":
                    raise RemoteCrawlError(
                        f"Timed out listing the iCloud Drive root after {FOLDER_TIMEOUT}s"
                    ) from exc
                failed_folders.append(path)
                icloud_status.note_error("enumerate", path, "stalled", exc)
                self.logger.warning(
                    "Timed out enumerating %s after %ss — skipping folder", path, FOLDER_TIMEOUT
                )
                continue
            except Exception as exc:
                category = self._note_api_error(exc, "enumerate", path)
                if path == "/":
                    raise RemoteCrawlError(f"Could not list the iCloud Drive root: {exc}") from exc
                if category in ("auth", "terms", "environment") and self.has_persistent_cache():
                    # Every remaining listing would fail the same way. Abort so
                    # nothing from this partial crawl is applied. A first crawl
                    # (empty cache) has nothing to protect and keeps going:
                    # an error escaping start() would stop the driver.
                    raise
                failed_folders.append(path)
                self.logger.error("Failed to enumerate %s: %s", path, exc)
                continue
            if batched is None:
                self._note_api_ok(listing_started)

            for child in children:
                child_path = "/" + child.name if path == "/" else path.rstrip("/") + "/" + child.name
                if is_desktop_trash_path(child_path):
                    # Local-only desktop trash; never mirrored from iCloud.
                    continue
                meta = self._node_to_meta(child, child_path)
                meta["listed_at"] = listed_at
                snapshot[meta["remote_drivewsid"]] = meta
                if self._is_directory_type(meta["type"]) and self._crawl_wants(child_path):
                    queue.append((child, child_path))

            self._crawl_progress(scanned_folders, len(snapshot))
            now = time.time()
            if scanned_folders == 1 or scanned_folders % 25 == 0 or now - last_progress_log >= 5:
                self.logger.info(
                    "Remote metadata crawl progress: %s folders scanned, %s entries discovered, %s folders queued",
                    scanned_folders,
                    len(snapshot),
                    len(queue),
                )
                last_progress_log = now

        if result is not None:
            result.update(
                complete=not failed_folders,
                folders=scanned_folders,
                folders_failed=len(failed_folders),
                entries=len(snapshot),
            )
        if failed_folders:
            named = ", ".join(failed_folders[:3])
            if len(failed_folders) > 3:
                named += " and %s more" % (len(failed_folders) - 3)
            self.logger.warning(
                "Remote metadata crawl incomplete: %s of %s folders could not be listed: %s (%s entries in %.1fs)",
                len(failed_folders),
                scanned_folders,
                named,
                len(snapshot),
                time.time() - started_at,
            )
        else:
            self.logger.info(
                "Remote metadata crawl complete: %s entries across %s folders in %.1fs",
                len(snapshot),
                scanned_folders,
                time.time() - started_at,
            )
        return snapshot

    def _retire_remote_id(self, remote_drivewsid, when=None):
        """Note that a remote item id is gone, for a listing that may have seen it before."""
        if remote_drivewsid:
            with self.retired_lock:
                self.retired_remote_ids[remote_drivewsid] = time.time() if when is None else when

    def _note_listed(self, remote_drivewsid, listed_at):
        with self.retired_lock:
            if not self._is_since(listed_at, self.listed_at.get(remote_drivewsid)):
                self.listed_at[remote_drivewsid] = listed_at

    @staticmethod
    def _is_since(start, when, or_equal=True):
        """Say whether *when* is *start* or later. A time in the future is from before the clock was corrected."""
        return when is not None and (start < when or (or_equal and start == when)) and when <= time.time()

    def _forget_old_listings(self, crawl_started_at):
        """Drop what no listing still to be applied can be older than."""
        oldest = crawl_started_at - self.LISTING_MEMORY_SECONDS
        with self.retired_lock:
            for known in (self.retired_remote_ids, self.listed_at):
                for remote_id in [remote_id for remote_id, when in known.items() if when < oldest]:
                    del known[remote_id]

    @contextmanager
    def _syncing(self, path, remote_drivewsid=None):
        sent = {"path": path, "remote_drivewsid": remote_drivewsid}
        with self.state.lock:
            self.state.sending.append(sent)
        self.syncing_paths.add(path)
        try:
            yield sent
        finally:
            self.syncing_paths.discard(path)
            with self.state.lock:
                self.state.sending = [other for other in self.state.sending if other is not sent]

    def _stale_listing_reason(self, meta, existing, skipped_dirs, crawl_started_at):
        """Say why a crawl's *meta* is older than what is already known, or return None.

        A crawl can take hours. An upload replaces the remote item, so a listing
        from before it names an item that no longer exists; applying it would
        swap the good local copy for a placeholder that can't be downloaded.
        """
        moving = existing is None or existing["path"] != meta["path"]
        if any(sent["remote_drivewsid"] == meta["remote_drivewsid"] for sent in list(self.state.sending)):
            return "being-synced"
        if self._is_busy(meta["path"], moving) or (moving and existing and self._is_busy(existing["path"], moving)):
            return "being-synced-or-written"
        uploaded = existing or self.state.get_entry(meta["path"])
        if (
            uploaded
            and uploaded["dirty"]
            and self._entry_allowed_to_sync(uploaded, warn=False)
            # Another device may have renamed or moved it since.
            and (existing or meta["path"] == (uploaded["synced_path"] or uploaded["path"]))
            # What is new here has an id that isn't known yet.
            and (uploaded["remote_drivewsid"] or self.state.get_entry_by_remote_id(meta["remote_drivewsid"]) is None)
            and (
                uploaded["sent_sha256"]
                or (
                    not uploaded["remote_drivewsid"]
                    and uploaded["type"] == meta["type"] == "file"
                    and uploaded["size"] == meta["size"]
                )
            )
        ):
            # An upload failed, or so it seemed, or the same file is new here
            # too. The next upload pass compares them.
            return "maybe-uploaded-here"
        if crawl_started_at is None:
            return None
        # The request for this listing may have been sent long after the crawl
        # began. Its paths are still built from folders listed earlier, so the
        # checks on paths below compare with the start of the crawl.
        listed_at = meta.get("listed_at") or crawl_started_at
        with self.retired_lock:
            retired_at = self.retired_remote_ids.get(meta["remote_drivewsid"])
            newest = self.listed_at.get(meta["remote_drivewsid"])
        if self._is_since(listed_at, retired_at):
            return "replaced-or-deleted"
        if self._is_since(listed_at, newest, or_equal=False):
            return "listed-later"

        def synced_since(entry):
            return self._is_since(crawl_started_at, entry.get("last_synced_at"))

        if existing is None or (existing["path"] != meta["path"] and not existing["dirty"]):
            # It is about to be put at that path.
            folder = self.state.get_entry(os.path.dirname(meta["path"]))
            if os.path.dirname(meta["path"]) != "/" and (not folder or folder["tombstone"]):
                return "parent-moved"  # Or deleted, and then this goes with it.
            if existing and meta["path"].startswith(existing["path"] + "/"):
                # The folder that it is in now is still inside it here, and has to move out first.
                return "parent-moved"
            occupant = self.state.get_entry(meta["path"])
            if occupant and occupant["remote_drivewsid"] and (
                self._is_since(listed_at, self.listed_at.get(occupant["remote_drivewsid"]), or_equal=False)
                or (not occupant["dirty"] and synced_since(occupant))
            ):
                return "path-synced"

        def in_skipped_dir():
            parent = os.path.dirname(meta["path"])
            while parent != "/" and parent not in skipped_dirs:
                parent = os.path.dirname(parent)
            if parent == "/":
                return False
            # One that is to be deleted doesn't go before what was moved out of it here.
            folder = existing["dirty"] and not existing["tombstone"] and self.state.get_entry_by_synced_path(parent)
            return not folder or not folder["tombstone"]

        def is_to_be_sent(entry):
            """Say whether *entry* or a folder it is in has changes."""
            while entry and not entry["dirty"]:
                entry = self.state.get_entry(entry["parent_path"])
            return entry is not None

        if existing is not None:
            if existing["synced_path"] != meta["path"] and in_skipped_dir():
                # It is known to be elsewhere, and the folder listed here has been moved too.
                return "parent-moved"
            if not existing["dirty"] and existing["path"] != meta["path"] and synced_since(existing):
                return "moved"
            if (
                existing["path"] != meta["path"]
                and existing["synced_path"] == meta["path"]
                and (
                    self._is_directory_type(existing["type"])
                    or (
                        not existing["dirty"]
                        and os.path.basename(existing["path"]) == os.path.basename(meta["path"])
                    )
                )
                and is_to_be_sent(existing)
            ):
                # It, or a folder it is in, was moved here, and that has yet to
                # be sent. A file with changes of its own can be a conflict, and
                # one without that has another name on iCloud got it there.
                return "moved-here"
            return None
        parent = os.path.dirname(meta["path"])
        while parent and parent != "/":
            if parent in skipped_dirs:
                return "parent-moved-or-deleted"
            above = self.state.get_entry(parent)
            if above and above["tombstone"]:
                # Deleted here, and that delete has yet to be sent.
                return "parent-deleted-here"
            parent = os.path.dirname(parent)
        return None

    def _apply_remote_snapshot(self, snapshot, crawl_started_at=None, crawl=None):
        """Apply a snapshot from _crawl_remote_snapshot() to the local cache.

        *crawl* is the summary that crawl filled in. Remote deletions are
        applied only if it says the crawl was complete (or is not given).
        Listings made out of date by a sync since *crawl_started_at* are
        skipped; the next crawl sees the current state.

        Returns what changed: counts of entries added, changed, removed and
        detached (kept without their remote identity) and conflicts, plus
        "samples", the names of up to three of them. "failed" counts the items
        that could not be applied, which are noted in *crawl* too.
        """
        with self.apply_lock:
            applied = self._apply_listed(snapshot, crawl_started_at)
        complete = crawl is None or crawl.get("complete", True)
        # This sends requests, so not while holding the lock. The deletions
        # below look at each entry again.
        moved = self._folders_moved_meanwhile(snapshot) if complete else ()
        with self.apply_lock:
            self._apply_crawl_deletions(set(snapshot), applied, crawl_started_at, crawl, moved)
        if crawl is not None and applied["failed"]:
            crawl["items_failed"] = applied["failed"]
        if crawl_started_at is not None:
            self._forget_old_listings(crawl_started_at)
        return applied

    @staticmethod
    def _count_applied(applied, kind, path):
        applied[kind] += 1
        if len(applied["samples"]) < 3:
            applied["samples"].append(os.path.basename(path))

    def _apply_listed(self, snapshot, crawl_started_at):
        """Add and update the entries in *snapshot*. The caller holds apply_lock."""
        applied = {
            "added": 0, "changed": 0, "removed": 0, "detached": 0, "conflicts": 0, "failed": 0, "samples": [],
        }

        skipped_dirs = set()
        for meta in snapshot.values():
            try:
                if self._is_unchanged_file(meta, self.state.get_entry_by_remote_id(meta["remote_drivewsid"])):
                    # Nearly all are, and programs shouldn't have to wait for those.
                    if meta.get("listed_at"):
                        self._note_listed(meta["remote_drivewsid"], meta["listed_at"])
                    continue
                # Programs change files between two items, but not during one.
                with self.state.lock:
                    self._apply_item(meta, snapshot, skipped_dirs, crawl_started_at, applied)
                if meta["remote_drivewsid"] in self.not_applied:
                    icloud_status.note("apply-complete", {"path": self.not_applied[meta["remote_drivewsid"]][0]})
            except Exception as exc:
                if self._affects_every_item(exc):
                    raise
                # Such as a name that is too long for the disk here. Being in
                # the snapshot, it isn't taken for deleted.
                applied["failed"] += 1
                if self._is_directory_type(meta["type"]):
                    skipped_dirs.add(meta["path"])
                self._note_not_applied(meta, exc)
                icloud_status.note_error("apply", meta["path"], "other", getattr(exc, "strerror", None) or exc)
        return applied

    @staticmethod
    def _affects_every_item(exc):
        """Say whether an error from changing one item here would come up for the others too."""
        if isinstance(exc, OSError):
            return exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.EMFILE, errno.ENFILE)
        return isinstance(exc, sqlite3.Error) and not isinstance(exc, sqlite3.IntegrityError)

    def _note_not_applied(self, meta, exc):
        """Log that an item can't be brought up to date here, as a warning only once for each version of it."""
        version = (meta["path"], meta["remote_etag"])
        known = self.not_applied.get(meta["remote_drivewsid"]) == version
        self.not_applied[meta["remote_drivewsid"]] = version
        self.logger.log(
            logging.DEBUG if known else logging.WARNING,
            "Could not bring %s up to date with iCloud: %s",
            meta["path"],
            short_error(exc),
        )

    def _is_unchanged_file(self, meta, entry):
        return (
            entry is not None
            and meta["type"] == "file"
            and bool(entry["hydrated"])
            and self._already_recorded(entry, meta)
            and not self._remote_file_changed(entry, meta)
        )

    def _apply_item(self, meta, snapshot, skipped_dirs, crawl_started_at, applied):
        """Add or update the entry of one item. The caller holds state.lock."""
        is_folder = self._is_directory_type(meta["type"])
        existing = self.state.get_entry_by_remote_id(meta["remote_drivewsid"])
        stale = self._stale_listing_reason(meta, existing, skipped_dirs, crawl_started_at)
        if stale == "parent-moved" and is_folder and existing and self._undo_opposite_move(existing, meta):
            stale = self._stale_listing_reason(meta, existing, skipped_dirs, crawl_started_at)
        if stale:
            # What is in a folder still at that path is judged by itself.
            if is_folder and (existing is None or existing["path"] != meta["path"]):
                skipped_dirs.add(meta["path"])
            self._log_sync(
                "remote-stale-skipped",
                level=logging.DEBUG if stale == "listed-later" else logging.INFO,
                path=meta["path"],
                reason=stale,
            )
            return
        if meta.get("listed_at"):
            self._note_listed(meta["remote_drivewsid"], meta["listed_at"])
        if existing and existing["dirty"] and self._was_moved_there(existing, meta):
            # By this computer, if iCloud's answer got lost.
            self.state.note_remote_moved(existing["path"], existing["synced_path"], meta["path"])
            self.state.set_remote_version(meta)
            existing = self.state.get_entry(existing["path"])
        moved_there = False  # Only that: its changes here are still to be sent.
        if existing and existing["dirty"] and self._entry_conflicts(existing, meta):
            was_folder = self._is_directory_type(existing["type"])
            is_file = not is_folder and not was_folder
            # What is in a folder has changes of its own.
            unchanged_there = (is_file and self._same_contents(existing, meta)) or (
                is_folder and was_folder and not existing["tombstone"]
            )
            if unchanged_there or (is_file and not existing["tombstone"] and self._is_unchanged_here(existing)):
                in_place = self.state.is_in_place(existing["path"], existing["synced_path"] or existing["path"])
                if existing["synced_path"] == meta["path"] or not in_place or existing["tombstone"]:
                    # A name or folder that it got here is the one to keep, and so is a delete.
                    if unchanged_there:
                        if is_folder:
                            skipped_dirs.add(meta["path"])
                        self.state.note_remote_moved(existing["path"], existing["synced_path"], meta["path"])
                        self.state.set_remote_version(meta)
                    else:
                        self._refresh_moved_placeholder({**existing, "dirty": not in_place}, meta)
                        self._count_applied(applied, "changed", meta["path"])
                    return
                # It was moved on iCloud, but not here.
                if self._stale_listing_reason(meta, {**existing, "dirty": 0}, skipped_dirs, crawl_started_at):
                    return
                moved_there = unchanged_there
                if not unchanged_there:
                    existing["dirty"] = 0  # It was only touched.
                    self.state.upsert_entry(existing)
            else:
                # What is in a folder that was deleted here doesn't come back.
                unwanted = self._stale_listing_reason(meta, None, skipped_dirs, crawl_started_at)
                if not existing["tombstone"]:
                    applied["conflicts"] += self._resolve_conflict(existing)
                elif not unwanted:
                    self.state.remove_entry(existing["path"])
                if unwanted:
                    return
                existing = None

        if existing and existing["dirty"] and not moved_there:
            return
        if existing and not is_folder and not existing["dirty"] and self._is_overwritten(existing, meta):
            applied["conflicts"] += self._resolve_conflict(existing)
            existing = None

        if existing is None or existing["path"] != meta["path"]:
            occupant = self.state.get_entry(meta["path"])
            if occupant is None:
                occupant = self._track_in_the_way(meta, is_new=existing is None)
            if occupant and occupant["tombstone"]:
                self.state.set_aside_deletes(meta["path"])
            elif occupant:
                applied["conflicts"] += self._make_way(occupant, meta, snapshot)
                if existing:
                    # It may have been in there.
                    existing = self.state.get_entry_by_remote_id(meta["remote_drivewsid"])
                    if existing and existing["dirty"] and not moved_there:
                        return

        if existing and moved_there:
            if existing["path"] != meta["path"]:
                self._log_sync("remote-rename", path=existing["path"], target_path=meta["path"], entry_type=meta["type"])
                self._rename_like_icloud(existing["path"], meta["path"])
                self._count_applied(applied, "changed", meta["path"])
            self.state.set_remote_version(meta)
        elif existing is None:
            self._materialize_remote_entry(meta)
            self._count_applied(applied, "added", meta["path"])
        elif self._refresh_clean_entry(existing, meta):
            self._count_applied(applied, "changed", meta["path"])

    def _undo_opposite_move(self, folder, meta):
        """Undo the move of another folder into *folder* if iCloud has *folder* in that one; say whether there was one.

        Another device moved it there, so iCloud would refuse the move that was
        made here for good. The caller holds state.lock.
        """
        above = os.path.dirname(meta["path"])
        while above != "/":
            moved = self.state.get_entry_by_synced_path(above)
            parent = os.path.dirname(above)
            if (
                moved
                and moved["dirty"]
                and not moved["tombstone"]
                and moved["path"].startswith(folder["path"] + "/")
                and not self.state.get_entry(above)
                and not self.mirror.exists(above)
                and self.mirror.is_dir(parent)
            ):
                self.logger.warning(
                    "Moving %s back to %s, as another device has moved %s into it", moved["path"], above, folder["path"]
                )
                self._rename_like_icloud(moved["path"], above)
                return True
            above = parent
        return False

    @staticmethod
    def _is_unchanged_here(entry):
        """Say whether a file has the contents that iCloud had when it was last seen there (see SyncState)."""
        return is_placeholder(entry) or bool(entry["local_sha256"] and not entry["sent_sha256"])

    def _make_way(self, occupant, meta, snapshot):
        """Free the path of *occupant* for *meta*, another item that iCloud has there now.

        Returns whether that made a conflict copy. The caller holds state.lock.
        """
        path = occupant["path"]
        is_new = self.state.get_entry_by_remote_id(meta["remote_drivewsid"]) is None
        new_folder = is_new and self._is_directory_type(meta["type"]) and self._is_directory_type(occupant["type"])
        if new_folder and not occupant["remote_drivewsid"]:
            return False  # Created here too, maybe even the same one: it stands for both.
        is_folder = self._is_directory_type(occupant["type"])
        latest = snapshot.get(occupant["remote_drivewsid"], meta)
        moved = latest["path"] != path
        only_moved = moved and not is_folder and self._same_contents(occupant, latest)
        if occupant["dirty"] and not only_moved:
            return self._resolve_conflict(occupant)
        if is_folder or occupant["dirty"]:
            if new_folder and not moved:
                return False  # Deleted and created again: the new folder takes over what is in it.
            # It gets another name until its own listing moves it on, or until
            # it is known to be deleted. What is new in it is kept like that.
            aside = self._conflict_path(path)
            self._log_sync("remote-rename", path=path, target_path=aside, entry_type=occupant["type"])
            self._rename_like_icloud(path, aside)
            return False
        # A file without changes: if iCloud still has it elsewhere, it is added there.
        self.state.remove_entry(path)
        self.mirror.remove_tree(path)
        return False

    @contextmanager
    def renamed(self, oldpath, newpath):
        """Rename what the mirror has at *oldpath*, if anything, while the block changes the state to match.

        If the block fails, neither is changed. If the program is killed in
        between, the next start undoes the rename.
        """
        with self.state.lock:
            moved = False
            self.state.begin_rename(oldpath, newpath)
            try:
                if self.mirror.exists(oldpath):
                    self.mirror.rename_path(oldpath, newpath)
                    moved = True
                with self.state.transaction():
                    yield
                    self.state.end_rename()
            except Exception:
                if moved:
                    self.mirror.rename_path(newpath, oldpath)
                self.state.end_rename()
                raise

    def _undo_unfinished_renames(self):
        for oldpath, newpath in self.state.unfinished_renames():
            if self.mirror.exists(newpath) and not self.mirror.exists(oldpath):
                self.logger.warning("Renaming %s back to %s, as that was cut short", newpath, oldpath)
                self.mirror.rename_path(newpath, oldpath)
        self.state.end_rename()

    def _rename_like_icloud(self, oldpath, newpath):
        with self.renamed(oldpath, newpath):
            self.state.rename_tree(oldpath, newpath, root_dirty=False, update_synced=True)

    def _crawl_looks_for(self, entry):
        """Say whether a crawl lists the folder that iCloud has *entry* in."""
        return self._crawl_wants(os.path.dirname(entry["synced_path"] or entry["path"]))

    def _folders_moved_meanwhile(self, remote_ids):
        """Return where the folders were that a complete crawl did not find, but that iCloud still has.

        One that is moved during a crawl can be in neither folder's listing.
        The next crawl finds it. If that doesn't either, it was moved to where
        crawls don't look (see _crawl_wants()), and counts as gone.
        """
        missing = {
            entry["synced_path"] or entry["path"]: entry
            for entry in self.state.list_entries()
            if self._is_directory_type(entry["type"])
            and entry["remote_drivewsid"]
            and entry["remote_drivewsid"] not in remote_ids
            and not is_desktop_trash_path(entry["path"])
            and self._crawl_looks_for(entry)
        }
        # What is in a missing folder went with that.
        unsure = [entry for path, entry in missing.items() if os.path.dirname(path) not in missing]
        moved = {}
        for start in range(0, len(unsure), self.FOLDERS_PER_REQUEST):
            if self.stop_event.is_set():
                raise CrawlAborted("stopping")
            nodes = [self._node_from_entry(entry) for entry in unsure[start:start + self.FOLDERS_PER_REQUEST]]
            answers = self._request_folders(nodes)
            for entry in unsure[start:start + self.FOLDERS_PER_REQUEST]:
                remote_id = entry["remote_drivewsid"]
                if not self._answer_says_gone(answers.get(remote_id, {})):
                    moved[remote_id] = entry["synced_path"] or entry["path"]
        seen_before, self.folders_not_found = self.folders_not_found, set(moved)
        return [path for remote_id, path in moved.items() if remote_id not in seen_before]

    def _apply_crawl_deletions(self, remote_ids, applied, crawl_started_at, crawl, moved=()):
        """Remove what a complete crawl did not find, except in the folders *moved*. The caller holds apply_lock."""
        if crawl is not None and not crawl.get("complete", True):
            # Anything under a folder that could not be listed is missing from
            # the snapshot but may still exist remotely. Only a complete crawl
            # can show that an entry was deleted.
            self.logger.warning(
                "Remote crawl incomplete (%s of %s folders could not be listed); "
                "skipping remote deletions until a complete crawl",
                crawl.get("folders_failed"),
                crawl.get("folders"),
            )
            return

        for entry in self.state.list_entries():
            remote_id = entry["remote_drivewsid"]
            if not remote_id or remote_id in remote_ids:
                continue
            with self.state.lock:
                # It may have been edited, renamed or removed since this loop began.
                entry = self.state.get_entry_by_remote_id(remote_id)
                if entry is None or is_desktop_trash_path(entry["path"]):
                    continue
                if self._is_syncing(entry["path"]) or not self._crawl_looks_for(entry):
                    continue
                place = (entry["synced_path"] or entry["path"]) + "/"
                if any(place.startswith(folder + "/") for folder in moved):
                    continue
                synced_at = entry.get("last_synced_at")
                if crawl_started_at is not None and self._is_since(crawl_started_at, synced_at):
                    self.logger.info(
                        "Keeping %s because it synced during the remote crawl",
                        entry["path"],
                    )
                    continue
                if crawl_started_at is not None and self._is_since(crawl_started_at, self.listed_at.get(remote_id)):
                    # Added by a folder refresh after the crawl had listed that folder.
                    continue
                if entry["dirty"]:
                    if entry["tombstone"]:
                        # Deleted here too, so there is nothing to upload. Clearing
                        # its remote identity would turn it into a new item instead.
                        self.logger.info("Deleted both locally and remotely: %s", entry["path"])
                        self.state.finish_delete(entry, with_contents=False)
                        continue
                    if is_placeholder(entry) and self._forget_placeholder(entry):
                        self._count_applied(applied, "removed", entry["path"])
                        continue
                is_folder = self._is_directory_type(entry["type"])
                has_unsent = is_folder and self._has_unsent(entry["path"], crawl_started_at)
                if entry["dirty"]:
                    self.logger.warning(
                        "Remote deleted dirty path %s; keeping local copy for upload",
                        entry["path"],
                        extra={"icloud_event": "remote-detach", "icloud_fields": {"path": entry["path"]}},
                    )
                    self.state.clear_remote_identity(entry["path"])
                    applied["detached"] += 1
                    continue
                if has_unsent:
                    # Removing the folder would delete those changes with it. Keep
                    # it without its remote identity, so the upload pass creates it
                    # again. This loop handles the entries inside it one by one.
                    self.logger.warning(
                        "Remote deleted folder %s, which contains local changes that have not been uploaded; "
                        "keeping it so they can be uploaded",
                        entry["path"],
                        extra={"icloud_event": "remote-detach", "icloud_fields": {"path": entry["path"]}},
                    )
                    self.state.clear_remote_identity(entry["path"])
                    applied["detached"] += 1
                    continue
                self.logger.info(
                    "Removing clean path deleted remotely: %s",
                    entry["path"],
                    extra={"icloud_event": "remote-remove", "icloud_fields": {"path": entry["path"]}},
                )
                self.mirror.remove_tree(entry["path"])
                self.state.remove_subtree(entry["path"])
                self._count_applied(applied, "removed", entry["path"])

    def _materialize_remote_entry(self, meta):
        local_path = meta["path"]
        self._log_sync(
            "remote-materialize",
            path=local_path,
            entry_type=meta["type"],
            drivewsid=meta.get("remote_drivewsid"),
            size=meta.get("size"),
        )
        is_folder = self._is_directory_type(meta["type"])
        if is_folder:
            self.mirror.ensure_dir(local_path)
        hydrated = is_folder or is_empty_there(meta)
        self.state.upsert_entry(
            {
                **meta,
                "hydrated": hydrated,
                "dirty": False,
                "tombstone": False,
                "local_sha256": None,
                "synced_path": local_path,
            }
        )
        if not is_folder:
            # After that is recorded, or a crash in between would leave zeros that count as contents.
            try:
                self.mirror.materialize_placeholder(local_path, meta["size"], meta["mtime"])
            except Exception:
                self.state.remove_entry(local_path)
                raise
        if not hydrated and self.warmup_mode == "background":
            self._schedule_download(local_path)

    def _remote_file_changed(self, entry, meta):
        """Return True if *meta* describes another version of a file than *entry*."""
        if not self._same_contents(entry, meta):
            return True
        if entry["size"] or is_empty_there(meta) or not (meta["size"] or is_empty_there(entry)):
            return False
        # Older versions left empty files where there was something to download.
        return self.empty_downloads.get(meta["remote_drivewsid"]) != contents_version(meta["remote_etag"])

    @staticmethod
    def _already_recorded(entry, meta):
        """Return True if writing *meta* to the clean *entry* would change nothing.

        Each write is its own disk transaction, and a crawl brings every item
        in the drive, nearly all of them unchanged.
        """
        if entry is None or entry["dirty"] or entry["tombstone"] or entry["synced_path"] != meta["path"]:
            return False
        ignored = {"listed_at"}
        if entry["hydrated"]:
            # Those in the mirror are recorded. For folders, iCloud has neither.
            ignored |= {"size", "mtime"}
        return all(entry.get(key) == value for key, value in meta.items() if key not in ignored)

    def _refresh_clean_entry(self, entry, meta):
        """Bring a clean entry up to date with *meta*; return True if it was renamed or changed.

        The caller holds state.lock and has made way for a new name.
        """
        oldpath = entry["path"]
        newpath = meta["path"]
        renamed = oldpath != newpath
        should_replace = not self._is_directory_type(meta["type"]) and self._remote_file_changed(entry, meta)
        if renamed:
            self._log_sync("remote-rename", path=oldpath, target_path=newpath, entry_type=meta["type"])
            self._rename_like_icloud(oldpath, newpath)
            entry = self.state.get_entry(newpath)

        if self._is_directory_type(meta["type"]):
            self.mirror.ensure_dir(newpath)
            if self._already_recorded(entry, meta):
                return renamed
            self.state.upsert_entry(
                {
                    **meta,
                    "hydrated": True,
                    "dirty": False,
                    "tombstone": False,
                    "local_sha256": entry.get("local_sha256") if entry else None,
                    "last_synced_at": entry.get("last_synced_at") if entry else None,
                    "synced_path": newpath,
                }
            )
            return renamed

        hydrated = bool(entry and entry["hydrated"] and not should_replace)
        if should_replace:
            self._log_sync(
                "remote-update",
                path=newpath,
                old_etag=entry.get("remote_etag") if entry else None,
                new_etag=meta.get("remote_etag"),
                size=meta.get("size"),
            )
            hydrated = is_empty_there(meta)
        # With warmup_mode: lazy, a file is only downloaded when it is first opened.
        wanted = self.warmup_mode == "background" or bool(entry and entry["hydrated"])
        if not should_replace and self._already_recorded(entry, meta):
            if not hydrated and wanted:
                self._schedule_download(newpath)
            return renamed
        kept = entry if hydrated and not should_replace else meta
        self.state.upsert_entry(
            {
                **meta,
                "size": kept["size"],
                "mtime": kept["mtime"],
                "hydrated": hydrated,
                "dirty": False,
                "tombstone": False,
                "local_sha256": kept.get("local_sha256"),
                "last_synced_at": entry.get("last_synced_at") if entry else None,
                "synced_path": newpath,
            }
        )
        if should_replace:
            # After that is recorded, or a crash in between would leave zeros that count as contents.
            self.mirror.materialize_placeholder(newpath, meta["size"], meta["mtime"])
        if not hydrated and wanted:
            self._schedule_download(newpath)
        return renamed or should_replace

    def _forget_placeholder(self, entry):
        """Remove a file that was never downloaded; return False if it isn't just a placeholder any more."""
        with self.state.lock:
            current = self.state.get_entry(entry["path"])
            if (
                not current
                or not is_placeholder(current)
                or current["remote_drivewsid"] != entry["remote_drivewsid"]
            ):
                return False
            self.mirror.remove_tree(entry["path"])
            self.state.remove_entry(entry["path"])
        self.logger.warning("Removing %s, which was never downloaded: there are no contents to keep", entry["path"])
        return True

    def _refresh_moved_placeholder(self, entry, meta):
        """Bring a file that was only renamed or touched here up to date with *meta*, a new version.

        A name or folder that it got here is still to be sent. The caller holds
        state.lock.
        """
        path = entry["path"]
        self.state.upsert_entry(
            {
                **entry,
                **meta,
                "path": path,
                "parent_path": entry["parent_path"],
                "synced_path": meta["path"],
                "hydrated": is_empty_there(meta),
                "local_sha256": None,
            }
        )
        self.mirror.materialize_placeholder(path, meta["size"], meta["mtime"])
        if not is_empty_there(meta) and (entry["hydrated"] or self.warmup_mode == "background"):
            self._schedule_download(path)

    def _resolve_conflict(self, entry):
        """Keep the local version of *entry*, with what is in it, under another name.

        Returns False if there is none, because it was never downloaded. The
        caller holds state.lock.
        """
        for child in filter(is_placeholder, self.state._fetch_subtree(entry["path"])):
            # One that was moved here is still wanted here, and stays the same iCloud item.
            if not child["remote_drivewsid"] or self.state.is_in_place(child["path"], child["synced_path"]):
                self._forget_placeholder(child)
        if not self.state.get_entry(entry["path"]):
            return False
        if self.conflict_mode != "copy":
            self.logger.warning("Unsupported conflict mode %s; falling back to copy", self.conflict_mode)
        conflict_path = self._conflict_path(entry["path"])
        self.logger.warning(
            "Conflict on %s; preserving local version as %s",
            entry["path"],
            conflict_path,
            extra={"icloud_event": "conflict", "icloud_fields": {"path": entry["path"], "target_path": conflict_path}},
        )
        with self.renamed(entry["path"], conflict_path):
            self.state.detach_subtree_as_conflict(entry["path"], conflict_path)
            for child in self.state._fetch_subtree(conflict_path):
                self.state.queue_op("conflict-copy", child["path"])
        return True

    def _schedule_all_unhydrated(self):
        paths = self.state.list_unhydrated_paths()
        total = len(paths)
        with self.hydration_progress_lock:
            self.hydration_total = total
            self.hydration_completed = 0
        if total:
            self.logger.info("Background cache warmup scheduled for %s files", total)
        else:
            self.logger.info("Background cache warmup skipped; all files already hydrated")
        for path in paths:
            self._schedule_download(path)

    def _schedule_download(self, path):
        self._schedule_download_with_delay(path, 0)

    def _schedule_download_with_delay(self, path, delay_seconds):
        if not self._path_allowed(path):
            return
        if self.stop_event.is_set() or self.is_shutdown:
            return

        with self.downloads_lock:
            if path in self.scheduled_downloads:
                return
            self.scheduled_downloads.add(path)

        self._log_sync(
            "download-scheduled",
            level=logging.DEBUG if delay_seconds <= 0 else logging.INFO,
            path=path,
            delay_seconds=delay_seconds,
        )

        if delay_seconds <= 0:
            try:
                self.executor.submit(self._download_job, path)
            except RuntimeError:
                with self.downloads_lock:
                    self.scheduled_downloads.discard(path)
            return

        timer = threading.Timer(delay_seconds, self._submit_retry_download, args=(path,))
        timer.daemon = True
        with self.downloads_lock:
            self.download_retry_timers[path] = timer
        timer.start()

    def _submit_retry_download(self, path):
        with self.downloads_lock:
            self.download_retry_timers.pop(path, None)
        if self.stop_event.is_set() or self.is_shutdown:
            with self.downloads_lock:
                self.scheduled_downloads.discard(path)
            return
        try:
            self.executor.submit(self._download_job, path)
        except RuntimeError:
            with self.downloads_lock:
                self.scheduled_downloads.discard(path)

    def _retry_delay_for_attempt(self, attempt):
        return min(300, 5 * (2 ** max(0, attempt - 1)))

    def _note_api_error(self, exc, op, path=None, is_download=False):
        """Classify a failed iCloud request and record session-wide problems.

        Returns the classify_icloud_error() category. Never raises: it runs in
        except blocks on the sync threads and on FUSE threads.
        """
        try:
            category = classify_icloud_error(exc)
            icloud_status.note_error(op, path, category, exc)
            where = op if path is None else "%s %s" % (op, path)
            if category in ("auth", "terms"):
                self.drive_renew_at = 0
                with self.api_state_lock:
                    newly_expired = self.auth_expired_since is None
                    if newly_expired:
                        self.auth_expired_since = time.time()
                        self.auth_expired_since_mono = time.monotonic()
                if newly_expired:
                    if category == "terms":
                        advice = SIGN_IN_ADVICE["terms_required"]
                    else:
                        advice = "Run './icloudctl reauth'."
                    self.logger.warning(
                        "iCloud session expired (%s during %s): downloads and uploads are paused "
                        "until it is valid again. %s",
                        _error_summary(exc),
                        where,
                        advice,
                    )
            elif category == "throttled":
                pause = self.downloads_pause if is_download else self.requests_pause
                with self.api_state_lock:
                    newly_throttled = not pause.is_on()
                    if newly_throttled:
                        pause.seconds = min(
                            max(pause.seconds * 2, self.THROTTLED_PAUSE_SECONDS), self.THROTTLED_PAUSE_LIMIT_SECONDS
                        )
                        pause.until = time.monotonic() + pause.seconds
                if newly_throttled:
                    self.logger.warning(
                        "iCloud asks for fewer requests (%s during %s): %s are paused for %s s",
                        _error_summary(exc),
                        where,
                        "background downloads" if is_download else "uploads",
                        pause.seconds,
                    )
            elif category == "environment":
                summary = _error_summary(exc)
                with self.api_state_lock:
                    newly_broken = self.environment_error is None
                    if newly_broken:
                        self.environment_error = summary
                if newly_broken:
                    self.logger.warning(
                        "iCloud requests are failing because this program's files changed while it "
                        "was running (%s during %s). Restart the service with './icloudctl restart'; "
                        "if the checkout was moved, run './icloudctl init' from its new location first.",
                        summary,
                        where,
                    )
            return category
        except Exception:
            return "other"

    def _note_api_ok(self, started_mono, pause=None):
        """Record a successful iCloud request that started at *started_mono*, of the kind that *pause* is for.

        Only a request that started after the session was marked expired clears
        the mark; one that was already in flight proves nothing. FUSE threads
        call this while holding a path lock, so warmup resumes on its own thread.
        """
        pause = pause or self.requests_pause
        with self.api_state_lock:
            self.last_api_ok_at = time.time()
            self.no_downloads_until = 0
            if started_mono >= pause.until:
                pause.seconds = 0
            expired_mono = self.auth_expired_since_mono
            if expired_mono is None or started_mono <= expired_mono:
                return
            self.auth_expired_since = None
            self.auth_expired_since_mono = None
        self.logger.info("iCloud session is valid again")
        if self.warmup_mode == "background" and not self.stop_event.is_set():
            try:
                threading.Thread(
                    target=self._schedule_all_unhydrated,
                    name="icloud-warmup-resume",
                    daemon=True,
                ).start()
            except Exception as exc:
                # Don't turn the request that just succeeded into a failure.
                self.logger.error("Could not resume background cache warmup: %s", exc)

    def _download_job(self, path):
        retry_delay = None
        paused = False
        try:
            while self.downloads_pause.is_on():
                # The other downloads wait for this worker.
                if self.stop_event.wait(self.downloads_pause.until - time.monotonic()):
                    return
            if self.auth_expired_since is not None:
                # Not counted as an attempt. The path is scheduled again by the
                # warmup resume in _note_api_ok(), by the next refresh, or at
                # the next start. With auto_sync off no refresh runs on a timer,
                # so only an open that downloads a file or 'icloudctl sync' can
                # show that the session works again.
                paused = True
                self._log_sync("download-paused", level=logging.DEBUG, path=path)
                return
            self.ensure_local_file(path)
            with self.downloads_lock:
                self.download_retry_attempts.pop(path, None)
            self._log_sync("download-complete", level=logging.INFO, path=path)
            with self.hydration_progress_lock:
                self.hydration_completed += 1
                completed = self.hydration_completed
                total = self.hydration_total
            if total and (completed == 1 or completed == total or completed % 25 == 0):
                self.logger.info(
                    "Background cache warmup progress: %s/%s files hydrated",
                    completed,
                    total,
                )
        except Exception as exc:
            if self._note_api_error(exc, "download", path, is_download=True) in ("auth", "terms"):
                # _note_api_error() already logged the one warning for this expiry.
                paused = True
                self.logger.debug(
                    "Warmup download blocked by expired iCloud authentication for %s: %s",
                    path,
                    exc,
                )
                with self.downloads_lock:
                    self.download_retry_attempts.pop(path, None)
                return
            with self.downloads_lock:
                attempt = self.download_retry_attempts.get(path, 0) + 1
                self.download_retry_attempts[path] = attempt
            # If it was throttled, others go first after the pause: it may be the only one that always is.
            retry_delay = max(
                self._retry_delay_for_attempt(attempt), math.ceil(self.downloads_pause.until - time.monotonic())
            )
            self.logger.error(
                "Warmup download failed for %s (attempt %s): %s; retrying in %ss",
                path,
                attempt,
                exc,
                retry_delay,
            )
        finally:
            with self.downloads_lock:
                self.scheduled_downloads.discard(path)
                self.download_retry_timers.pop(path, None)
            if retry_delay is not None:
                self._schedule_download_with_delay(path, retry_delay)
            elif paused and self.auth_expired_since is None:
                # The session came back while this job was stopping. Warmup's
                # resume may have skipped the path as still scheduled.
                self._schedule_download(path)

    def _upload_loop(self):
        while not self.stop_event.wait(self.upload_interval_seconds):
            try:
                with self.upload_lock:
                    self.sync_dirty_entries()
            except Exception as exc:
                self._note_api_error(exc, "upload")
                self.logger.error("Upload loop failed: %s", exc)

    def request_remote_refresh(self):
        self._log_sync("refresh-requested")
        self.refresh_now_event.set()

    def _run_remote_refresh(self, reason, crawl=None):
        """Crawl iCloud and apply what changed.

        Returns False if that failed, was stopped or could not list every
        folder. If *crawl* is a dict, it is filled with the crawl's summary
        (see _crawl_remote_snapshot()).
        """
        if not self.crawl_lock.acquire(blocking=False):
            self._log_sync("refresh-waiting", reason=reason)
            self.crawl_lock.acquire()
        try:
            self._log_sync("refresh-start", reason=reason)
            crawl_started_at = int(time.time())
            crawl = {} if crawl is None else crawl
            with self._tracking_crawl(reason, crawl) as tracked:
                snapshot = self._crawl_remote_snapshot(result=crawl)
                tracked["applied"] = self._apply_remote_snapshot(
                    snapshot, crawl_started_at=crawl_started_at, crawl=crawl
                )
            self._log_sync(
                "refresh-complete",
                reason=reason,
                complete=crawl.get("complete"),
                folders_failed=crawl.get("folders_failed"),
                items_failed=crawl.get("items_failed"),
            )
            self.refresh_interval_factor = 1
            # An incomplete crawl applied what it found but skipped deletions.
            return crawl.get("complete", True)
        except CrawlAborted as exc:
            self.logger.info("Remote refresh stopped (%s): %s", reason, exc)
            return False
        except Exception as exc:
            if self._note_api_error(exc, "refresh") == "throttled":
                self.refresh_interval_factor = min(
                    self.refresh_interval_factor * 2, self.THROTTLED_MAX_INTERVAL_FACTOR
                )
            self.logger.error("Remote refresh failed (%s): %s", reason, exc)
            return False
        finally:
            self.crawl_lock.release()

    def run_manual_sync(self):
        """Upload pending local changes, then check iCloud for changes.

        This is "Sync Now" (SIGUSR1, sent by 'icloudctl sync' and
        'icloudctl refresh'), and it runs whatever auto_sync is set to. An
        upload pass or crawl already in progress is waited for, not
        overlapped. Returns the result for the sync_done marker.
        """
        self._log_sync("sync-start")
        for failed in list(self.failed_uploads.values()):  # The user may have solved what kept them from being sent.
            failed.update(failures=0, until=0)
        self.requests_pause.until = 0
        error = None
        was_expired = self.auth_expired_since is not None
        uploads_remaining = self._manual_upload_pass()
        if isinstance(uploads_remaining, str):
            error, uploads_remaining = uploads_remaining, self._count_pending_uploads()
        crawl = {}
        # Also False when some folders could not be listed: what is in them
        # was not checked.
        refresh_ok = self._run_remote_refresh("manual", crawl=crawl)
        resumed = was_expired and self.auth_expired_since is None
        if (resumed or self.folders_found_deleted) and uploads_remaining and error is None:
            # The upload pass was paused by the expired session, and this
            # refresh found it valid again, or it waited for this check of a
            # deleted folder: upload now rather than report a failure that a
            # second Sync Now would not have.
            uploads_remaining = self._manual_upload_pass()
            if isinstance(uploads_remaining, str):
                error, uploads_remaining = uploads_remaining, self._count_pending_uploads()
        files_being_written = sum(self._is_unfinished(entry["path"]) for entry in self.state.list_dirty_entries())
        folders_failed = crawl.get("folders_failed") or 0
        ok = refresh_ok and uploads_remaining == 0 and error is None
        advice = None
        if not ok and self.auth_expired_since is not None:
            error = error or "iCloud session expired"
            advice = SIGN_IN_ADVICE["reauth_required"]
        self._log_sync(
            "sync-complete",
            level=logging.INFO if ok else logging.WARNING,
            ok=ok,
            refresh_ok=refresh_ok,
            uploads_remaining=uploads_remaining,
            files_being_written=files_being_written or None,
            folders_failed=folders_failed,
            error=error,
        )
        result = {
            "ok": ok,
            "refresh_ok": refresh_ok,
            "uploads_remaining": uploads_remaining,
            "folders_failed": folders_failed,
            "error": error,
        }
        if files_being_written:
            result["files_being_written"] = files_being_written
        if advice:
            result["advice"] = advice
        return result

    def _manual_upload_pass(self):
        """Run one upload pass; return the pending count, or an error string."""
        with self.upload_lock:
            try:
                self.sync_dirty_entries()
            except Exception as exc:
                self._note_api_error(exc, "upload")
                self.logger.error("Uploading local changes failed: %s", exc)
                return "uploading local changes failed: %s" % short_error(exc)
            return self._count_pending_uploads()

    def _count_pending_uploads(self):
        """Count the dirty entries that the uploader would try to sync."""
        return sum(
            1 for entry in self.state.list_dirty_entries()
            if self._entry_allowed_to_sync(entry, warn=False)
        )

    def _refresh_loop(self):
        immediate = self.has_persistent_cache()
        if immediate:
            self.logger.info("Starting background remote refresh from persistent cache")
            self._run_remote_refresh("startup")
        while not self.stop_event.is_set():
            manual = self.refresh_now_event.wait(
                self.remote_refresh_interval_seconds * self.refresh_interval_factor
            )
            self.refresh_now_event.clear()
            if self.stop_event.is_set():
                break
            self._run_remote_refresh("manual" if manual else "scheduled")

    def note_folder_opened(self, path):
        """Have the folder at *path* re-listed soon. Runs on FUSE threads: never waits for iCloud."""
        if not self.revalidate_on_open or not self.auto_sync or self.is_shutdown:
            return
        if self.auth_expired_since is not None or is_desktop_trash_path(path) or not self._crawl_wants(path):
            return
        now = time.monotonic()
        with self.folders_lock:
            self.active_folders.pop(path, None)
            self.active_folders[path] = now  # Last in the dict: most recently opened.
            while len(self.active_folders) > self.ACTIVE_FOLDER_LIMIT:
                del self.active_folders[next(iter(self.active_folders))]
            last = self.folder_listed_at.get(path)
            if last is not None and now - last < min(self.FOLDER_FRESH_SECONDS, self.revalidate_ttl_seconds):
                return
            if now < self.folder_checks_paused_until or path in self.folders_checking:
                return
            if path in self.opened_folders or len(self.opened_folders) >= self.OPENED_FOLDER_LIMIT:
                return
            self.opened_folders[path] = now
        self.folder_opened_event.set()

    def wait_for_folder_check(self, path):
        """Wait briefly for a check of the folder at *path* that is due or running.

        Runs on FUSE threads. If iCloud doesn't answer in time, the caller
        lists what is known and the check goes on in the background.
        """
        with self.folders_checked:
            def pending():
                return path in self.opened_folders or path in self.folders_checking

            now = time.monotonic()
            while self.folder_waits and now - self.folder_waits[0] >= self.FOLDER_WAITS_WINDOW_SECONDS:
                self.folder_waits.popleft()
            if (
                not pending()
                or self.is_shutdown
                or self.auth_expired_since is not None
                or now < self.folder_no_wait_until
                or len(self.folder_waits) >= self.FOLDER_WAITS_LIMIT
            ):
                return
            self.folder_waits.append(now)
            if not self.folders_checked.wait_for(lambda: not pending(), self.FOLDER_WAIT_SECONDS):
                self.folder_no_wait_until = time.monotonic() + self.FOLDER_SLOW_SECONDS

    def _take_opened_folders(self):
        """Return up to one request's worth of folders that wait for a check after being opened."""
        now = time.monotonic()
        with self.folders_lock:
            if now < self.folder_checks_paused_until:
                return []
            due = list(self.opened_folders)[:self.FOLDERS_PER_REQUEST]
            if due:
                self.folder_check = {
                    "path": due[-1], "count": len(due), "state": "checking", "at": time.time(),
                }
            for path in due:
                del self.opened_folders[path]
                self.folder_listed_at[path] = now
            self.folders_checking.update(due)
        return due

    def _take_active_folders(self):
        """Return up to one request's worth of active folders that are due for another check."""
        now = time.monotonic()
        with self.folders_lock:
            self.active_folders = {
                path: opened for path, opened in self.active_folders.items()
                if now - opened < self.ACTIVE_FOLDER_SECONDS
            }
            self.folder_listed_at = {
                path: listed for path, listed in self.folder_listed_at.items()
                if now - listed < max(self.ACTIVE_FOLDER_INTERVAL_SECONDS, self.revalidate_ttl_seconds)
            }
            if now < self.folder_checks_paused_until:
                return []
            return [
                path for path in reversed(self.active_folders)
                if path not in self.folder_listed_at and path not in self.opened_folders
            ][:self.FOLDERS_PER_REQUEST]

    def _folders_done(self, paths, seconds):
        """Wake the opens that wait for *paths*, whose check took this many *seconds*."""
        with self.folders_checked:
            if seconds < self.FOLDER_QUICK_SECONDS:
                # Only just too slow, such as for many new files: opens may wait again.
                self.folder_no_wait_until = 0
            self.folders_checking.difference_update(paths)
            self.folders_checked.notify_all()

    def _opened_folders_loop(self):
        while not self.stop_event.is_set():
            self.folder_opened_event.wait(10)
            self.folder_opened_event.clear()
            # Opening one folder often opens others: ask for them together.
            if self.stop_event.wait(0.1):
                return
            while not self.stop_event.is_set() and self.auth_expired_since is None:
                paths = self._take_opened_folders()
                if not paths:
                    break
                started = time.monotonic()
                try:
                    ok = self._check_folders(paths)
                    self._end_folder_check("checked" if ok else "failed")
                finally:
                    self._folders_done(paths, time.monotonic() - started)
                if not ok:
                    break

    def _active_folders_loop(self):
        """Re-list active folders now and then.

        On its own thread: iCloud takes longer the more folders a request has,
        and somebody may be waiting for one they just opened.
        """
        while not self.stop_event.wait(self.ACTIVE_FOLDER_POLL_SECONDS):
            if self.auth_expired_since is not None:
                continue
            paths = self._take_active_folders()
            if not paths:
                continue
            started = time.monotonic()
            self._check_folders(paths)
            # Noted afterwards, so that opening one of them meanwhile checks it by itself.
            with self.folders_lock:
                for path in paths:
                    self.folder_listed_at[path] = max(started, self.folder_listed_at.get(path, 0))

    def _check_folders(self, paths):
        """Run _refresh_folders(); return False if it failed. Pauses the checks if iCloud throttled it."""
        try:
            self._refresh_folders(paths)
            return True
        except Exception as exc:
            if self._note_api_error(exc, "folder-refresh") == "throttled":
                with self.folders_lock:
                    self.folder_checks_paused_until = time.monotonic() + self.THROTTLED_FOLDER_PAUSE_SECONDS
                    self.opened_folders.clear()
            self.logger.warning("Could not refresh opened folders: %s", _error_summary(exc))
            return False

    def _end_folder_check(self, state):
        check = self.folder_check
        if check and check["state"] == "checking":
            self.folder_check = dict(check, state=state, at=time.time())

    def _synced_folder(self, path):
        """Return the entry of a folder that is in sync, or None.

        While a folder above it waits to be renamed or moved on iCloud, a
        listing of it can't be compared with the entries here.
        """
        entry = self.state.get_entry(path)
        if (
            not entry
            or entry["dirty"]
            or entry["tombstone"]
            or not entry["remote_drivewsid"]
            or not self._is_directory_type(entry["type"])
            or entry["synced_path"] not in (None, path)
        ):
            return None
        return entry

    def _folder_to_refresh(self, path):
        """Return the remote node of a folder that is in sync, or None."""
        if path == "/":
            return DriveNode(self.drive, {"drivewsid": ROOT_DRIVEWSID})
        entry = self._synced_folder(path)
        return self._node_from_entry(entry) if entry else None

    def _refresh_folders(self, paths):
        """List the folders at *paths* in one request and apply what changed in each.

        Folders that are missing from their parent's listing may have been
        moved or deleted, so a second request asks about those.
        """
        nodes = {path: self._folder_to_refresh(path) for path in paths}
        nodes = {path: node for path, node in nodes.items() if node is not None}
        if not nodes:
            return
        listed_at, started = time.time(), time.monotonic()
        answers = self._request_folders(list(nodes.values()))
        self._note_api_ok(started)
        listed = self._folder_children(answers)
        unlisted, parents, gone, applied = [], set(), [], []
        for path, node in nodes.items():
            remote_id = node.data["drivewsid"]
            if path != "/" and self._answer_says_gone(answers.get(remote_id, {})):
                if answers[remote_id].get("parentId") == TRASH_PARENT_ID:
                    gone.append((path, remote_id))
                else:
                    # An unknown id: believe it only if the parent doesn't list the folder either.
                    parents.add(os.path.dirname(path) or "/")
            elif remote_id in listed:
                applied.append(self._apply_folder_listing(path, remote_id, listed[remote_id], listed_at))
        # Only now, as what left one of them may have been moved to another.
        for path, remote_id in gone:
            self._remove_gone_folder(path, remote_id, listed_at)
        for listing in applied:
            unlisted += self._remove_unlisted(*listing, listed_at)
        for start in range(0, len(unlisted), self.FOLDERS_PER_REQUEST):
            if self.stop_event.is_set():
                return
            nodes = {path: self._folder_to_refresh(path) for path in unlisted[start:start + self.FOLDERS_PER_REQUEST]}
            nodes = {path: node for path, node in nodes.items() if node is not None}
            if not nodes:
                continue
            listed_at = time.time()
            answers = self._request_folders(list(nodes.values()))
            for path, node in nodes.items():
                remote_id = node.data["drivewsid"]
                # One that was moved is left for the next full crawl.
                if self._answer_says_gone(answers.get(remote_id, {})):
                    self._remove_gone_folder(path, remote_id, listed_at)
        if parents - set(paths):
            self._refresh_folders(sorted(parents - set(paths)))

    def _remove_gone_folder(self, path, remote_id, listed_at):
        """Remove a folder that iCloud says was deleted, unless something in it still has to upload."""
        with self.apply_lock, self.state.lock:
            entry = self._synced_folder(path)
            if entry is None or entry["remote_drivewsid"] != remote_id:
                return
            inside = path.rstrip("/") + "/"
            if (
                self._has_unsent(path, int(listed_at))
                or any(busy == path or busy.startswith(inside) for busy in self._paths_being_sent())
                or self._is_since(int(listed_at), entry["last_synced_at"])
            ):
                # The next upload pass has a full crawl look, which keeps such a folder.
                return
            self.logger.info(
                "Removing clean path deleted remotely: %s",
                path,
                extra={"icloud_event": "remote-remove", "icloud_fields": {"path": path}},
            )
            # A crawl that listed the folder before must not bring it back.
            self._retire_remote_id(remote_id, listed_at)
            self.mirror.remove_tree(path)
            self.state.remove_subtree(path)
        self._log_sync("folder-refreshed", path=path, removed=1, samples=[os.path.basename(path)])

    def _apply_folder_listing(self, path, remote_id, children, listed_at):
        """Add and update what is in one folder's listing; return the arguments for _remove_unlisted()."""
        snapshot, applied = {}, None
        with self.apply_lock:
            if not self._is_still_at(path, remote_id):
                return path, remote_id, snapshot, applied
            for child in children:
                child_path = path.rstrip("/") + "/" + child.name
                if not is_desktop_trash_path(child_path):
                    meta = self._node_to_meta(child, child_path)
                    meta["listed_at"] = listed_at
                    snapshot[meta["remote_drivewsid"]] = meta
            applied = self._apply_listed(snapshot, int(listed_at))
        return path, remote_id, snapshot, applied

    def _is_still_at(self, path, remote_id):
        """Say whether a folder has not been moved, renamed or deleted since it was listed."""
        current = self._synced_folder(path)
        return path == "/" or (current is not None and current["remote_drivewsid"] == remote_id)

    def _remove_unlisted(self, path, remote_id, snapshot, applied, listed_at):
        """Remove the files that a folder's listing no longer has; return the paths of such folders."""
        unlisted = []
        with self.apply_lock:
            if applied is None or not self._is_still_at(path, remote_id):
                return unlisted
            for entry in self.state.list_children(path):
                if entry["remote_drivewsid"] in snapshot or is_desktop_trash_path(entry["path"]):
                    continue
                if entry["type"] == "file":
                    self._remove_unlisted_file(entry["path"], listed_at, applied)
                elif entry["remote_drivewsid"]:
                    unlisted.append(entry["path"])
        changes = {kind: applied[kind] for kind in ("added", "changed", "removed", "conflicts")}
        if any(changes.values()):
            self._log_sync("folder-refreshed", path=path, samples=applied["samples"], **changes)
        return unlisted

    def _remove_unlisted_file(self, path, listed_at, applied):
        """Remove a clean file that its folder's listing no longer has."""
        with self.state.lock:
            entry = self.state.get_entry(path)
            if (
                not entry
                or entry["dirty"]
                or entry["tombstone"]
                or not entry["remote_drivewsid"]
                or self._is_syncing(path)
                or self._is_since(int(listed_at), entry["last_synced_at"])
                or self._is_since(listed_at, self.listed_at.get(entry["remote_drivewsid"]))
            ):
                return
            self.logger.info(
                "Removing clean path deleted remotely: %s",
                path,
                extra={"icloud_event": "remote-remove", "icloud_fields": {"path": path}},
            )
            self._retire_remote_id(entry["remote_drivewsid"], listed_at)
            self.mirror.remove_tree(path)
            self.state.remove_subtree(path)
            self._count_applied(applied, "removed", path)

    def sync_dirty_entries(self):
        self.last_upload_scan_at = time.time()
        dirty_entries = [
            entry for entry in self.state.list_dirty_entries()
            if self._entry_allowed_to_sync(entry)
        ]
        if not dirty_entries and not self._unchecked_to_ask():
            return

        if self.auth_expired_since is not None or self.requests_pause.is_on():
            self._log_sync("dirty-scan-paused", level=logging.DEBUG, dirty_count=len(dirty_entries))
            return

        self.upload_pass += 1
        keys = {self._upload_key(entry) for entry in dirty_entries}
        self.failed_uploads = {key: failed for key, failed in self.failed_uploads.items() if key in keys}

        while True:
            ready = self._ready_to_send()
            if ready:
                self._log_sync("dirty-scan", dirty_count=len(ready))
            if not self._send_entries(self._without_deleted_folders(ready)):
                return
            # Only now those that stopped a pass before, with what had to wait for them.
            put_off = [failed for failed in self.failed_uploads.values() if failed["put_off"]]
            if not put_off:
                break
            # One at a time, the one that waited longest first: each may stop the pass again.
            min(put_off, key=lambda failed: failed["pass"])["put_off"] = False
        # One may have been deleted since, and then what was sent went to iCloud's trash too.
        self._without_deleted_folders([], ask_again=True)

    def _ready_to_send(self):
        """Return the changes that are to be sent now."""
        return [
            entry for entry in self.state.list_dirty_entries()
            if self._entry_allowed_to_sync(entry, warn=False)
            and not self._is_waiting(entry)
            and (entry["tombstone"] or not self._is_unfinished(entry["path"]))
        ]

    def _has_unsent(self, folder, since):
        """Say whether *folder*, which was deleted on iCloud, has something in it that only this computer has.

        That includes what was sent *since* then, or is yet to be checked: it
        may have gone to the deleted folder. The caller holds state.lock.
        """
        if since is not None:
            self.state.send_again(folder, since)
            self._send_unchecked_again(self.state.get_entry(folder))
        folders = [folder]
        while folders:
            current = folders.pop()
            for name in self.mirror.listdir(current) if self.mirror.is_dir(current) else []:
                path = current + "/" + name
                if self.mirror.is_dir(path):
                    folders.append(path)
                self.track_untracked(path)
        return self.state.has_unsynced_descendants(folder)

    def _note_sent(self, remote_drivewsid, replaced=False):
        """Note that something was added, changed or moved on iCloud, before that is recorded. The caller holds state.lock."""
        sent = self.sent_unchecked.setdefault(remote_drivewsid, {"since": int(time.time()), "ask_at": 0, "replaced": False})
        sent["replaced"] = sent["replaced"] or replaced

    def _unchecked_to_ask(self):
        """Return the ids of what was sent, but not checked since, if it is time for that."""
        now = time.monotonic()
        with self.state.lock:
            return [remote_id for remote_id, sent in self.sent_unchecked.items() if now >= sent["ask_at"]]

    def _entries_on_icloud(self, remote_ids):
        """Return the entries with these ids, but for those deleted here. The caller holds state.lock."""
        entries = [self.state.get_entry_by_remote_id(remote_id) for remote_id in remote_ids]
        return [entry for entry in entries if entry and not entry["tombstone"] and entry["synced_path"]]

    def _send_unchecked_again(self, folder):
        """Make what was sent to *folder* new, as that was deleted on iCloud. The caller holds state.lock."""
        place = (folder["synced_path"] or folder["path"]) + "/"
        for entry in self._entries_on_icloud(self.sent_unchecked):
            if entry["synced_path"].startswith(place):
                self.state.send_again(entry["path"], self.sent_unchecked[entry["remote_drivewsid"]]["since"])
                if not is_placeholder(entry):
                    self.state.clear_remote_identity(entry["path"])

    def _without_deleted_folders(self, entries, ask_again=False):
        """Return those of *entries* that aren't in a folder that was deleted on iCloud.

        iCloud accepts changes there, but nobody would see them. A full check
        is started instead: it finds what is elsewhere on iCloud by now, and has
        the folder created again for what is new in it, like what was sent to
        it since the last time this was called. A file that was deleted just
        before its new contents arrived is sent again as a new one.

        If iCloud can't say twice whether a folder was deleted, that doesn't
        keep anything from being sent. It is asked again later, with *ask_again*.
        """
        to_ask = self._unchecked_to_ask()
        with self.state.lock:
            sent = self._entries_on_icloud(to_ask)
            replaced = [entry for entry in sent if self.sent_unchecked[entry["remote_drivewsid"]]["replaced"]]
        deleted, unsure, gone = self._deleted_folders(
            [entry["path"] for entry in entries] + [entry["synced_path"] or "/" for entry in [*entries, *sent]],
            ask_again,
            replaced,
        )
        # One that was deleted when it was last asked about still is. After a
        # first failure, it is asked once more before anything is sent to it.
        deleted += [folder for folder in unsure if folder["remote_drivewsid"] in self.folders_found_deleted]
        held = [folder for folder in unsure if self.unanswered.get(folder["remote_drivewsid"], (2, 0))[0] < 2]
        # Only these say when to ask next: others in unanswered may be gone by now, and would never be asked about.
        ask_at = min(
            (self.unanswered[folder["remote_drivewsid"]][1] for folder in unsure if folder["remote_drivewsid"] in self.unanswered),
            default=time.monotonic() + self.UPLOAD_RETRY_SECONDS,
        )
        unsure = tuple((folder["synced_path"] or folder["path"]) + "/" for folder in unsure)
        with self.state.lock:
            for folder in deleted:
                self._send_unchecked_again(folder)
            for entry in self._entries_on_icloud(entry["remote_drivewsid"] for entry in gone):
                if not is_placeholder(entry):
                    self._retire_remote_id(entry["remote_drivewsid"])
                    self.state.clear_remote_identity(entry["path"])
            unchecked = {entry["remote_drivewsid"] for entry in sent if (entry["synced_path"] + "/").startswith(unsure)}
            for remote_id in to_ask:
                if remote_id not in unchecked:
                    del self.sent_unchecked[remote_id]
                elif ask_again:
                    self.sent_unchecked[remote_id]["ask_at"] = ask_at
        found = {folder["remote_drivewsid"] for folder in deleted}
        if found - self.folders_found_deleted:
            self.request_remote_refresh()
        if entries:
            self.folders_found_deleted = set()
        self.folders_found_deleted |= found

        def is_in(entry, folders):
            return entry["path"].startswith(tuple(folder["path"] + "/" for folder in folders)) or (
                entry["synced_path"] or ""
            ).startswith(tuple((folder["synced_path"] or folder["path"]) + "/" for folder in folders))

        left = []
        for entry in entries:
            if is_in(entry, deleted):
                if not entry["tombstone"]:  # Then it is deleted already.
                    self._note_upload_blocked(entry["path"], "folder-deleted")
            elif not is_in(entry, held):
                left.append(entry)
        return left

    def _deleted_folders(self, paths, ask_again, files):
        """Find the folders that *paths* are in, here or on iCloud, and look at those and at *files*.

        Returns the folders that are in iCloud's trash, the folders and files
        for which that isn't known (see _ask_if_deleted()), and the files that
        are in the trash.
        """
        places, folders = set(map(os.path.dirname, paths)), {}
        while places:
            places = places - {"/"}
            for place in places:
                for folder in (self.state.get_entry(place), self.state.get_entry_by_synced_path(place)):
                    if folder and folder["remote_drivewsid"]:
                        folders[folder["remote_drivewsid"]] = folder
            places = {os.path.dirname(place) for place in places}
        for remote_id in self.unanswered if ask_again else ():
            folder = self.state.get_entry_by_remote_id(remote_id)
            if folder and self._is_directory_type(folder["type"]):
                folders[remote_id] = folder
        _answers, in_trash, unsure = self._look_up(
            [self._node_from_entry(entry) for entry in [*folders.values(), *files]],
            lambda nodes: self._ask_if_deleted(nodes, ask_again),
        )
        return [
            [entry for entry in wanted if entry["remote_drivewsid"] in ids]
            for wanted, ids in (
                (folders.values(), in_trash), ([*folders.values(), *files], unsure), (files, in_trash),
            )
        ]

    def _look_up(self, nodes, ask):
        """Ask iCloud about *nodes* and all the folders above them, wherever they are by now, with *ask*.

        Returns {drivewsid: its answer}; the ids of those in iCloud's trash:
        only what was deleted itself says so, not what is in a deleted folder;
        and the ids for which that isn't known, as *ask* left one out.
        """
        answers, asked = {}, set()
        while nodes:
            asked.update(node.data["drivewsid"] for node in nodes)
            for start in range(0, len(nodes), self.FOLDERS_PER_REQUEST):
                answers.update(ask(nodes[start:start + self.FOLDERS_PER_REQUEST]))
            above = {data.get("parentId") for data in answers.values()} - {None, ROOT_DRIVEWSID, TRASH_PARENT_ID}
            known = {remote_id: self.state.get_entry_by_remote_id(remote_id) for remote_id in above - asked}
            nodes = [
                self._node_from_entry(folder) if folder else DriveNode(self.drive, {"drivewsid": remote_id})
                for remote_id, folder in known.items()
            ]

        def top(remote_id):
            seen = set()
            while remote_id in answers and remote_id not in seen:
                seen.add(remote_id)
                remote_id = answers[remote_id].get("parentId")
            return remote_id

        tops = {remote_id: top(remote_id) for remote_id in asked}
        return (
            answers,
            {remote_id for remote_id in asked if tops[remote_id] == TRASH_PARENT_ID},
            {remote_id for remote_id in asked if tops[remote_id] in asked - set(answers)},
        )

    def _ask(self, nodes):
        """Return iCloud's data of files and folders, without what is in them: {} for one that it doesn't know.

        One that was deleted has TRASH_PARENT_ID as its "parentId". What
        _request_folders() sends fails for all if one of them is a file.
        """
        drive = self.drive
        items = [{key: node.data[key] for key in ("drivewsid", "shareID") if node.data.get(key)} for node in nodes]
        if not items:
            return {}
        response = drive.session.post(
            drive.service_root + "/retrieveItemDetails",
            params=drive.params,
            json={"items": items},
            timeout=self.CRAWL_FOLDER_TIMEOUT_SECONDS,
        )
        drive._raise_if_error(response)
        answers = {item["drivewsid"]: {} for item in items}
        for item in response.json()["items"]:
            if item.get("drivewsid") in answers:
                answers[item["drivewsid"]] = item  # It may have no "type".
        return answers

    def _ask_folders(self, nodes):
        """Like _ask(), for folders only, with the request that also lists what is in them."""
        found = {}
        for remote_id, data in self._request_folders(nodes).items():
            if data.get("status") == "ID_INVALID":
                data = {"parentId": TRASH_PARENT_ID}
            elif not isinstance(data.get("items"), list):
                raise RuntimeError("iCloud doesn't list a folder (%s)" % data.get("status"))
            found[remote_id] = {key: value for key, value in data.items() if key not in ("items", "status")}
        return found

    def _find_listed(self, entry):
        """Return iCloud's data of *entry*, which _ask() got none of, from a listing: {} if that has none either.

        Only then it was deleted. Whether iCloud gives details of all that it
        lists isn't known, for example of what somebody else shares.
        """
        remote_id = entry["remote_drivewsid"]
        if self._is_directory_type(entry["type"]):
            return self._ask_folders([self._node_from_entry(entry)]).get(remote_id, {})
        place, folder = os.path.dirname(entry["synced_path"] or entry["path"]), {"remote_drivewsid": ROOT_DRIVEWSID}
        if place != "/":
            folder = self.state.get_entry_by_synced_path(place)
            if folder is None:
                return {}
        node = DriveNode(self.drive, {"drivewsid": folder["remote_drivewsid"], "shareID": folder.get("remote_shareid")})
        data = self._request_folders([node]).get(folder["remote_drivewsid"], {})
        if data.get("status") == "ID_INVALID":
            return {}
        if not isinstance(data.get("items"), list):
            raise RuntimeError("iCloud doesn't list its folder (%s)" % data.get("status"))
        return next((item for item in data["items"] if item.get("drivewsid") == remote_id), {})

    def _current_item(self, entry):
        """Return what iCloud has for *entry* now, as a DriveNode, or None if that was deleted.

        Raises if a folder that it is in was deleted: iCloud still accepts
        changes there, but nobody sees them. The next pass finds that too.
        """
        remote_id, place = entry["remote_drivewsid"], entry["synced_path"] or entry["path"]
        nodes = [self._node_from_entry(entry)]
        while place != "/":
            place = os.path.dirname(place)
            folder = self.state.get_entry_by_synced_path(place)
            if folder:
                nodes.append(self._node_from_entry(folder))

        def ask(nodes):
            doubtful = self.unanswered.keys() - {remote_id}
            others = [node for node in nodes if node.data["drivewsid"] not in doubtful]
            if len(others) < len(nodes):
                try:  # Most likely, only a single answer got lost.
                    answers = self._ask(nodes)
                except Exception as exc:
                    self.logger.debug("No answer about the folders of %s: %s", entry["path"], _error_summary(exc))
                else:
                    for node in nodes:
                        self.unanswered.pop(node.data["drivewsid"], None)
                    return answers
            try:
                return self._ask(others)
            except Exception as exc:
                if classify_icloud_error(exc) != "server":
                    raise
                # One without an answer makes the request for all fail.
                if len(others) > 1:
                    answers = {}
                    for node in others:
                        answers.update(ask([node]))
                    return answers
                if others[0].data["drivewsid"] != remote_id:
                    self._note_unanswered(others[0].data["drivewsid"], exc)
                return {}

        answers, in_trash, _unsure = self._look_up(nodes, ask)
        item = answers.get(remote_id) or self._find_listed(entry)
        if not item or item.get("parentId") == TRASH_PARENT_ID:
            return None
        if remote_id in in_trash or item.get("parentId") in in_trash:
            raise KeyError("its folder was deleted on iCloud")
        return DriveNode(self.drive, {**self._node_from_entry(entry).data, "size": None, **item})

    def _ask_if_deleted(self, nodes, ask_again):
        """Like _ask(), but leave out folders that iCloud gives no answer about, however it fails.

        One of them makes the request for all fail, so they are asked about one
        at a time then. Those without an answer are asked about once more, then
        only with *ask_again*, and after a longer wait each time. Raises if iCloud can't
        be reached at all, or refuses the session.
        """
        first = [node for node in nodes if node.data["drivewsid"] not in self.unanswered]
        waiting = [first] if first else []
        for node in nodes:
            failures, ask_at = self.unanswered.get(node.data["drivewsid"], (0, math.inf))
            if time.monotonic() >= ask_at and (ask_again or failures < 2):
                waiting.append([node])
        answers = {}
        while waiting and not self.requests_pause.is_on():
            some = waiting.pop(0)
            try:
                answers.update(self._ask(some))
            except Exception as exc:
                category = self._note_api_error(exc, "folder check")
                if category in ("auth", "terms", "environment"):
                    raise
                if category == "network":
                    self._request_folders([self._folder_to_refresh("/")])  # Raises if it isn't about these.
                if len(some) > 1 and category != "throttled":
                    waiting = [[node] for node in some] + waiting
                    continue
                for node in some:
                    self._note_unanswered(node.data["drivewsid"], exc)
            else:
                for node in some:
                    self.unanswered.pop(node.data["drivewsid"], None)
        return answers

    def _note_unanswered(self, remote_id, exc):
        failures = self.unanswered.get(remote_id, (0, 0))[0] + 1
        wait = min(self.UPLOAD_RETRY_SECONDS * 2 ** (failures - 1), self.UPLOAD_RETRY_LIMIT_SECONDS)
        self.unanswered[remote_id] = (failures, time.monotonic() + wait)
        folder = self.state.get_entry_by_remote_id(remote_id)
        self.logger.warning(
            "Could not ask iCloud whether %s was deleted (%s): changes in it are sent anyway",
            folder["path"] if folder else remote_id,
            _error_summary(exc),
        )

    def _send_entries(self, dirty_entries):
        # What is in a folder is deleted before the folder.
        tombstones = sorted(
            [entry for entry in dirty_entries if entry["tombstone"]],
            key=lambda entry: (entry["synced_path"] or entry["path"]).count("/"),
            reverse=True,
        )
        regular = sorted(
            [entry for entry in dirty_entries if not entry["tombstone"]],
            key=lambda entry: (not self._is_directory_type(entry["type"]), entry["path"].count("/"), entry["path"]),
        )

        regular = self._moves_first(regular)

        # Checked again before each entry: once one request finds the session
        # expired or iCloud out of reach, the rest of the pass would fail the
        # same way.
        self.upload_pass_stopped = False
        for entry in tombstones:
            if self._stop_pass(entry):
                return False
            if entry["remote_drivewsid"]:
                # Something sent before it may have moved it, or deleted it too.
                entry = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
                if entry is None:
                    continue
            if self._empty_deleted_folder(entry):
                with self._transfer("delete", entry["synced_path"] or entry["path"], cause="sync"):
                    self._sync_tombstone(entry)

        for entry in regular:
            if self._stop_pass(entry):
                return False
            fresh = self.state.get_entry(entry["path"])
            if fresh is None or fresh["tombstone"] or not fresh["dirty"]:
                continue
            if self._is_directory_type(fresh["type"]):
                with self._transfer("folder", fresh["path"], cause="sync"):
                    self._sync_directory(fresh)
            else:
                with self._transfer("upload", fresh["path"], fresh.get("size"), cause="sync"):
                    self._sync_file(fresh)
        return not self._stop_pass()

    def _stop_pass(self, entry=None):
        """Say whether the upload pass has to stop, before *entry* if that is given."""
        if self.auth_expired_since is None and not self.requests_pause.is_on() and not self.upload_pass_stopped:
            return False
        if entry:
            self._log_sync("dirty-scan-paused", level=logging.DEBUG, path=entry["path"])
        return True

    @staticmethod
    def _upload_key(entry):
        return entry["remote_drivewsid"] or entry["path"]

    @staticmethod
    def _upload_state(entry):
        return tuple(
            entry[key] for key in (
                "path", "synced_path", "remote_etag", "size", "mtime", "local_sha256", "tombstone",
            )
        )

    def _note_not_sent(self, entry, message, exc, op="upload"):
        """Log why *entry* could not be sent, and note when to try again."""
        path = entry["path"]
        if entry["tombstone"]:
            path = entry["synced_path"] or path
        category = self._note_api_error(exc, op, path)
        self.logger.error(message, path, exc)
        if category in ("auth", "terms"):
            return  # That stops the pass.
        current = self.state.get_entry(entry["path"])
        if entry["remote_drivewsid"]:
            current = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
        if not current:
            return
        key, state = self._upload_key(current), self._upload_state(current)
        known = self.failed_uploads.get(key)
        failures, wait = known["failures"] if known and known["state"] == state else 0, 0
        # Most likely not its fault, but it may be so big that it always takes
        # too long, for example. So the others go first in the next pass.
        put_off = category in ("network", "throttled")
        if put_off:
            self.upload_pass_stopped = True
        else:
            failures += 1
            if failures > 1:
                wait = min(self.UPLOAD_RETRY_SECONDS * 2 ** (failures - 2), self.UPLOAD_RETRY_LIMIT_SECONDS)
        self.failed_uploads[key] = {
            "state": state, "failures": failures, "until": time.monotonic() + wait,
            "pass": self.upload_pass, "put_off": put_off,
        }

    def _is_waiting(self, entry):
        """Say whether *entry* could not be sent before, and it is too early to try again."""
        failed = self.failed_uploads.get(self._upload_key(entry))
        return (
            failed is not None
            and failed["state"] == self._upload_state(entry)
            and (failed["put_off"] or failed["pass"] == self.upload_pass or time.monotonic() < failed["until"])
        )

    def _moves_first(self, entries):
        """Put what was moved before others, each after the one that has its new name on iCloud.

        A name that is still taken makes iCloud add a number to the new one.
        """
        moved = {
            entry["synced_path"]: entry
            for entry in entries
            if entry["remote_drivewsid"] and entry["synced_path"] and entry["synced_path"] != entry["path"]
        }
        ordered, waiting = [], dict(moved)
        while waiting:
            ready = [old for old, entry in waiting.items() if entry["path"] not in waiting]
            # Items that swapped names have no right order.
            for old in ready or [next(iter(waiting))]:
                ordered.append(waiting.pop(old))
        moved_paths = {entry["path"] for entry in ordered}
        return ordered + [entry for entry in entries if entry["path"] not in moved_paths]

    def _empty_deleted_folder(self, folder):
        """Send the moves of what was moved out of a deleted *folder*, which would go to iCloud's trash with it.

        Returns False if something is still in it, so that it can't be deleted yet.
        """
        if not folder["tombstone"] or not self._is_directory_type(folder["type"]):
            return True
        moved_out = self.state.list_moved_out(folder)
        if not moved_out:
            return True
        path = folder["synced_path"]
        user = self.state.get_entry(path)
        if user and not user["tombstone"]:
            # The name is in use again here, maybe by the folder they were
            # moved to, and that can't be created while this one has it.
            try:
                self._rename_aside(folder)
            except Exception as exc:
                self._note_not_sent(folder, "Failed emptying %s on iCloud to delete it: %s", exc, "delete")
                return False
        for entry in moved_out:
            if self._stop_pass():
                return False
            # One sent before it may have been the folder it is in.
            entry = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
            if not entry or not entry["dirty"] or entry["tombstone"] or not self._entry_allowed_to_sync(entry):
                continue
            if self._is_waiting(entry):
                continue
            if self._is_directory_type(entry["type"]):
                with self._transfer("folder", entry["path"], cause="sync"):
                    self._sync_directory(entry)
            else:
                with self._transfer("upload", entry["path"], entry.get("size"), cause="sync"):
                    self._sync_file(entry)
        folder = self.state.get_entry_by_remote_id(folder["remote_drivewsid"])
        return folder is None or not self.state.list_moved_out(folder)

    def _delete_undone(self, entry):
        """Say whether the item that *entry* was to delete has been restored since."""
        if not entry["remote_drivewsid"]:
            return False
        current = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
        return current is not None and not current["tombstone"]

    def note_written(self, path):
        now = time.monotonic()
        first, last = self.writing.get(path, (now, now))
        self.writing[path] = (first if now - last < self.WRITING_SECONDS else now, now)

    def note_closed(self, path):
        self.writing.pop(path, None)

    def note_renamed(self, oldpath, newpath):
        for path in list(self.writing):
            if path == oldpath or path.startswith(oldpath + "/"):
                self.writing[newpath + path[len(oldpath) :]] = self.writing.pop(path)

    def _being_written(self):
        """Return the paths of files that a program is in the middle of writing.

        If another version took the place of one now, the rest would end up in that.
        """
        since = time.monotonic() - self.WRITING_SECONDS
        return [path for path, (_first, last) in list(self.writing.items()) if last > since]

    def _is_unfinished(self, path):
        """Say whether a program is in the middle of writing a file that should be complete soon."""
        now = time.monotonic()
        first, last = self.writing.get(path, (0, 0))
        return now - last < self.WRITING_SECONDS and now - first < self.WRITING_LIMIT_SECONDS

    def _paths_being_sent(self):
        """Return the paths of what is being uploaded, moved or deleted now: as it is sent, and where it is by now."""
        return [*list(self.syncing_paths), *[sent["path"] for sent in list(self.state.sending)]]

    def _is_busy(self, path, or_inside):
        """Say whether *path*, or something in that folder, is being written, uploaded or moved right now."""
        return any(
            busy == path or (or_inside and busy.startswith(path + "/"))
            for busy in [*self._paths_being_sent(), *self._being_written()]
        )

    def _is_syncing(self, path):
        """Say whether *path*, or a folder it is in, is being uploaded or deleted right now."""
        return any(path == busy or path.startswith(busy + "/") for busy in self._paths_being_sent())

    def _sync_tombstone(self, entry):
        with self._syncing(entry["path"], entry["remote_drivewsid"]):
            self._sync_tombstone_now(entry)

    def _failed_delete_worked(self, entry):
        """Say whether a delete that failed, for example by timing out, may have reached iCloud."""
        try:
            return self._current_item(entry) is None
        except Exception:
            return True

    def _send_once(self, send, is_done):
        """Send what may do harm if iCloud does it twice; return the answer, or None if *is_done* says so after a 503.

        That is how iCloud asks for a request to be sent again. Whether it can
        have done something nonetheless isn't known.
        """
        try:
            return send()
        except Exception as exc:
            if _error_status_code(exc) != 503 or self.stop_event.wait(self.REPEAT_SECONDS):
                raise
        return None if is_done() else send()

    def _send_change(self, entry, node, what, target=None):
        """Delete *node*, move it to the folder *target* or give it the name *target*, unless that is done already.

        Puts iCloud's answer into *node*, and raises if iCloud refuses.

        iCloud answers 200 even then, with the reason in the item's status. It
        is ETAG_CONFLICT when the item changed since it was last listed, which
        for a folder only takes a file being added. It is sent again with the
        current etag then, unless that would delete a file with other contents
        by now: that is for the next check to see. A rename isn't refused for
        that, so whoever sends one has to look at what the answer says.
        """
        is_folder = self._is_directory_type(entry["type"])
        needed = ("etag", "parentId", "name") + (() if is_folder else ("size", "dateModified"))
        name = target if what == "rename" else node.name

        def is_done():
            if what == "move":
                return node.data.get("parentId") == target.data["drivewsid"]
            return what == "rename" and node.name == target

        def is_renamed():
            found = {"name": node.name, **self._ask([node])[entry["remote_drivewsid"]]}
            node.data.pop("extension", None)
            node.data.update(found)
            return is_done()

        for _attempt in range(3):
            if is_done():
                return
            started = time.monotonic()
            if what == "delete":
                answer = node.move_to_trash()
            elif what == "move":
                answer = self.drive.move_nodes_to_node([node], target)
            else:
                answer = self._send_once(lambda: node.rename(target), is_renamed)
                if answer is None:
                    return
            items = answer.get("items") if isinstance(answer, dict) else None
            item = items[0] if items else {}
            status = item.get("status") or ("OK" if item.get("etag") else "no answer")
            is_gone = item.get("parentId") == TRASH_PARENT_ID or not item.get("etag")
            if "name" in item:
                node.data.pop("extension", None)  # It may have none now.
            node.data.update(item)
            if what != "delete" and (status == "OK" or not is_gone) and (
                any(item.get(key) is None for key in needed)
                # It isn't known whether this answer has that apart from the name, like others.
                or (not is_folder and os.path.splitext(name)[1] and node.name != name and "extension" not in item)
            ):
                node.data.pop("extension", None)
                node.data.update({"name": name, "size": None, **self._ask([node])[entry["remote_drivewsid"]]})
            if status == "OK":
                self._note_api_ok(started)
                return
            if status != "ETAG_CONFLICT" or (is_gone and what != "delete"):
                break
            if what == "delete":
                if is_gone:
                    return
                if not is_folder and not self._same_contents(entry, self._meta_of(entry, node)):
                    self.request_remote_refresh()
                    break
        raise RuntimeError("iCloud refused to %s it (%s)" % (what, status))

    def _meta_of(self, entry, node):
        """Return the meta of *node*, what iCloud has for *entry* by now, as if it were still in the same folder."""
        return self._node_to_meta(node, self._beside(entry["synced_path"] or entry["path"], node.name))

    @staticmethod
    def _same_contents(entry, meta):
        """Say whether a file still has the contents it had as *entry* in *meta*, a later version of it on iCloud.

        To iCloud, a file that was only renamed is a new version too. But it
        keeps its size and the time it was saved at.
        """
        if contents_version(entry["remote_etag"]) == contents_version(meta["remote_etag"]):
            return True
        old_name, name = (os.path.basename(item.get("synced_path") or item["path"]) for item in (entry, meta))
        return old_name != name and bool(entry["remote_stamp"]) and entry["remote_stamp"] == meta["remote_stamp"]

    def _note_version(self, entry, node):
        """Record the version of *entry* that iCloud has by now, *node*; return the entry.

        Not if another device changed the file: the upload or check that
        follows has to notice that. If the last upload failed, or only seemed
        to, this finds out, as its version isn't from another device.
        """
        meta, sent = self._meta_of(entry, node), entry["sent_sha256"]
        is_known = self._is_directory_type(entry["type"]) or self._same_contents(entry, meta)
        if is_known or (sent and self._remote_checksum(node) == sent):
            self.state.set_remote_version(meta)
            entry = {**entry, "remote_etag": meta["remote_etag"], "remote_stamp": meta["remote_stamp"]}
        if sent:
            with self.state.lock:
                current = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
                if current:
                    self.state.set_sent_checksum(current["path"], None)
        return {**entry, "sent_sha256": None}

    def _sync_tombstone_now(self, entry):
        if self._delete_undone(entry):
            self._log_sync("delete-undone", path=entry["synced_path"] or entry["path"])
            return
        path = entry["synced_path"] or entry["path"]
        self._log_sync("delete-start", path=path, remote=bool(entry["remote_drivewsid"]))
        if entry["remote_drivewsid"]:
            try:
                current = self._current_item(entry) if entry["sent_sha256"] else None
                if current:
                    entry = self._note_version(entry, current)
                if current or not entry["sent_sha256"]:
                    node = self._node_from_entry(entry)
                    # Move to iCloud Drive's "Recently Deleted" (recoverable for
                    # ~30 days, like deleting on a Mac or iCloud.com) rather than
                    # deleting permanently.
                    self._send_change(entry, node, "delete")
            except Exception as exc:
                self._note_not_sent(entry, "Failed moving remote path %s to iCloud trash: %s", exc, "delete")
                # A delete is simply tried again, but one undone meanwhile
                # isn't. If it did reach iCloud, the restored item has to be
                # uploaded, or it would soon be removed here as well.
                if self._delete_undone(entry) and self._failed_delete_worked(entry):
                    self._finish_delete(entry)
                return
        kept = self._finish_delete(entry)
        self._log_sync("delete-complete", path=path)
        if kept:
            self._log_sync("restored-during-delete", path=kept[0], entries=len(kept))

    def _finish_delete(self, entry):
        """Record that iCloud has deleted *entry*, with what was in it; return the paths of what was restored here."""
        remote_id = entry["remote_drivewsid"]
        with self.state.lock:
            if remote_id:
                # A check that listed them before may be running. Those restored
                # meanwhile are in the state, the others in the local trash.
                current = self.state.get_entry_by_remote_id(remote_id) or entry
                gone = [current, *self.state.list_synced_in(current["synced_path"] or current["path"])]
                for trashed in self.state.trashed_entries.values():
                    if trashed and trashed[0]["remote_drivewsid"] == remote_id:
                        gone += [item for item in trashed if item["deleted_with_folder"]]
                for item in gone:
                    self._retire_remote_id(item["remote_drivewsid"])
            return self.state.finish_delete(entry)

    def _sync_directory(self, entry):
        with self._syncing(entry["path"], entry["remote_drivewsid"]) as sent:
            self._sync_directory_now(entry, sent)

    def _sync_directory_now(self, entry, sent):
        try:
            parent_node = self._ensure_remote_parent(entry["path"])
            if parent_node is None:
                self._note_upload_blocked(entry["path"])
                return
            entry = self._read_again(entry)  # It may have moved on iCloud with its parent.

            self._log_sync(
                "directory-sync-start",
                path=entry["path"],
                remote_exists=bool(entry["remote_drivewsid"]),
                synced_path=entry.get("synced_path"),
            )
            if not entry["remote_drivewsid"]:
                place = self.state.remote_path(entry["path"])
                self._free_name(place)
                parent_path, name = os.path.split(entry["path"])
                started = time.monotonic()
                answer = parent_node.mkdir(name)
                self._note_api_ok(started)
                folders = answer.get("folders") if isinstance(answer, dict) else None
                folder = folders[0] if folders else {}
                # It isn't known whether the answer has a status if iCloud does it.
                created = folder.get("status") == "OK" or ("status" not in folder and "drivewsid" in folder)
                requested_at = time.time()
                meta = self._refresh_child_meta(parent_path, name, parent_node)
                # iCloud creates nothing if the name is taken. A folder made
                # on another device will do, but not one this state knows.
                if not self._is_directory_type(meta["type"]):
                    raise RuntimeError("its name is still taken on iCloud")
                self._record_sent(entry, sent, place, meta, requested_at, is_ours=created)
                self._log_sync("directory-create-complete", path=entry["path"])
                return

            if not self._sync_move_or_rename(entry):
                self.request_remote_refresh()  # That finds what is in it, and keeps what is new.
                raise KeyError("it was deleted on iCloud")
            self.state.mark_synced_subtree(entry["path"], entry["remote_drivewsid"])
            self._log_sync("directory-sync-complete", path=entry["path"])
        except Exception as exc:
            self._note_not_sent(entry, "Failed syncing directory %s: %s", exc, "folder")

    def _read_again(self, entry):
        """Return *entry* with what was recorded for it since it was read."""
        current = self.state.get_entry(entry["path"])
        return current if current and current["remote_drivewsid"] == entry["remote_drivewsid"] else entry

    def _sync_file(self, entry):
        if self._is_unfinished(entry["path"]):
            return
        written = self.writing.get(entry["path"])
        if written:  # The next limit begins now, but nothing is being written by this.
            self.writing[entry["path"]] = (time.monotonic(), written[1])
        with self._syncing(entry["path"], entry["remote_drivewsid"]) as sent:
            self._sync_file_now(entry, sent)

    def _sync_file_now(self, entry, sent):
        try:
            parent_node = self._ensure_remote_parent(entry["path"])
            if parent_node is None:
                self._note_upload_blocked(entry["path"])
                return
            entry = self._read_again(entry)  # It may have moved on iCloud with its parent.

            self._log_sync(
                "file-sync-start",
                path=entry["path"],
                remote_exists=bool(entry["remote_drivewsid"]),
                synced_path=entry.get("synced_path"),
            )
            with self.state.lock:  # A rename moves the file and its entry under this lock.
                missing = not self.mirror.exists(entry["path"])
                if missing:
                    self.state.mark_tombstone(entry["path"])
            if missing:
                self._log_sync("file-missing-marked-tombstone", path=entry["path"])
                return
            if is_placeholder(entry) and not entry["remote_drivewsid"] and self._forget_placeholder(entry):
                return

            if entry["remote_drivewsid"]:
                if not self._sync_move_or_rename(entry):
                    self._send_as_new(entry, sent)
                    return
                if self._is_settled(entry):
                    return
                entry = self._read_again(entry)
            self.ensure_local_file(entry["path"])

            place = self.state.remote_path(entry["path"])
            if not entry["remote_drivewsid"]:
                children = parent_node.get_children(force=True)
                self._check_not_deleted(parent_node)
                namesake = self._namesake(children, entry)
                if namesake is not None:
                    self._changed_elsewhere(entry, namesake, place)
                    return
            elif entry["sent_sha256"] and not self._can_replace(entry, sent, place):
                return  # The last upload worked after all, for example.

            with self.state.lock:
                latest = self.state.get_entry(entry["path"])
                if not latest or latest["tombstone"] or latest["remote_drivewsid"] != entry["remote_drivewsid"]:
                    return  # Renamed, deleted or replaced by now: the next pass sends that.
                sent["path"] = entry["path"]
                handle = open(self.mirror.local_path(entry["path"]), "rb")
            with handle:
                version = self._version_of(os.fstat(handle.fileno()))
                checksum = sha256_handle(handle)
                handle.seek(0)
                upload_started = time.monotonic()
                stream = NamedFileStream(handle, os.path.basename(entry["path"]))
                zone = entry["remote_zone"] or parent_node.data["zone"]
                contents = self._send_contents(stream, zone)
            self._note_api_ok(upload_started)
            # Sending them can take minutes. iCloud replaces whatever it has by now,
            # and adds files to folders that were deleted.
            if not entry["remote_drivewsid"]:
                self._check_still_there(parent_node)
            elif not self._can_replace(entry, sent, place):
                return
            with self.state.lock:
                self.state.set_sent_checksum(sent["path"], checksum)
            meta = self._commit(parent_node, entry, contents)
            if entry["remote_drivewsid"]:
                self._note_replaced(meta)
            self._record_sent(entry, sent, place, meta, time.time(), checksum=checksum, version=version)
            self._log_sync("file-sync-complete", path=entry["path"], size=meta.get("size"))
        except Exception as exc:
            self._note_not_sent(entry, "Failed syncing file %s: %s", exc)

    def _note_replaced(self, meta):
        """Remember that iCloud has new contents of a file from here by now."""
        now = time.time()
        with self.state.lock:
            self.replaced_at = {
                **{key: value for key, value in self.replaced_at.items() if now - value[1] < self.REPLACED_MEMORY_SECONDS},
                meta["remote_drivewsid"]: (contents_version(meta["remote_etag"]), now),
            }

    def _is_overwritten(self, entry, meta):
        """Say whether what was sent for a file was replaced on iCloud by *meta*, which was saved without knowing of it.

        iCloud takes new contents for whatever it has by then. If two computers
        send the same file at the same moment, both look at it before, but the
        last one wins. The other finds out here: that version was saved
        before its own had reached iCloud.
        """
        version, replaced_at = self.replaced_at.get(meta["remote_drivewsid"], (None, 0))
        return (
            version == contents_version(entry["remote_etag"])
            and bool(entry["hydrated"])
            and self._remote_file_changed(entry, meta)
            and replaced_at - self.OVERLAP_SECONDS <= meta["mtime"] <= replaced_at + 1
        )

    def _is_settled(self, entry):
        """Record that *entry* has nothing more to send if it was only renamed, moved or touched; say whether that is so.

        Sending contents that aren't new would take long, and could replace
        those that another device has saved since.
        """
        with self.state.lock:
            latest = self.state.get_entry(entry["path"])
            if (
                not latest
                or latest["tombstone"]
                or latest["remote_drivewsid"] != entry["remote_drivewsid"]
                or not self._is_unchanged_here(latest)
                or not latest["synced_path"]
                or os.path.dirname(latest["synced_path"]) != os.path.dirname(self.state.remote_path(entry["path"]))
            ):
                return False
            # If iCloud gave it another name, the next check does that here too.
            self.state.mark_clean(entry["path"], synced_path=latest["synced_path"])
        self._log_sync("file-sync-complete", path=entry["path"])
        return True

    def _send_as_new(self, entry, sent):
        """Send a file that iCloud has deleted as a new one, since it was changed here."""
        with self.state.lock:
            latest = self.state.get_entry(entry["path"])
            if not latest or latest["tombstone"] or latest["remote_drivewsid"] != entry["remote_drivewsid"]:
                return
            self._retire_remote_id(entry["remote_drivewsid"])
            self.state.clear_remote_identity(entry["path"])
            entry = self.state.get_entry(entry["path"])
        self._sync_file_now(entry, sent)

    def _can_replace(self, entry, sent, place):
        """Say whether new contents can take the place of what iCloud has for the file *entry*.

        iCloud would accept them in any case. Otherwise, this has settled what
        to do instead, or the next pass does.
        """
        current = self._current_item(entry)
        if current is None:
            self._send_as_new(entry, sent)
            return False
        return not self._changed_elsewhere(entry, current, place)

    def _record_sent(self, entry, sent, place, meta, known_at, checksum=None, version=None, is_ours=True):
        """Record that iCloud has *entry*, which was sent for the path *place* there, as *meta* since *known_at* at least.

        It may have been changed, renamed or deleted here meanwhile. Then the
        item is what is renamed or deleted on iCloud next. *version* is that of
        the file that was sent. *is_ours* is False for a folder that was there.
        """
        state = self.state
        synced_path = self._beside(place, meta.get("path") or place)
        self._note_listed(meta["remote_drivewsid"], known_at)  # Listings from before this are out of date.
        with state.lock:
            if entry["remote_drivewsid"]:
                latest = state.get_entry_by_remote_id(entry["remote_drivewsid"])
            else:
                latest = state.get_entry(sent["path"])
                if latest and (latest["remote_drivewsid"] or latest["tombstone"] or latest["type"] != entry["type"]):
                    latest = None  # Something else took its place, so it was deleted.
            if self._is_anothers(meta["remote_drivewsid"], latest):
                raise RuntimeError("its name is still taken on iCloud")
            self._note_sent(meta["remote_drivewsid"], replaced=bool(entry["remote_drivewsid"]))
            if latest is None and not entry["remote_drivewsid"]:
                if is_ours:
                    self._log_sync("deleted-while-sent", path=entry["path"])
                    path = entry["path"]
                    if state.get_entry(path):
                        path = state.ASIDE_PREFIX + uuid.uuid4().hex
                    state.upsert_entry(
                        {
                            **meta,
                            "path": path,
                            "parent_path": os.path.dirname(path),
                            "dirty": True,
                            "tombstone": True,
                            "last_synced_at": int(time.time()),
                            "synced_path": synced_path,
                        }
                    )
                return
            if latest is None:
                # It may be in the local trash with its folder, and be restored.
                state.set_remote_version(meta)
            if latest is None or is_placeholder(latest):
                raise RuntimeError("something else took its place during the upload")
            stayed = not latest["tombstone"] and state.is_in_place(latest["path"], place)
            if stayed and (version is None or self._file_version(latest["path"]) == version):
                # If iCloud gave it another name, the next check does that here too.
                state.mark_clean(latest["path"], meta, checksum, synced_path)
            elif is_ours:
                state.note_sent(latest["path"], meta, synced_path)

    def _is_anothers(self, remote_drivewsid, entry):
        """Say whether an iCloud item already belongs to another entry than *entry*, which may be None."""
        owner = self.state.get_entry_by_remote_id(remote_drivewsid)
        return owner is not None and (entry is None or owner["path"] != entry["path"])

    @staticmethod
    def _beside(path, name):
        """Return the path of what has the name of *name* in the folder of *path*."""
        return os.path.dirname(path).rstrip("/") + "/" + os.path.basename(name)

    @staticmethod
    def _version_of(stats):
        # Programs can set the mtime back to what it was, but not the ctime.
        return stats.st_ino, stats.st_size, stats.st_mtime_ns, stats.st_ctime_ns

    def _file_version(self, path):
        return self._version_of(self.mirror.stat_local(path))

    def _namesake(self, children, entry):
        """Return the one of iCloud's *children* of a folder that has the name of *entry*, or None."""
        name = os.path.basename(entry["path"])
        namesake = next((child for child in children if child.name == name), None)
        if namesake is not None and self._is_anothers(namesake.data["drivewsid"], entry):
            raise RuntimeError("its name is still taken on iCloud, by something that was moved or deleted here")
        return namesake

    def _check_not_deleted(self, folder_node):
        """Raise if a folder was deleted on iCloud, which still accepts files for it.

        The next crawl finds that too, and has it created again for what is new in it.
        """
        if self._answer_says_gone(folder_node.data):
            raise KeyError("its folder was deleted on iCloud")

    def _check_still_there(self, folder_node):
        """Like _check_not_deleted(), but ask iCloud for that, also about the folders above it."""
        remote_id = folder_node.data["drivewsid"]
        if remote_id == ROOT_DRIVEWSID:
            return
        folder = self.state.get_entry_by_remote_id(remote_id)  # None if a check found it deleted.
        if folder is None or self._current_item(folder) is None:
            raise KeyError("its folder was deleted on iCloud")

    def _changed_elsewhere(self, entry, current, place):
        """Settle the upload of *entry*, meant for *place*, if iCloud has a version that wasn't seen yet.

        Returns False if there is none, so the upload can go ahead.
        """
        same_item = current.data["drivewsid"] == entry["remote_drivewsid"]
        if same_item and (not entry["remote_etag"] or self._same_contents(entry, self._meta_of(entry, current))):
            return False
        meta = self._node_to_meta(current, entry["path"])
        version = self._file_version(entry["path"])
        # This may download iCloud's version, so not while holding a lock. It
        # may also be what was uploaded before the file was saved again here.
        checksum = remote_checksum = None
        being_written = entry["path"] in self._being_written()
        if current.type == "file" and (entry["sent_sha256"] or (meta["size"] == version[1] and not being_written)):
            checksum, remote_checksum = self.mirror.file_sha256(entry["path"]), self._remote_checksum(current)
        uploaded = remote_checksum is not None and remote_checksum in (checksum, entry["sent_sha256"])
        with self.apply_lock, self.state.lock:
            latest = self.state.get_entry(entry["path"])
            if (
                not latest
                or latest["tombstone"]
                or not latest["dirty"]
                or any(latest[key] != entry[key] for key in ("remote_drivewsid", "remote_etag"))
                or self._is_anothers(meta["remote_drivewsid"], latest)
            ):
                return True  # Renamed, deleted or settled by a check: the next pass looks again.
            if uploaded:
                # Most likely an upload of ours whose answer got lost.
                self._note_sent(meta["remote_drivewsid"])
                synced_path = self._beside(place, current.name)
                if remote_checksum == checksum and self._file_version(entry["path"]) == version:
                    self.state.mark_clean(entry["path"], meta, checksum, synced_path)
                else:
                    self.state.note_sent(entry["path"], meta, synced_path)
                self._log_sync("file-already-uploaded", path=entry["path"])
                return True
            if entry["path"] in self._being_written():
                # The rest would end up in iCloud's version.
                self._log_sync("upload-postponed", path=entry["path"], reason="being-written")
                return True
            if same_item and self._is_unchanged_here(latest):
                self._refresh_moved_placeholder({**latest, "dirty": False}, {**meta, "path": place})
                return True
            self._resolve_conflict(latest)
            self._materialize_remote_entry(meta)
        return True

    def _remote_checksum(self, node):
        """Return the checksum of a file's contents on iCloud, which have to be downloaded for that."""
        return sha256_chunks(self._contents(node, node.data.get("size")))

    def _send_contents(self, stream, zone):
        """Send the contents of a file, which changes nothing yet; return what _commit() needs."""
        drive = self.drive
        # As pyicloud does, use the same token to the end: each answer can change the cookie.
        params = {**drive.params, **drive._get_token_from_cookie()}
        document_id, url = drive._get_upload_contentws_url(stream, zone, params)
        response = drive.session.post(url, files={stream.name: stream})
        drive._raise_if_error(response)
        return document_id, response.json()["singleFile"], params

    def _commit(self, folder, entry, contents):
        """Make *contents* that were sent the next version of *entry*, or a new file in *folder*; return its meta.

        pyicloud can only add files, and doesn't look at whether iCloud did
        that. This updates them, so iCloud has the old version until it has the
        new. Raises if iCloud refuses that.
        """
        drive, name, remote_id = self.drive, os.path.basename(entry["path"]), entry["remote_drivewsid"]
        zone = entry["remote_zone"] if remote_id else folder.data["zone"]
        document_id, sent, params = contents
        if remote_id:
            document_id = entry["remote_docwsid"]
        data = {
            "signature": sent["fileChecksum"],
            "wrapping_key": sent["wrappingKey"],
            "reference_signature": sent["referenceChecksum"],
            "size": sent["size"],
        }
        if sent.get("receipt"):  # absent for empty files
            data["receipt"] = sent["receipt"]
        now = int(time.time())
        node = DriveNode(drive, {
            "drivewsid": remote_id or f"FILE::{zone}::{document_id}",
            "docwsid": document_id, "zone": zone, "shareID": entry["remote_shareid"], "type": "FILE",
        })

        def commit():
            response = drive.session.post(
                drive._document_root + f"/ws/{zone}/update/documents",
                params=params,
                headers={"Content-Type": "text/plain"},
                json={
                    "command": "modify_file" if remote_id else "add_file",
                    "document_id": document_id,
                    "data": data,
                    "path": {"starting_document_id": folder.data["docwsid"], "path": name},
                    "allow_conflict": True,
                    "create_short_guid": True,
                    "file_flags": {"is_writable": True, "is_executable": False, "is_hidden": False},
                    "mtime": now * 1000,
                    "btime": now * 1000,
                },
            )
            drive._raise_if_error(response)
            return response.json()

        # The same contents can be sent twice, but maybe not a new file.
        answer = self._send_once(commit, lambda: not remote_id and self._ask([node])[node.data["drivewsid"]]) or {}
        results = answer.get("results") or []
        for part in [answer, *results]:
            status = part.get("status") or {}
            if status.get("status_code"):
                raise RuntimeError("iCloud refused its contents (%s)" % (status.get("error_message") or status))
        document = results[0].get("document") if results else None
        # In shared folders, ids are different.
        is_known = remote_id or folder.data["drivewsid"].startswith("FOLDER::")
        modified = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if is_known and document and document.get("etag") and document.get("name"):
            node.data.update(etag=document["etag"], name=document["name"], size=sent["size"], dateModified=modified)
        else:
            children = folder.get_children(force=True)
            node = next((child for child in children if child.data.get("docwsid") == document_id), None)
            if node is None:
                raise RuntimeError("iCloud doesn't list it after the upload")
            if node.data.get("size", sent["size"]) != sent["size"] or parse_remote_time(node.data.get("dateModified")) != now:
                # Another device has changed it already: the next check has to see that.
                node.data.update(etag="changed", size=sent["size"], dateModified=modified)
        return self._node_to_meta(node, self._beside(entry["path"], node.name))

    def _note_upload_blocked(self, path, reason="parent-missing"):
        """Log, at most every UPLOAD_BLOCKED_LOG_SECONDS per path, an upload skipped for a missing parent."""
        now = time.monotonic()
        last = self.upload_blocked_logged.get(path)
        if last is not None and now - last < self.UPLOAD_BLOCKED_LOG_SECONDS:
            return
        if len(self.upload_blocked_logged) > 10000:
            self.upload_blocked_logged.clear()
        self.upload_blocked_logged[path] = now
        self._log_sync("upload-blocked", level=logging.WARNING, path=path, reason=reason)

    def _sync_move_or_rename(self, entry):
        """Move and rename *entry* on iCloud, if it was here; return False if iCloud has deleted it."""
        synced_path = entry["synced_path"]
        target_path = self.state.remote_path(entry["path"])
        if not synced_path or synced_path == target_path:
            return True
        self._free_name(target_path, entry["remote_drivewsid"])
        new_parent, new_name = os.path.split(target_path)
        is_moved = os.path.dirname(synced_path) != new_parent
        old_name = os.path.basename(synced_path)
        if (
            is_moved
            and old_name != new_name
            and self.state.get_entry_by_synced_path(new_parent.rstrip("/") + "/" + old_name, entry["remote_drivewsid"])
        ):
            # It is moved before it gets its new name, and the old one is taken there.
            self._rename_aside(entry)
            entry = self.state.get_entry_by_remote_id(entry["remote_drivewsid"]) or entry
            old_name = os.path.basename(entry["synced_path"])

        self._log_sync("move-start", path=synced_path, target_path=entry["path"])
        # It may have been done before, and only the answer got lost.
        node = self._current_item(entry)
        if node is None:
            return False
        entry = self._note_version(entry, node)
        if is_moved:
            local_parent = os.path.dirname(entry["path"])
            destination = self._remote_node_for_path(local_parent)
            if destination is None:
                raise RuntimeError(f"Remote parent not available for {local_parent}")
            self._send_change(entry, node, "move", destination)
            if node.data.get("parentId") != destination.data["drivewsid"]:
                # It says OK, but does nothing. The next check undoes the move here (see _undo_opposite_move()).
                self.request_remote_refresh()
                raise RuntimeError("iCloud left it where it was, as it has the new folder inside this one")
            # Noted at once: if what follows fails, only that is left to do.
            entry = self._note_moved(entry, node, new_parent)
        if old_name != new_name:
            self._send_change(entry, node, "rename", new_name)
            self._note_moved(entry, node, new_parent)
        self._log_sync("move-complete", path=synced_path, target_path=entry["path"])
        return True

    def _free_name(self, path, remote_drivewsid=None):
        """Make way on iCloud for an item that is about to get the name *path*, or raise.

        While another item has that name, iCloud would add a number to it.
        """
        holder = self.state.get_entry_by_synced_path(path, other_than=remote_drivewsid)
        if holder is None:
            return
        if holder["tombstone"] or not holder["dirty"]:
            raise RuntimeError("iCloud still has another item with that name")
        # That one is to be moved too, but maybe into this one, or to where this one is now.
        self._rename_aside(holder)

    def _rename_aside(self, entry):
        """Give an item that is to be moved or deleted another name on iCloud until then."""
        synced_path = entry["synced_path"]
        is_folder = self._is_directory_type(entry["type"])
        base, extension = (synced_path, "") if is_folder else os.path.splitext(synced_path)
        new_name = "%s (replaced %s)%s" % (
            self._shortened(os.path.basename(base)), time.strftime("%Y-%m-%d %H.%M.%S"), self._shortened(extension, 20)
        )
        new_path = self._beside(synced_path, new_name)
        if not self._path_allowed(new_path):
            raise RuntimeError("%s has to be renamed first, but that name is all that may be synced" % synced_path)
        self._log_sync("rename-aside", path=synced_path, target_path=new_path)
        node = self._node_from_entry(entry)
        with self._syncing(new_path, entry["remote_drivewsid"]):
            self._send_change(entry, node, "rename", os.path.basename(new_path))
            self._note_moved(entry, node, os.path.dirname(new_path))

    def _note_moved(self, entry, node, folder):
        """Record that iCloud has *entry* in *folder* now, with the name that *node* says; return the entry."""
        entry = self._note_version(entry, node)
        remote_drivewsid, old = entry["remote_drivewsid"], entry["synced_path"]
        new = folder.rstrip("/") + "/" + node.name
        self._note_listed(remote_drivewsid, time.time())  # Listings from before this are out of date.
        with self.state.lock:
            # It may have been renamed again here since that was sent.
            current = self.state.get_entry_by_remote_id(remote_drivewsid)
            if current:
                self._note_sent(remote_drivewsid)
                self.state.note_remote_moved(current["path"], old, new)
                self.state.note_synced_now(current["path"])
                if not current["tombstone"] and not self.state.is_in_place(current["path"], new):
                    # A delete was undone while the item got another name for it.
                    self.state.mark_dirty(current["path"])
        return {**entry, "synced_path": new}

    def _entry_allowed_to_sync(self, entry, warn=True):
        paths = [entry["path"]]
        synced_path = entry.get("synced_path")
        if entry["path"].startswith(self.state.ASIDE_PREFIX):
            paths = [synced_path]
        elif synced_path and synced_path != entry["path"]:
            paths.append(synced_path)

        if all(self._path_allowed(path) for path in paths):
            return True
        if not warn:
            return False

        self._log_sync(
            "dirty-skip-disallowed",
            level=logging.WARNING,
            path=entry["path"],
            synced_path=synced_path,
        )
        return False

    def _ensure_remote_parent(self, path):
        parent_path = os.path.dirname(path) or "/"
        if parent_path == "/":
            return self.drive.root
        with self.state.lock:
            parent_entry = self.state.get_entry(parent_path) or self.track_untracked(parent_path, with_contents=False)
        if not parent_entry:
            return None
        if parent_entry["dirty"] and not self._is_waiting(parent_entry):
            self._sync_directory(parent_entry)
            parent_entry = self.state.get_entry(parent_path)
        if not parent_entry or not parent_entry["remote_drivewsid"]:
            return None
        return self._node_from_entry(parent_entry)

    def _refresh_child_meta(self, parent_path, child_name, parent=None, find=None):
        """Return iCloud's current data of a folder's child: the one with that name, or the one that *find* picks."""
        parent = parent or self._remote_node_for_path(parent_path)
        if parent is None:
            raise RuntimeError(f"Missing remote parent: {parent_path}")
        children = parent.get_children(force=True)
        self._check_not_deleted(parent)
        if find is None:
            child = next((child for child in children if child.name == child_name), None)
        else:
            child = find(children)
        if child is None:
            raise KeyError(f"Missing child {child_name} under {parent_path}")
        return self._node_to_meta(child, parent_path.rstrip("/") + "/" + child.name)

    def _remote_node_for_path(self, path):
        if path == "/" or path == "":
            return self.drive.root
        entry = self.state.get_entry(path)
        if not entry or not entry["remote_drivewsid"]:
            return None
        return self._node_from_entry(entry)

    def _node_from_entry(self, entry):
        data = {
            "drivewsid": entry["remote_drivewsid"],
            "docwsid": entry.get("remote_docwsid"),
            "etag": entry.get("remote_etag"),
            "zone": entry.get("remote_zone"),
            "shareID": entry.get("remote_shareid"),
            "owner": {"ownerRecordName": entry.get("remote_owner")},
            # pyicloud would send no request for one of which it is told that it is empty.
            "size": None if not entry.get("size") and not is_empty_there(entry) else int(entry.get("size") or 0),
            "type": entry.get("type", "file").upper(),
            "name": os.path.basename(entry["path"].rstrip("/")) or "root",
        }
        return DriveNode(self.drive, data)

    def _node_to_meta(self, node, path):
        data = node.data
        node_type = data.get("type", "FILE").lower()
        size, stamp, modified_at = 0, None, parse_remote_time(data.get("dateModified"))
        if not self._is_directory_type(node_type):
            size = int(data.get("size") or 0)
            known_size = NO_SIZE if data.get("size") is None else size
            if modified_at is not None or known_size == NO_SIZE:
                stamp = f"{known_size} {modified_at}"
        return {
            "path": path,
            "type": node_type,
            "parent_path": os.path.dirname(path) or "/",
            "remote_drivewsid": data.get("drivewsid"),
            "remote_docwsid": data.get("docwsid"),
            "remote_etag": data.get("etag"),
            "remote_stamp": stamp,
            "remote_zone": data.get("zone"),
            "remote_shareid": data.get("shareID"),
            # What somebody else shares can only be downloaded with that.
            "remote_owner": (data.get("owner") or {}).get("ownerRecordName") if data.get("shareID") else None,
            "size": size,
            "mtime": int(time.time()) if modified_at is None else modified_at,
        }

    def _was_moved_there(self, entry, meta):
        """Say whether iCloud has an item where it is to be moved, without any other change."""
        if entry["tombstone"] or entry["synced_path"] in (None, meta["path"]):
            return False
        target = self.state.remote_path(entry["path"])
        return (
            # It is moved to another folder first, and then renamed.
            meta["path"] in (target, self._beside(target, entry["synced_path"]))
            and (
                self._is_directory_type(entry["type"])
                or self._same_contents(entry, meta)
            )
        )

    def _entry_conflicts(self, entry, meta):
        return (
            (entry.get("synced_path") and entry["synced_path"] != meta["path"])
            or (
                entry.get("remote_etag")
                and entry["remote_etag"] != meta["remote_etag"]
                # A folder's changes with every file added to it, by this computer too.
                and not self._is_directory_type(entry["type"])
            )
        )

    @staticmethod
    def _shortened(name, length=200):
        """Cut *name* so that it still fits in 255 bytes with what is added to it."""
        return os.fsencode(name)[:length].decode("utf-8", "ignore")

    def _conflict_path(self, path):
        dirname = os.path.dirname(path) or "/"
        basename = self._shortened(os.path.basename(path))
        stamp = datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S")
        base = path = dirname.rstrip("/") + "/" + f"{basename}.local-conflict-{stamp}"
        number = 1
        while self.state.get_entry(path) or self.mirror.exists(path):
            number += 1
            path = f"{base}-{number}"
        return path

    def _path_allowed(self, path):
        """Return True when a path may be hydrated or synchronized."""
        return path_allowed(path, self.sync_paths, self.exclude_paths)

    def _path_lock(self, path):
        with self.path_locks_lock:
            lock = self.path_locks.get(path)
            if lock is None:
                lock = threading.Lock()
                self.path_locks[path] = lock
            return lock


class ICloudFS(Fuse):
    # How often to start again when a file gets a new version from iCloud just
    # after the last one was downloaded.
    NEW_VERSION_TRIES = 5

    # The startup network wait sleeps and reads the clock through these, so
    # tests can replace them.
    def _sleep(self, seconds):
        # Ends early when a stop is requested: the control thread, not this
        # one, receives the stop signal.
        self.stopping.wait(seconds)
    _monotonic = staticmethod(time.monotonic)
    # Why the last init_icloud() failed: {"reason", "exc_type", "at"}.
    auth_failure = None
    # The config file main() read; the advice for a rejected password names it.
    config_path = None
    # Read by the status publisher (icloud_status.py), which main() starts
    # unless status_file is false.
    status_publisher = None
    control_thread = None
    mounted_at = None
    network_wait_attempt = None
    manual_sync_running = False
    # When a write, truncate or utime last changed a file (time.time()). Set
    # on every call, which is too often for one status event each; the status
    # publisher reads it.
    local_change_at = None

    def __init__(self, *args, **kw):
        super(ICloudFS, self).__init__(*args, **kw)
        self.logger = logging.getLogger("icloud")
        self.username = None
        self.password = None
        self.cache_dir = None
        self.api = None
        self.mirror = None
        self.state = None
        self.sync_engine = None
        # Set once init_local_cache() has returned or raised.
        self.startup_done = threading.Event()
        # "Sync Now" requests, served one at a time by the icloud-manual thread.
        self.sync_requested = threading.Event()
        self.stopping = threading.Event()
        self.sync_marker_path = SYNC_MARKER_PATH

    def _log_file_op(self, op, path=None, level=logging.INFO, **fields):
        payload = {}
        if path is not None:
            payload["path"] = path
        payload.update(fields)
        if op in icloud_status.UNQUEUED_FILE_OPS:
            # Refused ones carry a reason; local-only ones log at DEBUG.
            if level >= logging.INFO and "reason" not in fields:
                self.local_change_at = time.time()
        else:
            icloud_status.note("file-op:" + op, payload, level)
        details = " ".join(f"{key}={value!r}" for key, value in payload.items() if value is not None)
        if details:
            self.logger.log(level, "file-op %s %s", op, details)
            return
        self.logger.log(level, "file-op %s", op)

    # -- Local-only desktop trash (/.Trash, /.Trash-<uid>) -------------------
    #
    # File managers trash files by renaming them into these directories. They
    # are served purely from the local mirror: nothing in them is tracked or
    # uploaded. Renaming a synced file *into* trash deletes it from iCloud
    # Drive (moved to iCloud's Recently Deleted); renaming *out of* trash
    # (restore) uploads it again as a new file.

    def _local_only_errno(self, operation, path, func):
        try:
            result = func()
            self._log_file_op(operation, path, level=logging.DEBUG, local_only=True)
            return 0 if result is None else result
        except OSError as exc:
            return -(exc.errno or errno.EIO)
        except Exception as exc:
            self.logger.error("Error in local-only %s for %s: %s", operation, path, exc)
            return -errno.EIO

    def _cannot_replace(self, oldpath, newpath):
        """Return the error for renaming *oldpath* over what is at *newpath*, or 0. Programs such as mv rely on it."""
        is_folder = self.mirror.is_dir(oldpath)
        if not self.mirror.is_dir(newpath):
            return errno.ENOTDIR if is_folder and self.mirror.exists(newpath) else 0
        if not is_folder:
            return errno.EISDIR
        return errno.ENOTEMPTY if self.mirror.listdir(newpath) else 0

    def _move_into_local_trash(self, oldpath, newpath):
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("unlink", oldpath):
            return -errno.EACCES
        with self.state.lock:
            entry = self.state.get_entry(oldpath) or self.sync_engine.track_untracked(oldpath)
        if not entry:
            return -errno.ENOENT

        subtree = self.state._fetch_subtree(normalize_icloud_path(oldpath))
        for item in subtree:
            if not item["tombstone"] and not self._mutation_allowed("unlink", item["path"]):
                return -errno.EACCES
        # The local trash must hold real bytes so a restore never uploads an
        # empty placeholder. Download anything that is still remote-only.
        for item in subtree:
            if is_placeholder(item):
                try:
                    self.sync_engine.ensure_local_file(item["path"])
                except Exception as exc:
                    self.logger.error("Failed downloading %s before trashing: %s", item["path"], exc)
                    return -errno.EIO

        try:
            with self.state.lock:
                # Read again: downloading recorded checksums, and a check may
                # have found new files or versions meanwhile.
                entry = self.state.get_entry(oldpath)
                if not entry:
                    return -errno.ENOENT
                subtree = self.state._fetch_subtree(normalize_icloud_path(oldpath))
                if any(is_placeholder(item) for item in subtree):
                    raise RuntimeError("iCloud has new contents for it that are not downloaded yet")
                in_the_way = self._cannot_replace(oldpath, newpath)
                if in_the_way:
                    return -in_the_way
                self.mirror.remove_tree(newpath)
                tombstones = []
                deleted_too = self.state.deleted_with(entry)
                for item in subtree:
                    # Children normally go to iCloud's trash with their parent folder.
                    # A child moved in from elsewhere whose move has not synced yet
                    # still lives at its old remote location, so trash it separately.
                    # (remove_subtree() keeps the delete of one that was deleted.)
                    item["deleted_with_folder"] = bool(entry["remote_drivewsid"] and deleted_too(item))
                    if item["remote_drivewsid"] and not item["deleted_with_folder"] and not item["tombstone"]:
                        tombstones.append(item)
                with self.sync_engine.renamed(oldpath, newpath):
                    self.state.remove_subtree(normalize_icloud_path(oldpath))
                    for item in tombstones:
                        self.state.upsert_entry({**item, "tombstone": True, "dirty": True})
                        self.state.queue_op("delete", item["path"])
                self._remember_trashed(newpath, subtree)
            self._log_file_op("trash", oldpath, target_path=newpath, remote_deletes=len(tombstones))
            return 0
        except Exception as exc:
            self.logger.error("Error moving %s to local trash %s: %s", oldpath, newpath, exc)
            return -errno.EIO

    def _remember_trashed(self, trash_path, entries):
        remembered = self.state.trashed_entries
        with self.state.lock:
            remembered.pop(trash_path, None)
            remembered[trash_path] = entries
            while len(remembered) > 20:
                del remembered[next(iter(remembered))]

    def _restore_from_local_trash(self, oldpath, newpath):
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("create", newpath):
            return -errno.EACCES
        if not self.mirror.exists(oldpath):
            return -errno.ENOENT
        try:
            # Read in the trash, where nothing else changes it.
            restored = []
            root_local = self.mirror.local_path(oldpath)
            if os.path.isdir(root_local):
                for dirpath, dirnames, filenames in os.walk(root_local):
                    dirnames.sort()
                    rel = os.path.relpath(dirpath, root_local)
                    folder = "" if rel == "." else "/" + rel
                    restored.append((folder, "folder"))
                    for name in sorted(filenames):
                        restored.append((folder + "/" + name, "file"))
            else:
                restored.append(("", "file"))
            restored = [
                (
                    normalize_icloud_path(newpath + inside),
                    entry_type,
                    self.mirror.stat_local(oldpath + inside),
                    None if entry_type == "folder" else self.mirror.file_sha256(oldpath + inside),
                )
                for inside, entry_type in restored
            ]

            # One step, as a check may find the deleted item on iCloud, and the
            # uploader may be finishing its delete right now.
            with self.state.lock:
                if not self.mirror.is_dir(os.path.dirname(newpath)):
                    return -errno.ENOENT
                in_the_way = self._cannot_replace(oldpath, newpath)
                if in_the_way:
                    return -in_the_way
                trashed = self.state.trashed_entries.get(oldpath, [])
                if self.mirror.exists(newpath):
                    self.mirror.remove_tree(newpath)
                    existing = self.state.get_entry(newpath)
                    if existing:
                        if existing["remote_drivewsid"] in (None, *(item["remote_drivewsid"] for item in trashed)):
                            # One that is in trashed was changed on iCloud, and came
                            # back here: the upload finds that and keeps both.
                            self.state.remove_subtree(newpath)
                        else:
                            self.state.mark_tombstone(newpath)
                before = {entry["path"]: entry for entry in trashed if not entry["tombstone"]}
                with self.sync_engine.renamed(oldpath, newpath):
                    for path, entry_type, stats, checksum in restored:
                        self._track_restored(path, entry_type, stats, checksum, newpath, before)
                    self._delete_again(newpath, trashed)
                self.state.trashed_entries.pop(oldpath, None)
            self._log_file_op("restore", oldpath, target_path=newpath, entries=len(restored))
            return 0
        except Exception as exc:
            self.logger.error("Error restoring %s from local trash to %s: %s", oldpath, newpath, exc)
            return -errno.EIO

    def _delete_again(self, root, trashed):
        """Bring back the unsent deletes of what was in the folder restored to *root*, if it is the one iCloud still has.

        They were dropped when the folder was moved to the trash. The caller holds state.lock.
        """
        for entry in trashed:
            if not entry["tombstone"]:
                continue
            synced_path = self._still_in_folder(entry, root, trashed)
            if (
                synced_path
                and not self.state.get_entry(entry["path"])
                and not self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
            ):
                self.state.upsert_entry({**entry, "synced_path": synced_path})

    def _still_in_folder(self, entry, root, trashed):
        """Return where iCloud has *entry*, if it was to be deleted with the folder *root* and that is still there."""
        before = next((item for item in trashed if item["path"] == root and not item["tombstone"]), None)
        folder = self.state.get_entry(root)
        if (
            not entry["deleted_with_folder"]
            or not before
            or not folder
            or folder["remote_drivewsid"] != before["remote_drivewsid"]
        ):
            return None
        # It may have got another name meanwhile (see _rename_aside()).
        return folder["synced_path"] + (entry["synced_path"] or entry["path"])[len(before["synced_path"] or root) :]

    def _track_restored(self, path, entry_type, stats, checksum, root, before):
        """Track one item restored from the trash to *root* or below. The caller holds state.lock.

        *before* has the entries that were trashed with it, by path.
        """
        known = before.get(path)
        if known and known["remote_drivewsid"] and known["type"] == entry_type:
            # The entry whose delete would have taken this one along: its own,
            # or its folder's (see _move_into_local_trash()).
            deleted = self.state.get_entry_by_remote_id(known["remote_drivewsid"])
            if deleted is None:
                synced_path = self._still_in_folder(known, root, before.values())
                unsent = synced_path is not None
                if unsent:
                    known = {**known, "synced_path": synced_path}
            else:
                unsent = deleted["tombstone"]
                if unsent:
                    self.state.remove_entry(deleted["path"])
                    # iCloud may have it under another name meanwhile (see
                    # _rename_aside()), or with the contents of a file that
                    # took its place here and was deleted too.
                    known = {
                        **known,
                        "synced_path": deleted["synced_path"],
                        "remote_etag": deleted["remote_etag"],
                        "remote_stamp": deleted["remote_stamp"],
                        "local_sha256": deleted["local_sha256"],
                    }
            if unsent:
                # That delete never reached iCloud, so the item is still
                # there, and it is what it was before.
                self.state.set_aside_deletes(path)
                # Not if its folder was deleted and created again, for example.
                moved = not self.state.is_in_place(path, known["synced_path"])
                self.state.upsert_entry(
                    {
                        **known,
                        "hydrated": True,
                        "dirty": known["dirty"] or known["local_sha256"] != checksum or moved,
                        "size": 0 if entry_type == "folder" else stats.st_size,
                        "mtime": int(stats.st_mtime),
                        "local_sha256": checksum if known["local_sha256"] == checksum else None,
                        # A crawl running now may have seen it deleted.
                        "last_synced_at": int(time.time()),
                    }
                )
                return
        existing = self.state.get_entry(path)
        if existing and existing["tombstone"] and existing["type"] == entry_type == "file":
            # Restored before the remote delete synced (undo): cancel
            # the delete and treat the restored bytes as an update to
            # the same iCloud item.
            self.state.upsert_entry(
                {
                    **existing,
                    "tombstone": False,
                    "dirty": True,
                    "hydrated": True,
                    "size": 0 if entry_type == "folder" else stats.st_size,
                    "mtime": int(stats.st_mtime),
                    "local_sha256": checksum if existing["local_sha256"] == checksum else None,
                }
            )
            self.state.queue_op("update", path)
            return
        self.state.set_aside_deletes(path)
        self.state.upsert_entry(
            {
                "path": path,
                "type": entry_type,
                "parent_path": os.path.dirname(path) or "/",
                "size": 0 if entry_type == "folder" else stats.st_size,
                "mtime": int(stats.st_mtime),
                "hydrated": True,
                "dirty": True,
                "tombstone": False,
                "local_sha256": checksum,
                "synced_path": None,
            }
        )
        self.state.queue_op("mkdir" if entry_type == "folder" else "create", path)

    def _is_untracked_file(self, path):
        """Say whether a file is here that isn't being synced (see track_untracked()). The caller holds state.lock."""
        return not self.state.get_entry(path) and os.path.isfile(self.mirror.local_path(path))

    def _mutation_allowed(self, operation, *paths):
        if self.sync_engine is None:
            self._log_file_op(
                operation,
                level=logging.WARNING,
                reason="sync-engine-unavailable",
            )
            return False

        if all(self.sync_engine._path_allowed(path) for path in paths):
            return True

        self._log_file_op(
            operation,
            paths=", ".join(paths),
            level=logging.WARNING,
            reason="path-policy",
        )
        return False

    def _note_api_error(self, exc, op, path):
        """Let the sync engine, if there is one, track session-wide iCloud failures. Here, only downloads fail."""
        if self.sync_engine is not None:
            self.sync_engine._note_api_error(exc, op, path, is_download=True)

    def shutdown(self):
        self.set_status_phase("stopping")
        self.stopping.set()
        self.sync_requested.set()  # wakes the icloud-manual thread so it exits
        if self.sync_engine is not None:
            self.sync_engine.shutdown()
        if self.status_publisher is not None:
            # The last write says phase=stopped. A stop signal exits the
            # process right after this, so it is not left to main().
            self.status_publisher.stop(final=True)

    def set_status_phase(self, phase, detail=None):
        """Tell the status publisher, if there is one, which phase the driver is in."""
        if self.status_publisher is not None:
            self.status_publisher.set_phase(phase, detail)

    def fsinit(self):
        # libfuse calls this once the folder is mounted.
        self.mounted_at = time.time()
        self.set_status_phase("running")

    def fsdestroy(self):
        # libfuse calls this when the folder is unmounted.
        self.mounted_at = None

    def request_remote_refresh(self):
        if self.sync_engine is None:
            self.logger.warning("Remote refresh requested before sync engine was initialized")
            return
        self.sync_engine.request_remote_refresh()

    def request_sync(self):
        """Ask for a "Sync Now" run. Called on the signal thread; never blocks."""
        self.logger.info("sync sync-requested")
        self.sync_requested.set()

    def start_manual_sync_worker(self):
        thread = threading.Thread(target=self._manual_sync_loop, name="icloud-manual", daemon=True)
        thread.start()
        return thread

    def _manual_sync_loop(self):
        while not self.stopping.is_set():
            self.sync_requested.wait()
            # Requests made during startup run once startup has finished.
            self.startup_done.wait()
            if self.stopping.is_set():
                break
            # Cleared before the run starts, so any number of requests made
            # while it runs add up to exactly one more run.
            self.sync_requested.clear()
            self._run_manual_sync()

    def _run_manual_sync(self):
        started_at = time.time()
        started_monotonic = time.monotonic()
        engine = self.sync_engine
        self.manual_sync_running = True
        if engine is None:
            self.logger.warning("Sync requested, but not signed in to iCloud; nothing to sync")
            result = {
                "ok": False,
                "refresh_ok": False,
                "uploads_remaining": 0,
                "error": "not signed in",
                "advice": self._sign_in_advice(),
            }
        else:
            try:
                result = engine.run_manual_sync()
            except Exception as exc:
                self.logger.exception("Manual sync failed")
                result = {"ok": False, "refresh_ok": False, "uploads_remaining": 0, "error": short_error(exc)}
        self.manual_sync_running = False
        try:
            write_sync_marker(self.sync_marker_path, result, started_at, started_monotonic)
        except OSError as exc:
            self.logger.error("Could not write sync result to %s: %s", self.sync_marker_path, exc)

    def init_icloud(self, username, password, cache_dir, cookie_dir=None, require_session=True):
        """Initialise iCloud API connection.

        If *require_session* is False (the default when called from the systemd
        service path), errors reaching iCloud are retried for up to
        STARTUP_NETWORK_WAIT_SECONDS. If signing in still fails, self.api is
        set to None, self.auth_failure records why, and the log says what to do,
        rather than crashing the process.  The FUSE layer will return EACCES
        for writes until the service restarts with a session, for example
        after './icloudctl reauth'.
        """
        self.username = username
        self.password = password
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        if cookie_dir:
            os.makedirs(cookie_dir, exist_ok=True)

        def sign_in():
            # Resolve Apple account partition (fixes 421 redirect for non-default shards)
            import requests as _req
            _r = _req.post("https://setup.icloud.com/setup/ws/1/validate", json={}, timeout=10)
            _partition = _r.headers.get("x-apple-user-partition")

            self.api = PyiCloudService(username, password,
                                       cookie_directory=cookie_dir,
                                       authenticate=False)
            self.api.session.mount("https://", ICloudAdapter())
            if _partition:
                self.api._setup_endpoint = (
                    f"https://p{_partition}-setup.icloud.com/setup/ws/1"
                )
            self.api.authenticate()

        try:
            if require_session:
                sign_in()  # Interactive runs fail fast.
            else:
                self._retry_while_offline(sign_in)
            if self.api.requires_2fa:
                if sys.stdin.isatty():
                    print("Two-factor authentication required.")
                    code = input("Enter the verification code: ").strip()
                    result = self.api.validate_2fa_code(code)
                    print("Result: %s" % result)
                    if result and not self.api.is_trusted_session:
                        self.api.trust_session()
                else:
                    raise ReauthRequired(
                        "2FA required, but no interactive terminal is available. "
                        "Run './icloudctl reauth' to establish a trusted session."
                    )

            if self.api.requires_2sa:
                if sys.stdin.isatty():
                    print("Two-step authentication required.")
                    devices = self.api.trusted_devices
                    for index, device in enumerate(devices):
                        label = device.get("deviceName") or f"SMS to {device.get('phoneNumber', 'unknown')}"
                        print(f"{index}: {label}")
                    selected = int(input("Select device index: ").strip() or "0")
                    device = devices[selected]
                    self.api.send_verification_code(device)
                    code = input("Enter the verification code: ").strip()
                    if not self.api.validate_verification_code(device, code):
                        raise RuntimeError("Failed to verify 2SA code")
                else:
                    raise ReauthRequired(
                        "2SA required, but no interactive terminal is available. "
                        "Run './icloudctl reauth' to establish a trusted session."
                    )

            if self.api.requires_2fa or self.api.requires_2sa:
                raise ReauthRequired("Additional authentication still required after code verification.")

        except Exception as exc:
            detail = str(exc)
            cause = exc.__cause__
            if cause is not None and str(cause) not in detail:
                # pyicloud raises "Invalid email/password combination." from any
                # failed sign-in request, server errors included; show which.
                detail = "%s (%s)" % (detail, _error_summary(cause))
            self.logger.error("Failed to connect to iCloud: %s", detail)
            self.auth_failure = {
                "reason": _sign_in_failure_reason(exc),
                "exc_type": type(exc).__name__,
                "at": time.time(),
            }
            if require_session:
                raise
            # Non-fatal path: park in unauthenticated state.  The FUSE layer
            # will return EACCES for all operations; the service stays up and
            # won't trigger Apple's lockout by crash-looping.
            self.logger.error("Service starting in UNAUTHENTICATED mode. %s", self._sign_in_advice())
            self.api = None

    def _sign_in_advice(self):
        """Return what to do about the missing iCloud session, for log messages."""
        reason = (self.auth_failure or {}).get("reason")
        advice = SIGN_IN_ADVICE.get(reason, SIGN_IN_ADVICE["unknown"])
        return advice.format(config_path=self.config_path or "the config file")

    def _retry_while_offline(self, func):
        """Call *func*, retrying while iCloud can't be reached.

        Only errors that classify_icloud_error() calls "network" are retried,
        after 5, 10, 20 and 40 seconds and then at most every 60, until
        STARTUP_NETWORK_WAIT_SECONDS have passed since the first attempt.
        Anything else is raised at once: retrying a rejected sign-in could trip
        Apple's account lockout.
        """
        started = self._monotonic()
        attempt = 1
        try:
            while True:
                try:
                    return func()
                except Exception as exc:
                    remaining = STARTUP_NETWORK_WAIT_SECONDS - (self._monotonic() - started)
                    if remaining <= 0 or classify_icloud_error(exc) != "network":
                        raise
                    delay = min(60, 5 * 2 ** (attempt - 1), math.ceil(remaining))
                    self.logger.warning(
                        "Can't reach iCloud yet (attempt %s): %s; retrying in %ss", attempt, exc, delay
                    )
                    # Shown in the status file until signing in succeeds or gives up.
                    self.network_wait_attempt = attempt
                    self._sleep(delay)
                    if self.stopping.is_set():
                        raise
                attempt += 1
        finally:
            self.network_wait_attempt = None

    def _is_authenticated(self):
        """Return True if a live iCloud session is available."""
        return self.api is not None

    def _is_directory_type(self, entry_type):
        """Return True for directory-like entry types, even in offline mode."""
        return entry_type in DIRECTORY_NODE_TYPES

    def init_local_cache(
        self,
        cache_dir,
        warmup_mode,
        conflict_mode,
        upload_interval_seconds,
        remote_refresh_interval_seconds,
        warmup_workers,
        sync_paths=None,
        exclude_paths=None,
        auto_sync=True,
        revalidate_on_open=False,
        revalidate_ttl_seconds=30,
    ):
        self.mirror = LocalMirror(cache_dir)
        state_path = os.path.join(cache_dir, "state.sqlite3")
        self.state = SyncState(state_path)
        if not self._is_authenticated():
            self.logger.warning(
                "Skipping sync engine start — no iCloud session.  "
                "FUSE will serve cached data read-only until re-authenticated."
            )
            return
        self.sync_engine = ICloudSyncEngine(
            self.api,
            self.mirror,
            self.state,
            self.logger,
            warmup_mode=warmup_mode,
            conflict_mode=conflict_mode,
            upload_interval_seconds=upload_interval_seconds,
            remote_refresh_interval_seconds=remote_refresh_interval_seconds,
            warmup_workers=warmup_workers,
            sync_paths=sync_paths,
            exclude_paths=exclude_paths,
            auto_sync=auto_sync,
            revalidate_on_open=revalidate_on_open,
            revalidate_ttl_seconds=revalidate_ttl_seconds,
        )
        # shutdown() sets stopping before it looks for an engine to stop, so a
        # stop request is either seen here or stops this engine.
        if self.stopping.is_set():
            return
        self.sync_engine.start()

    def getattr(self, path):
        now = int(time.time())
        entry = self.state.get_entry(path) if self.state else None
        attrs = Stat()

        if path == "/":
            try:
                stats = self.mirror.stat_local(path)
                self._apply_os_stat(attrs, stats)
            except Exception:
                attrs.st_mode = stat.S_IFDIR | 0o755
                attrs.st_nlink = 2
                attrs.st_size = 0
                attrs.st_ctime = now
                attrs.st_mtime = now
                attrs.st_atime = now
                attrs.st_uid = os.getuid()
                attrs.st_gid = os.getgid()
            return attrs

        if self.mirror and self.mirror.exists(path):
            stats = self.mirror.stat_local(path)
            self._apply_os_stat(attrs, stats)
            if entry and entry["type"] == "file" and not entry["hydrated"]:
                attrs.st_size = entry["size"]
                attrs.st_mtime = entry["mtime"]
                attrs.st_ctime = entry["mtime"]
            return attrs

        if entry and not entry["tombstone"] and not is_desktop_trash_path(path):
            is_directory = self._is_directory_type(entry["type"])
            attrs.st_mode = (stat.S_IFDIR | 0o755) if is_directory else (stat.S_IFREG | 0o644)
            attrs.st_nlink = 2 if is_directory else 1
            attrs.st_size = entry["size"]
            attrs.st_ctime = entry["mtime"] or now
            attrs.st_mtime = entry["mtime"] or now
            attrs.st_atime = now
            attrs.st_uid = os.getuid()
            attrs.st_gid = os.getgid()
            return attrs

        return -errno.ENOENT

    def readdir(self, path, offset):
        if not self.mirror.exists(path) or not self.mirror.is_dir(path):
            return -errno.ENOENT

        self._log_file_op("readdir", path, level=logging.DEBUG)
        if self.sync_engine is not None:
            # Opt-in (revalidate_on_open): check iCloud before listing, if it answers quickly.
            self.sync_engine.note_folder_opened(path)
            self.sync_engine.wait_for_folder_check(path)
            # The check may have found that the folder was deleted.
            if not self.mirror.is_dir(path):
                return -errno.ENOENT
        entries = [".", ".."] + sorted(self.mirror.listdir(path))
        for entry in entries:
            yield fuse.Direntry(entry)

    def open(self, path, flags):
        self._log_file_op("open", path, level=logging.DEBUG, flags=flags)
        if is_desktop_trash_path(path):
            if not self.mirror.exists(path):
                if not flags & os.O_CREAT:
                    return -errno.ENOENT
                return self._local_only_errno("create", path, lambda: self.mirror.create_file(path))
            if flags & os.O_TRUNC:
                return self._local_only_errno("truncate", path, lambda: self.mirror.truncate(path, 0))
            return 0
        if flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_TRUNC):
            if not self._is_authenticated() or not self._mutation_allowed("open", path):
                return -errno.EACCES
        if not self.state.get_entry(path):
            if flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_TRUNC):
                return self.create(path, flags)
            with self.state.lock:
                readable = self._is_untracked_file(path) and not self.mirror.has_only_zeros(path)
                return 0 if readable else -errno.ENOENT

        entry = self.state.get_entry(path)
        if (
            entry
            and entry["type"] == "file"
            and entry["hydrated"]
            and not entry["dirty"]
            and not (flags & os.O_TRUNC)
            and self.sync_engine is not None
            and self._is_authenticated()
        ):
            # Opt-in (revalidate_on_open): pull a newer remote version, if any,
            # before serving the cached copy. Fails open to the cached copy.
            self.sync_engine.note_folder_opened(os.path.dirname(path) or "/")
            self.sync_engine.revalidate_file(path)
            return 0
        if entry and is_placeholder(entry):
            if not self._is_authenticated() or self.sync_engine is None:
                # No session: serve what we have locally; remote files return EIO
                if not self.mirror.exists(path):
                    self.logger.warning(
                        "Cannot hydrate %s: no iCloud session. %s", path, self._sign_in_advice()
                    )
                    return -errno.EIO
                return 0
            if not self.sync_engine._path_allowed(path):
                # Never downloaded, so there is nothing to read.
                self._log_file_op("open", path, level=logging.DEBUG, reason="path-policy")
                return -errno.EACCES
            try:
                self.sync_engine.ensure_local_file(path)
            except Exception as exc:
                self._note_api_error(exc, "open", path)
                self.logger.error("Failed hydrating on open for %s: %s", path, exc)
                return -errno.EIO
        return 0

    def create(self, path, flags, mode=0o644):  # fuse-python passes them in this order.
        if is_desktop_trash_path(path):
            return self._local_only_errno("create", path, lambda: self.mirror.create_file(path))
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("create", path):
            return -errno.EACCES
        try:
            with self.state.lock:
                deleted = self.state.get_entry(path)
                exists = deleted is not None and not deleted["tombstone"]
                if not exists:
                    if not self.mirror.is_dir(os.path.dirname(path)):
                        return -errno.ENOENT
                    self.sync_engine.note_written(path)
                    self.mirror.create_file(path)
                    stats = self.mirror.stat_local(path)
                    # Created again before its delete was sent: a new version of
                    # the same iCloud file.
                    if not (deleted and deleted["type"] == "file"):
                        self.state.set_aside_deletes(path)
                        deleted = {"synced_path": None}
                    self.state.upsert_entry(
                        {
                            **deleted,
                            "path": path,
                            "type": "file",
                            "parent_path": os.path.dirname(path) or "/",
                            "size": stats.st_size,
                            "mtime": int(stats.st_mtime),
                            "hydrated": True,
                            "dirty": True,
                            "tombstone": False,
                            "local_sha256": None,
                        }
                    )
            if exists:
                # A check has just found it on iCloud.
                return self._open_instead_of_create(path, flags)
            self.state.queue_op("create", path)
            self._log_file_op("create", path, mode=oct(mode), flags=flags)
            return 0
        except Exception as exc:
            self.logger.error("Error creating file %s: %s", path, exc)
            return -errno.EIO

    def _open_instead_of_create(self, path, flags):
        if flags & os.O_EXCL:
            return -errno.EEXIST
        opened = self.open(path, flags & ~os.O_CREAT)
        return opened or (self.truncate(path, 0) if flags & os.O_TRUNC else 0)

    def read(self, path, size, offset):
        entry = self.state.get_entry(path)
        if is_desktop_trash_path(path):
            if entry and is_placeholder(entry):
                return -errno.EIO  # From an older version; see _forget_desktop_trash_entries().
            try:
                return self.mirror.read(path, size, offset)
            except OSError as exc:
                return -(exc.errno or errno.EIO)
        if not entry:
            with self.state.lock:
                if self._is_untracked_file(path):
                    return self._local_only_errno("read", path, lambda: self.mirror.read(path, size, offset))
            return -errno.ENOENT
        if entry["type"] != "file" or entry["tombstone"]:
            return -errno.ENOENT

        try:
            for _ in range(self.NEW_VERSION_TRIES):
                if not entry["hydrated"]:
                    if self.sync_engine is None:
                        # No session — cannot hydrate; if placeholder exists it has no data
                        self.logger.warning(
                            "Cannot hydrate %s: no iCloud session. %s", path, self._sign_in_advice()
                        )
                        return -errno.EIO
                    self.sync_engine.ensure_local_file(path)
                with self.state.lock:
                    entry = self.state.get_entry(path)
                    if not entry or entry["tombstone"]:
                        return -errno.ENOENT
                    if entry["hydrated"]:
                        self._log_file_op("read", path, level=logging.DEBUG, size=size, offset=offset)
                        return self.mirror.read(path, size, offset)
            raise RuntimeError("it keeps changing on iCloud")
        except Exception as exc:
            self._note_api_error(exc, "read", path)
            self.logger.error("Error reading %s: %s", path, exc)
            return -errno.EIO

    def write(self, path, buf, offset):
        if is_desktop_trash_path(path):
            try:
                return self.mirror.write(path, buf, offset)
            except OSError as exc:
                return -(exc.errno or errno.EIO)
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("write", path):
            return -errno.EACCES
        written = self._change_contents(
            "write", path, lambda: self.mirror.write(path, buf, offset), needs_rest=offset > 0
        )
        if written >= 0:
            self._log_file_op("write", path, size=len(buf), offset=offset, written=written)
        return written

    def _change_contents(self, op, path, change, needs_rest):
        """Change the file at *path* with *change* and record that; return its result or a negative errno.

        *needs_rest* says whether the file keeps something of what was in it.
        """
        for _ in range(self.NEW_VERSION_TRIES):
            entry = self.state.get_entry(path)
            if entry and not entry["hydrated"]:
                try:
                    self.sync_engine.ensure_local_file(path)
                except Exception as exc:
                    self._note_api_error(exc, op, path)
                    self.logger.error("Failed hydrating before %s %s: %s", op, path, exc)
                    return -errno.EIO
            try:
                with self.state.lock:
                    entry = self.state.get_entry(path)
                    if entry and is_placeholder(entry):
                        continue  # iCloud has another version since.
                    if entry and entry["type"] != "file":
                        return -errno.EISDIR
                    if not self.mirror.exists(path) and (
                        needs_rest or not self.mirror.is_dir(os.path.dirname(path))
                    ):
                        return -errno.ENOENT  # Deleted on iCloud while a program had it open.
                    if entry and (not entry["dirty"] or entry["local_sha256"]):
                        # First, so that a crash in between can't leave a change that nobody knows of.
                        self.state.mark_dirty(path, new_contents=True)
                    self.sync_engine.note_written(path)
                    result = change()
                    stats = self.mirror.stat_local(path)
                    if entry:
                        self.state.mark_dirty(path, stats.st_size, int(stats.st_mtime), new_contents=True)
                    else:
                        self.state.upsert_entry(
                            {
                                "path": path,
                                "type": "file",
                                "parent_path": os.path.dirname(path) or "/",
                                "size": stats.st_size,
                                "mtime": int(stats.st_mtime),
                                "hydrated": True,
                                "dirty": True,
                                "tombstone": False,
                                "synced_path": None,
                            }
                        )
                    self.state.queue_op("update", path)
                    return result or 0
            except Exception as exc:
                self.logger.error("Error in %s of %s: %s", op, path, exc)
                return -errno.EIO
        self.logger.error("Error in %s of %s: it keeps changing on iCloud", op, path)
        return -errno.EIO

    def flush(self, path):
        return 0

    def release(self, path, flags):
        if flags & (os.O_WRONLY | os.O_RDWR) and self.sync_engine is not None:
            self.sync_engine.note_closed(path)
        return 0

    def mkdir(self, path, mode):
        if is_desktop_trash_path(path):
            def make():
                self.mirror.ensure_dir(path)
                os.chmod(self.mirror.local_path(path), mode & 0o7777)
            return self._local_only_errno("mkdir", path, make)
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("mkdir", path):
            return -errno.EACCES
        try:
            with self.state.lock:
                existing = self.state.get_entry(path)
                if existing and not existing["tombstone"]:
                    return -errno.EEXIST  # A check has just found it on iCloud.
                if not self.mirror.is_dir(os.path.dirname(path)):
                    return -errno.ENOENT
                self.mirror.ensure_dir(path)
                stats = self.mirror.stat_local(path)
                # A folder that had this name still has to be deleted, with what is in it.
                self.state.set_aside_deletes(path)
                self.state.upsert_entry(
                    {
                        "path": path,
                        "type": "folder",
                        "parent_path": os.path.dirname(path) or "/",
                        "size": 0,
                        "mtime": int(stats.st_mtime),
                        "hydrated": True,
                        "dirty": True,
                        "tombstone": False,
                        "synced_path": None,
                    }
                )
            self.state.queue_op("mkdir", path)
            self._log_file_op("mkdir", path, mode=oct(mode))
            return 0
        except Exception as exc:
            self.logger.error("Error creating directory %s: %s", path, exc)
            return -errno.EIO

    def rmdir(self, path):
        if is_desktop_trash_path(path):
            return self._local_only_errno("rmdir", path, lambda: self.mirror.remove_dir(path))
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("rmdir", path):
            return -errno.EACCES
        try:
            with self.state.lock:
                entry = self.state.get_entry(path)
                if not entry and not self.mirror.is_dir(path):
                    return -errno.ENOENT
                self.mirror.remove_dir(path)
                if entry and entry["remote_drivewsid"]:
                    self.state.mark_tombstone(path)
                    self.state.queue_op("delete", path)
                else:
                    self.state.remove_subtree(path)
            self._log_file_op("rmdir", path)
            return 0
        except OSError as exc:
            if exc.errno:
                return -exc.errno
            self.logger.error("Error removing directory %s: %s", path, exc)
            return -errno.EIO

    def unlink(self, path):
        if is_desktop_trash_path(path):
            return self._local_only_errno("unlink", path, lambda: self.mirror.remove_file(path))
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("unlink", path):
            return -errno.EACCES
        try:
            with self.state.lock:
                entry = self.state.get_entry(path)
                if not entry and not self._is_untracked_file(path):
                    return -errno.ENOENT
                if self.mirror.exists(path):
                    self.mirror.remove_file(path)
                if not entry:
                    pass
                elif self.state.inherit_identity(entry):
                    pass
                elif entry["remote_drivewsid"]:
                    self.state.mark_tombstone(path)
                    self.state.queue_op("delete", path)
                else:
                    self.state.remove_entry(path)
            self._log_file_op("unlink", path)
            return 0
        except OSError as exc:
            if exc.errno:
                return -exc.errno
            self.logger.error("Error unlinking %s: %s", path, exc)
            return -errno.EIO

    def rename(self, oldpath, newpath):
        old_local, new_local = is_desktop_trash_path(oldpath), is_desktop_trash_path(newpath)
        if old_local and new_local:
            def move():
                in_the_way = self._cannot_replace(oldpath, newpath)
                if in_the_way:
                    return -in_the_way
                self.mirror.remove_tree(newpath)
                self.mirror.rename_path(oldpath, newpath)
            return self._local_only_errno("rename", oldpath, move)
        if new_local:
            return self._move_into_local_trash(oldpath, newpath)
        if old_local:
            return self._restore_from_local_trash(oldpath, newpath)
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("rename", oldpath, newpath):
            return -errno.EACCES
        sync_engine = self.sync_engine
        state = self.state
        if sync_engine is None or state is None:
            return -errno.EACCES
        if normalize_icloud_path(oldpath) == normalize_icloud_path(newpath):
            return 0 if state.get_entry(oldpath) else -errno.ENOENT

        try:
            # One step for the uploader, which takes a file that is missing for
            # a deleted one, and for a check, which may add something to a folder.
            with state.lock:
                entry = state.get_entry(oldpath) or sync_engine.track_untracked(oldpath)
                if not entry or not self.mirror.is_dir(os.path.dirname(newpath)):
                    return -errno.ENOENT
                is_directory = sync_engine._is_directory_type(entry["type"])
                replaced = state.get_entry(newpath)
                in_the_way = self._cannot_replace(oldpath, newpath)
                if in_the_way:
                    return -in_the_way
                if self.mirror.is_dir(newpath) and replaced and replaced["remote_drivewsid"]:
                    return -errno.ENOTEMPTY  # On iCloud, it may have got files since.

                over_file = not is_directory and replaced and replaced["type"] == "file"
                if not over_file:
                    if is_directory:
                        old_root = normalize_icloud_path(oldpath)
                        new_root = normalize_icloud_path(newpath)
                        for descendant in state._fetch_subtree(old_root):
                            source_path = normalize_icloud_path(descendant["path"])
                            suffix = source_path[len(old_root) :]
                            target_path = normalize_icloud_path(new_root + suffix)
                            if not self._mutation_allowed("rename", source_path, target_path):
                                return -errno.EACCES
                    if self.mirror.exists(newpath):
                        self.mirror.remove_tree(newpath)
                        if replaced:
                            if replaced["remote_drivewsid"]:
                                state.mark_tombstone(newpath)
                            else:
                                state.remove_subtree(newpath)
                    with sync_engine.renamed(oldpath, newpath):
                        state.rename_tree(oldpath, newpath, root_dirty=True)
                        state.queue_op("rename", oldpath, newpath)
                    sync_engine.note_renamed(oldpath, newpath)
            if over_file:
                return self._rename_over_file(oldpath, newpath)
            self._log_file_op("rename", oldpath, target_path=newpath)
            return 0
        except Exception as exc:
            self.logger.error("Error renaming %s to %s: %s", oldpath, newpath, exc)
            return -errno.EIO

    def _rename_over_file(self, oldpath, newpath):
        """Rename a file over a tracked one, or one whose delete has yet to be sent.

        This is how many programs save: they write a temporary file first.
        """
        try:
            self.sync_engine.ensure_local_file(oldpath)
            with self.state.lock:
                source, target = self.state.get_entry(oldpath), self.state.get_entry(newpath)
                ready = source and target and not is_placeholder(source) and target["type"] == "file"
                if ready:
                    if not target["dirty"] or is_placeholder(target):
                        # First, so that a crash in between can't leave a change that nobody knows of.
                        if is_placeholder(target):
                            self.mirror.remove_tree(newpath)  # Its zeros would count as contents.
                        self.state.mark_dirty(newpath, new_contents=True)
                    try:
                        self.mirror.rename_path(oldpath, newpath)
                    except Exception:
                        self.state.upsert_entry(target)
                        raise
                    stats = self.mirror.stat_local(newpath)
                    self.state.replace_file(
                        oldpath, newpath, stats.st_size, int(stats.st_mtime), source["local_sha256"]
                    )
                    self.sync_engine.note_renamed(oldpath, newpath)
            if not ready:
                # A check has changed one of them since.
                return self.rename(oldpath, newpath)
            self.state.queue_op("update", newpath)
            self._log_file_op("rename", oldpath, target_path=newpath, replaced=True)
            return 0
        except Exception as exc:
            self.logger.error("Error renaming %s to %s: %s", oldpath, newpath, exc)
            return -errno.EIO

    def truncate(self, path, length):
        if is_desktop_trash_path(path):
            return self._local_only_errno("truncate", path, lambda: self.mirror.truncate(path, length))
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("truncate", path):
            return -errno.EACCES
        result = self._change_contents(
            "truncate", path, lambda: self.mirror.truncate(path, length), needs_rest=length > 0
        )
        if result == 0:
            self._log_file_op("truncate", path, length=length)
        return result

    def mknod(self, path, mode, dev):
        if not stat.S_ISREG(mode):
            return -errno.ENOSYS
        return self.create(path, os.O_CREAT | os.O_EXCL, mode)

    def utime(self, path, times):
        if is_desktop_trash_path(path):
            if not self.mirror.exists(path):
                return -errno.ENOENT
            atime, mtime = times if times else (time.time(), time.time())
            return self._local_only_errno("utime", path, lambda: self.mirror.set_mtime(path, int(mtime)))
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("utime", path):
            return -errno.EACCES
        try:
            atime, mtime = times if times else (time.time(), time.time())
            with self.state.lock:
                if not self.mirror.exists(path):
                    return -errno.ENOENT
                self.mirror.set_mtime(path, int(mtime))
                entry = self.state.get_entry(path)
                if entry and entry["type"] == "file":  # iCloud has no such time for folders.
                    self.state.mark_dirty(path, mtime=int(mtime))
            self._log_file_op("utime", path, atime=int(atime), mtime=int(mtime))
            return 0
        except Exception as exc:
            self.logger.error("Error setting utime for %s: %s", path, exc)
            return -errno.EIO

    def chmod(self, path, mode):
        """Accept Unix mode updates that iCloud Drive cannot persist."""
        if is_desktop_trash_path(path):
            if not self.mirror.exists(path):
                return -errno.ENOENT
            return self._local_only_errno(
                "chmod", path, lambda: os.chmod(self.mirror.local_path(path), mode & 0o7777)
            )
        if self.state is None or self.state.get_entry(path) is None:
            return -errno.ENOENT
        self._log_file_op("chmod", path, mode=oct(mode), ignored=True)
        return 0

    def chown(self, path, uid, gid):
        """Accept Unix ownership updates that iCloud Drive cannot persist."""
        if is_desktop_trash_path(path):
            return 0 if self.mirror.exists(path) else -errno.ENOENT
        if self.state is None or self.state.get_entry(path) is None:
            return -errno.ENOENT
        self._log_file_op("chown", path, uid=uid, gid=gid, ignored=True)
        return 0

    def statfs(self):
        stats = self.mirror.statvfs()
        return {
            "f_bsize": stats.f_bsize,
            "f_frsize": stats.f_frsize,
            "f_blocks": stats.f_blocks,
            "f_bfree": stats.f_bfree,
            "f_bavail": stats.f_bavail,
            "f_files": stats.f_files,
            "f_ffree": stats.f_ffree,
            "f_namelen": stats.f_namemax,
        }

    def _apply_os_stat(self, attrs, stats):
        attrs.st_mode = stats.st_mode
        attrs.st_ino = stats.st_ino
        attrs.st_dev = stats.st_dev
        attrs.st_nlink = stats.st_nlink
        attrs.st_uid = stats.st_uid
        attrs.st_gid = stats.st_gid
        attrs.st_size = stats.st_size
        attrs.st_atime = int(stats.st_atime)
        attrs.st_mtime = int(stats.st_mtime)
        attrs.st_ctime = int(stats.st_ctime)


# Signals taken by the icloud-control thread. SIGUSR1 is "Sync Now" (sent by
# 'icloudctl sync' and 'icloudctl refresh'); the others stop the driver.
CONTROL_SIGNALS = (signal.SIGUSR1, signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
# A stop waits this long for fusermount, and then for main() to return, before
# exiting anyway. The generated unit allows TimeoutStopSec=10.
UNMOUNT_TIMEOUT_SECONDS = 2
EXIT_GRACE_SECONDS = 3


def block_control_signals():
    """Block CONTROL_SIGNALS in this thread and in every thread it starts later.

    CPython runs signal.signal() handlers only on the main thread, between
    bytecodes. While the drive is mounted the main thread sits in libfuse's C
    loop, so such handlers would not run until after unmount. Blocked signals
    stay pending until the icloud-control thread takes them with sigwait().

    A control signal that is ignored when the driver starts (SIGHUP under
    nohup, for example) stays ignored and is not blocked. Returns the signals
    that were blocked, for the icloud-control thread to wait for.
    """
    signals = tuple(signum for signum in CONTROL_SIGNALS if signal.getsignal(signum) != signal.SIG_IGN)
    signal.pthread_sigmask(signal.SIG_BLOCK, signals)
    return signals


def log_stray_signal(signum, frame):
    """Python-level handler that main() installs for the control signals it blocks.

    It only runs if one of them is delivered some other way than through the
    icloud-control thread. Logging is better than the default action, which
    kills the process for SIGUSR1 and SIGTERM.
    """
    logging.getLogger("icloud").warning(
        "Signal %s reached a Python handler instead of the control thread; ignoring it",
        signum,
    )


def ensure_foreground(fs, logger):
    """Keep the driver in the foreground even without -f.

    Without -f (or -d), libfuse forks into the background inside fs.main().
    fork() keeps only the calling thread, so the sync threads started during
    startup and the icloud-control thread would be gone, and the blocked
    control signals would never be taken: the drive could not sync, stop or
    "Sync Now". The status publisher (status.json) is such a thread too; it
    starts after this. The generated service and icloudctl always pass -f.
    """
    if fs.fuse_args.modifiers.get("foreground") or "debug" in fs.fuse_args.optlist:
        return False
    fs.fuse_args.setmod("foreground")
    logger.info("Running in the foreground; background mode would drop the sync and signal threads")
    return True


def lazy_unmount(mountpoint, logger, timeout=UNMOUNT_TIMEOUT_SECONDS):
    """Run 'fusermount -uz <mountpoint>' so that libfuse's loop can return.

    Harmless when the mount is already gone. The child must not inherit the
    blocked CONTROL_SIGNALS, and preexec_fn is unsafe in a threaded process,
    so this uses posix_spawnp() with an empty signal mask.
    """
    if not mountpoint:
        return
    to_devnull = [(os.POSIX_SPAWN_OPEN, fd, os.devnull, os.O_RDWR, 0) for fd in (0, 1, 2)]
    try:
        pid = os.posix_spawnp(
            "fusermount",
            ["fusermount", "-uz", mountpoint],
            os.environ,
            file_actions=to_devnull,
            setsigmask=(),
        )
    except OSError as exc:
        logger.warning("Could not run fusermount to unmount %s: %s", mountpoint, exc)
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return
        except ChildProcessError:
            return
        time.sleep(0.05)
    logger.warning("fusermount -uz %s did not finish within %ss", mountpoint, timeout)


def exit_now(status):
    """Flush and close the log handlers, then end the process at once.

    os._exit() runs no atexit handlers and does not wait for other threads, so
    a non-daemon executor worker stuck in a request cannot keep the process
    alive (issue #22).
    """
    try:
        logging.shutdown()
    finally:
        os._exit(status)


def arm_exit_guard(status, delay=None, exit_func=None):
    """Exit with *status* after *delay* seconds unless the process is gone by then.

    Interpreter exit joins every non-daemon thread, and a ThreadPoolExecutor
    worker stuck in an iCloud request would hold it up forever (issue #22).
    *delay* defaults to EXIT_GRACE_SECONDS.
    """
    delay = EXIT_GRACE_SECONDS if delay is None else delay
    exit_func = exit_func or exit_now

    def guard():
        time.sleep(delay)
        logging.getLogger("icloud").warning(
            "Still running %ss after shutdown (a request may be stuck); exiting", delay
        )
        exit_func(status)

    thread = threading.Thread(target=guard, name="icloud-exit-guard", daemon=True)
    thread.start()
    return thread


class SignalController:
    """Handles CONTROL_SIGNALS on the icloud-control thread.

    SIGUSR1 requests a "Sync Now" run and returns at once. SIGTERM, SIGINT and
    SIGHUP stop the driver within a few seconds, even when something holds the
    mount busy or a worker thread is stuck in a request.
    """

    def __init__(self, fs, logger, signals=CONTROL_SIGNALS, exit_func=None):
        self.fs = fs
        self.logger = logger
        # The signals to wait for, as returned by block_control_signals().
        self.signals = tuple(signals)
        self.exit_func = exit_func or exit_now
        # Set by main() once fs.main() has returned and shutdown has run.
        self.main_finished = threading.Event()

    def start(self):
        thread = threading.Thread(target=self.run, name="icloud-control", daemon=True)
        thread.start()
        return thread

    def run(self, wait=signal.sigwait):
        while True:
            signum = wait(self.signals)
            try:
                self.dispatch(signum)
            except Exception:
                self.logger.exception("Handling signal %s failed", signum)

    def dispatch(self, signum):
        if signum == signal.SIGUSR1:
            self.fs.request_sync()
        else:
            self.shutdown_and_exit(signum)

    def shutdown_and_exit(self, signum):
        # int(): signal.sigwait() returns a Signals member, which formats as
        # "Signals.SIGTERM" before Python 3.11; this line is grepped for.
        self.logger.info("Received signal %s, shutting down background sync", int(signum))
        try:
            self.fs.shutdown()
        except Exception:
            self.logger.exception("Stopping background sync failed")
        try:
            # Ends libfuse's loop unless something holds the mount busy.
            # Harmless when the unit's ExecStop has already unmounted.
            lazy_unmount(self.fs.fuse_args.mountpoint, self.logger)
            if not self.main_finished.wait(EXIT_GRACE_SECONDS):
                if self.fs.startup_done.is_set():
                    self.logger.info(
                        "Filesystem loop still running %ss after unmount (mount busy?); exiting anyway",
                        EXIT_GRACE_SECONDS,
                    )
                else:
                    # Still signing in or crawling; nothing has been mounted.
                    self.logger.info(
                        "Startup still running %ss after the stop request; exiting anyway",
                        EXIT_GRACE_SECONDS,
                    )
        except Exception:
            self.logger.exception("Unmounting failed; exiting anyway")
        finally:
            self.exit_func(0)


def parse_config(config_path):
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            config = yaml.safe_load(handle) or {}
        return config
    except Exception as exc:
        print(f"Error parsing config file: {exc}")
        sys.exit(1)


def main():
    # First, before anything can start a thread: every later thread, libfuse's
    # workers included, inherits this mask, so the control signals only ever
    # reach the icloud-control thread (see block_control_signals()).
    control_signals = block_control_signals()

    usage = """
iCloud Linux: Mount iCloud Drive as a FUSE filesystem

%prog [options] mountpoint
"""
    fs = ICloudFS(version="%prog " + fuse.__version__, usage=usage, dash_s_do="setsingle")
    fs.parser.add_option(
        "-c",
        "--config",
        dest="config",
        default=os.path.expanduser("~/.config/icloud-linux/config.yaml"),
        help="Path to config file (default: ~/.config/icloud-linux/config.yaml)",
    )
    fs.parser.add_option("-v", "--debug", dest="debug", action="store_true", help="Enable debug logging")
    fs.parse(errex=1)
    args = fs.cmdline[0]
    fs.config_path = args.config
    # Or the kernel sends what a program writes in pieces of 4 KB, and recording each one takes far longer than writing it.
    fs.fuse_args.add("big_writes")

    log_level = logging.DEBUG if args.debug else logging.INFO
    log_path = os.environ.get("ICLOUD_LOG_PATH", os.path.expanduser("~/.local/state/icloud-linux/icloud.log"))
    os.makedirs(os.path.dirname(log_path), exist_ok=True)

    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=log_level,
        handlers=[logging.StreamHandler(), logging.FileHandler(log_path)],
    )
    logger = logging.getLogger("icloud")
    logging.getLogger("pyicloud.base").addFilter(IgnoreIcdrsWarning())

    config = parse_config(args.config)
    username = config.get("username")
    password = config.get("password")
    if not username or not password:
        logger.error("Username or password not provided in config file")
        sys.exit(1)

    cache_dir = os.path.expanduser(config.get("cache_dir", "~/.cache/icloud-linux"))
    cookie_dir = os.path.expanduser(config.get("cookie_dir", "~/.config/icloud-linux/cookies"))
    warmup_mode = config.get("warmup_mode", "background")
    conflict_mode = config.get("conflict_mode", "copy")
    upload_interval_seconds = int(config.get("upload_interval_seconds", 30))
    remote_refresh_interval_seconds = int(config.get("remote_refresh_interval_seconds", 300))
    warmup_workers = int(config.get("warmup_workers", 1))
    sync_paths = config.get("sync_paths", None)      # list of iCloud paths to hydrate, None=all
    exclude_paths = config.get("exclude_paths", None) # deny-list applied before sync_paths
    auto_sync = bool(config.get("auto_sync", True))   # False = manual sync only via icloudctl sync
    revalidate_on_open = bool(config.get("revalidate_on_open", False))
    revalidate_ttl_seconds = int(config.get("revalidate_ttl_seconds", 30))
    # status.json for 'icloudctl status' and the menu bar icon (icloud_status.py).
    status_file = config_flag(config, "status_file", True, logger)

    # When running under systemd (no TTY) we never want a failed auth to crash
    # the process — that would trigger Restart=on-failure and hammer Apple's
    # lockout threshold.  require_session=True is still the right default for
    # interactive invocations (e.g. debugging from a terminal with -f).
    interactive = sys.stdin.isatty()

    ensure_foreground(fs, logger)
    atexit.register(fs.shutdown)

    # The control signals are handled on the icloud-control thread, which
    # starts before the long startup steps (reconcile, first crawl). The
    # log-only Python handlers stay installed so that a signal delivered some
    # other way never falls back to its default action.
    for signum in control_signals:
        signal.signal(signum, log_stray_signal)
    controller = SignalController(fs, logger, control_signals)
    fs.control_thread = controller.start()
    fs.start_manual_sync_worker()
    if status_file:
        # Started with the control signals blocked, like every other thread.
        fs.status_publisher = icloud_status.start_publisher(
            fs,
            path=icloud_status.status_path(),
            apple_id=username,
            config={
                "auto_sync": auto_sync,
                "warmup_mode": warmup_mode,
                "refresh_interval_s": remote_refresh_interval_seconds,
                "upload_interval_s": upload_interval_seconds,
            },
            paths={"config": os.path.abspath(args.config), "log": os.path.abspath(log_path)},
            mountpoint=os.path.abspath(fs.fuse_args.mountpoint) if fs.fuse_args.mountpoint else None,
        )

    exit_status = 1
    try:
        try:
            fs.set_status_phase("signing_in")
            fs.init_icloud(username, password, cache_dir, cookie_dir, require_session=interactive)
            fs.set_status_phase("preparing")
            fs.init_local_cache(
                cache_dir,
                warmup_mode,
                conflict_mode,
                upload_interval_seconds,
                remote_refresh_interval_seconds,
                warmup_workers,
                sync_paths=sync_paths,
                exclude_paths=exclude_paths,
                auto_sync=auto_sync,
                revalidate_on_open=revalidate_on_open,
                revalidate_ttl_seconds=revalidate_ttl_seconds,
            )
        finally:
            fs.startup_done.set()
        if fs.stopping.is_set():
            # Mounting now would only leave a dead mount behind when the stop
            # request exits the process.
            logger.info("Stop requested during startup; not mounting")
        else:
            fs.set_status_phase("mounting")
            fs.main()
        exit_status = 0
    finally:
        fs.shutdown()
        arm_exit_guard(exit_status)
        controller.main_finished.set()


if __name__ == "__main__":
    main()
