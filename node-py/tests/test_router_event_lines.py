"""Exercise the shared stdout of a live route and a failed background refresh."""
import io
import json
import socket
import sys
import threading

from test_yakgrid_router_ws import _frame_times, fleet_route, router, router_servers, world  # noqa: F401


def test_refresh_error_cannot_split_engine_placement(world, router, monkeypatch):  # noqa: F811
    monkeypatch.setattr(router, "VIEW_REFRESH_S", 0)
    url, _ = world(("busy", {"in_flight": 0}), ("ok", {"in_flight": 1}))
    failed = threading.Event()

    # Force the actual schedule seen under load. A print can yield to the
    # refresher after writing the record but before writing its newline.
    class Capture(io.StringIO):
        stop = None

        def write(self, text):
            count = super().write(text)
            if "router_engine_chosen" in text and self.stop is None:
                self.stop = fleet_route.start_refresher(broker, every_s=30, timeout_s=1)
                if not text.endswith("\n"):
                    assert failed.wait(3)
            if "fleet_refresh_failed" in text:
                failed.set()
            return count

    capture = Capture()
    with socket.socket() as refused:
        # Bound on loopback but never listening, so this is a real refusal.
        refused.bind(("127.0.0.1", 0))
        broker = f"http://127.0.0.1:{refused.getsockname()[1]}"
        try:
            with monkeypatch.context() as mp:
                mp.setattr(sys, "stdout", capture)
                _frame_times(url)
                assert failed.wait(3)
        finally:
            if capture.stop:
                capture.stop.set()

    events = [json.loads(line) for line in capture.getvalue().splitlines()
              if "router_engine_chosen" in line or "fleet_refresh_failed" in line]
    assert [row["attempt"] for row in events if row["event"] == "router_engine_chosen"] == [1, 2]
    assert any(row["event"] == "fleet_refresh_failed" for row in events)
