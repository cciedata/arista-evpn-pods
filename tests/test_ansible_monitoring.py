"""Static checks for the monitoring deploy (ansible/monitoring.yml, role monitoring_stack). The role's derived values
(vars/main.yml) and the compose template are evaluated with jinja2 against files rendered by the monitoring package
from the M3 fixtures (tests/test_monitoring.py). Each rule has a negative control on a mutated copy. The syntax check
skips only when ansible is not installed."""
from __future__ import annotations

import copy
import fnmatch
import importlib.util
import json
import posixpath
import re
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

from monitoring import evpn, probes, render, targets
from monitoring.design import monitoring_addresses
from tests.test_ansible_syntax import shell_task_problems
from tests.test_monitoring import OOB, SENTINEL, design_from_objects, node, reply_for
from monitoring.design import parse_design

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / "ansible"
ROLE = ANSIBLE / "roles" / "monitoring_stack"
PLAY = ANSIBLE / "monitoring.yml"
INVENTORY = ANSIBLE / "inventory.monitoring.example.yml"
TASKS = ROLE / "tasks" / "main.yml"
HANDLERS = ROLE / "handlers" / "main.yml"
DEFAULTS = ROLE / "defaults" / "main.yml"
VARS = ROLE / "vars" / "main.yml"
COMPOSE = ROLE / "templates" / "compose.yml.j2"
ROLE_FILES = (TASKS, HANDLERS, DEFAULTS, VARS, COMPOSE)
HAVE_ANSIBLE = importlib.util.find_spec("ansible") is not None and shutil.which("ansible-playbook") is not None


def load(p: Path):
    return yaml.safe_load(p.read_text())


def walk(tasks: list[dict]):
    for t in tasks:
        yield t
        for key in ("block", "rescue", "always"):
            if key in t:
                yield from walk(t[key])


# ---------------------------------------------------------------- jinja2 evaluation of the role
def jenv(files: dict[str, str]) -> jinja2.Environment:
    """jinja2 with the few Ansible filters and the file lookup the role's vars and template use."""
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["from_yaml"] = yaml.safe_load
    env.filters["from_json"] = json.loads
    env.filters["to_json"] = json.dumps
    env.filters["flatten"] = lambda seq: [x for s in seq for x in (s if isinstance(s, list) else [s])]  # one level
    env.globals["lookup"] = lambda kind, key: (files[key].rstrip("\n")  # the file lookup strips the final newline
                                               if kind == "ansible.builtin.file" else f"env:{key}")
    env.filters["dirname"] = posixpath.dirname
    env.filters["basename"] = posixpath.basename
    env.globals["query"] = lambda kind, pattern: (  # fileglob over the rendered files (a list, like query())
        [k for k in files if fnmatch.fnmatch(k, pattern)] if kind == "ansible.builtin.fileglob" else [])
    return env


def role_vars(ctx: dict, files: dict[str, str]) -> dict:
    """defaults + operator inputs + vars/main.yml, resolved the way Ansible resolves them (lazily, by name)."""
    env = jenv(files)
    raw = {**load(DEFAULTS), **ctx, **load(VARS)}
    done: dict = {}

    def get(name):
        if name in done:
            return done[name]
        v = raw[name]
        if isinstance(v, str) and "{{" in v:
            names = {n for n in raw if re.search(rf"\b{n}\b", v)} - {name}
            expr = v.strip()
            if expr.startswith("{{") and expr.endswith("}}") and expr.count("{{") == 1:
                v = env.compile_expression(expr[2:-2])(**{n: get(n) for n in names})
            else:
                v = env.from_string(v).render(**{n: get(n) for n in names})
        done[name] = v
        return v
    return {n: get(n) for n in raw}


def operator_inputs(folder: str = "/r", design: dict | None = None) -> dict:
    d = design or {}
    return {"monitoring_stack_rendered_dir": folder, "monitoring_stack_targets_file": f"{folder}/targets.yaml",
            "monitoring_stack_env_file": "/outside/gnmic.env", "monitoring_stack_network": "qnet",
            "monitoring_stack_dir": "/srv/qmon", "monitoring_stack_gnmic_image": d.get("gnmic_image", "qimg/a:q1"),
            "monitoring_stack_prometheus_image": d.get("prometheus_image", "qimg/b:q2"),
            "monitoring_stack_probe_targets_file": f"{folder}/probe-targets.yml",
            "monitoring_stack_blackbox_image": d.get("monitoring_blackbox_image", "qimg/c:q3"),
            "monitoring_stack_grafana_image": d.get("grafana_image", "qimg/d:q4"),
            "monitoring_stack_evpn_exporter_image": d.get("monitoring_evpn_exporter_image", "qimg/e:q5"),
            "monitoring_stack_alertmanager_image": d.get("monitoring_alertmanager_image", "qimg/g:q7"),
            "monitoring_stack_pushgateway_image": d.get("monitoring_pushgateway_image", "qimg/f:q6"),
            "monitoring_stack_grafana_admin_password": "{{ lookup('ansible.builtin.env', 'GRAFANA_ADMIN_PASSWORD') }}"}


def rendered(design: dict, site: str, edges: list[dict], folder: str = "/r") -> dict[str, str]:
    files = {f"{folder}/{n}": t for n, t in render.render_all(design, site).items()}
    files[f"{folder}/targets.yaml"] = yaml.safe_dump(targets.build_targets(edges, design), sort_keys=False)
    devs = targets.monitored_devices(edges, design)
    files[f"{folder}/probe-targets.yml"] = yaml.safe_dump(  #; every test device runs EVPN (MON-6)
        evpn.mark_targets(probes.probe_targets(devs, design), design, {n for n, _, _ in devs}), sort_keys=False)
    return files


def devices(design: dict) -> list[dict]:
    p = design["monitoring_platform"]
    return [node("DC1-L1", platform=p), node("DC1-L2", addr="10.0.0.2/24", platform=p),
            node("DC1-S1", role="pod_spine", addr="10.0.0.3/24", platform=p),
            node("DC1-SS1", pod=None, role="super_spine", addr="10.0.0.4/24", platform=p),
            node("DC2-L1", site="DC2", hall="DC2-H1", pod="DC2-POD01", addr="10.1.0.1/24", platform=p)]


def compose_for(design: dict, site: str, edges: list[dict] | None = None) -> tuple[dict, dict]:
    files = rendered(design, site, devices(design) if edges is None else edges)
    v = role_vars(operator_inputs(design=design), files)
    text = jenv(files).from_string(COMPOSE.read_text()).render(**v)
    return yaml.safe_load(text), v


@pytest.fixture(scope="module")
def sentinel():
    return parse_design(reply_for(SENTINEL, OOB))


@pytest.fixture(scope="module")
def real():
    return parse_design(reply_for(copy.deepcopy(design_from_objects()), {"S": "10.200.0.0/16"}))


# ---------------------------------------------------------------- rules
def pinned(image: str) -> bool:
    """name:tag with a tag that is not 'latest' and no template left in it."""
    if not isinstance(image, str) or "{{" in image or "<" in image or "@" in image:
        return False
    name, _, tag = image.rpartition(":")
    return bool(name) and "/" not in tag and tag not in ("", "latest")


def image_problems(compose: dict) -> list[str]:
    return [f"{s}: {c.get('image')!r} not pinned" for s, c in compose["services"].items() if not pinned(c.get("image"))]


SECRET_RE = re.compile(r"(?i)(password|passwd|secret|token)[\w]*\s*[:=]\s*(?P<v>[^\s#]+)")


def secret_literals(text: str) -> list[str]:
    """key: value pairs that look like a secret and whose value is a literal (not empty, a template, a placeholder,
    a variable or an env var name)."""
    bad = []
    for m in SECRET_RE.finditer(text):
        v = m.group("v").strip("'\",")
        if not v or v.startswith(("{{", "<", "$")) or v in ("true", "false") or re.fullmatch(r"[A-Z_]+|\w+\.\w+.*|"
                                                                                                 r"monitoring_stack_\w+", v):
            continue
        bad.append(m.group(0))
    return bad


def design_literals(text: str, design: dict) -> list[str]:
    """Design values (ports, images, addresses, paths, intervals) written into role text."""
    vals = set()

    def collect(o):
        if isinstance(o, dict):
            for x in o.values():
                collect(x)
        elif isinstance(o, list):
            for x in o:
                collect(x)
        elif isinstance(o, int) and not isinstance(o, bool) and o >= 1000:
            vals.add(str(o))
        elif isinstance(o, str) and re.search(r"[\d/:]", o) and len(o) >= 4:
            vals.add(o)
    collect(design)
    return sorted(v for v in vals if re.search(rf"(?<![\w./-]){re.escape(v)}(?![\w./-])", text))


# ---------------------------------------------------------------- tests: files and syntax
def test_role_files_present_and_parse() -> None:
    for p in (PLAY, INVENTORY, TASKS, HANDLERS, DEFAULTS, VARS):
        assert load(p) is not None, p
    assert COMPOSE.is_file()
    assert load(PLAY)[0]["roles"] == ["monitoring_stack"]


@pytest.mark.skipif(not HAVE_ANSIBLE, reason="ansible is not installed")
def test_syntax_check_passes() -> None:
    r = subprocess.run(["ansible-playbook", "--syntax-check", "-i", str(INVENTORY), str(PLAY)], cwd=ROOT,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(not HAVE_ANSIBLE, reason="ansible is not installed")
def test_syntax_check_fails_on_a_broken_role(tmp_path: Path) -> None:  # negative control
    shutil.copytree(ANSIBLE, tmp_path / "ansible")
    t = tmp_path / "ansible/roles/monitoring_stack/tasks/main.yml"
    t.write_text(t.read_text() + "\n- name: broken\n  ansible.builtin.no_such_module_xyz: {}\n")
    r = subprocess.run(["ansible-playbook", "--syntax-check", "-i", str(tmp_path / "ansible/inventory.monitoring.example.yml"),
                        str(tmp_path / "ansible/monitoring.yml")], capture_output=True, text=True)
    assert r.returncode != 0


# ---------------------------------------------------------------- idempotency
def test_every_command_task_reports_change_only_when_it_changes() -> None:
    assert shell_task_problems(list(walk(load(TASKS)))) == []
    assert shell_task_problems(load(HANDLERS)) == []
    tasks = list(walk(load(TASKS)))
    up = next(t for t in tasks if t.get("name") == "Start the stack")
    assert "Recreated" in str(up["changed_when"]) and "Started" in str(up["changed_when"])  # "Running" is no change
    checks = [t for t in tasks if "ansible.builtin.command" in t and t is not up]
    assert checks and all(t["changed_when"] is False for t in checks)


def test_idempotency_rule_catches_a_bare_command() -> None:  # negative control
    tasks = copy.deepcopy(load(TASKS))
    tasks.append({"name": "bare", "ansible.builtin.command": "docker ps"})
    assert shell_task_problems(list(walk(tasks))) == ["bare"]


def test_config_changes_restart_only_the_service_that_reads_them() -> None:
    notify = {t["name"]: t.get("notify") for t in walk(load(TASKS)) if "notify" in t}
    handlers = {h["name"]: h for h in load(HANDLERS)}
    assert set(sum(([n] if isinstance(n, str) else n for n in notify.values()), [])) <= set(handlers)
    names = " ".join(notify)
    assert "gNMIc" in names and "Prometheus" in names and "Grafana" in names
    flush = [t for t in walk(load(TASKS)) if t.get("ansible.builtin.meta") == "flush_handlers"]
    order = [t.get("name") for t in walk(load(TASKS))]
    assert flush and order.index("Start the stack") < order.index(flush[0]["name"]) < order.index("Wait for Prometheus ready")


# ---------------------------------------------------------------- template render with the M3 fixtures
def test_compose_values_come_from_rendered_files(sentinel) -> None:
    c, v = compose_for(sentinel, "QS1")
    addr = monitoring_addresses(sentinel, "QS1")
    s = c["services"]
    assert s["gnmic"]["image"] == "qimg/a:q1" and s["prometheus"]["image"] == "qimg/b:q2"
    assert s["gnmic"]["networks"]["monitoring_net"]["ipv4_address"] == addr["gnmic"]
    assert s["prometheus"]["networks"]["monitoring_net"]["ipv4_address"] == addr["prometheus"]
    assert c["networks"]["monitoring_net"] == {"name": "qnet", "external": True}
    assert "/qdir/qtargets.yaml" in " ".join(s["gnmic"]["volumes"])  # loader path from gnmic.yaml
    assert "/qdash" in " ".join(s["grafana"]["volumes"])  # dashboard provider path
    assert s["prometheus"]["command"][-2:] == ["--storage.tsdb.retention.time=77d", "--web.listen-address=:61236"]
    assert v["monitoring_stack_prometheus_port"] == "61236" and v["monitoring_stack_gnmic_port"] == "61235"
    assert v["monitoring_stack_gnmic_metrics_path"] == "/qmetrics" and v["monitoring_stack_datasource_uid"] == "quid"
    assert v["monitoring_stack_target_count"] == 5 and v["monitoring_stack_scrape_target_count"] == 1
    assert v["monitoring_stack_metric_prefix"] == "qprefix"
    assert s["gnmic"]["env_file"] == ["gnmic.env"] and s["grafana"]["env_file"] == ["grafana.env"]


def test_compose_with_real_design_pins_design_images(real) -> None:
    c, v = compose_for(real, "S")
    assert c["services"]["gnmic"]["image"] == real["gnmic_image"]
    assert c["services"]["prometheus"]["image"] == real["prometheus_image"]
    assert c["services"]["blackbox"]["image"] == real["monitoring_blackbox_image"]
    assert c["services"]["grafana"]["image"] == real["grafana_image"]                 #
    assert v["monitoring_stack_grafana_admin_user"] == real["grafana_admin_user"]
    assert str(v["monitoring_stack_grafana_port"]) == str(real["grafana_listen_port"])
    assert image_problems(c) == []
    assert v["monitoring_stack_gnmic_hostport"] == f"{monitoring_addresses(real, 'S')['gnmic']}:" \
                                                   f"{real['gnmic_prometheus_output']['listen_port']}"


def test_ipv6_addresses_lose_their_brackets(sentinel) -> None:
    v6 = {**sentinel, "site_oob_blocks": {"QS1": "fd00:0:0:0::/48"}, "oob_block_prefix_length": 48,
          "oob_subnet_prefix_length": 56}
    c, v = compose_for(v6, "QS1")
    assert v["monitoring_stack_gnmic_address"] == monitoring_addresses(v6, "QS1")["gnmic"]
    assert "ipv6_address" in c["services"]["gnmic"]["networks"]["monitoring_net"]
    assert c["services"]["blackbox"]["networks"]["monitoring_net"]["ipv6_address"] == \
        monitoring_addresses(v6, "QS1")["blackbox"]


def test_pin_rule_catches_unpinned_images(sentinel) -> None:  # negative control
    c, _ = compose_for(sentinel, "QS1")
    for bad in ("prom/prometheus", "prom/prometheus:latest", "<FabricDesign.gnmic_image>", "reg:5000/img"):
        c["services"]["gnmic"]["image"] = bad
        assert image_problems(c) == [f"gnmic: {bad!r} not pinned"], bad


def test_image_inputs_have_no_default() -> None:
    d = load(DEFAULTS)
    assert d["monitoring_stack_gnmic_image"] == "" and d["monitoring_stack_prometheus_image"] == ""
    assert d["monitoring_stack_grafana_image"] == ""                                     #
    assert "monitoring_stack_grafana_admin_user" not in d and "monitoring_stack_grafana_port" not in d
    asserts = " ".join(str(t["ansible.builtin.assert"]["that"]) for t in walk(load(TASKS)) if "ansible.builtin.assert" in t)
    assert d["monitoring_stack_blackbox_image"] == "" and d["monitoring_stack_probe_targets_file"] == ""
    for var in ("monitoring_stack_gnmic_image", "monitoring_stack_prometheus_image", "monitoring_stack_grafana_image",
                "monitoring_stack_blackbox_image", "monitoring_stack_probe_targets_file"):
        assert var in asserts


# ---------------------------------------------------------------- no design literals, no secrets
def test_no_design_literal_in_role_or_play(real) -> None:
    found = {str(p.relative_to(ROOT)): design_literals(p.read_text(), real) for p in (*ROLE_FILES, PLAY, INVENTORY)}
    assert {k: v for k, v in found.items() if v} == {}


def test_design_literal_scan_catches_a_planted_port(real) -> None:  # negative control
    assert design_literals("image: prom/prometheus:v3.5.0\nport: 9804\npath: /app/targets.yaml\n", real) == [
        "/app/targets.yaml", "9804", "prom/prometheus:v3.5.0"]


def test_no_secret_literals() -> None:
    found = {str(p.relative_to(ROOT)): secret_literals(p.read_text()) for p in (*ROLE_FILES, PLAY, INVENTORY)}
    assert {k: v for k, v in found.items() if v} == {}
    assert "lookup('ansible.builtin.env', 'GRAFANA_ADMIN_PASSWORD')" in INVENTORY.read_text()


def test_secret_scan_catches_a_planted_password() -> None:  # negative control
    assert secret_literals("monitoring_stack_grafana_admin_password: hunter2\n") != []
    assert secret_literals("GF_SECURITY_ADMIN_PASSWORD='s3cret'\n") != []
    assert secret_literals("pw: \"{{ lookup('ansible.builtin.env', 'X') }}\"\n") == []


SECRET_FILES = ("Copy the collector login env file", "Write the Grafana admin env file")


def secret_task_problems(tasks: list[dict]) -> list[str]:
    """Env files must be mode 600 without diff; every task that touches the admin password must be no_log."""
    by_name = {t.get("name"): t for t in walk(tasks)}
    bad = []
    for name in SECRET_FILES:
        t = by_name.get(name)
        if t is None:
            bad.append(f"{name}: missing")
        elif (t.get("ansible.builtin.copy") or {}).get("mode") != "0600" or t.get("no_log") is not True \
                or t.get("diff") is not False:
            bad.append(f"{name}: not mode 0600 / no_log / diff false")
    bad += [t.get("name", "?") for t in walk(tasks)
            if "grafana_admin_password" in json.dumps(t) and t.get("no_log") is not True and t.get("name") not in SECRET_FILES]
    return bad


def test_secret_files_are_mode_600_and_never_logged() -> None:
    assert secret_task_problems(load(TASKS)) == []


def test_secret_rule_catches_a_logged_secret() -> None:  # negative control
    for name, key, value in ((SECRET_FILES[1], "no_log", False), (SECRET_FILES[0], "diff", True),
                             ("Check the Grafana datasource", "no_log", False)):
        tasks = copy.deepcopy(load(TASKS))
        next(t for t in walk(tasks) if t.get("name") == name)[key] = value
        assert secret_task_problems(tasks) != [], name


# ---------------------------------------------------------------- post-checks present
def test_health_waits_and_post_checks_are_present() -> None:
    text = TASKS.read_text()
    for needle in ("/-/ready", "/api/health", "monitoring_stack_gnmic_metrics_path", "exec -T prometheus promtool check config",
                   "/api/v1/targets", "monitoring_stack_scrape_target_count", "monitoring_stack_target_count",
                   "/api/datasources/uid/", "monitoring_stack_datasource_uid"):
        assert needle in text, needle
    waits = [t for t in walk(load(TASKS)) if str(t.get("name", "")).startswith("Wait for")]
    assert len(waits) >= 3 and all("until" in t and "retries" in t for t in waits)


def test_example_inventory_uses_doc_addresses_and_placeholders() -> None:
    inv = load(INVENTORY)["all"]["children"]["monitoring"]
    assert all(h["ansible_host"].startswith("192.0.2.") for h in inv["hosts"].values())
    assert not pinned(inv["vars"]["monitoring_stack_gnmic_image"])  # a placeholder the assert refuses


# ---------------------------------------------------------------- M4/M5: alert rules and dashboards provisioned
def provisioning_problems(compose: dict, v: dict, tasks: list[dict]) -> list[str]:
    """The rule file is copied (restarting Prometheus) and mounted where prometheus.yml's relative rule_files entry
    resolves; every rendered dashboard is copied into the folder the Grafana file provider reads."""
    out = []
    want = f"./prometheus/{v['monitoring_stack_rules_file']}:{v['monitoring_stack_prometheus_rules_path']}:ro"
    if want not in compose["services"]["prometheus"]["volumes"]:
        out.append("prometheus: rule file not mounted next to prometheus.yml")
    by = {t.get("name"): t for t in walk(tasks)}
    r = by.get("Copy the Prometheus alert rules") or {}
    if r.get("notify") != "Restart Prometheus" or "monitoring_stack_rules_file" not in str(r.get("ansible.builtin.copy")):
        out.append("rule file copy missing or does not restart Prometheus")
    g = by.get("Copy the Grafana dashboards") or {}
    if g.get("loop") != "{{ monitoring_stack_dashboard_files }}" or \
            "/grafana/dashboards/" not in str((g.get("ansible.builtin.copy") or {}).get("dest")):
        out.append("dashboard copy missing")
    return out


@pytest.mark.parametrize("which", ["sentinel", "real"])
def test_rules_and_dashboards_are_provisioned(which, request) -> None:
    d = request.getfixturevalue(which)
    site = "QS1" if which == "sentinel" else "S"
    c, v = compose_for(d, site)
    rendered_names = render.render_all(d, site)
    assert provisioning_problems(c, v, load(TASKS)) == []
    assert v["monitoring_stack_rules_file"] == "prometheus-rules.yml"
    assert v["monitoring_stack_prometheus_rules_path"] == "/etc/prometheus/prometheus-rules.yml"
    assert v["monitoring_stack_rule_count"] == 8  # probe_failed; config_drift, drift_report_stale
    assert v["monitoring_stack_dashboard_files"] == sorted(f"/r/{n}" for n in rendered_names if n.startswith("dashboard-"))
    assert len(v["monitoring_stack_dashboard_files"]) == 3
    grafana = " ".join(c["services"]["grafana"]["volumes"])
    assert f"./grafana/dashboards:{d['grafana_dashboard_provider']['path']}:ro" in grafana


def test_provisioning_rule_catches_missing_mount_and_restart(sentinel) -> None:  # negative control
    c, v = compose_for(sentinel, "QS1")
    tasks = copy.deepcopy(load(TASKS))
    c["services"]["prometheus"]["volumes"] = [x for x in c["services"]["prometheus"]["volumes"] if "rules" not in x]
    next(t for t in walk(tasks) if t.get("name") == "Copy the Prometheus alert rules").pop("notify")
    next(t for t in walk(tasks) if t.get("name") == "Copy the Grafana dashboards")["loop"] = []
    assert len(provisioning_problems(c, v, tasks)) == 3


def test_shape_assert_refuses_missing_rules_or_dashboards() -> None:
    shape = next(t for t in walk(load(TASKS)) if str(t.get("name", "")).startswith("Refuse rendered files"))
    that = shape["ansible.builtin.assert"]["that"]
    for needle in ("monitoring_stack_rule_files | length == 1", "monitoring_stack_rule_count | int > 0",
                   "monitoring_stack_dashboard_files | length > 0"):
        assert needle in that, needle


def test_rules_and_dashboards_post_checks_present() -> None:
    text = TASKS.read_text()
    for needle in ("/api/v1/rules?type=alert", "monitoring_stack_rule_count", "/api/dashboards/uid/",
                   "monitoring_stack_dashboard_files"):
        assert needle in text, needle


# ---------------------------------------------------------------- M6: blackbox_exporter probes
def test_blackbox_service_from_rendered_files(sentinel) -> None:
    c, v = compose_for(sentinel, "QS1")
    b = c["services"]["blackbox"]
    assert b["image"] == "qimg/c:q3"
    assert b["networks"]["monitoring_net"]["ipv4_address"] == monitoring_addresses(sentinel, "QS1")["blackbox"]
    assert b["command"] == ["--config.file=/etc/blackbox_exporter/config.yml", "--web.listen-address=:61237"]
    assert b["volumes"] == ["./blackbox/blackbox.yml:/etc/blackbox_exporter/config.yml:ro"]
    assert b["healthcheck"]["test"][-1] == "http://127.0.0.1:61237/-/healthy"
    assert "./prometheus/probe-targets.yml:/etc/prometheus/probe-targets.yml:ro" in c["services"]["prometheus"]["volumes"]
    assert "blackbox" in c["services"]["prometheus"]["depends_on"]
    assert v["monitoring_stack_probe_job_names"] == ["qprobe_qping", "qprobe_qapi", "qprobe_qgnmi"]
    assert v["monitoring_stack_probe_target_count"] == 3 * v["monitoring_stack_target_count"] == 15
    assert v["monitoring_stack_gnmic_job"] == "qjob" and v["monitoring_stack_scrape_target_count"] == 1
    assert image_problems(c) == []


def probe_assert_results(v: dict, files: dict[str, str]) -> list[bool]:
    """The probe lines of the shape assert, evaluated with the role variables."""
    shape = next(t for t in walk(load(TASKS)) if str(t.get("name", "")).startswith("Refuse rendered files"))
    lines = [x for x in shape["ansible.builtin.assert"]["that"] if "probe" in x or "blackbox" in x]
    assert len(lines) == 5
    env = jenv(files)
    return [bool(env.compile_expression(x)(**v)) for x in lines]


def test_probe_shape_assert_holds_for_a_matching_render(sentinel) -> None:
    files = rendered(sentinel, "QS1", devices(sentinel))
    assert probe_assert_results(role_vars(operator_inputs(design=sentinel), files), files) == [True] * 5


def test_probe_shape_assert_refuses_probe_targets_of_another_device_list(sentinel) -> None:  # negative control
    files = rendered(sentinel, "QS1", devices(sentinel))
    fewer = devices(sentinel)[:-1]
    files["/r/probe-targets.yml"] = yaml.safe_dump(probes.probe_targets(targets.monitored_devices(fewer, sentinel),
                                                                        sentinel), sort_keys=False)
    assert probe_assert_results(role_vars(operator_inputs(design=sentinel), files), files) == [True] * 4 + [False]


def probe_task_problems(compose: dict, tasks: list[dict]) -> list[str]:
    out = []
    by = {t.get("name"): t for t in walk(tasks)}
    for name, handler in (("Copy the probe targets", "Restart Prometheus"),
                          ("Copy the blackbox_exporter module config", "Restart blackbox_exporter")):
        if (by.get(name) or {}).get("notify") != handler:
            out.append(f"{name}: missing or does not notify {handler}")
    wait = by.get("Wait for every rendered probe target to be loaded and its exporter scrape up") or {}
    if "monitoring_stack_probe_target_count" not in str(wait.get("until")) or "retries" not in wait:
        out.append("probe target count post-check missing")
    if "healthcheck" not in compose["services"].get("blackbox", {}):
        out.append("blackbox: no compose health check")
    return out


def test_probe_tasks_handlers_and_post_checks(sentinel) -> None:
    c, _ = compose_for(sentinel, "QS1")
    assert probe_task_problems(c, load(TASKS)) == []
    handlers = {h["name"] for h in load(HANDLERS)}
    assert "Restart blackbox_exporter" in handlers
    text = TASKS.read_text()
    assert "/-/healthy" in text and "selectattr('scrapePool', 'equalto', monitoring_stack_gnmic_job)" in text


def test_probe_task_rule_catches_missing_pieces(sentinel) -> None:  # negative control
    c, _ = compose_for(sentinel, "QS1")
    tasks = copy.deepcopy(load(TASKS))
    next(t for t in walk(tasks) if t.get("name") == "Copy the probe targets").pop("notify")
    next(t for t in walk(tasks) if t.get("name", "").startswith("Wait for every rendered probe target"))["until"] = "true"
    c["services"]["blackbox"].pop("healthcheck")
    assert len(probe_task_problems(c, tasks)) == 3


# ---------------------------------------------------------------- offline deploy (no switches): monitoring_stack_live_targets
# true (default) keeps every up-state post-check; false asserts target counts and config/provisioning only, never up-state.
LIVE_SCRAPE = "Wait for every rendered scrape target to be loaded and up"
LIVE_PROBE = "Wait for every rendered probe target to be loaded and its exporter scrape up"
LIVE_SERIES = "Wait for a gNMI series from every target of the targets file"


def task_named(name: str, tasks: list[dict] | None = None) -> dict:
    return next(t for t in walk(tasks or load(TASKS)) if t.get("name") == name)


def flag_env(files: dict[str, str]) -> jinja2.Environment:
    env = jenv(files)
    env.filters["bool"] = lambda x: x if isinstance(x, bool) else str(x).strip().lower() in ("true", "yes", "1", "on")
    env.filters["from_json"] = json.loads
    return env


def active_targets_reply(v: dict, health: str, drop: int = 0) -> dict:
    """A /api/v1/targets?state=active reply holding the rendered gNMIc scrape target and every rendered probe target."""
    sd = yaml.safe_load(v["monitoring_stack_probe_targets"]) if isinstance(v["monitoring_stack_probe_targets"], str) \
        else v["monitoring_stack_probe_targets"]
    pool = {p["labels"]["__param_module"]: j["job_name"] for j in v["monitoring_stack_probe_jobs"] for p in sd
            if any(r.get("regex") == p["labels"]["__param_module"] for r in j["relabel_configs"])}
    active = [{"scrapePool": v["monitoring_stack_gnmic_job"], "health": health}]
    active += [{"scrapePool": pool[p["labels"]["__param_module"]], "health": health} for p in sd for _ in p["targets"]]
    return {"rc": 0, "stdout": json.dumps({"status": "success", "data": {"activeTargets": active[drop:]}})}


def post_check_results(v: dict, files: dict[str, str], live, reply: dict) -> dict[str, bool]:
    """until of the scrape and probe count checks and when of the gNMI series check, evaluated with the role variables."""
    env = flag_env(files)
    ctx = {**v, "monitoring_stack_live_targets": live,
           "monitoring_stack_prom_targets": reply, "monitoring_stack_probe_reply": reply}
    out = {}
    for name in (LIVE_SCRAPE, LIVE_PROBE):
        out[name] = bool(env.compile_expression(" ".join(str(task_named(name)["until"]).split()))(**ctx))
    out[LIVE_SERIES] = bool(env.compile_expression(str(task_named(LIVE_SERIES).get("when", "true")))(**ctx))
    return out


def test_live_targets_flag_defaults_to_true() -> None:
    assert load(DEFAULTS)["monitoring_stack_live_targets"] is True
    refuse = task_named("Refuse when a required input is missing or an image is not pinned")["ansible.builtin.assert"]["that"]
    line = next(x for x in refuse if "monitoring_stack_live_targets" in x)
    check = jinja2.Environment().compile_expression(line)
    assert [bool(check(monitoring_stack_live_targets=x)) for x in (True, False, "true", "False", "maybe", "", "yes")] \
        == [True, True, True, True, False, False, False]  # only a boolean is accepted


@pytest.mark.parametrize("live", [True, "true"])
def test_live_mode_keeps_every_up_state_check(sentinel, live) -> None:
    files = rendered(sentinel, "QS1", devices(sentinel))
    v = role_vars(operator_inputs(design=sentinel), files)
    up = post_check_results(v, files, live, active_targets_reply(v, "up"))
    down = post_check_results(v, files, live, active_targets_reply(v, "down"))
    assert up == {LIVE_SCRAPE: True, LIVE_PROBE: True, LIVE_SERIES: True}
    assert down == {LIVE_SCRAPE: False, LIVE_PROBE: False, LIVE_SERIES: True}  # down targets fail a live deploy


@pytest.mark.parametrize("live", [False, "false"])
def test_offline_mode_checks_counts_never_up_state(sentinel, live) -> None:
    files = rendered(sentinel, "QS1", devices(sentinel))
    v = role_vars(operator_inputs(design=sentinel), files)
    down = post_check_results(v, files, live, active_targets_reply(v, "down"))
    assert down == {LIVE_SCRAPE: True, LIVE_PROBE: True, LIVE_SERIES: False}  # no switches: counts pass, no series wait


@pytest.mark.parametrize("live", [True, False])
def test_both_modes_refuse_a_missing_target(sentinel, live) -> None:  # negative control: counts hold in both modes
    files = rendered(sentinel, "QS1", devices(sentinel))
    v = role_vars(operator_inputs(design=sentinel), files)
    gone_scrape = post_check_results(v, files, live, active_targets_reply(v, "up", drop=1))
    gone_probe = post_check_results(v, files, live, {**active_targets_reply(v, "up"), "stdout": json.dumps(
        {"data": {"activeTargets": json.loads(active_targets_reply(v, "up")["stdout"])["data"]["activeTargets"][:-1]}})})
    assert gone_scrape[LIVE_SCRAPE] is False and gone_probe[LIVE_PROBE] is False


def test_offline_mode_keeps_config_and_provisioning_checks() -> None:
    tasks = load(TASKS)
    for name in ("Check the Prometheus config with promtool", "Check the Grafana datasource",
                 "Check that every rendered alert rule is loaded", "Check that every rendered dashboard is provisioned",
                 "Wait for Prometheus ready", "Wait for the gNMIc Prometheus output", "Wait for blackbox_exporter health",
                 "Wait for Grafana health", LIVE_SCRAPE, LIVE_PROBE):
        assert "when" not in task_named(name, tasks), name
    report = str(task_named("Report", tasks)["ansible.builtin.debug"]["msg"])
    assert "monitoring_stack_live_targets" in report


def test_grafana_env_sets_the_design_user_and_port(sentinel) -> None:  #
    _, v = compose_for(sentinel, "QS1")
    assert v["monitoring_stack_grafana_admin_user"] == "qadmin" and str(v["monitoring_stack_grafana_port"]) == "61239"
    env = next(t for t in walk(load(TASKS)) if t.get("name") == "Write the Grafana admin env file")
    text = env["ansible.builtin.copy"]["content"]
    assert "GF_SECURITY_ADMIN_USER='{{ monitoring_stack_grafana_admin_user }}'" in text
    assert "GF_SERVER_HTTP_PORT='{{ monitoring_stack_grafana_port }}'" in text


def test_grafana_gets_the_address_of_its_design_slot(real, sentinel) -> None:  # monitoring_oob_slots.grafana
    for d, site in ((real, "S"), (sentinel, "QS1")):
        c, v = compose_for(d, site)
        assert c["services"]["grafana"]["networks"]["monitoring_net"]["ipv4_address"] == \
            monitoring_addresses(d, site)["grafana"]


# ---------------------------------------------------------------- alert delivery and drift report
def delivery_assert_results(v: dict, files: dict[str, str]) -> list[bool]:
    """The Alertmanager / Pushgateway lines of the shape assert, evaluated with the role variables."""
    shape = next(t for t in walk(load(TASKS)) if str(t.get("name", "")).startswith("Refuse rendered files"))
    lines = [x for x in shape["ansible.builtin.assert"]["that"] if "alertmanager" in x or "pushgateway" in x]
    assert len(lines) == 6
    env = jenv(files)
    return [bool(env.compile_expression(" ".join(x.split()))(**v)) for x in lines]


def test_alertmanager_and_pushgateway_services_from_rendered_files(sentinel) -> None:
    c, v = compose_for(sentinel, "QS1")
    addr = monitoring_addresses(sentinel, "QS1")
    am, pg = c["services"]["alertmanager"], c["services"]["pushgateway"]
    assert am["image"] == "qimg/g:q7" and pg["image"] == "qimg/f:q6"
    assert am["networks"]["monitoring_net"]["ipv4_address"] == addr["alertmanager"]
    assert pg["networks"]["monitoring_net"]["ipv4_address"] == addr["pushgateway"]
    assert f"--web.listen-address=:{SENTINEL['monitoring_alert_delivery']['listen_port']}" in am["command"]
    assert pg["command"] == [f"--web.listen-address=:{SENTINEL['drift_report']['listen_port']}"]
    assert "./alertmanager/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" in am["volumes"]
    assert {"alertmanager", "pushgateway"} <= set(c["services"]["prometheus"]["depends_on"])
    assert v["monitoring_stack_gnmic_job"] == SENTINEL["prometheus_scrape"]["job_name"]  # Pushgateway job left out
    assert v["monitoring_stack_scrape_target_count"] == 1
    assert v["monitoring_stack_pushgateway_job"] == SENTINEL["drift_report"]["job_name"]
    assert delivery_assert_results(v, rendered(sentinel, "QS1", devices(sentinel))) == [True] * 6
    assert image_problems(c) == []


def test_delivery_shape_assert_refuses_a_stale_prometheus_config(sentinel) -> None:  # negative control
    files = rendered(sentinel, "QS1", devices(sentinel))
    p = yaml.safe_load(files["/r/prometheus.yml"])
    p["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"] = ["192.0.2.99:1"]
    files["/r/prometheus.yml"] = yaml.safe_dump(p)
    assert not all(delivery_assert_results(role_vars(operator_inputs(design=sentinel), files), files))


def test_alertmanager_tasks_handlers_and_post_checks() -> None:
    names = [t.get("name") for t in walk(load(TASKS))]
    for n in ("Copy the Alertmanager config", "Wait for Alertmanager ready", "Wait for Pushgateway ready",
              "Check that Prometheus discovered the rendered Alertmanager", "Check the Alertmanager route receiver"):
        assert n in names, n
    copy_task = next(t for t in walk(load(TASKS)) if t.get("name") == "Copy the Alertmanager config")
    assert copy_task["notify"] == "Restart Alertmanager"
    assert "Restart Alertmanager" in {h["name"] for h in load(HANDLERS)}
    d = load(DEFAULTS)
    assert d["monitoring_stack_alertmanager_image"] == "" and d["monitoring_stack_pushgateway_image"] == ""


def test_real_design_pins_alertmanager_and_pushgateway(real) -> None:
    c, _ = compose_for(real, "S")
    assert c["services"]["alertmanager"]["image"] == real["monitoring_alertmanager_image"]
    assert c["services"]["pushgateway"]["image"] == real["monitoring_pushgateway_image"]
