"""Service model: load the YAML, validate it, and build one plan per router."""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from typing import Optional

import yaml

MANAGED_TAG = "[xr-l2vpn]"
TRANSPORTS = ("ldp", "evpn", "elan")
IFACE_RE = re.compile(
    r"^(GigabitEthernet|TenGigE|TwentyFiveGigE|FortyGigE|FiftyGigE|HundredGigE|"
    r"TwoHundredGigE|FourHundredGigE|EightHundredGigE|Bundle-Ether)"
    r"(\d+(/\d+){0,4})$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,38}$")   # XR p2p / xconnect-group names
ETH_HDR, TAG = 14, 4


class ModelError(Exception):
    """Raised with every validation problem found, not just the first."""

    def __init__(self, problems):
        self.problems = problems
        super().__init__("\n".join(problems))


@dataclass
class Router:
    name: str
    host: str
    loopback: str
    port: int = 830


@dataclass
class Endpoint:
    router: str
    interface: str                  # parent (physical/bundle) interface
    vlan: Optional[int] = None      # single dot1q tag  -> sub-interface, pop 1
    outer_vlan: Optional[int] = None
    inner_vlan: Optional[int] = None  # QinQ -> sub-interface, pop 2
    subinterface: Optional[int] = None
    description: Optional[str] = None
    policy_in: Optional[str] = None
    policy_out: Optional[str] = None
    propagate_remote_status: bool = False
    mtu: Optional[int] = None       # payload MTU; L2 MTU adds 14 + 4/tag

    @property
    def tags(self):
        if self.inner_vlan is not None:
            return 2
        return 1 if self.vlan is not None else 0

    @property
    def outer(self):
        return self.outer_vlan if self.inner_vlan is not None else self.vlan

    @property
    def ifname(self):
        if self.tags == 0:
            return self.interface
        if self.subinterface is not None:
            sub = self.subinterface
        elif self.tags == 2:
            sub = int(f"{self.outer_vlan}{self.inner_vlan}")
        else:
            sub = self.vlan
        return f"{self.interface}.{sub}"

    @property
    def l2_mtu(self):
        return None if self.mtu is None else self.mtu + ETH_HDR + TAG * self.tags

    @property
    def mtu_owner(self):
        """XR interface-configuration mtu owner: sub_vlan for sub-interfaces,"""
        if self.tags:
            return "sub_vlan"
        kind = IFACE_RE.match(self.interface).group(1)
        return "etherbundle" if kind == "Bundle-Ether" else kind


@dataclass
class Service:
    id: int
    name: str
    description: str
    transport: str
    a: Optional[Endpoint]               # p2p only
    b: Optional[Endpoint]
    pw_class: Optional[str] = None      # ldp
    evi: Optional[int] = None           # evpn
    ac_id_a: Optional[int] = None       # evpn source on A / target on B
    ac_id_b: Optional[int] = None       # evpn source on B / target on A
    key: str = ""                       # the circuit key as written in the YAML
    members: list = field(default_factory=list)   # elan only

    def endpoints(self):
        return self.members if self.transport == "elan" else [self.a, self.b]


@dataclass
class Model:
    routers: dict
    services: list
    xconnect_group: str
    path: str = ""
    cw_class: str = "CW"      # default pw-class; xr-l2vpn creates it with control-word
    tag: str = MANAGED_TAG    # ends every description the tool writes; marks what it owns


ABBREV = [("FourHundredGigE", "FH"), ("TwoHundredGigE", "TH"), ("HundredGigE", "Hu"),
          ("FiftyGigE", "Fi"), ("FortyGigE", "Fo"), ("TwentyFiveGigE", "TF"),
          ("TenGigE", "Te"), ("GigabitEthernet", "Gi"), ("Bundle-Ether", "BE")]
ENDPOINT_RE = re.compile(r"^\s*(\S+)\s+([A-Za-z-]+)(\d+(?:/\d+){0,4})((?:\.\d+){0,2})\s*$")
ENDPOINT_KEYS = {"router", "interface", "vlan", "outer_vlan", "inner_vlan", "subinterface",
                 "description", "policy_in", "policy_out", "propagate_remote_status", "mtu"}
SERVICE_KEYS = {"id", "members", "description", "transport", "name", "mtu", "pw_class", "evi",
                "ac_ids", "propagate_remote_status"}
P2P_ONLY = ("pw_class", "evi", "ac_ids", "propagate_remote_status")
RENAMED = {"a": "members", "b": "members", "src": "members", "dst": "members",
           "ac_id_a": "ac_ids", "ac_id_b": "ac_ids", "ac_id_src": "ac_ids", "ac_id_dst": "ac_ids",
           "host": "mgmt", "services": "circuits"}
ROUTER_KEYS = {"loopback", "mgmt", "port"}
BUILTIN = {"transport": "evpn", "xconnect_group": "XR-L2VPN", "pw_class": "CW", "evi": 100,
           "tag": MANAGED_TAG,
           "propagate_remote_status": False}


def expand_iface(typ):
    """'Gi' / 'gi' / 'GigabitEthernet' -> 'GigabitEthernet'. Returns None if unknown."""
    for full, short in ABBREV:
        if typ.lower() in (full.lower(), short.lower()):
            return full
    return None


def _int(v, what, problems, lo, hi):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not (lo <= v <= hi):
        problems.append(f"{what}: {v!r} must be a whole number {lo}-{hi}")
        return None
    return v


def _endpoint(raw, where, problems):
    """Endpoint from either the one-line form  'pe1 Gi0/0/0/1.101'  or a mapping."""
    if isinstance(raw, str):
        m = ENDPOINT_RE.match(raw)
        if not m:
            problems.append(f"{where}: {raw!r} should look like 'pe1 Gi0/0/0/1' or "
                            f"'pe1 Gi0/0/0/1.101' or 'pe1 Gi0/0/0/1.100.200'")
            return Endpoint(router="", interface="")
        router, typ, num, tags = m.groups()
        full = expand_iface(typ)
        if not full:
            problems.append(f"{where}: unknown interface type {typ!r} in {raw!r} "
                            f"(use e.g. Gi, Te, TF, Hu, FH, BE or the full IOS-XR name)")
            full = typ
        vlans = [int(t) for t in tags.split(".")[1:]]
        e = {"router": router, "interface": full + num}
        if len(vlans) == 1:
            e["vlan"] = vlans[0]
        elif len(vlans) == 2:
            e["outer_vlan"], e["inner_vlan"] = vlans
    elif isinstance(raw, dict):
        e = dict(raw)
        bad = set(e) - ENDPOINT_KEYS
        if bad:
            problems.append(f"{where}: unknown keys {sorted(bad)}")
        m = re.match(r"^([A-Za-z-]+)(\d.*)$", str(e.get("interface", "")))
        if m and expand_iface(m.group(1)):
            e["interface"] = expand_iface(m.group(1)) + m.group(2)
    else:
        problems.append(f"{where}: give 'router interface' as text, e.g. 'pe1 Gi0/0/0/1.101'")
        return Endpoint(router="", interface="")
    return Endpoint(
        router=str(e.get("router", "")), interface=str(e.get("interface", "")),
        vlan=_int(e.get("vlan"), f"{where} vlan", problems, 1, 4094),
        outer_vlan=_int(e.get("outer_vlan"), f"{where} outer vlan", problems, 1, 4094),
        inner_vlan=_int(e.get("inner_vlan"), f"{where} inner vlan", problems, 1, 4094),
        subinterface=_int(e.get("subinterface"), f"{where} subinterface", problems, 1, 2147483647),
        description=e.get("description"),
        policy_in=e.get("policy_in"), policy_out=e.get("policy_out"),
        propagate_remote_status=e.get("propagate_remote_status"),   # None = not set on this end
        mtu=e.get("mtu"))


def load(path) -> Model:
    with open(path) as f:
        doc = yaml.safe_load(f) or {}
    problems = []
    if not isinstance(doc, dict):
        raise ModelError([f"{path}: the file must start with 'routers:' and 'circuits:'"])
    unknown = set(doc) - {"routers", "defaults", "circuits"}
    for k in sorted(unknown):
        if k in RENAMED:
            problems.append(f"'{k}:' is now '{RENAMED[k]}:'")
        else:
            problems.append(f"unknown top-level section {k!r} "
                            f"(expected routers, circuits and optional defaults)")

    defaults = {**BUILTIN, **(doc.get("defaults") or {})}
    bad = set(defaults) - set(BUILTIN) - {"mtu"}
    if bad:
        problems.append(f"defaults: unknown keys {sorted(bad)} "
                        f"(allowed: transport, pw_class, evi, mtu, xconnect_group, "
                        f"propagate_remote_status, tag)")
    tag = defaults["tag"]
    if not isinstance(tag, str) or len(tag.strip()) < 3 or len(tag) > 40 or "\n" in tag:
        problems.append(f"defaults.tag {tag!r}: 3-40 characters, e.g. '[xr-l2vpn]'")
        tag = MANAGED_TAG
    tag = tag.strip()
    if defaults["transport"] not in ("ldp", "evpn"):
        problems.append("defaults.transport is for two-member circuits: ldp or evpn "
                        "(more than two members are always elan)")
    group = str(defaults["xconnect_group"])
    if not NAME_RE.match(group):
        problems.append(f"defaults.xconnect_group {group!r}: 1-38 of [A-Za-z0-9_.:-]")

    routers = {}
    for name, r in (doc.get("routers") or {}).items():
        if not isinstance(r, dict):
            problems.append(f"router {name}: give it as a block with loopback: and mgmt:")
            continue
        for k in sorted(set(r) - ROUTER_KEYS):
            problems.append(f"router {name}: " + (f"'{k}:' is now '{RENAMED[k]}:'" if k in RENAMED
                                                  else f"unknown key {k!r} (loopback, mgmt, port)"))
        lo = str(r.get("loopback", ""))
        try:
            ipaddress.IPv4Address(lo)
        except ValueError:
            problems.append(f"router {name}: loopback {lo!r} is not an IPv4 address")
        routers[str(name)] = Router(str(name), str(r.get("mgmt") or lo), lo,
                                    int(r.get("port", 830)))
    if not routers:
        problems.append("routers: list at least two PE routers")

    raw_services = doc.get("circuits") or {}
    if isinstance(raw_services, list):
        problems.append("circuits: use the circuit ID as the key, e.g.  101:  (then description:, members:)")
        raw_services = {}
    services = []
    for key, s in raw_services.items():
        where = f"circuit {key}"
        if not isinstance(s, dict):
            problems.append(f"{where}: needs description: and members:")
            continue
        if isinstance(key, int) and not isinstance(key, bool):
            sid = _int(s.get("id", key), f"{where} id", problems, 1, 4294967295)
            default_name = f"L2-{key}"
        else:
            default_name = str(key)
            if not NAME_RE.match(default_name):
                problems.append(f"{where}: a circuit reference must be 1-38 of "
                                f"[A-Za-z0-9_.:-] (no spaces)")
            if "id" not in s:
                problems.append(f"{where}: needs 'id:' - a number for the LDP pw-id and "
                                f"EVPN AC IDs (e.g. id: 9302934)")
                sid = None
            else:
                sid = _int(s["id"], f"{where} id", problems, 1, 4294967295)
        for k in sorted({RENAMED.get(k, k) + "|" + k for k in set(s) - SERVICE_KEYS}):
            new, k = k.split("|")
            problems.append(f"{where}: " + (f"'{k}:' is now '{new}:'" if k in RENAMED
                                            else f"unknown key {k!r}"))
        name = str(s.get("name") or default_name)
        if not NAME_RE.match(name) and ("name" in s or isinstance(key, int)):
            problems.append(f"{where}: name must be 1-38 of [A-Za-z0-9_.:-] (no spaces)")
        raw_members = s.get("members")
        if not isinstance(raw_members, list) or len(raw_members) < 2:
            if "src" not in s and "a" not in s:
                problems.append(f"{where}: members: needs a list of at least two ports, "
                                f"e.g.  - pe1 Gi0/0/0/1.300")
            raw_members = raw_members if isinstance(raw_members, list) else []
        n = len(raw_members)
        transport = s.get("transport") or ("elan" if n > 2 else defaults["transport"])
        if transport not in TRANSPORTS:
            problems.append(f"{where}: transport {transport!r} must be ldp, evpn or elan")
        if transport in ("ldp", "evpn") and n > 2:
            problems.append(f"{where}: has {n} members; transport {transport} is point-to-point "
                            f"(exactly two). Leave transport out to make it an elan")
        if transport == "elan":
            for k in P2P_ONLY:
                if k in s:
                    problems.append(f"{where}: '{k}:' does not apply to an elan circuit")
            if sid is not None and sid > 65534:
                problems.append(f"{where}: id {sid} is the ELAN's EVI and must be 1-65534")
        if not s.get("description"):
            problems.append(f"{where}: description is required (it goes on the interfaces "
                            f"and the xconnect / bridge-domain)")
        mtu = s.get("mtu", defaults.get("mtu"))
        prs = s.get("propagate_remote_status", defaults["propagate_remote_status"])
        if not isinstance(prs, bool):
            problems.append(f"{where}: propagate_remote_status must be true or false")
            prs = False
        if transport == "elan":
            prs = False
        eps = []
        for i, raw in enumerate(raw_members):
            side = f"member {i + 1}"
            ep = _endpoint(raw, f"{where} {side}", problems)
            ep.mtu = _int(ep.mtu if ep.mtu is not None else mtu, f"{where} {side} mtu",
                          problems, 64, 9600)
            if ep.router and ep.router not in routers:
                problems.append(f"{where} {side}: router {ep.router!r} is not listed under routers:")
            if ep.interface and not IFACE_RE.match(ep.interface):
                problems.append(f"{where} {side}: {ep.interface!r} is not a supported IOS-XR "
                                f"interface (e.g. Gi0/0/0/1, Te0/0/0/1, Hu0/0/0/1, BE10)")
            if ep.vlan is not None and (ep.outer_vlan or ep.inner_vlan):
                problems.append(f"{where} {side}: use either vlan, or outer_vlan+inner_vlan, not both")
            if (ep.outer_vlan is None) != (ep.inner_vlan is None):
                problems.append(f"{where} {side}: QinQ needs both outer_vlan and inner_vlan")
            if ep.propagate_remote_status is None:
                ep.propagate_remote_status = prs and not ep.tags
            elif not isinstance(ep.propagate_remote_status, bool):
                problems.append(f"{where} {side}: propagate_remote_status must be true or false")
                ep.propagate_remote_status = False
            elif ep.propagate_remote_status and (ep.tags or transport == "elan"):
                problems.append(f"{where} {side}: propagate_remote_status only applies to a "
                                f"port-mode member of a point-to-point circuit")
            if ep.subinterface is not None and ep.tags == 0:
                problems.append(f"{where} {side}: subinterface given without vlan/QinQ")
            eps.append(ep)
        if transport == "elan" or len(eps) != 2:
            services.append(Service(id=sid or 0, key=str(key), name=name,
                                    description=str(s.get("description") or name),
                                    transport="elan", a=None, b=None, members=eps))
            continue
        a, b = eps
        if a.router == b.router and a.router:
            problems.append(f"{where}: both members are on {a.router}; a point-to-point circuit "
                            f"joins two PEs (use transport: elan to bridge ports on one PE)")
        svc = Service(id=sid or 0, key=str(key), name=name, description=str(s.get("description") or name),
                      transport=transport, a=a, b=b)
        if transport == "ldp":
            svc.pw_class = str(s.get("pw_class", defaults["pw_class"]))
        elif transport == "evpn":
            svc.evi = _int(s.get("evi", defaults["evi"]), f"{where} evi", problems, 1, 65534)
            svc.pw_class = str(s["pw_class"]) if s.get("pw_class") else None
            ac_ids = s.get("ac_ids", [sid, sid])
            if not (isinstance(ac_ids, list) and len(ac_ids) == 2):
                problems.append(f"{where}: ac_ids must be two numbers, one per member, e.g. [30011, 30012]")
                ac_ids = [None, None]
            if "ac_ids" not in s and sid and sid > 16777215:
                problems.append(f"{where}: id {sid} is too big for EVPN (AC IDs go up to "
                                f"16777215); use a smaller id, or set ac_ids")
            else:
                svc.ac_id_a = _int(ac_ids[0], f"{where} ac_ids[0]", problems, 1, 16777215)
                svc.ac_id_b = _int(ac_ids[1], f"{where} ac_ids[1]", problems, 1, 16777215)
        services.append(svc)

    m = Model(routers=routers, services=services, xconnect_group=str(group), path=str(path),
              cw_class=str(defaults["pw_class"]), tag=tag)
    problems += validate(m)
    if problems:
        raise ModelError(problems)
    return m


def validate(m: Model):
    """Cross-service checks. Returns a list of problems (empty if clean)."""
    p = []
    seen_id, seen_name = {}, {}
    ifaces = {}            # (router, ifname) -> service
    parents = {}           # (router, parent) -> list of (service, tags)
    ldp_ids = {}           # (router, neighbor loopback, pw-id) -> service
    evpn_ids = {}          # (router, evi, local ac-id) -> service
    vpws_evis = {s.evi for s in m.services if s.transport == "evpn"}
    elan_evis = {}         # evi -> elan name
    for s in m.services:
        if s.id in seen_id:
            p.append(f"circuit id {s.id} used by both {seen_id[s.id]} and {s.name}")
        seen_id[s.id] = s.name
        if s.name in seen_name:
            p.append(f"circuit name {s.name} is used twice")
        seen_name[s.name] = s.name
        if s.transport == "elan":
            if s.id in vpws_evis:
                p.append(f"elan {s.name}: EVI {s.id} is already the EVI of point-to-point "
                         f"EVPN circuits; give the ELAN another id")
            if s.id in elan_evis:
                p.append(f"elan {s.name}: EVI {s.id} is also used by {elan_evis[s.id]}")
            elan_evis[s.id] = s.name
        for ep in s.endpoints():
            k = (ep.router, ep.ifname)
            if k in ifaces:
                p.append(f"{ep.router} {ep.ifname} is used by both {ifaces[k]} and {s.name}")
            ifaces[k] = s.name
            parents.setdefault((ep.router, ep.interface), []).append((s.name, ep.tags))
        if s.transport == "ldp" and s.a.router in m.routers and s.b.router in m.routers:
            for ep, other in ((s.a, s.b), (s.b, s.a)):
                k = (ep.router, m.routers[other.router].loopback, s.id)
                if k in ldp_ids:
                    p.append(f"{ep.router}: pw-id {s.id} to {k[1]} used by both {ldp_ids[k]} and {s.name}")
                ldp_ids[k] = s.name
        if s.transport == "evpn" and s.a.router != s.b.router:
            for ep, acid in ((s.a, s.ac_id_a), (s.b, s.ac_id_b)):
                k = (ep.router, s.evi, acid)
                if k in evpn_ids:
                    p.append(f"{ep.router}: EVPN evi {s.evi} ac-id {acid} used by both "
                             f"{evpn_ids[k]} and {s.name}")
                evpn_ids[k] = s.name
    for (router, parent), users in parents.items():
        if any(t == 0 for _, t in users) and len(users) > 1:
            names = ", ".join(n for n, _ in users)
            p.append(f"{router} {parent} is a port-mode circuit and cannot also carry "
                     f"sub-interface circuits ({names})")
    return p


@dataclass
class Iface:
    name: str
    parent: str
    tags: int
    outer: Optional[int]
    inner: Optional[int]
    description: str
    mtu: Optional[int]
    mtu_owner: str
    policy_in: Optional[str]
    policy_out: Optional[str]
    propagate_remote_status: bool
    shutdown: bool = False      # only ever read from a device; the plan brings ports up


@dataclass
class XC:
    name: str
    description: str
    interface: str
    transport: str
    neighbor: Optional[str] = None     # ldp
    pw_id: Optional[int] = None
    pw_class: Optional[str] = None
    evi: Optional[int] = None          # evpn
    source: Optional[int] = None       # local AC id
    target: Optional[int] = None       # remote AC id


@dataclass
class BD:
    name: str
    description: str
    evi: int
    interfaces: list = field(default_factory=list)


@dataclass
class RouterPlan:
    router: Router
    group: str
    interfaces: list = field(default_factory=list)
    xconnects: list = field(default_factory=list)
    cw_classes: list = field(default_factory=list)   # pw-classes kept with control-word
    bds: list = field(default_factory=list)          # EVPN-ELAN bridge domains
    tag: str = MANAGED_TAG
    evis: list = field(default_factory=list)         # 'evpn evi N / advertise-mac' for the bds


def plans(m: Model, only=None) -> dict:
    """Desired state per router, sorted so renders are deterministic."""
    out = {name: RouterPlan(r, m.xconnect_group, tag=m.tag) for name, r in m.routers.items()}
    for s in m.services:
        if only is not None and s.id not in only:
            continue
        if s.transport == "elan":
            for ep in s.members:
                rp = out[ep.router]
                rp.interfaces.append(_iface(ep, s, m.tag))
                bd = next((b for b in rp.bds if b.name == s.name), None)
                if bd is None:
                    bd = BD(s.name, f"{s.description} {m.tag}", s.id)
                    rp.bds.append(bd)
                bd.interfaces.append(ep.ifname)
            continue
        for ep, other, src, tgt in ((s.a, s.b, s.ac_id_a, s.ac_id_b),
                                    (s.b, s.a, s.ac_id_b, s.ac_id_a)):
            rp = out[ep.router]
            rp.interfaces.append(_iface(ep, s, m.tag))
            xc = XC(name=s.name, description=f"{s.description} {m.tag}",
                    interface=ep.ifname, transport=s.transport)
            if s.transport == "ldp":
                xc.neighbor = m.routers[other.router].loopback
                xc.pw_id, xc.pw_class = s.id, s.pw_class
                if s.pw_class == m.cw_class and s.pw_class not in rp.cw_classes:
                    rp.cw_classes.append(s.pw_class)
            else:
                xc.evi, xc.source, xc.target = s.evi, src, tgt
                xc.pw_class = s.pw_class
            rp.xconnects.append(xc)
    for rp in out.values():
        rp.interfaces.sort(key=lambda i: _iface_key(i.name))
        rp.xconnects.sort(key=lambda x: x.name)
        rp.bds.sort(key=lambda b: b.name)
        for bd in rp.bds:
            bd.interfaces.sort(key=_iface_key)
        rp.evis = sorted({bd.evi for bd in rp.bds})
    return out


def _iface(ep, s, tag=MANAGED_TAG):
    base = ep.description or f"{s.description}"
    return Iface(name=ep.ifname, parent=ep.interface, tags=ep.tags, outer=ep.outer,
                 inner=ep.inner_vlan, description=f"{s.name} - {base} {tag}",
                 mtu=ep.l2_mtu, mtu_owner=ep.mtu_owner,
                 policy_in=ep.policy_in, policy_out=ep.policy_out,
                 propagate_remote_status=ep.propagate_remote_status)


def _iface_key(name):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]
