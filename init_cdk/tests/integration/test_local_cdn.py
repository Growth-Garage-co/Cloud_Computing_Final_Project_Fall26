"""The whole CDN running locally in Docker, from the real EC2 boot scripts.

Each test names the promise it checks. Tests run in file order; the ones that
stop origin servers come last.

  pytest -m docker            # run these
  pytest -m "not docker"      # skip them
"""

from __future__ import annotations

import concurrent.futures
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

pytestmark = pytest.mark.docker

COMPOSE = ["docker", "compose", "-f", str(ROOT / "local" / "docker-compose.yml")]
WEST, TOKYO, SHIELD = 8081, 8082, 8090
BYPASS_KEY = "local-bypass-key"  # from docker-compose.yml
ORIGIN_VERIFY = "local-origin-verify-secret"


def docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


def compose(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run([*COMPOSE, *args], capture_output=True, text=True, check=check)


def in_container(service: str, command: str) -> str:
    return compose("exec", "-T", service, "bash", "-c", command).stdout


def get(port: int, path: str = "/", headers: dict | None = None, method: str = "GET"):
    req = urllib.request.Request(f"http://localhost:{port}{path}", headers=headers or {}, method=method)
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode(errors="replace")
            return resp.status, resp.headers, body, time.perf_counter() - start
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode(errors="replace"), time.perf_counter() - start


@pytest.fixture(scope="module", autouse=True)
def local_cdn():
    if not docker_available():
        pytest.skip("Docker is not running")
    from local.render import render

    render()
    compose("down", "-v", check=False)
    compose("up", "-d", "--build")
    try:
        deadline = time.time() + 180
        for service in ("shield", "edge-west", "edge-tokyo"):
            while "warm complete" not in in_container(service, "cat /var/log/cdn-warm.log 2>/dev/null || true"):
                if time.time() > deadline:
                    pytest.fail(f"{service} never finished warming:\n{compose('logs').stdout[-3000:]}")
                time.sleep(2)
        yield
    finally:
        compose("down", "-v", check=False)


def test_precached_pages_are_a_hit_for_the_first_visitor():
    for port in (WEST, TOKYO):
        for path in ("/", "/assets/style.css", "/assets/sample-1mb.bin"):
            status, headers, _, _ = get(port, path)
            assert (status, headers["X-Cache-Status"]) == (200, "HIT"), (port, path)


def test_page_says_which_edge_served_it_and_cache_status():
    _, west_headers, west_body, _ = get(WEST)
    _, tokyo_headers, tokyo_body, _ = get(TOKYO)
    assert west_headers["X-Served-By"] == "US West (N. California)"
    assert tokyo_headers["X-Served-By"] == "Tokyo"
    assert "Served by the US West (N. California) edge &middot; cache HIT" in west_body
    assert "Served by the Tokyo edge &middot; cache HIT" in tokyo_body


def test_query_strings_cannot_force_cache_misses():
    for _ in range(3):
        status, headers, _, _ = get(WEST, f"/?bust={uuid.uuid4()}")
        assert (status, headers["X-Cache-Status"]) == (200, "HIT")


def test_other_spellings_of_a_path_share_one_cache_entry():
    get(WEST, "/assets/style.css")
    for spelling in ("/assets//style.css", "/assets/./style.css", "/assets/%73tyle.css"):
        status, headers, _, _ = get(WEST, spelling)
        assert (status, headers["X-Cache-Status"]) == (200, "HIT"), spelling


def test_origin_receives_the_same_clean_path_the_cache_is_keyed_on():
    get(WEST, "/assets//./style.css?junk=1", headers={"X-Cache-Bypass": BYPASS_KEY})
    origin_logs = "".join(
        subprocess.run(["docker", "exec", c, "cat", "/var/log/nginx/access.log"], capture_output=True, text=True).stdout
        for c in compose("ps", "-q", "origin").stdout.split()
    )
    assert "GET /assets/style.css HTTP" in origin_logs
    assert "junk=1" not in origin_logs and "//./" not in origin_logs


def test_missing_files_are_not_cached_for_long():
    status, headers, _, _ = get(WEST, f"/assets/missing-{uuid.uuid4()}.css")
    assert status == 404
    assert "86400" not in (headers.get("Cache-Control") or "")


def test_forcing_a_miss_needs_the_secret_key():
    assert get(WEST, headers={"X-Cache-Bypass": "guess"})[1]["X-Cache-Status"] == "HIT"
    _, headers, _, bypass_time = get(WEST, headers={"X-Cache-Bypass": BYPASS_KEY})
    assert headers["X-Cache-Status"] == "BYPASS"
    assert headers["X-Shield-Cache"] == "BYPASS"  # the key travels through to the shield
    hit_times = [get(WEST)[3] for _ in range(5)]
    # The origin is 100 ms "away": a real miss pays that, a hit does not.
    assert bypass_time > 0.09
    assert sorted(hit_times)[2] < bypass_time / 2


def test_shield_and_origin_refuse_requests_that_skip_the_cdn():
    assert get(SHIELD)[0] == 403
    no_secret = in_container("edge-west", "curl -s -o /dev/null -w '%{http_code}' http://origin/")
    with_secret = in_container(
        "edge-west", f"curl -s -o /dev/null -w '%{{http_code}}' -H 'X-Origin-Verify: {ORIGIN_VERIFY}' http://origin/"
    )
    assert (no_secret, with_secret) == ("403", "200")
    assert in_container("edge-west", "curl -s -o /dev/null -w '%{http_code}' http://origin/healthz") == "200"


def test_dynamic_endpoint_is_never_cached():
    statuses = {get(TOKYO, "/api/now")[1]["X-Cache-Status"] for _ in range(3)}
    assert "HIT" not in statuses


def test_only_reads_are_allowed():
    assert get(WEST, method="POST")[0] == 403
    assert get(WEST, method="DELETE")[0] == 403
    assert get(WEST, method="HEAD")[0] == 200


def test_purging_one_path_makes_the_next_request_a_miss():
    from tools.cdn_ops import purge_command

    in_container("edge-west", purge_command("/assets/style.css"))
    first = get(WEST, "/assets/style.css")[1]
    assert first["X-Cache-Status"] == "MISS"
    assert first["X-Shield-Cache"] == "HIT"  # the shield still had it, origin not touched
    assert get(WEST, "/assets/style.css")[1]["X-Cache-Status"] == "HIT"
    assert get(WEST, "/")[1]["X-Cache-Status"] == "HIT"  # other paths untouched


def test_purge_all_then_warm_restores_hits():
    from tools.cdn_ops import purge_command

    in_container("edge-tokyo", purge_command(None))
    in_container("edge-tokyo", "/usr/local/bin/cdn-warm")
    assert get(TOKYO, "/")[1]["X-Cache-Status"] == "HIT"


def test_shield_fetches_each_object_from_the_origin_once():
    path = "/index.html"  # never warmed
    west = get(WEST, path)[1]
    tokyo = get(TOKYO, path)[1]
    assert (west["X-Cache-Status"], west["X-Shield-Cache"]) == ("MISS", "MISS")
    assert (tokyo["X-Cache-Status"], tokyo["X-Shield-Cache"]) == ("MISS", "HIT")


def test_one_visitor_flooding_an_edge_gets_rate_limited():
    with concurrent.futures.ThreadPoolExecutor(max_workers=30) as pool:
        statuses = list(pool.map(lambda _: get(WEST, f"/?n={uuid.uuid4()}")[0], range(150)))
    assert statuses.count(429) > 0
    assert statuses.count(200) >= 40  # the burst allowance still gets through


def test_site_stays_up_when_one_origin_server_dies():
    time.sleep(2)  # let the rate limit bucket refill
    victim, survivor = compose("ps", "-q", "origin").stdout.split()
    survivor_name = subprocess.run(
        ["docker", "inspect", "-f", "{{.Config.Hostname}}", survivor], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(["docker", "stop", "-t", "1", victim], check=True, capture_output=True)
    statuses, served_by = [], set()
    for _ in range(8):
        status, _, body, _ = get(WEST, "/api/now")
        statuses.append(status)
        if status == 200:
            served_by.add(json.loads(body)["origin_instance"])
    # The request in flight to the dead server may fail once (the local
    # stand-in for the load balancer is DNS, which changes mid-request);
    # every request after that is served by the survivor.
    assert statuses.count(200) >= 7 and all(s == 200 for s in statuses[2:]), statuses
    assert served_by == {survivor_name}


def test_cached_pages_survive_a_total_origin_outage():
    get(WEST, "/")  # make sure it is cached
    compose("stop", "--timeout", "1", "origin")
    status, headers, _, _ = get(WEST, "/")
    assert (status, headers["X-Cache-Status"]) == (200, "HIT")
    assert get(WEST, "/api/now")[0] in (502, 504)
