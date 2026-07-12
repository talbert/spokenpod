#!/bin/sh
# Debian cron schedules in the machine timezone and ignores CRON_TZ. Run this
# at :17 and :47 every hour; it admits only the intended UTC slots.
set -eu

export TZ=UTC
NOW_UTC="${SPOKENPOD_CRON_NOW_UTC:-$(date -u +%H:%M)}"
COMMAND=""

case "$NOW_UTC" in
    00:17|02:17|04:17|06:17|08:17|10:17|12:17|14:17|16:17|18:17|20:17|22:17)
        COMMAND="refresh"
        ;;
    15:47)
        COMMAND="run"
        ;;
esac

[ -n "$COMMAND" ] || exit 0

if [ "${SPOKENPOD_CRON_DRY_RUN:-0}" = "1" ]; then
    printf '%s\n' "$COMMAND"
    exit 0
fi

exec /usr/bin/flock -n /var/lib/spokenpod/cron.lock \
    /usr/bin/python3 /opt/spokenpod/spokenpod.py \
    -c /etc/spokenpod/config.ini "$COMMAND"
