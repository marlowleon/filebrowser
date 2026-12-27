"""Explicit storage roots. Client-supplied location IDs are lookup keys only."""

import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .auth import Session
from .library import Library
from .storage import Storage, StorageError

_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_UNAVAILABLE = "This storage location is unavailable. Check the mount and try again."


def _unescape(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)


def _mounted(root: Path, filesystem: str, source: str, fd: int) -> bool:
    # A host bind can remain an ordinary empty directory while a NAS is offline.
    # Match the actual filesystem, mount point, mount ID and optional remote export.
    info_lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
    mount_id = next(
        (line.split()[1] for line in info_lines if line.startswith("mnt_id:")), None
    )
    with Path("/proc/self/mountinfo").open(
        encoding="utf-8", errors="surrogateescape"
    ) as mounts:
        for line in mounts:
            before, _, after = line.partition(" - ")
            fields, info = before.split(), after.split()
            if (
                len(fields) >= 5
                and len(info) >= 2
                and fields[0] == mount_id
                and _unescape(fields[4]) == str(root)
                and info[0] == filesystem
                and (not source or _unescape(info[1]) == source)
            ):
                return True
    return False


@dataclass
class Location:
    id: str
    label: str
    root: Path
    database: Path
    writable: bool
    local_only: bool = False
    filesystem: str = ""
    source: str = ""
    slots: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(6), init=False
    )
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _library: Library | None = field(default=None, init=False)

    def available_to(self, session: Session) -> bool:
        return session.local or not self.local_only

    def profile(self, session: Session) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "writable": self.writable and session.write,
        }

    def open(self) -> Library:
        # Open remote roots lazily. A disconnected share cannot block sign-in or
        # break the local browser. Each storage instance pins its directory inode.
        try:
            if self.id == "local" and self._library is not None:
                return self._library
            if self.filesystem:
                # Unlike lstat, opening the directory triggers a cold automount.
                # Validate the mount of this descriptor, including stacked mounts.
                fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    if not _mounted(self.root, self.filesystem, self.source, fd):
                        raise StorageError(503, _UNAVAILABLE)
                    storage = Storage(self.root, root_fd=fd)
                finally:
                    os.close(fd)
            else:
                storage = Storage(self.root)
            with self._lock:
                if self._library is None or not self._library.storage.same_root(
                    storage
                ):
                    self._library = Library(self.database, storage)
                return self._library
        except (OSError, ValueError):
            raise StorageError(503, _UNAVAILABLE) from None


def locations(root: Path, state: Path, shares: Path) -> dict[str, Location]:
    local = Location("local", "Local files", root, state / "library.db", True)
    local.open()
    result = {"local": local}
    config = json.loads(os.getenv("FILE_LOCATIONS", "[]"))
    if not isinstance(config, list) or len(config) > 128:
        raise ValueError("FILE_LOCATIONS must be a list of up to 128 extra locations.")
    for item in config:
        if not isinstance(item, dict) or item.keys() - {
            "id",
            "label",
            "writable",
            "local_only",
            "filesystem",
            "source",
        }:
            raise ValueError("Invalid location configuration.")
        key, label = item.get("id"), item.get("label")
        writable, private = item.get("writable", False), item.get("local_only", False)
        filesystem, source = item.get("filesystem", ""), item.get("source", "")
        if (
            not isinstance(key, str)
            or not _ID.fullmatch(key)
            or key in result
            or not isinstance(label, str)
            or not 0 < len(label) <= 100
            or not label.isprintable()
            or label.strip() != label
            or any(loc.label.casefold() == label.casefold() for loc in result.values())
            or type(writable) is not bool
            or type(private) is not bool
            or filesystem not in ("", "cifs", "nfs", "nfs4", "smb3")
            or not isinstance(source, str)
            or (source and (not filesystem or not source.isprintable()))
        ):
            raise ValueError("Invalid or duplicate storage location.")
        result[key] = Location(
            key,
            label,
            shares / key,
            state / f"location-{key}.db",
            writable,
            private,
            filesystem,
            source,
        )
    return result
