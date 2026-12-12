# Diagrams

Every file here is written by `python3 scripts/gen_doc_diagrams.py`; do not edit them by hand.

## Drawings used in the docs

- [build-order.svg](build-order.svg): The build order from a clean machine to rendered startup-configs. Used in `BUILD.md`.
- [build-ci.svg](build-ci.svg): The checks of a pull request, the merge and the build artifact. Used in `BUILD.md`.
- [design-fabric.svg](design-fabric.svg): Pods, border pod, edge, ISPs and the other DC against the super-spines. Used in `DESIGN.md`.
- [design-pod-cabling.svg](design-pod-cabling.svg): Servers to leaves, leaves to pod spines, spines to the super-spine plane. Used in `DESIGN.md`.
- [design-route-types.svg](design-route-types.svg): Which EVPN route types pass between each pair of tiers. Used in `DESIGN.md`.
- [design-stretched-walk.svg](design-stretched-walk.svg): One frame of a stretched VLAN from a server in one pod to a server in the next. Used in `DESIGN.md`.
- [design-bum.svg](design-bum.svg): An ARP broadcast inside a pod: one unicast copy per VTEP, none outside the pod. Used in `DESIGN.md`.
- [lab-layout.svg](lab-layout.svg): The pods of the full lab, the DCI links and the ISP routers. Used in `LAB.md`.
- [lab-bringup.svg](lab-bringup.svg): What lab/up.sh does, in order. Used in `LAB.md`.
- [design-build-deploy.svg](design-build-deploy.svg): From objects in Infrahub to a push on the switches. Used in `DESIGN.md`.

## Packet walks of the design

- [a-same-vlan-DC1-POD01.svg](walks/a-same-vlan-DC1-POD01.svg)
- [b-two-pods-DC1-POD01-DC1-POD02.svg](walks/b-two-pods-DC1-POD01-DC1-POD02.svg)
- [e-bum-DC1-POD01.svg](walks/e-bum-DC1-POD01.svg)

Used in `DESIGN.md`, together with the walks of the full lab below.

## Lab options

For each option: the topology page, the clickable page (click a switch for its commands), the packet walks and the run card. See [LAB.md](../LAB.md).

- full lab: [topology](lab/full.svg), [clickable](lab/full.html), [run card](lab/runcard-full.svg), [dc1-dc2 walk](lab/walk-full-dc1-dc2.svg), [internet walk](lab/walk-full-internet.svg)
- one switch: [topology](lab/one-switch.svg), [clickable](lab/one-switch.html), [run card](lab/runcard-one-switch.svg)
- DC1 path: [topology](lab/dc1-path.svg), [clickable](lab/dc1-path.html), [run card](lab/runcard-dc1-path.svg), [internet walk](lab/walk-dc1-path-internet.svg)
- DC1 and DC2 paths: [topology](lab/dc1-dc2-path.svg), [clickable](lab/dc1-dc2-path.html), [run card](lab/runcard-dc1-dc2-path.svg), [dc1-dc2 walk](lab/walk-dc1-dc2-path-dc1-dc2.svg), [internet walk](lab/walk-dc1-dc2-path-internet.svg)
