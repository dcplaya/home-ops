# Cilium Dual-Stack IPv6 & BGP Notes

## Current Setup

- **Nodes (`bond0`):** Static IPv4 (`10.200.2.11`–`10.200.2.18`) + SLAAC IPv6 GUA via Comcast Prefix Delegation (`2601:642:4e00:2a65::/64` on UniFi `br2002`).
- **Pod / Service CIDRs:** Static ULA (`fd00:10:244::/56` pods, `fd00:10:96::/112` ClusterIPs).
- **LoadBalancer IP Pool:** Static ULA (`fd00:200:2::100`–`fd00:200:2::250`) advertised via BGP `/128` routes.
- **IPv6 BGP Peering (`app/networks.yaml`):**
  - Cilium (`AS 64514`) peers `peer-64513-v6` directly with UniFi `br2002`'s GUA (`2601:642:4e00:2a65::1`, `AS 64513`).
  - UniFi FRR uses `bgp listen range 2000::/3 peer-group kubernetes-v6`, so UniFi automatically accepts any new node GUAs if Comcast rotates the delegated prefix.

### Current UniFi FRR Config

```frr
router bgp 64513
 bgp router-id 10.10.255.1
 no bgp ebgp-requires-policy
 neighbor kubernetes peer-group
 neighbor kubernetes remote-as 64514
 bgp listen range 10.200.2.0/24 peer-group kubernetes
 !
 neighbor kubernetes-v6 peer-group
 neighbor kubernetes-v6 remote-as 64514
 bgp listen range 2000::/3 peer-group kubernetes-v6
 !
 address-family ipv4 unicast
  neighbor kubernetes next-hop-self
  neighbor kubernetes soft-reconfiguration inbound
  no neighbor kubernetes-v6 activate
 exit-address-family
 !
 address-family ipv6 unicast
  neighbor kubernetes-v6 activate
  neighbor kubernetes-v6 next-hop-self
  neighbor kubernetes-v6 soft-reconfiguration inbound
  neighbor kubernetes-v6 allowas-in
 exit-address-family
```

---

## If Comcast Rotates the Delegated IPv6 Prefix

Because the LoadBalancer VIPs (`fd00:200:2::100`–`::250`), pod/service CIDRs, UniFi DNS `AAAA` records, and UniFi's `bgp listen range 2000::/3` are all prefix-independent, **the only line that needs updating if Comcast changes your `/60` is `peerAddress` on `peer-64513-v6` in `app/networks.yaml`**:

1. Grab UniFi's new `br2002` GUA (`ip -br addr | grep 10.200.2.1` on UniFi).
2. Update `peerAddress` on `peer-64513-v6` in `app/networks.yaml`.

---

## Eliminating Comcast Prefix Dependency Permanently

### Why IPv4-session and `fe80::` peering aren't used on Cilium `1.20.x`

- **IPv6 over the IPv4 BGP session (`10.200.2.1`):** Cilium advertises `ipv6/unicast` routes with an IPv4-mapped next-hop (`::ffff:10.200.2.x`), which FRR/Linux cannot install as a routable IPv6 next-hop.
- **`autoDiscovery.mode: DefaultGateway` (`fe80::`):** Explicitly rejected by Cilium (`link local address is not supported for default gateway mode of bgp auto-discovery`).

### Option 1 (Recommended — Works Today): Dedicated Static-ULA VLAN for IPv6 BGP

UniFi does not allow both Prefix Delegation and a static ULA on the same VLAN (`br2002`), so dedicate a tiny internal-only VLAN for IPv6 BGP peering:

1. **UniFi:** Create an internal-only VLAN (e.g., VLAN `2003`) with IPv6 set to **Static** (`fd00:200:3::1/64`) and tag it on cluster switch ports.
2. **Talos (`talos/talconfig.yaml`):** Add VLAN `2003` (`bond0.2003`) with static `fd00:200:3::11/64`–`fd00:200:3::18/64`. Keep `bond0` on SLAAC GUA for internet IPv6, and do **not** add `fd00:200:3::/64` to `machine.kubelet.nodeIP.validSubnets`.
3. **Cilium:**
   - Ensure `bond0.2003` is included in Cilium `devices` (e.g., `devices: "bond0 bond0.2003"`).
   - Set `peerAddress: "fd00:200:3::1"` on `peer-64513-v6` in `app/networks.yaml`.
4. **UniFi FRR:** Replace `bgp listen range 2000::/3 peer-group kubernetes-v6` with `bgp listen range fd00:200:3::/64 peer-group kubernetes-v6`.

**Pros:** Native UniFi GUI config (survives firmware updates), 1-line dynamic FRR listen range, 100% immune to Comcast prefix changes and node MAC/NIC swaps.

### Option 2 (Available in Cilium `v1.21.0+`): Explicit Zone-Scoped Link-Local Peering

Cilium **PR #47394** (*"feat(bgp): support BGP unnumbered peering (RFC 5549 / ENHE)"*) was merged Oct 30, 2026 and is included in `v1.21.0-pre.5` (stable `v1.21.0` expected ~late Jan / early Feb 2027).

**Important shared-VLAN caveats:**
- **`autoDiscovery.mode: Unnumbered` is point-to-point only:** Cilium sends Router Advertisements on the interface and requires *exactly one* router neighbor to remain—on a shared VLAN (`bond0` with 8 nodes + UniFi), all 8 nodes would see each other as routers and fail discovery (and FRR's `neighbor br2002 interface` only supports a single peer per interface).
- **`autoDiscovery.mode: DefaultGateway`** still rejects `fe80::` in `v1.21.0-pre.5`.
- **What does work in `v1.21.0+`:** PR #47394 added GoBGP support for zone-scoped link-local addresses (`peerAddress: "fe80::2a70:4eff:fe7a:16ae%bond0"`). On UniFi FRR, because `bgp listen range fe80::/10` is not supported, you must list all 8 node EUI-64 `fe80::` peers explicitly with `interface br2002`:
  ```frr
  neighbor fe80::2e0:4cff:fe08:730 peer-group kubernetes-v6
  neighbor fe80::2e0:4cff:fe08:730 interface br2002
  # ...repeat for each node
  ```

---

## Remaining IPv6 Follow-Up

- **`rook-ceph` pods:** Deferred restarting the 68 `rook-ceph` pods while Ceph was actively backfilling with a nearfull OSD. Once Ceph recovery is complete and healthy, those pods can be restarted (or left IPv4-only until `dualStack` is enabled in `CephCluster`).
