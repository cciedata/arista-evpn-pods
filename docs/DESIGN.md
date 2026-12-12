# Design: a two-DC Arista EVPN pod fabric

This is an EVPN/VXLAN fabric for two data centers of 462 Arista switches each, 924 in total, built from identical pods. Every switch config is rendered from one source of truth in Infrahub: sites, pod types, VRFs, VLAN templates and over 200 design values live there, and generators and templates turn them into configs. A change should touch only what it has to: one switch, one link, or one pod, never the whole fabric. A fault inside a pod should stay inside that pod. Growing the fabric should mean adding a pod object in Infrahub and cabling it, never re-cabling what is already there. And every value in a config should be traceable to an Infrahub attribute, with no design numbers hidden in code or templates.

The design and the tools work for all 924 switches, and every switch gets its config from Infrahub. A 72-switch cEOS lab tested every switch role and every link type, and the other pods are copies of the pods in that lab. The examples in this document come from the 72 configs of the lab: two lab pods in DC1, one in DC2, both border pods and all 16 super-spines, rendered from Infrahub and booted on cEOS 4.36.2F.

## Physical topology

Each DC has five stages: leaf, pod spine, super-spine, pod spine, leaf. The super-spines sit in a central room together with the border pod. Server pods sit in four halls, three or four pods per hall.

| Layer | Model | Ports | Count |
| --- | --- | --- | --- |
| Leaf | DCS-7050SX3-48YC8 | 48 x 25G + 8 x 100G | 32 per server pod (16 pairs) |
| Pod spine | DCS-7050CX4M-48D8 | 48 x 100G + 8 x 400G | 4 per pod |
| Super-spine | DCS-7060DX5-64S | 64 x 400G | 8 per DC (4 planes x 2 boxes) |
| Border pod switch | DCS-7280CR3A-24D12 | 24 x 100G + 12 x 400G, 8 GB buffer | 10 per DC (5 pairs) |

The super-spines form four planes of two boxes each. Pod spine N of every pod connects to plane N only, with four 400G links to each of the two boxes of that plane: eight uplinks in all. A leaf has one 100G uplink to each of its pod's four spines. All eight super-spines are installed from day one, so a new pod only lands on free ports.

The border pod does not use pod spines. Its six routed switches (two border leaves, two service leaves, two DCI switches) each take one 400G link to every one of the eight super-spines. The two edge switches connect to the border leaves and the ISPs. The two DMZ switches are a layer-2 segment behind the TRANSIT firewall cluster: they connect only to the firewall units, carry VLANs 3900 to 3907, and do no routing. Neither pair has super-spine links.

![design fabric](diagrams/design-fabric.svg)

Server pods, the border pod and the other DC all reach the super-spines; the edge pair and the ISPs hang off the border pod.

Between the DCs, each DCI switch has four circuits, on four of its 400G ports, to its counterpart in the other DC: DC1-DCI1 to DC2-DCI1 and DC1-DCI2 to DC2-DCI2. That gives two independent paths of four links each. The configs set no port speed, so the circuit speed follows the port and the transport. Each DC has one edge pair with two ISP routers; each edge switch has two links to each ISP router.

Links inside the fabric run at MTU 9214. Server VLAN interfaces use 9164, which leaves room for the 50-byte VXLAN header. External links (edge to border leaf, ISP) use 1500.

## The pod as the unit of scale

A server pod is 36 switches in 17 racks: 16 server racks with one leaf pair each, and one network rack with the four pod spines. A rack holds up to 32 dual-homed 25G servers. The leaf has 4 x 100G up and 32 x 25G in use down, so it is 2:1 oversubscribed with 32 servers and 3:1 with all 48 ports. The pod spine has 32 x 100G down and 8 x 400G up, 1:1.

Infrahub defines three pod types. The numbers below are attributes of `FabricPodType`, not code.

| Pod type | Pod spines | Leaf pairs | Switches | Uplinks |
| --- | --- | --- | --- | --- |
| server | 4 | 16 | 36 | spine N to plane N, 4 links per box |
| lab | 4 | 4 | 12 | same as server |
| border | 0 | 5 pairs (border, service, DCI, edge, DMZ) | 10 | border, service and DCI switches to all 8 super-spines |

Each DC holds 13 pods plus the border pod: 12 server pods of 36 switches and POD01, a lab pod of 12 switches. That gives 12 x 36 + 12 + 10 + 8 = 462 switches per DC and 924 for both. If POD01 were also a server pod, a DC would have 486.

![design pod cabling](diagrams/design-pod-cabling.svg)

Servers reach the pod through leaf pairs in each rack, and every leaf has one 100G link to each pod spine.

How pods attach: a new pod takes four ports on every super-spine box of each plane, one block of four per pod. With 13 server pods plus the border pod, each super-spine uses 13 x 4 + 6 = 58 of its 64 ports. A 14th server pod brings that to 62. Past that, the design needs bigger super-spines (see Scale and limits).

The halls are a placement unit only. Pod p sits in hall ((p - 1) mod 4) + 1, so hall 1 holds four pods and halls 2 to 4 three each. Each hall has its own power, cooling and out-of-band network. The central room holds the super-spines and the border pod.

## Addressing and numbering

Every address, ASN and VNI is computed from a few Infrahub values: the DC block, the pod index and a set of fixed indexes. Nothing is picked by hand, so the same Infrahub data always gives the same configs.

### IPv4 blocks

| Block | DC1 | DC2 | Size |
| --- | --- | --- | --- |
| Fabric | 10.64.0.0/11 | 10.96.0.0/11 | 128 pod blocks of /18 |
| Out-of-band | 10.200.0.0/16 | 10.201.0.0/16 | one /24 per pod |
| Internet aggregate (lab stand-in) | 198.18.0.0/22 | 198.18.4.0/22 | from the RFC 2544 benchmarking range |

Each pod gets the /18 at its pod index inside the DC's /11. Index 0 is the central block (super-spines and border pod). Index 127 is reserved for segments stretched across pods. Inside each /18, the /24s are indexed:

| /24 index | Use |
| --- | --- |
| 0 to 42 | The 43 server VLAN subnets, one per segment template |
| 59 | DCI links (in the DC with the higher index only) |
| 60 | External links: border leaf to edge, edge to ISP |
| 61 | Firewall attachments, one /29 per cluster |
| 62 | Loopback0: router ID and BGP peering |
| 63 | Loopback1: VTEP source |

Fabric links have no IPv4 addresses. They run on IPv6 link-local addresses, and BGP carries IPv4 routes over them with IPv6 next hops (RFC 8950). External and DCI links use /31s.

Worked example, leaf DC1-POD01-L1:

- DC1 block 10.64.0.0/11, pod index 1, so the pod block is 10.64.64.0/18.
- Loopback0 is in /24 index 62: 10.64.126.0/24. Pod spines take .1 to .4, leaves follow, so L1 is 10.64.126.5.
- The VTEP is in /24 index 63: 10.64.127.5.
- VLAN 1010 has segment index 0: 10.64.64.0/24, with anycast gateway 10.64.64.1 on every leaf of the pod.
- The same VLAN in DC1-POD02 (pod block 10.64.128.0/18) is 10.64.128.0/24.

### ASNs

All ASNs are 4-byte private ASNs. The formula is 4,200,000,000 + DC x 1,000,000 + pod x 1,000 + n.

| Device | Formula | DC1-POD01 example |
| --- | --- | --- |
| Super-spines (all 8 of a DC share one) | pod 0, n 0 | 4201000000 |
| Border pod switches | pod 0, n 1 to 8 | BL1 4201000001, SL1 4201000003, DCI1 4201000005, EDGE1 4201000007 |
| Pod spines (all 4 of a pod share one) | pod p, n 0 | 4201001000 |
| Leaves (one each) | pod p, n = leaf number | L1 4201001001 |

Every leaf has its own ASN, including the two leaves of an ESI pair. Shared ASNs on the spine layers stop a route from looping back through a second spine of the same layer.

### VNIs, route targets and Ethernet segments

| Item | Formula | Example |
| --- | --- | --- |
| L2 VNI | DC x 1,000,000 + pod x 10,000 + VLAN | DC1-POD01 VLAN 1010: 1011010; DC1-POD02: 1021010; DC2-POD01: 2011010 |
| Stretched L2 VNI | DC x 1,000,000 + 900,000 + VLAN | DC1 VLAN 3000: 1903000 |
| L3 VNI | one per VRF | PROD 50001, DEV 50002, CITRIX 50022, REPLICATION 50041, TRANSIT 50100 |
| L2 route target | VLAN:VNI | 1010:1011010 |
| L3 route target | VNI:VNI | 50001:50001 |
| Route distinguisher | Loopback0:VLAN or Loopback0:L3 VNI | 10.64.126.5:1010, 10.64.126.5:50001 |
| ESI | fixed prefix, DC, pod, pair, port | 0000:0000:0201:0001:0001 on L1 and L2, Port-Channel1 |

VLAN IDs repeat in every pod, but the L2 VNI and route target are unique per pod. A leaf imports only its own pod's L2 routes. The pod index is capped at 89 so a pod VNI never runs into the stretched range.

## Underlay and overlay routing

### Underlay

The underlay is eBGP on every fabric link, IPv4 unicast over IPv6 link-local next hops. Sessions are configured per interface (`neighbor interface Ethernet49/1 ... remote-as 4201001000`), so there are no link addresses to plan. Each switch announces only its own loopbacks, with BFD on every session. ECMP is 4-way on leaves, 8-way on pod spines and border-pod switches, and 4-way on super-spines (one per pod spine link to that box).

Each underlay session accepts at most 12,000 routes. At full build a DC has well under that many loopbacks.

### Overlay

The overlay is eBGP EVPN between loopbacks (multihop 3, BFD), along the same tiers as the underlay. There are no route reflectors. The pod spines and super-spines are plain eBGP transit peers that keep the original next hop (`next-hop-unchanged`), so VXLAN tunnels always run leaf to leaf, or leaf to border-pod switch, and the spines never terminate a tunnel.

| Session | Who peers | Count |
| --- | --- | --- |
| Leaf to pod spine | each leaf to its 4 pod spines | 4 per leaf |
| Pod spine to super-spine | spine N to the 2 boxes of plane N | 2 per pod spine |
| Super-spine to border pod | each box to the 6 routed border-pod switches | 6 per box |
| DCI to DCI | DCI1 to the other DC's DCI1, DCI2 to DCI2 | 1 per DCI switch |

What each tier passes is the main control-plane decision of the design. Server host routes stay in their pod.

![design route types](diagrams/design-route-types.svg)

Each tier passes on only the EVPN route types shown between it and the next.

The filters are EOS routing control functions, rendered from Infrahub names:

- `POD_BOUNDARY_EVPN` on the pod spine, in and out toward the super-spines: pass a type-5 route, or a route carrying a stretched-segment route target; drop the rest.
- `BORDER_NO_STRETCHED_EVPN` on the super-spine, in and out toward the border pod: drop stretched-segment routes, pass everything else.
- `DCI_EVPN_TYPE5_ONLY` on the DCI switch, in and out toward the other DC: drop stretched-segment routes, then pass only type 5.

So a leaf in a server pod holds its own pod's type-1, 2, 3 and 4 routes and every subnet's type-5 route, but not the host routes of other pods. The super-spines hold the type-5 routes, the type-1 to 4 routes of stretched segments, and the type-1 to 4 routes of the border pod. The only layer-2 segments in the border pod are the firewall attachment VLANs on the service leaves (L2 VNIs 1003800 to 1003804), so the border pod's own type-1 to 4 routes stay small. They reach the border, service and DCI switches but stop at the pod spines, whose filter passes only type 5 and stretched routes. Only type-5 routes cross between the DCs, and no stretched route reaches the border pod, so no layer 2 crosses the DCI.

### Gateways and VRFs

Every leaf has every VLAN of its pod with the same anycast gateway: `ip address virtual 10.64.64.1/24` and virtual router MAC 0200.0000.00aa. Routing is symmetric IRB: a routed packet crosses the fabric in the VRF's L3 VNI, and each leaf advertises its connected subnets as type-5 routes (`redistribute connected` in the VRF).

There are four tenant VRFs (PROD, DEV, CITRIX, REPLICATION) and one transit VRF (TRANSIT). Leaves carry the four tenant VRFs. The border pod carries all five. Each pod has 43 VLANs: 20 in PROD, 20 in DEV, 2 in CITRIX and 1 in REPLICATION. Tenant VRFs are IPv4 only. TRANSIT also carries IPv6, on the edge links and on the TRANSIT firewall cluster's attachment (VLAN 3804, 2001:db8:1:104::/64), where it ends.

Traffic between VRFs and to the outside goes through firewall clusters on the service leaves. There are five two-unit clusters, one per VRF: FW1 for PROD, FW2 for DEV, FW3 for CITRIX, FW4 for REPLICATION and FW5 for TRANSIT. Each firewall unit has its own ESI port-channel to the two service leaves, so a cluster has two. Every unit trunk carries all five attachment VLANs, 3800 to 3804, one /29 per VRF. Each cluster peers with the service leaves in eBGP inside its own VRF. The firewall configs themselves are outside this design.

### Server attachment

Servers attach with LACP (active, fast rate) to an ESI all-active port-channel on the leaf pair. Both leaves advertise the same ESI, with a matching LACP system ID, so the server sees one partner. Server ports are spanning-tree edge ports with BPDU guard, and storm control holds broadcast, multicast and unknown unicast to 5,000 packets per second each. EVPN host-flap detection marks a MAC that moves 5 times in 180 seconds.

## Packet walks

The walks use real values from the lab configs. The host addresses are examples inside the real subnets.

| Host | Where | Address | VLAN, VRF |
| --- | --- | --- | --- |
| H1 | DC1-POD01, L1/L2 pair | 10.64.64.20 | 1010, PROD |
| H2 | DC1-POD01, L3/L4 pair | 10.64.64.30 | 1010, PROD |
| H3 | DC1-POD02, L3/L4 pair | 10.64.129.20 | 1011, PROD |
| H4 | DC2-POD01, L3/L4 pair | 10.96.65.20 | 1011, PROD |
| HS1 | DC1-POD01, L1/L2 pair | 10.95.192.20 | 3000 stretched, PROD |
| HS2 | DC1-POD02, L1/L2 pair | 10.95.192.22 | 3000 stretched, PROD |

| Switch | Loopback0 | VTEP |
| --- | --- | --- |
| DC1-POD01-L1 / L3 / L4 | 10.64.126.5 / .7 / .8 | 10.64.127.5 / .7 / .8 |
| DC1-POD02-L1 / L3 / L4 | 10.64.190.5 / .7 / .8 | 10.64.191.5 / .7 / .8 |
| DC1-BORDER-SL1 / BL1 / DCI1 | 10.64.62.11 / .9 / .13 | 10.64.63.11 / .9 / .13 |
| DC2-BORDER-DCI1 | 10.96.62.13 | 10.96.63.13 |
| DC2-POD01-L1 / L3 | 10.96.126.5 / .7 | 10.96.127.5 / .7 |

### (a) Same VLAN, two leaf pairs in one pod

H1 to H2, both in VLAN 1010. This is bridged: no routing, the TTL does not change.

![a same vlan DC1 POD01](diagrams/walks/a-same-vlan-DC1-POD01.svg)

Two servers in one VLAN: the frame is bridged between two leaves in a VXLAN tunnel across a pod spine.

1. H1 already knows H2's MAC from ARP. It hashes the frame onto one member of its bond, here to L1.
2. L1 looks up the destination MAC in VLAN 1010. It has a type-2 MAC route for H2 from L3 and L4, both naming H2's Ethernet segment. The type-1 routes of that segment let L1 load-share across both leaves (aliasing).
3. L1 encapsulates with L2 VNI 1011010. Outer source 10.64.127.5 (L1's VTEP), outer destination 10.64.127.7 (L3's VTEP), UDP 4789.
4. L1 hashes the outer packet onto one of its four uplinks. The pod spine forwards on the underlay /32 of 10.64.127.7.
5. L3 removes the VXLAN header, finds VNI 1011010 maps to VLAN 1010, and sends the frame out the port-channel to H2.

The return path is the same with the roles swapped, and may use L4 instead of L3. If H2 were on L2, the partner of L1, the frame would still cross a spine: the pair has no peer link.

### (b) Different subnets, same VRF, two pods

H1 (VLAN 1010, POD01) to H3 (VLAN 1011, POD02). This is routed, and it shows the one cost of keeping host routes in their pod.

![b two pods DC1 POD01 DC1 POD02](diagrams/walks/b-two-pods-DC1-POD01-DC1-POD02.svg)

A server to a server in another pod: the first leaf routes on the type-5 route and the second pod's leaf routes again on the host route.

1. H1 sends to its gateway 10.64.64.1. The destination MAC is the anycast MAC 0200.0000.00aa, which every leaf owns.
2. L1 routes in VRF PROD. It has no host route for 10.64.129.20, because type-2 routes stop at the pod boundary. The longest match is the type-5 route 10.64.129.0/24, which every POD02 leaf advertises. L1 picks one of up to four next hops, here POD02-L1.
3. L1 encapsulates with the L3 VNI 50001. Outer source 10.64.127.5, outer destination 10.64.191.5. The inner destination MAC is POD02-L1's router MAC, taken from the route's router-MAC extended community.
4. The underlay carries it: POD01 spine, then the plane's super-spine, then the POD02 spine of the same plane, then POD02-L1.
5. POD02-L1 decapsulates and routes again in VRF PROD. Inside its own pod it does have the host route 10.64.129.20/32, from the type-2 MAC-IP route of L3 and L4.
6. POD02-L1 encapsulates again, VNI 50001, outer 10.64.191.5 to 10.64.191.7, through a POD02 spine.
7. POD02-L3 decapsulates, routes into VLAN 1011 and sends to H3.

H1 sends with TTL 64. H3 receives it with TTL 62 when the first remote leaf is H3's own leaf, and with 61 when a second leaf routes it. The lab test of this path checks both values ([lab status](lab-status.md)). The extra hop costs one more spine crossing inside the remote pod; in return no leaf carries the host routes of the other twelve pods.

Within one pod, the same case is simpler. L1 has the /32 of a host on L3 and sends it there directly with VNI 50001.

### (c) North-south through the border pod

H1 to an internet address. The packet leaves VRF PROD through the PROD firewall cluster FW1 and enters VRF TRANSIT through the TRANSIT cluster FW5. The fabric has no path of its own between the two VRFs.

![walk full internet](diagrams/lab/walk-full-internet.svg)

A server to the internet: through the service leaf, the two firewall pairs, the border leaf and the edge switch to the ISP.

1. L1 routes in VRF PROD and matches the default route. That default is a type-5 route from the two service leaves, which learn it from FW1 (10.64.61.3, AS 4201000500) over eBGP in VLAN 3800. FW1 has a leg in PROD only.
2. L1 encapsulates with VNI 50001, outer 10.64.127.5 to 10.64.63.11 (SL1). The underlay path is pod spine, super-spine, then the service leaf's direct link.
3. SL1 decapsulates and routes to FW1 on VLAN 3800. The service leaves use one path per VRF toward the firewall, so a flow stays on one cluster member's state.
4. FW1 applies policy. How the packet gets from FW1 to FW5 is part of the firewall layer, not of this fabric: the firewall configs are outside this design.
5. FW5 (10.64.61.35, AS 4201000504) sends the packet into VRF TRANSIT on VLAN 3804. It learns the TRANSIT default from the service leaves over eBGP, and it is also where TRANSIT learns the routes back toward the tenant side.
6. The service leaf routes in VRF TRANSIT. The default there is a type-5 route from the border leaves, VNI 50100, outer 10.64.63.11 to 10.64.63.9 (BL1).
7. BL1 routes in TRANSIT to an edge switch over a /31 (here 10.64.60.0, EDGE1). The border leaves load-share over both edges and both links to each.
8. EDGE1 holds the internet default in its global table. It prefers ISP1 (local preference 200), then ISP2 (150). It sends the border leaves only a default route that came from an ISP, and sends the ISPs only the DC aggregates, 198.18.0.0/22 and 2001:db8:1::/48, each anchored with a Null0 route.

The fabric does no address translation. Return traffic from the internet is addressed to the DC aggregate, so the firewall layer must translate tenant addresses into it. The return path is then edge, border leaf, TRANSIT to FW5, and back through FW1 into PROD.

In the lab the edge and ISP part ran against FRR routers: route limits and default failover passed on [all 4 edges](lab-status.md). The lab had no firewall nodes, so the PROD and TRANSIT legs were rendered and checked but did not carry traffic.

### (d) Between pods and between DCs: stretched segments and the DCI

The design keeps layer 2 inside a pod. A segment is stretched only when Infrahub holds an approval for it, and an approval names one DC and the pods it spans. No layer 2 crosses the DCI. Between DCs, traffic is always routed.

**A stretched segment across two pods.** The lab has one: DC1-PROD-3000, VLAN 3000, subnet 10.95.192.0/24, spanning DC1-POD01 and DC1-POD02.

![design stretched walk](diagrams/design-stretched-walk.svg)

A stretched VLAN: the frame is bridged between two pods and the spines forward it on the underlay only.

1. L1 looks up HS2's MAC in VLAN 3000. The type-2 route came from POD02-L1 and L2, carrying route target 3000:1903000. The pod spines passed it because that route target is on their stretched list.
2. L1 encapsulates with VNI 1903000, outer 10.64.127.5 to 10.64.191.5.
3. Pod spine, super-spine and POD02 spine forward on the outer header.
4. POD02-L1 decapsulates and bridges to HS2. The TTL is unchanged.

Flooding for VLAN 3000 reaches all 16 leaves of both pods. The super-spines do not send these routes to the border pod, and the DCI switches drop them, so the segment cannot leak to DC2. The lab checked both halves: the stretched VLAN works, and the same test on an ordinary VLAN between pods fails as it should.

**Routed between DC1 and DC2.** H1 (DC1-POD01) to H4 (DC2-POD01, 10.96.65.20).

![walk full dc1 dc2](diagrams/lab/walk-full-dc1-dc2.svg)

A server in DC1 to a server in DC2: routed through the DCI switches and over the DCI circuits.

1. L1 routes in VRF PROD. 10.96.65.0/24 is a type-5 route whose next hop is a DC1 DCI switch. The DCI switches re-advertise the other DC's type-5 routes with their own VTEP as next hop (`domain remote`, `next-hop-self ... inter-domain`).
2. L1 encapsulates with VNI 50001, outer 10.64.127.5 to 10.64.63.13 (DC1-DCI1), through a pod spine and a super-spine.
3. DC1-DCI1 decapsulates and routes in VRF PROD. Its route for 10.96.65.0/24 came over the EVPN session to DC2-DCI1.
4. DC1-DCI1 encapsulates again with VNI 50001, outer 10.64.63.13 to 10.96.63.13, over its four DCI circuits. On those circuits the only underlay routes are the two DCI switches' loopbacks, tagged no-export.
5. DC2-DCI1 decapsulates, routes in VRF PROD, and encapsulates toward one of the DC2-POD01 leaves (VTEPs 10.96.127.x). If that leaf is not H4's own, it routes once more inside the pod, as in walk (b).

The walk shows the DCI1 path; the DCI2 path is the same with VTEPs 10.64.63.14 and 10.96.63.14. Each DC sees the other DC as a set of subnets behind two VTEPs. Its leaves never learn the other DC's VTEPs. The lab confirmed the path, the next hop and the route target. In the lab, all flows went [via DCI2](lab-status.md).

### (e) BUM traffic

Broadcast, unknown unicast and multicast use ingress replication. There is no multicast in the underlay.

![design bum](diagrams/design-bum.svg)

An ARP broadcast is copied once per VTEP inside the pod's VNI and goes nowhere else.

1. A leaf builds its flood list per VNI from type-3 (inclusive multicast) routes.
2. Type-3 routes for a pod VNI stay in the pod, so the flood list holds only that pod's leaves: 31 copies in a server pod, 7 in a lab pod, and none between pods. A stretched VNI floods to the leaves of its spanned pods only.
3. Each copy is a unicast VXLAN packet from the leaf's VTEP to each remote VTEP.
4. Of the two leaves of an ESI pair, only the designated forwarder for the VLAN sends flooded traffic to the server; the pair elects it with type-4 routes. A copy that arrives from the partner leaf is not sent back onto the same segment.

Storm control caps each BUM class at 5,000 pps per server port. cEOS does not enforce storm control, so this limit was not tested in the lab.

## Failure domains and convergence

A server pod is one of 13 pods per DC, about 8% of the servers. A fault or a config push inside a pod stays inside it, because the pod's host, flood and segment routes never leave the pod. A fault in a shared layer (a super-spine, a border pair member, a DCI path, an ISP) costs capacity, not reachability.

Loss on stop is measured while the element fails. Loss on restore is measured while it comes back; those results are under On-boot maintenance below and still fail their 1 s target.

| What fails | What the fabric does | Lab result |
| --- | --- | --- |
| Server link to one leaf | LACP drops the member; the other leaf's type-2 and type-1 routes keep the server reachable | [0 ms loss](lab-status.md) on link loss; [80 ms loss](lab-status.md) with fast LACP; [2,740 ms loss (limit 3,000 ms)](lab-status.md) when the link keeps carrier |
| One leaf | Its partner carries every dual-homed server; remote leaves withdraw the failed VTEP on BFD and BGP | not run as its own case |
| One leaf uplink | BFD drops the session; the leaf uses the other three spines | not run as its own case |
| One pod spine | Leaves lose 1 of 4 paths; its plane loses this pod's links | [0 ms loss](lab-status.md) on stop; restore fails ([7,200 ms](lab-status.md)) |
| One super-spine | Its plane runs on the other box | [100 ms loss](lab-status.md) on stop; restore fails ([8,100 ms](lab-status.md)) |
| A whole plane | Every pod loses one of four spines' uplinks: 25% of cross-pod capacity | not run |
| One DCI path | The other DCI pair carries all inter-DC traffic | not run |
| One ISP | The edge moves its default to its other ISP (local preference 150) | passed on [all 4 edges](lab-status.md) |
| One edge switch | The border leaves send everything to the other edge | not run |
| A whole pod | Other pods lose only that pod's subnets | not run |

### Maintenance and drain

A switch is drained with EOS BGP maintenance: a route-map that prepends the switch's own ASN twice on every BGP session, so neighbors route around it before anything is touched. The drain playbook checks a guard first: the switch's ESI partner, or the other spines of the same pod, must be active and healthy, and at most one pod spine may be drained at a time. It then waits until every fabric neighbor has moved its traffic away.

In the lab, a pod spine drained in 1.8 s. Stopping it after the drain still lost 100 ms against a limit of 0 ms, so this case [fails](lab-status.md). Ending the drain lost 0 ms.

### On-boot maintenance after a reload

A switch that reloads comes up with links before its routing table is full. To keep it from attracting traffic too early, every BGP switch starts in EOS on-boot maintenance with the same drain profile (`FABRIC-BOOT`) and leaves it after 2,400 seconds or when the operator ends it. On top of that, BGP waits for convergence before it advertises (`update wait-for-convergence`, `update wait-install`, convergence time 300 s, slow-peer time 90 s).

The 2,400 s value is for the lab only, set with margin above the longest time the lab took to bring all sessions to Established. Production needs a value measured on hardware.

Lab results:

- Before on-boot maintenance, a restarted super-spine lost 135,800 ms against a limit of 1,000 ms ([lab status](lab-status.md)). The 90 s slow-peer timer ended the convergence wait before all sessions were up.
- With on-boot maintenance, a restarted switch lost 7,200 ms (pod spine), 7,200 ms (drained pod spine) and 8,100 ms (super-spine) while it came back, against a limit of 1,000 ms. These cases [fail](lab-status.md).
- Ending on-boot maintenance lost [0 ms](lab-status.md) on all three.
- Every way of ending maintenance removes the maintenance stanza from the running config, so running matches the render. The save check fails if a stanza is left.
- Known limit: the restore time may come from the lab's own restore steps, which recreate container links and so bounce the neighbor's port. This is a likely cause, not a proven one, so the restore time is not settled.

A Day-2 push refuses a switch that is in any maintenance state, on-boot or operator drain, because a full config replace would remove the drain lines and undrain it without anyone noticing.

## Operations

### From Infrahub to configs

![design build deploy](diagrams/design-build-deploy.svg)

Build in Infrahub, then deploy through a plan that an approver starts with its SHA-256.

The pieces:

- **Schema.** Sites, halls, pods, pod types, VRFs, segment templates, stretch approvals and one `FabricDesign` object with every design value. Port maps sit on the device types.
- **Generators.** `pod_central` runs once per border pod and builds that DC's super-spines and border pod. `pod_site` runs once per server or lab pod and builds its switches, links, addresses, ASNs, ESIs and its ports on the super-spines. Both share one plan module, which is plain Python with no Infrahub client, so it can be tested offline. Every write is an upsert, so a second run changes nothing. A third generator, `config_targets`, puts each device in the artifact group of its role.
- **Templates.** One Jinja2 template per role: leaf, pod spine, super-spine, border leaf, service leaf, DCI, edge, DMZ. A template fails if a value it needs is missing; there are no defaults in templates.
- **Checks.** Two Infrahub checks run on every proposed change per pod: every value the pod plan needs is present and in range, and every cable joins two interfaces of the planned roles as one planned link.
- **Secrets.** No secret is rendered. Each config has one placeholder line that the push replaces with the TACACS+ key and a break-glass user read from a Vault-compatible store.

### From a change to the switches

A change starts as a pull request. CI runs the offline test suite, checks the branch is current, and renders a diff of every affected switch's config. A label can also start a lab check before deploy: the change is pushed to one cEOS in a lab first. After the merge, the objects are loaded into Infrahub and the generators run. The two workflows that reach switches, the lab check before deploy and the Day-2 deploy, need self-hosted runners and are not included here; their helper scripts are (`scripts/ci_*.py`).

The Day-2 push is started by hand, never by a merge. The first run only builds the plan: the waves, the canary, the full render of every switch, and a SHA-256 over the commit and all of these files. An approver reviews them, then starts the push on the same commit with that SHA-256. The push runs only if the starter is on the approver list and the SHA-256 matches. A plan from one commit can never approve another.

Waves come from Infrahub, by role:

1. Canary: the first leaf, alone.
2. Leaves.
3. Service and border leaves.
4. Pod spines.
5. DCI, edge and DMZ switches.
6. Super-spines.

A failed wave stops all later waves and sites. Each switch is pushed over eAPI in a configure session that replaces the whole running config. The session commits with a 5-minute timer. If the check after the commit fails, the session is not confirmed and EOS rolls back by itself. After a confirm, the push saves the config and checks that startup equals running. Before loading, it refuses a switch with a pending commit timer or any unit in maintenance.

In the lab, a push to every switch in waves followed by a second push gave [no change on 72 of 72 switches](lab-status.md). A bad change rolled back on the timer. A new VLAN added in Infrahub reached only the [24 switches](lab-status.md) whose config changed. A manual change on a switch showed up in the drift report on that switch and line.

### Upgrades

The upgrade playbook does one switch at a time, in role order: leaves, border, service, DCI, edge and DMZ switches, then pod spines, then super-spines. For each switch: check the image against its SHA-512, drain, install and reload, verify, undrain. It stops on the first failure and leaves that switch drained. Verify waits until the switch runs the target version, every BGP session is Established, its EVPN route count is back to the count before the upgrade, and no new alert is firing for it in Prometheus.

### Monitoring and alerting

Each DC runs its own stack, generated from Infrahub: gNMIc collects interface counters, oper status and BGP state over gNMI; Prometheus stores them; blackbox probes check each switch's management address on ICMP, eAPI and gNMI; an exporter counts EVPN routes per route type over eAPI; Alertmanager routes alerts; Grafana shows them. A nightly drift report compares every switch's running config with its render and pushes the counts to a Pushgateway. It reports drift and never fixes it.

The alerts are `bgp_session_down`, `fabric_link_down`, `interface_errors`, `scrape_down`, `telemetry_stale`, `probe_failed`, `config_drift` and `drift_report_stale`, each with its hold time and severity in Infrahub. In the lab, telemetry came from [72 of 72 switches](lab-status.md), [216 of 216 probes](lab-status.md) succeeded, and the BGP and probe alerts fired for the broken element only and cleared after repair. See `docs/MONITORING.md` for the stack in detail.

### Diagrams

`python -m diagrams` draws the fabric from the same Infrahub data the configs are rendered from, so a diagram never disagrees with a config. Each view is a Graphviz page (DOT and SVG) under its own folder, and nothing is written unless the pages match the Infrahub reply. Each page must hold its devices, sessions and labels exactly once, and the whole reply is checked against the pages: every device must be on a topology page, every cable, VRF, segment, firewall attachment, VLAN and management address must be where it belongs, and every fabric switch must have a Loopback0 and an ASN. Any miss fails the run. At full scale (28 pods, 924 switches) the five logical views make 110 pages, besides one physical page per pod and per hall.

- **physical**: per pod, the racks, devices and every cable with both interface names; per hall, the pods and their cables to the super-spines; a cable schedule (CSV) per pod.
- **underlay**: per pod and per hall, every device with its ASN and Loopback0, and one eBGP session per fabric cable. Each edge label names the two devices and lists the port pair of every session.
- **overlay**: per pod and per hall, the EVPN sessions between Loopback0 addresses, which devices are VTEPs (with the Loopback1 address) and which are route servers (a device without a VTEP loopback, the rule the spine templates apply), and the EVPN gateway sessions between the DCI switches of the two DCs.
- **tenancy**: per pod with segments (server and lab pods), each VRF with its L3 VNI and route target, each segment with its VLAN, L2 VNI, prefix, anycast gateway and route target (the forms the leaf template builds from those values), and the leaf pairs that carry them. A stretched segment is marked with the pods it spans.
- **services**: per DC, three pages for the border pod. The edge page shows the ISP, edge and border leaf links with the interface and addresses of both ends. The DCI page shows the DCI circuits the same way and the EVPN gateway sessions to the other DC. The firewall page shows the firewall links, each firewall VRF attachment (VRF, VLAN, prefix, firewall address and ASN), the L2-only DMZ VLANs with their gateways, and the VRFs of the DC.
- **management**: per DC, every Management1 address by pod, the management subnets and gateways, the management VRF and servers, and which devices are monitoring targets.

## Scale and limits

### Ports and pods

| Limit | Value | What happens when it is reached |
| --- | --- | --- |
| Leaves per pod | 32 (16 pairs) on 48 pod-spine ports | Build a new pod. A pod is never stretched past its spines. |
| Pods per DC | 13 at baseline, 14 at most | At 14 pods plus the border pod, each super-spine uses 62 of 64 ports. More needs chassis super-spines. |
| Pod blocks per DC | 128 /18s in the /11 | Index 0 and 127 are reserved; 126 pods fit before the address plan changes. |
| L2 VNI pod index | 89 | Keeps pod VNIs below the stretched range. |
| Stretched VLANs | 3000 to 3199, per DC | 200 stretched segments per DC. |

### Route scale

The numbers below come from a model that reads the Infrahub object files and counts EVPN routes per role. H is the number of hosts per dual-homed server, each with one MAC and one IPv4 address. The model assumes 4 type-2 routes per host.

| Role (EVPN routes held) | H = 1 | H = 10 | H = 20 | H = 50 |
| --- | --- | --- | --- | --- |
| Server-pod leaf | 83,280 | 101,712 | 122,192 | 183,632 |
| Pod spine (server pod) | 83,290 | 101,722 | 122,202 | 183,642 |
| Super-spine, border or service leaf | 33,786 | 33,786 | 33,786 | 33,786 |
| DCI switch | 67,562 | 67,562 | 67,562 | 67,562 |
| Leaf MAC table use (of 160K) | 0.3% | 3.2% | 6.4% | 16.0% |
| Leaf IPv4 host route use (of 144K) | 0.4% | 3.6% | 7.1% | 17.8% |

The largest block on a leaf is type 1: 45,056 routes at every H, because every server trunk carries all 43 VLANs. IPv4 prefix use is 1,145 of 32K. The roles outside the server pods do not grow with H, because no server host route reaches them. No hardware table is exceeded up to H = 50. Arista publishes no EVPN route or path limit for the leaf, and at H = 20 a leaf holds about 480,000 BGP paths, so a hardware test should confirm this before production relies on it.

### Session limits

| Session | Limit | Why |
| --- | --- | --- |
| Underlay, every switch | 12,000 routes per peer | Loopbacks only |
| Leaf and spine EVPN | none | A limit there would cut a pod off at full scale |
| DCI to DCI EVPN | 26,000 routes | The modelled full-build count times 1.5, rounded up |
| ISP | 1,500,000 IPv4, 400,000 IPv6; 10 accepted | Only a default is accepted from an ISP |

The Infrahub scale test built all 26 server and lab pods and both border pods, rendered 924 configs, and a second run changed nothing. A full generator run of all pods finished inside its time target.

## Out of scope

- **Firewall configuration.** Firewalls are separate products with their own config and policy; the design only defines how they attach and peer.
- **CloudVision and other management platforms.** Configs come from Infrahub and go out over eAPI; adding a second source of truth would defeat the design.
- **Other vendors and other fabric types.** The templates are EOS only. Another vendor, or a low-latency trading fabric, would be a separate design.
- **Hardware performance.** Line rate, buffers, optics and power were not measured; the lab is virtual.
- **Storm control in practice.** cEOS does not enforce it.
- **Layer 2 between DCs.** Not a gap: the design routes between DCs on purpose.
- **Server and hypervisor configuration.** Only the LACP settings a server needs are stated.
- **Day-0 provisioning.** The configs are complete startup configs; how a new switch first gets one is not part of this design.

## Future design

These items fit the design and have a place in Infrahub or the code, but are not built or not proven.

**Not covered by the lab.**

- An IPv6 data plane. TRANSIT carries IPv6 on the edge links and the TRANSIT firewall attachment in the configs, but no IPv6 traffic test has run. Tenant VRFs are IPv4 only.
- Multi-tenancy with firewalls. Tenant isolation and the north-south path through a firewall need firewall nodes in the lab.
- Management-plane security: TLS and authorization on gNMI, and real TACACS+ servers.
- A cold reload of the whole border pod.
- Grafana dashboards with live data.
- The drain playbook and the drift alert as lab cases. Both exist; neither has run end to end in the lab.

**Production path from cEOS to hardware.**

- Measure on-boot time on hardware: reload one switch of each BGP role and time it to all sessions Established. Set the on-boot maintenance duration from that.
- Decide whether on-boot maintenance should also cover BGP peers in VRFs (toward ISPs and firewalls). Today it covers default-VRF peers only.
- The restore window has no confirmed cause; it does not yet meet its 1 s limit, and the drained-stop loss is not yet 0.
- Whether inter-DC flows should spread across both DCI pairs is not settled.
- Add alert delivery targets, long-term metric storage and per-site storage sizing.

**Growth.**

- Past 14 server pods per DC: chassis super-spines, about 48 to 63 pods per DC. Not sized in detail.
- A 1:1 pod type for storage or AI racks, where 2:1 is too tight.
- A third DC with the same pod design.

## Testing

The design was checked at three levels.

- **Infrahub at scale.** Both DCs at full size, 26 server and lab pods plus the two border pods, 924 switches (948 devices with the firewall and ISP stand-ins), generated and rendered from empty, then generated again with no change.
- **A 72-switch cEOS lab** across both DCs: three lab pods, both border pods, all 16 super-spines, four FRR routers as ISPs and Linux test hosts. It has every switch role and every link type of the full fabric, and the other pods are copies of its pods.
- **CI checks** on every change: offline tests of the plan module, templates, checks, Day-2 and upgrade code, and promtool tests of every alert rule.

The lab test scripts are in `lab/fullab/`. The main lab tests, each with its result and measured value, are in [docs/lab-status.md](lab-status.md), generated from the lab test records. Bring-up, every packet walk the lab could run, server-link and spine failover, ISP failover, Day-2 push, rollback, drift and monitoring passed. Three cases fail: the stop of a drained pod spine, and the restore after a restart, with or without on-boot maintenance. Tenant isolation and north-south through a firewall were not run, because the lab had no firewall nodes, and neither were the drain playbook and the drift alert.

Monitoring is described in `docs/MONITORING.md`.
