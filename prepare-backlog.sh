#!/bin/sh
# Resume private backlog preparation at low CPU and I/O priority. The Python
# command owns prepare.lock, so duplicate starts exit cleanly.
set -eu

exec /usr/bin/nice -n 15 /usr/bin/ionice -c 3 \
    /usr/bin/python3 /opt/spokenpod/spokenpod.py \
    -c /etc/spokenpod/config.ini prepare
