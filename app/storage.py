"""Linux storage for a dedicated, single-filesystem mount.

All lookups are relative to directory descriptors. The mount and its external
writers must be trusted. In particular, do not bind-mount anything beneath it.
"""

import ctypes
import errno
import os
import secrets
import stat
import struct
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO, TypedDict

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_TRASH = ".filebrowser-trash"
_MAX_DEPTH = 32
_MAX_ENTRIES = 5000
_MAX_VISITS = 25000

# Python's os.rename can silently replace a file. Linux supports an atomic
# no-replace operation for both files and directories, even with other writers.
_RENAME_NOREPLACE = 1
_libc = ctypes.CDLL(None, use_errno=True)
_renameat2 = _libc.renameat2
_renameat2.argtypes = [
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_uint,
]
_renameat2.restype = ctypes.c_int

# Linux UAPI <linux/stat.h> fixes struct statx at 256 bytes. Read only
# stx_mask (offset 0) and stx_btime (seconds and nanoseconds at offset 80).
_STATX = struct.Struct("=I76xqI164x")
_AT_EMPTY_PATH = 0x1000
_STATX_BTIME = 0x800
_statx = getattr(_libc, "statx", None)
if _statx is not None:
    _statx.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_void_p,
    ]
    _statx.restype = ctypes.c_int


def _birth_ns(fd: int) -> int | None:
    """Distinguish reused inodes where the kernel and filesystem support it."""
    if _statx is None:
        return None
    buffer = ctypes.create_string_buffer(_STATX.size)
    if _statx(fd, b"", _AT_EMPTY_PATH, _STATX_BTIME, buffer):
        code = ctypes.get_errno()
        if code in (errno.ENOSYS, errno.ENOTSUP, errno.EINVAL, errno.EPERM):
            return None
        raise OSError(code, os.strerror(code))
    mask, seconds, nanos = _STATX.unpack(buffer.raw)
    return seconds * 1_000_000_000 + nanos if mask & _STATX_BTIME else None


class Entry(TypedDict):
    name: str
    path: str
    kind: str
    size: int
    modified: float


class StorageError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@contextmanager
def _errors() -> Iterator[None]:
    """Keep host paths and OS details out of client-visible errors."""
    try:
        yield
    except OSError as error:
        match error.errno:
            case errno.ENOENT | errno.ENOTDIR | errno.ELOOP:
                result = StorageError(404, "File or folder not found.")
            case errno.EEXIST:
                result = StorageError(409, "That name is already in use.")
            case errno.ENOTEMPTY:
                result = StorageError(409, "Only empty folders can be deleted.")
            case errno.EACCES | errno.EPERM | errno.EROFS:
                result = StorageError(403, "Access denied by storage permissions.")
            case errno.ENOSPC | errno.EDQUOT | errno.EFBIG:
                result = StorageError(507, "Storage limit reached.")
            case errno.ENOSYS | errno.ENOTSUP | errno.EXDEV:
                result = StorageError(
                    409, "This operation is unsupported on this volume."
                )
            case errno.EINVAL | errno.ENAMETOOLONG:
                result = StorageError(400, "Invalid file or folder path.")
            case _:
                result = StorageError(503, "Storage is unavailable.")
        raise result from None


def _rename(source_fd: int, source: str, target_fd: int, target: str) -> None:
    if _renameat2(
        source_fd,
        os.fsencode(source),
        target_fd,
        os.fsencode(target),
        _RENAME_NOREPLACE,
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _valid_name(name: str) -> bool:
    return (
        bool(name.strip())
        and not name.startswith(".")
        and "\\" not in name
        and name.isprintable()
        and len(name.encode()) <= 255
    )


def _parts(path: str, *, allow_root: bool = False) -> tuple[str, ...]:
    if path == "" and allow_root:
        return ()
    parts = tuple(path.split("/"))
    if (
        len(parts) > _MAX_DEPTH
        or not all(map(_valid_name, parts))
        or len(path.encode()) > 4095
    ):
        raise StorageError(400, "Invalid file or folder path.")
    return parts


def _entry(path: str, info: os.stat_result) -> Entry:
    folder = stat.S_ISDIR(info.st_mode)
    return {
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "kind": "folder" if folder else "file",
        "size": 0 if folder else info.st_size,
        "modified": info.st_mtime,
    }


class Storage:
    def __init__(self, root: Path, *, root_fd: int | None = None):
        self.root = root.absolute()
        self._info = self.root.lstat() if root_fd is None else os.fstat(root_fd)
        if not stat.S_ISDIR(self._info.st_mode) or os.path.samestat(
            self._info, os.stat("/")
        ):
            raise ValueError("Storage must point to a dedicated directory.")
        self._changes = threading.Lock()
        self._parent: Storage | None = None
        self._scope: tuple[str, ...] = ()
        self._birth: int | None = None

    @property
    def device(self) -> int:
        return self._info.st_dev

    @property
    def identity(self) -> str:
        """Opaque value persisted with the relative path of a folder grant."""
        key = f"{self.device}:{self._info.st_ino}"
        return key if self._birth is None else f"{key}:{self._birth}"

    def subfolder(self, path: str, identity: str | None = None) -> "Storage":
        """Restrict all accessible paths to this verified descendant directory."""
        parts = _parts(path)
        with _errors(), self._directory(parts) as fd:
            child = Storage(self.root / path, root_fd=fd)
            child._parent = self
            child._scope = parts
            child._birth = _birth_ns(fd)
            child._changes = self._changes
            if identity is not None and child.identity != identity:
                raise StorageError(
                    403, "Folder access has changed. Contact your administrator."
                )
            return child

    def same_root(self, other: "Storage") -> bool:
        return os.path.samestat(self._info, other._info)

    @contextmanager
    def _directory(self, parts: tuple[str, ...]) -> Iterator[int]:
        if self._parent is None:
            fd = os.open(self.root, _DIRECTORY)
        else:
            # The delegated root path is metadata only. Reopen every component
            # from the trusted mount, including when committing a pending upload.
            with self._parent._directory(self._scope) as anchor:
                fd = os.dup(anchor)
        try:
            same = os.path.samestat(self._info, os.fstat(fd))
            if self._parent is not None and (not same or _birth_ns(fd) != self._birth):
                raise StorageError(
                    403, "Folder access has changed. Contact your administrator."
                )
            if not same:
                raise StorageError(503, "Storage mount changed. Restart required.")
            for name in parts:
                child = os.open(name, _DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
                if os.fstat(fd).st_dev != self._info.st_dev:
                    raise StorageError(403, "Cannot cross filesystem boundaries.")
            yield fd
        finally:
            os.close(fd)

    def _kind(self, info: os.stat_result) -> str | None:
        if info.st_dev == self._info.st_dev:
            if stat.S_ISDIR(info.st_mode):
                return "folder"
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                return "file"
        return None

    def _lookup(self, fd: int, name: str) -> os.stat_result:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if self._kind(info) is None:
            raise StorageError(404, "File or folder not found.")
        return info

    def usage(self) -> dict[str, int]:
        with _errors(), self._directory(()) as fd:
            stats = os.fstatvfs(fd)
            free = stats.f_bavail * stats.f_frsize
            used = (stats.f_blocks - stats.f_bfree) * stats.f_frsize
            return {"total": used + free, "used": used, "free": free}

    def entry(self, path: str) -> Entry:
        parts = _parts(path)
        with _errors(), self._directory(parts[:-1]) as parent:
            return _entry(path, self._lookup(parent, parts[-1]))

    def list(self, path: str, q: str = "") -> dict:
        """Browse a single folder or search names below it, with bounded work."""
        start = _parts(path, allow_root=True)
        if len(q) > 255:
            raise StorageError(400, "Search text is too long.")
        query = q.strip().casefold()
        pending = deque([start])
        entries: list[Entry] = []
        visited = 0
        truncated = False
        deadline = time.monotonic() + 3
        with _errors():
            while pending:
                if time.monotonic() > deadline:
                    truncated = True
                    break
                current = pending.popleft()
                try:
                    with self._directory(current) as fd, os.scandir(fd) as children:
                        for child in children:
                            visited += 1
                            if (
                                visited > _MAX_VISITS
                                or len(entries) >= _MAX_ENTRIES
                                or time.monotonic() > deadline
                            ):
                                truncated = True
                                pending.clear()
                                break
                            if not _valid_name(child.name):
                                continue
                            parts = (*current, child.name)
                            relative = "/".join(parts)
                            if len(parts) > _MAX_DEPTH or len(relative.encode()) > 4095:
                                truncated = True
                                continue
                            try:
                                info = child.stat(follow_symlinks=False)
                            except FileNotFoundError:
                                # Another request may have moved or deleted this entry.
                                continue
                            kind = self._kind(info)
                            if query and kind == "folder":
                                pending.append(parts)
                            if kind and query in child.name.casefold():
                                entries.append(_entry(relative, info))
                except (FileNotFoundError, PermissionError, NotADirectoryError):
                    if current == start:
                        raise
                    truncated = True
        entries.sort(key=lambda item: (item["kind"] == "file", item["name"].casefold()))
        return {"entries": entries, "truncated": truncated}

    def open_file(self, path: str) -> BinaryIO:
        """The caller owns the returned file, which stays pinned across renames."""
        parts = _parts(path)
        with _errors(), self._directory(parts[:-1]) as parent:
            info = self._lookup(parent, parts[-1])
            if self._kind(info) != "file":
                raise StorageError(404, "File not found.")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
            fd = os.open(parts[-1], flags, dir_fd=parent)
            try:
                actual = os.fstat(fd)
                if not os.path.samestat(info, actual) or self._kind(actual) != "file":
                    raise StorageError(409, "File changed. Please try again.")
                return os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise

    @contextmanager
    def writer(
        self, path: str, *, before_publish: Callable[[], None] | None = None
    ) -> Iterator[BinaryIO]:
        """Publish a completed stream atomically, never overwriting a destination."""
        parts = _parts(path)
        with _errors(), self._directory(parts[:-1]) as parent:
            with suppress(FileNotFoundError):
                os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                raise StorageError(409, "That name is already in use.")
            temp = ".filebrowser-upload-" + secrets.token_hex(16)
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(temp, flags, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "w+b") as stream:
                    yield stream
                    stream.flush()
                    os.fsync(stream.fileno())
                with self._changes, self._directory(parts[:-1]) as current:
                    if not os.path.samestat(os.fstat(parent), os.fstat(current)):
                        raise StorageError(409, "Folder changed. Please try again.")
                    if before_publish is not None:
                        before_publish()
                    _rename(parent, temp, current, parts[-1])
            except BaseException:
                with suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=parent)
                raise

    def create_folder(self, path: str) -> None:
        parts = _parts(path)
        with _errors(), self._changes, self._directory(parts[:-1]) as parent:
            os.mkdir(parts[-1], 0o700, dir_fd=parent)

    def move(self, path: str, destination: str) -> None:
        source = _parts(path)
        target = _parts(destination)
        if target[: len(source)] == source:
            raise StorageError(409, "Choose a different destination.")
        with _errors(), self._changes, self._directory(source[:-1]) as src:
            self._lookup(src, source[-1])
            with self._directory(target[:-1]) as dst:
                _rename(src, source[-1], dst, target[-1])

    def delete(self, path: str) -> None:
        """Remove empty folders. Retain files privately for operator recovery."""
        parts = _parts(path)
        with _errors(), self._changes, self._directory(parts[:-1]) as parent:
            info = self._lookup(parent, parts[-1])
            if self._kind(info) == "folder":
                os.rmdir(parts[-1], dir_fd=parent)
                return
            # Keep operator recovery at the original mount. Only the verified
            # source descriptor and basename come from the delegated tree.
            store: Storage = self
            while store._parent is not None:
                store = store._parent
            with store._directory(()) as root, suppress(FileExistsError):
                os.mkdir(_TRASH, 0o700, dir_fd=root)
            with store._directory((_TRASH,)) as trash:
                attrs = os.fstat(trash)
                if attrs.st_uid != os.geteuid() or attrs.st_mode & 0o077:
                    raise StorageError(
                        403, "Trash must be private to the service account."
                    )
                stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                slot = stamp + "-" + secrets.token_hex(12)
                os.mkdir(slot, 0o700, dir_fd=trash)
                try:
                    with store._directory((_TRASH, slot)) as dst:
                        _rename(parent, parts[-1], dst, parts[-1])
                except BaseException:
                    os.rmdir(slot, dir_fd=trash)
                    raise
