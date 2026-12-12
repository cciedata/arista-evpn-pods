"""Offline tests for lab/day2/waves.py."""
from __future__ import annotations

import threading

import pytest

from lab.day2 import waves as waves_mod
from lab.day2.push import PushResult
from lab.day2.waves import run_waves


def make_push(statuses, seen):
    lock = threading.Lock()

    def push_one(node):
        with lock:
            seen.append(node)
        return PushResult(node, statuses.get(node, "pushed"))
    return push_one


def test_all_ok_in_order():
    seen = []
    rep = run_waves([["a"], ["b", "c"], ["d"]], make_push({"c": "no-change"}, seen), max_workers=2)
    assert rep.ok and rep.stopped_wave is None
    assert rep.wave_status == ["ok", "ok", "ok"]
    assert seen[0] == "a" and seen[-1] == "d" and sorted(seen[1:3]) == ["b", "c"]
    assert rep.node_status["c"] == "no-change"


@pytest.mark.parametrize("bad", ["failed", "rolled-back-pending", "refused"])
def test_stops_at_first_failing_wave(bad):
    seen = []
    rep = run_waves([["a"], ["b", "c"], ["d"], ["e"]], make_push({"b": bad}, seen), max_workers=1)
    assert rep.stopped_wave == 1 and not rep.ok
    assert rep.wave_status == ["ok", "failed", "not-started", "not-started"]
    assert rep.node_status == {"a": "pushed", "b": bad, "c": "not-started", "d": "not-started", "e": "not-started"}
    assert "d" not in seen and "e" not in seen
    assert "c" not in seen  # queued nodes of the failing wave are not started


def test_push_exception_is_failure():
    def push_one(node):
        if node == "b":
            raise RuntimeError("boom")
        return PushResult(node, "pushed")
    rep = run_waves([["a"], ["b"], ["c"]], push_one, max_workers=1)
    assert rep.node_status == {"a": "pushed", "b": "failed", "c": "not-started"}


def test_negative_control_stop_logic_removed(monkeypatch):
    """With the stop logic disabled the 'later waves not started' assertions must break."""
    seen = []
    monkeypatch.setattr(waves_mod, "OK_STATUSES", ("pushed", "no-change", "dry-run", "failed"))
    rep = run_waves([["a"], ["b"], ["c"]], make_push({"b": "failed"}, seen), max_workers=1)
    assert rep.stopped_wave is None and "c" in seen  # mutated run does not stop
    with pytest.raises(AssertionError):
        assert rep.node_status["c"] == "not-started"


def test_bad_max_workers():
    with pytest.raises(ValueError):
        run_waves([["a"]], lambda n: PushResult(n, "pushed"), max_workers=0)


def test_failing_wave_does_not_start_queued_nodes():
    import time
    started = []
    lock = threading.Lock()

    def push_one(node):
        with lock:
            started.append(node)
        if node == "n00":
            return PushResult(node, "failed")
        time.sleep(0.05)
        return PushResult(node, "pushed")
    wave = [f"n{i:02d}" for i in range(20)]
    rep = run_waves([wave, ["z"]], push_one, max_workers=2)
    assert len(started) <= 2
    assert rep.node_status["n00"] == "failed" and rep.node_status["n19"] == "not-started"
    assert rep.node_status["z"] == "not-started" and rep.stopped_wave == 0
