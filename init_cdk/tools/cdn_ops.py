#!/usr/bin/env python3
"""Run the CDN: deploy, tear down, purge, warm, benchmark, failover demo.

Run from the init_cdk folder with AWS credentials configured:

  python tools/cdn_ops.py deploy            # bootstrap every region, deploy everything
  python tools/cdn_ops.py urls              # print every node's address
  python tools/cdn_ops.py purge             # empty the cache on the shield and every edge
  python tools/cdn_ops.py purge --path /    # drop just one page
  python tools/cdn_ops.py warm              # pre-cache the paths in config.WARM_PATHS
  python tools/cdn_ops.py bench             # speed test from the machine in Japan
  python tools/cdn_ops.py bench --local     # same, from this computer
  python tools/cdn_ops.py failover-demo     # kill an origin server, watch traffic continue
  python tools/cdn_ops.py destroy           # delete everything (stops the bill)

To force one cache miss by hand, send the bypass key (see `bypass-key`):
  curl -sI -H "X-Cache-Bypass: $(python tools/cdn_ops.py bypass-key)" http://EDGE/
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402

try:
    import boto3
except ImportError:  # pragma: no cover
    sys.exit("boto3 is missing: pip install -r requirements-dev.txt")

from components.nginx_conf import CACHE_DIR, cache_file_path  # noqa: E402


# --- stack discovery -------------------------------------------------------


def cache_stacks() -> list[tuple[str, str]]:
    """(stack name, region) of every cache node, shield first."""
    stacks = [("Shield", config.ORIGIN_REGION)] if config.SHIELD_ENABLED else []
    return stacks + [(e.stack_id, e.region) for e in config.EDGES]


def outputs(stack: str, region: str) -> dict:
    cfn = boto3.client("cloudformation", region_name=region)
    try:
        desc = cfn.describe_stacks(StackName=stack)["Stacks"][0]
    except cfn.exceptions.ClientError as e:
        sys.exit(f"Stack {stack} in {region} not found. Deployed yet? ({e})")
    return {o["OutputKey"]: o["OutputValue"] for o in desc.get("Outputs", [])}


def origin_outputs() -> dict:
    return outputs("Origin", config.ORIGIN_REGION)


def secret_value(name: str) -> str:
    sm = boto3.client("secretsmanager", region_name=config.ORIGIN_REGION)
    return sm.get_secret_value(SecretId=name)["SecretString"]


def run_ssm(region: str, instance_id: str, commands: list[str], timeout: int = 300) -> tuple[str, str]:
    ssm = boto3.client("ssm", region_name=region)
    cmd = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": commands},
        TimeoutSeconds=timeout,
    )["Command"]["CommandId"]
    deadline = time.time() + timeout + 30
    while time.time() < deadline:
        time.sleep(2)
        try:
            inv = ssm.get_command_invocation(CommandId=cmd, InstanceId=instance_id)
        except ssm.exceptions.InvocationDoesNotExist:
            continue
        if inv["Status"] not in ("Pending", "InProgress", "Delayed"):
            return inv["Status"], (inv.get("StandardOutputContent", "") + inv.get("StandardErrorContent", "")).strip()
    return "TimedOut", ""


# --- commands --------------------------------------------------------------


def cmd_urls(_args) -> None:
    o = origin_outputs()
    print(f"{'Origin (needs secret header)':32} {o['OriginUrl']}")
    for stack, region in cache_stacks():
        print(f"{stack + ' (' + region + ')':32} {outputs(stack, region)['Url']}")


def cmd_bypass_key(_args) -> None:
    print(secret_value(origin_outputs()["CacheBypassKeyName"]))


def checked_path(path: str) -> str:
    """Only plain site paths like /assets/style.css: never a host, scheme or query."""
    if not path.startswith("/") or path.startswith("//") or any(c in path for c in "@#?\\ \t\n"):
        sys.exit(f"--path must be a plain path starting with /, got {path!r}")
    return path


def purge_command(path: str | None) -> str:
    if path:
        return f"rm -fv {shlex.quote(cache_file_path(path))}"
    return f"find {CACHE_DIR} -type f -delete && echo emptied {CACHE_DIR}"


def cmd_purge(args) -> None:
    command = purge_command(checked_path(args.path) if args.path else None)
    failed = []
    for stack, region in cache_stacks():
        status, out = run_ssm(region, outputs(stack, region)["InstanceId"], [command])
        print(f"{stack:12} {status:10} {out or ''}")
        if status != "Success":
            failed.append(stack)
    if failed:
        sys.exit(f"purge failed on {', '.join(failed)}")


def cmd_warm(_args) -> None:
    failed = []
    for stack, region in cache_stacks():  # shield first, so edges warm from a warm shield
        status, out = run_ssm(region, outputs(stack, region)["InstanceId"], ["/usr/local/bin/cdn-warm"])
        print(f"== {stack} ({status})\n{out}")
        if status != "Success":
            failed.append(stack)
    if failed:
        sys.exit(f"warm failed on {', '.join(failed)}")


def bench_targets(path: str) -> list[tuple[str, str]]:
    path = checked_path(path)
    targets = [("Origin direct (no CDN)", origin_outputs()["OriginUrl"] + path)]
    for e in config.EDGES:
        targets.append((f"{e.label} edge", outputs(e.stack_id, e.region)["Url"] + path))
    return targets


def benchmark_args(targets, header_file: str, runs: int) -> list[str]:
    origin_name = targets[0][0]
    argv = []
    for name, url in targets:
        argv += ["--target", f"{name}={url}"]
    argv += ["--header-file", f"{origin_name}=X-Origin-Verify:{header_file}", "--runs", str(runs)]
    return argv


def cmd_bench(args) -> None:
    targets = bench_targets(args.path)
    o = origin_outputs()
    if args.local:
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write(secret_value(o["OriginVerifySecretName"]))
        try:
            subprocess.run(
                [sys.executable, str(ROOT / "tools" / "benchmark.py"), *benchmark_args(targets, f.name, args.runs)],
                check=True,
            )
        finally:
            os.unlink(f.name)
        return

    if not config.CLIENT_ENABLED:
        sys.exit("config.CLIENT_ENABLED is False; use --local")
    client = outputs("BenchmarkClient", config.CLIENT_REGION)["InstanceId"]
    # The client reads the secret itself, so it never appears in SSM command history.
    script = " ".join(shlex.quote(a) for a in benchmark_args(targets, "SECRET_FILE_PLACEHOLDER", args.runs))
    script = script.replace("SECRET_FILE_PLACEHOLDER", "'\"$SECRET_FILE\"'")
    commands = [
        "set -e",
        "SECRET_FILE=$(mktemp)",
        'trap \'rm -f "$SECRET_FILE"\' EXIT',
        f"aws secretsmanager get-secret-value --region {config.ORIGIN_REGION} "
        f"--secret-id {shlex.quote(o['OriginVerifySecretName'])} --query SecretString --output text > \"$SECRET_FILE\"",
        f"python3 /opt/cdn/benchmark.py {script}",
    ]
    print(f"Running {args.runs} requests per target from the client in {config.CLIENT_REGION}, path {args.path}\n")
    status, out = run_ssm(config.CLIENT_REGION, client, commands, timeout=600)
    print(out)
    if status != "Success":
        sys.exit(f"benchmark {status}")


def healthy_origins(target_group_arn: str) -> list[str]:
    elb = boto3.client("elbv2", region_name=config.ORIGIN_REGION)
    health = elb.describe_target_health(TargetGroupArn=target_group_arn)["TargetHealthDescriptions"]
    return [t["Target"]["Id"] for t in health if t["TargetHealth"]["State"] == "healthy"]


def cmd_failover_demo(args) -> None:
    o = origin_outputs()
    secret = secret_value(o["OriginVerifySecretName"])
    ec2 = boto3.client("ec2", region_name=config.ORIGIN_REGION)
    healthy = healthy_origins(o["OriginTargetGroupArn"])
    if len(healthy) < 2:
        sys.exit(f"Need 2 healthy origin servers behind the load balancer, found {healthy}. Wait and retry.")
    victim = healthy[0]
    failures = 0
    url = o["OriginUrl"] + "/api/now"
    print(f"Polling {url} every second. Terminating {victim} after 5 seconds.\n")
    start = time.time()
    killed = False
    while time.time() - start < args.seconds:
        elapsed = time.time() - start
        if not killed and elapsed > 5:
            ec2.terminate_instances(InstanceIds=[victim])
            print(f"{elapsed:5.1f}s  >>> terminated {victim}")
            killed = True
        req = urllib.request.Request(url, headers={"X-Origin-Verify": secret})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read())
                print(f"{elapsed:5.1f}s  {resp.status}  served by {body['origin_instance']}")
        except (urllib.error.URLError, TimeoutError) as e:
            failures += 1
            print(f"{elapsed:5.1f}s  FAILED  {e}")
        time.sleep(1)
    print(f"\n{failures} failed requests while one origin server was killed.")
    print("Waiting for the auto scaling group to bring back a second healthy server (up to 8 minutes)...")
    deadline = time.time() + 480
    while time.time() < deadline:
        healthy = healthy_origins(o["OriginTargetGroupArn"])
        if len(healthy) >= config.ORIGIN_INSTANCE_COUNT:
            print(f"Recovered: {len(healthy)} healthy origin servers {healthy}")
            return
        time.sleep(15)
    sys.exit("No replacement became healthy in 8 minutes; check the Origin stack in the EC2 console.")


def regions() -> list[str]:
    found = {config.ORIGIN_REGION, *(e.region for e in config.EDGES)}
    if config.CLIENT_ENABLED:
        found.add(config.CLIENT_REGION)
    return sorted(found)


def cdk(*args: str) -> None:
    print("+ cdk " + " ".join(args))
    subprocess.run(["cdk", *args], cwd=ROOT, check=True)


def wait_until_ready(timeout: int = 900) -> None:
    """CloudFormation finishing does not mean nginx is up: wait for real answers."""
    o = origin_outputs()
    edges = [(e.label, outputs(e.stack_id, e.region)["Url"] + "/") for e in config.EDGES]
    print("\nWaiting for the servers to install nginx and answer through every edge...")
    deadline = time.time() + timeout
    pending = dict(edges)
    origins_ok = False
    while time.time() < deadline:
        if not origins_ok:
            origins_ok = len(healthy_origins(o["OriginTargetGroupArn"])) >= config.ORIGIN_INSTANCE_COUNT
        for label, url in list(pending.items()):
            try:
                with urllib.request.urlopen(url, timeout=10) as resp:
                    if resp.status == 200:
                        print(f"  {label} edge is serving")
                        del pending[label]
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                pass
        if origins_ok and not pending:
            print("  origin servers are healthy\nReady.")
            return
        time.sleep(15)
    sys.exit(f"Not ready after {timeout // 60} minutes: origins healthy={origins_ok}, edges waiting={list(pending)}")


def cmd_deploy(_args) -> None:
    # Bootstrapping needs an administrator, once per region. Later deploys skip
    # regions that are already done (CDK checks), so re-running is harmless.
    account = boto3.client("sts").get_caller_identity()["Account"]
    for region in regions():
        cdk("bootstrap", f"aws://{account}/{region}")
    cdk("deploy", "--all", "--require-approval", "never")
    cmd_urls(_args)
    wait_until_ready()


def cmd_destroy(_args) -> None:
    try:
        names = [v for k, v in origin_outputs().items() if k.endswith("Name")]
    except SystemExit:
        names = []
    cdk("destroy", "--all", "--force")
    # If a secret was only scheduled for deletion (kept 7+ days, blocking its
    # name), delete it for good so the next deploy works. A live secret is left alone.
    sm = boto3.client("secretsmanager", region_name=config.ORIGIN_REGION)
    for name in names:
        try:
            if "DeletedDate" in sm.describe_secret(SecretId=name):
                sm.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)
                print(f"deleted secret {name}")
        except sm.exceptions.ResourceNotFoundException:
            pass
    print("Done. If you changed config.py since deploying (removed an edge, the shield or the client),")
    print("their old stacks are not in the app any more: delete them in the CloudFormation console.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("urls").set_defaults(func=cmd_urls)
    sub.add_parser("bypass-key").set_defaults(func=cmd_bypass_key)
    s = sub.add_parser("purge")
    s.add_argument("--path", help="purge only this path, e.g. /assets/style.css")
    s.set_defaults(func=cmd_purge)
    sub.add_parser("warm").set_defaults(func=cmd_warm)
    s = sub.add_parser("bench")
    s.add_argument("--path", default="/")
    s.add_argument("--runs", type=int, default=20)
    s.add_argument("--local", action="store_true", help="run from this computer instead of the client in Japan")
    s.set_defaults(func=cmd_bench)
    s = sub.add_parser("failover-demo")
    s.add_argument("--seconds", type=int, default=60)
    s.set_defaults(func=cmd_failover_demo)
    sub.add_parser("deploy").set_defaults(func=cmd_deploy)
    sub.add_parser("destroy").set_defaults(func=cmd_destroy)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
