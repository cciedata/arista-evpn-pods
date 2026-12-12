"""Timed-ping loss meter for the lab failure rows (lab/fullab/failover.py).

Minimal meter (agent (a)'s meter was not present at 20:30 EDT; the lead merges one). One continuous ping from a test
host container (docker exec): every reply line is stored as (local monotonic time, icmp seq). Stop = SIGINT to the
ping inside the container (pkill -INT), so ping prints its statistics line and the transmitted count is known.
Loss is counted from sequence numbers, not from timestamps (ping output through a pipe may be buffered):
  missing = transmitted - distinct replied seqs - (1 in-flight packet at the end, if the last seq has no reply)
  loss_ms = missing x interval (resolution: one interval)
  resumed = at most the one in-flight seq unanswered at the end, and the resume_s / interval seqs before it all answered
BusyBox ping numbers from 0, iputils from 1; both reply formats ('seq=' / 'icmp_seq=') are read, DUP! replies ignored.
"""
from __future__ import annotations

import re
import subprocess
import threading
import time

RE_REPLY = re.compile(r"bytes from .*?\b(?:icmp_)?seq=(\d+)")
RE_SENT = re.compile(r"(\d+) packets transmitted")


class Meter:
    def __init__(self, exec_argv: list[str], target: str, interval: float, popen=subprocess.Popen, run=subprocess.run,
                 clock=time.monotonic, sleep=time.sleep):
        self.exec_argv, self.target, self.interval = list(exec_argv), target, float(interval)
        self.argv = [*self.exec_argv, "ping", "-i", str(interval), target]
        self.kill_argv = [*self.exec_argv, "pkill", "-INT", "-f", f"ping -i {interval} {target}"]
        self._popen, self._run, self.clock, self.sleep = popen, run, clock, sleep
        self.replies: list[tuple[float, int]] = []
        self.transmitted: int | None = None
        self.first_seq: int | None = None
        self.t_start: float | None = None
        self.proc = self.thread = None

    def feed(self, line: str, t: float | None = None) -> None:
        if "DUP" in line:
            return
        m = RE_REPLY.search(line)
        if m:
            self.first_seq = 1 if "icmp_seq=" in line else 0     # iputils numbers from 1, BusyBox from 0
            self.replies.append((self.clock() if t is None else t, int(m.group(1))))
            return
        m = RE_SENT.search(line)
        if m:
            self.transmitted = int(m.group(1))

    def start(self) -> None:
        self.t_start = self.clock()
        self.proc = self._popen(self.argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            self.feed(line)

    def stop(self, grace: float = 0) -> dict:
        """Stop the ping (statistics line printed) and return {replies, transmitted, t_start, interval}."""
        self.sleep(grace)
        self._run(self.kill_argv, capture_output=True, text=True, timeout=30)
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
        if self.thread:
            self.thread.join(timeout=5)
        return {"replies": list(self.replies), "transmitted": self.transmitted, "t_start": self.t_start,
                "interval": self.interval, "first_seq": self.first_seq}


def summarize(rec: dict, t_event: float | None, resume_s: float) -> dict:
    """Loss summary of one meter run. t_event: the disruption time (baseline = the seqs sent in the first 90 % of the
    time before it, so a packet in flight at the event is not counted as baseline loss)."""
    iv, reps, sent = rec["interval"], rec["replies"], rec["transmitted"]
    got = {s for _, s in reps}
    out = {"interval_ms": round(iv * 1000), "transmitted": sent, "received": len(got)}
    if sent is None:
        return {**out, "ok": False, "why": "no ping statistics line (ping did not report packets transmitted)"}
    base = rec.get("first_seq") or 0
    seqs = range(base, base + sent)
    last = max(got) if got else base - 1
    tail = base + sent - 1 - last
    missing = sum(1 for s in seqs if s not in got) - (1 if tail >= 1 else 0)
    n_tail = max(1, int(round(resume_s / iv)))
    resumed = bool(got) and tail <= 1 and last - n_tail + 1 >= base and all(s in got for s in range(last - n_tail + 1, last + 1))
    times = sorted(t for t, _ in reps)
    gap = max((b - a for a, b in zip(times, times[1:])), default=None)
    out.update(ok=True, missing=max(missing, 0), loss_ms=round(max(missing, 0) * iv * 1000), resumed=resumed,
               unanswered_at_end=max(tail, 0), longest_gap_ms=None if gap is None else round(gap * 1000))
    if t_event is not None and rec.get("t_start") is not None:
        cut = base + int(0.9 * max(0.0, t_event - rec["t_start"]) / iv)
        out["baseline_received"] = sum(1 for s in got if s < cut)
        out["baseline_missing"] = sum(1 for s in range(base, cut) if s not in got)
    return out
