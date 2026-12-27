import errno
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.storage import Storage, StorageError


class StorageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "drive"
        self.root.mkdir()
        self.storage = Storage(self.root)

    def write(self, path, data=b"contents"):
        with self.storage.writer(path) as handle:
            handle.write(data)

    def test_lifecycle(self):
        self.storage.create_folder("First")
        self.storage.create_folder("Second")
        self.write("First/Bill €25.pdf")
        with self.storage.open_file("First/Bill €25.pdf") as handle:
            self.storage.move("First/Bill €25.pdf", "Second/Invoice.pdf")
            self.assertEqual(handle.read(), b"contents")
        self.storage.delete("First")
        self.storage.move("Second", "Payments")
        entries = self.storage.list("Payments")["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["name"], "Invoice.pdf")
        self.assertEqual(entries[0]["kind"], "file")
        self.assertEqual(entries[0]["size"], 8)
        self.assertGreater(entries[0]["modified"], 0)
        self.assertEqual(entries[0]["path"], "Payments/Invoice.pdf")
        self.assertEqual(entries[0], self.storage.entry("Payments/Invoice.pdf"))
        self.assertEqual(self.storage.entry("Payments")["kind"], "folder")
        self.assertEqual(
            (self.root / "Payments/Invoice.pdf").stat().st_mode & 0o777, 0o600
        )
        usage = self.storage.usage()
        self.assertGreater(usage["total"], 0)
        self.assertEqual(usage["free"] + usage["used"], usage["total"])

    def test_browse_and_search(self):
        self.storage.create_folder("Files")
        self.storage.create_folder("Files/invoices")
        self.write("Files/invoices/Müller.pdf")
        self.write("A note")
        self.write("other")
        listed = self.storage.list("")
        self.assertEqual(
            [e["name"] for e in listed["entries"]], ["Files", "A note", "other"]
        )
        self.assertFalse(listed["truncated"])
        matches = self.storage.list("Files", q="MÜLLER")["entries"]
        self.assertEqual([e["path"] for e in matches], ["Files/invoices/Müller.pdf"])
        self.assertFalse(self.storage.list("Files", q="note")["entries"])
        with patch("app.storage._MAX_ENTRIES", 1):
            limited = self.storage.list("")
            self.assertTrue(limited["truncated"])
            self.assertEqual(len(limited["entries"]), 1)
        with patch("app.storage._MAX_VISITS", 1):
            self.assertTrue(self.storage.list("", q="nothing")["truncated"])
        with patch("app.storage.time.monotonic", side_effect=[0, 4]):
            self.assertTrue(self.storage.list("", q="nothing")["truncated"])
        with self.assertRaises(StorageError):
            self.storage.list("", q="a" * 256)

    def test_invalid_paths(self):
        invalid = [
            "/data",
            "../data",
            "folder/..",
            "../",
            "new/./file",
            ".secret",
            "folder/.hidden",
            "a//b",
            "a/",
            "a\x00b",
            "\ud800",
            "a\nb",
            "a\u202eb",
            "   ",
            "a\\b",
            "a" * 256,
            "ê" * 128,
            "x/" * 32 + "y",
            ("x" * 240 + "/") * 18 + "y",
        ]
        for path in invalid:
            with self.subTest(path=path):
                with self.assertRaises(StorageError) as cm:
                    self.write(path)
                self.assertEqual(cm.exception.status, 400)
                with self.assertRaises(StorageError):
                    self.storage.list(path)
        for action in (
            self.storage.create_folder,
            self.write,
            self.storage.delete,
            self.storage.open_file,
            self.storage.entry,
        ):
            with self.assertRaises(StorageError):
                action("")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_exclude_unsafe_entries(self):
        external = self.base / "elsewhere"
        external.write_bytes(b"private")
        (self.root / "link").symlink_to(external)
        (self.root / "hardlink").hardlink_to(external)
        (self.root / "directory").symlink_to(self.base, target_is_directory=True)
        os.mkfifo(self.root / "pipe")
        (self.root / ".secret").write_bytes(b"hidden")
        (self.root / "bad\nname").touch()
        self.assertEqual(self.storage.list("")["entries"], [])
        self.assertEqual(self.storage.list("", q="elsewhere")["entries"], [])
        for path in [
            "link",
            "hardlink",
            "pipe",
            "directory/elsewhere",
            ".secret",
            "bad\nname",
        ]:
            with self.subTest(path=path):
                for action in (
                    self.storage.open_file,
                    self.storage.delete,
                    self.write,
                    self.storage.entry,
                ):
                    with self.assertRaises(StorageError):
                        action(path)
                with self.assertRaises(StorageError):
                    self.storage.move(path, "public")
        with self.assertRaises(StorageError):
            self.storage.create_folder("directory/restricted")
        self.assertFalse((self.base / "restricted").exists())
        self.assertEqual(external.read_bytes(), b"private")

    def test_reject_changed_or_invalid_mount(self):
        with self.assertRaises(ValueError):
            Storage(Path("/"))
        redirect = self.base / "linked"
        redirect.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            Storage(redirect)
        self.root.rename(self.base / "previous")
        self.root.mkdir()
        with self.assertRaises(StorageError) as cm:
            self.storage.list("")
        self.assertEqual(cm.exception.status, 503)

    def test_subfolder_operations_use_relative_paths_only(self):
        (self.root / "Team/Reports").mkdir(parents=True)
        self.write("Team/elsewhere.pdf")
        provisioned = self.storage.subfolder("Team/Reports")
        grant = self.storage.subfolder("Team/Reports", provisioned.identity)
        self.assertIs(grant._changes, self.storage._changes)
        self.assertEqual(grant.list("")["entries"], [])
        grant.create_folder("Archive")
        with grant.writer("receipt.pdf") as stream:
            stream.write(b"photo")
        grant.move("receipt.pdf", "Archive/paid.pdf")
        self.assertEqual(
            grant.list("", ".pdf")["entries"], [grant.entry("Archive/paid.pdf")]
        )
        self.assertEqual(grant.entry("Archive/paid.pdf")["path"], "Archive/paid.pdf")
        with grant.open_file("Archive/paid.pdf") as stream:
            self.assertEqual(stream.read(), b"photo")
        self.assertEqual(
            self.storage.subfolder("Team/Reports").identity, provisioned.identity
        )
        archive = grant.subfolder("Archive")
        archive.delete("paid.pdf")
        grant.delete("Archive")
        self.assertFalse((grant.root / ".filebrowser-trash").exists())
        (recovered,) = self.root.glob(".filebrowser-trash/*/paid.pdf")
        self.assertEqual(recovered.read_bytes(), b"photo")
        self.assertEqual((self.root / "Team/elsewhere.pdf").read_bytes(), b"contents")

    def test_subfolder_rejects_invalid_paths_and_links(self):
        self.storage.create_folder("Team")
        self.write("outside")
        self.write("Team/inside")
        (self.root / "Team/link").symlink_to(self.root, target_is_directory=True)
        (self.root / "Team/hard").hardlink_to(self.root / "outside")
        for path in (
            "",
            ".",
            "..",
            ".hidden",
            "Team/..",
            "Team/link",
            "Team/link/Team",
            "outside",
        ):
            with self.subTest(path=path), self.assertRaises(StorageError):
                self.storage.subfolder(path)
        grant = self.storage.subfolder("Team")
        for path in (
            "../outside",
            "link/outside",
            "/outside",
            "hard",
            ".filebrowser-trash",
        ):
            with self.subTest(path=path):
                for action in (
                    grant.entry,
                    grant.open_file,
                    grant.delete,
                    grant.create_folder,
                    grant.subfolder,
                ):
                    with self.assertRaises(StorageError):
                        action(path)
                with self.assertRaises(StorageError), grant.writer(path):
                    self.fail("Invalid write permitted")
                with self.assertRaises(StorageError):
                    grant.move("inside", path)
                with self.assertRaises(StorageError):
                    grant.move(path, "renamed")
        self.assertEqual([e["name"] for e in grant.list("")["entries"]], ["inside"])
        self.assertEqual((self.root / "outside").read_bytes(), b"contents")

    def test_subfolder_rejects_cross_device_walk(self):
        self.storage.create_folder("Team")
        original = os.fstat

        def other_device(fd):
            info = original(fd)
            if info.st_ino == (self.root / "Team").stat().st_ino:
                fields = list(info)
                fields[2] += 1  # Simulate a nested mount without a real mount.
                return os.stat_result(fields)
            return info

        with (
            patch("app.storage.os.fstat", other_device),
            self.assertRaises(StorageError) as cm,
        ):
            self.storage.subfolder("Team")
        self.assertEqual(cm.exception.status, 403)

    def test_subfolder_is_reverified_after_replacement(self):
        (self.root / "A/B").mkdir(parents=True)
        folder = self.storage.subfolder("A/B")
        for wrong in ("", "not-a-grant", self.storage.subfolder("A").identity):
            with self.assertRaises(StorageError) as cm:
                self.storage.subfolder("A/B", wrong)
            self.assertEqual(cm.exception.status, 403)
        self.storage.move("A", "Previous")
        # Even if a symlink resolves to the exact original B, the path is invalid.
        (self.root / "A").symlink_to(self.root / "Previous", target_is_directory=True)
        with self.assertRaises(StorageError):
            folder.list("")
        (self.root / "A").unlink()
        (self.root / "A/B").mkdir(parents=True)
        self.write("A/B/secret")
        with self.assertRaises(StorageError):
            self.storage.subfolder("A/B", folder.identity)
        for action in (
            folder.open_file,
            folder.delete,
            folder.entry,
            folder.create_folder,
        ):
            with self.assertRaises(StorageError) as cm:
                action("secret")
            self.assertEqual(cm.exception.status, 403)
        with self.assertRaises(StorageError):
            folder.list("")
        with self.assertRaises(StorageError):
            folder.usage()
        with self.assertRaises(StorageError):
            folder.move("secret", "renamed")
        with self.assertRaises(StorageError), folder.writer("new"):
            self.fail("Replaced folder accepted")
        self.assertEqual((self.root / "A/B/secret").read_bytes(), b"contents")

    def test_subfolder_aborts_write_when_grant_root_moves(self):
        self.storage.create_folder("Docs")
        grant = self.storage.subfolder("Docs")
        with self.assertRaises(StorageError), grant.writer("pending") as stream:
            stream.write(b"unpublished")
            self.storage.move("Docs", "Old")
            self.storage.create_folder("Docs")
        for name in ("Docs", "Old"):
            self.assertEqual(list((self.root / name).iterdir()), [])

    def test_folder_birth_time_guards_against_inode_reuse_when_available(self):
        self.storage.create_folder("Docs")

        def statx(fd, path, flags, mask, result):
            self.assertEqual((path, flags, mask), (b"", 0x1000, 0x800))
            self.assertEqual(len(result), 256)
            struct.pack_into("=I", result, 0, mask)
            struct.pack_into("=qI", result, 80, 123, 456)
            return 0

        with patch("app.storage._statx", statx):
            folder = self.storage.subfolder("Docs")
            self.assertTrue(folder.identity.endswith(":123000000456"))
            folder.list("")
        # Same inode, but the birth time now indicates another directory.
        with patch("app.storage._birth_ns", return_value=123000000457):
            with self.assertRaises(StorageError):
                folder.list("")
            with self.assertRaises(StorageError):
                self.storage.subfolder("Docs", folder.identity)
        with patch("app.storage._statx", None):
            fallback = self.storage.subfolder("Docs")
            self.storage.subfolder("Docs", fallback.identity).list("")
            with self.assertRaises(StorageError):
                self.storage.subfolder("Docs", folder.identity)

    def test_writer_hides_and_discards_partial_files(self):
        with self.assertRaises(RuntimeError), self.storage.writer("new") as stream:
            stream.write(b"incomplete")
            self.assertEqual(self.storage.list("")["entries"], [])
            with self.assertRaises(StorageError):
                self.storage.open_file("new")
            raise RuntimeError("cancelled")
        self.assertEqual(list(self.root.iterdir()), [])
        with patch(
            "app.storage.os.fsync", side_effect=OSError(errno.ENOSPC, str(self.root))
        ):
            with self.assertRaises(StorageError) as cm:
                self.write("new")
            self.assertEqual(cm.exception.status, 507)
            self.assertNotIn(str(self.root), cm.exception.message)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_writer_aborts_if_parent_changes(self):
        self.storage.create_folder("Work")
        with self.assertRaises(StorageError), self.storage.writer("Work/new") as stream:
            stream.write(b"partial")
            self.storage.move("Work", "Old")
            self.storage.create_folder("Work")
        self.assertEqual(list((self.root / "Old").iterdir()), [])
        self.assertEqual(list((self.root / "Work").iterdir()), [])

    def test_conflicts_never_replace_existing_data(self):
        with (
            self.assertRaises(StorageError) as cm,
            self.storage.writer("name") as first,
        ):
            first.write(b"late")
            self.write("name", b"winner")
        self.assertEqual(cm.exception.status, 409)
        with self.assertRaises(StorageError):
            self.write("name")
        self.write("other")
        with self.assertRaises(StorageError):
            self.storage.move("other", "name")
        self.storage.create_folder("Folder")
        self.storage.create_folder("Second")
        with self.assertRaises(StorageError):
            self.storage.move("Folder", "Second")
        with self.assertRaises(StorageError):
            self.storage.move("Folder", "Folder/child")
        with self.assertRaises(StorageError):
            self.storage.open_file("Folder")
        self.assertEqual((self.root / "name").read_bytes(), b"winner")
        self.assertEqual((self.root / "other").read_bytes(), b"contents")

    def test_delete_requires_empty_directory_and_preserves_files(self):
        self.storage.create_folder("Folder")
        self.write("Folder/private")
        with self.assertRaises(StorageError) as cm:
            self.storage.delete("Folder")
        self.assertEqual(cm.exception.status, 409)
        self.storage.delete("Folder/private")
        self.write("Folder/private", b"new")
        self.storage.delete("Folder/private")
        self.storage.delete("Folder")
        self.assertEqual(self.storage.list("")["entries"], [])
        self.assertEqual(self.storage.list("", q="private")["entries"], [])
        trash = list(self.root.glob(".filebrowser-trash/*/private"))
        self.assertCountEqual(
            [entry.read_bytes() for entry in trash], [b"contents", b"new"]
        )
        with self.assertRaises(StorageError):
            self.storage.open_file(str(trash[0].relative_to(self.root)))

    def test_trash_requires_service_private_directory(self):
        self.write("file")
        trash = self.root / ".filebrowser-trash"
        trash.symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(StorageError):
            self.storage.delete("file")
        trash.unlink()
        trash.mkdir()
        trash.chmod(0o755)
        with self.assertRaises(StorageError):
            self.storage.delete("file")
        self.assertEqual((self.root / "file").read_bytes(), b"contents")
