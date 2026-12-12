real/<device>/: unedited cEOS 4.36.2F replies (esi.json trimmed to two VLANs) from a lab booted on the rendered config, no peers up.
<device>/ (this folder): HAND-MADE 'everything up' documents in the shapes the real replies show. Assumed, not recorded: unnumbered BGP peer key,
BFD peer tables, vtep list entries, flood.json (show vxlan flood vtep), ES state 'up' / dFElectionState 'done' / peer lists, routeType 'eBGP'.
real/DC1-POD01-{L1,S1}: also include replies from the live two-cEOS lab (L1 Et49/1 <-> S1 Et1/1): BGP unnumbered/EVPN/BFD up on that link only.
DC1-BORDER-{BL1,DCI1,EDGE1,SL1}/: HAND-MADE 'everything up' documents generated once from the intent in the shapes above;
bgp_ipv6.json (show ipv6 bgp summary vrf all, same vrfs -> peers shape as IPv4) is ASSUMED until a lab recording confirms it.
real/<BORDER device>/: recorded on cEOS 4.36.2F (docker exec Cli `| json`; one cEOS per device, routed ports on
docker bridges, no BGP neighbour), unedited, 78 files for the 10 border baselines (a command a device has no feature for, e.g.
Vxlan1 on EDGE/DMZ, is not recorded). Absent = the single-box recording tests skip with that reason.
evpn_t5.json (show bgp evpn route-type ip-prefix ipv4 detail, the vtep-l3 source on cEOS 4.36.2F; `show vxlan vtep` lists only L2-tunnel VTEPs there):
<device>/evpn_t5.json HAND-MADE from the intent (one type-5 path per expected VTEP and route target) in the live shape recorded on cEOS 4.36.2F (live436/evpn_t5_bl1.json.gz);
real/<device>/evpn_t5.json is NOT recorded: an empty evpnRoutes (no type-5 learned without an EVPN peer), added so the recordings cover the new command.
DC1-POD01-L1/flood.json VLAN 3000 (lab stretched segment DC1-PROD-3000): HAND-MADE, the POD01 VTEPs plus the 8 DC1-POD02 VTEPs (10.64.191.5-12, from the DC1-POD02 plan), since the IMET routes of the spanned pod pass the pod boundary; the intent holds only POD01 renders, so the vtep check expects the POD01 subset and the extra entries do not fail it.
