"""nginx.conf for the origin and for cache nodes (edges and the shield).

Placeholders the boot script fills in on the server, so secrets never appear
in CloudFormation or git:
  __ORIGIN_VERIFY__  secret header value proving a request came through our CDN
  __BYPASS_KEY__     secret that lets the team force a cache miss
  __INSTANCE_ID__    the EC2 instance id (origin only)
"""

import hashlib

import config

CACHE_DIR = "/var/cache/nginx/cdn"
AWS_DNS = "169.254.169.253"  # the DNS server every EC2 instance can reach


def _nginx_conf(http_body: str) -> str:
    return f"""user nginx;
worker_processes auto;
error_log /var/log/nginx/error.log notice;
pid /run/nginx.pid;

events {{
    worker_connections 1024;
}}

http {{
    include             /etc/nginx/mime.types;
    default_type        application/octet-stream;
    sendfile            on;
    keepalive_timeout   65;
    server_tokens       off;
    types_hash_max_size 4096;
{http_body}}}
"""


ORIGIN_CONF = _nginx_conf(r"""
    access_log /var/log/nginx/access.log;

    # Only requests carrying the CDN's secret header are served. The load
    # balancer is public, so without this anyone could skip the CDN.
    map $http_x_origin_verify $from_cdn {
        default             0;
        "__ORIGIN_VERIFY__" 1;
    }

    server {
        listen      80 default_server;
        root        /usr/share/nginx/html;

        # Load balancer health check (it cannot send the secret header).
        location = /healthz {
            return 200 "ok\n";
        }

        # A dynamic page the CDN must never cache.
        location = /api/now {
            if ($from_cdn = 0) { return 403; }
            default_type application/json;
            add_header Cache-Control "no-store" always;
            return 200 '{"time":"$time_iso8601","origin_instance":"__INSTANCE_ID__"}\n';
        }

        # Cache-Control without "always" only goes on successful responses,
        # so a missing file is not cached for a day.
        location / {
            if ($from_cdn = 0) { return 403; }
            add_header Cache-Control "public, max-age=300";
            add_header X-Origin-Instance "__INSTANCE_ID__" always;
        }

        location /assets/ {
            if ($from_cdn = 0) { return 403; }
            add_header Cache-Control "public, max-age=86400";
            add_header X-Origin-Instance "__INSTANCE_ID__" always;
        }
    }
""")


def cache_node_conf(role: str, label: str, upstream_host: str) -> str:
    """role is "edge" (faces visitors) or "shield" (sits next to the origin)."""
    edge = role == "edge"
    # The node that talks to the origin load balancer re-looks-up its address
    # (load balancer IPs change) and gives up on a dead origin server after 8s
    # to try the other one. An edge behind the shield waits 20s for that.
    talks_to_origin = not edge or not config.SHIELD_ENABLED

    # Each tier uses its own header names, so a response shows both layers.
    status_header = "X-Cache-Status" if edge else "X-Shield-Cache"
    node_header = "X-Served-By" if edge else "X-Shield-Node"

    http_extras = ""
    location_extras = ""
    if edge:
        http_extras += f"""
    limit_req_zone $binary_remote_addr zone=per_ip:10m rate={config.EDGE_RATE_LIMIT_PER_SECOND}r/s;
    limit_req_status 429;
    gzip on;
    gzip_types text/css application/javascript application/json image/svg+xml;
"""
        location_extras += f"""
            limit_req zone=per_ip burst={config.EDGE_RATE_LIMIT_BURST} nodelay;
            # Stamp the page with who served it. This happens on the way out,
            # so the cached copy stays clean and the status is per request.
            sub_filter '<!--served-by-->Served directly by the origin'
                       '<!--served-by-->Served by the {label} edge &middot; cache $upstream_cache_status';
"""
    else:
        # The shield only answers our own nodes.
        http_extras += """
    map $http_x_origin_verify $from_cdn {
        default             0;
        "__ORIGIN_VERIFY__" 1;
    }
"""
        location_extras += """
            if ($from_cdn = 0) { return 403; }
"""
    if talks_to_origin:
        http_extras += f"""
    resolver {AWS_DNS} valid=30s ipv6=off;
"""

    return _nginx_conf(f"""
    log_format cdn '$remote_addr "$request" $status cache=$upstream_cache_status '
                   'time=$request_time upstream=$upstream_addr';
    access_log /var/log/nginx/access.log cdn;

    proxy_cache_path {CACHE_DIR} levels=1:2 keys_zone=cdn_cache:10m max_size=1g inactive=60m use_temp_path=off;

    # Forcing a cache miss needs the team's secret key, not just any header.
    map $http_x_cache_bypass $cache_bypass {{
        default          0;
        "__BYPASS_KEY__" 1;
    }}
{http_extras}
    upstream cdn_upstream {{
        zone cdn_upstream 64k;
        server {upstream_host}:80{" resolve" if talks_to_origin else ""};
        keepalive 16;
    }}

    server {{
        listen 80 default_server;

        location = /healthz {{
            return 200 "ok\\n";
        }}

        location / {{
            limit_except GET HEAD {{ deny all; }}
{location_extras}
            # Cache key and upstream request both use nginx's cleaned-up path
            # ($uri: "//", "/./" and %-escapes resolved) without the query
            # string, so "/?x=1", "/?x=2" or "/%69ndex.html" cannot force misses.
            set $args "";
            proxy_pass            http://cdn_upstream/;
            proxy_cache_key       $uri;

            proxy_http_version    1.1;
            proxy_set_header      Connection "";
            proxy_set_header      X-Origin-Verify "__ORIGIN_VERIFY__";
            proxy_set_header      Accept-Encoding "";
            proxy_connect_timeout 3s;
            proxy_read_timeout    {"8s" if talks_to_origin else "20s"};
            proxy_next_upstream   error timeout http_502 http_503 http_504;
            proxy_next_upstream_tries 2;

            proxy_cache           cdn_cache;
            proxy_cache_valid     200 301 302 {config.FALLBACK_CACHE_TTL};
            proxy_cache_valid     404 1m;
            proxy_cache_lock      on;
            proxy_cache_use_stale error timeout updating http_500 http_502 http_503 http_504;
            proxy_cache_background_update on;
            proxy_cache_bypass    $cache_bypass;

            add_header {status_header} $upstream_cache_status always;
            add_header {node_header} "{label}" always;
        }}
    }}
""")


def cache_file_path(path: str) -> str:
    """Where nginx stores the cached copy of a path (levels=1:2, key = path without query)."""
    digest = hashlib.md5(path.split("?", 1)[0].encode()).hexdigest()
    return f"{CACHE_DIR}/{digest[-1]}/{digest[-3:-1]}/{digest}"
