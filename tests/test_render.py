"""Golden-file test: the examples must still render exactly to their golden copies."""
import os
import tempfile
import unittest

from xr_l2vpn import model
from xr_l2vpn.render import render_cli, render_xml

HERE = os.path.dirname(os.path.abspath(__file__))
EX = os.path.join(HERE, "..", "examples")


class GoldenRender(unittest.TestCase):
    def test_examples_match_golden_files(self):
        for yml, out in (("lab.yml", "configs"), ("elan-lab.yml", "elan-configs")):
            plans = model.plans(model.load(os.path.join(EX, yml)))
            for name, rp in plans.items():
                with open(os.path.join(EX, out, f"{name}-l2vpn.txt")) as f:
                    self.assertEqual(render_cli(rp).rstrip("\n"), f.read().rstrip("\n"), f"{yml} {name} CLI")
                with open(os.path.join(EX, out, "netconf", f"{name}-l2vpn.xml")) as f:
                    self.assertEqual(render_xml(rp).rstrip("\n"), f.read().rstrip("\n"), f"{yml} {name} XML")

    def test_template_validates(self):
        model.load(os.path.join(EX, "circuits.yml"))

    def test_every_problem_reported_at_once(self):
        bad = ("routers:\n"
               "  pe1: {loopback: 10.0.0.1}\n"
               "  pe2: {loopback: 10.0.0.2}\n"
               "circuits:\n"
               "  1: {members: [pe1 Gi0/0/0/1.10, pe9 Gi0/0/0/1.10], description: x}\n"
               "  2: {members: [pe1 Gi0/0/0/1.10, pe2 Gi0/0/0/1.10]}\n"
               "  3: {members: [pe1 Gi0/0/0/2, pe2 Gi0/0/0/2], description: y, transport: vxlan}\n")
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as f:
            f.write(bad)
        try:
            with self.assertRaises(model.ModelError) as cm:
                model.load(f.name)
        finally:
            os.unlink(f.name)
        text = "\n".join(cm.exception.problems)
        for needle in ("pe9", "description is required", "vxlan", "GigabitEthernet0/0/0/1.10"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
