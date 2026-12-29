"""Streaming file transfers. The guest controls the archive, never the local target."""

from __future__ import annotations

import fnmatch
import io
import os
import stat
import tarfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TypeAlias

from ._common import malformed, masked, scrubbed
from ._transport import Transport
from ._units import invalid
from .specs import _check_string
from .status import _Wire

_Local: TypeAlias = str | os.PathLike[str]
_BLOCK = 65536


@dataclass(frozen=True)
class SandboxFile:
    name: str
    directory: bool
    size: int


def _path(path: str) -> str:
    if not _check_string(path, "path").startswith("/") or "\0" in path or ".." in path.split("/"):
        raise invalid("path", "supply an absolute path inside the sandbox")
    return path


def _link(path: Path) -> bool:
    # Junctions on Windows are reparse points, but may not be is_symlink().
    meta = path.lstat()
    return stat.S_ISLNK(meta.st_mode) or bool(getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _matches(pattern: list[str], parts: tuple[str, ...]) -> bool:
    """Match an anchored gitignore path. Only ** crosses directory boundaries."""
    positions = {0}
    for item in pattern:
        if not positions:
            return False
        if item == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {i + 1 for i in positions if i < len(parts) and fnmatch.fnmatchcase(parts[i], item)}
    return len(parts) in positions


def _entries(folder: Path, rules: list[tuple[Path, str]]) -> Iterator[Path]:
    ignore = folder / ".gitignore"
    if ignore.is_file() and not _link(ignore):
        rules = rules + [(folder, line.rstrip()) for line in ignore.read_text("utf-8").splitlines()
                         if line.rstrip() and not line.startswith("#")]
    for path in folder.iterdir():
        if path.name.casefold() == ".git" or _link(path):
            continue
        directory = path.is_dir()
        for base, line in reversed(rules):
            if line.endswith("/") and not directory:
                continue
            pattern = line.removeprefix("!").rstrip("/")
            if pattern.startswith(("\\!", "\\#")):
                pattern = pattern[1:]
            if "/" in pattern:
                match = _matches(pattern.lstrip("/").split("/"), path.relative_to(base).parts)
            else:
                match = fnmatch.fnmatchcase(path.name, pattern)
            if match:
                break
        else:
            line = "!"
        if line.startswith("!"):
            yield path
            if directory:
                yield from _entries(path, rules)


def _file_chunks(path: Path, size: int) -> Iterator[bytes]:
    with path.open("rb") as source:
        while size:
            data = source.read(min(_BLOCK, size))
            if not data:
                raise invalid("source", "a file changed during upload")
            size -= len(data)
            yield data


def _archive(root: Path) -> Iterator[bytes]:
    for path in _entries(root, []):
        meta = path.lstat()
        entry = tarfile.TarInfo(path.relative_to(root).as_posix())
        if stat.S_ISDIR(meta.st_mode):
            entry.type = tarfile.DIRTYPE
        elif stat.S_ISREG(meta.st_mode):
            entry.size = meta.st_size
        else:
            raise invalid("source", "upload regular files and directories only")
        entry.mode = meta.st_mode & 0o777
        entry.mtime = int(meta.st_mtime)
        yield entry.tobuf(format=tarfile.GNU_FORMAT)
        if entry.size:
            yield from _file_chunks(path, entry.size)
            yield bytes(-entry.size % 512)
    yield bytes(1024)


class _Reader(io.RawIOBase):
    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = chunks
        self._buffer = memoryview(b"")

    def readable(self) -> bool:
        return True

    def readinto(self, dest: bytearray) -> int:
        if not self._buffer:
            self._buffer = memoryview(next(self._chunks, b""))
        size = min(len(dest), len(self._buffer))
        dest[:size] = self._buffer[:size]
        self._buffer = self._buffer[size:]
        return size


def _directory(folder: Path) -> None:
    folder.mkdir(exist_ok=True)
    if _link(folder) or not folder.is_dir():
        raise invalid("destination", "refusing to follow a link or replace a file with a directory")


def _save(target: Path, chunks: Iterator[bytes], executable: bool = False) -> None:
    # A new file is visible while it arrives. Replace an existing one by rename
    # to preserve it on failure and avoid writing through hard links.
    replacing = target.exists()
    if replacing and (_link(target) or not target.is_file()):
        raise invalid("destination", "refusing to replace a link or special file")
    path = target.with_name(".nca-" + uuid.uuid4().hex) if replacing else target
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    file = os.fdopen(os.open(path, flags, 0o600), "wb")
    try:
        with file:
            for chunk in chunks:
                file.write(chunk)
        if executable:
            path.chmod(0o700)
        if replacing:
            path.replace(target)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _read(source: io.BufferedReader, size: int) -> bytes:
    data = source.read(size)
    if len(data) != size:
        raise malformed("download", "truncated archive")
    return data


def _member(source: io.BufferedReader, size: int) -> Iterator[bytes]:
    while size:
        data = _read(source, min(size, _BLOCK))
        size -= len(data)
        yield data


def _extract(root: Path, source: io.BufferedReader) -> None:
    # The guest emits GNU tar. Inspect one header at a time, before allocating
    # extension data. Never extract links, devices, owners or privileged modes.
    _directory(root)
    long_name = None
    while True:
        header = _read(source, 512)
        if not any(header):
            if long_name is not None or any(_read(source, 512)):
                raise malformed("download", "invalid archive terminator")
            while extra := source.read(_BLOCK):
                if any(extra):
                    raise malformed("download", "unexpected data after archive")
            return
        try:
            entry = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
        except (tarfile.HeaderError, ValueError):
            raise malformed("download", "invalid archive header") from None
        if entry.size < 0:
            raise malformed("download", "negative entry size")
        if entry.type == tarfile.GNUTYPE_LONGNAME:
            if long_name is not None or entry.size > 65536:
                raise malformed("download", "invalid long name")
            long_name = _read(source, entry.size).rstrip(b"\0").decode()
            _read(source, -entry.size % 512)
            continue
        name = long_name if long_name is not None else entry.name
        long_name = None
        parts = name.rstrip("/").split("/")
        if ("\\" in name or "\0" in name or any(part in ("", ".", "..") for part in parts)
                or (os.name == "nt" and any(":" in p or p.endswith((" ", ".")) or PureWindowsPath(p).is_reserved()
                                            for p in parts))):
            raise malformed("download", "unsafe archive path")
        target = root
        for part in parts[:-1]:
            target /= part
            _directory(target)
        target /= parts[-1]
        if entry.isdir() and entry.size == 0:
            _directory(target)
        elif entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
            _save(target, _member(source, entry.size), bool(entry.mode & 0o111))
            _read(source, -entry.size % 512)
        else:
            raise malformed("download", "expected regular files and directories")


@masked
class SandboxFiles:
    """Read, edit, list or transfer files on the sandbox disk."""

    def __init__(self, transport: Transport, path: str) -> None:
        self._transport = transport
        self._path = path + "/files"

    def __call__(self, path: str = "/") -> list[SandboxFile]:
        return self.list(path)

    def list(self, path: str = "/") -> list[SandboxFile]:
        result = []
        with self._transport.stream(self._path, query={"path": _path(path), "list": True}) as stream:
            for row in stream:
                entry = _Wire(row, "", "sandbox file")
                result.append(SandboxFile(entry.text("name"), entry.flag("directory"), entry.integer("size")))
        return result

    @scrubbed
    def write(self, path: str, data: str | bytes) -> None:
        payload = data if isinstance(data, bytes) else _check_string(data, "data").encode()
        with self._transport.transfer("PUT", self._path, query={"path": _path(path)}, data=payload):
            pass

    @scrubbed
    def read(self, path: str, *, binary: bool = False) -> str | bytes:
        with self._transport.transfer("GET", self._path, query={"path": _path(path)}) as answer:
            if answer.headers.get("content-type") == "application/x-tar":
                raise invalid("path", "use download for a directory")
            data = b"".join(answer.chunks(self._transport.timeout))
        return data if binary else data.decode()

    @scrubbed
    def edit(self, path: str, *, old: str, new: str) -> None:
        if not _check_string(old, "old"):
            raise invalid("old", "supply non-empty text to replace")
        body = {"old": old, "new": _check_string(new, "new")}
        self._transport.guest_write("PATCH", self._path, body, query={"path": _path(path)}, redact=[old, new])

    @scrubbed
    def upload(self, source: _Local, destination: str) -> None:
        path = Path(source)
        if _link(path) or not (path.is_dir() or path.is_file()):
            raise invalid("source", "upload a regular file or directory")
        folder = path.is_dir()
        data = _archive(path) if folder else _file_chunks(path, path.stat().st_size)
        query = {"path": _path(destination), "tar": folder}
        with self._transport.transfer("PUT", self._path, query=query, data=data,
                                      content_type="application/x-tar" if folder else "application/octet-stream"):
            pass

    @scrubbed
    def download(self, source: str, destination: _Local) -> None:
        target = Path(destination)
        with self._transport.transfer("GET", self._path, query={"path": _path(source)}) as answer:
            target.parent.mkdir(parents=True, exist_ok=True)
            data = answer.chunks(self._transport.timeout)
            kind = answer.headers.get("content-type", "").split(";")[0]
            if kind == "application/x-tar":
                with io.BufferedReader(_Reader(data)) as reader:
                    _extract(target, reader)
            elif kind == "application/octet-stream":
                _save(target, data)
            else:
                raise malformed("download", "unexpected content type")
