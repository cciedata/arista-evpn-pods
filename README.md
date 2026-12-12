# arista-evpn-pods

This repo builds an Arista EVPN/VXLAN fabric for two data centers from data in Infrahub. You describe the design
once in Infrahub: sites, pods, VRFs, address plans. Python generators turn that into devices, cables and IP
addresses, and Jinja2 templates turn those into a full EOS startup-config for every switch.

The fabric is made of identical pods. Each data center has 8 super-spines, a border pod of 10 switches, a lab pod
of 12 and 12 server pods of 36. That is 462 switches per data center and 924 in total, and all of them get their
config this way. `python scripts/scale_plan.py --overlay objects-scale` prints those counts.

![Build and deploy: from objects in Infrahub to a push on the switches](docs/diagrams/design-build-deploy.svg)

## Tested in a lab

I ran it in a 72-switch cEOS lab with containerlab: two border pods with their super-spines and three lab pods.
That covers every switch role and every kind of link. The other pods are the same pod repeated.

What passed: every switch booting with its generated config, underlay and EVPN, routing between pods and between the two data centers,
stretched VLANs, server link failover, losing a spine or a super-spine, Day-2 pushes with rollback, drift
detection and monitoring.

What still needs work: when a pod spine is drained and then stopped, traffic drops for about 100 ms, where
the target is none. When a switch restarts and comes back, traffic drops for 7 to 8 seconds, where the target is
1 second. Every result is in
[docs/lab-status.md](docs/lab-status.md).

## Run the tests

The tests run offline, with no Infrahub and no switches. These are the same commands CI runs, on Python 3.12:

```
pip install uv
uv venv /tmp/venv && uv pip install --python /tmp/venv -r pyproject.toml pytest pytest-timeout ansible-core
PYTHONPATH=. /tmp/venv/bin/python -m pytest -q -p no:cacheprovider --timeout=120 --deselect tests/test_templates.py::test_removing_any_value_fails
```

## Where to start

- [docs/QUICKSTART.md](docs/QUICKSTART.md): clone the repo and render one switch config.
- [docs/DESIGN.md](docs/DESIGN.md): how the pods are built and why.
- [docs/BUILD.md](docs/BUILD.md): the full build, the checks and the CI a change goes through.
- [docs/LAB.md](docs/LAB.md): run the cEOS lab yourself.
- [docs/MONITORING.md](docs/MONITORING.md): the monitoring stack.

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

## License

MIT, see [LICENSE](LICENSE).
