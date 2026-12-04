"""What each server runs when it first starts (EC2 user data, plain bash)."""

from aws_cdk import aws_ec2 as ec2

import config

from . import nginx_conf, site

# Shared start of every boot script: log everything, and helpers.
_PRELUDE = f"""set -euo pipefail
exec > >(tee -a /var/log/cdn-boot.log) 2>&1

retry() {{  # run a command up to 10 times, 6s apart
  for n in 1 2 3 4 5 6 7 8 9 10; do "$@" && return 0; sleep 6; done
  return 1
}}

imds() {{  # read instance metadata (IMDSv2)
  local token
  token=$(curl -sf -X PUT http://169.254.169.254/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 60")
  curl -sf -H "X-aws-ec2-metadata-token: $token" "http://169.254.169.254/latest/meta-data/$1"
}}

secret() {{  # read a secret from Secrets Manager
  aws secretsmanager get-secret-value --region {config.ORIGIN_REGION} --secret-id "$1" --query SecretString --output text
}}

retry dnf install -y nginx
"""

# Pre-caching: request each path in /etc/cdn/warm-paths.txt through this node.
# With --wait it keeps trying for up to 10 minutes (used at boot).
WARM_SCRIPT = r"""#!/bin/bash
attempts=1; [ "${1:-}" = "--wait" ] && attempts=60
# The shield only answers our own nodes, so send the secret header.
key=$(cat /etc/cdn/origin-verify)
for ((i = 1; i <= attempts; i++)); do
  failed=0
  while read -r path; do
    code=$(curl -s -o /dev/null -m 20 -w '%{http_code}' -H "X-Origin-Verify: $key" "http://127.0.0.1$path")
    echo "warm $path -> $code"
    [ "$code" = "200" ] || failed=1
  done < /etc/cdn/warm-paths.txt
  [ "$failed" = 0 ] && { echo "warm complete"; exit 0; }
  sleep 10
done
exit 1
"""


def write_file(path: str, content: str) -> str:
    """A bash command that writes `content` to `path` exactly as is."""
    assert "END_OF_FILE" not in content
    return f"cat > {path} <<'END_OF_FILE'\n{content}\nEND_OF_FILE"


def origin_user_data() -> ec2.UserData:
    ud = ec2.UserData.for_linux()
    ud.add_commands(
        _PRELUDE,
        "INSTANCE_ID=$(imds instance-id)",
        "AZ=$(imds placement/availability-zone)",
        f"ORIGIN_VERIFY=$(retry secret {config.ORIGIN_VERIFY_SECRET})",
        write_file("/etc/nginx/nginx.conf", nginx_conf.ORIGIN_CONF),
        "mkdir -p /usr/share/nginx/html/assets",
        write_file("/usr/share/nginx/html/index.html", site.INDEX_HTML),
        write_file("/usr/share/nginx/html/assets/style.css", site.STYLE_CSS),
        # A 1 MB file, where the distance to the server shows most.
        "head -c 1048576 /dev/zero | tr '\\0' x > /usr/share/nginx/html/assets/sample-1mb.bin",
        'sed -i "s|__ORIGIN_VERIFY__|$ORIGIN_VERIFY|; s|__INSTANCE_ID__|$INSTANCE_ID|g" /etc/nginx/nginx.conf',
        'sed -i "s|__INSTANCE_ID__|$INSTANCE_ID|; s|__AZ__|$AZ|" /usr/share/nginx/html/index.html',
        "chmod 600 /etc/nginx/nginx.conf",
        "systemctl enable --now nginx",
    )
    return ud


def cache_node_user_data(role: str, label: str, upstream_host: str) -> ec2.UserData:
    ud = ec2.UserData.for_linux()
    ud.add_commands(
        _PRELUDE,
        f"ORIGIN_VERIFY=$(retry secret {config.ORIGIN_VERIFY_SECRET})",
        f"BYPASS_KEY=$(retry secret {config.BYPASS_KEY_SECRET})",
        write_file("/etc/nginx/nginx.conf", nginx_conf.cache_node_conf(role, label, upstream_host)),
        'sed -i "s|__ORIGIN_VERIFY__|$ORIGIN_VERIFY|g; s|__BYPASS_KEY__|$BYPASS_KEY|" /etc/nginx/nginx.conf',
        "chmod 600 /etc/nginx/nginx.conf",
        f"mkdir -p {nginx_conf.CACHE_DIR} /etc/cdn && chown nginx:nginx {nginx_conf.CACHE_DIR}",
        '(umask 077; echo "$ORIGIN_VERIFY" > /etc/cdn/origin-verify)',
        write_file("/etc/cdn/warm-paths.txt", "\n".join(config.WARM_PATHS)),
        write_file("/usr/local/bin/cdn-warm", WARM_SCRIPT),
        "chmod +x /usr/local/bin/cdn-warm",
        "systemctl enable --now nginx",
        "nohup /usr/local/bin/cdn-warm --wait >> /var/log/cdn-warm.log 2>&1 &",
    )
    return ud


def client_user_data(benchmark_script: str) -> ec2.UserData:
    ud = ec2.UserData.for_linux()
    ud.add_commands("mkdir -p /opt/cdn", write_file("/opt/cdn/benchmark.py", benchmark_script))
    return ud
