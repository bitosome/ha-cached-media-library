# Changelog

## 0.12.1

- A title requested by id always gets its details, even when it is not on a
  shelf right now. Continue Watching, history and favourites showed bare ids
  such as `tmdb:10527` for titles that had left the shelves or that the index
  holds under their other id (IMDb vs TMDB).
- Resolution order: the confirmed index entry; the confirmed entry of the same
  title under its other id (explicit TMDB/IMDb mapping only); then TMDB
  directly, cached for six hours (unknown ids one hour, errors five minutes,
  at most three requests in flight).
- Shelves and search are unchanged: they still list confirmed titles only.
- Changing only how accepted streams are ordered in the playback profile
  (preferred languages, qualities and other preferred lists, preferred and
  ranked stream expressions, ranked regexes) no longer resets every
  confirmation. Before, any such change emptied the shelves until everything
  was checked again. It still resets when a filtering expression reads
  scores, matches or positions (`seScore`, `rseMatched`, `slice`, `pin` …).
  The first start adopts the stored pre-0.12.1 hash of the same policy.

## 0.12.0

- New shelf filter `certifications`: exact ratings (any of) in
  `certificationCountry`, for movies and series. It allows preschool series
  shelves such as US `TV-Y`; TMDB's "at most" rating query is unreliable for
  TV, so `certificationMax` stays movie-only.
- New series filter `airedWithinDays`: only shows with an episode in that
  window. Popular-series shelves then show what is airing now, including new
  seasons of older shows, instead of TMDB's all-time long-running favourites.
- Shelves are shown newest first (option `shelf_order`, default `newest`).
  The catalogue's ranking still decides which titles are on a shelf; only the
  display order changes. Series sort by their latest aired episode, so a new
  season of an older show is near the front. `source` keeps the old order.
  Search results keep relevance order.

## 0.11.0

- Series are confirmed per title instead of per episode. Each show has at most
  two checks: its newest aired season's first episode, then its first season's
  first episode as a fallback that only runs while the newest one is not
  confirmed. A confirmed series lists every aired episode; the playback
  profile decides on each one when it is played. Debrid caches hold whole
  torrents, usually season packs, so one cached opener stands for its season.
  This replaces about 96% of all checks: a full pass is now roughly one check
  per movie and one or two per series, so shelves fill in hours instead of
  days after a profile change, and providers see far fewer requests.
- One-time migration at start, from the stored episode lists (no network):
  each show keeps only its probe checks. A confirmation of any other episode
  stays visible until it expires and is never rechecked; nothing is copied
  between episodes. `/status` reports the result under `verification`.
- The numbering guard for TMDB episode lists compares with the stored episode
  list instead of the existing checks, so held-back shows stay protected.
- Possible after this change: an episode of a listed show without a cached
  file (outside a cached season pack). The playback profile then offers no
  stream for that episode.

## 0.10.2

- Probe a series' newest seasons first: episode check priorities now follow the
  newest-seasons-first order (season openers before filler, specials after the
  regular openers) instead of strict chronological order. Long shows no longer
  make their newest episodes wait behind the whole back catalogue; existing
  shows adopt the new order at their daily metadata refresh.
- Manifest requests are cheaper: genre facets are memoised for a minute instead
  of re-parsing every verified title's documents on every poll.
- The published manifest version now tracks the app version (it was stuck at 0.9.2).
- Air-date checks convert timezone offsets instead of discarding them. Dates
  from TMDB are unaffected (they are always UTC); only offset-aware timestamps
  from other metadata sources were shifted before.

## 0.10.1

- Refuse a TMDB episode list that numbers a show differently from its existing
  checks, not only one sharing no episode at all. TMDB lays some shows (mostly
  long anime) out in other seasons than the IMDb-style numbering stream providers
  use; 0.10.0 accepted such lists when a few episodes happened to match, deleting
  the other confirmations. These shows keep their stored episodes and are named
  in `/status` under `metadata.identity_conflict_titles`; they are looked at
  again daily. Removed episodes (up to 10%) and changed specials stay ordinary updates.
- New shelf selection filters for `tmdb_catalogs`: `originalLanguages`,
  `excludeOriginalLanguages`, `originCountries`, `certificationCountry` with
  `certificationMax` (movies), `keywords`, `excludeKeywords`, `companies`,
  `networks` (series) and `releasedBeforeDays` (minimum age). Existing
  definitions behave as before; nothing changes until a definition uses them.
- A definition with `"retired": true` (id, type and name only) retires a shelf
  explicitly: it is published nowhere and is no longer read from the source
  profile under the same id.

## 0.10.0

- Read title, season and episode metadata directly from the official TMDB API
  whenever `tmdb_api_key` is set. The source profile's hosted TMDB metadata
  add-on is no longer consulted and can be removed from that profile.
- Keep episode identities (`<series id>:<season>:<episode>`) unchanged, so existing
  confirmations stay attached. An episode list sharing no identity with a show's
  existing checks is refused and counted in `/status` instead of discarding them.
- Never store an AIOStreams provider error card (`[❌] <provider>`) as metadata.
  Cards stored by earlier versions are discarded once at start, hidden from
  shelves and details immediately, and every title is refreshed in the background.
- Treat a title TMDB does not know as absent for a day; transport errors keep the
  stored metadata and retry after 30 minutes.
- `/status` reports the metadata provider, its error count and identity conflicts,
  naming up to 50 conflicting titles.
- Titles whose identity is neither IMDb nor TMDB (for example `kitsu:` entries of a
  curated source list) keep the source profile's provider for that namespace.
- The rating shown is now TMDB's user score rather than an IMDb rating.

## 0.9.2

- Bound foreground check scheduling by parent before looking up episodes. Avoid
  a global episode/title join that blocks browsing on large availability indexes.


## 0.9.1

- Reserve one in four check dispatch opportunities for explicit search/detail
  interest, so a large renewal backlog cannot starve a newly discovered title.
  Shared rate limits, provider backoff and cached-only evidence gates still apply.
- Prioritise the most relevant remote search candidates before later matches.


## 0.9.0

- Match title searches by relevance, tolerating extra English articles, punctuation,
  repeated spaces and Latin accents; preserve short titles and sequel numbers.
- Discover search candidates directly through the official TMDB API, including
  Russian title queries and original names, beyond the visible shelf depth.
- Retain at most 1,000 search candidates per media type for seven days in a hidden
  pool. Publish them only after the existing workers confirm cached availability
  under the active AIOStreams policy; never publish raw TMDB search results.
- Bound query discovery, duplicate requests, recent-query memory and HTTP waiting.
  Existing confirmed results remain usable if TMDB search fails.
- Match lightweight title fields before loading full series metadata.


## 0.8.2

- Keep metadata parent IDs consistent with catalogue and search IDs so Infuse season requests return the verified episodes.
- Preserve upstream IMDb/TMDB aliases explicitly without changing episode stream IDs, stored metadata or cache confirmations.

## 0.8.1

- Add rolling release windows for honest recent-movie and series-premiere categories.
- Add regional In Cinemas discovery using TMDB’s official Now Playing feed.
- Exclude unreleased or undated entries from cinema results while preserving pagination across filtered pages.
- Reject unsupported filter combinations rather than silently ignoring selection rules.

## 0.8.0

- Run configured discovery catalogues directly against TMDB without a hosted Discover service.
- Preserve shelf and IMDb title IDs during migration, with a persistent TMDB/IMDb mapping cache.
- Detect local selection changes and refresh without discarding availability confirmations.
- Use validated direct-API pagination to remove stale members when a catalogue shrinks, while preserving results on errors.
- Keep cached-only stream checks, complete source metadata, and direct debrid playback unchanged.

## 0.7.4

- Add optional `catalog_revision`, a manual marker for upstream selection changes.
  Changing it re-crawls all active shelves once, including curated lists, while
  retaining existing members and stream confirmations until the new crawl finishes.
- Treat an absent saved revision as the empty default on upgrade, avoiding an
  unnecessary crawl reset. Stale in-flight responses from the prior generation
  cannot overwrite the refreshed selection.

## 0.7.3

- Share episode availability evidence between explicitly matching IMDb/TMDB title
  aliases only when the episode request ID is identical. Preserve original times,
  expiry, policy scope and newer negative evidence; repair existing split evidence
  once, then keep aliases consistent during metadata refreshes and new checks.

- Add `catalog_refresh_hours` (default 6, range 1–48) for source catalogue refreshes.
  Stream checking remains continuous and uses its own confirmation/retry schedule.
- Persist the configured catalogue depth. Changing depth requeues paginated shelves
  immediately instead of waiting for the old daily refresh; existing membership
  and availability evidence are preserved until the new crawl completes.
- Re-crawl active shelves once when upgrading an index without saved crawl settings.
  Repeated profile synchronisation no longer needs to trigger another reset.
- Preserve prior shelf members when an empty upstream response could be a provider
  failure. Retry ambiguous emptiness, and reject malformed catalogue previews,
  instead of treating either as evidence that content should disappear.

## 0.7.2

- Keep separate movie and series work queues so episode batches cannot consume
  movie turns. Probe unverified shows one episode at a time across the catalogue
  before expanding already confirmed or explicitly requested titles. Expired
  historical positives rejoin ordinary scheduling instead of starving new work.
- Add a one-time administrator recovery option for still-valid confirmations
  invalidated by the 0.7.0 fingerprint migration. Import requires the same effective
  playback policy, preserves original expiry times, and never replaces newer
  conclusive checks or publishes records outside the active library. Recovery is
  idempotent and its result is reported in status.

## 0.7.1

- Prioritise pending checks and original metadata for a title opened or searched
  by a client, with a five-minute per-title cooldown. This advances discovery
  during the initial rebuild without publishing unverified results.

## 0.7.0

- Require a separate source profile for upstream catalogues and complete metadata.
  This prevents client-facing filtered episode lists feeding back into scanning and
  makes fresh installations independent of previously learned catalogue rows.
- Re-fetch original series metadata once on upgrade. The new policy fingerprint
  revalidates old verdicts on the first synchronisation; shelves refill progressively.
  Treat `max_episodes_per_series` as a progressive batch size, keeping all aired
  candidates eligible instead of permanently restricting a show to a few episodes.
- Preserve good series metadata after incomplete responses and keep episode pruning
  scoped to its parent title. Retain translated search names during catalogue
  refreshes and refresh shelves when they are re-enabled.
- Treat unexplained empty stream responses as unknown and retry them; only explicit
  negatives use `negative_hours`. Broaden policy-change detection to settings that
  affect which streams are acceptable.
- Add `stream_requests_per_minute` (default 30) for shared stream request pacing,
  with a shared cooldown when AIOStreams reports rate limiting or unavailability.
- Publish source genre information and consolidate known title aliases where the
  metadata identifies the same work.
- Correct setup and upgrade documentation: configure the separate source profile
  before switch-over, shorten AIOStreams cache lifetimes for this app's resources,
  and distinguish recent availability confirmation from a playback guarantee.
- Continue reading AIOStreams without modifying profile or administrator settings;
  no dashboard administrator credentials or video proxy are required.

## 0.6.6

- Key availability checks by `(title, episode)` instead of `(title, episode id)`.
  A show indexed under two identifiers — `tmdb:82728` from the TMDB shelves and
  `tt7678620` from the genre shelves, for example — resolves to the same episode
  ids, and the second title's checks were silently discarded by the primary key.
  That title could therefore never be verified: it stayed invisible no matter how
  many cached streams it had. Existing databases are migrated on start and series
  are re-queued once.

## 0.6.5

- On startup, re-queue series that were recorded as fetched but have no episode
  checks, so shows poisoned by the empty-list bug are retried instead of waiting up
  to a day for their next metadata refresh.

## 0.6.4

- Fix a crash in the `/status?lookup=` diagnostic (`now` was undefined).

## 0.6.3

- Never cache an episode list that yields no usable episodes. A metadata response
  with no videos (or none with an air date) was recorded as a success and kept for
  24 hours, so the show could not be verified for a day — and because the pruner
  keeps only listed episodes, it also deleted episodes that had already been
  verified. Such a response now keeps existing checks and retries in 30 minutes.
- `/status?lookup=` also reports the stored metadata's episode counts.

## 0.6.2

- Add `/status?lookup=<id>` (or `movie:<id>`) reporting why one title is or is not
  published: its shelf ranks, metadata state and per-status episode checks.

## 0.6.1

- Re-crawl once when the rank column is introduced, so existing shelves get ranks
  immediately instead of waiting up to a day for their next refresh. Verified
  results are preserved; only the crawl position is reset.

## 0.6.0

- Verify the most popular candidates first. Checks were ordered by identifier as a
  tie-breaker, so `tt0…`/`tt1…` titles were verified long before a shelf's first
  entry (`tt7678620`, i.e. Bluey, was last in its wave despite being rank 1). Titles
  now carry the best shelf rank across their shelves, and both availability checks
  and episode-list fetches order by shelf depth, then rank, then identifier.

## 0.5.0

- Treat the catalogue-source profile as authoritative and retire shelves it no
  longer offers, dropping their memberships, titles and checks. Previously the
  shelf list could only ever grow, so a revised line-up left stale, frozen rows
  behind. `metadata_pending` and the per-shelf `active` flag are reported in
  `/status`.

## 0.4.0

- Fetch metadata concurrently (`metadata_workers`) and claim titles atomically, so
  long-running shows with enormous episode lists no longer serialise the queue.
  Measured metadata throughput was the limiting factor for series.
- Order metadata breadth-first across shelves, with the curated family shelves
  first, instead of by identifier. Previously every `tmdb:` title was fetched
  before any `tt` title, so whole shelves waited behind one another.
- Make the gap between availability checks configurable
  (`check_delay_seconds`) and allow up to six check workers, so throughput can be
  matched to the AIOStreams rate limit instead of being paced by a constant.
- Report `metadata_pending` in `/status`.

## 0.3.1

- Repeat the app's own validation message in the log and in `/status`, so a
  configuration problem is readable instead of showing only the exception type.
  Provider errors still omit the text, because those messages embed request URLs
  that carry credentials.

## 0.3.0

- Fix a bootstrap deadlock: after switch-over the family manifest contains only this
  app's own catalogues, so a fresh install learned nothing and published no shelves.
  Catalogue definitions can now come from a separate, never switched-over profile
  (`catalog_uuid`/`catalog_encrypted_password`); a catalogue that finishes crawling
  empty is no longer published.
- Generate and remember `endpoint_token` when it is left empty, and print the
  manifest URL at startup, so a fresh install no longer crash-loops.
- Report incomplete configuration through `/status` instead of exiting with a
  traceback, and refuse to publish while the profile's cached-only filter is missing.

## 0.2.4

- Replace the deprecated Supervisor `watchdog` option and default `boot`/`startup`
  keys with a Docker `HEALTHCHECK`, as required by the Home Assistant add-on
  linter. The app answers `503` on `/health` until it has synchronised.

## 0.2.3

- Package the app as a standalone, publishable Home Assistant app repository.
- Add Home Assistant image labels, option translations and add-on documentation.

## 0.2.2

- Declare `idPrefixes` on the metadata resource so AIOStreams stops issuing
  unnecessary metadata lookups.

## 0.2.1

- Publish port 8097 so AIOStreams can reach the endpoint.
- Replace the boolean `watchdog` value, which made the Supervisor drop the app
  from the store, with a health-check URL.

## 0.2.0

- Read-only redesign. The app no longer writes AIOStreams configuration and no
  longer needs dashboard or administrator credentials; it indexes through the
  public Stremio endpoint and mirrors the profile's own filters.
- Filter-relevant profile changes invalidate stored verdicts; sort and label
  preferences do not.
- Cap episode checks per series and prioritise the newest seasons' openers.
- Treat HTTP 429/503 as a global back-off instead of a negative result.

## 0.1.0

- First version: background availability index with verified-only catalogues,
  filtered search, series episode checks and expiry-based rechecking.
