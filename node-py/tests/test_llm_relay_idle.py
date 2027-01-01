"""A delayed link can consume the listener's idle budget before a pooled POST arrives."""
import asyncio
import socket
from contextlib import asynccontextmanager

from test_yakgrid_llm_regional_routing import WARM, node, srv  # noqa: F401
from test_yakgrid_reader_disconnect import _until
from test_yakgrid_router import router  # noqa: F401


@asynccontextmanager
async def _worker(srv):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = srv._server(port)
        server.config.lifespan = "off"
        server.config.log_level = "error"
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await _until(lambda: server.started, "worker did not start")
            yield port
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 6)


async def _exchange(client, port, worker):
    # Reproduce the delivery envelope across both legs and the pool. One TCP stream
    # is allowed. A reconnect or a second dispatch must fail the test.
    loop = asyncio.get_running_loop()
    times = []
    closed = asyncio.Event()
    # Worker and router clocks start on opposite sides of this link. The
    # measured first response took up to 2.573 s. Stay inside the 3 s pool
    # limit and deliver the next headers 51 s after the first response.
    reply_delay, pool_idle, window = 2.573, 2.25, 51
    header_delay = window - reply_delay - pool_idle
    with socket.socket() as edge:
        edge.bind(("127.0.0.1", 0))
        edge.listen(1)
        edge.setblocking(False)
        url = f"http://127.0.0.1:{edge.getsockname()[1]}/v1/chat/completions"

        async def relay():
            peer, _ = await loop.sock_accept(edge)
            edge.close()
            down, router_out = await asyncio.open_connection(sock=peer)
            up, worker_out = await asyncio.open_connection("127.0.0.1", port)

            async def requests():
                while data := await down.read(65536):
                    if len(times) == 1:
                        times.append(loop.time())
                        await asyncio.sleep(header_delay)
                        times.append(loop.time())
                    worker_out.write(data)
                    await worker_out.drain()

            to_worker = asyncio.create_task(requests())
            try:
                while data := await up.read(65536):
                    if not times:
                        times.append(loop.time())
                        await asyncio.sleep(reply_delay)
                    router_out.write(data)
                    await router_out.drain()
                closed.set()
            finally:
                router_out.close()
                worker_out.close()
                to_worker.cancel()
                await asyncio.gather(router_out.wait_closed(), worker_out.wait_closed())
                try:
                    await to_worker
                except asyncio.CancelledError:
                    pass

        relaying = asyncio.create_task(relay())
        try:
            for rid in ("first", "second"):
                if rid == "second":
                    await asyncio.sleep(pool_idle)
                response = await client.post(
                    url, headers={**WARM, "x-request-id": rid}, timeout=window + 8,
                    json={"model": "require:class=llm,params_b>=20",
                          "messages": [{"role": "user", "content": "test"}]})
                assert response.status_code == 409
                assert response.json()["reason"] == "not_resident"
            assert [r["request_id"] for r in worker["demand"]] == ["first", "second"]
            assert worker["admit"] == worker["ensure"] == 0
            assert len(times) == 3 and times[2] - times[0] >= window - 0.1
            # Leave both ends alone. The listener must reclaim the connection.
            start = loop.time()
            await asyncio.wait_for(closed.wait(), 66)
            assert 59 <= loop.time() - start < 66
            assert [r["request_id"] for r in worker["demand"]] == ["first", "second"]
            assert worker["admit"] == worker["ensure"] == 0
        finally:
            if not relaying.done():
                relaying.cancel()
            try:
                await relaying
            except asyncio.CancelledError:
                pass


def test_delayed_reuse_and_idle_expiry(srv, node, router):  # noqa: F811
    async def run():
        async with _worker(srv) as port:
            try:
                await _exchange(router._upstream(), port, node)
            finally:
                await router._close_upstream()
    asyncio.run(run())
