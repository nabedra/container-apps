"""Forward the laptop's loopback ports to three disposable NCA machine containers."""

import asyncio
from pathlib import Path
import ssl
import sys

sys.path.insert(0, sys.argv[1])
from tests.review_wire import certificates


async def relay(source, target):
    while chunk := await source.read(65536):
        target.write(chunk)
        await target.drain()


async def proxy(reader, writer, host, port, upstream_tls):
    remote_writer = None
    try:
        remote_reader, remote_writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=upstream_tls), 5,
        )
        tasks = [asyncio.create_task(relay(reader, remote_writer)),
                 asyncio.create_task(relay(remote_reader, writer))]
        completed, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*completed, *pending, return_exceptions=True)
    finally:
        if remote_writer is not None:
            remote_writer.close()
        writer.close()


async def main():
    private = Path(sys.argv[2])
    upstream_ca = sys.argv[3]
    hosts = sys.argv[4:]
    if len(hosts) != 3:
        raise SystemExit("expected three enrolled machine addresses")
    leaf = certificates(private)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(leaf[1], leaf[2])
    upstream_tls = ssl.create_default_context(cafile=upstream_ca)
    listeners = []
    for local_port, host in enumerate(hosts, start=18411):
        async def handler(reader, writer, machine=host):
            await proxy(reader, writer, machine, 7400, upstream_tls)

        listeners.append(await asyncio.start_server(handler, "127.0.0.1", local_port, ssl=server_tls))

    async def ingress(reader, writer):
        await proxy(reader, writer, hosts[0], 80, None)

    listeners.append(await asyncio.start_server(ingress, "127.0.0.1", 19080))
    print("loopback listeners ready on 18411-18413 and ingress port 19080", flush=True)
    await asyncio.gather(*(listener.serve_forever() for listener in listeners))


asyncio.run(main())

