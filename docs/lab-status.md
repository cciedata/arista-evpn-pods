<!-- Generated from the lab test records - do not edit by hand. -->
# Lab status

What the 72-switch cEOS lab tested, and the result. Limits are the design values in Infrahub. Code is what
the lab tool prints in its RESULT or SUMMARY line (see LAB.md); - marks a test that no lab tool in this
repository runs.

| Code | Area | Test | Result | Measured |
| --- | --- | --- | --- | --- |
| version | Bring-up | All lab switches boot and answer | PASS | 72 of 72 switches |
| render-diff | Bring-up | Booted configs equal the Infrahub renders | PASS | 72 of 72 switches |
| fabric-verdict | Bring-up | Every underlay and EVPN session with both ends in the lab is Established | PASS |  |
| POD-1 | Traffic | Same VLAN, two leaves in one pod (bridged over the L2 VNI) | PASS |  |
| POD-2 | Traffic | Two subnets, same VRF, one pod (symmetric IRB over the L3 VNI) | PASS |  |
| T1 | Traffic | Two subnets, same VRF, two pods; passes when the host receives TTL 62, or 61 when the remote pod routes again | PASS |  |
| T2 | Traffic | A leaf gets the other pod's subnets but not its host routes | PASS |  |
| T3 | Traffic | Host routes stay in their pod | PASS |  |
| XDC-2 | Traffic | Stretched VLAN works across its two pods; an ordinary VLAN does not | PASS |  |
| XDC-1 | Traffic | DC1 to DC2 routed through the DCI gateways | PASS | all flows via DCI2 |
| MTU-1 | Traffic | Jumbo frames across VXLAN at the design MTU | PASS |  |
| TEN-1 | Traffic | Tenant isolation through the firewall clusters | not run | no firewall nodes in the lab |
| NS-1 | Traffic | North-south through a firewall to the ISP | not run | no firewall nodes in the lab |
| BORDER | Border | Border post-checks with their peer in the lab | PASS | 2232 checks |
| BORDER | Border | Border post-checks again after the ISP tests | PASS | 2232 checks |
| ISP | Border | ISP route limits and default failover | PASS | all 4 edges |
| POD-3 | Failure | Server link down (ESI member link) | PASS | 0 ms loss |
| POD-3 | Failure | Server link down, fast LACP | PASS | 80 ms loss |
| POD-3 | Failure | Server link fails but keeps carrier, fast LACP | PASS | 2,740 ms loss (limit 3,000 ms) |
| FAIL-1 | Failure | Pod spine stops | PASS | 0 ms loss |
| FAIL-2 | Failure | Pod spine drained, then stopped | FAIL | drained in 1.8 s, then 100 ms loss (limit 0 ms) |
| FAIL-3 | Failure | Super-spine stops | PASS | 100 ms loss |
| FAIL-1 to FAIL-3 | Failure | Ending on-boot maintenance or a drain | PASS | 0 ms loss (pod spine, drained pod spine, super-spine) |
| FAIL-1 to FAIL-3 | Failure | Restarted switch comes back, with on-boot maintenance | FAIL | pod spine 7,200 ms, drained pod spine 7,200 ms, super-spine 8,100 ms (limit 1,000 ms) |
| FAIL-3 | Failure | Restarted super-spine comes back, before on-boot maintenance | FAIL | 135,800 ms (limit 1,000 ms) |
| OPS-1 | Operations | Day-2 push to every switch in waves, then a second push | PASS | second push: no change on 72 of 72 switches |
| - | Operations | Day-2 push saves the config: startup equals running | PASS | 72 of 72 switches |
| - | Operations | A restarted leaf and pod spine come back with the rendered config | PASS |  |
| CAC-1 | Operations | Rendered diff of a proposed change names only the switches it changes | PASS | 1 switch, 2 changed lines |
| CAC-2 | Operations | Reverting a change returns every config to the baseline | PASS | 72 of 72 switches unchanged |
| CAC-3 | Operations | LLDP neighbors match the Infrahub cabling; a wrong cable is reported | PASS | 670 port ends match |
| OPS-2 | Operations | Failed check rolls back on the commit timer | PASS |  |
| OPS-3 | Operations | New VLAN in Infrahub reaches only the switches it changes; delete is clean | PASS | 24 switches pushed |
| OPS-4 | Operations | Manual change on a switch shows in the drift report | PASS |  |
| - | Operations | Drain playbook in the lab | not run |  |
| MON-1 | Monitoring | Telemetry from every switch | PASS | 72 of 72 switches |
| MON-2 | Monitoring | Management probes | PASS | 216 of 216 probes |
| MON-3 | Monitoring | No alert fires on a healthy lab for a peer in the lab | PASS |  |
| MON-6 | Monitoring | EVPN route counts per route type match the switch CLI | PASS | 64 switches run EVPN; 384 of 384 series |
| MON-4 | Monitoring | BGP session alert fires for the broken session only and clears | PASS |  |
| MON-5 | Monitoring | Probe alert fires for the stopped switch only and clears | PASS |  |
| - | Monitoring | Config drift alert fires and clears | not run |  |
