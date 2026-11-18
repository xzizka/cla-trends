#!/usr/bin/env python3
"""Survey a multi-tenant Prometheus-compatible API (Mimir) before deciding
what the importer should pull from it.

For every tenant (X-Scope-OrgID) it writes:

  <out>/<tenant>/metrics.tsv   metric name, active series count, sorted desc
  <out>/<tenant>/labels.tsv    label name, number of distinct values
  <out>/<tenant>/clusters.txt  values of the `cluster` label (if any)
  <out>/summary.txt            one line per tenant

Only the Python standard library is used, so it runs on any box that can
reach the endpoint — no pip, no venv. Read-only: it issues GET requests only.

Series counts, in order of preference:
  1. Mimir cardinality API (/api/v1/cardinality/label_values) — one cheap
     request, but must be enabled for the tenant;
  2. one instant query `count by (__name__) ({__name__=~".+"})` — may be
     refused by max_fetched_series / response-size limits on big tenants;
  3. `--per-metric`: one `count(<metric>)` query per metric name — slow but
     always fits under the limits (throttled by --delay).

Example (the defaults match the nprod endpoint and its four tenants):

  python3 prometheus-survey.py --insecure --out survey-$(date +%F)
  tar czf survey.tgz survey-*/      # and send it back
"""
import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "https://prometheus-nprod.mon.kbcloud:28080/prometheus"
DEFAULT_TENANTS = [
    "k8s-kb-nprod-debug",
    "k8s-kb-nprod-otel",
    "k8s-nprod-debug",
    "k8s-nprod-otel",
]


class Api:
    def __init__(self, base, tenant, insecure, timeout):
        self.base = base.rstrip("/")
        self.tenant = tenant
        self.timeout = timeout
        self.ctx = ssl._create_unverified_context() if insecure else None

    def get(self, path, params=None):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        req = urllib.request.Request(url, headers={"X-Scope-OrgID": self.tenant})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                body = json.load(r)
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode("utf-8", "replace")
            raise RuntimeError("HTTP %d %s: %s" % (e.code, path, detail))
        if isinstance(body, dict) and body.get("status") == "error":
            raise RuntimeError("%s: %s" % (path, body.get("error")))
        return body


def series_counts(api, names, per_metric, delay, log):
    # 1. Mimir cardinality API
    try:
        body = api.get("/api/v1/cardinality/label_values",
                       {"label_names[]": "__name__", "limit": 10000})
        rows = body["labels"][0]["cardinality"]
        log("  series counts: cardinality API")
        return {r["label_value"]: int(r["series_count"]) for r in rows}, "cardinality-api"
    except Exception as e:  # noqa: BLE001 — any failure just means "try next"
        log("  cardinality API unavailable (%s)" % str(e)[:120])

    # 2. one aggregate instant query
    try:
        body = api.get("/api/v1/query", {"query": 'count by (__name__) ({__name__=~".+"})'})
        log("  series counts: count by (__name__)")
        return {r["metric"].get("__name__", "?"): int(float(r["value"][1]))
                for r in body["data"]["result"]}, "count-by-name"
    except Exception as e:  # noqa: BLE001
        log("  count by (__name__) refused (%s)" % str(e)[:120])

    if not per_metric:
        log("  no series counts — rerun with --per-metric")
        return {}, "none"

    # 3. per metric
    out = {}
    for i, n in enumerate(names, 1):
        try:
            body = api.get("/api/v1/query", {"query": "count(%s)" % n})
            res = body["data"]["result"]
            out[n] = int(float(res[0]["value"][1])) if res else 0
        except Exception as e:  # noqa: BLE001
            out[n] = -1
            log("  count(%s) failed: %s" % (n, str(e)[:120]))
        if i % 100 == 0:
            log("  %d/%d metrics counted" % (i, len(names)))
        time.sleep(delay)
    return out, "per-metric"


def survey(api, out_dir, per_metric, delay, log):
    os.makedirs(out_dir, exist_ok=True)
    names = sorted(api.get("/api/v1/label/__name__/values")["data"])
    log("  %d metric names" % len(names))

    counts, method = series_counts(api, names, per_metric, delay, log)
    with open(os.path.join(out_dir, "metrics.tsv"), "w") as f:
        f.write("metric\tseries\n")
        for n in sorted(names, key=lambda n: (-counts.get(n, 0), n)):
            f.write("%s\t%s\n" % (n, counts.get(n, "")))

    labels = sorted(api.get("/api/v1/labels")["data"])
    with open(os.path.join(out_dir, "labels.tsv"), "w") as f:
        f.write("label\tdistinct_values\n")
        for lb in labels:
            try:
                nv = len(api.get("/api/v1/label/%s/values" % urllib.parse.quote(lb))["data"])
            except Exception:  # noqa: BLE001
                nv = -1
            f.write("%s\t%d\n" % (lb, nv))
            time.sleep(delay)

    clusters = []
    if "cluster" in labels:
        clusters = sorted(api.get("/api/v1/label/cluster/values")["data"])
        with open(os.path.join(out_dir, "clusters.txt"), "w") as f:
            f.write("\n".join(clusters) + "\n")

    total = sum(v for v in counts.values() if v > 0)
    return "%s\tmetrics=%d\tseries=%s\tlabels=%d\tclusters=%d\tcount_method=%s" % (
        api.tenant, len(names), total if counts else "?", len(labels), len(clusters), method)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=DEFAULT_URL,
                   help="API base, without /api/v1 (default: %(default)s)")
    p.add_argument("--tenant", action="append",
                   help="X-Scope-OrgID, repeatable (default: the four nprod tenants)")
    p.add_argument("--insecure", action="store_true", help="skip TLS verification (curl -k)")
    p.add_argument("--per-metric", action="store_true",
                   help="fallback: one count() query per metric when the aggregate ones are refused")
    p.add_argument("--delay", type=float, default=0.05, help="pause between requests, s")
    p.add_argument("--timeout", type=float, default=60)
    p.add_argument("--out", default="prometheus-survey")
    a = p.parse_args()

    log = lambda m: print(m, file=sys.stderr, flush=True)  # noqa: E731
    lines, failed = [], 0
    for t in a.tenant or DEFAULT_TENANTS:
        log("== %s" % t)
        try:
            lines.append(survey(Api(a.url, t, a.insecure, a.timeout),
                                os.path.join(a.out, t), a.per_metric, a.delay, log))
        except Exception as e:  # noqa: BLE001
            failed += 1
            lines.append("%s\tFAILED: %s" % (t, e))
            log("  FAILED: %s" % e)

    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "summary.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
