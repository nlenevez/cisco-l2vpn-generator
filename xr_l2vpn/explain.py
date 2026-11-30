"""Training view: show how each YAML service becomes IOS-XR CLI, step by step."""
from __future__ import annotations

from .model import Model, plans
from .render import render_cli

KIND = {0: "port-mode", 1: "single VLAN tag", 2: "QinQ (two tags)"}


def _side(label, ep, m):
    r = m.routers[ep.router]
    lines = [f"  {label}: router {ep.router} (loopback {r.loopback}), port {ep.interface}"]
    if ep.tags == 0:
        lines.append("     no VLAN in the endpoint  ->  port-mode: the whole physical port is the")
        lines.append("     attachment circuit. Every frame (untagged and tagged) is carried as-is.")
        lines.append(f"     config goes on the main interface {ep.ifname} under 'l2transport'.")
        if ep.propagate_remote_status:
            lines.append("     propagate_remote_status  ->  'propagate remote-status': if the circuit")
            lines.append("     goes down (far-end port or the pseudowire), this port is brought down")
            lines.append("     too, so the customer's equipment sees the outage.")
    elif ep.tags == 1:
        lines.append(f"     '.{ep.vlan}'  ->  one VLAN tag. Sub-interface {ep.ifname} matches frames")
        lines.append(f"     tagged {ep.vlan} exactly; 'pop 1' removes the tag on the way in and puts it")
        lines.append("     back on the way out, so the core carries the frame untagged.")
    else:
        lines.append(f"     '.{ep.outer_vlan}.{ep.inner_vlan}'  ->  QinQ: outer tag {ep.outer_vlan}, inner "
                     f"tag {ep.inner_vlan}.")
        lines.append(f"     Sub-interface {ep.ifname} (outer+inner digits joined); 'pop 2' removes both")
        lines.append("     tags in and restores both out.")
    if ep.l2_mtu:
        lines.append(f"     mtu {ep.mtu} payload + 14 Ethernet + 4 per tag = L2 MTU {ep.l2_mtu}")
    return lines


def explain(m: Model, ids=None) -> str:
    out = []
    for s in m.services:
        if ids and s.key not in ids and str(s.id) not in ids:
            continue
        kind = ("LDP pseudowire (classic 'l2vpn xconnect')" if s.transport == "ldp"
                else "BGP EVPN-VPWS (point-to-point EVPN)")
        out += ["=" * 78, f"Circuit {s.key}: {s.description}", f"  transport: {s.transport}  ->  {kind}",
                f"  xconnect group {m.xconnect_group}, p2p name {s.name}" + (" (from the circuit key)" if s.name in (f"L2-{s.key}", s.key) else " (name: in the YAML)"), ""]
        out.append("How the endpoints are read:")
        out += _side("src", s.a, m) + _side("dst", s.b, m)
        if s.a.tags != s.b.tags or (s.a.tags == 1 and s.a.vlan != s.b.vlan):
            out.append("  The two ends differ: each PE removes its own tags on ingress and adds its")
            out.append("  own on egress, so different VLANs (or tagged-to-untagged) just work.")
        out.append("")
        out.append("How the two PEs find each other:")
        if s.transport == "ldp":
            ra, rb = m.routers[s.a.router], m.routers[s.b.router]
            out += [f"  LDP: each PE names the OTHER PE's loopback and the same pw-id {s.id}",
                    f"  (the circuit ID). {s.a.router} -> neighbor {rb.loopback}, "
                    f"{s.b.router} -> neighbor {ra.loopback}.",
                    f"  Control word: ON. The pseudowire uses pw-class {s.pw_class}, and"]
            if s.pw_class == m.cw_class:
                out += [f"  xr-l2vpn creates 'pw-class {s.pw_class}' with 'control-word' on each PE"
                        " (shown at",
                        "  the top of the l2vpn block below)."]
            else:
                out += [f"  pw-class {s.pw_class} is your own: it must already exist on the router."]
        else:
            out += [f"  EVPN: no neighbour address. Both PEs join EVI {s.evi}; BGP (l2vpn evpn)",
                    "  carries the circuit. Each side has a local ID ('source') and expects the",
                    "  far end's ID ('target'):",
                    f"    {s.a.router}: source {s.ac_id_a}  target {s.ac_id_b}",
                    f"    {s.b.router}: source {s.ac_id_b}  target {s.ac_id_a}",
                    "  (both default to the circuit ID). No pw-class and no control-word",
                    "  setting: EVPN does not need one. ('show l2vpn xconnect detail' shows",
                    "  what the router negotiated; XRv9000 26.3.1 shows it disabled.)"]
        out.append("")
        for name, rp in plans(m, only={s.id}).items():
            if rp.interfaces or rp.xconnects:
                cli = render_cli(rp).rstrip().splitlines()
                out.append(f"CLI generated for {name}:")
                out += ["    " + l for l in cli[1:]]     # drop the header comment
                out.append("")
    return "\n".join(out) + "\n"
