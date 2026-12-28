"""Find savings in a Google Cloud bill and write a client-ready report.

    python cost_review.py --billing sample_data/billing.csv \
                          --inventory sample_data/inventory.json \
                          --out sample_output

It only reads two local files. It never connects to Google Cloud or changes anything.
Standard library only.
"""
import argparse
import csv
import html
import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

# ---------------------------------------------------------------- settings
# Change these to suit the client. Discounts and price ratios change over time,
# so check them against Google's pricing pages before a real review.
SETTINGS = {
    "idle_cpu_avg": 3,            # % average CPU below which a server counts as idle
    "idle_cpu_p95": 10,           # % 95th percentile CPU for the same test
    "oversized_cpu_p95": 30,      # % busy-time CPU below which half the size is enough
    "oversized_mem_p95": 40,      # % busy-time memory for the same test
    "office_hours_per_week": 60,  # 12 hours, 5 days
    "node_pool_target": 0.75,     # share of a node pool that should be requested
    "node_pool_minimum": 3,
    "snapshot_keep_days": 90,
    "cold_bucket_read_share": 0.05,    # monthly reads as a share of what is stored
    "nearline_storage_saving": 0.50,   # Nearline vs Standard storage price
    "nearline_retrieval_per_gib": 0.01,
    "rule_first_five_per_hour": 0.025,  # flat price for 1 to 5 load balancer rules
    "rule_extra_per_hour": 0.01,        # each rule after the fifth
    "commitment_discount": 0.28,       # 1-year compute flexible commitment
    "commitment_coverage": 0.70,       # commit to 70% of what is left, not all of it
}
MIN_FINDING = 5.0  # ignore anything smaller than this per month


# ---------------------------------------------------------------- the bill
def kind_of(service, sku):
    """A server and its boot disk usually share a name, so tell them apart by SKU."""
    text = sku.lower()
    if service == "Compute Engine":
        for word, kind in (("snapshot", "snapshot"), ("core running", "vm"), ("ram running", "vm"),
                           ("pd capacity", "disk"), ("hyperdisk", "disk"), ("ip charge", "address")):
            if word in text:
                return kind
    return "bucket" if service == "Cloud Storage" else "other"


def key(kind, item):
    return (kind, item["project"], item["name"])


def gcloud(project, command):
    """Every command names its project, so it can't run against the wrong one."""
    return f"gcloud {command} --project={project}"


def by_project(items):
    groups = defaultdict(list)
    for item in items:
        groups[item["project"]].append(item)
    return groups.items()


class Ledger:
    """Cost per resource, so that two fixes can never save the same dollar twice."""

    def __init__(self, rows):
        days = {r["usage_date"] for r in rows}
        self.days = len(days)
        self.first, self.last = min(days), max(days)
        factor = 30 / self.days  # show everything as a 30-day month
        self.list_cost = defaultdict(float)
        self.sud = defaultdict(float)
        self.other = defaultdict(float)
        self.committed = defaultdict(float)  # part of the cost a commitment already covers
        self.by_service = defaultdict(float)
        self.by_sku = defaultdict(float)
        self.left = defaultdict(lambda: 1.0)  # share of each resource not yet saved
        for r in rows:
            cost = float(r["cost"]) * factor
            sud = float(r["sustained_use_credit"] or 0) * factor
            other = float(r["other_credits"] or 0) * factor
            k = (kind_of(r["service"], r["sku"]), r["project_id"], r["resource_name"].rsplit("/", 1)[-1])
            self.list_cost[k] += cost
            self.sud[k] += sud
            self.other[k] += other
            self.committed[k] += float(r["cost_on_commitment"] or 0) * factor
            self.by_service[r["service"]] += cost + sud + other
            self.by_sku[(r["service"], r["sku"])] += cost + sud + other
        self.total = sum(self.by_service.values())

    def net(self, k):
        """What the resource costs a month today, after discounts."""
        return self.list_cost[k] + self.sud[k] + self.other[k]

    def remaining(self, k):
        """What could still be saved. A commitment is paid either way, so the part it covers is left out."""
        covered = min(1, self.committed[k] / self.list_cost[k]) if self.list_cost[k] else 0
        return self.net(k) * self.left[k] * (1 - covered)

    def take(self, k, share):
        """Save a share of what is still left of this resource's cost."""
        saved = self.remaining(k) * share
        self.left[k] *= 1 - share
        return saved

    def nodes(self, pool):
        # Match the whole name (gke-CLUSTER-POOL-hash-id), or pool "jobs" would also pick up "jobs-big".
        name = re.compile(re.escape(f"gke-{pool['cluster']}-{pool['name']}-") + r"[0-9a-f]{8}-[0-9a-z]{4}")
        return sorted(k for k in self.list_cost if k[0] == "vm" and k[1] == pool["project"] and name.fullmatch(k[2]))


@dataclass
class Finding:
    title: str
    area: str
    saving: float
    why: str
    steps: str
    effort: str       # "Under 1 hour", "Half a day", "Several days"
    risk: str         # "Low", "Medium"
    confidence: str   # "High", "Medium", "Needs a test"
    resources: list = field(default_factory=list)  # keys: (kind, project, name)
    last: bool = False  # do this only after everything else


# ---------------------------------------------------------------- the rules
# Order matters: delete first, then shrink, then switch off, then commit.
def unattached_disks(led, inv, s):
    hits = [d for d in inv["disks"] if not d["attached_to"]]
    saved = sum(led.take(key("disk", d), 1) for d in hits)
    if hits:
        gb = sum(d["size_gb"] for d in hits)
        yield Finding(
            f"Delete {len(hits)} disks that no server uses", "Storage", saved,
            f"{gb:,} GB of disk isn't attached to any server, but is billed in full every month. "
            "Keep a final snapshot of each one, which costs far less.",
            "\n".join(gcloud(d["project"], f"compute disks snapshot {d['name']} --zone={inv['zone']} "
                                           f"--snapshot-names={d['name']}-final") + "\n"
                      + gcloud(d["project"], f"compute disks delete {d['name']} --zone={inv['zone']}") for d in hits),
            "Under 1 hour", "Low", "High", [key("disk", d) for d in hits])


def unused_addresses(led, inv, s):
    hits = [a for a in inv["addresses"] if a["status"] == "RESERVED"]
    saved = sum(led.take(key("address", a), 1) for a in hits)
    if hits:
        yield Finding(
            f"Release {len(hits)} unused IP addresses", "Network", saved,
            "These addresses are reserved but not connected to anything.",
            "\n".join(gcloud(p, f"compute addresses delete {' '.join(a['name'] for a in group)} --region={inv['region']}")
                      for p, group in by_project(hits)),
            "Under 1 hour", "Low", "High", [key("address", a) for a in hits])


def rule_cost(count, s):
    """Monthly price of this many load balancer rules in one project and region."""
    if count == 0:
        return 0
    return 720 * (s["rule_first_five_per_hour"] + max(0, count - 5) * s["rule_extra_per_hour"])


def idle_load_balancers(led, inv, s):
    groups = defaultdict(list)  # Google prices each project and region separately
    for r in inv.get("forwarding_rules", []):
        groups[(r["project"], r["region"])].append(r)
    for (project, region), rules in groups.items():
        idle = [r for r in rules if r["requests_30d"] == 0]
        saved = rule_cost(len(rules), s) - rule_cost(len(rules) - len(idle), s)
        if idle:
            where = "--global" if region == "global" else f"--region={region}"
            yield Finding(
                f"Delete {len(idle)} load balancer rules that get no traffic", "Network", saved,
                "They had no requests in 30 days. The first five rules share one flat price, so the saving counts only what "
                "the bill would really drop by. Check DNS first, because deleting a rule can release its IP address. "
                "If Kubernetes made the rule, delete its Service or Ingress instead.",
                gcloud(project, f"compute forwarding-rules delete {' '.join(r['name'] for r in idle)} {where}"),
                "Under 1 hour", "Medium", "High", [key("forwarding_rule", r) for r in idle])


def old_snapshots(led, inv, s):
    today = date.fromisoformat(inv["as_of"])
    hits = [x for x in inv["snapshots"]
            if (today - date.fromisoformat(x["created"])).days > s["snapshot_keep_days"]]
    saved = sum(led.take(key("snapshot", x), 1) for x in hits)
    if hits:
        yield Finding(
            f"Remove {len(hits)} old snapshots and set an expiry", "Storage", saved,
            f"They are more than {s['snapshot_keep_days']} days old and nothing deletes them automatically. "
            "Check your backup rules before removing any. Google keeps data that newer snapshots still need, so the "
            "saving can be smaller.",
            "\n".join(gcloud(x["project"], f"compute snapshots delete {x['name']}") for x in hits[:1])
            + "   # repeat for each one\n"
            + gcloud(hits[0]["project"], f"compute resource-policies create snapshot-schedule daily-14d "
                     f"--region={inv['region']} --daily-schedule --start-time=20:00 --max-retention-days=14") + "\n"
            + gcloud(hits[0]["project"], f"compute disks add-resource-policies DISK_NAME --zone={inv['zone']} "
                     "--resource-policies=daily-14d"),
            "Under 1 hour", "Medium", "Medium", [key("snapshot", x) for x in hits])


def idle_servers(led, inv, s):
    for v in inv["vms"]:
        if v["cpu_avg"] < s["idle_cpu_avg"] and v["cpu_p95"] < s["idle_cpu_p95"]:
            v["handled"] = True
            yield Finding(
                f"Switch off {v['name']}", "Compute", led.take(key("vm", v), 1),
                f"It averaged {v['cpu_avg']}% CPU over {v['days_observed']} days. "
                "Ask who uses it, stop it, wait two weeks, then delete it if nobody misses it.",
                gcloud(v["project"], f"compute instances stop {v['name']} --zone={inv['zone']}"),
                "Under 1 hour", "Medium", "High", [key("vm", v)])


def half_size(machine_type):
    """The machine type with half the CPU and memory, or None if Google doesn't sell one."""
    family, _, rest = machine_type.partition("-")
    kind, _, size = rest.partition("-")
    if family not in ("e2", "n1", "n2", "n2d", "n4", "c4", "t2d") or size not in ("4", "8", "16", "32"):
        return None  # also leaves out custom sizes such as e2-custom-4-8192
    return f"{family}-{kind}-{int(size) // 2}"


def oversized_servers(led, inv, s):
    groups = defaultdict(list)
    for v in inv["vms"]:
        if (not v.get("handled") and half_size(v["machine_type"])
                and v["cpu_p95"] < s["oversized_cpu_p95"] and v["mem_p95"] < s["oversized_mem_p95"]):
            groups[(v["project"], v["env"], v["machine_type"])].append(v)
    for (project, env, mtype), vms in groups.items():
        smaller = half_size(mtype)
        names = [v["name"] for v in vms]
        yield Finding(
            f"Halve the size of {', '.join(names)}", "Compute",
            sum(led.take(key("vm", v), 0.5) for v in vms),
            f"At busy times {'they use at most' if len(vms) > 1 else 'it uses'} {max(v['cpu_p95'] for v in vms)}% CPU and "
            f"{max(v['mem_p95'] for v in vms)}% memory. On {smaller} that becomes about "
            f"{2 * max(v['cpu_p95'] for v in vms)}% and {2 * max(v['mem_p95'] for v in vms)}%, which is still comfortable.",
            "\n".join(gcloud(project, f"compute instances {step} --zone={inv['zone']}") for step in (
                f"stop {names[0]}", f"set-machine-type {names[0]} --machine-type={smaller}", f"start {names[0]}"))
            + ("\n# do one at a time and watch it for a day" if len(names) > 1 else ""),
            "Half a day", "Medium" if env == "prod" else "Low", "High", [key("vm", v) for v in vms])


def office_hours(led, inv, s):
    share = 1 - s["office_hours_per_week"] / 168
    for project, hits in by_project(v for v in inv["vms"] if v["env"] != "prod" and not v.get("handled")):
        names = [v["name"] for v in hits]
        yield Finding(
            f"Run {len(hits)} test servers in office hours only", "Compute",
            sum(led.take(key("vm", v), share) for v in hits),
            f"They run all 168 hours of the week. {s['office_hours_per_week']} hours covers "
            "8 am to 8 pm on weekdays. Their disks are still billed while they are off.",
            gcloud(project, f"compute resource-policies create instance-schedule office-hours --region={inv['region']} "
                   "--vm-start-schedule='0 8 * * 1-5' --vm-stop-schedule='0 20 * * 1-5' --timezone=Asia/Kolkata") + "\n"
            + gcloud(project, f"compute instances add-resource-policies {names[0]} --zone={inv['zone']} "
                     "--resource-policies=office-hours") + "   # repeat for each one",
            "Half a day", "Low", "High", [key("vm", v) for v in hits])


def node_pools(led, inv, s):
    for p in inv["node_pools"]:
        busiest = max(p["cpu_requested"], p["mem_requested"]) / 100
        needed = max(s["node_pool_minimum"], math.ceil(p["nodes"] * busiest / s["node_pool_target"]))
        nodes = led.nodes(p)
        if needed >= p["nodes"] or not nodes:
            continue
        yield Finding(
            f"Shrink the Kubernetes pool {p['name']} from {p['nodes']} to {needed} nodes", "Kubernetes",
            # Nodes come and go in a month, so save a share of the whole pool and not of particular nodes.
            sum(led.take(k, 1 - needed / p["nodes"]) for k in nodes),
            f"Your apps ask for only {busiest:.0%} of the pool. {needed} nodes still leaves room to spare, "
            "and autoscaling adds more when it's needed.",
            gcloud(p["project"], f"container clusters resize {p['cluster']} --location={inv['zone']} "
                   f"--node-pool={p['name']} --num-nodes={needed}") + "\n"
            + gcloud(p["project"], f"container clusters update {p['cluster']} --location={inv['zone']} "
                     f"--enable-autoscaling --node-pool={p['name']} --min-nodes={needed} --max-nodes={p['nodes'] + 2}"),
            "Half a day", "Medium", "Medium", nodes)


def cold_buckets(led, inv, s):
    for b in inv["buckets"]:
        if (b["storage_class"] != "STANDARD" or b["lifecycle"] or not b["size_gib"]
                or b["read_gib_month"] / b["size_gib"] > s["cold_bucket_read_share"]):
            continue
        cost = led.remaining(key("bucket", b))
        fee = b["read_gib_month"] * s["nearline_retrieval_per_gib"]
        # Files under 30 days old stay where they are, so only the older part gets cheaper.
        share = max(0, s["nearline_storage_saving"] * b["share_over_30_days"] - fee / cost) if cost else 0
        read = "nothing" if not b["read_gib_month"] else f"only {b['read_gib_month']:,} GiB"
        yield Finding(
            f"Move {b['name']} to cheaper storage", "Storage", led.take(key("bucket", b), share),
            f"It holds {b['size_gib']:,} GiB and {read} was read last month. Files older than 30 days move to "
            "Nearline, which costs about half as much but charges for reads.",
            '# lifecycle.json\n{"lifecycle": {"rule": [{"action": {"type": "SetStorageClass", "storageClass": "NEARLINE"}, '
            '"condition": {"age": 30, "matchesStorageClass": ["STANDARD"]}}]}}\n'
            + gcloud(b["project"], f"storage buckets update gs://{b['name']} --lifecycle-file=lifecycle.json"),
            "Under 1 hour", "Low", "High", [key("bucket", b)])


def bigquery_partitions(led, inv, s):
    analysis = led.by_sku.get(("BigQuery", "Analysis"), 0)
    for t in inv["bigquery_tables"]:
        if t["partitioned"]:
            continue
        unneeded = 1 - t["days_usually_needed"] / t["days_in_table"]
        saved = analysis * t["share_of_scanned_bytes"] * t["share_with_date_filter"] * unneeded
        table = f"{t['project']}.{t['name']}"
        yield Finding(
            f"Split the BigQuery table {t['name']} by date", "BigQuery", saved,
            f"It causes {t['share_of_scanned_bytes']:.0%} of your query cost. Most queries need "
            f"{t['days_usually_needed']} days of data but read all {t['days_in_table']}. "
            "Test one day of real queries on a copy first.",
            f"CREATE TABLE `{table}_v2` PARTITION BY DATE({t['date_column']}) AS SELECT * FROM `{table}`;\n"
            f"ALTER TABLE `{table}_v2` SET OPTIONS (require_partition_filter = TRUE);",
            "Several days", "Medium", "Needs a test", [key("table", t)])


def commitment(led, inv, s):
    """A 1-year commitment on what is still running after the other fixes."""
    steady = [key("vm", v) for v in inv["vms"] if v["env"] == "prod" and not v.get("handled")]
    for p in inv["node_pools"]:
        steady += led.nodes(p)
    base = saved = 0.0
    for k in steady:
        full_price = (led.list_cost[k] - led.committed[k]) * led.left[k]
        # A commitment replaces the sustained use discount, so only the extra counts.
        gain = full_price * s["commitment_discount"] + led.sud[k] * led.left[k]
        if gain > 0:
            base += full_price
            saved += gain * s["commitment_coverage"]
    if saved:
        yield Finding(
            "Commit to a year of your steady computing", "Compute", saved,
            f"About ${base:,.0f} a month of servers will still run all day after the other fixes. Committing to "
            f"{s['commitment_coverage']:.0%} of it cuts that part by {s['commitment_discount']:.0%}, less any discount "
            "you already get. "
            "You pay for the full year even if you use less, so do this last.",
            "Billing > Committed use discounts > Recommendations. Buy it in the console after the bill has settled "
            "for a month.",
            "Under 1 hour", "Medium", "Medium", [k for k in steady if led.left[k] > 0], last=True)


RULES = [unattached_disks, unused_addresses, idle_load_balancers, old_snapshots, idle_servers, oversized_servers,
         office_hours, node_pools, cold_buckets, bigquery_partitions, commitment]


# ---------------------------------------------------------------- the review
CONFIDENCE = {"High": 1.0, "Medium": 0.7, "Needs a test": 0.5}
EFFORT = {"Under 1 hour": 1.0, "Half a day": 1.5, "Several days": 3.0}


def review(rows, inventory, settings=SETTINGS):
    inv = json.loads(json.dumps(inventory))  # work on a copy
    led = Ledger(rows)
    found = [f for rule in RULES for f in rule(led, inv, settings) if f.saving >= MIN_FINDING]
    found.sort(key=lambda f: (f.last, -f.saving * CONFIDENCE[f.confidence] / EFFORT[f.effort]))
    return led, inv, found


def left_alone(led, inv, found, s=SETTINGS):
    """Resources that were checked and are fine, so the client sees the whole picture."""
    flagged = {r for f in found if not f.last for r in f.resources}
    out = []
    for v in inv["vms"]:
        if key("vm", v) in flagged:
            continue
        quiet = v["cpu_p95"] < s["oversized_cpu_p95"] and v["mem_p95"] < s["oversized_mem_p95"]
        out.append(f"{v['name']}: {v['cpu_p95']}% CPU and {v['mem_p95']}% memory at busy times, "
                   + ("which is low. It has an unusual size or is under a commitment, so check it by hand" if quiet
                      else "so the size is right"))
    for p in inv["node_pools"]:
        if not flagged & set(led.nodes(p)):
            out.append(f"Kubernetes pool {p['name']}: {max(p['cpu_requested'], p['mem_requested'])}% requested, "
                       "already well used")
    out += [f"{b['name']}: read often, so cheaper storage would cost more"
            for b in inv["buckets"] if key("bucket", b) not in flagged]
    out += [f"BigQuery table {t['name']}: already split by date"
            for t in inv["bigquery_tables"] if t["partitioned"]]
    return out


PARTLY_CHECKED = {"Networking": "Networking (apart from load balancer rules)"}
CHECKED = {"Compute Engine", "Cloud Storage", "BigQuery", "Kubernetes Engine"}


def not_covered(led):
    """Services on the bill that have no rule here, so nobody assumes they were checked."""
    return sorted(((n, c) for n, c in led.by_service.items() if n not in CHECKED), key=lambda x: -x[1])


def load(billing, inventory):
    with open(billing, newline="") as f:
        rows = list(csv.DictReader(f))
    return rows, json.loads(Path(inventory).read_text())


# ---------------------------------------------------------------- the report
CSS = """
:root{--ink:#191919;--soft:#666;--line:#e7e7e7;--bar:#257de0;--page:#fff;color-scheme:light}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:16px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:860px;margin:0 auto;padding:40px 24px 64px}
h1{font-size:30px;line-height:1.2;margin:0 0 4px}
h2{font-size:20px;margin:44px 0 12px}
h3{font-size:16px;margin:0 0 4px}
p{margin:0 0 12px;max-width:68ch}
.soft{color:var(--soft)}
.note{border:1px solid var(--line);border-radius:6px;padding:10px 14px;margin:18px 0 0;font-size:14px;color:var(--soft)}
.nums{display:flex;flex-wrap:wrap;gap:16px 44px;margin:28px 0 0;padding:0}
.nums div{min-width:150px}
.nums dt{font-size:14px;color:var(--soft)}
.nums dd{margin:0;font-size:28px;font-weight:600;line-height:1.25}
.nums small{display:block;font-size:14px;font-weight:400;color:var(--soft)}
.chart{display:grid;gap:10px}
.row{display:grid;grid-template-columns:minmax(0,300px) minmax(0,1fr);gap:14px;align-items:center;font-size:14px}
.track{display:flex;align-items:center;gap:8px;border-left:1px solid #c2c2c2}
.bar{height:16px;background:var(--bar);border-radius:0 4px 4px 0}
.fix{border-top:1px solid var(--line);padding:18px 0;break-inside:avoid}
.top{display:flex;justify-content:space-between;gap:16px;align-items:baseline}
.top strong{white-space:nowrap}
.facts{font-size:14px;color:var(--soft);margin:0 0 8px}
pre{background:#f6f6f6;border-radius:6px;padding:10px 12px;margin:8px 0 0;font:13px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
pre span{display:inline-block;max-width:100%}
ul{padding-left:20px;margin:0}
li{margin:0 0 6px}
@media(max-width:560px){.row{grid-template-columns:1fr;gap:4px}.top{flex-direction:column;gap:2px}}
@media print{main{padding:0}h2{break-after:avoid}}
"""


def usd(x):
    return f"${x:,.0f}"


def steps_html(f):
    if f.last:  # bought in the console, so there is no command
        return f"<p>{html.escape(f.steps)}</p>"
    # Keep each word of a command whole, so a flag never breaks across two lines.
    return "<pre>" + re.sub(r"[^ \n]+", lambda m: f"<span>{html.escape(m[0])}</span>", f.steps) + "</pre>"


def render_html(led, inv, found):
    e = html.escape
    total = sum(f.saving for f in found)
    safe = [f for f in found if f.risk == "Low" and f.confidence == "High"]
    safe_total = sum(f.saving for f in safe)
    top = max(f.saving for f in found)
    month = date.fromisoformat(led.first).strftime("%B %Y")
    chart = "".join(
        f'<div class="row" title="{e(f.title)}: {usd(f.saving)} a month"><span>{e(f.title)}</span>'
        f'<span class="track"><span class="bar" style="width:{f.saving / top * 82:.1f}%"></span>{usd(f.saving)}</span></div>'
        for f in sorted(found, key=lambda f: -f.saving))
    fixes = "".join(
        f'<section class="fix"><div class="top"><h3>{i}. {e(f.title)}</h3><strong>{usd(f.saving)} a month</strong></div>'
        f'<p class="facts">Effort: {f.effort.lower()} &nbsp;·&nbsp; Risk: {f.risk.lower()} &nbsp;·&nbsp; '
        f'Confidence: {f.confidence.lower()}</p><p>{e(f.why)}</p>{steps_html(f)}</section>'
        for i, f in enumerate(found, 1))
    services = "".join(f"<li>{e(k)}: {usd(v)}</li>" for k, v in sorted(led.by_service.items(), key=lambda x: -x[1]))
    fine = "".join(f"<li>{e(x)}</li>" for x in left_alone(led, inv, found))
    manual = not_covered(led)
    gap = (f"<p>This tool has no checks yet for {e(', '.join(PARTLY_CHECKED.get(n, n) for n, _ in manual))}. They come to "
           f"{usd(sum(c for _, c in manual))} a month and need a look by hand.</p>") if manual else ""
    sample = ('<p class="note">Sample report. Example Shop is a made-up company and every name and number here is '
              'invented to show the format.</p>' if inv.get("made_up") else "")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Google Cloud cost review: {e(inv['company'])}</title><style>{CSS}</style></head><body><main>
<h1>Google Cloud cost review</h1>
<p class="soft">{e(inv['company'])}, {month}</p>{sample}
<dl class="nums">
<div><dt>Monthly bill</dt><dd>{usd(led.total)}</dd></div>
<div><dt>Low-risk savings</dt><dd>{usd(safe_total)}<small>{safe_total / led.total:.0%} of the bill, {len(safe)} fixes</small></dd></div>
<div><dt>If every fix works out</dt><dd>{usd(total)}<small>{total / led.total:.0%} of the bill, {len(found)} fixes</small></dd></div>
</dl>
<h2>Where the savings are</h2>
<p class="soft">Estimated saving per month, in US dollars</p>
<div class="chart">{chart}</div>
<h2>What to fix, in order</h2>
<p>The order weighs each saving against the effort and how certain it is. Start with the first five. Take a backup before anything is deleted.</p>
{fixes}
<h2>Checked and left alone</h2><ul>{fine}</ul>
<h2>Not checked</h2>{gap or "<p>Nothing.</p>"}
<h2>Where the money goes today</h2><ul>{services}</ul>
<h2>How the estimates work</h2>
<ul><li>Costs come from {led.days} days of billing data ({led.first} to {led.last}), after existing discounts.</li>
<li>Each dollar is counted once. If a server is made smaller and also switched off at night, the second saving is
worked out on the smaller cost.</li>
<li>These are estimates, not promises. "Needs a test" means the real figure depends on how your team uses the system.</li></ul>
</main></body></html>
"""


def write_csv(path, found):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["order", "fix", "area", "saving_usd_per_month", "effort", "risk", "confidence", "resources"])
        for i, x in enumerate(found, 1):
            w.writerow([i, x.title, x.area, f"{x.saving:.2f}", x.effort, x.risk, x.confidence, " ".join(k[2] for k in x.resources)])


def main():
    ap = argparse.ArgumentParser(description="Find savings in a Google Cloud bill.")
    ap.add_argument("--billing", default="sample_data/billing.csv")
    ap.add_argument("--inventory", default="sample_data/inventory.json")
    ap.add_argument("--out", default="sample_output")
    a = ap.parse_args()
    led, inv, found = review(*load(a.billing, a.inventory))
    if not found:
        print(f"Bill: {usd(led.total)} a month. No savings found.")
        return
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.html").write_text(render_html(led, inv, found), encoding="utf-8")
    write_csv(out / "findings.csv", found)
    print(f"Bill: {usd(led.total)} a month\n")
    for i, f in enumerate(found, 1):
        print(f"{i:>2}. {usd(f.saving):>6}  {f.title}  [{f.effort}, {f.risk.lower()} risk, {f.confidence.lower()}]")
    total = sum(f.saving for f in found)
    print(f"\nTotal: {usd(total)} a month ({total / led.total:.0%} of the bill)\nReport: {out / 'report.html'}")


if __name__ == "__main__":
    main()
