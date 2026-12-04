# cisco-l2vpn-generator

Point-to-point L2VPN circuits on Cisco IOS-XR, described in one YAML file,
rendered to CLI for review and deployed over NETCONF.

Each circuit is BGP EVPN-VPWS, an LDP pseudowire (`l2vpn xconnect` over
MPLS/LDP, with control word) or a multipoint BGP EVPN-ELAN, chosen by the
number of members and `transport`.

## Install

Works fully offline: all dependencies are in `wheels/` (Python 3.12, x86_64
Linux, e.g. RHEL 10).

```sh
python3 -m venv .venv
.venv/bin/pip install --no-index --find-links wheels .
.venv/bin/xr-l2vpn --help
```

Use `--no-index --find-links wheels`; a plain `pip install .` needs internet.
`./update-wheels.sh` refreshes `wheels/` (maintainers, online).

## YAML

```yaml
routers:
  pe1:
    loopback: 10.0.0.1
    mgmt: 10.99.11.2
  pe2:
    loopback: 10.0.0.2
    mgmt: 10.99.12.2
  pe3:
    loopback: 10.0.0.3
    mgmt: 10.99.13.2

circuits:
  101:
    description: LDP same VLAN
    transport: ldp
    members:
      - pe1 Gi0/0/0/1.101
      - pe2 Gi0/0/0/1.101
  201:
    description: EVPN VLAN 111 to 211
    members:
      - pe1 Gi0/0/0/1.111
      - pe2 Gi0/0/0/1.211
  TA9400001:
    id: 1100
    description: Customer F
    members:
      - pe1 Gi0/0/0/2.300
      - pe2 Gi0/0/0/2.300
      - pe3 Gi0/0/0/2.300
```

| Members | Built |
|---|---|
| 2 | EVPN-VPWS point-to-point (`transport: ldp` for an LDP xconnect) |
| 3 or more | EVPN-ELAN: a bridge domain in bridge group `XR-L2VPN` and `evpn evi <id>` / `advertise-mac` on each PE |

Members are `<router> <interface>[.<vlan>[.<inner vlan>]]`:

| Member | Result |
|---|---|
| `pe1 Hu0/0/0/2` | port mode |
| `pe1 Hu0/0/0/1.100` | `dot1q 100 exact`, `pop 1` |
| `pe1 Hu0/0/0/1.300.20` | `dot1q 300 second-dot1q 20`, `pop 2` |

A circuit is keyed by a number (`101`: name `L2-101`, pw-id / EVPN AC IDs /
EVI `101`) or by a reference such as `TA9302934` with an `id:` number. The id
must be unique and never change once deployed; EVPN AC IDs go up to 16777215,
an ELAN's EVI up to 65534.

Interface descriptions are `<circuit name> - <description> [xr-l2vpn]`. The tag
is `defaults.tag` (3-40 characters); the tool uses it to recognise what it owns,
so change it only together with the full YAML.

`pw_class:` on an EVPN circuit names a hand-built pw-class, e.g. one that pins
it to an SR-TE policy ([templates/sr-te-examples.txt](templates/sr-te-examples.txt)).

`propagate_remote_status: true` under `defaults:` (or per circuit) adds
`propagate remote-status` to port-mode members of point-to-point circuits. See
[examples/circuits.yml](examples/circuits.yml) for all options.

## Usage

```sh
xr-l2vpn validate                 # check circuits.yml
xr-l2vpn explain 101              # how one circuit maps to CLI
xr-l2vpn render                   # configs/<router>-l2vpn.txt + configs/netconf/*.xml

xr-l2vpn stage                    # load candidate, validate, show CLI diff, discard
xr-l2vpn apply                    # confirmed commit (auto-rollback after 600s)
xr-l2vpn commit                   # make it permanent
xr-l2vpn rollback                 # undo pending change, or restore last snapshot
xr-l2vpn status
```

Credentials on every device command: `-u/--username` (or `XR_USERNAME`), and the
password from `-p/--password`, `--password-file FILE`, `XR_PASSWORD` or a
prompt, in that order (`--password` shows in shell history and `ps`). `--key`
uses an SSH key instead. Local state is kept in `./state`.

## Behaviour

- Owns the xconnect group and bridge group `XR-L2VPN` and interfaces tagged
  `[xr-l2vpn]` in their description; all are replaced as a whole. ELAN EVIs are
  merged, and deleted only when the tool's own bridge domain stops using them. Other configuration on those
  interfaces is listed by `stage` and `apply` refuses unless `--remove-unmanaged`.
  A `shutdown` on them is not "other": the stage diff shows `- shutdown` and the
  port is brought up. Stage warns when a sub-interface member's parent port is shut.
- Creates `pw-class CW` with `control-word` on routers with LDP circuits.
  EVPN circuits use no pw-class.
- `apply` only pushes what `stage` showed (checksum), reads the candidate back
  before committing, and is all-or-nothing across routers.
- Ports with no optic are handled: IOS-XR keeps their config as
  `interface preconfigure`, and it is read, updated and pruned like any other.
- A circuit removed from the YAML is removed completely, interfaces included
  (`--keep-interfaces` leaves the interfaces). A removed whole-port member is left
  with just `shutdown`, as delivered. Only routers listed in the YAML
  are touched; stage warns about routers changed by an earlier apply that the
  YAML no longer lists (list one with no circuits to clear it).
- `rollback` with nothing pending restores the routers changed by the last
  `apply`.

## Router requirements

```
netconf-yang agent
 ssh
!
ssh server netconf vrf <mgmt-vrf>
```

plus MPLS LDP (for `ldp`) and BGP `address-family l2vpn evpn` (for `evpn` and
`elan`) between the PEs. [templates/pe-baseline.txt](templates/pe-baseline.txt)
is a generic template for this plumbing (loopback, IS-IS, LDP, BGP, NETCONF,
fast reroute).
[templates/sr-te-examples.txt](templates/sr-te-examples.txt) has worked SR-MPLS
and SR-TE examples for steering EVPN circuits.

## Tested

IOS-XR 26.3.1 (XRv9000): all circuit types in `examples/lab.yml` pass traffic,
and the rendered CLI matches `show running-config`.

EVPN-ELAN on XRd 26.3.1 (`examples/elan-lab.yml`; XRv9000 has no bridge
domains): configuration, rendered CLI, EVPN routes and MAC learning verified;
forwarding is not, as XRd does not forward L2VPN traffic.

Notes from testing:

- `cancel-commit` does not undo a persisted confirmed commit; pending changes
  are rolled back with the `roll-back-configuration-last` RPC instead.
- While a confirmed commit is pending, other commits fail with `Broken pipe`.

## Tests

```sh
python3 -m unittest discover -s tests
```
