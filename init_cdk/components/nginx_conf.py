"""nginx configuration for every node type, as complete nginx.conf files.

The boot scripts write these files verbatim, and the local Docker test runs the
same boot scripts, so what is tested locally is exactly what runs on EC2.

Placeholders filled in on the instance at boot (secrets never appear in
CloudFormation templates or git):
  __ORIGIN_VERIFY__  shared secret proving a request came through our CDN
  __BYPASS_KEY__     secret that lets the team force a cache miss for testing
  __INSTANCE_ID__    the EC2 instance id (origin only)
  __RESOLVER__       DNS server, read from /etc/resolv.conf
"""

from dataclasses import dataclass

CACHE_DIR = "/var/cache/nginx/cdn"

_COMMON_HTTP = r"""
    include             /etc/nginx/mime.types;
    default_type        application/octet-stream;
    sendfile            on;
    tcp_nopush          on;
    keepalive_timeout   65;
    server_tokens       off;
    types_hash_max_size 4096;
"""

ORIGIN_CONF = (
    r"""user nginx;
worker_processes auto;
error_log /var/log/nginx/error.log notice;
pid /run/nginx.pid;

events {
    worker_connections 1024;
}

http {"""
    + _COMMON_HTTP
    + r"""
    log_format origin '$remote_addr [$time_local] "$request" $status $body_bytes_sent '
                      'from_cdn=$from_cdn rt=$request_time';
    access_log /var/log/nginx/access.log origin;

    # Only requests carrying the CDN's secret header are served. The load
    # balancer is public, so without this anyone could skip the CDN and pull
    # straight from the origin.
    map $http_x_origin_verify $from_cdn {
        default             0;
        "__ORIGIN_VERIFY__" 1;
    }

    server {
        listen      80 default_server;
        server_name _;
        root        /usr/share/nginx/html;

        # Load balancer health check. It cannot send the secret header.
        location = /healthz {
            access_log off;
            default_type text/plain;
            return 200 "ok\n";
        }

        # Dynamic example: never cached by the CDN.
        location = /api/now {
            if ($from_cdn = 0) { return 403; }
            default_type application/json;
            add_header Cache-Control "no-store" always;
            add_header X-Origin-Instance "__INSTANCE_ID__" always;
            return 200 '{"time":"$time_iso8601","origin_instance":"__INSTANCE_ID__"}\n';
        }

        location /assets/ {
            if ($from_cdn = 0) { return 403; }
            add_header Cache-Control "public, max-age=86400";  # 2xx/3xx only: a 404 must not be cached for a day
            add_header X-Origin-Instance "__INSTANCE_ID__" always;
        }

        location / {
            if ($from_cdn = 0) { return 403; }
            add_header Cache-Control "public, max-age=300";
            add_header X-Origin-Instance "__INSTANCE_ID__" always;
            try_files $uri $uri/ =404;
        }
    }
}
"""
)


@dataclass(frozen=True)
class CacheNodeSettings:
    role: str  # "edge" or "shield"
    label: str  # human name, e.g. "Tokyo"
    upstream_host: str  # where cache misses go: the shield's IP or the origin load balancer's DNS name
    upstream_is_hostname: bool  # hostnames are re-resolved every 30s (load balancer IPs change)
    fallback_ttl: str = "10m"
    rate_limit_per_second: int = 20
    rate_limit_burst: int = 40


def cache_node_conf(s: CacheNodeSettings) -> str:
    if s.role not in ("edge", "shield"):
        raise ValueError(f"unknown cache node role {s.role!r}")
    is_edge = s.role == "edge"

    # Distinct header names per tier, so a response shows both layers:
    # X-Cache-Status (edge) and X-Shield-Cache (shield).
    status_header = "X-Cache-Status" if is_edge else "X-Shield-Cache"
    node_header = "X-Served-By" if is_edge else "X-Shield-Node"

    if s.upstream_is_hostname:
        upstream_server = f"server {s.upstream_host}:80 resolve;"
        resolver = "    resolver __RESOLVER__ valid=30s ipv6=off;\n    resolver_timeout 5s;\n"
    else:
        upstream_server = f"server {s.upstream_host}:80;"
        resolver = ""

    # Timeouts are tiered so a retry happens before the layer in front gives up.
    # The node that talks to the origin load balancer waits 8s, then tries
    # another origin server; an edge behind the shield waits 20s for that.
    read_timeout = "8s" if s.upstream_is_hostname else "20s"

    rate_limit_zone = (
        f"    limit_req_zone $binary_remote_addr zone=per_ip:10m rate={s.rate_limit_per_second}r/s;\n"
        "    limit_req_status 429;\n"
        if is_edge
        else ""
    )
    rate_limit = f"            limit_req zone=per_ip burst={s.rate_limit_burst} nodelay;\n" if is_edge else ""

    # The shield only answers our own edges (they send the secret header).
    verify_map = (
        "    map $http_x_origin_verify $from_cdn {\n"
        "        default             0;\n"
        '        "__ORIGIN_VERIFY__" 1;\n'
        "    }\n"
        if not is_edge
        else ""
    )
    verify_check = "            if ($from_cdn = 0) { return 403; }\n" if not is_edge else ""

    # Edges stamp the page with who served it. This runs on the way out, so
    # the cached copy stays untouched and the status is correct per request.
    badge = (
        "            sub_filter '<!--served-by-->Served directly by the origin' "
        f"'<!--served-by-->Served by the {s.label} edge &middot; cache $upstream_cache_status';\n"
        "            sub_filter_once on;\n"
        if is_edge
        else ""
    )
    gzip = (
        "    gzip on;\n"
        "    gzip_types text/css application/javascript application/json image/svg+xml;\n"
        if is_edge
        else ""
    )

    return (
        r"""user nginx;
worker_processes auto;
error_log /var/log/nginx/error.log notice;
pid /run/nginx.pid;

events {
    worker_connections 1024;
}

http {"""
        + _COMMON_HTTP
        + rf"""
    log_format cdn '$remote_addr [$time_local] "$request" $status $body_bytes_sent '
                   'cache=$upstream_cache_status rt=$request_time urt=$upstream_response_time '
                   'upstream=$upstream_addr upstream_status=$upstream_status';
    access_log /var/log/nginx/access.log cdn;

    proxy_cache_path {CACHE_DIR} levels=1:2 keys_zone=cdn_cache:10m max_size=1g inactive=60m use_temp_path=off;

    # Forcing a cache miss needs the team's secret key, not just any header.
    map $http_x_cache_bypass $cache_bypass {{
        default          0;
        ""               0;
        "__BYPASS_KEY__" 1;
    }}

{verify_map}{rate_limit_zone}{resolver}{gzip}
    upstream cdn_upstream {{
        zone cdn_upstream 64k;
        {upstream_server}
        keepalive 16;
    }}

    server {{
        listen      80 default_server;
        server_name _;

        location = /healthz {{
            access_log off;
            default_type text/plain;
            return 200 "ok\n";
        }}

        location / {{
{verify_check}{rate_limit}            limit_except GET HEAD {{ deny all; }}

            # The cache key and the request upstream both use nginx's cleaned-up
            # path ($uri: decoded, "//" "/./" "/../" resolved, re-escaped when sent)
            # with the query string removed. So "/?x=1", "/?x=2", ... and
            # "/%69ndex.html" cannot force extra misses, and what is cached under
            # a key is exactly what the upstream returned for that key.
            set $args "";
            proxy_pass         http://cdn_upstream/;
            proxy_http_version 1.1;
            proxy_set_header   Connection "";
            proxy_set_header   X-Origin-Verify "__ORIGIN_VERIFY__";
            proxy_set_header   Accept-Encoding "";
            proxy_connect_timeout 3s;
            proxy_read_timeout    {read_timeout};
            proxy_next_upstream   error timeout http_502 http_503 http_504;
            proxy_next_upstream_tries 2;

            proxy_cache            cdn_cache;
            proxy_cache_key        $uri;
            proxy_cache_valid      200 301 302 {s.fallback_ttl};
            proxy_cache_valid      404 1m;
            proxy_cache_lock       on;
            proxy_cache_lock_timeout 5s;
            proxy_cache_use_stale  error timeout updating http_500 http_502 http_503 http_504;
            proxy_cache_background_update on;
            proxy_cache_bypass     $cache_bypass;

            add_header {status_header} $upstream_cache_status always;
            add_header {node_header} "{s.label}" always;
{badge}        }}
    }}
}}
"""
    )


def cache_file_path(path: str) -> str:
    """Where nginx stores the cached copy of `path` (levels=1:2, key = path without query)."""
    import hashlib

    path = path.split("?", 1)[0]
    digest = hashlib.md5(path.encode()).hexdigest()
    return f"{CACHE_DIR}/{digest[-1]}/{digest[-3:-1]}/{digest}"
