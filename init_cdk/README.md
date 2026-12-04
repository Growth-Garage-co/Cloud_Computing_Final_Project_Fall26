# CDN on EC2

A small content delivery network built from EC2 servers. Edge servers around the world keep copies
of the origin's pages, so visitors get them from somewhere close.

```
 visitor in Japan ──> Tokyo edge ─┐
                                  ├──> shield ──> load balancer ──> origin server A (zone a)
 visitor in the US ──> West edge ─┘   (N. Virginia)                 origin server B (zone b)
```

| Piece | Where | What it does |
| --- | --- | --- |
| Origin | N. Virginia | Two nginx servers in two zones behind a load balancer. Dead ones are replaced automatically. Only answers requests from our CDN. |
| Shield | N. Virginia | A cache next to the origin. Edges ask it first, so the origin sees each file once, not once per edge. |
| Edges | N. California, Tokyo | Caches that visitors talk to. Each page says which edge served it and whether it was a cache HIT. |
| Benchmark client | Tokyo | A small machine that plays "a user in Japan" for the speed demo. |
| Access | global | Team permission groups, and an optional role for GitHub to deploy. |

AWS services used: EC2, VPC, Elastic Load Balancing, EC2 Auto Scaling, Secrets Manager, Systems
Manager, IAM, CloudFormation (through CDK).

Change regions, edges or settings in [`config.py`](config.py).

---

## 1. Try it on your laptop (no AWS account, about 5 minutes)

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/) (open it so it is running)
and Python 3.10 or newer.

```bash
cd init_cdk
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
python local/demo.py
```

What you should see: a table where "With the CDN" answers in about 1 ms and "Without the CDN" takes
100 ms or more (the local origin pretends to be far away), then your browser opens the Tokyo edge
page with a blue "Served by the Tokyo edge · cache HIT" line.

This runs the exact boot scripts the AWS servers run, on the same operating system (Amazon Linux
2023), in five containers: two origin servers, the shield and two edges. Stop it with
`python local/demo.py stop`.

## 2. Deploy it to AWS

Use a separate AWS account just for this class if you can: the deploy tools can change anything in
it. You need an administrator login for the first deploy, the [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)
signed in (`aws configure` or `aws sso login`), Node.js, and the CDK CLI (`npm install -g aws-cdk`).

```bash
python tools/cdn_ops.py deploy
```

This prepares every region for CDK the first time ("bootstrap"), then creates everything, then waits
until every edge is really serving pages. It takes about 15 minutes and finishes with "Ready." and
every address.

**Cost:** roughly $3 a day while it is running (six small servers, a load balancer, public IP
addresses). Shut it down when you are not demoing (step 4).

## 3. Demo it

| Command | Shows |
| --- | --- |
| `python tools/cdn_ops.py urls` | Every node's address. Open an edge address in a browser. |
| `python tools/cdn_ops.py bench` | Speed from the machine in Japan: origin directly vs the Tokyo edge vs the West edge. |
| `python tools/cdn_ops.py bench --path /assets/sample-1mb.bin` | Same, with a 1 MB file, where distance hurts most. |
| `python tools/cdn_ops.py purge` | Empties every cache, so the next visit is a MISS. `--path /` drops one page. |
| `python tools/cdn_ops.py warm` | Pre-loads the important pages (pre-caching) so the next visit is a HIT. |
| `python tools/cdn_ops.py failover-demo` | Kills one origin server and shows requests keep working. |

Force a single cache miss by hand (the key is a secret, so strangers cannot do this):

```bash
curl -sI -H "X-Cache-Bypass: $(python tools/cdn_ops.py bypass-key)" http://EDGE-ADDRESS/
```

Response headers to point at: `X-Cache-Status` (edge HIT/MISS), `X-Served-By` (which edge),
`X-Shield-Cache` (shield HIT/MISS), `X-Origin-Instance` (which origin server made this copy).

## 4. Shut it down

```bash
python tools/cdn_ops.py destroy
```

Deletes every stack and makes sure the two secrets are gone for good, so the next deploy can reuse
their names. If it fails on the Access stack, remove teammates from the `CdnDeployers`,
`CdnOperators` and `CdnViewers` groups first.

Run `destroy` **before** removing an edge, the shield or the client from `config.py`. Otherwise their
old stacks are no longer part of the app, keep running, and keep costing money. Afterwards, check
CloudFormation in N. Virginia, N. California and Tokyo for anything left over.

## Team access

After the first deploy, an account admin adds each teammate's IAM user to one group:

- `CdnDeployers`: can deploy and change the stack, through the roles CDK created in our three
  regions. Those roles can change anything there, so treat deployers as account admins.
- `CdnOperators`: can run the demo commands (purge, warm, bench, failover demo). Those commands run
  as root on our servers, so operators are effectively admins of the CDN servers.
- `CdnViewers`: can look, not touch.

## Automatic deploys from GitHub

Every pull request is checked automatically (templates build, fast checks, the whole CDN in Docker).
Deploying on every merge to `main` is ready but off. To turn it on:

1. Set `GITHUB_REPO = "OWNER/REPO"` in `config.py` and run `python tools/cdn_ops.py deploy` once from
   a laptop. (If the AWS account already has a GitHub login provider, also set
   `GITHUB_OIDC_PROVIDER_ARN`.)
2. Copy the `GitHubDeployRoleArn` it prints into a repository variable named `AWS_DEPLOY_ROLE_ARN`
   (Settings > Secrets and variables > Actions > Variables).

GitHub then signs in with a short-lived token. No AWS keys are stored in GitHub.

## Tests

```bash
python -m pytest -m "not docker"   # seconds: checks on the AWS templates
python -m pytest -m docker         # about a minute: the whole CDN in Docker
```

## Files

```
config.py                 regions, edges, settings
app.py                    wires the stacks together
components/stacks.py      the AWS resources
components/nginx_conf.py  nginx settings for origin, shield and edges
components/boot.py        what each server runs when it starts
components/site.py        the demo website
tools/cdn_ops.py          deploy, purge, warm, bench, failover demo, destroy
tools/benchmark.py        the speed test (runs anywhere, Python standard library only)
local/                    the Docker version for laptops and CI
tests/                    automatic checks
```
