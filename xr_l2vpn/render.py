"""Render a RouterPlan to CLI (for humans) and to NETCONF XML (for the device)."""
from __future__ import annotations

from xml.sax.saxutils import escape

from .model import RouterPlan

NS = {
    "nc": "urn:ietf:params:xml:ns:netconf:base:1.0",
    "ifmgr": "http://cisco.com/ns/yang/Cisco-IOS-XR-ifmgr-cfg",
    "eth": "http://cisco.com/ns/yang/Cisco-IOS-XR-l2-eth-infra-cfg",
    "l2vpn": "http://cisco.com/ns/yang/Cisco-IOS-XR-l2vpn-cfg",
    "qos": "http://cisco.com/ns/yang/Cisco-IOS-XR-qos-ma-cfg",
}
REQUIRED_MODULES = ("Cisco-IOS-XR-ifmgr-cfg", "Cisco-IOS-XR-l2-eth-infra-cfg",
                    "Cisco-IOS-XR-l2vpn-cfg")
OPTIONAL_MODULES = {"qos": "Cisco-IOS-XR-qos-ma-cfg"}


def render_cli(rp: RouterPlan, prune=(), as_found=False, drop_evis=(), pre=(), prune_pre=()) -> str:
    out = [f"! xr-l2vpn: {rp.router.name} ({rp.router.loopback})"]
    for i in rp.interfaces:
        if i.tags:
            out.append(f"interface {i.name} l2transport")
            out.append(f" description {i.description}")
            if i.tags == 2:
                out.append(f" encapsulation dot1q {i.outer} second-dot1q {i.inner}")
            else:
                out.append(f" encapsulation dot1q {i.outer} exact")
            out.append(f" rewrite ingress tag pop {i.tags} symmetric")
            if i.mtu:
                out.append(f" mtu {i.mtu}")
            if i.shutdown:              # XR order: after mtu
                out.append(" shutdown")
            if i.policy_in:
                out.append(f" service-policy input {i.policy_in}")
            if i.policy_out:
                out.append(f" service-policy output {i.policy_out}")
            out.append("!")
        else:
            out.append(f"interface {i.name}")
            out.append(f" description {i.description}")
            if i.mtu:
                out.append(f" mtu {i.mtu}")
            if i.shutdown:              # XR order: after mtu
                out.append(" shutdown")
            out.append(" l2transport")
            if i.policy_in:
                out.append(f"  service-policy input {i.policy_in}")
            if i.policy_out:
                out.append(f"  service-policy output {i.policy_out}")
            if i.propagate_remote_status:
                out.append("  propagate remote-status")
            out.append(" !")
            out.append("!")
    for name in prune:
        out.append(f"no interface {name}")
        if "." not in name:             # a physical port goes back to shut, as delivered
            out += [f"interface {name}", " shutdown", "!"]
    if rp.evis or drop_evis:
        out.append("evpn")
        for evi in rp.evis:
            out += [f" evi {evi}", "  advertise-mac", "  !", " !"]
        for evi in drop_evis:
            out.append(f" no evi {evi}")
        out.append("!")
    out.append("l2vpn")
    for pc in rp.cw_classes:
        out += [f" pw-class {pc}", "  encapsulation mpls", "   control-word", "  !", " !"]
    if rp.xconnects:
        out.append(f" xconnect group {rp.group}")
        for x in rp.xconnects:
            out.append(f"  p2p {x.name}")
            out.append(f"   interface {x.interface}")
            if x.transport == "ldp":
                out.append(f"   neighbor ipv4 {x.neighbor} pw-id {x.pw_id}")
                out.append(f"    pw-class {x.pw_class}")
                out.append("   !")
                out.append(f"   description {x.description}")
            else:
                out.append(f"   description {x.description}")
                out.append(f"   neighbor evpn evi {x.evi} target {x.target} source {x.source}")
                if x.pw_class:
                    out.append(f"    pw-class {x.pw_class}")
                out.append("   !")
            out.append("  !")
        out.append(" !")
    elif not as_found:      # as_found: describing a device that simply has no group
        out.append(f" no xconnect group {rp.group}")
    if rp.bds:
        out.append(f" bridge group {rp.group}")
        for bd in rp.bds:
            out += [f"  bridge-domain {bd.name}", f"   description {bd.description}"]
            for ifn in bd.interfaces:
                out += [f"   interface {ifn}", "   !"]
            out += [f"   evi {bd.evi}", "   !", "  !"]
        out.append(" !")
    out.append("!")
    return "\n".join(out) + "\n"


def _e(v):
    return escape(str(v))


def _qos(i, ind):
    if not (i.policy_in or i.policy_out):
        return []
    x = [f'{ind}<pac xmlns="{NS["qos"]}">', f"{ind}  <qos>"]
    for d, pol in (("input", i.policy_in), ("output", i.policy_out)):
        if pol:
            x += [f"{ind}    <{d}>", f"{ind}      <service-policy>",
                  f"{ind}        <service-policy-name>{_e(pol)}</service-policy-name>",
                  f"{ind}      </service-policy>", f"{ind}    </{d}>"]
    x += [f"{ind}  </qos>", f"{ind}</pac>"]
    return x


def _iface_xml(i, active="act"):
    x = ["    <interface-configuration nc:operation=\"replace\">",
         f"      <active>{active}</active>",
         f"      <interface-name>{_e(i.name)}</interface-name>",
         f"      <description>{_e(i.description)}</description>"]
    if i.tags:
        x.append("      <interface-mode-non-physical>l2-transport</interface-mode-non-physical>")
        x += [f'      <ethernet-service xmlns="{NS["eth"]}">', "        <encapsulation>",
              "          <outer-tag-type>match-dot1q</outer-tag-type>",
              f"          <outer-range1-low>{i.outer}</outer-range1-low>"]
        if i.tags == 2:
            x += ["          <inner-tag-type>match-dot1q</inner-tag-type>",
                  f"          <inner-range1-low>{i.inner}</inner-range1-low>"]
        else:
            x.append("          <exact/>")
        x += ["        </encapsulation>", "        <rewrite>",
              f"          <rewrite-type>pop{i.tags}</rewrite-type>",
              "        </rewrite>", "      </ethernet-service>"]
        if i.mtu:
            x += ["      <mtus>", "        <mtu>", "          <owner>sub_vlan</owner>",
                  f"          <mtu>{i.mtu}</mtu>", "        </mtu>", "      </mtus>"]
        q = _qos(i, "        ")
        if q:
            x += [f'      <l2-transport xmlns="{NS["l2vpn"]}">'] + q + ["      </l2-transport>"]
    else:
        if i.mtu:
            x += ["      <mtus>", "        <mtu>", f"          <owner>{_e(i.mtu_owner)}</owner>",
                  f"          <mtu>{i.mtu}</mtu>", "        </mtu>", "      </mtus>"]
        x.append(f'      <l2-transport xmlns="{NS["l2vpn"]}">')
        x += _qos(i, "        ")
        if i.propagate_remote_status:
            x.append(f'        <propagate-remote-status xmlns="{NS["eth"]}"/>')
        x += ["        <enabled/>", "      </l2-transport>"]
    x.append("    </interface-configuration>")
    return x


def _xc_xml(x):
    out = ["            <p2p-xconnect>", f"              <name>{_e(x.name)}</name>",
           "              <attachment-circuits>", "                <attachment-circuit>",
           f"                  <name>{_e(x.interface)}</name>",
           "                  <enable/>", "                </attachment-circuit>",
           "              </attachment-circuits>"]
    if x.transport == "ldp":
        out += ["              <pseudowire-neighbor-pseudowire-ids>",
                "                <pseudowire-neighbor-pseudowire-id>",
                f"                  <neighbor>{_e(x.neighbor)}</neighbor>",
                f"                  <pseudowire-id>{x.pw_id}</pseudowire-id>",
                f"                  <class>{_e(x.pw_class)}</class>",
                "                </pseudowire-neighbor-pseudowire-id>",
                "              </pseudowire-neighbor-pseudowire-ids>"]
    else:
        out += EVPN_XML(x)
    out += [f"              <p2p-description>{_e(x.description)}</p2p-description>",
            "            </p2p-xconnect>"]
    return out


def _evpn_xml(x):
    return ["              <pseudowire-evpns>",
            "                <pseudowire-evpn>",
            f"                  <eviid>{x.evi}</eviid>",
            f"                  <remote-acid>{x.target}</remote-acid>",
            f"                  <source-acid>{x.source}</source-acid>",
            *([f"                  <class>{_e(x.pw_class)}</class>"] if x.pw_class else []),
            "                </pseudowire-evpn>",
            "              </pseudowire-evpns>"]


EVPN_XML = _evpn_xml


def render_xml(rp: RouterPlan, prune=(), drop_evis=(), pre=(), prune_pre=()) -> str:
    """edit-config <config> for one router."""
    x = [f'<config xmlns:nc="{NS["nc"]}">',
         f'  <interface-configurations xmlns="{NS["ifmgr"]}">']
    for i in rp.interfaces:
        x += _iface_xml(i, "pre" if i.name in pre else "act")
    for name in prune:
        if "." in name:
            for active in ("act", "pre"):
                x += ['    <interface-configuration nc:operation="remove">',
                      f"      <active>{active}</active>",
                      f"      <interface-name>{_e(name)}</interface-name>",
                      "    </interface-configuration>"]
        else:
            x += ['    <interface-configuration nc:operation="replace">',
                  f"      <active>{'pre' if name in prune_pre else 'act'}</active>",
                  f"      <interface-name>{_e(name)}</interface-name>",
                  "      <shutdown/>",
                  "    </interface-configuration>"]
    x += ["  </interface-configurations>",
          f'  <l2vpn xmlns="{NS["l2vpn"]}">', "    <database>"]
    if rp.cw_classes:
        x += ["      <pseudowire-classes>"]
        for pc in rp.cw_classes:
            x += ["        <pseudowire-class>", f"          <name>{_e(pc)}</name>",
                  "          <enable/>", "          <mpls-encapsulation>", "            <enable/>",
                  "            <control-word>enable</control-word>", "          </mpls-encapsulation>",
                  "        </pseudowire-class>"]
        x += ["      </pseudowire-classes>"]
    x += ["      <xconnect-groups>"]
    if rp.xconnects:
        x += ['        <xconnect-group nc:operation="replace">',
              f"          <name>{_e(rp.group)}</name>", "          <p2p-xconnects>"]
        for xc in rp.xconnects:
            x += _xc_xml(xc)
        x += ["          </p2p-xconnects>", "        </xconnect-group>"]
    else:
        x += ['        <xconnect-group nc:operation="remove">',
              f"          <name>{_e(rp.group)}</name>", "        </xconnect-group>"]
    x += ["      </xconnect-groups>", "      <bridge-domain-groups>"]
    if rp.bds:
        x += ['        <bridge-domain-group nc:operation="replace">',
              f"          <name>{_e(rp.group)}</name>", "          <bridge-domains>"]
        for bd in rp.bds:
            x += ["            <bridge-domain>", f"              <name>{_e(bd.name)}</name>",
                  f"              <bridge-description>{_e(bd.description)}</bridge-description>",
                  "              <bd-attachment-circuits>"]
            for ifn in bd.interfaces:
                x += ["                <bd-attachment-circuit>",
                      f"                  <name>{_e(ifn)}</name>", "                </bd-attachment-circuit>"]
            x += ["              </bd-attachment-circuits>", "              <bridge-domain-evis>",
                  "                <bridge-domain-evi>", f"                  <vpn-id>{bd.evi}</vpn-id>",
                  "                </bridge-domain-evi>", "              </bridge-domain-evis>",
                  "            </bridge-domain>"]
        x += ["          </bridge-domains>", "        </bridge-domain-group>"]
    else:
        x += ['        <bridge-domain-group nc:operation="remove">',
              f"          <name>{_e(rp.group)}</name>", "        </bridge-domain-group>"]
    x += ["      </bridge-domain-groups>", "    </database>", "  </l2vpn>"]
    if rp.evis or drop_evis:
        x += [f'  <evpn xmlns="{NS["l2vpn"]}">', "    <enable/>", "    <evpn-tables>",
              "      <evpn-instances>"]
        for evi in rp.evis:
            x += ["        <evpn-instance>", *_evi_keys(evi),
                  "          <evpn-instance-advertise-mac>", "            <enable/>",
                  "          </evpn-instance-advertise-mac>", "        </evpn-instance>"]
        for evi in drop_evis:
            x += ['        <evpn-instance nc:operation="remove">', *_evi_keys(evi),
                  "        </evpn-instance>"]
        x += ["      </evpn-instances>", "    </evpn-tables>", "  </evpn>"]
    x += ["</config>"]
    return "\n".join(x) + "\n"


def _evi_keys(evi):
    return [f"          <vpn-id>{evi}</vpn-id>",
            "          <encapsulation>evpn-encapsulation-mpls</encapsulation>",
            "          <side>evpn-side-regular</side>"]


def needs_qos(rp: RouterPlan) -> bool:
    return any(i.policy_in or i.policy_out for i in rp.interfaces)
