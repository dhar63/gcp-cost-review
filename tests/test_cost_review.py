"""Run with: python -m unittest discover tests"""
import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import cost_review as cr  # noqa: E402

ROWS, INV = cr.load(ROOT / "sample_data/billing.csv", ROOT / "sample_data/inventory.json")


def empty_inventory(**parts):
    base = dict(company="Test", as_of="2026-11-30", zone="z", region="r", vms=[], node_pools=[], disks=[],
                addresses=[], snapshots=[], buckets=[], bigquery_tables=[])
    return {**base, **parts}


def row(name, cost, sku="E2 Instance Core running in Mumbai", service="Compute Engine", project="p", **extra):
    return {**dict(usage_date="2026-11-01", project_id=project, service=service, sku=sku, resource_name=name,
                   cost=str(cost), sustained_use_credit="0", other_credits="0", cost_on_commitment="0"), **extra}


def server(name, project="p", env="prod", avg=1, cpu=2, mem=9, size="e2-standard-8"):
    return dict(name=name, project=project, env=env, machine_type=size, cpu_avg=avg, cpu_p95=cpu, mem_p95=mem,
                days_observed=30)


def find(found, text):
    return next(f for f in found if text in f.title)


class SampleReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.led, cls.inv, cls.found = cr.review(ROWS, INV)

    def test_bill_total_matches_the_csv(self):
        total = sum(float(r["cost"]) + float(r["sustained_use_credit"]) + float(r["other_credits"]) for r in ROWS)
        self.assertAlmostEqual(self.led.total, total, places=4)

    def test_no_resource_saves_more_than_it_costs(self):
        for k, left in self.led.left.items():
            self.assertGreaterEqual(left, 0, k)
            self.assertLessEqual(left, 1, k)

    def test_savings_worked_out_by_hand(self):
        self.assertAlmostEqual(find(self.found, "disks that no server").saving, 85 + 100 + 20, places=2)
        self.assertAlmostEqual(find(self.found, "web-1").saving, 3 * 196 / 2, places=2)
        # dev-jenkins is halved first, then all four run 60 of 168 hours
        self.assertAlmostEqual(find(self.found, "office hours").saving, (196 + 98 + 132 + 98) * (1 - 60 / 168), places=2)
        self.assertAlmostEqual(find(self.found, "default-pool").saving, 3 * 98, places=2)
        self.assertAlmostEqual(find(self.found, "shop-logs").saving, 369 * 0.5 * 0.92 - 70 * 0.01, places=2)

    def test_commitment_only_counts_what_is_left(self):
        full_price = 3 * 98 + 2 * 196 + 383 + 13 * 98
        gain = full_price * 0.28 - 383 * 0.20  # the N2 server already gets 20% off
        self.assertAlmostEqual(find(self.found, "Commit to a year").saving, gain * 0.70, places=2)

    def test_commitment_is_last(self):
        self.assertIn("Commit", self.found[-1].title)

    def test_healthy_resources_are_not_flagged(self):
        text = " ".join(f.title for f in self.found)
        for name in ("api-1", "db-primary", "jobs-pool", "example-shop-images", "analytics.orders"):
            self.assertNotIn(name, text)

    def test_every_command_names_its_project(self):
        for f in self.found:
            for line in f.steps.splitlines():
                if line.startswith("gcloud"):
                    self.assertIn("--project=example-shop-", line)

    def test_report_is_labelled_and_self_contained(self):
        page = cr.render_html(self.led, self.inv, self.found)
        self.assertIn("made-up company", page)
        self.assertIn("Cloud SQL", page.split("Not checked")[1])
        self.assertNotIn("http", page)


class TrickyBills(unittest.TestCase):
    def test_boot_disk_with_the_same_name_is_not_saved(self):
        rows = [row("old", 100), row("old", 6, sku="Balanced PD Capacity in Mumbai")]
        _, _, found = cr.review(rows, empty_inventory(vms=[server("old")]))
        self.assertAlmostEqual(found[0].saving, 100 * 30)  # one day of data becomes a 30-day month

    def test_same_name_in_two_projects(self):
        rows = [row("web", 100, project="a"), row("web", 100, project="b")]
        inv = empty_inventory(vms=[server("web", "a"), server("web", "b", avg=50, cpu=80, mem=80)])
        _, _, found = cr.review(rows, inv)
        self.assertAlmostEqual(find(found, "Switch off").saving, 100 * 30)

    def test_existing_commitment_is_not_sold_twice(self):
        busy = empty_inventory(vms=[server("web", avg=50, cpu=80, mem=80)])
        _, _, found = cr.review([row("web", 100, cost_on_commitment="100")], busy)
        self.assertEqual(found, [])

    def test_idle_server_under_a_commitment_saves_nothing(self):
        led, inv, found = cr.review([row("old", 100, cost_on_commitment="100")], empty_inventory(vms=[server("old")]))
        self.assertEqual(found, [])
        self.assertIn("check it by hand", cr.left_alone(led, inv, found)[0])

    def test_only_sizes_google_sells(self):
        self.assertEqual(cr.half_size("e2-standard-8"), "e2-standard-4")
        self.assertEqual(cr.half_size("n2-highmem-4"), "n2-highmem-2")
        for size in ("e2-custom-4-8192", "n2-standard-48", "c3-standard-4", "e2-medium", "e2-standard-2"):
            self.assertIsNone(cr.half_size(size), size)

    def test_pool_with_a_similar_name_is_left_out(self):
        pool = dict(name="jobs", cluster="c", project="p", nodes=4, cpu_requested=20, mem_requested=20)
        rows = [row(f"gke-c-jobs-0a1b2c3d-xyz{n}", 1) for n in range(4)]
        rows += [row(f"gke-c-jobs-big-0a1b2c3d-xyz{n}", 100) for n in range(4)]
        _, _, found = cr.review(rows, empty_inventory(node_pools=[pool]))
        self.assertAlmostEqual(find(found, "Kubernetes pool jobs").saving, 1 * 30)  # one of four small nodes

    def test_commands_are_split_by_project(self):
        rows = [row(n, 1, sku="Static Ip Charge", project=p) for n, p in (("ip-a", "a"), ("ip-b", "b"))]
        ips = [dict(name=n, project=p, status="RESERVED") for n, p in (("ip-a", "a"), ("ip-b", "b"))]
        steps = cr.review(rows, empty_inventory(addresses=ips))[2][0].steps.splitlines()
        self.assertEqual(steps, ["gcloud compute addresses delete ip-a --region=r --project=a",
                                 "gcloud compute addresses delete ip-b --region=r --project=b"])

    def test_empty_bucket(self):
        bucket = dict(name="b", project="p", storage_class="STANDARD", size_gib=0, read_gib_month=0,
                      share_over_30_days=1, lifecycle=False)
        rows = [row("b", 0, sku="Standard Storage Mumbai", service="Cloud Storage")]
        self.assertEqual(cr.review(rows, empty_inventory(buckets=[bucket]))[2], [])

    def test_bucket_that_is_read_often_stays(self):
        bucket = dict(name="b", project="p", storage_class="STANDARD", size_gib=1000, read_gib_month=900,
                      share_over_30_days=1, lifecycle=False)
        rows = [row("b", 5, sku="Standard Storage Mumbai", service="Cloud Storage")]
        self.assertEqual(cr.review(rows, empty_inventory(buckets=[bucket]))[2], [])

    def test_input_is_not_changed(self):
        before = copy.deepcopy(INV)
        cr.review(ROWS, INV)
        self.assertEqual(INV, before)


if __name__ == "__main__":
    unittest.main()
