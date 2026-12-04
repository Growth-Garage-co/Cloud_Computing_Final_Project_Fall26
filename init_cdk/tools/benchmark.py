#!/usr/bin/env python3
"""Measure how fast URLs answer. Standard library only, Python 3.9+.

  python3 benchmark.py --target "Tokyo edge=http://1.2.3.4/" \
                       --target "Origin=http://origin-alb.../" \
                       --header-file "Origin=X-Origin-Verify:/tmp/secret" --runs 20

Every request opens a new connection, like a new visitor. "First byte" is how
long until the response starts arriving, which is what users feel as lag.
"""

import argparse
import http.client
import statistics
import time
from collections import Counter
from urllib.parse import urlsplit


def one_request(url, headers):
    parts = urlsplit(url)
    start = time.perf_counter()
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=30)
    try:
        conn.request("GET", parts.path or "/", headers=headers)
        resp = conn.getresponse()
        first_byte = time.perf_counter() - start
        resp.read()
        total = time.perf_counter() - start
        return resp.status, first_byte * 1000, total * 1000, resp.getheader("X-Cache-Status") or "-"
    finally:
        conn.close()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--target", action="append", required=True, help='"Name=http://host/path"')
    p.add_argument("--header-file", action="append", default=[], help='"Name=Header-Name:/file/with/value"')
    p.add_argument("--runs", type=int, default=20)
    args = p.parse_args()

    headers = {}
    for spec in args.header_file:
        name, _, rest = spec.partition("=")
        header, _, path = rest.partition(":")
        with open(path) as f:
            headers.setdefault(name, {})[header] = f.read().strip()

    print(f"{'Target':32} {'First byte':>12} {'Total':>12}  OK     Cache")
    for spec in args.target:
        name, _, url = spec.partition("=")
        results = [one_request(url, headers.get(name, {})) for _ in range(args.runs)]
        ok = [r for r in results if r[0] == 200]
        cache = " ".join(f"{k}:{v}" for k, v in sorted(Counter(r[3] for r in results).items()))
        if ok:
            first = f"{statistics.median(r[1] for r in ok):.1f} ms"
            total = f"{statistics.median(r[2] for r in ok):.1f} ms"
        else:
            first = total = "-"
        print(f"{name:32} {first:>12} {total:>12}  {len(ok)}/{args.runs}  {cache}")


if __name__ == "__main__":
    main()
