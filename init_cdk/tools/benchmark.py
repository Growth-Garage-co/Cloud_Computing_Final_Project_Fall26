#!/usr/bin/env python3
"""Measure how fast a URL answers, with and without the CDN.

Standard library only, Python 3.9+ (it also runs on the benchmark client in Japan).

  python3 benchmark.py --target "Tokyo edge=http://1.2.3.4/" \
                       --target "Origin direct=http://origin-alb.../" \
                       --header "Origin direct=X-Origin-Verify:SECRET" --runs 20

Every request opens a new connection, like a new visitor would. Reported:
  first byte  time until the response headers arrive (what users feel as "lag")
  total       time until the whole body has arrived
  cache       how many responses were HIT / MISS / ... at the edge
"""

from __future__ import annotations

import argparse
import http.client
import json
import statistics
import sys
import time
from collections import Counter
from urllib.parse import urlsplit


def one_request(url: str, headers: dict) -> dict:
    parts = urlsplit(url)
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    start = time.perf_counter()
    conn = conn_cls(parts.hostname, parts.port, timeout=30)
    try:
        conn.request("GET", path, headers={"User-Agent": "cdn-benchmark", **headers})
        resp = conn.getresponse()
        first_byte = time.perf_counter() - start
        body = resp.read()
        total = time.perf_counter() - start
        return {
            "status": resp.status,
            "first_byte_ms": first_byte * 1000,
            "total_ms": total * 1000,
            "bytes": len(body),
            "cache": resp.getheader("X-Cache-Status") or "-",
            "served_by": resp.getheader("X-Served-By") or "origin",
        }
    finally:
        conn.close()


def percentile(values: list, pct: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return ordered[index]


def run_target(name: str, url: str, headers: dict, runs: int) -> dict:
    results = [one_request(url, headers) for _ in range(runs)]
    ok = [r for r in results if r["status"] == 200]
    summary = {
        "name": name,
        "url": url,
        "runs": runs,
        "ok": len(ok),
        "statuses": dict(Counter(r["status"] for r in results)),
        "cache": dict(Counter(r["cache"] for r in results)),
        "served_by": results[0]["served_by"] if results else "-",
        "first_request_ms": round(results[0]["total_ms"], 1) if results else None,
    }
    if ok:
        fb = [r["first_byte_ms"] for r in ok]
        tot = [r["total_ms"] for r in ok]
        summary.update(
            first_byte_median_ms=round(statistics.median(fb), 1),
            first_byte_p95_ms=round(percentile(fb, 95), 1),
            total_median_ms=round(statistics.median(tot), 1),
            total_p95_ms=round(percentile(tot, 95), 1),
        )
    return summary


def print_table(summaries: list) -> None:
    columns = [
        ("Target", "name"),
        ("First byte (median)", "first_byte_median_ms"),
        ("First byte (p95)", "first_byte_p95_ms"),
        ("Total (median)", "total_median_ms"),
        ("OK", "ok"),
        ("Cache", "cache"),
    ]
    rows = []
    for s in summaries:
        row = []
        for _, key in columns:
            value = s.get(key, "-")
            if key.endswith("_ms") and value != "-":
                value = f"{value} ms"
            elif key == "ok":
                value = f"{s['ok']}/{s['runs']}"
            elif key == "cache":
                value = " ".join(f"{k}:{v}" for k, v in sorted(value.items()))
            row.append(str(value))
        rows.append(row)
    widths = [max(len(c[0]), *(len(r[i]) for r in rows)) for i, c in enumerate(columns)]
    print("  ".join(c[0].ljust(widths[i]) for i, c in enumerate(columns)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(v.ljust(widths[i]) for i, v in enumerate(r)))


def parse_pairs(values: list, what: str) -> list:
    pairs = []
    for v in values:
        if "=" not in v:
            sys.exit(f"--{what} must look like NAME=VALUE, got {v!r}")
        name, _, rest = v.partition("=")
        pairs.append((name.strip(), rest.strip()))
    return pairs


def main(argv: list | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--target", action="append", required=True, help='"Name=http://host/path"')
    p.add_argument("--header", action="append", default=[], help='"Name=Header-Name:value" for one target')
    p.add_argument("--header-file", action="append", default=[], help='"Name=Header-Name:/path/to/file" (value read from file)')
    p.add_argument("--runs", type=int, default=20)
    p.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = p.parse_args(argv)

    headers: dict = {}
    for name, spec in parse_pairs(args.header, "header"):
        key, _, value = spec.partition(":")
        headers.setdefault(name, {})[key.strip()] = value.strip()
    for name, spec in parse_pairs(args.header_file, "header-file"):
        key, _, path = spec.partition(":")
        with open(path.strip()) as f:
            headers.setdefault(name, {})[key.strip()] = f.read().strip()

    summaries = [
        run_target(name, url, headers.get(name, {}), args.runs) for name, url in parse_pairs(args.target, "target")
    ]
    if args.json:
        print(json.dumps(summaries, indent=2))
    else:
        print_table(summaries)
    return 0


if __name__ == "__main__":
    sys.exit(main())
