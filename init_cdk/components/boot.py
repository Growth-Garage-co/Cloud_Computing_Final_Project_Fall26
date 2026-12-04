"""Boot (user data) scripts for origin and cache nodes.

Each script is plain bash. CDK fills in a few values at deploy time (secret
ARNs, the upstream address); everything secret is fetched on the instance.
"""

from __future__ import annotations

from aws_cdk import aws_ec2 as ec2

from . import nginx_conf, site

_PRELUDE = r"""set -euo pipefail
exec > >(tee -a /var/log/cdn-boot.log) 2>&1
echo "cdn boot started $(date -Is)"

retry() {
  local n
  for n in 1 2 3 4 5 6 7 8 9 10; do
    if "$@"; then return 0; fi
    echo "retry $n failed: $*" >&2
    sleep 6
  done
  return 1
}

imds() {
  local token
  token=$(curl -sf -m 2 -X PUT http://169.254.169.254/latest/api/token \
    -H "X-aws-ec2-metadata-token-ttl-seconds: 60") || return 1
  curl -sf -m 2 -H "X-aws-ec2-metadata-token: $token" \
    "http://169.254.169.254/latest/meta-data/$1"
}

get_secret() {
  aws secretsmanager get-secret-value --region "$1" --secret-id "$2" \
    --query SecretString --output text
}

rpm -q nginx >/dev/null 2>&1 || retry dnf install -y nginx
"""

WARM_SCRIPT = r"""#!/bin/bash
# Pre-cache: fetch high-priority paths through this node so the first real
# visitor gets a cache HIT. Usage: cdn-warm [--wait]
#   --wait  keep retrying for up to 10 minutes (used at boot, while the
#           upstream may still be starting)
set -u
# The shield only answers our own nodes, so the warmer proves it is one.
auth=()
[ -r /etc/cdn/origin-verify ] && auth=(-H "X-Origin-Verify: $(cat /etc/cdn/origin-verify)")
attempts=1
[ "${1:-}" = "--wait" ] && attempts=60
for ((i = 1; i <= attempts; i++)); do
  failed=0
  while read -r path; do
    [ -z "$path" ] && continue
    code=$(curl -s -o /dev/null -m 20 -w '%{http_code}' "${auth[@]}" "http://127.0.0.1$path")
    echo "warm $path -> $code"
    [ "$code" = "200" ] || failed=1
  done < /etc/cdn/warm-paths.txt
  [ "$failed" = "0" ] && { echo "warm complete"; exit 0; }
  [ "$i" -lt "$attempts" ] && sleep 10
done
echo "warm incomplete" >&2
exit 1
"""


def _heredoc(path: str, content: str, marker: str = "CDN_EOF") -> str:
    if marker in content:
        raise ValueError(f"content for {path} contains the heredoc marker")
    return f"cat > {path} <<'{marker}'\n{content}\n{marker}"


def origin_user_data(secret_region: str, origin_verify_secret: str) -> ec2.UserData:
    ud = ec2.UserData.for_linux()
    ud.add_commands(
        _PRELUDE,
        'INSTANCE_ID=$(imds instance-id || hostname)',
        'AZ=$(imds placement/availability-zone || echo local)',
        f'ORIGIN_VERIFY=$(retry get_secret "{secret_region}" "{origin_verify_secret}")',
        _heredoc("/etc/nginx/nginx.conf", nginx_conf.ORIGIN_CONF),
        "mkdir -p /usr/share/nginx/html/assets",
        _heredoc("/usr/share/nginx/html/index.html", site.INDEX_HTML),
        _heredoc("/usr/share/nginx/html/assets/style.css", site.STYLE_CSS),
        # 1 MB file so download time differences are easy to see in the demo
        "head -c 1048576 /dev/zero | tr '\\0' 'x' > /usr/share/nginx/html/assets/sample-1mb.bin",
        'sed -i "s|__ORIGIN_VERIFY__|$ORIGIN_VERIFY|g; s|__INSTANCE_ID__|$INSTANCE_ID|g" /etc/nginx/nginx.conf',
        "chmod 600 /etc/nginx/nginx.conf",
        'sed -i "s|__INSTANCE_ID__|$INSTANCE_ID|g; s|__AZ__|$AZ|g" /usr/share/nginx/html/index.html',
        "nginx -t",
        "systemctl enable --now nginx",
        'echo "cdn boot finished $(date -Is)"',
    )
    return ud


def cache_node_user_data(
    settings: nginx_conf.CacheNodeSettings,
    secret_region: str,
    origin_verify_secret: str,
    bypass_key_secret: str,
    warm_paths: list[str],
) -> ec2.UserData:
    ud = ec2.UserData.for_linux()
    ud.add_commands(
        _PRELUDE,
        f'ORIGIN_VERIFY=$(retry get_secret "{secret_region}" "{origin_verify_secret}")',
        f'BYPASS_KEY=$(retry get_secret "{secret_region}" "{bypass_key_secret}")',
        "RESOLVER=$(awk '/^nameserver/ {print $2; exit}' /etc/resolv.conf)",
        _heredoc("/etc/nginx/nginx.conf", nginx_conf.cache_node_conf(settings)),
        'sed -i "s|__ORIGIN_VERIFY__|$ORIGIN_VERIFY|g; s|__BYPASS_KEY__|$BYPASS_KEY|g; '
        's|__RESOLVER__|$RESOLVER|g" /etc/nginx/nginx.conf',
        f"mkdir -p {nginx_conf.CACHE_DIR} && chown nginx:nginx {nginx_conf.CACHE_DIR}",
        "chmod 600 /etc/nginx/nginx.conf",
        "mkdir -p /etc/cdn",
        '(umask 077; printf "%s" "$ORIGIN_VERIFY" > /etc/cdn/origin-verify)',
        _heredoc("/etc/cdn/warm-paths.txt", "\n".join(warm_paths)),
        _heredoc("/usr/local/bin/cdn-warm", WARM_SCRIPT),
        "chmod +x /usr/local/bin/cdn-warm",
        "nginx -t",
        "systemctl enable --now nginx",
        "nohup /usr/local/bin/cdn-warm --wait >> /var/log/cdn-warm.log 2>&1 &",
        'echo "cdn boot finished $(date -Is)"',
    )
    return ud
