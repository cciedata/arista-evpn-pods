"""Wave runner: push groups of nodes in order, stop at the first failing wave."""
from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from lab.day2.push import PushResult

OK_STATUSES = ("pushed", "no-change", "dry-run")


@dataclass
class WaveReport:
    node_status: dict[str, str] = field(default_factory=dict)
    results: dict[str, PushResult] = field(default_factory=dict)
    wave_status: list[str] = field(default_factory=list)  # "ok" | "failed" | "not-started"
    stopped_wave: int | None = None  # index of the wave that failed

    @property
    def ok(self) -> bool:
        return self.stopped_wave is None


def _safe(push_one: Callable[[str], PushResult], node: str) -> PushResult:
    try:
        return push_one(node)
    except Exception as e:
        return PushResult(node, "failed", message=f"{type(e).__name__}: {e}")


def run_waves(waves: list[list[str]], push_one: Callable[[str], PushResult], max_workers: int) -> WaveReport:
    if max_workers < 1:
        raise ValueError("max_workers must be >= 1")
    rep = WaveReport()
    for i, wave in enumerate(waves):
        if rep.stopped_wave is not None:
            rep.wave_status.append("not-started")
            for n in wave:
                rep.node_status[n] = "not-started"
            continue
        stop = threading.Event()

        def work(node: str, stop: threading.Event = stop):
            if stop.is_set():  # a node in this wave already failed: do not start more pushes
                return None
            r = _safe(push_one, node)
            if r.status not in OK_STATUSES:
                stop.set()
            return r

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(work, wave))
        failed = False
        for n, r in zip(wave, results, strict=True):
            if r is None:
                rep.node_status[n] = "not-started"
                continue
            rep.results[n] = r
            rep.node_status[n] = r.status
            failed = failed or r.status not in OK_STATUSES
        rep.wave_status.append("failed" if failed else "ok")
        if failed:
            rep.stopped_wave = i
    return rep
