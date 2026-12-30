"""Sandbox lifecycle, compute, files and desktop handles over the v3 admin API."""

from __future__ import annotations

import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import EllipsisType
from typing import Self

from ._commands import Command, CommandCollection, CommandResult, Shell, _Runner
from ._common import check_dns_id, check_flag, label_query, malformed, masked, scrubbed, written_result
from ._forward import Browser, Forward, Screen
from ._sandbox_files import SandboxFiles
from ._transport import Transport, seg
from ._units import JSON, Duration, Size, Timeout, format_duration, invalid, parse_duration_ms, parse_size
from .errors import ContainerAppsError, NotFoundError
from .specs import (
    PrivateImage, Secret, _check_image, _check_int, _check_labels, _check_port, _check_string,
    _mapping, _sequence, _string_keys,
)
from .status import _Wire

_BOXES = "/v3/sandboxes"
_SNAPSHOTS = "/v3/sandbox-snapshots"


def _name(name: str, field: str = "name") -> str:
    if len(check_dns_id(name, field)) > 40:
        raise invalid(field, "use at most 40 characters")
    return name


def _values(values: Mapping[str, str | Secret] | None, field: str) -> JSON:
    data = _mapping(values, field, "strings or Secret references")
    for key in _string_keys(data, field, "keys must be strings"):
        value = data[key]
        if isinstance(value, Secret):
            data[key] = value.to_dict()
        elif not isinstance(value, str):
            raise invalid(field, "supply strings or Secret references")
    return data


def _resources(cpu: int | None, memory: Size | None, disk: Size | None) -> JSON:
    body: JSON = {}
    if cpu is not None:
        body["cpu"] = _check_int(cpu, "cpu", minimum=1)
    for field, value in (("memory", memory), ("disk", disk)):
        if value is not None:
            size = parse_size(value, path=field)
            if size % (1 << 20):
                raise invalid(field, "supply a whole number of MiB")
            body[field] = size
    return body


@dataclass(frozen=True)
class SandboxSnapshot:
    """A saved disk. Size is in bytes."""

    id: str
    name: str
    labels: dict[str, str]
    size: int
    created_at: datetime
    stored: bool

    @classmethod
    def _read(cls, data: object) -> Self:
        info = _Wire(data, "", "sandbox snapshot")
        return cls(info.text("id"), info.text("name"), info.text_map("labels"), info.integer("size"),
                   info.time("created_at"), info.flag("stored"))


@masked
class SnapshotCollection:
    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def list(self, *, labels: Mapping[str, str] | None = None) -> list[SandboxSnapshot]:
        items = self._transport.iter_pages(_SNAPSHOTS, query=label_query(labels))
        return [SandboxSnapshot._read(row) for row in items]

    def remove(self, name: str) -> None:
        self._transport.request("DELETE", _SNAPSHOTS + "/" + seg(_name(name)), write="repeatable")


@masked
class SandboxCollection:
    """Create and manage the sandboxes visible to this key."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self.snapshots = SnapshotCollection(transport)

    @scrubbed
    def create(
        self, name: str | None = None, *, image: str | PrivateImage | None = None,
        snapshot: str | None = None, setup: str | None = None, cpu: int = 2,
        memory: Size = "4Gi", disk: Size = "20Gi",
        env: Mapping[str, str | Secret] | None = None, files: Mapping[str, str | Secret] | None = None,
        labels: Mapping[str, str] | None = None, internet: bool | Sequence[str] = True,
        connects_to: Sequence[str] | None = None, sleep_after: Duration | None = "10m",
        remove_after: Duration | None | EllipsisType = ...,
    ) -> Sandbox:
        """Create a machine. In a with block it is removed on exit, even after an exception.

        Named machines stay by default. Generated names expire after a day of inactivity.
        Explicit None disables either timer. Numeric durations are seconds.
        """
        body = _resources(cpu, memory, disk)
        if name is not None:
            body["name"] = _name(name)
        if image is not None and snapshot is not None:
            raise invalid("snapshot", "choose image or snapshot")
        if isinstance(image, PrivateImage):
            body.update(image=image.ref, image_credentials=image.credentials.to_dict())
        elif image is not None:
            body["image"] = _check_image(image, "image")
        if snapshot is not None:
            body["snapshot"] = _name(snapshot, "snapshot")
        if setup is not None:
            body["setup"] = _check_string(setup, "setup")
        body["env"] = _values(env, "env")
        body["files"] = _values(files, "files")
        body["labels"] = _check_labels(labels, "labels")
        body["internet"] = internet if isinstance(internet, bool) else [
            _check_string(host, f"internet[{i}]") for i, host in enumerate(_sequence(internet, "internet", "hosts"))
        ]
        body["connects_to"] = [
            check_dns_id(app, f"connects_to[{i}]")
            for i, app in enumerate(_sequence(connects_to, "connects_to", "app names"))
        ]
        body["sleep_after"] = None if sleep_after is None else parse_duration_ms(sleep_after, path="sleep_after")
        if remove_after is not ...:
            body["remove_after"] = None if remove_after is None else parse_duration_ms(remove_after, path="remove_after")
        redact = [value for key in ("env", "files") for value in body[key].values() if isinstance(value, str)]
        if setup:
            redact.append(setup)
        result = self._transport.request("POST", _BOXES, body, write="non_repeatable", redact=redact)
        return written_result(lambda: Sandbox(self._transport, result))

    def get(self, name: str) -> Sandbox:
        return Sandbox(self._transport, self._transport.request("GET", _BOXES + "/" + seg(_name(name))))

    def list(self, *, labels: Mapping[str, str] | None = None) -> list[Sandbox]:
        items = self._transport.iter_pages(_BOXES, query=label_query(labels))
        return [Sandbox(self._transport, row) for row in items]

    def remove(self, name: str) -> None:
        self._transport.request("DELETE", _BOXES + "/" + seg(_name(name)), write="repeatable")


@masked
class Sandbox(_Runner):
    """A machine and its latest retrieved metadata. Call refresh() for external changes.

    Sizes are bytes, times are UTC datetimes and durations are strings such as "10m".
    """

    def __init__(self, transport: Transport, data: object) -> None:
        info = _Wire(data, "", "sandbox")
        self.name = info.text("name")
        self.id = info.text("id")
        self._path = _BOXES + "/" + seg(_name(self.name))
        super().__init__(CommandCollection(transport, self._path), persistent=False)
        self._removed = False
        self._update(info)
        self.files = SandboxFiles(transport, self._path)
        self.write = self.files.write
        self.read = self.files.read
        self.edit = self.files.edit
        self.upload = self.files.upload
        self.download = self.files.download
        self.screen = Screen(self, self.files)
        self._forwards: weakref.WeakSet[Forward] = weakref.WeakSet()

    def _update(self, info: _Wire) -> None:
        if info.text("id") != self.id or info.text("name") != self.name:
            raise NotFoundError("sandbox no longer exists")
        self.state = info.text("state")
        self.reason = info.opt_text("reason")
        self.machine = info.opt_text("machine")
        self.cpu = info.integer("cpu")
        self.memory = info.integer("memory")
        self.disk = info.integer("disk")
        self.labels = info.text_map("labels")
        self.created_at = info.time("created_at")
        self.used_at = info.time("used_at")
        self.restarted_at = info.opt_time("restarted_at")
        self.copied_at = info.opt_time("copied_at")
        sleep = info.opt_integer("sleep_after")
        remove = info.opt_integer("remove_after")
        self.sleep_after = None if sleep is None else format_duration(sleep)
        self.remove_after = None if remove is None else format_duration(remove)

    def refresh(self) -> Self:
        """Refresh status without waking the machine."""
        self._update(_Wire(self._transport.request("GET", self._path), "", "sandbox"))
        return self

    @scrubbed
    def start(self, command: str, *, cwd: str | None = None, timeout: Timeout | None = None) -> Command:
        """Start a background process and keep its standard input open."""
        return self.commands._start(command, cwd, timeout, background=True)

    def shell(self) -> Shell:
        return Shell(self.commands)

    @scrubbed
    def python(self, code: str, *, timeout: Timeout | None = None) -> CommandResult:
        """Use this sandbox's persistent Python interpreter."""
        return self.commands._start(code, None, timeout, python=True).wait()

    def forward(self, port: int, *, local_port: int = 0) -> Forward:
        """Listen on a free loopback port by default. Use the handle's port to connect."""
        self._transport._check_usable()
        handle = Forward(self._transport, self._path, port, local_port)
        self._forwards.add(handle)
        return handle

    def browser(self) -> Browser:
        """Start or reuse visible Chromium and forward its debugging endpoint."""
        if self.run("nca-browser").exit_code != 0:
            raise ContainerAppsError("cannot start Chromium. Use the default image or install nca-browser")
        return Browser(self.forward(9222))

    @scrubbed
    def url(self, port: int, *, public: bool = False) -> str:
        """A private link by default. Anyone with the link can use it."""
        body = {"port": _check_port(port, "port"), "public": check_flag(public, "public")}
        answer = self._transport.guest_write("POST", self._path + "/urls", body)
        url = _Wire(answer, "", "sandbox URL").text("url")
        if not url.startswith("https://"):
            raise malformed("sandbox URL", "expected an HTTPS link")
        return url

    def fork(self, name: str | None = None) -> Sandbox:
        """Copy the running machine, including the programs in memory."""
        target = {} if name is None else {"name": _name(name)}
        data = self._transport.request("POST", self._path + ":fork", target, write="non_repeatable")
        return written_result(lambda: Sandbox(self._transport, data))

    def save(self, name: str) -> SandboxSnapshot:
        """Save the disk under a snapshot name."""
        data = self._transport.request("POST", self._path + ":save", {"name": _name(name)}, write="non_repeatable")
        return written_result(lambda: SandboxSnapshot._read(data))

    def resize(self, *, cpu: int | None = None, memory: Size | None = None, disk: Size | None = None) -> Self:
        body = _resources(cpu, memory, disk)
        if not body:
            raise invalid("resize", "supply cpu, memory or disk")
        data = self._transport.request("POST", self._path + ":resize", body, write="repeatable")
        self._update(_Wire(data, "", "sandbox"))
        return self

    def sleep(self) -> None:
        data = self._transport.request("POST", self._path + ":sleep", {}, write="repeatable")
        self._update(_Wire(data, "", "sandbox"))

    def remove(self) -> None:
        if self._removed:
            return
        for forward in list(self._forwards):
            forward.close()
        try:
            # Do not let context cleanup remove a replacement with the same name.
            self.refresh()
            self._transport.request("DELETE", self._path, write="repeatable")
        except NotFoundError:
            pass
        self._removed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.remove()

    def __repr__(self) -> str:
        return f"Sandbox(name={self.name!r}, id={self.id!r}, state={self.state!r})"
