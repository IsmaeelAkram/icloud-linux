"""The driver's status hooks, main()'s status file and 'icloudctl status'.

Needs the driver's dependencies (run with the virtualenv's python). Child
processes get a temporary HOME and XDG_RUNTIME_DIR, stub system commands and
no session bus.
"""

import io
import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from unittest.mock import Mock

import requests

import driver
import icloud_status
import test_moves_and_deletes
from driver import ICloudFS, ICloudSyncEngine, LocalMirror, SyncState


HERE = os.path.dirname(os.path.abspath(__file__))


def wait_until(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


class GatedSemaphore:
    """Stands in for the download semaphore: blocks until the test opens the gate."""

    def __init__(self):
        self.entered = threading.Event()
        self.gate = threading.Event()

    def __enter__(self):
        self.entered.set()
        if not self.gate.wait(10):
            raise AssertionError("gate never opened")
        return self

    def __exit__(self, *exc_info):
        return False


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-status-hooks-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.mirror = LocalMirror(os.path.join(self.root, "cache"))
        self.state = SyncState(os.path.join(self.root, "cache", "state.sqlite3"))
        self.addCleanup(self.state.conn.close)
        self.logger = Mock()
        self.api = Mock()
        self.engine = ICloudSyncEngine(self.api, self.mirror, self.state, self.logger, revalidate_on_open=True)
        self.addCleanup(self.engine.shutdown)

    def add_entry(self, path, entry_type="file", **fields):
        entry = {
            "path": path,
            "type": entry_type,
            "parent_path": os.path.dirname(path) or "/",
            "remote_drivewsid": "id:" + path,
            "remote_etag": "etag-1",
            "size": 4,
            "mtime": 100,
            "hydrated": entry_type != "file",
            "dirty": False,
            "tombstone": False,
            "synced_path": path,
        }
        entry.update(fields)
        if entry_type == "file":
            self.mirror.materialize_placeholder(path, entry["size"], entry["mtime"])
        else:
            self.mirror.ensure_dir(path)
        self.state.upsert_entry(entry)
        return entry

    def serve_download(self, on_open=None):
        node = Mock()

        def open_node(stream=True):
            if on_open is not None:
                on_open()
            response = requests.Response()
            response.status_code = 200
            response.raw = io.BytesIO(b"data")
            return response

        node.open.side_effect = open_node
        self.engine._node_from_entry = Mock(return_value=node)
        return node

    def transfers(self):
        with self.engine.transfers_lock:
            return [dict(entry) for entry in self.engine.transfers.values()]

    def sync_events(self):
        return [call.args[2] for call in self.logger.log.call_args_list if len(call.args) > 2]


class TransferTrackingTests(EngineCase):
    def test_an_open_waits_for_the_download_slot_then_runs(self):
        self.add_entry("/docs/a.txt")
        seen_while_active = []
        self.serve_download(on_open=lambda: seen_while_active.extend(self.transfers()))
        gate = GatedSemaphore()
        self.engine.download_semaphore = gate
        errors = []

        def open_file():
            try:
                self.engine.ensure_local_file("/docs/a.txt")
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        thread = threading.Thread(target=open_file, name="fuse-worker")
        thread.start()
        self.assertTrue(gate.entered.wait(10))
        (waiting,) = self.transfers()
        self.assertEqual(
            {key: waiting[key] for key in ("kind", "state", "cause", "path", "size", "active_since")},
            {"kind": "download", "state": "waiting", "cause": "open", "path": "/docs/a.txt", "size": 4,
             "active_since": None},
        )
        gate.gate.set()
        thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual([entry["state"] for entry in seen_while_active], ["active"])
        self.assertIsNotNone(seen_while_active[0]["active_since"])
        self.assertEqual(self.transfers(), [])

    def test_a_failed_download_leaves_no_transfer_behind(self):
        self.add_entry("/docs/a.txt")
        node = self.serve_download()
        node.open.side_effect = OSError("connection reset")
        with self.assertRaises(OSError):
            self.engine.ensure_local_file("/docs/a.txt")
        self.assertEqual(self.transfers(), [])

    def test_causes_from_thread_names_and_overrides(self):
        results = {}

        def record(name):
            results[name] = icloud_status.current_cause()

        for name in ("warmup_0", "icloud-warmup-resume", "icloud-upload", "icloud-manual", "Thread-7"):
            thread = threading.Thread(target=record, args=(name,), name=name)
            thread.start()
            thread.join()
        self.assertEqual(results, {
            "warmup_0": "background", "icloud-warmup-resume": "background",
            "icloud-upload": "sync", "icloud-manual": "sync", "Thread-7": "open",
        })
        with icloud_status.cause("revalidate"):
            self.assertEqual(icloud_status.current_cause(), "revalidate")
        self.assertEqual(icloud_status.current_cause(), "open")

    def test_revalidation_downloads_report_their_cause(self):
        self.add_entry("/docs/a.txt", hydrated=True)
        self.mirror.write("/docs/a.txt", b"old!", 0)
        meta = dict(self.state.get_entry("/docs/a.txt"), remote_etag="etag-2")
        self.engine._refresh_child_meta = Mock(return_value=meta)
        causes = []
        self.serve_download(on_open=lambda: causes.extend(entry["cause"] for entry in self.transfers()))
        self.assertTrue(self.engine.revalidate_file("/docs/a.txt"))
        self.assertEqual(causes, ["revalidate"])

    def test_uploads_folders_and_deletes_are_sync_transfers(self):
        self.add_entry("/up.txt", dirty=True, hydrated=True, remote_drivewsid=None)
        self.add_entry("/New Folder", "folder", dirty=True, remote_drivewsid=None)
        self.add_entry("/gone.txt", dirty=True, tombstone=True)
        seen = []
        for name in ("_sync_file", "_sync_directory", "_sync_tombstone"):
            setattr(self.engine, name, Mock(side_effect=lambda entry: seen.extend(self.transfers())))
        self.engine.sync_dirty_entries()
        self.assertEqual(
            sorted((entry["kind"], entry["path"], entry["cause"], entry["state"]) for entry in seen),
            [("delete", "/gone.txt", "sync", "active"), ("folder", "/New Folder", "sync", "active"),
             ("upload", "/up.txt", "sync", "active")],
        )
        self.assertEqual(self.transfers(), [])
        self.assertIsNotNone(self.engine.last_upload_scan_at)


class SnapshotCountTests(EngineCase):
    def meta(self, path, etag="etag-1", entry_type="file"):
        return {
            "path": path, "type": entry_type, "parent_path": os.path.dirname(path) or "/",
            "remote_drivewsid": "id:" + path, "remote_docwsid": None, "remote_etag": etag,
            "remote_zone": None, "remote_shareid": None, "size": 4, "mtime": 100,
        }

    def test_apply_returns_what_changed(self):
        self.engine._schedule_download = Mock()
        self.add_entry("/same.txt")
        self.add_entry("/edited.txt")
        self.add_entry("/removed.txt")
        self.add_entry("/kept-dirty.txt", dirty=True, hydrated=True)
        self.add_entry("/conflict.txt", dirty=True, hydrated=True)
        snapshot = {
            meta["remote_drivewsid"]: meta
            for meta in (
                self.meta("/same.txt"),
                self.meta("/edited.txt", etag="etag-2"),
                self.meta("/new.txt"),
                self.meta("/conflict.txt", etag="etag-9"),
            )
        }
        applied = self.engine._apply_remote_snapshot(snapshot, crawl={"complete": True})
        self.assertEqual(
            {key: applied[key] for key in ("added", "changed", "removed", "detached", "conflicts")},
            {"added": 2, "changed": 1, "removed": 1, "detached": 1, "conflicts": 1},
        )
        self.assertEqual(sorted(applied["samples"]), ["conflict.txt", "edited.txt", "new.txt"])

    def test_incomplete_crawl_counts_without_deletions(self):
        self.add_entry("/removed.txt")
        applied = self.engine._apply_remote_snapshot({}, crawl={"complete": False, "folders_failed": 1})
        self.assertEqual(applied["removed"], 0)
        self.assertIsNotNone(self.state.get_entry("/removed.txt"))

    def test_refresh_clean_entry_says_whether_it_changed(self):
        self.engine._schedule_download = Mock()
        entry = self.add_entry("/a.txt")
        self.assertFalse(self.engine._refresh_clean_entry(self.state.get_entry("/a.txt"), self.meta("/a.txt")))
        self.assertTrue(self.engine._refresh_clean_entry(self.state.get_entry("/a.txt"), self.meta("/a.txt", "etag-2")))
        moved = dict(self.meta("/b.txt", "etag-2"), remote_drivewsid=entry["remote_drivewsid"])
        self.assertTrue(self.engine._refresh_clean_entry(self.state.get_entry("/a.txt"), moved))
        folder = self.add_entry("/Folder", "folder")
        self.assertFalse(self.engine._refresh_clean_entry(self.state.get_entry("/Folder"), self.meta("/Folder", entry_type="folder")))
        renamed = dict(self.meta("/Renamed", entry_type="folder"), remote_drivewsid=folder["remote_drivewsid"])
        self.assertTrue(self.engine._refresh_clean_entry(self.state.get_entry("/Folder"), renamed))

    def test_count_dirty(self):
        self.add_entry("/a.txt")
        self.add_entry("/b.txt", dirty=True)
        self.add_entry("/c.txt", tombstone=True)
        self.assertEqual(self.state.count_dirty(), 2)


class CrawlStatusTests(EngineCase):
    def folder(self, name, children=(), seen=None):
        node = Mock()
        node.name = name
        node.data = {"type": "FOLDER", "drivewsid": "FOLDER::" + name, "etag": "e", "dateModified": None}

        def list_children(*args):
            if seen is not None:
                status = self.engine.crawl_status
                seen.append((status["running"], status["reason"], status["folders_scanned"]))
            return list(children)

        node.get_children.side_effect = list_children
        return node

    def test_refresh_publishes_progress_and_outcome(self):
        seen = []
        self.api.drive.root = self.folder("root", [self.folder("f%d" % index, seen=seen) for index in range(3)], seen)
        self.assertTrue(self.engine._run_remote_refresh("scheduled"))
        self.assertEqual(seen, [(True, "scheduled", 0), (True, "scheduled", 1), (True, "scheduled", 2),
                                (True, "scheduled", 3)])
        last = self.engine.crawl_last
        self.assertEqual(
            {key: last[key] for key in ("generation", "reason", "complete", "cancelled", "folders", "folders_failed", "error")},
            {"generation": 1, "reason": "scheduled", "complete": True, "cancelled": False, "folders": 4,
             "folders_failed": 0, "error": None},
        )
        self.assertEqual(last["applied"]["added"], 3)
        self.assertEqual(self.engine.crawl_status, {"running": False, "generation": 1})

    def test_a_failed_refresh_is_recorded(self):
        type(self.api.drive).root = mock.PropertyMock(side_effect=ConnectionError("offline"))
        self.addCleanup(delattr, type(self.api.drive), "root")
        self.assertFalse(self.engine._run_remote_refresh("manual"))
        last = self.engine.crawl_last
        self.assertEqual((last["reason"], last["complete"]), ("manual", False))
        self.assertIn("offline", last["error"])

    def test_first_crawl_is_initial(self):
        self.api.drive.root = self.folder("root", [self.folder("f")])
        self.engine.initial_scan()
        self.assertEqual((self.engine.crawl_last["reason"], self.engine.crawl_last["complete"]), ("initial", True))

    def test_a_stopped_crawl_is_cancelled(self):
        self.engine.stop_event.set()
        self.api.drive.root = self.folder("root")
        self.assertFalse(self.engine._run_remote_refresh("startup"))
        self.assertTrue(self.engine.crawl_last["cancelled"])


class UploadBlockedTests(EngineCase):
    def test_missing_parent_is_logged_once_per_five_minutes(self):
        self.add_entry("/Drafts/notes.md", dirty=True, hydrated=True, remote_drivewsid=None)
        entry = self.state.get_entry("/Drafts/notes.md")
        clock = [1000.0]
        with mock.patch("driver.time.monotonic", side_effect=lambda: clock[0]):
            self.engine._sync_file(entry)
            self.engine._sync_file(entry)
            clock[0] += 299
            self.engine._sync_directory(entry)
            clock[0] += 1
            self.engine._sync_file(entry)
        self.assertEqual(self.sync_events().count("upload-blocked"), 2)
        levels = [call.args[0] for call in self.logger.log.call_args_list if "upload-blocked" in call.args]
        self.assertEqual(levels, [logging.WARNING, logging.WARNING])


class PublisherWiringTests(EngineCase):
    """A real engine feeding a real publisher through note() and log records."""

    def setUp(self):
        super().setUp()
        self.engine.logger = logging.getLogger("icloud.test-wiring")
        self.status_path = os.path.join(self.root, "run", "icloud-linux", "status.json")
        self.fs = types.SimpleNamespace(sync_engine=self.engine, cache_dir=None, api=self.api)
        self.publisher = icloud_status.StatusPublisher(self.fs, self.status_path, interval=3600)
        logger = logging.getLogger("icloud")
        old_level = logger.level
        logger.setLevel(logging.INFO)
        self.addCleanup(logger.setLevel, old_level)
        self.engine.logger.propagate = True
        self.publisher.start()
        self.addCleanup(self.publisher.stop, False)

    def snapshot(self):
        self.publisher.tick(force=True)
        return read_json(self.status_path)

    def test_downloads_errors_and_removals_reach_the_status_file(self):
        self.add_entry("/docs/a.txt")
        self.serve_download()
        self.engine.ensure_local_file("/docs/a.txt")
        data = self.snapshot()
        self.assertEqual([(row["op"], row["path"]) for row in data["activity"]], [("downloaded", "/docs/a.txt")])

        self.add_entry("/docs/b.txt")
        node = self.serve_download()
        node.open.side_effect = driver.PyiCloudAPIResponseException("Service Unavailable", 503)
        self.engine._schedule_download_with_delay = Mock()
        self.engine._download_job("/docs/b.txt")
        data = self.snapshot()
        self.assertEqual([(row["key"], row["category"]) for row in data["problems"]],
                         [("download:/docs/b.txt", "throttled")])

        self.engine._apply_remote_snapshot({}, crawl={"complete": True})
        data = self.snapshot()
        self.assertEqual(data["problems"], [], "the remote removal of b.txt clears its problem")

    def test_an_expired_session_hides_problems(self):
        self.add_entry("/docs/a.txt")
        node = self.serve_download()
        node.open.side_effect = driver.PyiCloudAPIResponseException("Missing X-APPLE-WEBAUTH-TOKEN cookie", 421)
        self.engine.logger = Mock()
        self.engine._download_job("/docs/a.txt")
        data = self.snapshot()
        self.assertEqual((data["auth"]["state"], data["auth"]["reason"]), ("expired", "session_expired"))
        self.assertEqual(data["problems"], [])


class CloudStatusTests(test_moves_and_deletes.CloudTestCase):
    """What the status says while changes go to a fake iCloud that refuses some."""

    def setUp(self):
        super().setUp()
        self.later = 0
        logger = logging.getLogger("icloud")
        self.engine.logger = self.fs.logger = logging.getLogger("icloud.test-cloud-status")
        for patcher in (mock.patch.object(logger, "propagate", False), mock.patch.object(logger, "level", logging.INFO)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.status_path = os.path.join(self.root, "run", "icloud-linux", "status.json")
        self.fs.cache_dir = None
        self.fs.stopping, self.fs.sync_requested = threading.Event(), threading.Event()
        self.publisher = icloud_status.StatusPublisher(
            self.fs, self.status_path, interval=3600, config={"auto_sync": True, "refresh_interval_s": 7200},
            clock=lambda: time.time() + self.later, monotonic=lambda: time.monotonic() + self.later,
        )
        self.publisher.start()
        self.publisher.set_phase("running")
        self.addCleanup(self.publisher.stop, False)

    def snapshot(self, later=0):
        self.later += later
        self.publisher.tick(force=True)
        return icloud_status.read_snapshot(self.status_path)

    def problems(self, later=icloud_status.PENDING_RECOUNT_MIN_SECONDS):
        return [(row["op"], row["path"]) for row in self.snapshot(later)["problems"]]

    def headline(self, later=0, snapshot=None):
        snapshot = snapshot or self.snapshot(later)
        state = icloud_status.derive_state(
            snapshot, None, time.monotonic() + self.later, now=time.time() + self.later, is_alive=lambda pid: True
        )
        return state["headline"]

    def refused(self):
        """Have iCloud refuse a new file."""
        self.cloud.refuse.add(("upload", "/a"))
        self.write("/a", b"a")
        self.engine.sync_dirty_entries()
        self.assertEqual(self.problems(), [("upload", "/a")])

    def test_refused_change_is_shown_until_it_is_tried_again(self):
        self.refused()
        self.assertEqual(self.problems(3600), [("upload", "/a")])
        self.cloud.refuse.clear()
        self.engine.sync_dirty_entries()
        self.assertEqual(self.problems(), [])

    def test_refused_change_that_was_renamed_or_undone_since(self):
        for solve in (
            lambda: self.rename("/a", "/b"),
            lambda: self.remove("/a"),
            lambda: self.trash("/a"),
            lambda: self.mirror.remove_tree("/a"),  # Seen when it is sent again.
        ):
            self.cloud.refuse.clear()
            self.refused()
            solve()
            self.engine.sync_dirty_entries()
            self.engine.sync_dirty_entries()
            self.assertEqual(self.problems(), [])
            self.assertEqual(self.headline(), "iCloud Drive is up to date")
            self.cloud.refuse.clear()
            for path in self.local():
                self.remove(path)
            self.engine.sync_dirty_entries()

    def test_refused_change_of_what_has_the_name_of_something_else(self):
        self.have("/a", "/b")
        self.cloud.refuse.add(("trash", "/a"))
        self.remove("/a")
        self.engine.sync_dirty_entries()
        self.fs.mkdir("/a", 0o755)
        self.fs.rmdir("/a")
        self.assertEqual(self.problems(), [("delete", "/a")])

        self.cloud.refuse.add(("rename", "/b"))
        self.rename("/b", "/c")
        self.fs.mkdir("/b", 0o755)
        self.engine.sync_dirty_entries()
        self.assertEqual(sorted(self.problems()), [("delete", "/a"), ("folder", "/b"), ("upload", "/c")])
        self.engine._log_sync("move-complete", path="/b", target_path="/c")
        self.assertIn(("folder", "/b"), self.problems())

    def test_refused_change_that_icloud_made_needless(self):
        self.have("/a", "/b", "/c")
        self.cloud.refuse |= {("update", "/a"), ("trash", "/b"), ("rename", "/c")}
        self.write("/a", b"mine")
        self.remove("/b")
        self.rename("/c", "/d")
        self.engine.sync_dirty_entries()
        self.assertEqual(sorted(self.problems()), [("delete", "/b"), ("upload", "/a"), ("upload", "/d")])
        for path in ("/a", "/b", "/c"):
            self.cloud.items[self.cloud.find(path)]["parent"] = driver.TRASH_PARENT_ID
        self.cloud.refuse.clear()
        self.crawl()
        self.engine.sync_dirty_entries()
        self.assertEqual(self.problems(), [])

    def test_refused_delete_is_shown_with_its_name_and_undone(self):
        self.have("/A/", "/A/x")
        self.cloud.refuse.add(("trash", "/A"))
        self.trash("/A")
        self.fs.mkdir("/A", 0o755)  # So the delete gets a made-up path.
        self.engine.sync_dirty_entries()
        self.assertIn(("delete", "/A"), self.problems())
        self.assertNotIn(driver.SyncState.ASIDE_PREFIX, read_text(self.status_path))
        self.fs.rmdir("/A")
        self.undo("/A")
        self.assertEqual(self.problems(), [])

    def test_folder_deleted_on_icloud_with_changes_here(self):
        self.assertEqual(icloud_status.SET_ASIDE_PREFIX, driver.SyncState.ASIDE_PREFIX)
        self.have("/A/", "/A/x", "/A/B/")
        self.cloud.items[self.cloud.find("/A")]["parent"] = driver.TRASH_PARENT_ID
        self.write("/A/x", b"mine")
        self.remove("/A/B")
        self.fs.mkdir("/A/B", 0o755)  # So the delete gets a made-up path.
        self.snapshot()
        self.engine.sync_dirty_entries()
        snapshot = self.snapshot()
        self.assertNotIn(driver.SyncState.ASIDE_PREFIX, read_text(self.status_path))
        self.assertIn(("/A/x", "its folder was deleted on iCloud"),
                      [(row["path"], row["summary"]) for row in snapshot["problems"]])
        self.assertTrue(self.headline(snapshot=snapshot).startswith("Syncing "))
        self.crawl()
        for _ in range(2):
            self.engine.sync_dirty_entries()
        self.assertEqual(self.problems(), [])
        self.assertEqual(self.headline(), "iCloud Drive is up to date")

    def test_offline_until_a_delete_or_move_worked(self):
        self.have("/a", "/A/")
        for change in (lambda: self.remove("/a"), lambda: self.rename("/A", "/B"), lambda: self.fs.mkdir("/C", 0o755)):
            for _ in range(3):
                self.engine._note_api_error(ConnectionError("no network"), "upload")
            self.assertIn("Can't reach iCloud", self.headline())
            change()
            self.engine.sync_dirty_entries()
            self.assertEqual(self.headline(5), "iCloud Drive is up to date")

    def test_item_that_cannot_be_brought_here(self):
        self.have("/A/")
        long_name = "\u3042" * 100  # 300 bytes, which is fine on iCloud.
        items = [self.cloud.items[self.cloud.add("/A/" + long_name + number, b"new")] for number in "12"]
        for _ in range(2):
            self.assertTrue(self.engine._run_remote_refresh("scheduled"))
        snapshot = self.snapshot(3600)
        self.assertEqual(sorted((row["op"], row["path"], row["summary"]) for row in snapshot["problems"]),
                         [("apply", "/A/" + long_name + number, "File name too long") for number in "12"])
        self.assertEqual(self.headline(snapshot=snapshot), "2 items can't sync")
        items[0]["name"] = "short"
        self.engine._refresh_folders(["/A"])
        self.assertEqual(self.problems(), [("apply", "/A/" + long_name + "2")])
        items[1]["parent"] = driver.TRASH_PARENT_ID
        self.assertTrue(self.engine._run_remote_refresh("scheduled"))
        self.assertEqual(self.headline(5), "iCloud Drive is up to date")

    def test_what_was_moved_out_of_a_deleted_folder_is_shown_while_it_is_sent(self):
        self.have("/A/", "/A/x", "/A/B/")
        self.write("/A/x", b"a large file")
        self.rename("/A/x", "/x")
        self.rename("/A/B", "/B")
        self.remove("/A")
        shown = []

        def look(send):
            def sent(*args):
                shown.extend((row["kind"], row["path"]) for row in self.snapshot()["transfers"])
                return send(*args)
            return sent

        with mock.patch.object(self.engine, "_send_contents", look(self.engine._send_contents)), \
                mock.patch.object(self.cloud, "move_nodes_to_node", look(self.cloud.move_nodes_to_node)):
            self.engine.sync_dirty_entries()
        self.assertEqual(sorted(set(shown)), [("folder", "/B"), ("upload", "/x")])

    def test_swapped_names_are_shown_without_the_temporary_one(self):
        self.have("/a/", "/b/", "/A/", "/A/x")
        self.rename("/a", "/tmp")
        self.rename("/b", "/a")
        self.rename("/tmp", "/b")
        self.rename("/A/x", "/x")  # The folder makes way for its successor before it is deleted.
        self.remove("/A")
        self.fs.mkdir("/A", 0o755)
        self.rename("/x", "/A/x")
        self.engine.sync_dirty_entries()
        shown = [(row["op"], row["path"], row["to"]) for row in self.snapshot()["activity"]]
        for row in (("renamed", "/a", "/b"), ("renamed", "/b", "/a"), ("deleted", "/A", None)):
            self.assertIn(row, shown)
        self.assertNotIn("(replaced", str([row for row in shown if row[0] != "moved"]))

    def test_upload_whose_answer_got_lost(self):
        commit = self.cloud.commit

        def lose_answer(*args):
            commit(*args)
            raise OSError("the answer got lost")

        self.write("/a", b"a")
        with mock.patch.object(self.cloud, "commit", lose_answer):
            self.engine.sync_dirty_entries()
        self.assertEqual(self.problems(), [("upload", "/a")])
        self.engine.sync_dirty_entries()
        snapshot = self.snapshot(5)
        self.assertEqual(snapshot["problems"], [])
        self.assertEqual([(row["op"], row["path"]) for row in snapshot["activity"]], [("uploaded", "/a")])

    def test_pauses_after_icloud_throttled_something(self):
        too_many = driver.PyiCloudAPIResponseException("Service Unavailable", 503)
        self.write("/a", b"a")
        self.write("/b", b"b")
        with mock.patch.object(self.engine, "_send_contents", side_effect=too_many):
            self.engine.sync_dirty_entries()
        self.assertEqual(self.headline(5), "iCloud is limiting requests \u2014 waiting")
        self.engine.requests_pause.until = 0
        self.engine.sync_dirty_entries()
        self.assertEqual(self.headline(5), "iCloud Drive is up to date")
        self.engine.scheduled_downloads.add("/c")
        self.engine._note_api_error(too_many, "download", "/c", is_download=True)
        self.assertEqual(self.headline(), "iCloud is limiting requests \u2014 waiting")
        self.write("/b", b"other")
        self.assertEqual(self.headline(5), "Syncing 2 items")

    def test_folder_that_cannot_be_listed_is_shown_until_the_next_check(self):
        self.have("/A/", "/B/")
        icloud_status.note_error("enumerate", "/A", "stalled", TimeoutError("slow"))
        self.assertEqual(self.problems(3600), [("enumerate", "/A")])
        time.sleep(0.01)
        self.assertTrue(self.engine._run_remote_refresh("scheduled"))
        self.assertEqual(self.problems(), [])

    def test_download_is_shown_until_it_is_given_up(self):
        icloud_status.note_error("download", "/a", "other", OSError("no"))
        self.engine.scheduled_downloads.add("/a")
        self.assertEqual(self.problems(3600), [("download", "/a")])
        self.engine._log_sync("download-complete", path="/a")  # Nothing was left to download.
        self.assertEqual(self.problems(), [])


class FSHookTests(unittest.TestCase):
    def bare_fs(self):
        fs = ICloudFS.__new__(ICloudFS)
        fs.logger = Mock()
        fs.stopping = threading.Event()
        fs.sync_requested = threading.Event()
        fs.sync_engine = None
        return fs

    def test_fsinit_and_fsdestroy(self):
        fs = self.bare_fs()
        fs.fsinit()  # no publisher: nothing to tell
        fs.status_publisher = Mock()
        fs.fsinit()
        fs.status_publisher.set_phase.assert_called_once_with("running", None)
        self.assertIsNotNone(fs.mounted_at)
        fs.fsdestroy()
        self.assertIsNone(fs.mounted_at)

    def test_shutdown_writes_the_final_status(self):
        fs = self.bare_fs()
        fs.status_publisher = Mock()
        fs.shutdown()
        self.assertEqual(fs.status_publisher.method_calls,
                         [mock.call.set_phase("stopping", None), mock.call.stop(final=True)])

    def test_network_wait_attempt_is_visible_while_waiting(self):
        fs = self.bare_fs()
        fs._monotonic = lambda: 0
        seen = []
        fs._sleep = lambda seconds: seen.append(fs.network_wait_attempt)
        calls = iter([ConnectionError("down"), ConnectionError("down"), "ok"])

        def sign_in():
            result = next(calls)
            if isinstance(result, Exception):
                raise result
            return result

        self.assertEqual(fs._retry_while_offline(sign_in), "ok")
        self.assertEqual(seen, [1, 2])
        self.assertIsNone(fs.network_wait_attempt)

    def test_manual_sync_is_flagged_while_it_runs(self):
        fs = self.bare_fs()
        fs.sync_marker_path = os.path.join(tempfile.mkdtemp(prefix="icloud-marker-"), "sync_done")
        self.addCleanup(shutil.rmtree, os.path.dirname(fs.sync_marker_path), True)
        seen = []
        fs.sync_engine = Mock()
        fs.sync_engine.run_manual_sync.side_effect = lambda: seen.append(fs.manual_sync_running) or {"ok": True}
        fs._run_manual_sync()
        self.assertEqual(seen, [True])
        self.assertFalse(fs.manual_sync_running)

    def test_file_ops_reach_the_status_queue(self):
        fs = self.bare_fs()
        handler = icloud_status.StatusHandler()
        with mock.patch.object(icloud_status, "_sink", handler):
            fs._log_file_op("mkdir", "/a", mode="0o755")
            fs._log_file_op("read", "/a.txt", level=logging.DEBUG, size=3)
        items = list(handler.drain())
        self.assertEqual([(item[2], item[3]) for item in items], [("file-op:mkdir", {"path": "/a", "mode": "0o755"})])

    def test_writes_set_local_change_at_instead_of_queueing(self):
        fs = self.bare_fs()
        quiet = logging.getLogger("icloud-test-quiet")
        quiet.setLevel(logging.CRITICAL)
        fs.logger = quiet
        handler = icloud_status.StatusHandler()
        before = time.time()
        with mock.patch.object(icloud_status, "_sink", handler):
            for index in range(200000):
                fs._log_file_op("write", "/big.bin", size=4096, offset=index * 4096, written=4096)
            fs._log_file_op("truncate", "/big.bin", length=0)
            fs._log_file_op("utime", "/big.bin", atime=1, mtime=1)
            icloud_status.note("file-sync-complete", {"path": "/big.bin"})
        self.assertGreaterEqual(fs.local_change_at, before)
        self.assertEqual(handler.dropped, 0)
        items = list(handler.drain())
        self.assertEqual([(item[2], item[3]) for item in items], [("file-sync-complete", {"path": "/big.bin"})])

    def test_refused_and_local_only_writes_are_not_local_changes(self):
        fs = self.bare_fs()
        fs._log_file_op("write", level=logging.WARNING, reason="path-policy")
        fs._log_file_op("utime", "/.Trash/x", level=logging.DEBUG, local_only=True)
        self.assertIsNone(fs.local_change_at)


class ConfigFlagTests(unittest.TestCase):
    def test_booleans_and_words(self):
        logger = Mock()
        for value, expected in ((True, True), (False, False), ("false", False), ("False", False), ("no", False),
                                ("OFF", False), (" true ", True), ("yes", True), ("on", True)):
            with self.subTest(value=value):
                self.assertIs(driver.config_flag({"status_file": value}, "status_file", True, logger), expected)
        self.assertIs(driver.config_flag({}, "status_file", True, logger), True)
        logger.warning.assert_not_called()

    def test_anything_else_warns_and_keeps_the_default(self):
        for value in ("maybe", 0, 1, None, "", ["false"]):
            with self.subTest(value=value):
                logger = Mock()
                self.assertIs(driver.config_flag({"status_file": value}, "status_file", True, logger), True)
                logger.warning.assert_called_once()


# Runs the real driver.main() in a child process with signing in and libfuse
# replaced: the fake loop calls fsinit() like libfuse after mounting, then
# parks the main thread until unmounted. Records every set_phase() call.
MAIN_CHILD = r'''
import os
import sys
import threading
import types

worktree, workdir = sys.argv[1:3]
sys.path.insert(0, worktree)
import driver
import icloud_status

driver.EXIT_GRACE_SECONDS = 0.3


class Folder:
    def __init__(self, name, children=()):
        self.name = name
        self.data = {"type": "FOLDER", "drivewsid": "FOLDER::" + name, "etag": "e",
                     "dateModified": "2026-01-01T00:00:00Z"}
        self.children = list(children)

    def get_children(self, *args, **kwargs):
        return list(self.children)


def fake_init_icloud(self, username, password, cache_dir, cookie_dir=None, require_session=True):
    self.cache_dir = cache_dir
    self.api = types.SimpleNamespace(drive=types.SimpleNamespace(root=Folder("root", [Folder("Documents")])))


unmounted = threading.Event()


def fake_fuse_loop(self, *args, **kwargs):
    self.fsinit()
    with open(os.path.join(workdir, "mounted"), "w") as handle:
        handle.write("mounted\n")
    unmounted.wait()
    self.fsdestroy()


original_set_phase = icloud_status.StatusPublisher.set_phase


def recording_set_phase(self, phase, detail=None):
    with open(os.path.join(workdir, "phases"), "a") as handle:
        handle.write(phase + "\n")
    return original_set_phase(self, phase, detail)


driver.ICloudFS.init_icloud = fake_init_icloud
driver.ICloudFS.main = fake_fuse_loop
driver.lazy_unmount = lambda mountpoint, logger, timeout=None: unmounted.set()
icloud_status.StatusPublisher.set_phase = recording_set_phase
sys.argv = ["driver.py", "-f", "-c", os.path.join(workdir, "config.yaml"), os.path.join(workdir, "mnt")]
driver.main()
'''


def sandbox_env(root):
    """A child environment that cannot reach the real session or services."""
    bin_dir = os.path.join(root, "bin")
    home = os.path.join(root, "home")
    runtime_dir = os.path.join(root, "xdg")
    for directory in (bin_dir, home, runtime_dir):
        os.makedirs(directory, mode=0o700, exist_ok=True)
    for name in ("fusermount", "systemctl", "journalctl", "busctl", "loginctl", "gnome-extensions"):
        path = os.path.join(bin_dir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexit 0\n")
        os.chmod(path, 0o755)
    env = dict(os.environ)
    for name in ("INVOCATION_ID", "DISPLAY", "WAYLAND_DISPLAY", "ICLOUD_STATUS_PATH", "ICLOUD_LOG_PATH"):
        env.pop(name, None)
    env.update(
        HOME=home,
        XDG_RUNTIME_DIR=runtime_dir,
        DBUS_SESSION_BUS_ADDRESS="unix:path=/nonexistent",
        PATH=bin_dir + os.pathsep + env.get("PATH", ""),
        ICLOUD_LOG_PATH=os.path.join(root, "icloud.log"),
    )
    return env


class MainStatusFileTests(unittest.TestCase):
    def start(self, status_path=None, **config_changes):
        workdir = tempfile.mkdtemp(prefix="icloud-status-main-")
        self.addCleanup(shutil.rmtree, workdir, True)
        env = sandbox_env(workdir)
        if status_path is not None:
            env["ICLOUD_STATUS_PATH"] = status_path
        os.makedirs(os.path.join(workdir, "mnt"))
        config = {
            "username": "user@example.invalid",
            "password": "not-a-password",
            "cache_dir": os.path.join(workdir, "cache"),
            "cookie_dir": os.path.join(workdir, "cookies"),
            "warmup_mode": "lazy",
            "auto_sync": False,
        }
        config.update(config_changes)
        with open(os.path.join(workdir, "config.yaml"), "w", encoding="utf-8") as handle:
            json.dump(config, handle)
        script = os.path.join(workdir, "child.py")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(MAIN_CHILD)
        output = open(os.path.join(workdir, "output.txt"), "wb")
        self.addCleanup(output.close)
        proc = subprocess.Popen(
            [sys.executable, script, HERE, workdir], cwd=workdir, env=env,
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
        )
        self.addCleanup(lambda: proc.poll() is None and (proc.kill() or proc.wait()))
        child = types.SimpleNamespace(
            proc=proc, workdir=workdir, env=env,
            status=os.path.join(env["XDG_RUNTIME_DIR"], "icloud-linux", "status.json"),
            log=env["ICLOUD_LOG_PATH"],
        )
        self.assertTrue(
            wait_until(lambda: os.path.exists(os.path.join(workdir, "mounted")) or proc.poll() is not None, 60),
            read_text(child.log),
        )
        self.assertIsNone(proc.poll(), read_text(os.path.join(workdir, "output.txt")) + read_text(child.log))
        return child

    def stop(self, child):
        os.kill(child.proc.pid, signal.SIGTERM)
        self.assertEqual(child.proc.wait(timeout=30), 0, read_text(child.log))

    def test_status_file_follows_the_driver_from_start_to_stop(self):
        child = self.start()
        self.assertTrue(
            wait_until(lambda: (read_json(child.status) or {}).get("phase") == "running", 30),
            read_text(child.log),
        )
        data = read_json(child.status)
        self.assertEqual(data["pid"], child.proc.pid)
        self.assertTrue(data["mounted"])
        self.assertEqual(data["mountpoint"], os.path.join(child.workdir, "mnt"))
        self.assertEqual(data["auth"]["state"], "ok")
        self.assertEqual(data["capabilities"], ["refresh-signal"])
        self.assertEqual(data["config"]["auto_sync"], False)
        self.assertEqual(data["crawl"]["last"]["reason"], "initial")
        self.assertNotIn("user@example.invalid", read_text(child.status))
        self.assertEqual(stat.S_IMODE(os.stat(child.status).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(child.status)).st_mode), 0o700)
        tool = subprocess.run([sys.executable, "-m", "json.tool", child.status], stdout=subprocess.DEVNULL)
        self.assertEqual(tool.returncode, 0)
        unit = {"LoadState": "loaded", "ActiveState": "active", "SubState": "running", "MainPID": child.proc.pid,
                "ActiveEnterTimestampMonotonic": 1}
        state = icloud_status.derive_state(icloud_status.read_snapshot(child.status), unit, time.monotonic())
        self.assertEqual(state["id"], "up_to_date")

        self.stop(child)

        self.assertEqual(read_json(child.status)["phase"], "stopped")
        # fs.shutdown() runs from the stop signal, main()'s finally and atexit;
        # only the first reaches the publisher before it stops.
        phases = read_text(os.path.join(child.workdir, "phases")).split()
        self.assertEqual([phase for index, phase in enumerate(phases) if phases[index - 1:index] != [phase]],
                         ["signing_in", "preparing", "mounting", "running", "stopping"])

    def test_status_file_false_writes_nothing(self):
        child = self.start(status_file=False)
        self.stop(child)
        self.assertFalse(os.path.exists(os.path.dirname(child.status)))

    def test_an_unwritable_status_location_does_not_stop_the_driver(self):
        blocker_dir = tempfile.mkdtemp(prefix="icloud-status-blocker-")
        self.addCleanup(shutil.rmtree, blocker_dir, True)
        blocker = os.path.join(blocker_dir, "not-a-directory")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("x")
        child = self.start(status_path=os.path.join(blocker, "status.json"))
        self.stop(child)
        self.assertIn("Status file: error writing", read_text(child.log))


SYSTEMCTL_STUB = """#!/bin/sh
echo "systemctl $*" >> "$FAKE_EVENTS"
case " $* " in
  *" show "*) [ -n "$FAKE_SHOW_FAILS" ] && exit 1; cat "$FAKE_UNIT_PROPERTIES"; exit 0 ;;
  *" status "*) echo "fake systemctl status output"; exit 3 ;;
esac
exit 0
"""


class IcloudctlStatusTests(unittest.TestCase):
    """Runs a copy of icloudctl in a fake checkout with stub system commands."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloudctl-status-test-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.repo = os.path.join(self.root, "repo")
        self.home = os.path.join(self.root, "home")
        self.stubs = os.path.join(self.root, "stubs")
        self.runtime = os.path.join(self.root, "runtime")
        for path in (self.repo, self.home, self.stubs, self.runtime):
            os.makedirs(path, mode=0o700)
        for name in ("icloudctl", "icloud_status.py"):
            shutil.copy(os.path.join(HERE, name), os.path.join(self.repo, name))
        os.chmod(os.path.join(self.repo, "icloudctl"), 0o755)
        python = os.path.join(self.repo, ".venv", "bin", "python")
        os.makedirs(os.path.dirname(python))
        self.write(python, "#!/bin/sh\nexec %s \"$@\"\n" % sys.executable, executable=True)
        self.write(os.path.join(self.stubs, "systemctl"), SYSTEMCTL_STUB, executable=True)
        for name in ("journalctl", "loginctl", "busctl", "fusermount", "mountpoint"):
            self.write(os.path.join(self.stubs, name), "#!/bin/sh\nexit 0\n", executable=True)
        self.events = os.path.join(self.root, "events.log")
        self.unit_file = os.path.join(self.root, "unit.txt")
        self.status_dir = os.path.join(self.runtime, "icloud-linux")
        self.status = os.path.join(self.status_dir, "status.json")
        self.env = {
            "HOME": self.home,
            "PATH": self.stubs + os.pathsep + os.environ.get("PATH", os.defpath),
            "XDG_RUNTIME_DIR": self.runtime,
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
            "LC_ALL": "C.UTF-8",
            "FAKE_EVENTS": self.events,
            "FAKE_UNIT_PROPERTIES": self.unit_file,
        }

    def write(self, path, text, executable=False, mode=None):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        if executable:
            os.chmod(path, 0o755)
        if mode is not None:
            os.chmod(path, mode)

    def run_icloudctl(self, *args):
        return subprocess.run(
            [os.path.join(self.repo, "icloudctl"), *args], env=self.env, cwd=self.root,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            universal_newlines=True, timeout=60,
        )

    def write_status(self, pid=4242, mode=0o600, **changes):
        os.makedirs(self.status_dir, mode=0o700, exist_ok=True)
        data = {
            "schema_version": 1, "pid": pid, "heartbeat_mono": time.monotonic(), "phase": "running",
            "auth": {"state": "ok"}, "crawl": {"last": {"completed_at": time.time() - 240, "complete": True}},
        }
        data.update(changes)
        self.write(self.status, json.dumps(data), mode=mode)
        self.write(self.unit_file, "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\n"
                   "MainPID=%d\nNRestarts=0\nExecMainStatus=0\nActiveEnterTimestampMonotonic=1\n" % pid)

    def test_status_prints_the_summary_then_systemctl_and_keeps_its_exit_code(self):
        self.write_status()
        result = self.run_icloudctl("status")
        lines = result.stdout.splitlines()
        self.assertEqual(lines[:2], ["iCloud Drive: iCloud Drive is up to date",
                                     "  Signed in \u00b7 last checked 4 min ago"], result.stdout)
        self.assertIn("fake systemctl status output", result.stdout)
        self.assertEqual(result.returncode, 3)
        events = read_text(self.events)
        self.assertIn("systemctl --user show icloud.service -p LoadState,ActiveState,SubState", events)
        self.assertIn("systemctl --user --no-pager status icloud.service", events)

    def test_status_without_a_status_file(self):
        self.write_status()
        os.unlink(self.status)
        result = self.run_icloudctl("status")
        self.assertTrue(result.stdout.startswith("iCloud Drive: iCloud Drive is running\n"), result.stdout)

    def test_status_without_systemd_or_a_status_file(self):
        self.env["FAKE_SHOW_FAILS"] = "1"
        result = self.run_icloudctl("status")
        lines = result.stdout.splitlines()
        self.assertEqual(lines[:2], ["iCloud Drive: iCloud Drive status unavailable",
                                     "  Couldn't ask systemd and no status file was found."], result.stdout)
        self.assertNotIn("status_file", result.stdout)

    def test_status_while_reauth_runs(self):
        self.write_status()
        # A live process that looks like 'bash .../icloudctl reauth'.
        script = os.path.join(self.root, "icloudctl")
        self.write(script, "import time\ntime.sleep(60)\n")
        proc = subprocess.Popen([sys.executable, script, "reauth"], stdin=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        pid_file = os.path.join(self.status_dir, "reauth.pid")
        self.write(pid_file, "%d\n" % proc.pid)
        result = self.run_icloudctl("status")
        self.assertTrue(result.stdout.startswith("iCloud Drive: Signing in"), result.stdout)
        # The same pid file naming a process that isn't icloudctl is left over.
        self.write(pid_file, "%d\n" % os.getpid())
        result = self.run_icloudctl("status")
        self.assertTrue(result.stdout.startswith("iCloud Drive: iCloud Drive is up to date"), result.stdout)

    def test_doctor_reports_the_status_file(self):
        result = self.run_icloudctl("doctor")
        self.assertIn("NOTE: no status file at %s" % self.status, result.stdout)
        self.write_status()
        result = self.run_icloudctl("doctor")
        self.assertRegex(result.stdout, r"OK: status file \(updated \d+s ago, mode 600, yours\): ")
        os.chmod(self.status, 0o644)
        self.assertIn("WARN: status file has mode 644, expected 600", self.run_icloudctl("doctor").stdout)

    def test_uninstall_purge_removes_the_runtime_directory(self):
        self.write_status()
        os.makedirs(os.path.join(self.home, ".config", "systemd", "user"))
        result = self.run_icloudctl("uninstall", "--purge")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(os.path.exists(self.status_dir))
        self.assertTrue(os.path.isdir(self.runtime))

    def test_uninstall_without_purge_keeps_it(self):
        self.write_status()
        self.run_icloudctl("uninstall")
        self.assertTrue(os.path.exists(self.status))

    def test_reauth_holds_a_pid_file_while_it_runs(self):
        # The fake venv python runs the fake auth.py, which records the pid file.
        python = os.path.join(self.repo, ".venv", "bin", "python")
        self.write(python, "#!/bin/sh\nexec /bin/sh \"$@\"\n", executable=True)
        self.write(os.path.join(self.repo, "auth.py"),
                   'cat "$XDG_RUNTIME_DIR/icloud-linux/reauth.pid" >> "$FAKE_EVENTS"\n'
                   'stat -c "mode %a" "$XDG_RUNTIME_DIR/icloud-linux" >> "$FAKE_EVENTS"\n')
        config = os.path.join(self.home, ".config", "icloud-linux", "config.yaml")
        os.makedirs(os.path.dirname(config))
        self.write(config, "# unused\n")
        result = self.run_icloudctl("reauth")
        self.assertEqual(result.returncode, 0, result.stdout)
        lines = read_text(self.events).splitlines()
        pid_lines = [line for line in lines if line.isdigit()]
        self.assertEqual(len(pid_lines), 1, lines)
        self.assertIn("mode 700", lines)
        self.assertFalse(os.path.exists(os.path.join(self.status_dir, "reauth.pid")))


if __name__ == "__main__":
    unittest.main()
