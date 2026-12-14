"""Files that are not downloaded yet, for which the mirror only has zeros."""

import errno
import os
import runpy
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import test_moves_and_deletes
from driver import TRASH_PARENT_ID, LocalMirror, SyncState
from pyicloud.exceptions import PyiCloudAPIResponseException


class PlaceholderTestCase(test_moves_and_deletes.CloudTestCase):
    def have_placeholders(self, *paths):
        """Like have(), but leave the files undownloaded."""
        for path in paths:
            self.cloud.add(path.rstrip("/"), None if path.endswith("/") else path.encode())
        self.check()

    def check(self):
        """Apply iCloud's current state without downloading anything."""
        snapshot = self.engine._crawl_remote_snapshot()
        return self.engine._apply_remote_snapshot(snapshot)

    def change_on_icloud(self, path, body=b"theirs, and longer", **changes):
        self.cloud.change(path, body=body, **changes)

    def read(self, path):
        opened = self.fs.open(path, os.O_RDONLY)
        return opened or self.fs.read(path, 1000, 0)

    def is_downloaded(self, path):
        return bool(self.state.get_entry(path)["hydrated"])


class ReadingTests(PlaceholderTestCase):
    def test_renamed_or_touched_file_is_downloaded_when_read(self):
        self.have_placeholders("/a", "/b")
        self.rename("/a", "/c")
        self.assertEqual(self.fs.utime("/b", (1, 1)), 0)
        self.assertEqual(self.fs.read("/c", 100, 0), b"/a")
        self.assertEqual(self.read("/b"), b"/b")
        self.assert_everywhere({"/b": b"/b", "/c": b"/a"})

    def test_listed_without_a_size(self):
        """That doesn't mean that it is empty."""
        for path, body in (("/a", b"contents"), ("/empty", b"")):
            with self.subTest(path=path):
                self.cloud.without_size.add(self.cloud.add(path, body))
                self.check()
                self.assertFalse(self.is_downloaded(path))
                self.assertEqual(self.check()["changed"], 0)
                self.assertEqual(self.read(path), body)
                self.assertEqual(self.check()["changed"], 0)
                # Older versions took it for empty.
                self.mirror.write_atomic_bytes(path, b"")
                self.state.upsert_entry({**self.state.get_entry(path), "size": 0, "remote_stamp": None})
                self.check()
                self.assertEqual(self.read(path), body)
                self.write(path, b"mine, " + body)
        self.assert_everywhere({"/a": b"mine, contents", "/empty": b"mine, "})

    def test_emptied_on_icloud(self):
        """iCloud doesn't send the contents of an empty file, and pyicloud asks for something else that it refuses."""
        self.have("/a")
        self.change_on_icloud("/a", b"")
        self.engine.revalidate_on_open = True
        self.engine.revalidate_ttl_seconds = 0
        self.assertEqual(self.read("/a"), b"")
        self.engine._note_api_error(PyiCloudAPIResponseException("expired", 421), "test")
        self.state.upsert_entry({**self.state.get_entry("/a"), "hydrated": False})
        self.engine.ensure_local_file("/a")
        self.assertIsNotNone(self.engine.auth_expired_since)  # Nothing was asked, so that proves nothing.
        self.assertEqual(self.state.get_entry("/a")["size"], 0)

    def test_open_fails_if_a_renamed_file_cannot_be_downloaded(self):
        self.have_placeholders("/a")
        self.rename("/a", "/c")
        self.cloud.get_file = Mock(side_effect=ConnectionError("offline"))
        self.assertEqual(self.fs.open("/c", os.O_RDONLY), -errno.EIO)
        self.assertEqual(self.fs.read("/c", 100, 0), -errno.EIO)

    def test_renamed_file_is_not_read_without_a_session(self):
        self.have_placeholders("/a")
        self.rename("/a", "/c")
        self.fs.api = self.fs.sync_engine = None
        self.assertEqual(self.fs.read("/c", 100, 0), -errno.EIO)

    def test_excluded_file_is_not_read_as_zeros(self):
        self.have_placeholders("/Big/", "/Big/x")
        self.engine.exclude_paths = ["/Big"]
        self.assertEqual(self.fs.open("/Big/x", os.O_RDONLY), -errno.EACCES)
        self.assertEqual(self.fs.read("/Big/x", 100, 0), -errno.EIO)

    def test_file_without_contents_anywhere_is_not_made_up(self):
        self.have_placeholders("/a", "/b", "/c")
        for path in ("/a", "/b", "/c"):
            self.state.clear_remote_identity(path)
        self.assertEqual(self.fs.open("/a", os.O_RDONLY), -errno.EIO)
        self.assertEqual(self.fs.write("/a", b"x", 1), -errno.EIO)
        self.assertEqual(self.fs.rename("/a", "/b"), -errno.EIO)
        self.cloud.items = {key: item for key, item in self.cloud.items.items() if not item["parent"]}
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.log, [])
        self.assertEqual(self.local(), {})
        self.assertEqual(self.state.list_entries(), [])

    def test_startup_drops_files_without_contents_anywhere(self):
        self.have("/mine", "/lost")
        self.have_placeholders("/a", "/renamed")
        self.rename("/renamed", "/b")
        for path in ("/a", "/mine", "/lost"):
            self.state.clear_remote_identity(path)
        self.mirror.remove_file("/lost")
        self.engine._reconcile_persistent_cache()
        self.assertEqual([entry["path"] for entry in self.state.list_entries()], ["/b", "/mine"])
        self.assertEqual(sorted(self.mirror.listdir("/")), [self.TRASH[1:], "b", "mine"])
        self.assertFalse(self.is_downloaded("/b"))


class TrashingTests(PlaceholderTestCase):
    def test_renamed_then_trashed_and_undone(self):
        for send_first in (False, True):
            with self.subTest(send_first=send_first):
                self.have_placeholders("/a")
                self.rename("/a", "/b")
                self.trash("/b")
                self.assertEqual(self.mirror.read(self.TRASH + "/files/b", 100, 0), b"/a")
                if send_first:
                    self.engine.sync_dirty_entries()
                self.undo("/b")
                self.assert_everywhere({"/b": b"/a"})
                self.remove("/b")
                self.assert_everywhere({})

    def test_not_trashed_if_it_changed_on_icloud_meanwhile(self):
        self.have_placeholders("/a")
        download = self.engine.ensure_local_file

        def download_then_change(path):
            download(path)
            self.change_on_icloud("/a")
            self.check()

        self.engine.ensure_local_file = download_then_change
        self.assertEqual(self.fs.rename("/a", self.TRASH + "/files/a"), -errno.EIO)
        self.engine.ensure_local_file = download
        self.assert_everywhere({"/a": b"theirs, and longer"})

    def test_folder_with_something_excluded_in_it_is_not_trashed(self):
        self.have("/A/", "/A/x")
        self.have_placeholders("/A/Big/", "/A/Big/y")
        self.engine.exclude_paths = ["/A/Big"]
        before = self.cloud.tree()
        self.assertEqual(self.fs.rename("/A", self.TRASH + "/files/A"), -errno.EACCES)
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree(), before)
        self.assertEqual(sorted(self.local()), sorted(before))
        self.assertEqual(self.mirror.listdir(self.TRASH + "/files"), [])


class ChangedElsewhereTests(PlaceholderTestCase):
    """A file that is renamed or touched here has no contents that could conflict with iCloud's."""

    def test_renamed_here_and_changed_on_icloud(self):
        self.have_placeholders("/a")
        self.rename("/a", "/b")
        self.change_on_icloud("/a")
        applied = self.check()
        self.assertEqual((applied["changed"], applied["conflicts"]), (1, 0))
        self.assertEqual(self.fs.getattr("/b").st_size, 18)
        self.assertEqual(self.read("/b"), b"theirs, and longer")
        self.assert_everywhere({"/b": b"theirs, and longer"})

    def test_renamed_here_and_on_icloud(self):
        self.have_placeholders("/a")
        self.rename("/a", "/b")
        self.change_on_icloud("/a", name="c")
        self.check()
        self.assert_everywhere({"/b": b"theirs, and longer"})

    def test_touched_here_and_renamed_on_icloud(self):
        self.have_placeholders("/a")
        self.fs.utime("/a", (1, 1))
        self.change_on_icloud("/a", name="c")
        self.check()
        self.assert_everywhere({"/c": b"theirs, and longer"})
        self.assertEqual(self.cloud.log, [])

    def test_touched_in_a_renamed_folder_and_changed_on_icloud(self):
        self.have_placeholders("/A/", "/A/x")
        self.rename("/A", "/B")
        self.fs.utime("/B/x", (1, 1))
        self.change_on_icloud("/A/x")
        self.check()
        self.assertEqual(self.mirror.listdir("/B"), ["x"])
        self.assert_everywhere({"/B": None, "/B/x": b"theirs, and longer"})

    def test_changed_on_icloud_while_it_is_downloaded(self):
        self.have_placeholders("/a")
        self.rename("/a", "/b")
        get_file, old = self.cloud.get_file, b"/a"

        def change_first(remote_id, zone=None, **kwargs):
            self.cloud.get_file = get_file
            self.change_on_icloud("/a")
            self.check()
            return Mock(iter_content=lambda size: iter([old]))

        self.cloud.get_file = change_first
        self.engine.ensure_local_file("/b")
        self.engine.sync_dirty_entries()
        self.crawl()
        self.assertIn(b"theirs, and longer", self.cloud.tree().values())

    def test_renamed_here_and_deleted_on_icloud(self):
        self.have_placeholders("/a")
        self.rename("/a", "/b")
        self.cloud.change("/a", parent=TRASH_PARENT_ID)
        applied = self.check()
        self.assertEqual((applied["removed"], applied["detached"]), (1, 0))
        self.assert_everywhere({})
        self.assertEqual(self.cloud.log, [])

    def test_new_item_on_icloud_takes_the_new_name(self):
        self.have_placeholders("/a", "/t")
        self.rename("/a", "/b")
        self.fs.utime("/t", (1, 1))
        self.cloud.add("/b", b"other")
        self.cloud.change("/t", parent=TRASH_PARENT_ID)
        self.cloud.add("/t", b"replaced")
        self.check()
        self.assertEqual(self.read("/b"), b"other")
        for _ in range(2):
            self.engine.sync_dirty_entries()
            self.crawl()
        self.assertEqual(self.cloud.tree(), self.local())
        copy = next(path for path in self.cloud.tree() if path.startswith("/b.local-conflict-"))
        self.assertEqual(self.cloud.tree(), {"/b": b"other", "/t": b"replaced", copy: b"/a"})
        self.assertNotIn("upload", [what for what, path in self.cloud.log])

    def test_folder_renamed_here_and_on_icloud(self):
        self.have("/A/", "/A/here")
        self.have_placeholders("/A/there", "/moved")
        self.rename("/A", "/B")
        self.rename("/moved", "/B/moved")
        self.cloud.change("/A", name="C")
        self.engine._apply_remote_snapshot(self.engine._crawl_remote_snapshot(), crawl_started_at=int(time.time()) + 60)
        self.assertFalse(self.is_downloaded("/B/there"))
        self.assert_everywhere({"/B": None, "/B/here": b"/A/here", "/B/moved": b"/moved", "/B/there": b"/A/there"})
        self.assertNotIn("upload", [what for what, _path in self.cloud.log])

    def test_moved_out_of_a_deleted_folder_and_changed_on_icloud(self):
        self.have_placeholders("/A/", "/A/x")
        self.rename("/A/x", "/x")
        self.remove("/A")
        self.change_on_icloud("/A/x")
        self.check()
        self.assert_everywhere({"/x": b"theirs, and longer"})


class OldTrashTests(PlaceholderTestCase):
    """The first start after a version that synced the desktop trash like any folder."""

    def setUp(self):
        super().setUp()
        self.have("/%s/" % self.TRASH[1:], self.TRASH + "/files/")
        self.old_trash = self.cloud.find(self.TRASH + "/files")

    def trash_like_before(self, path, sent=False):
        """Move *path* to the trash and track it there, as a plain rename."""
        name = self.TRASH + "/files/" + os.path.basename(path)
        self.mirror.rename_path(path, name)
        self.state.rename_tree(path, name)
        if sent:
            self.cloud.change(path, parent=self.old_trash)
            self.state.rename_tree(name, name, root_dirty=False)
            for entry in self.state._fetch_subtree(name):
                self.state.upsert_entry({**entry, "dirty": False, "synced_path": entry["path"]})

    def start(self):
        self.engine._reconcile_persistent_cache()

    def icloud(self):
        return {path: body for path, body in self.cloud.tree().items() if not path.startswith(self.TRASH)}

    def test_files_that_were_not_downloaded_leave_the_trash(self):
        self.have("/A/", "/A/here", "/pending")
        self.have_placeholders("/A/there", "/b")
        self.trash_like_before("/A", sent=True)
        self.trash_like_before("/b")
        before = self.cloud.tree()
        self.assertEqual(self.fs.read(self.TRASH + "/files/b", 100, 0), -errno.EIO)

        self.start()

        self.assertEqual(self.mirror.listdir(self.TRASH + "/files"), ["A"])
        self.assertEqual(self.mirror.listdir(self.TRASH + "/files/A"), ["here"])
        self.assertEqual(self.fs.read(self.TRASH + "/files/A/here", 100, 0), b"/A/here")
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree(), before, "iCloud has the only copy")
        self.crawl()
        self.assertEqual(self.local(), {"/b": b"/b", "/pending": b"/pending"})

    def test_moves_to_the_trash_that_were_not_sent_are_deletes_now(self):
        self.have("/A/", "/A/x", "/f", "/g", "/emptied", "/sent")
        for path in ("/A", "/f", "/g", "/emptied"):
            self.trash_like_before(path)
        self.trash_like_before("/sent", sent=True)
        for name in ("emptied", "sent"):
            self.mirror.remove_file(self.TRASH + "/files/" + name)
            self.state.mark_tombstone(self.TRASH + "/files/" + name)
        self.write("/g", b"new")

        self.start()
        self.start()

        self.assertEqual(sorted(self.mirror.listdir(self.TRASH + "/files")), ["A", "f", "g"])
        self.crawl()  # Nothing comes back before the deletes are sent.
        self.assertEqual(self.local(), {"/g": b"new"})
        for _ in range(2):
            self.engine.sync_dirty_entries()
            self.crawl()
        self.assertEqual(self.icloud(), {"/g": b"new"})
        self.assertEqual(sorted(path for what, path in self.cloud.log if what == "trash"), ["/A", "/emptied", "/f", "/g"])
        self.assertIn(self.TRASH + "/files/sent", self.cloud.tree())
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(self.mirror.read(self.TRASH + "/files/A/x", 10, 0), b"/A/x")

    def test_trashed_folder_is_not_deleted_while_icloud_has_the_only_copy_of_something(self):
        self.have("/A/", "/A/x", "/B/", "/B/sub/", "/B/sub/z")
        self.have_placeholders("/A/there")
        self.trash_like_before("/A")
        self.trash_like_before("/B")
        self.engine.exclude_paths = ["/B/sub"]
        before = self.cloud.tree()
        self.start()
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree(), before)


class HydrateDirTests(unittest.TestCase):
    def test_placeholders_are_downloaded(self):
        with tempfile.TemporaryDirectory() as home:
            mirror = LocalMirror(home)
            state = SyncState(os.path.join(home, "state.sqlite3"))
            mirror.materialize_placeholder("/a", 100, 1)
            state.upsert_entry({
                "path": "/a", "type": "file", "parent_path": "/", "size": 100, "mtime": 1,
                "remote_drivewsid": "a", "remote_docwsid": "a",
            })
            os.makedirs(os.path.join(home, ".config/icloud-linux"))
            with open(os.path.join(home, ".config/icloud-linux/config.yaml"), "w") as config:
                config.write("username: u\npassword: p\ncache_dir: %s\n" % home)
            api = Mock(requires_2fa=False, requires_2sa=False)
            api.drive.get_file.return_value = Mock(
                raw=Mock(read=lambda: b""), iter_content=lambda size: iter([b"r" * 60, b"r" * 40])
            )
            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hydrate_dir.py")
            with patch.dict(os.environ, HOME=home), patch.object(sys, "argv", [script, "/a"]), \
                    patch("pyicloud.PyiCloudService", return_value=api), patch("requests.post"), patch("logging.basicConfig"):
                runpy.run_path(script)
            self.assertEqual(mirror.read("/a", 1000, 0), b"r" * 100)
            self.assertEqual(state.get_entry("/a")["hydrated"], 1)


if __name__ == "__main__":
    unittest.main()
