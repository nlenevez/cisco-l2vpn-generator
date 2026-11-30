"""xr-l2vpn command line."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

from . import model
from .explain import explain
from .render import render_cli, render_xml


def _load(path):
    try:
        return model.load(path)
    except model.ModelError as e:
        print(f"{path}: {len(e.problems)} problem(s):", file=sys.stderr)
        for p in e.problems:
            print(f"  - {p}", file=sys.stderr)
        sys.exit(2)
    except FileNotFoundError:
        print(f"{path}: file not found", file=sys.stderr)
        sys.exit(2)


def manifest(m, plans):
    """sha256 of each router's rendered XML: what was reviewed is what gets pushed."""
    return {n: hashlib.sha256(render_xml(rp).encode()).hexdigest() for n, rp in plans.items()}


def cmd_validate(a):
    m = _load(a.yaml)
    print(f"{a.yaml}: OK - {len(m.services)} circuit(s) on {len(m.routers)} router(s)")


def cmd_explain(a):
    m = _load(a.yaml)
    ids = {int(i) for i in a.service} if a.service else None
    print(explain(m, ids), end="")


def cmd_render(a):
    """configs/<hostname>-l2vpn.txt          CLI, for people to read and review"""
    m = _load(a.yaml)
    plans = model.plans(m)
    nc_dir = os.path.join(a.out, "netconf")
    os.makedirs(nc_dir, exist_ok=True)
    written = []
    for name, rp in plans.items():
        if a.router and name not in a.router:
            continue
        cli = render_cli(rp)
        path = os.path.join(a.out, f"{name}-l2vpn.txt")
        with open(path, "w") as f:
            f.write(cli)
        with open(os.path.join(nc_dir, f"{name}-l2vpn.xml"), "w") as f:
            f.write(render_xml(rp))
        written.append(path)
        if a.print:
            print(cli)
    with open(os.path.join(nc_dir, "manifest.json"), "w") as f:
        json.dump({"yaml": os.path.basename(a.yaml), "routers": manifest(m, plans)}, f,
                  indent=1, sort_keys=True)
    for p in written:
        print(f"wrote {p}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="xr-l2vpn", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-f", "--yaml", default="circuits.yml", help="circuits file (default circuits.yml)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("validate", help="check the YAML")
    s.set_defaults(func=cmd_validate)
    s = sub.add_parser("explain", help="training view: how each circuit becomes CLI")
    s.add_argument("service", nargs="*", help="circuit IDs (default all)")
    s.set_defaults(func=cmd_explain)
    s = sub.add_parser("render", help="write configs/<hostname>-l2vpn.txt (+ NETCONF XML)")
    s.add_argument("--out", default="configs", help="output directory (default ./configs)")
    s.add_argument("--router", action="append", help="limit to router(s)")
    s.add_argument("-p", "--print", action="store_true", help="also print the CLI")
    s.set_defaults(func=cmd_render)

    try:
        from . import deploy
        deploy.add_commands(sub)
    except ImportError as e:            # ncclient missing: offline verbs still work
        if "ncclient" not in str(e) and "deploy" not in str(e):
            raise

    a = p.parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
