import concurrent.futures
import errno
import io
import logging
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock
from unittest.mock import Mock, PropertyMock

import pyicloud.exceptions
import requests
import urllib3
from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloud2SARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudFailedLoginException,
)

from driver import ICloudFS, ICloudSyncEngine, LocalMirror, SyncState, classify_icloud_error


EXPIRED_BODY = '{"success":false,"error":"Missing X-APPLE-WEBAUTH-TOKEN cookie"}'
CA_BUNDLE_ERROR = "Could not find a suitable TLS CA certificate bundle, invalid path: /x"
EXPIRED_WARNING = "iCloud session expired"
ENVIRONMENT_WARNING = "iCloud requests are failing"
AUTH_REASON = "Authentication required for Account."


def session_expired_error():
    """What pyicloud raises for a request made with an expired web session."""
    return PyiCloudAPIResponseException(AUTH_REASON, 421, Mock(text=EXPIRED_BODY))


def bare(cls):
    """Create an exception without its constructor, whose signature varies by pyicloud version."""
    return cls.__new__(cls)


def raised_from(error, cause):
    """Return *error* as "raise error from cause" leaves it."""
    try:
        raise error from cause
    except type(error) as exc:
        return exc


def raised_while_handling(error, other):
    """Return *error* as raising it inside an except block for *other* leaves it."""
    try:
        try:
            raise other
        except type(other):
            raise error
    except type(error) as exc:
        return exc


class ClassifyICloudErrorTests(unittest.TestCase):
    def assert_categories(self, cases):
        for exc, expected in cases:
            with self.subTest(error=repr(exc)):
                self.assertEqual(classify_icloud_error(exc), expected)

    def test_expired_session_is_auth_but_shared_reason_alone_is_not(self):
        self.assert_categories(
            [
                (session_expired_error(), "auth"),
                (PyiCloudAPIResponseException(AUTH_REASON, 450), "auth"),
                (PyiCloudAPIResponseException(AUTH_REASON, "421"), "auth"),
                (PyiCloudAPIResponseException("Missing X-APPLE-WEBAUTH-TOKEN cookie", 409), "auth"),
                # pyicloud also gives deleted documents (409) and transient
                # server errors (500) this reason.
                (PyiCloudAPIResponseException(AUTH_REASON, 409), "other"),
                (PyiCloudAPIResponseException(AUTH_REASON, 500), "server"),
            ]
        )

    def test_typed_sign_in_errors(self):
        cases = [
            (bare(PyiCloud2FARequiredException), "auth"),
            (bare(PyiCloud2SARequiredException), "auth"),
            (bare(PyiCloudAuthRequiredException), "auth"),
            (PyiCloudFailedLoginException("bad session"), "auth"),
        ]
        # Not every supported pyicloud release defines these.
        for name, expected in (
            ("PyiCloudAccountLockedException", "auth"),
            ("PyiCloudAcceptTermsException", "terms"),
        ):
            cls = getattr(pyicloud.exceptions, name, None)
            if cls is not None:
                cases.append((bare(cls), expected))
        self.assert_categories(cases)

    def test_network_errors_but_not_wait_timeouts(self):
        cases = [
            (requests.exceptions.ConnectionError("connection refused"), "network"),
            (requests.exceptions.Timeout("timed out"), "network"),
            (urllib3.exceptions.ProtocolError("Connection broken"), "network"),
            (urllib3.exceptions.ReadTimeoutError(None, "/x", "Read timed out."), "network"),
            (ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"), "network"),
            # Since Python 3.11 the builtin is also the executor wait timeout.
            (TimeoutError(), "other"),
            (concurrent.futures.TimeoutError(), "other"),
        ]
        connection_error = getattr(pyicloud.exceptions, "PyiCloudConnectionException", None)
        if connection_error is not None:
            cases.append((connection_error("Request failed to iCloud"), "network"))
        self.assert_categories(cases)

    def test_throttling_server_disk_and_environment(self):
        self.assert_categories(
            [
                (PyiCloudAPIResponseException("Too Many Requests", 429), "throttled"),
                (PyiCloudAPIResponseException("Service Unavailable", 503), "throttled"),
                (PyiCloudAPIResponseException("The remote servers might be trying to throttle requests."), "throttled"),
                (PyiCloudAPIResponseException("Bad Gateway", 502), "server"),
                (PyiCloudAPIResponseException("<html><body>Error</body></html>"), "server"),
                (OSError(errno.ENOSPC, "No space left on device"), "disk"),
                (OSError(errno.EDQUOT, "Disk quota exceeded"), "disk"),
                (OSError(CA_BUNDLE_ERROR), "environment"),
                (ModuleNotFoundError("No module named 'yaml'"), "environment"),
                (KeyError("No items in folder"), "other"),
            ]
        )

    def test_wrappers_take_the_category_of_the_error_they_were_raised_from(self):
        expired_without_body = PyiCloudAPIResponseException(AUTH_REASON, 421)
        cases = [
            (raised_from(RuntimeError("Could not list the iCloud Drive root"), expired_without_body), "auth"),
            # How pyicloud releases without PyiCloudConnectionException report
            # a connection failure.
            (
                raised_from(
                    PyiCloudAPIResponseException("Request failed to iCloud"),
                    requests.exceptions.ConnectionError("connection refused"),
                ),
                "network",
            ),
            # A wrapper with a category of its own keeps it.
            (raised_from(PyiCloudAPIResponseException("Bad Gateway", 502), expired_without_body), "server"),
        ]
        service_unavailable = getattr(pyicloud.exceptions, "PyiCloudServiceUnavailable", None)
        if service_unavailable is not None:
            cases.append(
                (raised_from(service_unavailable("Drive service not available"), expired_without_body), "auth")
            )
        self.assert_categories(cases)

    def test_implicit_context_and_cause_cycles_are_not_followed(self):
        loop = RuntimeError("raised from itself")
        loop.__cause__ = loop
        first, second = RuntimeError("first"), RuntimeError("second")
        first.__cause__, second.__cause__ = second, first
        self.assert_categories(
            [
                # Raised while a 421 was being handled, but not from it.
                (raised_while_handling(KeyError("No items in folder"), session_expired_error()), "other"),
                (loop, "other"),
                (first, "other"),
            ]
        )


class SessionTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.logger = Mock()
        self.api = Mock()
        self.api.drive.root = Mock()
        self.engine = ICloudSyncEngine(self.api, self.mirror, self.state, self.logger)

    def tearDown(self):
        self.engine.shutdown()
        self.state.conn.close()
        shutil.rmtree(self.root)

    def warnings(self, prefix):
        return [
            call for call in self.logger.warning.call_args_list
            if call.args and str(call.args[0]).startswith(prefix)
        ]

    def expire_session(self):
        """Mark the session expired by a request that failed a minute ago."""
        self.engine._note_api_error(session_expired_error(), "download", "/earlier.txt")
        self.engine.auth_expired_since_mono -= 60

    def watch_warmup_resume(self):
        """Replace the warmup rescheduler with a recorder of the threads it ran on."""
        threads = []
        done = threading.Event()

        def record():
            threads.append(threading.current_thread())
            done.set()

        self.engine._schedule_all_unhydrated = record
        return threads, done

    def add_entry(self, path, entry_type="file", content=b"content", **fields):
        if entry_type == "folder":
            self.mirror.ensure_dir(path)
        else:
            self.mirror.write(path, content, 0)
        self.state.upsert_entry(
            {
                "path": path,
                "type": entry_type,
                "parent_path": os.path.dirname(path) or "/",
                "remote_drivewsid": f"remote-{path}",
                "size": 0 if entry_type == "folder" else len(content),
                "mtime": 123,
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": path,
                **fields,
            }
        )


class DownloadSessionTests(SessionTestCase):
    def test_expired_session_stops_download_without_retry(self):
        self.engine.ensure_local_file = Mock(side_effect=session_expired_error())
        self.engine._schedule_download_with_delay = Mock()
        self.engine.scheduled_downloads.add("/docs/a.txt")

        self.engine._download_job("/docs/a.txt")

        self.engine._schedule_download_with_delay.assert_not_called()
        self.assertIsNotNone(self.engine.auth_expired_since)
        self.assertEqual(len(self.warnings(EXPIRED_WARNING)), 1)
        self.logger.error.assert_not_called()
        self.assertNotIn("/docs/a.txt", self.engine.scheduled_downloads)
        self.assertNotIn("/docs/a.txt", self.engine.download_retry_attempts)

    def test_generic_500_is_still_retried(self):
        self.engine.ensure_local_file = Mock(
            side_effect=PyiCloudAPIResponseException(AUTH_REASON, 500)
        )
        self.engine._schedule_download_with_delay = Mock()

        self.engine._download_job("/docs/a.txt")

        self.engine._schedule_download_with_delay.assert_called_once()
        self.assertIsNone(self.engine.auth_expired_since)
        self.assertEqual(self.warnings(EXPIRED_WARNING), [])

    def test_download_waits_while_session_is_expired(self):
        self.expire_session()
        self.engine.ensure_local_file = Mock()
        self.engine._schedule_download_with_delay = Mock()
        self.engine.scheduled_downloads.add("/docs/a.txt")
        self.engine.download_retry_attempts["/docs/a.txt"] = 2

        self.engine._download_job("/docs/a.txt")

        self.engine.ensure_local_file.assert_not_called()
        self.engine._schedule_download_with_delay.assert_not_called()
        self.assertNotIn("/docs/a.txt", self.engine.scheduled_downloads)
        self.assertEqual(self.engine.download_retry_attempts["/docs/a.txt"], 2)

    def queue_download(self, path):
        """Queue the download job for an unhydrated file and record resubmissions."""
        self.add_entry(path, hydrated=False)
        self.engine.scheduled_downloads.add(path)
        self.engine.executor.submit = Mock()

    def bring_session_back(self, resumed):
        """Clear the expiry as a newer request would, then wait for warmup to resume."""
        schedule_all = self.engine._schedule_all_unhydrated

        def resume_warmup():
            schedule_all()
            resumed.set()

        self.engine._schedule_all_unhydrated = resume_warmup
        self.engine._note_api_ok(self.engine.auth_expired_since_mono + 1)
        resumed.wait(5)

    def assert_download_resubmitted(self, path):
        self.assertIsNone(self.engine.auth_expired_since)
        self.engine.executor.submit.assert_called_once_with(self.engine._download_job, path)
        self.assertIn(path, self.engine.scheduled_downloads)

    def test_paused_job_reschedules_when_session_came_back_meanwhile(self):
        # The session comes back after the job saw the flag but before it let
        # go of the path, so the warmup resume skips the path.
        self.queue_download("/docs/a.txt")
        self.expire_session()
        resumed = threading.Event()

        def log_sync(event, *args, **fields):
            if event == "download-paused":
                self.bring_session_back(resumed)

        self.engine._log_sync = log_sync

        self.engine._download_job("/docs/a.txt")

        self.assertTrue(resumed.is_set())
        self.assert_download_resubmitted("/docs/a.txt")

    def test_expired_job_reschedules_when_session_came_back_meanwhile(self):
        self.queue_download("/docs/a.txt")
        self.engine.ensure_local_file = Mock(side_effect=session_expired_error())
        resumed = threading.Event()
        note_api_error = self.engine._note_api_error

        def note_then_recover(*args, **kwargs):
            category = note_api_error(*args, **kwargs)
            self.bring_session_back(resumed)
            return category

        self.engine._note_api_error = note_then_recover

        self.engine._download_job("/docs/a.txt")

        self.assertTrue(resumed.is_set())
        self.assert_download_resubmitted("/docs/a.txt")


class UploadSessionTests(SessionTestCase):
    def test_nothing_is_dispatched_while_session_is_expired(self):
        self.add_entry("/gone.txt", tombstone=True, dirty=True)
        self.add_entry("/newdir", entry_type="folder", dirty=True, remote_drivewsid=None)
        self.add_entry("/new.txt", dirty=True, remote_drivewsid=None)
        sync_methods = ("_sync_tombstone", "_sync_directory", "_sync_file")
        for name in sync_methods:
            setattr(self.engine, name, Mock())

        self.engine.sync_dirty_entries()
        for name in sync_methods:
            getattr(self.engine, name).assert_called_once()
            getattr(self.engine, name).reset_mock()

        self.expire_session()
        self.logger.log.reset_mock()
        self.engine.sync_dirty_entries()

        for name in sync_methods:
            getattr(self.engine, name).assert_not_called()
        # One DEBUG line per pass, not an INFO "dirty-scan" line.
        self.assertEqual([call.args[0] for call in self.logger.log.call_args_list], [logging.DEBUG])

    def test_expired_session_during_upload_sets_flag(self):
        self.add_entry("/docs/a.txt", dirty=True, remote_drivewsid=None)
        parent = Mock(data={"zone": "zone"})
        parent.get_children.return_value = []
        self.engine._send_contents = Mock(side_effect=session_expired_error())
        self.engine._ensure_remote_parent = Mock(return_value=parent)
        self.engine.ensure_local_file = Mock()

        self.engine._sync_file(self.state.get_entry("/docs/a.txt"))

        self.assertIsNotNone(self.engine.auth_expired_since)
        self.assertEqual(self.state.get_entry("/docs/a.txt")["dirty"], 1)

    def test_expired_session_while_creating_folder_sets_flag(self):
        self.add_entry("/newdir", entry_type="folder", dirty=True, remote_drivewsid=None)
        self.api.drive.root.mkdir.side_effect = session_expired_error()

        self.engine._sync_directory(self.state.get_entry("/newdir"))

        self.assertIsNotNone(self.engine.auth_expired_since)
        self.assertEqual(self.state.get_entry("/newdir")["dirty"], 1)

    def test_expired_session_while_deleting_stops_the_pass(self):
        self.add_entry("/gone1.txt", tombstone=True, dirty=True)
        self.add_entry("/gone2.txt", tombstone=True, dirty=True)
        self.add_entry("/new.txt", dirty=True, remote_drivewsid=None)
        self.engine._node_from_entry = Mock(side_effect=session_expired_error())
        self.engine._sync_file = Mock()

        self.engine.sync_dirty_entries()

        self.assertIsNotNone(self.engine.auth_expired_since)
        self.engine._node_from_entry.assert_called_once()
        self.engine._sync_file.assert_not_called()
        self.assertIsNotNone(self.state.get_entry("/gone1.txt"))
        self.assertIsNotNone(self.state.get_entry("/gone2.txt"))

    def test_expired_session_while_uploading_stops_the_pass(self):
        for name in ("a", "b", "c"):
            self.add_entry(f"/{name}.txt", dirty=True, remote_drivewsid=None)
        parent = Mock(data={"zone": "zone"})
        parent.get_children.return_value = []
        self.engine._send_contents = Mock(side_effect=session_expired_error())
        self.engine._ensure_remote_parent = Mock(return_value=parent)

        self.engine.sync_dirty_entries()

        self.engine._send_contents.assert_called_once()
        self.logger.error.assert_called_once()
        self.assertEqual(len(self.state.list_dirty_entries()), 3)

    def test_successful_upload_clears_flag(self):
        self.expire_session()
        _, done = self.watch_warmup_resume()
        self.add_entry("/docs", "folder")
        self.add_entry("/docs/a.txt", dirty=True, remote_drivewsid=None)
        self.engine._ensure_remote_parent = Mock(
            return_value=Mock(data={"zone": "zone"}, get_children=Mock(return_value=[]))
        )
        self.engine._send_contents = Mock(return_value=("doc", {}, {}))
        self.engine._check_still_there = Mock()
        self.engine._commit = Mock(return_value={"remote_drivewsid": "file-1"})

        self.engine._sync_file(self.state.get_entry("/docs/a.txt"))

        self.assertIsNone(self.engine.auth_expired_since)
        self.assertEqual(self.state.get_entry("/docs/a.txt")["dirty"], 0)
        self.assertTrue(done.wait(5))

    def test_expired_session_escaping_upload_pass_sets_flag(self):
        def fail_once():
            self.engine.stop_event.set()
            raise session_expired_error()

        self.engine.upload_interval_seconds = 0
        self.engine.sync_dirty_entries = fail_once

        self.engine._upload_loop()

        self.assertIsNotNone(self.engine.auth_expired_since)
        self.logger.error.assert_called_once()


class RemoteRefreshSessionTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.engine._schedule_download = Mock()

    def remote_node(self, name, node_type, drivewsid, children=None, error=None):
        node = Mock()
        node.name = name
        node.data = {
            "type": node_type,
            "drivewsid": drivewsid,
            "docwsid": f"doc-{drivewsid}",
            "etag": "etag-1",
            "zone": "zone-1",
            "size": 5,
            "dateModified": "2026-04-06T00:00:00Z",
        }
        if error is not None:
            node.get_children.side_effect = error
        else:
            node.get_children.return_value = children or []
        return node

    def crawl_with_failing_subfolder(self, error):
        """Refresh a drive whose root lists fine but whose /Docs listing fails."""
        self.add_entry("/keep.txt")
        self.api.drive.root.get_children.return_value = [
            self.remote_node("Docs", "FOLDER", "folder-1", error=error),
            self.remote_node("new.txt", "FILE", "file-1"),
        ]

        self.engine._run_remote_refresh("scheduled")

    def assert_nothing_applied(self):
        self.assertIsNotNone(self.state.get_entry("/keep.txt"))
        self.assertTrue(self.mirror.exists("/keep.txt"))
        self.assertIsNone(self.state.get_entry("/Docs"))
        self.assertIsNone(self.state.get_entry("/new.txt"))

    def test_expired_session_at_root_sets_flag(self):
        type(self.api).drive = PropertyMock(side_effect=session_expired_error())

        self.engine._run_remote_refresh("scheduled")

        self.assertIsNotNone(self.engine.auth_expired_since)
        self.assertEqual(len(self.warnings(EXPIRED_WARNING)), 1)

    def test_expired_session_on_subfolder_aborts_crawl(self):
        self.crawl_with_failing_subfolder(session_expired_error())

        self.assert_nothing_applied()
        self.assertIsNotNone(self.engine.auth_expired_since)
        self.assertEqual(len(self.warnings(EXPIRED_WARNING)), 1)

    def test_terms_error_on_subfolder_aborts_crawl(self):
        terms_error = getattr(pyicloud.exceptions, "PyiCloudAcceptTermsException", None)
        if terms_error is None:
            self.skipTest("this pyicloud release has no PyiCloudAcceptTermsException")

        self.crawl_with_failing_subfolder(bare(terms_error))

        self.assert_nothing_applied()
        self.assertIsNotNone(self.engine.auth_expired_since)

    def test_first_crawl_keeps_going_past_an_expired_session(self):
        # Nothing is cached yet, so there is nothing to protect, and an error
        # escaping start() would stop the driver.
        self.engine._start_background_threads = Mock()
        self.api.drive.root.get_children.return_value = [
            self.remote_node("Docs", "FOLDER", "folder-1", error=session_expired_error()),
            self.remote_node("new.txt", "FILE", "file-1"),
        ]

        self.engine.start()

        self.assertIsNotNone(self.state.get_entry("/Docs"))
        self.assertIsNotNone(self.state.get_entry("/new.txt"))
        self.assertIsNotNone(self.engine.auth_expired_since)
        self.engine._start_background_threads.assert_called_once()

    def test_missing_ca_bundle_on_subfolder_aborts_crawl(self):
        self.crawl_with_failing_subfolder(OSError(CA_BUNDLE_ERROR))

        self.assert_nothing_applied()
        self.assertEqual(self.engine.environment_error, CA_BUNDLE_ERROR)
        self.assertIsNone(self.engine.auth_expired_since)
        self.assertEqual(len(self.warnings(ENVIRONMENT_WARNING)), 1)

    def test_other_subfolder_errors_keep_crawling(self):
        self.crawl_with_failing_subfolder(PyiCloudAPIResponseException(AUTH_REASON, 500))

        self.assertIsNotNone(self.state.get_entry("/Docs"))
        self.assertIsNotNone(self.state.get_entry("/new.txt"))
        self.assertIsNone(self.engine.auth_expired_since)

    def test_successful_refresh_clears_flag_and_resumes_warmup(self):
        self.expire_session()
        threads, done = self.watch_warmup_resume()
        self.api.drive.root.get_children.return_value = []

        self.engine._run_remote_refresh("scheduled")

        self.logger.error.assert_not_called()
        self.assertIsNone(self.engine.auth_expired_since)
        self.assertIsNotNone(self.engine.last_api_ok_at)
        self.assertTrue(done.wait(5))
        self.assertIsNot(threads[0], threading.current_thread())


class NoteApiOkTests(SessionTestCase):
    def valid_again_logs(self):
        return [
            call for call in self.logger.info.call_args_list
            if call.args == ("iCloud session is valid again",)
        ]

    def test_success_that_started_before_expiry_does_not_clear_it(self):
        self.engine._note_api_error(session_expired_error(), "download", "/a.txt")
        expired_mono = self.engine.auth_expired_since_mono

        self.engine._note_api_ok(expired_mono - 1)

        self.assertIsNotNone(self.engine.auth_expired_since)
        self.assertIsNotNone(self.engine.last_api_ok_at)
        self.assertEqual(self.valid_again_logs(), [])

    def test_success_that_started_after_expiry_clears_it_once(self):
        self.engine._note_api_error(session_expired_error(), "download", "/a.txt")
        expired_mono = self.engine.auth_expired_since_mono
        threads, done = self.watch_warmup_resume()

        with mock.patch.object(threading, "Thread", wraps=threading.Thread) as thread_cls:
            self.engine._note_api_ok(expired_mono + 1)
            self.engine._note_api_ok(expired_mono + 2)

        self.assertIsNone(self.engine.auth_expired_since)
        self.assertEqual(len(self.valid_again_logs()), 1)
        self.assertTrue(done.wait(5))
        self.assertEqual(thread_cls.call_count, 1)
        self.assertTrue(thread_cls.call_args.kwargs["daemon"])
        self.assertIsNot(threads[0], threading.current_thread())

    def test_lazy_mode_does_not_resume_warmup(self):
        engine = ICloudSyncEngine(self.api, self.mirror, self.state, self.logger, warmup_mode="lazy")
        self.addCleanup(engine.shutdown)
        engine._schedule_all_unhydrated = Mock()
        engine._note_api_error(session_expired_error(), "open", "/a.txt")

        with mock.patch.object(threading, "Thread") as thread_cls:
            engine._note_api_ok(engine.auth_expired_since_mono + 1)

        self.assertIsNone(engine.auth_expired_since)
        thread_cls.assert_not_called()
        engine._schedule_all_unhydrated.assert_not_called()

    def test_one_warning_per_expiry(self):
        _, done = self.watch_warmup_resume()
        self.engine._note_api_error(session_expired_error(), "download", "/a.txt")
        self.engine._note_api_error(session_expired_error(), "open", "/b.txt")
        self.assertEqual(len(self.warnings(EXPIRED_WARNING)), 1)

        self.engine._note_api_ok(self.engine.auth_expired_since_mono + 1)
        self.assertTrue(done.wait(5))
        self.engine._note_api_error(session_expired_error(), "download", "/a.txt")

        self.assertEqual(len(self.warnings(EXPIRED_WARNING)), 2)

    def test_failure_to_start_the_resume_thread_is_logged(self):
        self.engine._note_api_error(session_expired_error(), "download", "/a.txt")

        with mock.patch.object(threading, "Thread") as thread_cls:
            thread_cls.return_value.start.side_effect = RuntimeError("can't start new thread")
            self.engine._note_api_ok(self.engine.auth_expired_since_mono + 1)

        self.assertIsNone(self.engine.auth_expired_since)
        self.logger.error.assert_called_once()

    def test_environment_error_survives_a_later_success(self):
        _, done = self.watch_warmup_resume()
        self.engine._note_api_error(OSError(CA_BUNDLE_ERROR), "download", "/a.txt")
        self.engine._note_api_error(session_expired_error(), "download", "/b.txt")

        self.engine._note_api_ok(self.engine.auth_expired_since_mono + 1)

        self.assertIsNone(self.engine.auth_expired_since)
        self.assertEqual(self.engine.environment_error, CA_BUNDLE_ERROR)
        self.assertTrue(done.wait(5))

    def test_note_api_error_never_raises(self):
        class Unprintable(Exception):
            def __str__(self):
                raise RuntimeError("cannot describe this error")

        self.assertEqual(self.engine._note_api_error(Unprintable(), "download", "/a.txt"), "other")


class FuseHydrateSessionTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.fs = ICloudFS.__new__(ICloudFS)
        self.fs.logger = Mock()
        self.fs.api = self.api
        self.fs.mirror = self.mirror
        self.fs.state = self.state
        self.fs.sync_engine = self.engine
        self.node = Mock()
        self.engine._node_from_entry = Mock(return_value=self.node)
        self.mirror.materialize_placeholder("/docs/a.txt", 14, 123)
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "size": 14,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )

    def test_expired_session_while_opening_placeholder(self):
        self.node.open.side_effect = session_expired_error()

        self.assertEqual(self.fs.open("/docs/a.txt", os.O_RDONLY), -errno.EIO)

        self.assertIsNotNone(self.engine.auth_expired_since)
        self.assertEqual(len(self.warnings(EXPIRED_WARNING)), 1)

    def test_expired_session_while_hydrating_for_read_write_or_truncate(self):
        self.node.open.side_effect = session_expired_error()
        attempts = {
            "read": lambda: self.fs.read("/docs/a.txt", 100, 0),
            "write": lambda: self.fs.write("/docs/a.txt", b"x", 0),
            "truncate": lambda: self.fs.truncate("/docs/a.txt", 0),
        }
        for op, attempt in attempts.items():
            with self.subTest(op=op):
                self.engine.auth_expired_since = None
                self.engine.auth_expired_since_mono = None
                self.engine.no_downloads_until = 0  # The last try was a while ago.

                self.assertEqual(attempt(), -errno.EIO)

                self.assertIsNotNone(self.engine.auth_expired_since)

    def test_open_while_expired_still_downloads_and_clears_flag(self):
        self.expire_session()
        _, done = self.watch_warmup_resume()
        response = Mock()
        # The body can be read as a stream or in chunks.
        response.raw = io.BytesIO(b"remote content")
        response.iter_content.return_value = iter([b"remote content"])
        self.node.open.return_value = response

        self.assertEqual(self.fs.open("/docs/a.txt", os.O_RDONLY), 0)

        self.assertEqual(self.mirror.read("/docs/a.txt", 100, 0), b"remote content")
        self.assertIsNone(self.engine.auth_expired_since)
        self.assertTrue(done.wait(5))


if __name__ == "__main__":
    unittest.main()
