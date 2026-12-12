# Lab

The lab runs switches of the `objects/` data set as Arista cEOS containers under containerlab, each booted with its
own config rendered by Infrahub. Linux containers stand in for the ISP routers and for test servers. There are four
lab options, from one switch on a laptop to all 72 switches. The full lab has every switch role and every link type of
the fabric, so what it shows holds for all 924 switches: the other pods are copies of its pods. The tools that build
the lab are in `lab/`, the lab test tools are in `lab/fullab/`, and results of the full lab are in
[lab-status.md](lab-status.md).

| Option | cEOS switches | ISP routers (FRR) | Test hosts | Memory to plan for |
| --- | --- | --- | --- | --- |
| [full](#full-lab) | 72 | 4 | 2 | about 131 GiB |
| [one-switch](#one-switch) | 1 | 0 | 1 | about 2.8 GiB |
| [dc1-path](#dc1-path) | 6 | 1 | 1 | about 11.8 GiB |
| [dc1-dc2-path](#dc1-and-dc2-paths) | 14 | 2 | 2 | about 26.2 GiB |

Every node, model, port, cable, role and config comes from Infrahub. The lab settings are in `lab/fullab/bringup_lab.yml`
for the full lab and in `lab/options/<option>.yml` for the others, which only say which switches to take and add to
the full lab's file: pod classes (`lab` and `border`), the images (`ceos:4.36.2F` and
`quay.io/frrouting/frr:10.2.1`), the management subnet (`172.20.20.0/24` unless you pass the rendered monitoring
subnet) and the timeouts. A smaller option picks its switches by rule from Infrahub (`path_devices` in
`lab/fullab/bringup.py`), never by name, and stops with a message if a rule finds nothing: a missing cable, a leaf
without a free server port, or DCI switches that are not cabled to each other.

Memory is an estimate: about 1.8 GiB for each cEOS plus 1 GiB for Docker, the ISP routers and the test hosts. Choose
the smallest option that shows what you need: the one-switch lab fits a laptop, the two path labs fit a workstation,
and the full lab needs a large host.

Each option has generated pages in [diagrams/lab/](diagrams/lab/): a topology drawing, a clickable page (click a
switch for its container name, addresses and commands), the packet walks that apply, and a run card with the
commands for bring-up, login, tests and teardown. They are written by `scripts/gen_doc_diagrams.py`; the index is
[diagrams/README.md](diagrams/README.md).

## Full lab

### What it contains

| Pod | Switches | In the lab as |
| --- | --- | --- |
| `DC1-BORDER` | 10 border pod switches + DC1's 8 super-spines | cEOS |
| `DC1-POD01` | 4 pod spines + 4 leaf pairs | cEOS |
| `DC1-POD02` | 4 pod spines + 4 leaf pairs | cEOS |
| `DC2-BORDER` | 10 border pod switches + DC2's 8 super-spines | cEOS |
| `DC2-POD01` | 4 pod spines + 4 leaf pairs | cEOS |

That is 72 cEOS nodes, and `lab/fullab/bringup_lab.yml` expects exactly that many. The border pod holds one pair each of
border leaves, service leaves, DCI switches, edge switches and DMZ switches. The ISP routers that Infrahub models
(two per DC) are FRR containers linked to the edge switches' ISP ports. The firewalls are not in the lab, so tests
that need the path through them report it as absent. Two test hosts are Linux containers on leaf access ports, one
in `DC1-POD01` and one in `DC1-POD02`, for the failure-domain tests; the traffic tests add more.

![The pods of the full lab, the DCI links and the ISP routers](diagrams/lab-layout.svg)

Pages: [topology](diagrams/lab/full.svg), [clickable](diagrams/lab/full.html),
[internet walk](diagrams/lab/walk-full-internet.svg), [DC1 to DC2 walk](diagrams/lab/walk-full-dc1-dc2.svg),
[run card](diagrams/lab/runcard-full.svg).

### Memory

Plan for about 131 GiB: 72 x 1.8 GiB + 1 GiB. One cEOS measured 1.6 to 1.8 GiB on a lab host.

### Bring up

```
lab/up.sh --lab-dir ~/labs/lab1
```

The steps, the inputs and the other flags are in [Deploy](#deploy) below. On a host that cannot hold Infrahub and
the lab at once, add `INFRAHUB_STOP="docker compose -p infrahub stop"` in front: the command runs after the renders
and before the deploy.

### What to test and what a pass looks like

`lab/up.sh` ends with a line starting `lab up` when every switch answers, each booted config equals its Infrahub
render, every fabric BGP session with a lab peer is Established, and the FRR ISP containers have brought up their
sessions to the edge switches; eAPI is reported for every switch. The tests in [Tests](#tests) then give one `RESULT
<code>: PASS` line each, and [lab-status.md](lab-status.md) lists the results of the full lab.

### Teardown

`lab/down.sh --lab-dir ~/labs/lab1`; see [Teardown](#teardown).

## One switch

### What it contains

The first leaf (in name order) with a free server port in the first lab pod, booted with its Infrahub render, and one
test host on that port. That is 1 cEOS switch, no ISP router and 1 test host. The switch has no peers in this lab, so
its fabric sessions stay down; the switch, its config and the host link are what this lab shows.

Pages: [topology](diagrams/lab/one-switch.svg), [clickable](diagrams/lab/one-switch.html),
[run card](diagrams/lab/runcard-one-switch.svg). There is no walk: a packet walk needs more than one switch.

### Memory

About 2.8 GiB: 1 x 1.8 GiB + 1 GiB.

### Bring up

```
lab/up.sh --option one-switch --lab-dir ~/labs/one
```

On a small host: `INFRAHUB_STOP="docker compose -p infrahub stop" lab/up.sh --option one-switch`.

### What to test and what a pass looks like

`lab/up.sh` ends with a line starting `lab up`: the switch answers, its booted config equals its Infrahub render, and
eAPI is reported. Then, from the host:

```
docker exec clab-one-switch-<host> ping -c 3 <gateway>
docker exec -it clab-one-switch-<leaf> Cli -c "show bgp evpn summary"
```

A pass is a ping with replies from the anycast gateway on the leaf; the exact container names and the gateway address
are on the run card. The BGP summary shows no Established peer, because the lab has none.

### Teardown

`lab/down.sh --lab-dir ~/labs/one`

## DC1 path

### What it contains

One switch of each role on DC1's internet path, chosen by rule from Infrahub: a leaf with a free server port, the pod
spine cabled to it, a super-spine cabled to that spine and to the border picks, a border leaf, a service leaf and an
edge switch. The first ISP router stand-in cabled to them is an FRR container, and one test host sits on the leaf.
That is 6 cEOS switches, 1 ISP router and 1 test host.

Pages: [topology](diagrams/lab/dc1-path.svg), [clickable](diagrams/lab/dc1-path.html),
[internet walk](diagrams/lab/walk-dc1-path-internet.svg), [run card](diagrams/lab/runcard-dc1-path.svg).

### Memory

About 11.8 GiB: 6 x 1.8 GiB + 1 GiB.

### Bring up

```
lab/up.sh --option dc1-path --lab-dir ~/labs/dc1
```

On a small host: `INFRAHUB_STOP="docker compose -p infrahub stop" lab/up.sh --option dc1-path`.

### What to test and what a pass looks like

`lab/up.sh` ends with a line starting `lab up`: every switch answers, each booted config equals its Infrahub render,
every fabric BGP session with a lab peer is Established, the FRR ISP container has brought up its session to the edge
switch, and eAPI is reported. Then follow the internet walk on the run card: the test host pings its gateway on the
leaf and the replies come back, and on each switch along the path the BGP session to the next switch is Established
(leaf to pod spine, pod spine to super-spine, super-spine to service leaf and to border leaf, border leaf to edge
switch, edge switch to the ISP router). `show bgp evpn summary` on the leaf lists its overlay peers.

### Teardown

`lab/down.sh --lab-dir ~/labs/dc1`

## DC1 and DC2 paths

### What it contains

The DC1 path lab in both DCs, plus each DC's first DCI switch; the two DCI switches must be cabled to each other in
Infrahub. Each DC has a leaf, its pod spine, a super-spine, a border leaf, a service leaf, an edge switch and a DCI
switch, so the lab has 14 cEOS switches, 2 ISP routers (one per DC) and 2 test hosts (one per DC).

Pages: [topology](diagrams/lab/dc1-dc2-path.svg), [clickable](diagrams/lab/dc1-dc2-path.html),
[internet walk](diagrams/lab/walk-dc1-dc2-path-internet.svg),
[DC1 to DC2 walk](diagrams/lab/walk-dc1-dc2-path-dc1-dc2.svg), [run card](diagrams/lab/runcard-dc1-dc2-path.svg).

### Memory

About 26.2 GiB: 14 x 1.8 GiB + 1 GiB.

### Bring up

```
lab/up.sh --option dc1-dc2-path --lab-dir ~/labs/two
```

On a small host: `INFRAHUB_STOP="docker compose -p infrahub stop" lab/up.sh --option dc1-dc2-path`.

### What to test and what a pass looks like

`lab/up.sh` ends with a line starting `lab up`, with the same checks as the DC1 path lab for both DCs. Then follow
the two walks on the run card. Internet walk: the DC1 test host pings its gateway and the BGP sessions along the DC1
path are Established. DC1 to DC2 walk: the sessions from the DC1 super-spine to the DC1 DCI switch, between the two
DCI switches, and down the DC2 path to the DC2 leaf are Established, and the DC2 test host pings its gateway. A
routed ping from the DC1 test host to the DC2 test host crosses the DCI circuit.

### Teardown

`lab/down.sh --lab-dir ~/labs/two`

## Host

`ansible/lab-host.yml` prepares an Ubuntu 24.04 host: Docker, containerlab 0.79.0 from its release `.deb` and the
lab images. The cEOS image file comes from Arista and must already be on the host; it is imported only when its
sha256 matches. Copy the inventory and set four values in it: the host address, the user that runs the lab
(`lab_host_user`, root is refused), the path of the cEOS image file on the host (`lab_host_ceos_file`) and the image
tag (`lab_host_ceos_tag`). The tag must be `ceos:4.36.2F`, the image `lab/fullab/bringup_lab.yml` deploys. The role stops
if the file or the tag is empty; the example inventory holds placeholders only.

```
cp ansible/inventory.example.yml ansible/inventory.yml
ansible-playbook -i ansible/inventory.yml ansible/lab-host.yml \
  -e lab_host_ceos_sha256=<sha256 of the cEOS image file> -e lab_host_clab_sha256=<sha256 of the containerlab .deb>
```

A second run reports no changes.

## Deploy

This section describes the full lab; the other options run the same steps on their own selection of switches.

Start with an Infrahub that holds `objects/` and has run the three generators ([QUICKSTART.md](QUICKSTART.md)
steps 1 to 5). On the lab host, with this repository checked out and its Python environment active
(`infrahubctl` on the path):

```
export INFRAHUB_ADDRESS=http://<infrahub host>:8000
export INFRAHUB_API_TOKEN=<API token>
lab/up.sh --lab-dir ~/labs/lab1
```

`lab/up.sh --dry-run --lab-dir ~/labs/lab1` prints the commands and the checks without running or creating
anything. The lab directory must be new: cEOS leaves root-owned files in a lab directory, so a directory is never
reused. The script does this:

![What lab/up.sh does, in order](diagrams/lab-bringup.svg)

1. `lab.fullab.bringup fetch` reads devices, models, cables and access ports from Infrahub. `targets` lists the lab
   switches with their transforms and fails if Infrahub gives a count other than the option's (72 for the full lab).
2. Every lab switch is rendered with `infrahubctl render <transform> device=<switch>`.
3. `build` writes the topology input (its shape is in `lab/contracts/lab_topology_input.md`), `lab.fullab.isp_edge plan`
   writes the FRR files for the ISP containers, and `prep` writes the lab startup-configs. Each is the Infrahub
   render with two lab edits only: the lab user, and Management1 moved to its lab management address.
4. `tls` makes a new lab CA (`<lab dir>/tls/ca.pem`) and a certificate and key for each switch, with the switch's
   lab management address and its name in the certificate. The file names are the ones in the render's
   `management security` SSL profile, which come from Infrahub. Each switch gets its two files bound in at
   `/persist/secure/ssl/certs` and `/persist/secure/ssl/keys`, the directories EOS shows as `certificate:` and
   `sslkey:`, so they are there at first boot. Without them the profile is invalid and EOS stops serving eAPI.
   The CA key is never written to disk, and the certificates are valid for 30 days (`eapi_tls_cert_days` in
   `lab/fullab/bringup_lab.yml`).
5. `lab/clab_topology.py` writes `<lab_name>.clab.yml` and one cEOS interface mapping file per switch model.
6. `containerlab deploy` runs in two waves. Wave 1 is the border pods, the first pod with a test host and their
   super-spines; wave 2 is the full topology. If a deploy fails with containerlab's `send on closed channel` panic,
   the script retries it once with `--max-workers 8`.
7. After each wave, `ready`, `flags`, `version`, `tls-state` and `fabric-wait` check the nodes. `flags` sets three
   lab-only settings on every cEOS: accept input traffic (cEOS drops it by default), remove Docker's default routes,
   and the same input rule inside the management VRF. `fabric-wait` waits up to 1200 seconds for every underlay and
   overlay BGP session that has its peer in the lab. `tls-state` reads each switch over `docker exec`: the SSL
   profile must be valid and eAPI's HTTPS server must be running with that profile; any switch that fails stops the
   script.
8. `eapi-tls` calls `show version` over eAPI on every switch with certificate checks on, trusting only the lab
   CA, and prints OK or the failure for each switch. The other checks use `docker exec`, and eAPI from the lab host
   to the switches is not part of the pass condition, so by default this step only reports and never stops the
   script. Run `lab/up.sh --require-eapi` to make it a gate that fails when any switch does not answer or its
   certificate does not match its address. The certificates are placed on every switch either way.
9. `lab.fullab.isp_edge setup` brings up the BGP sessions of the FRR ISP containers.

Inputs, all optional except the token:

| Input | Default |
| --- | --- |
| `--option NAME` | `full`; or `one-switch`, `dc1-path`, `dc1-dc2-path` (`lab/options/NAME.yml`) |
| `--lab-dir DIR` | `~/labs/lab-<date>-<time>` |
| `--branch B` | `main` |
| `--mgmt-network FILE` | the subnet in `lab/fullab/bringup_lab.yml`; the file is JSON `{subnet, reserved}` |
| `--require-eapi` | off: the eAPI check only reports |
| `--topology-input FILE` | none: the topology input is built from Infrahub; with a file, that file is deployed instead |
| `INFRAHUB_ADDRESS` | `http://localhost:8000` |
| `EOS_USERNAME`, `EOS_PASSWORD`, `EOS_PASSWORD_HASH` | set all three or none; with none, user `lab` with a random password, kept in `<lab dir>/eos.env` (mode 600) |
| `CLAB` | `containerlab`; set `CLAB="sudo containerlab"` if your user cannot run it directly |
| `DEPLOY_TIMEOUT` | 2400 seconds per deploy |
| `RETRY_WORKERS` | 8 |
| `INFRAHUB_STOP` | none; a command run after the renders and before the deploy, for a host that cannot hold Infrahub and the lab at once, for example `docker compose -p infrahub stop` |

Containers are named `clab-<lab_name>-<node>`. Each tool prints `SUMMARY:` lines and a `RESULT <step>: PASS` or
`FAIL` line, and the script stops at the first failure.

Every switch with BGP boots in on-boot maintenance and leaves it by itself after the design value
`onboot_maintenance_duration_s` (2400 seconds in `objects/07-design.yml`). The failure tests end it on the switch
they restart. To end it earlier, the Ansible undrain does it, one switch at a time:

```
python3 -m lab.upgrade.inventory --address $INFRAHUB_ADDRESS --token-env INFRAHUB_API_TOKEN --branch main --design global --out inventory.upgrade.yml
ansible-playbook -i inventory.upgrade.yml ansible/drain.yml -e eos_drain_hosts_pattern=<host pattern> \
  -e eos_drain_action=undrain -e eos_drain_end_onboot=true
```

Two things need handling first: the generated inventory holds the switches' production management addresses, while the lab moves Management1 to a lab
address, so `ansible_host` must be changed to the lab addresses; and `ansible/drain.yml` checks the switch
certificates (`ansible_httpapi_validate_certs: true`), so your host must trust the lab CA in `<lab dir>/tls/ca.pem`.

## Tests

These tools are written for the full lab. Each test has a code, and each tool prints one `RESULT <code>: PASS` or `FAIL` line per test. Most tools have a
`plan` step (reads the renders and the topology, writes a plan), a `run` step and a `verdict` step that recomputes
the result offline from the saved output. Several tests read the `FabricDesign` values as `design.json`. This writes
every `FabricDesign` attribute from Infrahub into it (`global` is the design name in `objects/07-design.yml`):

```
python3 scripts/lab_design.py --address $INFRAHUB_ADDRESS --token-env INFRAHUB_API_TOKEN --branch main --design global --out design.json
```

Do not use `scripts/ci_day2_plan.py fetch` for this: it writes only the seven Day-2 push keys, and the failure,
traffic and monitoring tests stop on the keys it leaves out.

The codes group the tests: `T1` to `T3` are the pod failure-domain tests, `POD`, `XDC`, `TEN`, `NS` and `MTU` the
traffic tests (in a pod, across the DCs, between tenants, north-south, packet size), `FAIL` the failure tests, `CAC`
the change acceptance tests, `OPS` the Day-2 operations tests and `MON` the monitoring tests.
[lab-status.md](lab-status.md) lists results under the same codes; a `-` there marks a test that no tool in this
repository runs.

| Tool | Codes as printed | What it tests |
| --- | --- | --- |
| `lab/fullab/bringup.py` | `ready`, `version`, `fabric-wait`, `render-diff`, `fabric-verdict` | Every cEOS answers, every lab fabric session is Established, each booted config equals its render apart from the two lab edits, and the fabric post-checks pass |
| `lab/fullab/border_checks.py` | `BORDER` | Border post-checks: BGP underlay, overlay and numbered peers, BFD, remote VTEPs, Ethernet segments, VRF routes, for every check whose peer is in the lab |
| `lab/fullab/isp_edge.py` | `ISP <edge>` | ISP route limits on the edge switches against the FRR ISP containers |
| `lab/fullab/failure_domain.py` | `T1`, `T2`, `T3` | Cross-pod routed ping with captures (VNI, VTEPs, router MACs, TTL), which EVPN routes cross the pod boundary, and that host routes stop at the pod spines |
| `lab/fullab/traffic.py` | `POD-1` to `POD-3`, `XDC-1`, `XDC-2`, `TEN-1`, `NS-1`, `MTU-1` | Same-VLAN and routed traffic in a pod, a dual-homed host losing one link, traffic between the DCs, stretched VLANs, tenant isolation, north-south through the edge, MTU across VXLAN |
| `lab/fullab/failover.py` | `FAIL-1` to `FAIL-3` | Failure tests, see below |
| `lab/fullab/cac.py`, `lab/fullab/cac_lab.py` | `CAC-1`, `CAC-2 infrahub`, `CAC-2 lab`, `CAC-3` | A change in an Infrahub branch renders only the affected switches; merge, push and revert; the cabling seen by LLDP equals the cables in Infrahub |
| `lab/fullab/ops.py`, `lab/fullab/ops_infrahub.py` | `OPS-1` to `OPS-4`, `OPS-3 infrahub` | Day-2 push in waves with commit-confirm, rollback when verify fails, a new VLAN from Infrahub to a ping across pods, drift found and corrected |
| `lab/fullab/monitoring_rows.py` | `MON-1` to `MON-6` (in the `SUMMARY:` line) | gNMI and blackbox targets, no alerts on a healthy lab, the right alert for a BGP session down and a switch down, EVPN route counts |

Examples, for a lab built with `lab/up.sh --lab-dir ~/labs/lab1`. Load the lab switch user first:
`set -a; . ~/labs/lab1/eos.env; set +a`.

```
python3 -m lab.fullab.failure_domain plan --configs-dir ~/labs/lab1/rendered --topology ~/labs/lab1/lab_topology_input.json --out out/fd
python3 -m lab.fullab.failure_domain run --out out/fd
```

The traffic tests need more hosts than `lab/up.sh` deploys. `plan` places them on free access ports and writes
`lab_topology_traffic.json`: the deployed topology plus those hosts. cEOS only sees the interfaces present when it
boots, so the lab is deployed again with that file in a new directory, and `attach` then checks that the hosts are
up and their leaf ports are up.

```
python3 -m lab.fullab.traffic plan --configs-dir ~/labs/lab1/rendered --topology ~/labs/lab1/lab_topology_input.json --inventory ~/labs/lab1/inv.json --out out/traffic
lab/down.sh --lab-dir ~/labs/lab1
lab/up.sh --lab-dir ~/labs/lab2 --topology-input out/traffic/lab_topology_traffic.json
python3 -m lab.fullab.traffic attach --out out/traffic
python3 -m lab.fullab.traffic run --out out/traffic --rows POD-1,POD-2 --design design.json
```

After the redeploy, use `~/labs/lab2` in the other examples.

The full usage of each tool is at the top of its file.

A lab check before deploy runs on one cEOS container, or one FRR container, instead of the full lab. The subcommands
named `preproof` (`ops preproof`, `failover preproof`, `traffic bond-preproof` and `traffic xdc2-preproof`) are these
checks: they try a change's push, rollback, drift or host-bond steps on a single container before the full lab runs them.

## Failure tests

`lab/fullab/failover.py` stops one element on the path of a live flow between test hosts in two pods. It finds that
element with tcpdump while a timed ping runs (`lab/fullab/loss_meter.py`, one ping every 0.1 s), so the stopped switch
is always the one the traffic crosses.

| Code | Action | Loss limit (`FabricDesign` value) |
| --- | --- | --- |
| `FAIL-1` | `docker stop` of the pod spine on the path | `failover_max_loss_ms` |
| `FAIL-2` | EOS maintenance drain of that pod spine, wait until its neighbors route around it, then `docker stop` | `drain_max_loss_ms` |
| `FAIL-3` | `docker stop` of the super-spine on the path | `failover_max_loss_ms` |

Each test also restarts the switch and measures the loss until it has converged again. The switch boots in on-boot
maintenance; the test ends that drain and measures the loss again. A missing limit in `FabricDesign` fails the
test; there are no defaults.

```
python3 -m lab.fullab.failover plan --configs-dir ~/labs/lab1/rendered --topology ~/labs/lab1/lab_topology_input.json --design design.json --out out/failover
python3 -m lab.fullab.failover run --out out/failover --only FAIL-1,FAIL-2,FAIL-3
python3 -m lab.fullab.failover verdict --out out/failover
```

## Teardown

```
lab/down.sh --lab-dir ~/labs/lab1
```

It runs `containerlab destroy` with `--cleanup` on the lab's own topology file, removes the lab management network if
it is still there, and prints `RESULT down: FAIL` if a container of this lab is left (other labs on the host are
not counted). It then deletes the lab eAPI private keys in `<lab dir>/tls/<switch>/keys`; it does not follow a
symlinked `tls` directory, and it warns if a key cannot be deleted. Set `DOCKER="sudo docker"` if your user cannot
run docker directly. The rest of the lab directory is kept,
because cEOS leaves root-owned files in it; remove it as root if you need the space. Build the next lab in a new
directory. `--dry-run` prints the commands without running them.
