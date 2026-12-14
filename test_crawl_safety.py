import concurrent.futures
import errno
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import driver
from driver import CrawlAborted, ICloudSyncEngine, LocalMirror, RemoteCrawlError, SyncState
from pyicloud.exceptions import PyiCloudAPIResponseException


def node_data(node_type, drivewsid, etag="etag-1", size=0):
    return {
        "type": node_type,
        "drivewsid": drivewsid,
        "docwsid": "doc-" + drivewsid,
        "etag": etag,
        "zone": "zone-1",
        "size": size,
        "dateModified": "2026-04-06T00:00:00Z",
    }


def remote_node(name, node_type, drivewsid, etag="etag-1", size=0, children=()):
    node = Mock()
    node.name = name
    node.data = node_data(node_type, drivewsid, etag, size)
    node.get_children.return_value = list(children)
    return node


def remote_folder(name, drivewsid, children=()):
    return remote_node(name, "FOLDER", drivewsid, children=children)


def remote_file(name, drivewsid, etag="etag-1", size=7):
    return remote_node(name, "FILE", drivewsid, etag=etag, size=size)


class UnreachableDrive:
    """A drive service whose root cannot be fetched, e.g. while offline."""

    @property
    def root(self):
        raise ConnectionError("network is unreachable")


class FakeRemoteFolder:
    """A remote folder for upload tests. Records mkdir() and upload() in *calls*."""

    def __init__(self, path, calls, nodes, drivewsid=None):
        self.path = path
        self.name = os.path.basename(path)
        self.calls = calls
        self.data = node_data("FOLDER", drivewsid or "new-" + path)
        self.children = []
        self.nodes = nodes
        nodes[self.data["drivewsid"]] = self

    def child_path(self, name):
        return "/" + name if self.path == "/" else self.path + "/" + name

    def get_children(self, force=False):
        return list(self.children)

    def mkdir(self, name):
        self.calls.append(("mkdir", self.path, name))
        self.children.append(FakeRemoteFolder(self.child_path(name), self.calls, self.nodes))

    def upload(self, name, body):
        self.calls.append(("upload", self.path, name, body))
        self.children.append(remote_file(name, "new-" + self.child_path(name), size=len(body)))
        return self.children[-1]


class EngineTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        # A real logger, so tests can check levels and that every message
        # formats. It never reaches stderr: assertLogs captures what we check.
        self.logger = logging.getLogger("test_crawl_safety")
        self.logger.propagate = False
        if not self.logger.handlers:
            self.logger.addHandler(logging.NullHandler())
        self.api = Mock()
        self.make_engine()

    def tearDown(self):
        self.engine.shutdown()
        self.state.conn.close()
        shutil.rmtree(self.root)

    def make_engine(self, **kwargs):
        self.engine = ICloudSyncEngine(self.api, self.mirror, self.state, self.logger, **kwargs)
        # Keep downloads out of these tests; they only exercise metadata.
        self.engine._schedule_download = Mock()

    def add_local_entry(self, path, entry_type, remote_id, dirty=False, content=b"content", last_synced_at=None):
        if entry_type == "folder":
            self.mirror.ensure_dir(path)
        else:
            self.mirror.write(path, content, 0)
        self.state.upsert_entry(
            {
                "path": path,
                "type": entry_type,
                "parent_path": os.path.dirname(path) or "/",
                "remote_drivewsid": remote_id,
                "remote_etag": "etag-1" if remote_id else None,
                "size": 0 if entry_type == "folder" else len(content),
                "mtime": 123,
                "hydrated": True,
                "dirty": dirty,
                "tombstone": False,
                "last_synced_at": last_synced_at,
                "synced_path": path if remote_id else None,
            }
        )

    def set_remote_root(self, *children):
        root = Mock()
        root.get_children.return_value = list(children)
        self.api.drive.root = root
        return root

    def run_refresh(self, reason="manual"):
        """Run one remote refresh; return the crawl summary it collected."""
        crawl = Mock(wraps=self.engine._crawl_remote_snapshot)
        self.engine._crawl_remote_snapshot = crawl
        self.engine._run_remote_refresh(reason)
        return crawl.call_args.kwargs["result"]

    def messages(self, logs, level=None):
        return [
            record.getMessage()
            for record in logs.records
            if level is None or record.levelname == level
        ]

    def assert_entry_kept(self, path, remote_id, dirty=False):
        entry = self.state.get_entry(path)
        self.assertIsNotNone(entry, f"{path} was removed")
        self.assertEqual(entry["remote_drivewsid"], remote_id, f"{path} lost its remote identity")
        self.assertEqual(entry["synced_path"], path)
        self.assertEqual(bool(entry["dirty"]), dirty)
        self.assertTrue(self.mirror.exists(path), f"{path} was removed from the mirror")

    def add_local_deletion(self, path, entry_type, remote_id):
        """An entry deleted through the mount whose deletion is not uploaded yet."""
        self.add_local_entry(path, entry_type, remote_id)
        self.mirror.remove_tree(path)
        self.state.mark_tombstone(path)

    def assert_entry_removed(self, path):
        self.assertIsNone(self.state.get_entry(path), f"{path} is still in the sync state")
        self.assertFalse(self.mirror.exists(path), f"{path} is still in the mirror")

    def hanging_listing(self):
        """Return a get_children side effect that blocks until release() is called."""
        released = threading.Event()
        finished = threading.Event()

        def hang(*args, **kwargs):
            try:
                released.wait(10)
                return []
            finally:
                finished.set()

        def release():
            released.set()
            finished.wait(10)

        return hang, release


class CrawlSafetyTests(EngineTestCase):
    def add_tree_with_failing_folder(self, error):
        """Local cache from an earlier crawl, and a remote tree whose /Broken can't be listed."""
        self.add_local_entry("/Docs", "folder", "folder-docs")
        self.add_local_entry("/Docs/a.txt", "file", "file-a")
        self.add_local_entry("/Docs/draft.txt", "file", "file-draft", dirty=True)
        self.add_local_entry("/Broken", "folder", "folder-broken")
        self.add_local_entry("/Broken/b.txt", "file", "file-b")
        self.add_local_entry("/Broken/edited.txt", "file", "file-edited", dirty=True)
        self.add_local_entry("/Gone.txt", "file", "file-gone")

        broken = remote_folder("Broken", "folder-broken")
        broken.get_children.side_effect = error
        self.set_remote_root(
            remote_folder("Docs", "folder-docs", [remote_file("a.txt", "file-a", etag="etag-2", size=9)]),
            broken,
            remote_file("New.txt", "file-new"),
        )

    def check_failed_subfolder(self, error, expected_log):
        self.add_tree_with_failing_folder(error)

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            crawl = self.run_refresh()

        self.assertEqual(crawl, {"complete": False, "folders": 3, "folders_failed": 1, "entries": 4})

        # Adds and updates from the folders that were listed are applied.
        added = self.state.get_entry("/New.txt")
        self.assertEqual(added["remote_drivewsid"], "file-new")
        self.assertTrue(self.mirror.exists("/New.txt"))
        self.engine._schedule_download.assert_any_call("/New.txt")
        updated = self.state.get_entry("/Docs/a.txt")
        self.assertEqual(updated["remote_etag"], "etag-2")
        self.assertEqual(updated["size"], 9)

        # Entries missing from the snapshot, inside and outside the folder
        # that failed, are neither removed nor detached from iCloud.
        self.assert_entry_kept("/Broken/b.txt", "file-b")
        self.assert_entry_kept("/Gone.txt", "file-gone")
        self.assert_entry_kept("/Broken/edited.txt", "file-edited", dirty=True)
        self.assert_entry_kept("/Docs/draft.txt", "file-draft", dirty=True)

        self.assertIn(expected_log, self.messages(logs))
        warnings = self.messages(logs, "WARNING")
        self.assertTrue(
            any(
                message.startswith(
                    "Remote metadata crawl incomplete: 1 of 3 folders could not be listed: /Broken (4 entries in "
                )
                for message in warnings
            ),
            warnings,
        )
        self.assertEqual(
            warnings.count(
                "Remote crawl incomplete (1 of 3 folders could not be listed); "
                "skipping remote deletions until a complete crawl"
            ),
            1,
        )
        self.assertIn(
            "sync refresh-complete reason='manual' complete=False folders_failed=1",
            self.messages(logs, "INFO"),
        )
        for message in self.messages(logs):
            self.assertNotIn("deleted remotely", message)
            self.assertNotIn("Remote deleted", message)

    def test_failed_subfolder_skips_remote_deletions(self):
        self.check_failed_subfolder(
            RuntimeError("listing failed"),
            "Failed to enumerate /Broken: listing failed",
        )

    def test_timed_out_subfolder_skips_remote_deletions(self):
        self.check_failed_subfolder(
            TimeoutError("listing timed out"),
            "Timed out enumerating /Broken after 60s — skipping folder",
        )

    def test_futures_timeout_before_python_3_11_is_a_timeout(self):
        class FuturesTimeoutError(Exception):
            """concurrent.futures.TimeoutError before Python 3.11: not a builtin TimeoutError."""

        with patch.object(driver, "FuturesTimeoutError", FuturesTimeoutError):
            self.check_failed_subfolder(
                FuturesTimeoutError(),
                "Timed out enumerating /Broken after 60s — skipping folder",
            )

    def test_folder_listing_that_hangs_times_out(self):
        self.engine.CRAWL_FOLDER_TIMEOUT_SECONDS = 0.2
        hang, release = self.hanging_listing()
        slow = remote_folder("Slow", "folder-slow")
        slow.get_children.side_effect = hang
        self.set_remote_root(remote_folder("Docs", "folder-docs", [remote_file("a.txt", "file-a")]), slow)

        crawl = {}
        try:
            with self.assertLogs(self.logger, level="DEBUG") as logs:
                snapshot = self.engine._crawl_remote_snapshot(result=crawl)
        finally:
            release()

        self.assertEqual(crawl, {"complete": False, "folders": 3, "folders_failed": 1, "entries": 3})
        self.assertEqual(sorted(snapshot), ["file-a", "folder-docs", "folder-slow"])
        self.assertIn("Timed out enumerating /Slow after 0.2s — skipping folder", self.messages(logs, "WARNING"))

    def test_folders_after_one_that_hangs_are_listed(self):
        self.engine.CRAWL_FOLDER_TIMEOUT_SECONDS = 0.2
        hangs = [self.hanging_listing() for _ in range(2)]
        folders = []
        for number in range(6):
            folders.append(remote_folder("d%d" % number, "d%d" % number, [remote_file("a", "a%d" % number)]))
            if number < len(hangs):
                folders[number].get_children.side_effect = hangs[number][0]
        self.set_remote_root(*folders)

        crawl = {}
        try:
            snapshot = self.engine._crawl_remote_snapshot(result=crawl)
        finally:
            for _hang, release in hangs:
                release()

        self.assertEqual((crawl["folders"], crawl["folders_failed"]), (7, 2))
        self.assertEqual(sorted(set(snapshot)), ["a2", "a3", "a4", "a5", "d0", "d1", "d2", "d3", "d4", "d5"])

    def test_root_listing_that_hangs_raises_remote_crawl_error(self):
        self.engine.CRAWL_FOLDER_TIMEOUT_SECONDS = 0.2
        hang, release = self.hanging_listing()
        root = self.set_remote_root()
        root.get_children.side_effect = hang

        try:
            with self.assertRaises(RemoteCrawlError) as raised:
                self.engine._crawl_remote_snapshot()
        finally:
            release()

        self.assertEqual(str(raised.exception), "Timed out listing the iCloud Drive root after 0.2s")
        self.assertIsInstance(raised.exception.__cause__, concurrent.futures.TimeoutError)

    def test_incomplete_crawl_names_the_folders_it_could_not_list(self):
        failing = []
        for name in ("A", "B", "C", "D", "E"):
            folder = remote_folder(name, "folder-" + name)
            folder.get_children.side_effect = RuntimeError("listing failed")
            failing.append(folder)
        self.set_remote_root(remote_folder("Ok", "folder-ok"), *failing)

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            crawl = self.run_refresh()

        self.assertEqual(crawl, {"complete": False, "folders": 7, "folders_failed": 5, "entries": 6})
        warnings = self.messages(logs, "WARNING")
        self.assertTrue(
            any(
                message.startswith(
                    "Remote metadata crawl incomplete: 5 of 7 folders could not be listed: "
                    "/A, /B, /C and 2 more (6 entries in "
                )
                for message in warnings
            ),
            warnings,
        )
        self.assertIn(
            "Remote crawl incomplete (5 of 7 folders could not be listed); "
            "skipping remote deletions until a complete crawl",
            warnings,
        )

    def test_excluded_folders_are_listed_and_folders_outside_sync_paths_are_not(self):
        self.engine.shutdown()
        self.make_engine(sync_paths=["/Docs"], exclude_paths=["/Docs/Big"])
        big = remote_folder("Big", "folder-big")
        big.get_children.side_effect = RuntimeError("listing failed")
        other = remote_folder("Other", "folder-other")
        other.get_children.side_effect = RuntimeError("listing failed")
        self.set_remote_root(remote_folder("Docs", "folder-docs", [big, remote_file("a.txt", "file-a")]), other)

        crawl = {}
        with self.assertLogs(self.logger, level="DEBUG"):
            self.engine._crawl_remote_snapshot(result=crawl)

        # A folder outside sync_paths is never listed, so it can't fail.
        other.get_children.assert_not_called()
        # An excluded folder is listed like any other, so its failure counts.
        big.get_children.assert_called_once()
        self.assertEqual(crawl, {"complete": False, "folders": 3, "folders_failed": 1, "entries": 4})

    def test_initial_scan_with_failed_subfolder_skips_remote_deletions(self):
        self.add_tree_with_failing_folder(RuntimeError("listing failed"))

        with self.assertLogs(self.logger, level="DEBUG"):
            self.engine.initial_scan()

        self.assertIsNotNone(self.state.get_entry("/New.txt"))
        self.assert_entry_kept("/Broken/b.txt", "file-b")
        self.assert_entry_kept("/Gone.txt", "file-gone")
        self.assert_entry_kept("/Docs/draft.txt", "file-draft", dirty=True)

    def test_complete_crawl_still_applies_remote_deletions(self):
        self.add_local_entry("/Docs", "folder", "folder-docs")
        self.add_local_entry("/Docs/a.txt", "file", "file-a")
        self.add_local_entry("/Docs/draft.txt", "file", "file-draft", dirty=True)
        self.add_local_entry("/Gone.txt", "file", "file-gone")
        self.set_remote_root(remote_folder("Docs", "folder-docs", [remote_file("a.txt", "file-a")]))

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            crawl = self.run_refresh()

        self.assertEqual(crawl, {"complete": True, "folders": 2, "folders_failed": 0, "entries": 2})
        self.assert_entry_removed("/Gone.txt")
        draft = self.state.get_entry("/Docs/draft.txt")
        self.assertIsNone(draft["remote_drivewsid"])
        self.assertTrue(draft["dirty"])
        self.assertIsNotNone(self.state.get_entry("/Docs/a.txt"))
        self.assertIn("Removing clean path deleted remotely: /Gone.txt", self.messages(logs, "INFO"))
        self.assertIn(
            "sync refresh-complete reason='manual' complete=True folders_failed=0",
            self.messages(logs, "INFO"),
        )
        self.assertEqual(
            self.messages(logs, "WARNING"),
            ["Remote deleted dirty path /Docs/draft.txt; keeping local copy for upload"],
        )

    def check_root_listing_failure(self, error):
        self.add_local_entry("/Keep.txt", "file", "file-keep")
        root = self.set_remote_root()
        root.get_children.side_effect = error

        with self.assertRaises(RemoteCrawlError) as raised:
            self.engine._crawl_remote_snapshot()
        self.assertIs(raised.exception.__cause__, error)

        apply = Mock(wraps=self.engine._apply_remote_snapshot)
        self.engine._apply_remote_snapshot = apply
        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.engine._run_remote_refresh("scheduled")

        apply.assert_not_called()
        self.assert_entry_kept("/Keep.txt", "file-keep")
        failures = self.messages(logs, "ERROR")
        self.assertEqual(len(failures), 1)
        self.assertTrue(failures[0].startswith("Remote refresh failed (scheduled): "), failures[0])
        self.assertIn("iCloud Drive root", failures[0])

    def test_root_listing_failure_raises_and_applies_nothing(self):
        self.check_root_listing_failure(RuntimeError("listing failed"))

    def test_root_listing_timeout_raises_and_applies_nothing(self):
        self.check_root_listing_failure(TimeoutError("listing timed out"))

    def test_unreadable_drive_root_raises_remote_crawl_error(self):
        self.api.drive = UnreachableDrive()

        with self.assertRaises(RemoteCrawlError) as raised:
            self.engine._crawl_remote_snapshot()

        self.assertIsInstance(raised.exception.__cause__, ConnectionError)

    def stop_during_crawl(self):
        """A remote tree whose first folder listing stops the engine."""
        first = remote_folder("First", "folder-first")

        def stop_then_list(*args, **kwargs):
            self.engine.stop_event.set()
            return [remote_file("a.txt", "file-a")]

        first.get_children.side_effect = stop_then_list
        later = remote_folder("Later", "folder-later")
        self.set_remote_root(first, later, remote_file("New.txt", "file-new"))
        return later

    def test_stop_during_crawl_raises_crawl_aborted(self):
        later = self.stop_during_crawl()

        with self.assertRaises(CrawlAborted) as raised:
            self.engine._crawl_remote_snapshot()

        self.assertEqual(raised.exception.reason, "stopping")
        later.get_children.assert_not_called()

    def test_stop_during_refresh_applies_nothing_and_logs_info(self):
        self.add_local_entry("/Gone.txt", "file", "file-gone")
        later = self.stop_during_crawl()
        apply = Mock(wraps=self.engine._apply_remote_snapshot)
        self.engine._apply_remote_snapshot = apply

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            crawl = self.run_refresh()

        later.get_children.assert_not_called()
        apply.assert_not_called()
        self.assertEqual(crawl, {})
        self.assertIsNone(self.state.get_entry("/New.txt"))
        self.assert_entry_kept("/Gone.txt", "file-gone")
        self.assertIn("Remote refresh stopped (manual): stopping", self.messages(logs, "INFO"))
        self.assertEqual(self.messages(logs, "ERROR"), [])

    def record_crawl_executors(self):
        """Patch ThreadPoolExecutor so each crawl's executor has a spied shutdown()."""
        created = []
        real_executor = driver.ThreadPoolExecutor

        def make_executor(*args, **kwargs):
            executor = real_executor(*args, **kwargs)
            executor.shutdown = Mock(wraps=executor.shutdown)
            created.append(executor)
            return executor

        patcher = patch.object(driver, "ThreadPoolExecutor", side_effect=make_executor)
        patcher.start()
        self.addCleanup(patcher.stop)
        return created

    def test_crawl_executor_is_shut_down_after_every_crawl(self):
        executors = self.record_crawl_executors()

        with self.assertLogs(self.logger, level="DEBUG"):
            # Complete.
            self.set_remote_root(remote_folder("Docs", "folder-docs"))
            self.engine._crawl_remote_snapshot()
            # Incomplete.
            broken = remote_folder("Broken", "folder-broken")
            broken.get_children.side_effect = RuntimeError("listing failed")
            self.set_remote_root(broken)
            self.engine._crawl_remote_snapshot()
            # Root listing fails.
            root = self.set_remote_root()
            root.get_children.side_effect = RuntimeError("listing failed")
            with self.assertRaises(RemoteCrawlError):
                self.engine._crawl_remote_snapshot()
            # Stopped.
            self.set_remote_root(remote_folder("Docs", "folder-docs"))
            self.engine.stop_event.set()
            with self.assertRaises(CrawlAborted):
                self.engine._crawl_remote_snapshot()

        self.assertEqual(len(executors), 8)  # Two per crawl.
        for executor in executors:
            executor.shutdown.assert_called_once_with(wait=False, cancel_futures=True)


class FailingItemTests(EngineTestCase):
    """One item that can't be brought up to date here must not keep the others from it."""

    LONG = "\u3042" * 100  # Fits in a name on a Mac, but is 300 bytes here.

    def test_name_that_is_too_long(self):
        self.add_local_entry("/Old.txt", "file", "file-old")
        self.add_local_entry("/Gone.txt", "file", "file-gone")
        self.set_remote_root(
            remote_file(self.LONG, "file-long"),
            remote_folder(self.LONG + "2", "folder-long", [remote_file("a.txt", "file-a")]),
            remote_file(self.LONG + "3", "file-old"),
            remote_file("New.txt", "file-new"),
        )
        for attempt in range(2):
            with self.subTest(attempt=attempt), self.assertLogs(self.logger, level="DEBUG") as logs:
                crawl = self.run_refresh()
                self.assertEqual((crawl["complete"], crawl["items_failed"]), (True, 3))
                self.assert_entry_kept("/New.txt", "file-new")
                # It keeps its old name, and isn't taken for deleted.
                self.assert_entry_kept("/Old.txt", "file-old")
                self.assert_entry_removed("/Gone.txt")
                self.assertEqual(len(self.state.list_entries()), 2)
                failed = [message for message in self.messages(logs, "WARNING") if "too long" in message]
                self.assertEqual(len(failed), 3 if attempt == 0 else 0)

    def test_first_run(self):
        self.engine._start_background_threads = Mock()
        self.set_remote_root(remote_file(self.LONG, "file-long"), remote_file("New.txt", "file-new"))
        self.engine.start()
        self.assert_entry_kept("/New.txt", "file-new")

    def test_trouble_with_the_disk_or_the_database_stops_the_crawl(self):
        for error in (OSError(errno.EROFS, "read-only"), sqlite3.OperationalError("disk I/O error")):
            with self.subTest(error=error), self.assertLogs(self.logger, level="DEBUG"):
                self.add_local_entry("/Gone.txt", "file", "file-gone")
                self.set_remote_root(remote_file("a.txt", "file-a"))
                with patch.object(self.engine, "_apply_item", side_effect=error):
                    self.assertFalse(self.engine._run_remote_refresh("manual"))
                self.assert_entry_kept("/Gone.txt", "file-gone")

    def test_conflict_copy_of_a_file_with_a_long_name(self):
        name = "\u3042" * 80
        self.add_local_entry("/" + name, "file", "file-long", dirty=True, content=b"mine")
        self.set_remote_root(remote_file(name, "file-long", etag="etag-2"))
        self.run_refresh()
        copy = next(path for path in self.mirror.listdir("/") if path != name)
        self.assertIn(".local-conflict-", copy)
        self.assertEqual(self.mirror.read("/" + copy, 10, 0), b"mine")


class FirstRunTests(EngineTestCase):
    """engine.start() on an empty cache, when the first remote crawl does not finish."""

    def setUp(self):
        super().setUp()
        self.engine._start_background_threads = Mock()
        self.engine._schedule_all_unhydrated = Mock(wraps=self.engine._schedule_all_unhydrated)

    def start_after_failed_crawl(self):
        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.engine.start()

        failures = [
            record for record in logs.records
            if record.getMessage().startswith("First remote crawl failed")
        ]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].levelno, logging.ERROR)
        self.assertIsNotNone(failures[0].exc_info, "traceback was not logged")
        self.failure = failures[0]
        return logs

    def check_nothing_applied(self, logs):
        self.assertEqual(self.state.count_entries(), 0)
        self.assertEqual(
            self.failure.getMessage(),
            "First remote crawl failed; the background refresh will retry it",
        )
        self.engine._start_background_threads.assert_called_once()
        # Nothing was applied, so there is nothing to warm up.
        self.engine._schedule_all_unhydrated.assert_not_called()
        for message in self.messages(logs):
            self.assertNotIn("warmup", message)

    def test_first_run_with_unreadable_root_keeps_running(self):
        self.api.drive = UnreachableDrive()

        logs = self.start_after_failed_crawl()

        self.check_nothing_applied(logs)
        self.assertIsInstance(self.failure.exc_info[1], RemoteCrawlError)

    def test_first_run_with_failing_root_listing_keeps_running(self):
        root = self.set_remote_root()
        root.get_children.side_effect = RuntimeError("listing failed")

        logs = self.start_after_failed_crawl()

        self.check_nothing_applied(logs)
        self.assertIsInstance(self.failure.exc_info[1], RemoteCrawlError)

    def test_first_run_survives_any_crawl_error(self):
        session_expired = PyiCloudAPIResponseException("Authentication required for Account.", 421)
        self.engine.initial_scan = Mock(side_effect=session_expired)

        logs = self.start_after_failed_crawl()

        self.check_nothing_applied(logs)
        self.assertIs(self.failure.exc_info[1], session_expired)

    def test_first_run_failure_with_auto_sync_off_says_a_restart_retries(self):
        self.engine.auto_sync = False
        self.api.drive = UnreachableDrive()

        self.start_after_failed_crawl()

        self.assertEqual(
            self.failure.getMessage(),
            "First remote crawl failed; auto_sync is off, so restart the service to retry it",
        )
        self.engine._start_background_threads.assert_not_called()

    def test_first_run_that_applied_some_entries_still_warms_them_up(self):
        self.set_remote_root(*(remote_file(f"f{i}.txt", f"file-{i}") for i in range(3)))
        materialize = self.mirror.materialize_placeholder
        written = []

        def disk_full_on_second_file(path, size, mtime):
            written.append(path)
            if len(written) == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            materialize(path, size, mtime)

        self.mirror.materialize_placeholder = disk_full_on_second_file

        logs = self.start_after_failed_crawl()

        self.assertEqual([entry["path"] for entry in self.state.list_entries()], ["/f0.txt"])
        self.assertIsInstance(self.failure.exc_info[1], OSError)
        self.engine._schedule_all_unhydrated.assert_called_once()
        self.assertIn("Background cache warmup scheduled for 1 files", self.messages(logs, "INFO"))
        self.engine._start_background_threads.assert_called_once()

    def test_first_run_stopped_during_crawl_starts_nothing(self):
        first = remote_folder("First", "folder-first")

        def stop_then_list(*args, **kwargs):
            self.engine.stop_event.set()
            return [remote_file("a.txt", "file-a")]

        first.get_children.side_effect = stop_then_list
        later = remote_folder("Later", "folder-later")
        self.set_remote_root(first, later)

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.engine.start()

        later.get_children.assert_not_called()
        self.assertEqual(self.state.count_entries(), 0)
        self.assertIn("First remote crawl stopped: stopping", self.messages(logs, "INFO"))
        self.assertEqual(self.messages(logs, "ERROR"), [])
        self.engine._schedule_all_unhydrated.assert_not_called()
        self.engine._start_background_threads.assert_not_called()

    def test_first_run_lets_system_exit_and_keyboard_interrupt_through(self):
        for error in (SystemExit(0), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                self.engine.initial_scan = Mock(side_effect=error)

                with self.assertRaises(type(error)):
                    self.engine.start()

                self.engine._schedule_all_unhydrated.assert_not_called()
                self.engine._start_background_threads.assert_not_called()


class RemoteFolderDeletionTests(EngineTestCase):
    """A complete crawl shows a folder was deleted remotely."""

    def setUp(self):
        super().setUp()
        # iCloud is asked about folders that the crawl did not find.
        self.engine._request_folders = lambda nodes: {node.data["drivewsid"]: {"status": "ID_INVALID"} for node in nodes}

    def add_deleted_folder_with_local_changes(self):
        self.add_local_entry("/Keep.txt", "file", "file-keep")
        self.add_local_entry("/A", "folder", "folder-a")
        self.add_local_entry("/A/x.txt", "file", "file-x", dirty=True, content=b"edited x")
        self.add_local_entry("/A/y.txt", "file", "file-y")
        self.add_local_entry("/A/new.txt", "file", None, dirty=True, content=b"new")
        self.add_local_entry("/A/B", "folder", "folder-b")
        self.add_local_entry("/A/B/z.txt", "file", "file-z", dirty=True, content=b"edited z")
        self.add_local_entry("/A/C", "folder", "folder-c")
        self.add_local_entry("/A/C/c.txt", "file", "file-c")
        self.add_local_deletion("/A/T", "folder", "folder-t")
        self.add_local_deletion("/A/t.txt", "file", "file-t")
        # /A, and everything in it, is gone from iCloud.
        self.set_remote_root(remote_file("Keep.txt", "file-keep"))

    def test_remote_deleted_folder_keeps_local_changes_inside_it(self):
        self.add_deleted_folder_with_local_changes()

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            crawl = self.run_refresh()

        self.assertTrue(crawl["complete"])
        # The folders that hold changes stay, detached from the deleted
        # remote folders, so the upload pass creates them again.
        for path in ("/A", "/A/B"):
            entry = self.state.get_entry(path)
            self.assertIsNotNone(entry, path)
            self.assertTrue(entry["dirty"], path)
            self.assertIsNone(entry["remote_drivewsid"], path)
            self.assertTrue(self.mirror.is_dir(path), path)
        for path, content in (("/A/x.txt", b"edited x"), ("/A/new.txt", b"new"), ("/A/B/z.txt", b"edited z")):
            entry = self.state.get_entry(path)
            self.assertIsNotNone(entry, path)
            self.assertTrue(entry["dirty"], path)
            self.assertIsNone(entry["remote_drivewsid"], path)
            self.assertEqual(self.mirror.read(path, 100, 0), content)
        # Entries in it without local changes follow the remote deletion, and
        # local deletions in it are not turned into new items.
        for path in ("/A/y.txt", "/A/C", "/A/C/c.txt", "/A/T", "/A/t.txt"):
            self.assert_entry_removed(path)
        self.assert_entry_kept("/Keep.txt", "file-keep")

        warnings = self.messages(logs, "WARNING")
        self.assertEqual(
            [message for message in warnings if message.startswith("Remote deleted folder")],
            [
                f"Remote deleted folder {path}, which contains local changes that have not been uploaded; "
                "keeping it so they can be uploaded"
                for path in ("/A", "/A/B")
            ],
        )
        self.assertNotIn("Removing clean path deleted remotely: /A", self.messages(logs, "INFO"))

    def test_upload_pass_creates_the_kept_folders_again_before_uploading_into_them(self):
        self.add_deleted_folder_with_local_changes()
        with self.assertLogs(self.logger, level="DEBUG"):
            self.run_refresh()
        calls = []
        nodes = {}
        self.api.drive.root = FakeRemoteFolder("/", calls, nodes, drivewsid=driver.ROOT_DRIVEWSID)
        self.engine._node_from_entry = lambda entry: nodes[entry["remote_drivewsid"]]
        self.engine._ask = lambda nodes: {node.data["drivewsid"]: {"parentId": driver.ROOT_DRIVEWSID} for node in nodes}
        self.engine._send_contents = lambda stream, zone: (None, stream.read())
        self.engine._commit = lambda folder, entry, contents: self.engine._node_to_meta(
            folder.upload(os.path.basename(entry["path"]), contents[1]), entry["path"]
        )

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.engine.sync_dirty_entries()

        self.assertEqual(
            calls,
            [
                ("mkdir", "/", "A"),
                ("mkdir", "/A", "B"),
                ("upload", "/A", "new.txt", b"new"),
                ("upload", "/A", "x.txt", b"edited x"),
                ("upload", "/A/B", "z.txt", b"edited z"),
            ],
        )
        self.assertEqual(self.messages(logs, "ERROR"), [])
        self.assertEqual(self.state.list_dirty_entries(), [])
        for path in ("/A", "/A/B", "/A/x.txt", "/A/new.txt", "/A/B/z.txt"):
            self.assertEqual(self.state.get_entry(path)["remote_drivewsid"], "new-" + path)

    def test_remote_deleted_folder_without_local_changes_is_removed(self):
        self.add_local_entry("/D", "folder", "folder-d")
        self.add_local_entry("/D/d.txt", "file", "file-d")
        self.add_local_entry("/D/E", "folder", "folder-e")
        self.add_local_entry("/D/E/e.txt", "file", "file-e")
        # A local deletion is not a change that needs keeping.
        self.add_local_deletion("/D/t.txt", "file", "file-t")
        self.set_remote_root()

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.run_refresh()

        for path in ("/D", "/D/d.txt", "/D/E", "/D/E/e.txt", "/D/t.txt"):
            self.assert_entry_removed(path)
        self.assertIn("Removing clean path deleted remotely: /D", self.messages(logs, "INFO"))
        for message in self.messages(logs):
            self.assertFalse(message.startswith("Remote deleted folder"), message)

    def test_entries_deleted_locally_and_remotely_are_dropped(self):
        self.add_local_deletion("/Z", "folder", "folder-z")
        self.add_local_deletion("/z.txt", "file", "file-z")
        self.set_remote_root()

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.run_refresh()

        self.assertIsNone(self.state.get_entry("/Z"))
        self.assertIsNone(self.state.get_entry("/z.txt"))
        # Nothing is left for the upload pass, which would otherwise create
        # /Z again in iCloud.
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(self.messages(logs, "WARNING"), [])
        self.assertIn("Deleted both locally and remotely: /Z", self.messages(logs, "INFO"))

    def test_folder_synced_during_the_crawl_keeps_its_remote_identity(self):
        def create_folder(*_args):
            # The upload pass does, after the crawl listed the root.
            self.add_local_entry("/S", "folder", "folder-s", last_synced_at=int(time.time()))
            self.add_local_entry("/S/new.txt", "file", None, dirty=True)
            return []

        self.set_remote_root().get_children.side_effect = create_folder

        with self.assertLogs(self.logger, level="DEBUG") as logs:
            self.run_refresh()

        self.assert_entry_kept("/S", "folder-s")
        self.assertTrue(self.state.get_entry("/S/new.txt")["dirty"])
        self.assertIn("Keeping /S because it synced during the remote crawl", self.messages(logs, "INFO"))
        for message in self.messages(logs):
            self.assertFalse(message.startswith("Remote deleted folder"), message)

    def test_has_unsynced_descendants_only_counts_changes_inside_the_folder(self):
        self.add_local_entry("/A", "folder", "folder-a")
        self.add_local_entry("/A_B", "folder", "folder-a_b")
        self.add_local_entry("/AB/x.txt", "file", "file-ab-x", dirty=True)
        self.add_local_entry("/AxB/x.txt", "file", "file-axb-x", dirty=True)
        self.add_local_entry("/a/x.txt", "file", "file-lower-x", dirty=True)
        self.add_local_entry("/T", "folder", "folder-t")
        self.add_local_entry("/T/t.txt", "file", "file-t")
        self.state.mark_tombstone("/T/t.txt")
        self.add_local_entry("/R", "folder", "folder-r", dirty=True)

        # Siblings that share a prefix, or match "_" as a LIKE wildcard or
        # case-insensitively, are not inside the folder.
        self.assertFalse(self.state.has_unsynced_descendants("/A"))
        self.assertFalse(self.state.has_unsynced_descendants("/A_B"))
        self.assertTrue(self.state.has_unsynced_descendants("/a"))
        # Local deletions don't count, and neither does the folder itself.
        self.assertFalse(self.state.has_unsynced_descendants("/T"))
        self.assertFalse(self.state.has_unsynced_descendants("/R"))

        self.add_local_entry("/A/B/new.txt", "file", None, dirty=True)
        self.assertTrue(self.state.has_unsynced_descendants("/A"))
        self.assertTrue(self.state.has_unsynced_descendants("/A/B"))


if __name__ == "__main__":
    unittest.main()
