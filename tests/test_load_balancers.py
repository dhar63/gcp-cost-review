"""Checks the idle load balancer rule. Run with: python -m unittest discover tests"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import cost_review as cr  # noqa: E402

BILL = [dict(usage_date="2026-11-01", project_id="p", service="Networking", sku="Forwarding Rule", resource_name="",
             cost="10", sustained_use_credit="0", other_credits="0", cost_on_commitment="0")]


def rules(busy, idle, project="p", region="global"):
    return [dict(name=f"{project}-{region}-{'idle' if n >= busy else 'busy'}-{n}", project=project, region=region,
                 requests_30d=0 if n >= busy else 5000) for n in range(busy + idle)]


def check(forwarding_rules):
    """Return the monthly saving and the names of everything flagged."""
    inventory = dict(company="Test", as_of="2026-11-30", zone="z", region="r", vms=[], node_pools=[], disks=[],
                     addresses=[], snapshots=[], buckets=[], bigquery_tables=[])
    if forwarding_rules is not None:
        inventory["forwarding_rules"] = forwarding_rules
    _, _, found = cr.review(BILL, inventory)
    hits = [f for f in found if "load balancer" in f.title.lower()]
    return sum(f.saving for f in hits), [name for f in hits for _, _, name in f.resources]


class IdleLoadBalancers(unittest.TestCase):
    def test_extra_rules_are_saved(self):
        # 8 rules cost 0.025 + 3 x 0.01 an hour. The 5 that stay cost 0.025.
        saving, names = check(rules(busy=5, idle=3))
        self.assertAlmostEqual(saving, 0.03 * 720)
        self.assertEqual(len(names), 3)

    def test_only_idle_rules_are_flagged(self):
        _, names = check(rules(busy=5, idle=3))
        self.assertTrue(all("idle" in n for n in names), names)

    def test_nothing_is_promised_inside_the_flat_price(self):
        # 1 to 5 rules cost the same, so removing one of 4 saves nothing.
        self.assertEqual(check(rules(busy=3, idle=1)), (0, []))

    def test_only_part_of_the_saving_is_real(self):
        # 7 rules down to 3: only the 2 above the first five were costing extra.
        self.assertAlmostEqual(check(rules(busy=3, idle=4))[0], 0.02 * 720)

    def test_removing_every_rule_saves_the_flat_price_too(self):
        self.assertAlmostEqual(check(rules(busy=0, idle=6))[0], 0.035 * 720)

    def test_projects_are_priced_separately(self):
        self.assertEqual(check(rules(4, 1, project="a") + rules(4, 1, project="b")), (0, []))

    def test_regions_are_priced_separately(self):
        self.assertEqual(check(rules(4, 1) + rules(4, 1, region="asia-south1")), (0, []))

    def test_older_inventory_files_still_work(self):
        self.assertEqual(check(None), (0, []))


if __name__ == "__main__":
    unittest.main()
