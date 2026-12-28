"""FotMob page reads: one at a time, spaced out, and visitors ahead of background jobs."""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import fotmob_public as fp  # noqa: E402


class _Page:
    status_code = 200
    text = '<script id="__NEXT_DATA__" type="application/json">{"props": {"pageProps": {}}}</script>'


def test_visitors_go_first_at_the_same_pace(monkeypatch):
    seen, active = [], []

    def get(url, **_):
        assert not active, "two requests at once"
        active.append(1)
        time.sleep(.02)
        active.pop()
        seen.append((url.rsplit("/", 1)[-1], time.time()))
        return _Page()
    monkeypatch.setattr(fp.requests, "get", get)
    monkeypatch.setattr(fp, "GAP_S", .1)

    def background():
        for i in range(6):
            fp.page(f"/t/bg{i}")

    def visitor():
        fp.serving_visitor()
        fp.page("/t/v0")
        fp.page("/t/v1")
    jobs = [threading.Thread(target=background) for _ in range(1)]
    jobs += [threading.Thread(target=lambda k=k: fp.page(f"/t/other{k}")) for k in range(4)]
    for t in jobs:
        t.start()
    time.sleep(.15)
    v = threading.Thread(target=visitor)
    before = len(seen)
    v.start()
    for t in [*jobs, v]:
        t.join(10)
        assert not t.is_alive()
    order = [n for n, _ in seen]
    assert len(order) == 12 and order.index("v0") <= before + 1
    assert order.index("v1") <= order.index("v0") + 2
    gaps = [b - a for (_, a), (_, b) in zip(seen, seen[1:])]
    assert min(gaps) >= .08


def test_a_failed_read_frees_the_queue(monkeypatch):
    monkeypatch.setattr(fp, "GAP_S", 0)

    def boom(*_, **__):
        raise OSError("down")
    monkeypatch.setattr(fp.requests, "get", boom)
    for _ in range(2):
        try:
            fp.page("/t/fails")
        except OSError:
            pass
    assert not fp._queue["busy"] and fp._queue["visitors"] == 0
