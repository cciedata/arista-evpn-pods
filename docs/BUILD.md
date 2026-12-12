# Build

This guide covers the whole build: the Infrahub stack, the schema, the two object sets, the generators, the checks,
the config renders, the offline render and the CI checks a change goes through. For the shortest path to one
rendered config, see [QUICKSTART.md](QUICKSTART.md).

![build order](diagrams/build-order.svg)

The build runs in this order; the checks on a proposed change sit beside it, not in it.

## 1. Stack

`docker-compose.yml` runs Infrahub as compose project `arista-pods`. The project name lets the scripts tell this
Infrahub from any other on the same host; `scripts/rebuild.py` refuses to reset a stack with another name.

| Service | Image (default) | Host port |
| --- | --- | --- |
| `infrahub-server` | Infrahub 1.11.2 | 8000 |
| `task-worker`, `task-manager` | Infrahub 1.11.2 | none |
| `database` | Neo4j 2026.05.0 community | 2004, 6362 |
| `task-manager-db` | PostgreSQL 18 alpine | none |
| `message-queue` | RabbitMQ 4.2.1 management | 15692 |
| `cache` | Redis 8.4.0 | none |

Only one Infrahub runs on a host at a time, because the host ports are fixed.

## 2. Python environment

Python 3.11 to 3.13. CI installs the dependencies from `pyproject.toml` with `uv`:

```
uv venv .venv && uv pip install --python .venv -r pyproject.toml
. .venv/bin/activate
```

This brings `infrahub-sdk[all]` (with `infrahubctl`), Jinja2, Nornir with its Infrahub plugin, and PyYAML. For the
tests, add `pytest pytest-timeout ansible-core` to the same install.

## 3. Fill in .env

```
cp .env.example .env
```

`.env` is git-ignored. Every `CHANGE_ME` needs a fresh value: UUIDs for the two tokens and the secret key, random
strings for the passwords. Do not reuse the fixed example values from Infrahub's own compose file. This fills them in:

```
python3 - <<'EOF'
import pathlib, re, secrets, uuid
p = pathlib.Path(".env")
t = p.read_text()
for k in ("INFRAHUB_INITIAL_ADMIN_TOKEN", "INFRAHUB_INITIAL_AGENT_TOKEN", "INFRAHUB_SECURITY_SECRET_KEY"):
    t = t.replace(f"{k}=CHANGE_ME", f"{k}={uuid.uuid4()}")
t = re.sub(r"=CHANGE_ME$", lambda m: "=" + secrets.token_hex(16), t, flags=re.M)
p.write_text(t)
EOF
```

Afterwards `grep -c '=CHANGE_ME$' .env` prints 0.

Two client settings sit at the end of `.env`: `PODS_INFRAHUB_ADDRESS` (empty means `http://localhost:8000`) and
`PODS_INFRAHUB_API_TOKEN` (empty means the admin token). They are not named `INFRAHUB_ADDRESS` and
`INFRAHUB_API_TOKEN` on purpose: Docker Compose reads `.env` too, and those names would reach the containers.

## 4. Start Infrahub and connect the client

```
docker compose up -d
curl -s http://localhost:8000/api/config
```

The second command returns JSON once the server is ready. `scripts/rebuild.py` waits on the same URL.

`infrahubctl` reads its server and token from `INFRAHUB_ADDRESS` and `INFRAHUB_API_TOKEN`, or from
`infrahubctl.toml` (copy `infrahubctl.toml.example`, which is git-ignored once copied):

```
export INFRAHUB_ADDRESS=http://localhost:8000
export INFRAHUB_API_TOKEN=<INFRAHUB_INITIAL_ADMIN_TOKEN from .env>
```

## 5. Schema

The schema is in `schemas/`: the base models in `schemas/base/` (DCIM, IPAM, location, organization), then
`locations.yml` (sites and halls), `fabric.yml` (pod types, pods, VRFs, segment templates, segments, switch pairs,
ESI pairs, stretched segment approvals), `design.yml` (the single `FabricDesign` object that holds the design values)
and `cabling.yml`. Load them in one call, because the files refer to each other:

```
infrahubctl schema load schemas/base schemas/locations.yml schemas/fabric.yml schemas/design.yml schemas/cabling.yml --wait 60
```

## 6. Objects: lab set or scale set

`objects/` holds everything the generators read. The files load in name order:

| File | Holds |
| --- | --- |
| `00-groups-config.yml`, `00-groups.yml` | The eight config target groups and `config-sync-targets` (the target of the `config_targets` generator); the pod generator target groups |
| `00-platform.yml`, `01-device-types.yml` | EOS platform and the switch models with their port lists |
| `02-blocks.yml`, `03-sites.yml` | Address blocks, the two sites and their halls |
| `04-pod-types.yml` | Pod types: border (10 switches), lab (12), server (36) |
| `05-vrfs.yml`, `06-segment-templates.yml` | VRFs and the VLAN/subnet set every pod copies |
| `07-design.yml` | The `FabricDesign` values: counts, ports, ranges, timers, monitoring |
| `08-lab-pods.yml` | Five pods: `DC1-BORDER`, `DC1-POD01`, `DC1-POD02`, `DC2-BORDER`, `DC2-POD01` |
| `09-stretch-approvals.yml` | Approved stretched segments |

```
infrahubctl object load objects/
```

This is the lab set: the 72 switches that the cEOS lab runs. It has one pod of each kind, and every other pod is a copy of one of them. For the full fabric, load the scale overlay after it. It retypes `DC1-POD02` from
lab to server and adds the other server pods, so each DC has 13 pods in 4 halls plus its border pod: 462 switches
per DC, 924 in total.

```
infrahubctl object load objects-scale/
```

Load `objects-scale/` again after every later load of `objects/` on a scale instance, before you run a generator.
Otherwise `objects/` sets `DC1-POD02` back to a lab pod.

You can see both sets without Infrahub. This plans every pod offline and prints one row per pod and the totals:

```
python scripts/scale_plan.py                          # lab set: total 96 devices, 72 switches
python scripts/scale_plan.py --overlay objects-scale  # scale set: total 948 devices, 924 switches
```

The device totals include the firewall and ISP stand-ins, which are modelled but are not switches.

## 7. Generators

Three generator definitions in `.infrahub.yml`, run in this order:

1. `pod_central` runs `generators/pod_site.py` on the border pods. It writes the DC's central part: the 8
   super-spines, the border pod switches, the firewall and ISP stand-ins and, in the DC with the higher index, the
   DCI links between the DCs.
2. `pod_site` runs the same generator on the server and lab pods: pod spines, leaf pairs, racks, links up to the
   super-spines and the pod's segments. A pod run stops if its DC's super-spines are missing.
3. `config_targets` runs once on the `FabricDesign` object and sets the members of every config target group to
   exactly the switches of that role.

Each run takes the pod or design name. For the lab set:

```
(
  set -e
  for b in DC1-BORDER DC2-BORDER; do infrahubctl generator pod_central pod=$b --branch main --path .; done
  for p in DC1-POD01 DC1-POD02 DC2-POD01; do infrahubctl generator pod_site pod=$p --branch main --path .; done
  infrahubctl generator config_targets design=global --branch main --path .
  echo "generators: all done"
)
```

The pod names and types are in `objects/08-lab-pods.yml` and, for the scale set, `objects-scale/09-scale-pods.yml`;
run `pod_central` on every pod of type `border` and `pod_site` on every other pod. The design name is in
`objects/07-design.yml`. A run without its `pod=` or `design=` value stops with
`AttributeError: 'InfrahubNode' object has no attribute 'pod'`.

The plan itself is `generators/pod_plan.py`: pure functions with no SDK calls and no design values. Every count,
port, model, prefix length and ASN or VNI stride comes from the query reply. A missing or out-of-range value stops
the run with an error; nothing is filled in. Every write is an upsert, so a second run changes nothing.

## 8. Checks

`checks/pod_checks.py` holds two checks, each defined twice in `.infrahub.yml` (once for the border pods, once for
the other pods), one run per pod:

- `PodValuesCheck`: every value the pod plan needs is present and in range. It uses the plan's own rules, so the
  check and the generator cannot disagree.
- `PodCablingCheck`: every cable of the pod joins two existing interfaces, is one planned link of the pod, and each
  end has the interface role the plan gives that port.

Infrahub runs check definitions on a proposed change once the repository is added to Infrahub as a Git
repository. This repository has no command or script that adds it; do that in the Infrahub UI or API. The tests run
the same check logic offline (`tests/test_infrahub_checks.py`, `tests/test_fabric_checks.py`).

## 9. Transforms and artifacts

Each switch role has one Jinja2 transform (`templates/<role>_config.j2`) and one artifact definition named
`startup-config`. The query each transform uses is in `queries/`.

| Transform | Query | Config target group |
| --- | --- | --- |
| `leaf_config` | `leaf_config` | `leaf-config-targets` |
| `pod_spine_config` | `pod_spine_config` | `pod-spine-config-targets` |
| `super_spine_config` | `super_spine_config` | `super-spine-config-targets` |
| `border_leaf_config` | `border_pod_config` | `border-leaf-config-targets` |
| `service_leaf_config` | `border_pod_config` | `service-leaf-config-targets` |
| `dci_config` | `border_pod_config` | `dci-config-targets` |
| `edge_config` | `border_pod_config` | `edge-config-targets` |
| `dmz_config` | `border_pod_config` | `dmz-config-targets` |

Render one switch:

```
infrahubctl render leaf_config device=DC1-POD01-L1 --branch main --out DC1-POD01-L1.cfg
```

Secrets are never in a render. The line `__VAULT_INCLUDE_AAA_SECRETS__` marks where they are filled in when the
config is delivered.

### Diagrams

Draw every view from Infrahub (needs Graphviz `dot` for the SVG files):

```
python -m diagrams --design global --out diagrams-out
```

`--view` picks one of `physical`, `underlay`, `overlay`, `tenancy`, `services`, `management` (default `all`), and
`--pod DC1-POD01` limits the run to one pod and its hall and DC. Each view is written under `diagrams-out/<view>/`.
The run stops with exit code 1, and writes nothing, when a page does not match the Infrahub reply. What each view
shows is in [DESIGN.md](DESIGN.md#diagrams).

## 10. Rebuild from empty

`scripts/rebuild.py` runs steps 5, 6, 7 and 9 from `.infrahub.yml` and compares the renders with a directory of
earlier renders. `plan` prints the steps without running anything:

```
python scripts/rebuild.py plan
```

For the lab set it prints 17 steps: the schema load, the object load, one generator run per target (two border pods,
three lab pods and the design, with the names read from the member groups in `objects/`), one render step per
artifact definition, and the compare. A render step runs once per member of its config target group, with
`device=<name>` and one `<name>.cfg` per switch; the members are read from Infrahub after the generators ran, so the
plan shows them as `device=<each member of leaf-config-targets>`. `run` executes the steps:

```
python scripts/rebuild.py run --address http://localhost:8000 --token-env INFRAHUB_API_TOKEN --wait 600 \
  --timeout 900 --out <new empty dir> --baselines <dir of earlier renders> --log-dir <log dir> [--reset]
```

For the lab set, `--out` gets 72 files. Use the `--out` directory of an earlier run as `--baselines`: the compare
lists every file that was added, is missing or changed, and passes only when there is none.

On a first run there are no earlier renders. Pass the same directory as `--out` and `--baselines`; the compare then
passes only if every step ran, and that directory becomes the baseline for later runs:

```
python scripts/rebuild.py run --address http://localhost:8000 --token-env INFRAHUB_API_TOKEN --wait 600 \
  --timeout 900 --out rebuild-1 --baselines rebuild-1 --log-dir rebuild-1-logs
python scripts/rebuild.py run --address http://localhost:8000 --token-env INFRAHUB_API_TOKEN --wait 600 \
  --timeout 900 --out rebuild-2 --baselines rebuild-1 --log-dir rebuild-2-logs
```

`tests/expected-configs/` is not a full baseline: it holds 32 switches, two of them test variants
(`DC1-POD01-L1-TACACS2`, `DC1-POD01-S1-STRETCHED`) that Infrahub does not render, so a compare against it reports
the other 42 switches as added. To check those 30 switches against the repository, compare the files one by one, for
example `cmp rebuild-1/DC1-POD01-L1.cfg tests/expected-configs/DC1-POD01-L1.cfg`. The token is read from
the named variable and is never written to a command line or a log. `--reset` first runs `docker compose down -v`
and `up -d` on project `arista-pods` only. `compare` alone checks two directories:
`python scripts/rebuild.py compare --rendered DIR --baselines DIR`.

## 11. Offline render

GitHub-hosted runners cannot reach Infrahub, so the repository renders a fixed device set offline:

- `tests/fixtures/config_<device>.json` holds, for 32 switches, what the device's config query returns: the 12
  switches of `DC1-POD01` plus two variants of them, the 8 super-spines of DC1, and switch 1 of each border pod
  role in each DC. `scripts/build_config_fixtures.py` builds these
  files from `objects/` and the generator plans, and checks each against the query's field set.
- `tests/render_harness.py` renders a fixture with the same Jinja2 settings and filters as Infrahub, with strict
  undefined values, so a missing value fails the render.
- `tests/expected-configs/<device>.cfg` are the 32 checked-in baselines. `tests/test_templates.py` fails when a
  render differs from its baseline or a fixture is out of date.

```
python scripts/build_config_fixtures.py --check       # exit 0: fixtures match objects/ and the plans
python scripts/ci_render_all.py offline --out rendered  # render-all offline: 32 config(s) in rendered
python tests/render_harness.py leaf_config tests/fixtures/config_DC1-POD01-L1.json
```

When you change a template, a query, `objects/` or a generator plan, run `build_config_fixtures.py` without
`--check` to rebuild the fixtures, then review and update the baselines.

## 12. CI checks on a change

![build ci](diagrams/build-ci.svg)

The three checks of a pull request must pass before the merge, and the merge starts the build that stores the rendered configs.

| Workflow | Job | What it does |
| --- | --- | --- |
| `tests.yml` | `offline` | Every push and pull request: the full offline test suite with Python 3.12 |
| `pr-checks.yml` | `branch-current` | The pull request head must contain the current tip of `main` (`scripts/ci_branch_current.py`) |
| `pr-checks.yml` | `render-diff` | Renders the fixture set from the base and the head checkout and reports every config line that changed |
| `build.yml` | `render` | On every push to `main`: renders the fixture set and uploads it as artifact `rendered-configs-<sha>` |

The `render-diff` report goes into the job summary (`render-diff.md`) and the `render-diff` artifact, with one diff
per changed switch. A changed line is information, not a failure. The job fails when a render fails on either side,
when a side renders nothing, or when the set of fixture devices differs between the two sides. If you add or remove
a fixture on purpose, put the label `render-set-change` on the pull request.

To run the same checks locally:

```
PYTHONPATH=. python -m pytest -q -p no:cacheprovider --timeout=120 --deselect tests/test_templates.py::test_removing_any_value_fails
python scripts/ci_branch_current.py --base origin/main --head HEAD
python scripts/ci_render_diff.py --base <base checkout> --head <head checkout> --out render-diff
python scripts/ci_render_all.py offline --out rendered-configs
```
