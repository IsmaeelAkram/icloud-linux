"""What programs, checks of iCloud and downloads do to the same files at the same time."""

import errno
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

import test_placeholders
from driver import TRASH_PARENT_ID
from pyicloud.exceptions import PyiCloudAPIResponseException

THEIRS = b"theirs, and longer"


class ConcurrencyTestCase(test_placeholders.PlaceholderTestCase):
    def meanwhile(self, owner, name, action, before=False):
        """Have another thread do *action* once, when *owner*'s method *name* is called next.

        It gets half a second before this thread goes on. If it has to wait for
        this one until then, it is done when the test calls finish().
        """
        original = getattr(owner, name)
        self.threads = []

        def wrapped(*args, **kwargs):
            def act():
                if not self.threads:
                    self.threads.append(threading.Thread(target=action))
                    self.threads[0].start()
                    self.threads[0].join(0.5)

            if before:
                act()
            result = original(*args, **kwargs)
            if not before:
                act()
            return result

        setattr(owner, name, wrapped)
        self.addCleanup(setattr, owner, name, original)

    def finish(self):
        self.assertTrue(self.threads, "the other thread was never started")
        self.threads[0].join(10)
        self.assertFalse(self.threads[0].is_alive())

    def delete_on_icloud(self, path):
        self.cloud.items[self.cloud.find(path)]["parent"] = TRASH_PARENT_ID

    def settle(self):
        self.engine.writing.clear()  # The programs have closed their files.
        for _ in range(3):
            self.engine.sync_dirty_entries()
            self.crawl()
        self.assertEqual(self.local(), self.cloud.tree())
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual([entry["path"] for entry in self.state.list_entries()], sorted(self.local()))

    def assert_contents(self, *expected):
        """iCloud and this computer must have files with these contents, whatever their names."""
        self.settle()
        self.assertEqual(sorted(body for body in self.cloud.tree().values() if body is not None), sorted(expected))


class SavingDuringACheckTests(ConcurrencyTestCase):
    """A check that finds a new version, or a delete, while a program changes the file here."""

    def setUp(self):
        super().setUp()
        self.have("/a")

    def test_new_version_found_during_a_write(self):
        self.change_on_icloud("/a")
        self.meanwhile(self.mirror, "write", self.check)
        self.assertEqual(self.fs.write("/a", b"mine", 0), 4)
        self.finish()
        self.assert_contents(b"mine", THEIRS)

    def test_new_version_found_when_a_changed_file_is_written_again(self):
        self.write("/a", b"first")
        self.change_on_icloud("/a")
        self.meanwhile(self.mirror, "write", self.check)
        self.assertEqual(self.fs.write("/a", b"again", 0), 5)
        self.finish()
        self.assert_contents(b"again", THEIRS)

    def test_new_version_found_between_two_writes(self):
        self.have("/b", "/c")
        for path in ("/a", "/b", "/c"):
            self.assertEqual(self.fs.open(path, os.O_WRONLY), 0)
            self.assertEqual(self.fs.truncate(path, 0), 0)
            self.assertEqual(self.fs.write(path, b"mine, " + path.encode(), 0), 8)
        self.change_on_icloud("/a")
        self.change_on_icloud("/b", name="d")
        self.delete_on_icloud("/c")
        self.cloud.add("/c", THEIRS)
        for look in (self.check, self.engine.sync_dirty_entries, lambda: self.engine._refresh_folders(["/"])):
            look()
            for path in ("/a", "/b", "/c"):
                self.assertEqual(self.mirror.read(path, 100, 0), b"mine, " + path.encode())
        for path in ("/a", "/b", "/c"):
            self.assertEqual(self.fs.write(path, b" and more", 8), 9)
            self.assertEqual(self.fs.release(path, os.O_WRONLY), 0)
        self.assertEqual(self.engine.writing, {})
        self.assert_contents(*[b"mine, /a and more", b"mine, /b and more", b"mine, /c and more"] + [THEIRS] * 3)

    def test_file_is_left_alone_from_when_it_is_created_until_it_is_closed(self):
        self.assertEqual(self.fs.create("/new", os.O_CREAT | os.O_WRONLY), 0)
        self.assertEqual(self.fs.create("/tmp", os.O_CREAT | os.O_WRONLY), 0)
        self.rename("/tmp", "/a")
        self.cloud.add("/new", THEIRS)
        self.change_on_icloud("/a")
        self.check()
        for path in ("/new", "/a"):
            self.assertEqual(self.fs.write(path, b"mine, " + path.encode(), 0), 6 + len(path))
            self.assertEqual(self.fs.release(path, os.O_WRONLY), 0)
        self.assertEqual(self.engine.writing, {})
        self.assert_contents(b"mine, /new", b"mine, /a", THEIRS, THEIRS)

    def test_folder_renamed_or_replaced_on_icloud_between_two_writes(self):
        self.have("/A/", "/A/x", "/B/", "/B/x")
        for path in ("/A/x", "/B/x"):
            self.assertEqual(self.fs.write(path, b"mine, ", 0), 6)
        for old, new in (("/A", "C"), ("/B", "A")):
            self.cloud.items[self.cloud.find(old)]["name"] = new
        self.cloud.add("/B", b"a file now")
        self.check()
        for path in ("/A/x", "/B/x"):
            self.assertEqual(self.fs.write(path, b"and more" + path[:2].encode(), 6), 10)
            self.assertEqual(self.fs.release(path, os.O_WRONLY), 0)
        self.settle()
        self.assertEqual(self.cloud.tree(), {
            "/A": None, "/A/x": b"mine, and more/B", "/B": b"a file now", "/C": None, "/C/x": b"mine, and more/A",
            "/a": b"/a",
        })

    def test_file_that_was_never_seen_closed_is_checked_again_later(self):
        self.assertEqual(self.fs.write("/a", b"mine", 0), 4)
        self.change_on_icloud("/a")
        self.engine.WRITING_SECONDS = 0
        self.check()
        self.assert_contents(b"mine", THEIRS)

    def test_new_version_found_during_a_truncate(self):
        self.change_on_icloud("/a")
        self.meanwhile(self.mirror, "truncate", self.check)
        self.assertEqual(self.fs.truncate("/a", 1), 0)
        self.finish()
        self.assert_contents(b"/", THEIRS)

    def test_new_version_found_just_before_a_write_is_downloaded_first(self):
        self.change_on_icloud("/a")
        self.meanwhile(self.state, "get_entry", self.check)
        self.assertEqual(self.fs.write("/a", b"mine,", 0), 5)
        self.finish()
        self.assert_contents(b"mine,s, and longer")

    def test_new_version_found_during_a_read(self):
        self.change_on_icloud("/a")
        self.meanwhile(self.fs, "_log_file_op", self.check)
        self.assertEqual(self.fs.read("/a", 100, 0), b"/a")
        self.finish()
        self.assertEqual(self.fs.read("/a", 100, 0), THEIRS)

    def test_delete_found_during_a_write(self):
        self.delete_on_icloud("/a")
        self.meanwhile(self.mirror, "write", lambda: self.engine._refresh_folders(["/"]))
        self.assertEqual(self.fs.write("/a", b"mine", 0), 4)
        self.finish()
        self.assert_contents(b"mine")

    def test_saved_while_a_check_removes_other_files(self):
        self.have("/b", "/c/", "/c/x")
        for path in ("/a", "/b", "/c/x", "/c"):
            self.delete_on_icloud(path)
        remove_tree, saved = self.mirror.remove_tree, []

        def save_others(path):
            remove_tree(path)
            if not saved:
                saved.append(path)
                self.write("/b", b"mine")
                self.write("/c/new", b"new")

        self.mirror.remove_tree = save_others
        self.check()
        self.assertEqual(saved, ["/a"])
        self.settle()
        self.assertEqual(self.cloud.tree(), {"/b": b"mine", "/c": None, "/c/new": b"new"})

    def test_rest_of_a_file_deleted_on_icloud_is_not_made_up(self):
        self.delete_on_icloud("/a")
        self.check()
        self.assertEqual(self.fs.write("/a", b"more", 2), -errno.ENOENT)
        self.assertEqual(self.fs.truncate("/a", 2), -errno.ENOENT)
        self.assertEqual(self.local(), {})

    def test_nothing_is_created_in_a_folder_deleted_on_icloud(self):
        self.have("/A/", "/f")
        self.delete_on_icloud("/A")
        self.check()
        self.assertEqual(self.fs.create("/A/x", os.O_CREAT | os.O_WRONLY), -errno.ENOENT)
        self.assertEqual(self.fs.mkdir("/A/x", 0o755), -errno.ENOENT)
        self.assertEqual(self.fs.write("/A/x", b"x", 0), -errno.ENOENT)
        self.assertEqual(self.fs.rename("/f", "/A/x"), -errno.ENOENT)
        self.assertEqual(sorted(self.local()), ["/a", "/f"])

    def test_opened_while_another_program_writes_to_it(self):
        self.engine.revalidate_on_open, self.engine.revalidate_ttl_seconds = True, 0
        self.fs.truncate("/a", 0)
        self.fs.write("/a", b"mine", 0)
        self.engine.sync_dirty_entries()
        self.change_on_icloud("/a")
        self.assertEqual(self.read("/a"), b"mine")
        self.fs.write("/a", b" and more", 4)
        self.assert_contents(b"mine and more", THEIRS)

    def test_file_that_a_check_has_just_added_is_opened_instead_of_created(self):
        # The arguments are those that fuse-python gives.
        self.cloud.add("/b", b"theirs")
        self.cloud.add("/d", None)
        self.check()
        self.assertEqual(self.fs.create("/b", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o100664), -errno.EEXIST)
        self.assertEqual(self.fs.mknod("/b", 0o100664, 0), -errno.EEXIST)
        self.assertEqual(self.fs.mkdir("/d", 0o755), -errno.EEXIST)
        self.assertEqual(self.fs.create("/b", os.O_WRONLY | os.O_CREAT, 0o100664), 0)
        self.assertEqual(self.fs.read("/b", 100, 0), b"theirs")
        self.assertEqual(self.fs.create("/b", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o100664), 0)
        self.assertEqual(self.fs.write("/b", b"mine", 0), 4)
        self.settle()
        self.assertEqual(self.cloud.tree(), {"/a": b"/a", "/b": b"mine", "/d": None})

    def test_saved_here_and_changed_and_renamed_on_icloud_during_an_upload(self):
        self.write("/a", b"first")
        upload = self.engine._upload

        def save_again(*args):
            upload(*args)
            self.write("/a", b"second")

        def check():
            self.change_on_icloud("/a", name="c")
            self.check()

        self.engine._upload = save_again
        self.meanwhile(self.state, "note_sent", check)
        self.engine.sync_dirty_entries()
        self.finish()
        self.engine._upload = upload
        self.assert_contents(b"second", THEIRS)

    def test_renamed_and_created_again_during_an_upload(self):
        self.write("/a", b"first")
        upload = self.engine._upload

        def replace(*args):
            self.engine._upload = upload
            upload(*args)
            self.rename("/a", "/a~")
            self.write("/a", b"second")

        self.engine._upload = replace
        self.engine.sync_dirty_entries()
        ids = [entry["remote_drivewsid"] for entry in self.state.list_entries() if entry["remote_drivewsid"]]
        self.assertEqual(ids, sorted(set(ids)), "two entries for one iCloud file")
        self.settle()
        self.assertEqual({b"first", b"second"}, set(self.cloud.tree().values()))

    def test_renamed_on_icloud_while_a_move_is_sent(self):
        self.have("/B/")
        self.rename("/a", "/B/b")
        rename_items = self.cloud.rename_items

        def change_first(*args):
            self.cloud.rename_items = rename_items
            answer = rename_items(*args)
            self.change_on_icloud("/B/b", name="z")
            self.check()
            return answer

        self.cloud.rename_items = change_first
        self.engine.sync_dirty_entries()
        self.assert_contents(THEIRS)

    def test_saved_while_icloud_s_version_is_compared(self):
        self.write("/a", b"mine, and longer..")
        self.change_on_icloud("/a", b"theirs, and longer")
        get_file = self.cloud.get_file

        def save_again(*args, **kwargs):
            self.assertFalse(self.engine.apply_lock.locked(), "checks would wait for the download")
            self.cloud.get_file = get_file
            self.write("/a", b"second")
            return get_file(*args, **kwargs)

        self.cloud.get_file = save_again
        self.engine.sync_dirty_entries()
        self.assert_contents(b"second", THEIRS)

    def test_new_version_found_while_the_file_is_restored(self):
        self.trash("/a")
        self.change_on_icloud("/a")
        self.meanwhile(self.mirror, "file_sha256", self.check)
        self.undo("/a")
        self.finish()
        self.assert_contents(b"/a", THEIRS)

    def test_upload_before_a_check_finds_that_its_folder_was_deleted(self):
        self.have("/x/", "/x/old")
        self.write("/x/new", b"new")
        self.assertEqual(self.fs.mkdir("/x/made", 0o755), 0)
        self.write("/x/made/new", b"new too")
        self.delete_on_icloud("/x")
        self.assert_everywhere(
            {"/a": b"/a", "/x": None, "/x/made": None, "/x/made/new": b"new too", "/x/new": b"new"}, passes=3
        )

    def test_folder_used_again_while_a_check_from_before_its_delete_is_applied(self):
        """The check had come to the folder itself when iCloud still had it."""
        self.have("/x/", "/x/E/", "/x/E/f")
        started_at = int(time.time())
        snapshot = self.engine._crawl_remote_snapshot()
        contents = {remote_id: meta for remote_id, meta in snapshot.items() if meta["path"].startswith("/x/")}
        trash = self.cloud.move_items_to_trash

        def undone_meanwhile(*args):
            self.undo("/x")
            return trash(*args)

        def used_again_after():
            self.engine.sync_dirty_entries()
            self.assertEqual(self.fs.mkdir("/x", 0o755), 0)

        for use_again in (used_again_after, self.engine.sync_dirty_entries):
            with self.subTest(use_again=use_again):
                self.trash("/x")
                use_again()
                self.engine._apply_remote_snapshot(contents, started_at, {"complete": False})
                self.assertFalse(
                    [entry for entry in self.state._fetch_subtree("/x")
                     if entry["path"] != "/x" and entry["remote_drivewsid"]]
                )
                self.settle()
                self.mirror.remove_tree(self.TRASH + "/files/x")
                self.have("/x/E/", "/x/E/f")
                contents = {
                    remote_id: meta for remote_id, meta in self.engine._crawl_remote_snapshot().items()
                    if meta["path"].startswith("/x/")
                }
                self.cloud.move_items_to_trash = undone_meanwhile


class ChangedOnICloudDuringAnUploadTests(ConcurrencyTestCase):
    """Sending the contents of a big file takes minutes, and iCloud gives them to the file only after that."""

    def upload_while(self, action):
        self.have("/a")
        self.write("/a", b"mine")
        with patch.object(self.cloud, "_get_upload_contentws_url", lambda *args: (action(), "https://content")):
            self.engine.sync_dirty_entries()

    def test_changed(self):
        self.upload_while(lambda: self.change_on_icloud("/a"))
        self.assert_contents(b"mine", THEIRS)

    def test_deleted(self):
        self.upload_while(lambda: self.delete_on_icloud("/a"))
        self.assert_contents(b"mine")

    def test_renamed(self):
        self.upload_while(lambda: self.cloud.items[self.cloud.find("/a")].update(name="b", structure=5))
        self.settle()
        self.assertEqual(self.cloud.tree(), {"/b": b"mine"})


class NotListedTests(ConcurrencyTestCase):
    """What a check doesn't find isn't always deleted on iCloud."""

    def move_on_icloud(self, path, folder):
        item = self.cloud.items[self.cloud.find(path)]
        item.update(parent=self.cloud.find(folder), structure=item["structure"] + 1)

    def check_while(self, path, action):
        """Run a crawl, and do *action* when that has listed the folder at *path*."""
        remote_id, answer = self.cloud.find(path), self.cloud.get_node_data

        def get_node_data(asked, *args):
            data = answer(asked, *args)
            if asked == remote_id:
                action()
            return data

        with patch.object(self.engine, "_list_ahead", return_value=({}, None)), \
                patch.object(self.cloud, "get_node_data", get_node_data):
            snapshot = self.engine._crawl_remote_snapshot()
        return self.engine._apply_remote_snapshot(snapshot)

    def test_folders_outside_sync_paths(self):
        self.have("/A/", "/A/x", "/B/", "/B/x", "/B/sub/", "/B/sub/edited")
        self.write("/B/sub/edited", b"mine")
        self.engine.sync_paths = ["/A"]
        for _ in range(3):
            self.check()
        self.assertEqual(self.local(), {**self.cloud.tree(), "/B/sub/edited": b"mine"})
        self.engine.sync_paths = None
        self.assert_everywhere({
            "/A": None, "/A/x": b"/A/x", "/B": None, "/B/x": b"/B/x", "/B/sub": None, "/B/sub/edited": b"mine",
        })

    def test_folder_moved_to_where_checks_do_not_look(self):
        self.have("/A/", "/A/sub/", "/A/sub/x", "/B/")
        self.engine.sync_paths = ["/A"]
        self.move_on_icloud("/A/sub", "/B")
        self.check()
        self.check()
        self.assertEqual(self.local(), {"/A": None, "/B": None})

    def test_folder_moved_during_the_crawl(self):
        self.have("/A/", "/B/", "/B/sub/", "/B/sub/x", "/B/sub/y", "/B/sub/deeper/", "/B/sub/deeper/z")
        self.write("/B/sub/x", b"mine")
        before = self.local()
        self.check_while("/A", lambda: self.move_on_icloud("/B/sub", "/A"))
        self.assertEqual(self.local(), before)
        self.check()
        self.assertTrue(self.is_downloaded("/A/sub/y"))
        self.assert_everywhere({
            "/A": None, "/A/sub": None, "/A/sub/deeper": None, "/A/sub/deeper/z": b"/B/sub/deeper/z",
            "/A/sub/x": b"mine", "/A/sub/y": b"/B/sub/y", "/B": None,
        })

    def test_nothing_is_removed_if_icloud_cannot_be_asked(self):
        self.have("/A/", "/A/x", "/f")
        self.delete_on_icloud("/A")
        self.delete_on_icloud("/f")
        snapshot = self.engine._crawl_remote_snapshot()
        with patch.object(self.engine, "_request_folders", side_effect=ConnectionError("offline")):
            with self.assertRaises(ConnectionError):
                self.engine._apply_remote_snapshot(snapshot)
        self.assertEqual(self.local(), {"/A": None, "/A/x": b"/A/x", "/f": b"/f"})
        self.assertFalse(self.engine.apply_lock.locked())
        self.assert_everywhere({})

    def test_moved_between_two_opened_folders(self):
        for folders in (["/A", "/B"], ["/B", "/A"]):
            with self.subTest(folders=folders):
                self.have("/A/", "/B/", "/A/x", "/A/sub/", "/A/sub/y")
                self.move_on_icloud("/A/x", "/B")
                self.move_on_icloud("/A/sub", "/B")
                self.engine._refresh_folders(folders)
                moved = {"/A": None, "/B": None, "/B/x": b"/A/x", "/B/sub": None, "/B/sub/y": b"/A/sub/y"}
                self.assertEqual(self.local(), moved)
                self.assertTrue(self.is_downloaded("/B/x"))
                self.assert_everywhere(moved)
                self.remove("/A")
                self.remove("/B")
                self.assert_everywhere({})

    def test_moved_out_of_an_opened_folder_that_was_deleted(self):
        self.have("/A/", "/A/x", "/A/y", "/B/")
        self.move_on_icloud("/A/x", "/B")
        self.delete_on_icloud("/A")
        self.engine._refresh_folders(["/A", "/B"])
        self.assertEqual(self.local(), {"/B": None, "/B/x": b"/A/x"})


class ReplacedFileTests(ConcurrencyTestCase):
    """A file that isn't downloaded, and that an app on another device saved as a new one."""

    def setUp(self):
        super().setUp()
        self.have_placeholders("/a", "/D/", "/D/b")
        answer = self.cloud.get_file

        def get_file(remote_id, *args, **kwargs):
            if self.cloud.path(remote_id).startswith(TRASH_PARENT_ID):
                raise PyiCloudAPIResponseException("Document deleted", 409)
            return answer(remote_id, *args, **kwargs)

        self.cloud.get_file = Mock(side_effect=get_file)

    def replace(self, path):
        self.delete_on_icloud(path)
        self.cloud.add(path, THEIRS)

    def test_opened(self):
        before = self.engine._crawl_remote_snapshot()
        self.replace("/a")
        self.assertEqual(self.read("/a"), THEIRS)
        self.assertIsNone(self.engine.auth_expired_since)
        # A crawl that is applied only now listed the old one.
        self.engine._apply_remote_snapshot(before, crawl_started_at=1)
        self.assertEqual(self.read("/a"), THEIRS)
        self.assertEqual(self.cloud.get_file.call_count, 2)
        self.assert_everywhere({"/D": None, "/D/b": b"/D/b", "/a": THEIRS})

    def test_touched_or_in_a_folder_renamed_here(self):
        self.assertEqual(self.fs.utime("/a", (1, 1)), 0)
        self.replace("/a")
        self.rename("/D", "/E")
        self.replace("/D/b")
        self.assertEqual(self.read("/a"), THEIRS)
        self.assertEqual(self.read("/E/b"), THEIRS)
        self.assert_everywhere({"/E": None, "/E/b": THEIRS, "/a": THEIRS})

    def test_deleted_and_not_replaced(self):
        self.delete_on_icloud("/a")
        self.assertEqual(self.read("/a"), -errno.EIO)
        self.assertEqual(self.cloud.get_file.call_count, 1)

    def test_name_taken_by_a_file_that_is_known_here(self):
        for path, name in (("/a", "c"), ("/D/b", "a")):
            item = self.cloud.items[self.cloud.find(path)]
            item.update(name=name, parent=self.cloud.find("/"), structure=2)
        self.cloud.items[self.cloud.find("/c")]["parent"] = TRASH_PARENT_ID
        self.assertEqual(self.read("/a"), -errno.EIO)
        self.assert_everywhere({"/D": None, "/a": b"/D/b"})

    def test_renamed_here_to_a_name_that_another_file_has(self):
        self.rename("/a", "/c")
        self.delete_on_icloud("/a")
        self.cloud.add("/c", THEIRS)
        self.assertEqual(self.read("/c"), -errno.EIO)


class DownloadTests(ConcurrencyTestCase):
    """What happens to a file while it is being downloaded."""

    def setUp(self):
        super().setUp()
        self.have_placeholders("/A/", "/A/x")

    def during_download(self, action):
        get_file = self.cloud.get_file

        def respond(*args, **kwargs):
            answer = get_file(*args, **kwargs).iter_content(1)

            def chunks(_size):
                yield from answer
                self.cloud.get_file = get_file
                action()

            return Mock(iter_content=chunks)

        self.cloud.get_file = respond

    def test_new_version_found(self):
        self.during_download(lambda: (self.change_on_icloud("/A/x"), self.check()))
        self.assertEqual(self.read("/A/x"), THEIRS)
        self.assertEqual(self.fs.write("/A/x", b"T", 0), 1)
        self.assertEqual(self.fs.release("/A/x", os.O_WRONLY), 0)
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree()["/A/x"], b"T" + THEIRS[1:])

    def test_fails_if_it_never_stays_the_same(self):
        get_file = self.cloud.get_file

        def change_each_time(*args, **kwargs):
            answer = get_file(*args, **kwargs)
            self.change_on_icloud("/A/x")
            self.check()
            return answer

        self.cloud.get_file = change_each_time
        self.assertEqual(self.fs.open("/A/x", os.O_RDONLY), -errno.EIO)
        self.assertFalse(self.is_downloaded("/A/x"))

    def test_deleted_here(self):
        self.during_download(lambda: self.remove("/A/x"))
        self.engine.ensure_local_file("/A/x")
        self.assertEqual(self.local(), {"/A": None})
        self.assert_everywhere({"/A": None})

    def test_folder_deleted_on_icloud(self):
        self.during_download(lambda: (self.delete_on_icloud("/A"), self.check()))
        self.engine.ensure_local_file("/A/x")
        self.assertEqual(self.local(), {})

    def test_renamed_here(self):
        self.during_download(lambda: self.rename("/A/x", "/A/y"))
        self.engine.ensure_local_file("/A/x")
        self.assertEqual(self.local(), {"/A": None, "/A/y": b"/A/x"})
        self.assertTrue(self.is_downloaded("/A/y"))
        self.assert_everywhere({"/A": None, "/A/y": b"/A/x"})

    def test_folder_renamed_here(self):
        self.during_download(lambda: self.rename("/A", "/B"))
        self.engine.ensure_local_file("/A/x")
        self.assert_everywhere({"/B": None, "/B/x": b"/A/x"})

    def test_saved_over(self):
        def save():
            self.write("/tmp", b"mine")
            self.rename("/tmp", "/A/x")

        self.during_download(save)
        self.engine.ensure_local_file("/A/x")
        self.assert_everywhere({"/A": None, "/A/x": b"mine"})

    def test_failed_download_of_a_new_version_does_not_turn_zeros_into_contents(self):
        self.engine.ensure_local_file("/A/x")
        self.engine.revalidate_on_open = True
        self.engine.revalidate_ttl_seconds = 0  # It has just been listed.
        self.change_on_icloud("/A/x")

        def change_again_and_fail(*args, **kwargs):
            self.change_on_icloud("/A/x", b"newest")
            self.check()
            raise ConnectionError("offline")

        get_file, self.cloud.get_file = self.cloud.get_file, change_again_and_fail
        self.assertFalse(self.engine.revalidate_file("/A/x"))
        self.assertFalse(self.is_downloaded("/A/x"))
        self.cloud.get_file = get_file
        self.assertEqual(self.read("/A/x"), b"newest")


class NameInUseTests(ConcurrencyTestCase):
    """Something gets a name on iCloud that something else still has here."""

    def rename_on_icloud(self, **names):
        """Give items, each by its path with "_" for "/", another name in the same folder, all at once."""
        found = {self.cloud.find("/" + path.replace("_", "/")): name for path, name in names.items()}
        for remote_id, name in found.items():
            self.cloud.items[remote_id]["name"] = name
            self.cloud.items[remote_id]["structure"] += 1

    def each_check(self):
        """Yield a crawl and a check of the opened folder, starting anew for each."""
        for check in (self.check, lambda: self.engine._refresh_folders(["/"])):
            yield check
            for path in list(self.local()):
                if self.mirror.exists(path):
                    self.remove(path)
            self.assert_everywhere({})

    def test_file_with_changes_here(self):
        for check in self.each_check():
            self.have("/a", "/b", "/z")
            self.write("/b", b"mine")
            self.delete_on_icloud("/b")
            self.delete_on_icloud("/z")
            self.rename_on_icloud(a="b")
            check()
            self.assertEqual(len(self.mirror.listdir("/")), 3, "the trash, b and a conflict copy")
            self.assert_contents(b"/a", b"mine")
            self.assertEqual(self.cloud.tree()["/b"], b"/a")

    def test_files_that_move_up(self):
        for check in self.each_check():
            self.have("/a", "/b", "/c", "/d")
            self.write("/b", b"mine")
            self.delete_on_icloud("/d")
            self.rename_on_icloud(a="b", b="c", c="d")
            check()
            self.settle()
            self.assertEqual(self.cloud.tree(), {"/b": b"/a", "/c": b"mine", "/d": b"/c"})

    def test_swapped_files(self):
        for check in self.each_check():
            self.have("/a", "/b")
            self.cloud.log.clear()
            self.rename_on_icloud(a="b", b="a")
            check()
            self.assert_everywhere({"/a": b"/b", "/b": b"/a"})
            self.assertEqual(self.cloud.log, [])

    def test_swapped_folders(self):
        for check in self.each_check():
            self.have("/A/", "/A/x", "/B/", "/B/y", "/B/sub/", "/B/sub/z")
            self.write("/A/x", b"edited")
            self.write("/B/new", b"new")
            self.rename_on_icloud(A="B", B="A")
            check()
            self.assertEqual(sorted(self.mirror.listdir("/")), [self.TRASH[1:], "A", "B"])
            self.assert_everywhere({
                "/A": None, "/A/new": b"new", "/A/sub": None, "/A/sub/z": b"/B/sub/z", "/A/y": b"/B/y",
                "/B": None, "/B/x": b"edited",
            })

    def test_folder_moved_out_takes_the_name_of_the_one_it_was_in(self):
        for check in self.each_check():
            self.have("/A/", "/A/A/", "/A/A/x")
            self.write("/A/new", b"new")
            outer, inner = self.cloud.find("/A"), self.cloud.find("/A/A")
            self.cloud.items[inner]["parent"] = self.cloud.items[outer]["parent"]
            self.cloud.items[outer]["parent"] = TRASH_PARENT_ID
            check()
            self.assert_contents(b"/A/A/x", b"new")
            self.assertEqual(self.cloud.tree()["/A/x"], b"/A/A/x")

    def test_folder_moved_into_one_that_was_in_it(self):
        self.have("/A/", "/A/x", "/A/B/", "/A/B/y")
        outer, inner = self.cloud.find("/A"), self.cloud.find("/A/B")
        self.cloud.items[inner]["parent"] = self.cloud.items[outer]["parent"]
        self.cloud.items[outer]["parent"] = inner
        self.engine._refresh_folders(["/A/B"])
        self.assertEqual(self.read("/A/B/y"), b"/A/B/y")
        self.check()
        self.assert_everywhere({"/B": None, "/B/A": None, "/B/A/x": b"/A/x", "/B/y": b"/A/B/y"})

    def replace_folder_by_file(self):
        self.have("/x/", "/x/n", "/x/clean")
        self.delete_on_icloud("/x")
        self.cloud.add("/x", b"a file now")

    def test_folder_with_changes_replaced_by_a_file(self):
        for check in self.each_check():
            self.replace_folder_by_file()
            self.write("/x/n", b"mine")
            check()
            self.assert_contents(b"a file now", b"mine")
            self.assertEqual(self.cloud.tree()["/x"], b"a file now")

    def test_folder_without_changes_replaced_by_a_file(self):
        for check in self.each_check():
            self.replace_folder_by_file()
            check()
            self.assert_everywhere({"/x": b"a file now"})

    def test_folder_with_changes_replaced_by_a_renamed_file(self):
        for check in self.each_check():
            self.have("/x/", "/x/n", "/f")
            self.write("/x/n", b"mine")
            self.delete_on_icloud("/x")
            self.rename_on_icloud(f="x")
            check()
            self.assert_contents(b"/f", b"mine")

    def test_folder_deleted_and_created_again_keeps_what_is_new_here(self):
        for check in self.each_check():
            self.have("/x/", "/x/old")
            self.write("/x/new", b"new")
            self.delete_on_icloud("/x")
            self.cloud.add("/x")
            self.cloud.add("/x/theirs", b"theirs")
            check()
            self.assert_everywhere({"/x": None, "/x/new": b"new", "/x/theirs": b"theirs"}, passes=3)

    def test_crawl_that_could_not_list_everything(self):
        self.have("/x/", "/x/n", "/x/clean")
        self.write("/x/n", b"mine")
        self.delete_on_icloud("/x")
        self.cloud.add("/x", b"a file now")
        snapshot = self.engine._crawl_remote_snapshot()
        self.engine._apply_remote_snapshot(snapshot, crawl={"complete": False})
        self.assert_contents(b"a file now", b"mine")

    def test_two_conflict_copies_within_a_second(self):
        first = self.engine._conflict_path("/a")
        self.mirror.write(first, b"copy", 0)
        self.assertNotEqual(self.engine._conflict_path("/a"), first)

    def test_folder_renamed_here_while_a_check_adds_to_it(self):
        self.have("/A/", "/A/a")
        self.cloud.add("/A/b", b"b")
        self.cloud.add("/A/c", b"c")
        materialize = self.engine._materialize_remote_entry

        def rename_after(meta):
            materialize(meta)
            if meta["path"] == "/A/b":
                self.rename("/A", "/B")

        self.engine._materialize_remote_entry = rename_after
        self.engine._refresh_folders(["/A"])
        self.assertFalse(self.mirror.exists("/A"))
        self.assert_everywhere({"/B": None, "/B/a": b"/A/a", "/B/b": b"b", "/B/c": b"c"})

    def test_folder_renamed_here_before_a_touched_file_is_moved_like_on_icloud(self):
        self.have_placeholders("/A/", "/A/x")
        self.assertEqual(self.fs.utime("/A/x", (5, 5)), 0)
        self.rename_on_icloud(A_x="y")
        self.meanwhile(self.engine, "_node_to_meta", lambda: self.rename("/A", "/B"))
        self.engine._refresh_folders(["/A"])
        self.finish()
        self.assertEqual(sorted(self.local()), ["/B", "/B/x"])
        self.settle()


if __name__ == "__main__":
    unittest.main()
