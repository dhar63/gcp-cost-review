# Google Cloud cost review

Reads a Google Cloud bill and a list of resources, finds what is being wasted, and writes a report a client can act on.

**All sample data is made up.** Example Shop is not a real company.

**[Read the sample report (PDF)](sample_output/report.pdf)**

[![First page of the sample report: a $7,811 monthly bill, with $924 of low-risk savings and $2,366 if every fix works out](sample_output/preview.png)](sample_output/report.pdf)

## Try it

You need Python 3.9 or newer. There is nothing to install.

```
python make_sample_data.py
python cost_review.py
python -m unittest discover tests
```

Then open `sample_output/report.html` in a browser. To make a PDF, print it from there. The same list is in
`sample_output/findings.csv`.

## What it checks

| Area | What it looks for |
|---|---|
| Servers | Idle ones, ones that are too big, test servers left on all night |
| Kubernetes | Node pools much larger than what the apps ask for |
| Storage | Disks no server uses, old snapshots, files that are rarely read |
| BigQuery | Large tables that aren't split by date |
| Network | Reserved IP addresses that nothing uses, load balancer rules that get no traffic |
| Discounts | A one-year commitment on what is left after the other fixes |

It has no checks for Cloud SQL, network traffic or logging. The report lists any service on the
bill that it did not check.

## How the savings are worked out

- **From the real bill.** Each saving is a share of what that resource cost, after existing discounts. Load balancer
  rules are the exception: Google prices the first five together, so that saving comes from the price list.
- **No double counting.** If a server is halved and then switched off at night, the second saving uses the halved cost.
- **Nothing already promised.** Usage covered by an existing commitment is paid for either way, so it never counts as a
  saving.
- **Commitment last.** It counts only what is still running after the other fixes, and only the extra beyond discounts
  already in place.
- **In a useful order.** Each saving is weighed against its effort and how certain it is. Every fix shows its effort,
  risk and confidence.

The limits are in `SETTINGS` at the top of `cost_review.py`. Discount rates and price ratios change, so check them
against Google's pricing pages first.

## Using it on a real project

The tool never connects to Google Cloud. You export two files with read-only access and run it on your own machine.

1. **billing.csv**: run `queries/billing.sql` on the detailed billing export. The export must already be switched on,
   and data builds up from around the day it was turned on.
2. **inventory.json**: copy the layout of `sample_data/inventory.json`. It is filled in by hand for now, from:

| Part | Where it comes from |
|---|---|
| Servers, disks, addresses, snapshots | `gcloud compute instances list`, and the same for `disks`, `addresses`, `snapshots` |
| CPU and memory use | Cloud Monitoring, 30 days. Memory needs the Ops Agent on most servers |
| Node pools | `gcloud container node-pools list`, plus requested CPU and memory from Cloud Monitoring |
| Load balancer rules | `gcloud compute forwarding-rules list`, plus 30 days of requests from Cloud Monitoring (or packets, for network load balancers). Leave out Private Service Connect and VPN rules, which never show requests |
| Buckets | `gcloud storage buckets list`, plus size and reads from Cloud Monitoring |
| BigQuery tables | `INFORMATION_SCHEMA.JOBS` for what gets scanned, `INFORMATION_SCHEMA.TABLES` for how tables are split |

Keep client files out of this repository. `.gitignore` already skips a folder called `client/`.

## Limits

- One zone and one region per run.
- It suggests smaller sizes only for common machine families with 4, 8, 16 or 32 CPUs. The report lists other quiet
  servers to check by hand.
- Very long cluster or pool names are shortened in node names, so those nodes may not be matched.
- One-off costs, such as moving files to cheaper storage, are not subtracted.
- The commands in the report are a starting point. Read each one before running it.
