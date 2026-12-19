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
  Requires `spokenpod_store.py`, `spokenpod_qc.py` and `spokenpod_discovery.py` alongside the main script.
* `spokenpod_qc.py` performs recording checks. `spokenpod_store.py` keeps
  their results and discovery decisions in the private SQLite catalog.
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
* **Article imagery** uses the linked article revision when available.
  A precise recording date or the first Commons upload time supplies a fallback.
  The pipeline downloads eligible Commons images and serves local copies.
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

## Install on a new host

Install the [requirements](#requirements) first.
These steps assume a fresh Debian-style host with an existing HTTPS Apache
site and a regular account for the pipeline. Run them from the repository
root as that account. Use [the migration guide](MIGRATION.md) to move an
existing show. The site-specific `deploy-latrian.sh` also changes a landing
page and cron settings. Review it separately before considering reuse.

### Set up the program and data directories

```sh
pipeline_user=$(id -un)
sudo install -d /opt/spokenpod /etc/spokenpod
sudo install -d -o "$pipeline_user" /var/lib/spokenpod /var/www/podcast /var/www/podcast/art
sudo install -m 0755 spokenpod.py spokenpod_store.py spokenpod_discovery.py spokenpod_qc.py spokenpod_admin.py social_api.py \
  cron-dispatch.sh prepare-backlog.sh /opt/spokenpod/
sudo install -m 0644 assets/cover-podcast.jpg assets/favicon-16.png \
  assets/favicon-32.png assets/apple-touch-icon.png /var/www/podcast/art/
sudo install -m 0644 assets/favicon.ico /var/www/podcast/favicon.ico
sudo install -o "$pipeline_user" -g www-data -m 0640 config.example.ini /etc/spokenpod/config.ini
```

The last command initializes a new configuration. It would overwrite an
existing one. Edit `/etc/spokenpod/config.ini` before the first run.

- Set `base_url` to your own HTTPS site, for example
  `https://podcast.example.org/podcast`. The example file names the original
  deployment. Replace its address, title, author, maintainer credit, artwork
  and source contact with your own.
- Choose the accounting time zone and review the content settings. The
  dispatcher runs at fixed UTC times independently of this setting.
- Generate a unique social salt with `openssl rand -hex 16`. Replace
  `CHANGE_ME`, keep the file private and preserve the salt across moves.
  The sample below includes the optional votes and comments service.

### Initialize and check the installation

```sh
python3 /opt/spokenpod/spokenpod.py selftest
python3 /opt/spokenpod/spokenpod_admin.py --selftest
python3 /opt/spokenpod/spokenpod.py -c /etc/spokenpod/config.ini init
sudo install -d -o www-data -g www-data /var/lib/spokenpod/social
sudo -u www-data python3 /opt/spokenpod/social_api.py -c /etc/spokenpod/config.ini init
sudo -u www-data python3 /opt/spokenpod/social_api.py -c /etc/spokenpod/config.ini selftest
```

The Apache fragment includes WSGI directives for the social service.
For a static-only site, disable the social settings, omit the social setup
and remove the WSGI section from your local copy of the fragment.
For a shared server, scope the configuration to the intended virtual host.
For a dedicated server with the social service enabled, use the following.

```sh
sudo a2enmod headers expires wsgi
sudo install -m 0644 apache-podcast.conf /etc/apache2/conf-available/podcast.conf
sudo a2enconf podcast
sudo apache2ctl configtest && sudo systemctl reload apache2
```

### Prepare and publish

Inspect the inventory and storage estimate first. Preparation downloads and
encodes the archive in private storage and may run for a long time.

```sh
python3 /opt/spokenpod/spokenpod.py -c /etc/spokenpod/config.ini inventory
/opt/spokenpod/prepare-backlog.sh
```

Review the proposed public URL, queue and content decisions. When ready to
publish, run `python3 /opt/spokenpod/spokenpod.py -c /etc/spokenpod/config.ini run`.
Check the feed, episode pages, art and audio on your own domain.

### Schedule one publisher

Install [crontab.example](crontab.example) in the pipeline user's crontab
on one machine. Preserve unrelated entries. Each job must occupy a single
physical line. The dispatcher checks UTC twice an hour, refreshing every two
hours at minute 17 and running the daily archive job at 15:47 UTC.

```cron
17,47 * * * * /opt/spokenpod/cron-dispatch.sh >> /var/lib/spokenpod/cron.out 2>&1
@reboot /opt/spokenpod/prepare-backlog.sh >> /var/lib/spokenpod/prepare.out 2>&1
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

SpokenPod excludes pronunciation clips identified by the Commons description
or by an explicit pronunciation filename on a recording under ten seconds.
It also excludes numbered English Wikipedia audio templates.
The source check applies to new and archived files. With review enabled,
other recordings under ten seconds pause for a human check. A published
audit flags suspect recordings for inspection and leaves them online.
The topic of the article alone never identifies a pronunciation clip.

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

As the pipeline user, run `python3 /opt/spokenpod/spokenpod_admin.py`.
The terminal menu covers held recordings, audit findings, evidence, article
links, comment moderation and maintenance. Comment moderation uses sudo to
access the Apache account's database. The console has no public web endpoint.

### Quality storage and upgrades

Quality data lives in `spokenpod.db` alongside the episodes. Back up the live
database with SQLite's backup API or the SQLite CLI `.backup` command. Keep
the MP3s and site assets in the existing media backup.

Before upgrading, stop concurrent workers and close the admin console. Save a
copy of the database and the old `quality/` directory. Install the modules
together. The first catalog open imports legacy records in a single transaction
and verifies each value. Invalid input rolls back the import. Once the
`migration-v1` entry exists in `quality_state`, old files are ignored. Move
them to the backup after verification. Restore the database, old scripts and
JSON directory together if reverting the upgrade.

| Table | Contents |
| --- | --- |
| `audio_quality` | Loudness, peak, dynamic range, silence and flags per recording |
| `speech_detection` | Commons check time, classification and reason per recording |
| `article_comparisons` | Historical and current revisions, similarity and artwork checks |
| `revision_audits` | Automated audits and individual revision review notes |
| `discovery_candidates` | File-level results keyed by discovery source and Commons ID |
| `discovery_reviews` | Durable Wikidata decisions keyed by recording, item and hash |
| `quality_state` | Inventory snapshots, resumable scan cursors and migration marker |

Columns expose the common report fields. The evidence column preserves
structured details, including source signatures. The episodes table holds
publication status and moderation decisions. To see the stored speech findings:

```sql
SELECT pageid, commons_title, status, classification, reason
FROM speech_detection JOIN episodes USING (pageid)
WHERE classification <> ''
ORDER BY status, pageid;
```

### Quality control

Choose **6. Quality control** to review issues by type, then filter by episode
ID or title. Only the Wikidata listening review has actions. No quality
control action publishes a recording.

* **Text-to-speech.** Review explicit narration credits and speech synthesis
  categories separately from possible matches. The dashboard shows source IDs,
  status and evidence. It checks stored metadata and revisits up to 25 catalog
  files per refresh on a 30-day cycle. Flagged Commons discoveries appear
  outside the ordinary lead lists. These are metadata checks. Unmarked audio
  can still be synthetic. With `exclude_speech_synthesis` enabled, both
  definite and possible synthesis pause in Content moderation. The same
  check protects immediate uploads and the daily archive selection. Approving
  a held recording applies to its reviewed audio hash and evidence. A different
  hash or changed finding requires review again. Unrelated approvals do not
  bypass this check. Existing published and excluded files stay unchanged.
* **Revision evidence.** The publisher checks recording-template identifiers
  and direct recording links against English Wikipedia's article title,
  namespace and media upload timestamp. Conflicting links and comparison URLs
  cannot establish an exact revision. Date estimates are labeled separately.
  The refresh job checks up to ten published Commons records per run, revisiting
  each after 30 days. Corrections to published records require review.
* **Audio.** FFmpeg measures the entire MP3 after encoding and after the final
  tags are written. Check integrated loudness outside −23 to −12 LUFS, true
  peaks at or above −0.2 dBTP, durations below ten seconds and long silences.
  Segments at or below −50 dB lasting at least three seconds count toward silence.
  Review a gap of ten seconds or total silence above 20%. High true peaks
  warrant listening. They do not prove audible clipping.
* **Article changes.** Each refresh checks up to five articles, revisiting
  results after 14 days. Public episode pages compare pinned revisions of the
  same Wikipedia page. The match is twice the number of shared five-word
  phrases divided by the total phrases across both texts, counting repetitions.
  Tables, references and navigation are filtered. Below 75% the page highlights
  substantial change. This measures text overlap, not narrator accuracy.
  Fewer than 40 words on either side suppresses the score.
* **Discovery.** A daily index comparison and a weekly walk of English
  Wikipedia's Spoken articles category find possible additions. The scan
  resumes over several refreshes. Commons redirects and known page IDs are
  checked before listing article-side candidates. A heuristic lead needs
  at least 500,000 bytes and a filename signal. Curated matches bypass this
  size test. These filters only affect the dashboard. A separate weekly
  pass checks both inventories in batches of up to 30 files per refresh,
  including small recordings. Automatic archive enrollment requires an exact
  spoken template link and an unambiguous matching index entry, a descriptive
  narration credit, known license, and at least 90 seconds of audio. Synthetic
  signals, multipart links, title collisions and duplicate hashes block
  automatic enrollment. Review other candidates individually.

  The `archive_sources` table records provenance. Its reference revision
  identifies the article at discovery time and is separate from the recording's
  historical revision. Category removal leaves these archive entries in place.
  Changes in file hash or license stop preparation. Run the normal private
  `prepare` command for bulk imports. Refresh prepares up to one queued work
  when recovered files are waiting and the private worker is idle.
  Center-out ordering and the existing runtime balance govern release.
* **Wikidata listening review.** A separate weekly check uses P989 statements
  qualified as English (P407 / Q1860). It ignores deprecated statements and
  ambiguous mappings. Each refresh verifies up to 20 files against Commons
  metadata and the English article's Wikidata item. The previous report stays
  visible while a new scan runs. Narration evidence, file type, duration,
  license, synthesis signals and duplicates are checked before listing leads.
  P989 can also point to a reading of the work an article describes.

  In admin option 6, open **Wikidata listening review**. Select a recording
  by number, or use `/` to filter by title or ID. The group count shows pending
  recordings. Inside it, P, D and R switch between pending, deferred and
  rejected lists. After selecting a recording, use these actions.

  * **L — Listen.** Open the verified MP3 or original Wikimedia URL in your
    browser. Over SSH on a Mac, Command-click the link. Listen in full and
    compare with the historical article, reader and license.
  * **A — Approve.** Confirm to recheck the source and queue the recording.
    The console supplies the identifiers automatically.
  * **R — Reject** moves the candidate out of the pending list after confirmation.
  * **D — Defer** saves the candidate for later. Use **U** on a deferred or
    rejected entry to return it to pending.

  Decisions are private to Wikidata review. They persist across weekly scans
  for the same Commons ID, Wikidata item and audio hash. A replacement file
  requires a fresh review. The equivalent standalone approval command is

  ```sh
  python3 /opt/spokenpod/spokenpod.py -c /etc/spokenpod/config.ini import-reviewed PAGEID QID SHA1
  ```

  The command rechecks the mapping and exact audio hash and records the item
  in `archive_wikidata`. It only adds an archive entry. Normal screening,
  duration review and the daily budget still apply.
* **Artwork and credits.** Review missing covers with available candidates,
  stored image filenames absent from the recorded revision, possible reader
  issues and newer recordings. File renames can cause false positives.

Run `python3 -m unittest discover` from the
checkout for offline checks. Deploy the pipeline, admin, discovery, storage and QC
modules together. The existing refresh schedule performs
the checks without another daemon or public admin endpoint.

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

## Before submitting to podcast directories

1. Use your own direct feed, for example
   `https://podcast.example.org/podcast/feed.xml`. A later host or URL change is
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
4. Submit the feed to the directories you want to use. Check each listing
   independently before attempting a second submission.
5. If you want download analytics, configure the optional OP3 prefix before
   submitting. Changing the prefix later changes enclosure URLs.

## Moving an existing show

See [MIGRATION.md](MIGRATION.md) for the original deployment procedure and
[Technical notes](TECHNICAL-NOTES.md) for recovery checks. Adapt account
names and paths to your own host. Use a consistent backup of both databases,
the complete public and staged media trees, the private configuration,
the exact source version and the site configuration. Verify free space first.

Stop writers before the final transfer. Start the destination with scheduling
disabled. Preserve the subscription URL, show GUID, item GUIDs, publication
dates and enclosure URLs, including redirect prefixes. Test the new host and
compare every item before enabling one scheduler. Retain the old site's
rollback copy and keep its scheduler disabled.

If the feed must move, plan permanent redirects, configure the
`[migration]` setting `new_feed_url` where applicable, rebuild and verify the
feed, then update the relevant directories. Keep old links working. Stable
identifiers reduce duplicate risk but individual clients may still download
files again.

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
  archive drip. By default, recordings flagged for synthetic speech wait for
  moderation. Setting `[source] exclude_speech_synthesis = false` disables
  new speech holds without changing previously recorded decisions.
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
