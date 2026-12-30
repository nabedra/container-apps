"""Loopback-only TCP forwarding and controls for the default sandbox desktop."""

from __future__ import annotations

import select
import shlex
import socket
import ssl
import threading
import uuid
from typing import Self

from ._commands import _Runner
from ._common import masked, scrubbed
from ._sandbox_files import SandboxFiles
from ._transport import Transport, _Conn
from ._units import invalid
from .errors import ContainerAppsError, TransportError
from .specs import _check_int, _check_port, _check_string


class Forward:
    """A local listener. Each client gets a separately authorized tunnel to the guest."""

    def __init__(self, transport: Transport, path: str, port: int, local_port: int) -> None:
        self._transport = transport
        self._path = path + "/connect"
        self.remote_port = _check_port(port, "port")
        _check_int(local_port, "local_port", minimum=0, maximum=65535)
        self._closed = threading.Event()
        self._listener = socket.create_server(("127.0.0.1", local_port))
        self._listener.settimeout(0.1)
        self.host, self.port = self._listener.getsockname()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def local_port(self) -> int:
        return self.port

    @property
    def closed(self) -> bool:
        return self._closed.is_set() or self._transport.closed

    def close(self) -> None:
        self._closed.set()
        self._listener.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _serve(self) -> None:
        try:
            while not self.closed:
                try:
                    client, _ = self._listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                threading.Thread(target=self._connect, args=(client,), daemon=True).start()
        finally:
            self.close()

    def _connect(self, client: socket.socket) -> None:
        with client:
            try:
                with self._transport.transfer("GET", self._path, query={"port": self.remote_port},
                                              upgrade=True) as response:
                    assert response.conn is not None
                    self._bridge(client, response.conn)
            except (ContainerAppsError, OSError):
                # The local peer speaks an arbitrary binary protocol. Close on
                # denial or disconnect without injecting an error into it.
                return

    def _bridge(self, client: socket.socket, connection: _Conn) -> None:
        # Keep both directions on the same thread. An SSLSocket cannot be
        # shared between a read thread and a write thread. Preserve bytes the
        # server sent in the TLS record containing the 101 response.
        remote = connection.sock
        client.setblocking(False)
        incoming = bytes(connection.buf)
        outgoing = b""
        read_needs_write = write_needs_read = False
        while not self.closed:
            reads: list[socket.socket] = []
            writes: list[socket.socket] = []
            if incoming:
                writes.append(client)
            else:
                (writes if read_needs_write else reads).append(remote)
            if outgoing:
                (reads if write_needs_read else writes).append(remote)
            else:
                reads.append(client)
            buffered = not incoming and remote.pending() > 0
            ready, writable, _ = select.select(reads, writes, [], 0 if buffered else 0.1)
            if client in ready:
                try:
                    outgoing = client.recv(65536)
                    if not outgoing:
                        return
                except BlockingIOError:
                    pass
            if client in writable:
                try:
                    incoming = incoming[client.send(incoming):]
                except BlockingIOError:
                    pass
            if outgoing and remote in (ready if write_needs_read else writable):
                try:
                    outgoing = outgoing[remote.send(outgoing):]
                    write_needs_read = False
                except ssl.SSLWantReadError:
                    write_needs_read = True
                except (ssl.SSLWantWriteError, BlockingIOError):
                    write_needs_read = False
            if not incoming and (buffered or remote in (writable if read_needs_write else ready)):
                try:
                    incoming = remote.recv(65536)
                    read_needs_write = False
                    if not incoming:
                        return
                except ssl.SSLWantWriteError:
                    read_needs_write = True
                except (ssl.SSLWantReadError, BlockingIOError):
                    read_needs_write = False


class Browser:
    """A handle to the visible Chromium session on the guest display."""

    def __init__(self, forward: Forward) -> None:
        self._forward = forward
        self.cdp_url = f"http://{forward.host}:{forward.port}"

    def close(self) -> None:
        """Disconnect the local endpoint. The guest browser continues running."""
        self._forward.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


@masked
class Screen:
    """Control the same X display that hosts Chromium and live screen sessions."""

    def __init__(self, runner: _Runner, files: SandboxFiles) -> None:
        self._transport = runner._transport
        self._runner = runner
        self._files = files

    def _run(self, *args: str) -> None:
        command = "DISPLAY=:0 " + shlex.join(args)
        result = self._runner.run(command)
        if result.exit_code != 0:
            raise ContainerAppsError(f"{args[0]} failed on display :0. Check the sandbox desktop and tools")

    @scrubbed
    def screenshot(self) -> bytes:
        path = f"/tmp/.nca-screen-{uuid.uuid4().hex}.png"
        try:
            self._run("import", "-window", "root", path)
            image = self._files.read(path, binary=True)
            if not isinstance(image, bytes) or not image.startswith(b"\x89PNG\r\n\x1a\n"):
                raise TransportError("the desktop did not return a PNG")
            return image
        finally:
            self._run("rm", "-f", "--", path)

    def click(self, x: int, y: int) -> None:
        self._run("xdotool", "mousemove", *_coordinates(x, y), "click", "1")

    @scrubbed
    def type(self, text: str) -> None:
        # Text typed into a login form must stay out of command history.
        path = f"/tmp/.nca-type-{uuid.uuid4().hex}"
        try:
            self._files.write(path, _check_string(text, "text"))
            self._run("xdotool", "type", "--clearmodifiers", "--file", path)
        finally:
            self._run("rm", "-f", "--", path)

    def key(self, key: str) -> None:
        if not _check_string(key, "key") or key.startswith("-"):
            raise invalid("key", "supply a key name")
        self._run("xdotool", "key", "--clearmodifiers", "Return" if key == "Enter" else key)

    def scroll(self, x: int, y: int, *, down: int = 0, up: int = 0) -> None:
        _check_int(down, "down", minimum=0)
        _check_int(up, "up", minimum=0)
        if bool(up) == bool(down):
            raise invalid("down", "supply a positive step count for either up or down")
        self._run("xdotool", "mousemove", *_coordinates(x, y), "click", "--repeat",
                  str(down or up), "5" if down else "4")


def _coordinates(x: int, y: int) -> tuple[str, str]:
    return str(_check_int(x, "x", minimum=0)), str(_check_int(y, "y", minimum=0))
