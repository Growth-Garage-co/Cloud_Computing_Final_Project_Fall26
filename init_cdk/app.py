#!/usr/bin/env python3
"""The CDN: origin (N. Virginia) -> shield -> edges around the world.

Change regions, edges and settings in config.py, not here.
"""

import os

from aws_cdk import App, Environment

import config
from components import CacheNodeStack, ClientStack, OriginStack


def build_app(app: App) -> App:
    def env(region: str) -> Environment:
        # The CDK CLI sets the account from your AWS login; without a login
        # (CI checks) it stays unset and the templates still build.
        return Environment(account=os.getenv("CDK_DEFAULT_ACCOUNT"), region=region)

    origin = OriginStack(app, "Origin", env=env(config.ORIGIN_REGION))

    # Edges send cache misses to the shield if there is one, otherwise to the origin.
    upstream = origin.dns_name
    if config.SHIELD_ENABLED:
        shield = CacheNodeStack(
            app, "Shield", role="shield", label=config.SHIELD_LABEL, upstream_host=origin.dns_name,
            env=env(config.ORIGIN_REGION),
        )
        upstream = shield.public_ip

    for edge in config.EDGES:
        CacheNodeStack(app, edge.stack_id, role="edge", label=edge.label, upstream_host=upstream, env=env(edge.region))

    ClientStack(app, "BenchmarkClient", env=env(config.CLIENT_REGION))
    return app


if __name__ == "__main__":
    build_app(App()).synth()
