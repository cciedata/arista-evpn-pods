"""Filter day2_load_commands: intended config lines -> eAPI commands, each RCF `code ... EOF` block as ONE command with
multi-line input. Same function as the Python Day-2 path (lab/day2/push.py load_commands), imported from the repo so
both paths load a config the same way. Filter day2_maintenance_blockers: the same maintenance
parser as push.py, so both paths refuse a switch not out of maintenance the same way."""
from __future__ import annotations

import sys
from pathlib import Path

from ansible.errors import AnsibleFilterError

ROOT = Path(__file__).resolve().parents[4]  # ansible/roles/day2_push/filter_plugins -> repo root
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lab.day2.eapi_tls import files_on_switch  # noqa: E402
from lab.day2.push import load_commands, maintenance_blockers  # noqa: E402
from lab.day2.vault import VaultError, eapi_tls_files  # noqa: E402


def day2_load_commands(lines):
    try:
        return load_commands(list(lines))
    except ValueError as e:
        raise AnsibleFilterError(f"refused: intended config: {e}") from None


def day2_maintenance_blockers(reply):
    """Not-active maintenance units of a `show maintenance | json` reply, with the Python path's parser; an unexpected shape is one blocker, so the play refuses it."""
    out = maintenance_blockers(reply)
    return ["unexpected show maintenance reply shape"] if out is None else out


def day2_tls_missing(lines, dir_cert, dir_key):
    """Certificate and key files the intended config's SSL profile names that are not on the switch, from the text of
    `dir certificate:` and `dir sslkey:` (the same parsers as the Python push). A full replace that names a missing
    file leaves the profile invalid and eAPI stops answering, so the play refuses such a switch."""
    try:
        names = eapi_tls_files("\n".join(lines))
    except VaultError as e:
        raise AnsibleFilterError(f"refused: intended config: {e}") from None
    if names is None:
        return []
    return ([f"certificate:{names[0]}"] if names[0] not in files_on_switch(dir_cert) else []) + \
        ([f"sslkey:{names[1]}"] if names[1] not in files_on_switch(dir_key) else [])


class FilterModule:
    def filters(self):
        return {"day2_load_commands": day2_load_commands, "day2_maintenance_blockers": day2_maintenance_blockers,
                "day2_tls_missing": day2_tls_missing}
