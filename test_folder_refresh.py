"""Batched crawl requests, and re-listing folders when they are opened."""
import io
import os
import threading
import time
from unittest.mock import Mock, patch

import requests

import driver
import test_crawl_safety
from test_stale_crawl import meta

ROOT = driver.ROOT_DRIVEWSID


class FakeDrive:
    """Answers retrieveItemDetailsInFolders from {folder id: [items]}."""

    service_root = "https://drive.invalid"
    params = {}

    def __init__(self, folders):
        self.folders = folders
        self.parents = {}
        self.unknown = {"status": "ERROR"}
        self.requests = []
        self.fail = lambda ids: None
        self.session = self

    @property
    def root(self):
        return driver.DriveNode(self, {"drivewsid": ROOT})

    def post(self, _url, json, **_kwargs):
        ids = [item["drivewsid"] for item in json]
        self.requests.append(ids)
        self.fail(ids)
        response = requests.Response()
        response.status_code = 200
        response.json = lambda: [
            {"drivewsid": i, "status": "OK", "items": [dict(item) for item in self.folders[i]],
             "parentId": self.parents.get(i, "parent")}
            if i in self.folders else dict(self.unknown) for i in ids
        ]
        return response

    def _raise_if_error(self, _response):
        pass

    def get_node_data(self, drivewsid, _share_id=None):
        return self.post("", json=[{"drivewsid": drivewsid}]).json()[0]


def item(remote_id, name, kind="FILE", size=3, etag="etag-1"):
    return {
        "drivewsid": remote_id, "docwsid": remote_id, "name": name, "type": kind,
        "size": size, "etag": etag, "zone": "zone", "dateModified": "2026-01-01T00:00:00Z",
    }


class FolderTestCase(test_crawl_safety.EngineTestCase):
    def use_drive(self, folders):
        self.drive = self.api.drive = FakeDrive(folders)
        self.engine.known_drive = None  # The engine keeps the last one it got.
        return self.drive

    def paths(self):
        return [entry["path"] for entry in self.state.list_entries()]


class BatchedCrawlTests(FolderTestCase):
    def wide_drive(self, count=60):
        folders = {ROOT: [item(f"d{n}", f"dir{n:02}", "FOLDER") for n in range(count)]}
        for n in range(count):
            folders[f"d{n}"] = [item(f"f{n}", "file.txt")]
        return self.use_drive(folders)

    def test_lists_many_folders_with_few_requests(self):
        drive = self.wide_drive()
        result = {}
        snapshot = self.engine._crawl_remote_snapshot(result=result)
        self.assertEqual(len(snapshot), 120)
        self.assertEqual(snapshot["f7"]["path"], "/dir07/file.txt")
        self.assertEqual((result["complete"], result["folders"]), (True, 61))
        self.assertEqual(sorted(map(len, drive.requests)), [1, 10, 25, 25])

    def test_failed_batch_is_listed_one_folder_at_a_time(self):
        drive = self.wide_drive()

        def fail(ids):
            if len(ids) > 1:
                raise requests.exceptions.ConnectionError("too much")
        drive.fail = fail
        result = {}
        snapshot = self.engine._crawl_remote_snapshot(result=result)
        self.assertEqual((len(snapshot), result["complete"]), (120, True))

    def test_throttled_batch_is_repeated_after_a_pause(self):
        drive = self.wide_drive(20)
        self.engine.THROTTLED_RETRY_SECONDS = 0.05
        refused = []

        def fail(ids):
            if len(ids) > 1 and not refused:
                refused.append(time.monotonic())
                raise driver.PyiCloudAPIResponseException("THROTTLED", 503)
        drive.fail = fail
        self.assertEqual(len(self.engine._crawl_remote_snapshot()), 40)
        self.assertEqual(list(map(len, drive.requests)), [1, 20, 20])

    def throttle(self, drive):
        self.engine.THROTTLED_RETRY_SECONDS = self.engine.THROTTLED_CRAWL_PAUSE_SECONDS = 0.01

        def fail(ids):
            if len(ids) > 1:
                raise driver.PyiCloudAPIResponseException("THROTTLED", 503)
        drive.fail = fail

    def test_crawl_gives_up_while_icloud_keeps_throttling(self):
        drive = self.wide_drive()
        self.throttle(drive)
        self.engine.has_persistent_cache = lambda: True
        for factor in (2, 4, 4):
            self.assertFalse(self.engine._run_remote_refresh("scheduled"))
            self.assertEqual(self.engine.refresh_interval_factor, factor)
        # The root by itself, then batches only: no folder was asked for alone.
        self.assertEqual([ids for ids in drive.requests if len(ids) == 1], [[ROOT]] * 3)
        drive.fail = lambda ids: None
        self.assertTrue(self.engine._run_remote_refresh("scheduled"))
        self.assertEqual(self.engine.refresh_interval_factor, 1)

    def test_throttled_first_crawl_keeps_going(self):
        self.throttle(self.wide_drive())
        self.engine.has_persistent_cache = lambda: False
        self.assertEqual(len(self.engine._crawl_remote_snapshot()), 120)

    def test_one_batch_at_a_time_after_throttling(self):
        drive = self.wide_drive(210)
        self.engine.THROTTLED_RETRY_SECONDS = self.engine.THROTTLED_CRAWL_PAUSE_SECONDS = 0.01
        refusals, running, most = [], [], []

        def fail(ids):
            if len(ids) == 1:
                return
            if len(refusals) < 8:
                refusals.append(1)
                raise driver.PyiCloudAPIResponseException("THROTTLED", 503)
            running.append(1)
            most.append(len(running))
            time.sleep(0.02)
            running.pop()
        drive.fail = fail
        result = {}
        self.assertEqual(len(self.engine._crawl_remote_snapshot(result=result)), 420)
        self.assertEqual((result["complete"], max(most)), (True, 1))

    def test_folder_missing_from_a_batch_makes_the_crawl_incomplete(self):
        drive = self.wide_drive()
        del drive.folders["d3"]
        result = {}
        self.engine._crawl_remote_snapshot(result=result)
        self.assertEqual((result["complete"], result["folders_failed"]), (False, 1))

    def test_stops_while_waiting_for_a_batch(self):
        drive = self.wide_drive()

        def fail(ids):
            if len(ids) > 1:
                self.engine.stop_event.set()
                time.sleep(1)
        drive.fail = fail
        with self.assertRaises(driver.CrawlAborted):
            self.engine._crawl_remote_snapshot()


class DriveObjectTests(FolderTestCase):
    """Reading pyicloud's api.drive sends requests, so the engine must rarely do it."""

    def setUp(self):
        super().setUp()
        self.reads = reads = []
        drive = FakeDrive({ROOT: [item(f"d{n}", f"dir{n}", "FOLDER") for n in range(60)]})
        drive.folders.update({f"d{n}": [item(f"f{n}", "a.txt"), item(f"g{n}", "b.txt")] for n in range(60)})

        class Api:
            @property
            def drive(self):
                reads.append(1)
                return drive
        self.engine.api = Api()
        self.remote = drive

    def test_crawl_and_folder_checks_read_it_once(self):
        self.assertEqual(len(self.engine._crawl_remote_snapshot()), 180)
        self.engine._refresh_folders(["/"])
        self.engine._refresh_folders(["/dir1", "/dir2"])
        self.assertEqual(len(self.reads), 1)

    def test_renewed_after_a_while_and_when_the_session_was_refused(self):
        self.assertIs(self.engine.drive, self.remote)
        self.engine.drive_renew_at -= self.engine.DRIVE_RENEW_SECONDS
        self.assertIs(self.engine.drive, self.remote)
        self.assertEqual(len(self.reads), 2)
        self.engine._note_api_error(driver.PyiCloudAPIResponseException("Missing X-APPLE-WEBAUTH-TOKEN cookie", 421), "test")
        self.assertIs(self.engine.drive, self.remote)
        self.assertEqual(len(self.reads), 3)

    def use_api(self, answer):
        """Have the next check of the session, due now, run *answer*()."""
        self.assertIs(self.engine.drive, self.remote)
        self.engine.api = type("Api", (), {"drive": property(lambda _self: answer())})()
        self.engine.drive_renew_at = 0

    def test_one_check_without_an_answer_does_not_stop_the_others(self):
        asked, answered = threading.Event(), threading.Event()

        def hang():
            asked.set()
            answered.wait(10)
            return self.remote

        self.use_api(hang)
        got = []
        threads = [threading.Thread(target=lambda: got.append(self.engine.drive), daemon=True) for _ in range(3)]
        try:
            threads[0].start()
            self.assertTrue(asked.wait(5))
            for thread in threads[1:]:
                thread.start()
            for thread in threads[1:]:
                thread.join(2)
            self.assertEqual(got, [self.remote] * 2)
        finally:
            answered.set()
            for thread in threads:
                thread.join(5)
        self.assertEqual(got, [self.remote] * 3)

    def test_failed_check_is_not_repeated_by_every_request(self):
        failures = []

        def fail():
            failures.append(1)
            raise requests.exceptions.ConnectionError("no answer")

        self.use_api(fail)
        self.assertIs(self.engine.drive, self.remote)
        self.assertIs(self.engine.drive, self.remote)
        self.assertEqual(len(failures), 1)
        self.engine.drive_renew_at -= self.engine.DRIVE_RETRY_SECONDS
        self.assertIs(self.engine.drive, self.remote)
        self.assertEqual(len(failures), 2)

    def test_refused_session_is_reported(self):
        def refuse():
            raise driver.PyiCloudAPIResponseException("Missing X-APPLE-WEBAUTH-TOKEN cookie", 421)

        self.use_api(refuse)
        with self.assertRaises(driver.PyiCloudAPIResponseException):
            self.engine.drive


class FolderRefreshTests(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.engine.revalidate_on_open = True
        self.add_local_entry("/dir", "folder", "dir-id")

    def list_dir(self, *items):
        return self.use_drive({"dir-id": list(items)})

    def test_adds_changes_renames_and_removes(self):
        self.add_local_entry("/dir/changed.md", "file", "c")
        self.add_local_entry("/dir/old-name.md", "file", "r")
        self.add_local_entry("/dir/gone.md", "file", "g")
        self.list_dir(item("c", "changed.md", etag="etag-2"), item("r", "new-name.md"), item("n", "new.md"))
        self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), ["/dir", "/dir/changed.md", "/dir/new-name.md", "/dir/new.md"])
        self.assertEqual(self.state.get_entry("/dir/changed.md")["remote_etag"], "etag-2")
        self.assertFalse(self.mirror.exists("/dir/gone.md"))

    def test_unchanged_items_are_not_written_again(self):
        self.add_local_entry("/dir/sub", "folder", "s")
        listing = [item("a", "a.md"), item("s", "sub", "FOLDER")]
        del listing[1]["dateModified"]  # As iCloud does for folders.
        self.list_dir(*listing)
        self.engine._refresh_folders(["/dir"])
        self.engine._schedule_download.reset_mock()
        before = self.state.list_entries()
        self.state.upsert_entry = Mock(wraps=self.state.upsert_entry)
        later = patch.object(driver.time, "time", return_value=time.time() + 60)
        later.start()
        self.addCleanup(later.stop)
        self.engine._refresh_folders(["/dir"])
        self.state.upsert_entry.assert_not_called()
        self.assertEqual(self.state.list_entries(), before)
        self.engine._schedule_download.assert_called_once_with("/dir/a.md")
        self.list_dir(item("a", "a.md", etag="etag-2"), listing[1])
        self.engine._refresh_folders(["/dir"])
        self.state.upsert_entry.assert_called_once()

    def test_file_delivered_in_another_size_is_downloaded_once_per_version(self):
        self.list_dir(item("a", "book.epub", size=100))
        self.engine._refresh_folders(["/dir"])
        response = requests.Response()
        response.status_code = 200
        response.raw = io.BytesIO(b"zipped")
        with patch.object(driver.DriveNode, "open", return_value=response):
            self.engine.ensure_local_file("/dir/book.epub")
        self.engine._schedule_download.reset_mock()
        for _ in range(2):
            self.engine._refresh_folders(["/dir"])
        self.engine._schedule_download.assert_not_called()
        self.assertEqual(self.mirror.read("/dir/book.epub", 100, 0), b"zipped")
        self.list_dir(item("a", "book.epub", size=100, etag="etag-2"))
        self.engine._refresh_folders(["/dir"])
        self.engine._schedule_download.assert_called_once_with("/dir/book.epub")

    def test_keeps_local_changes_and_missing_folders(self):
        self.add_local_entry("/dir/edited.md", "file", "e", dirty=True)
        self.add_local_entry("/dir/local.md", "file", None, dirty=True)
        self.add_local_entry("/dir/sub", "folder", "s")
        self.add_local_entry("/dir/sub/a.md", "file", "a")
        before = self.paths()
        self.list_dir()
        self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), before)

    def test_folder_deleted_on_icloud_is_removed_when_opened(self):
        self.add_local_entry("/dir/a.md", "file", "a")
        self.add_local_entry("/dir-2", "folder", "other")
        self.list_dir().parents["dir-id"] = "TRASH_ROOT"
        with self.assertLogs(self.logger, "INFO") as logs:
            self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), ["/dir-2"])
        self.assertFalse(self.mirror.exists("/dir"))
        self.assertIn("folder-refreshed", " ".join(self.messages(logs)))

    def test_unknown_folder_is_removed_only_if_its_parent_lacks_it_too(self):
        drive = self.use_drive({ROOT: [item("dir-id", "dir", "FOLDER")]})
        drive.unknown = {"status": "ID_INVALID", "items": [], "numberOfItems": 0}
        self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), ["/dir"])
        self.state.upsert_entry = Mock(wraps=self.state.upsert_entry)
        drive.folders[ROOT] = []
        self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), [])

    def test_opening_the_parent_removes_deleted_folders_and_keeps_moved_ones(self):
        for name in ("trashed", "moved"):
            self.add_local_entry("/dir/" + name, "folder", name)
            self.add_local_entry("/dir/%s/a.md" % name, "file", name + "-a")
        drive = self.use_drive({"dir-id": [], "trashed": [], "moved": [item("moved-a", "a.md")]})
        drive.parents["trashed"] = "TRASH_ROOT"
        self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), ["/dir", "/dir/moved", "/dir/moved/a.md"])
        self.assertEqual(len(drive.requests), 2)

    def test_deleted_folder_with_unsent_changes_is_kept(self):
        self.add_local_entry("/dir/sub", "folder", "s")
        self.add_local_entry("/dir/sub/edited.md", "file", "e", dirty=True)
        self.list_dir().parents["dir-id"] = "TRASH_ROOT"
        self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), ["/dir", "/dir/sub", "/dir/sub/edited.md"])
        self.state.mark_clean("/dir/sub/edited.md")
        with self.engine._syncing("/dir/sub/edited.md"):
            self.engine._refresh_folders(["/dir"])
        self.assertEqual(len(self.paths()), 3)

    def test_older_crawl_does_not_bring_a_deleted_folder_back(self):
        started = int(time.time())
        crawled = {
            "dir-id": dict(meta("/dir", "dir-id", "folder", 0), listed_at=time.time()),
            "a": dict(meta("/dir/a.md", "a"), listed_at=time.time()),
        }
        time.sleep(0.01)
        self.list_dir().parents["dir-id"] = "TRASH_ROOT"
        self.engine._refresh_folders(["/dir"])
        self.engine._apply_remote_snapshot(crawled, crawl_started_at=started, crawl={"complete": True})
        self.assertEqual(self.paths(), [])

    def test_root_is_never_removed(self):
        self.use_drive({ROOT: [item("dir-id", "dir", "FOLDER")]}).parents[ROOT] = "TRASH_ROOT"
        self.engine._refresh_folders(["/"])
        self.assertEqual(self.paths(), ["/dir"])

    def test_folder_icloud_did_not_list_is_left_alone(self):
        self.add_local_entry("/dir/a.md", "file", "a")
        self.use_drive({})
        self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), ["/dir", "/dir/a.md"])

    def test_folder_renamed_during_the_request_is_left_alone(self):
        drive = self.list_dir(item("n", "new.md"))
        drive.fail = lambda ids: self.state.rename_tree("/dir", "/renamed")
        self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), ["/renamed"])

    def test_upload_in_progress_makes_no_conflict_copy(self):
        self.add_local_entry("/dir/a.md", "file", "old", dirty=True)
        self.list_dir(item("new", "a.md", etag="etag-2"))
        with self.engine._syncing("/dir/a.md"):
            self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), ["/dir", "/dir/a.md"])
        self.assertEqual(self.state.get_entry("/dir/a.md")["remote_drivewsid"], "old")

    def test_file_uploaded_during_the_request_is_kept(self):
        self.add_local_entry("/dir/a.md", "file", "old", dirty=True)
        self.engine._node_from_entry = Mock(side_effect=self.engine._node_from_entry)
        drive = self.list_dir(item("old", "a.md"))

        def upload(_ids):
            drive.fail = lambda ids: None
            self.engine._retire_remote_id("old")
            self.state.mark_clean("/dir/a.md", meta("/dir/a.md", "new", etag="etag-2"))
        drive.fail = upload
        self.engine._refresh_folders(["/dir"])
        entry = self.state.get_entry("/dir/a.md")
        self.assertEqual((entry["remote_drivewsid"], entry["hydrated"]), ("new", True))

    def crawl_around(self, refresh_items, *crawled):
        """Apply a crawl that listed *crawled* before a refresh found *refresh_items*."""
        started = int(time.time())
        for listed in crawled:
            listed["listed_at"] = time.time()
        time.sleep(0.01)
        self.list_dir(*refresh_items)
        self.engine._refresh_folders(["/dir"])
        snapshot = {entry["remote_drivewsid"]: entry for entry in crawled}
        snapshot["dir-id"] = meta("/dir", "dir-id", "folder", 0)
        self.engine._apply_remote_snapshot(snapshot, crawl_started_at=started, crawl={"complete": True})

    def test_older_crawl_does_not_undo_a_refresh(self):
        self.add_local_entry("/dir/changed.md", "file", "c")
        self.add_local_entry("/dir/gone.md", "file", "g")
        self.crawl_around(
            [item("c", "changed.md", etag="etag-2"), item("n", "new.md")],
            meta("/dir/changed.md", "c"), meta("/dir/gone.md", "g"),
        )
        self.assertEqual(self.paths(), ["/dir", "/dir/changed.md", "/dir/new.md"])
        self.assertEqual(self.state.get_entry("/dir/changed.md")["remote_etag"], "etag-2")

    def test_older_crawl_still_adds_inside_a_refreshed_folder(self):
        self.add_local_entry("/dir/sub", "folder", "s")
        self.crawl_around(
            [item("s", "sub", "FOLDER")], meta("/dir/sub", "s", "folder", 0), meta("/dir/sub/new.md", "n"),
        )
        self.assertIn("/dir/sub/new.md", self.paths())

    def test_crawl_after_a_refresh_is_applied(self):
        self.add_local_entry("/dir/moved.md", "file", "m")
        self.list_dir()
        self.engine._refresh_folders(["/dir"])
        self.assertEqual(self.paths(), ["/dir"])
        started = int(time.time())
        time.sleep(0.01)
        moved = dict(meta("/moved.md", "m"), listed_at=time.time())
        self.engine._apply_remote_snapshot(
            {"dir-id": meta("/dir", "dir-id", "folder", 0), "m": moved},
            crawl_started_at=started, crawl={"complete": True},
        )
        self.assertEqual(self.paths(), ["/dir", "/moved.md"])


class OpenedFolderTests(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.engine.revalidate_on_open = True

    def take(self):
        """What the two folder threads would check now."""
        return self.engine._take_opened_folders() or self.engine._take_active_folders()

    def test_opened_folder_is_due_once_then_again_while_active(self):
        self.engine.note_folder_opened("/a")
        self.assertEqual(self.take(), ["/a"])
        self.engine.note_folder_opened("/a")
        self.assertEqual(self.take(), [])
        self.engine.folder_listed_at["/a"] -= self.engine.ACTIVE_FOLDER_INTERVAL_SECONDS + 1
        self.assertEqual(self.take(), ["/a"])
        self.engine.folder_listed_at.clear()
        self.engine.active_folders["/a"] -= self.engine.ACTIVE_FOLDER_SECONDS + 1
        self.assertEqual(self.take(), [])

    def test_opened_folder_is_not_held_up_by_a_check_of_active_ones(self):
        self.engine.ACTIVE_FOLDER_POLL_SECONDS = 0.05
        fs = self.start({ROOT: [item("n", "new.md"), item("d1", "one", "FOLDER"), item("d2", "two", "FOLDER")],
                         "d1": [], "d2": []})
        for path in ("/", "/one", "/two"):
            self.names(fs, path)
        slow = []

        def fail(ids):
            if len(ids) > 1:
                slow.append(ids)
                time.sleep(2)
        self.drive.fail = fail
        with self.engine.folders_lock:
            self.engine.folder_listed_at.clear()
        deadline = time.monotonic() + 5
        while not slow and time.monotonic() < deadline:
            time.sleep(0.01)
        self.drive.folders["d1"].append(item("m", "more.md"))
        names, took = self.names(fs, "/one")
        self.assertEqual((names, len(slow)), (["more.md"], 1))
        self.assertLess(took, 0.8)

    def test_walking_the_whole_drive_is_bounded(self):
        for n in range(1000):
            self.engine.note_folder_opened(f"/{n}")
        taken = 0
        while True:
            paths = self.take()
            if not paths:
                break
            self.assertLessEqual(len(paths), self.engine.FOLDERS_PER_REQUEST)
            taken += len(paths)
            self.engine.folder_listed_at.update(dict.fromkeys(paths, time.monotonic()))
        self.assertLessEqual(taken, self.engine.OPENED_FOLDER_LIMIT + self.engine.ACTIVE_FOLDER_LIMIT)

    def test_check_is_reported_for_opened_folders_only(self):
        self.engine.note_folder_opened("/a")
        self.engine.note_folder_opened("/b")
        self.take()
        check = self.engine.folder_check
        self.assertEqual((check["path"], check["count"], check["state"]), ("/b", 2, "checking"))
        self.engine._end_folder_check("checked")
        self.assertEqual(self.engine.folder_check["state"], "checked")
        self.engine.folder_listed_at.clear()
        self.assertEqual(len(self.take()), 2)  # Still active: checked again, quietly.
        self.assertEqual(self.engine.folder_check["state"], "checked")

    def test_ignored_when_not_wanted(self):
        self.engine.sync_paths = ["/wanted"]
        self.engine.note_folder_opened("/other")
        self.engine.note_folder_opened("/.Trash-1000")
        self.engine.auth_expired_since = 1
        self.engine.note_folder_opened("/wanted")
        self.engine.auth_expired_since = None
        self.engine.revalidate_on_open = False
        self.engine.note_folder_opened("/wanted")
        self.engine.revalidate_on_open, self.engine.auto_sync = True, False
        self.engine.note_folder_opened("/wanted")
        self.assertEqual(self.take(), [])

    def start(self, folders):
        self.use_drive(folders)
        self.engine.remote_refresh_interval_seconds = 3600
        self.engine.has_persistent_cache = lambda: False
        self.engine._start_background_threads()
        fs = driver.ICloudFS.__new__(driver.ICloudFS)
        fs.mirror, fs.sync_engine, fs.logger = self.mirror, self.engine, self.logger
        fs._log_file_op = Mock()
        return fs

    def names(self, fs, path="/"):
        started = time.monotonic()
        names = [entry.name for entry in fs.readdir(path, 0)][2:]
        return names, time.monotonic() - started

    def test_opening_a_folder_shows_what_is_on_icloud_now(self):
        fs = self.start({ROOT: [item("n", "new.md")]})
        self.assertEqual(self.names(fs)[0], ["new.md"])
        self.drive.folders[ROOT].append(item("m", "more.md"))
        self.engine.folder_listed_at["/"] -= self.engine.FOLDER_FRESH_SECONDS
        self.assertEqual(self.names(fs)[0], ["more.md", "new.md"])

    def test_slow_check_doesnt_hold_up_folders(self):
        self.engine.FOLDER_WAIT_SECONDS = 0.3
        self.engine.FOLDER_QUICK_SECONDS = 0.5
        fs = self.start({ROOT: [item("n", "new.md")]})
        self.drive.fail = lambda ids: time.sleep(1)
        names, took = self.names(fs)
        self.assertEqual(names, [])
        self.assertLess(took, 0.8)
        self.assertLess(self.names(fs)[1], 0.2)  # Not again so soon.
        deadline = time.monotonic() + 5
        while not self.paths() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.paths(), ["/new.md"])  # It still arrived.

    def test_opens_wait_again_after_a_check_that_was_only_just_too_slow(self):
        self.engine.FOLDER_WAIT_SECONDS = 0.3
        fs = self.start({ROOT: []})
        self.drive.fail = lambda ids: time.sleep(0.5)
        self.assertEqual(self.names(fs)[0], [])
        self.assertGreater(self.engine.folder_no_wait_until, 0)
        deadline = time.monotonic() + 5
        while self.engine.folders_checking and time.monotonic() < deadline:
            time.sleep(0.02)
        self.drive.fail = lambda ids: None
        self.drive.folders[ROOT].append(item("n", "new.md"))
        self.engine.folder_listed_at.clear()
        self.assertEqual(self.names(fs)[0], ["new.md"])

    def test_walking_many_folders_waits_for_the_first_few_only(self):
        self.engine.FOLDER_WAIT_SECONDS = 0.05
        self.engine.FOLDER_SLOW_SECONDS = 0
        for n in range(50):
            self.engine.note_folder_opened(f"/{n}")
        started = time.monotonic()
        for n in range(50):
            self.engine.wait_for_folder_check(f"/{n}")
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(len(self.engine.folder_waits), self.engine.FOLDER_WAITS_LIMIT)

    def test_failed_check_ends_the_wait_and_throttling_pauses_checks(self):
        self.engine.THROTTLED_RETRY_SECONDS = 0.01
        fs = self.start({ROOT: []})

        def fail(ids):
            raise driver.PyiCloudAPIResponseException("THROTTLED", 503)
        self.drive.fail = fail
        self.assertLess(self.names(fs)[1], 0.8)
        asked = len(self.drive.requests)
        self.engine.folder_listed_at.clear()
        self.assertLess(self.names(fs)[1], 0.1)
        self.assertEqual((self.take(), len(self.drive.requests)), ([], asked))
        self.engine.folder_checks_paused_until = 0
        self.drive.fail = lambda ids: None
        self.names(fs)
        self.assertGreater(len(self.drive.requests), asked)

    def test_opening_the_root_lists_it_in_the_background(self):
        self.use_drive({ROOT: [item("n", "new.md")]})
        self.engine.remote_refresh_interval_seconds = 3600
        self.engine.has_persistent_cache = lambda: False
        self.engine._start_background_threads()
        fs = driver.ICloudFS.__new__(driver.ICloudFS)
        fs.mirror, fs.sync_engine, fs.logger = self.mirror, self.engine, self.logger
        fs._log_file_op = Mock()
        list(fs.readdir("/", 0))
        deadline = time.monotonic() + 5
        while not self.paths() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.paths(), ["/new.md"])
        while self.engine.folder_check["state"] == "checking" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual((self.engine.folder_check["path"], self.engine.folder_check["state"]), ("/", "checked"))
        self.assertTrue(os.path.exists(self.mirror.local_path("/new.md")))
