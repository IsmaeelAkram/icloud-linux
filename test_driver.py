import errno
import io
import requests
import errno
import os
import stat
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import ANY, Mock

from driver import ICloudFS, ICloudSyncEngine, LocalMirror, SyncState, is_desktop_trash_path, path_allowed
from pyicloud.exceptions import PyiCloudAPIResponseException, PyiCloudFailedLoginException


class NoUnboundedReadStream(io.BytesIO):
    def read(self, size=-1):
        if size is None or size < 0:
            raise AssertionError("stream was read without a chunk size")
        return super().read(size)


class DriverStateTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_mirror_read_write_truncate(self):
        self.mirror.create_file("/docs/a.txt")
        self.mirror.write("/docs/a.txt", b"hello", 0)
        self.assertEqual(self.mirror.read("/docs/a.txt", 5, 0), b"hello")

        self.mirror.truncate("/docs/a.txt", 2)
        self.assertEqual(self.mirror.read("/docs/a.txt", 10, 0), b"he")

    def test_ensure_dir_replaces_file_placeholder(self):
        self.mirror.create_file("/Obsidian")

        self.mirror.ensure_dir("/Obsidian")

        self.assertTrue(self.mirror.is_dir("/Obsidian"))

    def test_rename_tree_preserves_old_synced_paths_for_local_rename(self):
        self.state.upsert_entry(
            {
                "path": "/docs",
                "type": "folder",
                "parent_path": "/",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs",
            }
        )
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )

        self.state.rename_tree("/docs", "/archive", root_dirty=True)

        folder = self.state.get_entry("/archive")
        child = self.state.get_entry("/archive/a.txt")
        self.assertEqual(folder["synced_path"], "/docs")
        self.assertEqual(child["synced_path"], "/docs/a.txt")
        self.assertEqual(folder["dirty"], 1)
        self.assertEqual(child["dirty"], 0)

    def test_rename_tree_updates_synced_paths_for_remote_rename(self):
        self.state.upsert_entry(
            {
                "path": "/docs",
                "type": "folder",
                "parent_path": "/",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs",
            }
        )
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )

        self.state.rename_tree("/docs", "/remote-docs", root_dirty=False, update_synced=True)

        folder = self.state.get_entry("/remote-docs")
        child = self.state.get_entry("/remote-docs/a.txt")
        self.assertEqual(folder["synced_path"], "/remote-docs")
        self.assertEqual(child["synced_path"], "/remote-docs/a.txt")

    def test_detach_subtree_as_conflict_clears_remote_identity(self):
        self.state.upsert_entry(
            {
                "path": "/docs",
                "type": "folder",
                "parent_path": "/",
                "remote_drivewsid": "folder-1",
                "hydrated": True,
                "dirty": True,
                "tombstone": False,
                "synced_path": "/docs",
            }
        )
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "remote_docwsid": "doc-1",
                "remote_etag": "etag-1",
                "remote_zone": "zone",
                "hydrated": True,
                "dirty": True,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )

        self.state.detach_subtree_as_conflict("/docs", "/docs.local-conflict-123")

        folder = self.state.get_entry("/docs.local-conflict-123")
        child = self.state.get_entry("/docs.local-conflict-123/a.txt")
        self.assertIsNone(folder["remote_drivewsid"])
        self.assertIsNone(child["remote_docwsid"])
        self.assertEqual(folder["dirty"], 1)
        self.assertEqual(child["dirty"], 1)

    def test_reconcile_persistent_cache_keeps_placeholder_unhydrated(self):
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "size": 128,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )
        self.mirror.ensure_dir("/docs")
        self.mirror.materialize_placeholder("/docs/a.txt", 128, 123)

        api = Mock()
        api.drive.root = Mock()
        engine = ICloudSyncEngine(api, self.mirror, self.state, Mock())
        engine._reconcile_persistent_cache()

        entry = self.state.get_entry("/docs/a.txt")
        self.assertEqual(entry["hydrated"], 0)

    def test_reconcile_persistent_cache_replaces_app_library_placeholder(self):
        self.state.upsert_entry(
            {
                "path": "/Obsidian",
                "type": "app_library",
                "parent_path": "/",
                "remote_drivewsid": "folder-1",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/Obsidian",
            }
        )
        self.mirror.create_file("/Obsidian")

        api = Mock()
        api.drive.root = Mock()
        engine = ICloudSyncEngine(api, self.mirror, self.state, Mock())

        engine._reconcile_persistent_cache()

        self.assertTrue(self.mirror.is_dir("/Obsidian"))

    def test_remote_shareid_round_trips_through_state(self):
        self.state.upsert_entry(
            {
                "path": "/shared/a.txt",
                "type": "file",
                "parent_path": "/shared",
                "remote_drivewsid": "file-1",
                "remote_docwsid": "doc-1",
                "remote_etag": "etag-1",
                "remote_zone": "zone-1",
                "remote_shareid": {"share-zone": "abc"},
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/shared/a.txt",
            }
        )

        entry = self.state.get_entry("/shared/a.txt")

        self.assertEqual(entry["remote_shareid"], {"share-zone": "abc"})

    def test_existing_state_db_is_migrated_for_remote_shareid(self):
        legacy_db = os.path.join(self.root, "legacy.sqlite3")
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            """
            CREATE TABLE entries (
                path TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                parent_path TEXT NOT NULL,
                remote_drivewsid TEXT,
                remote_docwsid TEXT,
                remote_etag TEXT,
                remote_zone TEXT,
                size INTEGER NOT NULL DEFAULT 0,
                mtime INTEGER NOT NULL DEFAULT 0,
                hydrated INTEGER NOT NULL DEFAULT 0,
                dirty INTEGER NOT NULL DEFAULT 0,
                tombstone INTEGER NOT NULL DEFAULT 0,
                local_sha256 TEXT,
                last_synced_at INTEGER,
                synced_path TEXT
            )
            """
        )
        conn.commit()
        conn.close()

        migrated = SyncState(legacy_db)
        columns = migrated.conn.execute("PRAGMA table_info(entries)").fetchall()

        self.assertIn("remote_shareid", {column["name"] for column in columns})


class OfflineCacheModeTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-offline-test-")
        self.cache_dir = os.path.join(self.root, "cache")
        self.mirror = LocalMirror(self.cache_dir)
        self.state = SyncState(os.path.join(self.cache_dir, "state.sqlite3"))
        self.fs = ICloudFS()
        self.fs.api = None
        self.fs.cache_dir = self.cache_dir
        self.fs.mirror = self.mirror
        self.fs.state = self.state
        self.fs.sync_engine = None

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_hydrated_cached_file_is_readable_without_session(self):
        self.mirror.ensure_dir("/docs")
        self.mirror.write("/docs/a.txt", b"cached", 0)
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "size": 6,
                "mtime": 123,
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )

        self.assertEqual(self.fs.open("/docs/a.txt", os.O_RDONLY), 0)
        self.assertEqual(self.fs.read("/docs/a.txt", 100, 0), b"cached")

    def test_metadata_only_entries_do_not_crash_getattr_without_session(self):
        self.state.upsert_entry(
            {
                "path": "/remote-only",
                "type": "folder",
                "parent_path": "/",
                "remote_drivewsid": "folder-1",
                "size": 0,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/remote-only",
            }
        )
        self.state.upsert_entry(
            {
                "path": "/remote-only/a.txt",
                "type": "file",
                "parent_path": "/remote-only",
                "remote_drivewsid": "file-1",
                "size": 5,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/remote-only/a.txt",
            }
        )

        folder_attrs = self.fs.getattr("/remote-only")
        file_attrs = self.fs.getattr("/remote-only/a.txt")

        self.assertTrue(stat.S_ISDIR(folder_attrs.st_mode))
        self.assertTrue(stat.S_ISREG(file_attrs.st_mode))
        self.assertEqual(file_attrs.st_size, 5)

    def test_writes_are_denied_without_session(self):
        self.assertEqual(self.fs.create("/offline.txt", os.O_CREAT | os.O_WRONLY), -errno.EACCES)


class RemoteSnapshotRaceTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        api = Mock()
        api.drive.root = Mock()
        self.engine = ICloudSyncEngine(api, self.mirror, self.state, Mock())

    def tearDown(self):
        self.engine.shutdown()
        shutil.rmtree(self.root)

    def _add_clean_remote_file(self, path, last_synced_at):
        self.mirror.write(path, b"content", 0)
        self.state.upsert_entry(
            {
                "path": path,
                "type": "file",
                "parent_path": os.path.dirname(path) or "/",
                "remote_drivewsid": f"remote-{path}",
                "size": 7,
                "mtime": 123,
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "last_synced_at": last_synced_at,
                "synced_path": path,
            }
        )

    def test_snapshot_does_not_remove_file_synced_after_crawl_started(self):
        self._add_clean_remote_file("/new.txt", last_synced_at=200)

        self.engine._apply_remote_snapshot({}, crawl_started_at=200)

        self.assertIsNotNone(self.state.get_entry("/new.txt"))
        self.assertTrue(self.mirror.exists("/new.txt"))

    def test_snapshot_still_removes_file_synced_before_crawl_started(self):
        self._add_clean_remote_file("/old.txt", last_synced_at=199)

        self.engine._apply_remote_snapshot({}, crawl_started_at=200)

        self.assertIsNone(self.state.get_entry("/old.txt"))
        self.assertFalse(self.mirror.exists("/old.txt"))


class PermissionCallbackTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.mirror.write("/copied.txt", b"content", 0)
        stats = self.mirror.stat_local("/copied.txt")
        self.state.upsert_entry(
            {
                "path": "/copied.txt",
                "type": "file",
                "parent_path": "/",
                "remote_drivewsid": None,
                "size": stats.st_size,
                "mtime": int(stats.st_mtime),
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": None,
            }
        )
        self.fs = ICloudFS.__new__(ICloudFS)
        self.fs.logger = Mock()
        self.fs.mirror = self.mirror
        self.fs.state = self.state

    def tearDown(self):
        self.state.conn.close()
        shutil.rmtree(self.root)

    def test_permission_callbacks_are_safe_noops_for_existing_entries(self):
        pending_before = self.state.conn.execute(
            "SELECT COUNT(*) FROM pending_ops"
        ).fetchone()[0]

        self.assertEqual(self.fs.chmod("/copied.txt", 0o600), 0)
        self.assertEqual(self.fs.chown("/copied.txt", os.getuid(), os.getgid()), 0)

        entry = self.state.get_entry("/copied.txt")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["dirty"] if entry else None, 0)
        pending_after = self.state.conn.execute(
            "SELECT COUNT(*) FROM pending_ops"
        ).fetchone()[0]
        self.assertEqual(pending_after, pending_before)

    def test_permission_callbacks_reject_missing_paths(self):
        self.assertEqual(self.fs.chmod("/missing.txt", 0o600), -errno.ENOENT)
        self.assertEqual(
            self.fs.chown("/missing.txt", os.getuid(), os.getgid()),
            -errno.ENOENT,
        )


class SyncEngineStartupTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.logger = Mock()
        api = Mock()
        api.drive.root = Mock()
        self.engine = ICloudSyncEngine(api, self.mirror, self.state, self.logger)
        self.engine._start_background_threads = Mock()
        self.engine._schedule_all_unhydrated = Mock()
        self.engine.initial_scan = Mock()
        self.engine._reconcile_persistent_cache = Mock()

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_start_uses_persistent_cache_without_initial_scan(self):
        self.state.upsert_entry(
            {
                "path": "/docs",
                "type": "folder",
                "parent_path": "/",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs",
            }
        )

        self.engine.start()

        self.engine.initial_scan.assert_not_called()
        self.engine._reconcile_persistent_cache.assert_called_once()
        self.engine._schedule_all_unhydrated.assert_called_once()
        self.engine._start_background_threads.assert_called_once()

    def test_shutdown_is_reentrant_for_signal_handler(self):
        # A SIGTERM arriving while shutdown() is already running re-enters it on
        # the same thread, because Python runs signal handlers on the main
        # thread. Simulate that by re-entering from inside the thread join loop.
        reentered = []

        def rejoin(timeout=None):
            if not reentered:
                reentered.append(True)
                self.engine.shutdown()

        worker = Mock()
        worker.join = rejoin
        self.engine.threads = [worker]

        finished = threading.Event()

        def run_shutdown():
            self.engine.shutdown()
            finished.set()

        thread = threading.Thread(target=run_shutdown, daemon=True)
        thread.start()
        thread.join(timeout=10)

        self.assertTrue(
            finished.is_set(),
            "shutdown() deadlocked when re-entered on the same thread",
        )
        self.assertTrue(reentered)

    def test_start_performs_initial_scan_on_first_run(self):
        self.engine.start()

        self.engine.initial_scan.assert_called_once()
        self.engine._reconcile_persistent_cache.assert_not_called()
        self.engine._schedule_all_unhydrated.assert_called_once()
        self.engine._start_background_threads.assert_called_once()

    def test_failed_download_is_retried_with_backoff(self):
        self.engine.ensure_local_file = Mock(side_effect=RuntimeError("500"))
        self.engine._schedule_download_with_delay = Mock()
        self.engine.scheduled_downloads.add("/docs/a.txt")

        self.engine._download_job("/docs/a.txt")

        self.engine._schedule_download_with_delay.assert_called_once()
        args = self.engine._schedule_download_with_delay.call_args[0]
        self.assertEqual(args[0], "/docs/a.txt")
        self.assertGreater(args[1], 0)

    def test_auth_failure_is_not_retried(self):
        self.engine.ensure_local_file = Mock(
            side_effect=PyiCloudFailedLoginException("bad session")
        )
        self.engine._schedule_download_with_delay = Mock()
        self.engine.scheduled_downloads.add("/docs/a.txt")

        self.engine._download_job("/docs/a.txt")

        self.engine._schedule_download_with_delay.assert_not_called()

    def test_generic_500_auth_message_is_still_retried(self):
        self.engine.ensure_local_file = Mock(
            side_effect=PyiCloudAPIResponseException(
                "Authentication required for Account.",
                500,
            )
        )
        self.engine._schedule_download_with_delay = Mock()
        self.engine.scheduled_downloads.add("/docs/a.txt")

        self.engine._download_job("/docs/a.txt")

        self.engine._schedule_download_with_delay.assert_called_once()

    def test_schedule_download_ignores_executor_shutdown_race(self):
        self.engine.executor.submit = Mock(side_effect=RuntimeError("cannot schedule new futures after interpreter shutdown"))

        self.engine._schedule_download_with_delay("/docs/a.txt", 0)

        self.assertNotIn("/docs/a.txt", self.engine.scheduled_downloads)

    def test_request_remote_refresh_sets_wakeup_event(self):
        self.assertFalse(self.engine.refresh_now_event.is_set())

        self.engine.request_remote_refresh()

        self.assertTrue(self.engine.refresh_now_event.is_set())

    def test_node_from_entry_reuses_persisted_file_metadata(self):
        shareid = {"share-zone": "abc"}
        node = self.engine._node_from_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "remote_drivewsid": "file-1",
                "remote_docwsid": "doc-1",
                "remote_etag": "etag-1",
                "remote_zone": "zone-1",
                "remote_shareid": shareid,
                "size": 5,
            }
        )

        self.engine.api.drive.get_node_data.assert_not_called()
        self.assertEqual(node.data["docwsid"], "doc-1")
        self.assertEqual(node.data["shareID"], shareid)
        self.assertEqual(node.data["size"], 5)

    def test_crawl_descends_into_app_library_nodes(self):
        note = Mock()
        note.name = "vault.md"
        note.data = {
            "type": "FILE",
            "drivewsid": "file-1",
            "docwsid": "doc-1",
            "etag": "etag-1",
            "zone": "zone-1",
            "size": 12,
            "dateModified": "2026-04-06T00:00:00Z",
        }
        obsidian = Mock()
        obsidian.name = "Obsidian"
        obsidian.data = {
            "type": "APP_LIBRARY",
            "drivewsid": "folder-1",
            "docwsid": "documents",
            "etag": "etag-folder",
            "zone": "zone-1",
            "dateModified": "2026-04-06T00:00:00Z",
        }
        obsidian.get_children.return_value = [note]
        root = Mock()
        root.get_children.return_value = [obsidian]
        self.engine.api.drive.root = root

        snapshot = self.engine._crawl_remote_snapshot()

        self.assertIn("folder-1", snapshot)
        self.assertIn("file-1", snapshot)
        self.assertEqual(snapshot["folder-1"]["path"], "/Obsidian")
        self.assertEqual(snapshot["folder-1"]["type"], "app_library")
        self.assertEqual(snapshot["file-1"]["path"], "/Obsidian/vault.md")

    def test_materialize_remote_entry_treats_app_library_as_directory(self):
        self.engine._materialize_remote_entry(
            {
                "path": "/Obsidian",
                "type": "app_library",
                "parent_path": "/",
                "remote_drivewsid": "folder-1",
                "remote_docwsid": "documents",
                "remote_etag": "etag-folder",
                "remote_zone": "zone-1",
                "size": 0,
                "mtime": 123,
            }
        )

        self.assertTrue(self.mirror.is_dir("/Obsidian"))
        entry = self.state.get_entry("/Obsidian")
        self.assertEqual(entry["hydrated"], 1)

    def test_ensure_local_file_streams_remote_content_in_chunks(self):
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "remote_docwsid": "doc-1",
                "remote_zone": "zone-1",
                "size": 16,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )
        self.mirror.ensure_dir("/docs")
        response = requests.Response()
        response.status_code = 200
        response.raw = NoUnboundedReadStream(b"chunked download")
        response.close = Mock()
        node = Mock()
        node.open.return_value = response
        self.engine._node_from_entry = Mock(return_value=node)

        self.engine.ensure_local_file("/docs/a.txt")

        self.assertEqual(self.mirror.read("/docs/a.txt", 100, 0), b"chunked download")
        response.close.assert_called_once()

    def test_ensure_local_file_keeps_body_already_read_by_session(self):
        # pyicloud reads application/json bodies itself, draining response.raw
        self.state.upsert_entry(
            {
                "path": "/docs/a.json",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-2",
                "remote_docwsid": "doc-2",
                "remote_zone": "zone-1",
                "size": 2,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/a.json",
            }
        )
        self.mirror.ensure_dir("/docs")
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response.raw = io.BytesIO(b"{}")
        self.assertEqual(response.content, b"{}")  # drains response.raw like pyicloud does
        node = Mock()
        node.open.return_value = response
        self.engine._node_from_entry = Mock(return_value=node)

        self.engine.ensure_local_file("/docs/a.json")

        self.assertEqual(self.mirror.read("/docs/a.json", 100, 0), b"{}")
        self.assertEqual(self.state.get_entry("/docs/a.json")["size"], 2)
        self.logger.warning.assert_not_called()

    def test_ensure_local_file_warns_when_downloaded_size_differs(self):
        self.state.upsert_entry(
            {
                "path": "/docs/b.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-3",
                "remote_docwsid": "doc-3",
                "remote_zone": "zone-1",
                "size": 10,
                "mtime": 123,
                "hydrated": False,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs/b.txt",
            }
        )
        self.mirror.ensure_dir("/docs")
        response = requests.Response()
        response.status_code = 200
        response.raw = io.BytesIO(b"")
        node = Mock()
        node.open.return_value = response
        self.engine._node_from_entry = Mock(return_value=node)

        self.engine.ensure_local_file("/docs/b.txt")

        self.logger.warning.assert_called_once()
        self.assertIn("/docs/b.txt", self.logger.warning.call_args[0])

    def test_sync_file_uploads_stream_without_buffering_entire_file(self):
        self.mirror.create_file("/docs/a.txt")
        self.mirror.write("/docs/a.txt", b"hello world", 0)
        self.state.upsert_entry(
            {
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": None,
                "hydrated": True,
                "dirty": True,
                "tombstone": False,
                "synced_path": "/docs/a.txt",
            }
        )
        upload_state = {}

        def capture_upload(parent, node, stream):
            upload_state["class_name"] = stream.__class__.__name__
            upload_state["name"] = stream.name
            upload_state["prefix"] = stream.read(5)

        parent_node = Mock()
        parent_node.get_children.return_value = []
        self.engine._upload = capture_upload
        self.engine._ensure_remote_parent = Mock(return_value=parent_node)
        self.engine.ensure_local_file = Mock()
        self.engine._refresh_child_meta = Mock(
            return_value={
                "path": "/docs/a.txt",
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "remote_docwsid": "doc-1",
                "remote_etag": "etag-1",
                "remote_zone": "zone-1",
                "size": 11,
                "mtime": 123,
            }
        )

        self.engine._sync_file(self.state.get_entry("/docs/a.txt"))

        self.assertEqual(upload_state["class_name"], "NamedFileStream")
        self.assertEqual(upload_state["name"], "a.txt")
        self.assertEqual(upload_state["prefix"], b"hello")


class RevalidateOnOpenTests(unittest.TestCase):
    PATH = "/docs/a.txt"

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-revalidate-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.api = Mock()
        self.api.drive.root = Mock()
        self.engine = ICloudSyncEngine(
            self.api, self.mirror, self.state, Mock(), revalidate_on_open=True, revalidate_ttl_seconds=30
        )
        self.engine._schedule_download = Mock()
        self.fs = ICloudFS.__new__(ICloudFS)
        self.fs.logger = Mock()
        self.fs.api = self.api
        self.fs.mirror = self.mirror
        self.fs.state = self.state
        self.fs.sync_engine = self.engine

        self.mirror.ensure_dir("/docs")
        self.mirror.write(self.PATH, b"old", 0)
        self.state.upsert_entry(
            {
                "path": "/docs",
                "type": "folder",
                "parent_path": "/",
                "remote_drivewsid": "folder-1",
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": "/docs",
            }
        )
        self.state.upsert_entry(
            {
                "path": self.PATH,
                "type": "file",
                "parent_path": "/docs",
                "remote_drivewsid": "file-1",
                "remote_docwsid": "doc-1",
                "remote_etag": "etag-1",
                "size": 3,
                "mtime": 100,
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": self.PATH,
            }
        )

    def tearDown(self):
        self.engine.shutdown()
        shutil.rmtree(self.root)

    def _remote(self, etag="etag-1", size=3, mtime=100):
        return {
            "path": self.PATH,
            "type": "file",
            "parent_path": "/docs",
            "remote_drivewsid": "file-1",
            "remote_docwsid": "doc-1",
            "remote_etag": etag,
            "remote_zone": None,
            "remote_shareid": None,
            "size": size,
            "mtime": mtime,
        }

    def _serve_download(self, content):
        response = requests.Response()
        response.status_code = 200
        response.raw = io.BytesIO(content)
        node = Mock()
        node.open.return_value = response
        self.engine._node_from_entry = Mock(return_value=node)
        return node

    def test_changed_remote_file_is_redownloaded_before_open_returns(self):
        self.engine._refresh_child_meta = Mock(return_value=self._remote(etag="etag-2", size=3, mtime=200))
        self._serve_download(b"new")

        self.assertEqual(self.fs.open(self.PATH, os.O_RDONLY), 0)

        self.engine._refresh_child_meta.assert_called_once_with("/docs", "a.txt", find=ANY)
        self.assertEqual(self.fs.read(self.PATH, 100, 0), b"new")
        entry = self.state.get_entry(self.PATH)
        self.assertTrue(entry["hydrated"])
        self.assertEqual(entry["remote_etag"], "etag-2")

    def test_unchanged_remote_file_is_not_downloaded(self):
        self.engine._refresh_child_meta = Mock(return_value=self._remote())
        node = self._serve_download(b"should not be used")

        self.assertEqual(self.fs.open(self.PATH, os.O_RDONLY), 0)

        node.open.assert_not_called()
        self.assertEqual(self.fs.read(self.PATH, 100, 0), b"old")

    def test_dirty_local_file_is_never_revalidated(self):
        entry = self.state.get_entry(self.PATH)
        self.state.upsert_entry({**entry, "dirty": True})
        self.engine._refresh_child_meta = Mock(return_value=self._remote(etag="etag-2"))

        self.assertEqual(self.fs.open(self.PATH, os.O_RDONLY), 0)

        self.engine._refresh_child_meta.assert_not_called()
        self.assertEqual(self.fs.read(self.PATH, 100, 0), b"old")

    def test_metadata_failure_serves_cached_copy(self):
        self.engine._refresh_child_meta = Mock(side_effect=RuntimeError("network down"))

        self.assertEqual(self.fs.open(self.PATH, os.O_RDONLY), 0)

        self.assertEqual(self.fs.read(self.PATH, 100, 0), b"old")
        self.assertTrue(self.state.get_entry(self.PATH)["hydrated"])

    def test_metadata_timeout_serves_cached_copy(self):
        release = threading.Event()

        def hang(*_args, **_kwargs):
            release.wait(5)
            return self._remote(etag="etag-2")

        self.engine.revalidate_timeout_seconds = 1
        self.engine._refresh_child_meta = Mock(side_effect=hang)
        try:
            self.assertEqual(self.fs.open(self.PATH, os.O_RDONLY), 0)
            self.assertEqual(self.fs.read(self.PATH, 100, 0), b"old")
        finally:
            release.set()

    def add_files(self, *names):
        entry = self.state.get_entry(self.PATH)
        paths = []
        for name in names:
            path = "/docs/" + name
            paths.append(path)
            self.mirror.write(path, b"old", 0)
            self.state.upsert_entry(
                {**entry, "path": path, "synced_path": path, "remote_drivewsid": name, "remote_docwsid": name}
            )
        return paths

    def test_opens_do_not_keep_waiting_while_icloud_gives_no_answer(self):
        paths = self.add_files("b.txt", "c.txt", "d.txt")
        answer = threading.Event()
        calls = []

        def hang(_parent, name, **_kwargs):
            calls.append(name)
            answer.wait(10)
            return self._remote()

        self.engine.revalidate_timeout_seconds = 1
        self.engine._refresh_child_meta = hang
        try:
            first = threading.Thread(target=self.fs.open, args=(self.PATH, os.O_RDONLY))
            second = threading.Thread(target=self.fs.open, args=(paths[0], os.O_RDONLY))
            first.start()
            second.start()
            first.join(5)
            second.join(5)
            started = time.monotonic()
            for path in paths[1:]:
                self.assertEqual(self.fs.open(path, os.O_RDONLY), 0)
            self.assertLess(time.monotonic() - started, 0.9)
        finally:
            answer.set()
        # The check that had to wait for the one without an answer isn't made up for.
        self.engine.revalidate_executor.submit(lambda: None).result(5)
        self.assertEqual(len(calls), 1)

        self.engine.revalidate_paused_until -= self.engine.REVALIDATE_PAUSE_SECONDS
        self.assertEqual(self.fs.open(paths[1], os.O_RDONLY), 0)
        self.assertEqual(calls[1:], ["c.txt"])

    def test_network_error_pauses_checks_but_others_do_not(self):
        paths = self.add_files("b.txt", "c.txt", "d.txt")
        self.engine._refresh_child_meta = Mock(side_effect=RuntimeError("odd answer"))
        self.fs.open(self.PATH, os.O_RDONLY)
        self.engine._refresh_child_meta.side_effect = requests.exceptions.ConnectionError("no network")
        self.fs.open(paths[0], os.O_RDONLY)
        self.fs.open(paths[1], os.O_RDONLY)
        self.assertEqual(self.engine._refresh_child_meta.call_count, 2)

    def test_one_listing_is_enough_for_a_folder(self):
        paths = self.add_files("b.txt", "c.txt", "d.txt")
        data = {"type": "FILE", "size": 3, "dateModified": "1970-01-01T00:01:40Z"}
        children = [Mock(data={**data, "drivewsid": "file-1", "docwsid": "doc-1", "etag": "etag-1"})]
        children[0].name = "a.txt"
        for path in paths:
            name = os.path.basename(path)
            etag = "etag-2" if name == "d.txt" else "etag-1"
            children.append(Mock(data={**data, "drivewsid": name, "docwsid": name, "etag": etag}))
            children[-1].name = name
        self._serve_download(b"new")
        folder = Mock(data={})
        folder.get_children.return_value = children
        self.engine._remote_node_for_path = Mock(return_value=folder)

        contents = {}
        for path in [self.PATH, *paths]:
            self.assertEqual(self.fs.open(path, os.O_RDONLY), 0)
            contents[path] = self.fs.read(path, 100, 0)

        # A file with a new version is asked about again, right before it is downloaded.
        self.assertEqual(folder.get_children.call_count, 2)
        self.assertEqual(contents, {self.PATH: b"old", paths[0]: b"old", paths[1]: b"old", paths[2]: b"new"})

    def test_file_listed_a_while_ago_is_checked(self):
        self.engine._refresh_child_meta = Mock(return_value=self._remote(etag="etag-2", mtime=200))
        self._serve_download(b"new")
        self.engine._note_listed("file-1", time.time())
        self.fs.open(self.PATH, os.O_RDONLY)
        self.engine._refresh_child_meta.assert_not_called()
        self.engine.listed_at["file-1"] -= self.engine.revalidate_ttl_seconds
        self.fs.open(self.PATH, os.O_RDONLY)
        self.assertEqual(self.fs.read(self.PATH, 100, 0), b"new")

    def test_download_failure_rolls_back_to_cached_copy(self):
        self.engine._refresh_child_meta = Mock(return_value=self._remote(etag="etag-2", mtime=200))
        node = Mock()
        node.open.side_effect = RuntimeError("500")
        self.engine._node_from_entry = Mock(return_value=node)

        self.assertEqual(self.fs.open(self.PATH, os.O_RDONLY), 0)

        entry = self.state.get_entry(self.PATH)
        self.assertTrue(entry["hydrated"])
        self.assertEqual(entry["remote_etag"], "etag-1")
        self.assertEqual(self.fs.read(self.PATH, 100, 0), b"old")

    def test_recent_check_is_not_repeated_within_ttl(self):
        self.engine._refresh_child_meta = Mock(return_value=self._remote())

        self.fs.open(self.PATH, os.O_RDONLY)
        self.fs.open(self.PATH, os.O_RDONLY)

        self.engine._refresh_child_meta.assert_called_once()

    def test_remote_missing_file_is_left_for_crawl(self):
        self.engine._refresh_child_meta = Mock(side_effect=KeyError("gone"))

        self.assertEqual(self.fs.open(self.PATH, os.O_RDONLY), 0)

        self.assertIsNotNone(self.state.get_entry(self.PATH))
        self.assertEqual(self.fs.read(self.PATH, 100, 0), b"old")

    def test_safe_saved_file_with_new_remote_id_is_redownloaded(self):
        # Word and similar apps replace the document on save, so iCloud reports
        # a new drivewsid at the same path.
        replaced = self._remote(etag="etag-9", size=3, mtime=300)
        replaced["remote_drivewsid"] = "file-2"
        replaced["remote_docwsid"] = "doc-2"
        self.engine._refresh_child_meta = Mock(return_value=replaced)
        self._serve_download(b"wrd")

        self.assertEqual(self.fs.open(self.PATH, os.O_RDONLY), 0)

        self.assertEqual(self.fs.read(self.PATH, 100, 0), b"wrd")
        entry = self.state.get_entry(self.PATH)
        self.assertTrue(entry["hydrated"])
        self.assertEqual(entry["remote_drivewsid"], "file-2")
        self.assertEqual(entry["remote_docwsid"], "doc-2")

    def test_disabled_by_default(self):
        engine = ICloudSyncEngine(self.api, self.mirror, self.state, Mock())
        engine._refresh_child_meta = Mock()
        self.fs.sync_engine = engine
        try:
            self.assertEqual(self.fs.open(self.PATH, os.O_RDONLY), 0)
            engine._refresh_child_meta.assert_not_called()
        finally:
            engine.shutdown()


class DesktopTestCase(unittest.TestCase):
    """A mounted folder with a fake iCloud behind it."""

    TRASH = "/.Trash-1000"

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-trash-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.api = Mock()
        self.api.drive.root = Mock()
        self.engine = ICloudSyncEngine(self.api, self.mirror, self.state, Mock())
        self.engine._schedule_download = Mock()
        self.fs = ICloudFS.__new__(ICloudFS)
        self.fs.logger = Mock()
        self.fs.api = self.api
        self.fs.mirror = self.mirror
        self.fs.state = self.state
        self.fs.sync_engine = self.engine
        self.assertEqual(self.fs.mkdir(self.TRASH, 0o700), 0)
        self.assertEqual(self.fs.mkdir(self.TRASH + "/files", 0o700), 0)
        self.assertEqual(self.fs.mkdir(self.TRASH + "/info", 0o700), 0)

    def tearDown(self):
        self.engine.shutdown()
        shutil.rmtree(self.root)

    def _add_entry(self, path, entry_type="file", content=b"data", remote=True, hydrated=True, dirty=False, synced_path=None):
        if entry_type == "folder":
            self.mirror.ensure_dir(path)
        elif hydrated:
            self.mirror.write(path, content, 0)
        else:
            self.mirror.materialize_placeholder(path, len(content), 1)
        self.state.upsert_entry(
            {
                "path": path,
                "type": entry_type,
                "parent_path": os.path.dirname(path) or "/",
                "remote_drivewsid": f"remote-{path}" if remote else None,
                "remote_docwsid": f"doc-{path}" if remote else None,
                "remote_etag": "etag" if remote else None,
                "size": 0 if entry_type == "folder" else len(content),
                "mtime": 1,
                "hydrated": hydrated or entry_type == "folder",
                "dirty": dirty,
                "tombstone": False,
                "synced_path": synced_path or (path if remote else None),
            }
        )

    def _pending_ops(self):
        return [tuple(row) for row in self.state.conn.execute("SELECT op, path FROM pending_ops").fetchall()]

    def _trash_entries(self):
        return [e["path"] for e in self.state.list_entries() if is_desktop_trash_path(e["path"])]


class LocalDesktopTrashTests(DesktopTestCase):
    # -- detection ---------------------------------------------------------

    def test_trash_detection_matches_any_uid(self):
        for path in ("/.Trash", "/.Trash/1000/files/a", "/.Trash-1000", "/.Trash-501/info/x", "/.Trash-1001", "/.Trash-65534/files"):
            self.assertTrue(is_desktop_trash_path(path), path)
        for path in ("/", "/docs", "/docs/.Trash-1000", "/docs/.Trash", "/.Trashy", "/Trash-1000", "/.trash-1000"):
            self.assertFalse(is_desktop_trash_path(path), path)

    def test_trash_paths_never_sync(self):
        self.assertFalse(path_allowed("/.Trash-1000/files/a.txt", None, []))
        self.assertTrue(path_allowed("/docs/a.txt", None, []))

    # -- local-only behaviour --------------------------------------------

    def test_trash_dirs_are_local_only(self):
        self.assertTrue(self.mirror.is_dir(self.TRASH + "/files"))
        self.assertEqual(self._trash_entries(), [])
        self.assertEqual(self._pending_ops(), [])
        attrs = self.fs.getattr(self.TRASH)
        self.assertTrue(stat.S_ISDIR(attrs.st_mode))
        self.assertEqual(stat.S_IMODE(attrs.st_mode), 0o700)

    def test_trashinfo_files_are_written_locally(self):
        info = self.TRASH + "/info/a.txt.trashinfo"
        self.assertEqual(self.fs.create(info, os.O_CREAT | os.O_WRONLY), 0)
        self.assertEqual(self.fs.write(info, b"[Trash Info]", 0), len(b"[Trash Info]"))
        self.assertEqual(self.fs.read(info, 100, 0), b"[Trash Info]")
        self.assertEqual(self._trash_entries(), [])
        self.assertEqual(self._pending_ops(), [])

    def test_trash_works_for_other_uids(self):
        self.assertEqual(self.fs.mkdir("/.Trash-501", 0o700), 0)
        self.assertEqual(self.fs.mkdir("/.Trash-501/files", 0o700), 0)
        self._add_entry("/a.txt")
        self.assertEqual(self.fs.rename("/a.txt", "/.Trash-501/files/a.txt"), 0)
        self.assertTrue(self.state.get_entry("/a.txt")["tombstone"])

    # -- moving into trash = delete from iCloud --------------------------

    def test_trashing_synced_file_keeps_local_copy_and_deletes_remotely(self):
        self._add_entry("/docs", "folder")
        self._add_entry("/docs/a.txt", content=b"hello")

        self.assertEqual(self.fs.rename("/docs/a.txt", self.TRASH + "/files/a.txt"), 0)

        self.assertFalse(self.mirror.exists("/docs/a.txt"))
        self.assertEqual(self.fs.read(self.TRASH + "/files/a.txt", 100, 0), b"hello")
        entry = self.state.get_entry("/docs/a.txt")
        self.assertTrue(entry["tombstone"])
        self.assertIn(("delete", "/docs/a.txt"), self._pending_ops())
        self.assertEqual(self._trash_entries(), [])

    def test_remote_delete_goes_to_icloud_recently_deleted(self):
        self._add_entry("/a.txt")
        self.fs.rename("/a.txt", self.TRASH + "/files/a.txt")
        node = Mock()
        self.engine._node_from_entry = Mock(return_value=node)

        self.engine.sync_dirty_entries()

        node.move_to_trash.assert_called_once_with()
        node.delete.assert_not_called()
        self.assertIsNone(self.state.get_entry("/a.txt"))
        self.assertTrue(self.mirror.exists(self.TRASH + "/files/a.txt"))

    def test_rm_also_goes_to_icloud_recently_deleted(self):
        self._add_entry("/a.txt")
        self.assertEqual(self.fs.unlink("/a.txt"), 0)
        node = Mock()
        self.engine._node_from_entry = Mock(return_value=node)

        self.engine.sync_dirty_entries()

        node.move_to_trash.assert_called_once_with()
        node.delete.assert_not_called()

    def test_failed_remote_trash_is_retried_not_dropped(self):
        self._add_entry("/a.txt")
        self.fs.unlink("/a.txt")
        node = Mock()
        node.move_to_trash.side_effect = RuntimeError("500")
        self.engine._node_from_entry = Mock(return_value=node)

        self.engine.sync_dirty_entries()

        self.assertTrue(self.state.get_entry("/a.txt")["tombstone"])

    def _delete_with_answers(self, *answers):
        self._add_entry("/proj", "folder")
        self.fs.rmdir("/proj")
        etags = []

        def move(remote_id, etag):
            etags.append(etag)
            return {"items": [answers[len(etags) - 1]]}

        self.api.drive.move_items_to_trash = Mock(side_effect=move)
        self.engine.sync_dirty_entries()
        return etags, self.state.get_entry("/proj")

    def test_delete_refused_for_an_old_etag_is_sent_again_with_the_current_one(self):
        etags, entry = self._delete_with_answers(
            {"status": "ETAG_CONFLICT", "etag": "newer", "parentId": "root"},
            {"status": "OK", "etag": "newest", "parentId": "TRASH_ROOT"},
        )
        self.assertEqual(etags, ["etag", "newer"])
        self.assertIsNone(entry)

    def test_refused_delete_is_not_reported_as_done(self):
        etags, entry = self._delete_with_answers({"status": "UNKNOWN"})
        self.assertEqual(etags, ["etag"])
        self.assertTrue(entry["tombstone"])

    def test_delete_of_something_already_gone_is_done(self):
        for answer in ({"status": "ID_INVALID"}, {"status": "ETAG_CONFLICT", "etag": "x", "parentId": "TRASH_ROOT"}):
            with self.subTest(answer=answer):
                etags, entry = self._delete_with_answers(answer)
                self.assertEqual(len(etags), 1)
                self.assertIsNone(entry)

    def test_trashing_remote_only_file_downloads_it_first(self):
        self._add_entry("/a.txt", content=b"remote", hydrated=False)

        def hydrate(path):
            self.mirror.write(path, b"remote", 0)
            self.state.upsert_entry({**self.state.get_entry(path), "hydrated": True})

        self.engine.ensure_local_file = Mock(side_effect=hydrate)

        self.assertEqual(self.fs.rename("/a.txt", self.TRASH + "/files/a.txt"), 0)

        self.engine.ensure_local_file.assert_called_once_with("/a.txt")
        self.assertEqual(self.fs.read(self.TRASH + "/files/a.txt", 100, 0), b"remote")

    def test_trash_fails_safely_if_download_fails(self):
        self._add_entry("/a.txt", hydrated=False)
        self.engine.ensure_local_file = Mock(side_effect=RuntimeError("421"))

        self.assertEqual(self.fs.rename("/a.txt", self.TRASH + "/files/a.txt"), -errno.EIO)

        entry = self.state.get_entry("/a.txt")
        self.assertFalse(entry["tombstone"])
        self.assertTrue(self.mirror.exists("/a.txt"))

    def test_trashing_never_uploaded_file_needs_no_remote_delete(self):
        self._add_entry("/new.txt", remote=False, dirty=True)

        self.assertEqual(self.fs.rename("/new.txt", self.TRASH + "/files/new.txt"), 0)

        self.assertIsNone(self.state.get_entry("/new.txt"))
        self.assertNotIn(("delete", "/new.txt"), self._pending_ops())

    def test_trashing_folder_sends_one_remote_delete(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/a.txt")
        self._add_entry("/proj/sub", "folder")
        self._add_entry("/proj/sub/b.txt")

        self.assertEqual(self.fs.rename("/proj", self.TRASH + "/files/proj"), 0)

        tombstones = [e["path"] for e in self.state.list_entries() if e["tombstone"]]
        self.assertEqual(tombstones, ["/proj"])
        self.assertIsNone(self.state.get_entry("/proj/a.txt"))
        self.assertTrue(self.mirror.exists(self.TRASH + "/files/proj/sub/b.txt"))

    def test_trashing_folder_also_trashes_unsynced_move_in(self):
        # /proj/moved.txt was moved in from /elsewhere but the move has not synced,
        # so iCloud still has it at /elsewhere/moved.txt.
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/moved.txt", synced_path="/elsewhere/moved.txt")

        self.assertEqual(self.fs.rename("/proj", self.TRASH + "/files/proj"), 0)

        tombstones = sorted(e["path"] for e in self.state.list_entries() if e["tombstone"])
        self.assertEqual(tombstones, ["/proj", "/proj/moved.txt"])

    # -- restoring out of trash = upload as new ---------------------------

    def test_restoring_file_uploads_it_as_new(self):
        self._add_entry("/a.txt", content=b"hello")
        self.fs.rename("/a.txt", self.TRASH + "/files/a.txt")
        self.state.remove_entry("/a.txt")  # remote delete already synced

        self.assertEqual(self.fs.rename(self.TRASH + "/files/a.txt", "/a.txt"), 0)

        entry = self.state.get_entry("/a.txt")
        self.assertTrue(entry["dirty"])
        self.assertIsNone(entry["remote_drivewsid"])
        self.assertEqual(self.fs.read("/a.txt", 100, 0), b"hello")
        self.assertIn(("create", "/a.txt"), self._pending_ops())

    def test_quick_undo_cancels_pending_remote_delete(self):
        self._add_entry("/a.txt", content=b"hello")
        self.fs.rename("/a.txt", self.TRASH + "/files/a.txt")

        self.assertEqual(self.fs.rename(self.TRASH + "/files/a.txt", "/a.txt"), 0)

        # Undo before the delete reached iCloud: the delete is cancelled and the
        # file stays the same iCloud item.
        entry = self.state.get_entry("/a.txt")
        self.assertFalse(entry["tombstone"])
        self.assertTrue(entry["dirty"])
        self.assertEqual(entry["remote_drivewsid"], "remote-/a.txt")
        self.assertEqual(self.fs.read("/a.txt", 100, 0), b"hello")
        node = Mock()
        self.engine._node_from_entry = Mock(return_value=node)
        self.engine._sync_tombstone = Mock()
        self.engine.sync_dirty_entries()
        self.engine._sync_tombstone.assert_not_called()

    def test_restoring_folder_tracks_every_child(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/sub", "folder")
        self._add_entry("/proj/sub/b.txt", content=b"bb")
        self.fs.rename("/proj", self.TRASH + "/files/proj")
        self.state.remove_entry("/proj")

        self.assertEqual(self.fs.rename(self.TRASH + "/files/proj", "/proj"), 0)

        for path, kind in (("/proj", "folder"), ("/proj/sub", "folder"), ("/proj/sub/b.txt", "file")):
            entry = self.state.get_entry(path)
            self.assertEqual(entry["type"], kind, path)
            self.assertTrue(entry["dirty"], path)
            self.assertIsNone(entry["remote_drivewsid"], path)

    # -- undoing a delete while it is being sent ----------------------------

    def _send_delete(self, during):
        """Run the upload pass; *during* runs while iCloud is working on the delete."""
        nodes = []

        def node_for(entry):
            node = Mock()
            node.move_to_trash.side_effect = during
            nodes.append(entry["path"])
            return node

        self.engine._node_from_entry = Mock(side_effect=node_for)
        for entry in [entry for entry in self.state.list_dirty_entries() if entry["tombstone"]]:
            self.engine._sync_tombstone(entry)
        return nodes

    def _assert_uploads_as_new(self, path):
        entry = self.state.get_entry(path)
        self.assertIsNotNone(entry, path)
        self.assertTrue(entry["dirty"], path)
        self.assertFalse(entry["tombstone"], path)
        self.assertIsNone(entry["remote_drivewsid"], path)
        self.assertIsNone(entry["synced_path"], path)

    def test_undo_while_delete_is_sent_uploads_again(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/sub", "folder")
        self._add_entry("/proj/sub/b.txt", content=b"bb")
        self.fs.rename("/proj", self.TRASH + "/files/proj")

        self._send_delete(lambda: self.fs.rename(self.TRASH + "/files/proj", "/proj"))

        for path in ("/proj", "/proj/sub", "/proj/sub/b.txt"):
            self._assert_uploads_as_new(path)
        self.assertEqual(self.fs.read("/proj/sub/b.txt", 100, 0), b"bb")

    def test_undo_of_an_empty_folder_while_delete_is_sent(self):
        self._add_entry("/Foo", "folder")
        self.fs.rename("/Foo", self.TRASH + "/files/Foo")
        self._send_delete(lambda: self.fs.rename(self.TRASH + "/files/Foo", "/Foo"))
        self._assert_uploads_as_new("/Foo")

    def test_undo_and_rename_while_delete_is_sent(self):
        self._add_entry("/a.txt", content=b"hello")
        self.fs.rename("/a.txt", self.TRASH + "/files/a.txt")

        def undo():
            self.fs.rename(self.TRASH + "/files/a.txt", "/a.txt")
            self.fs.rename("/a.txt", "/b.txt")

        self._send_delete(undo)
        self.assertIsNone(self.state.get_entry("/a.txt"))
        self._assert_uploads_as_new("/b.txt")

    def test_file_created_again_while_delete_is_sent_is_kept(self):
        self._add_entry("/a.txt", content=b"old")
        self.fs.unlink("/a.txt")

        def create():
            self.fs.create("/a.txt", os.O_CREAT | os.O_WRONLY)
            self.fs.write("/a.txt", b"new", 0)

        self._send_delete(create)
        self._assert_uploads_as_new("/a.txt")

    def test_undo_then_delete_again_while_delete_is_sent(self):
        self._add_entry("/a.txt")
        self.fs.rename("/a.txt", self.TRASH + "/files/a.txt")

        def undo_redo():
            self.fs.rename(self.TRASH + "/files/a.txt", "/a.txt")
            self.fs.rename("/a.txt", self.TRASH + "/files/a.txt")

        self._send_delete(undo_redo)
        self.assertEqual(self.state.list_entries(), [])

    def test_undo_before_its_turn_in_the_upload_pass_sends_no_delete(self):
        self._add_entry("/a.txt")
        self._add_entry("/b.txt")
        self.fs.unlink("/a.txt")
        self.fs.rename("/b.txt", self.TRASH + "/files/b.txt")

        sent = self._send_delete(lambda: self.fs.rename(self.TRASH + "/files/b.txt", "/b.txt"))

        self.assertEqual(sent, ["/a.txt"])
        self.assertEqual(self.state.get_entry("/b.txt")["remote_drivewsid"], "remote-/b.txt")

    def test_undone_folder_keeps_the_identity_of_what_is_inside(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/a.txt", content=b"same")
        self._add_entry("/proj/b.txt", content=b"same")
        for name in ("a", "b"):
            path = "/proj/%s.txt" % name
            self.state.mark_hydrated(path, self.mirror.file_sha256(path))
        self.fs.rename("/proj", self.TRASH + "/files/proj")
        self.mirror.write(self.TRASH + "/files/proj/b.txt", b"edited", 0)

        self.assertEqual(self.fs.rename(self.TRASH + "/files/proj", "/proj"), 0)

        a, b = self.state.get_entry("/proj/a.txt"), self.state.get_entry("/proj/b.txt")
        self.assertEqual(a["remote_drivewsid"], "remote-/proj/a.txt")
        self.assertFalse(a["dirty"])
        self.assertEqual(b["remote_drivewsid"], "remote-/proj/b.txt")
        self.assertTrue(b["dirty"])

    def test_undone_folder_whose_moved_in_file_was_already_deleted(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/in.txt", synced_path="/elsewhere/in.txt")
        self._add_entry("/proj/also.txt", synced_path="/elsewhere/also.txt")
        self.fs.rename("/proj", self.TRASH + "/files/proj")
        self.state.remove_entry("/proj/in.txt")  # its own delete already synced

        self.fs.rename(self.TRASH + "/files/proj", "/proj")

        self._assert_uploads_as_new("/proj/in.txt")
        also = self.state.get_entry("/proj/also.txt")
        self.assertFalse(also["tombstone"])
        self.assertEqual(also["remote_drivewsid"], "remote-/proj/also.txt")
        self.assertEqual(also["synced_path"], "/elsewhere/also.txt")

    def test_undone_folder_changed_on_icloud_makes_no_conflict_copy(self):
        self._add_entry("/proj", "folder")
        self.fs.rename("/proj", self.TRASH + "/files/proj")
        self.fs.rename(self.TRASH + "/files/proj", "/proj")

        entry = self.state.get_entry("/proj")
        self.assertFalse(entry["dirty"])
        meta = {**entry, "remote_etag": "newer"}
        applied = self.engine._apply_listed({entry["remote_drivewsid"]: meta}, int(time.time()) + 5)

        self.assertEqual(applied["conflicts"], 0)
        self.assertEqual([e["path"] for e in self.state.list_entries()], ["/proj"])

    def test_check_before_a_folders_delete_is_sent_does_not_cancel_it(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/a.txt")
        folder, child = self.state.get_entry("/proj"), self.state.get_entry("/proj/a.txt")
        self.fs.rename("/proj", self.TRASH + "/files/proj")
        snapshot = {e["remote_drivewsid"]: {**e, "remote_etag": "newer"} for e in (folder, child)}

        applied = self.engine._apply_listed(snapshot, int(time.time()) + 5)

        self.assertEqual(applied["conflicts"], 0)
        self.assertFalse(self.mirror.exists("/proj"))
        self.assertEqual([(e["path"], bool(e["tombstone"])) for e in self.state.list_entries()], [("/proj", True)])

    def test_undone_item_is_not_removed_by_a_crawl_that_saw_it_deleted(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/a.txt")
        self.state.mark_hydrated("/proj/a.txt", self.mirror.file_sha256("/proj/a.txt"))
        self.fs.rename("/proj", self.TRASH + "/files/proj")

        def undo_then_crawl():
            self.fs.rename(self.TRASH + "/files/proj", "/proj")
            self.engine._request_folders = Mock(return_value={"remote-/proj": {"parentId": "TRASH_ROOT"}})
            for started in (int(time.time()) - 60, int(time.time()) + 60):
                self.engine._apply_remote_snapshot({}, crawl_started_at=started)

        self._send_delete(undo_then_crawl)

        self._assert_uploads_as_new("/proj")
        self._assert_uploads_as_new("/proj/a.txt")
        self.assertTrue(self.mirror.exists("/proj/a.txt"))

    def test_undone_delete_that_timed_out(self):
        for answer, worked in (
            ({"drivewsid": "x", "parentId": "TRASH_ROOT"}, True),
            ({"status": "ID_INVALID"}, True),
            (RuntimeError("timed out"), True),
            ({"drivewsid": "x", "parentId": "root"}, False),
        ):
            with self.subTest(answer=answer):
                self._add_entry("/proj", "folder")
                self.fs.rename("/proj", self.TRASH + "/files/proj")
                self.api.drive.get_node_data = Mock(side_effect=[answer])

                def undo_then_fail():
                    self.fs.rename(self.TRASH + "/files/proj", "/proj")
                    raise RuntimeError("timed out")

                self._send_delete(undo_then_fail)
                remote_id = self.state.get_entry("/proj")["remote_drivewsid"]
                self.assertEqual(remote_id, None if worked else "remote-/proj")
                self.state.remove_subtree("/proj")

    def test_undo_racing_the_end_of_a_delete_never_strands_anything(self):
        for attempt in range(60):
            root = "/proj%d" % attempt
            self._add_entry(root, "folder")
            for name in "abcdef":
                self._add_entry(root + "/" + name, content=b"x")
            trashed = self.TRASH + "/files" + root
            self.fs.rename(root, trashed)
            undo = threading.Thread(
                target=lambda: (time.sleep((attempt % 20) / 4000), self.fs.rename(trashed, root))
            )
            undo.start()
            self._send_delete(lambda: None)
            undo.join()
            entries = self.state._fetch_subtree(root)
            self.assertEqual(len(entries), 7, attempt)
            ids = {entry["remote_drivewsid"] is None for entry in entries}
            self.assertEqual(len(ids), 1, "mixed identities in attempt %d" % attempt)
            self.assertFalse(any(entry["tombstone"] for entry in entries))

    def test_startup_reports_what_is_not_being_synced(self):
        self._add_entry("/docs", "folder")
        self._add_entry("/docs/a.txt")
        self.mirror.ensure_dir("/Foo")
        self.mirror.write("/Foo/x", b"x", 0)
        self.mirror.write("/docs/lost.txt", b"x", 0)
        self.mirror.write(self.TRASH + "/files/t", b"x", 0)

        found = self.engine._report_untracked({entry["path"] for entry in self.state.list_entries()})

        self.assertEqual(sorted(found), ["/Foo", "/docs/lost.txt"])
        self.assertIsNone(self.state.get_entry("/Foo"))
        self.assertTrue(self.mirror.exists("/Foo/x"))

    # -- emptying trash ----------------------------------------------------

    def test_emptying_trash_is_purely_local(self):
        self._add_entry("/a.txt")
        self.fs.rename("/a.txt", self.TRASH + "/files/a.txt")
        ops_before = self._pending_ops()

        self.assertEqual(self.fs.unlink(self.TRASH + "/files/a.txt"), 0)

        self.assertFalse(self.mirror.exists(self.TRASH + "/files/a.txt"))
        self.assertEqual(self._pending_ops(), ops_before)

    # -- iCloud side / upgrades -------------------------------------------

    def test_crawl_ignores_remote_trash_folder(self):
        trash = Mock()
        trash.name = ".Trash-1000"
        trash.data = {"type": "FOLDER", "drivewsid": "trash-1", "docwsid": "t", "etag": "e", "zone": "z", "dateModified": "2026-04-06T00:00:00Z"}
        docs = Mock()
        docs.name = "docs"
        docs.data = {"type": "FOLDER", "drivewsid": "docs-1", "docwsid": "d", "etag": "e", "zone": "z", "dateModified": "2026-04-06T00:00:00Z"}
        docs.get_children.return_value = []
        root = Mock()
        root.get_children.return_value = [trash, docs]
        self.engine.api.drive.root = root

        snapshot = self.engine._crawl_remote_snapshot()

        self.assertIn("docs-1", snapshot)
        self.assertNotIn("trash-1", snapshot)
        trash.get_children.assert_not_called()

    def test_upgrade_stops_syncing_old_trash_entries_but_keeps_files(self):
        old = self.TRASH + "/files/old.txt"
        self.mirror.write(old, b"keep", 0)
        self.state.upsert_entry(
            {
                "path": old,
                "type": "file",
                "parent_path": self.TRASH + "/files",
                "remote_drivewsid": None,
                "size": 4,
                "mtime": 1,
                "hydrated": True,
                "dirty": True,
                "tombstone": False,
                "synced_path": None,
            }
        )

        self.engine._forget_desktop_trash_entries()

        self.assertIsNone(self.state.get_entry(old))
        self.assertEqual(self.mirror.read(old, 100, 0), b"keep")

    def test_remote_snapshot_never_removes_local_trash(self):
        old = self.TRASH + "/files/old.txt"
        self.mirror.write(old, b"keep", 0)
        self.state.upsert_entry(
            {
                "path": old,
                "type": "file",
                "parent_path": self.TRASH + "/files",
                "remote_drivewsid": "gone-remotely",
                "size": 4,
                "mtime": 1,
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": old,
            }
        )

        self.engine._apply_remote_snapshot({})

        self.assertTrue(self.mirror.exists(old))


class PendingMoveTests(DesktopTestCase):
    """Moves and renames made here that iCloud refuses, or that a check overtakes."""

    def setUp(self):
        super().setUp()
        self.engine._request_folders = lambda nodes: {}  # No folder was deleted.

    def _listed(self, *entries, **changes):
        meta = {}
        for entry in entries:
            meta[entry["remote_drivewsid"]] = {**entry, "path": entry["synced_path"], **changes}
            meta[entry["remote_drivewsid"]]["parent_path"] = os.path.dirname(entry["synced_path"]) or "/"
        return meta

    def _paths(self):
        return [entry["path"] for entry in self.state.list_entries()]

    def _answer(self, *answers):
        self.sent = []
        answers = list(answers)

        def move(nodes, destination):
            self.sent.append(("move", nodes[0].data["etag"]))
            return {"items": [answers.pop(0)]}

        def rename(remote_id, etag, name):
            self.sent.append(("rename", etag, name))
            return {"items": [answers.pop(0)]}

        self.api.drive.move_nodes_to_node = Mock(side_effect=move)
        self.api.drive.rename_items = Mock(side_effect=rename)

    def test_refused_move_is_sent_again_with_the_current_etag(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/dest", "folder")
        self.fs.rename("/proj", "/dest/proj")
        self._answer({"status": "ETAG_CONFLICT", "etag": "newer"}, {"status": "OK", "etag": "newest"})

        self.engine.sync_dirty_entries()

        self.assertEqual(self.sent, [("move", "etag"), ("move", "newer")])
        entry = self.state.get_entry("/dest/proj")
        self.assertFalse(entry["dirty"])
        self.assertEqual((entry["synced_path"], entry["remote_etag"]), ("/dest/proj", "newest"))

    def test_move_with_a_new_name_renames_with_the_etag_from_the_move(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/dest", "folder")
        self.fs.rename("/proj", "/dest/new")
        self._answer({"status": "OK", "etag": "e2"}, {"status": "ETAG_CONFLICT", "etag": "e3"}, {"status": "OK", "etag": "e4"})

        self.engine.sync_dirty_entries()

        self.assertEqual(self.sent, [("move", "etag"), ("rename", "e2", "new"), ("rename", "e3", "new")])
        self.assertEqual(self.state.get_entry("/dest/new")["remote_etag"], "e4")

    def test_refused_move_or_rename_stays_pending(self):
        self._add_entry("/dest", "folder")
        for target in ("/dest/proj", "/renamed"):
            with self.subTest(target=target):
                self._add_entry("/proj", "folder")
                self.fs.rename("/proj", target)
                self._answer({"status": "UNKNOWN"})

                self.engine.sync_dirty_entries()

                entry = self.state.get_entry(target)
                self.assertTrue(entry["dirty"])
                self.assertEqual(entry["synced_path"], "/proj")
                self.state.remove_subtree(target)

    def test_rename_that_fails_after_the_move_is_all_that_is_left(self):
        self._add_entry("/dest", "folder")
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/a.txt")
        self._add_entry("/f.txt")
        self.fs.rename("/proj", "/dest/new")
        self.fs.rename("/f.txt", "/dest/g.txt")
        self._answer({"status": "OK", "etag": "e2"}, {"status": "UNKNOWN"}, {"status": "OK", "etag": "e2"}, {"status": "UNKNOWN"})
        self.engine.sync_dirty_entries()
        entries = [self.state.get_entry(path) for path in ("/dest/new", "/dest/new/a.txt", "/dest/g.txt")]
        self.assertEqual([e["synced_path"] for e in entries], ["/dest/proj", "/dest/proj/a.txt", "/dest/f.txt"])

        applied = self.engine._apply_listed(self._listed(*entries), int(time.time()) + 5)

        self.assertEqual(applied["conflicts"], 0)
        self.assertEqual(self._paths(), ["/dest", "/dest/g.txt", "/dest/new", "/dest/new/a.txt"])
        self._answer({"status": "OK", "etag": "e3"})
        self.engine._sync_directory(self.state.get_entry("/dest/new"))
        self.assertEqual(self.sent, [("rename", "e2", "new")])
        self.assertFalse(self.state.get_entry("/dest/new")["dirty"])

    def test_moved_file_that_changed_on_icloud_is_not_replaced(self):
        self._add_entry("/a.txt")
        self._add_entry("/dest", "folder")
        self.fs.rename("/a.txt", "/dest/a.txt")
        self._answer({"status": "ETAG_CONFLICT", "etag": "edited-elsewhere"})

        self.engine.sync_dirty_entries()

        self.assertEqual(self.sent, [("move", "etag")])
        self.api.drive.delete_items.assert_not_called()
        self.api.drive.send_file.assert_not_called()
        entry = self.state.get_entry("/dest/a.txt")
        self.assertTrue(entry["dirty"])
        self.assertEqual(entry["remote_etag"], "etag")

    def test_check_before_a_folders_move_is_sent_leaves_it_alone(self):
        for target in ("/new", "/dest/proj"):
            with self.subTest(target=target):
                self._add_entry("/dest", "folder")
                self._add_entry("/proj", "folder")
                self._add_entry("/proj/a.txt")
                self._add_entry("/proj/sub", "folder")
                self.fs.rename("/proj", target)
                inside = [self.state.get_entry(target + name) for name in ("", "/a.txt", "/sub")]
                listed = self._listed(*inside, remote_etag="newer")
                # Someone added this one on another device meanwhile.
                listed["added"] = {**inside[1], "path": "/proj/added.txt", "remote_drivewsid": "added", "parent_path": "/proj"}

                applied = self.engine._apply_listed(listed, int(time.time()) + 5)

                self.assertEqual(applied["conflicts"], 0)
                self.assertEqual(self._paths(), sorted(["/dest", target, target + "/a.txt", target + "/sub"]))
                self.assertFalse(self.mirror.exists("/proj"))
                self.assertTrue(self.mirror.exists(target + "/a.txt"))
                self.assertTrue(self.state.get_entry(target)["dirty"])
                for path in ("/dest", target):
                    self.state.remove_subtree(path)
                    self.mirror.remove_tree(path)

    def test_folder_moved_both_here_and_elsewhere_is_still_a_conflict(self):
        self._add_entry("/proj", "folder")
        self.fs.rename("/proj", "/mine")
        entry = self.state.get_entry("/mine")
        listed = {entry["remote_drivewsid"]: {**entry, "path": "/theirs", "parent_path": "/"}}

        applied = self.engine._apply_listed(listed, int(time.time()) + 5)

        self.assertEqual(applied["conflicts"], 1)

    def test_file_moved_here_and_edited_elsewhere_is_still_a_conflict(self):
        self._add_entry("/a.txt")
        self.fs.rename("/a.txt", "/b.txt")
        listed = self._listed(self.state.get_entry("/b.txt"), remote_etag="newer")

        applied = self.engine._apply_listed(listed, int(time.time()) + 5)

        self.assertEqual(applied["conflicts"], 1)

    def test_folder_moved_elsewhere_is_moved_here(self):
        self._add_entry("/proj", "folder")
        self._add_entry("/proj/a.txt")
        folder, child = self.state.get_entry("/proj"), self.state.get_entry("/proj/a.txt")
        listed = {
            "remote-/proj": {**folder, "path": "/new"},
            "remote-/proj/a.txt": {**child, "path": "/new/a.txt", "parent_path": "/new"},
        }
        self.engine._apply_listed(listed, int(time.time()) + 5)
        self.assertEqual(self._paths(), ["/new", "/new/a.txt"])


class SavingFilesTests(DesktopTestCase):
    """Saving a file updates the same iCloud file, however the program saves it."""

    class Cloud:
        """iCloud's top level folder: files that are listed, added and updated."""

        data = {"docwsid": "root", "zone": "z"}

        def __init__(self):
            self.files, self.added, self.during = {}, 0, lambda: None

        def put(self, remote_id, name, body, version="v1"):
            self.files[remote_id] = {"name": name, "body": body, "version": version}

        def get_children(self, force=False):
            return [self._node(remote_id) for remote_id in list(self.files)]

        def _node(self, remote_id):
            file = self.files[remote_id]
            node = Mock(type="file")
            node.name = file["name"]
            node.data = {
                "type": "FILE", "drivewsid": remote_id, "docwsid": "doc-" + remote_id, "zone": "z",
                "etag": "x::" + file["version"], "size": len(file["body"]), "dateModified": "2026-12-12T00:00:00Z",
            }
            response = Mock()
            response.iter_content.side_effect = lambda size: iter([file["body"]])
            node.open.return_value = response
            return node

        def upload(self, parent, node, stream):
            body = stream.read()
            self.during()
            if node:
                file = self.files[node.data["drivewsid"]]
                file.update(body=body, version=file["version"] + "+")
                return len(body)
            self.added += 1
            names = {file["name"] for file in self.files.values()}
            self.put("added-%d" % self.added, stream.name + (" 2" if stream.name in names else ""), body)
            return len(body)

    def setUp(self):
        super().setUp()
        self.cloud = self.api.drive.root = self.Cloud()
        self.engine._upload = Mock(side_effect=self.cloud.upload)
        self.engine._node_from_entry = Mock(side_effect=self._node_for)
        self._synced("/a.txt", b"old")

    def _synced(self, path, body):
        self._add_entry(path, content=body)
        self.cloud.put("remote-" + path, path[1:], body)
        self.state.upsert_entry({**self.state.get_entry(path), "remote_etag": "x::v1"})

    def _node_for(self, entry):
        remote_id = entry["remote_drivewsid"]
        node = Mock(data={"drivewsid": remote_id})

        def rename(name):
            self.cloud.files[remote_id]["name"] = name
            return {"items": [{"status": "OK", "etag": "x::" + self.cloud.files[remote_id]["version"]}]}

        node.rename.side_effect = rename
        node.move_to_trash.side_effect = lambda: self.cloud.files.pop(remote_id) and None
        return node

    def _write(self, path, body):
        if not self.mirror.exists(path):
            self.assertEqual(self.fs.create(path, os.O_CREAT | os.O_WRONLY), 0)
        self.assertEqual(self.fs.truncate(path, 0) or 0, 0)
        self.assertEqual(self.fs.write(path, body, 0), len(body))
        self.assertEqual(self.fs.release(path, os.O_WRONLY), 0)

    def _sync(self):
        self.engine.sync_dirty_entries()
        self.assertEqual([call.args for call in self.engine.logger.error.call_args_list], [])

    def _assert_cloud(self, **expected):
        """*expected* maps ids to bodies; "a" is the original file."""
        found = {("a" if key == "remote-/a.txt" else key): file["body"] for key, file in self.cloud.files.items()}
        self.assertEqual(found, expected)
        self.assertEqual(len(self.state.list_dirty_entries()), 0)

    def _assert_same_file_updated(self):
        self._sync()
        self._assert_cloud(a=b"new")
        self.assertEqual(self.cloud.files["remote-/a.txt"]["name"], "a.txt")
        self.assertEqual([entry["path"] for entry in self.state.list_entries()], ["/a.txt"])
        self.assertEqual(self.mirror.read("/a.txt", 10, 0), b"new")

    def test_write_in_place(self):
        self._write("/a.txt", b"new")
        self._assert_same_file_updated()

    def test_temporary_file_renamed_over_it(self):
        self._write("/a.tmp", b"new")
        self.assertEqual(self.fs.rename("/a.tmp", "/a.txt"), 0)
        self._assert_same_file_updated()

    def test_temporary_file_that_was_uploaded_already(self):
        self._write("/a.tmp", b"new")
        self._sync()
        self.assertEqual(self.fs.rename("/a.tmp", "/a.txt"), 0)
        self._assert_same_file_updated()

    def test_deleted_and_written_again(self):
        self.fs.unlink("/a.txt")
        self._write("/a.txt", b"new")
        self._assert_same_file_updated()

    def test_deleted_and_temporary_file_renamed(self):
        self._write("/a.tmp", b"new")
        self.fs.unlink("/a.txt")
        self.assertEqual(self.fs.rename("/a.tmp", "/a.txt"), 0)
        self._assert_same_file_updated()

    def test_renamed_away_written_and_deleted(self):
        self.fs.rename("/a.txt", "/a.txt~")
        self._write("/a.txt", b"new")
        self.fs.unlink("/a.txt~")
        self._assert_same_file_updated()

    def test_backup_that_is_kept(self):
        self.fs.rename("/a.txt", "/a.txt~")
        self._write("/a.txt", b"new")
        self._sync()
        self.assertEqual(
            sorted((file["name"], file["body"]) for file in self.cloud.files.values()),
            [("a.txt", b"new"), ("a.txt~", b"old")],
        )

    def test_numbered_backups_move_up_in_order(self):
        self._synced("/a.1", b"one")
        self.fs.rename("/a.1", "/a.2")
        self.fs.rename("/a.txt", "/a.1")
        self._write("/a.txt", b"new")
        self._sync()
        self.assertEqual(
            sorted((file["name"], file["body"]) for file in self.cloud.files.values()),
            [("a.1", b"old"), ("a.2", b"one"), ("a.txt", b"new")],
        )

    def test_failed_upload_leaves_the_old_version_on_icloud(self):
        self._write("/a.txt", b"new")
        self.engine._upload.side_effect = RuntimeError("500")
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.files["remote-/a.txt"]["body"], b"old")
        self.assertTrue(self.state.get_entry("/a.txt")["dirty"])

        self.engine._upload.side_effect = self.cloud.upload
        self.engine.logger.error.reset_mock()
        self._assert_same_file_updated()

    def test_upload_whose_answer_got_lost_makes_no_conflict(self):
        self._write("/a.txt", b"new")
        self.cloud.files["remote-/a.txt"].update(body=b"new", version="v2")
        self._assert_same_file_updated()
        self.engine._upload.assert_not_called()

    def test_version_from_another_device_is_kept_too(self):
        self._write("/a.txt", b"new")
        self.cloud.files["remote-/a.txt"].update(body=b"theirs", version="v2")
        self.engine.sync_dirty_entries()
        self.engine.sync_dirty_entries()
        self.assertEqual(sorted(file["body"] for file in self.cloud.files.values()), [b"new", b"theirs"])
        self.assertEqual(self.cloud.files["remote-/a.txt"]["body"], b"theirs")

    def test_new_file_whose_name_another_device_took(self):
        self._write("/b.txt", b"mine")
        self.cloud.put("theirs", "b.txt", b"other")
        self.engine.sync_dirty_entries()
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.files["theirs"]["body"], b"other")
        self.assertNotIn("b.txt 2", [file["name"] for file in self.cloud.files.values()])
        self.assertIn(b"mine", [file["body"] for file in self.cloud.files.values()])

    def test_rename_on_icloud_alone_is_no_new_version(self):
        self._write("/a.txt", b"new")
        self.state.set_remote_etag("remote-/a.txt", "other-structure::v1")
        self._assert_same_file_updated()

    def test_saved_again_during_the_upload(self):
        self._write("/a.txt", b"first")
        self.cloud.during = lambda: self._write("/a.txt", b"new")
        self.engine.sync_dirty_entries()
        self.assertTrue(self.state.get_entry("/a.txt")["dirty"])
        self.cloud.during = lambda: None
        self._assert_same_file_updated()

    def test_rename_onto_a_folder(self):
        self._add_entry("/full", "folder")
        self._add_entry("/full/x")
        self._add_entry("/dir", "folder")
        self.assertEqual(self.fs.rename("/dir", "/full"), -errno.ENOTEMPTY)
        self.assertEqual(self.fs.rename("/a.txt", "/dir"), -errno.EISDIR)
        self.assertEqual(self.fs.rename("/dir", "/a.txt"), -errno.ENOTDIR)
        self.assertEqual(self.fs.rename("/a.txt", "/a.txt"), 0)
        self.assertTrue(self.mirror.exists("/full/x"))
        self.assertEqual(self.mirror.read("/a.txt", 10, 0), b"old")

    def test_requests_that_add_or_update_a_file(self):
        del self.engine._upload
        drive = self.api.drive
        drive.params, drive._document_root = {"p": 1}, "https://docs"
        drive._get_token_from_cookie.return_value = {"token": "t"}
        drive._get_upload_contentws_url.return_value = ("new-doc", "https://content")
        node = self.cloud.get_children()[0]
        drive.get_node_data.return_value = node.data
        sent = {"fileChecksum": "c", "wrappingKey": "w", "referenceChecksum": "r", "size": 3, "receipt": "rc"}
        answer = {"status": {"status_code": 0}, "results": [{"status": {"status_code": 0}}]}
        for code, target, expected in (
            (0, node, ("modify_file", "doc-remote-/a.txt")), (0, None, ("add_file", "new-doc")), (5, node, None), (5, None, None),
        ):
            answer["results"][0]["status"] = {"status_code": code, "error_message": "no"}
            drive.session.post.side_effect = [
                Mock(json=Mock(return_value={"singleFile": sent})), Mock(json=Mock(return_value=answer)),
            ]
            args = (self.cloud, target, Mock())
            if code:
                self.assertRaisesRegex(RuntimeError, "no", self.engine._upload, *args)
                continue
            self.engine._upload(*args)
            call = drive.session.post.call_args
            self.assertEqual(call.args[0], "https://docs/ws/z/update/documents")
            self.assertEqual((call.kwargs["json"]["command"], call.kwargs["json"]["document_id"]), expected)
            self.assertEqual(call.kwargs["json"]["path"]["starting_document_id"], "root")


class ICloudFSPathPolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="icloud-linux-test-")
        self.mirror = LocalMirror(self.root)
        self.state = SyncState(os.path.join(self.root, "state.sqlite3"))
        self.api = Mock()
        self.api.drive.root = Mock()
        self.engine = ICloudSyncEngine(
            self.api,
            self.mirror,
            self.state,
            Mock(),
            sync_paths=["/allowed/"],
            exclude_paths=["/allowed/excluded/"],
        )
        self.fs = ICloudFS.__new__(ICloudFS)
        self.fs.logger = Mock()
        self.fs.api = self.api
        self.fs.mirror = self.mirror
        self.fs.state = self.state
        self.fs.sync_engine = self.engine

    def tearDown(self):
        self.engine.shutdown()
        shutil.rmtree(self.root)

    def _add_entry(self, path, entry_type="file", content=b"existing"):
        if entry_type == "folder":
            self.mirror.ensure_dir(path)
        else:
            self.mirror.write(path, content, 0)
        stats = self.mirror.stat_local(path)
        self.state.upsert_entry(
            {
                "path": path,
                "type": entry_type,
                "parent_path": os.path.dirname(path) or "/",
                "remote_drivewsid": f"remote-{path}",
                "size": stats.st_size,
                "mtime": int(stats.st_mtime),
                "hydrated": True,
                "dirty": False,
                "tombstone": False,
                "synced_path": path,
            }
        )

    def _pending_op_count(self):
        return self.state.conn.execute("SELECT COUNT(*) FROM pending_ops").fetchone()[0]

    def test_allowed_mutations_are_accepted(self):
        self._add_entry("/allowed", entry_type="folder")
        self.assertEqual(self.fs.create("/allowed/queued.txt", os.O_CREAT | os.O_WRONLY), 0)
        self.assertEqual(self.fs.mkdir("/allowed/newdir", 0o755), 0)
        self.assertEqual(self.fs.create("/allowed/newdir/file.txt", os.O_CREAT | os.O_WRONLY), 0)
        self.assertEqual(self.fs.write("/allowed/newdir/file.txt", b"hello", 0), 5)
        self.assertEqual(self.fs.truncate("/allowed/newdir/file.txt", 2), 0)
        self.assertEqual(
            self.fs.rename("/allowed/newdir/file.txt", "/allowed/newdir/renamed.txt"),
            0,
        )
        self.assertEqual(self.fs.unlink("/allowed/newdir/renamed.txt"), 0)
        self.assertEqual(self.fs.rmdir("/allowed/newdir"), 0)
        self.assertGreater(self._pending_op_count(), 0)

    def test_excluded_and_out_of_scope_mutations_are_rejected_without_queueing(self):
        self._add_entry("/allowed/source.txt")
        self._add_entry("/allowed/excluded/file.txt")
        self._add_entry("/outside/file.txt")
        self._add_entry("/outside/dir", entry_type="folder")

        entry_paths_before = [entry["path"] for entry in self.state.list_entries()]

        attempts = [
            self.fs.create("/allowed/excluded/new.txt", os.O_CREAT | os.O_WRONLY),
            self.fs.write("/outside/file.txt", b"changed", 0),
            self.fs.truncate("/allowed/excluded/file.txt", 0),
            self.fs.mkdir("/outside/newdir", 0o755),
            self.fs.unlink("/allowed/excluded/file.txt"),
            self.fs.rmdir("/outside/dir"),
            self.fs.rename("/allowed/source.txt", "/outside/destination.txt"),
            self.fs.rename("/outside/file.txt", "/allowed/destination.txt"),
            self.fs.open("/outside/file.txt", os.O_WRONLY),
            self.fs.mknod("/outside/node.txt", stat.S_IFREG | 0o644, 0),
            self.fs.utime("/outside/file.txt", None),
        ]

        self.assertEqual(attempts, [-errno.EACCES] * len(attempts))
        self.assertEqual(self._pending_op_count(), 0)
        self.assertEqual(
            [entry["path"] for entry in self.state.list_entries()],
            entry_paths_before,
        )
        self.assertEqual(self.mirror.read("/outside/file.txt", 100, 0), b"existing")
        self.assertTrue(self.mirror.exists("/allowed/source.txt"))
        self.assertFalse(self.mirror.exists("/outside/destination.txt"))

    def test_uploader_skips_disallowed_dirty_entries(self):
        self._add_entry("/allowed/file.txt")
        self._add_entry("/allowed/excluded/file.txt")
        self._add_entry("/outside/file.txt")
        self._add_entry("/allowed/moved.txt")
        self.state.mark_dirty("/allowed/file.txt")
        self.state.mark_dirty("/allowed/excluded/file.txt")
        self.state.mark_dirty("/outside/file.txt")
        self.state.upsert_entry(
            {
                **self.state.get_entry("/allowed/moved.txt"),
                "dirty": True,
                "synced_path": "/outside/original.txt",
            }
        )
        self.engine._sync_file = Mock()

        self.engine.sync_dirty_entries()

        self.engine._sync_file.assert_called_once_with(
            self.state.get_entry("/allowed/file.txt")
        )

    def test_rename_rejects_allowed_directory_with_excluded_descendant(self):
        self.engine.exclude_paths = ["/allowed/parent/excluded"]
        self._add_entry("/allowed/parent", entry_type="folder")
        self._add_entry("/allowed/parent/excluded", entry_type="folder")
        self._add_entry("/allowed/parent/excluded/file.txt")

        result = self.fs.rename("/allowed/parent", "/allowed/newparent")

        self.assertEqual(result, -errno.EACCES)
        self.assertTrue(self.mirror.exists("/allowed/parent/excluded/file.txt"))
        self.assertFalse(self.mirror.exists("/allowed/newparent"))
        self.assertIsNotNone(self.state.get_entry("/allowed/parent/excluded/file.txt"))
        self.assertIsNone(self.state.get_entry("/allowed/newparent"))

    def test_empty_sync_paths_preserve_unrestricted_behavior(self):
        engine = ICloudSyncEngine(
            self.api,
            self.mirror,
            self.state,
            Mock(),
            sync_paths=[],
        )
        try:
            self.assertTrue(engine._path_allowed("/outside/file.txt"))
        finally:
            engine.shutdown()


if __name__ == "__main__":
    unittest.main()
