"""Sandbox command handles, stateful sessions and byte-offset output recovery."""

from __future__ import annotations

import base64
import codecs
import io
import uuid
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Self, overload

from ._common import check_flag, check_opaque_id, malformed, masked, pause, scrubbed, written_result
from ._json import NotJSON, decode
from ._transport import BACKOFF_SECONDS, Transport, retries_exhausted, seg
from ._units import JSON, Timeout, invalid, parse_duration_ms
from .errors import TransportError, UnavailableError
from .specs import _check_int, _check_string
from .status import _Wire


@dataclass(frozen=True)
class CommandResult:
    """The retained transcript, exit status, and (for Python) last expression and PNGs."""

    id: str
    exit_code: int | None
    timed_out: bool
    stdout: str = field(repr=False)
    stderr: str = field(repr=False)
    output: str = field(repr=False)
    next: int
    truncated: bool
    value: Any = field(default=None, repr=False)
    images: tuple[bytes, ...] = field(default=(), repr=False)
    error: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class CommandOutput:
    """One piece of output. Resume from ``next``, measured in bytes across both pipes."""

    id: str
    stream: str
    offset: int
    at: datetime
    data: bytes = field(repr=False)
    text: str = field(repr=False)

    @property
    def next(self) -> int:
        return self.offset + len(self.data)


def _bytes(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except ValueError:
        raise malformed("command output", "expected base64 data") from None


class CommandStream(Iterator[CommandOutput]):
    """Follow a command without holding its transcript in memory. Closing detaches the reader."""

    def __init__(self, command: Command, offset: int, tail: int | None, follow: bool) -> None:
        self._command = command
        self.id = command.id
        self.next = _check_int(offset, "from_offset", minimum=0, maximum=2**64 - 1)
        if tail is not None:
            _check_int(tail, "tail", minimum=0, maximum=2**64 - 1)
            if offset:
                raise invalid("tail", "choose tail or from_offset")
        self.truncated = False
        self.exit_code: int | None = None
        self.timed_out = False
        self.value: Any = None
        self.images: tuple[bytes, ...] = ()
        self.error: str | None = None
        self._iterator = self._read(tail, check_flag(follow, "follow"))

    def __next__(self) -> CommandOutput:
        return next(self._iterator)

    def close(self) -> None:
        self._iterator.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _python(self, data: bytearray) -> None:
        try:
            result = _Wire(decode(data), "", "Python result")
        except NotJSON:
            raise malformed("Python result", "expected JSON") from None
        self.value = result.raw("value")
        self.images = tuple(_bytes(image) for image in result.texts("images"))
        self.error = result.opt_text("error")

    def _read(self, tail: int | None, follow: bool) -> Generator[CommandOutput, None, None]:
        command = self._command
        transport = command._transport
        decoders = {key: codecs.getincrementaldecoder("utf-8")("replace") for key in ("stdout", "stderr")}
        failures = 0
        last: dict[str, datetime] = {}
        while True:
            # Result frames are a separate JSON document, always replayed from its start.
            result = bytearray()
            query: JSON = {"from": self.next} if tail is None else {"tail": tail}
            if follow:
                query["follow"] = True
            stream = None
            try:
                with transport.stream(command._path + "/output", query=query) as stream:
                    for raw in stream:
                        frame = _Wire(raw, "", "command output")
                        if frame.text("id") != self.id:
                            raise malformed("command output", "unexpected id")
                        op = frame.text("op")
                        if op == "result":
                            result.extend(_bytes(frame.text("data")))
                            if len(result) > 16 << 20:
                                raise malformed("Python result", "exceeds the protocol limit")
                            continue
                        if op == "end":
                            end = frame.integer("next")
                            self.exit_code = frame.opt_integer("exit_code")
                            self.timed_out = frame.flag("timed_out")
                            if (tail is None and end != self.next) or (follow and self.exit_code is None):
                                raise malformed("command output", "inconsistent final offset or exit code")
                            self.next = end
                            command.next = end
                            command.exit_code = self.exit_code
                            command.timed_out = self.timed_out
                            if result:
                                self._python(result)
                            for pipe, at in last.items():
                                if text := decoders[pipe].decode(b"", final=True):
                                    yield CommandOutput(self.id, pipe, end, at, b"", text)
                            return
                        if op != "chunk" or result:
                            raise malformed("command output", "unexpected frame")
                        pipe = frame.text("stream")
                        offset = frame.integer("offset")
                        data = _bytes(frame.text("data"))
                        if pipe not in decoders or offset < self.next or not data:
                            raise malformed("command output", "invalid stream, offset or length")
                        if tail is None and offset > self.next:
                            self.truncated = True
                            for decoder in decoders.values():
                                decoder.reset()
                        tail = None
                        failures = 0
                        self.next = offset + len(data)
                        last[pipe] = frame.time("at")
                        yield CommandOutput(self.id, pipe, offset, last[pipe], data, decoders[pipe].decode(data))
                if failures >= len(BACKOFF_SECONDS):
                    raise TransportError("command output ended before the final status")
            except (TransportError, UnavailableError) as error:
                if transport.closed or failures >= len(BACKOFF_SECONDS) or (
                    not retries_exhausted(error) and (stream is None or not stream.broken)
                ):
                    raise
            pause(transport, BACKOFF_SECONDS[failures])
            failures += 1

    def _collect(self) -> CommandResult:
        output = io.StringIO()
        pipes = {"stdout": io.StringIO(), "stderr": io.StringIO()}
        with self:
            for chunk in self:
                output.write(chunk.text)
                pipes[chunk.stream].write(chunk.text)
        return CommandResult(
            self.id, self.exit_code, self.timed_out, pipes["stdout"].getvalue(), pipes["stderr"].getvalue(),
            output.getvalue(), self.next, self.truncated, self.value, self.images, self.error,
        )


@masked
class Command:
    """A running or finished command. Logs and input work through a fresh client too."""

    def __init__(self, transport: Transport, path: str, id: str) -> None:
        self._transport = transport
        self.id = check_opaque_id(id, "id")
        self._path = path + "/" + seg(self.id)
        self.command: str | None = None
        self.background: bool | None = None
        self.at: datetime | None = None
        self.first = self.next = 0
        self.exit_code: int | None = None
        self.timed_out = False

    def stream(self, *, from_offset: int = 0, tail: int | None = None, follow: bool = True) -> CommandStream:
        return CommandStream(self, from_offset, tail, follow)

    def wait(self, *, from_offset: int = 0) -> CommandResult:
        return self.stream(from_offset=from_offset)._collect()

    def logs(self, *, tail: int | None = None, from_offset: int = 0) -> str:
        """Read the combined output so far without waiting for the command to exit."""
        return self.stream(from_offset=from_offset, tail=tail, follow=False)._collect().output

    @property
    def output(self) -> str:
        return self.logs()

    @scrubbed
    def write(self, data: bytes | str) -> None:
        payload = data if isinstance(data, bytes) else _check_string(data, "data").encode()
        for start in range(0, len(payload), 32768):
            with self._transport.transfer("POST", self._path + "/input", data=payload[start:start + 32768]):
                pass

    def stop(self) -> None:
        self._transport.guest_write("DELETE", self._path)


@masked
class CommandCollection:
    """The command history inside one sandbox."""

    def __init__(self, transport: Transport, path: str) -> None:
        self._transport = transport
        self._path = path + "/commands"

    def get(self, id: str) -> Command:
        """Attach by ID without starting the command again."""
        return Command(self._transport, self._path, id)

    def list(self) -> list[Command]:
        result = []
        with self._transport.stream(self._path) as stream:
            for row in stream:
                info = _Wire(row, "", "command")
                command = self.get(info.text("id"))
                command.command = info.text("command")
                command.background = info.flag("background")
                command.at = info.time("at")
                command.first = info.integer("first")
                command.next = info.integer("next")
                command.exit_code = info.opt_integer("exit_code")
                command.timed_out = info.flag("timed_out")
                result.append(command)
        return result

    def _start(
        self, command: str, cwd: str | None, timeout: Timeout | None, *, background: bool = False,
        shell: str | None = None, python: bool = False,
    ) -> Command:
        if not _check_string(command, "command") or "\0" in command:
            raise invalid("command", "supply non-empty text without NUL")
        body: JSON = {"command": command}
        if cwd is not None:
            body["cwd"] = _check_string(cwd, "cwd")
        if timeout is not None:
            body["timeout"] = parse_duration_ms(timeout, path="timeout")
        if background:
            body["background"] = True
        if shell is not None:
            body["shell"] = shell
        if python:
            body["python"] = True
        data = self._transport.guest_write("POST", self._path, body, redact=[command])
        handle = written_result(lambda: self.get(_Wire(data, "", "command").text("id")))
        handle.command = command
        handle.background = background
        return handle


@masked
class _Runner:
    """The shared run interface on a sandbox and a persistent shell."""

    def __init__(self, commands: CommandCollection, *, persistent: bool = True) -> None:
        self._transport = commands._transport
        self.commands = commands
        self._session = uuid.uuid4().hex if persistent else None

    @overload
    def run(self, command: str, *, cwd: str | None = None, timeout: Timeout | None = None,
            stream: Literal[False] = False) -> CommandResult: ...

    @overload
    def run(self, command: str, *, cwd: str | None = None, timeout: Timeout | None = None,
            stream: Literal[True]) -> CommandStream: ...

    @scrubbed
    def run(self, command: str, *, cwd: str | None = None, timeout: Timeout | None = None,
            stream: bool = False) -> CommandResult | CommandStream:
        """Run once. Nonzero exits and timeouts are reported in the result."""
        check_flag(stream, "stream")
        handle = self.commands._start(command, cwd, timeout, shell=self._session)
        return handle.stream() if stream else handle.wait()


class Shell(_Runner):
    """A persistent shell. Each new session has its own working directory and variables."""
