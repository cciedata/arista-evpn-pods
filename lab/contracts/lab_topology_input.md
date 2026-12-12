# Contract: lab topology input

The lab topology writer reads one JSON document of this shape. `lab/up.sh` produces it from Infrahub (`python3 -m lab.fullab.bringup build`); tests use fixtures. The writer adds no
design value of its own: every name, address, image, model and port comes from this document.

```json
{
  "lab_name": "pods",
  "mgmt": {"network": "pods-mgmt", "ipv4_subnet": "192.0.2.0/24", "ipv4_gateway": "192.0.2.1"},
  "kinds": {
    "arista_ceos": {"image": "ceos:4.36.2F", "env": {"CLAB_MGMT_VRF": "MGMT"}},
    "linux": {"image": "quay.io/frrouting/frr:10.2.1"}
  },
  "models": {
    "DCS-7050SX3-48YC8": {"interfaces": ["Ethernet1", "Ethernet2", "Ethernet49/1"]}
  },
  "nodes": [
    {"name": "DC1-P1-L1", "kind": "arista_ceos", "model": "DCS-7050SX3-48YC8",
     "mgmt_ipv4": "192.0.2.10", "startup_config": "configs/DC1-P1-L1.cfg",
     "groups": {"dc": "DC1", "hall": "H1", "pod": "P1", "role": "leaf"}},
    {"name": "DC1-P1-H1", "kind": "linux", "mgmt_ipv4": "192.0.2.200", "exec": ["sh /init.sh"],
     "binds": ["configs/DC1-P1-H1.sh:/init.sh:ro"], "groups": {"dc": "DC1", "pod": "P1", "role": "test-host"}}
  ],
  "links": [
    {"a": {"node": "DC1-P1-L1", "interface": "Ethernet49/1"}, "b": {"node": "DC1-P1-S1", "interface": "Ethernet1/1"}}
  ]
}
```

Rules
- `models[m].interfaces` is the model's front-panel interface list in port order; cEOS interface N+1 (`ethN+1`)
  maps to entry N. Management is `eth0` -> `Management1` (EOS fixed name, not a design value).
- A cEOS link end names an EOS interface; the writer turns it into `ethN` through its model's list. A linux end
  names a Linux interface (`eth1`, ...) and is used as is.
- `mgmt.ipv4_gateway` is the management bridge address; it is written to the topology and no node may use it.
- `lab_name` and model names become file names: only letters, digits, `.`, `_`, `-`.
- Each model's interface list has no duplicates; a linux link end may not be `eth0` (management).
- Unknown node, unknown interface, an interface used twice, a duplicate management address, an address that is not a
  usable host of `mgmt.ipv4_subnet` (network, broadcast, gateway), or a missing required field fails the writer with
  a clear message and no partial output (files are written to a temporary folder and moved into place at the end).
