# AGENTS.md

music-sync - keeps a personal music catalog in soma and materializes
smart playlists in Spotify from rules over that catalog, deployed on Modal.
Seeded from Spotify GDPR export zips in `data/raw/` (gitignored personal
data - NEVER commit anything under `data/`).

## Architecture rule (the one that matters)

**Business logic lives in `src/core/` as plain Python with NO Modal imports.**
Only `app.py` imports `modal` - it is the deployment shim (image, secrets,
cron, endpoints). This keeps the logic portable: the same `core` package
runs in tests, locally, or on any future platform.

- One cron ticks every minute. Each tick spawns `capture_drain`, the **live lane**:
  deliver accepted captures, poll recent likes, sort whatever arrived. Every tenth
  tick also submits the serialized `worker`, which starts a **sync** when the last
  one started 55 minutes ago or more, or continues an unfinished one.
- **Two lanes write the same playlists** (`core/lane.py`). The live lane announces an
  edit, then checks for a pending sync that rewrites playlists; the sync retains its
  pending intent, then checks for edits newer than its observation. One of them always
  steps back: a held song waits, an overtaken sync plans again. Never add a Spotify
  playlist write to either lane outside that order. Album swaps wait
  for a running sync (`lane.syncing`): a like count that moves mid-read fails it, and
  every swap makes it plan again.
- **Sorting** (`core/sorting.py`): capture leaves a marker per song under
  `music-sync/sort-queue/`; the live lane looks up its genres and year, evaluates the
  same rules and adds it on top of every match. A rule that needs a genre or year waits
  for the lookup, with backoff. An add with an unknown outcome is never repeated. Exact
  positions, removals and anything left over belong to the sync.
- **Album versions** (`core/versions.py`): the owner wants the original album's copy of
  every song: album, special edition, EP, single, compilation, in that order. Every way in
  leaves a marker under `music-sync/version-queue/`: Shazams and likes from capture; from
  the sync, new likes and curated songs, songs agents added, and once a month recent
  releases that had no album yet. The live lane looks each up. The same ISRC (listed
  within five seconds), or the same song on a regular album within two seconds, is swapped without asking: archive the state,
  like the new copy, replace it in place in playlists, then unlike the old copy. A longer
  or shorter album version becomes one Soma review task. Remixes, live and acoustic takes
  never match, nor do samplers, remix releases, or an album newer than the compilation
  the song came from. The original like date is kept (`versions.carry`), and a like whose outcome
  is unknown is never sent again. Shazam history stays on the recording that was heard.
  `songs.release_type` / `release_reason` record the result, and a song an agent added gets
  its title, artists and album here, since the sync only describes liked and playlist songs. Owner answers and
  `playback_preferences` pairs always win. The existing library changes only through
  `just versions scan`, `report`, then `picks` with what the owner approved.
- **Soma first** (`core/capture.py`): a delivery saves the song, its Shazam or like and
  their provenance before it asks Spotify for anything, so a Spotify failure loses no
  fact and the next sync can place the song. The membership row follows the confirmed
  add. An origin edge for a song the catalog already holds is create-only, so a retry or
  a repeat Shazam never rewrites `created_row`.
- **Two routes to Spotify**, one interface (`spotify_client.connect`). The owner's
  workspace reads and writes through the web player's private endpoints with its own
  browser session (`core/web_client.py`, `core/web_session.py`, ported from
  [spogo](https://github.com/openclaw/spogo)): no developer quota applies there. The
  official API (Music Sync's own developer app and OAuth grant) keeps new
  playlists, covers and unfollows, serves every other workspace, and takes over when the
  web route definitely changed nothing. A web write with an unknown outcome (5xx,
  timeout) is raised, never sent again by either route. The owner approved this route
  knowing Spotify's user guidelines forbid automation: keep its traffic low (cached
  tracks, cached session, at most 8 parallel reads) and never add a scrape to it.
- The web session is a dedicated sign-in, stored only as `SPOTIFY_SP_DC` / `SPOTIFY_SP_T`
  in the project's ENV item; the opened session is Fernet-encrypted at
  `music-sync/spotify-web-session.gz`, and track facts are cached in
  `music-sync/spotify-tracks.json.gz`. Never reuse another browser's cookies, a terminal
  client or another service's credentials. A failed session or a web 429 closes the `web`
  gate (15 minutes or more); refused cookies also raise a flag on every sync.
- A playlist's web `revision` equals the official `snapshot_id`, and web edits are atomic
  against the revision just read, so a replacement or a removal is one request.
- New flag batches require the workspace’s `flags_task_config` Soma binding.
  Title, project defaults, columns and open statuses stay in the workspace.
  `soma_flags.py` retains per-workspace notification batches in the existing
  project-owned R2 recovery bucket under `music-sync/flag-tasks/`. Conditional
  notes appends merge only after definitive conflicts; unknown write outcomes
  require retained marker evidence. A compact batch only replaces the active section,
  so an uncertain one merges again into the current row, or a new task once closed. Never discard an ambiguous batch or replace
  completed/deleted target identities. The serialized worker owns all recovery.
  A changed hub URL (a rename) is adopted only once every retained batch was
  delivered; undelivered batches for another URL stop delivery. Soma tasks show
  one app-managed active section above the retained notes. A successful complete
  observation resolves absent issues, while partial reports can only add or
  refresh issues. Historical batches remain in the recovery store.
- Reconcile, legacy capture and capture-client issue/revoke use Modal proxy
  auth (`Modal-Key` + `Modal-Secret`). The consumer capture endpoint is public
  at the Modal edge and requires an app-issued capture-only Bearer token. Only
  its SHA-256 hash is retained; each client can be revoked independently. The
  capture drain rechecks active status before delivering, so a revoke blocks
  queued work (`status: rejected`).
- `just clients issue "<device>"` (scripts/capture_clients.py, operator Modal
  auth) issues a client and prints an enrollment link to the static
  `capture-enroll` page, which hands the fragment-borne URL and token to
  `offlineshazam://enroll`. Onboarding another device or person = that link.
- Cron: Modal is the PREFERRED home for schedules - but the Starter plan
  allows **5 deployed crons across ALL apps**, so track the budget. Overflow
  goes to GHA cron or CF Cron Triggers.
- **Cron and mutating manual reconciliation require `RECONCILE_ENABLED=1`.**
  The manifest carries the field; provisioning initializes it to `0`. Explicit
  dry runs are allowed while disabled; capture is independently authorized.
- Every mutating endpoint synchronously calls one `worker.remote(...)` with
  `max_containers=1` and `@modal.concurrent(max_inputs=1)`. Keep the full
  read/archive/plan/apply cycle inside it; endpoint container caps alone do
  not serialize different functions. FastAPI is a production dependency.
  The one exception is consumer capture (accept-and-queue, like Synapse's
  receiver): the `capture-consumer` ASGI app validates auth and payload, stores
  the capture in its receipt plus an empty marker under `music-sync/capture-queue/`
  and answers 202 without Spotify or hub I/O; `GET /<capture_id>` reports its
  status. `capture_drain` (its own function, one container, one input; started
  after each accepted capture, by status reads that find one due and by the
  every-minute cron) delivers markers oldest first through the synchronous
  `deliver` step, outside the worker. When the hub advertises bounded row queries,
  capture reads inbox/curated playlist definitions and only the songs, memberships
  (including deleted curation) and observation evidence for the selected recording
  and live inbox. Evidence uses indexed equality slices in four-item read batches;
  the generic row-query API excludes provenance. Capture never opens the broad mirror
  cache on this path. Older hubs retain incremental mirror reads without writing
  the worker's shared cache. The drain waits, without any Spotify call, while a sync is rewriting playlists or a
  replay or package checkpoint exists (`lane.held`). A limit on playlist adds stops the
  queue; a limit on another endpoint group holds only the capture that needs it. While
  playlist reads are limited the catalog stands in for the inbox. It rechecks a
  `no_match` daily for at most seven completed checks, then retains reason
  `unavailable` with no retry, cancels its still-open task and removes the queue marker
  after task retirement succeeds. Repeated capture POSTs cannot requeue it. Rate limits
  and transport errors do not count as no-match checks. It backs other failures off from 1 minute to 1 hour (honoring
  any Retry-After). A `no_match` files one create-only "Reconcile capture: TITLE -
  ARTIST" Soma task (`soma_flags.open_capture_task`, ID from workspace/client/capture,
  no reminder) through `capture_task_config` (env `CAPTURE_TASK_CONFIG`, the ENV item's own
  Soma tasks binding with no project relation, since a capture is not Music Sync
  project work; falls back to `flags_task_config`), records
  its `task_id` on the receipt and in `GET /<capture_id>`; when a later check adds the
  song, `close_capture_task` appends the outcome and completes a still-open task
  (status and `ai_completed` only: Reflex stamps the close date; an owner-closed one is
  left alone). The marker stays until that close succeeds. A capture can land while a reconcile is still reading; the
  next reconcile observes that membership.
- **Spotify limits** (`core/quota.py`): a quota 429 (`QUOTA_EXCEEDED`, or a wait over
  30 s) closes only its endpoint group's gate, `music-sync/spotify-gates/<group>.json.gz`;
  any other 429 closes the shared gate, `music-sync/capture-spotify-gate.json.gz`. Every
  client comes from `spotify_client.connect`, which refuses a request behind a closed
  gate and counts the rest under `music-sync/spotify-usage/<day>/<live|sync>.json.gz`.
  These gates and counts cover the official API only: `quota.retry_at` reports nothing
  held while the web route is open.
  Sync reads stop at `sync_daily_requests` per UTC day. A shorter cooldown never
  replaces a later one: gates are extended with R2 ETag conditional writes; definite
  conflicts re-read before retrying. A sync that meets a closed gate returns its
  absolute `retry_at` without Spotify calls or duplicate flags. Dry previews report a
  newly observed cooldown without persisting it.
- `writes=False` selects observation-only planning before enforcement. Import
  actual liked values and full memberships; never persist hypothetical New songs arrangement,
  auto-like, rule or expiry changes during review. Pending curation intents
  survive observation imports in the owning app recovery store.
- Every Spotify mutation flow archives its pre-write pull, including capture
  and observed library changes (a pull identical to the last archived one is not
  archived again). Raw pulls belong to Soma and are uploaded
  through `/v1/files/` under `raw/spotify-pull/` and `raw/spotify-capture/`
  (playlist covers under `raw/spotify-covers/`) using the scoped hub token. This is an
  approved shared-service contract; no Soma R2 credentials reach this app.
  Recovery state belongs to this project's `music-sync-state` R2 bucket.
  Operational logs belong there under `music-sync/logs/`. For historical
  references, `manifests/soma-archive-migration.json` maps old Soma keys to
  the project-owned objects and their checksums.
  Capture-client hashes live at `music-sync/capture-clients.json.gz`; durable
  delivery state lives below `music-sync/capture-receipts/`, keyed by client
  and capture UUID. A selected Spotify track with a valid ISRC, track ID and
  URI is stored there before side effects and replaced by the success receipt
  only after completion. Incomplete selections remain unstored and retryable.
  Both use the supported `core.archive` R2 abstraction.
  Consumer responses bind `spotify_outcome` to `capture_id`: `not_added` means
  this capture never crossed its Spotify-attempt marker; `unknown` means an
  attempt may have taken effect; `added` means an acknowledged add or observed
  inbox membership. Persist `unknown` before Spotify and `added` immediately
  after acknowledgement. Retain known outcomes through catalog failures;
  legacy incomplete receipts are unknown (and queue as such on their next
  POST). HTTP errors alone never prove an add failed. A repeated POST of the
  same capture answers its current state: 202 while queued (Retry-After when a
  retry time is known), the delivered receipt (200, `ok`, `isrc`, `spotify_outcome:
  added`) once added, 422 `no_match` with Retry-After until the daily recheck;
  confirmed adds remain silent even when catalog maintenance
  needs retry. Never log exception locals containing settings or credentials.
  R2 pending intent lives at
  `music-sync/pending-reconcile.json.gz`, outside raw-backup lifecycle rules.
  Archive credentials require object read and write. A failure stops remaining
  operations and preserves the pending batches; resume before taking a new
  baseline. Do not remove retry evidence manually. Capture cannot overtake a
  pending playlist rewrite. An observation import may resume without enabling writes.
  A resume whose remaining operations are hub-only sends nothing to Spotify
  and runs during a Spotify cooldown.
  The worker's create-only inserts and row pushes wait out transient hub failures (D1 overload).
- Metadata-only replay uses the same pending key with `intent=metadata_replay`.
  Reconcile and capture check pending intent before Spotify setup; replay
  resumes only its own archive key and observation time, through the serialized
  worker. It defaults to dry-run and explicit boolean false permits apply
  without enabling enforcement. It fills existing songs only and checkpoints
  remaining provenance with song patches. Retained source market is used only
  when explicitly present in the archive; otherwise evidence market is null.
- Capture delivery failures log only the cause class, hub operation/status, HTTP service category, overload flag and retained
  Spotify outcome; exception messages and capture payloads stay out of logs.
  `capture_spotify_confirmed` reports delivery duration and receipt age at durable
  Spotify acknowledgement, without capture IDs, names or payloads.
- Consumer capture accepts five required string fields plus an optional ISRC.
  A supplied ISRC is normalized, searched directly and must
  match the returned recording. Without one, capture requires normalized exact
  title and artist identity; it never strips version suffixes or accepts an
  artist-free title match. Exact metadata matches with different ISRCs remain
  unresolved rather than letting Spotify search order choose a recording.
- R2 object reads/writes use boto3's S3 API with bucket-scoped permissions.
  `R2_ACCESS_KEY_ID` is the token ID; the S3 secret is derived in memory as
  SHA-256 of `R2_API_TOKEN`. Only `NoSuchKey` means a missing object; other
  errors stop the flow. Keep the pending key unchanged.
- Hub patches group by exact present keys. Never turn omitted columns into
  nulls. Preserve membership identity and original timestamps as evidence.
- Curated membership is independent of likes; no unlike removal or re-like
  restoration. Full observations feed per-workspace curation state under
  `music-sync/curation/`; commit its baseline only after all apply batches finish.
  First observation never executes the initial like migration. New curation
  auto-like intent persists through imports; unlike-while-curated exceptions
  persist and block later re-likes. Each exception is a `review_item`; with a
  Soma flag binding it is delivered once as its own create-only task row
  (`soma_flags.deliver_reviews`, stable ID, no notification). Unknown playlists
  need classification; duplicate/alias choices need review. Never automatically
  select a duplicate keeper outside an owner-confirmed rollout package.
  Duplicate inbox recordings also hold the New songs arrangement and membership replacement;
  capture still retains recognition history and confirms existing presence.
  Playlist-rule references use `in_playlist_ids_any` / `not_in_playlist_ids`;
  a shared predicate lives in one smart rule and others reuse it with
  `matches_rule_ids_any` / `not_matches_rule_ids` (cycles, dangling and
  non-smart references fail for review);
  legacy name references remain readable but ambiguous names fail for review.
- Checkpoint like attempts before sending. A recovered uncertain attempt needs
  positive live evidence; absent likes require review, never automatic re-like.
  Mutating recovery intent without the current policy version is held.
- `Hub.push` adds one UTC millisecond `updated_at` per invocation where absent,
  preserving supplied timestamps and caller rows. Spotify `added_at` and
  `liked_at` are normalized to UTC milliseconds on the wire, including replay.
  JSON objects and arrays pass through to the hub unchanged.
- Reconciliation stamps missing `updated_at` values on copied hub operation
  rows before checkpointing or mutating Spotify/the hub. Pending retries reuse
  those stamps; unstamped pending rows are checkpointed with a stamp before
  submission. Supplied timestamps, including null for hub rejection, and caller
  payloads stay unchanged. Dry runs do not prepare or save timestamps.
- `scripts/preview.py --output <private-path>` is the read-only owning rollout
  interface. It retains full inputs, revisions and exact migration candidates in
  a new local mode-0600 receipt; it cannot apply the migration. Hub reads exhaust
  keyset pages and reject incomplete/repeated cursors. Collection is not atomic.
  Spotify collection requires complete pages and stable totals, rejects repeated
  or foreign continuation URLs, and checks returned offsets. Any failure stops
  before baseline advancement or mutations; a missing page is never an unlike.
  A missing/changed recording identity on a known liked Spotify alias also stops
  collection for review. `scripts/followed_artists.py --output <private-path>`
  exports the complete followed-artist observation with the existing grant;
  no artist import, follow/unfollow, credential change or inferred follow date.
- Changed raw playlist contents produce occurrence-specific provenance rows. They wait
  in `music-sync/evidence-outbox/` (`core/outbox.py`) and go to the hub after a sync in
  create-only 100-row batches, so a slow catalog never holds up music. A batch leaves
  the outbox only when every ID is in the receipt.
  Evidence detail stores the original JSON Pointer, not copied event JSON or
  inferred dates. Raw archive references remain the source of original history.
  Capture raw archives retain accepted request fields and server receipt time;
  never label receipt time as recognition time.
  Recognition events use a workspace/client/capture-ID identity, a retained
  original under `raw/spotify-capture/events/`, and create-only provenance with
  the exact `/event` locator. Retries retain the first original and row timestamp;
  changed payloads cannot reuse that identity. Optional `recognized_at` must be
  timezone-aware; omission means unknown. Legacy requests without a capture ID
  cannot distinguish retries from distinct recognitions.
- Conflicting Spotify display profiles remain for review and do not replace
  existing metadata. Multiple current aliases cannot choose an auto-like target.
- Dry-run responses include structured `planned` actions with recording and
  playlist identity, reason and proposed changes; `applied` is confirmed work
  only. No Spotify, Soma or archive writes occur during dry runs.
- Observed Spotify base fields use `metadata.observation_actions` in reconcile,
  observation import and capture. Display fields retain per-field archive
  evidence (`takeout` / `evidence_of`, timestamp in `detail.observed_at`).
  Album and year form one release pair; an initial partial pair is retained
  without combining it with a later partial observation.
  Playability evidence is per track and market. Missing availability is unknown;
  legacy alias lists alone never authorize a replacement. Capture archives the
  full `resolved_track` with its pre-write inbox items.
- **soma is written ONLY by this app.** Agents and the user write
  Spotify directly (the `spotify_player` CLI via the `spotify` skill, or the
  Spotify app itself) - never soma. The hourly sync is what mirrors
  those Spotify changes into the catalog. Playlist kind/rule/pinned/expiry
  and cover changes go through `just rules` (`core/smart.py`, `core/covers.py`
  in the worker); there is no agent write exception for those columns. Playlist folders
  are the exception (see Playlist folders).
- **Playlist covers** (`core/covers.py`) live in soma: `playlists.cover_file` is
  a retained JPEG at `raw/spotify-covers/<playlist id>/<sha256>.jpg`,
  `cover_sha256` its hash (written together by `just rules cover <id>
  <image.jpg>`, which validates the image and retains it), and `cover_applied`
  is Music Sync's record `{sha256, spotify_url}` of what it last uploaded and the
  image Spotify showed right after. Reconcile plans `set_cover` only when the hash
  differs from `cover_applied.sha256` or the playlist's current image (from the
  playlist listing, compared by image id, not CDN URL) differs from
  `cover_applied.spotify_url`; a playlist without `cover_file` is never touched.
  Applying downloads the file, checks hash, JPEG and Spotify's 256 KB base64 limit,
  uploads (`PUT /playlists/{id}/images`, scope `ugc-image-upload`) and writes the
  result onto the run's remaining playlists row, so the per-op checkpoint keeps
  it. Spotify processes uploads asynchronously: when the image right after is
  still the old one, `cover_applied` holds `spotify_url: null` and the replaced
  URL, and the next run adopts the new image (a hub patch only) or uploads again
  if it never showed. A bad file, a file the hub token may not read (a 4xx: the
  `files:read:raw/spotify-covers/` grant) or a 4xx from Spotify is a flag, never a
  run failure (Spotify 401/403 means re-consent for the scope); 429 and 5xx stop
  the run and the upload resumes. `just rules import-covers [--apply]` seeds `cover_file`
  from each owned, classified playlist's current custom Spotify image (not a
  mosaic or album art), recorded as already applied.
- `archive` playlists are preserved backups: reconciliation, metadata replay and
  rollout packages leave their contents untouched and exclude their observations
  from active reviews. Configure the role through `just rules archive <id>`.
- Observed metadata chooses an unambiguous original album profile when recording
  title/artist identity agrees; marked remasters, deluxe/expanded editions,
  compilations and singles do not override it. When the listings of one recording
  disagree, the saved title, artists, length and album stay and nothing is flagged; an
  empty field takes the chosen listing's value. One exception: a regular album replaces
  a saved single, compilation or special edition, and a special edition replaces a
  single or compilation when it is the only album (`metadata.better_release`). This
  changes the label only, never which listing plays.
  Spotify album release dates and their precision are retained in album evidence,
  separately from `first_year`. Playlist pulls request album type and date precision.
- Smart rules reference playlists by stable ID and are validated against the
  current catalog before the worker writes the row; the hub's
  `playlists-rule-iff-smart` invariant guards the row.
- **Soma holds no rows for a ruled playlist** (`core/shown.py`). Which songs belong in a
  smart playlist or New songs is the view's answer, so `playlist_songs` in Soma carries
  only curated and archive playlists. What Music Sync last left in each ruled playlist
  (it needs that to tell a hand edit from its own) is kept in its own bucket,
  `music-sync/shown/<workspace>.json.gz`, written with ETag conditional updates because
  both lanes write it. `shown.route(settings, hub)` wraps the hub client in the sync,
  capture and sorting, so every `playlist_songs` read and write finds ruled rows there
  and the rest in Soma: never read or write that table through an unrouted client.
  After each full load a sync takes over any live row Soma still holds for a ruled
  playlist (a playlist just made smart, a write that went past the store) and retires
  it there, at most `RETIRE` rows a sync; a playlist made curated gets its rows back in
  Soma. Leaving New songs is the song's own fact, `songs.new_songs_left_at`.
- **One view decides every ruled playlist**: `src/core/playlist_members.sql`. It reads
  the rule JSON on each playlists row, so a rule change needs no reinstall. Soma holds
  it as the view `playlist_members` (id, playlist_id, song_id, position; curated and
  archive playlists pass through their saved rows), and `rules.ranked` runs the same
  text over an in-memory copy of the mirror for the sync, New songs and sorting. Rule
  references nest at most two deep (`rules.MAX_DEPTH`, refused beyond). After editing
  the file, reinstall it from a full Soma device: `soma sql "DROP VIEW IF EXISTS playlist_members"`
  then `soma sql "$(cat src/core/playlist_members.sql)"`. Never decide membership or
  order of a ruled playlist anywhere else.
- The one-time rollout package (`core/package.py`, `scripts/rollout.py`) is
  built from a preview receipt, the owner's decision manifest and a private spec
  kept outside git. Apply needs `confirm` = the package digest, validates every
  precondition against a fresh complete pull before the first write, checkpoints
  under the pending key with `intent=package`, and verifies by readback.
  Spotify deletes playlist items by URI only: a repeated URI is deleted and the
  kept occurrence re-inserted at its final index; every intermediate state is
  precomputed so a resumed run knows where it stopped. Renamed originals are
  untouched rollback copies. Package likes join the curation baseline as the
  app's own; its normalization unlikes leave the liked baseline without
  creating review exceptions, however they were executed. Every Spotify write
  is checkpointed (renames, creations, edit ops, like/unlike chunks); a rate
  limit longer than the client waits stops the run with the exact `remaining`
  actions and keeps the checkpoint, so another client can finish them and a
  rerun of the same package adopts that work without repeating it.
- **New songs** (the one `inbox` playlist, `core/new_songs.py`) holds the
  `inbox_cap` (100) songs that most recently came your way, newest first. A song
  comes your way at the later of `shazam_last_at` and `found_at`; only a song with
  neither stands at `liked_at` (while liked), so a like never moves a Shazamed or
  found song and unliking drops only a like-only song. Reconcile always reads the inbox and plans one `arrange_items` op: applied,
  it re-reads the playlist and edits it into order (see Arrangements), so a resumed
  op simply continues.
  `found_at` is the songs you found yourself: Music Sync sets it to the Spotify add
  time when you first add a song new to the catalog to a curated playlist or New
  songs, and moves it later when you add a known song to New songs by hand. A song
  that leaves New songs (aged out or removed by hand) gets `songs.new_songs_left_at`
  and stays out until it comes your way after that. Its size is the inbox row's own
  rule `{"v": 1, "latest_arrivals": N}` (`just rules new-songs <id> <n>`), falling back
  to `inbox_cap`. A capture inserts at its listening-time position and trims
  by time; the next reconcile settles the exact order.
- `artists_any` matches a song credited to any of the named artists, features
  included, by exact name (the catalog holds artist names, not IDs).
- Smart rules can combine exact MusicBrainz tags and curated playlist
  membership with the other `genre_any` alternatives. Rule-specific
  recording exclusions use `not_isrcs`. A Shazam rule can opt in to
  unliked recordings with `include_unliked`. This changes membership only.
- Opt-in workspace `playback_preferences` project two independently matching
  recordings to the preferred album in a specified regular smart playlist.
  Saved-track and Shazam identities stay attached to their own ISRCs. Require
  a configured Spotify alias, fresh positive market evidence for the preferred
  recording, current playlist items and a matching pre-write snapshot. Unplayable
  songs elsewhere in the playlist, or an unplayable recognized recording, change
  nothing; while the preferred one is unplayable both stay and the playlist keeps moving.
  Hold if another smart rule reads the target list's physical membership.
  Recovery freezes the intended pair and original membership and rechecks
  live evidence before continuing. The operator cannot edit preferences
  through the workspace registry while reconciliation is pending.
- **Smart playlist order**: every smart playlist is ordered newest first by the
  same came-your-way time as New songs (the view's `position`, curated adds applied);
  songs without one follow, newest `first_seen` first, then ISRC. Membership
  rules with `latest_likes: N` instead select at most N liked songs with known
  like dates after all filters, ordered by actual like instant then ISRC,
  descending. `most_played: N` does the same by total play count. Rule references reuse that
  capped set.
  Other smart playlists keep came-your-way ordering. Membership
  (rule, pinned/expiry, duplicate guard) is decided exactly as before. When the
  final order differs from the observed one (removals alone never do), the plan
  adds one `arrange_items` op carrying the observed order as `current`; it covers
  that playlist's `add_item`/`remove_item` (still planned and reported), so new
  matches land at their positions instead of being appended. A playlist holding an
  item without an ISRC is materialized by plain adds/removes and flagged instead.
  The order each smart playlist holds after a run is kept as `smart_orders` in the
  curation state (`reconcile.smart_orders`) and lets the next run reuse it unread.
- **Arrangements** (`actions._arrange`): a first attempt with a planned `current`
  edits from it without reading (marked `attempted` and checkpointed first); the
  inbox op and any resumed op re-read the playlist. Edits are a URI removal, single
  moves and positioned adds (consecutive ones coalesced, 100 per request). When
  they take more requests than both 10 and a full rewrite (one request per 100
  items), the playlist is replaced instead: one replacing write of the first 100,
  then the rest added at their positions, so an interrupted rewrite leaves a
  prefix the resumed op simply appends to.
- **Agents add songs through soma, never Spotify, with exactly these columns**:
  `id` (ISRC), `spotify_ids` ([track id]), `liked` 0, `first_seen` (now) and either
  `found_at` (a song Alex found himself) or `resolves_capture` (the version picked
  for a "Reconcile capture" task's Capture ID). Music Sync owns every other column
  and all of Spotify: reconcile places a `found_at` song; a `resolves_capture` row
  makes the drain (promptly, not at the daily recheck) deliver that capture with
  that recording (`capture.picked_song`, refused unless the Spotify track's ISRC
  equals the row id), recording the Shazam at its listening time, and closing the
  task with a "version picked" note. The capture's status then carries
  `replacement: {title, artist}` (`picked` on the receipt, set by the drain when the
  added ISRC is the pick's), which Cochlea shows. Each sync also calls
  `capture_clients.requeue_picked` with the songs rows naming a capture, so a version
  picked after the seven checks were used up is delivered too (each pick tried once,
  `pick_checked`), and a pick's receipt that lacks `picked` gets it and
  the song's title and artist.
- Recognition events (captures and imported history) each have a retained
  original and one create-only provenance row. An edge whose original is missing is
  skipped and logged (`recognition_original_missing`), never fatal to a delivery. The songs Shazam summary
  (`shazamed`, `shazam_count`, `shazam_first_at`, `shazam_last_at`,
  `shazam_dates_estimated`) is recomputed from those originals, so a retried
  capture never counts twice. Exact times come only from `recognized_at`;
  playlist add dates and receipt times are estimates.
- The worker loads the mirror incrementally through soma's table-pull helper
  (`core/table_pull.py`, vendored verbatim - update by re-copying, never edit):
  one `/v1/cursor` request per quiet round, and every cursor is the mark read
  BEFORE pulling, never the newest row received (a row committed mid-walk would
  be skipped). Songs, playlists and memberships are helper tables; provenance is
  watched, and each song slice re-reads from its held mark only when the table's
  mark moves (a mark behind it re-reads the slice whole). Rows, helper state and
  slice marks live under `music-sync/mirror-cache/` in the recovery bucket; the
  cache is checkpointed after each step and rebuilt weekly. Dry runs never write
  it. Worker calls get 3,600 s; apply stops cleanly 3,000 s into a call and stays
  pending. Worker hub clients retry transient page-read failures twice.
- **A sync reads only what changed** (`core/spotify_cache.py`, state under
  `music-sync/spotify-cache/`): a playlist's items are reused while its `snapshot_id` is
  unchanged; liked songs are brought up to date from the newest page, the total and a tail
  check, with a complete read whenever they do not line up; one fourteenth of everything is
  read again each UTC day, because playability changes without moving either. Archive
  playlists are never read. Finished live-lane edits are replayed onto the cache first.
  Dry runs, observation imports, package apply and recovery keep complete reads. Writes
  record the returned snapshot on the playlists row. An add batch re-reads its playlist
  only when resuming an attempted batch.
- Observation imports (`writes=False`) run in the worker (`observe`), return
  their flags instead of filing them and are allowed while reconciliation is
  disabled. Membership rows keep the earliest `added_at` when a replacement
  alias changes the track ID.
- Metadata backfill uses the hub's derivation API and reuses provenance.
  Only Deezer, MusicBrainz and first_year are enrichment targets; album_year
  remains an observed input. Completion requires actual current rows and source
  proofs, not derived counts. Empty/partial results remain unresolved.
  Confirmation merges incremental pulls by ID with independent inclusive
  server `hub_at` cursors, each the table's `/v1/cursor` mark read before its
  pull (never the newest stamp received). Read proofs before songs and commit both caches and
  cursors only after both reads succeed; evict deleted rows and nonqualifying
  proofs. Any missing stamp keeps that table on full refreshes for the run.
  The operator command supports bounded first_year repair with `--ids-file`
  (JSON array), `--refresh` and `--dry-run`. Refresh requires explicit IDs,
  verifies sole output binding and canonical year consistency, and rejects
  changed inputs/likes or unexpected output without blind retries. Normal
  `complete()` reuse remains unchanged. Expected years follow Derivations:
  int-coercible inputs within 1900-2100 inclusive, minimum accepted value.
  No accepted year means omitted output, never an instruction to clear a value.
  Large refresh previews use 200-row
  song pages filtered to explicit IDs; per-batch reads remain exact-ID scoped.
  Missing/deleted selections abort before writes. Receipts report
  selected IDs and per-row outcomes and stay outside source control. Bounded
  apply flushes partial batch receipts before proceeding, preserving confirmed
  IDs, structured failures and cooldowns if a later batch is interrupted.
  Structured rate limits defer the source immediately; `retry_at` in the
  summary is the earliest Unix timestamp for resuming it. Other sources
  continue, and failed/deferred work never counts as complete.
- `metadata.require_observed_contract` gates fresh and pending mutations,
  capture, replay apply and backfill. All seven Spotify base properties must
  exist without derivation bindings. Dry previews remain available.
  Live cutover is required; this code does not establish remote catalog state.
  Follow `docs/observed-metadata-rollout.md` with deployment/capture downtime
  approval, preserve historical provenance options and leave cron disabled.

## Playlist folders

- The Soma table `playlist_folders` (`name`, `parent_id`) and the `folder_id` of `playlists`
  (the owner's) and `followed_playlists` (Spotify's and other people's: name, owner and
  folder only, never songs) are the one place agents DO write Soma for this app: add, rename, move or soft-delete a folder
  row, or set a playlist's `folder_id`, and the next sync applies it to Spotify. After
  `just rules create`, set `folder_id` (an artist's smart playlist goes in the folder `006db1686397711e`, Artists).
- `core/folders.py` runs after each owner sync, through the web route only (the official
  API has no folders). It compares Soma and Spotify with what both showed last time
  (`music-sync/folders/<workspace>.json.gz`): an edit on either side reaches the other, and
  Soma wins when both changed the same thing. Without that state Spotify is taken over.
- Only folder markers are added or removed and playlists are only moved, checked by
  replaying the edit before it is sent, so it can never unfollow a playlist. A
  playlist leaves the library only in Spotify; the next sync marks its Soma row deleted,
  if the library held it last time. A deleted folder's contents move up one
  level; a missing Soma row deletes nothing. Order is Spotify's.

## Listening history

- `core/plays.py` is apart from both lanes. The cron spawns `collect_plays` (its own
  function) every ten minutes; it only appends to the Soma stream `spotify_plays` and
  updates its tally under `music-sync/plays/<workspace>/`. It never writes a playlist, and
  only the owner's workspace collects. It reads Spotify's official API, since the web
  player route has no such list.
- The tally is `export` (the last loaded Spotify export per track, the whole truth up to
  its `end`) plus `recent` (collected plays, counted only after `end`). Never add the two
  for the same period. The stream is the record; the tally can be rebuilt from exports.
- Append before checkpoint: a lost checkpoint repeats a stream record, never a count.
- `plays.count` runs in the worker before a sync, once per UTC day and after each loaded
  export, and is the only writer of `songs.play_count` / `last_played_at`.
  `songs.itunes_play_count` is a one-time import of old iTunes plays: only an album swap
  writes it (it moves with the song), and the Soma view `song_plays` adds the two.
  `plays.same_song` decides which versions count together; the total sits on one row, so a
  song never appears twice in a `most_played` playlist.
- `most_played: N` in a rule keeps the N liked matches with the most total plays
  (`play_count` plus `itunes_play_count`), in that order
  (ties by ISRC, descending). The live lane never places a song by such a rule.
- Never retain an export's IP addresses: `plays.export_records` drops them.

## Alerts

- **Healthchecks.io carries every alert** (`core/alerts.py`): one check per kind of
  failure, in the Music Sync project of the owner's second Healthchecks account, emailing
  both of the owner's addresses when a check goes down and when it clears. Code notes
  what it saw with `alerts.ok(name)` / `alerts.fail(name, detail)`; the last step of each
  lane calls `alerts.flush`, which pings. A check goes down after `after` consecutive
  failing runs. The check's description on Healthchecks is its `fix` text and the `/fail`
  ping's body is the detail, so the email says what broke, what still works and what to do. Details carry names and
  categories only: never payloads, row values, exception messages or credentials.
- Checks: `live` (the every-minute job ran clean; silence for 15 minutes also trips it),
  `sync` (the owner's hourly sync finished without errors), `signin` (Spotify refused the
  web cookies), `web` (web-route fallbacks), `soma` (a refused or failed hub write in the
  live lane), `capture` (a Shazam delivery failing), `compare` (once a UTC day the newest
  likes are read through both Spotify routes and must agree, read twice before reporting),
  `plays` (listening history not saved for an hour)
  and `spogo` (once a week, a new release of the tool the web route was ported from).
  `live`, `sync`, `plays`, `compare` and `spogo` are pinged on every good run; the others only
  when they recover, plus an hourly keepalive from the sync while they are not failing.
- Streaks and the daily and weekly marks live in `music-sync/alerts.json.gz`. Alerting
  never raises into the work it watches, and with `HEALTHCHECKS` unset it does nothing.
- `HEALTHCHECKS` (ENV item) is JSON of check name to ping URL. A new or changed check:
  edit `CHECKS`, run `scripts/healthchecks.py` with the project's read-write API key
  (operator vault, never CI or runtime) and store its output in the ENV item.
- A push that changes only the ENV item or `.env.tpl` updates the Modal secret but
  Modal skips the deployment ("no changes detected"), so warm containers keep the old
  values: ship a code change with it.
- A fix never starts itself. Sign-in, capture `no_match` and sync flags keep their Soma
  tasks as well.

## Workspaces (multi-user ready, no user database)

- `default` is the operator's own workspace, configured entirely by env
  (`Settings()`), exactly as before. Any other workspace is one entry in the
  `music-sync/workspaces.json.gz` R2 registry (`core/workspaces.py`) that
  overrides the per-user Settings fields (Spotify refresh token, market,
  Soma hub and task bindings, limits) via
  `workspaces.settings_for(base, id)`; the Spotify developer app and R2 bucket
  are shared app infrastructure. `Settings.workspace` names the active one.
- Workspace secrets (`spotify_refresh_token`, `soma_hub_token`) are Fernet-encrypted at rest with `WORKSPACE_SECRET_KEY`
  (ENV item, Modal secret `music-sync`); other fields stay plain. Saving a
  secret without the key is refused, and any save rewrites the whole registry,
  re-encrypting legacy plaintext values for active secret fields. Unsupported stored
  fields are kept opaque and omitted from operator output. Losing or rotating the key means
  re-entering every workspace's secrets.
- Capture clients carry their workspace; the consumer capture runs entirely
  in it (resolve, capture, hub, flags). Pending-reconcile intent is per
  workspace (`archive.pending_key`; default keeps the original key).
- Reconcile: `RECONCILE_ENABLED=1` stays the app-wide switch; the cron runs
  every workspace (`{id: result}`), and a non-default one also needs its own
  `reconcile_enabled` flag. Manual reconcile takes an optional `workspace`.
- **Connect Spotify** (`core/spotify_connect.py`, the `spotify-connect`
  endpoint): `just workspace connect-link <id>` issues a single-use, 7-day
  invite; the person signs in with Spotify and the refresh token lands on
  their workspace. The endpoint's own URL with a trailing slash is the
  redirect URI registered on the Spotify app; Development Mode needs the
  person's Spotify email on the app's user allowlist. No developer script or
  credential is part of a user's approval.
- Onboarding a person: `just workspace set <id>` (their Soma hub and task bindings on
  stdin), send `just workspace connect-link <id>`, then
  `just clients issue "<device>" <id>` for each Cochlea device.

## Layout

```
app.py                       Modal shim: serialized worker, cron and proxy-auth endpoints
src/core/
  spotify_client.py          Spotify Web API client (post-2026-02 Development Mode endpoint set)
  web_client.py              the same methods through the web player's private endpoints
  web_session.py             web player sign-in from browser cookies, persisted queries
  hub.py                     soma hub HTTP client (pull, push, derive)
  table_pull.py              soma's incremental table-pull helper (vendored verbatim)
  mirror.py                  load the mirror (songs, playlists, playlist_songs) from the hub
  metadata.py                pure observed base-field patches and per-field archive evidence
  metadata_replay.py         metadata-only recovery from one retained Spotify archive
  rules.py                   rule JSON validation, description, evaluation through the view
  playlist_members.sql       the view deciding every ruled playlist (also installed in soma)
  reconcile.py                pure diff: (mirror, live) -> list of actions
  actions.py                 apply actions to Spotify and the hub; run log
  flags.py                   deliver retained flag batches to Soma
  soma_flags.py              Soma flag batches and quiet review rows
  capture.py                  /capture: resolve a Shazam result, add to inbox, record the edge
  lane.py                     how the live lane and the sync step back for each other
  sorting.py                  one new song into every smart playlist it matches
  versions.py                 the album version of every song that comes in
  plays.py                    listening history: collect, count, load exports
  folders.py                  playlist folders, kept the same in Soma and Spotify
  quota.py                    Spotify limits per endpoint group, daily request counts
  spotify_cache.py            what Spotify last returned; reads only what changed
  outbox.py                   provenance rows waiting for the hub
  shown.py                    what Spotify last showed in ruled playlists, kept out of Soma
  alerts.py                   Healthchecks.io checks: what each means, when it pings
  curation.py                 liked/curated transitions, auto-like intent, unlike exceptions
  history.py                  occurrence evidence for changed playlist contents
  recognition.py              recognition events and the songs Shazam summary
  smart.py                    supported playlist kind/rule configuration
  covers.py                   playlist covers retained in soma, applied by reconcile
  package.py                  one-time rollout package: build, simulate, apply, verify
  workspaces.py               per-person Settings overrides in the R2 registry
  spotify_connect.py          Connect Spotify invites + OAuth code exchange
  capture_clients.py          capture-only credentials and idempotent delivery receipts
  config.py                  Settings (env vars only)
  model.py                    dataclasses shared across core
  archive.py                  raw files via soma, recovery via project-owned R2
scripts/
  provision.py                R2 field minters + atomic, memory-only Modal token batch
  sync_secrets.py             push .env.tpl -> Modal secret store
  spotify_auth.py             mint/re-mint the default workspace's Spotify refresh token (local loopback)
  workspace.py                operator CLI for workspaces (`just workspace ...`)
  rules.py                    playlist kinds, rules and covers (`just rules ...`)
  preview.py                  read-only dry-run receipt (local or `--remote`, optional `--package`)
  rollout.py                  observe / package build+apply / recognition import (receipts stay private)
  capture_clients.py          capture client issue/revoke (`just clients ...`)
  healthchecks.py             create or update the Healthchecks.io checks from core/alerts.py
  backfill_derive.py          enrichment backfill through the hub derivation API
  plays.py                    load a Spotify listening-history export
  versions.py                 library lookup and owner answers (`just versions ...`)
  followed_artists.py         read-only followed-artist receipt
tests/                        pytest
```

## Stack

uv · pydantic-settings (env config) · httpx · boto3 (R2 S3) · structlog · pytest · ruff.
Config comes from env vars only: Modal Secret in the cloud, `op run` locally.
`.env.tpl` is the canonical secrets manifest (op:// refs, committed).
Instantiate `Settings()` inside functions, never at import time.

## Commands

Standard verb set (see global AGENTS.md) - the justfile is the interface,
not a script catalog; one-offs go in `scripts/` and run directly.

| Command | Purpose |
|---|---|
| `just dev` | Live-reload dev against real Modal infra (`modal serve`) |
| `just test` / `just check` / `just fmt` | pytest / ruff read-only / ruff fix |
| `just logs` | Stream deployed-app logs |
| `just sync-secrets` | Push `.env.tpl` → Modal secret store |
| `just deploy` | test + sync-secrets + `modal deploy` (CI deploys on push to main) |
| `just rules <action>` | Playlist kinds, smart rules and covers through the worker |
| `just versions <action>` | Album versions: scan, report, pick, picks |
| `just clients` / `just workspace` | Capture clients / workspace records |

## TDD

Write the test in `tests/` first, then the `src/core/` code. `app.py` shim
functions stay thin enough to not need tests beyond `tests/test_app.py`,
which covers dispatch, the activation gate and real FastAPI error responses.
Release regressions use dummy state and mocked HTTP; the suite blocks external
sockets while permitting the OAuth callback tests on loopback.

## Credential provisioning

Music Sync owns its Modal app, runtime Secret and independently minted CI
token in its own vault. Modal Starter personal tokens retain workspace-level
permissions; separate tokens allow independent rotation but do not restrict
access to one app. Environment-scoped service users require Team or Enterprise.

`op-project-bootstrap` calls `scripts/provision.py --batch modal-token` once
for the Modal CI pair and saves both fields through JSON stdin. The operator
opens the stderr approval URL in the configured remote browser session and
approves the displayed code. No local browser opens or token cache is written.
R2 provisioning retains its `--field` interface and manifest order.

## Recent likes

- Shazam auto-like is disabled unless the workspace has
  `shazam_auto_like_since` set to a timezone-aware activation time. A queued Shazam
  received at or after it likes the recording when it is playable, not already liked and
  was never unliked before (the `unliked` list in the curation state; without that state
  only a recording new to the catalog is liked). The capture receipt retains the attempt
  before sending. Recovery only checks positive saved-track evidence and does not retry
  an uncertain save. The Spotify saved timestamp is mirrored after readback; an
  acknowledged save counts with the current time while library reads are limited.
  Setting the workspace value to an empty string disables new saves.

- `quick_likes_enabled` is an opt-in workspace field, false by default. The existing
  reconciliation activation switch must also permit mutations. The live lane polls every
  minute (1,440 requests a day in the likes group); ticks older than 2 minutes skip.
- `core/quick_likes.py` reads at most the first 50 saved tracks, validates complete
  page shape, unique recording identities and descending aware timestamps, and
  compares track ID plus saved time. First use creates a baseline without replay.
  Malformed windows stop, and so does non-overlap unless the window holds Music Sync's
  own album-swap likes, which can fill it alone; a successful full observation reanchors
  the window without extra Spotify reads. Absence is never an unlike or dismissal.
- Only positive saves enter existing New songs ordering/cap behavior. Curated
  auto-like chronology and already observed saves do not reintroduce dismissed songs.
  Like observations never create Shazam events or update Shazam projection columns.
- State lives under `music-sync/quick-likes/`; changed partial raw pages are marked
  `coverage=partial` below the approved `raw/spotify-pull/quick-likes/` file prefix.
  A pending object of its own (`quick_likes.pending_key`) freezes events and outcomes;
  syncs and captures do not wait for it. Baseline advances after
  all event maintenance finishes; a partial songs write is not delivery completion.
- Unknown or acknowledged attempts require positive live inbox evidence before
  recovery. Missing evidence retains `review_required` and stops automatic retries;
  `just workspace retry-likes <id>` only retries existing work, with the same live
  guard, never blindly re-adds. It cannot start a fresh poll without pending work.
- `just workspace check-likes <id>` performs one read-only page validation even
  while disabled; it never seeds a baseline or mutates catalog/playlists. A shared
  cooldown or any pending recovery holds this check. Polling stops on 429 without
  immediate retry and closes the likes group's gate.

## Spotify availability preservation

Soma owns durable music identity and intended membership; Spotify is its playback
projection. Missing known items require fresh market availability checks before
being interpreted as user removals. An unknown or unavailable song keeps its
membership and like in Soma and is simply not added in Spotify: nothing pauses, nothing
is flagged, and the rest of its playlist keeps moving. One still sitting in a playlist
is left in place (Spotify plays it again by itself if it returns); one Spotify dropped
is held per playlist and song, kept out of New songs' ranking and never added while
unplayable. A smart playlist forgets a dropped song once its rule no longer wants it,
and a rule's `not_isrcs` removes one outright. Retained curation state carries the
holds between runs, and the rolling audit (one fourteenth a day) looks each held song
up again, so a song that becomes playable is put back where it was.
Smart snapshots are audited fresh once per UTC day. Same-ISRC replacements require
fresh playable evidence plus consistent title, artists and known duration within
two seconds; ambiguous/different recordings require a chosen recording. Original
album preference never uses Apple Music or Shazam IDs. Raw availability checks and
replacement candidates are archived with the observation for deterministic replay.
Preview/digest-guarded packages verify actual Spotify state, including their
intentional unlikes/removals. No local-file/downloader fallback is part of the app.

Use the `music-sync-r2-state-write` account token for object reads and writes on `music-sync-state` only. Rotate its access key ID and token together.
