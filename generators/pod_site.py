"""Generator pod_site: one run per FabricPod; writes the pod's planned objects into Infrahub idempotently.

The plan (devices, racks, interfaces, links, addresses, ASNs, ESI pairs, segments, stretched segments) comes from generators/pod_plan.py,
a pure module fed with the pod_site query result; this shell only maps planned objects onto Infrahub nodes.
Every write is an upsert by human-friendly id, so a rerun changes nothing. An object Infrahub already holds exactly
as planned is not saved again; the run only keeps it in its tracking group, so tracking never removes it.
The independent upserts of each stage run concurrently as one infrahub-sdk batch, at most
FabricDesign.generator_max_concurrent_saves at a time; a stage starts when the one whose ids it needs is done.
A border pod run also writes the DC's central part (super-spines); run it before the pods of its DC: a server or
lab pod run writes its own super-spine ports (the border run never does) and stops when a super-spine is
missing.
Every planned link is one DcimCable between the two InterfacePhysical ends.
A border run also writes its firewall and ISP stand-ins, their links and the firewall attachments; the DCI links between
the DCs, their subnets and both ends' ports are written by the run of the DC with the higher dc_index, which stops
while the other DC's DCI switches are missing.

Environment: POD_DRY_RUN=1 prints the plan table and writes nothing.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import ipaddress
import json
import os
import sys
from pathlib import Path

from infrahub_sdk.generator import InfrahubGenerator

# Schema dropdown values written by the shell
DEVICE_STATUS = "provisioning"
ADDRESS_STATUS = "active"
RACK_FACE = "front"


def _load_plan():
    """Import generators/pod_plan.py by path, keyed by the file path (works under any import root)."""
    path = Path(__file__).resolve().parent / "pod_plan.py"
    name = f"pod_plan_{hashlib.sha1(str(path).encode()).hexdigest()}"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


P = _load_plan()


def _ids(data: dict) -> dict:
    """Ids the shell needs from the raw query result: pod, site, hall, namespace, platform, models, templates."""
    pod = data["FabricPod"]["edges"][0]["node"]
    design = data["FabricDesign"]["edges"][0]["node"]
    pt = pod["pod_type"]["node"]
    models = {}
    for rel in (pt.get("pod_spine_model"), pt.get("leaf_model"), pt.get("border_model"), design["super_spine_model"]):
        if rel and rel.get("node"):
            models[rel["node"]["name"]["value"]] = rel["node"]["id"]
    block = pod["site"]["node"]["fabric_block"]["node"]
    return {
        "pod": pod["id"], "site": pod["site"]["node"]["id"], "hall": pod["hall"]["node"]["id"],
        "namespace": block["ip_namespace"]["node"]["id"], "platform": design["platform"]["node"]["id"],
        "models": models,
        "templates": {e["node"]["name"]["value"]: e["node"]["id"] for e in data["FabricSegmentTemplate"]["edges"]},
        "vrfs": {**{e["node"]["vrf"]["node"]["name"]["value"]: e["node"]["vrf"]["node"]["id"]
                    for e in data["FabricSegmentTemplate"]["edges"]},
                 **{e["node"]["name"]["value"]: e["node"]["id"]
                    for e in (data.get("FabricVRF") or {}).get("edges", [])},
                 **{e["node"]["vrf"]["node"]["name"]["value"]: e["node"]["vrf"]["node"]["id"]
                    for e in data["FabricStretchApproval"]["edges"]}},
        # approved stretched segments and the pods they span
        "approvals": {e["node"]["name"]["value"]: e["node"]["id"] for e in data["FabricStretchApproval"]["edges"]},
        "pods": {p["node"]["name"]["value"]: p["node"]["id"] for e in data["FabricStretchApproval"]["edges"]
                 for p in e["node"]["pods"]["edges"]},
    }


# Field read to match an existing object to its plan key; every other kind is keyed by name
KEY_FIELD = {"IpamPrefix": "prefix", "IpamIPAddress": "address", "FabricAutonomousSystem": "asn"}
INTERFACE_KINDS = ("InterfacePhysical", "InterfaceVirtual")      # keyed by (device name, port name)


class Unchanged:
    """An object found in Infrahub exactly as planned: not saved again, kept in the run's group. Later stages only
    need its id."""
    __slots__ = ("id", "kind")

    def __init__(self, node_id: str, kind: str):
        self.id, self.kind = node_id, kind


IP_KINDS = ("IPHost", "IPNetwork")      # schema attribute kinds compared in IP form


def norm(value):
    """Compare form of an IPHost/IPNetwork value: another notation of the same address (IPv6 zeros) compares equal."""
    if isinstance(value, str):
        try:
            return ipaddress.ip_interface(value).with_prefixlen
        except ValueError:
            return value
    return value


def same(body: dict, record: dict, types: dict) -> bool:
    """True when the stored object carries every planned value: attributes by value, a cardinality-one relationship
    by peer id, a cardinality-many relationship by its set of peer ids. Anything not read compares unequal."""
    for field, planned in body.items():
        kind, raw = types.get(field), record.get(field)
        if kind in ("attribute", "ip"):
            stored = raw.get("value") if isinstance(raw, dict) else None
            if (norm(stored) != norm(planned)) if kind == "ip" else (stored != planned):
                return False
        elif kind == "one":
            stored = ((raw or {}).get("node") or {}).get("id")
            if stored != planned:
                return False
        elif kind == "many":
            edges = (raw or {}).get("edges") or []
            if raw is None or raw.get("count") != len(edges) or \
                    sorted(e["node"]["id"] for e in edges) != sorted(planned or []):
                return False
        else:
            return False
    return True


class SaveError(RuntimeError):
    """One or more saves of a batch stage failed; the run stops before the next stage."""


class PodSiteGenerator(InfrahubGenerator):
    async def upsert(self, kind: str, data: dict):
        obj = await self.client.create(kind=kind, data=data)
        for name, value in data.items():
            # infrahub-sdk 1.23.2 node/attribute.py: a None value goes into the mutation only for an optional
            # attribute assigned after construction, so a planned null (a free port's role) is assigned here, or
            # the stored value would stay
            if value is None and name in obj._schema.attribute_names:
                getattr(obj, name).value = None
        await obj.save(allow_upsert=True)
        return obj

    def set_concurrency(self, design: dict) -> None:
        """Saves in flight at once in every batch stage: FabricDesign.generator_max_concurrent_saves, set on the
        client, whose create_batch() reads it (infrahub-sdk client.py: InfrahubBatch(max_concurrent_execution=
        self.max_concurrent_execution))."""
        limit = P.need(design, "generator_max_concurrent_saves", "FabricDesign")
        if not isinstance(limit, int) or limit < 1:
            raise P.PlanError(f"FabricDesign.generator_max_concurrent_saves must be a whole number >= 1, got {limit}")
        self.client.max_concurrent_execution = limit
        size = P.need(design, "generator_read_page_size", "FabricDesign")
        if not isinstance(size, int) or isinstance(size, bool) or size < 1:
            raise P.PlanError(f"FabricDesign.generator_read_page_size must be a whole number >= 1, got {size}")
        self.read_page_size = size      # values per filter chunk and records per page of every read
        self.errors_listed = P.need(design, "generator_save_errors_listed", "FabricDesign")      #

    async def execute(self, pod: str, stage: str, tasks: dict) -> dict:
        """Run one stage's independent tasks {key: (callable, kwargs, label)} as one SDK batch; returns {key: result}.
        Every task is awaited (return_exceptions=True), then any failure stops the run listing the failed keys,
        so no failure is swallowed and no task of the stage is left running."""
        if not tasks:
            return {}
        batch = await self.client.create_batch(return_exceptions=True)
        for key, (task, kwargs, _label) in tasks.items():
            batch.add(task=task, node=key, **kwargs)
        done, failed = {}, []
        async for key, result in batch.execute():      # results come back by key, in completion order
            if isinstance(result, BaseException):
                failed.append((key, result))
            else:
                done[key] = result
        if failed:
            failed.sort(key=lambda kr: str(kr[0]))
            lines = [f"  {tasks[k][-1]} {' '.join(str(part) for part in k[1:])}: {e!r}"
                     for k, e in failed[:self.errors_listed]]
            if len(failed) > self.errors_listed:
                lines.append(f"  +{len(failed) - self.errors_listed} more")
            raise SaveError(f"{pod}: {len(failed)} of {len(tasks)} {stage} saves failed:\n" + "\n".join(lines)) \
                from failed[0][1]
        return done

    async def save_all(self, pod: str, stage: str, items: list) -> dict:
        """Upsert one stage's objects [(key, kind, data)] concurrently; returns {key: saved node}. A key planned twice
        is saved once with its last data, as the serial loop's second save left the node, so no two saves of one
        stage race on the same object.
        Objects Infrahub already holds as planned are not saved: their ids join the run's group through the group
        context, the same call a save makes (infrahub-sdk 1.23.2 node.save -> group_context.add_related_nodes), so
        tracking keeps them."""
        unique = {}
        for key, kind, body in items:
            unique[key] = (kind, body)
        stored = await self.existing(unique)
        kept, todo = {}, {}
        for key, (kind, body) in unique.items():
            found = stored.get(key)
            if found is not None and self.unchanged(body, found[0], found[1]):
                kept[key] = Unchanged(found[0]["id"], kind)
            else:
                todo[key] = (kind, body)
        if kept:
            await self.client.group_context.add_related_nodes(ids=[n.id for n in kept.values()])
        self.counts = getattr(self, "counts", {"saved": 0, "unchanged": 0})
        self.counts["saved"] += len(todo)
        self.counts["unchanged"] += len(kept)
        done = await self.execute(pod, stage, {key: (self.upsert, {"kind": kind, "data": body}, kind)
                                               for key, (kind, body) in todo.items()})
        return {**kept, **done}

    def unchanged(self, body: dict, record: dict, types: dict) -> bool:
        return same(body, record, types)

    async def existing(self, unique: dict) -> dict:
        """Read-only: the stored copy of every planned object, {key: (record, field types)}, read with only the fields
        the run writes. A key matched by no record or by more than one is left out (it is saved)."""
        by_kind: dict[str, list] = {}
        for key, (kind, body) in unique.items():
            by_kind.setdefault(kind, []).append((key, body))
        out = {}
        for kind, rows in by_kind.items():
            schema = await self.client.schema.get(kind=kind)
            types = {a.name: "ip" if a.kind in IP_KINDS else "attribute" for a in schema.attributes}
            for name in schema.relationship_names:
                card = schema.get_relationship(name).cardinality
                types[name] = "many" if str(getattr(card, "value", card)).lower() == "many" else "one"
            fields = set().union(*(body for _key, body in rows))
            extra = {}
            if kind in INTERFACE_KINDS:
                fields |= {"device", "name"}
                filt, values = "device__ids", sorted({body["device"] for _key, body in rows})
                wanted = {key: key for key, _body in rows}      # interface keys are (kind, device name, port)
            else:
                field = KEY_FIELD.get(kind, "name")
                fields.add(field)
                filt, values = f"{field}__values", sorted({key[1] for key, _body in rows}, key=str)
                keyed = norm if types.get(field) == "ip" else (lambda v: v)
                wanted = {(kind, keyed(key[1])): key for key, _body in rows}
                namespaces = {body["ip_namespace"] for _key, body in rows if "ip_namespace" in body}
                if namespaces:
                    extra["ip_namespace__ids"] = sorted(namespaces)
            fields = sorted(f for f in fields if f in types)
            seen: dict[tuple, list] = {}
            for record in await self.read(kind, filt, values, extra, fields, types):
                if kind in INTERFACE_KINDS:
                    device = ((record.get("device") or {}).get("node") or {}).get("id")
                    k = (kind, self.device_names.get(device), (record.get("name") or {}).get("value"))
                else:
                    k = (kind, keyed((record.get(KEY_FIELD.get(kind, "name")) or {}).get("value")))
                if k in wanted:
                    seen.setdefault(k, []).append(record)
            out.update({wanted[k]: (recs[0], types) for k, recs in seen.items() if len(recs) == 1})
        return out

    async def read(self, kind: str, filt: str, values: list, extra: dict, fields: list, types: dict) -> list[dict]:
        """GraphQL reads of one kind, filtered by a list in chunks of FabricDesign.generator_read_page_size, each chunk
        paged by the same size; at most FabricDesign.generator_max_concurrent_saves queries in
        flight."""
        size = self.read_page_size
        # a relationship peer is read with __typename: a hierarchical parent (LocationRack.parent) is refused
        # without it, "Unable to identify the type of the instance" (live Infrahub server)
        shape = {"attribute": "{ value }", "ip": "{ value }", "one": "{ node { __typename id } }",
                 "many": "{ count edges { node { __typename id } } }"}
        selection = " ".join(f"{f} {shape[types[f]]}" for f in fields)
        args = "".join(f", {k}: {json.dumps(v)}" for k, v in extra.items())
        gate = asyncio.Semaphore(self.client.max_concurrent_execution)

        async def chunk(part: list) -> list[dict]:
            got, offset = [], 0
            while True:
                query = (f"query {{ {kind}({filt}: {json.dumps(part)}{args}, limit: {size}, offset: {offset}) "
                         f"{{ count edges {{ node {{ id {selection} }} }} }} }}")
                async with gate:
                    reply = (await self.client.execute_graphql(query=query))[kind]
                got += [e["node"] for e in reply["edges"]]
                offset += size
                if offset >= reply["count"]:
                    return got

        parts = [values[i:i + size] for i in range(0, len(values), size)] if kind not in INTERFACE_KINDS else [values]
        return [r for rs in await asyncio.gather(*(chunk(p) for p in parts)) for r in rs]

    async def removal_guard(self, plan, design: dict, pod_id: str) -> None:
        """Read-only, before the first write: stop when this run would remove more of the pod's existing devices than
        FabricDesign.generator_max_removed_devices, unless the pod is in generator_removal_allowed_pods. Generator
        tracking deletes what a run no longer saves, so stale object data (an objects/ reload over the scale overlay)
        would otherwise remove whole pods."""
        limit = P.need(design, "generator_max_removed_devices", "FabricDesign")
        allowed = design.get("generator_removal_allowed_pods")
        if allowed is None:
            raise P.PlanError("FabricDesign.generator_removal_allowed_pods is missing in Infrahub")
        planned = {dv.name for dv in plan.devices}
        existing = await self.client.filters(kind="DcimDevice", pod__ids=[pod_id])
        gone = sorted(d.name.value for d in existing if d.name.value not in planned)
        if len(gone) > limit and plan.pod not in allowed:
            raise ValueError(f"{plan.pod}: this run would remove {len(gone)} devices ({' '.join(gone)}), more "
                             f"than generator_max_removed_devices {limit}; check the pod's data, or add the pod to "
                             f"FabricDesign.generator_removal_allowed_pods for one run")

    async def far_devices(self, plan) -> dict:
        """Read-only, before the first write: every far-end device (super-spines of the central part, DCI switches of
        the other DC) by name; stops while one is missing, so a run in the wrong order writes nothing."""
        planned = {dv.name for dv in plan.devices}
        found = {}
        for name in sorted({i.device for i in plan.interfaces} - planned):
            device = await self.client.get(kind="DcimDevice", name__value=name, raise_when_missing=False)
            if device is None:
                raise ValueError(f"{name} missing: run the border pod of {plan.far_sites.get(name, plan.site)} first")
            found[name] = device
        return found

    async def stale_ports(self, plan, devices) -> list[str]:
        """Read-only: pod-pool super-spine ports that no planned pod owns but still carry a pod run's description."""
        ss = {name for name, _port in plan.released}
        found = await self.client.filters(kind="InterfacePhysical", device__ids=[devices[n].id for n in sorted(ss)])
        names = {devices[n].id: n for n in ss}
        released = set(plan.released)
        return sorted(f"{names[i.device.id]} {i.name.value}" for i in found
                      if (names.get(i.device.id), i.name.value) in released and i.description.value)

    async def generate(self, data: dict) -> None:
        """One writer per node: every object a run plans is saved (upsert) by that run on every run, and no run saves
        a node another run owns, so tracking never removes an object a rerun still plans.
        SDK tracking: "only the objects that are being saved (created or updated) will be automatically tracked";
        "objects that are merely queried ... will not be added" (https://docs.infrahub.app/python-sdk/guides/tracking).
        An object stored as planned is not saved; save_all adds its id to the group context, which is what a save
        does. The earlier finding that this does not keep a node came from calling the async add_related_nodes without
        await (commit a293997), so the call never ran."""
        data = data.get("data", data)
        plan = P.build(P.parse(data))
        if os.environ.get("POD_DRY_RUN", "0") != "0":
            for row in P.table(plan):
                print("  ".join(row))
            return
        ids = _ids(data)
        design = P.parse(data)["design"]
        await self.removal_guard(plan, design, ids["pod"])
        far = await self.far_devices(plan)
        self.set_concurrency(design)
        self.counts = {"saved": 0, "unchanged": 0}
        self.device_names = {}
        ns = ids["namespace"]

        def address(addr: str, description: str) -> tuple:
            return ("IpamIPAddress", addr), "IpamIPAddress", {
                "address": addr, "description": description, "status": ADDRESS_STATUS, "ip_namespace": ns}

        # Prefixes first, by containment depth: a prefix is saved after every planned prefix that contains it, and
        # no batch holds two nested prefixes; no address is saved before the last prefix
        nets = [ipaddress.ip_network(pf.prefix) for pf in plan.prefixes]
        depth = [sum(n != m and n.version == m.version and n.subnet_of(m) for m in nets) for n in nets]
        saved = {}
        for level in sorted(set(depth)):
            saved.update(await self.save_all(plan.pod, f"prefixes (depth {level})", [
                (("IpamPrefix", pf.prefix), "IpamPrefix", {
                    "prefix": pf.prefix, "description": pf.description, "status": ADDRESS_STATUS,
                    "member_type": pf.member_type, "role": pf.role, "ip_namespace": ns})
                for pf, d in zip(plan.prefixes, depth, strict=True) if d == level]))
        prefixes = {pf.prefix: saved[("IpamPrefix", pf.prefix)] for pf in plan.prefixes}

        # Then everything else that needs only the query's ids: Management1 is the primary address, so the addresses
        # are saved before the devices
        # The attachment and VLAN addresses join this stage
        items = []
        first_asn = {}
        for a in plan.asns:
            first_asn.setdefault(a.asn, a)        # one save per ASN, with its first planned description
        items += [(("FabricAutonomousSystem", a.asn), "FabricAutonomousSystem",
                   {"asn": a.asn, "description": a.description}) for a in first_asn.values()]
        items += [(("LocationRack", r.name), "LocationRack", {
            "name": r.name, "parent": ids["hall"], "rack_role": r.rack_role, "pod": ids["pod"]}) for r in plan.racks]
        items += [address(addr, f"{intf.device} {intf.name}") for intf in plan.interfaces
                  for addr in (intf.address, intf.address_v6) if addr]
        for h in plan.attachments:
            items += [address(addr, f"{h.name} cluster") for addr in (h.peer_address, h.peer_address_v6) if addr]
        for v in plan.l2vlans:
            items += [address(addr, f"{v.name} gateway") for addr in (v.gateway_address, v.gateway_address_v6)
                      if addr]
        saved = await self.save_all(plan.pod, "ASNs, racks, addresses", items)
        asns = {asn: saved[("FabricAutonomousSystem", asn)] for asn in first_asn}
        racks = {r.name: saved[("LocationRack", r.name)] for r in plan.racks}
        ip = {key[1]: node for key, node in saved.items() if key[0] == "IpamIPAddress"}
        addresses = {(i.device, i.name): ip[i.address] for i in plan.interfaces if i.address}
        addresses6 = {(i.device, i.name): ip[i.address_v6] for i in plan.interfaces if i.address_v6}

        pod = await self.client.get(kind="FabricPod", id=ids["pod"])
        pod.allocation_block = prefixes[plan.allocation_block].id
        await pod.save()

        items = []
        for dv in plan.devices:
            body = {"name": dv.name, "role": dv.role, "status": DEVICE_STATUS, "location": racks[dv.rack].id,
                    "rack_face": RACK_FACE, "asn": asns[dv.asn].id,
                    "pod": ids["pod"], "site": ids["site"], "hall": ids["hall"],
                    "primary_address": addresses[(dv.name, dv.mgmt_interface)].id}
            if dv.model is not None:       # a stand-in has no model, platform or U
                body.update({"device_type": ids["models"][dv.model], "platform": ids["platform"],
                             "position": dv.position})
            items.append((("DcimDevice", dv.name), "DcimDevice", body))
        saved = await self.save_all(plan.pod, "devices", items)
        devices = dict(far)
        devices.update({dv.name: saved[("DcimDevice", dv.name)] for dv in plan.devices})
        self.device_names = {node.id: name for name, node in devices.items()}

        items = []
        for intf in plan.interfaces:
            device = devices[intf.device]       # planned here or resolved by far_devices
            # role always written: a port that is free again loses its old role
            body = {"name": intf.name, "device": device.id, "description": intf.description, "status": intf.status,
                    "role": intf.role}
            ips = [into[(intf.device, intf.name)].id for into in (addresses, addresses6)
                   if (intf.device, intf.name) in into]
            if ips:
                body["ip_addresses"] = ips
            kind = "InterfaceVirtual" if intf.virtual else "InterfacePhysical"
            items.append(((kind, intf.device, intf.name), kind, body))
        saved = await self.save_all(plan.pod, "interfaces", items)
        ports = {key[1:]: node for key, node in saved.items()}      # (device, port)

        # A port holds one cable: this pod's cables the plan no longer has (a cluster moved or renamed) are deleted
        # before the new ones are written, not left to the end-of-run tracking cleanup
        planned_cables = {P.cable_name(link) for link in plan.links}
        stale = [c for c in await self.client.filters(kind="DcimCable", pod__ids=[ids["pod"]])
                 if c.name.value not in planned_cables]
        await self.execute(plan.pod, "stale cable deletes",
                           {("DcimCable", c.name.value): (c.delete, {}, "DcimCable delete") for c in stale})

        # Cables (one per planned link), ESI pairs and segments need only the devices,
        # ports and prefixes above
        items = [(("DcimCable", P.cable_name(link)), "DcimCable", {
            "name": P.cable_name(link), "pod": ids["pod"],
            "connected_endpoints": [ports[(link.a_device, link.a_interface)].id,
                                    ports[(link.b_device, link.b_interface)].id]}) for link in plan.links]
        items += [(("FabricEsiPair", pair.name), "FabricEsiPair", {
            "name": pair.name, "members": [devices[m].id for m in pair.members]}) for pair in plan.pairs]
        items += [(("FabricSegment", seg.name), "FabricSegment", {
            "name": seg.name, "vlan_id": seg.vlan_id, "l2_vni": seg.l2_vni, "stretched": False,
            "template": ids["templates"][seg.template], "vrf": ids["vrfs"][seg.vrf], "pod": ids["pod"],
            "site": ids["site"], "prefix": prefixes[seg.prefix].id}) for seg in plan.segments]
        # the DC's stretched segments, border run only: no pod, the spanned pods instead
        items += [(("FabricSegment", seg.name), "FabricSegment", {
            "name": seg.name, "vlan_id": seg.vlan_id, "l2_vni": seg.l2_vni, "stretched": True,
            "stretch_approval": ids["approvals"][seg.name], "vrf": ids["vrfs"][seg.vrf], "site": ids["site"],
            "prefix": prefixes[seg.prefix].id, "stretched_pods": [ids["pods"][n] for n in seg.pods]})
            for seg in plan.stretched]
        saved = await self.save_all(plan.pod, "cables, ESI pairs, segments", items)
        pairs = {pair.name: saved[("FabricEsiPair", pair.name)] for pair in plan.pairs}

        items = []
        for h in plan.attachments:        #
            body = {
                "name": h.name, "vlan_id": h.vlan_id, "switch_pair": pairs[h.pair].id, "vrf": ids["vrfs"][h.vrf],
                "prefix": prefixes[h.prefix].id, "peer_devices": [devices[n].id for n in h.peer_devices],
                "peer_address": ip[h.peer_address].id, "peer_asn": asns[h.peer_asn].id, "pod": ids["pod"]}
            if h.prefix_v6:      #
                body.update({"prefix_v6": prefixes[h.prefix_v6].id, "peer_address_v6": ip[h.peer_address_v6].id})
            items.append((("FabricAttachment", h.name), "FabricAttachment", body))
        for v in plan.l2vlans:        #
            body = {
                "name": v.name, "vlan_id": v.vlan_id, "switch_pair": pairs[v.pair].id, "prefix": prefixes[v.prefix].id,
                "gateway_devices": [devices[n].id for n in v.gateway_devices],
                "gateway_address": ip[v.gateway_address].id, "pod": ids["pod"]}
            if v.prefix_v6:      #
                body.update({"prefix_v6": prefixes[v.prefix_v6].id, "gateway_address_v6": ip[v.gateway_address_v6].id})
            items.append((("FabricL2Vlan", v.name), "FabricL2Vlan", body))
        await self.save_all(plan.pod, "attachments, L2 VLANs", items)
        if plan.released:      # owned by a removed or retyped pod's run; cleaned with that pod
            stale = await self.stale_ports(plan, devices)
            print(f"{plan.pod}: {len(plan.released)} super-spine pod ports owned by no planned pod; "
                  f"{len(stale)} still described: {' '.join(stale) or '-'}")
        print(f"{plan.pod}: {len(plan.devices)} devices, {len(plan.interfaces)} interfaces, {len(plan.links)} cables, "
              f"{len(plan.segments)} segments, {len(plan.stretched)} stretched segments, "
              f"{len(plan.attachments)} attachments, "
              f"{len(plan.l2vlans)} L2 VLANs upserted; objects saved {self.counts['saved']}, "
              f"unchanged {self.counts['unchanged']}")
