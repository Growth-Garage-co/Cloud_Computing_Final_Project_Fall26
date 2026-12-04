#!/usr/bin/env python3
"""One-command local demo of the CDN. Needs Docker Desktop running, no AWS account.

  python local/demo.py         start it, print a speed comparison, open the browser
  python local/demo.py stop    shut it down

The origin servers get an artificial 100 ms delay, like a server far away.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

COMPOSE = ["docker", "compose", "-f", str(HERE / "docker-compose.yml")]
BYPASS_KEY = "local-bypass-key"  # local test value from docker-compose.yml


def run(*args: str, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), check=True, text=True, capture_output=capture)


def stop() -> None:
    run(*COMPOSE, "down", "-v")
    print("Stopped.")


def start() -> None:
    if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        sys.exit("Docker is not running. Install Docker Desktop, open it, and try again.")

    from local.render import render

    print("1/3  Building the servers from the AWS setup...", flush=True)
    render()
    run(*COMPOSE, "up", "-d", "--build", "--quiet-pull", capture=True)

    print("2/3  Starting origin, shield and two edges, and pre-loading the edge caches...", flush=True)
    deadline = time.time() + 180
    for service in ("edge-west", "edge-tokyo"):
        while True:
            log = subprocess.run(
                [*COMPOSE, "exec", "-T", service, "cat", "/var/log/cdn-warm.log"], capture_output=True, text=True
            ).stdout
            if "warm complete" in log:
                break
            if time.time() > deadline:
                sys.exit("The edges did not start in time. See: docker compose -f local/docker-compose.yml logs")
            time.sleep(2)

    print("3/3  Speed test: 20 fresh visits each\n", flush=True)
    run(
        sys.executable,
        str(ROOT / "tools" / "benchmark.py"),
        "--target", "With the CDN (edge cache hit)=http://localhost:8082/",
        "--target", "Without the CDN (fetched from the far origin)=http://localhost:8082/",
        "--header", f"Without the CDN (fetched from the far origin)=X-Cache-Bypass:{BYPASS_KEY}",
        "--runs", "20",
    )
    print(
        """
Open these and look for the blue "Served by" line:
  Tokyo edge    http://localhost:8082
  West edge     http://localhost:8081

Try it yourself (in a terminal):
  curl -sI http://localhost:8082/ | grep -i x-                     see HIT and which edge answered
  curl -sI -H "X-Cache-Bypass: local-bypass-key" http://localhost:8082/   force a miss
  curl -sI http://localhost:8090/                                  the shield refuses outsiders (403)

When you are done:  python local/demo.py stop
"""
    )
    if "--no-browser" not in sys.argv:
        webbrowser.open("http://localhost:8082")


if __name__ == "__main__":
    stop() if "stop" in sys.argv[1:] else start()
