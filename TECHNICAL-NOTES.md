# How SpokenPod finds, prepares and restores recordings

Start with the [README](README.md) for installation and [migration guide](MIGRATION.md)
for moving a running instance. These notes explain the decisions behind the pipeline
and the checks we used during the December 2026 recovery. The counts describe that
recovery. A new installation will have a different catalog.

## Where the recordings come from

Commons supplies the audio. The category scan asks the MediaWiki API for
`list=categorymembers` on `Category:Spoken English Wikipedia` with `cmtype=file`.
Process up to 500 results per request and follow continuation tokens. The inventory
stage uses `prop=imageinfo` in batches of 50 to estimate storage and build a duration
distribution before downloading audio. Keep the Commons page ID as the key so a
change in a display title leaves the episode's identity intact.

### Matching an article

Read `resolve_article_evidence` in [spokenpod.py](spokenpod.py) when adding a source.
The resolver keeps the selected title, its source and any conflicting evidence.
A row can have both a selected title and a review flag.

| Priority | Evidence | Decision |
| --- | --- | --- |
| 1 | Commons file description | Use a named article verified on English Wikipedia. Preserve an explicit revision ID separately. |
| 2 | Commons `prop=globalusage` | Prefer a single English Wikipedia title. If a unique Wikidata match and a verified filename agree on another title, those two win together. |
| 3 | Wikidata spoken text audio (P989) | Query the Wikidata Query Service. Require one item and one English article title. |
| 4 | Filename | Derive a candidate from the recording name and verify it against English Wikipedia. |
| 5 | Wikipedia's Spoken Articles index | Use a single verified article from the index when stronger sources leave the title unresolved. |

For example, a sound file used on a list page may actually be a reading of one
entry on that list. A matching P989 claim and filename can correct the link.
The discrepancy stays in the audit evidence. An unavailable service also has
a different meaning from a successful lookup that found no match.

Prefer an explicit Commons `oldid`. Otherwise look up the revision current
at the recording date, falling back to the first upload time. Treat inferred
dates as estimates. Fetch the rendered revision with `action=parse` and
`oldid` when available. The article revision fixes the image references.
A Commons contributor can still replace the underlying image later.

Use part numbers and overrides for irregular multipart names. To detect a
second encoding of the same performance, first check descriptive metadata,
then compare local Chromaprint fingerprints from up to the first 120 seconds
with `fpcalc`. Two volunteers can read the same article independently.

## Preparing the audio

Verify the source size and SHA-1 against the catalog before encoding. If a file
has changed during recovery, query the Commons upload history with
`prop=imageinfo` and `iiprop=sha1|url`, following continuation as needed.
Fetch the archived version that matches the saved hash and verify it again.

The production settings in `transcode` correspond to this audio-only example.
Use a new output path. The pipeline also sets metadata and checks the result
with ffprobe before promoting the temporary file.

```sh
ffmpeg -nostdin -n -i "$source" -vn -ac 1 -ar 44100 \
  -af 'loudnorm=I=-16:TP=-1.5:LRA=11' \
  -codec:a libmp3lame -b:a 96k -id3v2_version 3 -f mp3 "$output"
```

At 96 kbit/s, mono speech takes about 720 kB per minute or 43.2 MB per hour
before tags and artwork. This made it practical to prepare hundreds of hours
privately. Publication can still need network access for article checks and images.

Single-pass loudness normalization aims for −16 LUFS integrated, a true peak
of −1.5 dBTP and a loudness range of 11 LU. Measure the result to find outliers.
In 66 matched August recordings, the median was −17.0 LUFS and one reached
only −31.6 LUFS. All 66 matched their restored counterparts to 0.1 LUFS.
The recovered history documents the storage estimate and settings. It does
not establish a listening trial or a comparison of one pass against two.

```sh
ffmpeg -nostdin -v error -xerror -i "$mp3" -map 0:a:0 -f null -
ffmpeg -nostdin -i "$mp3" -map 0:a:0 -af ebur128 -f null -
ffmpeg -nostdin -v error -i "$mp3" -map 0:a:0 -c copy -f md5 -
```

The commands check decoding, measure loudness and hash the compressed audio
stream respectively. Run the third command before and after any tag-only repair.
A changed stream hash means the repair needs investigation.

During recovery, only 6 of 66 encoded audio streams matched the August copies
byte for byte. The FFmpeg version had changed from 4.3.9 to 5.1.9 and the
LAME package revision had changed too. The difference is consistent with an
encoder change. Matching loudness alone cannot prove identical content.
Keep original MP3s, hashes and tool versions if exact reproduction matters.

## Reader credits, chapters and images

A Commons Artist field can contain both the speaker and the article authors.
`reader_from_artist` extracts the speaker, preserves the display name in a
piped link and strips prefixes such as `w:en:User:` and trailing account links.
Enrichment falls back to the uploader and then a volunteer credit. An uploader
credit can be an imperfect proxy for the speaker.

With Mutagen installed, publication refreshes the ID3v2.3 text frames from the
current catalog. This matters after a recording has spent months in staging.

| Frame | Value |
| --- | --- |
| TIT2 | Episode title, falling back to the Commons title |
| TPE1 | Reader credit |
| TALB / TPE2 | Show title and show author |
| TCON | Podcast |
| APIC | Square cover at the top level and a separate JPEG inside each illustrated chapter |
| CTOC / CHAP | Ordered chapter IDs and individual start and end times in milliseconds |

The default image settings select up to 12 candidates with a 100 px minimum.
The pipeline requests Commons thumbnails, produces 800 px wide slides and
uses the first successful image for a 1400 px square cover. Episodes marked
explicit skip image chapters. Keep the Commons source link and caption with
each picture and check the original licensing terms.

The slides advance at equal intervals. Slide number `i`, starting at zero,
begins at `duration × i / image_count`. A 30-minute episode with six pictures
changes every five minutes. These times mark pictures rather than spoken
section boundaries. The ID3 frames, chapter JSON and web player's
`data-chapters` share that timing. Test seeking backward as well as forward
and verify that the caption and source link change with the image.

### Why pictures stopped appearing

In September 2026, rendered pages started returning thumbnail links on
`thumb.wikimedia.org`. The previous filter recognized only
`upload.wikimedia.org`. A scan of 209 published episodes lacking artwork
found 128 with newly recognized candidates, 80 with none under either rule
and one with candidates under both. The first repaired episode, Abraham
Lincoln, gained 12 chapter pictures and a cover with its audio stream intact.

The fix permits HTTPS on the new host only under `/wikipedia/commons/thumb/`.
The existing upload host stays limited to Commons paths. Image downloads
reject redirects and the audio rules are unchanged. Monitor candidates,
successful downloads and embedded pictures separately. A sudden run of zero
candidates deserves investigation even when the daily job reports success.

## Release pacing

The example configuration freezes the archive center at 954 seconds (15:54).
Place ongoing series first. Alternate from the longest work at or below that
center to the shortest work above it, moving outward. Use combined runtime
for multipart works and keep parts in order. Unknown lengths go last.
Preserve the saved queue positions during migration.

Eligible new uploads publish promptly. Each release adds its full duration
to a persistent balance. The daily archive run debits 30 minutes once per
accounting date. Archive releases resume only when the balance is negative.
A 90-minute credit therefore becomes 60, 30, 0 and then −30 minutes across
four daily debits. The first three days have no archive batch. Repeating
a run on the same date adds no extra debit. After initialization a missed
day creates no catch-up burst.

Content checks can hold a recording for review. New uploads bypass the short
archive duration check. A human can approve clean or explicit publication or
exclude a flagged recording. Keep those decisions when restoring the queue.

## Feed identity and the public site

Submit the direct source feed and record directory IDs separately. During an
outage, compare the source, a cached feed and the public listing before
changing any submission. A stale proxy copy can help reconstruct an earlier
feed. Keep the show GUID and the original subscription URL.

Each item uses `spokenpod-commons-<pageid>` with `isPermaLink="false"`.
Preserve item order, GUID, publication date, episode link and complete
enclosure URL including any OP3 prefix. Set enclosure length to the final
file size. These checks reduce the risk of duplicate episodes. Individual
apps may still download changed media again.

The first listing is at the site root. The default is 25 episodes per page,
with older listings at `page/2/` and onward. Search results link to
`episodes/<pageid>/`. Preserve retired aliases and old MP3 URLs used by
cached feeds even when a duplicate has been removed from current listings.

Check RSS, MP3 and JSON MIME types against [the Apache configuration](apache-podcast.conf).
Request a byte range and verify a 206 response and the expected Content-Range
for seeking. The example caches MP3s as immutable for a year. Listeners with
existing copies may keep the original artwork indefinitely.

### Votes and comments

The optional [social API](social_api.py) keeps a separate SQLite database.
A unique pair of episode ID and browser token lets a voter change a vote
without adding another. Clearing local storage or changing devices can create
another identity. Hourly limits use a salted, truncated hash of the IP address.
Back up the salt privately with the configuration.

With pre-moderation, new comments stay pending until approved. The public
endpoint returns approved comments only. Check pending and public counts
separately. A feed rebuild cannot recover community data.

## Recovery checklist

1. Pause writers. Back up both SQLite databases consistently, the private
   settings, the staged backlog and the complete public media tree. Save a
   file inventory and checksums separately. An MP3 moves out of staging at
   publication, so the web directory can hold its only copy.
2. Capture a reference feed and old paths before rebuilding. Include retired
   media, chapter files and aliases that no current feed lists.
3. Restore media in a scratch tree. Verify source hashes, decode the MP3s,
   inspect core tags, count embedded and external pictures, then compare
   audio streams for tag-only edits. Keep originals for rollback.
4. Check the destination before any deployment. Preview deletions with
   `rsync --dry-run --itemize-changes` and the intended sync options. Test
   guards in scratch directories. Replace validated files atomically on
   the same filesystem and record final sizes.
5. Use `rebuild` for the feed, chapter JSON, listing pages, permalinks and
   search index. Hold the code, settings, database and media tree fixed
   to test repeatability. A published row missing its MP3 is logged and
   omitted. Compare the resulting item count with the reference.
6. Diff every item's identity fields and check each enclosure length.
   Verify HTTP responses, range requests, artwork and playback independently.
   Check the schedule, moderation decisions and community data before
   resuming a single scheduler. Retain the before-and-after records privately.
