# spokenpod v2

Turns Wikimedia Commons' **Spoken English Wikipedia** recordings (~2,650
files) into a self-hosted podcast: RSS 2.0 + iTunes tags, normalized MP3s,
per-episode article imagery and chapters, a searchable episode site, and
optional community votes and comments. Built for a Debian 11-era box
(latrian: PureOS 10, Apache, Let's Encrypt) and portable to any VPS.

See [Technical notes](TECHNICAL-NOTES.md) for the recording sources, audio
settings, artwork, publishing schedule and recovery checks.

## Programs

* `spokenpod.py`, the pipeline. Frequent cron'd `refresh` jobs scan and publish
  genuinely new uploads promptly. One daily `run` uses a persistent runtime
  balance to average about 30 minutes per Mountain calendar day.
  Single file, stdlib + `requests`, state in one SQLite database.
* `social_api.py`, a small WSGI app for votes and comments. Optional: the
  site hides those widgets automatically when the API is absent.
* `spokenpod_admin.py` provides a terminal menu for inspecting the catalog,
  reviewing flagged episodes and managing the service.

## What v2 adds over v1

* **Search page** (`archive.html`): filter the whole catalog by title/reader
  text, reader name, article quality rating, audio length, recording year,
  publish date, and vote score, with eight sort orders. Client-side over a
  single `episodes.json`, so the server stays static files.
* **Stable episode pages** (`episodes/<Commons page ID>/`): permanent,
  shareable pages with the player, article and license links, imagery, votes,
  and comments. Feed items and archive results link to these pages without
  changing episode GUIDs or enclosure URLs.
* **Static pagination**: the main site shows 25 episodes per page by default,
  with numbered newer/older navigation under `page/<number>/`.
* **Article imagery**: for each episode, the pipeline finds the enwiki
  article revision that was current when the recording was first uploaded,
  extracts that revision's images (Wikimedia Commons files only), and
  self-hosts resized copies.
* **Episode artwork**: the first article image, letterboxed onto a 1400 px
  square, becomes per-episode `itunes:image` art and the MP3's cover.
* **Chapters**: the images become evenly spaced chapters, delivered three
  ways: Podcasting 2.0 `podcast:chapters` JSON, ID3 CTOC/CHAP frames with
  embedded pictures (via `python3-mutagen`), and a slideshow on the site
  that follows audio playback.
* **Votes + comments** with anonymous browser tokens, pre-moderation,
  honeypot/time/rate-limit spam gates, and hashed IPs.
* **`enclosure_prefix`** for OP3-style download analytics.
* **Derivative-format deduplication**: local Chromaprint comparison catches
  verified WAV/FLAC/Ogg copies of the same performance. It requires matching
  article/source evidence, never calls the AcoustID service, and retains the
  superseded media and a stable episode-page pointer for cached clients.

## Requirements

```
sudo apt install python3 python3-requests ffmpeg python3-mutagen \
                 libchromaprint-tools libapache2-mod-wsgi-py3
```

`python3-mutagen` is optional (without it, chapters still work on the site
and in chapters JSON, just not inside the MP3 files). `mod_wsgi` is only
needed for votes/comments. `libchromaprint-tools` supplies `fpcalc` for local
derivative-format duplicate detection; no AcoustID API key is needed.

Audit or reconcile high-confidence duplicate encodings:

```
python3 /opt/spokenpod/spokenpod.py -c /etc/spokenpod/config.ini \
  duplicates audit
python3 /opt/spokenpod/spokenpod.py -c /etc/spokenpod/config.ini \
  duplicates reconcile
```

## Install

```
sudo mkdir -p /opt/spokenpod /etc/spokenpod
sudo install -d -o YOUR_USER /var/lib/spokenpod /var/www/podcast
sudo cp spokenpod.py social_api.py cron-dispatch.sh /opt/spokenpod/
sudo cp config.example.ini /etc/spokenpod/config.ini
sudo install -d /var/www/podcast/art
sudo install -m 0644 assets/cover-podcast.jpg /var/www/podcast/art/cover-podcast.jpg
sudo install -m 0644 assets/favicon.ico /var/www/podcast/favicon.ico
sudo install -m 0644 assets/favicon-16.png assets/favicon-32.png \
  assets/apple-touch-icon.png /var/www/podcast/art/
sudo nano /etc/spokenpod/config.ini        # title, author, contact, base URL, salt
python3 /opt/spokenpod/spokenpod.py selftest
python3 /opt/spokenpod/spokenpod.py -c /etc/spokenpod/config.ini init
python3 /opt/spokenpod/spokenpod.py -c /etc/spokenpod/config.ini run
```

Apache (inside the existing TLS vhost):

```
sudo apt install libapache2-mod-wsgi-py3
sudo a2enmod headers expires wsgi
sudo cp apache-podcast.conf /etc/apache2/conf-available/podcast.conf
sudo a2enconf podcast && sudo systemctl reload apache2
```

Votes/comments database (owned by www-data; the pipeline never writes it):

```
openssl rand -hex 16        # -> paste into [social] salt in config.ini
sudo install -d -o www-data -g www-data /var/lib/spokenpod/social
sudo -u www-data python3 /opt/spokenpod/social_api.py \
     -c /etc/spokenpod/config.ini init
sudo -u www-data python3 /opt/spokenpod/social_api.py \
     -c /etc/spokenpod/config.ini selftest
```

Cron (one box only; see Migration). Debian cron schedules in the machine's
timezone and does not support per-user `CRON_TZ`, so an hourly dispatcher
checks UTC explicitly. It refreshes every two hours and releases one batch:

```
17,47 * * * * /opt/spokenpod/cron-dispatch.sh \
  >> /var/lib/spokenpod/cron.out 2>&1
@reboot /opt/spokenpod/prepare-backlog.sh \
  >> /var/lib/spokenpod/prepare.out 2>&1
```

## Content review

Before an MP3 becomes public, SpokenPod checks the episode/article title, the
current article's visible categories and introduction, the recorded article
revision's rendered text, and the Commons file's description and categories.
It also checks one cached level of parent categories. This is deterministic
local term matching: it does not transcribe/download audio for moderation, call
an AI classifier, or repeatedly fetch unchanged category trees.

Categories and words are useful screening signals, not authoritative labels.
A direct category, title, or hard-text match pauses the recording; softer terms
need two distinct matches or three occurrences. A match never automatically
calls an episode explicit. Missing article links are held too, but linkage-only
holds are automatically retried (five every two hours by default). If a link
appears, the full screen runs again and a clean new upload can publish promptly.
When an archive batch is due, the selector advances through the frozen
center-out sequence of clean recordings, so a hold does not block the batch.

Archive recordings shorter than `archive_review_min_seconds` are also held as
they reach the selection pool. New uploads bypass this duration-only gate and
continue to publish promptly. Established multipart works are compared by
their combined duration. A moderator can approve a short recording normally;
the recording is retained privately unless it is explicitly excluded.

```
python3 /opt/spokenpod/spokenpod.py \
  -c /etc/spokenpod/config.ini review pending
python3 /opt/spokenpod/spokenpod.py \
  -c /etc/spokenpod/config.ini review approve PAGEID --explicit
python3 /opt/spokenpod/spokenpod.py \
  -c /etc/spokenpod/config.ini review approve PAGEID --clean
python3 /opt/spokenpod/spokenpod.py \
  -c /etc/spokenpod/config.ini review exclude PAGEID
python3 /opt/spokenpod/spokenpod.py \
  -c /etc/spokenpod/config.ini review audit-published
python3 /opt/spokenpod/spokenpod.py \
  -c /etc/spokenpod/config.ini association audit
python3 /opt/spokenpod/spokenpod.py \
  -c /etc/spokenpod/config.ini association pending
```

An explicit approval adds an item-level podcast rating and uses the neutral show
cover: article artwork and image chapters are not generated or embedded. An
exclusion remains private and reversible with `review rescan PAGEID`.
The published audit is report-only: it records evidence but never unpublishes,
rerates, redates, renames, or rewrites an episode. Published findings can be
acknowledged as clean or marked explicit from the admin console. An explicit
decision rebuilds feed/site metadata while leaving the already-public MP3 alone.
The article-link audit compares stored associations with Wikidata and records
disagreements for review. It never changes article links, revisions,
publication dates, or audio.

## Admin console

From an SSH session, run `~/spokenpod-admin` for a numbered menu covering held
recordings, published-audit findings and their evidence, comment moderation,
article-link disagreements and their evidence, podcast status, and guarded
maintenance actions. Comment moderation asks for the sudo password once because
Apache owns that database; the rest runs as the normal `talbert` account. The
console is terminal-only and does not add an internet-facing administration
service.

## How images and chapters work (and their honest limits)

For each episode the pipeline first reads the Commons description for an exact
historical `oldid` and recording date. If the source does not provide an
`oldid`, a day-precision recording date selects the article revision; the
earliest Commons upload timestamp remains the final fallback. Month/year-only
dates improve display metadata but are not precise enough to claim an exact
revision. The pipeline parses the selected revision's rendered HTML. Images are kept only
if they are hosted on Wikimedia Commons (the URL path excludes enwiki's
local fair-use files by construction), at least `min_px` on their short side
(kills icons and flags), and within `max_images`. Each is downscaled to
`image_width` and self-hosted; the first also becomes the square episode art.
Episode notes link the exact revision permalink ("The article as it stood
when recorded").

Article association prefers the explicit English Wikipedia link in the Commons
file description. Commons `globalusage` remains useful backlink evidence. If
those do not settle the association, Wikidata property P989 is accepted only
when the exact audio file maps to one item with one English Wikipedia sitelink;
a filename-derived candidate remains available and must resolve through the
English Wikipedia API. The hand-maintained `Wikipedia:Spoken_articles` index is
the final supplementary source: an exact filename match can fill a remaining
gap, while any disagreement with stronger evidence is held for review. It never
replaces Commons, Wikidata, or a verified filename association. Conflicting
evidence is stored, shown in the admin console, and held for a human decision
rather than silently changing what will publish. Publication rechecks the
association and exact recorded revision, so privately prepared audio does not
rely on years-old link metadata before its article imagery is generated and
embedded.
For the next 30 days, refresh jobs also revisit at most two recently published
episodes whose article or recorded revision is still missing, with a 24-hour
per-episode retry interval. A successful late repair regenerates site, feed,
episode art, and chapter JSON metadata; it never modifies the published MP3,
GUID, publication date, or enclosure URL.

Honest limits:

* **Chapter timing is arbitrary.** Images are spaced evenly across the
  duration. Nothing short of speech alignment can map article sections to
  audio positions, so treat it as a slideshow, not a table of contents.
* **The quality rating is the article's rating today**, from enwiki
  pageassessments, not its rating when recorded. Many spoken articles are
  ex-Featured Articles that have since been demoted; the UI labels the badge
  "current". There is no practical API for historical assessments.
* If the revision lookup or parse fails, the pipeline falls back to the
  current article's images, and if imagery fails entirely the episode still
  publishes (imagery is best-effort by contract).
* Transparent PNGs get a white canvas in square art but a black background
  in chapter images (JPEG has no alpha). Cosmetic only.
* Chapter support varies by app: Apple Podcasts, Overcast, and Pocket Casts
  show embedded/JSON chapter images; Spotify ignores them (it still shows
  the per-episode square art).

Storage: roughly 1-2 MB of images per episode on top of ~0.7 MB audio per
minute; a fully drained archive lands around 30-35 GB.

## The search page

`archive.html` loads `episodes.json` (a few hundred KB for the full catalog)
plus live vote aggregates, and filters entirely in the browser. The rating
filter has a "?" bucket for episodes whose article has no assessment or no
longer exists. Sorting by "highest score" uses up-votes minus down-votes.
Pagination does not limit or alter search: every published episode remains in
`episodes.json`, and each result opens its stable episode page.

## Votes and comments: the design judgment

You delegated the auth decision, so here is what you got and why:

* **No accounts.** Account systems on a home server are a liability (password
  storage, resets, GDPR-ish obligations) that would exceed the value for a
  small community. Votes deduplicate per browser via a localStorage token;
  clearing storage lets someone vote again. **This is honor-system scoring.**
  If a number someone can inflate with a shell loop would bother you, leave
  votes off. Rate limits blunt drive-by flooding, nothing more.
* **Comments are pre-moderated by default.** Nothing appears until you run
  `sudo -u www-data python3 social_api.py -c /etc/spokenpod/config.ini
  pending` / `approve ID`. Spam gates: a hidden honeypot field (bots that
  fill it get a fake success and nothing is stored), a minimum 4-second form
  age, per-IP-hash hourly rate limits, no links in comments, 40/2000 char
  caps. Comment bodies are stored raw and rendered with `textContent`, never
  `innerHTML`, so markup is inert.
* **Privacy**: raw IPs are never stored, only `sha256(salt + ip)` truncated,
  enough to rate-limit and bulk-delete a spammer.
* Blunt recommendation: keep votes on from day one, and consider leaving
  comments off (`[social] enabled = false` hides both; or just never approve)
  until the show has an audience. Pre-moderation of spam for zero readers is
  pure cost. Flip `moderation = post` only after you trust the traffic.

CLI: `pending`, `approve ID..`, `reject ID..`, `delete ID..`,
`comments PID`, `stats`, `selftest`.

## Before submitting to Apple/Spotify

1. Submit the direct source feed, not FeedBurner:
   `https://latrian.dyndns.org/podcast/feed.xml`. A later host or URL change is
   handled with the migration procedure below while preserving every GUID.
2. Verify the installed cover art at `art/cover-podcast.jpg` (square,
   1400-3000 px), with
   `favicon.ico`, `art/favicon-16.png`, `art/favicon-32.png`, and
   `art/apple-touch-icon.png` for the site. Keep the private
   show contact current in Apple Podcasts Connect. Spotify verifies externally
   hosted shows by emailing the public RSS address, so set
   `verification_email` to a dedicated project mailbox while submitting or
   claiming the show. When configured, SpokenPod emits the standard
   `itunes:owner`/`itunes:email` block; the public show byline remains `author`.
3. Validate: https://podba.se/validate/ or https://castfeedvalidator.com
4. Submit the feed URL to Apple Podcasts Connect and Spotify for Creators;
   everything else (Overcast, Pocket Casts, etc.) syndicates from Apple's
   directory. Optionally add to podcastindex.org.
5. For download stats, sign up at op3.dev and set
   `enclosure_prefix = https://op3.dev/e/`, then `rebuild`.

## Migrating to a VPS later (DigitalOcean etc.)

Designed for. State lives in exactly two directories plus one config file.

**Path A, same URL (own domain, or repoint the DynDNS record): zero
subscriber impact.**

1. Provision a droplet (Debian/Ubuntu). The $6 tier has 25 GB disk, which
   gets tight as the archive drains; take the 50 GB tier or attach block
   storage.
2. `apt install python3-requests ffmpeg python3-mutagen
   libapache2-mod-wsgi-py3 apache2 certbot python3-certbot-apache`
3. `rsync -a /var/lib/spokenpod/ /var/www/podcast/ /etc/spokenpod/` over,
   plus `/opt/spokenpod` (or git pull), plus `apache-podcast.conf`.
4. Point the domain's A record at the droplet, `certbot` for the same
   hostname, install the cron line there, **delete the cron on latrian**
   (single-writer rule: two crons fork the catalog).
5. Done. Feed URL unchanged, apps never notice. Total: a couple of hours,
   mostly rsync.

**Path B, changed URL** (only if you skipped the domain): set `[migration]
new_feed_url` on the new host and rebuild (adds `itunes:new-feed-url`), keep
301 redirects on the old host (template in apache-podcast.conf) for 6+
months, and update the feed URL in Apple Podcasts Connect and Spotify for
Creators. GUIDs are stable (`spokenpod-commons-<pageid>`), so no app
re-downloads or duplicates episodes.

Do not use FeedBurner as the canonical URL. Google retained core feed
management after its 2021 reduction, but FeedBurner rejects source feeds over
1 MB and does not host podcast media. This unbounded 2,660-episode archive will
outgrow that feed limit, while every MP3 request still reaches the origin.

## Operations

* `inventory` stores every Commons duration and source size without downloading
  the media, then reports total runtime and storage estimates.
* `prepare` resumably transcodes archive recordings into private storage;
  `prepare-backlog.sh` runs it at low CPU/I/O priority.
* `status` shows inventory/preparation progress, today's duration, the runtime
  credit or deficit, the next five archive picks, and exhausted-retry errors.
* `review scan` screens the upcoming selection pool; `review pending` lists
  held recordings and the exact evidence that triggered them. `review
  audit-published` performs the report-only retrospective audit.
* `refresh` scans Commons, immediately publishes new uploads, runs the bounded
  30-day late-link repair queue, and re-renders outputs without advancing the
  archive drip. By default, unmistakable WikiTTS/TTSReader recordings are
  excluded even if Commons places them directly in the broad spoken-English
  category; set `[source] exclude_speech_synthesis = false` to opt in.
* `run` does everything `refresh` does, charges one
  `target_minutes_per_day` against the persistent runtime balance, and selects
  prepared archive recordings only when the balance is negative. New uploads
  always publish immediately, bypass the archive safety ceiling, and credit
  their complete runtime to the balance. Archive recordings below
  `archive_review_min_seconds` pause for review as they reach the queue; new
  uploads are exempt, and multipart works use their combined duration.
  With `archive_duration_center_seconds` enabled, remaining archive works are
  frozen into a persistent order: nearest below the center, nearest above it,
  then outward on alternating sides. This sequence does not reset each day.
  Multipart works are positioned by their combined runtime; their recordings
  occupy consecutive slots in part order. A continuation waits if an earlier
  part is held or has not passed content screening, and a runtime-credit pause
  can still place successive parts on different eligible archive days.
* `rebuild` re-renders chapters JSON, feed, paginated listings, permanent
  episode pages, archive, and episodes.json from the database without touching
  the network.
* Logs: `/var/lib/spokenpod/spokenpod.log` (rotating). Lock file prevents
  overlapping runs; cron's `flock` is belt and braces.
* Idempotent target: the balance is charged only once per Mountain date, even
  if `run` is repeated. Surplus minutes carry forward; two 45-minute new uploads
  leave 60 minutes of credit after that day's target and pause the next two
  archive batches. Missed scheduler days do not create a catch-up flood.
* Run `python3 spokenpod.py selftest` after edits. The 27 checks cover
  repeatable rendering with fixed inputs, injection safety, release pacing,
  transcoding, image processing, article matching and chapters. Install Mutagen
  to exercise ID3 chapter embedding.

## Known rough edges

* Reader attribution comes from Commons metadata (Artist/uploader); a
  minority of files credit "a Wikipedia volunteer".
* `itunes:duration` and enclosure length are exact, but apps showing chapter
  titles will show caption text truncated to 80 chars.
* Vote totals are honest-effort, not tamper-proof (see above).
* Archive search results link to permanent episode pages. Listing pages
  show 25 episodes by default. Use the MP3 link for direct audio.

## Licensing

All project code is available under the [MIT License](LICENSE). Original
non-code material without a prior license is available under
[CC BY-SA 4.0](LICENSE-CONTENT.md). Existing licenses and third-party credits
remain in effect. Each podcast episode links to the sources for its media.
