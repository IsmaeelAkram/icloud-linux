"""What the start makes of the files that are already here, and what the checks after it do to them."""

import os
import unittest
from unittest.mock import Mock

import test_placeholders
from driver import ICloudSyncEngine, SyncState


class StartupTestCase(test_placeholders.PlaceholderTestCase):
    def restart(self):
        self.engine.shutdown()
        self.state.conn.close()
        self.state = self.fs.state = SyncState(self.state.db_path)
        self.engine = self.fs.sync_engine = ICloudSyncEngine(
            self.api, self.mirror, self.state, Mock(),
            sync_paths=self.engine.sync_paths, exclude_paths=self.engine.exclude_paths,
        )
        self.engine._schedule_download = Mock()
        self.engine._upload_new_version = self.cloud.update_file
        self.engine._reconcile_persistent_cache()


class UnchangedOnICloudTests(StartupTestCase):
    """A file that iCloud has no new version of stays as it is."""

    def download_as(self, path, body):
        """Have iCloud give *body* for a file it reports another size for, as for packages."""
        package = self.cloud.find(path)
        get_file = self.cloud.get_file
        self.cloud.get_file = Mock(side_effect=lambda remote_id, *args, **kwargs: (
            Mock(iter_content=lambda size: iter([body])) if remote_id == package else get_file(remote_id)
        ))

    def check_and_download(self):
        self.check()
        for path in self.state.list_unhydrated_paths():
            self.engine.ensure_local_file(path)

    def test_saved_here(self):
        self.have("/old")
        for restarts in range(3):
            with self.subTest(restarts=restarts):
                self.write("/old", b"saved %d" % restarts)
                self.write("/new", b"new %d" % restarts)
                # iCloud's time for them is that of the upload, not of the save.
                for path in ("/old", "/new"):
                    self.assertEqual(self.fs.utime(path, (1000, 1000 + restarts)), 0)
                self.engine.sync_dirty_entries()
                self.check()
                self.restart()
                self.check()
                self.engine._schedule_download.assert_not_called()
                self.assertEqual(self.local(), {"/new": b"new %d" % restarts, "/old": b"saved %d" % restarts})
                self.assertEqual(self.state.list_unhydrated_paths(), [])
                self.assertEqual(self.state.list_dirty_entries(), [])

    def test_package(self):
        self.have_placeholders("/drawing.pxm")
        self.download_as("/drawing.pxm", b"archive with another size")
        for _ in range(3):
            self.check_and_download()
            self.check_and_download()
            self.restart()
        self.cloud.get_file.assert_called_once()
        self.assertEqual(self.local(), {"/drawing.pxm": b"archive with another size"})

    def test_renamed_on_icloud(self):
        self.have("/a", "/D/")
        item = self.cloud.items[self.cloud.find("/a")]
        item.update(name="b", parent=self.cloud.find("/D"), structure=item["structure"] + 1)
        self.check()
        self.assertEqual(self.local(), {"/D": None, "/D/b": b"/a"})
        self.assertTrue(self.is_downloaded("/D/b"))
        self.assert_everywhere({"/D": None, "/D/b": b"/a"})

    def test_new_version_of_the_same_size_and_time(self):
        self.have("/a")
        self.restart()
        self.change_on_icloud("/a", b"/b")
        self.check()
        self.assertFalse(self.is_downloaded("/a"))
        self.assert_everywhere({"/a": b"/b"})

    def test_empty_file_of_an_older_version_is_downloaded(self):
        self.have("/a.json", "/really-empty")
        self.mirror.truncate("/a.json", 0)
        self.state.upsert_entry({**self.state.get_entry("/a.json"), "size": 0, "local_sha256": None})
        self.download_as("/really-empty", b"")
        self.change_on_icloud("/really-empty")
        self.restart()
        self.check_and_download()
        self.assertEqual(self.local(), {"/a.json": b"/a.json", "/really-empty": b""})
        calls = self.cloud.get_file.call_count
        self.check_and_download()
        self.assertEqual(self.cloud.get_file.call_count, calls)


if __name__ == "__main__":
    unittest.main()
