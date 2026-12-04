"""Everything you are likely to change about the CDN lives in this file.

Add an edge: append an EdgeSpec. Turn origin shielding off: SHIELD_ENABLED = False.
"""

from dataclasses import dataclass

ORIGIN_REGION = "us-east-1"

# Origin servers behind the load balancer. Two in two availability zones is
# the minimum that survives one of them dying.
ORIGIN_INSTANCE_COUNT = 2


@dataclass(frozen=True)
class EdgeSpec:
    stack_id: str  # CloudFormation stack name, e.g. "TokyoEdge"
    region: str
    label: str  # shown in the "served by" badge and the X-Served-By header


EDGES = [
    EdgeSpec("WestEdge", "us-west-1", "US West (N. California)"),
    EdgeSpec("TokyoEdge", "ap-northeast-1", "Tokyo"),
]

# Origin shield: one extra cache next to the origin. Edges fetch from it
# instead of the origin, so the origin sees one request per file, not one per edge.
SHIELD_ENABLED = True
SHIELD_LABEL = "Shield (N. Virginia)"

# A small machine in Japan that plays "a user in Japan" for the speed test.
CLIENT_REGION = "ap-northeast-1"

# Pre-caching: every cache node fetches these at boot (and on `cdn_ops.py warm`),
# so the first real visitor gets a cache HIT.
WARM_PATHS = ["/", "/assets/style.css", "/assets/sample-1mb.bin"]

# How long to cache a page when the origin does not say.
FALLBACK_CACHE_TTL = "10m"

# Requests per second one visitor may make to an edge, plus a short burst.
EDGE_RATE_LIMIT_PER_SECOND = 20
EDGE_RATE_LIMIT_BURST = 40

# Secrets Manager names (stored in ORIGIN_REGION, generated at deploy time).
ORIGIN_VERIFY_SECRET = "cdn-demo/origin-verify"  # proves a request came through our CDN
BYPASS_KEY_SECRET = "cdn-demo/cache-bypass-key"  # lets the team force a cache miss
