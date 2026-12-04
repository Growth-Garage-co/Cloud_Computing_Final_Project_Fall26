#!/usr/bin/env python3
"""The CDN: origin (N. Virginia) -> optional shield -> edges around the world.

Change regions, edges and settings in config.py, not here.
"""

import os

from aws_cdk import App, Environment, Tags

import config
from components import AccessStack, CacheNodeStack, ClientStack, OriginStack


def build_app(app: App) -> App:
    # The CDK CLI sets this from your AWS credentials. Without credentials (CI
    # checks, local tests) a placeholder lets the templates build; a real
    # deploy always has credentials, so the placeholder never reaches AWS.
    account = os.getenv("CDK_DEFAULT_ACCOUNT") or "000000000000"

    def env(region: str) -> Environment:
        return Environment(account=account, region=region)

    Tags.of(app).add("CdnProject", config.PROJECT_TAG)

    origin = OriginStack(
        app,
        "Origin",
        project_tag=config.PROJECT_TAG,
        instance_count=config.ORIGIN_INSTANCE_COUNT,
        env=env(config.ORIGIN_REGION),
    )
    secrets = dict(
        secret_region=config.ORIGIN_REGION,
        origin_verify_secret=origin.origin_verify_secret,
        origin_verify_secret_name=origin.origin_verify_secret_name,
        bypass_key_secret=origin.bypass_key_secret,
        bypass_key_secret_name=origin.bypass_key_secret_name,
    )
    cache_settings = dict(
        warm_paths=config.WARM_PATHS,
        fallback_ttl=config.FALLBACK_CACHE_TTL,
        rate_limit_per_second=config.EDGE_RATE_LIMIT_PER_SECOND,
        rate_limit_burst=config.EDGE_RATE_LIMIT_BURST,
    )

    # Where edges send cache misses: the shield if enabled, otherwise the origin.
    upstream_host, upstream_is_hostname = origin.origin_dns, True
    if config.SHIELD_ENABLED:
        shield = CacheNodeStack(
            app,
            "Shield",
            role="shield",
            label=config.SHIELD_LABEL,
            upstream_host=origin.origin_dns,
            upstream_is_hostname=True,
            env=env(config.ORIGIN_REGION),
            **secrets,
            **cache_settings,
        )
        upstream_host, upstream_is_hostname = shield.public_ip, False

    for edge in config.EDGES:
        CacheNodeStack(
            app,
            edge.stack_id,
            role="edge",
            label=edge.label,
            upstream_host=upstream_host,
            upstream_is_hostname=upstream_is_hostname,
            env=env(edge.region),
            **secrets,
            **cache_settings,
        )

    if config.CLIENT_ENABLED:
        ClientStack(
            app,
            "BenchmarkClient",
            secret_region=config.ORIGIN_REGION,
            origin_verify_secret=origin.origin_verify_secret,
            env=env(config.CLIENT_REGION),
        )

    AccessStack(
        app,
        "Access",
        project_tag=config.PROJECT_TAG,
        regions=sorted({config.ORIGIN_REGION, config.CLIENT_REGION, *(e.region for e in config.EDGES)}),
        github_repo=app.node.try_get_context("github_repo") or config.GITHUB_REPO,
        github_oidc_provider_arn=config.GITHUB_OIDC_PROVIDER_ARN,
        env=env(config.ORIGIN_REGION),
    )
    return app


if __name__ == "__main__":
    build_app(App()).synth()
