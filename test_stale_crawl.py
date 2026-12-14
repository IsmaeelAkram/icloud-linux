"""A crawl can take hours; what it listed early must not undo syncs made meanwhile."""
import time
from unittest.mock import Mock

import test_crawl_safety
from driver import ROOT_DRIVEWSID


def meta(path, remote_id, entry_type="file", size=3, etag="etag-1"):
    return {
        "path": path,
        "type": entry_type,
        "parent_path": path.rsplit("/", 1)[0] or "/",
        "remote_drivewsid": remote_id,
        "remote_docwsid": remote_id,
        "remote_etag": etag,
        "remote_stamp": None,
        "remote_zone": "zone",
        "remote_shareid": None,
        "size": size,
        "mtime": 100,
    }


class StaleCrawlTests(test_crawl_safety.EngineTestCase):
    def setUp(self):
        super().setUp()
        self.node = Mock()
        self.node.move_to_trash.return_value = {"items": [{"status": "OK", "etag": "2"}]}
        self.engine._node_from_entry = Mock(return_value=self.node)
        self.engine._ensure_remote_parent = Mock(
            return_value=Mock(data={"zone": "zone", "drivewsid": ROOT_DRIVEWSID}, get_children=Mock(return_value=[]))
        )

    def apply(self, *metas, started=None):
        return self.engine._apply_remote_snapshot(
            {item["remote_drivewsid"]: item for item in metas},
            crawl_started_at=self.started if started is None else started,
            crawl={"complete": True},
        )

    def upload(self, path, new_id, size=7):
        self.engine._current_item = Mock(return_value=None)  # It was deleted.
        self.engine._send_contents = Mock(return_value=("doc", {}, {}))
        self.engine._commit = Mock(return_value=meta(path, new_id, size=size, etag="etag-2"))
        self.engine._sync_file(self.state.get_entry(path))

    def begin_crawl(self):
        self.started = int(time.time())

    def read(self, path):
        return self.mirror.read(path, 100, 0)

    def test_upload_during_crawl_keeps_the_new_copy(self):
        self.add_local_entry("/note.md", "file", "old", dirty=True, content=b"new text")
        self.begin_crawl()
        self.upload("/note.md", "new")

        applied = self.apply(meta("/note.md", "old"))

        entry = self.state.get_entry("/note.md")
        self.assertEqual(entry["remote_drivewsid"], "new")
        self.assertTrue(entry["hydrated"])
        self.assertEqual(self.read("/note.md"), b"new text")
        self.assertEqual((applied["added"], applied["removed"]), (0, 0))
        self.engine._schedule_download.assert_not_called()

    def test_edit_after_that_upload_makes_no_conflict_copy(self):
        self.add_local_entry("/note.md", "file", "old", dirty=True)
        self.begin_crawl()
        self.upload("/note.md", "new")
        self.state.mark_dirty("/note.md")

        self.assertEqual(self.apply(meta("/note.md", "old"))["conflicts"], 0)
        self.assertEqual([entry["path"] for entry in self.state.list_entries()], ["/note.md"])

    def test_file_deleted_during_crawl_does_not_come_back(self):
        self.add_local_entry("/gone.md", "file", "old", dirty=True)
        self.begin_crawl()
        self.state.mark_tombstone("/gone.md")
        self.engine._sync_tombstone(self.state.get_entry("/gone.md"))

        self.apply(meta("/gone.md", "old"))

        self.assertIsNone(self.state.get_entry("/gone.md"))

    def test_folder_deleted_during_crawl_does_not_come_back(self):
        self.add_local_entry("/dir", "folder", "dir-id", dirty=True)
        self.add_local_entry("/dir/a.md", "file", "a-id")
        self.begin_crawl()
        self.state.mark_tombstone("/dir")
        self.engine._sync_tombstone(self.state.get_entry("/dir"))

        self.apply(meta("/dir", "dir-id", "folder", 0), meta("/dir/a.md", "a-id"))

        self.assertEqual(self.state.count_entries(), 0)

    def test_folder_renamed_during_crawl_keeps_its_new_name(self):
        self.add_local_entry("/new", "folder", "dir-id")
        self.add_local_entry("/new/a.md", "file", "a-id")
        self.begin_crawl()
        self.state.mark_synced_subtree("/new", "dir-id")

        self.apply(meta("/old", "dir-id", "folder", 0), meta("/old/a.md", "a-id"), meta("/old/b.md", "b-id"))

        self.assertEqual([entry["path"] for entry in self.state.list_entries()], ["/new", "/new/a.md"])

    def test_item_replaced_remotely_and_revalidated_during_crawl(self):
        self.add_local_entry("/doc.md", "file", "old")
        self.engine.revalidate_on_open = True
        self.engine._refresh_child_meta = Mock(return_value=meta("/doc.md", "new", etag="etag-2"))
        self.engine.ensure_local_file = Mock()
        self.begin_crawl()
        self.assertTrue(self.engine.revalidate_file("/doc.md"))

        self.apply(meta("/doc.md", "old"))

        self.assertEqual(self.state.get_entry("/doc.md")["remote_drivewsid"], "new")

    def test_next_crawl_applies_remote_changes_again(self):
        self.add_local_entry("/note.md", "file", "old", dirty=True)
        self.begin_crawl()
        self.upload("/note.md", "new")
        later = int(time.time()) + self.engine.LISTING_MEMORY_SECONDS + 10

        self.apply(meta("/note.md", "newer", size=9, etag="etag-3"), started=later)

        entry = self.state.get_entry("/note.md")
        self.assertEqual((entry["remote_drivewsid"], entry["size"]), ("newer", 9))
        self.assertEqual(self.engine.retired_remote_ids, {})

    def test_newer_version_of_an_uploaded_file_listed_by_the_same_crawl_is_applied(self):
        self.add_local_entry("/note.md", "file", "old", dirty=True)
        self.begin_crawl()
        self.upload("/note.md", "new")

        for listed_at, etag in ((self.started, "etag-2"), (time.time() + 1, "etag-3")):
            self.apply({**meta("/note.md", "new", size=9, etag="etag-3"), "listed_at": listed_at})
            self.assertEqual(self.state.get_entry("/note.md")["remote_etag"], etag)
