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
        self.engine._reconcile_persistent_cache()


class UnchangedOnICloudTests(StartupTestCase):
    """A file that iCloud has no new version of stays as it is."""

    def download_as(self, path, body):
        """Have iCloud give *body* for a file it reports another size for, as for packages."""
        package = self.cloud.find(path)
        get_file = self.cloud.get_file
        self.cloud.get_file = Mock(side_effect=lambda document_id, *args, **kwargs: (
            Mock(iter_content=lambda size: iter([body])) if self.cloud.file_id(document_id) == package else get_file(document_id)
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
        self.cloud.change("/a", name="b", parent=self.cloud.find("/D"))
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

    def test_renamed_after_an_update_of_this_program(self):
        """The first versions didn't record the size and time that iCloud has."""
        self.have("/a", "/b")
        self.write("/b", b"saved here")
        self.engine.sync_dirty_entries()
        self.state.conn.execute("ALTER TABLE entries DROP COLUMN remote_stamp")
        self.state._init_db()
        self.assertEqual(self.state.get_entry("/a")["remote_stamp"].split()[0], "2")
        with patch.object(self.cloud, "get_file", wraps=self.cloud.get_file) as get_file:
            self.cloud.change("/a", name="c")
            self.crawl()
            self.cloud.change("/b", name="d")
            self.assert_everywhere({"/c": b"/a", "/d": b"saved here"})
        get_file.assert_not_called()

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
            self.cloud.change("/A", name="B")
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


class ImpossibleEntryTests(StartupTestCase):
    """An entry that can't be put in order, as older versions could leave, doesn't stop the start."""

    def test_below_a_file(self):
        self.have("/todo", "/to do/", "/to do/2026/", "/to do/2026/a", "/z")
        self.mirror.remove_tree("/to do/2026")
        for path in ("/to do/2026", "/to do/2026/a"):
            self.state.conn.execute(
                "UPDATE entries SET path = ?, parent_path = ? WHERE path = ?",
                (path.replace("to do", "todo"), path.replace("to do", "todo").rsplit("/", 1)[0], path),
            )
        self.state.conn.commit()
        self.mirror.remove_file("/z")
        self.restart()
        self.assertEqual([entry["path"] for entry in self.state.list_entries()], ["/to do", "/todo", "/z"])
        self.assertEqual(self.mirror.stat_local("/z").st_size, 2)
        self.assert_everywhere({
            "/to do": None, "/to do/2026": None, "/to do/2026/a": b"/to do/2026/a", "/todo": b"/todo", "/z": b"/z",
        })

    def test_of_another_type(self):
        self.have("/A/", "/b")
        self.mirror.remove_dir("/A")
        self.mirror.write("/A", b"the only copy", 0)
        self.mirror.remove_file("/b")
        self.mirror.ensure_dir("/b")
        self.mirror.write("/b/x", b"x", 0)
        self.restart()
        self.assertEqual(self.mirror.read("/A", 100, 0), b"the only copy")
        self.crawl()
        local = self.local()
        copies = sorted(path for path in local if ".local-conflict-" in path)
        self.assert_everywhere({
            "/A": None, "/b": b"/b", copies[0]: b"the only copy", copies[1]: None, copies[1] + "/x": b"x",
        })

    def test_full_disk_does_stop_it(self):
        self.have("/A/")
        self.mirror.remove_dir("/A")
        with patch.object(self.mirror, "ensure_dir", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                self.engine._reconcile_persistent_cache()
        self.assertTrue(self.state.get_entry("/A"))


class OlderVersionTestCase(StartupTestCase):
    def upgrade(self, **entries):
        """Start on what an older version has left, after the given changes to entries."""
        for path, values in entries.items():
            self.state.upsert_entry({**self.state.get_entry(path), **values})
        with self.state.transaction():
            self.state.conn.execute("PRAGMA user_version = 0")
        self.restart()


class FailedSaveTests(OlderVersionTestCase):
    """A save by renaming a file over another failed in older versions, after the mirror had the new contents."""

    DELETED = {"tombstone": True, "dirty": True}

    def test_over_a_downloaded_file(self):
        self.have("/a", "/b")
        item = self.cloud.find("/a")
        self.mirror.write("/a", b"the only copy", 0)
        self.mirror.remove_file("/b")
        self.upgrade(**{"/a": self.DELETED, "/b": self.DELETED})
        self.assertEqual(self.read("/a"), b"the only copy")
        self.assert_everywhere({"/a": b"the only copy"})
        self.assertEqual(self.cloud.find("/a"), item)

    def test_over_a_file_that_is_not_downloaded(self):
        self.have_placeholders("/a", "/touched")
        self.mirror.remove_file("/a")
        self.mirror.write("/a", b"the only copy", 0)
        self.upgrade(**{path: {"dirty": True} for path in ("/a", "/touched")})
        self.assert_everywhere({"/a": b"the only copy", "/touched": b"/touched"})

    def test_over_a_file_that_icloud_does_not_have_any_more(self):
        self.have_placeholders("/a")
        del self.cloud.items[self.cloud.find("/a")]
        self.state.clear_remote_identity("/a")
        self.mirror.remove_file("/a")
        self.mirror.write("/a", b"the only copy", 0)
        self.upgrade()
        self.assert_everywhere({"/a": b"the only copy"})

    def test_over_a_folder(self):
        for tombstone in (True, False):
            with self.subTest(tombstone=tombstone):
                self.have("/A/")
                self.mirror.remove_dir("/A")
                self.mirror.write("/A", b"the only copy", 0)
                self.upgrade(**{"/A": {"dirty": True, "tombstone": tombstone}})
                self.assert_everywhere({"/A": b"the only copy"})
                self.remove("/A")
                self.assert_everywhere({})

    def test_folder_over_a_deleted_one(self):
        self.have("/build/", "/build/x", "/new/", "/new/edited")
        self.mirror.write("/new/edited", b"the only copy", 0)
        self.mirror.write("/new/added", b"added", 0)
        self.mirror.remove_tree("/build")
        self.mirror.rename_path("/new", "/build")
        self.upgrade(**{path: self.DELETED for path in ("/build", "/build/x")})
        self.assert_everywhere({
            "/build": None, "/build/added": b"added", "/build/edited": b"the only copy",
            "/new": None, "/new/edited": b"/new/edited",
        })

    def test_is_looked_for_only_once(self):
        self.have("/a", "/A/")
        self.upgrade()
        self.assertFalse(self.state.is_from_older_version())
        self.state.mark_tombstone("/a")
        self.restart()
        self.assertTrue(self.state.get_entry("/a")["tombstone"])


class UnknownVersionTests(OlderVersionTestCase):
    """Older versions could take the contents here for those iCloud has, although they differ."""

    def check_kept(self, path, here, on_icloud):
        self.crawl()
        self.engine.sync_dirty_entries()
        copy = next(found for found in self.local() if ".local-conflict-" in found)
        self.assert_everywhere({path: on_icloud, copy: here})
        self.remove(copy)
        self.assert_everywhere({path: on_icloud})

    def test_renamed_and_then_saved(self):
        self.have("/a")
        self.mirror.write("/a", b"saved here", 0)
        self.upgrade(**{"/a": {"local_sha256": self.mirror.file_sha256("/a")}})
        self.check_kept("/a", b"saved here", b"/a")

    def test_saved_over_a_file_that_is_not_downloaded(self):
        self.have_placeholders("/a")
        self.mirror.remove_file("/a")
        self.mirror.write("/a", b"saved here", 0)
        self.upgrade()
        self.check_kept("/a", b"saved here", b"/a")

    def test_same_contents(self):
        # iCloud reports another size for a package than that of its download.
        self.have("/package", "/a", "/Excluded/", "/Excluded/b")
        self.have_placeholders("/c")
        self.engine.exclude_paths = ["/Excluded"]
        self.upgrade(**{"/package": {"size": 1}, "/Excluded/b": {"size": 1}})
        self.assertEqual([entry["path"] for entry in self.state.list_dirty_entries()], ["/package"])
        get_file = self.cloud.get_file = Mock(side_effect=self.cloud.get_file)
        for _ in range(2):
            self.crawl()
            self.engine.sync_dirty_entries()
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(get_file.call_count, 2)  # For the comparison, and to download /c.
        self.restart()
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(self.local(), {
            "/Excluded": None, "/Excluded/b": b"/Excluded/b", "/a": b"/a", "/c": b"/c", "/package": b"/package",
        })


class UnfinishedFolderRenameTests(StartupTestCase):
    """A rename of a folder that went halfway, here or on iCloud, is finished by the next checks."""

    def test_files_that_stayed_in_the_old_folder(self):
        # An older version put them back there, and then sent the rename.
        self.have("/Old/", "/Old/a", "/Old/b")
        self.rename("/Old", "/New")
        self.engine.sync_dirty_entries()
        self.assertEqual(self.fs.mkdir("/Old", 0o755), 0)
        for path in ("/New/a", "/New/b"):
            self.mirror.rename_path(path, path.replace("New", "Old"))
            self.state.rename_tree(path, path.replace("New", "Old"), root_dirty=False)
        self.change_on_icloud("/New/b")
        self.assert_everywhere({"/New": None, "/New/a": b"/Old/a", "/New/b": b"theirs, and longer", "/Old": None})

    def test_placeholder_with_the_new_name(self):
        """The program was killed while it removed a file that wasn't downloaded."""
        self.have("/Old/", "/Old/a")
        self.have_placeholders("/New")
        with patch.object(self.mirror, "remove_tree", side_effect=SystemExit), self.assertRaises(SystemExit):
            del self.cloud.items[self.cloud.find("/New")]
            self.cloud.change("/Old", name="New")
            self.crawl()
        self.restart()
        self.assert_everywhere({"/New": None, "/New/a": b"/Old/a"})

    def test_untracked_folder_with_the_new_name(self):
        self.have("/Old/", "/Old/a")
        self.mirror.write("/New/a", b"the only copy", 0)
        self.cloud.change("/Old", name="New")
        self.crawl()
        copy = next(path for path in self.local() if ".local-conflict-" in path)
        self.assert_everywhere({
            "/New": None, "/New/a": b"/Old/a", copy: None, copy + "/a": b"the only copy",
        })


if __name__ == "__main__":
    unittest.main()
