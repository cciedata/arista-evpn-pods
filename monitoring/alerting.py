"""Alert delivery: Alertmanager config, the Prometheus alerting block and the Pushgateway scrape job of the nightly drift
report, from FabricDesign.monitoring_alert_delivery and drift_report.

Route tree: the root route goes to the UI receiver (a receiver without integrations: the alert is kept and shown in the
Alertmanager UI, nothing is sent). Only when Infrahub holds targets (webhook_urls, email.to) a child route sends the
alerts whose severity is one of notify_severities to the notify receiver (one webhook_config per URL, one
email_config per address). The lab design holds no targets, so the lab keeps the UI-only route.
Grouping and timing (group_by, group_wait, group_interval, repeat_interval, send_resolved) are design values.
"""
from __future__ import annotations

import re

from monitoring.design import ALERTMANAGER_SLOT, PUSHGATEWAY_SLOT
from monitoring.targets import hostport

CONFIG_FILE = "alertmanager.yml"
SERVER_FILE = "alert-server.yml"  # Alertmanager and Pushgateway address and port, read by the Ansible role
UI_RECEIVER = "ui-only"
NOTIFY_RECEIVER = "notify"
SEVERITY = "severity"  # alert label (monitoring.rules.SEVERITY)


def _alternation(values: list[str]) -> str:
    return "|".join(re.escape(v) for v in values)


def alertmanager_config(d: dict) -> dict:
    a = d["monitoring_alert_delivery"]
    em = a["email"]
    hooks = [{"url": u, "send_resolved": a["send_resolved"]} for u in a["webhook_urls"]]
    mails = [{"to": t, "from": em["from"], "smarthost": em["smarthost"], "require_tls": em["require_tls"],
              "send_resolved": a["send_resolved"]} for t in em["to"]]
    route = {"receiver": UI_RECEIVER, "group_by": list(a["group_by"]), "group_wait": a["group_wait"],
             "group_interval": a["group_interval"], "repeat_interval": a["repeat_interval"]}
    receivers = [{"name": UI_RECEIVER}]
    if hooks or mails:
        notify = {"name": NOTIFY_RECEIVER}
        if hooks:
            notify["webhook_configs"] = hooks
        if mails:
            notify["email_configs"] = mails
        receivers.append(notify)
        route["routes"] = [{"receiver": NOTIFY_RECEIVER,
                            "matchers": [f'{SEVERITY}=~"{_alternation(a["notify_severities"])}"']}]
    return {"route": route, "receivers": receivers}


def alertmanager_hostport(d: dict, addr: dict) -> str:
    return hostport(addr[ALERTMANAGER_SLOT], d["monitoring_alert_delivery"]["listen_port"])


def pushgateway_hostport(d: dict, addr: dict) -> str:
    return hostport(addr[PUSHGATEWAY_SLOT], d["drift_report"]["listen_port"])


def alerting_block(d: dict, addr: dict) -> dict:
    """prometheus.yml `alerting`: the site's Alertmanager at its monitoring_oob_slots slot."""
    return {"alertmanagers": [{"static_configs": [{"targets": [alertmanager_hostport(d, addr)]}]}]}


def pushgateway_scrape(d: dict, addr: dict) -> dict:
    """Scrape job of the Pushgateway; honor_labels keeps the pushed job label (the drift job name)."""
    return {"job_name": d["drift_report"]["job_name"], "honor_labels": True,
            "static_configs": [{"targets": [pushgateway_hostport(d, addr)]}]}


def server(d: dict, addr: dict) -> dict:
    """What the Ansible role reads for the two services (address and listen port each)."""
    return {"alertmanager": {"address": addr[ALERTMANAGER_SLOT], "port": d["monitoring_alert_delivery"]["listen_port"]},
            "pushgateway": {"address": addr[PUSHGATEWAY_SLOT], "port": d["drift_report"]["listen_port"]}}
