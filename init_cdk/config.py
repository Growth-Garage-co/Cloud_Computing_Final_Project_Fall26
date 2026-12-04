"""Everything you are likely to change about the CDN lives in this file.

Add an edge: append an EdgeSpec. Turn origin shielding off: SHIELD_ENABLED = False.
"""

from dataclasses import dataclass

# Every resource gets this tag. Operator permissions and the ops tool find
# instances by it, so keep it stable once deployed.
PROJECT_TAG = "cdn-demo"

ORIGIN_REGION = "us-east-1"

# Origin servers behind the load balancer. Two instances in two availability
# zones is the minimum that survives one of them dying.
ORIGIN_INSTANCE_COUNT = 2


@dataclass(frozen=True)
class EdgeSpec:
    stack_id: str  # CloudFormation stack name, e.g. "TokyoEdge"
    region: str
    label: str  # shown to users in the "served by" badge and X-Served-By header


EDGES = [
    EdgeSpec("WestEdge", "us-west-1", "US West (N. California)"),
    EdgeSpec("TokyoEdge", "ap-northeast-1", "Tokyo"),
]

# Origin shield: one extra cache next to the origin. Every edge fetches from it
# instead of the origin, so the origin sees one request per object, not one per edge.
SHIELD_ENABLED = True
SHIELD_LABEL = "Shield (N. Virginia)"

# A small machine in Japan that plays "a user in Japan" for the speed demo.
CLIENT_ENABLED = True
CLIENT_REGION = "ap-northeast-1"

# Pre-caching: these paths are fetched by every cache node at boot (and on
# demand with `python tools/cdn_ops.py warm`) so the first real visitor gets a HIT.
WARM_PATHS = ["/", "/assets/style.css", "/assets/sample-1mb.bin"]

# Cache settings used when the origin does not send its own Cache-Control.
FALLBACK_CACHE_TTL = "10m"

# GitHub repo ("owner/name") allowed to deploy from its main branch. None = no GitHub deploys.
# Kept here (not only on the command line) so a later deploy does not delete the role.
GITHUB_REPO = None
# If the AWS account already has a GitHub OIDC provider, put its ARN here.
GITHUB_OIDC_PROVIDER_ARN = None

# Requests per second allowed per visitor IP at an edge (with a short burst on top).
# Stops one client from forcing endless origin fetches.
EDGE_RATE_LIMIT_PER_SECOND = 20
EDGE_RATE_LIMIT_BURST = 40
