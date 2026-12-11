"""Scratch tests for semantic interactions between the five series PRs.

Run from the integrated clone:
  cd <clone> && python -m unittest discover -s <this dir> -t <this dir>
from the repository root.

Each test states the behaviour a user would expect from the COMBINED branch.
A failing test is a semantic interaction the per-PR tests cannot see.
"""
import io
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock
from unittest.mock import Mock

import driver
from driver import ICloudFS, ICloudSyncEngine, LocalMirror, SyncState
from pyicloud.exceptions import PyiCloudAPIResponseException

AUTH_REASON = "Authentication required for Account."
EXPIRED_BODY = '{"success":false,"error":"Missing X-APPLE-WEBAUTH-TOKEN cookie"}'


def expired_without_body():
    # pyicloud raises this when the 421 response has no text (e.g. HEAD,
    # an empty body, or a proxy that strips it): str() is "... (421)".
    return PyiCloudAPIResponseException(AUTH_REASON, 421)


def expired_with_body():
    return PyiCloudAPIResponseException(AUTH_REASON, 421, Mock(text=EXPIRED_BODY))


def node(name, node_type, drivewsid, children=(), error=None, on_list=None):
    n = Mock()
    n.name = name
    n.data = {
        "type": node_type,
        "drivewsid": drivewsid,
        "docwsid": "doc-" + drivewsid,
        "etag": "etag-1",
        "zone": "zone-1",
        "size": 0 if node_type == "FOLDER" else 5,
        "dateModified": "2026-04-06T00:00:00Z",
    }
    if error is not None:
        n.get_children.side_effect = error
    elif on_list is not None:
        def listing(*_args):
            on_list()
            return list(children)
        n.get_children.side_effect = listing
    else:
        n.get_children.return_value = list(children)
    return n


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-integ-sem-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.logger = logging.getLogger("integ-sem-%s" % id(self))
        self.logger.propagate = False
        self.logger.addHandler(logging.NullHandler())
        self.api = Mock()
        self.engine = ICloudSyncEngine(self.api, self.mirror, self.state, self.logger)
        self.engine._schedule_download = Mock()

    def tearDown(self):
        self.engine.shutdown()
        self.state.conn.close()
        shutil.rmtree(self.root)

    def add_entry(self, path, entry_type="file", dirty=False, remote=True):
        if entry_type == "folder":
            self.mirror.ensure_dir(path)
        else:
            self.mirror.write(path, b"hello", 0)
        self.state.upsert_entry(
            {
                "path": path,
                "type": entry_type,
                "parent_path": os.path.dirname(path) or "/",
                "remote_drivewsid": ("remote-" + path) if remote else None,
                "remote_etag": "etag-1",
                "size": 0 if entry_type == "folder" else 5,
                "mtime": 123,
                "hydrated": True,
                "dirty": dirty,
                "tombstone": False,
                "synced_path": path if remote else None,
            }
        )


# ---------------------------------------------------------------- PR1 x PR2
class RemoteCrawlErrorHidesStatusCode(EngineCase):
    """PR 1 wraps root failures in RemoteCrawlError(...) from exc; PR 2 classifies by exc.code."""

    def test_root_listing_421_without_body_marks_session_expired(self):
        root = node("root", "FOLDER", "root", error=expired_without_body())
        self.api.drive.root = root
        self.engine._run_remote_refresh("scheduled")
        self.assertIsNotNone(self.engine.auth_expired_since)

    def test_drive_root_421_without_body_marks_session_expired(self):
        type(self.api).drive = mock.PropertyMock(side_effect=expired_without_body())
        self.engine._run_remote_refresh("scheduled")
        self.assertIsNotNone(
            self.engine.auth_expired_since,
            "a 421 raised by api.drive.root is wrapped in RemoteCrawlError and "
            "classify_icloud_error() no longer sees its code",
        )

    def test_drive_root_421_with_token_body_marks_session_expired(self):
        # Works today only because the message still contains the token text.
        type(self.api).drive = mock.PropertyMock(side_effect=expired_with_body())
        self.engine._run_remote_refresh("scheduled")
        self.assertIsNotNone(self.engine.auth_expired_since)

    def test_classify_follows_explicit_cause(self):
        try:
            try:
                raise expired_without_body()
            except Exception as exc:
                raise driver.RemoteCrawlError("Could not list the iCloud Drive root: %s" % exc) from exc
        except driver.RemoteCrawlError as wrapped:
            self.assertEqual(driver.classify_icloud_error(wrapped), "auth")


class FirstRunAuthFailure(EngineCase):
    """PR 2 re-raises auth errors out of the crawl; PR 1's start() catches every first-run failure."""

    def test_first_run_subfolder_421_keeps_going_and_marks_expired(self):
        # Changed on purpose by PR 2: with an empty cache there is nothing to
        # protect, so a first crawl keeps what it could list instead of
        # aborting (an error escaping start() would stop the driver).
        self.api.drive.root = node("root", "FOLDER", "root", children=[
            node("Docs", "FOLDER", "f-docs", error=expired_with_body()),
            node("a.txt", "FILE", "f-a"),
        ])
        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.engine.start()  # must not raise
        self.assertIsNotNone(self.state.get_entry("/a.txt"))
        # Not auth_expired_since: a warmup download that succeeds afterwards
        # (a mock here) clears it again, so that check would race.
        self.assertTrue(any("iCloud session expired" in r.getMessage() for r in logs.records))

    def test_first_run_drive_root_421_marks_expired(self):
        type(self.api).drive = mock.PropertyMock(side_effect=expired_without_body())
        self.engine.start()
        self.assertIsNotNone(
            self.engine.auth_expired_since,
            "start() logs the first-crawl failure but never calls _note_api_error()",
        )

    def test_environment_error_on_subfolder_aborts_without_counting(self):
        self.add_entry("/keep.txt")
        self.api.drive.root = node("root", "FOLDER", "root", children=[
            node("Docs", "FOLDER", "f-docs",
                 error=OSError("Could not find a suitable TLS CA certificate bundle, invalid path: /x")),
            node("new.txt", "FILE", "f-new"),
        ])
        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.engine._run_remote_refresh("scheduled")
        self.assertIsNotNone(self.state.get_entry("/keep.txt"))
        self.assertIsNone(self.state.get_entry("/new.txt"))
        self.assertIsNotNone(self.engine.environment_error)
        self.assertTrue(any("Remote refresh failed" in r.getMessage() for r in logs.records))


# ---------------------------------------------------------------- PR1 x PR4
class ManualSyncReportsCrawlOutcome(EngineCase):
    def test_stop_during_manual_sync_reports_failure(self):
        self.api.drive.root = node("root", "FOLDER", "root", children=[
            node("A", "FOLDER", "f-a", on_list=self.engine.stop_event.set),
            node("B", "FOLDER", "f-b"),
        ])
        with self.assertLogs(self.logger, level="DEBUG") as logs:
            result = self.engine.run_manual_sync()
        self.assertIs(result["refresh_ok"], False)
        self.assertIs(result["ok"], False)
        self.assertFalse(self.engine.crawl_lock.locked())
        self.assertTrue(any(r.levelno == logging.INFO and "Remote refresh stopped" in r.getMessage()
                            for r in logs.records))

    def test_incomplete_crawl_is_not_reported_as_a_successful_sync(self):
        self.api.drive.root = node("root", "FOLDER", "root", children=[
            node("Broken", "FOLDER", "f-broken", error=RuntimeError("listing failed")),
            node("new.txt", "FILE", "f-new"),
        ])
        result = self.engine.run_manual_sync()
        self.assertIsNotNone(self.state.get_entry("/new.txt"), "adds are still applied")
        self.assertFalse(
            result["ok"],
            "icloudctl sync exits 0 although a folder could not be listed and "
            "remote deletions were skipped",
        )


# ---------------------------------------------------------------- PR2 x PR4
class ManualSyncWhileSessionExpired(EngineCase):
    def expire(self):
        self.engine._note_api_error(expired_with_body(), "download", "/x")
        self.engine.auth_expired_since_mono -= 60

    def test_sync_now_says_the_session_expired(self):
        import sync
        self.add_entry("/Docs", "folder")
        self.add_entry("/Docs/new.txt", dirty=True, remote=False)
        self.expire()
        self.api.drive.root = node("root", "FOLDER", "root", error=expired_with_body())
        result = self.engine.run_manual_sync()
        self.assertFalse(result["ok"])
        reasons = "; ".join(sync.failure_reasons(dict(result)))
        self.assertIn("expired", reasons.lower(),
                      "sync.py says %r; the real cause (expired session) is not reported" % reasons)

    def test_auth_error_escaping_manual_upload_pass_marks_session_expired(self):
        self.add_entry("/Docs/new.txt", dirty=True, remote=False)
        self.engine.sync_dirty_entries = Mock(side_effect=expired_with_body())
        # The crawl that follows must not prove the session valid again.
        self.engine._run_remote_refresh = Mock(return_value=False)
        self.engine.run_manual_sync()
        self.assertIsNotNone(
            self.engine.auth_expired_since,
            "_upload_loop notes errors escaping sync_dirty_entries (PR 2), run_manual_sync does not (PR 4)",
        )


# ---------------------------------------------------------------- PR3 x PR4
class NotSignedInAdvice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="icloud-integ-sem-")
        self.fs = ICloudFS.__new__(ICloudFS)
        self.fs.logger = logging.getLogger("integ-sem-fs")
        self.fs.logger.propagate = False
        self.fs.logger.addHandler(logging.NullHandler())
        self.fs.sync_engine = None
        self.fs.sync_marker_path = os.path.join(self.tmp, "sync_done")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_sync_py(self):
        import sync
        err = io.StringIO()
        with mock.patch.object(sync, "MARKER_FILE", self.fs.sync_marker_path), \
                mock.patch.object(sync, "get_driver_pid", return_value=4242), \
                mock.patch.object(sync, "send_sigusr1", side_effect=lambda pid: self.fs._run_manual_sync()), \
                mock.patch.object(sync, "driver_running", return_value=True), \
                mock.patch.object(sys, "argv", ["sync.py", "--quiet"]), \
                redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                sync.main()
        return cm.exception.code, err.getvalue()

    def test_offline_start_gets_restart_advice_not_auth(self):
        if not hasattr(driver, "SIGN_IN_ADVICE"):
            self.skipTest("PR 3 not merged")
        self.fs.auth_failure = {"reason": "offline_at_startup", "exc_type": "ConnectionError", "at": time.time()}
        code, err = self.run_sync_py()
        self.assertEqual(code, 1)
        self.assertNotIn("'./icloudctl auth' and then './icloudctl restart'", err,
                         "sync.py gives the advice PR 3 replaced: %s" % err.strip())
        self.assertIn("once the network is back", err)

    def test_bad_credentials_gets_configure_advice(self):
        if not hasattr(driver, "SIGN_IN_ADVICE"):
            self.skipTest("PR 3 not merged")
        self.fs.auth_failure = {"reason": "bad_credentials", "exc_type": "X", "at": time.time()}
        code, err = self.run_sync_py()
        self.assertEqual(code, 1)
        # Changed on purpose by PR 3: the advice says to correct the username
        # or password in the config file and run './icloudctl reauth', not to
        # run './icloudctl configure'.
        self.assertIn("./icloudctl reauth", err, err.strip())
        self.assertIn("password", err)


# ---------------------------------------------------------------- PR1 x PR4 (startup)
class StopDuringFirstCrawl(EngineCase):
    def test_stop_during_first_crawl_is_not_logged_as_a_failure(self):
        self.api.drive.root = node("root", "FOLDER", "root", children=[
            node("A", "FOLDER", "f-a", on_list=self.engine.stop_event.set),
            node("B", "FOLDER", "f-b"),
        ])
        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.engine.start()
        errors = [r.getMessage() for r in logs.records if r.levelno >= logging.ERROR]
        self.assertEqual(errors, [], "a stop during the first crawl is logged as: %s" % errors)


# ---------------------------------------------------------------- PR2 x pr/44
class RevalidateWhileExpired(EngineCase):
    def setUp(self):
        super().setUp()
        if not hasattr(self.engine, "revalidate_file"):
            self.skipTest("pr/44 not merged")
        self.engine.revalidate_on_open = True
        self.engine.revalidate_ttl_seconds = 0

    def test_revalidation_421_is_noted_once_not_warned_per_open(self):
        self.add_entry("/Docs", "folder")
        self.add_entry("/Docs/a.txt")
        self.engine._refresh_child_meta = Mock(side_effect=expired_with_body())
        with self.assertLogs(self.logger, level="DEBUG") as logs:
            for _ in range(3):
                self.engine.revalidate_file("/Docs/a.txt")
        self.assertIsNotNone(self.engine.auth_expired_since,
                             "revalidate_file() swallows the 421 without _note_api_error()")
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        # One warning for the session, one for the first failed revalidation;
        # later opens skip revalidation while the session is expired.
        self.assertLessEqual(len(warnings), 2, warnings)


if __name__ == "__main__":
    unittest.main()
