import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.library import Library
from app.storage import Storage, StorageError


class LibraryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / "files"
        self.root.mkdir()
        self.storage = Storage(self.root)
        self.db = base / "private" / "library.db"
        self.library = Library(self.db, self.storage)
        for name in ("a", "b", "c"):
            (self.root / name).write_text(name)

    def paths(self, user, section):
        response = self.library.view(user, section)
        self.assertFalse(response["truncated"])
        return [item["path"] for item in response["entries"]]

    def test_private_database(self):
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        alias = self.db.parent / "alias"
        alias.symlink_to(self.root)
        for db in (self.root / "db", alias / "db"):
            with self.assertRaises(ValueError):
                Library(db, self.storage)
        self.assertFalse((self.root / "db").exists())
        hardlink = self.root / "db"
        hardlink.hardlink_to(self.db)
        with self.assertRaises(ValueError):
            Library(self.db, self.storage)

    def test_personal_views_survive_restart_and_keep_scan_order(self):
        self.library.record("one", "a", scan=True)
        self.library.record("one", "b", scan=True)
        self.library.record("one", "a")
        self.library.star("one", "a", True)
        self.library.record("two", "a")
        self.library = Library(self.db, self.storage)
        self.assertEqual(self.paths("one", "recent"), ["a", "b"])
        self.assertEqual(self.paths("one", "scans"), ["b", "a"])
        self.assertEqual(self.paths("two", "scans"), [])
        self.assertEqual(self.paths("two", "starred"), [])
        for user, starred in (("one", True), ("two", False)):
            item = self.library.view(user, "recent")["entries"][0]
            self.assertEqual(item, {**self.storage.entry("a"), "starred": starred})
        self.library.star("one", "a", False)
        self.assertEqual(self.library.stars("one"), set())
        self.assertEqual(self.paths("one", "recent"), ["a", "b"])

    def test_follow_moves_and_delete_only_matching_subtree(self):
        folder = "Été_%'s"
        child = f"{folder}/scan.pdf"
        unrelated = [folder + "x", folder.lower(), "Été123's"]
        self.storage.create_folder(folder)
        for path in [child, *unrelated]:
            (self.root / path).touch()
        for user in ("one", "two"):
            self.library.record(user, child, scan=True)
            for path in [folder, child, *unrelated]:
                self.library.star(user, path, True)
        self.storage.move(folder, "new")
        self.library.move(folder, "new")
        for user in ("one", "two"):
            self.assertEqual(self.paths(user, "scans"), ["new/scan.pdf"])
            self.assertEqual(
                self.library.stars(user), {"new", "new/scan.pdf", *unrelated}
            )
        self.storage.delete("new/scan.pdf")
        self.storage.delete("new")
        self.library.delete("new")
        for user in ("one", "two"):
            self.assertEqual(self.library.stars(user), set(unrelated))
            self.assertEqual(self.paths(user, "recent"), [])
            self.assertEqual(self.paths(user, "scans"), [])

    def test_unsafe_or_disappeared_files_are_not_listed(self):
        self.library.record("u", "a")
        self.library.star("u", "a", True)
        (self.root / "a").unlink()
        (self.root / "a").symlink_to(self.db)
        self.assertEqual(self.paths("u", "starred"), [])
        self.assertEqual(self.paths("u", "recent"), [])
        for path in ("a", "../private/library.db", "missing"):
            with self.assertRaises(StorageError):
                self.library.star("u", path, True)
        self.storage.create_folder("folder")
        with self.assertRaises(StorageError):
            self.library.record("u", "folder")
        with self.assertRaises(StorageError):
            self.library.view("u", "unknown")

    def test_retention_per_user_and_section(self):
        limits = {"recent": 2, "scans": 1, "starred": 1}
        with patch("app.library._LIMITS", limits):
            for name in ("a", "b", "c"):
                self.library.record("one", name, scan=True)
            self.assertEqual(self.paths("one", "recent"), ["c", "b"])
            self.assertEqual(self.paths("one", "scans"), ["c"])
            self.library.star("one", "a", True)
            self.library.star("one", "a", True)
            self.library.star("two", "b", True)
            with self.assertRaises(StorageError) as exc:
                self.library.star("one", "b", True)
            self.assertEqual(exc.exception.status, 409)
            self.assertEqual(self.library.stars("one"), {"a"})
            self.assertEqual(self.library.stars("two"), {"b"})
        with patch("app.library.time.monotonic", side_effect=[0, 4]):
            self.assertTrue(self.library.view("one", "recent")["truncated"])

    def test_concurrent_personal_updates(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = [
                pool.submit(self.library.record, "one", name, True)
                for name in ("a", "b", "c")
            ] + [
                pool.submit(self.library.star, "one", name, True)
                for name in ("a", "b", "c")
            ]
            for task in tasks:
                task.result()
        self.assertEqual(self.library.stars("one"), {"a", "b", "c"})
        self.assertEqual(set(self.paths("one", "scans")), {"a", "b", "c"})
