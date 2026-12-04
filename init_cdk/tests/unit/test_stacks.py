"""Promises about the AWS setup that can be checked without deploying."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from aws_cdk import App
from aws_cdk.assertions import Match, Template

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from app import build_app  # noqa: E402


@pytest.fixture(scope="module")
def assembly():
    return build_app(App()).synth()


def template(assembly, stack: str) -> dict:
    return assembly.get_stack_by_name(stack).template


def user_data_text(tpl: dict) -> str:
    return json.dumps([r["Properties"].get("UserData") for r in tpl["Resources"].values() if r["Type"] == "AWS::EC2::Instance"])


def test_origin_servers_only_accept_traffic_from_the_load_balancer(assembly):
    tpl = template(assembly, "Origin")
    origin_sg = next(k for k, r in tpl["Resources"].items() if r["Type"] == "AWS::EC2::SecurityGroup" and k.startswith("OriginSg"))
    rules = [
        r["Properties"]
        for r in tpl["Resources"].values()
        if r["Type"] == "AWS::EC2::SecurityGroupIngress" and r["Properties"]["GroupId"] == {"Fn::GetAtt": [origin_sg, "GroupId"]}
    ]
    assert rules and all("SourceSecurityGroupId" in r for r in rules)
    assert "SecurityGroupIngress" not in tpl["Resources"][origin_sg]["Properties"]  # nothing open to the internet


def test_two_origin_servers_replaced_when_the_load_balancer_marks_them_unhealthy(assembly):
    t = Template.from_json(template(assembly, "Origin"))
    t.has_resource_properties(
        "AWS::AutoScaling::AutoScalingGroup",
        {"MinSize": str(config.ORIGIN_INSTANCE_COUNT), "HealthCheckType": "ELB", "VPCZoneIdentifier": Match.any_value()},
    )
    asg = t.find_resources("AWS::AutoScaling::AutoScalingGroup")
    assert len(next(iter(asg.values()))["Properties"]["VPCZoneIdentifier"]) == 2  # two availability zones


def test_edges_in_other_regions_can_read_the_secrets(assembly):
    # Secret ARNs end in a random suffix; a policy for the bare name is denied at boot.
    tpl = template(assembly, "TokyoEdge")
    resources = json.dumps([r for r in tpl["Resources"].values() if r["Type"] == "AWS::IAM::Policy"])
    assert "secret:cdn-demo/origin-verify-??????" in resources
    assert "secret:cdn-demo/cache-bypass-key-??????" in resources
    boot = user_data_text(tpl)
    assert 'get_secret \\"us-east-1\\" \\"cdn-demo/origin-verify\\"' in boot


def test_every_server_requires_imdsv2(assembly):
    for stack in ["Origin", "Shield", "BenchmarkClient", *(e.stack_id for e in config.EDGES)]:
        text = json.dumps(template(assembly, stack))
        assert text.count('"HttpTokens": "required"') >= 1, stack


def test_github_can_deploy_from_main_with_old_and_new_token_formats():
    tpl = build_app(App(context={"github_repo": "acme/cdn"})).synth().get_stack_by_name("Access").template
    trust = json.dumps([r["Properties"]["AssumeRolePolicyDocument"] for r in tpl["Resources"].values() if r["Type"] == "AWS::IAM::Role"])
    assert "repo:acme/cdn:ref:refs/heads/main" in trust
    assert "repo:acme@*/cdn@*:ref:refs/heads/main" in trust  # repos created after 15 July 2026


def test_edges_go_to_the_load_balancer_when_the_shield_is_off(monkeypatch):
    monkeypatch.setattr(config, "SHIELD_ENABLED", False)
    tpl = build_app(App()).synth().get_stack_by_name("WestEdge").template
    boot = user_data_text(tpl)
    assert "resolve;" in boot and "OriginAlb" in boot
