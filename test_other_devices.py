"""Changes on other devices that meet changes here which have yet to be sent."""

import os
import time
import unittest
from unittest.mock import patch

import test_concurrent_changes

THEIRS = test_concurrent_changes.THEIRS


class OtherDeviceTestCase(test_concurrent_changes.ConcurrencyTestCase):
    def move_on_icloud(self, path, new_path):
        folder, name = os.path.split(new_path)
        item = self.cloud.items[self.cloud.find(path)]
        item.update(parent=self.cloud.find(folder), name=name, structure=item["structure"] + 1)


class RenamedFolderTests(OtherDeviceTestCase):
    """A folder in one that was renamed here is checked before that was sent."""

    def setUp(self):
        super().setUp()
        self.have("/A/", "/A/B/", "/A/B/f", "/D/")

    def each_new_place(self):
        for place in ("/C", "/D/A"):
            with self.subTest(place=place):
                self.rename("/A", place)
                yield place
                self.rename(place, "/A")
                if not self.mirror.exists("/A/B/f"):
                    self.write("/A/B/f", b"/A/B/f")
                self.settle()

    def test_saved(self):
        for place in self.each_new_place():
            self.write(place + "/B/f", b"mine")
            self.engine._refresh_folders([place + "/B"])
            self.assertEqual(self.mirror.listdir(place + "/B"), ["f"])
            self.assert_contents(b"mine")

    def test_deleted_or_renamed(self):
        for place in self.each_new_place():
            self.remove(place + "/B/f")
            self.engine._refresh_folders([place + "/B"])
            self.assert_contents()
        self.rename("/A", "/C")
        self.rename("/C/B/f", "/C/B/g")
        self.engine._refresh_folders(["/C/B"])
        self.settle()
        self.assertEqual(self.local(), {"/C": None, "/C/B": None, "/C/B/g": b"/A/B/f", "/D": None})

    def test_checked_again_when_the_rename_was_sent(self):
        self.rename("/A", "/C")
        self.engine.sync_dirty_entries()
        self.cloud.add("/C/B/new", THEIRS)
        self.engine._refresh_folders(["/C/B"])
        self.assertTrue(self.mirror.exists("/C/B/new"))


class MovedIntoDeletedFolderTests(OtherDeviceTestCase):
    """Another device moves something into a folder that was deleted here, before that was sent."""

    def setUp(self):
        super().setUp()
        self.have("/Old/", "/Old/x", "/keep", "/Dir/", "/Dir/y")

    def move_into_it(self):
        for path in ("/keep", "/Dir"):
            self.move_on_icloud(path, "/Old" + path)

    def test_goes_with_the_folder(self):
        self.remove("/Old")
        self.move_into_it()
        self.crawl()
        self.assertEqual(self.local(), {"/Dir": None, "/Dir/y": b"/Dir/y", "/keep": b"/keep"})
        self.assert_contents()


class DeletedInConflictCopyTests(OtherDeviceTestCase):
    """A folder that was renamed here and on another device had something in it that was deleted here."""

    def setUp(self):
        super().setUp()
        self.have("/D/", "/D/keep", "/D/E/", "/D/E/x", "/M/", "/M/f")

    def test_deleted_in_it(self):
        self.rename("/D", "/C")
        self.remove("/C/E")
        self.move_on_icloud("/D", "/Z")
        self.crawl()
        self.settle()
        conflict_copy = next(path for path in self.local() if path.startswith("/C.local-conflict"))
        self.assertEqual(self.mirror.listdir(conflict_copy), ["keep"])

    def test_moved_into_it_and_deleted(self):
        self.rename("/M", "/D/E/M")
        self.rename("/D", "/C")
        self.trash("/C/E")
        self.move_on_icloud("/D", "/Z")
        self.crawl()
        self.settle()
        self.assertFalse([path for path in self.local() if path.endswith(("/M", "/M/f"))])


class WrongClockTests(OtherDeviceTestCase):
    """The clock was hours ahead when iCloud was checked, and was corrected then."""

    def test_changes_are_found(self):
        self.have("/a", "/b", "/A/", "/A/x")
        now = time.time()
        with patch("driver.time.time", lambda: now + 7 * 3600):
            self.write("/c", b"c")
            self.engine.sync_dirty_entries()
            self.engine._run_remote_refresh("test")
        self.change_on_icloud("/a")
        self.change_on_icloud("/c")
        self.move_on_icloud("/b", "/A/b")
        self.delete_on_icloud("/A/x")
        self.engine._run_remote_refresh("test")
        for path in self.state.list_unhydrated_paths():
            self.engine.ensure_local_file(path)
        self.assertEqual(self.local(), {"/A": None, "/A/b": b"/b", "/a": THEIRS, "/c": THEIRS})


class LazyWarmupTests(OtherDeviceTestCase):
    """With warmup_mode: lazy, a check doesn't have files downloaded that were never opened."""

    def test_downloads_of_a_check(self):
        self.engine.warmup_mode = "lazy"
        self.have_placeholders("/opened", "/never", "/changed")
        self.check()
        self.engine._schedule_download.assert_not_called()
        self.assertEqual(self.read("/opened"), b"/opened")
        self.change_on_icloud("/opened")
        self.change_on_icloud("/changed")
        self.move_on_icloud("/never", "/moved")
        self.check()
        self.check()
        self.assertEqual([call.args for call in self.engine._schedule_download.call_args_list], [("/opened",)])
        self.assertEqual(self.read("/changed"), THEIRS)


if __name__ == "__main__":
    unittest.main()
