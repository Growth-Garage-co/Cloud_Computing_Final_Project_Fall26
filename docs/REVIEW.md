# Code review and what changed

Reviewed: `main` at `88fd9fd` (Initial EC2 setup), the unmerged `anbu-simple-caching` branch, and the
team's to-do list. Everything below was checked by running it, not just reading it: the edge setup
on a real Amazon Linux 2023 image, the templates with the CDK, and the whole CDN locally in Docker.

## Summary

The structure was a good start: CDK in Python, origin and edges as separate stacks, Systems Manager
instead of SSH, nginx caching with stale-if-error. But **on `main` the CDN cannot serve a page**: the
edge's web server fails to start (finding 1). On top of that, the origin was open to anyone, the
cache-bypass idea on the caching branch would let anyone drain the origin, and several to-do items
had no code yet.

All of it is fixed or built now, with 18 automatic tests.

## Findings in the original code

| # | Severity | Finding | What changed |
| --- | --- | --- | --- |
| 1 | **Breaks everything** | The edge boot script deletes nginx's default server block with `sed '/server {/,/}/d'`. That pattern stops at the first `}`, which belongs to a nested `location` block, and leaves broken lines behind. `nginx -t` on Amazon Linux 2023 fails with *"location" directive is not allowed here*, so nginx never starts. (The caching branch removed that line, which happened to fix it.) | Each server now writes a complete `nginx.conf` of its own instead of editing the default one. Tested on the real Amazon Linux image. |
| 2 | High | The origin's security group allows HTTP from the whole internet, so anyone can skip the CDN and hit the origin directly. The CDN gave no protection or saving. | Origin servers accept traffic only from the load balancer, and the origin only serves requests carrying a secret header that only our CDN nodes have. |
| 3 | High | Caching branch: `proxy_cache_bypass $http_secret_header` skips the cache for anyone who sends a header named `Secret-Header` with any value. The name is in the public code, so anyone can force every request through to the origin (to-do item 2d). | Bypass needs `X-Cache-Bypass` set to a random key kept in Secrets Manager. A wrong key is just a normal cached request. |
| 4 | High | The cache key includes the query string, so `/?1`, `/?2`, ... are all separate misses. That is a second way to drain the origin, with no header needed. | The cache key is the path only, and query strings are not passed to the origin. One visitor is also rate limited at each edge (20 requests a second plus a burst). |
| 5 | High | Each edge has the origin's public IP written in at deploy time. If the origin is stopped or replaced, its IP changes and every edge points at nothing. One origin server is also a single point of failure (to-do item 3a). | The origin is now two servers in two zones behind a load balancer, in an auto scaling group that replaces unhealthy servers. Edges point at the load balancer's name, re-checked every 30 seconds, or at the shield's fixed Elastic IP. |
| 6 | Medium | Origin IP is shared through a class variable (`Node.cdn_origin_ip`), so the app only works if stacks are created in a particular order. Its safety net never fires: the variable starts as an empty string, so an edge created before the origin gets `proxy_pass http://;` instead of the intended error. | Stacks pass values explicitly (`app.py`); order mistakes are impossible. |
| 7 | Medium | `CfnOutput(self, "InstancePublicIp")` is inside the loop, so `total_nodes=2` crashes with a duplicate ID. | Gone with the rewrite; the origin count lives in `config.py`. |
| 8 | Low | `if zone:` treats zone index 0 as "no zone chosen", so the first zone can never be picked. | Removed: the origin now spreads across zones automatically, which is what failover needs. |
| 9 | Medium | The only unit test imports a module that does not exist (`init_cdk.components.init_cdn_stack`), so `pytest` errors. CI only ran `cdk synth`, so nobody noticed. | Replaced with real tests; CI runs them, plus the whole CDN in Docker. |
| 10 | Medium | Without AWS credentials (as in CI), the account is unknown and the newer cross-region pieces cannot build. | A placeholder account is used when there are no credentials, only for building templates. |
| 11 | Low | Instances allow the old metadata service (IMDSv1), a common credential-theft path. | IMDSv2 required everywhere. |
| 12 | Low | Security group described as "Allow SSH access" but opens port 80 (SSH was correctly removed). | Descriptions match the rules. |

Two bugs were caught during the build that would only have appeared on AWS, and tests now guard both:
edges in other regions were given permission to read the secrets under an address that never matches
a real secret, and the CDK's own `secret_name` helper produces a broken name across regions.

## The to-do list

| Item | Status | Where |
| --- | --- | --- |
| 1b Test speed for a user in Japan | **Built.** Tokyo edge plus a benchmark machine in Tokyo. | `config.py`, `tools/cdn_ops.py bench` |
| 1c Demo with vs without the CDN | **Built.** One table: origin directly vs Tokyo edge vs West edge, measured from Japan. Laptop version too. | `cdn_ops.py bench`, `local/demo.py` |
| 2a Test cache misses repeatedly | **Built.** Purge everything or one path from a laptop through Systems Manager (no connecting to servers), plus a secret per-request bypass. | `cdn_ops.py purge`, `bypass-key` |
| 2b Show which node served the page | **Built.** Badge on the page ("Served by the Tokyo edge · cache HIT") and `X-Served-By` header. Added on the way out, so the cached copy stays clean. | `components/nginx_conf.py` |
| 2c Pre-caching and origin shielding | **Built.** Every cache node pre-loads key pages at boot and on demand. A shield cache sits next to the origin; on by default, one setting to turn off. | `config.WARM_PATHS`, `SHIELD_ENABLED`, `cdn_ops.py warm` |
| 2d Proxy security and bypass abuse | **Fixed** (findings 2 to 4). Edges also only allow GET and HEAD. Remaining risk: a large distributed attack needs AWS Shield or WAF. | `components/nginx_conf.py` |
| 3a Origin failover | **Built** (finding 5). `failover-demo` kills a server live. | `OriginStack`, `cdn_ops.py failover-demo` |
| 3b IAM roles | **Built.** Deployer, operator and viewer groups; per-server roles with only what each needs; an optional GitHub deploy role. | `AccessStack` |
| 4a Why EC2 instead of S3 | **Written.** | `docs/PRESENTATION.md` |
| 4b Automating deployment | **Built and written.** One-command deploy and destroy, PR checks, opt-in deploy on merge. | `cdn_ops.py`, `.github/workflows/` |

## What was tested, and what was not

Tested here:
- The templates build for all six stacks (`cdk synth`).
- 5 fast checks on the templates: origin reachable only from the load balancer, two origin servers
  replaced on failed health checks, edges allowed to read their secrets, IMDSv2 everywhere, edges
  pointing at the load balancer when the shield is off.
- 13 checks on the whole CDN running locally in Amazon Linux 2023 containers, from the real boot
  scripts: pre-cached pages HIT for the first visitor, the badge, query strings cannot force misses,
  bypass needs the key, shield and origin refuse outsiders, `/api/now` never cached, only GET/HEAD
  allowed, purging one path and purging everything, the shield fetching once for two edges, rate
  limiting, one origin dying, and cached pages surviving a full origin outage.
- The demo page at phone and computer width.

Not tested, because there was no AWS account to deploy to: anything AWS runs itself, meaning the load
balancer and auto scaling (the local stand-in is two containers behind one name), Elastic IP timing,
IAM permissions as AWS evaluates them, real Japan-to-Virginia latency, and the GitHub deploy workflow.
The first real deploy should be followed by `cdn_ops.py bench` and `failover-demo` to confirm them.

## Known limits (good presentation answers)

- No HTTPS and no "nearest edge" DNS routing: both need a domain name. Route 53 latency-based
  routing is the next step.
- Edge to origin traffic is plain HTTP over the internet, protected by the secret header but not
  encrypted.
- The shield has no backup of its own; turn shielding off if that matters more than origin load.
- About $3 a day while deployed. Run `cdn_ops.py destroy` after each demo.
