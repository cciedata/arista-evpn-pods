# Lab configs

These 72 files are a read-only snapshot of the configs the lab ran: the Infrahub renders of
the 72 cEOS switches, and the containerlab topology input for them. They are here to read, and to diff against
current renders. They are not a boot set: `lab/up.sh` does not boot them (see "Start the lab"). Do not
edit them by hand; a change goes into Infrahub and is rendered again.

These results in [lab-status.md](../../docs/lab-status.md) ran on these files: the bring-up tests (version,
render-diff, fabric-verdict), the restart tests FAIL-1 to FAIL-3 with on-boot maintenance, and the positive half of
XDC-2 (the stretched VLAN works across its two pods). Other tests ran on earlier renders of the same data.

They were rendered before the eAPI TLS profile was added to the templates. Configs for the full fabric are not in
this folder.

## Layout

```
configs/lab/
  lab_topology_input.json      topology input: 78 nodes (72 cEOS, 4 FRR ISP routers, 2 test hosts)
  DC1/BORDER/                  border leaves, service leaves, DCI, DMZ and edge switches (10)
  DC1/POD01/  DC1/POD02/       spines and leaves of each pod (12 each)
  DC1/SUPER-SPINES/            super-spines (8)
  DC2/BORDER/  DC2/POD01/  DC2/SUPER-SPINES/   the same for DC2 (10, 12, 8)
```

There is one file per switch, named `<hostname>.cfg`. The topology input has the shape described in
`lab/contracts/lab_topology_input.md`. Its `startup_config` paths are `configs/<hostname>.cfg`, relative to a lab
directory.

## Secrets

Each config has one line `__VAULT_INCLUDE_AAA_SECRETS__`. It is a placeholder, not a secret. No secret is ever
rendered into a config; the line is replaced when the config is delivered.

- When the lab boots, `prep` (`lab/checks/record.py`, `startup_config`) puts the lab user in place of the line and
  moves Management1 to its lab management address. These are the only two lab edits, and `render-diff` undoes
  them to check that a booted config is byte-equal to its render.
- On a Day-2 push or a drift check with a vault (`lab/day2/drift.py --vault-addr ...`), `lab/day2/vault.py` reads
  OpenBao or Vault KV v2 and puts the TACACS+ key and the break-glass user (its sha512 hash only) in place of the
  line. The paths are `<prefix>/<site>/tacacs` (field `key`) and `<prefix>/<site>/<device>/breakglass` (fields
  `username` and `sha512`).

The monitoring collector login is separate. `monitoring/env.py` writes it to a mode 600 env file. In the lab it
is the lab switch user; outside the lab the password is read from the vault.

## eAPI certificate

These configs turn on eAPI with `protocol https` and no `ssl profile` line (`grep -r 'ssl profile' configs/lab`
finds nothing). On cEOS 4.36.2F a switch with plain `protocol https` serves eAPI with the built-in profile
`ARISTA_DEFAULT_SELF_SIGNED_PROFILE`, a self-signed certificate, so a client cannot verify it against a CA. The
current templates add an SSL profile to eAPI, and `lab/up.sh` places a lab CA and a certificate per switch before
the switches boot, so a lab built today serves eAPI with certificates that verify against `<lab dir>/tls/ca.pem`.

## Start the lab

The lab is built and started with `lab/up.sh` and stopped with `lab/down.sh`; [LAB.md](../../docs/LAB.md)
describes the host, the inputs and every step.

```
lab/up.sh --lab-dir ~/labs/lab1
lab/down.sh --lab-dir ~/labs/lab1
```

`lab/up.sh` renders every switch fresh from Infrahub and never reads this folder. Its certificate step refuses a
config without the eAPI SSL profile, so it will not boot these files. To see what changed since this snapshot,
diff it against a fresh render:

```
diff configs/lab/DC1/POD01/DC1-POD01-L1.cfg ~/labs/lab1/rendered/DC1-POD01-L1.cfg
```

Without Infrahub, render the test fixtures offline and diff against those. The offline render covers 30 of these
72 switches, and the only expected difference is the eAPI SSL profile lines (the `ssl profile` on
`protocol https` and the `management security` block):

```
python scripts/ci_render_all.py offline --out rendered
diff configs/lab/DC1/POD01/DC1-POD01-L1.cfg rendered/DC1-POD01-L1.cfg
```

## Results

What the lab tested, with the measured values, is in [lab-status.md](../../docs/lab-status.md). The tests that ran
on these files are listed at the top of this page.
