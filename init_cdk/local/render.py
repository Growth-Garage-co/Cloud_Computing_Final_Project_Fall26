#!/usr/bin/env python3
"""Turn the synthesized CloudFormation boot scripts into local test scripts.

Synthesizes the real CDK app, pulls each server's user data out of the
templates, and swaps the deploy-time values (secret ARNs, load balancer DNS
name, shield IP) for local ones. The scripts themselves are not changed.

  python local/render.py && docker compose -f local/docker-compose.yml up --build
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

SHIELD_IP = "172.30.0.20"  # fixed address in docker-compose.yml, like the Elastic IP on AWS
LOCAL_VALUES = [
    # (substring of the CloudFormation reference, local value). First match wins.
    ("OriginAlb", "origin"),  # compose service name; resolves to every origin replica
    ("Eip", SHIELD_IP),
    ('"AWS::Region"', "us-east-1"),
    ('"AWS::Partition"', "aws"),
]

# Which servers to run locally, by stack name.
NODES = {"Origin": "origin", "Shield": "shield", "WestEdge": "edge-west", "TokyoEdge": "edge-tokyo"}


def resolve(part) -> str:
    if isinstance(part, str):
        return part
    text = json.dumps(part)
    for needle, value in LOCAL_VALUES:
        if needle in text:
            return value
    raise ValueError(f"No local value for CloudFormation reference {text}")


def user_data_of(template: dict) -> dict:
    found = None
    for resource in template["Resources"].values():
        props = resource.get("Properties", {})
        ud = props.get("UserData") or props.get("LaunchTemplateData", {}).get("UserData")
        if ud:
            if found is not None:
                raise ValueError("more than one server in a stack")
            found = ud
    if found is None:
        raise ValueError("no server in stack")
    return found


def render(out_dir: Path = HERE / "build") -> dict[str, Path]:
    from aws_cdk import App

    from app import build_app

    with tempfile.TemporaryDirectory() as tmp:
        assembly = build_app(App(outdir=tmp)).synth()
        out_dir.mkdir(parents=True, exist_ok=True)
        written = {}
        for stack, service in NODES.items():
            template = assembly.get_stack_by_name(stack).template
            joined = user_data_of(template)["Fn::Base64"]
            if isinstance(joined, str):
                script = joined
            else:
                separator, parts = joined["Fn::Join"]
                script = separator.join(resolve(p) for p in parts)
            path = out_dir / f"{service}.sh"
            path.write_text(script)
            written[service] = path
    return written


if __name__ == "__main__":
    for service, path in render().items():
        print(f"{service:12} {path}")
