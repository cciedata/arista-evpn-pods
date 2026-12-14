# arista-evpn-pods

**Two Arista EVPN/VXLAN data centers, 924 switches, every config generated from Infrahub.**

[![tests](https://github.com/cciedata/arista-evpn-pods/actions/workflows/tests.yml/badge.svg)](https://github.com/cciedata/arista-evpn-pods/actions/workflows/tests.yml)
![License: MIT](https://img.shields.io/badge/license-MIT-blue)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Arista EOS 4.36.2F](https://img.shields.io/badge/EOS-4.36.2F-orange)
![Infrahub 1.11.2](https://img.shields.io/badge/Infrahub-1.11.2-purple)

![Two Arista data centers, 924 switches, built as code](docs/images/readme-hero.png)

This repo builds an Arista EVPN/VXLAN fabric for two data centers from data in Infrahub. You describe the design
once in Infrahub: sites, pods, VRFs, address plans. Python generators turn that into devices, cables and IP
addresses, and Jinja2 templates turn those into a full EOS startup-config for every switch.

## At a glance

- **924 switches in two data centers.** Each data center has 8 super-spines, a border pod of 10 switches, a lab pod
  of 12 and 12 server pods of 36. `python scripts/scale_plan.py --overlay objects-scale` prints those counts.
- **No config typed by hand.** Generators build devices, cables, addresses and AS numbers in Infrahub. One template
  per switch role renders the config, with no default values: a missing value stops the render.
- **Route containment.** Host routes stay inside their pod. Only subnet routes, plus the routes of deliberately
  stretched VLANs, leave a pod, and only subnet routes cross between the data centers. Route tables stay small as
  the fabric grows.
- **Tested in a 72-switch cEOS lab.** 35 of 42 checks pass, 3 fail and 4 are not run yet. Every result is in
  [docs/lab-status.md](docs/lab-status.md).
- **Day 2 and monitoring from the same data.** Reviewed pushes in waves with automatic rollback, a nightly drift
  check, gNMI telemetry and Prometheus alerts, all generated from Infrahub.

![One data center: 8 super-spines in 4 planes, 14 pods below](docs/images/fabric.png)

## Why this design

Every pod keeps its own detailed routes. Leaves import only their own pod's layer-2 routes, and a filter on every
pod spine lets only subnet routes, and the routes of approved stretched VLANs, leave the pod. That gives three things:

- **Small leaf tables.** At 50 hosts per server a leaf uses about 16% of its MAC table, because it never learns
  another pod's hosts.
- **Local churn.** A host move or a flapping server in one pod creates updates in that pod only.
- **Easy growth.** A new pod adds its subnets to every leaf, never its hosts.

The cost is one extra lookup for traffic between pods: the first leaf routes on the subnet, and the far pod's leaf
routes again on the host route.

![Five EVPN route types: four stay in the pod, only subnets travel](docs/images/route-types.png)

## Hardware

| Layer | Model | Ports | Count |
| --- | --- | --- | --- |
| Leaf | DCS-7050SX3-48YC8 | 48 x 25G + 8 x 100G | 32 per server pod (16 pairs) |
| Pod spine | DCS-7050CX4M-48D8 | 48 x 100G + 8 x 400G | 4 per pod |
| Super-spine | DCS-7060DX5-64S | 64 x 400G | 8 per data center |
| Border pod switch | DCS-7280CR3A-24D12 | 24 x 100G + 12 x 400G, 8 GB buffer | 10 per data center |

Leaves are 2:1 oversubscribed with 32 servers per rack; the pod spines are 1:1. The lab runs cEOS, so line rate,
buffers, optics and power were not measured.

![Bandwidth from server to super-spine](docs/images/hardware.png)

## Tested in a lab

I ran it in a 72-switch cEOS lab with containerlab: two border pods with their super-spines and three lab pods.
That covers every switch role and every kind of link. The other pods are the same pod repeated.

What passed: every switch booting with its generated config, underlay and EVPN, routing between pods and between
the two data centers, stretched VLANs, server link failover, losing a spine or a super-spine, Day-2 pushes with
rollback, drift detection and monitoring, apart from the cases below. Traffic through real firewalls, the drain
playbook and the drift alert were not run, because the lab has no firewall nodes and those steps are still to do.

## Help wanted: two open cases

- When a pod spine is drained and then stopped, traffic drops for about 100 ms. The target is none.
- When a switch restarts and comes back, traffic drops for 7 to 8 seconds. The target is 1 second.

A third failure in the lab record is an older run: a super-spine restart before on-boot maintenance was added lost
about 136 seconds. On-boot maintenance is the fix for that one, so it is not an open case.

The two open cases are issues labelled **help wanted**, with the measured numbers. If you have tuned EOS for clean
maintenance on a fabric like this, your ideas are welcome there.

## Run the tests

The tests run offline, with no Infrahub and no switches. These are the same commands CI runs, on Python 3.12:

```
pip install uv
uv venv /tmp/venv && uv pip install --python /tmp/venv -r pyproject.toml pytest pytest-timeout ansible-core
PYTHONPATH=. /tmp/venv/bin/python -m pytest -q -p no:cacheprovider --timeout=120 --deselect tests/test_templates.py::test_removing_any_value_fails
```

CI skips one test, the one that removes each design value in turn and expects the render to fail. Run it on its
own with:

```
PYTHONPATH=. /tmp/venv/bin/python -m pytest -q tests/test_templates.py::test_removing_any_value_fails
```

## Where to start

- [docs/QUICKSTART.md](docs/QUICKSTART.md): clone the repo and render one switch config.
- [docs/DESIGN.md](docs/DESIGN.md): how the pods are built and why, with packet walks.
- [docs/BUILD.md](docs/BUILD.md): the full build, the checks and the CI a change goes through.
- [docs/LAB.md](docs/LAB.md): run the cEOS lab yourself, from one switch to all 72.
- [docs/MONITORING.md](docs/MONITORING.md): the monitoring stack.

## Read the write-up

- Part 1, design and build: PART-1-LINK
- Part 2, lab, Day 2 and monitoring: PART-2-LINK

## What is in each folder

| Folder | What it holds |
| --- | --- |
| `schemas/` | The Infrahub schema |
| `objects/` | The design data and the lab pods |
| `objects-scale/` | The rest of the pods, for the full 924 switches |
| `generators/` | Build devices, cables and addresses in Infrahub |
| `templates/` | One EOS config template per switch role |
| `queries/` | GraphQL queries the generators, templates and checks use |
| `checks/` | Checks that block a bad change before it merges |
| `lab/` | Lab bring-up, lab tests, Day-2 push and drift report |
| `ansible/` | Day-2 push, drain, EOS upgrade and the monitoring stack |
| `monitoring/` | Generates the monitoring config |
| `diagrams/` | Draws the fabric from Infrahub (`python -m diagrams`) |
| `configs/lab/` | The configs the 72-switch lab ran |
| `scripts/` | Rebuild, offline render and helper scripts |
| `tests/` | Offline tests and their data |

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT, see [LICENSE](LICENSE).
