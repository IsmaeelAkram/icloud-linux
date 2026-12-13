#!/usr/bin/env python3

import atexit
import datetime
import errno
import hashlib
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

try:  # Both ship with pyicloud; classify_icloud_error() copes without them.
    import requests.exceptions as requests_exceptions
    import urllib3.exceptions as urllib3_exceptions
except ImportError:
    requests_exceptions = urllib3_exceptions = None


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


def parse_remote_time(value):
    if not value:
        return int(time.time())
    try:
        parsed = datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return int(time.time())
    return int(calendar_timegm(parsed.timetuple()))


def calendar_timegm(timetuple):
    return int(datetime.datetime(*timetuple[:6], tzinfo=datetime.timezone.utc).timestamp())


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def row_to_dict(row):
    return dict(row) if row is not None else None


def is_placeholder(entry):
    """Return True for a file that has no contents here, only zeros of the right size.

    That is so whenever it isn't hydrated, even if it is dirty: then it was
    only renamed or touched. It must not be read, kept or uploaded like that.
    """
    return entry["type"] == "file" and not entry["hydrated"] and not entry["tombstone"]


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
    # Queries for what is in a folder compare substr(path, 1, length) with the
    # folder's name. LIKE would treat "_" and "%" in names as wildcards, and
    # ignore case.

    # An entry with tombstone set is a delete that iCloud has yet to get. It is
    # sent by id, so when its path is used again, the entry gets a path that
    # starts with this. Its synced_path still says where iCloud has the item.
    ASIDE_PREFIX = "/.icloud-linux-deleted-"

    def __init__(self, db_path):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        # Always the last lock to take: whoever holds it must not wait for a
        # path lock, the engine's apply_lock or iCloud. Moving something in the
        # mirror while holding it keeps its file and its entry together.
        self.lock = threading.RLock()
        # What the latest items moved to the local trash were: trash path ->
        # their entries, the moved item first. Only a quick undo needs them.
        self.trashed_entries = {}
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self):
        with self.lock:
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
                    synced_path TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_entries_remote_drivewsid
                    ON entries(remote_drivewsid);
                CREATE INDEX IF NOT EXISTS idx_entries_parent_path
                    ON entries(parent_path);
                CREATE INDEX IF NOT EXISTS idx_entries_dirty
                    ON entries(dirty, tombstone);
                CREATE TABLE IF NOT EXISTS pending_ops (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    op TEXT NOT NULL,
                    path TEXT NOT NULL,
                    target_path TEXT,
                    queued_at INTEGER NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT
                );
                """
            )
            columns = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(entries)").fetchall()
            }
            if "remote_shareid" not in columns:
                self.conn.execute("ALTER TABLE entries ADD COLUMN remote_shareid TEXT")
            self.conn.commit()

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
        }
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO entries (
                    path, type, parent_path, remote_drivewsid, remote_docwsid, remote_etag,
                    remote_zone, remote_shareid, size, mtime, hydrated, dirty, tombstone, local_sha256,
                    last_synced_at, synced_path
                ) VALUES (
                    :path, :type, :parent_path, :remote_drivewsid, :remote_docwsid, :remote_etag,
                    :remote_zone, :remote_shareid, :size, :mtime, :hydrated, :dirty, :tombstone, :local_sha256,
                    :last_synced_at, :synced_path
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
                    synced_path = excluded.synced_path
                """,
                payload,
            )
            self.conn.commit()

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
        prefix = (folder["synced_path"] or folder["path"]).rstrip("/") + "/"
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT * FROM entries
                WHERE dirty = 1 AND tombstone = 0 AND remote_drivewsid IS NOT NULL AND substr(synced_path, 1, ?) = ?
                ORDER BY LENGTH(path), path
                """,
                (len(prefix), prefix),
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
        prefix = path.rstrip("/") + "/"
        with self.lock:
            row = self.conn.execute(
                """
                SELECT 1 FROM entries
                WHERE dirty = 1 AND tombstone = 0 AND substr(path, 1, ?) = ?
                LIMIT 1
                """,
                (len(prefix), prefix),
            ).fetchone()
        return row is not None

    def mark_hydrated(self, path, local_sha256=None, size=None, mtime=None):
        with self.lock:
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
            self.conn.commit()

    def mark_dirty(self, path, size=None, mtime=None, hydrated=None, local_sha256=None):
        with self.lock:
            self.conn.execute(
                """
                UPDATE entries
                SET dirty = 1,
                    tombstone = 0,
                    size = COALESCE(?, size),
                    mtime = COALESCE(?, mtime),
                    hydrated = COALESCE(?, hydrated),
                    local_sha256 = COALESCE(?, local_sha256)
                WHERE path = ?
                """,
                (size, mtime, hydrated, local_sha256, path),
            )
            self.conn.commit()

    def mark_tombstone(self, path):
        with self.lock:
            self.conn.execute(
                """
                UPDATE entries
                SET tombstone = 1,
                    dirty = 1
                WHERE path = ?
                """,
                (path,),
            )
            self.conn.commit()

    def mark_clean(self, path, remote_meta=None, local_sha256=None):
        remote_meta = remote_meta or {}
        with self.lock:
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
                    remote_zone = COALESCE(?, remote_zone),
                    size = COALESCE(?, size),
                    mtime = COALESCE(?, mtime),
                    local_sha256 = COALESCE(?, local_sha256),
                    last_synced_at = ?,
                    synced_path = ?
                WHERE path = ?
                """,
                (
                    remote_meta.get("remote_drivewsid"),
                    remote_meta.get("remote_docwsid"),
                    remote_meta.get("remote_etag"),
                    remote_meta.get("remote_zone"),
                    remote_meta.get("size"),
                    remote_meta.get("mtime"),
                    local_sha256,
                    int(time.time()),
                    self.remote_path(path),
                    path,
                ),
            )
            self.conn.execute(
                "DELETE FROM pending_ops WHERE path = ? OR target_path = ?",
                (path, path),
            )
            self.conn.commit()

    def remove_entry(self, path):
        with self.lock:
            self.conn.execute("DELETE FROM entries WHERE path = ?", (path,))
            self.conn.execute(
                "DELETE FROM pending_ops WHERE path = ? OR target_path = ?",
                (path, path),
            )
            self.conn.commit()

    def remove_subtree(self, path):
        """Forget *path* and what is below it, except deletes of items that are elsewhere on iCloud."""
        prefix = path.rstrip("/") + "/"
        with self.lock:
            root = self.get_entry(path)
            self.set_aside_deletes(path, root if root and root["remote_drivewsid"] else None)
            self.conn.execute(
                "DELETE FROM entries WHERE path = ? OR substr(path, 1, ?) = ?",
                (path, len(prefix), prefix),
            )
            self.conn.execute(
                """
                DELETE FROM pending_ops
                WHERE ? IN (path, target_path) OR ? IN (substr(path, 1, ?), substr(target_path, 1, ?))
                """,
                (path, prefix, len(prefix), len(prefix)),
            )
            self.conn.commit()

    def finish_delete(self, deleted, with_contents=True):
        """Forget *deleted*, a tombstone whose iCloud item is now in iCloud's trash.

        It may have been restored or created again while iCloud was working on
        that. Whatever is there now is kept, and what still points into the
        trashed item becomes new, so that it is uploaded again. Returns the
        paths that were kept.
        """
        remote_id = deleted["remote_drivewsid"]
        with self.lock:
            # An undone delete may also have been renamed since, and one still
            # to be sent may have been set aside.
            current = self.get_entry_by_remote_id(remote_id) if remote_id else self.get_entry(deleted["path"])
            if current is None:
                return []
            old_root = (current if remote_id else deleted)["synced_path"] or deleted["path"]
            if remote_id and with_contents:
                # iCloud deleted what was in it too.
                prefix = old_root + "/"
                self.conn.execute(
                    "DELETE FROM entries WHERE dirty = 1 AND tombstone = 1 AND substr(synced_path, 1, ?) = ?",
                    (len(prefix), prefix),
                )
                self.conn.commit()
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
        prefix = path.rstrip("/") + "/"
        with self.lock, self.conn:
            deleted_too = self.deleted_with(except_in) if except_in else None
            for entry in self.conn.execute(
                """
                SELECT rowid, path, synced_path, remote_drivewsid FROM entries
                WHERE dirty = 1 AND tombstone = 1 AND (path = ? OR substr(path, 1, ?) = ?)
                """,
                (path, len(prefix), prefix),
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
        with self.lock, self.conn:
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
        prefix = path.rstrip("/") + "/"
        with self.lock, self.conn:
            self.conn.execute(
                """
                UPDATE entries SET dirty = 0, synced_path = COALESCE(synced_path, ?)
                WHERE path = ? AND remote_drivewsid = ? AND tombstone = 0
                """,
                (self.remote_path(path), path, remote_drivewsid),
            )
            self.conn.execute(
                "UPDATE entries SET last_synced_at = ? WHERE path = ? OR substr(path, 1, ?) = ?",
                (int(time.time()), path, len(prefix), prefix),
            )

    def detach_subtree_as_conflict(self, oldpath, newpath):
        """Move *oldpath*, and what is in it, to *newpath* as new items.

        A file that isn't downloaded can't be uploaded as a new one, so it
        stays the iCloud item it is and is only moved.
        """
        entries = self._fetch_subtree(oldpath)
        if not entries:
            return
        prefix = oldpath.rstrip("/") + "/"
        with self.lock:
            for entry in entries:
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
                        remote_zone = NULL,
                        remote_shareid = NULL,
                        synced_path = NULL,
                        dirty = 1,
                        tombstone = 0
                    WHERE path = ?
                    """,
                    (updated, updated_parent, current),
                )
            self.conn.commit()

    def note_remote_moved(self, path, old, new):
        """Record that iCloud now has the item at *path*, and what is in it, at *new* instead of *old*.

        On iCloud, that still includes what was moved out of it or deleted here
        if those changes have yet to be sent.
        """
        prefix = old.rstrip("/") + "/"
        with self.lock, self.conn:
            rows = self.conn.execute(
                """
                SELECT path, synced_path FROM entries
                WHERE substr(synced_path, 1, ?) = ?
                ORDER BY LENGTH(path)
                """,
                (len(prefix), prefix),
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

    REMOTE_IDENTITY = ("remote_drivewsid", "remote_docwsid", "remote_etag", "remote_zone", "remote_shareid")

    def inherit_identity(self, entry):
        """Let a new file take over the iCloud item of *entry*, which was saved over and is going away.

        Editors replace a file in several steps, for example: rename the old
        one, write a new one under its name, delete the old one. The new file
        is the next version of the same item. Returns whether one took over.
        """
        with self.lock:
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
            identity = {key: entry[key] for key in self.REMOTE_IDENTITY}
            self.remove_entry(entry["path"])
            self.upsert_entry({**heir, **identity, "dirty": True, "synced_path": heir["path"]})
            return True

    def replace_file(self, oldpath, newpath, size, mtime, checksum):
        """Record that the file at *oldpath* was renamed over the one at *newpath*.

        *newpath* stays the same iCloud item, with new contents. A copy of
        *oldpath* on iCloud has to be deleted.
        """
        with self.lock:
            source, target = self.get_entry(oldpath), self.get_entry(newpath)
            self.remove_entry(oldpath)
            if not target["remote_drivewsid"]:
                # Nothing to keep: the renamed file is the only iCloud item.
                target = {**source, "path": newpath, "parent_path": target["parent_path"]}
                source = {**source, "remote_drivewsid": None}
            self.upsert_entry(
                {
                    **target,
                    "type": "file",
                    "size": size,
                    "mtime": mtime,
                    "hydrated": True,
                    "dirty": True,
                    "tombstone": False,
                    "local_sha256": checksum,
                }
            )
            if source["remote_drivewsid"] and not self.inherit_identity(source):
                self.upsert_entry({**source, "dirty": True, "tombstone": True})
                self.queue_op("delete", oldpath)

    def set_remote_etag(self, remote_drivewsid, etag):
        with self.lock:
            self.conn.execute(
                "UPDATE entries SET remote_etag = ? WHERE remote_drivewsid = ?", (etag, remote_drivewsid)
            )
            self.conn.commit()

    def clear_remote_identity(self, path):
        with self.lock:
            self.conn.execute(
                """
                UPDATE entries
                SET remote_drivewsid = NULL,
                    remote_docwsid = NULL,
                    remote_etag = NULL,
                    remote_zone = NULL,
                    remote_shareid = NULL,
                    synced_path = NULL,
                    dirty = 1,
                    tombstone = 0
                WHERE path = ?
                """,
                (path,),
            )
            self.conn.commit()

    def queue_op(self, op, path, target_path=None):
        now = int(time.time())
        with self.lock:
            if op == "delete":
                existing_create = self.conn.execute(
                    "SELECT id FROM pending_ops WHERE path = ? AND op IN ('create', 'mkdir')",
                    (path,),
                ).fetchone()
                if existing_create:
                    self.conn.execute("DELETE FROM pending_ops WHERE path = ?", (path,))
                    self.conn.commit()
                    return
            self.conn.execute(
                """
                INSERT INTO pending_ops (op, path, target_path, queued_at)
                VALUES (?, ?, ?, ?)
                """,
                (op, path, target_path, now),
            )
            self.conn.commit()

    def _fetch_subtree(self, path):
        prefix = path.rstrip("/") + "/"
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT * FROM entries
                WHERE path = ? OR substr(path, 1, ?) = ?
                ORDER BY LENGTH(path) ASC, path ASC
                """,
                (path, len(prefix), prefix),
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


# write_atomic_bytes() and write_atomic_chunks() write to a temporary file in
# <cache_dir>/tmp and then move it into the mirror. A process killed in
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
        local = self.local_path(path)
        if os.path.exists(local) and not os.path.isdir(local):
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

    def write_atomic_chunks(self, path, chunks, mtime=None):
        self.ensure_parent(path)
        local = self.local_path(path)
        fd, tmp_path = tempfile.mkstemp(dir=self.tmp_dir, prefix=PARTIAL_FILE_PREFIX)
        try:
            with os.fdopen(fd, "wb") as handle:
                for chunk in chunks:
                    if chunk:
                        handle.write(chunk)
            os.replace(tmp_path, local)
            if mtime is not None:
                os.utime(local, (mtime, mtime))
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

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


class RemoteCrawlError(RuntimeError):
    """The crawl could not read the remote root, so nothing from it may be applied."""


class CrawlAborted(RuntimeError):
    """The crawl stopped before it finished (for example because the engine is stopping)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class ICloudSyncEngine:
    # How long the remote crawl waits for one folder listing before skipping it.
    CRAWL_FOLDER_TIMEOUT_SECONDS = 60
    # An upload whose remote parent folder is missing is skipped on every
    # pass; this is how often that is logged per path.
    UPLOAD_BLOCKED_LOG_SECONDS = 300
    # iCloud lists several folders per request. The crawl sends this many
    # requests at once, each for this many folders.
    CRAWL_PARALLEL_REQUESTS = 4
    FOLDERS_PER_REQUEST = 25
    # How long to use pyicloud's drive object before asking for it again (see drive).
    DRIVE_RENEW_SECONDS = 600
    # Wait this long before repeating a request that iCloud throttled.
    THROTTLED_RETRY_SECONDS = 3
    # If that doesn't help, a crawl pauses this long once and then gives up.
    # Each crawl that ends that way doubles the wait for the next one, up to
    # this many times the configured interval.
    THROTTLED_CRAWL_PAUSE_SECONDS = 60
    THROTTLED_MAX_INTERVAL_FACTOR = 4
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
    # A program that walks the whole drive opens every folder. Past this many
    # waiting folders, the rest are left to the next full crawl.
    OPENED_FOLDER_LIMIT = 200
    # How long to remember when items were listed or retired, beyond the start
    # of the latest crawl: longer than any folder refresh takes.
    LISTING_MEMORY_SECONDS = 600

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
        self.upload_blocked_logged = {}
        # Open-time revalidation: when enabled, opening an already-hydrated,
        # clean file first asks iCloud for that file's parent folder listing
        # (one request) and re-downloads the file if the remote copy changed.
        self.revalidate_on_open = bool(revalidate_on_open)
        self.revalidate_ttl_seconds = max(0, int(revalidate_ttl_seconds))
        self.revalidate_timeout_seconds = max(1, int(revalidate_timeout_seconds))
        self.revalidated_at = {}
        # {drivewsid: when} for remote items this driver deleted or replaced, or
        # saw replaced. A crawl that was already running may have listed them.
        self.retired_remote_ids = {}
        # {drivewsid: when} the newest applied listing of an item was requested,
        # so that an older listing applied later can't undo it.
        self.listed_at = {}
        # {drivewsid: (etag, size iCloud reports)} for files whose complete
        # download has another size, as packages do.
        self.odd_sizes = {}
        self.retired_lock = threading.Lock()
        # Held while listings are applied, so a crawl and a folder refresh
        # never interleave.
        self.apply_lock = threading.Lock()
        # Paths being uploaded, created or moved right now: iCloud may already
        # list the result before it is recorded here.
        self.syncing_paths = set()
        # Folders to re-list: {path: when last opened}, {path: when last listed}
        # (both monotonic), and those waiting for their first listing.
        self.active_folders = {}
        self.folder_listed_at = {}
        self.opened_folders = {}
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
        with self.drive_lock:
            if self.known_drive is None or time.monotonic() >= self.drive_renew_at:
                self.known_drive = self.api.drive
                self.drive_renew_at = time.monotonic() + self.DRIVE_RENEW_SECONDS
            return self.known_drive

    def _log_sync(self, event, level=logging.INFO, **fields):
        details = " ".join(f"{key}={value!r}" for key, value in fields.items() if value is not None)
        if details:
            self.logger.log(level, "sync %s %s", event, details)
            return
        self.logger.log(level, "sync %s", event)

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
        snapshot = self._crawl_remote_snapshot(result=crawl)
        self._apply_remote_snapshot(snapshot, crawl_started_at=crawl_started_at, crawl=crawl)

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
                "%s items in the iCloud folder are not being synced (copy them to a new name to upload them): %s",
                len(found),
                ", ".join(found[:20]),
            )
        return found

    def _reconcile_persistent_cache(self):
        self._forget_desktop_trash_entries()
        entries = self.state.list_entries()
        missing_files = 0
        recreated_dirs = 0

        for entry in entries:
            path = entry["path"]
            if entry["tombstone"]:
                continue
            if self._is_directory_type(entry["type"]):
                if not self.mirror.is_dir(path):
                    self.mirror.ensure_dir(path)
                    recreated_dirs += 1
                continue

            exists = self.mirror.exists(path)
            if not entry["remote_drivewsid"] and not (entry["hydrated"] and exists):
                self.logger.warning("Forgetting %s: neither iCloud nor this computer has its contents", path)
                if exists:
                    self.mirror.remove_file(path)
                self.state.remove_entry(path)
                continue

            if exists:
                stats = self.mirror.stat_local(path)
                checksum = entry.get("local_sha256")
                if entry["type"] == "file" and entry["hydrated"]:
                    # Only recompute the SHA256 if size or mtime changed since
                    # the last recorded sync — reading every file on startup is
                    # the cause of the 4-minute / 11 GB memory blowup at boot.
                    size_changed = stats.st_size != int(entry.get("size") or 0)
                    mtime_changed = int(stats.st_mtime) != int(entry.get("mtime") or 0)
                    if size_changed or mtime_changed or not checksum:
                        checksum = self.mirror.file_sha256(path)
                self.state.upsert_entry(
                    {
                        **entry,
                        "size": stats.st_size,
                        "mtime": int(stats.st_mtime),
                        "local_sha256": checksum,
                    }
                )
                continue

            missing_files += 1
            self.mirror.materialize_placeholder(path, entry["size"], entry["mtime"])
            self.state.upsert_entry({**entry, "hydrated": entry["size"] == 0})

        self.logger.info(
            "Persistent cache ready: %s entries, %s directories recreated, %s files queued for hydration",
            len(entries),
            recreated_dirs,
            missing_files,
        )
        self._report_untracked({entry["path"] for entry in entries})

    def _is_directory_type(self, node_type):
        return (node_type or "").lower() in DIRECTORY_NODE_TYPES

    def ensure_local_file(self, path):
        """Download the file at *path* if only a placeholder is here; raise if that can't be done."""
        entry = self.state.get_entry(path)
        if not entry or entry["type"] != "file" or entry["tombstone"]:
            return
        if entry["hydrated"] and self.mirror.exists(path):
            return
        if not self._path_allowed(path):
            raise PermissionError(errno.EACCES, "Not downloaded, as it is outside what is synced", path)

        lock = self._path_lock(path)
        with lock:
            entry = self.state.get_entry(path)
            if not entry or entry["type"] != "file" or entry["tombstone"]:
                return
            if entry["hydrated"] and self.mirror.exists(path):
                return
            if not entry["remote_drivewsid"]:
                raise RuntimeError("neither iCloud nor this computer has its contents")

            self._log_sync(
                "hydrate-start",
                level=logging.INFO,
                path=path,
                drivewsid=entry.get("remote_drivewsid"),
                size=entry.get("size"),
            )
            self.logger.debug("Hydrating %s", path)
            with self.download_semaphore:
                self.logger.debug(
                    "Hydrating file path=%s drivewsid=%s docwsid=%s zone=%s size=%s",
                    path,
                    entry.get("remote_drivewsid"),
                    entry.get("remote_docwsid"),
                    entry.get("remote_zone"),
                    entry.get("size"),
                )
                request_started = time.monotonic()
                node = self._node_from_entry(entry)
                with closing(node.open(stream=True)) as response:
                    # pyicloud reads the body itself for application/json responses
                    # (to look for Apple error payloads), which drains response.raw.
                    # iter_content() replays already-read content and decodes gzip.
                    self.mirror.write_atomic_chunks(
                        path, response.iter_content(IO_CHUNK_SIZE), entry["mtime"]
                    )
            stats = self.mirror.stat_local(path)
            expected_size = entry.get("size")
            if expected_size is not None and stats.st_size != expected_size:
                self.logger.warning(
                    "Hydrated %s with %s bytes, remote reports %s",
                    path,
                    stats.st_size,
                    expected_size,
                )
                self.odd_sizes[entry["remote_drivewsid"]] = (entry["remote_etag"], expected_size)
            checksum = self.mirror.file_sha256(path)
            self.state.mark_hydrated(path, checksum, stats.st_size, int(stats.st_mtime))
            self._note_api_ok(request_started)
            self._log_sync("hydrate-complete", level=logging.INFO, path=path, source="remote", size=stats.st_size)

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
        if self.auth_expired_since is not None:
            # Every request fails the same way until the next sign-in.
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

        now = time.monotonic()
        with self.revalidate_lock:
            last = self.revalidated_at.get(path)
            if last is not None and now - last < self.revalidate_ttl_seconds:
                return False
            self.revalidated_at[path] = now

        parent_path = os.path.dirname(path) or "/"
        name = os.path.basename(path)
        request_started = time.monotonic()
        listed_at = time.time()
        try:
            future = self.revalidate_executor.submit(self._refresh_child_meta, parent_path, name)
            meta = future.result(timeout=self.revalidate_timeout_seconds)
        except KeyError:
            # Gone (or renamed) remotely; the next metadata crawl handles that.
            self._log_sync("revalidate-missing", level=logging.INFO, path=path)
            return False
        except Exception as exc:
            category = self._note_api_error(exc, "revalidate", path)
            self._log_sync(
                "revalidate-failed",
                level=logging.DEBUG if category in ("auth", "terms") else logging.WARNING,
                path=path,
                error=str(exc) or type(exc).__name__,
            )
            return False
        self._note_api_ok(request_started)

        with self._path_lock(path):
            fresh = self.state.get_entry(path)
            if not fresh or fresh["dirty"] or fresh["tombstone"]:
                return False
            if meta["type"] != "file":
                return False
            # Apps that "safe save" (e.g. Microsoft Word, many editors) write a
            # new document and swap it into place, so iCloud reports a new item
            # id at the same path. Treat that as a content change.
            replaced = fresh["remote_drivewsid"] != meta["remote_drivewsid"]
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
                    "synced_path": fresh["synced_path"],
                }
            )

        try:
            self.ensure_local_file(path)
        except Exception as exc:
            with self._path_lock(path):
                current = self.state.get_entry(path)
                if current and not current["dirty"] and not current["hydrated"]:
                    # Roll back so the previous local copy keeps being served.
                    self.state.upsert_entry(dict(fresh))
            self._log_sync("revalidate-download-failed", level=logging.WARNING, path=path, error=str(exc) or type(exc).__name__)
            return False
        self._log_sync("revalidate-refreshed", level=logging.INFO, path=path)
        return True

    def _crawl_remote_snapshot(self, result=None):
        """Return {drivewsid: meta} for every remote entry the crawl could list.

        If *result* is a dict it is filled with a summary of the crawl. Its
        "complete" key is False when a folder below the root could not be
        listed: entries missing from such a snapshot may still exist remotely.
        Raises RemoteCrawlError if the root cannot be read or listed, and
        CrawlAborted if the engine stops during the crawl.
        """
        crawl_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="icloud-crawl")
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
            if listed_at > self.listed_at.get(remote_drivewsid, 0):
                self.listed_at[remote_drivewsid] = listed_at

    def _forget_old_listings(self, crawl_started_at):
        """Drop what no listing still to be applied can be older than."""
        oldest = crawl_started_at - self.LISTING_MEMORY_SECONDS
        with self.retired_lock:
            for known in (self.retired_remote_ids, self.listed_at):
                for remote_id in [remote_id for remote_id, when in known.items() if when < oldest]:
                    del known[remote_id]

    @contextmanager
    def _syncing(self, path):
        self.syncing_paths.add(path)
        try:
            yield
        finally:
            self.syncing_paths.discard(path)

    def _stale_listing_reason(self, meta, existing, skipped_dirs, crawl_started_at):
        """Say why a crawl's *meta* is older than what is already known, or return None.

        A crawl can take hours. An upload replaces the remote item, so a listing
        from before it names an item that no longer exists; applying it would
        swap the good local copy for a placeholder that can't be downloaded.
        """
        if meta["path"] in self.syncing_paths:
            return "path-syncing"
        if crawl_started_at is None:
            return None
        # The request for this listing may have been sent long after the crawl
        # began. Its paths are still built from folders listed earlier, so the
        # checks on paths below compare with the start of the crawl.
        listed_at = meta.get("listed_at") or crawl_started_at
        with self.retired_lock:
            retired_at = self.retired_remote_ids.get(meta["remote_drivewsid"])
            newest = self.listed_at.get(meta["remote_drivewsid"])
        if retired_at is not None and retired_at >= listed_at:
            return "replaced-or-deleted"
        if newest is not None and newest > listed_at:
            return "listed-later"

        def synced_since(entry):
            return (entry.get("last_synced_at") or 0) >= crawl_started_at

        def in_skipped_dir():
            parent = os.path.dirname(meta["path"])
            while parent != "/" and parent not in skipped_dirs:
                parent = os.path.dirname(parent)
            return parent != "/"

        if existing is not None:
            if existing["synced_path"] != meta["path"] and in_skipped_dir():
                # It is known to be elsewhere, and the folder listed here has been moved too.
                return "parent-moved"
            if not existing["dirty"] and existing["path"] != meta["path"] and synced_since(existing):
                return "moved"
            if (
                existing["path"] != meta["path"]
                and existing["synced_path"] == meta["path"]
                and (not existing["dirty"] or self._is_directory_type(existing["type"]))
            ):
                # It, or a folder it is in, was moved here, and that has yet to
                # be sent. A file with changes of its own can be a conflict.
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
        path_entry = self.state.get_entry(meta["path"])
        if path_entry and not path_entry["dirty"] and path_entry["remote_drivewsid"] and synced_since(path_entry):
            return "path-synced"
        return None

    def _apply_remote_snapshot(self, snapshot, crawl_started_at=None, crawl=None):
        """Apply a snapshot from _crawl_remote_snapshot() to the local cache.

        *crawl* is the summary that crawl filled in. Remote deletions are
        applied only if it says the crawl was complete (or is not given).
        Listings made out of date by a sync since *crawl_started_at* are
        skipped; the next crawl sees the current state.

        Returns what changed: counts of entries added, changed, removed and
        detached (kept without their remote identity) and conflicts, plus
        "samples", the names of up to three of them.
        """
        with self.apply_lock:
            applied = self._apply_listed(snapshot, crawl_started_at)
            self._apply_crawl_deletions(set(snapshot), applied, crawl_started_at, crawl)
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
        applied = {"added": 0, "changed": 0, "removed": 0, "detached": 0, "conflicts": 0, "samples": []}

        skipped_dirs = set()
        for meta in snapshot.values():
            existing = self.state.get_entry_by_remote_id(meta["remote_drivewsid"])
            # Looked up for each entry: uploads continue while this loop runs.
            stale = self._stale_listing_reason(meta, existing, skipped_dirs, crawl_started_at)
            if stale:
                # What is in a folder still at that path is judged by itself.
                if self._is_directory_type(meta["type"]) and (
                    existing is None or existing["path"] != meta["path"]
                ):
                    skipped_dirs.add(meta["path"])
                self._log_sync(
                    "remote-stale-skipped",
                    level=logging.DEBUG if stale == "listed-later" else logging.INFO,
                    path=meta["path"],
                    reason=stale,
                )
                continue
            if meta.get("listed_at"):
                self._note_listed(meta["remote_drivewsid"], meta["listed_at"])
            if existing and existing["dirty"] and self._entry_conflicts(existing, meta):
                if is_placeholder(existing):
                    if self._refresh_moved_placeholder(existing, meta):
                        self._count_applied(applied, "changed", meta["path"])
                    continue
                # What is in a folder that was deleted here doesn't come back.
                unwanted = self._stale_listing_reason(meta, None, skipped_dirs, crawl_started_at)
                if not existing["tombstone"]:
                    applied["conflicts"] += self._resolve_conflict(existing)
                elif not unwanted:
                    self.state.remove_entry(existing["path"])
                if unwanted:
                    continue
                existing = None

            if existing is None:
                path_entry = self.state.get_entry(meta["path"])
                if path_entry and path_entry["tombstone"]:
                    self.state.set_aside_deletes(meta["path"])
                elif path_entry and path_entry["dirty"]:
                    applied["conflicts"] += self._resolve_conflict(path_entry)
                self._materialize_remote_entry(meta)
                self._count_applied(applied, "added", meta["path"])
                continue

            if existing["dirty"]:
                continue

            if self._refresh_clean_entry(existing, meta):
                self._count_applied(applied, "changed", meta["path"])
        return applied

    def _apply_crawl_deletions(self, remote_ids, applied, crawl_started_at, crawl):
        """Remove what a complete crawl did not find. The caller holds apply_lock."""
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
            if is_desktop_trash_path(entry["path"]):
                continue
            if entry["dirty"]:
                if entry["tombstone"]:
                    # Deleted here too, so there is nothing to upload. Clearing
                    # its remote identity would turn it into a new item instead.
                    self.logger.info("Deleted both locally and remotely: %s", entry["path"])
                    self.state.finish_delete(entry, with_contents=False)
                    continue
                if is_placeholder(entry):
                    if self._is_syncing(entry["path"]):
                        continue
                    if self._forget_placeholder(entry):
                        self._count_applied(applied, "removed", entry["path"])
                        continue
                self.logger.warning("Remote deleted dirty path %s; keeping local copy for upload", entry["path"])
                self.state.clear_remote_identity(entry["path"])
                applied["detached"] += 1
                continue
            if self._is_syncing(entry["path"]):
                continue
            synced_at = entry.get("last_synced_at")
            if (
                crawl_started_at is not None
                and synced_at is not None
                and synced_at >= crawl_started_at
            ):
                self.logger.info(
                    "Keeping %s because it synced during the remote crawl",
                    entry["path"],
                )
                continue
            if crawl_started_at is not None and self.listed_at.get(remote_id, 0) >= crawl_started_at:
                # Added by a folder refresh after the crawl had listed that folder.
                continue
            if self._is_directory_type(entry["type"]) and self.state.has_unsynced_descendants(entry["path"]):
                # Removing the folder would delete those changes with it. Keep
                # it without its remote identity, so the upload pass creates it
                # again. This loop handles the entries inside it one by one.
                self.logger.warning(
                    "Remote deleted folder %s, which contains local changes that have not been uploaded; "
                    "keeping it so they can be uploaded",
                    entry["path"],
                )
                self.state.clear_remote_identity(entry["path"])
                applied["detached"] += 1
                continue
            self.logger.info("Removing clean path deleted remotely: %s", entry["path"])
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
        if self._is_directory_type(meta["type"]):
            self.mirror.ensure_dir(local_path)
            hydrated = True
        else:
            self.mirror.materialize_placeholder(local_path, meta["size"], meta["mtime"])
            hydrated = meta["size"] == 0
        self.state.upsert_entry(
            {
                **meta,
                "hydrated": hydrated,
                "dirty": False,
                "tombstone": False,
                "synced_path": local_path,
            }
        )
        if meta["type"] == "file" and not hydrated:
            self._schedule_download(local_path)

    def _remote_file_changed(self, entry, meta):
        """Return True if *meta* describes another version of a file than *entry*."""
        if entry["remote_etag"] != meta["remote_etag"] or entry["mtime"] != meta["mtime"]:
            return True
        if entry["size"] == meta["size"]:
            return False
        # Downloading the same version again would give the same size again.
        return self.odd_sizes.get(meta["remote_drivewsid"]) != (meta["remote_etag"], meta["size"])

    @staticmethod
    def _already_recorded(entry, meta):
        """Return True if writing *meta* to the clean *entry* would change nothing.

        Each write is its own disk transaction, and a crawl brings every item
        in the drive, nearly all of them unchanged.
        """
        if entry is None or entry["dirty"] or entry["tombstone"] or entry["synced_path"] != meta["path"]:
            return False
        # An unequal size was judged by _remote_file_changed() already.
        ignored = {"listed_at", "size"}
        if meta["type"] != "file":
            # iCloud gives folders no modification time; meta has the current time.
            ignored.add("mtime")
        return all(entry.get(key) == value for key, value in meta.items() if key not in ignored)

    def _refresh_clean_entry(self, entry, meta):
        """Bring a clean entry up to date with *meta*; return True if it was renamed or changed."""
        oldpath = entry["path"]
        newpath = meta["path"]
        renamed = oldpath != newpath
        if oldpath != newpath and self.mirror.exists(oldpath):
            self._log_sync("remote-rename", path=oldpath, target_path=newpath, entry_type=meta["type"])
            self.mirror.rename_path(oldpath, newpath)
            self.state.rename_tree(oldpath, newpath, root_dirty=False, update_synced=True)
            entry = self.state.get_entry(newpath)
        elif oldpath != newpath:
            self._log_sync("remote-rename", path=oldpath, target_path=newpath, entry_type=meta["type"])
            self.state.rename_tree(oldpath, newpath, root_dirty=False, update_synced=True)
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

        should_replace = entry is None or self._remote_file_changed(entry, meta)
        hydrated = bool(entry and entry["hydrated"] and not should_replace)
        if should_replace:
            self._log_sync(
                "remote-update",
                path=newpath,
                old_etag=entry.get("remote_etag") if entry else None,
                new_etag=meta.get("remote_etag"),
                size=meta.get("size"),
            )
            self.mirror.materialize_placeholder(newpath, meta["size"], meta["mtime"])
            hydrated = meta["size"] == 0
        elif self._already_recorded(entry, meta):
            if not hydrated:
                self._schedule_download(newpath)
            return renamed
        self.state.upsert_entry(
            {
                **meta,
                "hydrated": hydrated,
                "dirty": False,
                "tombstone": False,
                "local_sha256": entry.get("local_sha256") if hydrated and entry else None,
                "last_synced_at": entry.get("last_synced_at") if entry else None,
                "synced_path": newpath,
            }
        )
        if not hydrated:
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
        """Bring a file that was renamed or touched here but never downloaded up to date with *meta*.

        It has no contents that could conflict with those on iCloud. A name or
        folder that it got here is still to be sent.
        """
        path = entry["path"]
        lock = self._path_lock(path)
        if not lock.acquire(blocking=False):
            return False  # Being downloaded: the next listing settles it.
        try:
            with self.state.lock:
                entry = self.state.get_entry(path)
                if not entry or not is_placeholder(entry) or entry["remote_drivewsid"] != meta["remote_drivewsid"]:
                    return False
                if entry["synced_path"] == meta["path"] or not self.state.is_in_place(path, entry["synced_path"]):
                    self.mirror.materialize_placeholder(path, meta["size"], meta["mtime"])
                    self.state.upsert_entry(
                        {
                            **entry,
                            **meta,
                            "path": path,
                            "parent_path": entry["parent_path"],
                            "synced_path": meta["path"],
                            "hydrated": meta["size"] == 0,
                            "local_sha256": None,
                        }
                    )
                    return True
                # Only touched here, and moved on iCloud: it is moved here too.
                entry["dirty"] = 0
                self.state.upsert_entry(entry)
        finally:
            lock.release()
        return self._refresh_clean_entry(entry, meta)

    def _resolve_conflict(self, entry):
        """Keep the local version of *entry*, with what is in it, under another name.

        Returns False if there is none, because it was never downloaded.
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
        self.logger.warning("Conflict on %s; preserving local version as %s", entry["path"], conflict_path)
        if self.mirror.exists(entry["path"]):
            self.mirror.rename_path(entry["path"], conflict_path)
        self.state.detach_subtree_as_conflict(entry["path"], conflict_path)
        subtree = self.state._fetch_subtree(conflict_path)
        for child in subtree:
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

    def _note_api_error(self, exc, op, path=None):
        """Classify a failed iCloud request and record session-wide problems.

        Returns the classify_icloud_error() category. Never raises: it runs in
        except blocks on the sync threads and on FUSE threads.
        """
        try:
            category = classify_icloud_error(exc)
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

    def _note_api_ok(self, started_mono):
        """Record a successful iCloud request that started at *started_mono*.

        Only a request that started after the session was marked expired clears
        the mark; one that was already in flight proves nothing. FUSE threads
        call this while holding a path lock, so warmup resumes on its own thread.
        """
        with self.api_state_lock:
            self.last_api_ok_at = time.time()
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
            if self._note_api_error(exc, "download", path) in ("auth", "terms"):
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
            retry_delay = self._retry_delay_for_attempt(attempt)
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
            snapshot = self._crawl_remote_snapshot(result=crawl)
            self._apply_remote_snapshot(snapshot, crawl_started_at=crawl_started_at, crawl=crawl)
            self._log_sync(
                "refresh-complete",
                reason=reason,
                complete=crawl.get("complete"),
                folders_failed=crawl.get("folders_failed"),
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
        error = None
        was_expired = self.auth_expired_since is not None
        uploads_remaining = self._manual_upload_pass()
        if isinstance(uploads_remaining, str):
            error, uploads_remaining = uploads_remaining, self._count_pending_uploads()
        crawl = {}
        # Also False when some folders could not be listed: what is in them
        # was not checked.
        refresh_ok = self._run_remote_refresh("manual", crawl=crawl)
        if was_expired and self.auth_expired_since is None and uploads_remaining and error is None:
            # The upload pass was paused by the expired session, and this
            # refresh found it valid again: upload now rather than report a
            # failure that a second Sync Now would not have.
            uploads_remaining = self._manual_upload_pass()
            if isinstance(uploads_remaining, str):
                error, uploads_remaining = uploads_remaining, self._count_pending_uploads()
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

    def _folder_to_refresh(self, path):
        """Return the remote node of a folder that is in sync, or None."""
        if path == "/":
            return DriveNode(self.drive, {"drivewsid": ROOT_DRIVEWSID})
        entry = self.state.get_entry(path)
        if (
            not entry
            or entry["dirty"]
            or entry["tombstone"]
            or not entry["remote_drivewsid"]
            or not self._is_directory_type(entry["type"])
        ):
            return None
        return self._node_from_entry(entry)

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
        unlisted, parents = [], set()
        for path, node in nodes.items():
            remote_id = node.data["drivewsid"]
            if path != "/" and self._answer_says_gone(answers.get(remote_id, {})):
                if answers[remote_id].get("parentId") == TRASH_PARENT_ID:
                    self._remove_gone_folder(path, remote_id, listed_at)
                else:
                    # An unknown id: believe it only if the parent doesn't list the folder either.
                    parents.add(os.path.dirname(path) or "/")
            elif remote_id in listed:
                unlisted += self._apply_folder_listing(path, remote_id, listed[remote_id], listed_at)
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
        with self.apply_lock:
            current = self._folder_to_refresh(path)
            if current is None or current.data["drivewsid"] != remote_id:
                return
            entry = self.state.get_entry(path)
            inside = path.rstrip("/") + "/"
            if (
                self.state.has_unsynced_descendants(path)
                or any(busy == path or busy.startswith(inside) for busy in list(self.syncing_paths))
                or (entry["last_synced_at"] or 0) >= int(listed_at)
            ):
                # The next full crawl keeps such a folder and uploads it again.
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
        """Apply one folder's listing; return the paths of folders that it no longer has."""
        unlisted = []
        with self.apply_lock:
            # It may have been moved, renamed or deleted during the request.
            current = self._folder_to_refresh(path)
            if current is None or current.data["drivewsid"] != remote_id:
                return unlisted
            snapshot = {}
            for child in children:
                child_path = path.rstrip("/") + "/" + child.name
                if not is_desktop_trash_path(child_path):
                    meta = self._node_to_meta(child, child_path)
                    meta["listed_at"] = listed_at
                    snapshot[meta["remote_drivewsid"]] = meta
            applied = self._apply_listed(snapshot, int(listed_at))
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
        lock = self._path_lock(path)
        if not lock.acquire(blocking=False):
            # Being written or downloaded: the next listing settles it.
            return
        try:
            entry = self.state.get_entry(path)
            if (
                not entry
                or entry["dirty"]
                or entry["tombstone"]
                or not entry["remote_drivewsid"]
                or self._is_syncing(path)
                or (entry["last_synced_at"] or 0) >= int(listed_at)
                or self.listed_at.get(entry["remote_drivewsid"], 0) >= listed_at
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
        finally:
            lock.release()

    def sync_dirty_entries(self):
        dirty_entries = [
            entry for entry in self.state.list_dirty_entries()
            if self._entry_allowed_to_sync(entry)
        ]
        if not dirty_entries:
            return

        if self.auth_expired_since is not None:
            self._log_sync("dirty-scan-paused", level=logging.DEBUG, dirty_count=len(dirty_entries))
            return

        self._log_sync("dirty-scan", dirty_count=len(dirty_entries))

        # What is in a folder is deleted before the folder.
        tombstones = sorted(
            [entry for entry in dirty_entries if entry["tombstone"]],
            key=lambda entry: (entry["synced_path"] or entry["path"]).count("/"),
            reverse=True,
        )
        regular = sorted(
            [entry for entry in dirty_entries if not entry["tombstone"]],
            key=lambda entry: (entry["type"] != "folder", entry["path"].count("/"), entry["path"]),
        )

        regular = self._moves_first(regular)

        # Checked again before each entry: once one request finds the session
        # expired, the rest of the pass would fail the same way.
        for entry in tombstones:
            if self.auth_expired_since is not None:
                self._log_sync("dirty-scan-paused", level=logging.DEBUG, path=entry["path"])
                return
            if entry["remote_drivewsid"]:
                # Something sent before it may have moved it, or deleted it too.
                entry = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
                if entry is None:
                    continue
            if self._empty_deleted_folder(entry):
                self._sync_tombstone(entry)

        for entry in regular:
            if self.auth_expired_since is not None:
                self._log_sync("dirty-scan-paused", level=logging.DEBUG, path=entry["path"])
                return
            fresh = self.state.get_entry(entry["path"])
            if fresh is None or fresh["tombstone"] or not fresh["dirty"]:
                continue
            if fresh["type"] == "folder":
                self._sync_directory(fresh)
            else:
                self._sync_file(fresh)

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
                self._note_api_error(exc, "delete", path)
                self.logger.error("Failed emptying %s on iCloud to delete it: %s", path, exc)
                return False
        for entry in moved_out:
            if self.auth_expired_since is not None:
                return False
            # One sent before it may have been the folder it is in.
            entry = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
            if not entry or not entry["dirty"] or entry["tombstone"] or not self._entry_allowed_to_sync(entry):
                continue
            if self._is_directory_type(entry["type"]):
                self._sync_directory(entry)
            else:
                self._sync_file(entry)
        folder = self.state.get_entry_by_remote_id(folder["remote_drivewsid"])
        return folder is None or not self.state.list_moved_out(folder)

    def _delete_undone(self, entry):
        """Say whether the item that *entry* was to delete has been restored since."""
        if not entry["remote_drivewsid"]:
            return False
        current = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
        return current is not None and not current["tombstone"]

    def _is_syncing(self, path):
        """Say whether *path*, or a folder it is in, is being uploaded or deleted right now."""
        return any(path == busy or path.startswith(busy + "/") for busy in list(self.syncing_paths))

    def _sync_tombstone(self, entry):
        with self._syncing(entry["path"]):
            self._sync_tombstone_now(entry)

    def _failed_delete_worked(self, entry):
        """Say whether a delete that failed, for example by timing out, may have reached iCloud."""
        try:
            data = self.drive.get_node_data(entry["remote_drivewsid"], entry.get("remote_shareid"))
        except Exception:
            return True
        return self._answer_says_gone(data) or not data.get("drivewsid")

    def _send_change(self, node, what, send, is_done=lambda item: False, insist=True):
        """Delete, move or rename *node* with *send*; raise if iCloud refuses.

        iCloud answers 200 even then, with the reason in the item's status. It
        is ETAG_CONFLICT when the item changed since it was last listed, which
        for a folder only takes a file being added. Unless *insist* is False,
        send it again with the current etag then. Leaves the latest etag in
        *node*, and returns whether iCloud gave one.
        """
        for attempt in range(3):
            answer = send()
            items = answer.get("items") if isinstance(answer, dict) else None
            item = items[0] if items else {}
            status = item.get("status") or "OK"
            if item.get("etag"):
                node.data["etag"] = item["etag"]
            if status == "OK" or is_done(item):
                return bool(item.get("etag"))
            if not insist or status != "ETAG_CONFLICT" or not item.get("etag"):
                break
        raise RuntimeError("iCloud refused to %s it (%s)" % (what, status))

    def _sync_tombstone_now(self, entry):
        if self._delete_undone(entry):
            self._log_sync("delete-undone", path=entry["synced_path"] or entry["path"])
            return
        path = entry["synced_path"] or entry["path"]
        self._log_sync("delete-start", path=path, remote=bool(entry["remote_drivewsid"]))
        if entry["remote_drivewsid"]:
            try:
                node = self._node_from_entry(entry)
                # Move to iCloud Drive's "Recently Deleted" (recoverable for
                # ~30 days, like deleting on a Mac or iCloud.com) rather than
                # deleting permanently.
                self._send_change(node, "delete", node.move_to_trash, is_done=self._answer_says_gone)
                self._retire_remote_id(entry["remote_drivewsid"])
            except Exception as exc:
                self._note_api_error(exc, "delete", path)
                self.logger.error("Failed moving remote path %s to iCloud trash: %s", path, exc)
                # A delete is simply tried again, but one undone meanwhile
                # isn't. If it did reach iCloud, the restored item has to be
                # uploaded, or it would soon be removed here as well.
                if self._delete_undone(entry) and self._failed_delete_worked(entry):
                    self._retire_remote_id(entry["remote_drivewsid"])
                    self.state.finish_delete(entry)
                return
        kept = self.state.finish_delete(entry)
        self._log_sync("delete-complete", path=path)
        if kept:
            self._log_sync("restored-during-delete", path=kept[0], entries=len(kept))

    def _sync_directory(self, entry):
        with self._syncing(entry["path"]):
            self._sync_directory_now(entry)

    def _sync_directory_now(self, entry):
        parent_node = self._ensure_remote_parent(entry["path"])
        if parent_node is None:
            self._note_upload_blocked(entry["path"])
            return
        entry = self._read_again(entry)  # It may have moved on iCloud with its parent.

        try:
            self._log_sync(
                "directory-sync-start",
                path=entry["path"],
                remote_exists=bool(entry["remote_drivewsid"]),
                synced_path=entry.get("synced_path"),
            )
            if not entry["remote_drivewsid"]:
                self._free_name(self.state.remote_path(entry["path"]))
                parent_node.mkdir(os.path.basename(entry["path"]))
                meta = self._refresh_child_meta(os.path.dirname(entry["path"]) or "/", os.path.basename(entry["path"]))
                # iCloud creates nothing if the name is taken. A folder made
                # on another device will do, but not one this state knows.
                owner = self.state.get_entry_by_remote_id(meta["remote_drivewsid"])
                if (owner and owner["path"] != entry["path"]) or not self._is_directory_type(meta["type"]):
                    raise RuntimeError("its name is still taken on iCloud")
                self.state.mark_clean(entry["path"], meta)
                self._log_sync("directory-create-complete", path=entry["path"])
                return

            self._sync_move_or_rename(entry)
            self.state.mark_synced_subtree(entry["path"], entry["remote_drivewsid"])
            self._log_sync("directory-sync-complete", path=entry["path"])
        except Exception as exc:
            self._note_api_error(exc, "folder", entry["path"])
            self.logger.error("Failed syncing directory %s: %s", entry["path"], exc)

    def _read_again(self, entry):
        """Return *entry* with what was recorded for it since it was read."""
        current = self.state.get_entry(entry["path"])
        return current if current and current["remote_drivewsid"] == entry["remote_drivewsid"] else entry

    def _sync_file(self, entry):
        with self._syncing(entry["path"]):
            self._sync_file_now(entry)

    def _sync_file_now(self, entry):
        parent_node = self._ensure_remote_parent(entry["path"])
        if parent_node is None:
            self._note_upload_blocked(entry["path"])
            return
        entry = self._read_again(entry)  # It may have moved on iCloud with its parent.

        try:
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

            self.ensure_local_file(entry["path"])

            if entry["remote_drivewsid"]:
                self._sync_move_or_rename(entry)
                entry = self._read_again(entry)

            current = self._current_version(parent_node, entry)
            if current is not None and self._changed_elsewhere(entry, current):
                return

            uploaded = self._file_version(entry["path"])
            upload_started = time.monotonic()
            with open(self.mirror.local_path(entry["path"]), "rb") as handle:
                stream = NamedFileStream(handle, os.path.basename(entry["path"]))
                if current is None:
                    parent_node.upload(stream)
                else:
                    self._upload_new_version(parent_node, current, stream)
            self._note_api_ok(upload_started)
            if current is None and entry["remote_drivewsid"]:
                self._retire_remote_id(entry["remote_drivewsid"])

            meta = self._refresh_child_meta(os.path.dirname(entry["path"]) or "/", os.path.basename(entry["path"]))
            checksum = self.mirror.file_sha256(entry["path"])
            self.state.mark_clean(entry["path"], meta, checksum)
            if self._file_version(entry["path"]) != uploaded:
                # Saved again during the upload: that version is next.
                self.state.mark_dirty(entry["path"])
            self._log_sync("file-sync-complete", path=entry["path"], size=meta.get("size"))
        except Exception as exc:
            self._note_api_error(exc, "upload", entry["path"])
            self.logger.error("Failed syncing file %s: %s", entry["path"], exc)

    def _file_version(self, path):
        stats = self.mirror.stat_local(path)
        return stats.st_ino, stats.st_size, stats.st_mtime_ns

    def _current_version(self, parent_node, entry):
        """Return iCloud's node for the file *entry* is to update or collides with, or None."""
        name = os.path.basename(entry["path"])
        namesake = None
        for child in parent_node.get_children(force=True):
            if entry["remote_drivewsid"] and child.data["drivewsid"] == entry["remote_drivewsid"]:
                return child
            if child.name == name:
                namesake = child
        if namesake is not None:
            owner = self.state.get_entry_by_remote_id(namesake.data["drivewsid"])
            if owner and owner["path"] != entry["path"]:
                raise RuntimeError("its name is still taken on iCloud, by something that was moved or deleted here")
        return namesake

    def _changed_elsewhere(self, entry, current):
        """Settle the upload of *entry* if iCloud has a version of it that wasn't seen yet.

        Returns False if there is none, so the upload can go ahead.
        """
        same_item = current.data["drivewsid"] == entry["remote_drivewsid"]
        # "structure::content": the first part changes with the name or folder.
        known, now = ((etag or "").split("::")[-1] for etag in (entry["remote_etag"], current.data.get("etag")))
        if same_item and (not known or known == now):
            return False
        meta = self._node_to_meta(current, entry["path"])
        with self.apply_lock:
            version = self._file_version(entry["path"])
            if self._same_contents(current, entry["path"]):
                # Most likely an upload of ours whose answer got lost.
                self.state.mark_clean(entry["path"], meta, self.mirror.file_sha256(entry["path"]))
                if self._file_version(entry["path"]) != version:
                    self.state.mark_dirty(entry["path"])
                self._log_sync("file-already-uploaded", path=entry["path"])
                return True
            self._resolve_conflict(self.state.get_entry(entry["path"]))
            self._materialize_remote_entry(meta)
        return True

    def _same_contents(self, node, path):
        size = int(node.data.get("size") or 0)
        if node.type != "file" or size != self.mirror.stat_local(path).st_size:
            return False
        if not size:
            return True
        digest = hashlib.sha256()
        with closing(node.open(stream=True)) as response:
            for chunk in response.iter_content(IO_CHUNK_SIZE):
                digest.update(chunk)
        return digest.hexdigest() == self.mirror.file_sha256(path)

    def _upload_new_version(self, parent_node, node, stream):
        """Upload *stream* as the new contents of the existing file *node*.

        pyicloud can only add files. This is its send_file() with the command
        that updates one, so iCloud has the old version until it has the new.
        """
        drive, zone = self.drive, node.data["zone"]
        params = dict(drive.params)
        params.update(drive._get_token_from_cookie())
        _, url = drive._get_upload_contentws_url(stream, zone, params)
        response = drive.session.post(url, files={stream.name: stream})
        drive._raise_if_error(response)
        sent = response.json()["singleFile"]
        data = {
            "signature": sent["fileChecksum"],
            "wrapping_key": sent["wrappingKey"],
            "reference_signature": sent["referenceChecksum"],
            "size": sent["size"],
        }
        if sent.get("receipt"):  # absent for empty files
            data["receipt"] = sent["receipt"]
        now = int(time.time() * 1000)
        response = drive.session.post(
            drive._document_root + f"/ws/{zone}/update/documents",
            params=params,
            headers={"Content-Type": "text/plain"},
            json={
                "command": "modify_file",
                "document_id": node.data["docwsid"],
                "data": data,
                "path": {"starting_document_id": parent_node.data["docwsid"], "path": stream.name},
                "allow_conflict": True,
                "create_short_guid": True,
                "file_flags": {"is_writable": True, "is_executable": False, "is_hidden": False},
                "mtime": now,
                "btime": now,
            },
        )
        drive._raise_if_error(response)
        answer = response.json()
        for part in [answer, *(answer.get("results") or [])]:
            status = part.get("status") or {}
            if status.get("status_code"):
                raise RuntimeError("iCloud refused the new version (%s)" % (status.get("error_message") or status))

    def _note_upload_blocked(self, path):
        """Log, at most every UPLOAD_BLOCKED_LOG_SECONDS per path, an upload skipped for a missing parent."""
        now = time.monotonic()
        last = self.upload_blocked_logged.get(path)
        if last is not None and now - last < self.UPLOAD_BLOCKED_LOG_SECONDS:
            return
        if len(self.upload_blocked_logged) > 10000:
            self.upload_blocked_logged.clear()
        self.upload_blocked_logged[path] = now
        self._log_sync("upload-blocked", level=logging.WARNING, path=path, reason="parent-missing")

    def _sync_move_or_rename(self, entry):
        synced_path = entry["synced_path"]
        target_path = self.state.remote_path(entry["path"])
        if not synced_path or synced_path == target_path:
            return
        self._free_name(target_path, entry["remote_drivewsid"])
        old_parent, old_name = os.path.split(synced_path)
        new_parent, new_name = os.path.split(target_path)
        if (
            old_parent != new_parent
            and old_name != new_name
            and self.state.get_entry_by_synced_path(new_parent.rstrip("/") + "/" + old_name, entry["remote_drivewsid"])
        ):
            # It is moved before it gets its new name, and the old one is taken there.
            self._rename_aside(entry)
            current = self.state.get_entry_by_remote_id(entry["remote_drivewsid"])
            entry = {**entry, "synced_path": current["synced_path"], "remote_etag": current["remote_etag"]}
            synced_path = entry["synced_path"]
            old_name = os.path.basename(synced_path)

        self._log_sync("move-start", path=synced_path, target_path=entry["path"])
        node = self._node_from_entry(entry)
        # A moved file is uploaded again next, replacing the one on iCloud. If
        # that changed, leave it: the next check makes it a conflict and keeps both.
        insist = self._is_directory_type(entry["type"])
        if old_parent != new_parent:
            local_parent = os.path.dirname(entry["path"])
            destination = self._remote_node_for_path(local_parent)
            if destination is None:
                raise RuntimeError(f"Remote parent not available for {local_parent}")
            if self._send_change(
                node,
                "move",
                lambda: self.drive.move_nodes_to_node([node], destination),
                insist=insist,
            ):
                self.state.set_remote_etag(entry["remote_drivewsid"], node.data["etag"])
            else:
                node = self._refresh_node_by_id(
                    entry["remote_drivewsid"],
                    entry.get("remote_shareid"),
                )
            # Noted at once: if what follows fails, only that is left to do.
            moved_path = normalize_icloud_path(new_parent + "/" + old_name)
            self._note_moved(entry["remote_drivewsid"], synced_path, moved_path)
            synced_path = moved_path
        if old_name != new_name:
            if self._send_change(node, "rename", lambda: node.rename(new_name), insist=insist):
                self.state.set_remote_etag(entry["remote_drivewsid"], node.data["etag"])
            self._note_moved(entry["remote_drivewsid"], synced_path, target_path)
        self._log_sync("move-complete", path=entry["synced_path"], target_path=entry["path"])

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
        new_path = "%s (replaced %s)%s" % (base, time.strftime("%Y-%m-%d %H.%M.%S"), extension)
        if not self._path_allowed(new_path):
            raise RuntimeError("%s has to be renamed first, but that name is all that may be synced" % synced_path)
        self._log_sync("rename-aside", path=synced_path, target_path=new_path)
        node = self._node_from_entry(entry)
        with self._syncing(new_path):
            if self._send_change(node, "rename", lambda: node.rename(os.path.basename(new_path)), insist=is_folder):
                self.state.set_remote_etag(entry["remote_drivewsid"], node.data["etag"])
            self._note_moved(entry["remote_drivewsid"], synced_path, new_path)

    def _note_moved(self, remote_drivewsid, old, new):
        self._note_listed(remote_drivewsid, time.time())  # Listings from before this are out of date.
        with self.state.lock:
            # It may have been renamed again here since that was sent.
            current = self.state.get_entry_by_remote_id(remote_drivewsid)
            if current:
                self.state.note_remote_moved(current["path"], old, new)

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
        parent_entry = self.state.get_entry(parent_path)
        if not parent_entry:
            return None
        if parent_entry["dirty"]:
            self._sync_directory(parent_entry)
            parent_entry = self.state.get_entry(parent_path)
        if not parent_entry or not parent_entry["remote_drivewsid"]:
            return None
        return self._node_from_entry(parent_entry)

    def _refresh_child_meta(self, parent_path, child_name):
        parent = self._remote_node_for_path(parent_path)
        if parent is None:
            raise RuntimeError(f"Missing remote parent: {parent_path}")
        for child in parent.get_children(force=True):
            if child.name == child_name:
                return self._node_to_meta(
                    child,
                    "/" + child.name if parent_path == "/" else parent_path.rstrip("/") + "/" + child.name,
                )
        raise KeyError(f"Missing child {child_name} under {parent_path}")

    def _remote_node_for_path(self, path):
        if path == "/" or path == "":
            return self.drive.root
        entry = self.state.get_entry(path)
        if not entry or not entry["remote_drivewsid"]:
            return None
        return self._node_from_entry(entry)

    def _refresh_node_by_id(self, remote_drivewsid, remote_shareid=None):
        data = self.drive.get_node_data(remote_drivewsid, remote_shareid)
        return DriveNode(self.drive, data)

    def _node_from_entry(self, entry):
        data = {
            "drivewsid": entry["remote_drivewsid"],
            "docwsid": entry.get("remote_docwsid"),
            "etag": entry.get("remote_etag"),
            "zone": entry.get("remote_zone"),
            "shareID": entry.get("remote_shareid"),
            "size": int(entry.get("size", 0) or 0),
            "type": entry.get("type", "file").upper(),
            "name": os.path.basename(entry["path"].rstrip("/")) or "root",
        }
        return DriveNode(self.drive, data)

    def _node_to_meta(self, node, path):
        data = node.data
        node_type = data.get("type", "FILE").lower()
        if self._is_directory_type(node_type):
            size = 0
        else:
            size = int(data.get("size", 0) or 0)
        return {
            "path": path,
            "type": node_type,
            "parent_path": os.path.dirname(path) or "/",
            "remote_drivewsid": data.get("drivewsid"),
            "remote_docwsid": data.get("docwsid"),
            "remote_etag": data.get("etag"),
            "remote_zone": data.get("zone"),
            "remote_shareid": data.get("shareID"),
            "size": size,
            "mtime": parse_remote_time(data.get("dateModified")),
        }

    def _entry_conflicts(self, entry, meta):
        return (
            (entry.get("synced_path") and entry["synced_path"] != meta["path"])
            or (
                entry.get("remote_etag")
                and entry["remote_etag"] != meta["remote_etag"]
                # A folder's changes with every file added to it, which is no
                # reason to bring back a folder that was deleted here.
                and not (entry["tombstone"] and self._is_directory_type(entry["type"]))
            )
        )

    def _conflict_path(self, path):
        dirname = os.path.dirname(path) or "/"
        basename = os.path.basename(path)
        stamp = datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S")
        return (
            "/" + f"{basename}.local-conflict-{stamp}"
            if dirname == "/"
            else dirname.rstrip("/") + "/" + f"{basename}.local-conflict-{stamp}"
        )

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

    def _move_into_local_trash(self, oldpath, newpath):
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("unlink", oldpath):
            return -errno.EACCES
        entry = self.state.get_entry(oldpath)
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
                subtree = self.state._fetch_subtree(normalize_icloud_path(oldpath))
                if any(is_placeholder(item) for item in subtree):
                    raise RuntimeError("iCloud has new contents for it that are not downloaded yet")
                if self.mirror.exists(newpath):
                    self.mirror.remove_tree(newpath)
                self.mirror.rename_path(oldpath, newpath)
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
                self._remember_trashed(newpath, subtree)
                self.state.remove_subtree(normalize_icloud_path(oldpath))
                for item in tombstones:
                    self.state.upsert_entry({**item, "tombstone": True, "dirty": True})
                    self.state.queue_op("delete", item["path"])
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
            if self.mirror.exists(newpath):
                self.mirror.remove_tree(newpath)
                existing = self.state.get_entry(newpath)
                if existing:
                    if existing["remote_drivewsid"]:
                        self.state.mark_tombstone(newpath)
                    else:
                        self.state.remove_subtree(newpath)
            self.mirror.rename_path(oldpath, newpath)
            with self.state.lock:
                trashed = self.state.trashed_entries.pop(oldpath, [])
            before = {entry["path"]: entry for entry in trashed if not entry["tombstone"]}

            restored = []
            root_local = self.mirror.local_path(newpath)
            if os.path.isdir(root_local):
                for dirpath, dirnames, filenames in os.walk(root_local):
                    dirnames.sort()
                    rel = os.path.relpath(dirpath, root_local)
                    icloud_dir = newpath if rel == "." else normalize_icloud_path(newpath + "/" + rel)
                    restored.append((icloud_dir, "folder"))
                    for name in sorted(filenames):
                        restored.append((normalize_icloud_path(icloud_dir + "/" + name), "file"))
            else:
                restored.append((normalize_icloud_path(newpath), "file"))

            for path, entry_type in restored:
                stats = self.mirror.stat_local(path)
                checksum = None if entry_type == "folder" else self.mirror.file_sha256(path)
                # The uploader may be finishing the delete right now, so the
                # entry must not change between reading and writing it.
                with self.state.lock:
                    self._track_restored(path, entry_type, stats, checksum, newpath, before)
            with self.state.lock:
                self._delete_again(newpath, trashed)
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
                        "local_sha256": checksum,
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
                    "local_sha256": checksum,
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
        """Let the sync engine, if there is one, track session-wide iCloud failures."""
        if self.sync_engine is not None:
            self.sync_engine._note_api_error(exc, op, path)

    def shutdown(self):
        self.stopping.set()
        self.sync_requested.set()  # wakes the icloud-manual thread so it exits
        if self.sync_engine is not None:
            self.sync_engine.shutdown()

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
                self._sleep(delay)
                if self.stopping.is_set():
                    raise
            attempt += 1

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
                return self.create(path, 0o644, flags)
            return -errno.ENOENT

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

    def create(self, path, mode, flags=None):
        if is_desktop_trash_path(path):
            return self._local_only_errno("create", path, lambda: self.mirror.create_file(path))
        if not self._is_authenticated():
            return -errno.EACCES
        if not self._mutation_allowed("create", path):
            return -errno.EACCES
        try:
            self.mirror.create_file(path)
            stats = self.mirror.stat_local(path)
            with self.state.lock:
                # Created again before its delete was sent: a new version of
                # the same iCloud file.
                deleted = self.state.get_entry(path)
                if not (deleted and deleted["type"] == "file" and deleted["tombstone"]):
                    self.state.set_aside_deletes(path)
                    deleted = {"synced_path": None}
                self.state.upsert_entry(
                    {
                        **deleted,
                        "path": path,
                        "type": "file",
                        "parent_path": os.path.dirname(path) or "/",
                        "size": 0,
                        "mtime": int(stats.st_mtime),
                        "hydrated": True,
                        "dirty": True,
                        "tombstone": False,
                        "local_sha256": None,
                    }
                )
            self.state.queue_op("create", path)
            self._log_file_op("create", path, mode=oct(mode), flags=flags)
            return 0
        except Exception as exc:
            self.logger.error("Error creating file %s: %s", path, exc)
            return -errno.EIO

    def read(self, path, size, offset):
        entry = self.state.get_entry(path)
        if is_desktop_trash_path(path):
            if entry and is_placeholder(entry):
                return -errno.EIO  # From an older version; see _forget_desktop_trash_entries().
            try:
                return self.mirror.read(path, size, offset)
            except OSError as exc:
                return -(exc.errno or errno.EIO)
        if not entry or entry["type"] != "file" or entry["tombstone"]:
            return -errno.ENOENT

        try:
            if not entry["hydrated"]:
                if self.sync_engine is None:
                    # No session — cannot hydrate; if placeholder exists it has no data
                    self.logger.warning(
                        "Cannot hydrate %s: no iCloud session. %s", path, self._sign_in_advice()
                    )
                    return -errno.EIO
                self.sync_engine.ensure_local_file(path)
            self._log_file_op("read", path, level=logging.DEBUG, size=size, offset=offset)
            return self.mirror.read(path, size, offset)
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
        entry = self.state.get_entry(path)
        if entry and not entry["hydrated"]:
            try:
                self.sync_engine.ensure_local_file(path)
            except Exception as exc:
                self._note_api_error(exc, "write", path)
                self.logger.error("Failed hydrating before write %s: %s", path, exc)
                return -errno.EIO

        try:
            written = self.mirror.write(path, buf, offset)
            stats = self.mirror.stat_local(path)
            checksum = self.mirror.file_sha256(path)
            if not entry:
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
                        "local_sha256": checksum,
                        "synced_path": None,
                    }
                )
            else:
                self.state.mark_dirty(path, stats.st_size, int(stats.st_mtime), 1, checksum)
            self.state.queue_op("update", path)
            self._log_file_op("write", path, size=len(buf), offset=offset, written=written)
            return written
        except Exception as exc:
            self.logger.error("Error writing %s: %s", path, exc)
            return -errno.EIO

    def flush(self, path):
        return 0

    def release(self, path, flags):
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
            self.mirror.ensure_dir(path)
            stats = self.mirror.stat_local(path)
            with self.state.lock:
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
        entry = self.state.get_entry(path)
        if not entry:
            return -errno.ENOENT

        try:
            self.mirror.remove_dir(path)
            if entry["remote_drivewsid"]:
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
        entry = self.state.get_entry(path)
        if not entry:
            return -errno.ENOENT

        try:
            if self.mirror.exists(path):
                self.mirror.remove_file(path)
            if self.state.inherit_identity(entry):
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
                if self.mirror.exists(newpath):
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
        entry = state.get_entry(oldpath)
        if not entry:
            return -errno.ENOENT

        if normalize_icloud_path(oldpath) == normalize_icloud_path(newpath):
            return 0
        is_directory = sync_engine._is_directory_type(entry["type"])
        replaced = state.get_entry(newpath)
        if self.mirror.is_dir(newpath):
            if not is_directory:
                return -errno.EISDIR
            # An empty folder may be replaced, but not one that iCloud has too:
            # there it may have got files since.
            if self.mirror.listdir(newpath) or (replaced and replaced["remote_drivewsid"]):
                return -errno.ENOTEMPTY
        elif is_directory and self.mirror.exists(newpath):
            return -errno.ENOTDIR
        if not is_directory and replaced and replaced["type"] == "file":
            return self._rename_over_file(oldpath, newpath)

        if is_directory:
            old_root = normalize_icloud_path(oldpath)
            new_root = normalize_icloud_path(newpath)
            for descendant in state._fetch_subtree(old_root):
                source_path = normalize_icloud_path(descendant["path"])
                suffix = source_path[len(old_root) :]
                target_path = normalize_icloud_path(new_root + suffix)
                if not self._mutation_allowed("rename", source_path, target_path):
                    return -errno.EACCES

        try:
            # One step for the uploader, which takes a file that is missing for a deleted one.
            with self.state.lock:
                if self.mirror.exists(newpath):
                    self.mirror.remove_tree(newpath)
                    existing = self.state.get_entry(newpath)
                    if existing:
                        if existing["remote_drivewsid"]:
                            self.state.mark_tombstone(newpath)
                        else:
                            self.state.remove_subtree(newpath)
                self.mirror.rename_path(oldpath, newpath)
                try:
                    self.state.rename_tree(oldpath, newpath, root_dirty=True)
                except Exception:
                    self.mirror.rename_path(newpath, oldpath)
                    raise
            self.state.queue_op("rename", oldpath, newpath)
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
            # Not while the old version is being downloaded.
            with self.sync_engine._path_lock(newpath):
                checksum = self.mirror.file_sha256(oldpath)
                self.mirror.rename_path(oldpath, newpath)
                stats = self.mirror.stat_local(newpath)
                self.state.replace_file(oldpath, newpath, stats.st_size, int(stats.st_mtime), checksum)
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
        entry = self.state.get_entry(path)
        if entry and not entry["hydrated"]:
            try:
                self.sync_engine.ensure_local_file(path)
            except Exception as exc:
                self._note_api_error(exc, "truncate", path)
                self.logger.error("Failed hydrating before truncate %s: %s", path, exc)
                return -errno.EIO

        try:
            self.mirror.truncate(path, length)
            stats = self.mirror.stat_local(path)
            checksum = self.mirror.file_sha256(path)
            if not entry:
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
                        "local_sha256": checksum,
                        "synced_path": None,
                    }
                )
            else:
                self.state.mark_dirty(path, stats.st_size, int(stats.st_mtime), 1, checksum)
            self.state.queue_op("update", path)
            self._log_file_op("truncate", path, length=length)
            return 0
        except Exception as exc:
            self.logger.error("Error truncating %s: %s", path, exc)
            return -errno.EIO

    def mknod(self, path, mode, dev):
        if not stat.S_ISREG(mode):
            return -errno.ENOSYS
        return self.create(path, mode)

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
            if not self.mirror.exists(path):
                return -errno.ENOENT
            atime, mtime = times if times else (time.time(), time.time())
            self.mirror.set_mtime(path, int(mtime))
            stats = self.mirror.stat_local(path)
            if self.state.get_entry(path):
                self.state.mark_dirty(path, stats.st_size, int(stats.st_mtime))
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
    "Sync Now". The generated service and icloudctl always pass -f.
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
    controller.start()
    fs.start_manual_sync_worker()

    exit_status = 1
    try:
        try:
            fs.init_icloud(username, password, cache_dir, cookie_dir, require_session=interactive)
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
            fs.main()
        exit_status = 0
    finally:
        fs.shutdown()
        arm_exit_guard(exit_status)
        controller.main_finished.set()


if __name__ == "__main__":
    main()
