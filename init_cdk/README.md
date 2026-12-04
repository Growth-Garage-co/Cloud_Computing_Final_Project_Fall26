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

AWS services used: EC2, VPC, Elastic Load Balancing, EC2 Auto Scaling, Secrets Manager, Systems
Manager, IAM, CloudFormation (through CDK).

Change regions, edges or settings in [`config.py`](config.py).

---

## 1. Deploy it to AWS

Use a separate AWS account just for this class if you can: the deploy tools can change anything in
it. You need an administrator login for the first deploy, the [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)
signed in (`aws configure` or `aws sso login`), Node.js, the CDK CLI (`npm install -g aws-cdk`) and
Python 3.10 or newer.

```bash
cd init_cdk
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
```

```bash
python tools/cdn_ops.py deploy
```

This prepares every region for CDK the first time ("bootstrap"), then creates everything and prints
every address. It takes about 15 minutes. Give the servers about 3 more minutes to install nginx and
pre-load their caches.

**Cost:** roughly $3 a day while it is running (six small servers, a load balancer, public IP
addresses). Shut it down when you are not demoing (step 3).

## 2. Demo it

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

## 3. Shut it down

```bash
python tools/cdn_ops.py destroy
```

Deletes every stack and makes sure the two secrets are gone for good, so the next deploy can reuse
their names.

Run `destroy` **before** removing an edge, the shield or the client from `config.py`. Otherwise their
old stacks are no longer part of the app, keep running, and keep costing money. Afterwards, check
CloudFormation in N. Virginia, N. California and Tokyo for anything left over.

## Tests

```bash
python -m pytest     # a few seconds; also runs on every pull request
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
tests/                    automatic checks
```
