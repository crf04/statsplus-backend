# Runtime settings

`app.config.settings.load_settings()` is the authoritative configuration
interface. Application startup calls it once, validates the result, stores the
typed `RuntimeSettings` object in `app.extensions["runtime_settings"]`, and
passes that object to request services. Adapters outside a request can use
`get_runtime_settings()`; they should not read environment variables directly.

The model is intentionally grouped by responsibility:

| Model | Fields | Environment variables |
| --- | --- | --- |
| `DatabaseSettings` | `url`, `pool_size`, `max_overflow`, `pool_recycle_seconds`, `connect_timeout_seconds`, `statement_timeout_ms`, `web_statement_timeout_ms` | `DATABASE_URL`, `DATABASE_POOL_SIZE` (default `3`), `DATABASE_MAX_OVERFLOW` (default `4`), `DATABASE_POOL_RECYCLE_SECONDS` (default `300`), `DATABASE_CONNECT_TIMEOUT_SECONDS` (default `5`), `WEB_STATEMENT_TIMEOUT_MS` (default `30000`; `create_app` copies it into `statement_timeout_ms`, which stays `None` for the nightly, collector and migrations) |
| `AuthenticationSettings` | Firebase credential sources and `firebase_admin_disabled` | `FIREBASE_SERVICE_ACCOUNT_PATH`, `FIREBASE_SERVICE_ACCOUNT_JSON`, `FIREBASE_PROJECT_ID`, `FIREBASE_PRIVATE_KEY`, `FIREBASE_CLIENT_EMAIL`, `FIREBASE_ADMIN_DISABLED` |
| `CacheSettings` | `enabled`, Redis URL/host/port/database/password/TLS, and the saved-Target Backtest result cache flag/TTL, precompute budget, the slate-edges cache flag/TTL, the on/off (WOWY) cache flag/TTL/upstream spacing, the composed-Matchup cache flag/TTL, and the snapshot-reuse age | `ENABLE_CACHE`, `REDIS_URL`, `REDISHOST`/`REDIS_HOST`, `REDISPORT`/`REDIS_PORT`, `REDISDB`/`REDIS_DB`, `REDISPASSWORD`/`REDIS_PASSWORD`, `REDISTLS`/`REDIS_TLS`, `TARGET_BACKTEST_CACHE_ENABLED` (default `true`), `TARGET_BACKTEST_CACHE_TTL_SECONDS` (default `86400`), `TARGET_BACKTEST_PRECOMPUTE_BUDGET_SECONDS` (default `180`), `SLATE_EDGES_CACHE_ENABLED` (default `true`), `SLATE_EDGES_CACHE_TTL_SECONDS` (default `300`), `MATCHUP_CACHE_ENABLED` (default `true`), `MATCHUP_CACHE_TTL_SECONDS` (default `300`), `SNAPSHOT_REUSE_MAX_AGE_SECONDS` (default `60`), `ON_OFF_CACHE_ENABLED` (default `true`), `ON_OFF_CACHE_TTL_SECONDS` (default `86400`), `ON_OFF_MIN_INTERVAL_SECONDS` (default `2`) |
| `FeatureSettings` | DFS Board, injury-report, and database-first projection-reader exposure gates plus its deprecated recorder-default identity | `DFS_BOARD_ENABLED`, `INJURY_REPORT_ENABLED`, `PROJECTION_ARCHIVE_READ_ENABLED` (all default `false`), `PROJECTION_ARCHIVE_READ_PROVIDER` (default `dabble`) |
| `ProviderSettings` | NBA Stats/PBP settings, internal DFS provider settings, projection archive evidence bounds, and injury-report transport settings | `NBA_STATS_TIMEOUT_SECONDS`, `NBA_STATS_MAX_CONCURRENCY`, `NBA_API_TIMEOUT_CONNECT`, `NBA_API_TIMEOUT_READ`, `NBA_API_MAX_RETRIES`, `NBA_API_POOL_CONNECTIONS`, `NBA_API_POOL_MAXSIZE`, `DFS_ENABLED_PROVIDERS`, `DFS_BOARD_DEADLINE_SECONDS`, `DFS_PROVIDER_CONNECT_TIMEOUT_SECONDS`, `DFS_PROVIDER_READ_TIMEOUT_SECONDS`, `DFS_DABBLE_DETAIL_CONCURRENCY`, `DFS_CACHE_FRESH_SECONDS`, `DFS_CACHE_STALE_IF_ERROR_SECONDS`, `DFS_COMPARISON_MAX_MARKETS`, `PROJECTION_ARCHIVE_MAX_MARKETS`, provider-specific `DFS_<PROVIDER>_CACHE_*` overrides, `INJURY_REPORT_CONNECT_TIMEOUT_SECONDS` (`3`), `INJURY_REPORT_READ_TIMEOUT_SECONDS` (`8`), and `INJURY_REPORT_DEADLINE_SECONDS` (`12`), `INJURY_REPORT_FAILURE_COOLDOWN_SECONDS` (`300`), and `INJURY_REPORT_PROBE_DELAY_SECONDS` (`0.1`) |
| `ProjectionCollectionSettings` | Board-wide scheduler cadence, governed pregame horizon, the collector's board deadline, lease duration, and bounded provider backoff | `PROJECTION_COLLECTION_SLOW_INTERVAL_MINUTES` (`8`; with the five-minute service beat it must stay under the 15-minute live window), `PROJECTION_COLLECTION_FAST_INTERVAL_MINUTES` (`5`), `PROJECTION_COLLECTION_PREGAME_HORIZON_HOURS` (`24`), `PROJECTION_COLLECTION_FAST_WINDOW_HOURS` (`2`), `PROJECTION_COLLECTION_BOARD_DEADLINE_SECONDS` (`45`), `PROJECTION_COLLECTION_LEASE_SECONDS` (`180`; at least the board deadline plus 90, or settings refuse to load), `PROJECTION_COLLECTION_BACKOFF_BASE_SECONDS` (`60`), `PROJECTION_COLLECTION_BACKOFF_MAX_SECONDS` (`1800`) |
| `OddsApiSettings` | Player-prop collection from The Odds API and, for eight books, BestBook (#377, crf04/statsplus#215): off in code by default, key from the environment only (never repr'd or logged), plan size and reserve | `ODDS_API_ENABLED` (`false`; set `true` on the odds cron service, and for `ODDS_API_REGIONS=us`, the production feed, also on the web service, which then serves stored `book_lines`; the `us_dfs` feed needs it on the cron service only), `ODDS_API_KEY` (secret; odds cron service only), `ODDS_API_BASE_URL` (`https://api.the-odds-api.com`), `ODDS_API_RESET_DAY` (`1`; day of month the plan's credits reset, no API header states it), `ODDS_API_PLAN_CREDITS` (`20000`), `ODDS_API_RESERVE_CREDITS` (`1000`), `BESTBOOK_API_KEY` (secret; odds cron service only; unset: the Odds API serves every book as before; set with `ODDS_API_REGIONS=us`: BestBook serves DraftKings, FanDuel, BetMGM, BetRivers, Fanatics, Hard Rock, Pinnacle and ProphetX every beat of the night, day, final and closing windows, and the Odds API polls only while BestBook is unhealthy, crf04/statsplus#530, #533), `BESTBOOK_BASE_URL` (`https://api.bestbook.app`), `ODDS_API_REGIONS` (code default `us_dfs`: PrizePicks lines into the DFS projection archive as provider `prizepicks`, crf04/statsplus#215; `us`: the sportsbook `book_lines` feed, which production runs since 2026-10-19 because `us_dfs` returns a placeholder -137 on every DFS leg; exactly one, never both) |
| `FeedbackSettings` | In-app feedback email (`POST /api/user/feedback`, crf04/statsplus#258): Resend key (never repr'd or logged), recipient, sender, and delivery mode | `RESEND_API_KEY` (secret; web service; without it the endpoint answers 503 `feedback_unavailable`), `FEEDBACK_TO` (`support@courtai.app`), `FEEDBACK_FROM` (`CourtAI Feedback <feedback@courtai.app>`), `FEEDBACK_DELIVERY` (`resend`; `log` writes the composed email to the application log instead of sending, for local and QA runs; anything else fails startup) |
| `LLMSettings` | API key, model, temperature, token/time limits, retries, fallback, confidence threshold | `OPENAI_API_KEY`, `LLM_MODEL`, `LLM_TEMPERATURE`, `LLM_MAX_TOKENS`, `LLM_TIMEOUT`, `LLM_MAX_RETRIES`, `ENABLE_LLM_FALLBACK`, `LLM_CONFIDENCE_THRESHOLD`, `LLM_SHADOW_SAMPLE_RATE` |
| `CORSSettings` | Exact browser origins allowed to make cross-origin requests | `CORS_ALLOWED_ORIGINS` |
| `NBASeasonSettings` | `current_season` | `NBA_CURRENT_SEASON` (e.g. `2025-26`) pins it for every read and collector; unset, derived by `current_nba_season()`, which starts the next season on October 1, while request reads follow the published season or the Slate date (see Current season rule) |
| `CatalogSettings` | Catalog/read thresholds: athlete freshness, player-log coverage and age, event matching/schedule age, and matchup-selection H2H/archetype thin sample minimums | `ATHLETE_CATALOG_FRESHNESS_DAYS` (default `7`), `PLAYER_GAME_LOG_MIN_ACTIVE_PLAYERS_PER_TEAM_GAME` (default `5`), `PLAYER_GAME_LOG_RECONCILIATION_DAYS` (default `3`), `EVENT_CATALOG_MAX_AGE_HOURS` (default `72`), `EVENT_MAPPING_MATCH_WINDOW_HOURS` (default `6`), `SLATE_SCHEDULE_MAX_AGE_HOURS` (default `30`), `PLAYER_GAME_LOG_MAX_AGE_HOURS` (default `30`), `MATCHUP_SELECTION_H2H_MIN_GAMES` (default `1`), `MATCHUP_SELECTION_ARCHETYPE_MIN_GAMES` (default `5`) |
| `MatchupScoreSettings` | Season player-evidence floors for backend-owned score thin flags | `MATCHUP_SCORE_MIN_GAMES` (default `5`), `MATCHUP_SCORE_PLAY_TYPES_MIN_VOLUME_PER_GAME` (default `1`), `MATCHUP_SCORE_SHOT_ZONES_MIN_VOLUME_PER_GAME` (default `1`), `MATCHUP_SCORE_SHOT_TYPES_MIN_VOLUME_PER_GAME` (default `4`), `MATCHUP_SCORE_ASSIST_LOCATIONS_MIN_VOLUME_PER_GAME` (default `1`), `MATCHUP_SCORE_REBOUND_TYPES_MIN_VOLUME_PER_GAME` (default `2`: rebounds per game below which a rebound diet is thin; twice the assist floor because team rebounds outnumber assists about 1.7 to 1 and six slices dilute a share faster than five) |
| `PlayerDietBaselineSettings` | Population floors for the Diet Share league baseline (`league_average_share`, `sigma_deviation`) | `PLAYER_DIET_BASELINE_MIN_GAMES` (default `5`), `PLAYER_DIET_BASELINE_PLAY_TYPES_MIN_VOLUME_PER_GAME` (default `6.0`), `PLAYER_DIET_BASELINE_SHOT_ZONES_MIN_VOLUME_PER_GAME` (default `6.0`), `PLAYER_DIET_BASELINE_SHOT_TYPES_MIN_VOLUME_PER_GAME` (default `6.0`), `PLAYER_DIET_BASELINE_ASSIST_LOCATIONS_MIN_VOLUME_PER_GAME` (default `2.0`), `PLAYER_DIET_BASELINE_REBOUND_TYPES_MIN_VOLUME_PER_GAME` (default `4.0`, twice the assist floor, as the score floor above) |

General process settings (`environment`, `port`, `debug`, and `log_level`) are
also fields on `RuntimeSettings` and map to `FLASK_ENV`, `PORT`, `FLASK_DEBUG`,
and `LOG_LEVEL`. `data_refresh_poller_enabled` maps to
`DATA_REFRESH_POLLER_ENABLED` (default `true`). Staging sets it `false` so its
idle web service can sleep: the data-refresh poller queries the database every
15 seconds, which Railway counts as activity. Queued jobs still dispatch on
request and when a worker starts; a job queued while the worker's two slots are
busy, and stale-lease recovery, wait for the next request or worker start.

Error reporting is the one exception: `app/utils/sentry_setup.py` reads
`SENTRY_DSN`, `SENTRY_TRACES_SAMPLE_RATE` (default `0.05`) and
`SENTRY_ENVIRONMENT` straight from the environment, because Gunicorn's
`post_fork` hook starts the SDK in each worker outside the settings model. The
README's environment table describes them.

`NBA_STATS_MAX_CONCURRENCY` is a **per-worker-process** bound: all
`NBAStatsAdapter` instances in one worker share one
`threading.BoundedSemaphore`, while each Gunicorn worker has its own gate. It
is not a cross-process lock, so the maximum simultaneous calls the whole
application can make is
`workers × NBA_STATS_MAX_CONCURRENCY` (the Procfile runs `WEB_CONCURRENCY` workers, default 8).

Season player Diet collection uses the same NBA Stats timeout/concurrency and
PBP Stats transport settings as the other Nightly provider calls. It has no
display-threshold setting of its own: the durable bulk seam always returns raw
shares and volumes, unfiltered and unfloored, and the frontend owns the chip
*display* gate. The backend does own the population that
`league_average_share` and `sigma_deviation` are computed against --
`PlayerDietBaselineSettings`. A player's own fact joins its (Base, slice)
population when that fact's own `games_played` clears
`PLAYER_DIET_BASELINE_MIN_GAMES`, and the sum, over every stored fact of that
player in the Base, of that fact's own `volume ÷ games_played` clears the
Base's configured floor -- equal to total volume divided by games played when
games played is uniform across the Base, and independent of fact order and of
which slice is being baselined when it is not. A delivered fact whose own
player fails those floors is still scored against the population that
excludes it. It also has no Last-15 or request-time fallback setting;
`NBASeasonSettings.current_season` selects the explicit Nightly Season and
each stored Base carries its own timezone-aware retrieval time and
availability observation.

Matchup Score thin thresholds are independent from the frontend's Diet-chip
display gates. A component is thin when its Season player Diet has fewer than
`MATCHUP_SCORE_MIN_GAMES` games or its total Base volume per game is below that
Base's configured floor. The same Season evidence governs the Season and
Last-15 score cells because Player Diet facts are Season-only. A combo Blend
also becomes thin when any contributing component is thin or the Season rate
used for part weights has fewer than the configured minimum games.

The internal DFS collector receives an explicit injected provider registry. In
development and testing, omitting `DFS_ENABLED_PROVIDERS` disables all DFS
adapters. Tests and local experiments may explicitly configure the recorded
provider adapters (`dabble`, `prizepicks`, `underdog`, `kalshi`, `polymarket`, and `novig`). Production must
explicitly provide `DFS_ENABLED_PROVIDERS`; a comma-separated list enables
those providers, while an explicit empty value disables all of them. Publishing
the board still requires at least one enabled provider.

`DFS_ENABLED_PROVIDERS` and `PROJECTION_ARCHIVE_READ_PROVIDER` accept exactly
the names `app.providers.registry` admits; anything else fails startup with
`ConfigurationError`, as does a registered provider whose adapter is not the
shared snapshot contract. The registry also owns each provider's static entry
payout tables — the tables a provider publishes outside its API, such as
PrizePicks' Power Play payouts — so an operator updates them there rather than
in an adapter, and no environment variable carries them. The same names bound
the statistic catalog's `provider_mappings`, so a provider's labels are
catalogable exactly when it is registered.

The NBA official injury-report adapter has one false-by-default gate.
`INJURY_REPORT_ENABLED=true` opts the deployment into the surface; the adapter
is not constructed unless it is true and the deployment has a writable
application database for durable evidence. Disabled returns the matchup injury
block as `unavailable/disabled`. There is no fallback injury provider. The
adapter reads public PDFs only, so it needs no permission assertion.
`INJURY_REPORT_CONNECT_TIMEOUT_SECONDS` and `INJURY_REPORT_READ_TIMEOUT_SECONDS`
cap each request; `INJURY_REPORT_DEADLINE_SECONDS` caps the whole
newest-report search, which makes at most 12 requests. After a failed search a worker
makes no further request for `INJURY_REPORT_FAILURE_COOLDOWN_SECONDS`; probes within one search are spaced by
`INJURY_REPORT_PROBE_DELAY_SECONDS`. A report is current only when its own header
time (which can run later than its file name) is not after now.
Only the scheduled refresh (`scripts/injury_refresh.py`, cron service
`railway.injuries.json`, every 30 minutes from 11:00 to 23:30 Eastern) calls the adapter; Matchup requests
read what it stored (fresh through 35 minutes, stale through two hours). It
uses the same gate and adapter; see "Scheduled refresh" under Get Injuries in
`docs/API_DOCUMENTATION.md`.
The read-only demo database cannot satisfy the durable snapshot prerequisite,
so even a locally forced gate makes no request and reports the only applicable
closed reason, `unavailable/fetch_failed`.

The projection archive reader also requires an application database whose
migrations include its scope-lock, source-snapshot, poll, observation,
materialization-generation, Latest, and immutable closing-set tables. Dependency assembly verifies
those authoritative tables at startup when the reader is enabled. With the
reader gate off, schema-39 deployments may boot; the recording service performs
the same validation when called and fails before persistence. Either error
directs operators to run migrations `040_projection_archive`,
`041_projection_archive_transitions`, and `044_projection_closing_sets`. Setting
`PROJECTION_ARCHIVE_READ_ENABLED=true` while `DATABASE_URL` points at the
tracked read-only demo fixture is refused at startup. The gate defaults to
`false`; `DFS_ENABLED_PROVIDERS` is the sole enablement authority for the
configured current-season canonical query. An empty list means every provider
is disabled and the application recording service authorizes no snapshot or
failure writes. `PROJECTION_ARCHIVE_READ_PROVIDER` defaults to `dabble` only as
a deprecated compatibility/default recorder identity; it does not authorize
recording, make that provider required, enable its read contribution, or grant
six-hour failure fallback. When enabled on an application database, one
database-only reader is the sole source used by Slate, Matchup, and Matchup
Selection; the #110 cutover removed the legacy request-time reader, so there is
no per-request fallback and, because nothing constructs the legacy writer, no
production path refreshes `player_pool_snapshots`.

**#110 cutover rollout step (required manual action).** The code cutover ships
the database-only read path but leaves `PROJECTION_ARCHIVE_READ_ENABLED`
defaulting `false`, so the reader is dormant until an operator flips it. To
activate:

1. Confirm the application database has the projection archive schema
   (migrations `040`–`046`) and that the scheduled collector has recorded at
   least one Complete provider snapshot.
2. Set `PROJECTION_ARCHIVE_READ_ENABLED=true` in the Railway environment and
   redeploy. Until this flip, Slate/Matchup return honest-empty (zero
   targetable, no `projection_state`) and Matchup Selection returns
   `503 provider_unavailable`.
3. Verify with the authenticated production smoke: a Slate request returns
   non-empty targetable counts and `projection_state`, matching the AC7 smoke.
4. Legacy `player_pool_snapshots` removal is deferred to #111; there is no
   pre-flip data migration.
Dependency assembly also exposes the named projection recording service on
application databases so an operator-owned collector can submit an already
retrieved Complete or Partial
normalized snapshot or bounded failure. The recorder authorizes exactly the
providers in `DFS_ENABLED_PROVIDERS` for the reader's current-season canonical
query; it rejects every provider when that set is empty and rejects a disabled
provider or different query before writing. Provider polling and scheduling
are owned by the dedicated `ProjectionCollectionCoordinator`, invoked once per run by
`scripts/collect_projections.py` (operator one-shot) and by each beat of the
`scripts/projection_collection_service.py` Railway service. It
uses one database-backed lease, reads the canonical Event Catalog before
polling, and records outcomes through the same recorder seam; it never runs
from a request route. After each poll, and on a run where newly started games
make a provider poll unnecessary, it is also the sole normal writer of
immutable closing sets. The Event Catalog's first observed started timestamp
is the fence; legacy started rows fall back to their schedule. Closing identity
includes the exact normalized projection `query_key`, so a set cannot cross
query contracts. Migration `043_projection_collection_control` adds the
collector lease/state tables and Provider Poll duration field; migration
`044_projection_closing_sets` adds the durable event start field and closing
tables.
Migration `043_projection_collection_control` adds the collector lease/state
tables and the Provider Poll duration field; migration
`044_projection_closing_sets` adds the durable event start field and closing
tables.
Migration `045_projection_mapping_replay` adds typed unresolved Projection
Observation identity evidence, immutable source-observation lineage, the active
generation/replay-time scope fence, and the database-only mapping replay
generation seam. Migration `046_projection_observation_prices` adds the
canonical comparable price triple (`price_kind`, `price_value`, `price_scope`)
to Projection Observations; it is additive and defaulted, so every row archived
before it reads as `unpriced`, and no archived source document or checksum
changes.
The reader retains scopes for every registered archive provider independently
of the enabled registry. A provider
removed from `DFS_ENABLED_PROVIDERS` therefore ages out through the 15-minute
eligibility window rather than disappearing when dependencies are rebuilt;
disabled providers are not counted as required coverage and immutable evidence
is not deleted. Removing the last enabled provider follows the same rule: its
contribution expires after 15 minutes and never receives the six-hour
enabled-provider fallback.

Publishing the board needs both halves of that configuration.
`DFS_BOARD_ENABLED=true` says the route may be exposed and
`DFS_ENABLED_PROVIDERS` says which providers it may call; either alone
publishes nothing, and `GET /api/dfs/board` answers an authenticated request
with `404 dfs_board_disabled` before reading its query string. Both default to
off in **every** environment, including local development and tests, so a
deployment opts in explicitly. `DFS_BOARD_ENABLED=true` with an empty registry
is refused at startup with `ConfigurationError` in every environment, rather
than exposing a route that could never call a provider.

A request-time board read has a 15-second deadline by default
(`DFS_BOARD_DEADLINE_SECONDS`, which cannot exceed 15). The projection
collector reads through its own board, with
`PROJECTION_COLLECTION_BOARD_DEADLINE_SECONDS` (45 seconds) and every enabled
provider in flight at once. Each DFS GET defaults to a 3-second
connect cap and an 8-second read cap, both reduced to the remaining absolute
budget. A safe GET receives at most one retry for a timeout or HTTP 429, 500,
502, 503, or 504; access-denied, ordinary 4xx, and malformed responses
are not retried. Dabble fixture-detail concurrency defaults to 3. These
settings apply only to DFS providers and do not change NBA Stats or
PBP Stats timeout/health signals.

The injected DFS snapshot cache stores only complete, normalized
`ProviderSnapshot` values in Redis. Its default fresh window is 300 seconds and
its maximum stale-if-error age is 1800 seconds; both scalar settings can be
overridden per provider with `DFS_DABBLE_CACHE_FRESH_SECONDS` and
`DFS_DABBLE_CACHE_STALE_IF_ERROR_SECONDS` (and the equivalent provider name).
The cache key contains the provider, semantic NBA query, and adapter-contract
version. Boards are never serialized. A partial observation is returned to its
caller but cannot replace a complete Redis value. A stale complete value is
returned only after a later expected upstream failure, with bounded cache
provenance on the provider outcome. Redis errors fail open to direct upstream
work and never create an in-process stale store; single-flight suppression is
per worker only.

Both windows are exact decimal seconds inside one **time-window domain**, owned
by `app.domain.freshness` and enforced at startup: a window is at least `1E-6`
seconds (the microsecond every age is measured at) and at most `1E+9` seconds
(about thirty-one years), and a provider's fresh window may never exceed its
stale-if-error age. A boolean, a nonfinite value, a value outside that domain,
or a fresh window past its own ceiling raises `ConfigurationError` naming the
variable and the domain, never quoting the value.

The ordering is a runtime invariant, not only a configuration check: the same
`cache_window_policy` decides it wherever a cache is built, so a directly
constructed `ProviderSnapshotCache`, a `ProviderSnapshotCacheCoordinator`, and
a coordinator-decorated provider are all refused a fresh window past their
stale-if-error age. Equal windows are accepted, because a fresh window is
exclusive at its endpoint and a maximum age is inclusive at its own.

Every catalog and mapping window enters the same domain in its own unit and is
kept exactly: `EVENT_CATALOG_MAX_AGE_HOURS`,
`EVENT_MAPPING_MATCH_WINDOW_HOURS`, `SLATE_SCHEDULE_MAX_AGE_HOURS`, and
`PLAYER_GAME_LOG_MAX_AGE_HOURS` in hours, `ATHLETE_CATALOG_FRESHNESS_DAYS` in
whole days. They are read as
exact decimals rather than through a float, bounded once at startup, and only
then converted to a whole-microsecond `timedelta` — so an absurd window is one
typed configuration error rather than an `OverflowError` from a service
constructor. Direct service overrides (`EventCatalogService(max_age=...)`,
`event_match_window(...)`, `AthleteCatalogService(freshness_days=...)`,
`SlateService(schedule_max_age=...)`, and
`PlayerGameLogRepository(stats_surface_max_age=...)`) use the same authority,
so a service built by hand can hold no window an operator could not configure.
Because the cache and the comparison board read the identical
authority, every configuration the process starts with can be used by both.

Those same two windows decide comparison freshness, through one shared boundary:
a fresh window is exclusive at its endpoint and a maximum age is inclusive at
its own. A snapshot inside its provider's fresh window is contemporaneous — an
observation exactly one window old is not, at the cache and on the board alike;
one past it may still enter a Comparison Group as explicitly stale while its age
is at most the stale-if-error age; beyond that its markets stay visible on the
board but enter no group. `DFS_COMPARISON_MAX_MARKETS` is the post-filter comparison-board
ceiling and defaults to 10000. A read that observes more markets than the
ceiling is refused with `board_too_large`, the observed count, and the
supported narrowing filters; it is never truncated.
`PROJECTION_ARCHIVE_MAX_MARKETS` is a separate pre-persistence ceiling for one
normalized provider evidence snapshot and also defaults to 10000. Raising or
lowering either limit does not change the other; an archive rejection writes no
poll, snapshot, observation, generation, or Latest state.

## Defaults and validation

Local and test startup is credential-free by default:

- `DATABASE_URL` defaults to `sqlite:///nba_play_types.db`.
- Redis remains optional; a failed connection disables caching.
- OpenAI fallback is enabled only when both `ENABLE_LLM_FALLBACK` is truthy
  and `OPENAI_API_KEY` is present; `NLService` builds no OpenAI client
  otherwise. Without a key, deterministic NLP remains available.
- `LLM_CONFIDENCE_THRESHOLD` (default `0.9`) is the parser confidence below
  which a query is routed to the LLM fallback.
- `LLM_SHADOW_SAMPLE_RATE` (default `0`, off) is the fraction of confident
  NLP parses also sent to the LLM in the background to measure disagreement;
  see `docs/NLP_SYSTEM.md`. It has no effect while the fallback is disabled.
- Firebase is optional until a protected request is made. The explicit
  `FIREBASE_ADMIN_DISABLED=true` bypass is accepted only in development,
  testing, or local environments.
- CORS defaults explicitly to `http://localhost:3000` and `http://localhost:5173` (the Vite dev server) for local development.
  `CORS_ALLOWED_ORIGINS` is a comma-separated list of exact `http://` or
  `https://` origins; wildcard `*` values are rejected.
- Athlete and event catalogs have independent persisted freshness policies;
  refreshes require explicit seasons and do not use a wall-clock season default.

Production startup raises `ConfigurationError` with the invalid field names
when `DATABASE_URL` still points at the bundled SQLite fixture, Firebase
credentials are absent/invalid, `CORS_ALLOWED_ORIGINS` is not explicitly set,
`DFS_ENABLED_PROVIDERS` is omitted, or the local bypass is enabled. This prevents the process from starting with a
configuration that cannot enforce its security contract.

Production and staging startup also fail closed when the live database schema
is behind the code. `create_app()` compares the applied migration head in
`schema_migrations` against the head the code expects and raises
`SchemaBehindError` when the database is behind, so a release that ships ahead
of an un-applied migration cannot serve traffic (see the Schema maintenance
section in `docs/ARCHITECTURE.md`). This guard is not part of the typed
settings model: it reads the one operational escape hatch `ALLOW_SCHEMA_DRIFT`
straight from the environment. `ALLOW_SCHEMA_DRIFT` defaults to enforcing;
setting it to a truthy value downgrades the fatal drift error to a loud warning
for emergencies only and should be removed once `python scripts/migrate.py` has
migrated the database. The guard is inert for local/testing environments, the
read-only demo fixture, and databases that record no migration head.
Firebase may use a service-account file, hosted JSON, or the complete
three-field credential set. A configured file path must exist when it is the
only credential source; valid JSON or all three fields take precedence when a
legacy path remains configured but is unavailable or unreadable. A configured
path that exists but is not a regular file is always rejected at startup. A
file used as the only source must contain readable service-account JSON with
the required fields.

For example, a deployment should set:

```bash
CORS_ALLOWED_ORIGINS=https://stats.example.com,https://admin.example.com
```

## Current season rule

`current_nba_season(today)` uses the October boundary: October through
December belong to the season beginning in that calendar year; January through
September belong to the season beginning in the previous calendar year. For
example, September 30, 2026 is `2025-26`, while October 1, 2026 is `2026-27`.
The computed value is the collectors' and schedule ingestion's season, and the
fallback for request reads when nothing better is known. Request reads do not
use it directly (`app/services/research_season.py`):

- Reads of published data (Search and NL, profiles, Matchups, Targets, Diet
  baselines, default game logs) use the active player-game-log publication's
  season, so the rollover never selects a season with nothing published.
- The Slate and the next opponent's game read the season containing the date,
  falling back to the previous season while the new one has no stored
  schedule; an offseason date is then an empty Slate rather than a 503.
- A Matchup's or Matchup Selection's own game (event, Player Pool, injuries)
  is read in the season its game ID names, while its evidence stays on the
  published season.
- The Player Pool reader is scoped to the calendar season projection
  collection records under, and reads whatever season a request names.

`NBA_CURRENT_SEASON` is an explicit value, and every one of these reads defers
to it, so a pinned deployment reads only the pinned season.

Tests can pass an explicit date to `current_nba_season` or a mapping to
`load_settings(environ=...)` without changing process environment state.

`NBA_STATS_TIMEOUT_SECONDS` is reserved for `stats.nba.com` calls made through
`nba_api`. `NBA_API_TIMEOUT_CONNECT`, `NBA_API_TIMEOUT_READ`, and
`NBA_API_MAX_RETRIES` configure the PBP Stats adapter's shared HTTP session;
the two providers therefore keep distinct timeout and health signals.
