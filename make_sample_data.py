"""Create a made-up Google Cloud bill and resource list for the demo.

Every name, cost and usage figure here is invented. Run:
    python make_sample_data.py
"""
import csv
import hashlib
import json
import random
from datetime import date, timedelta
from pathlib import Path

OUT = Path(__file__).parent / "sample_data"
START, DAYS = date(2026, 11, 1), 30
ZONE, REGION = "asia-south1-a", "asia-south1"
PROD, STAGE, DATA = "example-shop-prod", "example-shop-staging", "example-shop-data"

# name, project, machine type, env, monthly cost, avg CPU %, p95 CPU %, p95 memory %
VMS = [
    ("web-1", PROD, "e2-standard-8", "prod", 196, 11, 24, 33),
    ("web-2", PROD, "e2-standard-8", "prod", 196, 12, 26, 35),
    ("web-3", PROD, "e2-standard-8", "prod", 196, 10, 22, 31),
    ("api-1", PROD, "e2-standard-8", "prod", 196, 38, 63, 66),
    ("api-2", PROD, "e2-standard-8", "prod", 196, 41, 67, 64),
    ("db-primary", PROD, "n2-highmem-8", "prod", 383, 29, 48, 78),
    ("old-reporting", PROD, "e2-standard-4", "prod", 98, 1, 2, 9),
    ("staging-web", STAGE, "e2-standard-8", "staging", 196, 9, 35, 55),
    ("staging-api", STAGE, "e2-standard-4", "staging", 98, 8, 33, 58),
    ("staging-db", STAGE, "e2-highmem-4", "staging", 132, 7, 31, 62),
    ("dev-jenkins", STAGE, "e2-standard-8", "dev", 196, 6, 18, 36),
]
# pool, cluster, node count, monthly cost per node, CPU requested %, memory requested %
POOLS = [
    ("default-pool", "prod-cluster", 10, 98, 41, 52),
    ("jobs-pool", "prod-cluster", 6, 98, 71, 74),
]
# name, project, type, size GB, attached to, monthly cost
DISKS = [
    ("db-primary-data", PROD, "pd-ssd", 1000, "db-primary", 170),
    ("old-db-data", PROD, "pd-ssd", 500, None, 85),
    ("migration-tmp", PROD, "pd-balanced", 1000, None, 100),
    ("loadtest-data", STAGE, "pd-standard", 500, None, 20),
    ("dev-jenkins-home", STAGE, "pd-balanced", 300, "dev-jenkins", 30),
]
SKUS = {"pd-ssd": "SSD backed PD Capacity", "pd-balanced": "Balanced PD Capacity", "pd-standard": "Storage PD Capacity"}
# bucket, storage class, size GiB, GiB read per month, share older than 30 days, monthly cost
BUCKETS = [
    ("example-shop-logs", "STANDARD", 18432, 70, 0.92, 369),
    ("example-shop-db-backups", "STANDARD", 9216, 0, 0.85, 184),
    ("example-shop-images", "STANDARD", 6144, 21000, 0.97, 123),
]
OTHER = [
    (PROD, "Cloud SQL", "Cloud SQL for PostgreSQL: Regional - vCPU + RAM", "orders-db", 1150),
    (PROD, "Networking", "Network Internet Data Transfer Out", "", 620),
    (PROD, "Networking", "Cloud Load Balancer Forwarding Rule and Data", "shop-lb", 95),
    (PROD, "Cloud Logging", "Log Storage cost", "", 240),
    (DATA, "BigQuery", "Active Logical Storage", "", 120),
    (DATA, "BigQuery", "Analysis", "", 750),
]


def main():
    rng = random.Random(7)
    rows = []

    def add(project, service, sku, resource, monthly, sud=0.0):
        """Spread a monthly cost over the days, with a little daily variation."""
        weights = [rng.uniform(0.96, 1.04) for _ in range(DAYS)]
        scale = monthly / sum(weights)
        for i, w in enumerate(weights):
            cost = w * scale
            rows.append({
                "usage_date": (START + timedelta(days=i)).isoformat(),
                "project_id": project, "service": service, "sku": sku,
                "resource_name": resource, "cost": f"{cost:.6f}",
                "sustained_use_credit": f"{-cost * sud:.6f}",
                "other_credits": "0.000000",
                "cost_on_commitment": "0.000000",
            })

    for name, project, mtype, _, cost, *_ in VMS:
        family = mtype.split("-")[0].upper()
        sud = 0.20 if family == "N2" else 0.0  # E2 gets no sustained use discount
        add(project, "Compute Engine", f"{family} Instance Core running in Mumbai", name, cost * 0.65, sud)
        add(project, "Compute Engine", f"{family} Instance Ram running in Mumbai", name, cost * 0.35, sud)
        # A boot disk has the same name as its server, just like on a real bill.
        add(project, "Compute Engine", "Balanced PD Capacity in Mumbai", name, 6)
    for pool, cluster, count, cost, *_ in POOLS:
        for n in range(count):
            # Real node names end in the pool's hash and a short id.
            digest = hashlib.sha256(f"{pool}{n}".encode()).hexdigest()
            node = f"gke-{cluster}-{pool}-{hashlib.sha256(pool.encode()).hexdigest()[:8]}-{digest[:4]}"
            add(PROD, "Compute Engine", "E2 Instance Core running in Mumbai", node, cost * 0.65)
            add(PROD, "Compute Engine", "E2 Instance Ram running in Mumbai", node, cost * 0.35)
    for name, project, dtype, _, _, cost in DISKS:
        add(project, "Compute Engine", f"{SKUS[dtype]} in Mumbai", name, cost)
    ips = [f"old-ip-{n}" for n in range(1, 6)]
    for ip in ips:
        add(PROD, "Compute Engine", "Static Ip Charge", ip, 7.3)
    snaps = [(f"db-daily-{d.isoformat()}", d) for d in (date(2026, 1, 5) + timedelta(days=28 * n) for n in range(12))]
    for name, _ in snaps:
        add(PROD, "Compute Engine", "Storage PD Snapshot in Mumbai", name, 6.5)
    for name, _, _, _, _, cost in BUCKETS:
        add(PROD, "Cloud Storage", "Standard Storage Mumbai", name, cost)
    for project, service, sku, resource, cost in OTHER:
        add(project, service, sku, resource, cost)

    inventory = {
        "company": "Example Shop",
        "made_up": True,
        "as_of": "2026-11-30",
        "region": REGION,
        "zone": ZONE,
        "vms": [dict(name=n, project=p, machine_type=m, env=e, cpu_avg=a, cpu_p95=c, mem_p95=r, days_observed=30)
                for n, p, m, e, _, a, c, r in VMS],
        "node_pools": [dict(name=p, cluster=c, project=PROD, nodes=n, cpu_requested=cr, mem_requested=mr)
                       for p, c, n, _, cr, mr in POOLS],
        "disks": [dict(name=n, project=p, type=t, size_gb=s, attached_to=a) for n, p, t, s, a, _ in DISKS]
        + [dict(name=v[0], project=v[1], type="pd-balanced", size_gb=50, attached_to=v[0]) for v in VMS],
        "addresses": [dict(name=ip, project=PROD, status="RESERVED") for ip in ips],
        "forwarding_rules": [dict(name=n, project=PROD, region="global", requests_30d=r) for n, r in [
            ("shop-https", 9200000), ("shop-http-redirect", 410000), ("api-https", 5100000), ("images-https", 7700000),
            ("admin-https", 21000), ("old-campaign", 0), ("beta-site", 0), ("partner-test", 0)]],
        "snapshots": [dict(name=n, project=PROD, created=d.isoformat()) for n, d in snaps],
        "buckets": [dict(name=n, project=PROD, storage_class=c, size_gib=s, read_gib_month=r, share_over_30_days=o,
                         lifecycle=False) for n, c, s, r, o, _ in BUCKETS],
        "bigquery_tables": [
            dict(name="analytics.events", project=DATA, partitioned=False, date_column="event_time", share_of_scanned_bytes=0.58,
                 share_with_date_filter=0.65, days_in_table=730, days_usually_needed=30),
            dict(name="analytics.orders", project=DATA, partitioned=True, date_column="created_at", share_of_scanned_bytes=0.21,
                 share_with_date_filter=0.80, days_in_table=730, days_usually_needed=30),
        ],
    }

    OUT.mkdir(exist_ok=True)
    with open(OUT / "billing.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    (OUT / "inventory.json").write_text(json.dumps(inventory, indent=2) + "\n")
    print(f"Wrote {len(rows)} billing rows and the resource list to {OUT}")


if __name__ == "__main__":
    main()
