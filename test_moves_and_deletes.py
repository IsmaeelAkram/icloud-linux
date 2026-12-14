import errno
import itertools
import os
import time
import unittest
from unittest.mock import Mock, patch

import test_driver
from driver import ROOT_DRIVEWSID, TRASH_PARENT_ID, is_desktop_trash_path
from pyicloud.exceptions import PyiCloudAPIResponseException
from pyicloud.services.drive import DriveNode

ZONE = "com.apple.CloudDocs"


class NotKnown(BaseException):
    """What the real iCloud answers to a request hasn't been tried, so no code should depend on it."""


class FakeICloud:
    """iCloud Drive in memory, at the level of pyicloud's DriveService.

    It answers as the real one was seen to do, and raises NotKnown for what
    wasn't tried there. An etag has two halves. Moving and deleting change only
    the first; saving a file changes both, and so does RENAMING it, which keeps
    its size and dateModified. Moves and deletes need the current etag, but
    renames and new contents are accepted whatever has happened to the item
    since, even in the trash. Only folders can be listed.
    """

    service_root, _document_root, params = "https://drive", "https://docs", {}
    # Not seen: whether answers to renames and moves have it apart from the name, as listings do, or not at all.
    changes_have_extension = True

    def __init__(self):
        self.items = {
            ROOT_DRIVEWSID: {"type": "FOLDER", "name": "root", "parent": None, "structure": 1, "content": 1}
        }
        self.session = self
        self.log = []  # What was done, as (what, path before it).
        self.refuse = set()  # Such changes are answered with UNKNOWN.
        self.serial = itertools.count(1)
        self.token = 0  # The cookie has another one after each answer.
        self.tokens = set()  # Those that uploads began with.
        self.without_size = set()  # Ids of files that listings give no size of. Nobody has tried that with packages.
        self.clock = itertools.count(1767225600)  # When other devices save something; 2026-01-01.

    def add(self, path, body=None):
        return self._new(self.find(os.path.dirname(path)), os.path.basename(path), body)

    def _new(self, parent, name, body, document_id=None, mtime=None):
        kind = "FOLDER" if body is None else "FILE"
        remote_id = "%s::%s::%s" % (kind, ZONE, document_id or "item-%d" % next(self.serial))
        if remote_id in self.items:
            raise NotKnown("a second file with the same document_id")
        self.items[remote_id] = {
            "type": kind, "name": self._free_name(parent, name, body is None), "parent": parent, "body": body,
            "structure": 1, "content": 1, "mtime": mtime or next(self.clock),
        }
        self.items[parent]["structure"] += 1
        return remote_id

    def change(self, path, **changes):
        """Give the item at *path*, or with that id, another "name", "parent" or "body", like another device."""
        item = self.items[self.find(path) if path.startswith("/") else path]
        if "body" in changes:
            item["mtime"] = next(self.clock)
        self._update(item, changes)

    @staticmethod
    def _update(item, changes):
        item.update(changes)
        item["structure"] += 1
        if "body" in changes or "name" in changes:
            item["content"] += 1

    def _free_name(self, parent, name, is_folder):
        if len(name) > 255:
            raise NotKnown("a name of more than 255 characters")
        if parent == TRASH_PARENT_ID:
            return name
        taken, number, free = {self.items[child]["name"] for child in self._children(parent)}, 2, name
        while free in taken:
            base, extension = (name, "") if is_folder else os.path.splitext(name)
            free, number = "%s %d%s" % (base, number, extension), number + 1
        return free

    def _children(self, folder):
        return [remote_id for remote_id, item in self.items.items() if item["parent"] == folder]

    def find(self, path):
        found = ROOT_DRIVEWSID
        for name in path.strip("/").split("/") if path.strip("/") else []:
            found = next(child for child in self._children(found) if self.items[child]["name"] == name)
        return found

    def path(self, remote_id):
        """Return where an item is; what is in Recently Deleted starts with TRASH_ROOT."""
        names = []
        while remote_id not in (ROOT_DRIVEWSID, TRASH_PARENT_ID):
            names.append(self.items[remote_id]["name"])
            remote_id = self.items[remote_id]["parent"]
        return ("" if remote_id == ROOT_DRIVEWSID else remote_id) + "/" + "/".join(reversed(names))

    def tree(self):
        """Return {path: contents, or None for a folder} of what is not deleted."""
        paths = {self.path(remote_id): item.get("body") for remote_id, item in self.items.items()}
        return {path: body for path, body in sorted(paths.items()) if path.startswith("/") and path != "/"}

    def _data(self, remote_id):
        item = self.items[remote_id]
        data = {"drivewsid": remote_id, "docwsid": remote_id.split("::")[-1], "name": item["name"],
                "type": item["type"], "parentId": item["parent"], "zone": ZONE}
        if item["parent"]:
            data["etag"] = self.etag(remote_id)
        if item["parent"] == TRASH_PARENT_ID:
            data["restorePath"] = item["name"]
        if item["type"] == "FILE":
            base, extension = os.path.splitext(item["name"])
            if extension:
                data.update(name=base, extension=extension[1:])
            modified = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(item["mtime"]))
            data.update(size=len(item["body"]), dateModified=modified)
            if remote_id in self.without_size:
                del data["size"]
        return data

    def etag(self, remote_id):
        return "%(structure)d::%(content)d" % self.items[remote_id]

    def get_node_data(self, remote_id, share_id=None):
        return self._list([remote_id])[0]

    def _list(self, remote_ids):
        """Answer retrieveItemDetailsInFolders."""
        if any(remote_id.startswith("FILE::") for remote_id in remote_ids):
            raise PyiCloudAPIResponseException("Authentication required for Account.", 500)
        answers = []
        for remote_id in remote_ids:
            if remote_id in self.items:
                children = [self._data(child) for child in self._children(remote_id)]
                answers.append({**self._data(remote_id), "status": "OK", "numberOfItems": len(children), "items": children})
            elif remote_id == TRASH_PARENT_ID:
                raise NotKnown("listing the trash")
            else:
                answers.append({"status": "ID_INVALID", "numberOfItems": 0, "items": []})
        return answers

    def details(self, remote_ids):
        """Answer retrieveItemDetails."""
        if ROOT_DRIVEWSID in remote_ids or TRASH_PARENT_ID in remote_ids or not remote_ids:
            raise NotKnown("details of the top folder, the trash or nothing")
        known = [self._data(remote_id) for remote_id in remote_ids if remote_id in self.items]
        return {"items": [{key: value for key, value in data.items() if key != "type"} for data in known]}

    @property
    def root(self):
        return DriveNode(self, self.get_node_data(ROOT_DRIVEWSID))

    def post(self, url, json=None, files=None, params=None, **kwargs):
        self.token += 1
        if files:  # The contents of a file, which change nothing yet. Here, they are their own checksum.
            body = next(iter(files.values())).read()
            answer = {"singleFile": {
                "fileChecksum": body, "wrappingKey": "w", "referenceChecksum": "r", "size": len(body),
                **({"receipt": "c"} if body else {}),
            }}
        elif url == self._document_root + "/ws/%s/update/documents" % ZONE:
            if params["token"] not in self.tokens:
                raise NotKnown("another token than the upload began with")
            answer = self.commit(json)
        elif url == self.service_root + "/retrieveItemDetailsInFolders":
            answer = self._list([item["drivewsid"] for item in json])
        elif url == self.service_root + "/retrieveItemDetails":
            answer = self.details([item["drivewsid"] for item in json["items"]])
        else:
            raise NotKnown(url)
        return Mock(json=Mock(return_value=answer))

    def commit(self, command):
        """Give the contents that were sent before to a file, or add one with them."""
        body, mtime = command["data"]["signature"], command["mtime"] // 1000
        if command["command"] == "add_file":
            docwsid, name = command["path"]["starting_document_id"], command["path"]["path"]
            folder = next((key for key in self.items if key in (ROOT_DRIVEWSID, "FOLDER::%s::%s" % (ZONE, docwsid))
                           and key.endswith("::" + docwsid)), None)
            if folder is None:
                raise NotKnown("a new file for an unknown folder")
            if ("upload", self.path(folder).rstrip("/") + "/" + name) in self.refuse:
                return self._refused()
            remote_id = self._new(folder, name, body, command["document_id"], mtime)
            self.log.append(("upload", self.path(remote_id)))
        else:  # Whatever name and folder it is said to have.
            remote_id = self.file_id(command["document_id"])
            if remote_id not in self.items:
                raise NotKnown("new contents for an unknown file")
            if ("update", self.path(remote_id)) in self.refuse:
                return self._refused()
            self._update(self.items[remote_id], {"body": body, "mtime": mtime})
            self.log.append(("update", self.path(remote_id)))
        item = self.items[remote_id]
        return {"results": [{"status": {"status_code": 0, "error_message": "OK"}, "document": {
            "document_id": remote_id.split("::")[-1], "item_id": "i", "etag": self.etag(remote_id), "name": item["name"],
            "size": len(body), "mtime": command["mtime"], "zone": ZONE, "type": "FILE",
            # It isn't known what it says about a file in the trash.
            **({"parent_id": item["parent"].split("::")[-1], "deleted": False} if item["parent"] != TRASH_PARENT_ID else {}),
        }}]}

    @staticmethod
    def _refused():
        return {"results": [{"status": {"status_code": 5, "error_message": "full"}}]}

    def _get_token_from_cookie(self):
        return {"token": self.token}

    def _get_upload_contentws_url(self, stream, zone, params):
        self.token += 1
        self.tokens.add(params["token"])
        return "new-%d" % next(self.serial), "https://content"

    def _raise_if_error(self, response):
        pass

    def _change(self, what, remote_id, etag, **changes):
        item = self.items.get(remote_id)
        if item is None:
            if what == "move":
                raise NotKnown("moving an unknown item")
            return {"items": [{"status": "ID_INVALID" if what == "rename" else "ETAG_CONFLICT"}]}
        path = self.path(remote_id)
        if (what, path) in self.refuse:
            return {"items": [{"drivewsid": remote_id, "status": "UNKNOWN"}]}
        if what != "rename":
            if changes["parent"] not in (TRASH_PARENT_ID, *self.items):
                return {"items": [{"status": "DESTINATION_ID_INVALID"}]}
            if etag != self.etag(remote_id):
                return self._changed(remote_id, "ETAG_CONFLICT")
            if item["parent"] == TRASH_PARENT_ID and (what == "move" or item["type"] == "FILE"):
                raise NotKnown("moving or deleting what was deleted, with its current etag")
            if what == "move" and item["parent"] == changes["parent"]:
                raise NotKnown("moving to the same folder")
        elif item["name"] == changes["name"]:
            raise NotKnown("renaming to the same name")
        into_itself = what == "move" and (self.path(changes["parent"]) + "/").startswith(path + "/")
        if not into_itself:  # That does nothing.
            parent, item["parent"] = changes.get("parent", item["parent"]), None  # Its own name isn't taken.
            name = self._free_name(parent, changes.get("name", item["name"]), item["type"] != "FILE")
            renamed = {"name": name} if name != item["name"] else {}
            self._update(item, {"parent": parent, **renamed})
            if what == "move":
                self.items[parent]["structure"] += 1
        self.log.append((what, path))
        return self._changed(remote_id, "OK")

    def _changed(self, remote_id, status):
        data = {**self._data(remote_id), "status": status}
        if not self.changes_have_extension:
            data.pop("extension", None)
        return {"items": [data]}

    def move_items_to_trash(self, remote_id, etag):
        return self._change("trash", remote_id, etag, parent=TRASH_PARENT_ID)

    def rename_items(self, remote_id, etag, name):
        return self._change("rename", remote_id, etag, name=name)

    def move_nodes_to_node(self, nodes, destination):
        return self._change("move", nodes[0].data["drivewsid"], nodes[0].data["etag"], parent=destination.data["drivewsid"])

    def create_folders(self, parent, name):
        if parent not in self.items:
            return {"folders": [{"status": "DESTINATION_ID_INVALID"}]}
        if len(name) > 255:
            return {"folders": [{"status": "FORBIDDEN"}]}
        if self._free_name(parent, name, True) != name or ("mkdir", self.path(parent).rstrip("/") + "/" + name) in self.refuse:
            return {"folders": [{"status": "UNKNOWN"}]}
        self.log.append(("mkdir", self.path(self._new(parent, name, None))))
        return {"folders": [{"status": "OK"}]}

    @staticmethod
    def file_id(document_id):
        return "FILE::%s::%s" % (ZONE, document_id)

    def get_file(self, document_id, zone=None, **kwargs):
        body = self.items[self.file_id(document_id)]["body"]
        if not body:
            raise PyiCloudAPIResponseException("Bad Request", 400)
        return Mock(iter_content=lambda size: iter([body]))


class CloudTestCase(test_driver.DesktopTestCase):
    """A mounted folder and a fake iCloud that keeps its own items."""

    def setUp(self):
        super().setUp()
        self.cloud = self.api.drive = FakeICloud()
        self.engine.UPLOAD_RETRY_SECONDS = 0  # The time passes between two passes.
        self.engine.REPEAT_SECONDS = 0

    def have(self, *paths):
        """Put items on iCloud and sync them. Folders end with "/"; a file has its path as contents."""
        for path in paths:
            self.cloud.add(path.rstrip("/"), None if path.endswith("/") else path.encode())
        self.crawl()

    def crawl(self):
        later = int(time.time()) + 60
        snapshot = self.engine._crawl_remote_snapshot()
        applied = self.engine._apply_remote_snapshot(snapshot, crawl_started_at=later)
        for path in self.state.list_unhydrated_paths():
            self.engine.ensure_local_file(path)
        return applied

    def write(self, path, body):
        if not self.mirror.exists(path):
            self.assertEqual(self.fs.create(path, os.O_CREAT | os.O_WRONLY), 0)
        self.assertEqual(self.fs.truncate(path, 0), 0)
        self.assertEqual(self.fs.write(path, body, 0), len(body))
        self.assertEqual(self.fs.release(path, os.O_WRONLY), 0)

    def rename(self, oldpath, newpath):
        self.assertEqual(self.fs.rename(oldpath, newpath), 0)

    def remove(self, path):
        """Like rm -rf."""
        if not self.mirror.is_dir(path):
            return self.assertEqual(self.fs.unlink(path), 0)
        for name in self.mirror.listdir(path):
            self.remove(path + "/" + name)
        self.assertEqual(self.fs.rmdir(path), 0)

    def trash(self, path):
        self.rename(path, self.TRASH + "/files/" + os.path.basename(path))

    def undo(self, path):
        self.rename(self.TRASH + "/files/" + os.path.basename(path), path)

    def local(self):
        """Return {path: contents, or None for a folder} of what the user sees."""
        found, folders = {}, ["/"]
        while folders:
            folder = folders.pop()
            for name in self.mirror.listdir(folder):
                path = folder.rstrip("/") + "/" + name
                if path == self.TRASH:
                    continue
                found[path] = None if self.mirror.is_dir(path) else self.mirror.read(path, 1000, 0)
                if found[path] is None:
                    folders.append(path)
        return dict(sorted(found.items()))

    def assert_everywhere(self, expected, passes=2):
        """Upload and crawl; then iCloud, the local files and the sync state must all match *expected*."""
        for _ in range(passes):
            self.engine.sync_dirty_entries()
            self.crawl()
        self.assertEqual(self.cloud.tree(), expected)
        self.assertEqual(self.local(), expected)
        self.assertEqual([entry["path"] for entry in self.state.list_entries()], sorted(expected))
        self.assertEqual(self.state.list_dirty_entries(), [])


class SimilarNamesTests(CloudTestCase):
    """What is done to a folder must not touch one whose name only looks like it to SQL's LIKE."""

    PAIRS = (("my_notes", "my-notes"), ("Docs", "docs"), ("100%", "100 euro"))

    def each_pair(self):
        for name, similar in self.PAIRS:
            with self.subTest(name=name):
                self.have("/%s/" % name, "/%s/a" % name, "/%s/" % similar, "/%s/a" % similar, "/%s/b" % similar)
                self.write("/%s/a" % similar, b"edited")
                self.write("/%s/new" % similar, b"new")
                yield "/" + name, "/" + similar
                expected = {
                    "/" + similar: None, "/%s/a" % similar: b"edited",
                    "/%s/b" % similar: b"/%s/b" % similar.encode(), "/%s/new" % similar: b"new",
                }
                self.assert_everywhere({**self.kept, **expected})
                for path in ("/" + similar, *self.kept):
                    if path.count("/") == 1:
                        self.remove(path)
                self.assert_everywhere({})

    def test_deleted(self):
        self.kept = {}
        for path, _similar in self.each_pair():
            self.remove(path)

    def test_moved_to_the_trash(self):
        self.kept = {}
        for path, _similar in self.each_pair():
            self.trash(path)

    def test_renamed(self):
        for path, _similar in self.each_pair():
            self.kept = {"/z": None, "/z/a": path.encode() + b"/a"}
            self.rename(path, "/z")

    def test_renamed_on_icloud(self):
        for path, _similar in self.each_pair():
            self.kept = {"/z": None, "/z/a": path.encode() + b"/a"}
            self.cloud.change(path, name="z")
            self.crawl()

    def test_deleted_on_icloud(self):
        self.kept = {}
        for path, _similar in self.each_pair():
            self.cloud.change(path, parent=TRASH_PARENT_ID)
            self.crawl()


class ReusedNameTests(CloudTestCase):
    """A name can be used again before iCloud has got the delete of what had it."""

    def setUp(self):
        super().setUp()
        self.have("/A/", "/A/x", "/A/old", "/B/", "/B/x", "/B/y", "/f")

    def deletes(self):
        """Yield each way to delete a folder, starting anew for each."""
        for delete in (self.remove, self.trash):
            with self.subTest(delete=delete.__name__):
                yield delete
                for path in list(self.local()):
                    if self.mirror.exists(path):
                        self.remove(path)
                self.mirror.remove_tree(self.TRASH + "/files/A")
                self.assert_everywhere({})
                self.have("/A/", "/A/x", "/A/old", "/B/", "/B/x", "/B/y", "/f")

    def test_folder_renamed_to_a_deleted_one(self):
        for delete in self.deletes():
            self.write("/B/x", b"edited")
            self.write("/B/new", b"new")
            delete("/A")
            self.rename("/B", "/A")
            self.assert_everywhere({"/A": None, "/A/new": b"new", "/A/x": b"edited", "/A/y": b"/B/y", "/f": b"/f"})

    def test_new_folder_renamed_to_a_deleted_one(self):
        for delete in self.deletes():
            self.fs.mkdir("/build", 0o755)
            self.write("/build/x", b"new")
            delete("/A")
            self.rename("/build", "/A")
            self.remove("/B")
            self.assert_everywhere({"/A": None, "/A/x": b"new", "/f": b"/f"})

    def test_check_before_the_delete_is_sent(self):
        for delete in self.deletes():
            delete("/A")
            self.rename("/B", "/A")
            expected = {"/A": None, "/A/x": b"/B/x", "/A/y": b"/B/y", "/f": b"/f"}
            self.crawl()
            self.assertEqual(self.local(), expected)
            self.assert_everywhere(expected)

    def test_file_renamed_to_a_deleted_folder(self):
        for delete in self.deletes():
            self.write("/f", b"edited")
            delete("/A")
            self.rename("/f", "/A")
            self.assert_everywhere({"/A": b"edited", "/B": None, "/B/x": b"/B/x", "/B/y": b"/B/y"})

    def test_folder_renamed_to_a_deleted_file(self):
        self.remove("/f")
        self.remove("/A")
        self.rename("/B", "/f")
        self.assert_everywhere({"/f": None, "/f/x": b"/B/x", "/f/y": b"/B/y"})

    def test_renamed_while_the_delete_is_sent(self):
        self.trash("/A")
        send = self.cloud.move_items_to_trash

        def rename_first(remote_id, etag):
            self.rename("/B", "/A")
            return send(remote_id, etag)

        self.cloud.move_items_to_trash = rename_first
        self.engine.sync_dirty_entries()
        self.cloud.move_items_to_trash = send
        self.assert_everywhere({"/A": None, "/A/x": b"/B/x", "/A/y": b"/B/y", "/f": b"/f"})
        self.assertEqual([path for what, path in self.cloud.log if what == "trash"], ["/A"])

    def test_renamed_on_icloud_to_one_deleted_here(self):
        self.remove("/f")
        remote_id = self.cloud.find("/f")
        self.cloud.refuse.add(("trash", "/f"))
        self.engine.sync_dirty_entries()
        self.cloud.change(remote_id, name="g")
        self.cloud.change("/B/x", parent=ROOT_DRIVEWSID, name="f")
        self.crawl()
        self.assertEqual(self.mirror.read("/f", 10, 0), b"/B/x")
        self.assertEqual(self.state.get_entry("/f")["remote_drivewsid"], self.cloud.find("/f"))

    def test_rename_that_cannot_be_recorded_is_undone(self):
        self.remove("/A")
        before = self.local()
        self.state.conn.execute("CREATE TRIGGER full BEFORE UPDATE ON entries WHEN NEW.path = '/A/y' BEGIN SELECT RAISE(FAIL, 'disk full'); END")
        self.assertEqual(self.fs.rename("/B", "/A"), -errno.EIO)
        self.state.conn.execute("DROP TRIGGER full")
        self.assertEqual(self.local(), before)
        self.assert_everywhere({"/B": None, "/B/x": b"/B/x", "/B/y": b"/B/y", "/f": b"/f"})

    def test_trashing_or_undoing_that_cannot_be_recorded_is_undone(self):
        def fails(action, *args):
            before, entries = self.local(), self.state.list_entries()
            self.state.conn.execute(
                "CREATE TRIGGER full BEFORE INSERT ON pending_ops WHEN NEW.path LIKE '%B%' BEGIN SELECT RAISE(FAIL, 'disk full'); END"
            )
            self.assertEqual(self.fs.rename(*args), -errno.EIO)
            self.state.conn.execute("DROP TRIGGER full")
            self.assertEqual((self.local(), self.state.list_entries()), (before, entries))
            action(args[0] if is_desktop_trash_path(args[1]) else args[1])

        in_trash = self.TRASH + "/files/B"
        self.write("/B/new", b"new")
        self.rename("/f", "/B/f")  # Trashing the folder sends its delete and that of this file.
        fails(self.trash, "/B", in_trash)
        self.engine.sync_dirty_entries()
        fails(self.undo, in_trash, "/B")
        self.assert_everywhere({
            "/A": None, "/A/old": b"/A/old", "/A/x": b"/A/x",
            "/B": None, "/B/f": b"/f", "/B/new": b"new", "/B/x": b"/B/x", "/B/y": b"/B/y",
        })

    def test_folder_created_again(self):
        for delete in self.deletes():
            delete("/A")
            self.assertEqual(self.fs.mkdir("/A", 0o755), 0)
            self.write("/A/x", b"new")
            self.assert_everywhere({"/A": None, "/A/x": b"new", "/B": None, "/B/x": b"/B/x", "/B/y": b"/B/y", "/f": b"/f"})

    def test_folder_created_again_while_its_delete_fails(self):
        self.trash("/A")
        self.fs.mkdir("/A", 0o755)
        self.write("/A/x", b"new")
        self.cloud.refuse.add(("trash", "/A"))
        for _ in range(2):
            self.engine.sync_dirty_entries()
            self.crawl()
            self.assertEqual(self.mirror.listdir("/A"), ["x"])
            self.assertEqual(self.cloud.tree()["/A/x"], b"/A/x")
        self.cloud.refuse.clear()
        self.assert_everywhere({"/A": None, "/A/x": b"new", "/B": None, "/B/x": b"/B/x", "/B/y": b"/B/y", "/f": b"/f"})

    def test_folder_created_with_the_name_of_a_deleted_file(self):
        self.remove("/f")
        self.remove("/A")
        self.remove("/B")
        self.assertEqual(self.fs.mkdir("/f", 0o755), 0)
        self.write("/f/new", b"new")
        self.assert_everywhere({"/f": None, "/f/new": b"new"})

    def test_file_created_with_the_name_of_a_deleted_folder(self):
        for delete in self.deletes():
            delete("/A")
            self.write("/A", b"new")
            self.remove("/B")
            self.assert_everywhere({"/A": b"new", "/f": b"/f"})

    def test_folder_from_the_trash_under_the_name_of_another_deleted_one(self):
        self.trash("/A")
        self.engine.sync_dirty_entries()
        self.state.trashed_entries.clear()  # As after a restart.
        self.rename("/B", "/A")
        self.engine.sync_dirty_entries()
        self.rename("/A", self.TRASH + "/files/A.2")
        self.undo("/A")
        self.assert_everywhere({"/A": None, "/A/old": b"/A/old", "/A/x": b"/A/x", "/f": b"/f"})

    def test_long_name_used_again(self):
        rename_items = self.cloud.rename_items
        self.cloud.rename_items = lambda remote_id, etag, name: (
            rename_items(remote_id, etag, name) if len(name.encode()) < 256 else {"items": [{"status": "UNKNOWN"}]}
        )
        name = "/" + "\u3042" * 80
        self.have(name + "/", name + "/x")
        self.rename(name + "/x", "/x")
        self.remove(name)
        self.fs.mkdir(name, 0o755)
        self.rename("/x", name + "/x")
        before = self.local()
        self.assert_everywhere(before)

    def test_undone_after_its_name_was_used_again(self):
        self.trash("/A")
        self.fs.mkdir("/A", 0o755)
        self.remove("/A")
        self.undo("/A")
        self.assertEqual([what for what, path in self.cloud.log], [])
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assertEqual(self.state.get_entry("/A/x")["remote_drivewsid"], self.cloud.find("/A/x"))

    def test_undone_after_the_file_that_took_its_place_was_deleted(self):
        for upload in (False, True):
            with self.subTest(upload=upload):
                self.trash("/A/x")
                self.write("/A/x", b"new")
                if upload:
                    self.engine.sync_dirty_entries()
                self.rename("/A/x", "/B/z")
                self.remove("/B/z")
                self.undo("/A/x")
                self.assert_everywhere({
                    "/A": None, "/A/old": b"/A/old", "/A/x": b"/A/x",
                    "/B": None, "/B/x": b"/B/x", "/B/y": b"/B/y", "/f": b"/f",
                })

    def test_deleted_top_folder_of_what_is_synced(self):
        self.engine.sync_paths = ["/A"]
        self.remove("/A")
        self.fs.mkdir("/A", 0o755)
        self.write("/A/x", b"new")
        self.engine.sync_dirty_entries()
        self.assertEqual({path: body for path, body in self.cloud.tree().items() if path.startswith("/A")}, {"/A": None, "/A/x": b"new"})
        self.assertEqual(self.state.list_dirty_entries(), [])

    def test_deleted_file_changed_elsewhere_comes_back_without_a_trace(self):
        self.remove("/f")
        self.cloud.change("/f", body=b"theirs")
        self.remove("/A/x")
        self.cloud.change("/A/x", body=b"theirs")
        self.remove("/A")
        self.remove("/B")
        self.crawl()
        self.assertEqual(self.local(), {"/f": b"theirs"})
        self.assert_everywhere({"/f": b"theirs"})

    def test_delete_without_an_answer_is_sent_again(self):
        expected = self.cloud.tree()
        for answer in ({}, {"items": []}, {"items": [{}]}):
            with self.subTest(answer=answer):
                self.have("/gone")
                self.remove("/gone")
                with patch.object(self.cloud, "move_items_to_trash", Mock(return_value=answer)):
                    self.engine.sync_dirty_entries()
                self.assert_everywhere(expected)

    def test_deleted_file_changed_elsewhere_comes_back_soon(self):
        self.remove("/f")
        self.cloud.change("/f", body=b"theirs")
        self.assertFalse(self.engine.refresh_now_event.is_set())
        self.engine.sync_dirty_entries()
        self.assertTrue(self.engine.refresh_now_event.is_set())


class KeptDeletesTests(CloudTestCase):
    """What happens to the folder that a deleted item was in must not bring the item back."""

    def setUp(self):
        super().setUp()
        self.have("/A/", "/A/x", "/A/y")

    def test_moved_into_a_new_folder_that_is_deleted_too(self):
        for delete in (self.remove, self.trash):
            with self.subTest(delete=delete.__name__):
                self.fs.mkdir("/new", 0o755)
                self.rename("/A/x", "/new/x")
                delete("/new")
                self.assert_everywhere({"/A": None, "/A/y": b"/A/y"})
                self.have("/A/x")

    def test_deleted_in_a_new_folder_that_is_moved_to_the_trash(self):
        self.fs.mkdir("/new", 0o755)
        self.rename("/A/x", "/new/x")
        self.remove("/new/x")
        self.trash("/new")
        self.assert_everywhere({"/A": None, "/A/y": b"/A/y"})

    def test_folder_created_again_and_deleted_again(self):
        self.remove("/A")
        self.fs.mkdir("/A", 0o755)
        self.remove("/A")
        self.assert_everywhere({})

    def test_empty_new_folder_replaced(self):
        self.fs.mkdir("/new", 0o755)
        self.rename("/A/x", "/new/x")
        self.remove("/new/x")
        self.fs.mkdir("/other", 0o755)
        self.rename("/other", "/new")
        self.assert_everywhere({"/A": None, "/A/y": b"/A/y", "/new": None})

    def test_folder_of_the_moved_item_is_deleted_on_icloud(self):
        self.have("/B/", "/B/z")
        self.rename("/A/x", "/B/x")
        self.remove("/B/x")
        self.cloud.change("/B", parent=TRASH_PARENT_ID)
        self.crawl()
        self.assert_everywhere({"/A": None, "/A/y": b"/A/y"})

    def test_moved_to_where_its_folder_was_and_to_the_trash_with_it(self):
        self.rename("/A", "/B")
        self.fs.mkdir("/A", 0o755)
        self.rename("/B/x", "/A/x")
        self.trash("/A")
        self.assert_everywhere({"/B": None, "/B/y": b"/A/y"})

    def test_undoing_the_delete_of_a_folder_keeps_earlier_ones_in_it(self):
        self.remove("/A/x")
        self.trash("/A")
        self.undo("/A")
        self.assert_everywhere({"/A": None, "/A/y": b"/A/y"})
        self.assertEqual(self.cloud.log, [("trash", "/A/x")])

    def test_undone_after_the_delete_was_sent(self):
        self.remove("/A/x")
        self.trash("/A")
        self.engine.sync_dirty_entries()
        self.undo("/A")
        self.assert_everywhere({"/A": None, "/A/y": b"/A/y"})

    def test_undone_while_the_delete_is_sent(self):
        self.remove("/A/x")
        self.trash("/A")
        send = self.cloud.move_items_to_trash

        def undo_first(remote_id, etag):
            self.undo("/A")
            return send(remote_id, etag)

        self.cloud.move_items_to_trash = undo_first
        self.engine.sync_dirty_entries()
        self.cloud.move_items_to_trash = send
        self.assert_everywhere({"/A": None, "/A/y": b"/A/y"})


class MovedFolderTests(CloudTestCase):
    """What was moved into or out of a folder that is itself renamed or moved."""

    def setUp(self):
        super().setUp()
        self.have("/A/", "/A/x", "/A/sub/", "/A/sub/z", "/P/", "/P/y")

    def test_moved_into_a_renamed_folder(self):
        self.rename("/P", "/Q")
        self.rename("/A/x", "/Q/x")
        self.rename("/A/sub", "/Q/sub")
        self.assert_everywhere({
            "/A": None, "/Q": None, "/Q/sub": None, "/Q/sub/z": b"/A/sub/z", "/Q/x": b"/A/x", "/Q/y": b"/P/y",
        })
        self.assertNotIn("upload", [what for what, path in self.cloud.log])

    def test_moved_into_a_renamed_folder_and_checked_before_the_rest_is_sent(self):
        self.rename("/P", "/Q")
        self.rename("/A/sub", "/Q/sub")
        self.cloud.refuse.add(("move", "/A/sub"))
        self.engine.sync_dirty_entries()
        self.crawl()
        self.assertTrue(self.mirror.exists("/Q/sub/z"))
        self.cloud.refuse.clear()
        self.assert_everywhere({
            "/A": None, "/A/x": b"/A/x", "/Q": None, "/Q/sub": None, "/Q/sub/z": b"/A/sub/z", "/Q/y": b"/P/y",
        })

    def test_renamed_inside_a_renamed_folder(self):
        self.rename("/A", "/B")
        self.rename("/B/sub", "/B/sub2")
        self.rename("/B/sub2/z", "/B/z2")
        self.assert_everywhere({
            "/B": None, "/B/sub2": None, "/B/x": b"/A/x", "/B/z2": b"/A/sub/z", "/P": None, "/P/y": b"/P/y",
        })
        self.assertNotIn(("move", "/B/sub"), self.cloud.log)

    def test_moved_out_of_a_folder_that_was_renamed_on_icloud(self):
        self.rename("/A/x", "/x")
        self.remove("/A/sub/z")
        self.cloud.refuse.update({("move", "/A/x"), ("trash", "/A/sub/z")})
        self.engine.sync_dirty_entries()
        self.cloud.refuse.clear()
        self.cloud.change("/A", name="B")
        self.crawl()
        self.assert_everywhere({"/B": None, "/B/sub": None, "/P": None, "/P/y": b"/P/y", "/x": b"/A/x"})

    def test_moved_back_to_a_new_folder_with_the_old_name(self):
        self.rename("/A", "/B")
        self.fs.mkdir("/A", 0o755)
        self.rename("/B/x", "/A/x")
        self.rename("/B/sub", "/A/sub")
        self.assert_everywhere({
            "/A": None, "/A/sub": None, "/A/sub/z": b"/A/sub/z", "/A/x": b"/A/x", "/B": None, "/P": None, "/P/y": b"/P/y",
        })

    def test_deleted_or_renamed_again_while_its_rename_is_sent(self):
        send = self.cloud.rename_items
        for again in (lambda: self.remove("/Q"), lambda: self.rename("/Q", "/A/R")):
            self.rename("/P", "/Q")

            def rename_items(*args):
                self.cloud.rename_items = send
                again()
                return send(*args)

            self.cloud.rename_items = rename_items
            self.engine.sync_dirty_entries()
            if self.mirror.exists("/A/R"):
                self.assert_everywhere({
                    "/A": None, "/A/R": None, "/A/R/y": b"/P/y", "/A/sub": None, "/A/sub/z": b"/A/sub/z", "/A/x": b"/A/x",
                })
            else:
                self.assert_everywhere({"/A": None, "/A/sub": None, "/A/sub/z": b"/A/sub/z", "/A/x": b"/A/x"})
                self.have("/P/", "/P/y")

    def test_move_whose_upload_fails_is_not_sent_again(self):
        self.rename("/A/x", "/P/x2")
        with patch.object(self.engine, "_send_contents", Mock(side_effect=RuntimeError("500"))):
            self.engine.sync_dirty_entries()
        self.assertEqual(self.crawl()["conflicts"], 0)
        self.assert_everywhere({
            "/A": None, "/A/sub": None, "/A/sub/z": b"/A/sub/z", "/P": None, "/P/x2": b"/A/x", "/P/y": b"/P/y",
        })
        self.assertEqual([what for what, path in self.cloud.log if what != "update"], ["move", "rename"])


class EmptiedFolderTests(CloudTestCase):
    """What was moved out of a folder must not go to iCloud's trash with the folder."""

    def setUp(self):
        super().setUp()
        self.have("/A/", "/A/x", "/A/old", "/A/sub/", "/A/sub/z", "/B/")

    def assert_all_kept(self, expected):
        kept = {self.cloud.find(path) for path in ("/A/x", "/A/sub", "/A/sub/z")}
        self.assert_everywhere(expected, passes=3)
        self.assertEqual(
            [what for what, path in self.cloud.log if what == "upload"], [], "moved, not uploaded again"
        )
        self.assertEqual({self.cloud.find(path) for path in expected} & kept, kept)
        self.assertTrue(all("old" not in path for path in self.cloud.tree()))

    def test_moved_out_then_deleted(self):
        for delete in (self.remove, self.trash):
            with self.subTest(delete=delete.__name__):
                self.rename("/A/x", "/x")
                self.rename("/A/sub", "/B/sub")
                delete("/A")
                self.engine.sync_dirty_entries()
                self.assertEqual(self.state.list_dirty_entries(), [])
                self.assertEqual([path for what, path in self.cloud.log if what == "trash" and path != "/A/old"], ["/A"])
                self.assert_everywhere({"/B": None, "/B/sub": None, "/B/sub/z": b"/A/sub/z", "/x": b"/A/x"})
                for path in ("/B/sub", "/x"):
                    self.remove(path)
                self.assert_everywhere({"/B": None})
                self.have("/A/", "/A/x", "/A/old", "/A/sub/", "/A/sub/z")
                self.cloud.log.clear()

    def test_folder_waits_until_the_moves_have_worked(self):
        self.rename("/A/x", "/x")
        self.rename("/A/sub", "/sub")
        self.trash("/A")
        self.cloud.refuse.add(("move", "/A/sub"))
        for _ in range(2):
            self.engine.sync_dirty_entries()
            self.crawl()
            self.assertIn("/A/sub/z", self.cloud.tree())
            self.assertEqual(self.local(), {"/B": None, "/sub": None, "/sub/z": b"/A/sub/z", "/x": b"/A/x"})
        self.cloud.refuse.clear()
        self.assert_everywhere({"/B": None, "/sub": None, "/sub/z": b"/A/sub/z", "/x": b"/A/x"})

    def test_kept_files_moved_to_a_new_folder_that_takes_its_place(self):
        for delete in (self.remove, self.trash):
            with self.subTest(delete=delete.__name__):
                self.fs.mkdir("/new", 0o755)
                self.rename("/A/x", "/new/x")
                self.rename("/A/sub", "/new/sub")
                delete("/A")
                self.rename("/new", "/A")
                self.assert_all_kept({"/A": None, "/A/sub": None, "/A/sub/z": b"/A/sub/z", "/A/x": b"/A/x", "/B": None})
                self.cloud.add("/A/old", b"/A/old")
                self.crawl()

    def test_moved_to_where_its_folder_was(self):
        for name in ("sub", "A"):  # A/A can't be moved out under its own name.
            with self.subTest(name=name):
                self.rename("/A/sub", "/A/" + name) if name != "sub" else None
                self.engine.sync_dirty_entries()
                self.rename("/A/" + name, "/tmp")
                self.rename("/A", "%s/files/A.%s" % (self.TRASH, name))
                self.rename("/tmp", "/A")
                self.assert_everywhere({"/A": None, "/A/z": b"/A/sub/z", "/B": None}, passes=3)
                self.remove("/A")
                self.assert_everywhere({"/B": None})
                self.have("/A/", "/A/x", "/A/old", "/A/sub/", "/A/sub/z")

    def test_check_while_a_folder_is_being_emptied(self):
        self.fs.mkdir("/new", 0o755)
        self.rename("/A/sub", "/new/sub")
        self.trash("/A")
        self.rename("/new", "/A")
        send = self.cloud.move_nodes_to_node
        self.cloud.move_nodes_to_node = Mock(side_effect=RuntimeError("no connection"))
        self.engine.sync_dirty_entries()
        self.crawl()
        self.assertEqual(self.local(), {"/A": None, "/A/sub": None, "/A/sub/z": b"/A/sub/z", "/B": None})
        self.cloud.move_nodes_to_node = send
        self.assert_everywhere({"/A": None, "/A/sub": None, "/A/sub/z": b"/A/sub/z", "/B": None})

    def test_older_crawl_applied_while_a_folder_is_being_emptied(self):
        self.fs.mkdir("/new", 0o755)
        self.rename("/A/sub", "/new/sub")
        self.rename("/A/x", "/new/x")
        self.write("/new/sub/z", b"edited")
        self.trash("/A")
        self.rename("/new", "/A")
        expected = {"/A": None, "/A/sub": None, "/A/sub/z": b"edited", "/A/x": b"/A/x", "/B": None}
        started, snapshot = int(time.time()), self.engine._crawl_remote_snapshot()
        send = self.cloud.move_nodes_to_node
        self.cloud.move_nodes_to_node = Mock(side_effect=RuntimeError("no connection"))
        self.engine.sync_dirty_entries()
        applied = self.engine._apply_remote_snapshot(snapshot, crawl_started_at=started)
        self.assertEqual((applied["conflicts"], self.local()), (0, expected))
        self.cloud.move_nodes_to_node = send
        self.assert_everywhere(expected)

    def test_deleted_after_moving_it_out_of_what_was_moved_out(self):
        for delete in (self.trash, self.remove):
            with self.subTest(delete=delete.__name__):
                self.rename("/A/sub", "/sub")
                self.rename("/sub/z", "/A/z")
                delete("/A")
                self.assert_everywhere({"/B": None, "/sub": None})
                self.remove("/sub")
                self.mirror.remove_tree(self.TRASH + "/files/A")
                self.assert_everywhere({"/B": None})
                self.have("/A/", "/A/x", "/A/old", "/A/sub/", "/A/sub/z")

    def test_undone_after_only_some_of_it_was_deleted(self):
        self.rename("/A/sub", "/sub")
        self.rename("/sub/z", "/A/z")
        self.trash("/A")
        self.cloud.refuse = {("trash", "/A")}
        self.engine.sync_dirty_entries()
        self.cloud.refuse = set()
        self.undo("/A")
        self.assert_everywhere({
            "/A": None, "/A/old": b"/A/old", "/A/x": b"/A/x", "/A/z": b"/A/sub/z", "/B": None, "/sub": None,
        })

    def test_undone_in_a_folder_that_was_created_again(self):
        self.trash("/A/x")
        self.remove("/A")
        self.fs.mkdir("/A", 0o755)
        self.undo("/A/x")
        self.assert_everywhere({"/A": None, "/A/x": b"/A/x", "/B": None})

    def test_undone_while_a_folder_is_being_emptied(self):
        self.fs.mkdir("/new", 0o755)
        self.rename("/A/sub", "/new/sub")
        self.trash("/A")
        self.rename("/new", "/A")
        send, self.cloud.move_nodes_to_node = self.cloud.move_nodes_to_node, Mock(side_effect=RuntimeError("no connection"))
        self.engine.sync_dirty_entries()
        self.cloud.move_nodes_to_node = send
        self.rename("/A", "/new")
        self.undo("/A")
        self.assert_everywhere({
            "/A": None, "/A/old": b"/A/old", "/A/x": b"/A/x", "/B": None,
            "/new": None, "/new/sub": None, "/new/sub/z": b"/A/sub/z",
        })
        self.assertNotIn("upload", [what for what, path in self.cloud.log])

    def test_folders_inside_that_are_replaced_too(self):
        self.have("/A/d/", "/A/d/e/", "/A/d/e/f")
        self.fs.mkdir("/new", 0o755)
        self.fs.mkdir("/new/d", 0o755)
        self.rename("/A/d/e", "/new/d/e")
        self.trash("/A")
        self.rename("/new", "/A")
        self.assert_everywhere({"/A": None, "/A/d": None, "/A/d/e": None, "/A/d/e/f": b"/A/d/e/f", "/B": None})

    def test_rename_waits_for_the_delete_of_what_has_the_name(self):
        self.remove("/B")
        self.cloud.refuse.add(("trash", "/B"))
        self.rename("/A", "/B")
        self.engine.sync_dirty_entries()
        self.assertIn("/A/x", self.cloud.tree())
        self.cloud.refuse.clear()
        self.assert_everywhere({
            "/B": None, "/B/old": b"/A/old", "/B/sub": None, "/B/sub/z": b"/A/sub/z", "/B/x": b"/A/x",
        })

    def test_folders_that_move_up_one_name(self):
        self.rename("/B", "/C")
        self.rename("/A", "/B")
        self.fs.mkdir("/A", 0o755)
        self.engine.sync_dirty_entries()
        self.assertEqual(self.engine.logger.error.call_args_list, [])
        self.assertEqual(self.cloud.log, [("rename", "/B"), ("rename", "/A"), ("mkdir", "/A")])


class ExchangedNameTests(CloudTestCase):
    """iCloud adds a number to a name that another item still has, so that one has to make way first."""

    def assert_everywhere(self, expected):
        super().assert_everywhere(expected, passes=1)
        self.assertEqual(self.engine.logger.error.call_args_list, [])

    def test_folders_that_swap_names(self):
        self.have("/A/", "/A/x", "/B/", "/B/y")
        self.rename("/A", "/tmp")
        self.rename("/B", "/A")
        self.rename("/tmp", "/B")
        self.assert_everywhere({"/A": None, "/A/y": b"/B/y", "/B": None, "/B/x": b"/A/x"})

    def test_files_that_swap_names(self):
        self.have("/a.txt", "/b.txt")
        ids = self.cloud.find("/a.txt"), self.cloud.find("/b.txt")
        self.rename("/a.txt", "/tmp")
        self.rename("/b.txt", "/a.txt")
        self.rename("/tmp", "/b.txt")
        self.assert_everywhere({"/a.txt": b"/b.txt", "/b.txt": b"/a.txt"})
        self.assertEqual((self.cloud.find("/b.txt"), self.cloud.find("/a.txt")), ids)

    def test_older_crawl_applied_between_two_swapped_folders(self):
        self.have("/A/", "/A/x", "/B/", "/B/y")
        self.rename("/A", "/tmp")
        self.rename("/B", "/A")
        self.rename("/tmp", "/B")
        expected = {"/A": None, "/A/y": b"/B/y", "/B": None, "/B/x": b"/A/x"}
        started, snapshot = int(time.time()), self.engine._crawl_remote_snapshot()
        send, names = self.cloud.rename_items, []

        def rename_one(remote_id, etag, name):
            names.append(name)
            if len(names) == 1:
                return send(remote_id, etag, name)
            raise RuntimeError("no connection")

        self.cloud.rename_items = rename_one
        self.engine.sync_dirty_entries()
        self.assertEqual(self.engine._apply_remote_snapshot(snapshot, crawl_started_at=started)["conflicts"], 0)
        self.assertEqual(self.local(), expected)
        self.cloud.rename_items = send
        self.engine.logger.error.reset_mock()
        self.assert_everywhere(expected)

    def test_folder_moved_into_a_new_one_with_its_old_name(self):
        self.have("/A/", "/A/x")
        self.rename("/A", "/tmp")
        self.fs.mkdir("/A", 0o755)
        self.rename("/tmp", "/A/old")
        self.assert_everywhere({"/A": None, "/A/old": None, "/A/old/x": b"/A/x"})
        self.assertNotIn("trash", [what for what, path in self.cloud.log])

    def test_folder_moved_into_the_one_that_gets_its_name(self):
        self.have("/A/", "/A/x", "/B/", "/B/y")
        self.rename("/A", "/B/in")
        self.rename("/B", "/A")
        self.assert_everywhere({"/A": None, "/A/in": None, "/A/in/x": b"/A/x", "/A/y": b"/B/y"})

    def test_moved_with_a_new_name_to_where_its_old_name_is_taken(self):
        self.have("/A/", "/A/x", "/B/", "/B/A/", "/B/A/z", "/B/x")
        self.rename("/A/x", "/A/w")
        self.remove("/A/w")
        self.cloud.refuse.add(("trash", "/A/x"))
        self.rename("/B/A", "/C")
        self.rename("/B/x", "/A/y")
        self.engine.sync_dirty_entries()
        self.assertEqual(self.state.get_entry("/A/w")["synced_path"], "/A/x")
        self.cloud.refuse.clear()
        self.engine.logger.error.reset_mock()
        self.assert_everywhere({"/A": None, "/A/y": b"/B/x", "/B": None, "/C": None, "/C/z": b"/B/A/z"})

    def test_uploaded_into_a_folder_whose_move_was_refused(self):
        self.have("/A/", "/A/x")
        self.rename("/A", "/B")
        self.write("/B/new", b"new")
        self.write("/B/x", b"edited")
        self.cloud.refuse.add(("rename", "/A"))
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree(), {"/A": None, "/A/new": b"new", "/A/x": b"edited"})
        self.crawl()
        expected = {"/B": None, "/B/new": b"new", "/B/x": b"edited"}
        self.assertEqual(self.local(), expected)
        self.cloud.refuse.clear()
        self.engine.logger.error.reset_mock()
        self.assert_everywhere(expected)

    def test_name_outside_what_is_synced_is_not_used(self):
        self.have("/A/", "/A/sub/", "/B/")
        self.engine.sync_paths = ["/A", "/B"]
        self.rename("/A/sub", "/B/sub")
        self.trash("/A")
        self.rename("/B/sub", "/A")
        self.engine.sync_dirty_entries()
        self.assertEqual(self.cloud.tree(), {"/A": None, "/A/sub": None, "/B": None})


class TouchedFolderTests(CloudTestCase):
    """Programs that copy or unpack a folder set its time when everything is in it."""

    def setUp(self):
        super().setUp()
        self.have("/A/", "/A/x", "/App/", "/App/x")
        self.cloud.items[self.cloud.find("/App")]["type"] = "APP_LIBRARY"
        self.crawl()
        self.assertEqual(self.state.get_entry("/App")["type"], "app_library")
        self.expected = {path: body for folder in ("/A", "/App") for path, body in (
            (folder, None), (folder + "/new", b"new"), (folder + "/x", folder.encode() + b"/x"))}

    def add_files(self):
        for folder in ("/A", "/App"):
            self.write(folder + "/new", b"new")
        self.engine.sync_dirty_entries()

    def assert_nothing_was_sent_twice(self):
        self.assert_everywhere(self.expected)
        self.assertEqual(self.cloud.log, [("upload", "/A/new"), ("upload", "/App/new")])
        self.engine.logger.error.assert_not_called()

    def test_time_of_a_folder_is_not_sent(self):
        self.add_files()
        for folder in ("/A", "/App"):
            self.assertEqual(self.fs.utime(folder, (1, 1)), 0)
            self.assertEqual(self.fs.getattr(folder).st_mtime, 1)
        self.assertEqual(self.state.list_dirty_entries(), [])
        self.assert_nothing_was_sent_twice()

    def test_folders_that_were_marked_as_changed(self):
        self.add_files()
        for check_first in (True, False):
            with self.subTest(check_first=check_first):
                for folder in ("/A", "/App"):
                    self.state.mark_dirty(folder)
                if check_first:
                    self.assertEqual(self.crawl()["conflicts"], 0)
                self.engine.sync_dirty_entries()
                self.assertEqual(self.state.list_dirty_entries(), [])
                self.assert_nothing_was_sent_twice()


class RenamedOverTests(CloudTestCase):
    """What programs such as mv rename over something else must not delete that, unless it is a file or empty."""

    def setUp(self):
        super().setUp()
        self.have("/A/", "/A/old", "/D/", "/D/A/", "/D/A/two")
        self.trash("/A")
        self.in_trash = self.TRASH + "/files/A"

    def test_folder_from_the_trash(self):
        self.engine.sync_dirty_entries()
        self.fs.mkdir("/A", 0o755)
        self.write("/A/new", b"unsent")
        self.assertEqual(self.fs.rename(self.in_trash, "/A"), -errno.ENOTEMPTY)
        self.assertEqual(self.mirror.read(self.in_trash + "/old", 10, 0), b"/A/old")
        self.assert_everywhere({"/A": None, "/A/new": b"unsent", "/D": None, "/D/A": None, "/D/A/two": b"/D/A/two"})

    def test_folder_into_the_trash(self):
        self.assertEqual(self.fs.rename("/D/A", self.in_trash), -errno.ENOTEMPTY)
        self.assertEqual(self.mirror.listdir(self.in_trash), ["old"])
        self.assert_everywhere({"/D": None, "/D/A": None, "/D/A/two": b"/D/A/two"})

    def test_inside_the_trash(self):
        self.fs.mkdir(self.TRASH + "/files/B", 0o755)
        self.assertEqual(self.fs.rename(self.TRASH + "/files/B", self.in_trash), -errno.ENOTEMPTY)
        self.assertEqual(self.mirror.listdir(self.in_trash), ["old"])

    def test_file_and_folder(self):
        self.write("/f", b"f")
        self.assertEqual(self.fs.rename("/f", self.in_trash), -errno.EISDIR)
        self.assertEqual(self.fs.rename(self.in_trash, "/f"), -errno.ENOTDIR)
        self.assertEqual((self.mirror.read("/f", 10, 0), self.mirror.listdir(self.in_trash)), (b"f", ["old"]))

    def test_empty_folder_and_file_may_be_replaced(self):
        self.fs.mkdir("/A", 0o755)
        self.rename(self.in_trash, "/A")
        self.write("/f", b"f")
        self.write(self.TRASH + "/files/f", b"trashed")
        self.rename(self.TRASH + "/files/f", "/f")
        self.assertEqual((self.mirror.listdir("/A"), self.mirror.read("/f", 10, 0)), (["old"], b"trashed"))


class OneTransactionTests(CloudTestCase):
    """Other programs wait while a folder changes, so that must not take a disk transaction for each file in it."""

    def commits_for(self, action):
        commits = []
        real, self.state.conn = self.state.conn, Mock(wraps=self.state.conn)
        self.state.conn.commit = lambda: commits.append(real.commit())
        self.state.conn.__enter__ = lambda _: real.__enter__()
        self.state.conn.__exit__ = lambda _, *error: commits.append(real.__exit__(*error))
        try:
            action()
        finally:
            self.state.conn = real
        return len(commits)

    def test_folder_with_many_files(self):
        self.have("/A/", *["/A/%d" % number for number in range(30)])
        self.assertLess(self.commits_for(lambda: self.trash("/A")), 5)
        self.engine.sync_dirty_entries()
        self.assertLess(self.commits_for(lambda: self.undo("/A")), 5)
        self.assertLess(self.commits_for(lambda: self.engine._resolve_conflict(self.state.get_entry("/A"))), 5)


class ManyDeletesTests(CloudTestCase):
    """A large folder is deleted and created again before the deletes are sent."""

    def test_queries_do_not_go_through_all_of_them(self):
        self.have("/A/", "/A/x", "/B/", "/B/y")
        self.remove("/A")
        scans = []
        execute = self.state.conn.execute

        def explain(query, arguments=()):
            if "PRAGMA" not in query and "UPDATE pending_ops" not in query:
                plan = execute("EXPLAIN QUERY PLAN " + query, arguments).fetchall()
                scans.extend(query for step in plan if step[3].startswith("SCAN") or "idx_entries_dirty" in step[3])
            return execute(query, arguments)

        connection = Mock(wraps=self.state.conn, execute=explain)
        real, self.state.conn = self.state.conn, connection
        self.addCleanup(setattr, self.state, "conn", real)

        self.fs.mkdir("/A", 0o755)
        self.write("/A/x", b"new")
        self.trash("/B")
        for entry in self.state.list_entries():
            if entry["tombstone"]:
                self.state.finish_delete(entry)
        self.assertEqual([query for query in scans if "ORDER BY path" not in query], [])


if __name__ == "__main__":
    unittest.main()
