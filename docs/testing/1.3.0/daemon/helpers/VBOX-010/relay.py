"""relay.py LISTEN TARGET ... : copies bytes between pairs of HOST:PORT or /socket addresses."""
import asyncio
import sys


async def copy(reader, writer):
    try:
        while data := await reader.read(1 << 16):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        writer.transport.abort()


async def serve(listen, target):
    async def accept(reader, writer):
        try:
            if target.startswith("/"):
                far_reader, far_writer = await asyncio.open_unix_connection(target)
            else:
                host, port = target.rsplit(":", 1)
                far_reader, far_writer = await asyncio.open_connection(host, int(port))
        except OSError:
            return writer.transport.abort()
        await asyncio.gather(copy(reader, far_writer), copy(far_reader, writer))
        for w in (writer, far_writer):
            w.close()

    if listen.startswith("/"):
        return await asyncio.start_unix_server(accept, listen)
    host, port = listen.rsplit(":", 1)
    return await asyncio.start_server(accept, host, int(port))


async def main():
    pairs = list(zip(sys.argv[1::2], sys.argv[2::2]))
    servers = [await serve(*pair) for pair in pairs]
    await asyncio.gather(*(s.serve_forever() for s in servers))


asyncio.run(main())
