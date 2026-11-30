# cisco-l2vpn-generator

Point-to-point L2VPN circuits on Cisco IOS-XR, described in one YAML file,
rendered to CLI for review and deployed over NETCONF.

Each circuit is an LDP pseudowire (`l2vpn xconnect` over MPLS/LDP, with
control word), BGP EVPN-VPWS, or a multipoint BGP EVPN-ELAN, selected per
circuit with `transport`.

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

circuits:
  101:
    description: LDP same VLAN
    transport: ldp
    src: pe1 Gi0/0/0/1.101
    dst: pe2 Gi0/0/0/1.101
  201:
    description: EVPN VLAN 111 to 211
    transport: evpn
    src: pe1 Gi0/0/0/1.111
    dst: pe2 Gi0/0/0/1.211
```

Endpoints are `<router> <interface>[.<vlan>[.<inner vlan>]]`:

| Endpoint | Result |
|---|---|
| `pe1 Hu0/0/0/2` | port mode |
| `pe1 Hu0/0/0/1.100` | `dot1q 100 exact`, `pop 1` |
| `pe1 Hu0/0/0/1.300.20` | `dot1q 300 second-dot1q 20`, `pop 2` |

A circuit is keyed by a number (`101`: p2p name `L2-101`, pw-id and EVPN AC
IDs `101`) or by a reference such as `TA9302934` with an `id:` number (p2p name
`TA9302934`, pw-id and AC IDs from `id:`). The id must be unique per router and
never change once deployed; EVPN needs it to be 16777215 or less. Multipoint (EVPN-ELAN): `transport: elan` with a `members:` list instead of
`src`/`dst`; `id:` is the ELAN's EVI (unique, 1-65534, not the point-to-point
EVI). Each PE with a member gets a bridge domain in bridge group `XR-L2VPN` and
`evpn evi <id>` / `advertise-mac`.

```yaml
  TA9400001:
    id: 1100
    description: Customer F
    transport: elan
    members:
      - pe1 Hu0/0/0/1.300
      - pe2 Hu0/0/0/1.300
      - pe3 Te0/0/0/4.300
```

Interface descriptions are `<circuit name> - <description> [xr-l2vpn]`.

`propagate_remote_status: true` under `defaults:` (or per circuit) adds
`propagate remote-status` to port-mode ends. See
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

Credentials: `--username` (or `XR_USERNAME`), password prompt or `XR_PASSWORD`,
or `--key`. Local state is kept in `./state`.

## Behaviour

- Owns the xconnect group and bridge group `XR-L2VPN` and interfaces tagged
  `[xr-l2vpn]` in their description; all are replaced as a whole. ELAN EVIs are
  merged, and deleted only when the tool's own bridge domain stops using them. Other configuration on those
  interfaces is listed by `stage` and `apply` refuses unless `--remove-unmanaged`.
- Creates `pw-class CW` with `control-word` on routers with LDP circuits.
  EVPN circuits use no pw-class.
- `apply` only pushes what `stage` showed (checksum), reads the candidate back
  before committing, and is all-or-nothing across routers.
- Interfaces of removed circuits are deleted only with `--prune`.
- `rollback` with nothing pending restores the routers changed by the last
  `apply`.

## Router requirements

```
netconf-yang agent
 ssh
!
ssh server netconf vrf <mgmt-vrf>
```

plus MPLS LDP (for `ldp`) and BGP `address-family l2vpn evpn` (for `evpn`)
between the PEs.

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
