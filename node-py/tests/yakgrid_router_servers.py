"""Run real loopback routers and retire each listener before fixture teardown."""
import asyncio

import pytest
from anyio.from_thread import start_blocking_portal


def run_client(coro):
    return asyncio.run(asyncio.wait_for(coro, 15))


class RouterServers:
    def __init__(self, portal):
        self.portal = portal
        self.nodes = []
        self.routers = []

    def run(self, coro):
        return self.portal.call(asyncio.wait_for, coro, 15)

    async def start(self, server):
        task = asyncio.create_task(server.serve())
        self.routers.append((server, task))
        while not server.started:
            if task.done():
                task.result()
                raise RuntimeError("router stopped before startup")
            await asyncio.sleep(0.02)
        return server.servers[0].sockets[0].getsockname()[1]

    async def close(self):
        for server, _ in self.routers:
            server.should_exit = True
        for node in self.nodes:
            node.srv.close()
        await asyncio.gather(*(task for _, task in self.routers),
                             *(node.srv.wait_closed() for node in self.nodes))


@pytest.fixture
def router_servers(router, monkeypatch):
    # These tests supply the entire fleet view. A daemon fetcher querying
    # fleet.invalid can outlive a case and interleave a log with a later one.
    monkeypatch.setattr(router, "VIEW_REFRESH_S", 0)
    with start_blocking_portal() as portal:
        servers = RouterServers(portal)
        try:
            yield servers
        finally:
            servers.run(servers.close())
