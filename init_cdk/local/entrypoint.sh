#!/bin/bash
# Runs the real EC2 boot script for this node, then keeps nginx in the foreground.
set -euo pipefail
if [ -n "${DELAY_MS:-}" ]; then
  # Pretend this server is far away: delay every packet it sends.
  tc qdisc add dev eth0 root netem delay "${DELAY_MS}ms"
fi
bash /boot/userdata.sh
exec nginx -g 'daemon off;'
