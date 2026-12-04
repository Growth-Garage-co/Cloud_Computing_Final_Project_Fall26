#!/usr/bin/env python3
"""Run the CDN. From the init_cdk folder, with AWS credentials configured:

  python tools/cdn_ops.py deploy            # set up every region, deploy everything
  python tools/cdn_ops.py urls              # every node's address
  python tools/cdn_ops.py purge             # empty every cache (--path / for one page)
  python tools/cdn_ops.py warm              # pre-cache config.WARM_PATHS
  python tools/cdn_ops.py bench             # speed test from the machine in Japan
  python tools/cdn_ops.py failover-demo     # kill one origin server, watch traffic continue
  python tools/cdn_ops.py bypass-key        # key for forcing one cache miss by hand
  python tools/cdn_ops.py destroy           # delete everything (stops the bill)
"""

import argparse
import json
import shlex
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from components.nginx_conf import CACHE_DIR, cache_file_path  # noqa: E402


def outputs(stack, region):
    desc = boto3.client("cloudformation", region_name=region).describe_stacks(StackName=stack)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in desc.get("Outputs", [])}


def origin():
    return outputs("Origin", config.ORIGIN_REGION)


def cache_nodes():
    """(stack, region) of every cache node, shield first."""
    nodes = [("Shield", config.ORIGIN_REGION)] if config.SHIELD_ENABLED else []
    return nodes + [(e.stack_id, e.region) for e in config.EDGES]


def secret(name):
    return boto3.client("secretsmanager", region_name=config.ORIGIN_REGION).get_secret_value(SecretId=name)["SecretString"]


def run_on(stack, region, commands):
    """Run shell commands on a node through Systems Manager; returns (ok, output)."""
    ssm = boto3.client("ssm", region_name=region)
    instance = outputs(stack, region)["InstanceId"]
    command_id = ssm.send_command(
        InstanceIds=[instance], DocumentName="AWS-RunShellScript", Parameters={"commands": commands}
    )["Command"]["CommandId"]
    while True:
        time.sleep(2)
        try:
            result = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance)
        except ssm.exceptions.InvocationDoesNotExist:
            continue
        if result["Status"] not in ("Pending", "InProgress", "Delayed"):
            return result["Status"] == "Success", (result["StandardOutputContent"] + result["StandardErrorContent"]).strip()


def run_everywhere(commands):
    all_ok = True
    for stack, region in cache_nodes():
        ok, out = run_on(stack, region, commands)
        print(f"== {stack}: {'ok' if ok else 'FAILED'}\n{out}")
        all_ok &= ok
    if not all_ok:
        sys.exit(1)


def cmd_urls(_):
    print(f"{'Origin (needs secret header)':30} {origin()['OriginUrl']}")
    for stack, region in cache_nodes():
        print(f"{stack:30} {outputs(stack, region)['Url']}")


def cmd_bypass_key(_):
    print(secret(origin()["CacheBypassKeyName"]))


def cmd_purge(args):
    if args.path:
        run_everywhere([f"rm -fv {shlex.quote(cache_file_path(args.path))}"])
    else:
        run_everywhere([f"find {CACHE_DIR} -type f -delete && echo emptied"])


def cmd_warm(_):
    run_everywhere(["/usr/local/bin/cdn-warm"])


def cmd_bench(args):
    if not args.path.startswith("/") or args.path.startswith("//"):
        sys.exit("--path must start with a single /")
    o = origin()
    targets = [("Origin (no CDN)", o["OriginUrl"] + args.path)]
    targets += [(f"{e.label} edge", outputs(e.stack_id, e.region)["Url"] + args.path) for e in config.EDGES]
    argv = []
    for name, url in targets:
        argv += ["--target", f"{name}={url}"]
    script = " ".join(shlex.quote(a) for a in argv)
    # The client fetches the origin secret itself, so it never shows up in command history.
    commands = [
        "set -e",
        "F=$(mktemp)",
        "trap 'rm -f \"$F\"' EXIT",
        f"aws secretsmanager get-secret-value --region {config.ORIGIN_REGION} "
        f"--secret-id {o['OriginVerifySecretName']} --query SecretString --output text > \"$F\"",
        f"python3 /opt/cdn/benchmark.py {script} --header-file \"Origin (no CDN)=X-Origin-Verify:$F\" --runs {args.runs}",
    ]
    print(f"{args.runs} visits per target from {config.CLIENT_REGION}, path {args.path}\n")
    ok, out = run_on("BenchmarkClient", config.CLIENT_REGION, commands)
    print(out)
    if not ok:
        sys.exit(1)


def cmd_failover_demo(args):
    o = origin()
    key = secret(o["OriginVerifySecretName"])
    health = boto3.client("elbv2", region_name=config.ORIGIN_REGION).describe_target_health(
        TargetGroupArn=o["OriginTargetGroupArn"]
    )["TargetHealthDescriptions"]
    healthy = [t["Target"]["Id"] for t in health if t["TargetHealth"]["State"] == "healthy"]
    if len(healthy) < 2:
        sys.exit(f"Need 2 healthy origin servers first, found {len(healthy)}. Try again in a few minutes.")
    victim = healthy[0]
    url = o["OriginUrl"] + "/api/now"
    print(f"Asking {url} every second; terminating {victim} after 5 seconds.\n")
    start = time.time()
    while time.time() - start < args.seconds:
        t = time.time() - start
        if victim and t > 5:
            boto3.client("ec2", region_name=config.ORIGIN_REGION).terminate_instances(InstanceIds=[victim])
            print(f"{t:5.1f}s  >>> terminated {victim}")
            victim = None
        try:
            req = urllib.request.Request(url, headers={"X-Origin-Verify": key})
            with urllib.request.urlopen(req, timeout=5) as resp:
                print(f"{t:5.1f}s  ok, served by {json.loads(resp.read())['origin_instance']}")
        except Exception as e:  # show any failure and keep going
            print(f"{t:5.1f}s  FAILED  {e}")
        time.sleep(1)
    print("\nThe auto scaling group starts a replacement server within a few minutes.")


def cdk(*args):
    subprocess.run(["cdk", *args], cwd=ROOT, check=True)


def cmd_deploy(_):
    account = boto3.client("sts").get_caller_identity()["Account"]
    for region in sorted({config.ORIGIN_REGION, config.CLIENT_REGION, *(e.region for e in config.EDGES)}):
        cdk("bootstrap", f"aws://{account}/{region}")  # one-time setup per region; quick if already done
    cdk("deploy", "--all", "--require-approval", "never")
    cmd_urls(_)
    print("\nGive the servers about 3 minutes to install nginx and pre-load their caches.")


def cmd_destroy(_):
    o = origin()
    names = [o["OriginVerifySecretName"], o["CacheBypassKeyName"]]
    cdk("destroy", "--all", "--force")
    # Deleted secrets can linger for 7 days and block their names; remove them for good.
    sm = boto3.client("secretsmanager", region_name=config.ORIGIN_REGION)
    for name in names:
        try:
            sm.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)
        except sm.exceptions.ResourceNotFoundException:
            pass


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    for name, func in [("urls", cmd_urls), ("bypass-key", cmd_bypass_key), ("warm", cmd_warm),
                       ("deploy", cmd_deploy), ("destroy", cmd_destroy)]:
        sub.add_parser(name).set_defaults(func=func)
    s = sub.add_parser("purge")
    s.add_argument("--path", help="only this page, e.g. /assets/style.css")
    s.set_defaults(func=cmd_purge)
    s = sub.add_parser("bench")
    s.add_argument("--path", default="/")
    s.add_argument("--runs", type=int, default=20)
    s.set_defaults(func=cmd_bench)
    s = sub.add_parser("failover-demo")
    s.add_argument("--seconds", type=int, default=60)
    s.set_defaults(func=cmd_failover_demo)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
