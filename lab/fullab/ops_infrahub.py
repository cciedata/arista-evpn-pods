"""lab OPS-3, Infrahub side: a new tenant VLAN/subnet in an Infrahub branch -> generator -> renders of the affected
devices only; then the delete -> generator -> renders again. Runs on the Infrahub host
(the lab set).

  python3 -m lab.fullab.ops_infrahub run --address URL --token-env VAR --base-branch main --run-id ID --out OUT [--lab ops_lab.yml]

Steps (each recorded in OUT/ops3-infrahub.json):
  1  branch <branch_prefix>-<run id> from the base branch.
  2  two CoreNumberPool resource pools on FabricSegmentTemplate.vlan_id and .subnet_index. Their ranges are derived
     from Infrahub, never typed: VLAN from (highest template VLAN + 1) to the lowest FabricDesign bound above it
     (stretch_vlan_first - 1, l2_vni_pod_stride - 1, vlan_id_max); subnet index from (highest template index + 1) to the
     lowest FabricDesign *_subnet_index / *_subnet_index_first above it - 1, within the pod block
     (2^(segment_prefix_length - pod_block_prefix_length) - 1).
  3  a FabricSegmentTemplate (VRF = the VRF of the template with the lowest subnet index) whose vlan_id and subnet_index
     come from the pools (from_pool); the allocated values are read back.
  4  the pod_site generator on every non-border pod (the pods that copy the template set), in the branch.
  5  renders of the affected devices only: devices of those pods whose config transform's query reads pod segments
     (affected_transforms) -> OUT/add/<device>.cfg; the same devices before the change -> OUT/pre/<device>.cfg.
  6  delete the template, generator again, renders -> OUT/del/<device>.cfg; Infrahub check: no FabricSegment with the
     test VLAN and no prefix with the template name are left in the branch.
  7  cleanup: pools deleted, branch deleted; the base branch has no template of that name. Every write (pools,
     template, generator output) is in the branch; nothing is written to the base branch.
OUT/info.json: {vlan, subnet_index, vrf, template, pods, devices, branch}. Exit 0 only when every step passed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LAB = Path(__file__).with_name("ops_lab.yml")
BORDER_CLASS = "border"


# ---------------------------------------------------------------- pure

def pool_ranges(design: dict, templates: list[dict]) -> dict[str, tuple[int, int]]:
    """{'vlan_id': (lo, hi), 'subnet_index': (lo, hi)} from the FabricDesign values and the existing templates."""
    vl = [int(t["vlan_id"]) for t in templates if t.get("vlan_id") is not None]
    si = [int(t["subnet_index"]) for t in templates if t.get("subnet_index") is not None]
    if not vl or not si:
        raise ValueError("no segment template with a VLAN and a subnet index in Infrahub")
    for k in ("stretch_vlan_first", "l2_vni_pod_stride", "vlan_id_max", "segment_prefix_length", "pod_block_prefix_length"):
        if design.get(k) is None:
            raise ValueError(f"FabricDesign.{k} missing")
    vlo = max(vl) + 1
    vbounds = [design["vlan_id_max"], design["l2_vni_pod_stride"] - 1] + \
              [design["stretch_vlan_first"] - 1] * (design["stretch_vlan_first"] > vlo)
    vhi = min(vbounds)
    slo = max(si) + 1
    top = 2 ** (int(design["segment_prefix_length"]) - int(design["pod_block_prefix_length"])) - 1
    taken = [int(v) for k, v in design.items() if re.search(r"_subnet_index(_first)?$", k) and isinstance(v, int)
             and not k.startswith("v6_") and v >= slo]
    shi = min([top] + [v - 1 for v in taken])
    if vlo > vhi or slo > shi:
        raise ValueError(f"no free range: vlan {vlo}..{vhi}, subnet index {slo}..{shi}")
    return {"vlan_id": (vlo, vhi), "subnet_index": (slo, shi)}


def test_vrf(templates: list[dict]) -> str:
    t = min((t for t in templates if t.get("subnet_index") is not None), key=lambda t: int(t["subnet_index"]))
    if not t.get("vrf"):
        raise ValueError(f"template {t.get('name')} has no VRF")
    return t["vrf"]


def _reads_pod_segments(gql: str) -> bool:
    """True when the query reads segments of a pod, or FabricSegment without a stretched-only filter."""
    if re.search(r"\bsegments\s*[({]", gql):
        return True
    for m in re.finditer(r"\bFabricSegment\b\s*(\(([^)]*)\))?", gql):
        if not re.search(r"stretched__value\s*:\s*true", m.group(2) or ""):
            return True
    return False


def affected_transforms(infrahub_yml: dict, root: Path) -> set[str]:
    """Jinja2 transforms whose query reads non-stretched segments: the configs a new pod segment can change."""
    qfile = {q["name"]: q["file_path"] for q in infrahub_yml.get("queries") or []}
    out = set()
    for t in infrahub_yml.get("jinja2_transforms") or []:
        text = (root / qfile[t["query"]]).read_text()
        if _reads_pod_segments(re.sub(r"(?m)#.*$", "", text)):
            out.add(t["name"])
    return out


def affected_devices(inv: dict, infrahub_yml: dict, transforms: set[str], pods) -> dict[str, str]:
    """{device: transform} of the devices in `pods` whose config artifact uses an affected transform."""
    by_group = {a["targets"]: a.get("transformation", a["name"]) for a in infrahub_yml.get("artifact_definitions") or []}
    out = {}
    for d in inv["devices"]:
        if d["pod"] not in pods:
            continue
        hits = sorted({by_group[g] for g in d["groups"] if g in by_group})
        if len(hits) == 1 and hits[0] in transforms:
            out[d["name"]] = hits[0]
    return out


def changed_pods(inv: dict) -> list[str]:
    return sorted({d["pod"] for d in inv["devices"] if d["pod"] and d.get("pod_class") != BORDER_CLASS})


# ---------------------------------------------------------------- live (infrahub-sdk, infrahubctl)

def _v(node, attr):
    a = getattr(node, attr, None)
    return getattr(a, "value", None)


def _templates(c, branch) -> list[dict]:
    out = []
    for t in c.all(kind="FabricSegmentTemplate", branch=branch, prefetch_relationships=True):
        vrf = t.vrf.peer.name.value if getattr(t.vrf, "id", None) else None
        out.append({"id": t.id, "name": _v(t, "name"), "vlan_id": _v(t, "vlan_id"), "subnet_index": _v(t, "subnet_index"),
                    "vrf": vrf, "vrf_id": getattr(t.vrf, "id", None)})
    return out


def _design(c, branch) -> dict:
    s = c.schema.get(kind="FabricDesign", branch=branch)
    ds = c.all(kind="FabricDesign", branch=branch)
    if len(ds) != 1:
        raise ValueError(f"want one FabricDesign, Infrahub has {len(ds)}")
    return {a: _v(ds[0], a) for a in s.attribute_names}


def _ctl(args: list[str], log: Path, root: Path) -> int:
    with open(log, "a") as f:
        f.write(f"$ infrahubctl {' '.join(args)}\n")
        f.flush()
        return subprocess.run(["infrahubctl", *args], cwd=root, stdout=f, stderr=subprocess.STDOUT).returncode


def _generate(pods, branch, out: Path, root: Path, tag: str) -> list[str]:
    return [p for p in pods if _ctl(["generator", "pod_site", f"pod={p}", "--branch", branch, "--path", str(root)],
                                    out / f"generator-{tag}.log", root) != 0]


def _render(devs: dict, branch, d: Path, out: Path, root: Path) -> list[str]:
    d.mkdir(parents=True, exist_ok=True)
    return [n for n, tr in sorted(devs.items())
            if _ctl(["render", tr, f"device={n}", "--branch", branch, "--out", str(d / f"{n}.cfg")],
                    out / f"render-{d.name}.log", root) != 0]


def run(a) -> int:
    from infrahub_sdk import Config, InfrahubClientSync
    from lab.fullab import bringup as U
    lab = yaml.safe_load(Path(a.lab).read_text())["ops3"]
    token = os.environ.get(a.token_env)
    if not token:
        raise ValueError(f"environment variable {a.token_env} is not set")
    c = InfrahubClientSync(address=a.address, config=Config(api_token=token))
    out, root = a.out, ROOT
    out.mkdir(parents=True, exist_ok=True)
    ihy = yaml.safe_load((root / ".infrahub.yml").read_text())
    rec: dict = {"steps": {}}
    st = rec["steps"]
    branch = f"{lab['branch_prefix']}-{a.run_id}"
    pools, ok = [], False
    try:
        inv = U.fetch(a.address, token, a.base_branch, U.load_lab())
        pods = changed_pods({"devices": [d for d in inv["devices"] if d["name"] in U.select(inv, U.load_lab())["ceos"]]})
        devs = affected_devices(inv, ihy, affected_transforms(ihy, root), pods)
        st["1_affected"] = {"pods": pods, "devices": sorted(devs)}
        print(f"SUMMARY: OPS-3 Infrahub: pods {pods}; affected devices {len(devs)} (transforms {sorted(set(devs.values()))})")
        if not devs:
            raise ValueError("no affected device")
        c.branch.create(branch_name=branch, sync_with_git=False, wait_until_completion=True)
        st["1_branch"] = branch
        design, tpls = _design(c, branch), _templates(c, branch)
        rng = pool_ranges(design, tpls)
        vrf = test_vrf(tpls)
        vrf_id = next(t["vrf_id"] for t in tpls if t["vrf"] == vrf)
        for attr, (lo, hi) in rng.items():
            p = c.create(kind="CoreNumberPool", branch=branch, name=f"{lab['pool_prefix']}-{a.run_id}-{attr.replace('_', '-')}",
                         node="FabricSegmentTemplate", node_attribute=attr, start_range=lo, end_range=hi)
            p.save()
            pools.append(p)
        st["2_pools"] = {k: list(v) for k, v in rng.items()}
        name = f"OPS3-{a.run_id}".upper()
        _render(devs, branch, out / "pre", out, root)
        t = c.create(kind="FabricSegmentTemplate", branch=branch, name=name, description=lab["template_description"],
                     vlan_id={"from_pool": {"id": pools[0].id}}, subnet_index={"from_pool": {"id": pools[1].id}}, vrf=vrf_id)
        t.save()
        t = c.get(kind="FabricSegmentTemplate", id=t.id, branch=branch)
        info = {"vlan": int(t.vlan_id.value), "subnet_index": int(t.subnet_index.value), "vrf": vrf, "template": name,
                "pods": pods, "devices": sorted(devs), "branch": branch, "base_branch": a.base_branch}
        st["3_template"] = info
        print(f"SUMMARY: OPS-3 Infrahub: template {name} VLAN {info['vlan']} subnet index {info['subnet_index']} VRF {vrf} "
              f"from pools {rng}")
        gf = _generate(pods, branch, out, root, "add")
        rf = _render(devs, branch, out / "add", out, root)
        segs = [s for s in c.filters(kind="FabricSegment", branch=branch, vlan_id__value=info["vlan"])]
        st["4_add"] = {"generator_failed": gf, "render_failed": rf, "segments": len(segs)}
        print(f"SUMMARY: OPS-3 Infrahub add: generator failed {gf}, render failed {rf}, segments with VLAN {info['vlan']}: {len(segs)}")
        c.get(kind="FabricSegmentTemplate", id=t.id, branch=branch).delete()
        gf2 = _generate(pods, branch, out, root, "del")
        rf2 = _render(devs, branch, out / "del", out, root)
        left = c.filters(kind="FabricSegment", branch=branch, vlan_id__value=info["vlan"])
        lp = [p for p in c.filters(kind="IpamPrefix", branch=branch) if name in (_v(p, "description") or "")]
        st["5_delete"] = {"generator_failed": gf2, "render_failed": rf2, "segments_left": len(left), "prefixes_left": len(lp)}
        print(f"SUMMARY: OPS-3 Infrahub delete: generator failed {gf2}, render failed {rf2}, segments left {len(left)}, "
              f"prefixes left {len(lp)}")
        (out / "info.json").write_text(json.dumps(info, indent=1))
        ok = (not gf and not rf and len(segs) == len(pods) and not gf2 and not rf2 and not left and not lp)
    except Exception as e:  # noqa: BLE001 - recorded, cleanup below still runs
        st["error"] = f"{type(e).__name__}: {e}"[:600]
        print(f"SUMMARY: OPS-3 Infrahub error: {st['error'][:300]}")
    clean = {}
    for p in pools:
        try:
            p.delete()
            clean[p.name.value] = "deleted"
        except Exception as e:  # noqa: BLE001
            clean[p.name.value] = f"{type(e).__name__}: {e}"[:200]
    try:
        c.branch.delete(branch)
        clean["branch"] = "deleted"
    except Exception as e:  # noqa: BLE001
        clean["branch"] = f"{type(e).__name__}: {e}"[:200]
    try:
        clean["base_has_template"] = bool(c.filters(kind="FabricSegmentTemplate", branch=a.base_branch,
                                                    name__value=f"OPS3-{a.run_id}".upper()))
    except Exception as e:  # noqa: BLE001
        clean["base_has_template"] = f"{type(e).__name__}: {e}"[:200]
    st["6_cleanup"] = clean
    clean_ok = all(v == "deleted" for k, v in clean.items() if k != "base_has_template") and clean["base_has_template"] is False
    print(f"SUMMARY: OPS-3 Infrahub cleanup: {clean}")
    (out / "ops3-infrahub.json").write_text(json.dumps(rec, indent=1, default=str))
    good = ok and clean_ok
    print(f"RESULT OPS-3 infrahub: {'PASS' if good else 'FAIL'}")
    return 0 if good else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["run"])
    ap.add_argument("--address", required=True)
    ap.add_argument("--token-env", required=True)
    ap.add_argument("--base-branch", required=True)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--lab", type=Path, default=LAB)
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9-]{1,30}", a.run_id):
        print("RESULT OPS-3 infrahub: FAIL (run id: lower case, digits, dashes)")
        return 2
    try:
        return run(a)
    except (ValueError, KeyError, OSError) as e:
        print(f"ERROR {type(e).__name__}: {e}"[:600], file=sys.stderr)
        print("RESULT OPS-3 infrahub: FAIL")
        return 2


if __name__ == "__main__":
    sys.exit(main())
