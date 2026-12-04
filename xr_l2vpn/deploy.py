"""Device verbs (NETCONF only): stage, apply, commit, rollback, status."""
from __future__ import annotations

import argparse
import difflib
import getpass
import json
import os
import sys
import time

import ncclient  # noqa: F401  (import error here hides the device verbs cleanly)

from . import device, model
from .render import NS, render_cli, render_xml

PW_CLASS_FILTER = ("subtree", f'<l2vpn xmlns="{NS["l2vpn"]}"><database><pseudowire-classes>'
                              f'<pseudowire-class><name/></pseudowire-class></pseudowire-classes>'
                              f'</database></l2vpn>')


def _creds(a):
    """Password from --password, --password-file, XR_PASSWORD, or a prompt (in that order)."""
    if a.key:
        return None
    if a.password:
        return a.password
    if a.password_file:
        if os.stat(a.password_file).st_mode & 0o077:
            print(f"warning: {a.password_file} is readable by other users (chmod 600 it)",
                  file=sys.stderr)
        with open(a.password_file) as f:
            return f.readline().rstrip("\r\n")
    return os.environ.get("XR_PASSWORD") or getpass.getpass(f"NETCONF password for {a.username}: ")


def _state(a, name, default):
    p = os.path.join(a.state, name)
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return default


def _save(a, name, data):
    os.makedirs(a.state, exist_ok=True)
    with open(os.path.join(a.state, name), "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)


def _sha(xml):
    import hashlib
    return hashlib.sha256(xml.encode()).hexdigest()


def _routers(a, plans):
    names = a.router or sorted(plans)
    bad = [n for n in names if n not in plans]
    if bad:
        sys.exit(f"unknown router(s): {bad}")
    return names


def _pw_classes(m):
    from xml.etree import ElementTree as ET
    root = ET.fromstring(m.get_config(source="running", filter=PW_CLASS_FILTER).data_xml)
    return {e.text for e in root.iter("{%s}name" % NS["l2vpn"])}


def cli_diff(current, desired, label):
    return list(difflib.unified_diff(current.splitlines(), desired.splitlines(),
                                     f"{label} (device now)", f"{label} (after this change)",
                                     lineterm="", n=2))


def _prepare(m, rp, a, log):
    """Preflight, compute prune list, load + validate candidate."""
    caps = device.capabilities(m)
    problems = device.preflight(caps, rp)
    used = {x.pw_class for x in rp.xconnects if x.pw_class} - set(rp.cw_classes)
    if used:
        have = _pw_classes(m)
        for pc in sorted(used - have):
            problems.append(f"l2vpn pw-class {pc} does not exist on the router (create it first; "
                            f"it is a prerequisite, not managed by this tool)")
    if problems:
        raise SystemExit(f"[{rp.router.name}] preflight failed:\n  - " + "\n  - ".join(problems))
    desired = {i.name for i in rp.interfaces}
    prune = sorted(device.managed_interface_names(m, tag=rp.tag) - desired) if not a.keep_interfaces else []
    scope = device.scoped_filter(desired | set(prune), rp.group, rp.cw_classes)
    current_xml = device.get_xml(m, "running", scope)
    current = device.parse(current_xml, rp.router, rp.group, rp.evis)
    unmanaged = device.unmanaged_leaves(current_xml)
    parents = {i.parent for i in rp.interfaces if i.tags} - desired
    for port in device.shut_ports(m, parents):
        log(f"  WARNING [{rp.router.name}]: parent port {port} is shut down; circuits on it "
            f"stay down until it is brought up (xr-l2vpn does not manage parent ports)")
    drop = {"drop_evis": sorted(set(current.evis) - set(rp.evis)),
            "pre": sorted(i.name for i in current.interfaces
                          if getattr(i, "active", "act") == "pre" and i.name in desired),
            "prune_pre": sorted(i.name for i in current.interfaces
                                if getattr(i, "active", "act") == "pre" and i.name in prune)}
    xml = render_xml(rp, prune=prune, **drop)
    m.edit_config(target="candidate", config=xml,
                  **({"error_option": "rollback-on-error"} if caps["rollback_on_error"] else {}))
    if caps["validate"]:
        m.validate(source="candidate")
    cand = device.parse(device.get_xml(m, "candidate",
                                       device.scoped_filter(desired, rp.group, rp.cw_classes)),
                        rp.router, rp.group, rp.evis)
    mismatch = cli_diff(render_cli(cand), render_cli(rp), rp.router.name + " candidate")
    if mismatch:
        m.discard_changes()
        raise SystemExit(f"[{rp.router.name}] the device's candidate does not match the plan "
                         f"(model/YANG drift) - discarded. Difference:\n" + "\n".join(mismatch))
    return (render_cli(current, as_found=True),
            render_cli(rp, prune=prune, as_found=not current.xconnects, **drop),
            xml, prune, caps, unmanaged, drop)


def _show_unmanaged(name, unmanaged):
    if not unmanaged:
        return
    print(f"  WARNING [{name}]: these lines are NOT managed by xr-l2vpn and WILL BE REMOVED,\n"
          f"  because the tool replaces each interface it touches as a whole:")
    for ifn, leaves in sorted(unmanaged.items()):
        for leaf in leaves:
            print(f"    {ifn}: {leaf}")
    print("  Move them off these ports, or pass --remove-unmanaged to apply to accept it.")


def _missing_routers(a, plans):
    """Routers this state directory has applied to that the YAML no longer lists."""
    known = {}
    for n, h in _state(a, "history.json", {}).items():
        if h:
            known[h[-1].get("host")] = n
    for n, d in _state(a, "pending.json", {}).items():
        known[d.get("host")] = n
    listed = {rp.router.host for rp in plans.values()}
    return sorted((n, h) for h, n in known.items() if h and h not in listed)


def cmd_stage(a):
    m_ = model.load(a.yaml)
    plans = model.plans(m_)
    if not a.router:
        for n, host in _missing_routers(a, plans):
            print(f"WARNING: {n} ({host}) was changed by an earlier apply but is not in "
                  f"{a.yaml}. Its circuits are left as they are. To remove them, list it under "
                  f"routers: with no circuits and stage/apply again.")
    pw = _creds(a)
    staged = {}
    changed = 0
    for name in _routers(a, plans):
        rp = plans[name]
        with device.connect(rp.router, a.username, pw, a.key) as m:
            cur, des, xml, prune, _, unmanaged, drop = _prepare(m, rp, a, print)
            m.discard_changes()
        diff = cli_diff(cur, des, name)
        print(f"\n===== {name} ({rp.router.host}) =====")
        if diff or unmanaged:
            changed += 1
            print("\n".join(diff))
        else:
            print("no change - device already matches")
        _show_unmanaged(name, unmanaged)
        if prune:
            print(f"  prune: {', '.join(prune)}")
        staged[name] = {"sha256": _sha(xml), "changed": bool(diff or unmanaged), "prune": prune,
                        "drop": drop,
                        "unmanaged": unmanaged,
                        "yaml": os.path.abspath(a.yaml), "at": int(time.time())}
    _save(a, "staged.json", staged)
    print(f"\nstaged {len(staged)} router(s), {changed} with changes. Nothing was committed "
          f"(candidate discarded). Next: xr-l2vpn apply")


def _snapshot(m, a, name, rp, prune, evis=()):
    scope_ifs = sorted({i.name for i in rp.interfaces} | set(prune))
    scope_evis = sorted(set(rp.evis) | set(evis))
    xml = device.get_xml(m, "running", device.scoped_filter(scope_ifs, rp.group))
    os.makedirs(os.path.join(a.state, "snapshots"), exist_ok=True)
    path = os.path.join(a.state, "snapshots", f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.xml")
    with open(path, "w") as f:
        f.write(xml)
    return {"file": path, "interfaces": scope_ifs, "group": rp.group, "evis": scope_evis,
            "host": rp.router.host, "port": rp.router.port}


def _confirmed_commit(m, caps, timeout, token):
    if not caps["confirmed11"]:
        raise SystemExit("device does not advertise :confirmed-commit:1.1 (persist); "
                         "refusing to commit without an automatic rollback window")
    try:
        m.commit(confirmed=True, timeout=str(timeout), persist=token)
    except Exception as e:
        if "Broken pipe" in str(e):
            raise SystemExit("the router refused the commit ('Broken pipe'): another confirmed "
                             "commit is already pending on it. Wait for it to be confirmed or "
                             "to time out, then try again.") from e
        raise


def _push_confirmed(a, items, pw, verb):
    """items: list of (name, rp, build) where build(m) -> (snapshot, caps)."""
    import contextlib
    import uuid
    pending = _state(a, "pending.json", {})
    busy = [n for n, _, _ in items if n in pending]
    if busy:
        raise SystemExit(f"pending change already on {busy}: run `xr-l2vpn commit` or "
                         f"`xr-l2vpn rollback` first")
    done, sessions = {}, {}
    run = time.strftime("%Y%m%d-%H%M%S")      # one id for every router in this push
    with contextlib.ExitStack() as stack:
        try:
            for name, rp, build in items:
                m = stack.enter_context(device.connect(rp.router, a.username, pw, a.key))
                sessions[name] = m
                token = f"xr-l2vpn-{uuid.uuid4().hex[:12]}"
                snap, caps = build(m)
                _confirmed_commit(m, caps, a.confirm_timeout, token)
                expect = render_cli(device.parse(device.get_xml(
                    m, "running", device.scoped_filter(snap["interfaces"], snap["group"])),
                    rp.router, snap["group"], snap.get("evis", ())))
                done[name] = {"persist": token, "at": int(time.time()),
                              "timeout": a.confirm_timeout, "snapshot": snap, "verb": verb,
                              "host": rp.router.host, "port": rp.router.port, "expect": expect,
                              "run": run}
                print(f"  [{name}] committed (confirmed) - auto-rollback in "
                      f"{a.confirm_timeout}s unless confirmed")
        except BaseException as e:
            print(f"\n{verb} FAILED: {e}", file=sys.stderr)
            stuck = {}
            for name, m in sessions.items():
                if name not in done:
                    try:
                        m.discard_changes()
                    except Exception:
                        pass
                    continue
                try:
                    _rollback_pending(a, name, done[name], pw)
                except BaseException as re_:
                    stuck[name] = done[name]
                    print(f"  [{name}] could not undo it ({re_}). It is recorded as pending: "
                          f"`xr-l2vpn status` / `rollback`; it also reverts by itself after "
                          f"{a.confirm_timeout}s", file=sys.stderr)
            if stuck:
                pending.update(stuck)
                _save(a, "pending.json", pending)
            raise SystemExit(1)
    pending.update(done)
    _save(a, "pending.json", pending)
    print(f"\n{verb}: live on {len(done)} router(s), NOT yet permanent. Check the circuits, then\n"
          f"  xr-l2vpn commit      (make it permanent)\n"
          f"  xr-l2vpn rollback    (undo now)\n"
          f"Doing nothing rolls it back automatically after {a.confirm_timeout}s.")


def cmd_apply(a):
    m_ = model.load(a.yaml)
    plans = model.plans(m_)
    staged = _state(a, "staged.json", {})
    names = _routers(a, plans)
    pw = _creds(a)
    items = []
    for name in names:
        rp = plans[name]
        st = staged.get(name)
        prune = st["prune"] if st else []
        drop = st.get("drop", {}) if st else {}
        if not st or st["sha256"] != _sha(render_xml(rp, prune=prune, **drop)):
            raise SystemExit(f"[{name}] the YAML has changed since `stage` (or it was never "
                             f"staged). Run `xr-l2vpn stage` again and review the diff.")
        if not st["changed"] and not a.force:
            print(f"  [{name}] no change at stage time - skipped")
            continue

        def build(m, rp=rp, name=name, prune=prune, drop=drop):
            cur, des, xml, now_prune, caps, unmanaged, now_drop = _prepare(m, rp, a, print)
            if now_prune != prune or now_drop != drop:
                m.discard_changes()
                raise SystemExit(f"[{name}] managed interfaces on the device changed since "
                                 f"stage; run `xr-l2vpn stage` again")
            if unmanaged and not a.remove_unmanaged:
                m.discard_changes()
                _show_unmanaged(name, unmanaged)
                raise SystemExit(f"[{name}] refusing: the push would remove configuration "
                                 f"xr-l2vpn does not manage (listed above)")
            return _snapshot(m, a, name, rp, prune, drop.get("drop_evis", ())), caps
        items.append((name, rp, build))
    if not items:
        print("nothing to apply")
        return
    _push_confirmed(a, items, pw, "apply")


def cmd_commit(a):
    pending = _state(a, "pending.json", {})
    names = a.router or sorted(pending)
    if not names:
        print("nothing pending")
        return
    pw = _creds(a)
    history = _state(a, "history.json", {})
    for name in names:
        d = pending.get(name)
        if not d:
            print(f"  [{name}] nothing pending")
            continue
        if time.time() > d["at"] + d["timeout"]:
            print(f"  [{name}] too late: the {d['timeout']}s window has passed and the router has "
                  f"rolled the change back by itself. Run stage/apply again.")
            del pending[name]
            continue
        r = model.Router(name, d["host"], "", d.get("port", 830))
        with device.connect(r, a.username, pw, a.key) as m:
            m.commit(persist_id=d["persist"])
        print(f"  [{name}] confirmed - change is permanent")
        if d["verb"] == "apply":
            history.setdefault(name, []).append({**d["snapshot"], "run": d.get("run", "")})
        del pending[name]
    _save(a, "pending.json", pending)
    _save(a, "history.json", history)


def _restore_xml(snap):
    """edit-config that puts the managed subset back to the snapshot."""
    from xml.etree import ElementTree as ET
    I, L, NC = "{%s}" % NS["ifmgr"], "{%s}" % NS["l2vpn"], "{%s}" % NS["nc"]
    with open(snap["file"]) as f:
        root = ET.fromstring(f.read())
    have = {ic.findtext(I + "interface-name"): ic for ic in root.iter(I + "interface-configuration")}
    cfg = ET.Element(NC + "config")
    ics = ET.SubElement(cfg, I + "interface-configurations")
    for name in snap["interfaces"]:
        if name in have:
            el = have[name]
            el.set(NC + "operation", "replace")
            ics.append(el)
        else:
            for active in ("act", "pre"):
                el = ET.SubElement(ics, I + "interface-configuration", {NC + "operation": "remove"})
                ET.SubElement(el, I + "active").text = active
                ET.SubElement(el, I + "interface-name").text = name
    l2 = ET.SubElement(ET.SubElement(ET.SubElement(cfg, L + "l2vpn"), L + "database"), L + "xconnect-groups")
    grp = next((g for g in root.iter(L + "xconnect-group") if g.findtext(L + "name") == snap["group"]), None)
    if grp is not None:
        grp.set(NC + "operation", "replace")
        l2.append(grp)
    else:
        g = ET.SubElement(l2, L + "xconnect-group", {NC + "operation": "remove"})
        ET.SubElement(g, L + "name").text = snap["group"]
    db = cfg.find(f"{L}l2vpn/{L}database")
    bdgs = ET.SubElement(db, L + "bridge-domain-groups")
    bdg = next((g for g in root.iter(L + "bridge-domain-group")
                if g.findtext(L + "name") == snap["group"]), None)
    if bdg is not None:
        bdg.set(NC + "operation", "replace")
        bdgs.append(bdg)
    else:
        g = ET.SubElement(bdgs, L + "bridge-domain-group", {NC + "operation": "remove"})
        ET.SubElement(g, L + "name").text = snap["group"]
    if snap.get("evis"):
        had = {int(e.findtext(L + "vpn-id")): e for e in root.iter(L + "evpn-instance")}
        insts = ET.SubElement(ET.SubElement(ET.SubElement(cfg, L + "evpn"), L + "evpn-tables"),
                              L + "evpn-instances")
        for evi in snap["evis"]:
            if evi in had:
                had[evi].set(NC + "operation", "replace")
                insts.append(had[evi])
            else:
                e = ET.SubElement(insts, L + "evpn-instance", {NC + "operation": "remove"})
                ET.SubElement(e, L + "vpn-id").text = str(evi)
                ET.SubElement(e, L + "encapsulation").text = "evpn-encapsulation-mpls"
                ET.SubElement(e, L + "side").text = "evpn-side-regular"
    ET.register_namespace("nc", NS["nc"])
    return ET.tostring(cfg, encoding="unicode")


ROLLBACK_LAST = ('<roll-back-configuration-last xmlns="http://cisco.com/ns/yang/'
                 'Cisco-IOS-XR-cfgmgr-rollback-act"><count>1</count></roll-back-configuration-last>')


def _body(cli):
    """Rendered CLI without its '! xr-l2vpn: <router> (<loopback>)' header, so"""
    return "\n".join(l for l in cli.splitlines() if not l.startswith("! xr-l2vpn:"))


def _rollback_pending(a, name, d, pw):
    """Undo a confirmed commit that is still waiting for `commit`."""
    from ncclient.xml_ import to_ele
    if time.time() > d["at"] + d["timeout"] - 15:
        print(f"  [{name}] the {d['timeout']}s window has (nearly) passed: the router rolls "
              f"the change back by itself. Not sending a rollback (it could undo the wrong commit).")
        return
    snap = d["snapshot"]
    router = model.Router(name, d["host"], "", d.get("port", 830))
    scope = device.scoped_filter(snap["interfaces"], snap["group"])
    with device.connect(router, a.username, pw, a.key) as m:
        now = render_cli(device.parse(device.get_xml(m, "running", scope), router, snap["group"], snap.get("evis", ())))
        if _body(now) != _body(d["expect"]):
            raise SystemExit(f"[{name}] the running configuration no longer matches what "
                             f"xr-l2vpn committed - refusing to roll back blindly. Check the "
                             f"router; the pending change still times out by itself.")
        m.dispatch(to_ele(ROLLBACK_LAST))
        after = render_cli(device.parse(device.get_xml(m, "running", scope), router, snap["group"], snap.get("evis", ())))
    with open(snap["file"]) as f:
        before = render_cli(device.parse(f.read(), router, snap["group"], snap.get("evis", ())))
    state = "restored" if _body(after) == _body(before) else "rolled back (differs from snapshot - check it)"
    print(f"  [{name}] pending {d['verb']} rolled back - previous configuration {state}")


def cmd_rollback(a):
    pending = _state(a, "pending.json", {})
    pw = None
    names = a.router or (sorted(pending) if pending else None)
    if pending and names:
        pw = _creds(a)
        for name in names:
            d = pending.get(name)
            if not d:
                continue
            _rollback_pending(a, name, d, pw)
            del pending[name]
        _save(a, "pending.json", pending)
        return
    history = _state(a, "history.json", {})
    m_ = model.load(a.yaml)
    if a.router:
        names = a.router
    else:
        runs = {n: h[-1].get("run", "") for n, h in history.items() if h}
        latest = max(runs.values(), default=None)
        names = sorted(n for n, r in runs.items() if r == latest)
        if names:
            print(f"rolling back the last apply ({latest}): {', '.join(names)}")
    if not names:
        print("nothing pending and no snapshot history - nothing to roll back")
        return
    pw = _creds(a)
    items = []
    for name in names:
        if not history.get(name):
            print(f"  [{name}] no snapshot history")
            continue
        snap = history[name][-1]
        router = model.Router(name, snap["host"], "", snap.get("port", 830))
        scope = device.scoped_filter(snap["interfaces"], snap["group"])

        def load_restore(m, snap=snap, router=router, scope=scope):
            caps = device.capabilities(m)
            m.edit_config(target="candidate", config=_restore_xml(snap))
            if caps["validate"]:
                m.validate(source="candidate")
            cur = device.parse(device.get_xml(m, "running", scope), router, snap["group"], snap.get("evis", ()))
            new = device.parse(device.get_xml(m, "candidate", scope), router, snap["group"], snap.get("evis", ()))
            return caps, render_cli(cur), render_cli(new)

        with device.connect(router, a.username, pw, a.key) as m:
            _, cur, new = load_restore(m)
            m.discard_changes()
        print(f"\n===== {name}: restore snapshot {snap['file']} =====")
        print("\n".join(cli_diff(cur, new, name)) or "  no change")

        def build(m, snap=snap, name=name, router=router, load_restore=load_restore):
            caps, _, _ = load_restore(m)
            rp = model.RouterPlan(router, snap["group"])
            pre = _snapshot(m, a, name, rp, snap["interfaces"], snap.get("evis", ()))
            return pre, caps
        items.append((name, model.RouterPlan(router, snap["group"]), build))
    if not items:
        return
    if not a.yes and input("\nApply this rollback (confirmed commit)? [y/N] ").strip().lower() != "y":
        print("aborted - nothing changed")
        return
    _push_confirmed(a, items, pw, "rollback")
    for name, _, _ in items:
        history[name].pop()
    _save(a, "history.json", history)


def cmd_status(a):
    pending = _state(a, "pending.json", {})
    history = _state(a, "history.json", {})
    now = int(time.time())
    if not pending:
        print("no pending changes")
    for n, d in sorted(pending.items()):
        left = d["at"] + d["timeout"] - now
        print(f"  {n}: pending {d['verb']} - "
              + (f"auto-rollback in {left}s" if left > 0 else "window expired (device has rolled back)"))
    for n, h in sorted(history.items()):
        print(f"  {n}: {len(h)} snapshot(s); latest {h[-1]['file'] if h else '-'}")


def add_commands(sub):
    def common(s):
        s.add_argument("-u", "--username", default=os.environ.get("XR_USERNAME", os.environ.get("USER")),
                       help="NETCONF username (default: $XR_USERNAME, else your login name)")
        s.add_argument("-p", "--password",
                       help="NETCONF password (visible in shell history and ps; "
                            "prefer --password-file, XR_PASSWORD or the prompt)")
        s.add_argument("--password-file", help="read the NETCONF password from the first line of a file")
        s.add_argument("--key", help="SSH private key for NETCONF instead of a password")
        s.add_argument("--router", action="append", help="limit to router(s)")
        s.add_argument("--state", default="state", help="local state directory (default ./state)")
    s = sub.add_parser("stage", help="load candidate, show CLI diff, discard (no change)")
    common(s)
    s.add_argument("--keep-interfaces", action="store_true",
                   help="leave the interfaces of removed circuits configured (default: remove them)")
    s.add_argument("--prune", action="store_true", help=argparse.SUPPRESS)   # now the default
    s.set_defaults(func=cmd_stage)
    s = sub.add_parser("apply", help="push what stage showed, as a confirmed commit")
    common(s)
    s.add_argument("--keep-interfaces", action="store_true", help="must match the stage run")
    s.add_argument("--prune", action="store_true", help=argparse.SUPPRESS)   # now the default
    s.add_argument("--confirm-timeout", type=int, default=600,
                   help="seconds before an unconfirmed change rolls back (default 600)")
    s.add_argument("--force", action="store_true", help="push even routers stage found unchanged")
    s.add_argument("--remove-unmanaged", action="store_true",
                   help="accept removing non-xr-l2vpn lines from the ports it touches (stage lists them)")
    s.set_defaults(func=cmd_apply)
    s = sub.add_parser("commit", help="confirm pending changes (make them permanent)")
    common(s)
    s.set_defaults(func=cmd_commit)
    s = sub.add_parser("rollback", help="cancel pending changes, or restore the last snapshot")
    common(s)
    s.add_argument("--confirm-timeout", type=int, default=600)
    s.add_argument("-y", "--yes", action="store_true", help="don't ask before restoring a snapshot")
    s.set_defaults(func=cmd_rollback)
    s = sub.add_parser("status", help="show pending changes and snapshots")
    s.add_argument("--state", default="state")
    s.set_defaults(func=cmd_status)
