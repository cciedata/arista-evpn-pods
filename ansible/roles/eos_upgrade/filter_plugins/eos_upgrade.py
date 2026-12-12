"""Filters of the EOS upgrade role (ansible/eos-upgrade.yml). Pure functions: tests import this file
without ansible. Image check per the Arista EOS manual (Standard Upgrades and Downgrades: verify the image on flash
against the published checksum before `boot system`); SHA-512 through `verify /sha512 flash:<image>`."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path


HEX512 = re.compile(r"\b[0-9a-fA-F]{128}\b")
IMAGE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.swi$")


def sha512_from_verify(text) -> str | None:
    """The one SHA-512 digest in `verify /sha512 flash:<image>` output, lower case; None for none or more than one."""
    found = {h.lower() for h in HEX512.findall(str(text or ""))}
    return found.pop() if len(found) == 1 else None


def on_target(version, target) -> bool:
    """`show version` version equals the target os_version exactly (an engineering build is not the target)."""
    return str(version or "").strip() == str(target or "").strip() != ""


def image_problems(image, sha512, verify_text, version, target_version) -> list[str]:
    """Why the image check fails; [] = image on flash with the design checksum, design values usable."""
    bad = []
    if not image or not IMAGE_NAME.match(str(image)):
        bad.append(f"design image name missing or not a plain .swi file name: {image!r}")
    if not sha512 or not re.fullmatch(r"[0-9a-fA-F]{128}", str(sha512)):
        bad.append("design image SHA-512 missing or not 128 hex digits")
    if not str(target_version or "").strip():
        bad.append("target os_version missing")
    if bad:
        return bad
    got = sha512_from_verify(verify_text)
    if got is None:
        bad.append(f"image {image} not on flash or verify unreadable: {str(verify_text or '').strip()[:160]}")
    elif got != str(sha512).lower():
        bad.append(f"image {image} checksum {got[:16]}... does not match the design SHA-512 {str(sha512).lower()[:16]}...")
    return bad


def boot_problems(boot_config, image) -> list[str]:
    """`show boot-config` (JSON softwareImage) must name flash:<image> (with or without the slash)."""
    got = str((boot_config or {}).get("softwareImage") or "")
    if got.replace("flash:/", "flash:") != f"flash:{image}":
        return [f"boot-config software image is {got or 'unset'!r}, not flash:{image}"]
    return []


def _peers(doc) -> dict:
    """{vrf/peer: (peerState, prefixReceived)} from a BGP summary reply (vrfs -> <vrf> -> peers); ValueError if the
    reply has no vrfs mapping."""
    if not isinstance(doc, dict) or not isinstance(doc.get("vrfs"), dict):
        raise ValueError("reply has no 'vrfs' mapping")
    out = {}
    for vrf, v in doc["vrfs"].items():
        for ip, p in ((v or {}).get("peers") or {}).items():
            out[f"{vrf}/{ip}"] = (p.get("peerState") or p.get("state"), p.get("prefixReceived"))
    return out


def bgp_problems(pre_docs, post_docs) -> list[str]:
    """Every session after the upgrade is Established and every session seen before is still there.
    pre_docs / post_docs: the same list of summary replies (IPv4, IPv6, EVPN) before and after."""
    pre_docs, post_docs = list(pre_docs or []), list(post_docs or [])
    if len(pre_docs) != len(post_docs) or not pre_docs:
        return [f"expected {len(pre_docs)} summary replies, got {len(post_docs)}"]
    bad = []
    for i, (pre, post) in enumerate(zip(pre_docs, post_docs)):
        try:
            a, b = _peers(pre), _peers(post)
        except ValueError as e:
            bad.append(f"summary {i}: {e}")
            continue
        bad += [f"summary {i}: session {k} missing after the upgrade" for k in sorted(set(a) - set(b))]
        bad += [f"summary {i}: session {k} is {st}" for k, (st, _n) in sorted(b.items()) if st != "Established"]
    return bad


def evpn_received(doc) -> int:
    return sum(int(n or 0) for _st, n in _peers(doc).values())


def evpn_problems(pre, post) -> list[str]:
    """EVPN routes received (sum over peers of `show bgp evpn summary`) back to at least the pre-upgrade count."""
    try:
        a, b = evpn_received(pre), evpn_received(post)
    except ValueError as e:
        return [f"EVPN summary unreadable: {e}"]
    if a <= 0:
        return ["no EVPN routes received before the upgrade: nothing to compare against"]
    return [] if b >= a else [f"EVPN routes received {b} < {a} before the upgrade"]


def _alert_keys(doc) -> set:
    if not isinstance(doc, dict) or doc.get("status") != "success":
        raise ValueError("alerts reply unreadable or status not success")
    return {tuple(sorted((a.get("labels") or {}).items())) for a in (doc.get("data") or {}).get("alerts") or []
            if a.get("state") == "firing"}


def new_alerts(pre, post) -> list[str]:
    """Firing alerts (Prometheus /api/v1/alerts) after the upgrade that were not firing before."""
    try:
        new = _alert_keys(post) - _alert_keys(pre)
    except ValueError as e:
        return [str(e)]
    return [", ".join(f"{k}={v}" for k, v in key) for key in sorted(new)]


def firing_for(doc, devices, label) -> list[str]:
    """Alerts (Prometheus /api/v1/alerts) firing now whose device label (`label`, the gNMIc target-name label of the
    monitoring rules) names one of `devices` (the switch and its pair partner). [] = none; unreadable refuses."""
    if not label:
        return ["alert device label not set"]
    if not isinstance(doc, dict) or doc.get("status") != "success":
        return ["alerts reply unreadable or status not success"]
    devs = set(devices or [])
    return sorted(f"{(a.get('labels') or {}).get('alertname')} on {(a.get('labels') or {}).get(label)}"
                  for a in (doc.get("data") or {}).get("alerts") or []
                  if a.get("state") == "firing" and (a.get("labels") or {}).get(label) in devs)


def _body(text) -> list[str]:
    lines = [ln.rstrip() for ln in str(text or "").splitlines()]
    while lines and lines[0].startswith("!"):
        lines.pop(0)                     # header comments differ between running and startup
    return [ln for ln in lines if ln]


def config_diff(running, startup) -> list[str]:
    """Lines that differ between running and startup config, header comments ignored; [] = equal."""
    a, b = _body(running), _body(startup)
    if not a or not b:
        return ["running or startup config empty or unreadable"]
    import difflib
    return [d for d in difflib.unified_diff(b, a, "startup", "running", lineterm="", n=0)
            if not d.startswith(("---", "+++", "@@"))][:40]


def upgrade_order(hosts: dict, pods, role_order) -> list[str]:
    """Switches of `pods` in run order: pod by pod in the given order, inside a pod by role_order (FabricDesign
    upgrade_role_order), then by name. Refuses an empty run, an unknown or repeated pod, and a switch whose role has no
    place in role_order (it would otherwise be skipped silently)."""
    pods = list(pods or [])
    if not pods:
        raise ValueError("no pod given")
    if len(set(pods)) != len(pods):
        raise ValueError(f"a pod is given twice: {pods}")
    known = {v.get("pod") for v in hosts.values()}
    missing = [p for p in pods if p not in known]
    if missing:
        raise ValueError(f"pod not in the inventory: {missing}")
    rank = {r: i for i, r in enumerate(role_order or [])}
    out = []
    for p in pods:
        mine = {h: v for h, v in hosts.items() if v.get("pod") == p}
        lost = sorted(h for h, v in mine.items() if v.get("role") not in rank)
        if lost:
            raise ValueError(f"pod {p}: role of {lost} not in the upgrade role order {list(rank)}")
        out += sorted(mine, key=lambda h: (rank[mine[h]["role"]], h))
    return out


def _drain_filters():
    """The drain role's filter file: this role reads `show maintenance` before it includes eos_drain, when Ansible has
    not loaded that role's plugins yet, so the parser is loaded from its file (one parser for both roles)."""
    path = Path(__file__).resolve().parents[2] / "eos_drain" / "filter_plugins" / "eos_drain.py"
    spec = importlib.util.spec_from_file_location("eos_drain_filters_for_upgrade", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def upgrade_maintenance_state(text) -> str:
    return _drain_filters().maintenance_state(text)


def upgrade_onboot_info(doc) -> dict:
    """On-boot maintenance of unit System (the drain role's parser)."""
    return _drain_filters().onboot_info(doc)


class FilterModule:
    def filters(self):
        return {"eos_sha512_from_verify": sha512_from_verify, "eos_on_target": on_target, "eos_boot_problems": boot_problems,
                "eos_bgp_problems": bgp_problems, "eos_evpn_received": evpn_received, "eos_evpn_problems": evpn_problems,
                "eos_new_alerts": new_alerts, "eos_firing_for": firing_for, "eos_upgrade_order": upgrade_order,
                "eos_upgrade_maintenance_state": upgrade_maintenance_state, "eos_upgrade_onboot_info": upgrade_onboot_info, "eos_config_diff": config_diff,
                "eos_image_problems": lambda d: image_problems(**d)}
