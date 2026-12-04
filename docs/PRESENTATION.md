# Presentation notes

## The pitch in one line

We built our own CDN from EC2 servers: edges in California and Tokyo cache an origin in Virginia,
with a shield in front of the origin, automatic failover, and one-command deployment.

## Demo running order (about 6 minutes)

1. **Architecture slide** (diagram in `init_cdk/README.md`).
2. **The page.** Open the Tokyo edge address. Point at "Served by the Tokyo edge · cache HIT", then
   open the West edge: same page, different badge.
3. **Speed from Japan.** `python tools/cdn_ops.py bench --path /assets/sample-1mb.bin`. The table
   compares the origin directly (no CDN), the Tokyo edge and the West edge, measured from a server
   in Tokyo. Run it once before class to know the numbers; expect the Tokyo edge to be many times
   faster on first byte, because a round trip from Tokyo to Virginia takes about 150 ms.
4. **Cache misses on demand.** `python tools/cdn_ops.py purge --path /`, refresh: the badge says MISS.
   Refresh again: HIT. Then `warm` to show pre-caching.
5. **Origin shield.** Purge, then load the page from the West edge and then the Tokyo edge. Headers
   show `X-Shield-Cache: MISS` then `HIT`: the origin was asked once for two edges.
6. **Failover.** `python tools/cdn_ops.py failover-demo` terminates one origin server while requests
   keep succeeding, served by the other. The auto scaling group starts a replacement.
7. **Security.** `curl -I http://ORIGIN-ADDRESS/` returns 403: nobody can skip the CDN.
   `curl -I "http://EDGE/?x=123"` still returns HIT: junk query strings cannot force misses.

## Why EC2 and not S3?

- **S3 stores files; it cannot run logic.** A CDN's interesting parts are behaviour: deciding what to
  cache and for how long, serving stale copies when the origin is down, rate limiting, choosing an
  upstream, stamping which node answered. Those need a server we control, so nginx on EC2.
- **The managed answer would hide the project.** S3 plus CloudFront is how you would ship this at a
  company. Using it would mean configuring Amazon's CDN instead of building one, which is the point
  of the assignment.
- **The origin is dynamic.** `/api/now` is generated per request and must never be cached. An S3
  bucket can only serve fixed files.
- **Honest trade-off:** S3 would be cheaper and more durable for plain files. If the origin only held
  static files, S3 behind our edges would be a reasonable origin; we kept EC2 so the origin can run
  code and so failover can be demonstrated with a load balancer.

## How deployment is automated

- **Infrastructure as code.** Every server, network, permission and secret is defined in Python with
  AWS CDK, which produces CloudFormation templates. Nothing is clicked together in the console.
- **One command each way.** `cdn_ops.py deploy` prepares every region and deploys six stacks across
  three regions; `cdn_ops.py destroy` removes it all.
- **Servers configure themselves.** Each server's boot script installs nginx, fetches its secrets
  from Secrets Manager and writes its own configuration. No SSH; port 22 is never opened. The team
  manages servers through Systems Manager.
- **Checked on every pull request.** GitHub Actions builds the templates and runs the checks.
- **Next step:** deploy automatically on every merge, with GitHub signing in to AWS through a
  short-lived role (OpenID Connect) so no AWS keys are stored in GitHub.

## IAM: do we need roles for who can deploy or modify the stack?

- **For the servers, yes, and we have them.** Each server has its own role with exactly two
  permissions: be managed by Systems Manager (so nobody needs SSH), and read the one or two secrets
  it needs. Nothing else.
- **For people, not for a class project.** CDK deploys through roles it creates when a region is
  set up, and anyone allowed to use those can change everything, so a separate "deployer" role adds
  little. A real team would use a dedicated AWS account, give deployers access to the CDK roles
  only, and give everyone else read-only access.

## Questions we expect

- **How does a user reach the nearest edge?** In this project they use that edge's address. A real
  CDN uses DNS that answers differently by location (Route 53 latency-based routing). That needs a
  domain name, so we left it as the next step.
- **HTTPS?** Not yet: certificates need a domain name too. Traffic between edges and origin should
  also be encrypted in a production system.
- **What if the shield dies?** Edges keep serving what they have cached (stale-if-error) but new
  content fails until it is back. A production design would give the shield its own failover, or
  turn shielding off (`SHIELD_ENABLED = False`) so edges go straight to the load balancer.
- **What stops someone flooding us?** A per-visitor rate limit at each edge, query strings ignored
  for caching, and a secret needed to bypass the cache. A determined distributed attack would need
  AWS Shield or WAF in front of the load balancer.
