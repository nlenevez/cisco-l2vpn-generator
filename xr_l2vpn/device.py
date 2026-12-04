"""NETCONF side: connect, preflight, read the managed subset back, push."""
from __future__ import annotations

import re
from xml.etree import ElementTree as ET

from .model import BD, MANAGED_TAG, Iface, RouterPlan, XC
from .render import NS, OPTIONAL_MODULES, REQUIRED_MODULES

Q = {k: "{%s}" % v for k, v in NS.items()}


def connect(router, username, password=None, key_filename=None, timeout=60):
    from ncclient import manager
    from ncclient.transport.errors import AuthenticationError
    try:
        return _connect(manager, router, username, password, key_filename, timeout)
    except AuthenticationError:
        raise SystemExit(f"[{router.name}] NETCONF login failed for user {username!r} at "
                         f"{router.host}:{router.port} (check --username / --password)")


def _connect(manager, router, username, password, key_filename, timeout):
    return manager.connect(
        host=router.host, port=router.port, username=username, password=password,
        key_filename=key_filename, hostkey_verify=False, allow_agent=bool(key_filename),
        look_for_keys=bool(key_filename), timeout=timeout,
        device_params={"name": "iosxr"})


def capabilities(m):
    caps = list(m.server_capabilities)
    mods = set()
    for c in caps:
        mm = re.search(r"[?&]module=([^&]+)", c)
        if mm:
            mods.add(mm.group(1))
    return {
        "candidate": any(":candidate" in c for c in caps),
        "validate": any(":validate" in c for c in caps),
        "confirmed": any(":confirmed-commit" in c for c in caps),
        "confirmed11": any(":confirmed-commit:1.1" in c for c in caps),
        "rollback_on_error": any(":rollback-on-error" in c for c in caps),
        "modules": mods,
    }


def preflight(caps, plan):
    """Problems that must stop a push before anything is sent."""
    from .render import needs_qos
    p = []
    if not caps["candidate"]:
        p.append("device does not advertise :candidate (needed to stage and diff)")
    for mod in REQUIRED_MODULES:
        if mod not in caps["modules"]:
            p.append(f"device does not advertise YANG module {mod}")
    if needs_qos(plan) and OPTIONAL_MODULES["qos"] not in caps["modules"]:
        p.append(f"a service-policy is used but {OPTIONAL_MODULES['qos']} is not advertised")
    return p


def scoped_filter(interface_names, group, pw_classes=()):
    """Subtree filter: the named interfaces (all, if None) + the managed group"""
    ifs = ""
    if interface_names is None:
        ifs = f'<interface-configurations xmlns="{NS["ifmgr"]}"/>'
    elif interface_names:
        ifs = f'<interface-configurations xmlns="{NS["ifmgr"]}">' + "".join(
            f"<interface-configuration>"
            f"<interface-name>{n}</interface-name></interface-configuration>"
            for n in sorted(interface_names)) + "</interface-configurations>"
    pwc = ("<pseudowire-classes>" + "".join(
        f"<pseudowire-class><name>{n}</name></pseudowire-class>" for n in pw_classes)
        + "</pseudowire-classes>") if pw_classes else ""
    grp = (f'<l2vpn xmlns="{NS["l2vpn"]}"><database>{pwc}<xconnect-groups><xconnect-group>'
           f"<name>{group}</name></xconnect-group></xconnect-groups>"
           f"<bridge-domain-groups><bridge-domain-group><name>{group}</name>"
           f"</bridge-domain-group></bridge-domain-groups></database></l2vpn>"
           f'<evpn xmlns="{NS["l2vpn"]}"><evpn-tables><evpn-instances/></evpn-tables></evpn>')
    return f'<filter type="subtree">{ifs}{grp}</filter>'


def shut_ports(m, names):
    """Which of these interfaces are configured 'shutdown' (read only)."""
    if not names:
        return []
    flt = ("subtree", f'<interface-configurations xmlns="{NS["ifmgr"]}">' + "".join(
        f"<interface-configuration><interface-name>{n}</interface-name>"
        f"<shutdown/></interface-configuration>" for n in sorted(names)) + "</interface-configurations>")
    root = ET.fromstring(get_xml(m, "running", flt))
    I = Q["ifmgr"]
    return sorted(ic.findtext(I + "interface-name") for ic in root.iter(I + "interface-configuration")
                  if ic.find(I + "shutdown") is not None)


def get_xml(m, source, flt):
    return m.get_config(source=source, filter=flt).data_xml


def managed_interface_names(m, source="running", tag=MANAGED_TAG):
    """Every interface whose description carries MANAGED_TAG (for --prune)."""
    flt = ("subtree", f'<interface-configurations xmlns="{NS["ifmgr"]}">'
           f"<interface-configuration><interface-name/>"
           f"<description/></interface-configuration></interface-configurations>")
    root = ET.fromstring(get_xml(m, source, flt))
    out = set()
    for ic in root.iter(Q["ifmgr"] + "interface-configuration"):
        d = ic.findtext(Q["ifmgr"] + "description") or ""
        if d.endswith(tag):
            out.add(ic.findtext(Q["ifmgr"] + "interface-name"))
    return out


_OWNED = {"active", "interface-name", "description", "interface-mode-non-physical",
          "mtus", "ethernet-service", "shutdown"}
_OWNED_L2 = {"enabled", "propagate-remote-status", "pac"}


def _local(tag):
    return tag.split("}", 1)[-1]


def _leaves(el, prefix):
    kids = list(el)
    if not kids:
        v = (el.text or "").strip()
        return [prefix + (f" = {v}" if v else "")]
    out = []
    for k in kids:
        out += _leaves(k, f"{prefix}/{_local(k.tag)}")
    return out


def unmanaged_leaves(xml_text):
    """{interface: [leaf path = value, ...]} for configuration on the given"""
    root = ET.fromstring(xml_text)
    I, L = Q["ifmgr"], Q["l2vpn"]
    out = {}
    for ic in root.iter(I + "interface-configuration"):
        name = _t(ic, I + "interface-name")
        found = []
        for child in ic:
            tag = _local(child.tag)
            if tag in _OWNED:
                continue
            if child.tag == L + "l2-transport":
                for k in child:
                    if _local(k.tag) not in _OWNED_L2:
                        found += _leaves(k, f"l2-transport/{_local(k.tag)}")
                continue
            found += _leaves(child, tag)
        if found:
            out[name] = found
    return out


def _t(el, path):
    v = el.find(path)
    return None if v is None else (v.text or "").strip()


def parse(xml_text, router, group, evis=()) -> RouterPlan:
    """Device XML (interfaces + group) -> RouterPlan, so it can be rendered as"""
    rp = RouterPlan(router, group)
    root = ET.fromstring(xml_text)
    I, E, L, QS = Q["ifmgr"], Q["eth"], Q["l2vpn"], Q["qos"]
    for ic in root.iter(I + "interface-configuration"):
        name = _t(ic, I + "interface-name")
        es = ic.find(E + "ethernet-service")
        enc = es.find(E + "encapsulation") if es is not None else None
        outer = _t(enc, E + "outer-range1-low") if enc is not None else None
        inner = _t(enc, E + "inner-range1-low") if enc is not None else None
        rw = _t(es, f"{E}rewrite/{E}rewrite-type") if es is not None else None
        tags = 2 if inner else (1 if outer else 0)
        l2 = ic.find(L + "l2-transport")
        mtu_el = ic.find(f"{I}mtus/{I}mtu")
        pol = {}
        if l2 is not None:
            for d in ("input", "output"):
                pol[d] = _t(l2, f"{QS}pac/{QS}qos/{QS}{d}/{QS}service-policy/{QS}service-policy-name")
        iface = Iface(
            name=name, parent=name.split(".")[0], tags=tags,
            outer=int(outer) if outer else None, inner=int(inner) if inner else None,
            description=_t(ic, I + "description") or "",
            mtu=int(_t(mtu_el, I + "mtu")) if mtu_el is not None else None,
            mtu_owner=_t(mtu_el, I + "owner") if mtu_el is not None else "",
            policy_in=pol.get("input"), policy_out=pol.get("output"),
            propagate_remote_status=(l2 is not None and l2.find(E + "propagate-remote-status") is not None))
        iface._rewrite = rw                                   # for drift checks
        iface.shutdown = ic.find(I + "shutdown") is not None
        iface._l2 = (ic.find(I + "interface-mode-non-physical") is not None) or \
                    (l2 is not None and l2.find(L + "enabled") is not None)
        iface.active = _t(ic, I + "active") or "act"
        same = next((x for x in rp.interfaces if x.name == name), None)
        if same is None:
            rp.interfaces.append(iface)
        elif same.active == "pre" and iface.active == "act":   # both forms: the active one counts
            rp.interfaces[rp.interfaces.index(same)] = iface
    for pc in root.iter(L + "pseudowire-class"):
        if _t(pc, f"{L}mpls-encapsulation/{L}control-word") == "enable":
            rp.cw_classes.append(_t(pc, L + "name"))
    for g in root.iter(L + "xconnect-group"):
        if _t(g, L + "name") != group:
            continue
        for p in g.iter(L + "p2p-xconnect"):
            xc = XC(name=_t(p, L + "name"), description=_t(p, L + "p2p-description") or "",
                    interface=_t(p, f"{L}attachment-circuits/{L}attachment-circuit/{L}name") or "",
                    transport="ldp")
            pw = p.find(f"{L}pseudowire-neighbor-pseudowire-ids/{L}pseudowire-neighbor-pseudowire-id")
            ev = p.find(f"{L}pseudowire-evpns/{L}pseudowire-evpn")
            if pw is not None:
                xc.neighbor = _t(pw, L + "neighbor")
                xc.pw_id = int(_t(pw, L + "pseudowire-id"))
                xc.pw_class = _t(pw, L + "class")
            elif ev is not None:
                xc.transport = "evpn"
                xc.evi = int(_t(ev, L + "eviid"))
                xc.target = int(_t(ev, L + "remote-acid"))
                xc.source = int(_t(ev, L + "source-acid"))
                xc.pw_class = _t(ev, L + "class")
            rp.xconnects.append(xc)
    for g in root.iter(L + "bridge-domain-group"):
        if _t(g, L + "name") != group:
            continue
        for b in g.iter(L + "bridge-domain"):
            evi = _t(b, f"{L}bridge-domain-evis/{L}bridge-domain-evi/{L}vpn-id")
            bd = BD(name=_t(b, L + "name"), description=_t(b, L + "bridge-description") or "",
                    evi=int(evi) if evi else 0,
                    interfaces=[_t(ac, L + "name") for ac in b.iter(L + "bd-attachment-circuit")])
            bd.interfaces.sort(key=lambda n: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", n)])
            rp.bds.append(bd)
    wanted = set(evis) | {bd.evi for bd in rp.bds}
    for ei in root.iter(L + "evpn-instance"):
        vid = int(_t(ei, L + "vpn-id"))
        if vid in wanted and ei.find(f"{L}evpn-instance-advertise-mac/{L}enable") is not None:
            rp.evis.append(vid)
    rp.interfaces.sort(key=lambda i: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", i.name)])
    rp.xconnects.sort(key=lambda x: x.name)
    rp.bds.sort(key=lambda b: b.name)
    rp.evis = sorted(set(rp.evis))
    return rp
