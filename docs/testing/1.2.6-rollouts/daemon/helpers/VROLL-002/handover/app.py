"""One fixture app. Start failing ordinary requests five seconds after readiness in late500 mode."""
import asyncio
import hashlib
import json
import os
import signal
import time

VERSION = os.environ["VERSION"]
MODE = os.environ["MODE"]
ready = None
startup = False
uploading = 0
stopped = asyncio.Event()


def note(event, **details):
    print(json.dumps({"t": time.time(), "v": VERSION, "e": event, **details}), flush=True)


def status():
    return 500 if MODE == "late500" and ready is not None and time.time() >= ready + 5 else 200


async def serve(reader, writer):
    global ready, startup, uploading
    try:
        while line := await reader.readline():
            method, path = line.split()[:2]
            headers = {}
            while (head := await reader.readline()) not in (b"\r\n", b""):
                name, _, value = head.partition(b":")
                headers[name.lower()] = value.strip()
            length = int(headers.get(b"content-length", b"0"))
            response = VERSION.encode()
            if path == b"/upload":
                ident = headers[b"x-write-id"].decode()
                uploading += 1
                note("upload-start", write=ident, length=length)
                try:
                    prefix = await reader.readexactly(1024)
                    note("upload-prefix", write=ident, bytes=len(prefix))
                    body = prefix + await reader.readexactly(length - len(prefix))
                    digest = hashlib.sha256(body).hexdigest()
                    # Record every attempted write and every actual commit, even for a repeated ID.
                    code = 500 if MODE == "reject-upload" else 200
                    event = "upload-reject" if code == 500 else "upload-commit"
                    status_fields = {"status": code} if code == 500 else {}
                    note(event, write=ident, bytes=len(body), sha256=digest, **status_fields)
                    response = digest.encode()
                finally:
                    uploading -= 1
            elif path.startswith(b"/health"):
                if b"probe=ready" in path and ready is None:
                    if startup:
                        ready = time.time()
                        note("ready")
                    else:
                        startup = True
                        note("startup")
                code = 200
            else:
                await reader.readexactly(length)
                code = status()
                if b"x-load-id" in headers:
                    note("request", status=code, method=method.decode(), ident=int(headers[b"x-load-id"]))
                elif path == b"/direct-observation":
                    note("direct", status=code)
            writer.write(b"HTTP/1.1 %d X\r\nX-Version: %s\r\nContent-Length: %d\r\n\r\n%s"
                         % (code, VERSION.encode(), len(response), response))
            await writer.drain()
    except (OSError, asyncio.IncompleteReadError, ValueError):
        pass
    finally:
        writer.close()


async def main():
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopped.set)
    server = await asyncio.start_server(serve, "0.0.0.0", 8080)
    async with server:
        await stopped.wait()
        # Honor the app's stop timeout when a rollback drains this pod.
        server.close()
        while uploading:
            await asyncio.sleep(0.05)


asyncio.run(main())
