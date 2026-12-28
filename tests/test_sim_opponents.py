"""The Tactics Lab campaigns' store of ready-made opponents."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from webapp import sim_opponents as so  # noqa: E402


def _side(name, real=True):
    return {"name": name, "xi": [{"id": "gk", "player": {"player": "A"}}], "real_xi": real}


def test_built_once_and_survives_a_restart(tmp_path):
    calls = []
    build = lambda: calls.append(1) or _side("Inter")          # noqa: E731
    s = so.OpponentStore(tmp_path / "o.json")
    assert s.age("ucl|1") == float("inf")
    assert s.get("ucl|1", build) == s.get("ucl|1", build) == _side("Inter")
    again = so.OpponentStore(tmp_path / "o.json")
    assert again.get("ucl|1", build) == _side("Inter") and len(calls) == 1
    assert again.age("ucl|1") < 60


def test_a_bad_refresh_keeps_the_good_side(tmp_path):
    s = so.OpponentStore(tmp_path / "o.json")
    s.get("k", lambda: _side("old"))
    assert s.refresh("k", lambda: None)["name"] == "old"
    assert s.refresh("k", lambda: _side("guess", real=False))["name"] == "old"
    assert s.refresh("k", lambda: _side("new"))["name"] == "new"


def test_a_side_without_a_squad_is_not_asked_for_every_time(tmp_path):
    s, calls = so.OpponentStore(tmp_path / "o.json"), []
    for _ in range(3):
        assert s.get("k", lambda: calls.append(1)) is None
    assert len(calls) == 1 and s.age("k") == 0


def test_an_unreadable_file_is_ignored(tmp_path):
    (tmp_path / "o.json").write_text("{not json")
    assert so.OpponentStore(tmp_path / "o.json").get("k", lambda: _side("x"))["name"] == "x"
