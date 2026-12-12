# Quickstart

This guide takes you from a fresh clone to one rendered switch config: the startup-config of leaf `DC1-POD01-L1`.
It uses the data set in `objects/`: the 72 switches that the cEOS lab runs. The other pods are copies of those, and
the same steps build all 924 switches once you also load `objects-scale/`. The full build, with that data set and the
checks, is in [BUILD.md](BUILD.md).

## Prerequisites

- A Linux or macOS host with Docker and Docker Compose v2.
- Python 3.11, 3.12 or 3.13 (`pyproject.toml`). CI uses 3.12.
- `uv` to install the Python dependencies, as CI does (`pip install uv`).
- Free port 8000 on the host. Infrahub listens there.

`docker-compose.yml` pulls these images by default: Infrahub 1.11.2, Neo4j 2026.05.0 community, RabbitMQ 4.2.1,
Redis 8.4.0 and PostgreSQL 18. The Python side needs `infrahub-sdk[all]` 1.21.1 or later, which provides the
`infrahubctl` command.

## 1. Install

```
git clone https://github.com/cciedata/arista-evpn-pods
cd arista-evpn-pods
uv venv .venv && uv pip install --python .venv -r pyproject.toml
. .venv/bin/activate
```

Expected: `infrahubctl --help` prints its list of commands.

## 2. Render offline first

You can render configs before Infrahub runs. The repository keeps one query reply per test switch in
`tests/fixtures/config_<device>.json`, and this command renders each one with its template:

```
python scripts/ci_render_all.py offline --out rendered
```

Expected: `render-all offline: 32 config(s) in rendered`, and one `<device>.cfg` per switch in `rendered/`.
`rendered/DC1-POD01-L1.cfg` is 1588 lines and starts with `hostname DC1-POD01-L1`.

## 3. Start Infrahub

```
cp .env.example .env
```

Replace every `CHANGE_ME` in `.env` with a fresh value. [BUILD.md step 3](BUILD.md#3-fill-in-env) has a short
script that does it. Do not reuse the example tokens from Infrahub's own compose file. Then:

```
docker compose up -d
```

Expected: the containers of compose project `arista-pods` start, and once the server is ready
`curl -s http://localhost:8000/api/config` returns JSON. The web UI is on http://localhost:8000.

Point `infrahubctl` at this instance. Use the admin token you put in `.env`:

```
export INFRAHUB_ADDRESS=http://localhost:8000
export INFRAHUB_API_TOKEN=<INFRAHUB_INITIAL_ADMIN_TOKEN from .env>
```

## 4. Load the schema and the objects

```
infrahubctl schema load schemas/base schemas/locations.yml schemas/fabric.yml schemas/design.yml schemas/cabling.yml --wait 60
infrahubctl object load objects/
```

Expected: both commands end without errors. In the UI you now see two sites, DC1 and DC2, and five pods:
`DC1-BORDER`, `DC1-POD01`, `DC1-POD02`, `DC2-BORDER` and `DC2-POD01`.

## 5. Run the generators

The generators run once per pod, then once for the design. Run them in this order: the border pods come first
because their run creates the super-spines that the other pods connect to.

```
(
  set -e
  for b in DC1-BORDER DC2-BORDER; do infrahubctl generator pod_central pod=$b --branch main --path .; done
  for p in DC1-POD01 DC1-POD02 DC2-POD01; do infrahubctl generator pod_site pod=$p --branch main --path .; done
  infrahubctl generator config_targets design=global --branch main --path .
  echo "generators: all done"
)
```

The pod names and pod types are in `objects/08-lab-pods.yml` (border pods have type `border`), and the design name
`global` is in `objects/07-design.yml`. This lists the pods with their types:

```
grep -o '"name": "[^"]*"\|"pod_type": "[^"]*"' objects/08-lab-pods.yml | paste - -
```

Each generator needs its `pod=` or `design=` value. Without it, it stops with
`AttributeError: 'InfrahubNode' object has no attribute 'pod'`. The block runs in a subshell with `set -e`, so the
first failing run stops the whole block and your terminal stays open; it then ends without the line
`generators: all done`. Later pods need the earlier ones, so fix that failure first. Keep the block as it is: adding
`&&` or `||` after the closing bracket switches `set -e` off inside it.

Expected: `generators: all done`. Infrahub now holds the 72 switches with their interfaces, cables and addresses,
and every switch is a member of one config target group (for example `leaf-config-targets`).

## 6. Render one switch

```
infrahubctl render leaf_config device=DC1-POD01-L1 --branch main --out DC1-POD01-L1.cfg
```

Expected: `DC1-POD01-L1.cfg` holds the EOS startup-config of that leaf, starting with `hostname DC1-POD01-L1`. The
line `__VAULT_INCLUDE_AAA_SECRETS__` is a marker, not an error: secrets are filled in when a config is delivered,
never stored in Infrahub or in the repository. The offline render (`tests/render_harness.py`) is built to give the
same bytes as Infrahub's render, so this should print nothing. The lab compared the two: its Infrahub renders in
`configs/lab/` match the offline renders, except for the eAPI SSL profile lines that were added to the templates
afterwards ([configs/lab/README.md](../configs/lab/README.md)). Check your render:

```
diff DC1-POD01-L1.cfg rendered/DC1-POD01-L1.cfg
```

Other roles use other transforms: `pod_spine_config`, `super_spine_config`, `border_leaf_config`,
`service_leaf_config`, `dci_config`, `edge_config` and `dmz_config`. The list is in `.infrahub.yml`.

## Stop

```
docker compose down
```

Add `-v` to also delete the Infrahub data.
