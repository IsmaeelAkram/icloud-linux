"""What the start makes of the files that are already here, and what the checks after it do to them."""

import errno
import unittest
from unittest.mock import Mock, patch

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

    def test_nothing_is_written_for_unchanged_files(self):
        self.have("/a", "/D/", "/D/b", "/empty")
        self.have_placeholders("/c")
        self.write("/a", b"saved")
        self.change_on_icloud("/empty", b"")
        self.assertEqual(self.fs.utime("/a", (1000, 1000)), 0)
        self.engine.sync_dirty_entries()
        self.check()
        self.restart()
        self.restart()
        self.assertEqual(self.state.conn.total_changes, 0)


class InterruptedChangeTests(StartupTestCase):
    """The program can be killed, or the computer lose power, between changing a file and recording that."""

    def save_by_renaming(self, path, body):
        """Save like many editors, and be killed right after the file was replaced."""
        self.write("/.tmp", body)
        with patch.object(self.state, "replace_file", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.fs.rename("/.tmp", path)
        self.restart()

    def test_saved_by_renaming(self):
        self.have("/a")
        self.save_by_renaming("/a", b"saved")
        self.assertEqual(self.local(), {"/a": b"saved"})
        self.assert_everywhere({"/a": b"saved"})

    def test_saved_by_renaming_over_a_file_that_is_not_downloaded(self):
        self.have_placeholders("/a", "/b")
        self.save_by_renaming("/a", b"saved")
        self.assert_everywhere({"/a": b"saved", "/b": b"/b"})

        self.change_on_icloud("/b")
        self.check()
        self.write("/.tmp", b"saved")
        with patch.object(self.mirror, "rename_path", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.fs.rename("/.tmp", "/b")
        self.restart()
        self.assertFalse(self.is_downloaded("/b"))
        self.assertEqual(self.read("/b"), b"theirs, and longer")

    def test_save_that_fails_changes_nothing(self):
        self.have("/a")
        self.have_placeholders("/b")
        self.write("/.tmp", b"saved")
        for path in ("/a", "/b"):
            with patch.object(self.mirror, "rename_path", side_effect=OSError(errno.EIO, "broken")):
                self.assertEqual(self.fs.rename("/.tmp", path), -errno.EIO)
        self.assert_everywhere({"/.tmp": b"saved", "/a": b"/a", "/b": b"/b"})

    def test_check_that_adds_a_file(self):
        for owner, name in (("mirror", "materialize_placeholder"), ("state", "upsert_entry")):
            with self.subTest(name=name):
                self.cloud.add("/a", b"/a")
                with patch.object(getattr(self, owner), name, side_effect=SystemExit), self.assertRaises(SystemExit):
                    self.check()
                self.restart()
                self.assertIn(self.fs.rename("/a", "/b"), (0, -errno.ENOENT))
                self.crawl()
                found = self.local()
                self.assertEqual(list(found.values()), [b"/a"])
                self.assert_everywhere(found)
                self.remove(*found)
                self.assert_everywhere({})

    def test_change_that_was_never_recorded(self):
        for check_first in (False, True):
            with self.subTest(check_first=check_first):
                self.have("/a")
                self.mirror.write("/a", b"half a sa", 0)
                self.restart()
                self.assertFalse(self.is_downloaded("/a"))
                if check_first:
                    self.check()
                copy = next(path for path in self.local() if path != "/a")
                self.assertIn(".local-conflict-", copy)
                self.assertEqual(self.read("/a"), b"/a")
                self.assert_everywhere({"/a": b"/a", copy: b"half a sa"})
                self.remove("/a")
                self.remove(copy)
                self.assert_everywhere({})

    def test_renames(self):
        files = {"/A": None, "/A/a": b"/A/a", "/A/new": b"new"}

        def rename_here():
            self.fs.rename("/A", "/B")

        def rename_on_icloud():
            self.cloud.items[self.cloud.find("/A")]["name"] = "B"
            self.check()

        def conflict():
            self.engine._resolve_conflict(self.state.get_entry("/A"))

        for what, action, name in (
            ("here", rename_here, "rename_tree"),
            ("on iCloud", rename_on_icloud, "rename_tree"),
            ("to a conflict copy", conflict, "detach_subtree_as_conflict"),
            ("to the trash", lambda: self.trash("/A"), "remove_subtree"),
            ("back from the trash", lambda: self.undo("/A"), "upsert_entry"),
        ):
            with self.subTest(what=what):
                self.have("/A/", "/A/a")
                self.write("/A/new", b"new")
                if what.startswith("back"):
                    self.trash("/A")
                with patch.object(self.state, name, side_effect=SystemExit), self.assertRaises(SystemExit):
                    action()
                self.restart()
                if what.startswith("back"):
                    self.assertEqual(sorted(self.mirror.listdir(self.TRASH + "/files/A")), ["a", "new"])
                    continue
                self.assertEqual(self.local(), files)
                self.engine.sync_dirty_entries()
                self.crawl()
                self.crawl()
                place = "/B" if what == "on iCloud" else "/A"
                self.assert_everywhere({place + path[2:]: body for path, body in files.items()})
                self.remove(place)
                self.assert_everywhere({})

    def test_finished_rename_is_not_undone(self):
        self.have("/a")
        self.rename("/a", "/b")
        self.restart()
        self.assert_everywhere({"/b": b"/a"})

    def test_changed_and_excluded_since(self):
        self.have("/Big/", "/Big/a")
        self.mirror.write("/Big/a", b"changed", 0)
        self.engine.exclude_paths = ["/Big"]
        self.restart()
        self.assertEqual(self.local(), {"/Big": None, "/Big/a": b"changed"})

    def test_touched_or_changed_file_is_sent(self):
        self.have("/a")
        self.assertEqual(self.fs.utime("/a", (1, 1)), 0)
        self.mirror.write("/a", b"changed", 0)
        self.restart()
        self.assert_everywhere({"/a": b"changed"})


class UntrackedTests(StartupTestCase):
    """What is in the folder without an entry, which a crash or an older version can leave."""

    def setUp(self):
        super().setUp()
        self.have("/D/", "/D/x")
        self.mirror.write("/D/lost", b"the only copy", 0)
        self.mirror.write("/Lost/sub/y", b"y", 0)
        self.expected = {"/D": None, "/D/x": b"/D/x"}
        self.files = {"/D/lost": b"the only copy", "/Lost": None, "/Lost/sub": None, "/Lost/sub/y": b"y"}
        self.restart()

    def test_readable_and_not_uploaded(self):
        self.assertEqual(self.read("/D/lost"), b"the only copy")
        self.assertEqual(self.read("/Lost/sub/y"), b"y")
        self.assertEqual(self.read("/D/nothing"), -errno.ENOENT)
        self.engine.sync_dirty_entries()
        self.check()
        self.assertEqual(self.local(), {**self.expected, **self.files})
        self.assertEqual(self.cloud.tree(), self.expected)

    def test_renamed(self):
        self.rename("/D/lost", "/D/found")
        self.rename("/Lost", "/Found")
        self.assert_everywhere({
            **self.expected, "/D/found": b"the only copy", "/Found": None, "/Found/sub": None, "/Found/sub/y": b"y",
        })

    def test_renamed_over_another_file(self):
        self.rename("/D/lost", "/D/x")
        self.remove("/Lost")
        self.assert_everywhere({"/D": None, "/D/x": b"the only copy"})

    def test_removed_or_trashed(self):
        for remove in (self.remove, self.trash):
            with self.subTest(remove=remove.__name__):
                for path, body in self.files.items():
                    if body:
                        self.mirror.write(path, body, 0)
                remove("/D/lost")
                remove("/Lost")
                self.assert_everywhere(self.expected)
        self.undo("/Lost")
        self.undo("/D/lost")
        self.assert_everywhere({**self.expected, **self.files})

    def test_used_folder_is_uploaded_with_what_is_new_in_it(self):
        self.write("/Lost/sub/new", b"new")
        self.remove("/D/lost")
        self.remove("/Lost/sub/y")
        self.assert_everywhere({**self.expected, "/Lost": None, "/Lost/sub": None, "/Lost/sub/new": b"new"})

    def test_kept_when_icloud_has_something_with_its_name(self):
        self.cloud.add("/D/lost", b"theirs")
        self.cloud.add("/Lost", b"a file")
        self.crawl()
        copies = sorted(path for path in self.local() if ".local-conflict-" in path)
        self.assertEqual(len(copies), 4)
        self.assert_everywhere({
            **self.expected, "/D/lost": b"theirs", "/Lost": b"a file",
            copies[0]: b"the only copy", copies[1]: None, copies[2]: None, copies[3]: b"y",
        })

    def test_placeholder_is_not_taken_for_contents(self):
        self.mirror.materialize_placeholder("/D/zeros", 5, 1)
        self.mirror.materialize_placeholder("/Lost/zeros", 5, 1)
        self.assertEqual(self.read("/D/zeros"), -errno.ENOENT)
        self.assertEqual(self.fs.rename("/D/zeros", "/D/found"), -errno.ENOENT)
        self.rename("/Lost", "/Found")
        self.cloud.add("/D/zeros", b"theirs")
        self.remove("/Found/zeros")
        self.remove("/D/lost")
        self.assert_everywhere({
            **self.expected, "/D/zeros": b"theirs", "/Found": None, "/Found/sub": None, "/Found/sub/y": b"y",
        })

    def test_rebuilt_state_makes_no_copies_of_what_icloud_has(self):
        self.have_placeholders("/D/z")
        self.remove("/D/lost")
        self.remove("/Lost")
        for entry in self.state.list_entries():
            self.state.remove_entry(entry["path"])
        self.crawl()
        self.assert_everywhere({**self.expected, "/D/z": b"/D/z"})


if __name__ == "__main__":
    unittest.main()
