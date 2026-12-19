#!/usr/bin/env bash
# deploy-latrian.sh -- install spokenpod v2 on latrian, safely.
#
# Run from the extracted bundle directory, as root:
#     sudo ./deploy-latrian.sh
#
# Guarantees about existing content (the p70d rule):
#   * Nothing is ever written inside <docroot>/p70d or any other existing
#     directory under the document root.
#   * The podcast lives entirely OUTSIDE the docroot (/var/www/podcast,
#     mounted at /podcast via an Apache Alias) plus /opt/spokenpod,
#     /etc/spokenpod, /var/lib/spokenpod.
#   * The ONLY file this script touches under the docroot is index.html,
#     and any pre-existing index.html is first copied to a timestamped
#     .bak file (unless it is already this bundle's landing page).
#   * Apache changes are one path-scoped conf fragment; configtest must
#     pass before reload, otherwise the fragment is disabled again and
#     the script aborts with Apache exactly as it was.
#
# Idempotent: safe to re-run. Existing /etc/spokenpod/config.ini is never
# overwritten.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PIPELINE_USER="${SUDO_USER:-talbert}"
STAMP="$(date +%Y%m%d-%H%M%S)"

say()  { printf '\n== %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }

[ "$(id -u)" -eq 0 ] || { echo "run with sudo"; exit 1; }
for f in spokenpod.py spokenpod_store.py spokenpod_discovery.py spokenpod_qc.py spokenpod_admin.py social_api.py cron-dispatch.sh prepare-backlog.sh config.example.ini apache-podcast.conf index.html \
    assets/cover-podcast.jpg assets/favicon.ico assets/favicon-16.png \
    assets/favicon-32.png assets/apple-touch-icon.png; do
    [ -f "$HERE/$f" ] || { echo "missing $f next to this script"; exit 1; }
done
id "$PIPELINE_USER" >/dev/null 2>&1 || { echo "user $PIPELINE_USER not found; run via sudo from your normal account"; exit 1; }

say "1/8 packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-requests ffmpeg python3-mutagen \
    libchromaprint-tools libapache2-mod-wsgi-py3 >/dev/null
echo "ok: requests ffmpeg mutagen Chromaprint mod_wsgi"

say "2/8 code -> /opt/spokenpod (git-tracked)"
install -d /opt/spokenpod /etc/spokenpod
install -m 0755 "$HERE/spokenpod.py" "$HERE/spokenpod_store.py" "$HERE/spokenpod_discovery.py" "$HERE/spokenpod_qc.py" "$HERE/spokenpod_admin.py" "$HERE/social_api.py" \
    "$HERE/cron-dispatch.sh" "$HERE/prepare-backlog.sh" /opt/spokenpod/
ln -sfn /opt/spokenpod/spokenpod_admin.py /usr/local/bin/spokenpod-admin
if command -v git >/dev/null 2>&1; then
    ( cd /opt/spokenpod
      [ -d .git ] || git init -q
      git add spokenpod.py spokenpod_store.py spokenpod_discovery.py spokenpod_qc.py spokenpod_admin.py social_api.py cron-dispatch.sh prepare-backlog.sh
      git -c user.name=deploy -c user.email=deploy@latrian \
          diff --cached --quiet 2>/dev/null || \
      git -c user.name=deploy -c user.email=deploy@latrian \
          commit -qm "spokenpod v2.0.0 ($STAMP)" )
    echo "ok: committed in /opt/spokenpod"
else
    warn "git not installed; files copied without version control"
fi

say "3/8 config"
if [ ! -f /etc/spokenpod/config.ini ]; then
    install -m 0640 "$HERE/config.example.ini" /etc/spokenpod/config.ini
    SALT="$(openssl rand -hex 16 2>/dev/null || python3 -c 'import secrets;print(secrets.token_hex(16))')"
    sed -i "s/^salt = CHANGE_ME/salt = ${SALT}/" /etc/spokenpod/config.ini
    echo "ok: created /etc/spokenpod/config.ini with a generated salt"
    echo "    EDIT IT before the first run: title, author, contact, and base_url."
else
    echo "ok: existing config kept untouched"
    grep -q '^salt = CHANGE_ME' /etc/spokenpod/config.ini && \
        warn "salt is still CHANGE_ME; set it or the social API refuses to start"
fi
chown "$PIPELINE_USER":www-data /etc/spokenpod/config.ini   # owner runs cron,
chmod 640 /etc/spokenpod/config.ini                          # group runs the API

say "4/8 state + web directories (all outside the docroot)"
install -d -o "$PIPELINE_USER" -g "$PIPELINE_USER" -m 0755 /var/lib/spokenpod
install -d -o www-data        -g www-data          -m 0755 /var/lib/spokenpod/social
install -d -o "$PIPELINE_USER" -g "$PIPELINE_USER" -m 0755 /var/www/podcast
install -d -o "$PIPELINE_USER" -g "$PIPELINE_USER" -m 0755 /var/www/podcast/art
install -m 0644 "$HERE/assets/cover-podcast.jpg" /var/www/podcast/art/cover-podcast.jpg
install -m 0644 "$HERE/assets/favicon.ico" /var/www/podcast/favicon.ico
install -m 0644 "$HERE/assets/favicon-16.png" "$HERE/assets/favicon-32.png" \
    "$HERE/assets/apple-touch-icon.png" /var/www/podcast/art/
echo "ok: state, social db, podcast web directory, cover art, and icons"

say "5/8 apache fragment (path-scoped to /podcast + /opt/spokenpod only)"
install -m 0644 "$HERE/apache-podcast.conf" /etc/apache2/conf-available/podcast.conf
a2enmod -q headers wsgi >/dev/null
a2enconf -q podcast >/dev/null
if apache2ctl configtest >/dev/null 2>&1; then
    systemctl reload apache2
    echo "ok: configtest passed, apache reloaded"
else
    a2disconf -q podcast >/dev/null
    apache2ctl configtest || true
    echo "ABORT: configtest failed; podcast.conf disabled again, Apache is"
    echo "       exactly as it was (p70d and everything else unaffected)."
    exit 1
fi

say "6/8 landing page (only docroot change; p70d never touched)"
DOCROOT="$(grep -RhoP '^\s*DocumentRoot\s+\K\S+' /etc/apache2/sites-enabled/ 2>/dev/null | head -n1)"
DOCROOT="${DOCROOT:-/var/www/html}"
echo "docroot: $DOCROOT"
if [ -e "$DOCROOT/p70d" ]; then
    echo "ok: $DOCROOT/p70d present (this script will not write inside it)"
elif grep -Rqs "p70d" /etc/apache2/sites-enabled/ /etc/apache2/conf-enabled/ 2>/dev/null; then
    echo "ok: p70d served via an Apache alias; landing link /p70d/ will work"
else
    warn "no p70d found under $DOCROOT or in apache config; the landing page"
    warn "still links /p70d/ -- verify the path after deploy"
fi
if [ -f "$DOCROOT/index.html" ] && ! grep -q "latrian-landing" "$DOCROOT/index.html"; then
    cp -a "$DOCROOT/index.html" "$DOCROOT/index.html.bak-$STAMP"
    echo "ok: previous index.html backed up to index.html.bak-$STAMP"
fi
install -m 0644 "$HERE/index.html" "$DOCROOT/index.html"
echo "ok: landing page installed at $DOCROOT/index.html"

say "7/8 selftests + social db"
sudo -u "$PIPELINE_USER" python3 /opt/spokenpod/spokenpod.py selftest \
    | tail -n 1
sudo -u "$PIPELINE_USER" python3 /opt/spokenpod/spokenpod_admin.py --selftest \
    | tail -n 1
if grep -q '^salt = CHANGE_ME' /etc/spokenpod/config.ini; then
    warn "skipping social db init until salt is set"
else
    sudo -u www-data python3 /opt/spokenpod/social_api.py \
        -c /etc/spokenpod/config.ini init
    sudo -u www-data python3 /opt/spokenpod/social_api.py \
        -c /etc/spokenpod/config.ini selftest | tail -n 1
fi

say "8/8 cron (runs as $PIPELINE_USER, one box only, ever)"
CRON_DISPATCH='17,47 * * * * /opt/spokenpod/cron-dispatch.sh >> /var/lib/spokenpod/cron.out 2>&1'
PREPARE_REBOOT='@reboot /opt/spokenpod/prepare-backlog.sh >> /var/lib/spokenpod/prepare.out 2>&1'
TMP_CRON="$(mktemp)"
crontab -u "$PIPELINE_USER" -l 2>/dev/null \
    | sed -e '/# BEGIN spokenpod/,/# END spokenpod/d' \
          -e '\|/opt/spokenpod/spokenpod.py|d' > "$TMP_CRON" || true
printf '%s\n%s\n%s\n%s\n' '# BEGIN spokenpod' "$CRON_DISPATCH" "$PREPARE_REBOOT" \
    '# END spokenpod' >> "$TMP_CRON"
crontab -u "$PIPELINE_USER" "$TMP_CRON"
rm -f "$TMP_CRON"
echo "ok: new-upload refresh, daily duration target, and resumable preparation installed"

cat <<EOF

DONE. Nothing under p70d was read or written. Next steps, in order:
  1. nano /etc/spokenpod/config.ini      (title, author, contact, base_url)
  2. review the installed cover art at /var/www/podcast/art/cover-podcast.jpg
  3. first run, watched:
       sudo -u $PIPELINE_USER python3 /opt/spokenpod/spokenpod.py \\
            -c /etc/spokenpod/config.ini run
Then visit:   https://latrian.dyndns.org/            (landing page)
              https://latrian.dyndns.org/podcast/    (episodes + feed)
              https://latrian.dyndns.org/p70d/       (untouched)
EOF
