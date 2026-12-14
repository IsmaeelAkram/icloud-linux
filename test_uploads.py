"""What happens to files and folders while they are sent to iCloud, and when its answer gets lost."""

import contextlib
import errno
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import driver
import sync
import test_concurrent_changes
from driver import TRASH_PARENT_ID, SyncState
from test_moves_and_deletes import ZONE, FakeICloud
from pyicloud.exceptions import PyiCloudAPIResponseException

THEIRS = b"theirs, and longer"


class UploadTestCase(test_concurrent_changes.ConcurrencyTestCase):
    def during_the_upload(self, action, fail=False):
        """Upload everything once, and do *action* when iCloud has done the first change but didn't answer yet."""
        acted = []

        def act_after(send):
            def wrapped(*args, **kwargs):
                answer = send(*args, **kwargs)
                if not acted:
                    acted.append(True)
                    action()
                    if fail:
                        raise ConnectionError("the answer got lost")
                return answer

            return wrapped

        places = [(self.engine, "_commit")]
        places += [(self.cloud, name) for name in ("create_folders", "rename_items", "move_nodes_to_node")]
        with contextlib.ExitStack() as patches:
            for owner, name in places:
                patches.enter_context(patch.object(owner, name, act_after(getattr(owner, name))))
            self.engine.sync_dirty_entries()
        self.assertTrue(acted)
        self.assert_one_entry_per_item()

    def assert_one_entry_per_item(self):
        ids = [entry["remote_drivewsid"] for entry in self.state.list_entries() if entry["remote_drivewsid"]]
        self.assertEqual(len(ids), len(set(ids)), "two entries for one iCloud item")

    def uploads(self):
        return [path for what, path in self.cloud.log if what == "upload"]


class SavingFilesTests(UploadTestCase):
    """Saving a file updates the same iCloud file, however the program saves it."""

    def setUp(self):
        super().setUp()
        self.have("/a.txt")
        self.file = self.cloud.find("/a.txt")

    def assert_updated(self):
        self.assert_everywhere({"/a.txt": b"new"})
        self.engine.logger.error.assert_not_called()
        self.assertEqual(self.cloud.find("/a.txt"), self.file)

    def test_written_in_place(self):
        self.write("/a.txt", b"new")
        self.assert_updated()
        self.assertEqual(self.cloud.log, [("update", "/a.txt")])

    def test_temporary_file_renamed_over_it(self):
        for sync_first in (False, True):
            with self.subTest(sync_first=sync_first):
                self.write("/a.tmp", b"new")
                if sync_first:
                    self.engine.sync_dirty_entries()
                self.rename("/a.tmp", "/a.txt")
                self.assert_updated()

    def test_deleted_and_written_again(self):
        self.remove("/a.txt")
        self.write("/a.txt", b"new")
        self.assert_updated()

    def test_deleted_and_temporary_file_renamed(self):
        self.write("/a.tmp", b"new")
        self.remove("/a.txt")
        self.rename("/a.tmp", "/a.txt")
        self.assert_updated()

    def test_renamed_away_written_and_deleted(self):
        self.rename("/a.txt", "/a.txt~")
        self.write("/a.txt", b"new")
        self.remove("/a.txt~")
        self.assert_updated()

    def test_numbered_backups_move_up_in_order(self):
        self.have("/a.1")
        self.rename("/a.1", "/a.2")
        self.rename("/a.txt", "/a.1")
        self.write("/a.txt", b"new")
        self.assert_everywhere({"/a.txt": b"new", "/a.1": b"/a.txt", "/a.2": b"/a.1"})
        self.engine.logger.error.assert_not_called()

    def test_failed_upload_leaves_the_old_version_on_icloud(self):
        for step in ("_send_contents", "_commit"):
            with self.subTest(step=step):
                self.write("/a.txt", step.encode())
                before = self.cloud.tree()
                with patch.object(self.engine, step, Mock(side_effect=RuntimeError("500"))):
                    self.engine.sync_dirty_entries()
                self.assertEqual(self.cloud.tree(), before)
                self.assert_everywhere({"/a.txt": step.encode()})

    def test_version_from_another_device_is_kept_too(self):
        self.write("/a.txt", b"new")
        self.change_on_icloud("/a.txt")
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.items[self.file]["body"], THEIRS)
        self.assert_contents(b"new", THEIRS)

    def test_new_file_whose_name_another_device_took(self):
        self.write("/b.txt", b"mine")
        theirs = self.cloud.add("/b.txt", THEIRS)
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.items[theirs]["body"], THEIRS)
        self.assertNotIn("/b 2.txt", self.cloud.tree())
        self.assert_contents(b"/a.txt", b"mine", THEIRS)

    def test_rename_onto_a_folder(self):
        self.have("/full/", "/full/x", "/dir/")
        self.assertEqual(self.fs.rename("/dir", "/full"), -errno.ENOTEMPTY)
        self.assertEqual(self.fs.rename("/a.txt", "/dir"), -errno.EISDIR)
        self.assertEqual(self.fs.rename("/dir", "/a.txt"), -errno.ENOTDIR)
        self.assertEqual(self.fs.rename("/a.txt", "/a.txt"), 0)
        self.assert_everywhere({"/full": None, "/full/x": b"/full/x", "/dir": None, "/a.txt": b"/a.txt"})


class CheckedJustBeforeItIsReplacedTests(UploadTestCase):
    """iCloud replaces whatever it has of a file by now, even in the trash, so that is looked at once the contents are sent."""

    def while_contents_are_sent(self, action):
        send = self.engine._send_contents

        def act(*args):
            self.engine._send_contents = send
            sent = send(*args)
            action()
            return sent

        self.engine._send_contents = act
        self.engine.sync_dirty_entries()

    def test_changed(self):
        self.have("/a")
        self.write("/a", b"mine")
        self.while_contents_are_sent(lambda: self.change_on_icloud("/a"))
        self.assertIn(THEIRS, self.cloud.tree().values())
        self.assert_contents(b"mine", THEIRS)

    def test_deleted(self):
        self.have("/a")
        self.write("/a", b"mine")
        self.while_contents_are_sent(lambda: self.delete_on_icloud("/a"))
        self.assertEqual(self.cloud.tree(), {"/a": b"mine"})
        self.assert_everywhere({"/a": b"mine"})

    def test_folder_above_it_deleted(self):
        self.have("/A/", "/A/B/", "/A/B/a")
        self.write("/A/B/a", b"mine")
        self.while_contents_are_sent(lambda: self.delete_on_icloud("/A"))
        self.assertNotIn(b"mine", [item.get("body") for item in self.cloud.items.values()])
        self.assert_everywhere({"/A": None, "/A/B": None, "/A/B/a": b"mine"})

    def test_folder_of_a_new_file_deleted(self):
        expected = {}
        for top, deleted in (("/A", "/A/sub"), ("/B", "/B")):
            with self.subTest(deleted=deleted):
                self.have(top + "/", top + "/sub/")
                self.write(top + "/sub/new", b"mine")
                self.while_contents_are_sent(lambda: self.delete_on_icloud(deleted))
                self.assertNotIn(("upload", TRASH_PARENT_ID), [(what, path.split("/")[0]) for what, path in self.cloud.log])
                expected.update({top: None, top + "/sub": None, top + "/sub/new": b"mine"})
                self.assert_everywhere(expected)

    def test_folder_of_a_new_file_found_deleted_by_a_check(self):
        self.have("/A/")
        self.write("/A/new", b"mine")
        self.while_contents_are_sent(lambda: (self.delete_on_icloud("/A"), self.crawl()))
        self.assertNotIn(b"mine", [item.get("body") for item in self.cloud.items.values()])
        self.assert_everywhere({"/A": None, "/A/new": b"mine"})

    def test_folder_deleted_after_one_answer_about_it_got_lost(self):
        self.have("/A/", "/A/a")
        for path in ("/A/a", "/A/new"):
            with self.subTest(path=path):
                mine = b"mine, at " + path.encode()
                self.write(path, mine)
                self.engine._note_unanswered(self.cloud.find("/A"), ConnectionError("lost"))
                self.while_contents_are_sent(lambda: self.delete_on_icloud("/A"))
                self.assertNotIn(mine, [item.get("body") for item in self.cloud.items.values()])
                self.assertEqual(self.engine.unanswered, {})
                self.assert_everywhere({"/A": None, path: mine})
                self.remove(path)

    def test_moved(self):
        self.have("/A/", "/a")
        self.write("/a", b"mine")
        self.while_contents_are_sent(lambda: self.cloud.change("/a", parent=self.cloud.find("/A")))
        self.assert_everywhere({"/A": None, "/A/a": b"mine"})
        self.assertEqual(self.cloud.log, [("update", "/A/a")])


    def test_deleted_just_before_the_new_contents_arrive(self):
        """iCloud puts them in the file in its trash, which can only be seen afterwards."""
        self.have("/D/", "/D/a", "/T/", "/b", "/c")
        commit, details = self.cloud.commit, self.cloud.details

        def delete_folder(path):
            self.cloud.change(path, parent=self.cloud.find("/T"))
            self.delete_on_icloud("/T")

        for path, delete, answers_lost in (
            ("/D/a", self.delete_on_icloud, 0), ("/b", self.delete_on_icloud, 2), ("/c", delete_folder, 0),
        ):
            with self.subTest(path=path):
                def delete_first(command):
                    self.cloud.commit = commit
                    delete(path)
                    self.cloud.details = answer
                    return commit(command)

                def answer(ids, lost=[None] * answers_lost):
                    if lost:
                        lost.pop()
                        raise ConnectionError("lost")
                    return details(ids)

                self.write(path, b"mine")
                self.cloud.commit = delete_first
                self.engine.sync_dirty_entries()
                self.engine.unanswered = {key: (1, 0) for key in self.engine.unanswered}  # Some time passes.
                for sent in self.engine.sent_unchecked.values():
                    sent["ask_at"] = 0
                self.engine.sync_dirty_entries()
                self.settle()
                self.assertEqual(self.cloud.tree()[path], b"mine")

    def test_moved_to_a_folder_without_an_answer(self):
        """Nothing is asked when only that folder is left to ask about, as it may go on giving none."""
        self.have("/A/", "/A/x", "/B/")
        self.write("/A/x", b"mine")
        folder, details = self.cloud.find("/B"), self.cloud.details
        self.cloud.change("/A/x", parent=folder)
        self.engine.unanswered = {folder: (2, float("inf"))}

        def answer(ids):
            if folder in ids:
                raise ConnectionError("no answer")
            return details(ids)

        with patch.object(self.cloud, "details", answer):
            self.engine.sync_dirty_entries()
        self.engine.logger.error.assert_not_called()
        self.assertEqual(self.cloud.tree()["/B/x"], b"mine")

    def test_not_asked_again_at_once_after_no_answer(self):
        """Not even if there was none about a folder either that nobody asks about any more."""
        self.have("/D/", "/D/E/")
        self.write("/D/E/new", b"mine")
        self.engine.unanswered = {"FOLDER::gone": (1, 0)}
        self.engine.UPLOAD_RETRY_SECONDS = 60
        details, folder = self.cloud.details, self.cloud.find("/D")

        def answer(ids):
            if folder in ids:
                raise ConnectionError("lost")
            return details(ids)

        def commit(command):
            self.cloud.details = Mock(side_effect=answer)
            return type(self.cloud).commit(self.cloud, command)

        with patch.object(self.cloud, "commit", commit):
            self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree(), {"/D": None, "/D/E": None, "/D/E/new": b"mine"})
        self.assertEqual(len(self.engine.sent_unchecked), 1)
        self.cloud.details.reset_mock()
        for _ in range(5):
            self.engine.requests_pause.until = 0
            self.engine.sync_dirty_entries()
        self.cloud.details.assert_not_called()

    def test_folder_deleted_just_before_the_new_contents_arrive_and_renamed_here(self):
        """The folder itself has something to upload then, too."""
        self.have("/D/", "/D/a")
        self.write("/D/a", b"mine")

        def delete_first(command):
            self.delete_on_icloud("/D")
            self.cloud.details = Mock(side_effect=ConnectionError("lost"))
            return type(self.cloud).commit(self.cloud, command)

        with patch.object(self.cloud, "commit", delete_first):
            self.engine.sync_dirty_entries()
        self.cloud.details.assert_called()
        del self.cloud.details
        self.rename("/D", "/E")
        self.crawl()
        self.settle()
        self.assertEqual(self.cloud.tree(), {"/E": None, "/E/a": b"mine"})


class NoDetailsTests(UploadTestCase):
    """iCloud may not give details of everything it lists: that doesn't mean it was deleted."""

    def setUp(self):
        super().setUp()
        self.have("/D/", "/D/a", "/D/sub/", "/D/sub/b", "/E/", "/top")
        self.expected = self.cloud.tree()

    def each_way(self, *paths):
        """Have iCloud leave *paths* out of its answers, and then answer 500 to all requests with one of them."""
        details, ids = type(self.cloud).details, set()

        def leave_out(remote_ids):
            known = [remote_id for remote_id in remote_ids if remote_id not in ids]
            return details(self.cloud, known) if known else {"items": []}

        def fail(remote_ids):
            if ids & set(remote_ids):
                raise PyiCloudAPIResponseException("Authentication required for Account.", 500)
            return details(self.cloud, remote_ids)

        for way in (leave_out, fail):
            with self.subTest(way=way.__name__):
                ids.clear()
                ids.update(self.cloud.find(path) for path in paths)
                self.cloud.details = way
                yield way.__name__.encode()

    def test_saved(self):
        for body in self.each_way("/D", "/D/a", "/top"):
            self.cloud.log.clear()
            for path in ("/D/a", "/D/new", "/top"):
                self.write(path, body)
                self.expected[path] = body
            self.assert_everywhere(self.expected)
            self.engine.logger.error.assert_not_called()
            self.assertNotIn(("upload", "/D/a"), self.cloud.log)

    def test_renamed(self):
        for body in self.each_way("/D/a", "/E"):
            self.cloud.log.clear()
            new = "/" + body.decode()
            self.rename("/D/a", new)
            self.rename("/E", "/D/E")
            kept = {path: self.expected[path] for path in self.expected if path not in ("/D/a", "/E")}
            self.assert_everywhere({**kept, new: b"/D/a", "/D/E": None})
            self.rename(new, "/D/a")
            self.rename("/D/E", "/E")
            self.assert_everywhere(self.expected)
            self.assertNotIn("upload", [what for what, _path in self.cloud.log])

    def test_deleted_on_icloud(self):
        for body in self.each_way("/D/a", "/E"):
            for path in ("/D/a", "/E/new", "/top"):
                self.write(path, body)
                self.expected[path] = body
            for path in ("/D/a", "/E"):
                self.delete_on_icloud(path)
            del self.cloud.items[self.cloud.find("/top")]  # For good.
            self.assert_everywhere(self.expected)

    def test_folder_of_an_app(self):
        self.cloud.items[self.cloud.find("/E")]["type"] = "APP_LIBRARY"
        self.crawl()
        for body in (b"one", b"two"):
            for path in ("/E/new", "/D/a"):
                self.write(path, body)
                self.expected[path] = body
            self.assert_everywhere(self.expected)
        self.write("/E/new", b"three")
        self.write("/E/newer", b"newer")
        self.delete_on_icloud("/E")
        self.assert_everywhere({**self.expected, "/E/new": b"three", "/E/newer": b"newer"})


class SharedFolderTests(UploadTestCase):
    """Ids of what somebody else shares look different, and downloading it takes the name of its owner."""

    def setUp(self):
        super().setUp()
        self.have("/S/")
        cloud = self.cloud
        folder, self.file = ["%s_IN_SHARED_FOLDER::%s::shared" % (kind, ZONE) for kind in ("FOLDER", "FILE")]
        cloud.items[folder] = cloud.items.pop(cloud.find("/S"))
        item = cloud.items.pop(cloud.add("/S/a.txt", b"theirs"))
        cloud.items[self.file] = item
        data, get_file = cloud._data, cloud.get_file

        def shared_data(remote_id):
            shared = {"shareID": {"zone": "z"}, "owner": {"ownerRecordName": "_owner"}}
            return {**data(remote_id), **(shared if remote_id in (folder, self.file) else {})}

        def get_shared(document_id, owner_record_name=None, **kwargs):
            if owner_record_name != "_owner":
                raise PyiCloudAPIResponseException("Not Found", 404)
            return get_file(document_id, **kwargs)

        cloud._data, cloud.get_file = shared_data, get_shared
        cloud.file_id = lambda document_id: self.file if document_id == "shared" else FakeICloud.file_id(document_id)
        self.crawl()

    def test_downloaded(self):
        self.assertEqual(self.read("/S/a.txt"), b"theirs")

    def test_changed_here_and_there(self):
        self.write("/S/a.txt", b"mine")
        self.cloud.change(self.file, body=THEIRS)
        self.engine.sync_dirty_entries()
        self.assertEqual(self.state.get_entry("/S/a.txt")["type"], "file")
        self.assertEqual(self.read("/S/a.txt"), THEIRS)


class RequestsTests(UploadTestCase):
    """What is sent to iCloud, and how often."""

    def requests(self, action):
        """Return what the upload pass asks iCloud for after *action*."""
        action()
        sent = []

        def note(owner, name):
            original = getattr(owner, name)

            def wrapped(*args, **kwargs):
                sent.append(args[0].rpartition("/")[2] if name == "post" else name)
                return original(*args, **kwargs)

            return patch.object(owner, name, wrapped)

        with contextlib.ExitStack() as patches:
            for name in (
                "post", "get_node_data", "get_file", "_get_upload_contentws_url", "create_folders", "rename_items",
                "move_nodes_to_node", "move_items_to_trash",
            ):
                patches.enter_context(note(self.cloud, name))
            self.engine.sync_dirty_entries()
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(self.cloud.tree(), self.local())
        return sent

    def test_no_more_than_needed(self):
        self.have("/D/", "/D/a", "/D/b", "/E/")
        upload, check = ["_get_upload_contentws_url", "content"], "retrieveItemDetails"
        self.assertEqual(
            self.requests(lambda: self.write("/D/a", b"new")), [check, *upload, check, "documents", check]
        )
        self.assertEqual(
            self.requests(lambda: self.write("/D/new", b"new")),
            [check, "get_node_data", *upload, check, "documents", check],
        )
        self.assertEqual(
            self.requests(lambda: self.rename("/D/new", "/D/renamed")), [check, check, "rename_items", check]
        )
        self.assertEqual(
            self.requests(lambda: self.rename("/D/b", "/E/c")),
            [check, check, "move_nodes_to_node", "rename_items", check],
        )
        self.assertEqual(self.requests(lambda: self.fs.utime("/E/c", (1, 1))), [check])
        self.assertEqual(self.requests(lambda: self.remove("/D/a")), [check, "move_items_to_trash"])

    def test_answer_is_recorded_like_a_listing(self):
        """So the next check has nothing to write, and nothing to download again."""
        self.have("/a")
        self.write("/a", b"new")
        self.write("/b.txt", b"b")
        self.engine.sync_dirty_entries()
        entries = self.state.list_entries()
        with patch.object(self.state, "upsert_entry") as write:
            self.crawl()
        write.assert_not_called()
        self.assertEqual(self.state.list_entries(), entries)

    def test_renamed_elsewhere_after_it_was_saved_here(self):
        """However iCloud writes the time of it, that is not a new version of its contents."""
        data = self.cloud._data
        for written in ("%sZ", "%s.000Z", "%s+00:00"):
            with self.subTest(written=written):
                self.cloud._data = lambda remote_id: {
                    key: written % value.rstrip("Z") if key == "dateModified" else value
                    for key, value in data(remote_id).items()
                }
                self.write("/a", b"new")
                self.engine.sync_dirty_entries()
                self.cloud.change("/a", name="b")
                with patch.object(self.cloud, "get_file", side_effect=AssertionError("downloaded")):
                    self.crawl()
                    self.assertEqual(self.local(), {"/b": b"new"})
                self.remove("/b")
                self.settle()

    def test_listing_from_before_the_answer(self):
        """A folder listed while a file in it is being saved can still have the old version."""
        self.have("/a")
        self.write("/a", b"new")
        listed = []
        commit = self.cloud.commit

        def list_first(command):
            snapshot = self.engine._crawl_remote_snapshot()
            listed.append((snapshot, time.time()))
            time.sleep(0.01)
            return commit(command)

        self.cloud.commit = list_first
        self.engine.sync_dirty_entries()
        snapshot, listed_at = listed[0]
        for meta in snapshot.values():
            meta["listed_at"] = listed_at
        self.engine._apply_listed(snapshot, int(listed_at) - 60)
        self.assertEqual(self.state.list_unhydrated_paths(), [])
        self.assertEqual(self.state.get_entry("/a")["remote_etag"], self.cloud.etag(self.cloud.find("/a")))

    def test_answer_without_the_new_version(self):
        self.have("/a")
        commit = self.cloud.commit
        self.cloud.commit = lambda command: {"results": [{"status": commit(command)["results"][0]["status"]}]}
        self.write("/a", b"new")
        self.write("/b", b"b")
        self.engine.sync_dirty_entries()
        self.engine.logger.error.assert_not_called()
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assert_everywhere({"/a": b"new", "/b": b"b"})


class NotedAnswerTests(UploadTestCase):
    """What an answer to a change says about the session, and what is logged."""

    def test_each_change_shows_that_the_session_is_valid(self):
        for prepare, change in (
            (["/a"], lambda: self.remove("/a")), (["/b"], lambda: self.rename("/b", "/c")),
            (["/d", "/D/"], lambda: self.rename("/d", "/D/d")), ([], lambda: self.fs.mkdir("/New", 0o755)),
        ):
            with self.subTest(prepare=prepare):
                self.have(*prepare)
                change()
                self.engine.last_api_ok_at = None
                with patch.object(self.engine, "_send_contents", Mock(side_effect=RuntimeError("500"))):
                    self.engine.sync_dirty_entries()
                self.assertIsNotNone(self.engine.last_api_ok_at)

    def test_delete_in_a_deleted_folder_is_no_blocked_upload(self):
        self.have("/A/", "/A/a", "/A/b")
        self.remove("/A/a")
        self.assertEqual(self.fs.mkdir("/A/a", 0o755), 0)  # The delete makes way for it.
        self.write("/A/b", b"mine")
        self.delete_on_icloud("/A")
        self.engine.logger.log.reset_mock()
        self.engine.sync_dirty_entries()
        blocked = [str(call) for call in self.engine.logger.log.call_args_list if "upload-blocked" in str(call)]
        self.assertEqual(len(blocked), 2, blocked)
        self.assertNotIn(self.state.ASIDE_PREFIX, str(blocked))


class SentMoveTests(UploadTestCase):
    """Moves and renames made here, and what iCloud answers."""

    def setUp(self):
        super().setUp()
        self.have("/dest/", "/proj/", "/proj/a.txt", "/f.txt")

    def act_before(self, name, action):
        """Run *action* just before the next request *name* of the fake iCloud."""
        original = getattr(self.cloud, name)

        def act(*args):
            setattr(self.cloud, name, original)
            action()
            return original(*args)

        setattr(self.cloud, name, act)

    def test_refused_move_is_sent_again_with_the_current_etag(self):
        self.rename("/proj", "/dest/proj")
        self.act_before("move_nodes_to_node", lambda: self.cloud.add("/proj/theirs", THEIRS))
        self.engine.sync_dirty_entries()
        self.engine.logger.error.assert_not_called()
        self.assertIn("/dest/proj/theirs", self.cloud.tree())
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(
            self.state.get_entry("/dest/proj")["remote_etag"], self.cloud.etag(self.cloud.find("/dest/proj"))
        )

    def test_refused_move_or_rename_stays_pending(self):
        for what, target in (("move", "/dest/proj"), ("rename", "/renamed")):
            with self.subTest(target=target):
                self.rename("/proj", target)
                self.cloud.refuse = {(what, "/proj")}
                self.engine.sync_dirty_entries()
                entry = self.state.get_entry(target)
                self.assertTrue(entry["dirty"])
                self.assertEqual(entry["synced_path"], "/proj")
                self.cloud.refuse = set()
                self.rename(target, "/proj")
                self.settle()

    def test_rename_that_fails_after_the_move_is_all_that_is_left(self):
        self.rename("/proj", "/dest/new")
        self.rename("/f.txt", "/dest/g.txt")
        self.cloud.refuse = {("rename", "/dest/proj"), ("rename", "/dest/f.txt")}
        self.engine.sync_dirty_entries()
        paths = ("/dest/new", "/dest/new/a.txt", "/dest/g.txt")
        self.assertEqual(
            [self.state.get_entry(path)["synced_path"] for path in paths], ["/dest/proj", "/dest/proj/a.txt", "/dest/f.txt"]
        )
        self.assertEqual(self.crawl()["conflicts"], 0)
        self.assertEqual(sorted(self.local()), sorted([*paths, "/dest"]))
        self.cloud.refuse, self.cloud.log = set(), []
        self.settle()
        self.assertEqual([what for what, _path in self.cloud.log if what != "update"], ["rename", "rename"])
        self.assertEqual(self.cloud.tree(), self.local())

    def test_done_before_but_the_answer_got_lost(self):
        for target in ("/dest/proj", "/dest/new", "/new"):
            with self.subTest(target=target):
                self.rename("/proj", target)
                self.during_the_upload(lambda: None, fail=True)
                self.cloud.log = []
                self.assert_everywhere({
                    "/dest": None, target: None, target + "/a.txt": b"/proj/a.txt", "/f.txt": b"/f.txt",
                })
                self.assertLessEqual(len(self.cloud.log), 1)
                self.rename(target, "/proj")
                self.settle()

    def test_moved_file_that_changed_on_icloud_keeps_its_new_contents(self):
        self.rename("/f.txt", "/dest/g.txt")
        self.change_on_icloud("/f.txt")
        self.assert_everywhere({
            "/dest": None, "/dest/g.txt": THEIRS, "/proj": None, "/proj/a.txt": b"/proj/a.txt",
        })

    def test_only_renamed_or_moved(self):
        """Its contents are not sent, nor downloaded for that, as another device may have new ones by then."""
        self.have_placeholders("/p.txt")
        for path, target, request in (
            ("/f.txt", "/g.txt", "rename_items"), ("/proj/a.txt", "/a.txt", "move_nodes_to_node"),
            ("/p.txt", "/dest/q.txt", "rename_items"),
        ):
            with self.subTest(target=target):
                self.rename(path, target)
                item = self.cloud.find(path)
                send = getattr(self.cloud, request)

                def change_after(*args):
                    answer = send(*args)
                    self.cloud.change(item, body=THEIRS)
                    return answer

                with patch.object(self.cloud, request, change_after), \
                        patch.object(self.cloud, "get_file", side_effect=AssertionError):
                    self.engine.sync_dirty_entries()
                self.assertEqual(self.state.list_dirty_entries(), [])
                self.assertEqual(self.cloud.tree()[target], THEIRS)
        self.settle()
        self.assertNotIn("update", [what for what, _path in self.cloud.log])

    def test_changed_on_icloud_just_before_it_is_renamed(self):
        """iCloud renames it all the same."""
        self.write("/f.txt", b"mine")
        self.rename("/f.txt", "/g.txt")
        self.act_before("rename_items", lambda: self.change_on_icloud("/f.txt"))
        self.assert_contents(b"mine", THEIRS, b"/proj/a.txt")

    def test_moved_to_the_same_folder_by_another_device(self):
        self.rename("/f.txt", "/dest/f.txt")
        self.act_before("move_nodes_to_node", lambda: self.cloud.change("/f.txt", parent=self.cloud.find("/dest")))
        self.engine.sync_dirty_entries()
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(self.cloud.log, [])
        self.settle()

    def test_answers_without_an_extension(self):
        self.have("/README.txt", "/b.txt", "/c", "/d.txt")
        self.cloud.changes_have_extension = False
        self.rename("/README.txt", "/dest/README")
        self.rename("/c", "/c.txt")
        self.rename("/b.txt", "/dest/b.txt")
        self.rename("/f.txt", "/g.txt")
        self.remove("/d.txt")
        expected = self.local()
        self.engine.sync_dirty_entries()
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(self.cloud.tree(), expected)
        self.assert_everywhere(expected)

    def test_sent_again_after_a_503(self):
        """Whether iCloud did it nonetheless isn't known. It might number names if it got some requests twice."""
        def hiccup_once(name, done):
            send = getattr(self.cloud, name)

            def wrapped(*args):
                setattr(self.cloud, name, send)
                if done:
                    send(*args)
                raise PyiCloudAPIResponseException("RETRY", 503)

            setattr(self.cloud, name, wrapped)

        for done in (False, True):
            for action, name in (
                (lambda: self.rename("/f.txt", "/g.txt"), "rename_items"),
                (lambda: self.write("/new.txt", b"new"), "commit"),
                (lambda: self.write("/g.txt", b"changed"), "commit"),
            ):
                with self.subTest(done=done, name=name):
                    action()
                    hiccup_once(name, done)
                    self.engine.sync_dirty_entries()
                    self.assertFalse(self.engine.requests_pause.is_on())
                    self.assertEqual(self.state.list_dirty_entries(), [])
                    self.settle()
            self.assertIn("/new.txt", self.cloud.tree())
            self.remove("/new.txt")
            self.rename("/g.txt", "/f.txt")
            self.settle()

    def test_new_file_changed_by_another_device_before_iclouds_answer(self):
        def commit(command):
            type(self.cloud).commit(self.cloud, command)
            self.cloud.change("/new.txt", body=THEIRS)
            raise PyiCloudAPIResponseException("RETRY", 503)

        self.write("/new.txt", b"new")
        with patch.object(self.cloud, "commit", commit):
            self.engine.sync_dirty_entries()
        self.settle()
        self.assertEqual(self.cloud.tree()["/new.txt"], THEIRS)
        self.assertEqual(self.read("/new.txt"), THEIRS)

    def test_deleted_on_icloud(self):
        self.engine.request_remote_refresh = Mock()
        self.rename("/f.txt", "/g.txt")
        self.rename("/proj", "/new")
        for path in ("/f.txt", "/proj"):
            self.delete_on_icloud(path)
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree(), {"/dest": None, "/g.txt": b"/f.txt"})
        self.assertNotIn("rename", [what for what, _path in self.cloud.log])
        self.engine.request_remote_refresh.assert_called()


class ChangedDuringItsUploadTests(UploadTestCase):
    """An item is renamed, deleted or replaced here while iCloud gets it."""

    def test_new_file_renamed(self):
        self.write("/x.part", b"x")
        self.during_the_upload(lambda: self.rename("/x.part", "/x.iso"))
        self.assertEqual(self.crawl()["added"], 0)
        self.assert_everywhere({"/x.iso": b"x"})
        self.assertEqual(self.uploads(), ["/x.part"])

    def test_new_file_renamed_and_its_name_used_again(self):
        def replace():
            self.rename("/a", "/a~")
            self.write("/a", b"second")

        self.write("/a", b"first")
        self.during_the_upload(replace)
        self.assert_everywhere({"/a": b"second", "/a~": b"first"})

    def test_other_files_in_the_folder_are_not_looked_up(self):
        self.engine.revalidate_on_open = True
        self.have("/A/", *["/A/%d" % number for number in range(40)])
        self.write("/A/new", b"new")
        with patch.object(self.state, "get_entry_by_remote_id", wraps=self.state.get_entry_by_remote_id) as looked_up:
            self.engine.sync_dirty_entries()
        self.assertLess(looked_up.call_count, 20)

    def test_new_file_saved_again(self):
        self.write("/a", b"first")
        self.during_the_upload(lambda: self.write("/a", b"second"))
        self.assert_everywhere({"/a": b"second"})
        self.assertEqual(self.uploads(), ["/a"])

    def test_edited_file_saved_again_with_its_old_size_and_time(self):
        def save(body):
            self.write("/a", body)
            self.fs.utime("/a", (1000, 1000))

        self.have("/a")
        save(b"first ")
        self.during_the_upload(lambda: save(b"second"))
        self.assertNotEqual(self.state.list_dirty_entries(), [])
        self.assert_everywhere({"/a": b"second"})

    def test_new_file_deleted(self):
        for delete in (self.remove, self.trash):
            with self.subTest(delete=delete.__name__):
                self.write("/big", b"big")
                self.during_the_upload(lambda: delete("/big"))
                self.assertEqual(self.crawl()["added"], 0)
                self.assert_everywhere({})
                self.assertEqual(self.cloud.log[-1], ("trash", "/big"))

    def test_new_file_deleted_while_a_crawl_is_running(self):
        started = time.time()
        snapshot = self.engine._crawl_remote_snapshot()
        self.write("/big", b"big")
        self.during_the_upload(lambda: self.remove("/big"))
        self.engine._apply_remote_snapshot(snapshot, crawl_started_at=int(started))
        self.assert_everywhere({})

    def test_new_file_renamed_while_a_crawl_is_running(self):
        started = time.time()
        snapshot = self.engine._crawl_remote_snapshot()
        self.write("/x.part", b"x")
        self.during_the_upload(lambda: self.rename("/x.part", "/x.iso"))
        self.engine._apply_remote_snapshot(snapshot, crawl_started_at=int(started))
        self.assert_everywhere({"/x.iso": b"x"})

    def test_new_file_deleted_and_a_folder_created_with_its_name(self):
        def replace():
            self.remove("/a")
            self.fs.mkdir("/a", 0o755)
            self.write("/a/x", b"x")

        self.write("/a", b"a")
        self.during_the_upload(replace)
        self.assert_everywhere({"/a": None, "/a/x": b"x"})

    def test_new_file_put_in_the_trash_and_back(self):
        def undo():
            self.trash("/a")
            self.undo("/a")

        self.write("/a", b"a")
        self.during_the_upload(undo)
        self.assert_everywhere({"/a": b"a"})
        self.write("/b", b"b")
        self.during_the_upload(lambda: self.trash("/b"))
        self.undo("/b")
        self.assert_everywhere({"/a": b"a", "/b": b"b"})
        self.assertEqual(self.uploads(), ["/a", "/b"])

    def test_temporary_file_renamed_over_another(self):
        self.have("/a")
        original = self.cloud.find("/a")
        self.write("/a.tmp", b"new")
        self.during_the_upload(lambda: self.rename("/a.tmp", "/a"))
        self.assert_everywhere({"/a": b"new"})
        self.assertEqual(self.cloud.find("/a"), original)

    def test_temporary_file_renamed_over_a_new_one(self):
        self.write("/a", b"old")
        self.write("/b.tmp", b"new")
        self.during_the_upload(lambda: self.rename("/b.tmp", "/a"))
        self.assert_everywhere({"/a": b"new"})
        self.write("/b.tmp", b"new too")
        self.write("/c", b"old")
        self.during_the_upload(lambda: self.rename("/b.tmp", "/c"))
        self.assert_everywhere({"/a": b"new", "/c": b"new too"})

    def test_edited_file_renamed(self):
        self.have("/a", "/D/")
        for new in ("/b", "/D/b"):
            with self.subTest(new=new):
                old = next(path for path, body in self.local().items() if body is not None)
                self.write(old, b"edited " + new.encode())
                self.during_the_upload(lambda: self.rename(old, new))
                self.assertEqual(self.crawl()["conflicts"], 0)
                self.assert_everywhere({"/D": None, new: b"edited " + new.encode()})
                self.engine.logger.error.assert_not_called()
        self.assertEqual(self.uploads(), [])

    def test_edited_file_kept_as_a_backup(self):
        def back_up():
            self.rename("/a", "/a~")
            self.write("/a", b"second")

        self.have("/a")
        self.write("/a", b"first")
        self.during_the_upload(back_up)
        self.assertEqual(self.crawl()["conflicts"], 0)
        self.assert_everywhere({"/a": b"second", "/a~": b"first"})

    def test_edited_file_deleted(self):
        self.have("/a")
        self.write("/a", b"edited")
        self.during_the_upload(lambda: self.remove("/a"))
        self.assertEqual(self.crawl()["added"], 0)
        self.assert_everywhere({})

    def test_folder_of_a_new_file_renamed(self):
        self.have("/A/")
        self.write("/A/x", b"x")
        self.during_the_upload(lambda: self.rename("/A", "/B"))
        self.assertEqual(self.state.get_entry("/B/x")["dirty"], 0)
        self.assert_everywhere({"/B": None, "/B/x": b"x"})
        self.assertEqual(self.uploads(), ["/A/x"])

    def test_folder_of_a_new_file_deleted(self):
        for delete in (self.remove, self.trash):
            with self.subTest(delete=delete.__name__):
                self.have("/A/")
                self.write("/A/x", b"x")
                self.during_the_upload(lambda: delete("/A"))
                self.assert_everywhere({})

    def test_new_folder_renamed(self):
        self.fs.mkdir("/New Folder", 0o755)
        self.write("/New Folder/x", b"x")
        self.during_the_upload(lambda: self.rename("/New Folder", "/Trip"))
        self.assertEqual(self.crawl()["added"], 0)
        self.assert_everywhere({"/Trip": None, "/Trip/x": b"x"})
        self.assertEqual([what for what, path in self.cloud.log], ["mkdir", "rename", "upload"])

    def test_new_folder_renamed_if_the_answer_has_no_status(self):
        def create(parent, name):
            type(self.cloud).create_folders(self.cloud, parent, name)
            remote_id = self.cloud.find("/" + name)
            return {"folders": [{"drivewsid": remote_id, "name": name, "etag": self.cloud.etag(remote_id)}]}

        self.cloud.create_folders = create
        self.test_new_folder_renamed()

    def test_new_folder_deleted(self):
        self.fs.mkdir("/New Folder", 0o755)
        self.during_the_upload(lambda: self.remove("/New Folder"))
        self.assert_everywhere({})

    def test_new_folder_that_is_already_there_is_not_renamed_or_deleted(self):
        for again in (lambda: self.rename("/Trip", "/Other"), lambda: self.remove("/Trip")):
            self.fs.mkdir("/Trip", 0o755)
            if not self.cloud.tree():
                self.cloud.add("/Trip")
                self.cloud.add("/Trip/theirs", THEIRS)
            self.during_the_upload(again)
            expected = {"/Trip": None, "/Trip/theirs": THEIRS}
            if self.mirror.exists("/Other"):
                expected["/Other"] = None
            self.assert_everywhere(expected)
            if self.mirror.exists("/Other"):
                self.remove("/Other")
                self.remove("/Trip")
                self.assert_everywhere({})


class CheckedWhileSendingTests(UploadTestCase):
    """A check sees iCloud in the middle of a change, or before one, and this computer is further already."""

    def check_between(self, owner, name, action):
        send = getattr(owner, name)

        def send_and_check(*args, **kwargs):
            answer = send(*args, **kwargs)
            action()
            self.crawl()
            return answer

        with patch.object(owner, name, send_and_check):
            self.engine.sync_dirty_entries()
        self.assert_one_entry_per_item()

    def test_renamed_again(self):
        self.have("/A/", "/A/x", "/B/")
        self.rename("/A", "/B/C")
        self.check_between(self.cloud, "move_nodes_to_node", lambda: self.rename("/B/C", "/D"))
        self.assert_everywhere({"/B": None, "/D": None, "/D/x": b"/A/x"})

    def test_deleted_and_its_name_used_again(self):
        def replace():
            self.remove("/D")
            self.fs.mkdir("/B/A", 0o755)
            self.fs.mkdir("/D", 0o755)

        self.have("/A/", "/B/")
        self.rename("/A", "/B/C")
        self.check_between(self.cloud, "move_nodes_to_node", lambda: self.rename("/B/C", "/D"))
        self.assert_everywhere({"/B": None, "/D": None})
        self.rename("/D", "/B/A2")
        self.rename("/B/A2", "/D")
        self.rename("/D", "/B/C")
        self.check_between(self.cloud, "move_nodes_to_node", lambda: (self.rename("/B/C", "/D"), replace()))
        self.assert_everywhere({"/B": None, "/B/A": None, "/D": None})

    def test_undone_while_the_deleted_folder_gets_another_name(self):
        def undo():
            self.remove("/A")
            self.undo("/A")

        self.have("/A/", "/A/x", "/A/y", "/B/")
        self.rename("/A/x", "/B/x")
        self.trash("/A")
        self.fs.mkdir("/A", 0o755)
        self.during_the_upload(undo)
        self.assertIn(("rename", "/A"), self.cloud.log)
        self.assert_everywhere({"/A": None, "/A/y": b"/A/y", "/B": None, "/B/x": b"/A/x"})

    def test_folder_trashed_and_restored_while_a_file_in_it_is_uploaded(self):
        self.have("/D/", "/D/a")
        self.write("/D/a", b"saved")
        self.meanwhile(driver, "sha256_handle", lambda: self.trash("/D"), before=True)
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree()["/D/a"], b"saved")
        self.undo("/D")
        self.crawl()
        self.assert_everywhere({"/D": None, "/D/a": b"saved"})


class TakenNameTests(UploadTestCase):
    """Another device has used a name that is sent from here. iCloud gives ours a number."""

    def test_renamed_to_a_name_that_another_device_took(self):
        self.have("/a", "/D/")
        for new, numbered in (("/b.txt", "/b 2.txt"), ("/D/a.txt", "/D/a 2.txt")):
            with self.subTest(new=new):
                self.rename("/a", new)
                theirs = self.cloud.add(new, THEIRS)
                self.engine.sync_dirty_entries()
                self.assert_one_entry_per_item()
                self.write(new, b"edited")
                self.engine.sync_dirty_entries()
                self.assertEqual(self.cloud.items[theirs]["body"], THEIRS)
                self.assert_everywhere({"/D": None, new: THEIRS, numbered: b"edited"})
                self.remove(new)
                self.rename(numbered, "/a")
                self.write("/a", b"/a")
                self.assert_everywhere({"/D": None, "/a": b"/a"})

    def test_edited_again_before_the_next_check(self):
        self.have("/a")
        self.rename("/a", "/b")
        self.cloud.add("/b", THEIRS)
        self.engine.sync_dirty_entries()
        self.write("/b", b"edited")
        self.assert_contents(b"edited", THEIRS)

    def test_opened_before_the_next_check(self):
        self.have("/a")
        self.rename("/a", "/b")
        self.cloud.add("/b", THEIRS)
        self.engine.sync_dirty_entries()
        self.engine.revalidate_on_open = True
        self.assertEqual(self.read("/b"), THEIRS)
        self.assertEqual(self.state.get_entry("/b")["synced_path"], "/b")
        self.write("/b", b"edited")
        self.assert_everywhere({"/b": b"edited", "/b 2": b"/a"})
        self.assertNotIn(("rename", "/b"), self.cloud.log)

    def test_new_file_that_grows_before_its_contents_are_sent(self):
        self.write("/a", b"one")
        send = self.engine._send_contents

        def add_first(*args):
            self.assertEqual(self.fs.write("/a", b", two", 3), 5)
            self.fs.release("/a", os.O_WRONLY)
            return send(*args)

        with patch.object(self.engine, "_send_contents", add_first):
            self.engine.sync_dirty_entries()
        self.engine.logger.error.assert_not_called()
        self.assert_everywhere({"/a": b"one, two"})

    def test_new_file_whose_name_is_taken_during_the_upload(self):
        for body in (THEIRS, b"mine, two"):
            with self.subTest(same_size=len(body) == len(b"mine, two")):
                self.write("/a.txt", b"mine, one")
                send = self.engine._send_contents

                def take_name(*args):
                    self.cloud.add("/a.txt", body)
                    return send(*args)

                with patch.object(self.engine, "_send_contents", take_name):
                    self.engine.sync_dirty_entries()
                self.write("/a.txt", b"edited")
                self.engine.sync_dirty_entries()
                self.assertEqual(self.cloud.tree(), {"/a 2.txt": b"edited", "/a.txt": body})
                self.settle()
                for path in list(self.local()):
                    self.remove(path)
                self.assert_everywhere({})

    def test_deleted_during_the_upload_when_another_device_took_its_name(self):
        self.write("/a.txt", b"mine")

        def take_name_and_delete():
            self.cloud.change("/a.txt", name="a 2.txt")
            self.cloud.add("/a.txt", THEIRS)
            self.remove("/a.txt")

        self.during_the_upload(take_name_and_delete)
        self.assert_everywhere({"/a.txt": THEIRS})

    def test_renamed_here_and_changed_on_icloud(self):
        """iCloud accepts a rename although the file has changed there."""
        self.have("/a")
        self.write("/a", b"mine")
        self.rename("/a", "/b")
        self.change_on_icloud("/a")
        self.assert_contents(b"mine", THEIRS)

    def test_folder_created_here_and_on_another_device(self):
        for check_first in (False, True):
            self.fs.mkdir("/A", 0o755)
            self.write("/A/x", b"mine")
            self.write("/A/y", b"mine too")
            self.cloud.add("/A")
            self.cloud.add("/A/x", THEIRS)
            if check_first:
                self.crawl()
            self.assert_contents(b"mine", b"mine too", THEIRS)
            self.assertEqual([path for path, body in self.local().items() if body is None], ["/A"])
            self.remove("/A")
            self.assert_everywhere({})


class LostAnswerTests(UploadTestCase):
    """iCloud has got the upload, but the answer, or the listing that should show it, never arrived."""

    def lose_the_answer(self, action=lambda: None):
        self.during_the_upload(action, fail=True)
        self.engine.logger.error.assert_called_once()
        self.engine.logger.error.reset_mock()

    def test_checked_before_the_next_upload(self):
        self.have("/a")
        for path in ("/a", "/new"):
            for check in (self.crawl, lambda: self.engine._refresh_folders(["/"]), lambda: None):
                for again in (False, True):
                    with self.subTest(path=path, again=again):
                        self.write(path, b"first")
                        self.lose_the_answer()
                        if again:
                            self.write(path, b"second")
                        check()
                        check()
                        self.assert_everywhere({"/a": b"/a", path: b"second" if again else b"first"}, passes=3)
                        if path == "/new":
                            self.remove("/new")
                            self.assert_everywhere({"/a": b"/a"})
                        else:
                            self.write("/a", b"/a")
                            self.assert_everywhere({"/a": b"/a"})

    def test_restarted_and_saved_again(self):
        self.have("/a")
        self.write("/a", b"first")
        self.lose_the_answer()
        self.state = self.engine.state = self.fs.state = SyncState(self.state.db_path)
        self.engine._reconcile_persistent_cache()
        self.write("/a", b"second")
        self.crawl()
        self.assert_everywhere({"/a": b"second"}, passes=3)

    def test_renamed_meanwhile(self):
        self.have("/a", "/D/")
        for old, new in (("/a", "/b"), ("/b", "/D/c")):
            with self.subTest(new=new):
                self.write(old, b"edited " + new.encode())
                self.lose_the_answer(lambda: self.rename(old, new))
                self.crawl()
                self.assert_everywhere({"/D": None, new: b"edited " + new.encode()})
                self.engine.logger.error.assert_not_called()

    def test_renamed_to_where_its_old_name_is_taken(self):
        self.have("/a", "/D/", "/D/a")
        self.write("/D/a", b"edited")
        self.lose_the_answer(lambda: self.rename("/D/a", "/b"))
        self.assert_everywhere({"/D": None, "/a": b"/a", "/b": b"edited"})

    def test_deleted_meanwhile(self):
        self.have("/a")
        self.write("/a", b"edited")
        self.lose_the_answer(lambda: self.remove("/a"))
        self.assertEqual(self.crawl()["added"], 0)
        self.assert_everywhere({})

    def test_rename_or_move(self):
        self.have("/a", "/D/", "/F/", "/F/x")
        for old, new in (("/a", "/b"), ("/b", "/D/b"), ("/D/b", "/a"), ("/F", "/G"), ("/G", "/D/G"), ("/D/G", "/F")):
            for check in (self.crawl, lambda: None):
                with self.subTest(new=new, check=check.__name__):
                    before = self.local()
                    self.rename(old, new)
                    expected = self.local()
                    self.lose_the_answer()
                    check()
                    self.assert_everywhere(expected)
                    self.engine.logger.error.assert_not_called()
                    self.rename(new, old)
                    self.assert_everywhere(before)
            self.rename(old, new)
            self.assert_everywhere(expected)

    def test_renamed_file_that_another_device_changed(self):
        self.have("/a")
        self.rename("/a", "/b")
        self.lose_the_answer()
        self.change_on_icloud("/b")
        self.write("/b", b"mine")
        self.assert_contents(b"mine", THEIRS)

    def test_folder_created(self):
        for check in (self.crawl, lambda: None):
            self.fs.mkdir("/A", 0o755)
            self.write("/A/x", b"x")
            self.lose_the_answer()
            check()
            self.assert_everywhere({"/A": None, "/A/x": b"x"})
            self.engine.logger.error.assert_not_called()
            self.remove("/A")
            self.assert_everywhere({})

    def test_changed_by_another_device_too(self):
        self.have("/a", "/b")
        for path in ("/a", "/b"):
            self.write(path, b"mine, " + path.encode())
            self.lose_the_answer()
            self.change_on_icloud(path)
        self.rename("/b", "/c")
        self.assert_contents(b"mine, /a", b"mine, /b", THEIRS, THEIRS)

    def test_upload_that_really_failed(self):
        self.have("/a", "/b")
        for path in ("/a", "/b"):
            self.write(path, b"mine")
        with patch.object(self.engine, "_commit", Mock(side_effect=ConnectionError("offline"))):
            self.engine.sync_dirty_entries()
        self.rename("/b", "/c")
        self.change_on_icloud("/a")
        self.assert_contents(b"mine", b"mine", THEIRS)

    def test_deleted_on_icloud_meanwhile(self):
        self.have("/a", "/b")
        for path in ("/a", "/b"):
            self.write(path, b"mine, " + path.encode())
            self.lose_the_answer()
            self.cloud.change(path, parent=TRASH_PARENT_ID)
        self.rename("/b", "/c")
        self.assert_contents(b"mine, /a", b"mine, /b")


class UpgradeTests(unittest.TestCase):
    def test_database_of_an_older_version(self):
        with tempfile.TemporaryDirectory(prefix="icloud-linux-test-") as root:
            path = os.path.join(root, "state.sqlite3")
            SyncState(path).conn.close()
            conn = sqlite3.connect(path)
            conn.execute("ALTER TABLE entries DROP COLUMN sent_sha256")
            conn.execute(
                "INSERT INTO entries (path, type, parent_path, dirty, local_sha256) VALUES"
                " ('/a', 'file', '/', 1, 'of what was changed here'), ('/b', 'file', '/', 0, 'of what iCloud has')"
            )
            conn.commit()
            conn.close()
            for _ in range(2):
                state = SyncState(path)
                self.assertIsNone(state.get_entry("/a")["sent_sha256"])
                self.assertIsNone(state.get_entry("/a")["local_sha256"])
                self.assertEqual(state.get_entry("/b")["local_sha256"], "of what iCloud has")
                state.upsert_entry(state.get_entry("/a"))
                self.assertEqual([entry["path"] for entry in state.list_dirty_entries()], ["/a"])
                state.conn.close()


class RefusedUploadTests(UploadTestCase):
    """iCloud takes the contents of a file, but doesn't add it, for example as the storage is full."""

    def test_reason_is_reported(self):
        self.have("/a")
        self.write("/a", b"changed")
        self.write("/new", b"new")
        self.cloud.refuse = {("update", "/a"), ("upload", "/new")}
        self.engine.sync_dirty_entries()
        errors = [str(call.args) for call in self.engine.logger.error.call_args_list]
        self.assertEqual(len([error for error in errors if "refused its contents (full)" in error]), 2, errors)
        self.cloud.refuse = set()
        self.assert_everywhere({"/a": b"changed", "/new": b"new"})

    def test_file_of_another_device_is_not_taken_for_it(self):
        self.write("/new", b"new")
        send = self.engine._send_contents

        def add_theirs(*args):
            self.cloud.add("/new", THEIRS)
            return send(*args)

        self.cloud.refuse = {("upload", "/new")}
        with patch.object(self.engine, "_send_contents", add_theirs):
            self.engine.sync_dirty_entries()
        self.cloud.refuse = set()
        self.assert_contents(b"new", THEIRS)


class RetryTests(UploadTestCase):
    """Changes that can't be sent don't keep iCloud busy, nor keep others from being sent."""

    def setUp(self):
        super().setUp()
        del self.engine.UPLOAD_RETRY_SECONDS
        self.now = time.monotonic()
        clock = patch("driver.time.monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def passes(self, seconds, every=30):
        """Run upload passes for that long; return how many requests they made."""
        with patch.object(self.cloud, "post", wraps=self.cloud.post) as post:
            for _ in range(seconds // every):
                self.now += every
                self.engine.sync_dirty_entries()
            return post.call_count

    def test_refused_by_icloud(self):
        self.have("/a", "/b", "/c", "/A/", "/A/x")
        self.write("/new", b"new")
        self.write("/a", b"changed")
        self.rename("/b", "/b2")
        self.remove("/c")
        self.rename("/A", "/B")
        self.write("/B/x", b"changed")
        self.assertEqual(self.fs.mkdir("/New", 0o755), 0)
        self.write("/New/y", b"y")
        self.cloud.refuse = {
            ("upload", "/new"), ("update", "/a"), ("rename", "/b"), ("trash", "/c"), ("rename", "/A"), ("mkdir", "/New"),
        }
        self.assertGreater(self.passes(30), 5)
        self.assertLess(self.passes(6 * 3600) / 6, 25)
        self.cloud.refuse = set()
        self.passes(3600)
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(self.cloud.tree(), self.local())

    def test_sent_at_once_when_it_is_changed_or_asked_for(self):
        self.write("/a", b"one")
        self.write("/b", b"two")
        self.cloud.refuse = {("upload", "/a"), ("upload", "/b")}
        self.passes(2 * 3600)
        self.cloud.refuse = set()
        self.assertEqual(self.passes(60), 0)
        self.write("/a", b"three")
        self.passes(30)
        self.assertEqual(self.cloud.tree(), {"/a": b"three"})
        self.engine.run_manual_sync()
        self.assertEqual(self.cloud.tree(), {"/a": b"three", "/b": b"two"})

    def test_folder_that_cannot_be_created_is_tried_once_per_pass(self):
        self.assertEqual(self.fs.mkdir("/A", 0o755), 0)
        for number in range(30):
            self.write("/A/%d" % number, b"x")
        self.cloud.create_folders = Mock(return_value={"folders": [{"status": "UNKNOWN"}]})
        self.passes(30)
        self.cloud.create_folders.assert_called_once()

    def test_offline(self):
        for path in ("/a", "/b", "/c"):
            self.write(path, path.encode())
        with patch.object(self.cloud, "get_node_data", Mock(side_effect=ConnectionError("offline"))) as asked:
            self.passes(3600)
            self.assertLessEqual(asked.call_count, 2 * 3600 // 30)
        self.passes(60)  # The last one that failed lets the others go first.
        self.assertEqual(len(self.cloud.tree()), 3)

    def test_file_that_always_takes_too_long(self):
        send = self.engine._send_contents

        def time_out(stream, zone):
            if stream.name == "big":
                raise ConnectionError("timed out")
            return send(stream, zone)

        for path in ("/big", "/other", "/z"):
            self.write(path, path.encode())
        with patch.object(self.engine, "_send_contents", time_out):
            self.passes(60)
        self.assertEqual(self.cloud.tree(), {"/other": b"/other", "/z": b"/z"})

    def always_throttled(self, *paths):
        """Have iCloud answer 503 to each upload, rename or delete of these."""
        refuse = PyiCloudAPIResponseException("no", 503)
        commit, change = self.cloud.commit, self.cloud._change

        def refuse_upload(command):
            if "/" + command["path"]["path"] in paths:
                raise refuse
            return commit(command)

        def refuse_change(what, remote_id, *args, **kwargs):
            if self.cloud.path(remote_id) in paths:
                raise refuse
            return change(what, remote_id, *args, **kwargs)

        self.cloud.commit, self.cloud._change = refuse_upload, refuse_change

    def assert_others_are_sent(self, sync):
        self.have("/a-deleted", "/b-renamed", "/d-deleted", "/e-renamed")
        self.always_throttled("/a-deleted", "/b-renamed", "/c-new")
        self.write("/c-new", b"c")
        self.write("/f-new", b"f")
        for path in ("/a-deleted", "/d-deleted"):
            self.remove(path)
        self.rename("/b-renamed", "/b")
        self.rename("/e-renamed", "/e")
        sync()
        self.assertEqual(
            self.cloud.tree(),
            {"/a-deleted": b"/a-deleted", "/b-renamed": b"/b-renamed", "/e": b"/e-renamed", "/f-new": b"f"},
        )

    def test_some_that_are_always_throttled(self):
        self.assert_others_are_sent(lambda: self.passes(3600))

    def test_sync_now_with_some_that_are_always_throttled(self):
        self.assert_others_are_sent(lambda: [self.engine.run_manual_sync() for _ in range(4)])

    def test_many_that_are_always_throttled(self):
        """The others wait for one of them in each pass, not for all in turn."""
        bad = ["/bad%d" % number for number in range(10)]
        self.always_throttled(*bad)
        for path in bad:
            self.write(path, b"bad")
        self.passes(3600)
        for number in range(5):
            self.write("/good%d" % number, b"good")
            self.passes(90)
            self.assertIn("/good%d" % number, self.cloud.tree())
            self.passes(600)

    def test_what_waited_is_sent_in_the_same_pass(self):
        """Offline, the first change stops each pass. Others need it: what is in a new folder, or the delete of an old one."""
        self.have("/Old/", "/Old/x")
        self.assertEqual(self.fs.mkdir("/New", 0o755), 0)
        self.assertEqual(self.fs.mkdir("/New/New", 0o755), 0)
        self.write("/New/New/a", b"a")
        self.rename("/Old/x", "/x")
        self.remove("/Old")
        with patch.object(self.cloud, "post", Mock(side_effect=ConnectionError("offline"))), \
                patch.object(self.cloud, "_change", Mock(side_effect=ConnectionError("offline"))), \
                patch.object(self.cloud, "create_folders", Mock(side_effect=ConnectionError("offline"))):
            for _ in range(20):
                self.now += 30
                with contextlib.suppress(ConnectionError):
                    self.engine.sync_dirty_entries()
        self.assertEqual(self.engine.run_manual_sync()["uploads_remaining"], 0)
        self.assertEqual(self.cloud.tree(), {"/New": None, "/New/New": None, "/New/New/a": b"a", "/x": b"/Old/x"})


class ThrottledTests(UploadTestCase):
    """iCloud answers 429 (Too Many Requests) for a while, or refuses the session."""

    def setUp(self):
        super().setUp()
        self.now = time.monotonic()
        clock = patch("driver.time.monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def refuse(self, code):
        """Have iCloud refuse every request; return the mock that counts them."""
        refuse = Mock(side_effect=PyiCloudAPIResponseException("no", code))
        for name in ("post", "get_node_data", "get_file"):
            patcher = patch.object(self.cloud, name, refuse)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.engine.THROTTLED_RETRY_SECONDS = 0
        return refuse

    def let_pass(self):
        for name in ("post", "get_node_data", "get_file"):
            setattr(self.cloud, name, getattr(type(self.cloud), name).__get__(self.cloud))

    def test_uploads(self):
        self.have("/A/", *["/A/%d" % number for number in range(50)])
        for number in range(50):
            self.write("/A/%d" % number, b"changed")
        refused = self.refuse(429)
        for _ in range(6 * 120):
            self.now += 30
            try:
                self.engine.sync_dirty_entries()
            except PyiCloudAPIResponseException as exc:
                self.engine._note_api_error(exc, "upload")  # As _upload_loop() does.
        self.assertLess(refused.call_count, 40)
        self.let_pass()
        self.assertTrue(self.engine.run_manual_sync()["ok"], "Sync Now doesn't wait for the end of the pause")
        self.assertEqual(self.engine.requests_pause.seconds, 0)

    def test_background_downloads(self):
        paths = ["/%d" % number for number in range(30)]
        self.have_placeholders(*paths)
        refused, waits = self.refuse(429), []

        def wait(seconds):
            waits.append(seconds)
            self.now += seconds
            if len(waits) == 4:
                self.let_pass()
            return False

        later = []
        self.engine._schedule_download_with_delay = lambda path, delay: later.append((path, delay))
        with patch.object(self.engine.stop_event, "wait", wait):
            for path in paths:
                self.engine._download_job(path)
            self.assertEqual((waits, refused.call_count), ([60, 120, 240, 480], 4))
            self.assertEqual(later, [("/0", 60), ("/1", 120), ("/2", 240), ("/3", 480)])
            for path, _delay in later:
                self.engine._download_job(path)
        self.assertEqual(refused.call_count, 4)
        self.assertEqual(self.state.list_unhydrated_paths(), [])
        self.assertEqual(self.engine.download_retry_attempts, {})

    def test_one_file_that_is_always_throttled(self):
        """It holds up neither other downloads nor uploads."""
        self.have_placeholders("/bad", "/good")
        self.write("/mine", b"mine")
        get_file, bad = self.cloud.get_file, self.cloud.find("/bad")

        def refuse_one(document_id, *args, **kwargs):
            if self.cloud.file_id(document_id) == bad:
                raise PyiCloudAPIResponseException("no", 503)
            return get_file(document_id, *args, **kwargs)

        def wait(seconds):
            self.now += seconds
            waits.append(seconds)
            return len(waits) > 5

        self.cloud.get_file = refuse_one
        later, waits = [], []
        self.engine._schedule_download_with_delay = lambda path, delay: later.append(path)
        with patch.object(self.engine.stop_event, "wait", wait):
            self.engine._download_job("/bad")
            self.assertEqual(later, ["/bad"])
            self.engine.sync_dirty_entries()
            self.assertEqual(self.cloud.tree()["/mine"], b"mine")
            self.engine._download_job("/good")
            self.assertTrue(self.is_downloaded("/good"))

    def test_download_that_waits_ends_with_the_driver(self):
        self.have_placeholders("/a")
        self.refuse(429)
        self.engine.stop_event.set()
        self.engine._download_job("/a")
        self.assertFalse(self.is_downloaded("/a"))

    def test_opened_files(self):
        self.engine.revalidate_on_open = True
        self.have("/A/", *["/A/%d" % number for number in range(20)])
        self.have_placeholders("/B/", *["/B/%d" % number for number in range(20)])
        for code in (429, 421, 500):
            with self.subTest(code=code):
                self.now += 3600
                self.engine.listed_at.clear()
                self.engine.auth_expired_since = None
                refused = self.refuse(code)
                for number in range(20):
                    self.assertEqual(self.read("/A/%d" % number), b"/A/%d" % number)
                self.assertLessEqual(refused.call_count, 2)
                for number in range(20) if code != 500 else ():
                    self.assertEqual(self.read("/B/%d" % number), -errno.EIO)
                self.assertLessEqual(refused.call_count, 3)
                self.let_pass()
        self.now += 30
        self.assertEqual(self.read("/B/1"), b"/B/1")

    def test_files_that_cannot_be_downloaded(self):
        """Their folder is listed once, to see if others have replaced them."""
        paths = ["/%d" % number for number in range(20)]
        self.have_placeholders(*paths)
        for path in paths[:10]:
            self.delete_on_icloud(path)
            self.cloud.add(path, THEIRS)
        get_file = self.cloud.get_file
        old = {self.state.get_entry(path)["remote_drivewsid"] for path in paths}

        def refuse_old(document_id, *args, **kwargs):
            if self.cloud.file_id(document_id) in old:
                raise PyiCloudAPIResponseException("gone", 404)
            return get_file(document_id, *args, **kwargs)

        self.cloud.get_file = refuse_old
        with patch.object(self.cloud, "get_node_data", wraps=self.cloud.get_node_data) as listed:
            for path in paths:
                self.assertEqual(self.read(path), THEIRS if path in paths[:10] else -errno.EIO)
        self.assertLessEqual(listed.call_count, 2)


class UnfinishedFileTests(UploadTestCase):
    """A file isn't sent while a program is still writing it."""

    def setUp(self):
        super().setUp()
        self.now = time.monotonic()
        clock = patch("driver.time.monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def sent_while_written(self, seconds, every=20):
        """Add to the file that often, with an upload pass after each time; return how often it was sent."""
        self.cloud.log.clear()
        for _ in range(seconds // every):
            self.now += every
            self.assertEqual(self.fs.write("/big", b"x" * 10, self.mirror.stat_local("/big").st_size), 10)
            self.engine.sync_dirty_entries()
        return len(self.cloud.log)

    def test_copied_for_minutes(self):
        self.assertEqual(self.fs.create("/big", os.O_CREAT | os.O_WRONLY), 0)
        self.write("/other", b"other")
        self.assertEqual(self.sent_while_written(300), 1)
        self.assertEqual(self.cloud.tree(), {"/other": b"other"})
        self.assertEqual(self.fs.release("/big", os.O_WRONLY), 0)
        self.assert_everywhere({"/big": b"x" * 150, "/other": b"other"})

    def test_close_that_is_not_seen(self):
        self.assertEqual(self.fs.create("/big", os.O_CREAT | os.O_WRONLY), 0)
        self.assertEqual(self.sent_while_written(100), 0)
        self.now += 60
        self.assert_everywhere({"/big": b"x" * 50})

    def test_written_all_the_time(self):
        self.have("/big")
        self.assertIn(self.sent_while_written(3600), range(4, 8))

    def downloads_while_kept_open(self, body, every=30, write_again=False):
        """Change /big, keep it open for 20 minutes, with upload passes; return how often iCloud's version was downloaded."""
        with patch.object(self.cloud, "get_file", wraps=self.cloud.get_file) as get_file:
            self.assertEqual(self.fs.write("/big", body, 0), len(body))
            for _ in range(1200 // every):
                self.now += every
                if write_again:
                    self.assertEqual(self.fs.write("/big", body, 0), len(body))
                self.engine.sync_dirty_entries()
            return get_file.call_count

    def test_kept_open_after_a_change_on_another_device(self):
        for theirs in (THEIRS, b"mine"[::-1]):
            with self.subTest(theirs=theirs):
                self.have("/big")
                self.fs.truncate("/big", 0)
                self.change_on_icloud("/big", theirs)
                self.assertLessEqual(self.downloads_while_kept_open(b"mine"), 1)
                self.assertEqual(sorted(self.cloud.tree().values()), sorted([b"mine", theirs]))
                self.assertEqual(self.state.list_dirty_entries(), [])
                for path in self.local():
                    self.remove(path)
                self.settle()

    def test_kept_open_after_an_answer_got_lost(self):
        for write_again in (False, True):
            with self.subTest(write_again=write_again):
                self.have("/big")
                self.write("/big", b"first")
                commit = type(self.cloud).commit
                with patch.object(self.cloud, "commit", lambda command: (commit(self.cloud, command), 1 / 0)):
                    self.engine.sync_dirty_entries()
                self.assertLessEqual(self.downloads_while_kept_open(b"second", write_again=write_again), 1)
                self.assertEqual(self.cloud.tree(), {"/big": b"second"})
                self.remove("/big")
                self.settle()

    def test_nothing_is_downloaded_while_it_is_written(self):
        """iCloud has a version of the same size from another device."""
        self.have("/big")
        self.change_on_icloud("/big", b"1234")
        self.fs.truncate("/big", 0)
        self.assertEqual(self.downloads_while_kept_open(b"mine", write_again=True), 0)
        self.assert_contents(b"mine", b"1234")

    def test_moved_out_of_a_deleted_folder(self):
        self.have("/A/", "/A/big")
        self.rename("/A/big", "/big")
        self.assertEqual(self.sent_while_written(20), 0)
        self.remove("/A")
        self.assertEqual(self.sent_while_written(20), 0)
        self.assertEqual(self.fs.release("/big", os.O_WRONLY), 0)
        self.assert_everywhere({"/big": b"/A/big" + b"x" * 20})

    def test_sync_now(self):
        self.assertEqual(self.fs.create("/big", os.O_CREAT | os.O_WRONLY), 0)
        self.sent_while_written(20)
        result = self.engine.run_manual_sync()
        self.assertEqual((result["ok"], result["uploads_remaining"], result["files_being_written"]), (False, 1, 1))
        # What 'icloudctl sync' says comes from the marker file.
        with tempfile.TemporaryDirectory() as folder:
            driver.write_sync_marker(folder + "/sync_done", result, time.time(), time.monotonic())
            with open(folder + "/sync_done", encoding="utf-8") as marker:
                reasons = sync.failure_reasons(json.load(marker))
        self.assertEqual(reasons, ["1 file is still being written by a program and will be uploaded after that"])


if __name__ == "__main__":
    unittest.main()
