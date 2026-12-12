"""lab change-acceptance rows, Infrahub side (Infrahub side): change-acceptance tests CAC-1, CAC-2.

  python3 -m lab.fullab.cac cac1 --address URL --token-env VAR --base-branch main --run-id ID --out OUT [--lab cac_lab.yml]
  python3 -m lab.fullab.cac cac2 --address URL --token-env VAR --base-branch main --run-id ID --out OUT [--lab cac_lab.yml]
  python3 -m lab.fullab.cac cables --address URL --token-env VAR --base-branch main --out OUT     (cables.json for CAC-3)

The change (both rows, one change type): the description of one cabled interface; device = the first lab cEOS of
cac_lab.yml change.role (name order), interface = its first cabled interface in the model port order (Infrahub cables).

Affected devices (render only what a change can affect): a Jinja2 config transform is a function of its GraphQL query
data, so a lab cEOS can change only when its own config query (the transform of its artifact target group, run with
device=<name>) returns other data on the changed branch than on the base. Only those devices are rendered, on both sides.
The query data of every other lab cEOS is equal, which is the proof that its config does not change.

CAC-1  branch cac1-<run id>: the change; affected devices rendered on base and branch; report OUT/cac1/report.txt =
       only the devices whose render differs, with their unified line diffs. PASS: the changed device is in the report,
       its diff is exactly the one description line (- old, + new), every reported device has a non-empty diff, no
       other device has a query-data difference; branch deleted; the base branch still has the old value.
CAC-2  the change in branch cac2-<run id>, merged into the base branch (Infrahub merges into the default branch only);
       then branch cac2r-<run id> sets the recorded value back and is merged. Renders of the affected devices: base/
       (before), merged/ (after the merge), reverted/ (after the revert merge). PASS: merged/ differs from base/ on the
       changed device, the branch diff holds only that interface, reverted/ == base/ byte for byte, the query data of
       every lab cEOS on the base branch and the interface's attribute values are equal before and after.
       Branch diff: Infrahub computes it on request (DiffUpdate mutation); get_diff_summary returns [] while the
       branch has no computed DiffTree (infrahub-sdk 1.23.2), so DiffUpdate runs first and the summary is
       polled (cac_lab.yml cac2.diff_wait_s); still empty = FAIL. The base branch is read again at the end of every
       run, merged or not, so the 'equal before/after' lines are real reads (an earlier run printed empties as 0/72).
       A run that fails after the merge still merges the revert (finally). OUT/cac2.tgz feeds the lab job.
Output: SUMMARY: lines, CAUSE <row>: on a FAIL, RESULT <row>: PASS|FAIL; exit 0 only on PASS.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LAB = Path(__file__).with_name("cac_lab.yml")


def load_lab(path: Path = LAB) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- pure

def pick_change(inv: dict, ceos, role: str) -> tuple[str, str]:
    """(device, interface): first lab cEOS of `role` (name order) and its first cabled interface in model port order."""
    devs = {d["name"]: d for d in inv["devices"]}
    cand = sorted(n for n in ceos if devs.get(n, {}).get("role") == role)
    if not cand:
        raise ValueError(f"no lab cEOS with role {role!r} in Infrahub")
    dev = cand[0]
    cabled = {i for pair in inv["cables"] for d, i in pair if d == dev}
    order = inv["models"][devs[dev]["model"]]["interfaces"]
    ports = [p for p in order if p in cabled]
    if not ports:
        raise ValueError(f"{dev}: no cabled interface in its model port list")
    return dev, ports[0]


def config_queries(infrahub_yml: dict, root: Path) -> dict[str, str]:
    """{transform: GraphQL query text} of the Jinja2 transforms."""
    qfile = {q["name"]: q["file_path"] for q in infrahub_yml.get("queries") or []}
    return {t["name"]: (root / qfile[t["query"]]).read_text() for t in infrahub_yml.get("jinja2_transforms") or []}


def canon(data) -> str:
    """Query data in a form that does not depend on edge order (edges sorted by their canonical text)."""
    def norm(x):
        if isinstance(x, dict):
            return {k: (sorted((norm(e) for e in v), key=lambda e: json.dumps(e, sort_keys=True))
                        if k == "edges" and isinstance(v, list) else norm(v)) for k, v in x.items()}
        if isinstance(x, list):
            return [norm(e) for e in x]
        return x
    return json.dumps(norm(data), sort_keys=True)


def data_changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Devices whose canonical query data differs (a device missing on one side counts as changed)."""
    return sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))


def line_diff(a: str, b: str, name: str) -> list[str]:
    return list(difflib.unified_diff(a.splitlines(), b.splitlines(), f"{name} base", f"{name} change", lineterm="", n=1))


def diff_report(base: dict[str, str], new: dict[str, str]) -> dict[str, list[str]]:
    """{device: unified diff lines} for the devices whose render differs; a device rendered on one side only raises."""
    if set(base) != set(new):
        raise ValueError(f"rendered on one side only: {sorted(set(base) ^ set(new))}")
    return {n: line_diff(base[n], new[n], n) for n in sorted(base) if base[n] != new[n]}


def changed_lines(diff: list[str]) -> tuple[list[str], list[str]]:
    rm = [ln[1:] for ln in diff if ln.startswith("-") and not ln.startswith("---")]
    add = [ln[1:] for ln in diff if ln.startswith("+") and not ln.startswith("+++")]
    return rm, add


def one_description_change(diff: list[str], old: str | None, new: str) -> bool:
    """The diff is exactly `description old` -> `description new` (one line each, same indent)."""
    rm, add = changed_lines(diff)
    return (len(rm) == 1 and len(add) == 1 and add[0].strip() == f"description {new}"
            and rm[0].strip() == (f"description {old}" if old else rm[0].strip())
            and rm[0][: len(rm[0]) - len(rm[0].lstrip())] == add[0][: len(add[0]) - len(add[0].lstrip())])


def cac1_verdict(dev: str, old, new: str, report: dict, data_diff: list[str], rendered: list[str],
                 base_after: str | None, cleanup: dict) -> tuple[list[str], bool, str]:
    """(lines, ok, cause) of CAC-1 from its parts."""
    causes = []
    if dev not in report:
        causes.append(f"changed device {dev} not in the report")
    elif not one_description_change(report[dev], old, new):
        causes.append(f"{dev} diff is not the one description line: {report[dev][2:8]}")
    if [n for n, d in report.items() if not d]:
        causes.append("empty diff in the report")
    extra = sorted(set(report) - set(data_diff))
    if extra:
        causes.append(f"reported without a query-data change: {extra[:5]}")
    if sorted(rendered) != sorted(data_diff):
        causes.append(f"rendered {sorted(rendered)[:6]} != query-data changed {data_diff[:6]}")
    if base_after != old:
        causes.append(f"base branch value after the run {base_after!r} != {old!r}")
    if cleanup.get("branch") != "deleted":
        causes.append(f"branch not deleted: {cleanup.get('branch')}")
    ok = not causes
    lines = [f"SUMMARY: CAC-1 change {dev} description {old!r} -> {new!r}; query data changed on {len(data_diff)} lab "
             f"cEOS {data_diff[:6]}; rendered {len(rendered)} (x2)",
             f"SUMMARY: CAC-1 report: {len(report)} device(s) {sorted(report)[:8]}, "
             f"{sum(len(changed_lines(d)[0]) + len(changed_lines(d)[1]) for d in report.values())} changed line(s)",
             f"SUMMARY: CAC-1 cleanup {cleanup}; base value kept: {base_after == old}"]
    return lines, ok, "; ".join(causes)


def cac2_verdict(dev: str, base: dict, merged: dict, reverted: dict, diff_nodes, iface_id: str, data_before: dict,
                 data_after: dict, attrs_before: dict, attrs_after: dict, merged_in: bool = True,
                 reverted_in: bool = True) -> tuple[list[str], bool, str]:
    """data_after / attrs_after: the base branch read at the end of the run (merged or not); empty = not read."""
    causes = []
    if not merged_in:
        causes.append("change not merged")
    elif not reverted_in:
        causes.append("revert not merged")
    if not data_after or not attrs_after:
        causes.append("base branch not read at the end of the run")
    if set(base) != set(merged) or set(base) != set(reverted):
        causes.append(f"render sets differ: base {len(base)} merged {len(merged)} reverted {len(reverted)}")
    if base.get(dev) is None or base.get(dev) == merged.get(dev):
        causes.append(f"merged render of {dev} does not differ from the base")
    not_back = sorted(n for n in base if reverted.get(n) != base[n])
    if not_back:
        causes.append(f"reverted render != baseline on {not_back[:6]}")
    if diff_nodes is None:
        causes.append("branch diff not read (SDK without get_diff_summary): the change is not judged, no PASS")
    elif sorted(set(diff_nodes)) != [iface_id]:
        causes.append(f"branch diff nodes {sorted(set(diff_nodes))[:4]} != the interface {iface_id}")
    dd = data_changed(data_before, data_after) if data_after else sorted(data_before)
    if dd:
        causes.append(f"base-branch query data not back on {dd[:6]}")
    ad = sorted(k for k in set(attrs_before) | set(attrs_after) if attrs_before.get(k) != attrs_after.get(k))
    if ad:
        causes.append(f"interface attributes not back: {ad[:6]}")
    ok = not causes
    renders = (f"merged differs on {sorted(n for n in merged if merged[n] != base.get(n))[:6]}; reverted == baseline "
               f"byte-equal on {len(base) - len(not_back)}/{len(base)}" if merged_in and reverted_in else
               f"renders not compared (merged {merged_in}, revert merged {reverted_in})")
    lines = [f"SUMMARY: CAC-2 {dev}: {renders}",
             f"SUMMARY: CAC-2 base branch at the end of the run: query data equal to the start on "
             f"{len(data_before) - len(dd) if data_after else 'not read'}/{len(data_before)} lab cEOS; interface attributes "
             f"equal: {not ad if attrs_after else 'not read'}; branch diff nodes "
             f"{'not read' if diff_nodes is None else len(set(diff_nodes))}"]
    return lines, ok, "; ".join(causes)


def diff_node_ids(summary) -> list[str] | None:
    """Ids of the changed nodes of a get_diff_summary reply (NodeDiff dicts: id, action; infrahub-sdk 1.23.2): nodes
    with action 'unchanged' (parents shown for context) are left out; None when not readable. [] = no diff computed or
    an empty diff (the SDK returns [] when the branch has no DiffTree)."""
    if not isinstance(summary, list):
        return None
    out = []
    for e in summary:
        if str((e or {}).get("action") or "").lower() == "unchanged":
            continue
        i = (e or {}).get("id") or (e or {}).get("node_uuid") or (e or {}).get("uuid")
        if not i:
            return None
        out.append(i)
    return out


# ---------------------------------------------------------------- live (infrahub-sdk, infrahubctl)

class Live:
    def __init__(self, a, lab: dict):
        from infrahub_sdk import Config, InfrahubClientSync
        from lab.fullab import bringup as U
        token = os.environ.get(a.token_env)
        if not token:
            raise ValueError(f"environment variable {a.token_env} is not set")
        self.c = InfrahubClientSync(address=a.address, config=Config(api_token=token))
        self.a, self.lab, self.U = a, lab, U
        self.ihy = yaml.safe_load((ROOT / ".infrahub.yml").read_text())
        self.inv = U.fetch(a.address, token, a.base_branch, U.load_lab())
        self.sel = U.select_checked(self.inv, U.load_lab())
        self.targets = U.render_targets(self.inv, self.sel, self.ihy)     # {device: transform}
        self.queries = config_queries(self.ihy, ROOT)

    def data(self, branch: str) -> dict[str, str]:
        return {n: canon(self.c.execute_graphql(query=self.queries[tr], variables={"device": n}, branch_name=branch))
                for n, tr in sorted(self.targets.items())}

    def iface(self, branch: str, dev: str, name: str):
        r = self.c.filters(kind="InterfacePhysical", branch=branch, device__name__value=dev, name__value=name)
        if len(r) != 1:
            raise ValueError(f"{dev} {name}: {len(r)} InterfacePhysical on {branch}")
        return r[0]

    def attrs(self, branch: str, dev: str, name: str) -> dict:
        n = self.iface(branch, dev, name)
        return {k: getattr(getattr(n, k, None), "value", None) for k in n._schema.attribute_names}

    def set_desc(self, branch: str, dev: str, name: str, value) -> str:
        n = self.iface(branch, dev, name)
        n.description.value = value
        n.save()
        return n.id

    DIFF_UPDATE = "mutation cac_diff($b: String!) { DiffUpdate(data: {branch: $b}) { __typename } }"

    def branch_diff(self, branch: str, wait_s: float, poll_s: float, sleep=time.sleep, now=time.monotonic):
        """Changed node ids of the branch diff: DiffUpdate (Infrahub computes the diff on request), then the summary
        polled until it is not empty or wait_s passes. [] after the wait = FAIL by the caller. None = SDK without it,
        also a FAIL by the caller (no PASS without the diff)."""
        if not hasattr(self.c, "get_diff_summary"):
            return None
        self.c.execute_graphql(query=self.DIFF_UPDATE, variables={"b": branch}, branch_name=branch)
        end = now() + wait_s
        while True:
            ids = diff_node_ids(self.c.get_diff_summary(branch=branch))
            if ids or now() >= end:
                return ids
            sleep(poll_s)

    def render(self, devs, branch: str, d: Path, out: Path) -> list[str]:
        from lab.fullab.ops_infrahub import _render
        return _render({n: self.targets[n] for n in devs}, branch, d, out, ROOT)


def _configs(d: Path) -> dict[str, str]:
    return {p.stem: p.read_text() for p in sorted(Path(d).glob("*.cfg"))}


def run_cac1(a, lab: dict, live=None) -> int:
    L = live or Live(a, lab)
    out = a.out / "cac1"
    out.mkdir(parents=True, exist_ok=True)
    dev, ifn = pick_change(L.inv, L.sel["ceos"], lab["change"]["role"])
    new = lab["change"]["text"].format(run_id=a.run_id)
    branch = f"{lab['cac1']['branch_prefix']}-{a.run_id}"
    old = L.attrs(a.base_branch, dev, ifn).get("description")
    rec: dict = {"device": dev, "interface": ifn, "old": old, "new": new, "branch": branch}
    report, data_diff, rendered, cause, base_after, clean = {}, [], [], "", None, {}
    try:
        before = L.data(a.base_branch)
        L.c.branch.create(branch_name=branch, sync_with_git=False, wait_until_completion=True)
        L.set_desc(branch, dev, ifn, new)
        data_diff = data_changed(before, L.data(branch))
        rendered = list(data_diff)
        bad = L.render(rendered, a.base_branch, out / "base", out) + L.render(rendered, branch, out / "change", out)
        if bad:
            raise ValueError(f"render failed: {bad[:5]}")
        report = diff_report(_configs(out / "base"), _configs(out / "change"))
    except Exception as e:  # noqa: BLE001 - recorded; cleanup below still runs
        cause = f"{type(e).__name__}: {e}"[:400]
    try:
        L.c.branch.delete(branch)
        clean["branch"] = "deleted"
    except Exception as e:  # noqa: BLE001
        clean["branch"] = f"{type(e).__name__}: {e}"[:200]
    try:
        base_after = L.attrs(a.base_branch, dev, ifn).get("description")
    except Exception as e:  # noqa: BLE001
        base_after = f"error {e}"[:200]
    (out / "report.txt").write_text("".join(f"== {n} ({L.targets[n]})\n" + "\n".join(d) + "\n" for n, d in report.items()))
    lines, ok, why = cac1_verdict(dev, old, new, report, data_diff, rendered, base_after, clean)
    ok = ok and not cause
    rec.update(report=report, data_diff=data_diff, cleanup=clean, error=cause)
    (out / "cac1.json").write_text(json.dumps(rec, indent=1, default=str))
    print("\n".join(lines))
    if not ok:
        print(f"CAUSE CAC-1: {cause or why}"[:400])
    print(f"RESULT CAC-1: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def _merge(L, branch: str, base: str, dev: str, ifn: str, want, lab: dict) -> None:
    L.c.branch.merge(branch_name=branch)
    end = time.monotonic() + lab["cac2"]["merge_wait_s"]
    while L.attrs(base, dev, ifn).get("description") != want:
        if time.monotonic() > end:
            raise ValueError(f"{base}: {dev} {ifn} description not {want!r} {lab['cac2']['merge_wait_s']} s after merging {branch}")
        time.sleep(lab["cac2"]["merge_poll_s"])


def run_cac2(a, lab: dict, live=None) -> int:
    L = live or Live(a, lab)
    out = a.out / "cac2"
    out.mkdir(parents=True, exist_ok=True)
    dev, ifn = pick_change(L.inv, L.sel["ceos"], lab["change"]["role"])
    new = lab["change"]["text"].format(run_id=a.run_id)
    br, rbr, base_b = (f"{lab['cac2']['branch_prefix']}-{a.run_id}", f"{lab['cac2']['revert_prefix']}-{a.run_id}",
                       a.base_branch)
    attrs0 = L.attrs(base_b, dev, ifn)
    old = attrs0.get("description")
    rec: dict = {"device": dev, "interface": ifn, "old": old, "new": new, "branches": [br, rbr], "base_branch": base_b}
    merged_in, reverted_in, cause, affected, diff_nodes, iface_id = False, False, "", [], None, ""
    data0: dict = {}
    data1: dict = {}
    attrs1: dict = {}
    created: list[str] = []
    try:
        data0 = L.data(base_b)
        L.c.branch.create(branch_name=br, sync_with_git=False, wait_until_completion=True)
        created.append(br)
        iface_id = L.set_desc(br, dev, ifn, new)
        affected = data_changed(data0, L.data(br))
        if dev not in affected:
            raise ValueError(f"{dev} query data unchanged by the change")
        if L.render(affected, base_b, out / "base", out):
            raise ValueError("baseline render failed")
        C2 = lab["cac2"]
        diff_nodes = L.branch_diff(br, C2["diff_wait_s"], C2["diff_poll_s"])
        if diff_nodes is None:
            raise ValueError(f"branch {br} diff not read (SDK without get_diff_summary): CAC-2 cannot be judged")
        if diff_nodes == []:
            raise ValueError(f"branch {br} diff empty {C2['diff_wait_s']} s after DiffUpdate")
        if sorted(set(diff_nodes)) != [iface_id]:
            raise ValueError(f"branch {br} changes more than the interface: {sorted(set(diff_nodes))[:4]}")
        _merge(L, br, base_b, dev, ifn, new, lab)
        merged_in = True
        if L.render(affected, base_b, out / "merged", out):
            raise ValueError("merged render failed")
    except Exception as e:  # noqa: BLE001 - recorded; the revert below still runs
        cause = f"{type(e).__name__}: {e}"[:400]
    if merged_in:
        try:
            L.c.branch.create(branch_name=rbr, sync_with_git=False, wait_until_completion=True)
            created.append(rbr)
            L.set_desc(rbr, dev, ifn, old)
            _merge(L, rbr, base_b, dev, ifn, old, lab)
            reverted_in = True
            if L.render(affected, base_b, out / "reverted", out):
                raise ValueError("reverted render failed")
        except Exception as e:  # noqa: BLE001
            cause = (cause + "; " if cause else "") + f"revert: {type(e).__name__}: {e}"[:300]
    try:                               # the base branch at the end of every run (merged or not): real reads
        data1, attrs1 = L.data(base_b), L.attrs(base_b, dev, ifn)
    except Exception as e:  # noqa: BLE001
        cause = (cause + "; " if cause else "") + f"end read: {type(e).__name__}: {e}"[:200]
    clean = {b: "not created" for b in (br, rbr) if b not in created}
    for b in created:
        try:
            L.c.branch.delete(b)
            clean[b] = "deleted"
        except Exception as e:  # noqa: BLE001
            clean[b] = f"{type(e).__name__}: {e}"[:120]
    info = {"device": dev, "interface": ifn, "affected": affected, "run_id": a.run_id, "old": old, "new": new,
            "merged": merged_in, "reverted": reverted_in}
    (out / "info.json").write_text(json.dumps(info, indent=1))
    lines, ok, why = cac2_verdict(dev, _configs(out / "base"), _configs(out / "merged"), _configs(out / "reverted"),
                                  diff_nodes, iface_id, data0, data1, attrs0, attrs1, merged_in, reverted_in)
    ok = ok and not cause and merged_in and reverted_in
    rec.update(info=info, cleanup=clean, error=cause, diff_nodes=diff_nodes)
    (out / "cac2.json").write_text(json.dumps(rec, indent=1, default=str))
    print(f"SUMMARY: CAC-2 change {dev} {ifn} description {old!r} -> {new!r}; affected {affected[:6]}; merged {merged_in}, "
          f"revert merged {reverted_in}; branches {clean}")
    print("\n".join(lines))
    if not ok:
        print(f"CAUSE CAC-2: {cause or why}"[:400])
    print(f"RESULT CAC-2 infrahub: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def run_cables(a) -> int:
    from lab.fullab import bringup as U
    token = os.environ.get(a.token_env) or ""
    inv = U.fetch(a.address, token, a.base_branch, U.load_lab())
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "cables.json").write_text(json.dumps({"branch": a.base_branch, "cables": sorted(inv["cables"])}, indent=0))
    print(f"SUMMARY: cables.json {len(inv['cables'])} Infrahub cables (branch {a.base_branch})")
    print("RESULT cables: PASS")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("row", choices=["cac1", "cac2", "cables"])
    ap.add_argument("--address", required=True)
    ap.add_argument("--token-env", required=True)
    ap.add_argument("--base-branch", required=True)
    ap.add_argument("--run-id", default="x")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--lab", type=Path, default=LAB)
    a = ap.parse_args(argv)
    tag = {"cac1": "CAC-1", "cac2": "CAC-2 infrahub", "cables": "cables"}[a.row]
    if not re.fullmatch(r"[a-z0-9-]{1,30}", a.run_id):
        print(f"RESULT {tag}: FAIL (run id: lower case, digits, dashes)")
        return 2
    try:
        if a.row == "cables":
            return run_cables(a)
        lab = load_lab(a.lab)
        return run_cac1(a, lab) if a.row == "cac1" else run_cac2(a, lab)
    except (ValueError, KeyError, OSError) as e:
        print(f"ERROR {type(e).__name__}: {e}"[:600], file=sys.stderr)
        print(f"CAUSE {tag}: {type(e).__name__}: {e}"[:300])
        print(f"RESULT {tag}: FAIL")
        return 2


if __name__ == "__main__":
    sys.exit(main())
