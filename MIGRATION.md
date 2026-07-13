# MIGRATION.md - moving "Spoken Wikipedia, Daily"

Reference for future-us. The system was designed so the podcast can change
servers, providers, or URLs without losing subscribers. This file records
how, plus the decisions and fixes settled during the 2026-07-11/12 deploy.
Keep it in /opt/spokenpod under git so it travels with the code.

## The one invariant

Subscribers, Apple, and Spotify hold exactly one thing: the feed URL string.
Everything behind it (box, IP, provider, country) is invisible plumbing.
Migration therefore has three layers, best to worst:

1. Host move, same URL: invisible to everyone.
2. URL move: survivable, with friction and some straggler loss.
3. Identity: permanent by construction; never changes at all.

Buying a domain BEFORE directory submission collapses every future layer-2
event into layer-1 forever. That is the cheapest insurance in the project
(about $12/yr).

## Current state (update on change)

- Feed URL: https://latrian.dyndns.org/podcast/feed.xml
- podcast:guid: f8d0b1e8-52c0-5f85-8d20-6813d60fa03b
  (pinned in the catalog DB, meta key `podcast_guid`; minted once per the
  Podcasting 2.0 spec and never re-derived, even if the URL changes)
- Episode GUIDs: `spokenpod-commons-<Commons pageid>` (stable forever;
  apps never re-download or duplicate across any migration)
- Time basis: UTC throughout. PureOS/Debian cron does not support per-user
  `CRON_TZ`, so `cron-dispatch.sh` gates execution using `date -u`. The
  database, duration ledger, status output, feed dates, and file logs use UTC.
- Cron: `refresh` every two hours at :17 for new uploads; one archive `run` at
  15:47 UTC. Current policy is at least one episode and about 30 minutes/day,
  with genuinely new recordings published promptly even above that target.
- Directories: NOT YET SUBMITTED. When submitted, record here the exact
  URL given to Apple Podcasts Connect and Spotify for Creators. That URL
  becomes the thing layers 1 and 2 protect.

## Layer 1: same URL, new box (the designed path)

Checklist, in order:

1. Provision Debian/Ubuntu. Disk: the fully drained archive lands around
   30-35 GB, so take a 50 GB tier or attach block storage (DigitalOcean's
   $6/25 GB gets tight).
2. `apt install python3-requests ffmpeg python3-mutagen
   libapache2-mod-wsgi-py3 apache2 certbot python3-certbot-apache`
3. Copy state (from the new box, old box reachable on SSH 3220):
   - `/var/lib/spokenpod/`  (catalog DB, social DB, logs)
   - `/var/www/podcast/`    (site, MP3s, images, chapters)
   - `/etc/spokenpod/config.ini`
   - `/opt/spokenpod/`      (or git clone; latrian's repo is source of truth)
   - `apache-podcast.conf` into conf-available, `a2enmod headers wsgi`,
     `a2enconf podcast`, ownership: `/var/lib/spokenpod/social` and the
     interactions DB belong to www-data; config is owner:group
     talbert:www-data mode 640.
4. `certbot` for the SAME hostname on the new box.
5. DNS: point the record at the new IP. Own domain: at the registrar.
   dyndns path: set the record static, disable ddclient.
6. Cron: install the line on the new box, then DELETE it on the old box.
   Single-writer rule: two live crons fork the catalog. An overlap window
   where both boxes merely SERVE is harmless (static files, identical
   content); final `rsync --delete` after freezing the old cron.

Total: about two hours, dominated by rsync of the audio.

## Layer 2: the URL itself changes

Only needed if the show was submitted on a hostname later abandoned
(e.g. submitted on dyndns, moving to an owned domain).

1. Stand up the new host per layer 1, with the NEW base_url in config.
2. Set `[migration] new_feed_url = https://newhost/podcast/feed.xml` and
   rebuild. The feed now carries `itunes:new-feed-url`; Apple and
   compliant apps permanently rewrite their stored subscription.
3. Old host keeps 301 redirects for feed + audio + chapters/art for at
   least 6 months (commented template at the bottom of
   apache-podcast.conf).
4. Manually update the feed URL in Apple Podcasts Connect and Spotify
   for Creators.
5. Accept the leak: bare-RSS clients that honor neither mechanism go dark
   when the old host finally dies. This loss is why layer 2 is to be
   avoided by buying the domain first.

Episode GUIDs and the pinned podcast:guid make this safe against
duplication and identity loss; the friction is purely the redirect
babysitting and dashboard edits.

## Layer 3: identity

- `podcast:guid` is pinned at first publish in the meta table. Never
  regenerate it. If the meta table is ever lost, restore by hand:

      python3 -c "import sqlite3; c=sqlite3.connect('/var/lib/spokenpod/spokenpod.db'); \
      c.execute(\"INSERT OR REPLACE INTO meta(k,v) VALUES('podcast_guid','f8d0b1e8-52c0-5f85-8d20-6813d60fa03b')\"); c.commit()"

- Episode identity is the Commons pageid. Nothing about hosting can
  disturb it.

## Front-of-house verdicts (settled 2026-07-12, reasons recorded)

- FeedBurner: NEVER the subscribe or submission URL. Google kept core feed
  management after reducing the product in 2021, but source feeds are capped
  at 1 MB. This archive will exceed that well before all 2,660 episodes publish.
  It also does not host audio (verified: the mirror carries Latrian enclosure
  URLs), so an origin outage still breaks playback.
- Feed-poll load reality: Apple/Spotify/Overcast/Pocket Casts crawl
  centrally, once each, not per subscriber. Only bare RSS apps poll
  per device. feed.xml is a few KB behind a 15-minute cache header;
  even a thousand direct pollers is negligible. The heavy object is the
  MP3, and only a real proxy/CDN shields that.
- The correct origin shield: own domain + Cloudflare free tier
  (orange-cloud). Caches feed AND audio, hides the residential IP.
  Adopt at domain purchase time.
- Download analytics: OP3. One config line,
  `enclosure_prefix = https://op3.dev/e/`, then rebuild.

## Deltas applied on latrian during initial deploy

All of these are tracked in latrian's Git repository at `/opt/spokenpod`,
which is the source of truth for what the production box runs. The recovery
bundle must be regenerated after every committed production change.

- World-readable outputs: chmod 0644 in atomic_write_bytes (mkstemp
  creates 0600) plus os.umask(0o022) in main().
- Apache: `AliasMatch ^/podcast(?!/api)(.*)$` instead of plain Alias,
  because mod_alias outranks mod_wsgi and was shadowing /podcast/api.
- CLI requires `-c/--config` before the subcommand; cron uses that order.
- Cron timezone correction: the installed Debian cron ignores `CRON_TZ` for
  scheduling, so the tracked dispatcher admits only the intended UTC slots.
- Social catalog reads use SQLite's immutable read-only mode so Apache's
  `www-data` process never needs write access to the pipeline's WAL directory.
- `refresh` publishes new Commons uploads without advancing the archive;
  one UTC `run` fills the remaining daily duration from privately prepared audio.
- /opt/spokenpod owned by talbert (bytecode cache, sudo-less commits).
- podcast:guid pinning (layer 3 above).
- Masthead pluralization ("1 episode").

## Pre-submission checklist

1. Buy the domain; point it at the current box; change base_url; rebuild;
   confirm; update "Current state" above.
2. Validate: castfeedvalidator.com (server behavior, artwork, media) and
   Livewire's validator (Podcasting 2.0 tags, chapters). Apple Podcasts
   Connect validates again at submission.
3. Submit to Apple Podcasts Connect and Spotify for Creators; everything
   else syndicates from Apple's directory. Optionally podcastindex.org.
4. Record the submitted URL in "Current state". From that moment, layer 1
   is the only migration this project should ever need.
