"""Changes on other devices that meet changes here which have yet to be sent."""

import os
import time
import unittest
from unittest.mock import Mock, patch

import test_concurrent_changes
from pyicloud.exceptions import PyiCloudAPIResponseException
from requests.exceptions import ConnectTimeout, ReadTimeout

THEIRS = test_concurrent_changes.THEIRS


class OtherDeviceTestCase(test_concurrent_changes.ConcurrencyTestCase):
    def move_on_icloud(self, path, new_path):
        folder, name = os.path.split(new_path)
        renamed = {"name": name} if name != os.path.basename(path) else {}
        self.cloud.change(path, parent=self.cloud.find(folder), **renamed)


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


class OppositeMoveTests(OtherDeviceTestCase):
    """A folder is moved into another one here, while another device moves that one into the first."""

    def test_the_other_device_wins(self):
        self.have("/A/", "/A/a", "/A/sub/", "/B/", "/B/b", "/B/sub/")
        for place in ("/A/B", "/A/sub/B"):
            for checks_first in (False, True):
                with self.subTest(place=place, checks_first=checks_first):
                    self.rename("/A", "/B/sub/mine")
                    self.write("/B/sub/mine/new", b"new")
                    self.move_on_icloud("/B", place)
                    if checks_first:
                        self.crawl()
                    self.assert_everywhere({
                        "/A": None, "/A/a": b"/A/a", "/A/new": b"new", "/A/sub": None,
                        place: None, place + "/b": b"/B/b", place + "/sub": None,
                    })
                    self.rename(place, "/B")
                    self.remove("/A/new")
                    self.settle()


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

    def test_unsent_changes_in_it_are_kept(self):
        self.trash("/Old")
        self.write("/Dir/y", b"mine")
        self.move_into_it()
        self.crawl()
        self.assert_contents(b"mine")


class ChangesInDeletedFolderTests(OtherDeviceTestCase):
    """Something is sent to a folder that another device has deleted, or the folder above it, or is deleting."""

    def setUp(self):
        super().setUp()
        self.have("/P/", "/P/sub/", "/P/sub/x", "/P/sub/y", "/Work/", "/Work/a", "/Work/d/", "/Work/d/e", "/f")
        self.engine.request_remote_refresh = Mock()

    def each_change(self):
        for change, kept in (
            (lambda: self.write("/P/sub/new", b"mine"), {"/P": None, "/P/sub": None, "/P/sub/new": b"mine"}),
            (lambda: self.write("/P/sub/x", b"mine"), {"/P": None, "/P/sub": None, "/P/sub/x": b"mine"}),
            (lambda: self.fs.mkdir("/P/sub/New", 0o755), {"/P": None, "/P/sub": None, "/P/sub/New": None}),
            (lambda: self.rename("/f", "/P/sub/f"), {"/P": None, "/P/sub": None, "/P/sub/f": b"/f"}),
            (lambda: self.rename("/Work", "/P/sub/W"), {
                "/P": None, "/P/sub": None, "/P/sub/W": None, "/P/sub/W/a": b"/Work/a",
                "/P/sub/W/d": None, "/P/sub/W/d/e": b"/Work/d/e",
            }),
            (lambda: self.rename("/P/sub/x", "/x"), {"/x": b"/P/sub/x"}),
        ):
            with self.subTest(kept=kept):
                yield change
                self.settle()
                tree = self.cloud.tree()
                for path in list(tree):
                    if path.startswith(("/Work", "/f")) and path not in kept:
                        del tree[path]
                self.assertEqual(tree, kept)
                for path in list(self.local()):
                    if path.count("/") == 1:
                        self.remove(path)
                self.settle()
                self.have("/P/", "/P/sub/", "/P/sub/x", "/P/sub/y", "/Work/", "/Work/a", "/Work/d/", "/Work/d/e", "/f")
                self.engine.request_remote_refresh.reset_mock()

    def test_deleted_before(self):
        for change in self.each_change():
            change()
            self.delete_on_icloud("/P")
            self.cloud.log.clear()
            for _ in range(3):
                self.engine.sync_dirty_entries()
            self.assertEqual(self.cloud.log, [])
            self.engine.request_remote_refresh.assert_called_once_with()

    def test_no_answer_about_the_folder_once(self):
        """Nothing is sent to it before iCloud was asked again, as a restart after that would lose it."""
        self.now = time.monotonic()
        for known in (False, True):
            with self.subTest(known=known), patch("driver.time.monotonic", lambda: self.now):
                self.engine.UPLOAD_RETRY_SECONDS = 60
                self.write("/P/sub/new", b"mine")
                self.write("/Work/a", b"changed")
                self.delete_on_icloud("/P")
                if known:
                    self.engine.sync_dirty_entries()
                details, folder = self.cloud.details, self.state.get_entry("/P")["remote_drivewsid"]

                def answer(ids):
                    if folder in ids:
                        raise ReadTimeout("no answer")
                    return details(ids)

                self.cloud.log.clear()
                with patch.object(self.cloud, "details", answer):
                    self.engine.sync_dirty_entries()
                    self.engine.sync_dirty_entries()
                self.assertEqual(self.cloud.log, [] if known else [("update", "/Work/a")])
                self.now += 61
                self.engine.sync_dirty_entries()
                self.assertNotIn("/P/sub/new", [path for _what, path in self.cloud.log])
                self.settle()
                self.assertEqual(self.cloud.tree()["/P/sub/new"], b"mine")
                self.remove("/P/sub/new")
                self.settle()

    def test_deleted_meanwhile(self):
        for change in self.each_change():
            change()
            send = self.engine._send_entries

            def delete_first(entries):
                self.delete_on_icloud("/P")
                send(entries)

            with patch.object(self.engine, "_send_entries", delete_first):
                self.engine.sync_dirty_entries()

    def test_file_moved_there_but_not_yet_on_icloud(self):
        self.write("/f", b"sent before")
        send = self.engine._send_entries

        def send_then_move(entries):
            send(entries)
            self.rename("/f", "/P/sub/f")
            self.write("/P/sub/f", b"changed again")
            self.delete_on_icloud("/P")
            return True

        with patch.object(self.engine, "_send_entries", send_then_move):
            self.engine.sync_dirty_entries()
        self.settle()
        self.assertEqual(self.local(), {
            "/P": None, "/P/sub": None, "/P/sub/f": b"changed again",
            "/Work": None, "/Work/a": b"/Work/a", "/Work/d": None, "/Work/d/e": b"/Work/d/e",
        })

    def test_found_by_another_check(self):
        for look in (lambda: self.engine._refresh_folders(["/P"]), self.engine.initial_scan):
            with self.subTest(look=look):
                self.write("/P/sub/new", b"mine")
                send = self.engine._send_entries
                with patch.object(self.engine, "_send_entries", lambda entries: (send(entries), look())):
                    with patch.object(self.cloud, "commit", self.delete_then_add):
                        self.engine.sync_dirty_entries()
                self.settle()
                self.assertEqual(self.cloud.tree()["/P/sub/new"], b"mine")
                self.remove("/P/sub/new")
                self.settle()

    def test_item_that_is_not_synced(self):
        """A crash can leave one behind, or a failed save by an older version."""
        for name, look in ("one", lambda: self.engine._refresh_folders(["/P/sub"])), ("two", self.crawl):
            with self.subTest(name=name):
                self.mirror.write_atomic_bytes("/P/sub/" + name, b"mine")
                self.mirror.write_atomic_bytes("/P/sub/Folder %s/file" % name, b"mine too")
                self.delete_on_icloud("/P/sub")
                look()
                self.settle()
                self.assertEqual(
                    {path: body for path, body in self.cloud.tree().items() if path.startswith("/P/")},
                    {"/P/sub": None, "/P/sub/" + name: b"mine",
                     "/P/sub/Folder " + name: None, "/P/sub/Folder %s/file" % name: b"mine too"},
                )

    def delete_then_add(self, *args, **kwargs):
        self.delete_on_icloud("/P")
        return type(self.cloud).commit(self.cloud, *args, **kwargs)

    def test_what_is_in_a_moved_folder_is_not_listed(self):
        """Only the folders above the moved one can be deleted ones."""
        self.have(*["/Work/%d/" % number for number in range(30)], *["/Work/%d/x" % number for number in range(30)])
        self.rename("/Work", "/P/sub/W")
        self.write("/P/sub/W/29/x", b"mine")
        with patch.object(self.engine, "_request_folders", wraps=self.engine._request_folders) as request:
            self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree()["/P/sub/W/29/x"], b"mine")
        listed = [len(call.args[0]) for call in request.call_args_list]
        self.assertLess(sum(listed), 12, listed)

    def test_sync_now(self):
        self.write("/P/sub/new", b"mine")
        self.delete_on_icloud("/P")
        self.engine.listed_at.clear()  # That was long ago.
        self.assertTrue(self.engine.run_manual_sync()["ok"])
        self.assertEqual(self.cloud.tree()["/P/sub/new"], b"mine")


class FolderThatCannotBeListedTests(OtherDeviceTestCase):
    """iCloud gives no answer about one folder, so it can't be checked whether it was deleted."""

    FAILURES = (
        ConnectTimeout("timed out"), PyiCloudAPIResponseException("broken", 500), PyiCloudAPIResponseException("no", 503),
    )

    def setUp(self):
        super().setUp()
        del self.engine.UPLOAD_RETRY_SECONDS
        self.engine.THROTTLED_RETRY_SECONDS = 0
        self.engine.request_remote_refresh = Mock()
        self.now = time.monotonic()
        clock = patch("driver.time.monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.have("/Big/", "/Big/sub/", "/Big/sub/f", "/Big/x", "/Other/", "/Other/g", "/P/", "/P/f", "/top")
        self.bad = self.cloud.find("/Big")

    def cannot_list(self, failure):
        """Have each request fail that asks about /Big; return the list of how many were asked about at once."""
        post, asked = type(self.cloud).post, []

        def fail(url, json=None, **kwargs):
            about = json["items"] if "retrieveItemDetails" in url and isinstance(json, dict) else json
            if isinstance(about, list):
                asked.append(len(about))
                if self.bad in [item["drivewsid"] for item in about]:
                    raise failure
            return post(self.cloud, url, json=json, **kwargs)

        self.cloud.post = fail
        return asked

    def passes(self, seconds):
        for _ in range(seconds // 30):
            self.now += 30
            self.engine.sync_dirty_entries()

    def test_everything_is_sent(self):
        for failure in self.FAILURES:
            with self.subTest(failure=failure):
                self.cloud.post = type(self.cloud).post.__get__(self.cloud)
                body = str(failure).encode()
                for path in ("/Big/sub/f", "/Big/x", "/Other/g", "/top"):
                    self.write(path, body)
                self.cannot_list(failure)
                self.passes(600)
                tree = self.cloud.tree()
                self.assertEqual({tree[path] for path in ("/Big/sub/f", "/Big/x", "/Other/g", "/top")}, {body})
                self.assertEqual(self.state.list_dirty_entries(), [])
                self.assertIn("/Big", str(self.engine.logger.warning.call_args_list))

    def test_folder_above_it_renamed(self):
        for failure in self.FAILURES:
            with self.subTest(failure=failure):
                old, new = ("/Big", "/New") if self.mirror.exists("/Big") else ("/New", "/Big")
                self.bad = self.cloud.find(old + "/sub")
                self.rename(old, new)
                self.cannot_list(failure)
                self.write("/Other/g", new.encode())
                self.passes(600)
                self.assertEqual(self.cloud.tree()["/Other/g"], new.encode())
                self.assertEqual(self.state.list_dirty_entries(), [])

    def test_it_is_seldom_asked_about(self):
        for failure in self.FAILURES:
            with self.subTest(failure=failure):
                self.write("/Big/sub/f", str(failure).encode())
                asked = self.cannot_list(failure)
                self.passes(6 * 3600)
                self.assertLess(len(asked), 60)

    def test_sent_again_if_it_was_deleted(self):
        for failure in self.FAILURES:
            with self.subTest(failure=failure):
                self.write("/Big/sub/f", b"mine")
                self.write("/P/f", b"mine too")
                commit = type(self.cloud).commit

                def delete_first(command):
                    self.delete_on_icloud("/Big")
                    self.cloud.commit = commit.__get__(self.cloud)
                    return self.cloud.commit(command)

                self.cloud.commit = delete_first
                self.cannot_list(failure)
                self.passes(600)
                self.cloud.post = type(self.cloud).post.__get__(self.cloud)
                self.delete_on_icloud("/P")  # That was checked, so this is later.
                self.passes(3600)
                self.engine.request_remote_refresh.assert_called()
                self.settle()
                tree = self.cloud.tree()
                self.assertEqual(tree["/Big/sub/f"], b"mine")
                self.assertNotIn("/P", tree)
                self.have("/P/", "/P/f")
                self.bad = self.cloud.find("/Big")

    def test_offline(self):
        self.write("/Big/sub/f", b"mine")
        with patch.object(self.cloud, "post", Mock(side_effect=ConnectionError("offline"))) as post:
            self.assertRaises(ConnectionError, self.engine.sync_dirty_entries)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.engine.unanswered, {})


class DeletedInConflictCopyTests(OtherDeviceTestCase):
    """A folder was renamed here to a name that another device has used, and something in it was deleted here."""

    def setUp(self):
        super().setUp()
        self.have("/D/", "/D/keep", "/D/E/", "/D/E/x", "/M/", "/M/f")

    def test_deleted_in_it(self):
        self.rename("/D", "/C")
        self.remove("/C/E")
        self.cloud.add("/C", THEIRS)
        self.crawl()
        self.settle()
        conflict_copy = next(path for path in self.local() if path.startswith("/C.local-conflict"))
        self.assertEqual(self.mirror.listdir(conflict_copy), ["keep"])

    def test_moved_into_it_and_deleted(self):
        self.rename("/M", "/D/E/M")
        self.rename("/D", "/C")
        self.trash("/C/E")
        self.cloud.add("/C", THEIRS)
        self.crawl()
        self.settle()
        self.assertFalse([path for path in self.local() if path.endswith(("/M", "/M/f"))])


class RenamedTwiceTests(OtherDeviceTestCase):
    """A folder was renamed or moved here and on another device: the name and place that it got here are kept."""

    def test_before_the_next_check_or_after_it(self):
        self.have("/X/", "/Y/")
        for check_first in (True, False):
            for mine in ("/mine", "/X/F"):
                for theirs in ("/theirs", "/Y/F"):
                    with self.subTest(check_first=check_first, mine=mine, theirs=theirs):
                        self.have("/F/", "/F/a", "/F/sub/", "/F/sub/b", "/F/c")
                        self.rename("/F", mine)
                        self.write(mine + "/a", b"changed")
                        self.remove(mine + "/c")
                        self.move_on_icloud("/F", theirs)
                        self.cloud.add(theirs + "/new", THEIRS)
                        if check_first:
                            self.assertEqual(self.crawl()["conflicts"], 0)
                            self.settle()
                            self.assertIn(mine, self.cloud.tree())
                        else:
                            self.settle()
                        files = {path.rpartition("/")[2]: body for path, body in self.cloud.tree().items() if body}
                        self.assertEqual(files, {"a": b"changed", "b": b"/F/sub/b", "new": THEIRS})
                        self.assertNotIn("upload", [what for what, _path in self.cloud.log])
                        for path in [path for path in self.local() if path.endswith(("/mine", "/theirs", "/F", "F2"))]:
                            self.remove(path)
                        self.settle()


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


class DeletedFolderWithChangesTests(OtherDeviceTestCase):
    """A file is renamed or changed on another device, moved out of its folder here, and the folder is deleted."""

    def setUp(self):
        super().setUp()
        self.have("/A/", "/A/x", "/A/y")

    def each_case(self):
        for delete in (self.remove, self.trash):
            for used_again in (False, True):
                with self.subTest(delete=delete, used_again=used_again):
                    self.rename("/A/x", "/x")
                    delete("/A")
                    new = [b"new"] if used_again else []
                    if used_again:
                        self.assertEqual(self.fs.mkdir("/A", 0o755), 0)
                        self.write("/A/new", b"new")
                    yield new
                    for path in list(self.local()):
                        if self.mirror.exists(path):
                            self.remove(path)
                    self.mirror.remove_tree(self.TRASH + "/files/A")
                    self.settle()
                    self.have("/A/", "/A/x", "/A/y")

    def test_renamed(self):
        for new in self.each_case():
            self.move_on_icloud("/A/x", "/A/x-final")
            self.assert_contents(b"/A/x", *new)

    def test_renamed_and_changed(self):
        for new in self.each_case():
            self.move_on_icloud("/A/x", "/A/x-final")
            self.change_on_icloud("/A/x-final")
            self.assert_contents(THEIRS, *new)

    def test_renamed_and_changed_here_too(self):
        for new in self.each_case():
            self.move_on_icloud("/A/x", "/A/x-final")
            self.change_on_icloud("/A/x-final")
            self.write("/x", b"mine")
            self.assert_contents(b"mine", THEIRS, *new)


class RenamedOnICloudTests(OtherDeviceTestCase):
    """To iCloud, a renamed file is a new version. Only its size and time say that its contents are the same."""

    def setUp(self):
        super().setUp()
        self.have("/a", "/D/")
        self.downloads = patch.object(self.cloud, "get_file", wraps=self.cloud.get_file).start()
        self.addCleanup(patch.stopall)

    def test_not_changed_here(self):
        for new in ("/b", "/D/c", "/d"):
            self.move_on_icloud(next(path for path, body in self.cloud.tree().items() if body), new)
            self.assert_everywhere({"/D": None, new: b"/a"})
        self.downloads.assert_not_called()

    def test_changed_here(self):
        for sync_first in (False, True):
            with self.subTest(sync_first=sync_first):
                self.write("/a", b"mine")
                self.move_on_icloud("/a", "/b")
                if sync_first:
                    self.engine.sync_dirty_entries()
                self.crawl()
                self.assert_everywhere({"/D": None, "/b": b"mine"})
                self.rename("/b", "/a")
                self.settle()
        self.downloads.assert_not_called()

    def test_moved_here(self):
        self.rename("/a", "/D/a")
        self.move_on_icloud("/a", "/b")
        self.settle()
        self.assertEqual([body for body in self.cloud.tree().values() if body], [b"/a"])

    def test_deleted_here(self):
        for check_first in (False, True):
            with self.subTest(check_first=check_first):
                self.remove("/a")
                self.move_on_icloud("/a", "/b")
                if check_first:
                    self.crawl()
                self.engine.sync_dirty_entries()
                self.assertEqual(self.cloud.tree(), {"/D": None})
                self.assert_everywhere({"/D": None})
                self.have("/a")
        self.downloads.reset_mock()

    def test_changed_too(self):
        for path, new, body in (("/a", "/b", THEIRS), ("/b", "/c", THEIRS[::-1])):
            self.change_on_icloud(path, body)
            self.move_on_icloud(path, new)
            self.assert_everywhere({"/D": None, new: body})

    def test_changed_before_this_computer_renames_it(self):
        """Then the version that the rename makes isn't the one that is here."""
        self.rename("/a", "/b")
        rename = self.cloud.rename_items

        def change_first(*args):
            self.change_on_icloud("/a")
            return rename(*args)

        with patch.object(self.cloud, "rename_items", change_first), \
                patch.object(self.engine, "_send_contents", Mock(side_effect=RuntimeError("500"))):
            self.engine.sync_dirty_entries()
        self.assert_everywhere({"/D": None, "/b": THEIRS})

    def test_renamed_while_it_is_downloaded(self):
        self.change_on_icloud("/a")
        self.crawl_without_downloads()
        get_file = type(self.cloud).get_file

        def rename_first(*args, **kwargs):
            self.move_on_icloud("/a", "/b")
            self.crawl_without_downloads()
            return get_file(self.cloud, *args, **kwargs)

        with patch.object(self.cloud, "get_file", side_effect=rename_first) as get_file_again:
            self.engine.ensure_local_file("/a")
        get_file_again.assert_called_once()
        self.assertEqual(self.local()["/b"], THEIRS)

    def crawl_without_downloads(self):
        self.engine._apply_remote_snapshot(self.engine._crawl_remote_snapshot(), crawl_started_at=int(time.time()) + 60)


class DeletedFileTests(OtherDeviceTestCase):
    """A file is deleted here when iCloud has another version than the one that was here."""

    def setUp(self):
        super().setUp()
        self.have("/a")

    def test_changed_on_another_device(self):
        self.change_on_icloud("/a")
        self.remove("/a")
        self.assert_contents(THEIRS)

    def test_renamed_on_another_device(self):
        for check_first in (False, True):
            with self.subTest(check_first=check_first):
                self.move_on_icloud("/a", "/b")
                self.remove("/a")
                if check_first:
                    self.crawl()
                self.assert_contents()
                self.have("/a")

    def test_changed_and_renamed_to_the_name_of_a_new_file_of_the_same_size(self):
        mine = b"m" * len(THEIRS)
        self.remove("/a")
        self.write("/new", mine)
        self.change_on_icloud("/a", THEIRS)
        self.move_on_icloud("/a", "/new")
        self.assert_contents(mine, THEIRS)

    def test_uploaded_before(self):
        """The upload worked, but the answer got lost."""
        for theirs in ([], [THEIRS]):
            with self.subTest(theirs=theirs):
                self.write("/a", b"mine")
                with patch.object(self.cloud, "commit", self.commit_without_answer):
                    self.engine.sync_dirty_entries()
                if theirs:
                    self.change_on_icloud("/a")
                self.remove("/a")
                self.assert_contents(*theirs)
                self.have("/a")

    def commit_without_answer(self, command):
        type(self.cloud).commit(self.cloud, command)
        raise ConnectionError("timed out")


class MovedFileTests(OtherDeviceTestCase):
    """A file was saved here, and moved to another folder on another device, when the upload is sent."""

    def setUp(self):
        super().setUp()
        self.have("/A/", "/A/x", "/B/", "/B/C/", "/a", "/b")

    def test_moved(self):
        for old, new in ("/A/x", "/x"), ("/a", "/B/C/y"), ("/b", "/B/b"):
            self.write(old, b"mine, " + old.encode())
            self.move_on_icloud(old, new)
        self.cloud.add("/b", THEIRS)
        self.cloud.log.clear()
        self.engine.sync_dirty_entries()
        self.assertEqual(sorted(self.cloud.log), [("update", "/B/C/y"), ("update", "/B/b"), ("update", "/x")])
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.settle()
        self.assertEqual(self.cloud.tree(), {
            "/A": None, "/B": None, "/B/C": None, "/B/C/y": b"mine, /a", "/B/b": b"mine, /b",
            "/b": THEIRS, "/x": b"mine, /A/x",
        })

    def test_changed_too(self):
        self.write("/a", b"mine")
        self.move_on_icloud("/a", "/B/a")
        self.change_on_icloud("/B/a")
        self.assert_contents(b"/A/x", b"/b", b"mine", THEIRS)

    def test_moved_after_an_upload_whose_answer_got_lost(self):
        self.write("/a", b"mine")
        with patch.object(self.cloud, "commit", lambda command: (type(self.cloud).commit(self.cloud, command), 1 / 0)):
            self.engine.sync_dirty_entries()
        self.move_on_icloud("/a", "/B/a")
        self.write("/a", b"mine again")
        self.assert_contents(b"/A/x", b"/b", b"mine again")

    def test_checked_after_an_upload_whose_answer_got_lost(self):
        self.write("/a", b"mine")
        self.write("/b", b"mine too")
        with patch.object(self.cloud, "commit", lambda command: (type(self.cloud).commit(self.cloud, command), 1 / 0)):
            self.engine.sync_dirty_entries()
        self.move_on_icloud("/a", "/B/a")
        self.move_on_icloud("/b", "/c")
        self.crawl()
        self.settle()
        self.assertEqual(self.cloud.tree(), {
            "/A": None, "/A/x": b"/A/x", "/B": None, "/B/C": None, "/B/a": b"mine", "/c": b"mine too"})

    def test_deleted_here_and_given_the_name_of_an_upload_whose_answer_got_lost(self):
        self.write("/new", b"mine")
        with patch.object(self.cloud, "commit", Mock(side_effect=ConnectionError("lost"))):
            self.engine.sync_dirty_entries()
        self.remove("/b")
        self.cloud.change("/b", name="new", body=b"theirs, and longer")
        self.crawl()
        self.settle()
        tree = self.cloud.tree()
        self.assertEqual(tree.pop("/new"), b"theirs, and longer")
        self.assertIn(b"mine", tree.values())

    def test_excluded_folder_left_after_an_upload_whose_answer_got_lost(self):
        self.write("/A/x", b"mine")
        with patch.object(self.cloud, "commit", Mock(side_effect=ConnectionError("lost"))):
            self.engine.sync_dirty_entries()
        self.engine.exclude_paths = ["/hidden"]
        self.cloud.change("/A", name="hidden")
        self.crawl()
        self.move_on_icloud("/hidden/x", "/B/x")
        self.crawl()
        self.assertIn("/B/x", self.local())

    def test_moved_to_a_folder_that_was_deleted(self):
        self.write("/a", b"mine")
        self.move_on_icloud("/a", "/B/C/a")
        self.delete_on_icloud("/B")
        self.assert_contents(b"/A/x", b"/b", b"mine")


class BothChangedTests(OtherDeviceTestCase):
    """A file changes here and on another device, and only two new versions need a conflict copy."""

    def setUp(self):
        super().setUp()
        self.have("/a", "/b", "/D/")

    def each_order(self):
        """Yield a function that syncs: a check comes first, or the uploads."""
        for first in (self.crawl, self.engine.sync_dirty_entries):
            with self.subTest(first=first):
                yield first
                self.settle()
                for path in self.local():
                    if path != "/D" and self.mirror.exists(path):
                        self.remove(path)
                self.settle()
                self.have("/a", "/b")

    def assert_files(self, files):
        self.settle()
        self.assertEqual(self.cloud.tree(), {"/D": None, **files})

    def test_renamed_or_touched_here_and_changed_there(self):
        for sync in self.each_order():
            self.rename("/a", "/D/c")
            self.assertEqual(self.fs.utime("/b", (1, 1)), 0)
            self.change_on_icloud("/a")
            self.change_on_icloud("/b")
            sync()
            self.assert_files({"/D/c": THEIRS, "/b": THEIRS})

    def test_both_send_it_at_the_same_moment(self):
        """Both looked at it before, and iCloud takes the last one. The other version isn't lost, either."""
        commit = self.cloud.commit

        def commit_both(command):
            answer = commit(command)
            self.change_on_icloud("/a", mtime=int(time.time()))
            return answer

        for sync in (self.crawl, lambda: self.engine._refresh_folders(["/"])):
            with self.subTest(sync=sync):
                self.write("/a", b"mine")
                with patch.object(self.cloud, "commit", commit_both):
                    self.engine.sync_dirty_entries()
                sync()
                self.settle()
                copy = next(path for path in self.local() if path.startswith("/a.local-conflict"))
                self.assert_files({"/a": THEIRS, copy: b"mine", "/b": b"/b"})
                self.remove(copy)
                self.settle()

    def test_changed_there_after_it_was_sent(self):
        """Only a version saved before that can be one that didn't know of it, if not long before."""
        for seconds in (60, -3600):
            with self.subTest(seconds=seconds):
                self.write("/a", b"mine %d" % seconds)
                self.engine.sync_dirty_entries()
                self.change_on_icloud("/a", mtime=int(time.time()) + seconds)
                self.crawl()
                self.assert_files({"/a": THEIRS, "/b": b"/b"})

    def test_touched_here_and_changed_and_moved_there(self):
        for sync in self.each_order():
            self.assertEqual(self.fs.utime("/a", (1, 1)), 0)
            self.change_on_icloud("/a")
            self.move_on_icloud("/a", "/D/a")
            sync()
            self.assert_files({"/D/a": THEIRS, "/b": b"/b"})

    def test_changed_here_and_moved_there(self):
        for sync in self.each_order():
            self.write("/a", b"mine")
            self.move_on_icloud("/a", "/D/a")
            self.move_on_icloud("/b", "/a")
            sync()
            self.write(next(path for path, body in self.local().items() if body == b"mine"), b"again")
            self.assert_files({"/D/a": b"again", "/a": b"/b"})

    def test_moved_here_and_there(self):
        for sync in self.each_order():
            self.rename("/a", "/mine")
            self.rename("/b", "/D/mine")
            self.write("/D/mine", b"changed")
            self.move_on_icloud("/a", "/D/theirs")
            self.move_on_icloud("/b", "/theirs")
            sync()
            self.assert_contents(b"/a", b"changed")

    def test_shared_on_icloud(self):
        """That changes the etag too, but not the half of it for the contents."""
        for sync in self.each_order():
            for path in ("/a", "/b"):
                self.cloud.change(path)
            self.write("/a", b"mine")
            self.rename("/b", "/c")
            sync()
            self.assert_files({"/a": b"mine", "/c": b"/b"})

    def test_new_contents_by_way_of_another_file(self):
        """What is renamed over a file, or takes its place, or is restored, is another version of it."""
        def rename_over():
            self.write("/tmp", b"mine")
            self.engine.sync_dirty_entries()
            self.rename("/tmp", "/a")

        def replace():
            self.rename("/a", "/a~")
            self.write("/a", b"mine")
            self.remove("/a~")

        def restore():
            self.trash("/a")
            self.mirror.write_atomic_bytes(self.TRASH + "/files/a", b"mine")
            self.undo("/a")

        def restore_changed():
            self.write("/a", b"mine")
            self.trash("/a")
            self.undo("/a")

        for change in (rename_over, replace, restore, restore_changed):
            with self.subTest(change=change):
                for sync in self.each_order():
                    change()
                    self.change_on_icloud("/a")
                    sync()
                    self.assert_contents(b"mine", THEIRS, b"/b")

    def test_same_new_file_on_both(self):
        for sync in self.each_order():
            self.write("/new", b"the same")
            self.cloud.add("/new", b"the same")
            sync()
            self.assert_files({"/a": b"/a", "/b": b"/b", "/new": b"the same"})


if __name__ == "__main__":
    unittest.main()
