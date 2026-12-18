# Architecture

This document records the interfaces and seams that are expensive to rediscover from code. The endpoint catalog lives in [API_DOCUMENTATION.md](API_DOCUMENTATION.md), and natural-language parsing details live in [NLP_SYSTEM.md](NLP_SYSTEM.md).

## Runtime shape

`app.create_app()` constructs the Flask application, initializes optional dependencies, registers JSON error handlers, and attaches blueprints. `run.py` is the local entry point; Gunicorn imports `wsgi:app` in production.

### Pre-forking process model

The Procfile runs `gunicorn --config gunicorn.conf.py wsgi:app`. The committed
config keeps the worker settings (`WEB_CONCURRENCY` gthread workers, default 8, × `GUNICORN_THREADS` threads, default 2, 180-second
timeout, 5-second keep-alive, recycling after 1000 ± 100 requests, bind
`0.0.0.0:$PORT`) and sets `preload_app`: the master imports `wsgi:app` once,
building the whole dependency graph, including the natural-language parser
and its spaCy model, and every worker is forked from it. Workers share those
pages copy-on-write, and a worker recycled by `max_requests` is forked in
well under a second instead of rebuilding the app. Before the first fork,
`when_ready` closes the master's pooled database connections and calls
`gc.freeze()`, moving the boot-time objects into the collector's permanent
generation so worker collections never write to (and copy) shared pages.
Gunicorn's control socket is disabled so the master stays single-threaded
whenever it forks.

State that must not cross `fork` is owned per worker:

| Resource | Handling |
| --- | --- |
| Durable refresh dispatcher | The config sets `STATSPLUS_DEFER_DATA_REFRESH_DISPATCHER=1` before the app loads, so the master constructs `DataRefreshJobService` with `defer_start=True` (no recovery dispatch, no poller thread, no claimed lease). `post_fork` calls `start_dispatcher()` in each worker, which generates that process' lease owner (`uuid:pid:thread`) and then dispatches and, unless `DATA_REFRESH_POLLER_ENABLED=false`, starts the poller as construction does elsewhere. Each start logs one INFO line, `Data refresh dispatcher started pid=<pid> owner=<owner> poller=on` (`poller=off` where the setting disables it), so a deploy's logs show one line per worker, each with a distinct pid and owner. A service whose dispatcher started before a fork refuses to start in the child. |
| SQLAlchemy engine pool | `post_fork` calls `engine.dispose(close=False)`, so a worker never reuses a DBAPI connection opened in the master. |
| Redis client | No action: redis-py's connection pool records its pid and resets itself on first use in a new process. |
| Firebase Admin | No action: `initialize_app` parses credentials without I/O or threads; the auth client and its HTTP session are built lazily in the worker that verifies a token. |
| Sentry client | `post_fork` calls `init_sentry()` when `SENTRY_DSN` is set, so each worker owns its client and its transport thread; the single-threaded master never starts the SDK. |
| `ThreadPoolExecutor`s (refresh jobs, DFS snapshot cache, per-call provider pools) | No action: executors start threads only on `submit`, which the master never reaches. |

`run.py`, the test app factory and scripts never set the deferral variable and
keep starting the dispatcher when the service is constructed; `post_fork`
removes it from each worker's environment so processes a worker starts do the
same. The `projection-collector` beat is the exception: it sets the variable and
never starts the dispatcher, because it leaves with `os._exit`.

Trade-off: an import-time or app-factory failure now stops the master, and so
the deploy, rather than failing one worker at a time; and code or settings
changes still need a full restart, because recycled workers inherit the
master's app instead of re-importing it.

Blueprints are intentionally thin HTTP adapters:

| Seam | Modules | Responsibility |
| --- | --- | --- |
| HTTP | `app/routes/` | Parse requests, apply auth, call services, shape status codes |
| Business logic | `app/services/` | Fetch, combine, filter, and serialize NBA data |
| Natural language | `app/services/nl_query/`, `nl_service.py`, `llm_service.py` | Deterministic parsing first, optional LLM fallback |
| Infrastructure | `app/utils/` | Database engine, Firebase, Redis, provider HTTP configuration |
| Persistence | `app/models/`, `app/migrations.py` | SQLAlchemy models, sessions, and application-schema migrations |

Application errors cross the HTTP boundary through `app.errors`. Routes and
services may raise `InvalidInputError`, `ResourceNotFoundError`,
`ProviderUnavailableError`, or `InvalidConfigurationError`; the app factory
registers handlers that return the documented `{ "error": { "code", "message"
} }` shape. Optional `detail` values are logged for operators and never sent
to clients.

`app.dependencies.build_dependencies()` is the single production assembly
point for the database engine, cache client, providers, services, durable job
coordinator, and provider-health service. The app factory constructs that graph
once and stores it in `app.extensions["dependencies"]`. Route modules contain
read-only handles that resolve objects from the active app; importing a route
never selects a database, connects to Redis, initializes Firebase, or loads a
parser. Tests can provide a complete replacement graph through the
`DEPENDENCIES` app-factory override without patching module globals.

## Data-source seams

The app reads from five distinct sources:

| Source | Access path | Expected behavior |
| --- | --- | --- |
| Bundled SQLite demo data | `app.utils.db.get_engine()` | Default, offline-capable read path |
| NBA Stats | `app.providers.nba_stats.NBAStatsAdapter` → `nba_api` → `stats.nba.com` | All live NBA calls use one injected, instrumented adapter with schema validation and a process-shared bound; bounded by `NBA_STATS_TIMEOUT_SECONDS` |
| PBP Stats | `app.providers.pbp_stats.PBPStatsAdapter` → shared `requests.Session` → `api.pbpstats.com` | Normalized play-by-play aggregates, refreshes, retries, telemetry, and the separate PBP health probe |
| NBA LiveData | `app.providers.nba_live_data.NBALiveDataBoxscoreAdapter` → shared retrying session → NBA-hosted LiveData S3 | Final-score witness for every governed ledger game, and fail-closed traditional box-score fallback when primary PBP evidence is malformed or lost events; accepted composite observations retain both source documents. From 2026-27 its play-by-play `heave` actions are subtracted from PBP Stats FGA/3PA, matching NBA.com; each team with a heave must then have the final LiveData box score's 3PA, so attempts PBP Stats already corrected are not reduced twice; any other difference from NBA.com goes to the box-score reconciliation. A play-by-play that is unavailable or unfinished, a missing box score, or a mismatch never lets PBP Stats attempts through |
| NBA injury report | gated `app.providers.nba_injury_report.NBAInjuryReportProvider` → injected `requests.Session` | Disabled by default; one current PDF observation only after the feature gate is explicit |

Redis is an optional cache. Connection failure disables caching without blocking startup. After startup, a Redis connection or timeout error opens a per-process breaker in `NBAGameCache` (`REDIS_FAILURE_COOLDOWN_SECONDS`, 30 s) during which `get`/`set`/`delete` bypass Redis instead of paying the socket timeout on every call; `get_cache_stats()` reports `circuit_open`. OpenAI is an optional structured-output fallback for natural-language parsing below `LLM_CONFIDENCE_THRESHOLD`. Firebase is optional for local development but should be configured in production.

The default database URL is `sqlite:///nba_play_types.db`, relative to the current working directory. Run commands from the repository root or set an absolute `DATABASE_URL`.

Runtime configuration is loaded and validated once by
`app.config.settings.load_settings()`. The resulting typed `RuntimeSettings`
object is attached to the app and passed into request services; see
[SETTINGS.md](SETTINGS.md) for the field and environment-variable contract.
The app factory configures Flask-CORS from `RuntimeSettings.cors`; it never
falls back to a wildcard origin. Local development uses the explicit
`http://localhost:3000` and `http://localhost:5173` (Vite) defaults, while production requires
`CORS_ALLOWED_ORIGINS`.

Protected requests verify their Firebase bearer token on every request. The
verified profile is still resolved against the durable user row each time, but
an unchanged row writes `last_login` at most once per 15-minute interval;
profile changes and new users persist immediately. This bounds authentication
write amplification without caching authorization, claims, or revocation
decisions.
The explicitly enabled local development bypass (`FIREBASE_ADMIN_DISABLED`)
provisions the `dev-user` durable user row through the same
`create_or_update_user` seam when it first attaches, tolerating a failed
provision with a warning only, so local Target writes clear the
`targets_firebase_uid_fkey` exactly as verified-token writes do.

### Projection Provider registry

`app.providers.registry` is the single authority on which DFS providers exist.
One `DFSProviderRegistration` carries a provider's name, the callable that
builds its adapter, and the static entry payout tables the provider publishes
outside its API. Everything that needs to name a provider reads the registry
and nothing else: `DFS_ENABLED_PROVIDERS` and `PROJECTION_ARCHIVE_READ_PROVIDER`
validation, adapter construction in `app.dependencies`, the board's known and
disabled provider sets, the `providers` query filter, the projection archive
read and recording scopes, the statistic catalog's provider vocabulary, and the
pytest parameterization of the shared compliance suite.

A name the registry does not admit fails configuration with
`ConfigurationError`. A registration whose builder returns something that is
not a `ProviderSnapshotProvider` fails `build_dependencies` with the same
error, so a nonconforming provider stops the process rather than the first
collection run. `registered_dfs_provider` admits one further registration for
the duration of a block; it exists so onboarding can be demonstrated to be a
registration plus adapter evidence and nothing else.

A registration may also declare `live_max_age`, how long a confirmed
projection of that provider stays live in the Player Pool (the archive default
is 15 minutes). Only `prizepicks` does: its lines come from the hourly Odds API
beat (see "PrizePicks lines from the DFS region"), so a line is live for 90
minutes. `app.dependencies` hands the registry's windows to
`LatestProjectionPlayerPoolReader(provider_live_max_age=...)`, which refuses a
window for a provider without a read scope or one longer than the six-hour
failure fallback.

Onboarding a provider is therefore: one registration, its statistic-catalog
label mappings, and recorded evidence in
`tests/providers/test_dfs_adapter_contract.py`. That suite is parameterized
from the registry and requires, per provider, a complete retrieval, an empty
board, a partial retrieval whose omitted record carries typed coverage, a typed
upstream failure, a market identity that does not move between two retrievals
of one payload, selections whose prices and modifiers are in the closed
vocabularies, a canonical archive document that round-trips byte for byte,
numbers and documents inside the archive's bounds, and one board that reaches
Latest Player Projections, the database-first Player Pool, and a Closing
Projection Set. `tests/providers/fourth_provider.py` is a recorded fourth
provider that passes it with no application code naming it.

### Comparable Projection prices

Providers publish prices in different shapes: Underdog quotes American odds per
selection, Dabble a decimal price per selection in its fixture detail's
`prices[]` (joined on market and selection id), Polymarket decimal prices
derived from its Yes/No asks, PrizePicks nothing at all in its API.
Every `Selection` therefore states one canonical triple, additive to the
existing `american_price`/`decimal_price` fields, which are unchanged:

- `price_kind` ∈ `american`, `decimal`, `multiplier`, `unpriced`
- `price_value` — the exact published `Decimal`, `None` when unpriced
- `price_scope` ∈ `selection` (odds for this leg alone), `entry` (the slip-level
  payout the leg takes part in, which depends on the entry's leg count)

An adapter states the triple only when the provider prices a selection outside
its payload — PrizePicks' entry payout table, declared in the registry, and
Dabble's 2-pick 3x entry (`multiplier`, `entry`) on every line that is not
near-even, or `unpriced` for a one-sided or unpriced pair (crf04/statsplus#435). Every
other case is derived once, at the shared normalization seam, from the fields
the adapter already retained: an American price, then a decimal price, then a
single payout-multiplier modifier priced at entry scope, and otherwise
`unpriced`. All the priced sides of one market must agree on kind and scope; a
market whose sides disagree is a `MalformedProviderResponseError`.

`SelectionModifier.kind` is the closed vocabulary `payout_multiplier`,
`line_adjustment`, `promo`; Underdog's `payout_multiplier` and the legacy
`multiplier` both normalize to `payout_multiplier`, and an unrecognized kind is
a `CoverageRecordMalformed` rather than a retained string. `MarketVariant`
likewise maps PrizePicks' `demon` and `goblin` to `ALTERNATE` and Underdog's
`balanced` to `STANDARD`, always retaining the provider's own word as
`variant_label`. A variant word outside that closed map stays `UNKNOWN`: it is
retained and archived, and it is never targetable, so naming a new provider
word is a reviewed change to one map rather than a silent drop downstream.

An archived observation carries the market's triple in
`projection_observations.price_kind`, `price_value`, and `price_scope`.
`price_value` is null whenever each side of the market states its own number —
two-sided odds — because that is a fact about the sides, which stay in the
archived source document. A market that offers no priced side is evidence
rather than something to select from: it is archived, and it is excluded from
`targetable`, from Latest Player Projections, from the database-first Player
Pool, and from closing membership. A mapping replay recomputes that decision
from the observation's own archived source document — not from the stored price
columns — so a row archived before migration 046 (whose columns were
backfilled to `unpriced`) keeps the price its document still carries, and its
targetability, across the replay.

The market's posted line is stored the same way: `projection_observations` and
`latest_player_projections` carry `line_value`, the market threshold as a
number when it is non-negative and null otherwise (migration 064, additive and
never backfilled). Only targetable rows reach Latest and closing membership, so
the Player Pool reader folds lines from exactly the targetable markets into
`PoolPlayer.lines` (`{provider: {market: line}}`). Within one provider, player
and market the served line is the one most recently confirmed, so a line the
provider reposts under a new market id (as Dabble does on every line move)
replaces the older one, live, stale-served and frozen alike. Two distinct lines
confirmed by that same poll contribute neither, equal lines collapse to one,
and a row stored before migration 064 contributes none
until that provider's next changed snapshot rewrites it. A mapping replay
re-derives the line from the archived source document, as it does the price.

Each pick's Over and Under are stored the same way as `over_price` and
`under_price`, integer American prices on `projection_observations` and
`latest_player_projections` (migration 072, additive and never backfilled).
They are derived at write time from the per-side selections, which the market
level `price_value` cannot hold when the sides differ: only `underdog`,
`dabble`, `novig`, `polymarket` and `kalshi` (entry-scope payouts never)
contribute, a decimal price converts half away from zero, and a prediction market with an
unpriced side or `1/d_over + 1/d_under > 1.10` stores neither. The Player Pool
reader folds them into `PoolPlayer.line_prices` beside `lines`, keeping a market
only when its line is kept and its provider stated one price pair. A mapping
replay re-derives them from the archived source document.

The canonical archive document carries the triple as schema version 2. A
document is read back and re-encoded in the version it declares, so every
snapshot archived before this change keeps its exact bytes and therefore its
checksum. Changing the canonical form again means bumping
`SNAPSHOT_SCHEMA_VERSION`, adding the new version to
`SUPPORTED_SNAPSHOT_SCHEMA_VERSIONS`, and teaching
`serialize_provider_snapshot` to emit the older shape when asked for it —
never rewriting an archived document in place.

## Provider telemetry and correlation IDs

Every request is correlated with one safe ID. `app.utils.request_id` accepts an
inbound `X-Request-ID` only when it matches `^[A-Za-z0-9._:-]{1,128}$` and
otherwise generates a fresh UUID; the app binds it to `flask.g.request_id` in a
`before_request` and echoes it on the `X-Request-ID` response header. The same
ID flows into provider telemetry events, so a log, a provider event, and a
response header share one correlation key. CORS responses add
`Access-Control-Expose-Headers: X-Request-ID` so the browser can read it.

Application logs are one JSON object per line on stdout (Railway tags stderr
as `error`), configured by `app.utils.json_logging`: `level` (lowercase),
`logger`, `message`, `request_id` inside a request context, and `exception`
(the full traceback, newlines escaped) when the record has `exc_info`.

When `SENTRY_DSN` is set, `app.utils.sentry_setup` reports unhandled exceptions
and ERROR logs to Sentry as events tagged with the full `request_id` (the
`(ref ...)` the UI shows is its first 8 characters), the environment, and the
release (`RAILWAY_GIT_COMMIT_SHA`). The `before_send` scrubber drops request
bodies, cookies, query strings, every request header outside a short allowlist
(`Accept*`, `Content-*`, `Host`, `User-Agent`, `X-Request-ID`), users and
breadcrumbs, and redacts credentials, e-mail addresses, SQL bind parameters and
Postgres `DETAIL:` lines from messages. Tracing samples
`SENTRY_TRACES_SAMPLE_RATE` of user requests (default `0.05`; an out-of-range
value falls back to the default); collector ingestion (`/api/collector/`),
health checks and `/api/internal/` routes are never traced. The `app.errors` handlers report a 5xx failure as one exception event with its
traceback (exception messages pass through the same credential redaction as the
logs) and the ERROR log record for that failure is dropped, so nothing is
reported twice; other ERROR logs become log events.
Without a DSN the SDK is never imported.

`before_request` also records a `perf_counter` start and `after_request` emits
one INFO lifecycle line for every route, including handled error responses:
`request method=... rule=... status=... duration_ms=... request_id=...
targets_cache=...` — the URL rule, the response status, the wall duration per
request, the correlation ID, and the Target backtest cache decision. The route
stamps the `targets_cache` field (#279) from the cache state the Target
backtest service returns, as
`hit` when the shared Redis result cache served the saved-Target Backtest, as
`miss` when the request computed and wrote it, as `bypass` when some stream
refused and the result is written nowhere, and stays `-` when the feature is
off (no Redis client, or `TARGET_BACKTEST_CACHE_ENABLED=false`) — the Lab's
Draft Target read never touches the cache, so it never stamps a decision.
The every-Target read (`GET /api/user/targets/backtests`) stamps one value for
all its items through `aggregate_cache_state`: `hit` when every item is `ok`,
`miss` when any is `uncached`, and `-` when there are no Targets or the cache
is disabled or its generation read failed.
This line is
the source for latency/regression triggers; the in-process telemetry deques
are not. Unhandled catastrophic failures at shutdown skip after_request, so
they are the one request shape without a line.

External provider invocations and explicit local provider-normalization seams
are wrapped in one structured event (`app.utils.telemetry.ProviderEvent`).
`provider_call` identifies upstream work; `provider_normalization_call` is an
adapter-owned normalization/empty-result decision.  The latter is emitted
only when the local retrieval outcome says no upstream malformed or timeout
event already represents the terminal failure, so one underlying defect is
not counted twice:

| Provider | Seam | Operations |
| --- | --- | --- |
| NBA Stats | `NBAStatsAdapter` (via `nba_api`) | The closed `NBA_STATS_OPERATIONS` catalog in `app.utils.telemetry`: `health_probe`, `player_game_logs`, `player_game_logs_season`, `player_game_logs_recorded`, `player_diets_recorded`, `player_roster`, `team_roster`, `player_roster_recorded`, `league_opponent_team_stats`, `league_opponent_shot_chart`, `league_opponent_shooting_zone`, `team_game_log`, `league_player_shot_type`, `synergy_team_play_types`, `synergy_player_play_types`, `player_per36_stats`, `player_totals_stats`, `player_shooting_zone`, `player_shot_chart`, `player_gamelogs_against`, `schedule_whole_season` |
| NBA LiveData | `NBALiveDataBoxscoreAdapter` | `game_boxscore`; every governed ledger game reads its final score here, and the box score becomes evidence only after primary PBP evidence fails validation, with both source documents retained in the accepted composite observation. `game_playbyplay` for every 2026-27 ledger game, to exclude heaves from attempts; the same box score checks the corrected 3PA of each team with a heave |
| PBP Stats | `PBPTotalsAdapter` (shared retrying session) | The closed `PBP_STATS_OPERATIONS` catalog in `app.utils.telemetry`: `get_totals_player`, `get_totals_player_diet`, `get_totals_opponent`, `health_probe`, `player_game_logs`, `game_player_stats`, `team_game_log` |
| Dabble | `DabbleAdapter` (shared DFS snapshot contract) | Competition discovery, fixture fan-out, and fixture details are upstream invocation events (`competition_lookup`, `competition_fixtures`, `fixture_details`); the bounded snapshot normalization/empty-result decision is an explicit local seam (`snapshot_normalization`). Production requests share one pooled Requests session built once per adapter (pool sized for the capped detail fan-out); explicitly injected sessions serialize only their `get` call. The shared DFS transport owns one safe-GET retry. Dabble names a multi-player offering (first scorer, `to_score_25_plus_points`) with one `marketId` for every player, so a repeated market id with different content is excluded as `conflicting_source_identity` (skipped, warning kept) rather than malformed; it leaves the snapshot complete. |
| PrizePicks | `PrizePicksAdapter` (shared DFS snapshot contract) | Projection pagination remains inside the adapter; the closed telemetry operation is `get_snapshot`. No retry strategy is configured. |
| Underdog | `UnderdogAdapter` (shared DFS snapshot contract) | Appearance, player, and game joins remain inside the adapter; the closed telemetry operation is `get_snapshot`. No retry strategy is configured. |
| Kalshi | `KalshiAdapter` (shared DFS snapshot contract) | One open-game lookup (`open_games`: the `KXNBAGAME` events with their milestones, which carry the exact tip-off) and one paginated read per player series (`series_markets`: `KXNBAPTS`, `KXNBAREB`, `KXNBAAST`, `KXNBA3PT`, `KXNBABLK`, `KXNBASTL`). The shared DFS transport owns one safe-GET retry. A failed series makes the snapshot partial; a failed game lookup keeps Kalshi's estimated start times and also makes it partial. |
| Polymarket | `PolymarketAdapter` (shared DFS snapshot contract) | A prediction market, read from the unauthenticated Gamma `/events?tag_slug=nba&closed=false` listing (100 events per page, bounded page count); each player prop is one Yes (Over) / No (Under) market inside a game event. Over is priced at `1 / bestAsk` and Under at `1 / (1 - bestBid)` as decimal prices rounded to six places at selection scope, and a market missing either ask prices neither side. Per player, statistic and game, the line whose Over midpoint is nearest 0.5 is the one `standard` line (ties to the lower line); every other line is `alternate`, and several lines with no midpoint are all `alternate`. Only a book at most 0.10 wide (`bestAsk - bestBid`) has a midpoint, because an empty book such as 0.01 / 0.97 sits near 0.5 by construction and would otherwise beat the traded line; a lone line with such a book is `alternate` too. Only a midpoint within 0.15 of 0.5 can be standard: a tight book on a far rung is `alternate`, and a group with no line that close has no `standard` line. Game, period-scoped, futures and unmapped markets are excluded with typed coverage. The closed telemetry operation is `get_snapshot`; no retry strategy is configured. |
| Novig | `NovigAdapter` (shared DFS snapshot contract) | Market-list pages and one paginated event list (`/catalog/events?league=NBA`, joined to markets by `eventId`; the per-event route is throttled) come from the public v3 catalog; prices and player identity come from the web app's batch book endpoint (`api.novig.us/nbx/v1/markets/book/batch`, at most 150 market ids per call, browser-like headers). The closed telemetry operations are `market_page`, `event_page`, and `market_book_batch`, with bounded concurrency from the registry's `detail_concurrency` (at most four). A batch that answers 404 (one settled or removed market) is split in halves recursively until the stale market stands alone, and only that market is dropped, excluded as `ineligible_status`; a market whose batch entry is malformed, or whose batch cannot be read, is a malformed record and the snapshot is partial. Market-list pages hold 1,000 rows, so the whole catalog fits well inside the 25-page cap; overflowing the cap still makes the snapshot partial. A ladder of strikes collapses to at most one `standard` line per (player, statistic, game): the Over midpoint nearest 0.5, ties to the lower strike, counting only midpoints within 0.25 of 0.5. A group with no such midpoint, a lone strike included, is all `alternate`. A market that could not be read has no midpoint. No retry strategy is configured beyond the shared transport's one safe retry. |
| NBA injury report (`nba_injury_report`) | `NBAInjuryReportProvider` | One league-wide report read with the closed operation `get_injuries`; the newest report at or before now is found by stepping back through both file-name formats in at most 12 requests, where 403/404 means unpublished. Raw statuses are retained and only Probable, Questionable, Doubtful, and Out normalize canonically; `Available` stays raw with no canonical status. |

The DFS provider seam is `ProviderSnapshotProvider.get_snapshot(query,
eligible market statuses, and absolute retrieval deadline and return immutable,
market-centric provider snapshots. Canonical athlete, event, and statistic
filters remain central because provider IDs are only evidence until later
resolution. The shared model retains nullable provider identity and typed
source evidence, exact decimal thresholds and modifiers, original labels,
coverage, and complete/partial status. Adapters exclude ineligible offerings
without guessing missing facts; they expose no provider-specific public routes.
`NBAMarketQuery` rejects a non-canonical season before any provider call: the
two-digit end year must be the calendar year after the four-digit start year,
so `2024-99` fails at construction rather than reaching an adapter.

Kalshi is a prediction market, so its adapter reshapes a ladder rather than
reading a board: each player prop is one binary market per `N+` threshold
(`floor_strike` 39.5 is "40+"), whose Yes side is the Over and whose No side is
the Under. Each side is priced at `decimal_price = 1 / ask` in selection scope;
an ask that is absent (`1.0000` is Kalshi's empty ask) leaves both sides
unpriced. Per (game, statistic, player) the line whose Over midpoint
`(bid + ask) / 2` is nearest 0.5 is `STANDARD` (the lower line on a tie), and
every other line is `ALTERNATE`; with no midpoint a lone line is standard and
several are all alternate. The event ticker `<SERIES>-<YYMONDD><AWAY><HOME>`
orders the teams away then home, and the game's `KXNBAGAME` milestone supplies
the tip-off, because a market's `occurrence_datetime` is only an estimate
(hours after the game) that stays inside the six-hour event match window and
is used when no milestone is open. An empty venue is a complete empty snapshot.

Every provider number — a `MarketThreshold` value, a `SelectionModifier`
value, and a selection's decimal price — is converted once, at that single
boundary, into the **normalized numeric domain**: a finite `Decimal` whose
leading significant digit sits no higher than `1E+128` and whose last written
digit no lower than `1E-128`, the reviewed
`NORMALIZED_DECIMAL_PLACE_LIMIT`. The bound exists because an exact difference
costs one digit per base-ten place between its operands, so two accepted
values whose exponents were far apart would allocate that separation rather
than the digits a provider actually wrote. The range is far wider than any
real projection line, price, or multiplier; a value outside it is one
malformed provider field, refused with a typed `NumericDomainError` — a
`ValueError`, so each adapter's existing conversion into a typed malformed
record and `malformed_record` coverage code applies unchanged, and the message
never quotes the offending value. Membership is decided from a value's own
exponent and digit count, never by materializing the places between them, so
`1E+999999999` is rejected at the cost of its own two digits. Because the
domain is enforced there, nothing the contract accepts can later refuse to
enter a Comparison Group.

A selection's **American price** passes through that same boundary and is then
required to be a whole number: an integer, or a numeric value or numeric string
naming an integer exactly. A fractional value is refused rather than truncated
into a price the provider never quoted, and so are a boolean, a nonfinite value,
and a magnitude outside the normalized numeric domain. Each refusal is the same
`NumericDomainError`, so it reaches an adapter as the `ValueError` it already
converts into one typed malformed record instead of escaping as an
`OverflowError` past that translation.

`ProviderSnapshotCache` is an injected decorator around that seam. It stores
only complete normalized snapshots in Redis under a provider/query key that
includes the adapter-contract version; it never serializes a `DFSBoard`. The
cache sits below Statistic Catalog resolution, so a cached market carries
provider evidence only: a resolved market is refused on the way in, and a wire
value with a `statistic_match` is rejected as corrupt rather than decoded.
Fresh hits retain the snapshot's `retrieved_at` and expose bounded age metadata
as exact decimal seconds counted from whole microseconds, so the cache and the
comparison board state one number for one observation.

`app.domain.freshness` owns that boundary for every seam, and it states it once:
**a fresh window is exclusive at its endpoint and a maximum age is inclusive at
its own.** An observation exactly one fresh window old is therefore a miss
rather than a hit, and exactly `stale_if_error_seconds` old is still a permitted
stale fallback. Both canonical catalog TTLs are maximum ages and are inclusive
in the same way. The module also owns the exact time-window domain every
configured window is admitted through — no finer than one microsecond, no
longer than `1E+9` seconds — enforced at startup, so nothing a configuration
accepted can be refused by a request. Every window reaches its service through
that authority and only then becomes a whole-microsecond `timedelta`: the two
cache windows, both catalog TTLs, and the event-mapping match window, whether
they came from the environment or from a direct constructor override. The same
authority states the cache policy itself — a fresh window may never exceed the
stale-if-error age — wherever a cache is constructed, not only where settings
are read, so an injected coordinator cannot serve a value as fresh past the age
its provider permits it to be served at all. An observation age crosses these
seams the same way: `ProviderOutcome` normalizes `cache_age_seconds` once, on
construction, to an exact finite non-negative decimal, so no reader, comparison,
or serialized document is ever handed a NaN, an infinity, or a number that only
fails when a board finally compares it.
Partial refreshes are returned to the current caller but never written over a
complete value. A complete value past its fresh window is used only as a
stale-if-error fallback after a later expected total refresh failure. Redis
failure bypasses the cache without an in-process stale copy, and
`ProviderSnapshotCacheCoordinator` suppresses duplicate refreshes only within
one worker (there is no distributed lock). The cache is read before a flight is
registered, so a caller whose read missed while an owner was in flight can
still register once that flight retires; it reads the cache again inside its
own flight, before the provider, and adopts a fresh published value rather than
repeating the work. That second read is bounded by the same absolute deadline
as the first, and calls no provider once the budget is gone. A refresh caused
by a failed read does not look again, so Redis failure still bypasses the cache
for that call. Only a complete refresh is ever published, so when the earlier
owner returned a partial snapshot there is nothing to adopt and the later
caller does refresh again. An adopted value is reported as the hit it is, with
the age decided when its freshness was, and is never written back, so its
expiry stays where the publishing refresh put it. One flight shares the whole
cache decision: a follower adopts the owner's result or failure verbatim,
including
its cache status, age, and sanitized refresh-failure provenance, and never
substitutes a stale value from its own Redis read. When the owner's deadline
elapses before an uncancellable refresh finishes, that deadline failure becomes
the flight's decision immediately: the flight stays active, and every follower
receives the owner's failure verbatim however much later its own deadline is.
The late result then only drains and validates the abandoned work and retires
the key — it publishes nothing, and never turns the shared failure into a
success carrying cache provenance the abandoned request never had. A follower's
own deadline still applies to itself alone; it never abandons the refresh.

Publication is decided at a single instant, before the write: work that
finished at or after the deadline is never written, and a value written before
that instant is never retracted, so no concurrent reader can observe a value
that a later cleanup would remove again. A write that itself outlives the
budget still stands, but its caller is not served past its own deadline. The
absolute deadline is also enforced after the Redis read — including after a
read that fails slowly, which calls no provider at all — and before any value
is returned. Only an unusable payload is cleaned up, comparing and deleting
atomically so a newer concurrent value survives.

A cached payload is used only when its bytes are already exactly the canonical
document this codec writes, compared against the stored text rather than a
normalizing re-dump, so surrounding whitespace, reordered keys, and alternate
escapes are all rejected. A duplicate key at any nesting level is rejected
before decoding, because JSON's last-value-wins would otherwise let one payload
carry a second, conflicting document. Anything a constructor would normalize,
drop, canonicalize from an alias, or deduplicate is corrupt too, as is a value
no domain constructor can represent — a wire number whose conversion raises
`OverflowError`, for example. Every such failure is contained at this seam: the
key is deleted and the request becomes a miss. A closed vocabulary the codec
itself wrote — a scoring period, a selection direction — is decoded as the
member it names rather than as a provider label the snapshot never carried, so
the canonical check compares like with like; a provider alias stays a string
and is rejected by that same check.

Cache decisions are recorded once per request as bounded cache counters only;
the cache never emits a provider-operation event, and provider events never
increment the cache counters. A retrieval that makes many upstream calls (the
Dabble fixture-detail fan-out) therefore records many provider events and still
exactly one cache decision.

`DFSBoardService.get_board(query, context)` is the internal collector seam. Its
provider registry is injected explicitly; it never discovers or constructs
providers while collecting. Enabled providers run concurrently behind one
absolute `RetrievalContext` deadline. The child context is capped at the
lesser of the caller deadline and the board's configured deadline. Two boards
share the same providers and collaborators. The request-time board (Comparison
Board, `/api/dfs/board`) has a 15-second deadline that settings refuse to
raise, and at most three concurrent provider workers. The projection
collector's board answers no request: it has its own deadline
(`PROJECTION_COLLECTION_BOARD_DEADLINE_SECONDS`, 45 seconds) and one worker per
enabled provider, and the snapshot cache's refresh pool is sized to match, so
no provider waits behind another. A
complete empty snapshot is usable, while
partial snapshots remain one coherent provider observation with their original
`CoverageEvidence`; failed providers cannot remove usable snapshots from other
providers. Expected upstream failures become sanitized `ProviderOutcome`
reason codes (`timeout`, `deadline_exceeded`, `rate_limited`,
`access_denied`, `upstream_error`, or `malformed_response`), while unexpected
implementation defects propagate. Results and disabled-provider metadata are
sorted deterministically. The collector does not build comparison groups.
Before returning a board it does apply
the injected immutable Statistic Catalog to each market, preserving the
provider `StatisticEvidence` and attaching a typed canonical or unmapped
`MatchState`, and — when the governed mapping collaborators are injected — it
observes each market's athlete and event evidence through the resolvers
described below, reporting the governed outcomes on `board.mapping_outcomes` and
`board.event_mapping_outcomes` without ever removing a market.

### Statistic Catalog

`app/config/statistic_catalog.yaml` is the version-controlled source of truth
for the reviewed cross-provider statistic identities. The
`statistic_catalog_schema` loader owns YAML decoding and the implemented schema
version; the shared `app.domain.statistics` module owns the closed
`ScoringPeriod`, `StatisticUnit`, `MatchState`, and `MatchReason` vocabularies
plus the immutable typed `StatisticMatch`, while the catalog service owns
resolution. Schema v1's field vocabulary is exact and closed: a document has
`schema_version` (required, exactly `1`), optional `component_order`, and
`statistics`; each statistic has `id`, `label`, `unit`, `scoring_periods`,
`components`, and optional `provider_mappings`, `comparable`, and
`market_category`. `market_category` is the single governed source of Player
Pool eligibility and its public PTS/REB/etc. spelling. There are no
aliases — `version`, `canonical_statistics`, `canonical_id`, `display_name`,
`name`, `period`, `periods`, `ordered_components`, `mappings`,
`provider_labels`, `comparison_allowed`, and mapping `alias`/`aliases` are all
rejected, so two spellings of one reviewed fact can never disagree. The
document's values are read exactly rather than normalized: identifiers, units,
scoring periods, and provider names must already be the canonical value, labels
must carry no surrounding whitespace, and list fields must be lists (a scalar
`scoring_periods: full_game` or `provider_mappings: {dabble: points}` is a
defect, not a shorthand). Directly constructed `StatisticCatalog` values are
held to the same version.
`StatisticCatalog.load`
validates the document before constructing immutable `CanonicalStatistic`,
`StatisticMapping`, and `StatisticMatch` objects. Application dependency
assembly loads it before provider construction, so malformed schema, duplicate
canonical identities, duplicate/conflicting provider labels, invalid periods or
units, and inconsistent ordered components fail startup clearly. Route imports
never load or mutate the catalog. A market with absent statistic evidence is
given an immutable `UNMAPPED` match with reason `missing_statistic_evidence`
during snapshot resolution, so every market on `board.snapshots` carries an
explicit match; the provider's coverage evidence and observation remain
unchanged.

The catalog maps full-game points, rebounds, assists, three-pointers made,
steals, blocks, turnovers, PRA, PA, PR, RA, STKS, field-goal, three-pointer,
two-pointer, and free-throw attempts, and field goals, two-pointers, and free
throws made. Composite identities use
the reviewed component order (`PRA` is points, rebounds, assists) regardless of
the source label order. Dabble, PrizePicks, Underdog, Kalshi, Polymarket, and Novig labels are accepted
only when explicitly listed in the definition; provider evidence is matched
case-insensitively and preserves presentation evidence but does not infer
meaning. Scoring periods are resolved in one place — the provider adapter seam
(`resolve_scoring_period` in `app/providers/dfs.py`, applied by
`PlayerProjectionMarket`) — where a per-provider normalization rule governs the
period without rewriting the payload: an **absent** period label resolves to
`ScoringPeriod.FULL_GAME`, because PrizePicks and Underdog send no period field
on their standard full-game props (Dabble derives the same default from a
full-game stat composition); a **present** label maps to its specific period
(e.g. a first half stays first half, never silently full game); and a present
but **unrecognized** label stays `ScoringPeriod.UNKNOWN`. Only absence defaults
to full game — an unrecognized label is never promoted to it. The raw
`scoring_period_label` (including `None` for an absent label) is retained
verbatim as immutable evidence and is never synthesized from the resolved
period, so a resolved market is stable under `replace()` and the archive
round-trip. The catalog never guesses on top of this: a market that arrives as
`ScoringPeriod.UNKNOWN` stays `MatchState.UNMAPPED` with
`MatchReason.UNKNOWN_SCORING_PERIOD` and is not targetable. Unknown labels,
period-specific scoring periods, unit mismatches, and provider
fantasy labels return `MatchState.UNMAPPED` with a closed `MatchReason`, retain
the original provider evidence, and are not included in the board's
canonical-market view. This slice does not create
comparison groups or a public route.

### Live Player Pool

> Retired request-time path. As of the #110 database-only cutover this
> `PlayerPoolService`/`StoredPlayerPoolReader` request-time reader and its
> `player_pool_snapshots` writer are no longer wired into `build_dependencies`.
> The database-only projection reader below is the sole Slate/Matchup/Selection
> source; because nothing constructs the writer, no request refreshes the
> `player_pool_snapshots` table (an injected `LegacyWriteFence` adds defense in
> depth). The description here is retained for history until the table is
> dropped in #111.

`PlayerPoolService` consumes one `DFSBoardService` result for the current
season and the exact canonical game IDs on an ET Slate. It admits only
available, standard, full-game markets whose Statistic Catalog match belongs
to the closed Market Category vocabulary. Governed athlete and event mapping
outcomes join provider identities to canonical NBA player and game IDs; a
market without both joins cannot affect a slate count. Pool membership is the
union by canonical player ID, with deterministic Market Categories and
per-provider provenance retained on each internal `PoolPlayer`.

The Player Pool never synthesizes players. A scheduled Matchup lists
Rotation Players beside it (crf04/statsplus#459): players with no line who
played 10 or more minutes for their team in one of its last 5 games, read from
the stored game logs and the active Athlete Catalog. They never enter the
pool, its counts, or anything targetable. The pool persists the governed canonical
pool result for each season and exact Slate game set in the application
database; raw provider labels and identities do not enter this store. A
snapshot at most 15 minutes old is reused with its original provider
`retrieved_at` values. This is an inclusive reuse maximum age, not the
exclusive `fresh` window used by the lower provider cache. The first request
past that maximum refreshes lazily. Refresh replacement is atomic, and a
database refresh lease makes callers in different application workers for the
same scope share one refresh. The lease is normalized by the shared time-window
authority and is longer than the board's bounded collection/mapping operation;
publication is still fenced by ownership and expiry. Followers use bounded,
read-only exponential-backoff polling while a lease is healthy and attempt a
write takeover only after expiry. A partial refresh replaces the stored union with only its
usable providers and reports failed providers as `missing`. Only total failure
may stale-serve the preceding snapshot, through an inclusive six-hour maximum,
marking each contributing provider `stale-served`; cached provider outcomes
already marked stale retain that truth. After six hours the pool is
honestly empty and `unavailable`. A usable empty provider snapshot is `fresh`;
a failed provider is `missing`.
Only unanimously fresh observations make the aggregate `fresh`; unanimously
stale-served usable observations make it `stale-served`. Any mix of fresh,
stale-served, and missing observations omits aggregate status for the
frontend's partial/degraded derivation, and total failure is `unavailable`.
Unknown provider stat market
occurrences and unjoined athlete
or event occurrences, plus canonical athletes whose team is not one of the
governed game's teams, are counted in a bounded Player Pool telemetry event,
without
logging names, labels, or provider IDs.
Drop telemetry is slate-scoped: an event must first join to the requested Slate
before unknown-stat and athlete/team counters apply; an unjoined event is
counted separately, while a governed event on another Slate is irrelevant and
not counted. Aggregate pool `retrieved_at` is the oldest usable contributor
snapshot.

#### Projection archive expansion path

Migration 040 adds the durable projection evidence path without replacing the
legacy Player Pool reader. Migration 041 upgrades already-migrated databases
with poll promotion/failure state and per-offering confirmation time; it
backfills poll promotion only when the referenced v40 generation was a winner,
including unchanged confirmations that reference that winning generation and
are not older than its retrieval fence. Older/late unchanged polls and older or
equal-time losing changed generations remain non-promoted, while Latest
confirmation advances only to the newest temporally valid winning poll
retrieval time.
`ProjectionRecordingService.record_snapshot()` and
`record_failed_poll()` are the application recording boundaries and delegate
durable work to `ProjectionArchive`. They accept an already retrieved Complete
or Partial normalized `ProviderSnapshot`, or one bounded failure, and its
canonical season query. They write only when the provider and canonical query
key match the configured `ProjectionArchiveReadScope` set shared with the
request reader; a mismatch is
rejected before persistence instead of creating invisible evidence. The
lower-level archive retains multi-scope capability for internal use. It then
applies the independent `PROJECTION_ARCHIVE_MAX_MARKETS` pre-persistence bound;
the Comparison Board's `DFS_COMPARISON_MAX_MARKETS` never governs archival
evidence. It writes one Provider Poll for every distinct accepted provider
observation. A changed observation writes
one checksummed source-evidence document, immutable market observations, and
one materialization generation atomically. The evidence checksum covers the
entire canonical document, including `retrieved_at`, for later verification. A
normalized snapshot's markets are ordered first by governed provider market
reference and then by complete retained source evidence before serialization,
checksumming, ordinal assignment, or materialization. Provider array order
therefore cannot split one observation identity; supplied IDs, ID-less
references, and distinct variants remain separate deterministic offerings. A
separate query-scoped content checksum excludes only that retrieval timestamp,
so a later poll confirming identical markets and coverage records an unchanged
poll without duplicating the snapshot, observations, or generation when its
governed mapping inputs are also unchanged. Each generation additionally stores
a deterministic materialization checksum over resolved canonical identities,
category authority, targetability, and the other governed fields used by the
read model. If provider content is unchanged but that checksum changes, the
poll outcome is `rematerialized`: no Provider Snapshot is duplicated, while a
new immutable mapped-observation set and generation atomically replace Latest.
The generation and every mapped observation reference the exact accepted poll
that supplied their observation time. Their representative Provider Snapshot
may therefore have an older retrieval time when identical provider content was
deduplicated; `load_source_snapshot()` verifies that representative content,
while the poll link is the authority for the rematerialization event.
A caller
may supply the actual poll
start; otherwise `started_at` stays null rather than inventing a poll window,
and the acceptance time is the completion time. Poll outcomes are `changed`,
`partial`, `rematerialized`, `unchanged`, or `failed`. Failed polls carry a
bounded reason but no snapshot or generation; unchanged evidence points at the
existing immutable snapshot and generation.
Each poll also records whether it promoted materialized state. Valid late polls
remain immutable health evidence, but they cannot lower an offering's
confirmation time or mask an intervening provider failure. The temporal
promotion fence includes the newest completed failed attempt in the same
provider/query scope, using its actual poll start when supplied and otherwise
its honest completion time. The archive reads this chronology only after it
owns the durable scope fence; it does not discard a failure merely because that
failure committed after the waiting ingestion captured its acceptance time.
Evidence retrieved before that attempt remains
auditable as `older_not_promoted`, even when it arrives later, and cannot retire
Latest rows or clear the six-hour failure fallback. Evidence genuinely retrieved
after the failed attempt may promote and restore successful health. Read health
uses that same attempt chronology rather than failure completion order, so a
success retrieved after a failed attempt began remains the recovery even when
the older attempt finishes and is recorded later. Exact failed-attempt replay
retains its original poll identity and cannot change that ordering.
Accepted snapshot identity is provider, governed query, provider retrieval
instant, and exact evidence checksum. Delayed delivery of that same evidence
returns its persisted result without adding a poll, generation, observation,
or Latest mutation, regardless of a different start or acceptance time. Replay
lookup also joins that identity through the persisted snapshot, so poll IDs
created before the transition migration remain idempotent after upgrade. A
newer provider retrieval instant with unchanged content is a distinct health
confirmation. Failed-attempt identity remains separately tied to its actual
attempt timing. Query status filters are sorted exactly as the
Provider Snapshot codec sorts them, so caller order cannot split one archive
scope. `observation_count` always means the number of normalized observations
present in that accepted snapshot, including unchanged attempts; it is not the
number of newly inserted rows.

Provider polling is coordinated by `ProjectionCollectionCoordinator`, which is
constructed once in application dependencies for the dedicated collector
process. The long-lived Railway service (`scripts/projection_collection_service.py`)
imports only the standard library and starts one child process per five-minute
wake (the same script with `--beat`); the child builds settings, Redis/cache
clients and provider executors, runs the coordinator once and exits, so the
few hundred megabytes a beat allocates are returned to the system instead of
being retained by a long-lived allocator (it held about 1.8 GB). A beat ends
with `os._exit` after flushing its output and Sentry, so a provider worker
thread still blocked after the board deadline cannot keep the child alive; the
service also kills a child that runs past `BEAT_TIMEOUT_SECONDS` (240 s, start-up
plus the 180-second lease with a minute to spare; the service cannot read
settings, so raise this constant whenever `PROJECTION_COLLECTION_LEASE_SECONDS`
or `PROJECTION_COLLECTION_BOARD_DEADLINE_SECONDS` goes up), logs it and starts the next beat when
that beat's five minutes are up. A killed beat may have renewed the collector
lease just before it was killed, so a beat that finds the lease busy exits 3
and the service retries every 30 seconds, at most eight times in a row, before
falling back to the five-minute beat; the next poll still lands inside the
15-minute live window. A beat sets `STATSPLUS_DEFER_DATA_REFRESH_DISPATCHER=1`
before building dependencies, so it never claims a queued data-refresh job that
its forced exit would abandon; web workers own those jobs. The service
sleeps the beat after each child exits, so the cadence check is unchanged, and
it stops with exit code 2 when a beat refuses its configuration (no
`DATABASE_URL`, the demo database, or an interval that would let lines lapse).
The one-shot command builds one dependency graph for its single attempt.
It reads the canonical Event Catalog before taking the collector lease, so
offseason/no-due runs do not call a provider. The default board-wide
policy is every 30 minutes beginning 24 hours before the earliest non-postponed,
non-started event and every five minutes in the final two hours. Both intervals
and the horizon are configurable. A past scheduled timestamp does not stop the
poll during the bounded delayed-game window: governed event status
(live/final/postponed), rather than tip-off time, closes an active event's
collection window. A still-scheduled row more than the configured horizon past
tip-off is ignored as stale so an abandoned catalog row cannot pin offseason
collection forever. Each wake derives dueness from the last poll plus the
*current* interval, so crossing into the final two hours immediately adopts the
five-minute cadence instead of waiting out an earlier 30-minute deadline. The
one-shot `scripts/collect_projections.py` command uses this coordinator, not a
second ingestion path or an admin refresh route, and exits nonzero when board
collection fails for every due provider. Code-less Event Catalog rows use
recognized live clock text such as `Q3 5:22` as started while unknown clock text
remains conservatively pregame.

Migration 043 adds one singleton `projection_collection_leases` row and
per-provider `projection_collection_provider_states`. PostgreSQL locks and
fences the lease row using database time, so process-clock skew cannot steal a
live lease or write future poll/backoff state that suppresses the scheduled
collector. Dueness is derived from database-timed `last_poll_at` and
`backoff_until`; no separate poll-deadline column is stored. The owner renews
that lease around board and per-provider work; an expiry or takeover returns
the bounded `busy/lease_lost` outcome. Nothing renews it while the board runs,
and the board resolves athlete and event mappings for its markets after its
deadline, so settings refuse a lease (`PROJECTION_COLLECTION_LEASE_SECONDS`,
180 seconds) shorter than the collector board deadline plus 90 seconds. SQLite uses
`BEGIN IMMEDIATE` for local tests but is not evidence for the production
locking contract. A busy or overlapping run is a safe no-op. Provider outcomes
are persisted independently through the existing archive recorder, with
bounded exponential backoff/circuit-open state for failures and a bounded
Provider Poll duration. Stale-if-error cache fallback is failure health rather
than a successful poll, board-wide defects and omitted outcomes create bounded
failure rows, and no failed provider is retried faster than the current healthy
cadence. A failure from one provider cannot suppress another provider's
attempt. The coordinator's adaptive policy is intended to be woken by a
dedicated Railway service every five minutes.
Admin diagnostics expose only provider-safe last-poll/last-changed timestamps,
bounded freshness, failure/backoff state, active/unresolved counts, and lease
state; they never expose raw payloads or source identifiers. Request-time
readers remain database-only and never invoke the coordinator or a provider.
Each newer changed Complete snapshot replaces that provider/query's eligible
set in `latest_player_projections`, so suspended, unresolved, omitted, and
content-reidentified markets cannot leave an older latest pointer behind. An
accepted Partial snapshot replaces only explicitly observed market references;
omitted offerings keep their prior immutable observation and are carried into
the new atomic state generation. Failed polls change no Latest pointers. An
older snapshot remains immutable evidence but cannot move Latest backward. An
identical snapshot at the same observation time is idempotent. Conflicting
documents at the same provider/query observation time use one auditable fence:
the first snapshot accepted while holding the durable scope lock is the sole
promoted generation for that instant. Every later equal-time conflict is
retained as `same_time_not_promoted` evidence and cannot replace Latest, even
when its provider content checksum matches another conflicting evidence
document. An exact-evidence retry cannot rematerialize under changed governed
statistic/category inputs; mapping replay and advancement is a separate
workflow, not an ingestion-idempotency exception.
`older_not_promoted` records the corresponding older-snapshot decision.
Every write first enters a provider/season/query scope transaction. PostgreSQL
serializes both the initial unique scope-lock row insertion race and subsequent
decisions with the durable row selected `FOR UPDATE`. SQLite ignores that
clause, so the archive explicitly begins an `IMMEDIATE` write transaction
before inserting or reading the lock row; this makes
separate engine instances still serialize writers; SQLite therefore has
database-wide rather than per-scope writer concurrency. The in-process lock is
an additional same-engine optimization, not the durable guarantee. The
change decision, evidence inserts, full Latest replacement, and poll commit
therefore serialize as one transaction, and Latest can contain rows from only
one generation for the scope.
Thresholds, selections, modifiers, prices, provider labels, and source
identity round-trip through the existing strict Provider Snapshot codec; raw
upstream payloads are never stored. Governed identities and targetability are
relational fields beside that immutable evidence. Valid unresolved and
non-targetable markets stay in the archive but do not enter the live read
model. Provider market IDs use the established deterministic market-reference
authority, including its content-derived fallback when an ID is absent.
Conflicting repeated provider IDs are already rejected by the normalized
`ProviderSnapshot` contract, while equivalent repeats are collapsed there. If
ID-less markets nevertheless produce the same content-derived reference, every
occurrence stays in immutable observations and the first targetable occurrence
by source ordinal is the sole Latest pointer for that reference.

`LatestProjectionPlayerPoolReader` is the database-only read interface. Its
constructor requires one or more provider scopes sharing one canonical query,
and every read filters by those scopes. Within them it unions current Latest Player
Projections by canonical player, category, and provider without holding a DFS
Board or calling a provider registry. Each offering has a separate confirmation
time. Complete and unchanged Complete polls confirm the whole scope; Partial
polls confirm only included references. Confirmation is live through the
inclusive 15-minute window. After a failed poll it may be stale-served only
through the inclusive six-hour fallback. A required provider whose latest
successful poll is past the live window with no newer poll is overdue and
falls back the same way, but only for what that poll confirmed: a reference it
omitted is older than the poll and still expires at the live window. A
disabled provider receives no new confirmations and expires without deleting
Latest or immutable history.
Both the 15-minute live maximum and six-hour failure-fallback maximum enter
through `app.domain.freshness`, including direct reader-constructor overrides.
Populated Latest rows and successful Complete-empty evidence share one
`within_max_age` classification, so both inclusive endpoints are identical and
out-of-domain windows are rejected during construction.
Without an injected test clock the reader uses `app.domain.utc.utc_now`; stored
confirmation timestamps never substitute for the present and therefore cannot
freeze freshness.
`DFS_ENABLED_PROVIDERS` is the sole enablement authority. Dependency assembly
always retains read scopes for every registered archive provider,
independently of the enabled set, so rebuilding
the graph cannot hide a just-disabled provider. Removing the final provider
leaves those historical read scopes intact for expiry and audit, but the
application recording service owns an empty authorization set: every snapshot
and failure submission is rejected before persistence. With a partial enabled
set it authorizes only those provider/query scopes. The deprecated
`PROJECTION_ARCHIVE_READ_PROVIDER` supplies a compatibility/default recorder
identity only and never adds write authority. No disabled provider is required
or receives the failure fallback beyond the 15-minute live window. A targetable
row requires the canonical athlete's name as well as its governed IDs; an ID is
never displayed as a fabricated name. A game with current evidence reports
`state: live` and its oldest included `observed_at`; a game without current
evidence reports `state: missing` and `observed_at: null`. Latest rows and their
promotion-aware poll health are read in one database snapshot. PostgreSQL uses
`REPEATABLE READ`; SQLite uses one explicit read transaction. A writer
committing between those queries therefore cannot pair old Latest state with
new poll health. Every required provider is seeded into the public freshness
document. If it has no eligible row, its entry is `missing` with a null
retrieval time, except that a promoted Complete-empty poll is fresh successful
evidence with its actual retrieval time. A pool backed only by current
Complete-empty evidence is therefore live/fresh with zero players; its
game-specific state is also live with the successful evidence time when every
required provider is currently Complete-empty, so Slate and Matchup describe
the same empty board. A non-required provider's empty evidence remains explicit
at provider level but cannot lift missing required coverage to aggregate live.
With no required providers, eligible empty evidence may remain live only
through the same inclusive 15-minute disabled-provider window. Mixed or
incomplete provider coverage remains missing.
A provider with its own live window (`prizepicks`, 90 minutes) is classified
against that window instead of 15 minutes, and the aggregate observation time
(`freshness.retrieved_at` / `observed_at`, and each game's `observed_at`) is the
oldest of the providers on the default window, so an hourly provider is not
read as the pool's age between its polls. The provider reports its own
`retrieved_at` and status under `providers`; it alone sets the aggregate only
when no default-window provider has evidence.
Mixed provider states omit aggregate `status`; `partial` remains reserved for
a multi-game live read containing both live and missing game states. For a
multi-game read spanning live, closing, and missing phases, live evidence
controls aggregate and provider freshness. Closing timestamps never age the
live aggregate, and aggregate `status` is omitted because it does not describe
one uniform phase. If no live evidence exists, a non-empty closing pool takes
precedence over missing games.
`PROJECTION_ARCHIVE_READ_ENABLED` is the operator-controlled activation switch
for the sole reader; it defaults off and an operator flips it on at cutover (see
the rollout step in `docs/SETTINGS.md`). When it is enabled, dependency assembly
gives the same archive reader to Slate and Matchup. Matchup Selection uses a
thin adapter over that reader; scheduled missing state retains its unavailable
contract, while a started game's explicit empty closing set is a valid empty
pool and an outside player is a resource-not-found selection. It does not select
or call a legacy source. One request never combines archive and legacy facts.
The gate is refused when the configured database is the read-only demo fixture,
which cannot contain the archive schema. While the gate is off, an application
database still boots and every read route is honest: Slate and Matchup return
zero targetable players with no `projection_state`, and Matchup Selection
returns `503 provider_unavailable` — never a legacy fallback.

The #110 cutover removed the legacy request-time reader/writer wiring entirely:
`build_dependencies` no longer constructs `PlayerPoolService`,
`StoredPlayerPoolReader`, or `PlayerPoolSnapshotRepository`, so no request can
build a Player Pool or call a projection provider. That construction-removal is
the primary guarantee that no production path writes the empty legacy
`player_pool_snapshots` table. As defense in depth, `PlayerPoolSnapshotRepository`
also accepts an injected `LegacyWriteFence` and, when one is wired, refuses every
persistence method once the `dfs_boards` publication stream is activated. The
table itself is dropped later in #111.

`ClosingProjectionSet` and `ClosingProjectionMembership` are the post-start
read seam. `EventCatalogRepository.publish` persists
`first_observed_started_at` exactly once when governed status first becomes
in-progress or final. `ProjectionCollectionCoordinator.run` writes closing
sets: after a poll, and also when a newly started slate leaves no provider poll
due, it asks `ProjectionRecordingService` to close every enabled provider
scope. The odds beat also freezes `prizepicks` sets for games started in the
last 24 hours. The durable observed transition is the start fence. Legacy
started rows without that value fall back to `scheduled_at`; request time is
never used as a fence. Because the catalog refreshes daily, the player-pool
reader and both collectors also treat a game as started once its `scheduled_at`
has passed, unless it is postponed, even while its stored status still says
scheduled; its fence is then `scheduled_at`.

A closing set is unique by provider, season, exact projection `query_key`, and
canonical game, including an explicit empty set. The writer acquires the same
provider/query scope fence used by materialization. Membership rows contain
only foreign-key pointers to immutable `ProjectionObservation` rows; they
never copy, delete, or replace source snapshots. Closing materialization starts
at the newest promoted Complete generation whose provider poll completed no
later than the start fence, then replays its promoted suffix with observations
joined by canonical game ID. Thus replay is bounded in the normal case, never
builds a season-sized generation-ID parameter list, and a delayed provider
delivery can remain immutable archive evidence without entering a set after
the game-start boundary. Repeating a close returns the original set and cannot
move its start time.
Mapping replay generations are explicit deltas even when they reuse a Complete
source snapshot and poll. They are never eligible as the Complete baseline;
the closing fold applies their affected references like a Partial generation,
so a pre-start mapping decision cannot truncate an otherwise complete frozen
board. A Partial poll between the Complete baseline and a replay delta is
folded in the same ordering.
Enabling a provider after a game has closed does not backfill its closing set;
that provider reads `missing` for the game permanently.

The archive reader performs a game-ID-scoped Event Catalog lookup before
choosing a pool; it neither scans a season nor writes archive state. Scheduled
games use the existing live Latest reader and its 15-minute/six-hour
eligibility windows. Started or final games use only immutable closing
pointers, report `state: closing` and provider status `closing`, and do not age
or refresh those pointers. A started game whose collector has not created a
set yet, or whose explicit set has no members, reports `state: missing` with
zero targetable players. Slate and Matchup still return 200, while Selection
keeps scheduled missing-pool behavior and returns `resource_not_found` for a
player outside a started game's derived empty pool. The Game Logs posted line
(`get_started_pool_for_game`) follows the same rule per provider: a provider
with a closing set for the game is read from that set only, and only a
provider with no set is replayed read-only from its pre-tip archive, in one
read-only snapshot. `_closing_materialization_rows` refuses
(`FrozenReplayRefused`) to replay a provider/game that has a set, because
retention keeps no replay input for it. No request path calls a projection
provider, takes an ingestion scope write lock, or creates a closing set.
Projection Observations retain typed provider identities and an explicit
'resolved'/'unresolved' state in migration 045. Each rematerialized row also
retains its original observation ID and source ordinal, so later athlete, event,
or statistic decisions start from the same immutable provider market while
preserving earlier decisions. Provider-plus-identity indexes bound the history
lookup to observations affected by the decision. A valid normalized market is
archived even when its athlete, event, or statistic identity is unresolved; only
fully resolved, targetable rows enter Latest or Player Pool. An approved athlete
or event mapping invokes the archive's database-only replay seam after the
mapping transaction commits. Statistic Catalog corrections use the same seam.
Replay acquires the existing provider/season/query scope fence, creates or
reactivates the deterministic generation for the resulting materialization, and
batch-replaces only affected Latest references in that transaction. Dense replay
ordinals are generation-local. A provider-reported athlete name remains the
observation name when present; a missing provider name falls back to the
approved canonical name. Canonical IDs and the content-derived reference of an
ID-less market are recomputed from the immutable source market. It reuses the
accepted poll and immutable source snapshot, so source observations, checksums,
and retrieval timestamps are not rewritten. A replayed Latest pointer is
activated at mapping replay time, while its eligibility confirmation remains
the source observation time so the provider board's live window is not reset.
The scope lock records both the active generation, the replay wall clock, and
the source retrieval fence;
an in-flight snapshot retrieved before the mapping decision remains auditable as
non-promoted evidence and cannot erase the recovery when its observations still
carry the pre-decision unresolved identity; evidence with a newer source
retrieval identity may advance normally. Replay preserves the source
`observed_at` for public freshness and does not extend the provider board's
15-minute live window; `confirmed_at` remains the internal eligibility clock.
Ordinary newer promoted polls may advance the Latest read-model `observed_at`,
but replay itself never does so beyond its source observation.
Repeated replay is a no-op. A replay failure after an athlete or event mapping
commit is logged without changing the durable operator decision, and neither
request-time reads nor mapping decisions call a provider. Replay scope
enumeration is provider-wide and has no game filter. Therefore, if a mapping is
approved after a game's closing set is frozen by sibling #108, replay rewrites
the live Latest rows for that provider scope while the frozen membership keeps
the pre-decision observations; this is the intended rule.

#### Projection archive retention

`ProjectionArchiveRetention` (`app/services/projection_retention.py`,
crf04/statsplus-backend#502) keeps three days of full archive evidence and,
at any age, what a reader needs. The collector's write path does not change;
retention works on what it already wrote. A row is older than the window when
its `observed_at` (snapshot `retrieved_at`, poll `completed_at`, generation
`created_at`) is more than three days before the run; an observation counts as
old only when its generation is old too, so a recent mapping replay keeps its
copied rows.

There is no change-by-change line history: the history kept for retros is
the closing line, in closing memberships (each provider's pre-tip lines with
prices, protected below) and in `closing_lines` (the sportsbook closing line,
which retention never touches).

Scope by scope, a run deletes old observations, generations, polls and
snapshots (with `evidence_document`) in that foreign-key order, in batches
(5,000 rows; 50 snapshots). Every batch is one short transaction under the
same `projection_archive_scope_locks` row the collector, freezes and mapping
replays hold, so a batch and a write to that scope serialize. Kept at any age:

- every observation and generation a Latest pointer or closing membership
  names;
- the active generation (the scope lock's, else the newest promoted), its
  snapshot, and every observation of that snapshot, which a mapping replay
  reads;
- what a closing replay reads (`ProjectionArchive._closing_replay_bounds`, the
  bounds `_closing_materialization_rows` uses): for each started game with no
  closing set for the scope, its baseline generation before the start fence,
  that baseline's targetable rows for the game and every row for the game in
  the generations after it; for games yet to start, the same from the current
  baseline on. `get_started_pool_for_game` and a late freeze therefore read
  identical rows after a prune, however old the game. A game with a closing
  set for the scope is read from that set and never replayed again
  (crf04/statsplus-backend#554), so it keeps only its memberships;
- each scope's newest promoted and newest failed poll, which provider health
  (`_latest_provider_polls`) and the promotion and failure fences read;
- every generation, snapshot and poll a kept row references, including a kept
  poll's generation, which `_replayed_result` reads.

`prizepicks` is exempt (`EXEMPT_PROVIDERS`) until it writes Complete
baselines: its Partial-only closing replay reads from the season's first
generation. Before each batch commits, the job checks that every Latest pointer
of the scope, every closing membership naming a row the batch deleted, and the
active generation pointer still resolve. Before each observation and
generation batch deletes, it recomputes in that transaction, from the closing
sets, start fences and replay bounds as they stand, what the unfrozen games'
closing replays read, and refuses to delete any of it. A freeze committing
after the plan leaves that game's input kept until the next run. A set pointer naming a missing
generation or snapshot fails the scope before anything is deleted. A
violation, like a foreign-key `RESTRICT` error, rolls the batch back, logs the
reason and ends the run with `outcome: failed`. Batches already committed stay committed; each was checked.
Migration 075 also adds the indexes the prune needs: observations by
`observed_at` and by `source_poll_id`, Latest by `observation_id`, closing
memberships by `generation_id` and polls by `snapshot_id` (the observations'
`generation_id` lookups use the existing `(generation_id, ordinal)` unique
index).
On PostgreSQL those indexes are built `CONCURRENTLY` after the migration
transaction commits (`Migration.after_commit`, run on every `run_migrations`):
the build never holds a lock that stops collector writes, an invalid index an
interrupted build leaves is dropped and rebuilt, and a missing one is created.
A concurrent build waits for every older transaction, so the step serializes
on its own session advisory lock, polled with `pg_try_advisory_lock` on an
autocommit connection: a second migrator waits with no transaction or
snapshot open, and never on the build's lock inside its migration
transaction, which would deadlock. SQLite builds them inside the migration.

A dry run (`scripts/projection_retention.py --dry-run`) reads the same plan and
writes nothing: per table and provider the rows before, to delete and kept,
the old rows kept by reason, and the `evidence_document` bytes before, deleted
and kept, with the old snapshots' bytes by keep reason (`pg_column_size` on
PostgreSQL, `length` on SQLite). On PostgreSQL every count, plan and byte sum
comes from one `REPEATABLE READ READ ONLY` transaction, so the report
describes one database state however the collector writes meanwhile; it
prints that snapshot's time as `snapshot_at`. A real run rechecks protection in
every batch instead. A real run
(`--execute`) records itself in `projection_retention_runs`. The hosted Nightly
Refresh runs retention last; until a manual real run of the current
`POLICY_VERSION` has succeeded it skips (each report records its
`policy_version`, so a new deletion rule waits for the owner's approval),
and its failure never changes the nightly exit status. A session advisory lock
keeps two real runs from interleaving. The operator runbook is
[PROJECTION_RETENTION_OPERATIONS.md](PROJECTION_RETENTION_OPERATIONS.md).

### Matchup injury snapshots

`MatchupInjuryService` owns injury reconciliation and Player Pool overrides.
The route and DFS collector do not call the injury provider, and neither does
any request: only the scheduled `refresh_report` (cron every 30 minutes, 11:00
to 23:30 Eastern) fetches. Before tip, `get_injuries` reads stored evidence: a
game snapshot through 35 minutes old (one cron interval plus slack) is `fresh`;
otherwise the newest stored official league observation inside that window is
copied onto the game and served `fresh`; otherwise the newest of the two
through an inclusive two hours is served with `status: stale`; past that, or
with nothing stored, the block is `unavailable/fetch_failed`. The request path
holds no lock; the worker-local lock serializes only `refresh_report` and the
backfill writer. Slate and Target stored-only reads use the same 35-minute and
two-hour windows. At tip or when the Event Catalog marks the game final, the
last snapshot is retained.
Once the game has tipped, a snapshot captured at or before the tip, or whose
entries' `report_time` are all at or before it, is final pre-tip evidence: it
stays `fresh` and keeps applying badges and overrides, and no post-tip fetch
occurs. A game that has not tipped keeps the 35-minute and two-hour rule.

`InjurySnapshotRepository` appends each league-wide raw provider list once in
`injury_source_snapshots`; per-game rows store matchup-filtered entries and a
source-snapshot reference. All game reads inside 35 minutes reuse that
durable source, avoiding N feed requests and N raw copies while each game still
retains the exact evidence it observed at stop time. Ordinary matchup and Slate
reads select only the per-game normalized entries, retrieval time, and unresolved
team count; raw league evidence is loaded only through the repository's explicit
evidence seam. After every transactional reference update, the repository keeps
the 12 newest unreferenced source observations per provider and prunes older
unreferenced rows in that same transaction. A source referenced by any game is
never pruned, so stopped-game historical evidence is retained without allowing
an unused full-feed tail to grow without bound. The adapter parses the
official PDF (`pypdf` text positions: carried-down game/team cells, wrapped
reasons, rows split across pages) and keeps each row as raw evidence, plus the
teams the report lists as `NOT YET SUBMITTED`. Normalization retains a
name-derived identity, `First Last` name, status, reason, and the report PDF URL.
Each evidence row keeps the game it describes (Eastern date and matchup), and a game's snapshot keeps only the rows printed for that game, because one report also lists the same teams' later games. Reconciliation uses the normalized athlete name plus canonical team and season
against the active Athlete Catalog; if that finds nobody it retries without
generational suffixes, then on a name that is unique league-wide (a traded
player the catalog still files under his old team). Ambiguous or unmatched
players stay visible with a null canonical player ID.
`scripts/injury_report_backtest.py` scores this whole path over a finished
season against the published box scores. The centrally governed team
dialects are `GS→GSW`, `NY→NYK`, `SA→SAS`, `PHO→PHX`, and `NO→NOP`; an unknown
team row stays in raw evidence, never receives a guessed matchup team, and is
counted in scalar telemetry. Only a canonical `Out` entry from a usable fresh
or permitted-stale snapshot removes a stored pool
player. Other statuses only supply `injury_badge_ref`; no score, Diet Share, or
role input is modified. Scalar-only injury telemetry counts unmatched entries,
unresolved teams, and board/Out conflicts without retaining player or game identities.
Each entry's `source_url` is the report PDF it was read from under
`https://ak-static.cms.nba.com/referee/injury/`.

`scripts/injury_backfill.py` is the one-off backfill of a past season's
reports (crf04/statsplus#231): for each tipped, non-postponed regular-season,
play-in or playoff game of `--season` it stores the newest report whose own
header time is at or before the tip, through `MatchupInjuryService
.store_past_report` (an appended source snapshot per distinct report, then each
game's row reconciled from it, exactly as `refresh_report` does). The search is
`NBAInjuryReportProvider.report_as_of`: the live name walk anchored at the tip,
at most 60 names back, choosing the maximum header time among the files that could carry one (hourly files are stamped up to 30 minutes after their name), every file requested once per run (a `ReportFileCache`
remembers misses too), at least 0.5 s apart, stopping after 3 transport
failures in a row. A game that already holds a snapshot is skipped, so a report
the live refresh captured always wins and a second run stores nothing. A file
the parser cannot read is counted with its URL and never stored; the games
whose report it was stay unstored (an older report would not be their last).
Stored rows carry the run time as `retrieved_at`. Each report is appended
under its own source value, `nba_official_backfill`, so the live lookups of the
latest `nba_official` source (lazy refresh reuse, `refresh_report`'s
unchanged-or-new comparison) never see a historical report. A report's source
and all its game rows commit in one transaction, a game row is inserted only
when absent (a snapshot written mid-run is kept and counted as skipped), and an
interrupted run therefore leaves nothing to duplicate. Once a game has tipped
(or is final), a stored snapshot captured at or before the tip, or whose
entries all carry the header time of a report stamped at or before it, is the
last pre-tip evidence and no longer expires after 30 minutes; a game that has
not tipped keeps the 5-minute fresh and 30-minute stale limits.
`--dry-run` computes everything and writes nothing. It needs only
`DATABASE_URL` (or `--database-url`); from an operator's laptop use the
Postgres service's public URL:

```bash
DB=$(railway variables --service Postgres -e production --json \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["DATABASE_PUBLIC_URL"])')
.venv/bin/python scripts/injury_backfill.py --season 2025-26 --dry-run --database-url "$DB"
.venv/bin/python scripts/injury_backfill.py --season 2025-26 --database-url "$DB"
```

`SlateService` uses its existing stored-snapshot injury read to apply the same
Out override to targetable counts. It never refreshes injuries; opening a
Slate cannot fan out league-feed requests across its games. It reads every
event's stored override through `MatchupInjuryService.get_stored_injuries_many`,
which batches `InjurySnapshotRepository.get_many` into one
`(season, game_id) IN (...)` statement rather than one connection checkout
per event; the single-scope `get_stored_injuries`/`get` pair is unchanged for
other callers. This does not change the separate Matchup Injury Reports
live/snapshot contract.

DFS provider requests use connection/read caps of 3/8 seconds (or the
remaining absolute budget), and safe GET transport retries at most once for a
timeout or one of HTTP 429, 500, 502, 503, or 504. Access-denied, ordinary 4xx, and
malformed responses are not retried. Dabble fixture-detail fan-out remains
bounded at three workers. Late daemon work is ignored after the board deadline
and cannot alter the returned board.

An event records provider, operation, outcome (success/timeout/http_error/
malformed/error), duration, retry count (updated only when a configured
provider retry hook reports a retry), cache status (hit/miss/disabled), HTTP
status, and the request ID. Events are written as one structured log line and
retained in a bounded, thread-safe buffer (capacity 5000); credentials,
authorization headers, URLs, raw bodies, and exception messages are never
captured.

The internal board collector uses a separate typed, bounded aggregate event
collection. Its scalar schema records started-at, optional request correlation,
latency, bounded outcome/reason counters, and coverage counts. Board events do
not enter `recent_provider_events`, `provider_events_total`, or provider
failure counters.

Provider failures are counted once at the seam that owns the failure. The
central error handler in `app.errors` counts only *application* failures
(actual `AppError` codes and HTTP >= 500 responses) and skips
`provider_unavailable`; adapters also avoid emitting a local normalization
failure when an upstream malformed or timeout event already represents the
same terminal retrieval outcome. Operators read the bounded counters and
recent events from the admin-only `GET /api/data/telemetry` endpoint.

## Request flows

Game logs:

```text
GET /api/games/game_logs
  → optional Firebase auth, waitlisted caller attached (crf04/statsplus#381)
  → GameService.get_filtered_logs
  → durable player-game-log publication
  → local/database and request filters
  → serialized logs and averages; posted-line prices stripped unless admitted
```

The read answers anyone, so a shared Log Workspace link loads signed out. The
route derives one decision from the caller, admitted (signed in and not
waitlisted; a failed waitlist lookup is not admitted). Anyone else gets `posted_lines.without_prices` and no research action
counted. An offered season after the Published Season reads for anyone, so a
link its sender copied from that season loads the same logs. Every caller
reads the same seasons, so a next season not yet offered is refused for all. Anonymous callers are also
limited per IP by `ANONYMOUS_ROUTE_LIMITS` in `app/utils/rate_limit.py`.

`GameService.get_player_id` resolves the `player_name` query parameter against
the injected Athlete Catalog (`AthleteCatalogReader.get_catalog`, an
engine-only read bound directly to the database so the full
`AthleteCatalogService`'s provider-backed refresh and NBA Stats adapter stay
unreachable from this read path) for the requested season first -- exact
case-insensitive match, then fuzzy -- because that is the governed identity
source durable game-log ingest already joins on. The catalog carries every
season a player has appeared in, so a display name can repeat across eras (a
retired player and an active one sharing a name); a tie prefers the row
active for the requested season, then the lowest `player_id`, so the name
always resolves the current player rather than a same-named predecessor. It
falls back to the legacy `player_information` table (a nba_api static dump
only the admin `fetch_players` job writes) when no catalog is injected or the
season has no catalog rows, which keeps the read-only demo database and
historical seasons working unchanged; an empty catalog read is never cached,
so a season becomes resolvable as soon as its catalog is published rather
than waiting out the cache TTL.

The request-time player-game-log source is one injected database-only seam
(`app.services.game_logs_source.StoredGameLogsSource`). It captures the active
immutable `player_game_logs` publication generation and reads that generation's
indexed player projection only when the publication is complete and valid. An
unavailable, invalid, or legacy-fallback-eligible publication produces an empty
canonical frame. No request-time provider or Redis player-log cache sits behind
the seam; historical seasons are outside the supported Log Workspace outcome
and may return empty.

`app.services.pbp_game_log_normalization.normalize_pbp_game_logs` is the one
canonical PBP game-log mapping used by durable ingestion.
Provider omissions become zero only for a closed list of additive/counting
box-score fields; identity, game, date, team, opponent, and `MM:SS` minutes
evidence is malformed rather than zero-filled.  The join is fail-closed: any
row that cannot join the governed Event Catalog, contradicts its team tricode,
disagrees with the requested phase, or is missing identity/minutes evidence
aborts the whole ingestion pass, so a durable game publication never tolerates
a dropped row. Canonical
shooting facts derive
`FGM = FG2M + FG3M` and `FGA = FG2A + FG3A`; PBP reports free-throw points
rather than made free throws, and a made free throw is exactly one point, so
the endpoint's canonical `FTM` reads `FtPoints` after that semantic
equivalence; composite and fantasy values are
computed centrally by `app.services.game_log_frame.derive_game_log_frame`.
The stored source rebuilds the request frame from `PlayerGameLogRecord` facts
through that same derivation.

### Team Filter Season Rankings

`teams_against[]` filters rank the 30 opponents from the durable window-aware
team matchup publications, always at the Season window
(`app.services.team_filter_rankings`).  One map names, per Team Filter, the
publication base and the metric keys it ranks:
`traditional_opponent_season` covers the opponent box set (`OPP_STOCKS` sums
the published blocks and steals), `grouped_shot_types_opponent_season` covers
the catch-and-shoot, pull-up, and under-10-feet filters (their points columns
are derived as `3 * FG3M + 2 * FG2M` from the made-shot counts),
`synergy_play_types_opponent_season` ranks points per possession,
`assist_locations_season` ranks the published location counters, and
`defensive_rating_season` ranks `DRTG` by NBA.com's `DEF_RATING`
(crf04/statsplus#447).

A Defense Sheet row reference, `sheet:<base>:<row key>` (#308), ranks the one
Season publication metric behind that Matchup Sheet row, per 48 with no
denominator; shot zones are reachable only this way, through
`exact_shot_zones_opponent_season`.  The row keys and their publication metrics
come from `app.domain.team_matchup_taxonomy` (`DEFENSE_SHEET_ROW_METRICS`),
which the Sheet's own projection (`TeamMatchupQueryService`) and row keys
(`MatchupService._metric_key`) also use, so the two cannot drift.  The
references are validated by `GameLogQuery` but never join the named
`SUPPORTED_TEAM_FILTERS` vocabulary.

There is no governed-window parameter and no request-time provider call: the
game service holds no NBA Stats adapter, so the previous dated
`fetch_opponent_team_stats`/`fetch_opponent_shot_chart` branch and its daily
Redis key are gone along with the legacy `general_opponent_stats`,
`catch_and_shoot`, `pullups`, `less_than_10_ft`, `team_play_types`, and
`processed_team_assists` reads.  Every Team Filter in one request is answered
from a single publication snapshot, so two filters can never intersect two
generations that never coexisted, and two filters sharing a base cost one read.
The read is not cached in Redis: an activation, a rollback, or a season
rollover must never be shadowed by a previous generation.

Those six nightly ranking tables are now **retired and dropped**.
`RETIRED_LEGACY_RANKING_TABLES` in `app.services.table_publisher` refuses them
at the publication boundary, so neither the `update_database` refresh operation
nor a compatibility writer can produce them again, whatever the activation
state of a stream; `DataService._refuse_activation_fenced_frames` refuses them
one step earlier, with the reason `retired_table` and ahead of any activation
check, so a revived collector never reaches the publisher at all.  The
collectors that built them (`_collect_opp_shooting`, `_collect_team_play_types`,
the opponent half of the assist frames, and the
`_fetch_opponent_data`/`_fetch_opp_shooting_data`/`_fetch_team_play_type_data`
provider calls behind them) are deleted rather than left unwired.  Migration
`048_drop_legacy_ranking_tables` then drops the storage: with
`GET /api/teams/stats` cut over to the publications, the tables had no reader
left, so there was nothing to keep them for.  `opp_shooting_zone` is
deliberately not part of that drop -- it is fenced, not retired.
`tests/services/test_legacy_ranking_tables.py` pins the fence.

The rankings are read for the request's own `season_filter`.  A publication
stream carries one pointer, so only the season it names can rank: a request
for any other season ranks nothing rather than borrowing another season's
rankings and attributing them to the wrong year.  A Team Filter on a historical
season therefore resolves to an empty opponent set until that season is
published.  The one exception is a trailing team-defense family after a Season
Cutover (crf04/statsplus#304): the published season ranks with that family's
Serving Season, its previous-season Publication (read `prior_season`), as the
Matchup row it filters by does.

`date_filter` and its inclusive end date `date_to` trim the player's own game
logs and never reshape a ranking, so a date-plus-Team-Filter request stays
valid and season-ranked.  The publication is all thirty opponents or nothing: NBA-owned streams prove the
canonical league and its tricodes at their decode boundary, and the
ledger-owned traditional and assist-location streams are proved here, so a
partial or mislabelled publication refuses rather than ranking a plausible but
wrong top-N.  Contradictory or unbounded evidence -- a non-numeric cell, a
derived column that overflows, or points recorded across no possessions --
refuses the surface the same way.

The ranking read applies the same governance the matchup window read does: a
publication whose coverage cutoff runs past today is refused, and an NBA-owned
publication must match the exact per-team game set resolved at its own manifest
and Event Catalog authority, so a restored, hand-seeded, or corrupted
publication claiming games that authority never held cannot rank.

One team may still be absent from one filter's ranking, and only in the single
legitimate case of a rate with no denominator at all: a team that faced zero
possessions of a play type has no points-per-possession to rank.  Such a team
is excluded from both ends, because it is neither a strongest nor a weakest
opponent against a play type it never faced, so a `rank_filter` of `-30`
returns the twenty-nine teams that have evidence.  A stale newest publication still serves its
last-good ranking; an unavailable, partial, or unscoreable publication ranks
nothing, which resolves to an empty opponent set rather than a new error case.

`players_on[]` and `players_off[]` are game-level appearance filters, not PBP
lineup-stint filters. For every named player, the same game-log source supplies
season rows. `players_on[]` intersects `(game_id, team)` pairs across the
primary player and every named teammate; `players_off[]` removes the union of
same-team pairs where any named teammate has a row, and keeps only games inside
each named teammate's team window, from his first game for the team in the
season until his first later game for another team (crf04/statsplus#449). A
team game before his first game for the team is in the window only on
membership evidence, report evidence first (crf04/statsplus#450): the game's
stored official injury report (`injury_snapshots`) listing him for the team puts
it in; a stored report on that day or earlier in the season listing him for
another team keeps it out and ends carry-over; otherwise his last
previous-season game being for the team, with no game for another team since,
puts it in. `app/services/team_membership.py` reads that evidence for game logs,
rotations and Injury Scenarios alike, only when a named player has a judged team
game before his first game for the team (or has none), and once per request
(per season in Injury Scenarios) for all named players: the season's snapshots
that list them in one statement, matched in SQL on the stored
`"canonical_player_id":<id>` member (about 82 of a season's 1,230 rows for a
player out all season), and their previous-season logs in one batch. The
evidence is optional: every read it takes, a name's identity and the Athlete
Catalog lookup for a `without` name with no box-score line included, goes
through one fallback, so when any of them fails the window opens at his first
game for the team. A
player appearing for the
opponent in the same game is therefore never treated as the primary player's
teammate. Every named player's rows come from an active durable publication;
unavailable coverage produces no matching games.

Explicit contract amendment (#66): plus/minus is removed from the game-log
contract.  `PLUS_MINUS` is not a supported `self_filters[STAT]`, the averages
carry no `PLUS_MINUS` cell, response rows carry no `+/-` value, and the
canonical PBP frame and durable `player_game_logs` schema store no plus/minus.
PBP's per-game boxscore seam does not expose the field, and the amendment
removes it from the public contract rather than inventing or relabeling
evidence.  Because the durable path therefore covers every public primitive,
an ingestion-complete, valid publication is database-first with no separate
cutover gate.

### Player's next scheduled opponent

`GET /api/players/next-opponent` is a separate authenticated read owned by
`NextOpponentService`. It resolves the player with the game-log identity seam,
uses the current Athlete Catalog team, and selects the earliest future
scheduled, non-postponed stored event. No provider calls or writes occur; the
game-log response's existing `next_game` field remains null.

The next-opponent read captures all five Season publications in one snapshot,
then uses the public `TeamFilterRankingService.season_rows_by_base` validation
seam and `team_service.opponent_profile_metrics` projection shared by the
existing profile serializers. Values and league comparisons come from the
Defense Sheet's `publication_league_table`. Its `most_rank` comes directly from
`TeamFilterRankingService.rank_definition`, using the named Team Filter's own
definition where one exists: highest first, consecutive positions, and
alphabetical tricode ties. A stat every team ties on is not ranked. This rank
must never be computed by reversing the profile's ascending competition rank.

### Team Profile categories

`GET /api/teams/stats` (`app.services.team_service.TeamService`) serves the
Log Workspace opponent and player panels.  Every category is one projection of
the same Season publications the Team Filters read: `Traditional` from
`traditional_opponent_season`, `Playtypes` from
`synergy_play_types_opponent_season`, `Assists` from `assist_locations_season`,
`Zone Shooting` from `exact_shot_zones_opponent_season`, and `Shooting Type`
from `grouped_shot_types_opponent_season`; `Traditional` also reads
`defensive_rating_season` in the same snapshot for its `DRTG` fields.  The service holds the same
publication read seam the game service injects, so no provider client is
reachable from it by construction and the legacy `general_opponent_stats`,
`team_play_types`, `processed_team_assists`, `opp_shooting_zone`,
`catch_and_shoot`, `pullups`, and `less_than_10_ft` reads are gone with their
dated `fetch_opponent_team_stats`/`fetch_opponent_shot_chart` branches.

Ranks and percentages come from `publication_league_table` in
`app.services.team_matchup_query`, the same league computation the Matchups
Defense Sheet applies -- mean, population sigma, ascending competition rank
with shared ties, and percent versus the league average over the published
thirty.  The Defense Sheet projects a curated subset of that table; the panel
projects the rest, and the panel derives `OPP_STL+BLK`, the two shooting
percentages, `AssistPoints`, and each shot type's `PTS` as further columns
ranked the same way.  Values are per-48 on nominal minutes, so opponent points
allowed is one number across both surfaces.  `Playtypes` and `Assists` carry a
ratio to the league average because those panel charts are centred on `1.0`;
their ranks stay on the published column, where a division can neither create
nor break a tie.

A requested `date` is accepted and ignored: the rankings are whole-season, the
#39 decision applied here.  An unknown category is a `400`, a stale
publication serves its last-good values silently, and a season with no
published generation -- including the demo database, which carries no
publication tables -- serves nothing rather than a partial league.  Fields the
publications do not carry are omitted rather than
synthesized -- `OPP_OREB` and `OPP_DREB` serve from a publication whose format
carries the rebound split and are absent from one that predates it, never zero
-- and so is a rate one team has no denominator for: a team that
faced zero possessions of a play type is left out of that column exactly as a
Team Filter leaves it out of that ranking, so it neither ranks as the
stingiest defense nor moves the league average the other teams' ratios are
measured against.

### NBA Stats game-log adapter

`app.providers.nba_stats.NBAStatsProvider` is the injectable interface for
live game logs:

```python
class NBAStatsProvider(Protocol):
    def get_player_game_logs(
        self, *, player_id: int, season: str,
        season_type: str = "Regular Season",
    ) -> pandas.DataFrame: ...

    def get_archetype_game_logs(
        self, *, player_ids: Sequence[int], opponent_team_id: int,
        season: str, season_type: str = "Regular Season",
    ) -> pandas.DataFrame: ...

    def get_season_player_game_logs(
        self, *, season: str,
        season_type: str = "Regular Season",
    ) -> pandas.DataFrame: ...
```

The production adapter owns endpoint construction, timeout, concurrency,
telemetry, response normalization, and provider error translation. `GameService`
no longer takes the adapter at all: after the #198 cutover its player logs come
from the injected game-log source and its Team Filters from Season
publications, so no request-time NBA Stats call is reachable from it.
`PlayerService` no longer takes it either: its Shooting Type category projects
stored Player Diet `shot_types` facts and its Archetype category reads the
governed `player_game_logs` publication through the same
`PlayerGameLogRepository` the matchup cards use, so the whole player profile
read path is database-only by construction. Archetype omits any comparison row
whose per-36 season baselines are not all positive and finite: the tab renders
every returned cell as a number, so an unreportable difference is withheld as
a row rather than published as a value that would read as no change.

`get_season_player_game_logs` is the legacy season-wide NBA durable-log seam.
Each call fetches one explicit phase for the whole season, retains canonical
`PLAYER_ID`, and keeps the provider's exact minutes rather than the
request-time game-log route's historical whole-minute presentation. It remains
available as a tested backfill utility; the PBP-based incremental
`PlayerGameLogIngestService` is now the Nightly Refresh durable-log step, and
request-time game-log reads use the PBP-backed source described above.

`NBAStatsAdapter.fetch_whole_season_schedule(season=...)` is the provider seam
for the canonical event catalog. It accepts only an explicit canonical
`YYYY-YY` season, calls `ScheduleLeagueV2` through the shared NBA Stats
concurrency/timeout bound, and emits the closed `schedule_whole_season`
telemetry operation. Its normalized frame retains the NBA game ID, explicit
home/away team IDs and identities, UTC scheduled time, status text,
postponement evidence, and provider classification. Recorded fixtures use
`parse_recorded_schedule` and never make a network request.

Schedule normalization separates canonical event kind from display
classification. A recognized 10-digit game-ID prefix is authoritative for the
kind (preseason, regular season, All-Star, or playoffs), which drives slate
exclusion and the preseason flag even when provider branding conflicts. The
catalog's display classification prefers provider classification, subtype, or
label, then a meaningful sublabel such as `Emirates NBA Cup` or
`NBA Mexico City Series`; generic series-state/record text such as
`LAL leads 2-1` or `LAL wins series 4-2`, game-number text, and postponement
sublabels remain status/evidence rather than badges. When no display evidence
remains, the canonical kind supplies the classification.

On a slate read, `resolve_stored_event_classification` returns that canonical
kind and display label together exactly once. Recognized `001` through `004`
prefixes remain authoritative; only an unknown prefix falls back to the stored
display classification for kind, so a badge cannot reclassify a known game.
`is_postponed_event` likewise owns postponement truth across catalog
serialization, event resolution, and slate shaping: an explicit normalized
flag, a postponement status, or non-empty structured evidence is sufficient.

Authenticated slate read:

```text
GET /api/games/slate?date=YYYY-MM-DD
  → require_auth
  → SlateService parses/defaults one US-Eastern Slate Date
  → EventCatalogService reads the last successful refresh and only the ET day's
    half-open UTC event window from the configured season
  → SlateService filters All-Star exhibitions
  → response orders UTC tips and reports schedule/pool freshness independently
```

`SlateService` is assembled once in `ApplicationDependencies` beside the game
service and reads no provider at request time. The window query uses ET
midnights converted to UTC, so spring and fall DST days remain correct without
reading or decoding the whole season. Its schedule status uses the
surface-specific `SLATE_SCHEDULE_MAX_AGE_HOURS` window (30 hours by default),
while Event Catalog matching continues to use `EVENT_CATALOG_MAX_AGE_HOURS`.
An absent runtime Event Catalog dependency or a catalog with zero stored events
is unavailable. Stored catalog rows remain servable when successful-refresh
metadata is missing, with schedule freshness reported as `missing`. A populated
catalog can return an empty date, and populated but
older schedule data remains servable and is marked stale. The player-pool
surface remains an explicit unavailable aggregate until its owning service is
implemented. Availability uses an efficient count of actual season rows; the
refresh record's `event_count` remains metadata and does not gate the read.

Natural-language query:

```text
POST /api/nl-query
  → deterministic BaseQueryParser
  → confidence decision
  → optional OpenAI fallback
  → frontend-compatible structured filters
```

Data refresh:

```text
POST /api/data/update_database (or a PBP/PUT refresh)
  → schedule durable DataRefreshJob (HTTP 202, job_id)
  → DataRefreshJobService runs the refresh in the background
  → AtomicTablePublisher stages frames → single transaction name swap
  → GET /api/data/jobs/<job_id> reports queued/running/succeeded/failed
```

Every mutating refresh is recorded in the application-owned
`data_refresh_jobs` table before the request returns `202 Accepted`.

Successful `update_database` publication also upserts the governed
`stats_tables` row in `stats_refreshes` inside the same transaction as the
complete stats table swap. Failed or fenced publication therefore cannot
advance stats freshness. A surface-specific `StatsFreshnessRepository.get()`
returns the frozen stored fact
`StatsFreshness(last_successful_completion=...)`; a null completion explicitly
distinguishes the before-first-run state. A later presentation seam owns its
translation into API `retrieved_at` and freshness status. Railway runs
`scripts/nightly_refresh.py --hosted-only`. This mode runs two independent,
bounded steps and never constructs or calls the NBA Stats adapter.
The first is the activation-gated legacy metadata refresh. It assembles the
same `DataService.update_all_data` publication path used by the operator mode,
but with inert NBA Stats and PBP Stats providers, and preflights the four
replacement streams its non-surviving collector frames require:
`player_per36`, `exact_shot_zones_opponent_season`, `exact_shot_zones`, and
`assist_locations_season`. A disabled or missing stream, or an unreadable
activation registry, fails this step closed before any provider is collected,
so hosted metadata publishes only the offline `player_information` list from
the bundled player data. Its publication and `stats_tables` completion are one
transaction, so `stats_tables` names only the remaining legacy refresh and is
never evidence that residential player or team statistics were refreshed.
The second step is the PBP-backed player-game-log ingestion path, which reads
the governed Event and Athlete Catalogs from Postgres and is unchanged. Each
step is attempted even if the other fails, a failed step is retried exactly
once without rerunning a successful one, and the command exits nonzero naming
any step that exhausts its retry. A failed publication preserves that surface's
previous complete data and completion record; each surface's completion
advances only with its own successful publication. NBA-owned catalogs and
statistical surfaces remain residential collector inputs; their governed
team-window publications are later consumed by the database-first ledger
materialization seam described below.
After both steps the hosted run prunes the projection archive once (see
"Projection archive retention"); that step is not retried and its failure never
changes the exit status.

The legacy operator mode without `--hosted-only` runs that same stats service, the
current-season Event Catalog refresh, the current-season Athlete Catalog
refresh, the current-season player-game-log refresh, Season player Diets, and
then team matchup facts. The two catalogs
precede game logs so every stored log joins against current canonical
player/game/team identity. `DataService.update_all_data` publishes the legacy
`player_information` table, not the season-owned Athlete Catalog or its
freshness, so the separate `AthleteCatalogService` step is required rather
than a duplicate stats fetch. Schedule deliberately precedes it: an Athlete
Catalog failure skips player logs but cannot suppress the required Event
Catalog refresh. The prior log publication remains readable, and the command
reports the named `athlete catalog` failed step. The command retries the
complete ordered unit exactly once after any step fails and returns a nonzero
process status when both attempts fail. It is not the Railway cron command.

### Durable player game logs

The legacy `PlayerGameLogService.refresh(season)` consumed the season-wide NBA
Stats seam once for `Regular Season` and once for `Playoffs` during Nightly
Refresh, stamping retrieval only after both provider calls return.  It remains
available as a tested backfill seam; the PBP incremental
`PlayerGameLogIngestService` (described below) is now the Nightly Refresh
durable-log step.  Both paths share the same canonical safeguards: reads go
through `AthleteCatalogService` and `EventCatalogService`; the player-log
module does not query their tables directly. Every snapshot, including an empty preseason observation, requires a
present, fresh, nonempty, internally complete Event Catalog for the same season
observation; its freshness metadata must agree with the actual governed
event-row count. A nonempty union snapshot also requires a present, fresh,
nonempty Athlete Catalog before canonicalization. Each provider `PLAYER_ID`
must join exactly to the requested season's Athlete Catalog, and each `GAME_ID`
plus per-game `TEAM_ID` must join exactly to the Event Catalog. Team and
opponent tricodes and home/away identity come from that canonical event.
Individual well-formed rows that do not join are excluded and counted in
bounded scalar-only telemetry; no name or matchup-text guess is accepted. A
row whose governed catalog event is outside the explicit `Regular Season` and
`Playoffs` durable phase set is likewise excluded with an
`unsupported_phase_count`; it never becomes a stored fact. Stable snapshots
and new source growth containing only governed unsupported-phase exclusions
may republish and advance freshness; those rows are outside canonical identity
coverage rather than failed joins, even when a previously observed unjoined
identity remains stable. A
nonempty snapshot that yields no canonical rows fails the refresh before
publication. For every non-postponed governed `Regular Season` or `Playoffs`
event that is final and scheduled no later than the source observation time,
that exact phase's canonical snapshot must cover both exact event teams with at
least the configured number of distinct players recording positive minutes per
team (five by default). The positive whole-number minimum is injected from
`PLAYER_GAME_LOG_MIN_ACTIVE_PLAYERS_PER_TEAM_GAME`; it is named configuration,
not an implicit sport constant. This exact completed-game invariant makes a
truncated first publication fail closed without guessing an expected season
total or requiring rows for future games or DNPs. Canonical player identity
comes only from the fresh Athlete Catalog owner. If that catalog drops a
previously known player, the source rows become bounded unjoined-athlete
telemetry and the incomplete replacement fails while prior facts remain
served; no stale name or player identity is recovered from player logs.
Structurally, numerically, or logically malformed rows abort the
publication while retaining already observed bounded coverage counts. If a
new cumulative source row cannot join an athlete, event, or team and canonical
publication would otherwise remain at or below its prior size, the apparent
growth exposes incomplete canonical identity coverage and fails closed instead
of stamping the unchanged snapshot fresh. The season sidecar stores the raw
provider count and the identity-relevant count after governed unsupported-phase
rows are removed, so prior and current publications use comparable denominators.
An unchanged partially unjoined snapshot can therefore republish idempotently,
while prior Play-In rows cannot mask new unjoined identity growth.

Migration 011 creates `player_game_logs`, keyed by season, canonical player ID,
and NBA game ID, with an explicit governed `season_type` constrained to
`Regular Season` or `Playoffs`, plus `player_game_log_refreshes`, keyed by
season. Both phase observations form one season replacement; its `nba_stats`
source, timezone-aware retrieval time, and union row count commit in the same
transaction. The sidecar also records the bounded,
nonnegative raw `source_row_count` and `identity_source_row_count`; the latter
excludes only governed unsupported-phase rows. Both can exceed the canonical
row count after exact duplicates or identity exclusions but never be smaller.
Exact duplicate provider rows collapse to one fact and increment bounded
duplicate telemetry;
conflicting duplicates fail closed at canonicalization, and the repository
repeats that invariant for direct persistence callers. Any validation or
database failure leaves both the prior rows and prior successful freshness
unchanged and emits bounded rejection telemetry. Every replacement compares
the complete prior and candidate `(player_id, game_id)` identity sets, even
when additions make the candidate row count equal or larger. Removed facts are
accepted only when every removed key belongs to a game that the fresh Event
Catalog has removed or explicitly made ineligible by phase/postponement;
removing a fact for an eligible game always fails. Recovery telemetry records
the actual admitted removed-key count, never a net row-count delta or a game or
athlete identifier. One service-boundary SQLAlchemy handler covers prerequisite
catalog, identity, and
freshness reads plus publication after repository rollback, without swallowing
the error or counting it twice. An empty phase response is publishable only
when the governed Event Catalog contains no completed event in that exact
phase. This permits an empty `Playoffs` response before the postseason and an
empty `Regular Season` response before opening night, but not either response
after a completed event in its phase. A postponed event does not become
completed evidence merely because its feed status code or text says final.
Preseason, exhibition, All-Star, Play-In, and other unsupported phases are
never stored; their provider rows are counted separately from malformed or
unjoined identity rows. The canonical NBA game-ID prefix `005` is
authoritative Play-In evidence even when a provider classification incorrectly
claims `Regular Season`; Slate retains the unusual `Play-In` label while the
player-log surface excludes it.
An empty union snapshot can never replace a prior nonempty publication. A
missing Event Catalog or an invalid empty phase within the source observation
boundary fails closed and preserves the last valid facts and freshness. Because
a season-wide log snapshot is cumulative, any unexplained removal of an eligible canonical
identity fails closed even when additions produce net growth. Corrections that
retain all identities, pure growth, and the exact governed recovery above
remain publishable. Every rejected refresh records
bounded scalar rejection and accumulated coverage counts without identities.
Only raw box-score inputs are stored: minutes, PTS/REB/AST, OREB/DREB, FGM/FGA,
FG3M/FG3A, FTM/FTA, TOV/STL/BLK/PF, and canonical game/team/opponent identity. PRA, PA, PR, RA, STKS,
FG2A, FG2M, season rates, and rolling selections are derived at read time rather
than persisted in redundant tables.

`PlayerGameLogRepository` is the internal query seam used by later matchup
services. Season rates default to `Regular Season` only; callers may explicitly
request `Playoffs` or all phases. Rates use the reviewed Market Category
spellings and component definitions from `statistic_catalog.yaml`. Last-ten
minutes use the combined Regular Season-plus-Playoffs chronology in
oldest-to-newest sparkline order, while H2H and deterministic multi-player
archetype rows also include both phases. `get_player_summaries` accepts
canonical player IDs and returns every player's default Regular Season rate plus combined-phase
last-ten minutes with one player-log rows query and in-memory grouping; the
single-player rate and last-ten APIs are thin wrappers over that batch seam.
Publication writes the season sidecar for every season. When that season is the
configured current season, the same transaction also advances the named
`player_game_logs` row in `stats_refreshes`. Season reads require their own sidecar completeness; the
configured current season additionally requires that named stats observation
to exist and remain within `PLAYER_GAME_LOG_MAX_AGE_HOURS` (30 hours by
default), otherwise reads fail closed. That global observation never gates or
hides historical backfills, which remain season-sidecar based. Callers consume
the same governed `StatsFreshnessRepository` fact rather than synthesizing
freshness from rows. Neither migration 011
nor its refresh service calls a provider from a public request.

### PBP incremental durable ingestion

The staged PBP migration (#66) expands the durable model to every primitive the
legacy endpoint needs and makes the durable refresh PBP-based.  Migration 016
adds `free_throws_made`, `free_throws_attempted`, `offensive_rebounds`,
`defensive_rebounds`, and `personal_fouls` to
`player_game_logs`, adds an explicit `publication_status`
(`complete`/`in_progress`) to the season sidecar, and creates the
`player_game_log_sync` per-game synchronization evidence table.  The #66
contract amendment removes plus/minus from the public game-log contract, so the
durable facts carry no `plus_minus` either.

`PlayerGameLogIngestService` is the Stage 2 refresh seam used by Nightly
Refresh.  It requires the same fresh, nonempty Event and Athlete Catalog
prerequisites, discovers governed completed `Regular Season`/`Playoffs` games
through the observation time, and requests one PBP per-game player observation
(`GET /get-game-stats` with `Type=Player`, parsed by
`PBPGameLogAdapter.parse_game_stats`) per missing game.  The parser flattens
the nested `stats.Home/Away.FullGame` player arrays, excludes the provider's
team-summary row (`EntityId == 0`), and attaches game identity from the
envelope.  Each game's rows flow through the same canonical normalization
contract, join the fresh Athlete Catalog for player identity (an unjoined
athlete fails the game, never a dropped row), and must cover both exact event
teams with at least the configured
`PLAYER_GAME_LOG_MIN_ACTIVE_PLAYERS_PER_TEAM_GAME` positive-minute players.
Every target game is fetched, normalized, and validated before anything is
written; only then does `PlayerGameLogRepository.publish_refresh` replace all
staged games' rows, upsert their per-game sync evidence, recompute the season
sidecar, and advance the configured current season's stats-surface observation
in one transaction.  A game that fails at any earlier point preserves the exact
prior fact rows and the last complete publication — a correction staged for one
game never leaks into published facts when a later game fails.  The sidecar
`publication_status` is `complete` only when every governed completed event
carries complete PBP sync evidence; legacy NBA-derived publications stay
`in_progress` until a real PBP backfill verifies them, so a database-first read
never mistakes unverified data for a complete publication.

A bounded recent-game reconciliation window
(`PLAYER_GAME_LOG_RECONCILIATION_DAYS`, default three days) re-fetches recent
completed games and atomically replaces their rows when a stat correction
changes the game's normalized checksum; an unchanged game is idempotently
skipped.  Per-game sync evidence records status, a checksum over the game's
normalized facts, row count, source provider, and retrieval time; full raw PBP
documents are never stored.  A malformed, incomplete, identity-removing, or
provider-failed game preserves prior facts and fails the refresh, so Nightly's
whole-unit retry never erases working game logs.  The legacy season-wide NBA
refresh remains available as a tested backfill seam but is no longer wired
into Nightly Refresh.

### Canonical Game Ledger and derived Regular Season streams (#86)

The inactive Canonical Game Ledger is the governed source for the next
generation of Regular Season Matchups facts. It is deliberately separate from
the public `player_game_logs` reader and from the Railway control-plane
routes. `app.services.canonical_game_ledger` accepts one normalized PBP
`FullGame` observation and requires one canonical game identity, exactly two
team fact sets, and all participating player facts. The stored superset is
count primitives only (shooting, rebounds, assists, turnovers, steals,
blocks, fouls, free throws, and minutes, plus optional assist-location
counters); plus/minus and permanent period rows are not part of the ledger.

`CanonicalGameLedgerRepository.replace_game` and
`replace_games_atomic` validate the complete-game participant and count
invariants before deleting anything. A repeated checksum is idempotent; a
new observation with the same game identity replaces the game, team facts,
and player facts in one transaction. A failed or incomplete candidate leaves
the prior correction and its checksum untouched. Readers that need a game set
use `CanonicalGameLedgerRepository.get_games(game_ids, connection=...)`, which
returns exactly what one `get_game` call per ID would (aligned to the request,
`None` for an absent game) from chunked `IN` reads on one connection, so a
season-sized read stays inside the caller's transaction at a fixed statement
count per chunk; `list_games` likewise counts team and player facts with two
grouped reads rather than two per game. Provider participant evidence
must exactly equal the retained player set (including zero-minute participants).
Migration `024_canonical_game_ledger` remains the schema owner for the typed
ledger tables, migration `032_ledger_raw_row_evidence` owns the raw archive,
and migration `033_ledger_observation_evidence` owns the durable observation
reference for indefinite retention; repository construction fails clearly
naming migration 032 (and the latest ledger migrations) when any owned table is
missing, and the read-only demo fixture is never eligible.

#### Complete PBP row evidence archive (#113)

Every accepted game also durably archives the complete provider `/get-game-stats`
Home and Away `FullGame` row sets as immutable raw JSON evidence. Migration
`032_ledger_raw_row_evidence` creates `canonical_game_ledger_raw_rows` and adds a
`raw_checksum` column to the canonical game row; the raw archive is written in
the same transaction as the typed game, team, and player facts, so acceptance,
replacement, and correction remain one atomic operation and readers never see a
mixed raw/typed version. Games accepted before migration 032 were archived only
as typed facts: they carry `raw_checksum` NULL and no raw rows. The backfill
treats those games as incomplete (`game_ids_without_raw_evidence`) and re-fetches
them regardless of age, and the season never reports complete until every
governed game retains both team-summary and every player-row evidence.

Game Logs composition joins the archived player rows already loaded for each
game to its typed facts by player ID. It publishes shot quality and distances, scoring, assists, rebounds,
turnovers, fouls, steals and recovered blocks only from non-fallback evidence.
Game Logs computes unassisted and and-one shares before filtering and pools
their numerators over eligible makes in each summary.
A mismatch with corrected totals suppresses the affected split. The two- and
three-point foul counts are sparse, so omitted counts mean zero only when
the game contains shooting-foul evidence. No request reads the raw archive.

After deploying this reader and composer, refresh already published seasons
through the existing usage backfill and requeue path. In the target environment
with `DATABASE_URL` set and `SEASON` set to one retained season, run:

```sh
python -m scripts.ledger_usage_backfill "$SEASON" --requeue-player-game-logs &&
python -m scripts.ledger_refresh "$SEASON" --database-url "$DATABASE_URL" --compose-only
```

The first command also reconciles stored usage from the same archive. The
second processes queued ledger work for the season. Both use stored evidence
without collecting games. Repeating the commands with unchanged rows does
not publish another version.

Retention is governed and indefinite (#25): raw evidence is never pruned, so
the complete archived row set for every accepted game remains recoverable. A
correction replaces the typed facts and the archived raw rows for that game
atomically, and the game row reflects only the latest accepted observation;
nothing is versioned per game inside the ledger tables. What survives every
correction is the observation store: each accepted `CollectionObservation`
payload, checksum, retrieval time, and its cryptographically bound raw evidence
remain in `collection_observations` indefinitely, so a superseded observation
can always be audited and an identical replay is provably a no-op. `schema_drift`
reconciliation items accumulate beside that evidence and are never pruned
either.

Indefinite observation retention is enforced by a durable, queryable reference
rather than by searching rendered JSON. Migration `033_ledger_observation_evidence`
creates `canonical_game_ledger_observation_evidence`, one row per
`collection_observations.observation_id` (a real foreign key) plus the game it
supplied. Every acceptance and every correction records the observation ID in
the same transaction as the game, so a superseded correction observation stays
referenced even after its raw rows are replaced. The generic observation
retention job (`gc_observations`) joins exactly that reference table and exempts
every referenced observation from its window regardless of age, so canonical
ledger evidence is never pruned; unrelated old observations still expire. The
migration backfills existing accepted games so historical evidence is protected
immediately.

`canonical_game_from_pbp` archives both the provider team-summary rows
(`EntityId == 0` / `Name == Team`) and every participating player row from each
side, preserving every provider key and value verbatim. Unknown additive fields
survive schema growth instead of being projected away. Each archived row records
the canonical game identity, side, row type, canonical team identity, provider
entity identity (for player rows), the source observation ID, the timezone-aware
retrieval time, a deterministic row checksum, the exact observed field set
(`observed_fields`), and the typed extractor version (`LEDGER_SCHEMA_VERSION`).
`observed_fields` is stored separately from the payload so additive schema drift
is visible and non-destructive: a corrected observation that adds a provider
field changes the field-set metadata and the raw checksum without touching the
typed primitive set. A replacement whose corresponding archived rows change
their observed field sets also records an operator alert: the repository emits
a bounded `schema_drift` reconciliation item (`record_schema_drift`) inside the
same correction transaction, so drift is recorded and alerted while the valid
correction still lands. A first raw archive is judged against the governed
baseline field set (`LEDGER_GOVERNED_FULLGAME_FIELDS`, versioned in lockstep
with `LEDGER_SCHEMA_VERSION`) instead of an empty prior evidence set: the
baseline is the complete documented PBP Stats `BoxscoreItem` vocabulary (`PBP_BOXSCORE_ITEM_FIELDS`)
plus the normalized aliases the extractor tolerates, so a normal provider row
carrying shot context, rebound opportunities, turnover/foul types,
second-chance, penalty, or pace inputs never alerts. A brand-new game, or a
pre-032 game receiving its row evidence for the first time, that carries a
provider field outside that baseline records an `unknown_field` alert, while a
normal first observation inside the baseline stays silent. This is what makes
schema growth on brand-new games — the normal way a provider field first
appears — recorded and alerted rather than only ever detected later when an
older game is corrected. At the repository boundary each archived row's row type
and entity metadata must agree with its payload identity: a team-summary row
must be payload-identified as a team aggregate (`EntityId` `0`/`None` or
`Name` `Team`) and carry no player entity metadata, and a player row's metadata
identity and name must equal the payload's provider identity and name (the
typed-fact reconciliation then proves the retained player fact matches). The
production backfill consumes the complete raw
`/get-game-stats` document through a dedicated adapter seam
(`PBPGameLogAdapter.fetch_game_stats`) rather than the projected player-only
DataFrame, so team-summary rows and unknown additive keys always reach the
archive. The wire's explicit game, season, and team identities are fenced to
the governed event; the single tolerated disagreement is the exactly swapped
team pair (the wire labels the governed away team `Home`), which is read in
governed orientation — `stats` and `team_results` envelopes, identities, and
abbreviations swapped — with the provider's document retained unchanged as the
observation. An accepted raw observation carries at most one team-summary row
per governed Home/Away side, and may omit one only where the side's diagnostics
prove a zero team-only residual (see below); the team row is the sparse
residual authority and is never a fallback.

Raw JSON canonicalization is deterministic and lossless: each payload is
serialized with sorted keys and compact separators, and the game-level
`raw_checksum` hashes the complete row set together with its identity, row
type, observed fields, and payloads in one explicit canonical order — Home
side rows first, then Away side rows, each in provider row-index order.
Provider `FullGame` array positions are unique per side, so an accepted game
stores exactly one archived row per `(side, row_index)` regardless of row
type; that uniqueness makes the canonical order and checksum deterministic
rather than dependent on arrival order. Each `row_index` must be a
non-boolean non-negative integer and each side's positions must be the exact
contiguous range `0..n-1`, mirroring the complete provider `FullGame` arrays
(negative, boolean, non-integer, or gapped positions are rejected at the
repository boundary). The order is used consistently for
hashing, persistence, and reload, so a game loaded from storage and replaced
unchanged is an idempotent replay that changes no persisted evidence.
Semantically identical replays produce identical checksums, so replaying an
accepted observation is idempotent and changes no persisted evidence: the
repository detects the checksum no-op before inserting the accepted observation,
so an identical replay persists no new `CollectionObservation` row and the
per-attempt observation identity never collides. Because
the raw checksum is independent of
the typed `checksum`, a raw-only correction (a provider field that does not
change any typed primitive) is still recognized as a replacement rather than an
idempotent replay, and the complete raw and typed evidence is replaced
atomically. The PBP `FullGame` wire is sparse: the provider omits observed-zero
additive counters on both player rows and the team-summary row, so an omitted or
null count primitive is a governed zero rather than missing evidence. Identity,
minutes, row presence, and malformed values stay strict and always reject the
candidate atomically. Every count primitive is such an additive counter (points,
two- and three-point makes/attempts, free-throw points/attempts, offensive and
defensive rebounds, assists, turnovers, steals, blocks, and fouls);
`FGM`/`FGA`/`Rebounds` are derived from the two- and three-point components and
from offensive plus defensive rebounds when absent. A governed zero is only
accepted when independently proven: a `Points` omission must reconcile
arithmetically with the retained scoring components (`Points` equals
`2*FG2M + 3*FG3M + FtPoints`), and every other omitted player or team count must
stay consistent with the complete `team_results` diagnostic reconciliation, so a
missing nonzero count rejects the candidate atomically rather than fabricating a
zero while a proven zero passes. Because that proof depends on the diagnostics,
an accepted raw observation must carry the `team_results` Home and Away
`FullGame` envelopes and every governed diagnostic count inside them — `Points`,
`FG2M`/`FG2A`, `FG3M`/`FG3A`, `FtPoints`/`FTA`, offensive, defensive, and total
rebounds, `Assists`, `Turnovers`, `Steals`, `Blocks`, and `Fouls`. A missing
envelope, a null or malformed diagnostic field, or a diagnostic count that
does not reconcile with the declared team authority (player sums plus the
`EntityId == 0` team-summary residual) rejects the candidate atomically rather
than letting an unprovable omission pass as a zero. The `team_results`
envelope is as sparse as every other PBP row: a governed diagnostic key that is
omitted is accepted as the observed zero only when the declared authority for
that count is itself zero (a team with no blocks has no `Blocks` key on any of
its rows); an omission against a nonzero authority, and an explicit `null`
under any authority, still reject. The same rule covers a side whose whole
`EntityId == 0` team-summary row is omitted: it is accepted as a zero team-only
residual only when the side's `team_results` envelope exists and every
governed diagnostic count equals that side's player-row sum; otherwise the
missing row still rejects, and at the repository boundary a side without an
archived team row must have typed counts equal to its player sums. Missing optional expanded
fields preserve the game and leave the dependent typed facts (such as assist
locations) null in the ledger. A null assist-location counter becomes a
governed zero at derivation time only when the retained split proves it
(two-point plus three-point assists equal the player's assists, the
rim/short/long split equals the two-point count, the arc/corner split equals
the three-point count); otherwise the location surface is unavailable.

The declared typed authority is per row type. Player-game typed facts come from
the provider player rows; the real provider team-summary row (`EntityId == 0`)
is itself sparse and carries only the team-only residuals (such as team
rebounds) that no participating player row carries, not a complete traditional
box score. Each complete team count is therefore the sum of the authoritative
participating-player rows plus the corresponding sparse team-row residual, where
an omitted team-row counter is a zero residual; `FGM`/`FGA`/`Rebounds` derive
from the same components and are not separately required. Because both the
player rows and the team row are sparse, the repository re-proves that
equivalence for every count primitive — rebounds included — so a team value
cannot disagree with its player primitives and team-only evidence. Optional
team-summary fields such as possessions remain team authority and are never
compared against summed player possessions. The `team_results` envelope is
required diagnostic/parity evidence for every accepted raw game, not an
optional extra: both Home and Away `FullGame` envelopes must exist with every
governed diagnostic count present and well-formed (or omitted only where the
declared authority for that count is zero), each must reconcile with the
declared authority, and a missing envelope, a null/malformed diagnostic field,
an omission against a nonzero authority, or a reconciliation failure rejects
the candidate atomically. It never populates persisted facts.

The repository boundary repeats these invariants for direct callers.
`validate_complete_game` re-checks the strict evidence on every archived row —
identity, minutes (including team-summary minutes, which must be present and in
the accepted format (`00:00` and other valid `MM:SS` values) but is never
treated as a player-additive fact), row presence, and malformed values — while
sparse count primitives are not required per row: each omitted count is
re-extracted and reconciled against the typed authority that intake proved
against the complete `team_results` diagnostic, so a missing count that the
typed evidence proves nonzero rejects the candidate
atomically and a proven zero passes. It then proves the stored
typed version equals extraction from its authoritative raw rows: each typed
player fact must equal extraction from its archived player row and each typed
team fact must equal the participating-player sums plus the sparse team-summary
row's team-only residual, with the same reconcile-on-every-primitive
equivalence re-proven for every count field. A game whose typed
facts disagree with its raw evidence, or whose raw rows are incomplete, is
rejected atomically with no write, so a direct `replace_game` caller can never
persist a mixed or incomplete raw/typed version. The game identity row carries
both the typed and raw checksums, so an operator can always prove that a stored
typed game and its archived raw evidence came from the same observation.
Acceptance through the governed seam is cryptographically bound as well: inside
the manifest-authorized transaction, the repository recomputes the candidate's
archived rows from the `CollectionObservation` payload being stamped and
requires that recomputed set to reproduce the candidate's exact `raw_checksum`,
and it verifies the observation's own checksum against its payload. A caller
can therefore never persist one observation's envelope while archiving or
typing another raw document, so every raw row's source observation is provably
the document that produced it.

`app.services.ledger_backfill.LedgerBackfillService` discovers final,
non-postponed Regular Season Event Catalog games through an explicit cutoff,
fetches newest first behind an injected bounded worker pool, and persists
cursor/completed/failed progress. Missing games have priority, games seven
days old or newer are rechecked daily, games through day 30 are rechecked
weekly, and older games require explicit historical repair; a stored game that
lacks complete raw evidence (a pre-032 game) is re-fetched at missing-game
priority regardless of age. Historical repair skips games whose accepted
observation already belongs to the active manifest, except games accepted
through the NBA LiveData fallback (`nba_live_data` or `pbp+nba_live_data`
provenance): those remain repair targets on every explicit repair run until a
complete PBP observation replaces them. A fallback without any PBP player row
also fetches LiveData play-by-play and derives each player's assist locations
and miss-type rebounds from it with PBPStats' zone rules (legacy coordinates,
rim under 4 ft, short mid-range under 14 ft, corner three at legacy y <= 87;
one rebound per missed shot). Each family is kept only when it reproduces every
player's box-score assists, or defensive and offensive rebounds; otherwise the
game stays without it, as a box-score-only fallback is. A fallback game stored
without either family keeps one `ledger_fallback_evidence` Reconciliation Item
(reason `evidence_incomplete`) per season and game, whose details name the game
and the families it still lacks; each later acceptance updates that list, and
the first acceptance with both families, from LiveData or a PBP replacement,
resolves the item. These details, and a box-score difference's below, are the
only ones the admin reconciliation route and collection diagnostics show, so
the streams held at `*_evidence_incomplete` point at the game.
From 2026-27 every acceptance, including each daily and weekly recheck, also
fetches NBA's official box score (`boxscoretraditionalv3` on `stats.nba.com`,
through `NBATrackingProvider`): one request per game with a 10 s timeout, never
retried (the next run is the retry), starting at least 0.6 s after the previous
one without waiting for it to finish. Each player's PTS, REB, OREB, DREB, AST,
STL, BLK, TOV, FGM, FGA, FG3M, FG3A, FTM, FTA and PF are compared with the
provider's row (crf04/statsplus-backend#763: PBP Stats and LiveData credit
Darryn Peterson with 6 assists on 2026-11-02, NBA's box score with 5). A
correction never makes a Base unavailable. Every differing count except
rebounds takes the box score's value before normalization, the side's
`team_results` total moves by the same amount, and the row keeps the
provider's count of each wire it rewrote under `LedgerProvider<wire>`
(`LEDGER_PROVIDER_COUNT_KEYS`). Game logs, Traditional and per-36 carry the
official counts. A corrected AST keeps the provider's assist locations, which
describe the provider's count: `located_player_facts` reads each corrected
player-game at `LedgerProviderAssists` wherever the locations are proven
against the assists (`governed_assist_locations`, the assist-location windows
and the assist-location Diet), so those windows compose as before and that
player's Diet shares still add up to 1. The opponent AST total in the
assist-location window is the official one. REB, OREB and DREB differences are
recorded and not applied: each team's six miss-type slices must add up to the
player-credited `OPP_REB` of the traditional publication, in
`materialize_rebound_type_window` and again at activation
(`rebound_types_identity.check_identity`), and that gate compares two
publications that cannot say which games were corrected, so a corrected total
beside the provider's split would make the Rebound Types Base unavailable.
Each difference keeps one `ledger_box_score_difference` Reconciliation Item
(reason `box_score_mismatch`) per game, player and stat, with both values,
`applied` and `last_seen`; a later acceptance on which the two agree resolves
it. `scripts/ledger_box_score_differences.py` lists the open items; the run
summary reports `box_score_differences` (found by this run) and
`open_box_score_differences` (open in the season, the items the command lists).
The fields a correction writes are the ledger's, so a replacement that adds or
drops them raises no `schema_drift` alert. When the box-score check gives no
whole reference, nothing is applied or resolved and the game is listed in
`unreconciled_game_ids`: when the request fails or times out, when the run has
spent its 120 s box-score budget or the request's pacing wait plus its timeout
would end less than 5 s before the manifest's `collect_before`, or when the
document is not a whole reference. The document is checked whole before
anything is applied or resolved, every count of both teams' players whether or
not it is applied: a missing team, a negative or non-integer count, makes above
attempts, points that disagree with the makes, or REB other than OREB plus DREB
rejects it, and so does a player of the game it leaves out, a player it credits
who is not in the game, or counts that miss the final score. A first acceptance then stores the provider's game, as without the
check. A recheck of a stored game that carries corrections leaves it as it is,
so a published count never flips back to the provider's because one check
failed; the game is rechecked inside the daily and weekly windows like any
other.
Repair is operator-invoked and bounded per run by `--max-games` and the
provider retry cap; there is no persisted per-game attempt budget, so a game
PBP keeps refusing is re-attempted on each run. Every target also fetches its
NBA LiveData box score for the final score, and a game whose LiveData score is
unavailable is refused. Evidence from any source is accepted only when each
team's player points sum to that final score, its team points equal it, and
its recorded period clock (when it has one) and player-minutes-over-five are
within 0.05 of the game's nominal length, so a LiveData box score short of its
minutes is refused at acceptance rather than at composition. PBP evidence that
fails a check lost events (0022600101's PBPStats document clocks its first period at 11:29
and drops 2 MEM points), so the game is accepted from the LiveData box score
alone rather than a composite that keeps the PBP rows. Such a refetch may then
replace a stored game that carries the miss-type rebound split, but only when
the stored player points miss the witnessed final score. Each provider response records its own timezone-aware
retrieval time at the moment it returns, so every staged observation and
archived row carries that response's retrieval time rather than the batch start.
Any failed target keeps the previous valid publication and reports the season as
unavailable; the season reports complete only when every governed game is
stored with complete raw evidence. Unknown player identities can be sent to a
bounded reconciliation sink rather than dropped.

`app.services.ledger_derivations` owns all derived semantics: traditional
opponent facts read the opposing team fact, assist locations require a
complete location observation (explicit counters, or sparse omissions proven
zero by the retained split), and per-36 values aggregate count primitives by
canonical player while retaining every team-at-game identity. Season and
exact L15 materialization selects governed game IDs only and refuses to call a
window complete until all 30 governed teams are present (and L15 has 15
eligible games for each). League averages use the population denominator;
team values are normalized to per-48 from each game's nominal length (48
minutes plus 5 per overtime). The period count of the PBPStats
`team_results` period clock, read from each game's source observation, names
that length. Each team's recorded clock and its retained
player-minutes-over-five must both lie within 0.05 minutes of it. A short clock
means PBPStats lost the events of the missing time, and a missing player row
shortens the minutes even when both sides lose one; either makes the game
unavailable (`IncompleteGameError`). Evidence without a recorded clock (a
LiveData box score) takes the period count from its minutes; count-per-game
fallback remains for hand-built replay facts without minutes. Competition ranks are
deterministic with ties
represented as `1, 1, 3`.
`LedgerMaterializationService` stores the complete derived payloads and creates
inactive control-plane candidate versions with normalized game-observation
provenance; corrections enqueue each affected derived slice in the same
transaction. Historical rehearsal can read an immutable candidate payload but
never enables public Matchups routes. `ledger_parity` records symmetric
ledger-only and legacy-only player-game identities plus traditional-opponent
and per-36 semantic evidence for adjudication; zero or unequal identity sets
are never reported exact. Player-game-log activation is bound to that exact
candidate and parity artifact just like the other ledger-derived streams; an
empty legacy game-log table produces pending evidence that requires an
explicit audited adjudication rather than bypassing parity.

The executable `scripts/ledger_refresh.py` assembles the injected PBP, Event
Catalog, Athlete Catalog, accepted-observation participant, reconciliation,
repository, and composition seams. Every provider response is first stored as
an accepted `CollectionObservation`; its durable ID is the ledger source and
the only provenance allowed on an inactive candidate. Candidate truth is
independent for player game logs Season, traditional opponent Season/L15,
assist locations Season/L15, player per-36 Regular Season, and the player
assist-location Diet Season. Missing assist primitives that the retained
split cannot prove zero retain only the assist last-good candidates.
NBA-owned opponent play-type and shot publications use this same database-first
read seam as independent surfaces: immutable rows are validated and composed
alongside ledger-owned facts, never substituted from PBP or another NBA
surface. Exact taxonomy, 30-team completeness, and governed Last-15 game-set
checks apply before activation and on public reads. Migration
`025_ledger_parity_artifacts` stores mandatory parity evidence, and pending
adjudication blocks ledger stream activation.
Migration `026_repair_publication_provenance_foreign_keys` removes the
transient PublicationVersion self-reference and gives normalized provenance
its publication cascade and accepted-observation restrict links.
Migration `027_bind_ledger_parity_to_publications` binds each new parity
artifact to the exact inactive PublicationVersion and payload checksum it
rehearsed; pre-binding artifacts are retired and cannot authorize cutover.
Migration `038_bind_manifests_to_event_catalog_publications` gives every new
manifest an exact Event Catalog publication ID and checksum. It backfills only
legacy rows whose prior timestamp rule identifies one snapshot and leaves the
rest unbound, so governance fails closed instead of guessing. Season and L15
game sets both come from that checksummed snapshot; later mutable catalog
status changes and same-clock catalog republications cannot reinterpret an
existing cutoff.
Migration `039_bind_publication_versions_to_manifest_authority` also binds each
governed NBA PublicationVersion to the exact manifest and Event Catalog
publication/checksum that authorized it. Compose records that identity and
activation, rehearsal, materialization, and reads verify it, so a later
same-cutoff manifest cannot reinterpret an older candidate. Legacy versions
are backfilled only when one relevant manifest, one complete Event Catalog,
and any normalized observation provenance agree on the same authority;
ambiguous or unbound rows remain unbound and fail closed. Runtime converts
immutable UTC cutoffs to their DST-aware Eastern slate date before ledger
selection and matchup materialization. Governed game sets use the shared NBA
final/non-postponed semantics, including strict boolean completion evidence
and structured postponement fields.
Provider numeric NBA status codes are normalized to canonical status text, and
stored-versus-incoming catalog comparisons use that same strict predicate so
identical non-final or postponed snapshots remain idempotent.
Explicit boolean `completed: true` is persisted as canonical `Final`/status
code 3 only when structured postponement evidence is absent; postponed and
non-final rows remain excluded on both first publication and replay.
Publication
authority additionally requires the manifest's canonical-ledger scope and
schema version 1. Governed activation always resolves the exact game set from
that bound authority; caller-supplied game maps cannot replace a missing
resolver. Collector request bounds and rehearsal dates use the same Eastern
slate-day conversion as materialization.
PBP responses
remain staged until complete-game and identity validation succeeds; acceptance,
ledger replacement, and all shared-cutoff jobs then commit atomically. Runtime
expectations come only from the active manifest and its bound, completed
Regular Season Event Catalog publication. NBA-owned Season/L15 candidates
contain complete 30-team per-48 payloads; league mean, population sigma,
deviation, and ascending rank are always derived in the backend from that
exact raw value set. Legacy derived fields remain readable but are never
authoritative.
Each valid game commits independently, so a later failed target cannot erase
earlier accepted progress. Governance requires an active, unexpired manifest
at the shared cutoff with exact `canonical_game_ledger` scope and envelope
version; final/postponed decisions use canonical Event Catalog helpers.
Historical equality considers only ledger game dates through that cutoff.
Composition jobs finish independently: incomplete assist evidence leaves its
jobs retryable while unrelated candidates advance. Traditional parity has no
legacy diagnostic left to read -- #199 dropped `general_opponent_stats` -- so
both `traditional_opponent` windows record unavailable evidence, never a
fabricated empty comparison; the same rule governs any missing diagnostic.
Runtime refresh resolves the active unexpired manifest and its exact
authorized Event Catalog snapshot before entering the provider-capable
backfill boundary.
Collection authorization and composition governance are intentionally
separate. Provider I/O and new acceptance require an active Season plus an
active manifest before `collect_before`; already accepted observations may be
composed later from their immutable manifest/cutoff even after that manifest
is expired or superseded (`scripts/ledger_refresh.py --compose-only` performs
that operation without entering collection). Every ledger observation stores that manifest ID,
the canonical ledger surface scope, schema version, and manifest cutoff. An
in-season ledger holds games accepted on many nights, each under that night's
manifest (an unchanged recheck leaves a game's evidence where it was). A
composition at cutoff C is bound to the manifest of the cycle composing it:
the ledger manifest whose cutoff is C, named by its composition job or else
the season's only manifest at C. The candidate records that manifest and its
Event Catalog. Every game's evidence is judged by the manifest that accepted
it: same season, ledger scope and accepted schema version, a cutoff no later
than C, stamped with that manifest's cutoff, and retrieved and accepted before
that manifest's `collect_before` (`ledger_provenance_manifest_mismatch` or
`ledger_provenance_scope_mismatch` otherwise). Every game's stored identity
must also agree with the composing manifest's Event Catalog: its date is the
tip's Eastern date (never the UTC date the LiveData fallback once stored), its
home and away teams are the catalog's, and the catalog lists it as final, not
postponed and tipped by C. A game it identifies differently or no longer lists is refused with
`ledger_provenance_catalog_mismatch` for the correction path to resolve, and
the cutover's lineage check applies the same rule to each candidate's
recorded catalog. Composition never rounds the cutoff to the calendar day.
Provider
documents live only in an exact-ID staging cache during validation: successful
entries are consumed after the atomic ledger commit, while every rejected or
failed entry is discarded without affecting concurrent IDs. Validation and
per-game acceptance happen inside the bounded worker lifecycle, so retained
full provider documents never exceed the configured collection concurrency.
The backfill service has no ungoverned/direct mode: a real manifest identity,
exact canonical scope, accepted schema version, cutoff, deadline, and governed
event snapshot are mandatory before provider I/O.
Immediately before each accepted observation is inserted, the ledger
transaction conditionally locks and revalidates that exact manifest row,
including active status, server environment, season, cutoff, canonical scope,
schema version, and deadline. Manifest supersession/expiry therefore
serializes with acceptance: a provider response that returns after authority
changes is discarded with no observation, ledger facts, or composition jobs.
Every accepted observation is also cryptographically bound to the candidate
game it supplies: the stored payload's checksum must match its payload, the
payload must reproduce the exact raw evidence being persisted, and the
observation's retrieval time must equal the candidate's retrieval time exactly
after UTC normalization, so a governed caller cannot stamp a correct document
while recording a false retrieval time.

### Database-first game-log reads

Postgres is the only request-time read path. `PlayerGameLogRepository`
reports a complete publication only when the season sidecar is present with
`publication_status == complete` and the read remains valid (a historical
season's own sidecar, or a fresh stats-surface observation for the configured
current season). The request-time source serves that season from the durable
facts through `StoredGameLogsSource`, which rebuilds the canonical frame from
`PlayerGameLogRecord` primitives with the central game-log derivations. Active
immutable player-log publications also own a normalized
`publication_player_game_logs` projection keyed by `publication_id`, player,
and game. The source reads pointer/version metadata without selecting
`publication_versions.payload`, then the repository executes one indexed
player query and decodes only those rows. The matchup read takes the same
projection path: its one snapshot names `player_game_logs` as projection-only,
so that stream's payload value is never fetched (the one capture statement
guards the column behind a per-row `CASE` on stream key) while the other
publication streams in the same generation stay hydrated, and the summaries read resolves
the game's player pool from one indexed query. The selection read does the same
for one card: its snapshot is projection-only, and the head-to-head and
archetype tables each resolve their opponent's rows from one query on the
projection's `(publication_id, opponent_team_id, player_id, game_date)` index.
Availability and authority checks run on every read regardless of shape. A third
read shape is opt-in per `snapshot()` call via `decoded_only_keys` and covers
only the four Player Diet (`_PLAYER_DIET_PUBLICATION_BASES`) streams: a caller
that reads facts but never `.payload` names them decoded-only, the shared
capture statement skips that stream's payload column, and the read serves the
stream's decode cache alone — on a hit it returns `decoded` with
`payload=None`, selecting no payload bytes at all; on a miss it loads the
payload with one targeted select so the row's checksum is verified on the first
decode of an immutable `(publication_id, fence, version)` row and its decoded
facts are stored in the bounded Diet decode cache, which a later hit reuses
without re-verify. Because a decoded-only hit serves no payload, callers that
read `.payload` must not opt in unless they handle `payload=None` with a full
read of their own.

The Zone Shooting profile is the one such caller. `PlayerService` reads
`exact_shot_zones` decoded-only and memoizes the transformed league profile
frame (decode, whole-league frame, `to_numeric`, and
`transform_player_zone_profile`) under the `(publication_id, fence, version)`
that read names. The memo is bounded to two rows by an `OrderedDict` behind a
`Lock`, least recently used first, mirroring the Diet decode cache. It cannot
serve stale data for the same reasons: the key names one immutable
publication row, a pointer advance or rollback names a different key, and the
read's availability, authority, season, and legacy-fallback checks run on
every request before the memo is consulted, so an inactive, missing, or
legacy-authoritative stream never reaches it. On a memo miss whose
decoded-only read was a decode-cache hit (no payload), the service performs
one full read, reruns those checks, and keys the result by that read's own
labels. The memoized frame is shared across requests and treated read-only:
the profile selects its row by boolean indexing, which copies, and returns
fresh `to_dict` records.
Composition and rollback write the
projection in the publication transaction, while migration 036 backfills
existing valid versions; the projection therefore preserves exact active and
rollback generation semantics without a season-wide cold decode. A season
without a complete, valid publication returns the endpoint's normal empty
result rather than reaching a provider or legacy repository fallback. Because
the #66 contract amendment removed plus/minus from the game-log contract, the
durable path covers every public primitive.

Authenticated matchup-selection reads compose only stored seams:

```text
GET /api/games/matchup/selection?game_id&player_id
  → strict query parsing + Firebase auth
  → current-season Event Catalog game identity by NBA game ID (one row)
  → newest reusable persisted slate Player Pool containing the game
  → selected player and posted Market Categories
  → player_clusters peer IDs
  → PlayerGameLogRepository Regular Season rates + combined-phase rows
  → newest-first game rows + one final AVG row per nonempty table
```

`MatchupSelectionService` has no NBA Stats or DFS board/provider dependency.
Its dedicated read-only Player Pool seam scans stored canonical slate scopes,
prefers the newest fresh scope containing the requested game, and uses the
existing bounded stale-serve contract only when no fresh scope is available.
It never constructs a one-game pool scope, acquires a refresh lease, or starts
provider collection. The game is read by its NBA game ID; when that row is
absent, an empty Event Catalog (checked only on the miss) or unavailable
stored pool surface is `503`, while an unknown game within a populated catalog
or a player absent from a usable pool is `404`. It resolves the
opponent from the canonical event and the selected pool player's team, excludes
the selected player from the archetype peer query, and asks the durable log
repository for H2H/archetype rows. Rows without positive minutes or a usable
stored Regular Season rate are omitted rather than assigned a synthetic
baseline. Posted Market Categories are derived from the reviewed Statistic
Catalog components, including combinations, FG2A (`FGA - FG3A`) and FG2M
(`FGM - FG3M`). Each game
delta is `stat / minutes - own Regular Season rate`. An AVG row reports
per-game mean stats/minutes and a minutes-weighted rate delta; this preserves
each archetype sample player's own baseline instead of inventing one aggregate
player. `MATCHUP_SELECTION_H2H_MIN_GAMES` and
`MATCHUP_SELECTION_ARCHETYPE_MIN_GAMES` own the delivered table thinness.
Empty tables stay `200`, carry `thin: true`, and have no AVG row.
The response carries the stored Player Pool freshness document plus an explicit
`fresh|stale|missing` durable-log read status and timezone-aware publication
time. Stale and missing log surfaces therefore remain degraded `200` responses
without becoming indistinguishable from a fresh publication with no applicable
history. Game rows identify the sampled canonical player and name; AVG identity
is null. Repository rate calculation and selection-row calculation share one
validated component-value authority, so catalog-sanctioned derived components
cannot diverge between the two paths. A stored category removed from the
current catalog fails explicitly as `503` before row calculation.

Authenticated full-matchup reads likewise compose stored seams only:

```text
GET /api/games/matchup?game_id
  → strict query parsing + Firebase auth
  → current-season Event Catalog game identity by NBA game ID (one row), schedule freshness, and the newest completed-game tip time
  → newest reusable persisted Slate Player Pool containing the game
  → PlayerGameLogRepository bulk Season rates + combined-phase last ten
  → PlayerDietService bulk Season facts
  → TeamMatchupQueryService newest Season + exact team Last-15 windows
  → gated MatchupInjuryService stored pre-tip evidence (never fetched) or retained final snapshot
  → backend-shaped league/team metrics, availability, and freshness
  → additive Historical Matchup declaration and section-owned evidence
```

The Unscheduled Matchup (crf04/statsplus#95) composes the same seams with no
game, and scores through the same `MatchupService._players` player-row seam,
which takes each player's opponent from its caller instead of from a game:

```text
GET /api/matchups/unscheduled?(player_id|player_name|team)&opponent
  → strict query parsing + Firebase auth
  → one Publication snapshot for the request
  → current-season Athlete Catalog (engine-bound reader) names the player or the team's players
  → PlayerDietService bulk Season facts; players without a Diet are not scored
  → PlayerGameLogRepository bulk Season rates + combined-phase last ten
  → TeamMatchupQueryService latest Season + Last-15 windows (no as-of date)
  → league/team metrics, availability, freshness, and the as-of block
```

### Historical Matchup composition (#208, #209)

`MatchupService._experience` shapes the additive `experience` block, and
`app/domain/matchup_experience.py` owns the one eligibility rule and the wire
vocabulary both Matchup responses declare. A game is historical when the
resolved Event Catalog event is completed and not postponed and the composed
Player Pool contributes no player for either team; the Regular Season
restriction is already enforced by the event read, which refuses every other
kind with `404`. A closing projection
set with memberships always contributes players, so that single condition is
exactly "no archived closing projections", and it also keeps a legacy
deployment's still-servable stored pool on the current experience instead of
silently discarding real pool players.

In historical mode the rail is composed from stored evidence rather than a
Player Pool. `PlayerGameLogRepository.get_sync_status` is the completeness
authority, and `list_game_rows` returns the exact game's canonical rows; both
follow the same publication-projection, publication-payload, then legacy read
order as every other player-log seam. Each row becomes one `_Participant`
carrying the identity recorded for that game, so a later trade cannot rewrite
which side a player was on.

crf04/statsplus#47 supersedes #42's focal-free scoring rule: a Historical
Matchup now scores uniformly from the completed-season evidence the page
already displays, focal game included, with hindsight disclosed by label
rather than by withholding an input.
`MatchupService` reads one shared player season-summary once, in both modes,
and that one read feeds `season_scoring`, `last_10_minutes`, and the Matchup
Score inputs alike; there is no second, focal-row-excluding read. That summary
is season-to-date evidence in current mode and completed-season evidence,
focal game included, in historical mode specifically. A historical Matchup
Score consumes the same season Defense Sheet window
`TeamMatchupQueryService.get_latest_window` returns for both modes — the
completed-season read that honors the #41 completed-season exemption — and the
same stored Player Diet facts the Diet Shares display reads.
`MatchupService._focal_safe_team_window`,
which called the strict, pre-focal `get_focal_safe_window` read, is retired
along with the `score_windows`/`score_diets` split it fed; `windows`,
`metric_indexes`, and `availability` now drive both display and scoring in
every mode. `TeamMatchupQueryService.get_focal_safe_window` itself stays: it
is still exercised directly at the query-service level (see
`tests/services/test_nba_publication_matchup_materialization.py`),
independent of `MatchupService`. Player Diet is no longer excluded from
scoring either — `player_diet_facts` is the one completed-season aggregate
per `(season, player_id, base, slice_key)` the Diet Shares display already
reads, and a historical score now consumes it exactly as a current-mode pool
player's Diet would. Last-15 still has no point-in-time snapshot for a
completed season, so its `team_defense:<base>` inputs still name themselves in
`missing_inputs` and Last-15 Matchup Scores stay unavailable, unchanged from
before.

Score formulas and thresholds are unchanged; each window gains a
`missing_inputs` list naming the score-contract inputs it could not consume. In historical mode `MatchupService._presented_window` then withholds
the Blend of any window with a nonempty `missing_inputs`, so an unavailable
cell explains itself instead of presenting a mean of the surviving Bases as a
complete blended score. Withholding happens on the presented copy, not the
memoized one, so a combo still composes from its parts exactly as it did and
then withholds its own Blend under the same rule. Current-mode windows are
byte-identical to what they were.

Every section reports from its own evidence. A Defense Sheet section is
available whenever any governed Base is available for that window, so a missing
Player Pool, a missing legacy `stats_tables` marker, an unavailable Last-15
window, missing participants, and unavailable injuries can none of them
suppress an available Season Defense Sheet.
`league.surface_availability` stays the per-Base authority. Completed-season
Schedule evidence is immutable, so the Schedule section reports the Event
Catalog collection time as `collected_at` provenance rather than an age-only
stale warning; the separate `freshness.schedule` surface keeps its existing
age-based status. The two surfaces answer different questions and neither is
derived from the other.

`MatchupSelectionService` mirrors the declaration. Both services ask
`app/domain/matchup_experience.py` the same eligibility question and use its
wire vocabulary, so the two responses cannot drift apart on what a Historical
Matchup is. When the pool names nobody for a completed game, selection first
requires the focal game's `get_sync_status` to be complete — the same
completeness gate the Matchup route applies to Participants — and fails closed
with `provider_unavailable` otherwise, rather than resolving a participant from
rows that may still be partial. It then resolves the participant from the focal
game's canonical rows, scores the governed Statistic Catalog categories,
restricts `h2h` and `archetype` samples to games strictly before the focal
date, and excludes the focal game from the delta baseline. The declaration adds no
provider call and no schema change: the Event Catalog, completed-season
publications, canonical player game logs, and game-time identities already
exist.

Both assemblies serve the reads they compose on one pooled connection.
`MatchupService` and `MatchupSelectionService` take the application engine,
open one connection for the request, bind the publication snapshot's session to
it, and pass it to each read seam as an optional `connection=`. Every stored
read seam these two routes touch keeps its previous per-call
`engine.connect()` as the default, so a repository called without a connection
is unchanged and wirings without an engine (the demo database and injected test
collaborators) keep today's behavior. Two seams stay on the default path
deliberately: `LatestProjectionPlayerPoolReader` owns its connection's
`REPEATABLE READ` isolation and explicit transactions, and
`MatchupInjuryService` writes a refreshed snapshot inside the same call.
Sharing one connection changes no read semantics — on READ COMMITTED each
statement still takes its own snapshot — it removes the checkout and reset
`ROLLBACK` round trip that each repository call previously paid.

`MatchupService` has no NBA Stats, PBP Stats, DFS provider, or live Player Pool
dependency for statistical reads. Injury Reports read stored
evidence only through `MatchupInjuryService.get_injuries` in both assemblies (the
scheduled `refresh_report` is the sole provider caller); activating
database-first statistical streams does not change that contract. Missing stored
pool, player, Diet, or team-window facts degrade the response without starting
collection. The team query's latest observation is the sole window-availability
authority; when a Base/window is unavailable or missing, the response emits a
null row window even if an older fact-bearing scope remains stored. This is
especially important for provider-unsupported play-types Last-15: Season is
never relabeled as rolling data. League and team row identities are constructed
from the same `(Base, slice, stat)` taxonomy, so every team key has an exact
league denominator. Player Diets remain raw and Season-only, while Matchup
Scores cross that Season evidence with each independently stored team window.
The score implementation remains inside `MatchupService`, beside the stored
inputs it serializes; it has no provider boundary and performs no request-time
fallback. The play-types crossing is the one exception: it lives in
`app.domain.play_type_matchup` so the Log Workspace rating scores the same
definition instead of a second copy of it. Request-local indexes traverse each stored window's league/team
metrics once, and a per-player/window memo shares primitive scores across a
posted primitive row and every combo that consumes it. Components unavailable
from the stored Diet/sheet taxonomy are omitted instead of estimated. The Diet
score applies each raw observed share to the slice's fractional matchup
difference, so the unobserved residual in an admitted rounded partition has a
neutral baseline without share normalization or fabricated evidence. Every
Base except play types must arrive as a whole partition; Synergy publishes a
player's play-type row only where the sample is large enough to rate, so a
play-type Diet is complete when every observed slice is governed, and its
cell is marked thin when the observed shares cover less than 0.85 of the
player's possessions. A slice
with exact league/opponent `0/0` is likewise a neutral structural zero; nonzero
opponent evidence against a non-positive league denominator fails closed, and
an all-structural-zero component remains absent. A
blendable offensive window emits a score-cell Blend exactly when at least one
component computes; zero computable components remain `components: {}` with
`blend: null`. Every market with a Traditional row (`OPP_PTS`, `OPP_AST`,
`OPP_FGM`, `OPP_FGA`, `OPP_FG3M`, `OPP_FG3A`, `OPP_FTM`, `OPP_FTA`, `OPP_REB`
and the three defensive columns) has a `traditional` component that joins its
plain-mean Blend (crf04/statsplus#407); FTA and FTM score from it alone, and a
defensive window's Blend is its one component. The ledger team-window
Publication carries all twelve rows; stored legacy windows carry only
`OPP_REB` and the three defensive columns, and may lack `OPP_REB` too. A legacy
window missing any of those nine retains the defensive surface and degrades
only the scores that read the missing row, which name
`team_defense:traditional`. When the other window supplies such a row identity,
its league/team value is null only in the legacy window even though
traditional availability remains available; OPP_TOV/OPP_STL/OPP_BLK rows and
defensive scores remain populated. Those nine rows are the sole traditional
row-level exception (the other is the `play_types` `TOV`/`FTT` rows; see
Season defensive play-type facts below): every other metric identity
divergence marks the affected
Base/window `unavailable/legacy_surface_incomplete` and nulls all of its rows.
Normalization therefore validates the cross-window traditional identity union
plus the three required defensive columns, excluding those nine for that
carveout. REB
blends its implicit-share-one `traditional` cell with a `rebound_types` diet
component through `MatchupService._blend_components` (the plain mean of the
components present), per the backtest on crf04/statsplus#234; without a rebound
diet or the Base it is the `traditional` cell alone; `rebound_types` is optional,
never a required input, so `missing_inputs` is unchanged. The `traditional` cell
consumes no Player Diet or player Season sample evidence, so player game count
alone never makes it thin; the Blend is thin when either component is, and
combo-level thinness remains unchanged. `scripts/reb_score_backtest.py` keeps
the flat traditional score as its baseline (`--candidate blend` scores this
blend against it). Combo components and Blends divide
their available weighted
numerators by the fixed total positive Season volume of every required part, so
an unavailable part is neutral zero rather than a reason to renormalize.
Injury reconciliation can remove a canonical Out player or attach a badge
reference; it does not change Matchup Scores, Diet Shares, scoring history, or
projected roles.

`diet_evidence_thin` is the one statement of "thin" in the backend. A Matchup
Score cell marks itself thin with it over the slices that cell consumed, and
each player row additionally carries `diet_thin`, the same verdict asked of
each whole Base. Evidence that no score would consume -- a Base with no stored
fact, or a stored Diet that is not a usable partition of its Base -- is thin
by that rule, so a surface reporting the flag never presents a share the
Matchup itself would refuse to score. `_PlayerDiet` reads each Base's coverage
once per player and hands the same number to every consumer.

### Target resolution (#245)

`TargetResolutionService` is a composed read with no seam of its own. It takes
three readers -- the caller's stored Targets, `SlateService`, and
`MatchupService` -- and reaches no provider, no repository, and no database
directly. For one ET Slate Date it partitions the account's Targets into those
whose opponent has a game and those that do not, and for each distinct game a
Target names it reads that game's Matchup once.

`resolve` additionally captures one Publication snapshot for the whole
request -- constructor-injected `publication_reader`, `injuries` (a
stored-only reader), and `settings` together gate this path -- and composes
every distinct game's Matchup from it through `MatchupService`
`.get_matchup_from_snapshot`, using `app.services.matchup_snapshot
.SnapshotMatchups`, the same wrapper the preview (#253) uses so the two
callers share one implementation rather than two copies. Injuries are read
through the caller's stored-only reader, never the live one `get_matchup`
would consult, so a pre-tip game with a stale stored override cannot start a
synchronous provider refresh -- let alone a write -- inside this GET.
`SnapshotMatchups` also owns a per-request `MatchupComposeCache`: the two
league-wide Defense Sheet windows (keyed by the snapshot's immutable generation
and `season, window_games, as_of`) and the league-wide Diet baseline population
(keyed by the generation) are identical across every game that reads one
generation, so they are read or built once per resolve rather than once per
game. Past games of an Unpublished Season each read their own generation, as
of their tip, so they never share one another's window. A
deployment missing any of the three gating collaborators keeps calling
`MatchupService.get_matchup` once per game, live injuries included, unchanged.

Every number it returns is the Matchup's own: per-slice shares and their
league averages, the `diet_thin` verdict, posted markets, injury badge
references, Season scoring and the player ordering derived from it, the
Defense Sheet rows for a Qualifier's slice, the Base/window availability that
governs them, and the Participants section that says which evidence named the
game's players. Resolution therefore adds no rule that could disagree with the
Matchup detail page about the same game; what it adds is the Qualifier
conjunction, evaluated through `TARGET_COMPARATOR_TESTS` so the comparator a
Target stores and the comparison it gets are one vocabulary.

Because the Participants section is carried rather than judged, a completed
game resolves against the canonical game-log participants the Matchup page
lists for it, exactly as a scheduled game resolves against the stored Player
Pool.

### Target backtest (#246)

`TargetBacktestService` answers the season's question rather than the day's, so
unlike resolution it cannot compose one game's Matchup. It reaches three
durable seams directly and no provider: the league-wide game-log rows against
the Target's opponent for the configured current season
(`PlayerGameLogRepository.list_opponent_rows`, the head-to-head cards' read
with the player set left open), the Diet those players ate
(`PlayerDietRepository.get_for_players` through the game-log path's read-only
`PlayerDietReader`), and their Season rates (`get_player_summaries`). The
opponent rows are both the population and the evidence: a qualifying player who
has never faced this opponent has nothing to show, so scanning the opponent
rather than the league costs the response nothing. Only Regular Season rows
count, because the Season rate they are read against is a Regular Season rate.

It resolves one `_publication_snapshot` per request and passes it to all three
seams, as the Matchup and Selection reads do, with the same
`projection_only_keys` narrowing. Both halves matter. Passing one snapshot
means the Diet and the game logs come from a single Publication generation
rather than two. Passing it at all is what makes the game-log reads use the
projection's opponent and player indexes; without it they fall back to decoding
the season-wide payload in Python, which for a league-wide question means
decoding the whole league twice per request.

`backtest_target` opens one connection for the request through the same
`request_read_scope` seam `MatchupService` and `MatchupSelectionService`
share, binding the publication snapshot's session to it and passing it as
`connection=` to every read; `backtest(uid, id)` loads the owned Target on
that same checkout through `UserService.get_target_in_session` instead of the
per-call `get_target`, so one saved backtest checks out exactly one pooled
connection, and the per-call default remains for wirings without an engine.
The Targets page backtests the saved Targets its every-Target read found
uncached one at a
time, each against the same active publication but naming a different
opponent's player pool, so `PlayerGameLogRepository` additionally caches
each player's decoded season rows under the publication that produced
them: a Publication's projection is immutable once composed, so a later
backtest reuses whichever players an earlier one in the same generation
already decoded instead of repeating the SELECT and JSON decode of their
whole season, bounded to the latest two publications. The projection also
carries an index on `(publication_id, game_id)`, which the team-rows
semi-join and the focal single-game read filter by but previously matched
no index of their own.

Three generation-keyed in-process caches make the second read of the same
evidence nearly free, each bounded like the projection row cache: the Diet
repository owns a cache of computed league baselines keyed
`(generation, season)` (`PlayerDietRepository`) that serves any caller that
does not compose its own `baseline_cache`; `get_player_summaries` caches
each composed `PlayerSeasonLogSummary` keyed by the snapshot generation,
player, rate season type, and excluded focal game, only when a publication
snapshot was supplied; and the publication reader caches the decoded Diet
facts per stream keyed by the immutable row's `(publication_id, fence,
version)`, so every miss (and every Lab edit) re-decodes the ~2 MB payload
only when the publication actually changed — the availability, authority,
and checksum checks still run on every read, while the reused decode serves
the same facts a checksum-verified re-decode would have. All three are LRU
by generation with a lock, matching `_summary_projection_cache`.

Beyond the in-process caches, a saved-Target Backtest is also served from one
shared Redis result-cache entry (#279). Before computing anything, the flow
asks the publication reader's pointer-only `generation()` for the five
streams' `(stream_key, publication_id, fence, version)` labels, builds
`targets:backtest:v2:<sha256>` over canonical JSON of those labels plus the
Target's opponent (the Backtest reads only that opponent's games), its
qualifiers in stored `position` order (raw `repr(float(...))`
thresholds, not the six-decimal signature), its conditions, the settings
floors that change the computation, and `TARGET_BACKTEST_CACHE_SCHEMA` — so
`note`/`title` edits hit, any five-stream advance misses, and two users with
identical definitions share one entry with ownership still enforced by the
Target load. A hit decompresses the stored evidence (`players`, `summary`,
`stat_columns`, `games_considered`, `season`, zlib level-6) and assembles the
response around the freshly loaded Target row, so a hit is byte-identical to
a miss. A miss captures the full snapshot as today, and writes the result
under the captured generation only when every stream the Target's Qualifiers
reference — the game logs plus the Diet publication stream each qualifier
`base` reads shares from — is available with no refusal label; a Diet stream
no Qualifier references cannot change the evidence, so its unavailability
must not block caching. An unavailable referenced stream (any
`unavailable_reason`) seeds a `bypass` that computes and writes nothing. Every Redis-level error is a miss, never a 5xx, with the
same 30 s circuit-breaker cooldown `NBAGameCache` uses; the flag off or no
client leaves Redis untouched and `targets_cache` at `-`; and the Lab's
Draft Target read never meets either. TTLs (`TARGET_BACKTEST_CACHE_TTL_SECONDS`,
default 86400) clear dead generations, while in season the nightly
Publication itself changes every key; the startup check warns once when
Redis reports `maxmemory-policy` other than `allkeys-lru` or `maxmemory 0`,
naming the expected configuration and never failing startup on the answer.

What it must not restate, it shares. "Thin" is `diet_evidence_thin` over
`observed_diet_share`, both now module-level in `matchup.py` for that reason,
so the player the Matchup marks thin is the player the backtest drops. The
stat columns come from `target_stat_columns` in `target_statistics.py`, which
selects the approved whole-game box-score proxies for each Qualifier family in
Qualifier order. Play and shot types expose points and field-goal attempts;
two- and three-point zones expose `FG2A` and Target's `3PA` alias for governed
`FG3A`; assist locations expose assists. Each base has a game and season
per-36 rate when minutes are positive. These columns deliberately do not reuse
Matchup's slice markets because the published game logs contain no
slice-level shot or play evidence. The Qualifier conjunction is
`TARGET_COMPARATOR_TESTS`, as in resolution.

A deployment with no Diet service (the demo database, which carries no Diet
schema) yields an empty `players`: no player has a share for any slice, so
nobody fits. The absence is accurate rather than suppressed, so the read
degrades the way an unmet Target does instead of refusing.

The backtest is a separate route from resolution deliberately: the league-wide
game-log scan runs only when a reader expands one Target, so the Slate's own
read stays the cost of one Slate plus the Matchups its Targets name.

`backtest_all(uid)` serves the Targets page's every-Target read
(`GET /api/user/targets/backtests`) and never computes a Backtest. On one
`request_read_scope` it lists the Targets (`UserService.list_targets_in_session`)
and asks the pointer-only `generation()` once; after that it touches only
Redis, looking every Target up under that one generation with the single
route's own `backtest_cache_key`, so its `ok` items never mix generations and
an entry either route files is a hit for the other. A Target with no entry --
or any Target when the flag is off, there is no client, the reader answers no
generation, the generation read fails, or a Redis read fails -- is `uncached`, and the client reads it
through the single route, which computes and files it. Computing misses inside
the batch was built and measured first: done one after another in one request,
twelve cold Targets took about 3.5 to 3.8 times as long as the page's four
concurrent single reads, so serving hits only is what makes the batch never
slower than the reads it replaces. A failure confined to one Target -- today
only an entry that decodes but cannot compose a body -- is isolated into that
item by `isolated_error_body` (`app/errors.py`), with the translation, logging,
and failure count `route_error_boundary` and the central handler give the
single route. Only the Target list failing is the whole request's standard
error. A generation read that fails degrades exactly as the single route's
pre-check does -- every item `uncached`, `targets_cache` `-` -- and, since that
pre-check records nothing, is only logged as a warning with its traceback.

A publication changes every key, so the first page load after one would
compute every Target on the web workers. `TargetBacktestService.precompute`
(#363) fills the cache from outside them: `scripts/player_shooting_refresh.py`
runs it after every tick, whatever the tick's state, because that cron is the
scheduled caller that advances pointers and the step only computes missing
keys. A Target counts as recently used while its owner's `users.last_login`
is within 14 days (no Target records its own reads). The step covers every
`BACKTEST_SEASONS` season, the published one first, and skips a season that
is `season_unavailable`. For each Target it checks the single read's key with
`EXISTS`, and on a miss computes through `_backtest_stateful`, the single
read's own path, which writes the entry. It stops between Targets once
`TARGET_BACKTEST_PRECOMPUTE_BUDGET_SECONDS` (default 180) has passed, and the
next run carries on past the entries this one filed. One Target's failure is
logged with its id and counted. `EXISTS` shares the read and write's circuit
breaker, so an unreachable Redis ends the run, counting the rest `bypassed`,
rather than computing results nothing can store. Each run logs one `target_backtest_precompute` line (`seasons`,
`eligible`, `already_cached`, `computed`, `bypassed`, `failed`, `remaining`,
`duration_ms`). With the cache off (`ENABLE_CACHE` or
`TARGET_BACKTEST_CACHE_ENABLED` false, or no Redis client) it logs
`skipped reason=cache_disabled` and contacts no Redis. A failure of the step
never changes the tick's output or exit status.

### Target preview (#253)

The Lab previews a Draft Target -- one no row holds -- and owes it the same
numbers a saved Target gets, so neither read grew a second evaluator. Each
gained an entry that takes a Target *mapping* instead of an id or an account:
`TargetBacktestService.backtest_target(target)` is the whole backtest, and
`backtest(uid, id)` is now `get_target` followed by it;
`TargetResolutionService.today(target)` resolves one mapping against the
current Slate Date through the same `_resolve_target` step `resolve` runs per
stored Target, and reduces the result to `{game, fit_count}` or `None`. The
mapping either read accepts is the item `list_targets` emits, which is why
`UserService.validate_target_draft` exists: it runs the create validators and
derives the title and returns that shape minus `id` and timestamps. A
defender Condition also verifies membership through the injected stored
player-game-log reader; this validation writes nothing. Membership validation
runs before the preview captures its evidence snapshot, so it is not part of
the atomic generation shared by the Backtest and tonight's evidence. The cap and the duplicate rule are deliberately not
applied there -- both compare a write against held rows, and a draft is not a
write.

`TargetPreviewService` composes the two reads and owns the two promises a
preview makes that neither read makes alone. *One generation:* run alone, each
read resolves its own Publication snapshot, and a publication advancing between
them would pair season evidence from one generation with tonight's count from
another. The preview captures one snapshot over the union of both reads'
streams (`PREVIEW_PUBLICATION_STREAM_KEYS`), narrowed to the projection only
where both reads narrow, and hands it to both -- `backtest_target` takes it as
`publication_snapshot`, and `today` takes a `matchups` reader that composes the
game's Matchup from it through `MatchupService.get_matchup_from_snapshot`, a
compose entry that captures no snapshot of its own and leaves `get_matchup`
unchanged. *No provider, no write:* the Matchup route may refresh injuries from
the provider and publish a snapshot when the stored override is stale, and
`resolve` (#245) inherits that behaviour through `get_matchup` -- deliberately
out of scope here, as its contract is the Matchup's. A preview instead composes
its Matchup with `StoredMatchupInjuryReader`, which answers `get_injuries`
through `MatchupInjuryService.get_stored_injuries` and never refreshes, the
same stored-only read the Slate already makes.

The route validates, then calls `preview`, so an unusable body is refused
before any scan runs. `summary` is computed by the backtest itself rather than
by each reader, and is therefore present on the saved Backtest too; the Lab
and the detail cannot disagree about the mean signed difference or the
over-average share because neither computes it.

### Weekly active researchers (#213)

The go-to-market goal needs "active in 3 of 4 weeks", which neither
`users.last_login` nor the request logs can answer. `ResearchActivityService`
(`app/services/research_activity.py`) keeps one count per account per US Eastern
date in `research_activity_days`, with admin cohort tags in `account_cohorts`
(migration 068), and builds the admin report from them.

```text
request → before_request: (method, endpoint) in RESEARCH_ENDPOINTS and
          counting enabled → note the Eastern date the read arrived on
        → route → response
        → after_request: 2xx, route did not clear g.research_action, verified
          non-bypass account → response.call_on_close(record uid, noted date)
        → WSGI server sends the response, then closes it → one UPDATE (or the
          day's first INSERT) in its own session
```

Counting must never cost a read anything. The date is noted before the route
runs, so a long read that ends after midnight counts for the day it began; the
hook runs after the route, so a failed read is never counted, and a route that
answered 2xx without loading anything (the batch Backtest with no served
Backtest) clears `g.research_action`. The write is deferred to `call_on_close`,
which Gunicorn runs after the response has been written. It opens its own
session (so it never joins a long read's transaction), each of its statements
waits at most 2 seconds on PostgreSQL (`SET LOCAL statement_timeout`; checking a
connection out of the pool is bounded separately, by the pool's own timeout),
and `record_quietly` logs and swallows any error. Both hooks are guarded. A slow
database can therefore hold a worker thread, never the reader. The tally is lossy
by design: a worker killed between sending a response and closing it drops that
one count, which cannot matter to a measure that needs two days a week.

`RESEARCH_ENDPOINTS` is the one list of counted routes. It is keyed by Flask
endpoint, not by URL, as `ROUTE_LIMITS` is, and a test proves every entry names a
real route. `users.resolve_targets` is deliberately absent because the Slate page
reads it on every load; `docs/API_DOCUMENTATION.md` ("Weekly active researchers")
lists what counts and why. The read-only demo database turns counting off.

### Usage events (#261)

`usage_events` (migration 073, `app/models/usage_event.py`) is one append-only
table that answers who is active, what they use and how the connector fares.
`UsageEventService` (`app/services/usage_events.py`) is its only writer. Days
are US Eastern dates, stored in `day` so the report can index them.

| `name` | Recorded | At most |
| --- | --- | --- |
| `active` | noted where a verified token is synced to its user row (`_sync_firebase_user`, so required and optional auth alike), written after the response | once per uid, day, source |
| `matchup_viewed`, `game_logs_queried`, `query_prompt_parsed`, `backtest_viewed` | `after_request`, on a 2xx `web`-source response for a verified non-bypass account (`WEB_ACTION_ENDPOINTS`) | once per uid, day, source, name |
| `report_published` | `after_request`, on a 2xx publish of a `builder` report (the route sets `g.usage_web_action`), source `web` whichever client posted it (migration 083) | once per uid, day, source, name |
| `mcp_tool_call` | `POST /api/usage/mcp-tool-calls` | never deduplicated |

The source is the request header `X-CourtAI-Client`: the exact value `mcp` is
`mcp`, anything else (or none) is `web`. The header grants nothing and changes no
response. A web action is recorded only for `web` requests, so the backend calls
an MCP tool makes do not count as web feature use. `report_published` is the
exception: a Report Builder report with Cards reaches the backend through the
MCP server, and the builder is still a web surface.

A daily event is `INSERT ... ON CONFLICT DO NOTHING` against the partial unique
index `uq_usage_events_daily` (`name <> 'mcp_tool_call'`), behind a process-local
memo keyed by `(day, uid, source, name)`. The memo carries the source, so an
MCP call right after web activity still writes its own `active` row, and it is
independent of the 15-minute `last_login` throttle. A key enters the memo only
after its write commits, so a failed write is retried by the next request.
Authentication only notes the uid, source and instant of an `active` row
(`note_active`, no database work). That, every web action and every tool call
are queued, as plain values, on the service's background writer: a pool of two
threads created lazily in each process (a pool built before a Gunicorn fork
would have no threads in the child) holding at most 256 queued or running
writes. Submission never blocks and never writes inline; when the pool is full
the event is dropped with a warning. A slow `usage_events` write therefore
delays neither its own response nor the next request on the same connection.
Keys are reserved under a lock while their write is in flight, so concurrent
requests make one attempt per key per process, and a failed write releases its
reservation for the next request to retry. `drain()` waits for the queue; tests
and orderly shutdown use it, the request path never does.

Recording is best effort. Every failure is logged at warning level and swallowed
(each write waits at most 2 seconds on PostgreSQL), so a recording problem never
changes a response, including the tool-call endpoint's 204. The local bypass
user and the read-only demo database (`recording=False`) record nothing.

`scripts/usage_report.py` reads the table through a read-only connection and
prints the four report tables; see its docstring for the arguments.

### CourtAI reports (#342)

`reports` (migration 076, `app/models/report.py`) stores what the MCP
`publish_report` tool posts to `POST /api/user/reports`: the validated document,
the calls with their rerun results, and each card's HTML snapshot, in JSON
columns (`JSONB` on PostgreSQL). `ReportService` (`app/services/reports.py`) is
its only reader and writer, and `app/domain/report_document.py` holds the
schema and limits, mirroring the MCP tool's, so a caller other than the MCP
cannot store anything bigger. The route lifts the app-wide 1 MB body cap to
2 MB for this one request, as the feedback route does. `reports.origin`
(migration 082, crf04/statsplus#382) records who wrote a report, `assistant`
or `builder` (the Report Builder), parsed into `ReportOrigin` at the body
boundary and returned on every read so the report footer can say so.

The public reads (`app/routes/report_routes.py`, `/api/reports/<id>`, `/meta`,
`/preview.png`) are anonymous. The report read uses
`require_auth_optional_allow_waitlisted`, the one optional-auth decorator that
attaches a waitlisted caller instead of refusing them, so a waitlisted visitor
can open a shared report; the token only decides `is_author`. Delete and
takedown are soft timestamps, and missing, deleted and taken-down reports
answer the same `404`. The author label is `users.public_handle` (migration
077), shown only when the report opted in. The preview PNG reuses the shared
canvas in `app/services/preview_card.py`; it reads one row, so it has no render
budget.

### Database-first Matchups activation (#87)

`DatabaseFirstPublicationReader` is the read-side authority for the first
activation. It follows one active `PublicationPointer` per stream, decodes
only its immutable Publication payload, and returns bounded provenance
(`publication_id`, version, Coverage Cutoff, age, and freshness). Freshness is
computed independently for every stream; an active stale Publication remains
the last-good value and is never replaced by a partial refresh or a provider
fallback. Missing or corrupt payloads degrade only that contributor. The
reader reports additive `mixed_cutoff` and `mixed_freshness` flags without
collapsing the source clocks.

`MatchupService(database_only=True)` is the production assembly used by the
authenticated Matchup route for governed statistical facts. Active streams
are decoded from immutable PublicationVersion payloads; an explicitly
inactive stream is the only state that permits its legacy repository fallback,
while a missing or malformed active payload degrades closed. The existing
Injury Reports seam is unchanged: it reads the stored evidence
`MatchupInjuryService` serves and never calls the provider; statistical
activation does not change that injury contract. `DatabaseOnlyProviderGuard` is available to
tests and raises on any forbidden statistical provider attribute access. The
route composes durable Regular Season facts and retains the existing
success/degraded/missing shape. Event classification rejects Playoffs and
Play-In during this first activation, and the registry keeps `synergy:l15` as
`never_schedule`/`provider_window_unsupported`.

`PublicationService.activate_stream` is additive and auditable through
`PublicationActivation`; `rollback` and composition use the existing per-stream
fence. `LegacyWriteFence` is injected into the legacy Event/Athlete Catalog,
 player-log, Player Diet, and team-matchup writers, so activated streams reject
 old writes while the tables remain readable for rollback and validation.
Migrations 029 and 030 create and then bind the activation evidence table to
an immutable PublicationVersion with a unique stream/candidate constraint;
no legacy table is removed.

`HistoricalRehearsalRunner` requires seven ordered dates, a concrete isolated
collection/composition callback that returns raw governed facts, and a
completed-season Synergy callback with a candidate publication and raw facts.
It derives exact/normalized parity from isolated Publication payloads; a
difference requires a persisted approved adjudication. Operator evidence also
requires an explicit separate production snapshot database; unit evidence does
not claim production immutability.
`FailureDrillRunner` exercises a migrated temporary control plane, including
publication, control-plane receipt idempotency, residential Outbox replay,
alert recovery, and backup/restore seams. SQLite backup/restore is an explicit
local unit adapter; a production gate refuses to claim evidence without a
configured Postgres URL and a completed Postgres backup/restore artifact. The
benchmark invokes distinct complete MatchupService callables, requires zero
provider calls, and retains bounded SQLite or PostgreSQL query-plan evidence
alongside p95 values; it records but does not claim a recovery-time or
recovery-point SLA.

If independently published windows have asymmetric identities, response-local
availability normalization marks only the incomplete Base/window
`unavailable/legacy_surface_incomplete` and nulls that window's rows. An event
team absent from the governed franchise facts similarly becomes
`missing/team_not_in_governed_roster`. Neither condition starts collection or
turns a known game into a whole-request error. Shot-zone market membership is
derived from `(Base, slice, stat)`, keeping two-point zones out of FG3A and
three-point zones out of FG2A. Response composition also projects stored
shot-zone facts onto the same five nonoverlapping slices as Player Diets,
excluding Left/Right Corner 3, Backcourt, and unknown duplicates without
aggregation. Missing governed slices degrade only that Base/window. Stored
shot-type lookup keys remain unchanged, while response keys use the exact
Player Diet vocabulary `Catch and Shoot`, `Pullups`, and `Less Than 10 ft`;
missing or unknown shot types likewise degrade locally.

The response freshness document does not collapse independent publication
clocks. It retains schedule and stored-pool freshness, the legacy stats-table
completion, player-log read freshness, each Player Diet observation, each team
Base/window observation, and injuries. This preserves the landed modules'
truth instead of presenting one Nightly timestamp as if every source succeeded
together. The stats-table status is stale when its successful completion
predates the newest completed, non-postponed Event Catalog game. That instant
is one narrow catalog read (`latest_final_scheduled_at`, a `max(scheduled_at)`
over final, non-postponed rows of the season); the full season catalog is
never loaded for a matchup. Started and past games bound both team
windows to their Eastern Slate Date; future tips query the current latest
stored scopes with no future `as_of` value.

### Durable refresh jobs

`DataRefreshJobService` writes queued/running/succeeded/failed transitions and
a sanitized `failure_summary` (exception/provider text is never stored), and
its partial unique index enforces at most one queued or running job per
operation. Migration 003 adds the request ID plus an owner, expiry, heartbeat,
and attempt count. A process claims queued or expired rows with a conditional
SQL update, renews its lease while the registered handler runs, and clears the
lease on completion/failure. The app factory creates one coordinator per app
with the closed registry for `update_database`, both PBP refreshes,
`fetch_players_with_teams`, and `fetch_players`; operation names, not callbacks,
are persisted. A bounded dispatcher wakes immediately after enqueue and polls
every 15 seconds (`poll_interval`) per process (per Gunicorn worker; the
pre-forking master defers it, see "Pre-forking process model") for restart and expired-lease
recovery, unless `DATA_REFRESH_POLLER_ENABLED=false` (staging; see
docs/SETTINGS.md), where recovery waits for the next request or worker start; the 60-second lease is renewed by a separate 5-second heartbeat
while a handler runs, so the poll cadence bounds only recovery latency, not
lease health. The service takes an injectable executor and clock;
tests use a `SynchronousExecutor` and `dispatch_once()` so job completion is
deterministic.

Execution is at-least-once: a process crash or an expired lease can cause a
refresh handler to run again, so handlers must tolerate repeated provider
work. Each claim increments `attempt_count`, which is also the fencing token.
Before a handler swaps its staged tables, `AtomicTablePublisher` renews the
claim through a conditional update on the *same* `engine.begin()` connection.
That update and all table swaps commit atomically; a stale attempt therefore
fails before changing a live table and cannot overwrite a newer attempt. This
protects publication and durable job state, but it cannot cancel provider work
that was already in flight before a lease expired. A job is claimed at most
three times (`MAX_REFRESH_ATTEMPTS`): the claim after a third expired lease
marks it `failed` in the same conditional update, so a handler that kills its
worker cannot be reclaimed forever.

The `DataService` refresh callables first collect every provider frame in
memory (failures stop the job before any write), then hand the whole related
set to `AtomicTablePublisher`, which stages each `DataFrame` under a unique
name and swaps every name inside one `engine.begin()` transaction. Readers
never observe a mixed old/new set, and a failed swap rolls back to the
previous tables.

`update_all_data` publishes the still-refreshed subset, not everything it
collected. Before publishing it partitions the collected frames against the
injected `LegacyWriteFence`: a table whose database-first stream is activated
is refused with a logged `legacy_write_fenced` refusal and skipped, and the
remaining tables are published as one atomic set with the stats-freshness
completion. An activated stream therefore fences only its own table instead of
aborting the publication of tables that have no database-first replacement,
and the refresh succeeds. The authoritative fence check remains inside the
publication transaction, so a stream activated between the partition and the
swap still fails that publication closed. A fence that cannot be read still
fails the whole refresh closed. When every collected table is fenced the
refresh publishes nothing and succeeds without advancing stats freshness; the
per-table inventory is in
[DATABASE_FIRST_ACTIVATION.md](DATABASE_FIRST_ACTIVATION.md).

### Durable Season player Diet facts

`PlayerDietService` is the Nightly Refresh's fifth ordered step, after the
stats-table, Event Catalog, Athlete Catalog, and durable player-game-log
refreshes and before team matchup facts. It exposes only
`refresh(season)` and `get_for_players(season, player_ids)`. The query is a
stored bulk read and never contacts a provider. Player Diets are Season-only:
there is no player Last-15 window and no traditional Diet Base.

One refresh has a fixed 16-call plan for its unfenced Bases: the 11 offensive
`PLAY_TYPES` through player Synergy with `POSS_PCT`, `POSS`, and `GP`; the
three `SHOOTING_TYPES` through league-wide `LeagueDashPlayerPtShot`
GeneralRange calls with `FGA_FREQUENCY`, `FGA`, and `GP`, plus that response's
made/attempted split (`FGM`, `FG2M`, `FG2A`, `FG2A_FREQUENCY`, `FG3M`, `FG3A`,
`FG3A_FREQUENCY`) retained beside the fact as `shooting_detail`; one
league-wide `LeagueDashPlayerShotLocations` call; and one PBP player-totals
call. An activated stream fences its Base entirely before its provider is
ever called: no request, no facts, no observation row for that Base (#280).
Shot types remain the one exception while shot zones are unfenced: shot zones
depend on shot types only for games-played evidence, so a fenced shot-type
Base is still collected once, silently, purely to supply that dependency; its
own facts and observation are published only when shot types are themselves
unfenced. Shot-zone games played come from those three fixed player-shot
observations; the joined union must cover every shot-location player and may
not disagree on `GP`.
When the shot-type Base is malformed or cannot join, the shot-zone response is
still validated independently but cannot become a fact without authoritative
games played. Prior valid zone facts remain stored, and the newer shot-zone
observation is therefore
`unavailable/missing_games_played_evidence`, not
`unavailable/provider_invalid_response`.
There are no per-player shot calls and no request-time fallback.

Canonical player identity comes only from the fresh, nonempty Season Athlete
Catalog. NBA rows retain `PLAYER_ID`; PBP rows retain `EntityId`. Names are
evidence only and are never a join. An unjoined provider identity makes its
whole Base unavailable rather than publishing a partial canonical Base.
Available facts require unique `(season, player, Base, slice)` identities,
finite shares in `[0,1]`, finite nonnegative volumes, and positive whole-number
games played. Provider-origin finite domain violations and duplicate fact
identities degrade only their Base as
`unavailable/provider_invalid_response`; validation is repeated at repository
publication as a direct-caller guard. Play types store provider possession
share and possession volume directly; they never reuse the legacy
percentage-of-points transform. Synergy repeats a traded player once per team
stint, so the collector combines a player's stints for a play type into the one
fact its identity allows: volume and games played add, and the share is total
possessions over the team possessions each stint's own share recovers. A stint
whose share is not positive has no recoverable denominator and degrades the
Base rather than being dropped. Shot
types store provider FGA frequency and FGA. Shot zones store five nonoverlapping
display slices, using the provider's aggregate `Corner 3` and excluding its
duplicating left/right children and Backcourt. Assist-location volume uses the
five nonoverlapping PBP location counters divided by total assists. PBP's wire
rows are sparse: canonical identity, games played, and total assists are strict;
an omitted named location counter stays absent and never becomes a synthetic
zero fact.

Migration 013 creates `player_diet_facts` and
`player_diet_surface_observations` after landed migrations 011 and 012. Facts
carry raw share, raw volume, games played, volume unit, provider, and a
timezone-aware retrieval time. Observations are the single per-Base authority
for `available`, `unavailable`, or `missing` plus a bounded reason. A
publication covers the nonempty subset of Bases this refresh actually
collected -- an activated Base is skipped upstream and contributes no
observation at all (#280) -- never zero Bases, never a Base twice. That
subset and every available Base in it are validated before one transaction.
The transaction replaces the changed Bases and the observation set together;
degraded Bases retain their last valid facts with their older retrieval time,
while the newer observation states the degradation, and the in-transaction
`assert_writable` check on each changed Base still runs on the connection
that performs the swap, so an activation landing between collection and
publish still fails that Base's write closed. A transport or database
failure publishes nothing, so Nightly's existing whole-unit retry starts again
from stats. Bulk reads return even very small raw shares; display thresholds
are deliberately outside this module, and absent requested players or slices
never receive synthetic zero facts.

Player HTTP list and Playtypes/assists profile reads receive a mandatory
`PlayerProfileReader` composed from the read-only Athlete Catalog and Player
Diet repository. `GET /api/players` joins play-type fact holders to the whole
current-season catalog (`active_only=False`), because a player who became
inactive after recording a current-season fact remains part of that season's
population. Profile lookup uses the same whole catalog while preferring the
active row when normalized display names collide. The read-only demo database
composes an explicitly unavailable `PlayerProfileReader`, so these surfaces
return an empty list or missing profile without consulting
`player_play_types` or `processed_player_assists`; a missing dependency is
never a legacy-read signal.

### Window-aware team matchup facts

`TeamMatchupRefreshService` is the Nightly Refresh's sixth ordered step, after
the stats-table, canonical Event Catalog, Athlete Catalog, durable player
game-log, and Season player-Diet refreshes. It publishes two
internal team windows for the current product: Season and exact rolling 15
games. There is deliberately no public matchup route in this layer; the narrow
consumer seams are `TeamMatchupQueryService.get_window(scope)` and
`get_latest_window(season, window_games, as_of)`. The latter deterministically
selects the greatest observation date no later than an optional Slate Date,
while resolving each surface's most recent fact-bearing scope independently.
It therefore returns the last usable facts alongside the newest persisted
failure or freshness observation instead of letting a fact-free failed run
hide yesterday's valid values. Each surface reports both the scope and
`retrieved_at` of those facts separately from the latest observation's
`retrieved_at`, status, and reason, including when a later failure happened on
the same Slate Date. Consumers can therefore label stale-served metrics
without overstating their freshness. Future cutoffs are rejected and the default
cutoff is the injected clock's current ET date, so future-dated rows cannot
shadow current data. Publication instants are compared with the exclusive end
of that America/New_York Slate Date, including DST transitions; an evening UTC
date rollover that remains on the requested Eastern day is not future data.

Rolling boundaries come only from completed, governed `event_catalog` games.
The resolver excludes postponed, preseason, All-Star, non-final, and
post-as-of events, then resolves each team's own 15th-most-recent game. The
30-team roster is derived from governed regular-season/playoff catalog events,
so preseason and exhibition participants cannot contaminate it. A homogeneous
window carries its governed `Regular Season` or `Playoffs` provider phase. A
window crossing those phases is retained as canonical evidence but published
unavailable because the approved aggregate providers cannot represent that
exact mixed game set in one request.

The legacy provider refresh path queries NBA Stats surfaces per team with `LastNGames=15`, `TeamID`, the
team-specific `DateFrom`, common `DateTo`, and matching phase. NBA dates use
the provider's `MM/DD/YYYY` format. The traditional and shot-type aggregate
responses must identify the requested team and report exactly 15 games; the
shot-zone aggregate must identify the team (that endpoint exposes no game
count). For parity-bearing traditional and assist surfaces, the provider
response must additionally return exact game IDs that match the immutable
Event Catalog authority; a missing-ID aggregate is unavailable even when its
GP count matches, and catalog IDs are never copied into the provider row. A
surface that cannot prove its requested aggregate is discarded and
observed as `unavailable/provider_window_unverified`, never mislabeled
Last-15. PBP Stats opponent totals use `TeamId`, matching phase, that team's
ISO `FromDate`, and the common ISO `ToDate`; its response must identify the
team, expose positive `SecondsPlayed`, and report an aggregate count of exactly
15 games. Those rolling-window evidence fields are enforced by the matchup
refresh rather than the shared PBP Season parser, whose pre-existing contract
requires only the opponent assist fields it consumes. A date-bounded PBP
response without that proof is `unavailable/provider_window_unverified`; one
league-wide cutoff is never used. The recorded BOS `2025-03-01` through
`2025-04-15` response demonstrates why: it reports 525 assists but also
`GamesPlayed=22`, so it is valid provider data and explicitly not a Last-15
aggregate. Synergy exposes neither Last-N nor date
bounds, so its fact-free Last-15 play-type observation is
`unavailable/provider_window_unsupported`; no Season value is relabeled as Last-15.
Season defensive play-type facts persist the raw `PTS` and `POSS` pair for
each governed slice, plus `TOV` (`TOV_POSS_PCT x POSS`) and `FTT` free-throw
trips (`FT_POSS_PCT x POSS`) when the response carries both rates
(crf04/statsplus#416); `GP` is provider evidence rather than a display metric.
The collector derives the same two counts on team and player Synergy rows. A
Season play-type Publication carries either all 44 metrics or, while any
accepted observation predates the rates, the 22 `PTS`/`POSS` metrics; the read
side accepts either, and the player Diet carries `turnovers` and
`free_throw_trips` per play type only for a player every one of whose rows has
them. The legacy Diet table stores the pair in the play-type row's
`shooting_detail` JSON (no migration); each Base reads only its own detail.
The traditional NBA surface persists `OPP_REB`, `OPP_TOV`, `OPP_STL`, and
`OPP_BLK` with the same authoritative minutes denominator for both windows.

Before every team has 15 governed completions, the same transaction publishes
the usable Season snapshot plus a fact-free Last-15 snapshot whose surfaces
are `missing/insufficient_governed_games`. Nightly refresh therefore remains
successful early in the season. Season NBA and PBP aggregates are bounded by
the snapshot date. Season Synergy is collected only for a current-date
snapshot; a backdated as-of cannot bound Synergy and records
`unavailable/provider_unbounded_as_of` instead of combining mismatched scopes.
If the governed catalog does not yet identify exactly the NBA's 30 teams, the
refresh also succeeds with fact-free
`missing/governed_team_roster_incomplete` observations. Neither case deletes
an earlier valid fact snapshot.

Migration 012 creates `team_matchup_facts` and
`team_matchup_surface_observations`. It follows the authoritative player-log
migration 011, so fresh databases apply 011 and then 012.
A fact is identified by season, as-of date, window kind plus rolling game
count, team, Base, slice, and stat. The fact table contains available facts
only; availability and reasons belong solely to the observation table. Facts retain the provider's raw
numerator and its raw minutes or seconds denominator; they do not
persist a previously normalized ratio or rank. Surface observations retain a
timezone-aware collection time and an `available`, `unavailable`, or `missing`
status plus explicit reason per window.

Both windows are fully collected before one repository transaction replaces
observations and each newly valid surface. Repeating a publication is
idempotent. Available surfaces are written only when every metric has the same
30 distinct teams, those team IDs exactly match the governed catalog roster,
and every row has finite raw numerators plus positive finite minutes or
seconds. A substituted off-roster team becomes
`unavailable/provider_roster_mismatch`; partial, non-finite, or mislabeled data
becomes a fact-free unavailable observation and leaves prior valid facts
intact. A provider transport failure degrades only that provider-owned surface as
`unavailable/provider_unavailable`, preserves its prior valid facts, and
publishes independently successful surfaces. The team-matchup step returns a
failed disposition after that atomic partial-success write, so Nightly Refresh
still retries the complete stats → schedule → athlete catalog → player game
logs → player diets → team matchups unit once and alerts if the retry also
fails. A transaction failure leaves both prior snapshots intact. A provider
response that reaches its adapter but is malformed instead degrades only that surface as
`unavailable/provider_malformed_response`, preserves its prior valid facts,
and allows other surfaces to publish. The query service defensively degrades only an
affected incomplete legacy surface and derives allowed-per-48 from valid raw
facts. It then computes the 30-team mean, population sigma, percent versus
average, sigma deviation, and defensive rank. Player scoring and Diet Shares
are outside this team-window store and remain Season-only. If the 30-team mean
is zero, percent-versus-average is null because that ratio is undefined; a
zero population sigma yields a conventional zero sigma deviation.

One fully available run makes 77 Season provider calls: 46 NBA calls (the 16
aggregate/shot/Synergy calls plus 30 independent TeamGameLog membership
calls) and 31 PBP calls (one aggregate plus 30 independent team-game-log
membership calls). It makes 240 rolling calls: six NBA plus two PBP calls for
each of 30 teams, including one independent membership call per provider and
team. The calls stay
sequential: each NBA call already uses the shared configured timeout,
concurrency bound, and provider telemetry, while each PBP call uses the shared
pooled session, connect/read timeouts, retry accounting, and telemetry. The
Nightly Refresh supplies the one whole-unit retry. Adding another concurrency
layer here would multiply load against rate-sensitive upstreams, so the exact
request plan is preferred over speculative parallelism.

### Rebound Types: miss-type rebound counts in the ledger (#234, backend #446)

The PBP `FullGame` wire splits each player's rebounds by the kind of miss they
came off: `DefTwoPtRebounds`, `DefThreePtRebounds`, `FTDefRebounds`,
`OffTwoPtRebounds`, `OffThreePtRebounds`, `FTOffRebounds` (the vocabulary lives in
`app/domain/rebound_types.py`). Migration `069_ledger_rebound_types` adds the six
as nullable `INTEGER` columns to the player and team facts; NULL on all six
means "not derived yet", never zero.

* **Extraction.** The provider omits a zero-valued field, so a missing field on
  an ordinary PBP row is an observed zero and the identity below is enforced
  even for a game that mentions the split nowhere: positive rebounds with no
  split fields are rejected, so a provider regression cannot replace complete
  evidence with NULLs. Only evidence that identifies itself as the LiveData
  fallback (`LedgerEvidenceProvider` on its team-summary rows, stamped by
  `compose_pbp_live_data_observation`) and carries no split on any row derives
  nothing: all six stay `None`.
  The identity is enforced on every player fact -- the three defensive parts
  add up to its `defensive_rebounds`, the offensive parts to
  `offensive_rebounds` -- and a game carrying a row that fails it is rejected
  whole, as any other ledger identity failure is. A game derives the counts for
  every player or for none.
* **Team facts** carry the same six as sums over the side's player rows only.
  The team-summary row's team-only rebounds are excluded, exactly as the
  player-credited `OPP_REB` excludes them, so a team fact's six defensive parts
  add up to its `defensive_rebounds` less the team-only residual (the ledger
  proves them equal to the player-row sums).
* **Checksums.** The six are a pure function of the archived raw rows, which
  `raw_checksum` already hashes, so they are left out of the typed
  `game_checksum`. Backfilling them therefore changes no game checksum, so no
  queued composition job's pinned evidence goes stale and no existing
  publication's ledger lineage is invalidated.
* **Backfill.** `scripts/ledger_rebound_types_backfill.py <season>` (backed by
  `CanonicalGameLedgerRepository.backfill_rebound_types`) re-derives each stored
  game from its own archived rows -- no provider call, no correction sink, no
  composition job -- and writes only the columns that differ, one transaction
  per game with the game row locked and its `raw_checksum` re-read, so a
  correction that replaced the game meanwhile is never overwritten. It is a
  pure function of the archive, so a rerun (or a rerun after a crash at any
  game) changes nothing and reports `updated: 0`. `--dry-run` reports without
  writing. A game whose archived parts do not add up is reported in `rejected`
  and left untouched.
* **Streams.** `rebound_types_season`, `rebound_types_l15` and
  `player_rebound_types` are ledger-composed like the assist-location streams
  and enqueued by every accepted game. The team windows key counts, per-48
  values, league average, population sigma and rank by the six provider names;
  a window is rejected (`rebound_type_evidence_incomplete`) unless every team's
  six slices add up to its player-credited `OPP_REB` count and the league is a
  coherent 30-team population. The Diet publishes all six shares for every
  player with rebounds. They have no legacy source, so they are outside the
  legacy-versus-ledger dual run (`LEDGER_PARITY_MATCHUP_SURFACES`) and outside
  the parity cohort; activation evidence is
  `scripts/rebound_types_activation_evidence.py`.
* **Additive reads.** The Matchup captures the three streams, but the sets other
  readers capture (`PLAYER_DIET_PUBLICATION_STREAM_KEYS`,
  `TEAM_MATCHUP_PUBLICATION_STREAM_KEYS`) do not include them: a Target, a Log
  Workspace read or a retained prior-season capture requires its streams to be
  available, and Rebound Types has no publication for any earlier season.
  Rebound Types rows are not Team Filters (`TEAM_FILTER_SHEET_BASES`).
* **Disabled streams are not served.** The Matchup never borrows the
  ledger-materialized facts for this base the way `traditional` and
  `assist_locations` fall back to them: there is no legacy source and no identity
  evidence until activation, so a disabled stream lists the base as unavailable.
  Activation applies the same identity as `scripts/rebound_types_activation_evidence.py`
  (`app/services/rebound_types_identity.py`) inside its transaction, against the
  traditional publication it locks.
* **Diet constraints.** Migration `070_player_diet_rebound_types_base` widens the
  three CHECK constraints that enumerate the Diet bases. PostgreSQL adds them
  `NOT VALID` (a metadata-only lock; every stored row already satisfies the
  narrower old CHECK, so validation would add nothing). SQLite rebuilds each
  table from the model inside one explicit transaction and reconciles a
  leftover `<table>__070` on retry.

### Ledger-owned Season and exact L15 matchup materialization (#114)

`LedgerMatchupMaterializationService` is the high-level seam that turns stored
Canonical Game Ledger evidence into the disposable `team_matchup_facts` read
model without any provider call. It accepts one season and a shared cutoff
(`materialize(season, as_of=...)`), loads the governed Regular Season ledger
games through that cutoff, selects the full governed game set for the Season
window and each team's exact 15 most recent governed games for the L15 window,
and records the exact selected game IDs plus a deterministic ledger checksum
(SHA-256 over the sorted `(game_id, checksum)` pairs of the selected set) on
both the fact rows and the surface observations. The ledger command path
(`scripts/ledger_refresh.py --compose` / `--compose-only`, via
`LedgerRuntime.compose_queued`) publishes this read model at the exact
composition cutoff before composing the inactive publication streams, so an
incomplete Season or pre-15 L15 publishes explicit unavailable observations
instead of approximating a league window.

Every contracted PBP-owned non-shot opponent fact is aggregated exclusively
from typed ledger counts and denominators: the four traditional opponent
surfaces (`OPP_REB`, `OPP_TOV`, `OPP_STL`, `OPP_BLK`) come from the opposing
team's raw counts over the selected window with the nominal game-length
denominator — `OPP_TOV`/`OPP_STL`/`OPP_BLK` from the opposing team
fact, `OPP_REB` from the opposing players' rows because the legacy
`LeagueDashTeamStats` contract excludes team-only rebounds — and the six assist surfaces (`Assists` plus the five
location counters) come from the opposing players' counts over the same
denominator. No PBP or NBA traditional/assist aggregate endpoint is called;
the service has no provider collaborators at all, so it cannot trigger one.
Player and team authority follow the approved #113 model unchanged: team facts
from team-summary rows, player facts from player rows. NBA-owned shot and play
surfaces are composed through the same injected database-first seam as
independent publications. Their refresh and validation are separate, so a
failed or unavailable NBA-owned surface cannot prevent valid ledger-owned
surfaces from materializing, and ledger facts cannot substitute for it.

The two windows share one cutoff. A Season that is not league complete (fewer
than 30 governed teams) publishes fact-free
`missing/governed_team_roster_incomplete` observations for both windows.
Before every governed team has 15 eligible games the league L15 is explicitly
`missing/insufficient_governed_games`, never approximated from partial
evidence. Last 15 is league-wide, so that pre-15 period is a designed waiting
state rather than a failure. `LedgerGovernance.l15_ready` fails closed on set
equality against the canonical 30-team roster, so it is false while any team
is short of 15 completed governed games or absent from the governed event set.
While it is false, collection withholds `DateFrom` for every team rather than
skipping only the teams that are short, the governed NBA Last-15 surfaces
persist `missing/insufficient_governed_games` (Synergy keeps its permanent
`unavailable/provider_window_unsupported` precedence), and the Last-15
composition jobs settle as successes instead of opening a cycle failure or
alert. Release needs no trigger, flag, or operator action: readiness is
re-derived from the Event Catalog on every ordinary cycle, so the first cycle
after the 30th team reaches its 15th completed game issues the descriptors and
publishes the exact-15 window. The Season window is unaffected throughout.
Cycle completion, validation, and maintenance read the same state, so a closed
window is not counted as missing work and opens no failure or attention alert;
the governed read keeps the durable waiting reason ahead of an older still
active publication, so a previous cycle's Last-15 numbers cannot leak into the
closed window, and the next ready materialization replaces that observation to
release it. A
complete 30-team window carries deterministic competition ranks
(`1, 1, 3` ties) derived only after the governed window is selected, and an
incomplete window publishes no league ranking. Missing assist-location
evidence degrades only the `assist_locations` surface
(`unavailable/assist_location_evidence_incomplete`) while the traditional
surface still publishes. Migration 034
(`034_team_matchup_ledger_lineage`) adds the nullable `game_ids` (JSON) and
`ledger_checksum` columns to `team_matchup_facts` and
`team_matchup_surface_observations`; provider-collected legacy rows keep their
ledger-only checksum columns NULL. Migration 042 adds immutable legacy
`manifest_id`, Event Catalog publication ID/checksum, and
`provider_window_identity` evidence. A fresh parity-bearing provider write
must verify each aggregate's returned window/game count against that exact
authority before storing its game IDs; old nullable/date-only rows are not
backfilled and are rejected by `StoredLegacyMatchupSource`. The existing
authenticated Matchups and player-game-log HTTP contracts remain provider-free
at request time.
Correction propagation adds nullable source-observation lineage, exact
game-set checksum, cutoff, and recomposition reason to those read-model rows.
Composition jobs retain the correction game, affected teams, source lineage,
and corrected ledger checksum so targeted Season/L15 recomposition can be
retried without reconstructing the original acceptance request. The additive
compatibility upgrade runs with the existing migration head; no public route
contract changes.
Migration 037 adds nullable publication ID, version, cutoff, and
freshness lineage to those same rows. The existing authenticated Matchups and
player-game-log HTTP contracts are unchanged and remain provider-free at
request time.

### Governed NBA team-window publications (#115)

The same materialization seam may receive a request-scoped
`DatabaseFirstPublicationReader` generation for the NBA-owned team-window
streams: exact shot zones, grouped shot types, and Season Synergy play types.
Each available publication row is projected into the existing
`team_matchup_facts` read model with its registered taxonomy and the source
publication ID, version, coverage cutoff, freshness label, and publication
game IDs. Ledger-owned traditional and assist facts retain their own ledger
lineage; the two authorities are never blended.

Publication reads are independent per surface. A missing, stale-invalid, or
unsupported publication records only that surface's unavailable/missing
observation and never falls back to a PBP fact. Synergy Last-15 remains
`unavailable/provider_window_unsupported`, and Season values are never copied
into that window. The database-first Matchups query keeps this fence even for
legacy-fallback-shaped readers, while preserving the existing compatibility
fallback for ledger-owned traditional and assist surfaces. Publication
provenance and mixed freshness/cutoff metadata remain additive and request
time provider-free.

A publication cut after the requested slate day is normally withheld as
`publication_cutoff_after_as_of`, because a later snapshot of a moving window
would put games the requested date had not seen into that date's numbers. One
case is exempt. When the Event Catalog bound to the read's own manifest is
complete and every Regular Season event it governs is already final, the
season is over and its season aggregate can no longer move, so the season
snapshot holds exactly the same games for every date in that season: the
refusal would be about timestamps rather than content. This holds for every
governed base — the ledger-derived traditional and assist-location seasons as
much as the NBA-owned play-type and shot seasons — because all of them are one
aggregate over the same finished set of games. The Matchups read then
serves the `season` window and names `season_complete_snapshot` in
the team-window provenance alongside the publication ID and cutoff, so a
reader can see the window came from a post-season snapshot. The exemption is
window-specific: an L15 aggregate keeps moving with the calendar even after the
season ends, so an August last-15 snapshot is not January's last fifteen games
and stays refused. Completeness is proved by the governance the publication
itself is bound to, and a resolver that cannot prove it leaves the refusal in
place. The reason describes one read at one `as_of`, not the immutable
publication row, so it is reported rather than stored and needs no migration.

### NBA.com Defensive Rating (crf04/statsplus#447)

`DRTG` is NBA.com's team `DEF_RATING`, not a ledger metric. The residential
collector reads it with one league-wide `LeagueDashTeamStats` call per window
(`MeasureType=Advanced`, `PerMode=PerGame`, Regular Season, `LastNGames` 0 for
the Season and 15 for the Last 15, `DateTo` the manifest's slate date) as the
`defensive_rating` observation. It is composed into `defensive_rating_season`
and `defensive_rating_l15` with the same governance as the opponent shot
streams: the manifest and its Event Catalog, the cutoff, `games_played` equal
to each team's governed game count, held candidates for an unpublished season,
and the `team_defense` and `last_15` Readiness Rules. A Last-15 read is issued
only once every team has fifteen governed games.

The base is `defensive_rating` with the single metric `DEF_RATING`, registered
in `NBA_TEAM_RATING_STREAMS` beside, not inside, the Matchup bases
(`NBA_PUBLICATION_STREAMS`), so it never reaches the Defense Sheet or the
Matchup materializer. Its row value sits in the generic `per48` mapping but is
the provider's rating as published. A response that does not rate each of the
thirty teams once with a positive number, an empty one, or a 5xx publishes
nothing: the collector uploads no incomplete observation, and composition
refuses one, so the active Publication keeps serving.

Three readers use the Season stream: the `DRTG` Team Filter (highest first),
the `Traditional` Team Profile (`DRTG`, `DRTG_RANK`, `DRTG_vs_avg_pct`, read in
the same snapshot as `traditional_opponent_season` and omitted when the season
has no Defensive Rating publication), and Next Opponent's `defensive-rating`
entry. `scripts/defensive_rating_backfill.py` collects the finished 2025-26
season, which no daily manifest asks for.

### Traditional-opponent publication formats (#50)

`app.services.traditional_opponent_publications` is the deep module that owns
the `traditional_opponent_season` and `traditional_opponent_l15` publication
family. It exists because publications are immutable: the set of metrics a
stored payload carries is a *format*, not a setting. Before this module one
mutable tuple (`TEAM_METRICS`) defined both what new publications produce and
what every historical publication had to contain, so widening it would have
retroactively invalidated every active payload at its decode boundary.

The module's interface is small. `TRADITIONAL_OPPONENT_V1` is the format every
publication active before the rebound split; `TRADITIONAL_OPPONENT_V2` adds
the player-credited `offensive_rebounds` and `defensive_rebounds` and carries
the `rebound_split` capability. Each format has a stable in-code name and a
deterministic `fingerprint` over its exact metric taxonomy, capabilities, and
invariants, recorded in rebuild audit evidence — publications themselves gain
no nominal schema field, because a stored format marker would be one more
thing that can disagree with the payload.
`recognize_traditional_opponent_format` accepts exactly the supported
taxonomies and refuses arbitrary subsets and supersets;
`validate_traditional_opponent_team` proves that every metric block of one
published team row (`counts`, `per48`, `league_average`, `population_sigma`,
`competition_rank`) carries that same taxonomy and that the format's own
invariants hold. `normalize_traditional_opponent_window` returns one
normalized window with explicit capabilities.

`decode_team_window` delegates all traditional-opponent taxonomy and semantic
checks to that module, so every read of this family — Team Profile, Team
Filters, Matchups, activation candidate validation, snapshot rehearsal, and
matchup parity — crosses one interface. Consumers branch on capabilities, not
on which stored generation produced the payload.

**v3 adds possessions.** `traditional_opponent.v3` is v2 plus `possessions`,
the opponent's offensive possessions (players' `OffPoss` over five, the only
count that may be fractional), and carries the `possessions` capability that
Defensive Rating (`DRTG`) needs. It is the composition target, and
`SUPPORTED_TRADITIONAL_OPPONENT_FORMATS` is `(v2, v3)`. A window composes v3
only when every opponent team-game in it carries `offensive_possessions`;
otherwise it composes v2, so a missing possession count is never published as
zero. A rebuild whose ledger facts still lack possessions therefore composes
v2 and fails as `publication_format_unsupported`, moving nothing.

**No reader uses possessions any more.** Defensive Rating moved to NBA.com's
own `DEF_RATING` (crf04/statsplus#447, "NBA.com Defensive Rating" below), so the
`possessions` metric in a v3 publication is carried but read by no product
surface. v3 stays readable and stays the composition target, and v2 stays
readable, so nothing already stored needs a rebuild. The
`offensive_possessions` ledger column and its backfill script are kept.

**The v1 compatibility window is closed.** This release reads v2 and v3 only. v1
remains in `KNOWN_TRADITIONAL_OPPONENT_FORMATS`, because recognizing a stored
payload *as* v1 is what lets a refusal name the format it refused, and because
immutable v1 publications and their audit evidence are retained forever and
must stay describable. Being known is not being servable: a v1 read is refused
with the stable `publication_format_unsupported`, whole-publication, with no
partial data — the Team Profile serves an empty answer rather than the subset
of fields v1 happened to carry, and Team Filters and the Matchups Defense
Sheet refuse to rank rather than rank a format they cannot prove.

Rejection is whole-publication. A payload whose rows disagree on a format, or
that is not the canonical thirty-team population, or that in v2 violates
`rebounds == offensive_rebounds + defensive_rebounds`, is refused entirely
rather than served partially: a rank or a league average computed over a
partial or internally inconsistent population is a wrong statistic, not an
incomplete one. The identity is proved exactly on integer `counts` and within
floating tolerance on `per48`, which is those same counts over one shared
denominator. It is deliberately not asserted on `league_average`,
`population_sigma`, or `competition_rank`: the mean of a sum equals the sum of
means only up to rounding, and a rank is not additive at all.

#### The v2 rebound split

`materialize_team_window` composes `TEAM_WINDOW_METRICS`, which is the v1
taxonomy plus `offensive_rebounds` and `defensive_rebounds`. Both are
player-credited sums over the opposing team's player rows, excluding team-only
rebounds — exactly the rule `OPP_REB` has always followed, because
`LeagueDashTeamStats` excludes them too.

The total is *derived*, not observed beside the split. The integer count is
`offensive_rebounds + defensive_rebounds`, and the per-48 value is the sum of
the two per-48 values rather than the total over the same denominator. Both
orderings are arithmetically equal, but deriving in this order makes the
published identity exact rather than exact-to-within-rounding, which is what
lets the decode boundary assert it as a hard invariant instead of a tolerance.
The denominator is the same nominal game length every other metric uses, so
overtime is carried identically across the split, the total, and points.

`TEAM_METRICS` is left frozen as the v1 tuple. It is the exact taxonomy of
every publication composed before the split, so it is pinned as history rather
than edited; only composition moves to the current taxonomy.

`app.services.team_service` maps `OPP_OREB` and `OPP_DREB` onto those two
metrics and looks every traditional column up in the league table by
`get`, so a publication whose format does not carry a metric simply omits its
three fields. Team Filters and the Matchups Defense Sheet keep their existing
explicit projection catalogs and gain nothing, even though the underlying
publication gained canonical metrics.

#### Publication Rebuild

`app.services.traditional_opponent_rebuild` is the stateful half of the same
family. It is a separate module only because it reaches the control plane,
which in turn reaches the pure format core; keeping them in one file would
close that import cycle.

A **Publication Rebuild** regenerates every window of one family from
Canonical Game Ledger facts that did not change, because the rendered format
changed. It is deliberately distinct from the three lifecycle operations it
resembles:

- It is **not a composition job**. Composition jobs are created by new or
  corrected observations, and the job for the active cutoff may already be
  permanently successful — scoped repair would return that existing job and
  retry would refuse successful work.
- It is **not failed-data repair**. Nothing failed and no stored fact is
  wrong.
- It is **not initial parity activation**. That gate compared a candidate
  against a legacy diagnostic that #199 retired. A format rebuild must not
  fabricate new legacy parity evidence for a cutover that already happened,
  and must not rerun a gate whose diagnostic source no longer exists.

Overloading any of them would make operational history describe an event that
never occurred, which is the specific debt this operation pays off.

The `publication_rebuilds` row *is* the operation. It records the family, the
deployed target format and its fingerprint, the actor and reason, the expected
Season and Last 15 publication IDs and fences, the shared authority reused
from the active pair, a fingerprint of the accepted ledger source, a worker
lease and generation, staged and promoted IDs and checksums, and one bounded
failure code. A partial unique index makes "one in-flight rebuild per family"
a database guarantee rather than a read-then-write race.

Starting a rebuild only *records* it. Execution is a separate worker pass --
`run_pending`, driven by `scripts/publication_rebuild.py` -- exactly as
accepting an observation enqueues a composition job that
`LedgerRuntime.compose_queued` later executes. That separation is what makes
the operation restart-safe: the row is the operation, so a worker that dies
mid-phase leaves a lease that expires, and the next pass reclaims the row and
resumes from the phase it records rather than from the beginning.

Claiming a rebuild *advances* its lease generation and hands the worker the
number it advanced to. That number is a capability: every later write presents
it, and a write whose number is no longer the row's current generation is
refused. This is what makes the fence work between two invocations of the same
command, which necessarily share an owner name -- an owner-only check would let
an abandoned pass keep writing over the pass that replaced it. A revived worker
therefore cannot overwrite its successor, and in particular cannot revert a
`succeeded` rebuild to an active phase.

The fence covers staging as well as promotion. Minting a candidate and
superseding the one it replaces are durable mutations of the publication
family, so the claim is proved and the rebuild row locked in the *same*
transaction that writes those candidates. A superseded pass is refused before
it writes anything, rather than leaving candidate rows behind that no live
rebuild accounts for.

The pointer moves and the rebuild's own success write commit in one
transaction. Splitting them would leave a window in which a crash stranded
promoted pointers behind a rebuild still recorded as in-flight, and the resumed
attempt would then fail against pointer expectations its own earlier attempt
had already satisfied. As a further resume path, an attempt that finds every
pointer already holding exactly the candidates *this* rebuild staged records
success rather than a stale precondition.

Phases are `queued`, `composing`, `validating`, `promoting`, `succeeded`, and
`failed`. Composition and validation run **without holding pointer locks**, so
a rebuild may take as long as it takes while current reads continue on the old
pair. Only promotion opens a short transaction: it locks both pointers and
revalidates the expected IDs and fences, the shared authority, the ledger
source checksum, the staged candidates' recorded checksums, the exact accepted
source-observation bindings behind each candidate, and both candidate payloads
-- and only then moves anything. It also proves the pair being promoted is one
coherent generation: one format, one season, one cutoff, one authority --
resolving that authority from the accepted observations behind a
ledger-composed publication, which records none on the row. Season
and Last 15 promote together or neither moves.

Idempotency is decided from the request alone, before any live state is read:
an identical active request is the same rebuild, a conflicting active request
for the family is `duplicate_active_operation`, and an identical completed
request returns its receipt rather than failing against generations it already
moved. Supplied season and cutoff are assertions against the active pair, never
replacement authority.

An accepted ledger correction always wins the race. It changes the source
checksum or a pointer, the rebuild terminates as `stale_publication_family`,
and a new operator request is required. Validation failures, unsupported
formats, and mixed starting state are terminal; only transient worker and
database failures retry under the same leased generation. A staged candidate
that was valid but lost its race is retained as `superseded` audit evidence —
readable as what the rebuild proposed, permanently ineligible for a later
accidental activation.

Rollback is atomic across the family, and both per-stream rollback and
per-stream activation of a coupled family are refused with
`publication_family_coupled` so an administrative action cannot create a mixed
generation. Initial activation stays available: binding a pointer for the
first time is the ledger cutover, and there is no sibling generation to
disagree with yet. The rollback target is held to the same pair-coherence
proof as a promotion, so recovery cannot land on two windows that never
existed together. A rollback target in an unsupported format is refused with
`publication_format_unsupported`, and neither pointer moves.

#### Retained rollback artifact and the code-first recovery order

Because this release reads only v2, it cannot be the release that serves a v1
family. Recovery to v1 is therefore **code first, data second**:

1. **Restore the retained dual-format application release.** That artifact is
   master merge commit `88945eb1f2238744ce768424f2eb9710b95e9ce5` (PR #239),
   deployed to Railway as `fd8d71b3-58cf-418c-8af2-4e28299d4820`. It is the
   oldest supported application rollback target and must not be pruned while
   any v1 publication remains a possible rollback destination.
2. **Then roll the family back atomically**, under that release, through
   `POST /admin/collection/publication-rebuilds/<family>/rollback`.

Production now deploys from the `production` branch, so a rollback redeploys a
previous successful Railway deployment (as in step 1), then lands a forward
revert through master, staging and production; never force-push `production`.
Redeploying a previous production deployment is an operator action the user
approves; agents never redeploy production. The forward revert reaches
production through the coordination repository's Nightly Release.

Doing it in the other order does not work and is refused rather than
half-completed: under this release the family rollback fails closed with
`publication_format_unsupported` before either pointer moves, because
activating a pair the running code cannot read would take the surface down
rather than restore it. The refusal is the safety property, not an obstacle.

The v1 pair remains the retained `previous_publication_id` of both pointers,
and neither its payloads nor its audit evidence is modified or deleted by this
contraction.

#### Publication-format evolution policy

This is the permanent policy for any publication family whose rendered format
must change, and the reason the module above is scoped to one family rather
than generalized. A second family with the same need is the evidence that
would justify generalizing it.

1. **Formats are explicit.** Each supported format has a stable in-code
   identity and a fingerprint over its taxonomy and invariants. Exactly the
   enumerated formats are accepted; nothing is inferred from a mutable global.
2. **Reads are normalized.** Consumers receive one read model with explicit
   capabilities. A missing capability is an absent metric, never a fabricated
   value.
3. **Rebuilds are audited and format-only.** Regenerating active publications
   because their rendered format changed is its own lifecycle operation,
   distinct from failed-data repair, correction-driven composition, and
   initial parity activation, so operational history says what actually
   happened rather than pretending source data was corrected.
4. **Related windows promote atomically.** Windows of one family move together
   under expected-generation checks, so the product never observes a mixed
   format.
5. **Compatibility spans verification and rollback.** The dual-format release
   is deployed first, production is rebuilt and verified against it, and it is
   retained as the oldest supported application rollback target.
6. **Compatibility removal is separately gated.** Dropping the old format is
   its own deployment after production verification, never the same unverified
   release that promotes the new one.
7. **Retired formats stay known, not servable.** The old format keeps its
   identity and fingerprint so refusals can name it and retained audit
   evidence stays describable, and recovery to it is code-first: restore the
   retained dual-format release, then move the data.

### Matchup materializer parity and legacy writer fencing (#117)

`app.services.matchup_parity` owns the bounded dual-run that proves the legacy
provider-aggregate writer and the ledger materializer selected the same
governed teams and games and produced the same contracted facts before the
legacy writer is fenced. The two materializers write the same
`team_matchup_facts` surface rows, so their outputs never coexist in one
stored snapshot and a fact's identity has no provider dimension; each side
must be produced into its own isolated store or captured in memory and then
handed to the comparator as an independent `MatchupMaterialization` (season,
window, exact aware cutoff, facts, observations, and per-team game sets).
`compare_matchup_materializations(legacy, ledger, *, surface,
expected_team_ids, expected_game_ids_by_team, tolerance)` compares one surface
per call — `traditional` or `assist_locations`, the two ledger-owned non-shot
surfaces — and returns an immutable `MatchupParityReport`. NBA-owned shot
zones, grouped shot types, and Synergy play types are composed from governed
publications and have no legacy-vs-ledger dual-run.

`MatchupParityRunner` is the bounded dual-run seam: it resolves the governed
30-team roster and exact Season/L15 game sets from the injected governance
reader — the checksummed immutable Event Catalog publication bound to the
active manifest, never the mutable stored event table — and compares the two
sides without reading or advancing a `PublicationPointer`. Each side's exact
cutoff must be the same aware immutable manifest cutoff; the runner rejects
mismatched cutoffs, and the persisted artifact is bound to that exact cutoff.
`LedgerParityArtifactRepository.record_matchup_parity` rejects a `stream_key`
that does not name the report's own surface and window and a cutoff that is
not aware and equal to the report's, so an L15 artifact can never authorize a
Season stream. The runner records one artifact per ledger-owned stream
(`traditional_opponent_season`/`_l15`, `assist_locations_season`/`_l15`) bound
to its exact Publication and payload checksum. Both `assist_locations_*`
streams are parity-required for activation, exactly like the traditional and
per-36 streams.
The legacy writer proves membership independently for both parity surfaces:
NBA Stats TeamGameLog supplies traditional IDs and the PBP Stats team
game-log detail endpoint supplies assist IDs, each bounded to the governed
window. Aggregate game counts cannot stand in for membership, and a
same-count or missing-ID response leaves that surface unavailable. The
persisted provider-window identity retains both exact source memberships and
the immutable Event Catalog authority rather than relabeling catalog IDs after
collection.
Activation requires the complete aligned four-stream Season+L15 cohort at one
exact cutoff; activation selects the newest fully valid artifact per stream,
ignores rejected/superseded historical reruns, and verifies that the supplied
candidate/artifact is the selected member. All four selected artifacts must
share one exact manifest/Event Catalog/cutoff authority, so a one-window CLI
run or one-stream artifact cannot activate by itself.

The comparison rules match the parent's parity contract exactly. Team identity
sets must be exactly equal and League Complete (the governed 30-team roster),
with no duplicate or extra metric/game-set keys.
Every team's exact Season/L15 game set must match the governed authority and
each other, proven by byte-identical game-set checksums; a missing surface or
a single missing metric fails. Integer counts — the four traditional opponent
counts and the six assist surfaces — compare exactly; the single documented
tolerance `MATCHUP_PARITY_TOLERANCE` (`1e-9`) applies only to floating
denominators (the nominal game length derived from retained effective team
minutes; the legacy window value from either aggregate provider, normalized
from seconds, is likewise read as the nominal length it establishes when
within the separate 0.05-minute evidence band) and
to the per-48 rates recomputed from counts and denominators. The ledger
publication's served per-48 and competition-rank fields are also bound to
those recomputed values; a missing or incorrect served value is a hard
`served_rate_mismatch` or `served_rank_mismatch` failure. Deterministic
competition ranks (`1, 1, 3` ties) are re-derived per metric from each side's
per-48 values and compared, so a sub-tolerance near-tie flip that would change
a ranking still fails. Independent per-surface availability is compared. An
unavailable or missing observation is a real difference unless legacy facts
from the same immutable authority and cutoff are explicitly captured as
retained last-good evidence; the failed observation remains recorded beside
that marker.
Every produced difference carries exactly one classification from the closed
vocabulary (`league_incomplete`, `missing_legacy_team`, `missing_ledger_team`,
`game_set_mismatch`, `integer_count_difference`, `non_integer_count`,
`denominator_tolerance_exceeded`, `derived_rate_difference`,
`ranking_difference`, `availability_difference`, `cutoff_mismatch`,
`missing_surface`, `missing_metric`, `extra_metric`, `duplicate_metric`,
`l15_game_count_mismatch`, `scope_mismatch`, `authority_mismatch`, and
`invalid_denominator`, `served_rate_mismatch`, and `served_rank_mismatch`).
Hard classifications produce a `failed` report inside a
`pending_adjudication` artifact. They may be audited as rejected but cannot be
approved. Difference-free artifacts become `exact` automatically; every
difference artifact remains pending until an audited decision. Floating denominator/rate differences in the
required public fields are hard failures; provider rounding is diagnostic
context only and never activation authority.

`app.services.matchup_parity_operation.MatchupParityOperation` is the deep
application module that owns authority resolution, candidate composition and
verification, capture validation, comparison, transaction outcomes, and
sanitized output. `scripts/matchup_parity.py` only parses command-line input
and selects that interface.

The supported sequence is `prepare`, residential-host `collect-per36`, audited
`capture-per36`, then `compare`. The immutable authority must describe the
completed 2025-26 Regular Season (30 teams, 82 completed non-postponed games
per team, 1,230 unique games); a partial catalog marked complete is rejected.
`scripts/matchup_parity.py compare` requires an explicit database URL, Season,
manifest ID, actor, sanitized output path, `isolated|candidate` target, and a
scoped per-36 diagnostic-capture ID. One
invocation runs both Season and exact-L15 matchup windows plus the player
Season per-36 comparison. It resolves the exact manifest cutoff before work,
preflights migrations, Active Season/phase, and stream/pointer state, then
composes all five candidates from the governed
canonical ledger before comparison. It never reads the unscoped legacy
`player_per36_stats` table. The command prints a bounded human table followed
by a clearly labeled protected-operator section containing the required exact
Season/L15 game IDs. It persists only tracker-safe sanitized summary fields,
records the per-stream artifacts atomically,
and exits distinctly for exact, pending adjudication, and invalid evidence;
invalid summaries include pointer/stream nonmutation proof when state capture
succeeded. Required denominator/rate differences are never approvable.
`scripts/matchup_parity.py adjudicate` records the operator decision. The
reports are the evidence backend #87 consumes for database-first activation.
See
[MATCHUP_PARITY_OPERATIONS.md](MATCHUP_PARITY_OPERATIONS.md) for the operator
runbook.

Fencing is per stream and per surface. The legacy
`TeamMatchupRefreshService` writes through
`TeamMatchupRepository.replace_snapshots`, which enforces the injected
`LegacyWriteFence` against the exact ledger-owned stream keys
(`traditional_opponent_season`, `traditional_opponent_l15`,
`assist_locations_season`, `assist_locations_l15`) for only the changed
surfaces, so activating a Season stream fences its own writer without fencing
L15 and a traditional write never fences assist locations. Once a stream is
activated the legacy provider-aggregate writer for that surface raises
`legacy_write_fenced` and fails closed rather than competing with the ledger.
NBA shot zones, grouped shot types, and Synergy play types remain governed and
operational: their facts and observations are written through the separate
`replace_governed_publication_snapshots` path, which verifies the active
publication capability and deliberately bypasses the legacy fence, so the
legacy NBA-owned writers are not fenced by ledger activation. The request-time
read fence is symmetric: an activated ledger-owned stream serves only its
immutable Publication, an inactive stream is the only state that permits the
legacy repository fallback, and an NBA-owned stream never falls back to a PBP
or ledger fact. Activation and rollback both move the fenced pointer atomically
and preserve the last-good Publication, so no competing source of truth is ever
silently restored.

#### Retained pointer history

`publication_versions.status = superseded` cannot say whether a version ever
served: it marks a normally replaced active, a candidate that never activated,
and both sides of a rollback. `publication_pointers` keeps only the current
publication and one previous id. `publication_pointer_history` (migration 057,
extended by 058) is the append-only record of what each stream pointer actually
named: stream, publication, season, the pointer fence the move produced,
`activated_at`, a nullable `revoked_at`, and a nullable `retired_at` with the
restoring publication in `retired_by`. Every path that moves a pointer writes
its row in the same transaction: composition (including repair-group
promotion), explicit stream activation, family promotion, rollback, and family
rollback. A candidate that never activated has no row. The migration seeds one
row per current active pointer, so the authority already serving at deploy time
is captured without inference.

Two marks keep a row from serving, and they mean different things.

- **Revoked** means the content was withdrawn. A same-season rollback (ordinary
  or family) stamps `revoked_at` on the publication it moves away from, a
  season-cutover revert stamps it on every publication the cutover promoted, and
  corrected-ledger invalidation stamps it on every invalidated publication that
  had activated, whatever its status has become and including a retired one.
  `revoked_fence` records the pointer generation at the revocation, including
  the new fence of a pointer the correction cleared. A pointer moving to a
  different season is a move, not a rejection: a rollback or family rollback
  across seasons records the move without revoking, as a season cutover does
  not revoke the old one (composition alone never moves a bound stream off the
  published season: it holds the candidate until the operator cutover described in
  [DATABASE_FIRST_ACTIVATION.md](DATABASE_FIRST_ACTIVATION.md#starting-a-new-season),
  and after it a trailing family's stream moves only once its Readiness Rule
  holds). A same-season rollback also leaves the pointer
  with no rollback target, and a rollback refuses a target whose activations
  were all revoked, so a second rollback cannot clone rejected content back
  into fresh authority.
- **Retired** means a restore superseded the row. A rollback restores a clone C
  of version A; C carries A's content and is the season's authority for it, so
  A's row is stamped `retired_at` with `retired_by = C`. Retired is not
  rejected, and it exempts nothing from a correction.

A row is eligible when it is activated (every row is), unrevoked, and unretired.

**Retention.** `prune_history` keeps a publication's payload and projection only
when it is one of: the latest eligible version of its season (per stream); the
pointer's active publication; the pointer's previous publication (the rollback
target); a candidate still awaiting activation; or a pre-cutover active or
previous publication a still-reversible season cutover would restore (one whose
recorded pointer fences are all unchanged). Everything else is deleted,
about three versions per stream and season in steady state, so a nightly refresh
no longer grows storage. Activation records (`publication_activations`, migration 059), repair-group
members (migration 060), and parity artifacts (migration 061) have no foreign key
to the version. These audit records, including parity adjudication evidence,
outlive pruned payloads and never pin retention. The keep set is computed per stream across all seasons even
when a `season` argument narrows what may be deleted. The method returns a
`PruneResult` with `deleted` and `kept` (the maintenance command prints both as
`publications_pruned` and `publications_kept`), where `kept` counts survivors by the
first matching reason (`active`, `previous`, `candidate`, `season_latest`,
`cutover_restore`, `as_of`). `as_of` keeps a superseded version of any
stream in a season after the stream's active one, unless every activation of
it was withdrawn (`publication_withdrawn`: a reverted cutover or same-season
rollback revoked its history): an Unpublished Season read of a past game
serves the newest such version cut before that game tipped
(crf04/statsplus-backend#626). It keeps every such version cut in the last 14
days and, before that, only the newest version of each stream and season in
each ISO week of the US/Eastern cutoff date (a candidate counts as that week's
newest), so a game older than 14 days reads the newest kept version cut before
its tip. Pruning takes the pointer row locks first, in stream
order, then touches versions, the same stream, pointer, version order as every
other writer, so it waits for a concurrent rollback (or makes it wait) and
cannot delete a target the rollback is reading. History rows carry no foreign
key and are never deleted; a read whose projection is gone stays unavailable.
A change to rollback or pruning must keep one invariant: every version that can
become the served authority is in the keep set. That is why a restore retires its
source (one copy of a content pins storage, not two) and why a cross-season move
does not revoke (the old season's latest version stays eligible, so the read for
its past games keeps working after the pointer returns to it).

A history row whose publication has been pruned is ineligible on its own terms: the
historical read and the keep set's season-latest computation consider only rows
whose publication still exists, so a payload-less row never shadows the season's
latest surviving version. A correction therefore revokes only the publications it
can prove stale (those that still have lineage). Pruning locks the stream rows (sorted by key), then the pointers, and every
pointer-creating or multi-stream writer (composition, repair-group promotion,
the ledger batch, default registration) takes stream locks first, in the same
sorted order, so none of them can deadlock with it or interleave a first
composition; a stream with no pointer yet keeps only its
candidates.

Migration 058 reclassifies #324's rows once and acts only on proof, because #324
wrote nothing durable that tells a rollback's revocation from a correction's when
they share a fence and instant. A rollback is recognised when the restore's
publication still has status `rollback` (an ordinary activation never does), an
earlier row of the same season holds a version with the same checksum and cutoff
(its source), and the restore's predecessor was revoked at exactly the restore's
fence and instant. A proven cross-season withdrawal is un-revoked only if its lineage is also
provably current (every game it cites still has that observation as the
canonical ledger's current source, the test a correction applies), because a
later correction could not re-stamp the already revoked row; a withdrawal that is
stale, or whose lineage is pruned or missing, stays revoked. The source is
retired. A restore a later activation already superseded cannot be proven and is
left alone, so a correction's revocation is never cleared; a rerun finds nothing
left to change. From #325 on a restore stamps its source's `retired_by`, so
history needs no inference.

A completed game of a season before the published season reads its focal rows
(`focal_game_rows`) from the latest eligible (unrevoked, unretired)
`player_game_logs` history row for the game's season, through that publication's indexed projection. A later
season than the published one (a rolled-back newer season), a season with no
eligible row, or a retained publication without a projection stays
unavailable. An explicit `NBA_CURRENT_SEASON` pin keeps its precedence, and
scoring evidence still comes from the published season.

### Canonical athlete catalog

`AthleteCatalogService` owns the application tables `athlete_catalog` and
`athlete_catalog_freshness`. An operator invokes
`scripts/refresh_athlete_catalog.py` with one or more explicit `YYYY-YY`
seasons; there is no wall-clock season default and no background timer. The
NBA Stats `player_roster` seam requests `CommonAllPlayers` for each season and
normalizes stable NBA player IDs, official display names, roster status,
season, and team identity. A `(season, player_id)` key lets a later official
display-name update replace that season's label without rewriting prior
history. Active, inactive, and historical rows remain distinguishable.

Each row also carries a nullable `position` (Guard, Wing or Big), the player's
Position for that season. `CommonAllPlayers` has no listed position, so the
roster pull also requests `CommonTeamRoster` for every team (`team_roster`, about
30 calls a season) and joins `POSITION` on player id, in the direct service and
in the residential collector alike. The listed position maps to a group by one
fixed rule (`G` Guard; `G-F`, `F-G`, `F` Wing; `F-C`, `C-F`, `C` Big; anything
else none), and each refresh overwrites it. Target Position Qualifiers read it
(ADR 0005 in the coordination repository).

Provider collection happens before publication. Each requested season's
catalog rows and success metadata are written in one transaction, so an
interrupted publication rolls back to the prior catalog. Failure metadata is
recorded independently afterward; it never clears the last successful
catalog and is not coupled to a future Event Catalog. A multi-season refresh
returns and prints one sanitized success/failure result per season; the
operator command exits nonzero if any season fails while retaining successful
seasons. `get_catalog()` and
`get_freshness()` read the persisted rows, with freshness controlled by
`ATHLETE_CATALOG_FRESHNESS_DAYS` (default seven days). The tracked demo
database is rejected as a migration or catalog target.

### Provider athlete mappings

`AthleteResolver.resolve(provider, evidence, season, event_teams=())` accepts
one typed provider `AthleteEvidence` value, an explicit requested season, and
the teams of the market's game; `resolve_market(market, season)` is the
board-facing spelling that lifts a market's athlete, team, and event-team
evidence, and `for_board(season, identities)` returns the same two calls served
from one read of the catalog and mapping state for a whole board. There is no
other call shape. Resolution first compares the accent/case/punctuation-normalized
official name among active `is_active_for_season` catalog rows. Normalization
strips combining marks and folds the documented non-decomposing Latin letters
(`ø`→`o`, `œ`→`oe`, `æ`→`ae`, `ł`→`l`, `đ`→`d`, `ð`→`d`, `þ`→`th`, `ħ`→`h`,
`ŧ`→`t`, `ı`→`i`) to ASCII. A posted name with no exact row is then read
against one roster: the athlete's team when the provider names it, otherwise
the event's teams (Novig and Polymarket post no athlete team). A roster player
fits when the names agree once a generational suffix is set aside and a listed
nickname is folded (`athlete_resolver.NAME_VARIANTS`): `Robert Williams` for
`Robert Williams III`, `Alexandre Sarr` for `Alex Sarr`. One fit is the
candidate; two or more are ambiguous whatever their status; no team and no
event teams leaves the name unmatched. Nothing else applies aliases or fuzzy
similarity. Exactly one candidate with non-conflicting canonical team evidence
is automatically qualifying; missing team evidence is allowed. Duplicate names,
inactive-only rows, fuzzy matches, and team conflicts remain typed
non-matches. The board resolves one identity's markets together with the
union of their event teams, so the merged observation reads the same roster. `AthleteMappingRepository` persists one current
`provider_athlete_mappings` row per provider identity, an append-only
`athlete_mapping_decisions` audit log, and durable
`athlete_mapping_rejections` suppressions. Provider names, provider team IDs,
canonical team IDs, names, and abbreviations are retained as typed evidence, so
an ID-only team conflict keeps both the provider and the candidate side.

Ambiguous, inactive-only, unmatched, and team-conflict evidence never
establishes a canonical identity — it only ever withdraws or promotes a claim
an earlier decision established — but each is retained as one durable typed observation
in the decision log under an idempotency key, so repeated board reads
add nothing and `scripts/athlete_mappings.py list` can show what an operator
still has to decide. Suppression is per transition, not for the lifetime of an
identity: the key is compared only with the latest decision for that identity,
so an `auto` → `ambiguous` → `auto` sequence records all three, and an
identity that is unmatched, rejected, cleared, and then unmatched again
reappears in the queue. Only a repeated equivalent consecutive observation is
dropped, and the log stays append-only. The canonical athletes such an
observation could not choose between are stored as typed
`athlete_mapping_decision_candidates` rows keyed by decision, not as an opaque
blob, and changed candidate evidence — a different player, name, team ID, team
name, abbreviation, or season-active flag — is a new observation rather than a
suppressed repeat. A `mapping_conflict` decision keeps its candidates the same
way: its canonical side is exactly what is disputed, so the athletes the
conflicting evidence named stay actionable in `history` and in the conflict
review queue instead of being dropped as a decided identity's would be.

Inactive-only, ambiguous, and claim-withdrawing unmatched evidence do change an
existing mapping, because the identity cannot stay comparable while the board
cannot say which canonical athlete it is: the catalog lists its athlete as
inactive for the requested season, it names two equally exact athletes and the
observation chose neither, or it no longer lists the claimed athlete at all.
The row becomes `inactive_only`, `ambiguous`, or `unmatched` and inactive, so
no board comparison can reach it, while keeping the `canonical_player_id` it
was mapped to: the claim is withdrawn, not retracted, and the observation with
its candidates stays in the unresolved queue for the operator. Withdrawal is a
state machine rather than a one-way latch: an already withdrawn row moves to
the state the current evidence names — `auto` → `inactive_only` → `ambiguous`
leaves the row `ambiguous`, the inverse leaves it `inactive_only`, and a
claimed athlete disappearing from the catalog leaves it `unmatched` — because
an operator reads the current row to decide why the identity is out of
comparisons *now*. The canonical claim, the provider evidence that established
it, and the conflict-free columns are preserved through every step, the queue
always shows the latest observation, and repeating the state a row already
holds writes nothing beyond the identity's observation clock. A later
unambiguous observation of the same athlete maps the identity again with no
conflict fields left behind; one naming a *different* athlete under the same
provider ID is still a `mapping_conflict`, because a suspended claim is still a
claim. A `mapping_conflict` row is not withdrawn onto another state: it already
awaits an operator. Catalog inactivity, ambiguity, or absence alone never
withdraws a manual mapping —
an operator's decision is unseated only by the fail-closed conflict detection
below, and approving or overriding the identity resolves the withdrawal and
empties the queue.

Identity is the canonical player ID, not a label. When an established
automatic mapping's canonical player is still active for the season, an
official display-name change on either the catalog or the provider side keeps
that mapping (the canonical facts are re-read from the catalog row); a
relabeled player never becomes unmatched or conflicting on the strength of the
label alone. When no active catalog row matches the incoming label, an
established claim is therefore resolved in one order: an incoming label that
exactly matches a *different* canonical athlete is a `mapping_conflict` naming
that candidate, however inactive it is; a provider name that no longer agrees
with the one observed under this identity is a `mapping_conflict` too, so
retention covers catalog renames only while the provider still reports the
athlete we saw; otherwise the claimed row is looked up by canonical player ID
and either retained (active for the season), withdrawn as `inactive_only`
(listed but inactive), or withdrawn as `unmatched` (no longer listed at all),
whatever the catalog now calls it. A claim withdrawn as `unmatched` records the
athlete that disappeared as the observation's candidate, marked as not active
for the season, so the operator's queue distinguishes a withdrawn claim from an
identity that simply matched nothing. Only an identity with
no claim at all falls back to judging the label alone, and its unmatched
observation names no candidate. A retained identity still
validates team evidence: provider team
evidence that disagrees with the requested season's canonical row is a
`mapping_conflict` that deactivates the mapping, not an automatic one. Team
evidence is always compared with the candidate for the *requested* season
rather than the team an earlier season's mapping recorded, so a player who
legitimately changes teams between seasons keeps an active mapping for the new
season while genuinely inconsistent current evidence still conflicts.
`list` reports the latest decision per provider identity and includes
it only while that decision is still unresolved, so a later automatic, manual,
or rejection decision removes the identity from the queue. A `mapping_conflict`
is neither of those: it is inactive, so it is absent from the active-only
mapping listing, and it is not an unresolved observation state, so it is absent
from that queue — yet it is the one state that always needs an operator. It
therefore has its own review queue (`AthleteMappingRepository.list_conflicts`,
reported as `conflicts`), pairing the current conflicting row with the
`mapping_conflict` decision that recorded it. The row names the provider
identity, its observed evidence, the established or approved canonical side,
and the conflicting candidate; the decision adds the reason and time. The queue
elaborates the conflicting row rather than repeating it as a mapping, and the
default listing stays active-only. `--all` widens the listing to inactive
history without naming a conflicting identity twice: `list_mappings` omits
current `mapping_conflict` rows at every visibility, while every other inactive
row stays visible. Approving or overriding the identity is what empties the
queue. Repository reads and
operator writes (approve, override, reject, and clear) translate
`SQLAlchemyError` to `AthleteMappingPersistenceError` (defined in
`app.services.athlete_mapping_errors`), and the resolver translates the same
failure from a catalog read. That single type is what the DFS Board isolates;
it never catches broad exceptions and still returns usable markets.

An injected DFS board read may transactionally record the first qualifying
automatic decision. The repository is idempotent under repeated and concurrent
reads, never replaces manual approvals or overrides, and isolates persistence
failures from the normalized market result. The board asks the resolver for
its view of one board read (`AthleteResolver.for_board(season, identities)`):
the catalog is read and indexed by normalized name once, the mapping and
rejection state of every named identity is read in one statement each per
provider (`get_mappings`/`get_rejections`), and every market is resolved
from those reads, so the read count no longer grows with the market count.
One board read resolves every
market before it writes anything, because a snapshot is temporally coherent:
markets sharing one `(provider, provider_athlete_id)` are one observation of
one athlete, not a sequence of observations that supersede each other. When
they disagree about the athlete's name, canonical ID, or team evidence — after
the same accent/case/punctuation normalization resolution uses, so equivalent
spellings are not a disagreement — the identity fails closed on the
contradiction itself as one `mapping_conflict` reasoned
`contradictory_provider_evidence`, carrying every athlete the markets named as
a candidate and every typed evidence they named it on. Disagreement is judged
by comparing the observations themselves — every market against every other
market for that identity, fact by fact and at the same team tiers resolution
compares: a market that omits the canonical ID or the team, or names the team
at a weaker tier than another does, describes the same athlete more sparsely
rather than a different one, so only a fact whose value changed contradicts.
Comparing each market against a running merge instead would answer for evidence
no market reported and let a weaker fact overwrite a stronger one, so with
three or more markets the provider's listing order would decide whether a
disagreement stayed visible. Which evidence the conflict is *recorded on*, and
the order of its candidates and retained evidence, come from sorting the
observations rather than from the provider's listing order, and the whole
contradicting set is rechecked against a governing manual decision — one market
reporting exactly the approved athlete cannot answer for a read that also
reports another. Markets that do agree about the athlete are combined into one
durable observation carrying every provider and canonical ID, name, and
abbreviation any of them reported, so the row keeps the whole read rather than
whichever market was written last. That combined evidence is then resolved as a
whole rather than inheriting any one market's own pre-merge result: a market
that reported no name said less than its sibling, it did not object to the
athlete the sibling named, so reusing its `unmatched` result would leave the
identity unmapped while the durable row recorded the name that maps it.
Resolving the merged evidence re-raises every objection the catalog or an
operator genuinely holds against evidence that only grew — a rejection, a
manual decision the merged evidence falls outside of, a team the catalog
contradicts, a conflicting established claim — so where the markets disagree
about whether the identity may be claimed — one reporting no team where another
reports one the catalog contradicts — the objection is what the combined
evidence supports and what stands, and the identity is never claimed and
disputed by one read. The answer depends on the combined evidence alone, so it
is the same in every order the provider could have listed the markets in.
Persisting those markets in turn would instead let their arrival order decide
the identity, because each was judged against what the previous one stored, and
would append one observation per market, so an unchanged repeat kept growing
the audit. Contradicted evidence therefore never enters a canonical comparison
in any market order, and repeated markets, repeated board reads, and a repeat
that lists the same markets in another order all append no further decision and
leave the same durable row. A repeat that would change nothing writes nothing
either: the automatic mapping row is updated only when its state, activity,
conflict columns, or any canonical or provider column it records would change —
each column is compared, not the idempotency fingerprint — so re-reading an
unchanged board issues only the identity lock, the governing re-reads, and the
latest-decision lookup, plus the observation-clock update when the snapshot is
newer. `last_seen_at` is an activity marker accurate to
`MAPPING_LAST_SEEN_TOUCH_INTERVAL` (15 minutes, the interval a user's
`last_login` uses), not a per-read log: it moves with any real change to the
row, and an unchanged observation rewrites it only once the stored value is at
least that old, measured by the repository's persistence clock. Event mappings
follow the same rule with the same interval. Later evidence that disagrees with
an active automatic mapping deactivates it as `mapping_conflict` while keeping
the conflicting evidence in the current row and audit history. Operator
approve/override/reject/clear actions require an identity and reason; approve
and override also accept and retain provider name and team evidence, keeping
the previously observed evidence when none is supplied. Repeating a conflict
read an identity already records changes nothing: the retained conflict
candidate and evidence stay, and no duplicate decision is appended. Automatic
mapping still requires a catalog row that is active for the season, while a
governed approve or override may select an inactive-only row; that choice is
recorded explicitly in the audit as a decision candidate marked not active for
the season. Active rejections suppress future automatic mappings until
explicitly cleared, and a manual decision still wins over any later automatic
read. That precedence protects a governed mapping from automatic *overwrite*,
not from fail-closed conflict detection. When the provider later reports a
clearly different athlete under the same identity — a changed provider name, or
team evidence that contradicts what was approved, such as Nikola/DEN becoming
LeBron/LAL — the resolver reports `mapping_conflict` instead of lending the
operator's decision to an athlete nobody reviewed. Only provider-side facts are
compared, and only when both sides carry one, so an approval recorded without
evidence is never second-guessed and a deliberate override to a differently
named canonical athlete is not a conflict. A promoted manual mapping keeps the
schema's single current state: the row becomes `mapping_conflict` and inactive
(so it is not used in comparisons) while retaining the approved
`canonical_player_id` beside the new conflicting provider evidence, and the
append-only log preserves the original `manual_approved`/`manual_override`
decision with its operator, reason, and approved evidence followed by a
`mapping_conflict` decision reasoned `manual_mapping_conflict`. An operator
resolves it by approving or overriding again, which restores the manual state
and clears the conflict fields. Approve and override with no supplied evidence
fall back to the mapping row's observed evidence, or — for an identity that
only ever produced unresolved observations — to the latest durable decision
read inside the same identity transaction, so a queued observation resolved by
an operator keeps its provider name and team evidence.
Because the resolver reads outside the serialized identity transaction,
its result may already be stale; the current mapping and rejection are re-read
inside that transaction immediately before every automatic, unresolved, or
conflict write, so a manual approve/override or an active rejection recorded in
between wins: a stale unmatched observation cannot requeue a decided identity
and a stale conflict cannot replace a rejection. Whether a stale conflict is
still live is decided by the provider-side evidence alone, compared with the
governing manual decision read inside that transaction. The canonical choice is
not compared: an operator who accepts the provider's observation may still keep
or pick a canonical athlete the automatic side would not have chosen — that
disagreement is the decision — so a stale automatic candidate cannot undo it.
Observation order cannot stand in for the comparison either: a read taken after
a decision may still carry evidence the operator never reviewed. Evidence the
governed decision does contradict is evidence nobody reviewed, and still
promotes a conflict — and a conflict asserts every evidence it contradicts, so
all of it is compared and any single uncovered market unseats the approval.
Ordering fences the other case — a read from *before* the governing decision.
Each `ProviderSnapshot` is temporally coherent, so the board carries its
`retrieved_at` through the resolver onto the typed resolution and into the
`observed_at` column of the decision it appends. That is when the provider was
observed, never when the observation was persisted; the persistence-time
override is named `recorded_at` so the two cannot be confused. Inside the
identity transaction an automatic, unresolved, or conflict write is compared
against the newest governing instant for that identity — an operator
decision's `created_at`, and the identity's observation clock, all UTC. A read
the operator's own mapping already covers runs through that transaction too: it
appends no duplicate audit row and changes no mapping, but the provider did
report the approved identity at that instant, so it raises the clock and a
conflicting read taken earlier is fenced instead of unseating the mapping. That
clock is a durable high-water mark on the identity's lock row, raised inside
the same transaction whenever a read passes the fence. It cannot be derived
from the decision log, because the log suppresses a repeated equivalent
observation on purpose: two identical reads append one row, and a mark taken
from that row would leave a read from between them looking like news. The lock
row is already selected for update by every mutation, so the mark only ever
moves forward and concurrent repeats raise it exactly once.
A strictly earlier read changes nothing, so a slow read
retrieved before a reject/clear cannot deactivate the mapping a newer read
established or queue a conflict between two canonical athletes that were never
claimed at the same time. A read contemporaneous with the governing instant is
not from before it, so replaying one stays idempotent, and a caller that
reports no observation instant is never fenced.
The identity transaction first selects the per-identity lock row for update and
inserts it only when it is missing, so a steady-state read never issues a
failing insert. The lock row stays locked until the transaction ends, so the
observation clock read with it is reused for the fence rather than read again.
A missing row is inserted inside a savepoint that is always left
before a duplicate `IntegrityError` is handled — a concurrent transaction may
create the row between the select and the insert — so PostgreSQL rolls back the
failed savepoint instead of leaving the surrounding transaction aborted;
`tests/integration/test_postgres.py` covers that concurrency path against a
real database when `TEST_DATABASE_URL` is set. The process-local identity lock
is per engine and only orders writers inside one process, so the concurrency
test gives each worker its own engine and repository and releases them from a
barrier — the overlap is resolved by the database, not by a shared lock.
Migration 006 also creates a per-identity lock table — which carries that
identity's observation clock — and database checks for
closed mapping states (`ambiguous`, `auto`, `inactive_only`, `manual_approved`,
`manual_override`, `mapping_conflict`, `rejected`, `unmatched`), the closed
decision-state set, active-state coherence — only `auto`, `manual_approved`, and
`manual_override` may be active, and `ambiguous`, `inactive_only`,
`mapping_conflict`, `rejected`, and `unmatched` may not —
cleared-rejection coherence — an active rejection carries no `cleared_at`,
`cleared_by`, or `clear_reason`, and a cleared one carries all three — and
conflict-column coherence: only a current `mapping_conflict` row may name a
`conflict_canonical_player_id`/`conflict_canonical_name`, so an identity that
is reactivated automatically, remapped by an operator, or rejected keeps no
conflict an operator has already left behind. Those
checks compare booleans with
`true`/`false` rather than `1`/`0`, so they are valid on PostgreSQL as well as
SQLite. Migration 006 remains the single definition of those checks rather than
being followed by a constraint-rebuilding migration, because it is unreleased:
no deployed database carries an earlier version of the mapping schema, so
widening the closed state set (as `unmatched` did) is a change to 006 itself
and `scripts/migrate.py` creates the current checks on any target. The operator
CLI never runs migrations implicitly; run `scripts/migrate.py` explicitly
first.

### Provider event mappings

`EventResolver.resolve(provider, evidence, season)` accepts one typed provider
`EventEvidence` value and an explicit requested season;
`resolve_market(market, season)` is the board-facing spelling, and
`for_board(season, identities)` returns the same two calls served from one
read of the catalog and mapping state for a whole board. Resolution asks
one question — which single scheduled NBA game does this evidence identify? —
and answers it only from canonical home and away teams plus schedule proximity.
Both sides must resolve to a canonical NBA team, from the provider's canonical
team ID or from a tricode or team name that unambiguously names one team in the
season's schedule; a label two canonical teams answer to is not identifying
evidence. The matchup label is retained evidence and is never parsed into
teams, so a provider that reports no team evidence resolves no event rather
than a guessed one. Home and away are compared in the orientation the provider
reported, so a reversed matchup is `unmatched` reasoned `home_away_mismatch`
rather than the same game described another way. The provider's start time must
sit within `EVENT_MAPPING_MATCH_WINDOW_HOURS` (default six) of the scheduled
tip-off, and the boundary is inside the window: exactly six hours matches, one
second more does not. Exactly one candidate is automatically qualifying; two
equally admissible games are `ambiguous` and none is `unmatched`. Provider event
IDs, canonical claims, matchup labels, start times, status labels, and both
sides' team IDs, names, and abbreviations are retained as typed evidence beside
the canonical result, and each candidate records its signed distance from the
provider's start time.

`EventMappingRepository` persists one current `provider_event_mappings` row per
provider identity, an append-only `event_mapping_decisions` audit log, typed
`event_mapping_decision_candidates`, durable `event_mapping_rejections`
suppressions, and a per-identity lock row carrying that identity's observation
clock. Governance is the one established for athletes and behaves identically:
active-mapping precedence, append-only decisions suppressed only for a repeated
*consecutive* observation, per-identity serialization that selects the lock row
for update and inserts a missing one inside a savepoint that is left before a
duplicate `IntegrityError` is handled, no mapping write for an unchanged repeat
with a throttled `last_seen_at`,
`observed_at` fencing of a read taken before the newest governing instant, and
one documented failure type — `EventMappingPersistenceError`, defined in
`app.services.event_mapping_errors` — for every repository read and operator
write plus the resolver's catalog read. That single type is what the DFS Board
isolates; it never catches broad exceptions and still returns usable markets.
The board contradiction machinery is shared where it is genuinely identical:
`_contradicts` and `_contradictory_identities` in `app.services.dfs_board` take
the fact vocabulary and tier chains as parameters, so athletes compare a name,
a canonical ID, and one team while events compare a canonical claim, a start
time, and two independent home/away sides. An event conflict records both
sides of what it disputes: the canonical games the markets named as typed
`event_mapping_decision_candidates`, and every provider evidence the
observation asserted as typed `event_mapping_decision_contradictions`, because
the decision row itself carries only the representative evidence.

The provider's own canonical event claim (`EventEvidence.canonical_id`) decides
whether two markets contradict each other, so it is durable evidence like the
rest: `provider_canonical_event_id` is written onto the mapping row, the
decision row, and each contradiction row, is part of the idempotency
fingerprint, and is operable from the CLI. The repository is composed with the
same configured `EVENT_MAPPING_MATCH_WINDOW_HOURS` the resolver uses, and every
in-lock recheck of a governed decision compares start times with it; re-reading
settings inside the transaction would let a configuration change land
mid-decision, and falling back to the reviewed default would accept evidence a
narrower configuration has already called a different fixture.

Two rules are specific to events. A durable mapping is created only when a
stable upstream event identity exists: a market with teams and a start time but
no provider event ID resolves to a canonical game for the current board — the
resolution reports it and `BoardEventMappingOutcome.canonical_event_id` answers
with it — while `EventResolution.is_durable` is false, so no mapping row, audit
row, rejection, or lock row is keyed on a fabricated identity and the next read
reevaluates the evidence from scratch. And a replaced NBA game ID never inherits
a mapping. When the season's schedule no longer lists the game a claim names,
the identity becomes `replacement_pending` and inactive while keeping the game
it was mapped to, whether the new evidence points at exactly one replacement
(`replacement_event_identity`), at several (`ambiguous_replacement_event`), or at
none (`replaced_event_absent`). The queue names the withdrawn claim as a
candidate marked no longer scheduled beside every nearby replacement, and only
an operator approve or override resolves it.

`ambiguous`, `unmatched`, and `replacement_pending` withdraw a claim from board
comparisons without retracting it: the row keeps its `canonical_event_id`,
becomes inactive, and records why the identity is out of comparisons now, so a
later unambiguous observation maps it again with no conflict left behind.
Evidence that resolves to a *different* scheduled game under an established
claim is a `mapping_conflict` that deactivates the mapping and stops its use
pending review, as is provider evidence that contradicts a governed manual
decision — a changed home or away team at the strongest tier both sides carry,
a changed provider canonical event claim, or a start time no longer within the
reviewed window of the approved one. Each of those is compared only when both
the mapping and the new evidence assert it, so a claim, team identity, or start
time one side simply omits is sparse evidence rather than a contradiction and
stays compatible. A reschedule inside the window is the same game and not a
conflict. Operator precedence protects a governed mapping from automatic
*overwrite*, not from fail-closed conflict detection, and approving or
overriding again restores the manual state and clears the conflict column.
Missing or older-than-allowed Event Catalog data yields
`event_catalog_unavailable`: the normalized markets stay visible on the board
with no event comparison identity, and nothing is recorded, because there is
nothing to compare against yet. Freshness gates a governed identity too — an
active `manual_approved` or `manual_override` is withheld and left untouched
while the catalog is unusable, rather than lending an operator's decision to
evidence no schedule can place.

`DFSBoardService` receives the resolver and repository by injection and reports
`board.event_mapping_outcomes`. The board asks the resolver for its view of
one board read (`EventResolver.for_board(season, identities)`): the catalog,
its freshness, and the mapping and rejection state of every named identity
(`get_mappings`/`get_rejections`, one statement each per provider) are read
once and every market is resolved from those reads, so resolution stays a
pure function of the same catalog and mapping state while the read count no
longer grows with the market count. One board read resolves every market before it
writes anything: markets sharing one `(provider, provider_event_id)` are one
observation of one fixture, so compatible markets are combined into a single
durable observation carrying every fact any of them reported and resolved as a
whole, while markets that disagree about the fixture fail closed as one
`mapping_conflict` reasoned `contradictory_provider_evidence`. Repeated reads,
repeated markets, and a reordered repeat of one snapshot all leave the same
durable row and append no further decision. Both the merge and the conflict
order the observations by every field of the evidence they carry, not only by
the facts that identify the fixture, so markets that agree about the game while
spelling its label, status, end time, or update instant differently still yield
one combined observation that does not depend on the provider's listing order.
Catalog freshness gates the board read as it gates a single resolution: when the
season's catalog is missing or over-age, the whole group stays
`event_catalog_unavailable` with no canonical identity — neither merged nor
promoted to a conflict — so a disagreement between markets queues nothing
against an operator's standing decision, the mapping row and its history are
untouched, and every normalized market stays on the board. The disagreement is
withheld rather than resolved away, and fails closed as a conflict again on the
next read with a usable catalog.

### Comparison Groups

`ComparisonBoardService.get_comparisons(query, context, filters=...)` is the
seam above the collector. It turns one board read into deterministic Comparison
Groups, explicit Comparison Availability, and visible unresolved evidence. The
immutable value types live in `app.domain.comparisons`, which imports no
service and states no opinion.

A Comparison Group requires the same Canonical Event, Canonical Athlete,
Canonical Statistic, and scoring period; those four facts are its key. The
canonical athlete and event come only from the governed mapping outcomes the
collector reports, so a suppressed, disputed, or withdrawn identity never
reaches a group. Legitimate multiple thresholds, variants, statuses, and
same-provider markets stay distinct members of one group, and an available and
a suspended offering of the same line are two offerings rather than one market
contradicting itself. Identity is decided once, over whole normalized markets,
before any market is reduced to a member, so two distinct offerings can never
merge because the few facts a member happens to state agree. Repeated source
identities are already collapsed inside `ProviderSnapshot` and the shared
adapter collector, where a repeat that changed what the market says is
malformed rather than a second market; the board applies the same rule to the
references it derives, so a repeated reference collapses only when every
normalized fact and its observation agree.

All three seams read a repeat through one authority, `app.domain.market_content`,
which imports no provider or service module and so cannot drift from either
side. It separates what a market *says* — exact numbers whatever scale they
were written at, selections in an order derived from their own content — from
the audit spellings a board retains beyond that. A provider that relists one
market with its selections the other way round, or rewrites `25.5` as `25.50`,
has therefore restated one offering at every seam, and the repeat that survives
is the least by complete retained evidence rather than the first to arrive. A
repeat that changes a stated fact — another threshold, status, variant, or
selection — remains `conflicting_source_identity` at the provider boundary and
`conflicting_market_identity` on the board. The comparability the catalog
resolved the statistic to is one of those stated facts, because it decides
whether a resolved market may enter a group at all: two readings of one
identity that agree on everything else but disagree there are a content
conflict at every seam, never one offering restated.

A repeat that disagrees is evidence, not a duplicate to discard. Every distinct
contradicting observation of one reference is retained as its own
`BoardMarket`, ordered by its own complete normalized content and observation
rather than by arrival, and each states `conflict_ordinal` and `conflict_count`
so an audit reads exactly what contradicted what. All of them are excluded as
`conflicting_market_identity` and none enters a group; the reference itself is
reported once in `unresolved`, while `market_count` counts every retained
observation. `ComparisonBoard.conflicting_markets` lists them, and
`markets_by_reference` — which can hold only one market per reference — keeps
the first in board order. The whole result is independent of the order the
providers, snapshots, and markets were read in.

The board keeps every normalized market it read, not only the facts a
comparison needs. `ComparisonBoard.markets` holds one `BoardMarket` per
retained market: typed athlete, event, team, league, competition, sport,
appearance, and statistic evidence, the catalog's statistic resolution, the
exact threshold, the status, variant, and scoring period with the provider's
own original labels, every selection with its stable reference, modifiers, and
prices, and the snapshot observation it came from — provider, snapshot status,
retrieval instant, exact decimal age, and freshness. Exactly one of
`comparison_reference` and `exclusion` is set on each, so `markets_for(...)`
reads a group's evidence and `markets_by_reference` reads the whole market
behind any member or unresolved entry. Unresolved, stale, unmapped, and
catalog-blocked markets are therefore auditable in full rather than named by an
opaque reference.

Every market the read retains but cannot compare stays visible as an
`UnresolvedMarket` with one closed `ComparisonExclusion` reason and the
governed state as its detail: ambiguous, unmatched, mapping-conflict,
stale-catalog, and unmapped-statistic markets are all reported rather than
dropped, and none of them enters a group. The checks run in a fixed order —
conflicting identity, future observation, availability, freshness, statistic,
athlete, event, threshold — so a market that fails several always reports the
same reason.

Comparison Availability is decided before any group is built. A missing or
over-age Athlete or Event Catalog makes the whole board unavailable, and each
`CatalogAvailability` carries the catalog's identity (name and season), its
last successful refresh, its exact decimal age, and the configured maximum age.
Both catalogs report that maximum as `max_age_seconds`: the exact seconds of the
very `timedelta` they gated on, counted from its whole microseconds. A TTL
rewritten as floating-point hours is not that duration — a third of an hour
gates at exactly 1200 seconds and was reported as 1199.99999999999988 — so an
age and the ceiling it was compared against can no longer disagree at the
boundary.
The normalized markets are retained throughout; only their comparability is
withheld until a refresh.

One timezone-aware observation timestamp, read from
`ComparisonBoardService.clock` after the collector returns, is the instant the
whole board is measured against: it is the board's `generated_at`, it ages
every provider snapshot and retained market, and it is passed as `now=` to both
canonical catalogs, so a reported age and the availability derived from it can
never disagree at a TTL boundary and a slow collection can never report a
market as fresher than the board that states it.

Freshness uses the reviewed provider cache windows, read through the one shared
predicate in `app.domain.freshness` and compared as exact decimals, so the cache
and the board can never classify one observation two ways. A snapshot inside its
provider's fresh window is contemporaneous; one past it enters comparisons only
while it is inside the permitted stale window and says so; beyond that window
its markets stay visible as `stale_snapshot`. A snapshot the provider timestamped after the board
observed it cannot be aged, so it fails closed: no negative age is ever
reported, the observation carries no freshness, and its markets stay visible as
`future_snapshot`. A group whose members are not contemporaneous — different
retrieval instants, or a mix of fresh and stale observations — is an explicit
Mixed-Freshness Comparison.

A summary states only exact decimal minimum, maximum, and Threshold Spread,
the provider and market counts, the freshness, and the sorted market
references. Thresholds are `Decimal` throughout, so a serialized value is the
provider's own exact number. The Threshold Spread is the exact difference of
the stated minimum and maximum, and a summary validates its spread against
that same exact difference, so neither a stored nor an accepted spread can be
a rounded one. That difference inherits nothing from the ambient decimal
context: it is computed by a fresh `decimal.Context` that states its own
precision, exponent range, rounding, capitals, clamping, and a trap for every
signal, using that context's own method rather than an operator, so no
thread-local precision, clamp, or trap can change or refuse it. Its precision
is `MAX_EXACT_DIFFERENCE_SPAN`, the widest exact difference the normalized
numeric domain admits, so every threshold the provider contract accepted
subtracts exactly.

A summary is derived evidence, never independent evidence. A `ComparisonGroup`
validates its summary against `ComparisonSummary.of(members)` after ordering its
members, so it can carry only the derivation its own members produce: a false
provider count, market count, minimum, maximum, spread, freshness, or market
reference list is refused where the group is built rather than published beside
the markets that contradict it. The comparison is at the scale a threshold is
written in, not merely at the value it compares equal to, because a board
publishes `Decimal("25.50")` and `Decimal("25.5")` as different strings even
though Python compares them equal. The rule is independent of member order,
since nothing the derivation states depends on which member sorts first.

How old an observation or a catalog is inherits nothing either. `exact_seconds`
counts a duration in whole microseconds and writes the result straight from
those digits, so no decimal operation and therefore no ambient precision takes
part; `exact_scaled_seconds` converts a configured window stated in hours,
days, or seconds through the same fully stated context, after the configured
quantity enters the normalized numeric domain. A caller's narrow precision or
trapping context can no longer age one snapshot two ways, or refuse to age it
at all. No probability, expected value, recommendation,
average, preferred market, entry payout, or cross-provider fantasy assumption
is produced anywhere in this seam.

Market, selection, and comparison references are versioned and deterministic
(`mkt_2_…`, `sel_2_…`, `cmp_2_…`). Each is a digest over a canonical injective
encoding: every value is tagged by type and framed by its byte length, and
every sequence carries its element count, so a field containing a separator can
never be read as two fields and two distinct structures can never encode alike.
Decimals take part in one canonical form read straight off the value's own
digits, so `25.5` and `25.50` are the same number and the same reference. That
form performs no arithmetic and no normalization, because both round under the
ambient decimal context: a value carrying more digits than the context permits
keeps every one of them, and a reference never depends on the context a caller
happened to be inside.

A market reference is defined by the provider's own market ID, or — when the
provider publishes none — by every fact it did report: the athlete evidence,
the complete event evidence including provider and canonical IDs, team IDs,
names and abbreviations, start, end, and update times, label and status, the
statistic evidence, the exact threshold, the market status, variant, scoring
period, source labels, times, appearance, and the offered selections with their
modifiers and prices. A market ID is the market's own source identity, so a
market that is suspended and available again keeps that reference; for a market
with no ID, status is the only fact separating an offering the provider is
taking from an identically named suspended one, so it takes part. A threshold's
written spelling never does: `original_value` is retained on the board for
audit, but `25.50` and `25.5` are one line and one identity. Selections take
part in an order derived from their own complete retained content — their
normalized facts first, then the audit spellings kept beyond them — so the
order a provider happened to list two equivalent selections in changes neither
the market reference nor the selections the board returns, even when the only
thing separating them is the scale one exact price was written at, and two
selections differing in any retained fact stay two selections. The spelling
tiebreak applies only inside a semantic tie, so a reference stays
scale-independent. A selection reference is
defined by
its market reference and every fact that defines the offering — identity,
labels, direction, status, modifiers, and prices — so two distinctly priced or
distinctly modified selections are never one reference. A comparison reference
is defined by its canonical identity alone. Each is stable exactly while its
defining identity is unchanged; the version is bumped whenever those facts
change.

Each `ProviderReport` states one provider's whole contribution and the
provenance a reader needs to judge it: the retrieval status and its bounded
reason, the observation's retrieval instant, exact decimal age, freshness, and
snapshot status, the market count, and the closed coverage and skip codes. Its
`BoardCoverage` carries the collector's own fetched, eligible, normalized, and
skipped counts, the pagination and fanout completion evidence, the expected
total, and whether the coverage is complete — counts only, never a rate or an
inference. Its `BoardCacheState` carries the cache status the observation was
served from, the cached retrieval instant, its exact decimal age, and, when a
stale observation was served because a refresh failed, that failure's bounded
reason and instant. Every one of those reasons is the collector's own
classification, so no provider exception text, credential, or upstream detail
reaches a reader through a report.

Ordering is a property of the observations, never of completion order:
provider reports and warnings sort by provider and code, groups by their key,
members by provider, threshold, variant, status, and reference, unresolved
markets by reason, provider, and reference, retained markets by provider,
reference, and contradiction ordinal, and selection references
lexicographically.

Filters are central and exact: enabled providers, Canonical Athlete IDs,
Canonical Event IDs, Canonical Statistic IDs, and Market Status. A provider
filter is answered before retrieval, so an excluded provider is never called
and is reported as disabled for that board. There is deliberately no fuzzy or
partial name filter. The post-filter market ceiling is
`DFS_COMPARISON_MAX_MARKETS` (default 10000); a larger read raises
`ComparisonBoardTooLargeError` (`board_too_large`) carrying the observed count
and the supported narrowing filters, and nothing is ever truncated. The refusal
also retains the completed read's `BoardReadEvidence` — provider reports,
disabled providers, comparison availability, and the group, market, and
unresolved counts — which is observed rather than published, so telemetry
describes the read that actually happened while the caller's details stay as
bounded as before.

Readability outranks the ceiling, and only the ceiling. When a read *is* over
the ceiling, whether any provider could be read from decides which refusal it
is: an unreadable over-ceiling read states nothing at any size, so refusing it
as too large would tell a caller to narrow filters that cannot make an outage
readable. That read alone builds no board. It raises its own result variant,
`UnreadableComparisonBoardError`, carrying only that read's `BoardReadEvidence`
— comparison availability, provider reports, disabled providers, and the
observed group, market, and unresolved counts — and no serializable board. The
response seam catches it, contributes the evidence to the request's
observation, and reports it as the same sanitized 503 a readable outage is; the
evidence itself is never published, and the serializer refuses anything that is
not a `ComparisonBoard`. Nothing publishable is dropped, because every
observation on such a read is beyond its provider's permitted maximum age or
ahead of the board's own clock and so entered no group.

An unreadable read *under* the ceiling is not refused in the domain at all. It
returns an ordinary `ComparisonBoard` that retains every market it observed —
each one unresolved as `stale_snapshot` or `future_snapshot`, with no group and
no readable provider report — so the whole read stays auditable as a board. The
publication seam is what answers it: `has_readable_provider` over that board's
own provider reports turns it into the same sanitized 503, from the same
evidence, one layer later.

The variant exists so that no board can state a count its own collections
contradict. A `ComparisonBoard` retains exactly what it counted — `market_count`
equals its retained markets, `unresolved_count` its retained unresolved markets,
each an exact non-negative integer rather than anything Python merely compares
equal to one, and `is_empty` is read from groups, unresolved markets, and
retained markets together — so an over-ceiling outage, which has counts but
retains nothing, cannot be expressed as a board at all.
`UnreadableComparisonBoardError` is a `ProviderUnavailableError` rather than a
sibling of `ComparisonBoardTooLargeError`, so should it ever escape the response
seam the central handler already answers it as the safe 503 an outage is, with
no evidence in its public details and no 400 telling a caller to narrow filters.

Agreeing counts are not yet a coherent board, so a `ComparisonBoard` also
validates that its three collections are one partition of the evidence it
retained. Every market reference a group's members cite, and every reference
stated as unresolved, is backed by a retained `BoardMarket` on the same board;
each reference lands on exactly one side, entering at most one comparison and
being stated unresolved at most once; and every retained market names where it
went — a compared one names the comparison whose members cite it, an excluded
one names a reference the board reports as unresolved. Backing is not one market
per reference: contradicting observations of one source identity are all
retained, so one unresolved reference may stand on several retained
observations. An empty board satisfies this trivially, and it is why
`group_count + unresolved_count` can never exceed `market_count`.

A reference is not evidence either. Every published projection must be
factually derived from the retained observation it cites, so the board also
validates what each one *says*. A `ComparisonMember` is published only where a
retained, compared `BoardMarket` of that reference, assigned to that same
comparison, projects to exactly it — same provider, same threshold at the same
written scale and unit, same status, variant, retrieval instant, freshness, and
selection references, every field of the value taking part. An
`UnresolvedMarket` is published only where the *complete* same-reference
excluded cluster states one exclusion and the entry states that one, so a
single observation's reason, detail, and provider project exactly, and a
contradiction is described by the whole cluster rather than by whichever
observation happens to be first.

Both projections are derived by one domain authority,
`comparison_member_of` and `unresolved_market_of` in `app.domain.comparisons`.
The assembly builds each published value with it and the board invariant
re-derives one with it, from the retained market alone, so the seam that states
a fact and the seam that judges it cannot drift; neither reads a provider,
catalog, or service module, so the shared authority creates no cycle.

Contradiction evidence is checked for completeness before either projection is
read, because a partial contradiction would let a reader conclude the missing
observation agreed. Every retained observation of one contradicted reference
states the same `conflict_count`, there are exactly that many of them, their
ordinals are exactly `range(count)` with none missing or repeated, and none of
them may stay unmarked; each is excluded as `conflicting_market_identity`, so
the one unresolved entry the cluster produces states that reason and the
cluster's own detail. Conversely, two retained observations of one reference
that state no contradiction are refused: a reference is either one observation
or a complete contradiction.

The exclusion and the evidence for it are required of each other in both
directions. A `BoardMarket` that states `conflict_ordinal` and `conflict_count`
is excluded as `conflicting_market_identity`, and a market excluded as
`conflicting_market_identity` states them, so the reason can never be published
for a lone observation with nothing to disagree with.

Structure is not disagreement. A structurally complete cluster whose retained
observations state the same evidence is a repeat that failed to collapse, so
the board requires the cluster's `count` observations to state `count` distinct
facts. Distinctness is read in exactly the semantics the retention seam
collapses repeats by, and by the same authorities: `market_content_key` from
`app.domain.market_content`, which a `BoardMarket` answers by the same
attribute names a normalized market does, paired with `observation_evidence_key`
over the snapshot observation it was read in. There is no second list of what
counts as a difference, so a fact proves a disagreement here exactly when it
proves one upstream. A differing market ID, threshold value or unit, status,
variant, name, team, event, statistic, resolved comparability, direction, exact
price, or modifier is a contradiction; a differing retrieval instant, snapshot
status, age, or freshness is one too, because the observation is part of what
the retention seam keeps apart.

Audit content proves nothing here. The scale an exact decimal was written at,
the provider's own `original_value` text, and the order equivalent selections
were listed in are all retained, published exactly, and still order the
evidence — but `Decimal("25.50")` and `Decimal("25.5")` are one line, so a
cluster separated only by them is a repeat the board refuses rather than a
disagreement it invents. An exact semantic repeat has already collapsed at the
retention seam, so a cluster the board assembles always satisfies this. Where an
observation sits in the cluster takes no part either: an ordinal is a
statement about the cluster, never evidence the cluster is one.

`BoardReadEvidence` carries counts without the collections behind them, so it
enforces that same relation directly: a read cannot have established more
comparisons and unresolved markets together than the observations it made. The
count-only evidence a refusal carries satisfies it — an unreadable read states
no group and one unresolved reference per observation, and an over-ceiling
readable read states groups and unresolved references drawn from disjoint
subsets of what it observed.

Both seams judge readability through one domain authority,
`ProviderReport.is_readable` and `has_readable_provider`, so the seam that
refuses an over-ceiling read and the seam that reports an under-ceiling outage
cannot disagree about what readable means.

### Published DFS Board

```text
GET /api/dfs/board
  → require_auth (Firebase bearer token)
  → PendingBoardObservation opens                     ← the observation starts here
  → DFSBoardResponseService.respond_to_query(request.args, observation=...)
      → publication gate (feature flag + provider registry)
      → parse_board_request(...) → NBAMarketQuery + ComparisonFilters
      → ComparisonBoardService.get_comparisons(...)   → BoardReadEvidence observed
      → HTTP outcome, version 1 payload, weak ETag
  → private, revalidatable JSON (200), or 304 / 400 / 404 / 503 / 500
  → blueprint after_request: private caching and security headers, every status
                             and the one event, finalized from that status
```

The route in `app.routes.dfs_routes` decides nothing. It authenticates and
formats; `app.services.dfs_board_response` decides whether the board is
published, what the query string means, whether the board is usable, what the
payload is, what the entity tag is, and whether the caller already holds it.
Both the route module and the response service create no provider, Redis, or
database client: the application factory composes `dfs_board_response_service`
from the comparison board alone, which itself wraps the already-composed
collector.

The order of the first two steps is a contract, not an implementation detail.
Publication is settled before a parameter is read, so an authenticated request
to an unpublished board is 404 whatever its query says, and reaches no parser,
provider, database, or cache. Authentication remains above the service, so an
unauthenticated request is 401 and is recorded as no board request at all.

**Publication.** The board is published only when `DFS_BOARD_ENABLED=true`
*and* `DFS_ENABLED_PROVIDERS` names at least one provider. Both are off by
default in every environment, so development and tests opt in explicitly.
Enabling the flag without a registry fails startup with `ConfigurationError`
rather than exposing a route that can never call a provider. Production always
requires `DFS_ENABLED_PROVIDERS` to be present; an explicit empty value is the
supported all-disabled state, while omission is invalid. An unpublished board
answers an authenticated request with 404
`dfs_board_disabled` and calls no provider.

**Outcomes.** A read is 200 when at least one provider produced a *readable*
snapshot — complete, partial, permitted-stale, or empty-complete. An empty
complete snapshot is a valid empty board, not an outage. Readability is judged
from the provider report's own typed evidence, the derived `MarketFreshness`
and the future-observation flag, never from exclusion text: a retrieval that
succeeded but is past its stale-if-error ceiling, or timestamped ahead of the
board's clock, carries no freshness, enters no comparison, and leaves every one
of its markets unresolved. A board of only those states nothing, so it is the
503 it is rather than an empty 200. The ceiling is inclusive, so a snapshot
exactly at it is still readable — and being readable, such a read is subject to
the market ceiling again, so an over-large board built from it is the 400 it
was before. The 503 carries the same bounded Provider
Outcome vocabulary the board reports on success — provider name, status, stable
failure reason, freshness, future-observation flag, coverage warning codes, and
cache state. No upstream text, URL, payload, or credential can reach a caller
through it.

**Filters.** Every supplied filter is read as a narrowing the caller meant. An
empty value or an empty comma-separated member — `providers=`, `providers=,`,
`providers=dabble,`, a blank canonical identity, `season=` — is
`400 invalid_input`, never a silent widening to the unfiltered board or the
default season, and it reaches no provider. A repeated identity is accepted and
collapsed. Omitting a parameter is the only way to accept a default.

**Conditional requests.** The response carries a weak `ETag` computed over the
board's stated facts with the instant of observation and every age derived from
it excluded, so an unchanged board revalidates as 304 instead of resending a
board that differs only in how old it says it is. The tag identifies a board, so
it is set on 200 and 304 only and never on a failure.

`Cache-Control: private, no-cache, max-age=0, must-revalidate`,
`Vary: Authorization`, `X-Content-Type-Options: nosniff`, and `X-Request-ID` are
stated once, by a blueprint `after_request` scoped to this route, so every
status carries them — including the 401, the parser's 400, the gate's 404, the
503, and a centrally handled 500, each produced by a different layer. `Vary` is
added rather than assigned, so a CORS `Origin` survives beside it. No other
blueprint's caching is affected.

**Observability.** Exactly one `BoardRequestEvent` per authenticated request,
and its lifecycle is deliberately split across the two layers that each know
half of it.

A `PendingBoardObservation` opens in the route *before* the dependency graph is
read, before the publication gate, and before a parameter is parsed, so a
request that fails before it reaches a board is still one request that
happened. It is passed into the response service rather than reached for
through a Flask global, so the service stays free of request state. The service
contributes only what it knows: the typed `BoardReadEvidence` a completed read
established, and the typed failure it raised.

The event is finalized once, by the blueprint `after_request`, from the status
of the response the caller actually received. That is the only place the status
is settled — a dependency that never resolved, a serialization that raised
after the board was assembled, and a centrally handled `AppError` all decide it
after the service has stopped speaking — so the event and the response can
never describe two different requests. `after_request` runs for every status,
including a centrally handled 500, so a served board that failed to render is
recorded as the `error` it was rather than the `served` it intended. Finalizing
again does nothing: one request is one event.

Because a refusal after retrieval has already learned everything a served board
would have shown, `ComparisonBoardTooLargeError` carries that read's
`BoardReadEvidence`, and the observation absorbs it. A board refused at the
ceiling therefore reports its real observed market count, provider statuses,
failure reasons, freshness, cache states, disabled providers, and comparison
availability — the same facts its public `observed_market_count` already
states — instead of an empty read that looks like it never happened.

The event records latency, the HTTP outcome and status, comparison
availability, provider status and failure-reason counts, freshness and
cache-state counts, and group/market/unresolved/disabled counts. Outcome and
status are one closed pairing (`served`/200, `not_modified`/304, `invalid`/400,
`too_large`/400, `disabled`/404, `error`/500, `unavailable`/503) enforced where
the event is built, alongside the finite non-negative duration and boolean-free
counts. Two outcomes share the 400, so the refusal the service raised chooses
between them and every other status names its outcome alone; a status the
vocabulary cannot state is a defect, logged and counted as `error`. Every label
comes from a closed vocabulary in `app.utils.telemetry`; no athlete, event,
market, selection, or provider-source ID and no upstream text can become a
metric dimension. An unauthenticated request opens no observation and records
nothing: telemetry begins where the caller's identity does. Operators read the
most recent 50 as `recent_board_request_events` on `GET /api/data/telemetry`.
The collector's own `BoardTelemetryEvent` remains the record of one retrieval.

**Operations.** Catalog freshness gates comparisons but never retrieval, so a
stale catalog yields a 200 board with `comparison_availability.available:
false` and the catalog identity and age that explain it. Athlete and event
catalogs are refreshed by deployment-owned scheduling with
`scripts/refresh_athlete_catalog.py` and `scripts/refresh_event_catalog.py`
(daily is the reviewed cadence; API workers run no scheduler). Redis fails open:
with `ENABLE_CACHE=false` or an unreachable Redis, snapshots are retrieved
directly and each provider report states its `cache` state. Ambiguous
identities are governed offline with `scripts/athlete_mappings.py` and
`scripts/event_mappings.py`; version 1 exposes no mapping mutation route.
Version 1 reports facts only — minimum, maximum, Threshold Spread, counts,
freshness, and references — and never a probability, expected value,
recommendation, or entry payout.

PBP Stats:

```text
GET /api/health/pbp-stats or PUT /api/data/*_PBP
  → injected PBPStatsProvider
  → shared requests.Session with PBP-specific connect/read timeouts and retries
  → validate multi_row_table_data and normalize to a dataframe
  → ProviderUnavailableError on timeout, unavailable, or malformed responses
```

`DataService` and `ProviderHealthService` receive the same app-owned provider
instances from `ApplicationDependencies`; they do not create duplicate
providers or perform provider calls in route modules.

### Sportsbook player-prop odds (#377)

The odds beat serves one Odds API region, chosen by `ODDS_API_REGIONS`:
`us` is the production feed since 2026-10-19: the sportsbook `book_lines` feed
described here, because `us_dfs` returns a placeholder -137 price on every DFS
leg; the production `odds-collector` runs `ODDS_API_REGIONS=us` and the web
service has `ODDS_API_ENABLED=true` to serve the stored `book_lines`.
`us_dfs` stays the code default and feeds PrizePicks lines into the DFS
projection archive (next section, crf04/statsplus#215). Never both: a request
costs unique markets x regions.

Sportsbook Over/Under prices come from The Odds API v4 and, for eight books,
BestBook (see **BestBook** below), and are a separate store
from the DFS Projection archive and registry (crf04/statsplus#185 section 6):
two-sided prices are native columns, the book is a column rather than a
provider, and nothing here feeds DFS `provenance`, the Targets pool, or the DFS
board. The code is `app/providers/odds_api.py` (the only module that builds an
Odds API URL; parses the eight standard prop markets; the allowlist of
regulated US books), `app/services/odds_identity.py` (event and player resolution),
`app/services/odds_schedule.py` (pure cadence and credit-guard policy),
`app/services/odds_collection.py` (the coordinator),
`app/services/sportsbook_quotes.py` (store and the `book_lines` reader), and
`app/models/sportsbook_odds.py` (migration 063, reversible by
`downgrade_sportsbook_odds`).

```text
beat (every 5 min, its own Railway cron service: scripts/collect_odds.py)
  → lease row "odds" in projection_collection_leases (own fence)
  → BestBook first, when BESTBOOK_API_KEY is set (crf04/statsplus#530):
    GET /v1/events?league=nba → EventResolver (provider "bestbook", tricodes)
    → for each game in its night, day, final or closing window:
      GET /v1/events/{id}/lines
    → main lines → roster-scoped AthleteResolver (provider "bestbook")
    → one transaction: odds_api_polls (cost NULL; is_closing in the closing
      window) + sportsbook_prop_quotes + sportsbook_prop_latest for its eight
      books only, refused once the game's closing poll exists
    → row "bestbook" of odds_api_quota_state: last live success, failures
    → line_source(): "bestbook" while that success is at most 15 min old
  → GET /events for the next 36h (free) → EventResolver → canonical game
  → plan_cycle: tier + due calls from poll history and odds_api_quota_state
  → GET /events/{id}/odds (5 credits when props exist; empty responses are free;
    every poll is skipped while BestBook is healthy, and a closing poll once
    either source took the game's)
  → roster-scoped AthleteResolver (provider "oddsapi", ids "name:<folded>")
  → one transaction: odds_api_polls + sportsbook_prop_quotes (history, only on
    change, plus every closing snapshot) + sportsbook_prop_latest
  → then, whatever the beat's outcome (an exception included), each in its own
    guard (thread start included) and each abandoned after SIDE_STEP_SECONDS
    (30 s) on a daemon thread, whose database work then ends within 5 s:
    ESPN game lines (crf04/statsplus#493), then NBA.com daily lineups
    (crf04/statsplus#492). One failing or hanging never skips the other or
    changes the exit code; together they add at most about a minute to a run.
Matchup read (only when ODDS_API_ENABLED): MatchupService._book_lines →
  SportsbookQuoteReader (savepoint)
Board read (only when ODDS_API_ENABLED): SlateBoardService →
  SportsbookQuoteReader.latest_quotes (every slate game, one statement)
Game-log read (2026-27 on, whatever ODDS_API_ENABLED says):
  GameService._closing_lines_for → ClosingLineReader.markets_for_player
  → sportsbook_prop_quotes rows with is_closing (see "Closing lines on Game Logs")
```

Closing quotes are kept for good (crf04/statsplus#429): `SportsbookQuoteStore`
only ever inserts `sportsbook_prop_quotes` rows (it updates and deletes only
`sportsbook_prop_latest`), and no retention job touches the table.
`tests/services/test_closing_quotes_kept.py` pins both: later polls leave a
closing row exactly as written, and a new module that names the table fails the
test until it is checked against this rule.

Schedule (crf04/statsplus#430): one table of windows in
`app/services/odds_schedule.py`, located from each game's tip; the night and
pause bounds and the day window's start are New York time (DST included). An
empty response costs nothing.

| Window | Span | `normal` | `degraded` |
| --- | --- | --- | --- |
| `night` | 22:00 ET the day before tip day to 02:00 ET | hourly until one populated response, then none | same |
| (pause) | 02:00 to 10:00 ET on tip day | none | none |
| `day` | 10:00 ET to tip-3 hours | hourly | none |
| `final` | tip-3 hours to tip-10 minutes | every 30 minutes | every 30 minutes |
| `closing` | tip-10 to tip-5 minutes | every beat until one populated snapshot | same |

While BestBook is healthy (below), every row is planned but not called;
BestBook polls those windows every beat instead (crf04/statsplus#533).

A later window takes precedence and cuts an earlier one short, so a noon tip
polls every 30 minutes from 9:00 ET and has no `day` window. The night pull
catches the opening lines books post the evening before. A missed closing fetch
is not made up, and the last quote stands unmarked. No call is made at or after
tip; a response that crosses tip is paid for but discarded. The beat re-checks
each call's window with the same function at dispatch, so a call that drifts
out of its window is skipped. A postponement (a changed `commence_time`)
reopens polling and a new closing snapshot. The budget guard re-evaluates
hourly and moves one tier per evaluation (a halted collector re-reads the quota
every beat, and free discovery's quota headers feed the guard before any paid
call, so a monthly reset reopens it): `normal` and `degraded` as above,
`closing` (closing snapshots only, which may spend the 1,000-credit reserve),
`halted`. Other polls never touch the reserve and no call may leave fewer than
1 credit, so `x-requests-remaining` never reaches 0 because of this job. A
401/422 halts for six hours; 429, 5xx and transport failures back off
exponentially (1 to 30 minutes). Tier changes and quota below 25% and 10% of
the plan log a structured line and mirror to Sentry.

**BestBook (crf04/statsplus#530, #533).** BestBook (`https://api.bestbook.app`,
a flat monthly plan, 300 requests in a burst refilling at 5 per second) is the
source of DraftKings, FanDuel, BetMGM, BetRivers, Fanatics, Hard Rock,
Pinnacle and ProphetX lines, and of every game's closing snapshot, while it is
healthy. `app/providers/bestbook.py` holds one registry, `BOOKS`, from each
BestBook book id to its stored key and its main-line rule (`dk`→`draftkings`,
`fd`→`fanduel`, `mgm`→`betmgm`, `brs`→`betrivers`, `fan`→`fanatics`,
`hr`→`hardrockbet`, `pin`→`pinnacle`, `px`→`prophetx`), and returns the Odds
API parser's `ParsedEventOdds`, so the store, closing lines and readers are
shared. BestBook lists every alternate line as its own line priced on one
side. A sportsbook's rule (`single_two_sided`) keeps the one line it prices
both ways (`yes` over, `no` under). ProphetX is an exchange that prices
several lines both ways, so its rule (`closest_to_even`) keeps the two-sided
line whose over and under implied probabilities are closest to even, among
lines whose implied probabilities sum to at most 1.15; on the 2026-12-02 probe
(11 games) that kept 974 of 1,307 groups, 85% on the DK/FD/Fanatics/MGM/Hard
Rock consensus line and 92% within a point. A (book, player, market) group
with no main line, or with several (a tie for ProphetX), is omitted and
counted (`no_main_line_omitted`, `multi_line_omitted`), never guessed. Only
`period: "full"` lines of BestBook's thirteen markets (`bestbook.MARKET_CATEGORIES`:
the Odds API's eight, then `player_field_goals` FGM, `player_steals` STL,
`player_blocks` BLK, `player_steals_blocks` STKS and `player_turnovers` TOV,
crf04/statsplus#544) are requested and read, and a response with
`live: false` stores nothing. The Odds API still requests only its own eight
(`odds_api.MARKET_CATEGORIES`, so its `CALL_COST` is unchanged), and its
fallback, closing-line backfill and PrizePicks rows carry only those eight. The Odds API keeps only its own six books
(`odds_api.BOOK_ALLOWLIST`, unchanged); `sportsbook_quotes.SPORTSBOOK_BOOKS`,
the union, is what the store holds and the readers serve, and
`closing_lines.BOOK_ORDER` ranks exactly those nine.

`app/services/bestbook_collection.py` polls every game in a window whose
`Window.bestbook` is set (all four: `night`, `day`, `final` and `closing`) on
every beat, before the Odds API plans, under the same lease and fence. The
night window is polled every beat, not once, because BestBook costs nothing
per call. The window is read when the lines request starts and again when the
answer arrives: a read requested before the closing window and answered in
it, or a closing read answered after it, is dropped. A read in the closing
window that stores at least one quote is the game's closing snapshot
(`is_closing` on the poll and on every row of its eight books, `commence_time`
the scheduled tip the window was timed from); a read with no stored quote
(nothing posted, or no group with a main line) is not, and the next beat in the
window retries. Every BestBook write refuses a game whose closing poll exists
(`sportsbook_quotes.closed_games`: a closing poll from either source for a
tip within an hour of the scheduled one), so the snapshot is the last write
and no second closing poll is stored. A BestBook poll removes stale latest
rows of its eight books only, so Caesars (`williamhill_us`) stays as the Odds
API last wrote it.

BestBook's health is one persisted fact, the completion of its last beat that
listed events and fetched every due game with `live: true` (row `bestbook` of
`odds_api_quota_state`, `observed_at`). `odds_schedule.line_source` reads it:
within 15 minutes BestBook is the source, and every Odds API poll (`night`,
`day`, `final` and `closing`), still planned by the same tiers and credit
guard, is skipped, so the Odds API spends no credit and Caesars is not
collected at all; older (a 401, a 404 or 5xx on any due game, `live: false`
or a crash for over 15 minutes) those polls run again for its six books until
BestBook answers. The Odds API treats a game as closed when either source's
closing poll exists (`closed_games` again), so a closing BestBook took holds
when BestBook turns unhealthy later in the window, and each game keeps
exactly one closing poll for `applicable_closing_polls`. A skipped poll
records nothing, so after a fallback the first beat polls every due game.
Each beat re-derives the source from that row and the clock, so a crash
anywhere converges, and a change of source logs one line (a fallback reaches
Sentry). The historical backfill stays on the Odds API. BestBook times its
windows from the Event Catalog's scheduled tip, never from its own listed
start; the Odds API times them from its event's `commence_time`. BestBook
runs only for `ODDS_API_REGIONS=us`; without `BESTBOOK_API_KEY` the beat is exactly the
Odds API beat above. The key is sent only in an `Authorization: Bearer`
header, never in a URL; errors carry the endpoint path and a closed reason, a
log filter strips the key from the HTTP library's logging, and
`run_once` redacts it as it does `ODDS_API_KEY`.

The API key is read from `ODDS_API_KEY` only, lives inside `OddsApiClient`, and
never appears in an error, log, or Sentry event: errors carry the endpoint
path and a closed reason, the shared sanitizer in `app/errors.py` (and so the
Sentry scrubber) already redacts an `apiKey=` value and a test pins it, and the
HTTP library's request logging is filtered. Enabled without a key
disables only the odds beat (the collector prints why); the web service needs
no key and reads `{}` until quotes exist.

**Operator steps for the sportsbook feed** (`ODDS_API_REGIONS=us`; the
PrizePicks feed has its own steps below):

1. Create the Odds API plan and read the billing reset day from its dashboard.
2. Create a new Railway service from this repository and set the service
   settings recorded in `railway.odds.json` (Railway's API no longer sets a
   config-as-code path) (cron `*/5 * * * *`, start command
   `python scripts/collect_odds.py`). Give it `DATABASE_URL`, `SENTRY_DSN`,
   `ODDS_API_KEY`, `ODDS_API_RESET_DAY=<day>`, `ODDS_API_ENABLED=true`
   (optional: `ODDS_API_PLAN_CREDITS`, `ODDS_API_RESERVE_CREDITS`,
   `BESTBOOK_API_KEY` for eight books and the closing snapshot every beat),
   plus the variables the collector needs to build the app. The keys go on
   this service only.
3. On the **web** service set `ODDS_API_ENABLED=true` only (never the key).
   With the flag off the Matchup serves `"book_lines": {}` even if quotes are
   stored.
4. Deploy this change (Railway's `preDeployCommand` runs `scripts/migrate.py`,
   which applies migration 063). The 2026-27 Event Catalog
   (crf04/statsplus-backend#374, #375) must be in production, or every event
   is skipped as unmapped.
5. Run the spikes first with `python scripts/odds_api_spike.py costs`,
   `... posting` (re-run hourly across a slate) and `... names --database-url
   $DATABASE_URL`, at most about 100 credits.
6. Watch the first game day: the cycle line (tier, calls, credits, remaining,
   unresolved) is logged whenever a call is made; tier changes and low quota
   reach Sentry. Set `ODDS_API_ENABLED=false` on the cron service to stop;
   stored quotes stay.

The odds beat is its own cron service, not part of the projection collector's
loop: odds calls are network-bound (up to a dozen events at ~20 s each) and
running them ahead of a DFS beat would delay it by minutes. A cron run is one
beat; its lease row (`odds` in `projection_collection_leases`) and write
fencing make overlapping runs safe: every write transaction re-checks the
lease owner and fence, so a worker that resumes after its lease expired
commits nothing. Railway cron cannot fire more often than every five minutes,
and the closing window is five minutes wide, so a delayed trigger can miss a
closing snapshot; the spec accepts that (the last pregame quote stands,
unmarked).

### PrizePicks lines from the DFS region (crf04/statsplus#215)

This is the `us_dfs` code-default feed. Production does not run it (see the
previous section); the description below applies when an operator sets
`ODDS_API_REGIONS=us_dfs`.

PrizePicks' own API is blocked by DataDome, so `prizepicks` is not in
`DFS_ENABLED_PROVIDERS` (adding it would make the DFS collector call that
blocked API). Its lines come from The Odds API's `us_dfs` region instead, and
reach the same Latest Player Projections, Player Pool and `lines` /
`provenance` as every direct provider, under the provider key `prizepicks` that
the frontend already renders as "PP".

```text
beat (every 5 min, the odds cron service, ODDS_API_REGIONS=us_dfs)
  → GET /events (free) → canonical game; plan_cycle → due games
  → GET /events/{id}/odds?regions=us_dfs&markets=<the eight standard markets>
  → parse: only bookmaker "prizepicks"; underdog, pick6, dabble_us_dfs dropped
  → roster-scoped name resolution (oddsapi) → canonical athlete, team, game
  → odds_api_polls row first (counts as the hour's poll; "unpublished")
  → one Partial ProviderSnapshot(provider="prizepicks") for that game
    (app.services.odds_dfs_projection) → ProjectionRecordingService
  → projection archive: observations, Latest Player Projections
  → poll row settled (quote_count, no failure_reason)
  → the Player Pool reader serves it; closing sets are frozen after tip
```

* **Region and markets.** The request names `us_dfs` and the eight standard
  markets (points, rebounds, assists, threes, points + rebounds + assists,
  points + rebounds, points + assists, rebounds + assists) and nothing else.
  A call costs one credit per market, 8 for a populated response; the budget
  guard's `CALL_COST` is the length of `MARKET_CATEGORIES`, so a market added
  there is costed too. On the 20,000-credit plan an average month of about
  220 games no longer fits the normal cadence and degrades for part of the
  month, keeping every closing snapshot. PrizePicks demons and goblins (and Underdog and Pick6 non-default
  multipliers) are served only under `<market>_alternate` keys, which are never
  requested and never mapped. The sportsbook `us` region is never requested by
  this feed.
* **Other apps.** Underdog and Dabble keep their direct collectors; their
  `us_dfs` rows (and Pick6's) arrive in the same response, cost nothing extra,
  and are dropped by the allowlist, so no line is stored twice.
* **Identity.** The response names a player and nothing else, so the
  roster-scoped resolver of the sportsbook feed decides who he is (provider
  `oddsapi`); a name that is not exactly one athlete on the game's two rosters
  makes no market and is counted in `unresolved_players`. The market is built with
  the canonical athlete, team and game already set.
* **Price.** The response's "default odds" are indicative only, so both sides
  are priced from the registry's reviewed PrizePicks entry-payout table (the
  2-pick Power Play multiplier), exactly as the direct adapter does.
* **Partial snapshots.** One paid response knows one game. A Partial snapshot
  confirms the markets it names and carries every other game's lines, so a
  per-game poll never retires another game's lines. It cannot retire a line by
  omitting it either, so each poll reads what the game still has in Latest
  Player Projections and names every line the response no longer carries again
  as a *suspended* market: a line PrizePicks pulls (or a response without
  PrizePicks at all) disappears at that poll, from the pool and from the closing
  set. A line the response still carries for a player who did not resolve this
  time is neither confirmed nor retired; it ages out on its own clock. An empty
  response means "not posted yet" and retires nothing. The snapshot's
  `retrieved_at` is the time the paid response arrived.
* **Freshness.** The archive treats every provider as live for 15 minutes after
  confirmation, which an hourly poll cannot meet, so the registry gives
  `prizepicks` a 90-minute window (one poll interval plus half an hour for a
  retry). In the `degraded` tier there are no day polls, so from 90 minutes
  after the night pull until the final window opens (tip-3 hours) no line is
  live; the final window's 30-minute polls keep it live until tip. The pool's aggregate times (live and
  closing) are the oldest of the default-window providers, so the hourly
  provider is not read as the pool's age.
* **Closing.** The beat freezes `prizepicks` closing sets for started games on
  every beat, as the DFS collector does for its providers, so the post-tip
  Matchup still serves the last lines. A closing set is rebuilt by replaying the
  provider's generations since its last Complete snapshot, and this provider
  never has one, so each freeze replays every `prizepicks` generation of the
  season (about 14 per game, tens of thousands by season's end): fine at this
  size, and the reason to give the feed a periodic Complete baseline if it ever
  grows.
* **Failure and ordering.** An Odds API error is the existing failure path
  (back off, or halt for six hours on 401/422). A populated paid response is
  written to `odds_api_polls` first, as `complete` with
  `failure_reason = 'unpublished'`, by the first durable write after it
  arrives -- before the quota save, name resolution or publication, any of which
  can fail -- under the lease fence. It counts toward the cadence and the
  credit budget whatever happens next, and a superseded worker is refused at that
  write. The archive write then runs the same lease check inside its own
  transaction (the lease row is locked until the lines commit), so a worker whose
  lease was taken over publishes nothing, and neither a late publication nor a
  closing freeze can interleave with the successor. The row is settled
  afterwards: `quote_count`, `unresolved_count` and no reason once the lines are
  in the archive, or `storage_error` if publication failed (logged, mirrored to
  Sentry, and no call for 30 minutes). A fault after the purchase therefore
  costs at most one poll interval of fresh lines for that game (for the closing
  fetch, its snapshot: the last lines stand), never a second purchase; a crash
  leaves an `unpublished` row and the next poll republishes.
* **Authorization.** `build_odds_collection` builds its own
  `ProjectionRecordingService` for the single `prizepicks` scope, so the
  application's recording service (authorized for `DFS_ENABLED_PROVIDERS` only)
  is untouched. The feed needs the projection archive, so it refuses the
  read-only demo database.

**Credits.** A call costs unique markets returned x one region, at most 8
(`CALL_COST`), and an empty response is free. With props up the night before,
a 7pm ET tip takes 14 paid calls = 112 credits: the night pull, hourly 10:00 to 15:00 ET (6),
every 30 minutes 16:00 to 18:30 ET (6), and the closing fetch. Each half hour
later adds half a day pull (a 6pm tip takes 13, a 10pm tip 17), a noon tip takes
8, props first posted after 02:00 ET save the night pull, and a failure after
the purchase does not add a call (see above). A typical month of 222 games
tipping 6pm to 9:30pm ET takes 3,278 calls at the normal cadence, 26,224
credits, more than the 19,000 spendable above the 1,000-credit reserve, so the
guard degrades part of the month: the replay spends 18,984 and keeps every
closing (a peak month of 250 games spends 18,968). `degraded` drops the day
polls and keeps the final window at 30 minutes, so lines stay fresh close to
tip and a 7pm tip still takes 8 calls. On a larger plan the same
month stays at the normal cadence. Each repeating window's polls are slots on a grid
from where the window opens (hourly from 10:00 ET, every 30 minutes from tip
minus 3 h); a beat may serve a slot up to two minutes early, but late or early
beats never add one. `budget_needs` counts the same slots, so the guard sees
what the planner will schedule. The bound has three
exceptions, each of which restarts one game's polling and so adds at most one
game's calls: a process killed while the request itself
is in flight (the vendor may have charged it and nothing was written), a
postponement (a new tip reopens polling and the closing fetch), and an Odds API
event id replaced for the same game. The vendor's `x-requests-remaining` still
drives the guard tiers, so such extra spend degrades the cadence before it can
exhaust the plan. The guard tiers (`normal` / `degraded` / `closing` /
`halted`) and the 1,000-credit reserve are unchanged and cover a heavier
month. Every paid poll logs
`Odds API poll region=us_dfs game=<id> kind=<night|day|final|closing> cost=<n>
remaining=<n> quotes=<n> unresolved_players=<n>` (also stored in
`odds_api_polls.cost` / `remaining`), and each beat that calls logs the cycle
line, so a peak month projects from the first game days as credits per game x
games.

**Unverified until a live call** (no key existed; fixtures follow the vendor
documentation): that `prizepicks` returns the eight standard markets with Over
and Under outcomes at one `point`; what `price` it states (documented only as
"default odds"); that a populated response costs 8; how early lines are
posted. `python scripts/odds_api_spike.py dfs` (two paid calls, at most 16
credits) prints these, and `tests/live/test_odds_api_live.py` asserts the
contract.

**Operator steps** (nothing here is done by the code change; production is
untouched until an operator does it):

1. Buy The Odds API 20K plan and read the billing reset day from its dashboard.
2. Create a new Railway service from this repository with the settings in
   `railway.odds.json` (cron `*/5 * * * *`, start command
   `python scripts/collect_odds.py`).
3. On that service only, set `ODDS_API_KEY`, `ODDS_API_RESET_DAY=<day>` and
   `ODDS_API_ENABLED=true`, plus `DATABASE_URL`, `SENTRY_DSN` and the variables
   the web application needs to build (`ODDS_API_REGIONS` defaults to `us_dfs`;
   leave `DFS_ENABLED_PROVIDERS` without `prizepicks`).
4. The web and projection-collector services need no change: they do not need
   `ODDS_API_ENABLED` and must not list `prizepicks` in `DFS_ENABLED_PROVIDERS`.
   Preconditions: the web service already reads the projection archive
   (`PROJECTION_ARCHIVE_READ_ENABLED=true`, default false, which is true wherever
   Underdog lines show today) and the 2026-27 Event Catalog and athlete catalog
   are in production.
5. Run `python scripts/odds_api_spike.py dfs` once, then watch the first game
   day: the poll lines, `odds_api_polls`, Sentry, and the Matchup's
   `lines.prizepicks`. Set `ODDS_API_ENABLED=false` on the cron service to stop;
   stored lines age out within 90 minutes.
6. Before or with step 3, ship the frontend change that lets an hourly provider
   be fresh for longer than the frontend's own 15-minute pool bar, or every
   `prizepicks` line renders with a stale warning (crf04/statsplus#215).

### 2025-26 closing points lines (crf04/statsplus#216)

One sportsbook's closing `player_points` line for every 2025-26 game, bought
once from The Odds API's historical endpoints and served on
`GET /api/games/game_logs` as each row's `closing_line`. It is a one-off
backfill, not a collector: nothing here runs on a schedule, and the web
service never calls the Odds API.

```text
scripts/backfill_closing_lines.py   (operator, from a laptop; needs ODDS_API_KEY)
  → ClosingLineBackfill.plan: the season's completed regular-season and playoff
    games from the Event Catalog, minus every game the ledger already holds
  → GET /v4/sports (free): the account's x-requests-remaining
  → per game day (US Eastern): GET /v4/historical/.../events at the first tip
    minus 1 h (1 credit; free when empty) → logged in closing_line_spend, even if unreadable
    → OddsEventMapper → our games
  → per game: GET /v4/historical/.../events/{id}/odds?regions=us&
    markets=player_points&date=<last 5-minute mark strictly before tip>
    (10 credits; free when empty)
  → ClosingLineStore.record_receipt: credits and status, BEFORE parsing
  → parse_historical_event_odds (the data must name the event asked for and the
    snapshot must not be after the date asked for) → store_quotes: the
    allowlisted quotes kept on the ledger row (compact JSON; the raw body is
    never stored)
  → BoxScoreNames (RosterNameResolver over the game's own box score) →
    choose_closing_lines → ClosingLineStore.complete: closing_lines rows and
    the ledger row marked complete, in one transaction
```

* **Tables (migration 067, reversible by `downgrade_closing_lines`).**
  `closing_lines` is keyed by (game, player, market category, book) and holds
  the line, the snapshot's own timestamp, the Odds API event id and when it
  was bought. `closing_line_purchases` is the ledger, keyed by (game, market).
  Its `outcome` is `failed` (no body; the next run retries), `received` (a
  paid answer arrived and its cost is recorded, but it could not be read or
  was not the snapshot asked for; nothing parsed, not bought again), `empty`
  (the snapshot posted no props; free; not retried), `purchased` (quotes
  stored, lines not yet written) or `complete`. `closing_line_spend`
  logs each events list's day, cost and size, and every call that may have
  been charged without returning anything usable (a timeout), at the
  documented price.
* **One line per player.** `closing_lines.BOOK_ORDER` ranks the books:
  DraftKings, FanDuel, BetMGM, Caesars (`williamhill_us`), BetRivers,
  Fanatics: DraftKings and FanDuel by the spec, the rest in rough order of US
  handle, then BestBook's Hard Rock (`hardrockbet`), Pinnacle and ProphetX
  (crf04/statsplus#533), which the backfill never sees. They are exactly
  `sportsbook_quotes.SPORTSBOOK_BOOKS`; offshore books in the response are
  dropped by `odds_api.BOOK_ALLOWLIST` before the order is consulted. A book that posted two
  different lines for one player is skipped for him, as the parser omits it.
* **Never buy a recorded game twice.** The receipt is committed the moment a
  200 arrives, whatever its body (`HistoricalOddsResponse.body` is `None` for
  a 200 that is not JSON, so its cost header is still read). A fault after it
  leaves a `received` or `purchased` row; the next run finishes `purchased`
  rows from the ledger with no call and reports `received` ones. A second
  process is refused by a PostgreSQL session advisory lock held for the run,
  and a paid run on any other database is refused outright: SQLite cannot
  serialize two processes' purchases.
* **Spend guards.** `--max-credits` caps what the whole backfill has spent,
  earlier runs included (the ledger's credits plus the spend log, then this
  run's); `--keep-remaining` refuses a call that would take the vendor's
  `x-requests-remaining` (read from the free `GET /v4/sports` before the first
  call, then from every response) below the floor. Each game call is assumed to
  cost its full 10 until answered, even though an empty one is free, and a
  response dearer than 10 ends the run. A call that timed out may have been
  charged: it is written to the spend log at the documented price, counted
  against the cap and subtracted from the known balance until the next
  response's header corrects it. An events list that arrives but cannot be
  read is logged with its cost like any other. 401/422 and 429 stop the run;
  five consecutive failed calls (event lists included) stop it. A failed call
  with no sign of a charge costs nothing and is recorded (a game) or skipped (a
  day) for the next run.
* **Matching.** Events map to games with the live collector's
  `OddsEventMapper` over `SettledSeasonCatalog`, which reads the Event Catalog
  repository and treats a finished season's old catalog as usable (the live
  resolver refuses a catalog that was not refreshed lately). Names resolve
  with the live `RosterNameResolver` (provider `oddsapi`, governed mapping
  tables, exact normalized names) over the game's own box score: the athlete
  catalog stores one team per player per season, so a player traded mid-season
  is placed on the team he played for in that game, and a player in the box
  score counts as active that night whatever the catalog now lists (a player
  waived since is inactive there). A real run writes the event and athlete
  mapping tables exactly as the live collector does.
* **Name variants (#437).** The vendor does not always spell a name as the
  catalog does. Within the game's two rosters, a posted name with no exact
  normalized match resolves to the one roster player it fits: the same name once
  a generational suffix (Jr., Sr., II, III, IV) is set aside on both sides
  (`Jimmy Butler` for `Jimmy Butler III`, `Isaiah Stewart II` for
  `Isaiah Stewart`), or once a listed nickname is folded (`athlete_resolver.
  NAME_VARIANTS`: `Nicolas Claxton` and `Nic Claxton`, `Herb Jones` and
  `Herbert Jones`, `Carlton Carrington` and `Bub Carrington`, ...). An exact
  match always wins; two suffixes that disagree (`Jr.` and `Sr.`) name different
  men; with two candidates (active or not) the resolver records the name as
  ambiguous, and with none it is unmatched, so neither resolves and an earlier
  mapping of the name is not kept. This is the resolver's one spelling rule,
  shared with the DFS and prediction-market board (see Provider athlete
  mappings); `RosterNameResolver` passes the game's two teams as the event
  teams. The roster's spelling is only the catalog lookup: the evidence, the provider identity
  (`name:<posted>`) and the recorded provider name stay what was posted, so a
  rejection or an approval of that identity is honoured as for any other name,
  and the live collector, which shares the resolver, resolves the same names. A
  posted name that fits different players in different games is a mapping
  conflict there, as two namesakes always were: it fails closed. A name the vendor posts differently
  for another player is a new `NAME_VARIANTS` entry: `--re-resolve` prints the
  names it still cannot place.
* **No application container.** The script builds only the database readers it
  needs. `build_dependencies` registers publication streams and starts the
  refresh-job dispatcher, which a laptop run against production must not do,
  and `--dry-run` writes nothing at all.
* **Read path.** `ClosingLineReader.markets_for_player` serves
  `GameService.get_filtered_logs` (see "Closing lines on Game Logs" below);
  `ClosingLineReader.for_player`, the points line alone, serves the posted
  line's started-game fallback. Each is one indexed read per player, the best
  book per game, and a storage fault reads as "no lines" (logged) rather than
  failing the game logs. The deployment builds the reader only when the table
  exists.
* **Coverage.** `coverage_report` is the share of players with 20+ minutes in a
  recorded game who have a line, by source book, with the first players
  without one.
* **Scope in production.** The backfill buys the games the Event Catalog holds
  as completed regular-season or playoff games. On 2026-10-16 production's
  2025-26 catalog and `player_game_logs` held 1,230 regular-season games over
  164 game days and no playoff or play-in game, so a run costs at most
  1,230 x 10 + 164 x 1 = 12,464 credits; playoff games are picked up
  automatically once the catalog holds them.

**Running it** (an operator's laptop; the web service's private
`postgres.railway.internal` host is unreachable from there, so the script gets
the Postgres service's public URL, read without printing anything else, and the
odds-collector service supplies `ODDS_API_KEY`; Railway's variables override the
local environment, which is why the URL is an argument). Run from the
repository root of a checkout of master that has a `.venv` and is linked to the
Railway project (`railway status` names production):

```bash
DB=$(railway variables --service Postgres -e production --json \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["DATABASE_PUBLIC_URL"])')
run() { railway run --service odds-collector -e production -- \
  .venv/bin/python scripts/backfill_closing_lines.py --database-url "$DB" "$@"; }

run --dry-run                           # the plan and the credit estimate; no call, no write
run --spot-check 2 --max-credits 30     # two games spread over the season: at most 22 credits
run                                     # the rest; a rerun buys nothing already recorded
run --re-resolve --dry-run              # after a resolver fix: reads the stored quotes, writes nothing
run --re-resolve                        # rewrites the lines from the stored quotes; no call, no credits
```

`--re-resolve` is for a resolver fix: the ledger keeps every game's quotes, so
the lines are written again with the current name resolution and the same book
order, with no Odds API call and no credit. It needs no `ODDS_API_KEY` (the
`railway run` wrapper is only for the environment), prints the coverage before
and after, how many lines were added and removed and which posted names are
still unresolved, and updates each game's `unresolved_count`. A game whose lines
and count are already what the ledger resolves to is not written, so a second
run changes nothing. It reads the governed athlete mappings (approvals,
rejections, conflicts) and records none: a posted name is one provider identity
for the whole season, so recording it game by game would let the first player a
name fits decide the next game's, while each game is resolved on its own two
rosters. Only the closing-line tables are written, so `--dry-run`, which writes
nothing at all, prints exactly the coverage the real run will reach, and a
storage fault stops the run (the lines already written stand, a rerun finishes)
instead of turning a name into a miss. Like a paid run, a real re-resolve holds
the advisory lock, so it cannot overlap a backfill.

The database needs migration 067 first (the web service's pre-deploy command
applies it; the script refuses to run without it). A `received` ledger row
means a paid response could not be used; it is not bought again, and deleting
that row (10 credits) is the only way to buy the game again.

### Closing lines on Game Logs (crf04/statsplus#429)

`GET /api/games/game_logs` rows carry `closing_lines` (every market with a
line) beside `closing_line` (points only, the MCP's #216 field, always equal to
`closing_lines.PTS`). `ClosingLineReader.markets_for_player(player, games,
season=...)` picks the source by the requested season:

```text
season >= LIVE_CLOSING_FIRST_SEASON ("2026-27")
  → applicable_closing_polls: per game, the newest odds_api_polls row with
    is_closing that stored at least one closing sportsbook_prop_quotes row and
    whose commence_time is within CLOSING_TIP_TOLERANCE (1 h, the collector's
    "closing done" rule) of the Event Catalog tip; a game the catalog does not
    hold takes its newest quoted closing poll
  → sportsbook_prop_quotes WHERE poll_id IN those polls, is_closing, the
    player, the standard markets, the allowlisted books
earlier seasons
  → closing_lines (2025-26: PTS only)
then per (game, market): the first book of closing_lines.BOOK_ORDER
```

The close is chosen for the whole game before the player is looked at: a
player the close did not carry has no line, and a close taken for a tip a
postponement moved is not the game's close. A closing poll that stored no
sportsbook quote never counts: not an `empty` or `failed` poll, not a
`complete` one with no quotes, and not a DFS-feed poll (its quotes go to the
projection archive). So for the same tip an earlier quoted close stands over
a later empty answer, and a backfilled snapshot (observed at its snapshot
time) is never outranked by an empty live poll answered later. What this gives
up: an empty re-poll for the same tip does not clear an earlier close. A storage
fault on either source is logged and reads as `{}` on every row.
A 2025-26 game is never read from the live store, so its rows are what #216
served plus `closing_lines`.

**Gap backfill (2026-27).** A closing poll the collector missed (a Railway cron
delay, a key rotation) leaves a started game with no closing quotes.
`scripts/backfill_closing_lines.py --season 2026-27` reuses the #216 backfill
(`ClosingLineBackfill`, `OddsApiClient`, `CreditGuard`, the ledger and the
spend log) with three differences:

* the targets are the season's started regular-season and playoff games (the
  tip has passed, never a postponed game) less those with a quoted close for
  their current tip (`games_with_closing_quotes`): exactly the games the gap
  check names, including one whose only close for its tip was empty or that
  was closed only for an earlier tip;
* one call buys all eight standard markets (`MARKET_CATEGORIES`) at the
  same last 5-minute mark before tip: 80 credits a game, recorded on one
  ledger row under `market_category = 'ALL'` before parsing, with every
  allowlisted quote and its prices kept on the row;
* `ClosingQuoteWriter` stores them with `SportsbookQuoteStore.record_poll(...,
  is_closing=True, commence_time=<tip>)`, observed at the snapshot's time, so
  the game reads exactly as a live closing poll would. The ledger row turns
  `complete` in the same transaction, and only from `purchased`, so a resumed
  or repeated finish writes the game once. The poll row's cost stays on the
  ledger, not repeated on `odds_api_polls`.

The spend cap counts this season's campaign only: its ledger rows and the
spend-log rows for its game days and game ids. `--dry-run` prints the games it
would buy with their tips, the credit estimate, and the gap check; it makes no
call and writes nothing. `--re-resolve` is refused for 2026-27.

**Gap check.** `closing_lines.closing_quote_gaps(engine, events, now=...)` names
every started regular-season or playoff game with no quoted close for its
current tip, so every game it names reads as no lines. The hosted
nightly (`scripts/nightly_refresh.py --hosted-only`) runs it last for the
season it ingests, when that season is 2026-27 or later, and prints any gap to
stderr with the command that buys it; it reads only and never changes the exit
status. The backfill script prints the same check after a run.

### Collection control plane

Issue #84's Railway control plane is an additive seam beside the legacy data
refresh queue. `app.services.collection_control` owns the Active Season,
catalog bootstrap/publication, immutable cutoff-specific Collection Manifest,
collector identity/token, atomic Observation ingestion, and fenced Publication
pointer services. Collectors receive short-lived HMAC-signed tokens bound to an
environment, audience, operation, owner, provider, and explicit surface scopes;
generic `poll`/`ingest` capabilities never widen that binding. Token replay can be rejected by
consuming its ID, and rotated machine secrets overlap only until their bounded
expiry. A repeated collector/client observation ID with the same checksum is
an idempotent receipt; a conflicting checksum is rejected. Publication
advancement increments a per-stream database fence, preserving the prior
active version for rollback and rejecting stale composition workers. Accepted
observations enqueue a deduplicated composition job immediately, while
`reconcile_pending` is the scheduled backstop. Every governed opponent
surface -- play types, shot types, and shot zones -- collects integer Totals
beside the window's authoritative minutes and publishes
`total * 48 / minutes` at full precision; no provider per-mode rate is
published unchanged. Opponent shot zones additionally reconcile exactly
against an independent opponent TeamStats read for the identical window (five
canonical zones plus Backcourt equal the opponent total; the combined Corner 3
equals its left and right sides), are refetched as a pair once on a first
mismatch, and are re-validated centrally from the immutable observation before
composition. See [RESIDENTIAL_COLLECTOR.md](RESIDENTIAL_COLLECTOR.md).

The player-scoped `grouped_shot_types` Diet stream is composed from its
accepted observations by the same boundary and the same worker, through
`PLAYER_DIET_OBSERVATION_STREAM_KEYS` rather than the opponent taxonomy sets
-- those separately govern team-window decoding, repair-group membership, and
per-team governance expectations, and must not be widened by player routing.
Its payload is re-derived centrally from the immutable observations: only the
season window authorizes it (the Diet has no window), each observation is
checked against the manifest, season, cutoff, provider, required type, and its
own checksum, the latest accepted observation per `(type, category)` wins so a
retry is not a duplicate, display shot-type labels are mapped to the stored
slice keys, and each row carries the full made/attempted split the Shooting
Type profile's two- and three-point columns are. Only player-subject, season,
Regular Season evidence composes into it; the opponent-subject, Last-15, and
other-phase observations the same surfaces collect belong to other
publications. Completeness is over the categories, not the players: every shot
type must be present, because a missing category would drop a column for
everyone, but a player the provider omits from one category is published with
the slices it does have -- the Diet and profile already report an absent slice
as absent rather than as zero. A split that breaks
`shot_type_shooting_violation` -- the one rule shared with the refresh path --
fails the candidate.
NBA player tracking can trail the box score by game-days while still
answering, and its only tell is a smaller games played. So the collector
bounds every read to the cutoff's slate date (`DateTo`) and carries the
box-score games over the same bound: each player's (`LeagueDashPlayerStats`)
and each team's (`LeagueDashTeamStats`), plus tracking's own `Overall` range,
which lists every player tracking has reached. The composer refuses with
`provider_window_lagging` unless every team's box-score games equal the games
the cutoff governs, every player's tracking games in each category equal his
box-score games, and every player with box-score field-goal attempts has as
many games in `Overall` as in the box score. The three types do not cover
every shot (a floater from 12 feet is none of them), so a fully tracked player
whose attempts all fall outside them is absent from the Diet; requiring each
shooter in a category refused the 2026-10-28 collection over one such
attempt (crf04/statsplus#386). One exception covers games NBA.com tracking
never reaches: they are declared, with evidence, in
`app/collector/untracked_games.py` (never remove an entry; past publications
are validated against it), and `app/services/shot_type_coverage.py`
reconciles them. A declared game is absent when every participant is short for
it. A shortfall explained exactly by absent declared games publishes without
them: team rows carry the governed games less those games, with their minutes
removed from the per-48 denominator, and L15 excludes them inside its governed
15 without backfill. Any other shortfall still refuses with
`provider_window_lagging` (#754). An observation without the bound or the
evidence is `provider_window_unverified`. The refused job is retried by the next upload
inside the collection window, so the publication moves as soon as NBA catches
up and never to a lagging candidate. The version binds the same manifest and Event Catalog
authority the opponent streams bind, and the strict `decode_player_diet`
read-side decoder must accept the exact candidate before its pointer moves.
The fourth Diet stream, `player_assist_locations`, is composed from the
canonical game ledger by `LedgerMaterializationService`, not from collector
observations, and so stays out of `PLAYER_DIET_OBSERVATION_STREAM_KEYS`.
Every player with assists gets all five location slices: the ledger proves
each count, so a location with none is a known zero, stored with share 0.
Without it the Diet is not a complete partition and the Matchup cannot score
AST (crf04/statsplus#407). The legacy collector does the same only when the
locations PBPStats reports already add up to the player's assists; otherwise
a blank location stays unknown.

`exact_shot_zones` is the third member of that set and the only one with two
readers, so it is a third composition branch rather than a set entry: the
shot-type branch would compose it as shot types. Its branch reads one wide
observation per manifest, requires the five canonical zone slices, and asserts
both per-modes explicitly -- the Diet volumes are season `Totals` over an
explicit games-played read, and the auxiliary `profile` section is `PerGame`.
That profile section carries the wider provider vocabulary the "Zone Shooting"
tab renders (separate corner sides, and `Backcourt` as an input to its `Sum`
and league reference) and deliberately does not widen the shared Diet/opponent
zone slices in `app/domain/player_shot_zone_taxonomy.py` versus
`app/domain/team_matchup_taxonomy.py`. Both read-side decoders --
`decode_player_diet` for the five facts and `decode_player_shot_zones` for the
profile -- must accept the exact candidate before its pointer moves, because
activation cuts both readers over at once. The profile keeps every source row
and the provider's row order, and keeps an unreported category `null`: its
`PTS%+` columns divide by a league mean over that population, so dropping a
row, reordering it, or zeroing a missing cell moves published values.
`app/services/player_zone_profile.py` is the single implementation of that
43-column transformation, used by both the legacy nightly frame and the
publication reader so the two cannot drift.

`shot_type_shooting_violation` is the single statement of what a shooting
split may be: finite, nonnegative, shares at most one, and makes never above
attempts. `PlayerDietRepository` raises on it when persisting a refreshed
fact, and `decode_shot_type_shooting` degrades to unavailable on it when
reading a published one, so an impossible split cannot reach the Shooting Type
tab through either door.

Composition derives its gate
from registered required observations plus league/Base completeness evidence;
a caller-provided `complete` flag alone cannot advance a pointer. A manifest
may additionally declare one immutable atomic repair group: the set of streams
whose replacement must land together because their existing rollback targets
are the defect being repaired. The declaration is bound into the manifest
checksum, is stored as normalized group/member rows, and holds its members'
composition jobs `queued` instead of promoting them independently -- the
worker skips them and `compose_from_observations` refuses them with
`grouped_repair_pending`. Collector reads see the group filtered to the
surfaces they already hold and never its pointer guards. The operator
promotion is one transaction in two phases: every member pointer is locked in
stream-key order and rechecked against its declared active identity and fence,
every replacement is composed and validated, and only then does any pointer
advance. Success clears each member's `previous_publication_id`, so the
defect it displaced can never be rolled back to, and records one audit naming
the discarded identities; any failure rolls pointers, version status, jobs,
and that audit back together. See
[PUBLICATION_REPAIR_GROUPS.md](PUBLICATION_REPAIR_GROUPS.md). Production
requires `COLLECTOR_SIGNING_SECRET`; only non-production credential-free runs
may use a process-local key.

The source for the standalone residential writer lives in `app.collector`, but
the wheel maps only that directory to the installed `statsplus_collector`
package. Flask routes, models, services, SQLAlchemy, and Postgres drivers are
absent from the distribution and runtime import graph. A one-shot invocation uses an injected NBA provider
compatibility seam, a bounded WAL SQLite Outbox, and `RailwayClient`; the
Outbox stores only compressed normalized envelopes and deletes them only after
an exact durable receipt checksum. It orders newest cutoffs first, refuses a
hard-limit write based on the actual database/WAL footprint, and removes unsent
work only when an explicit governed cutoff makes it obsolete. Cached Bootstrap Requests and Manifests
are routing metadata only and are executable during a Railway outage only
until their server-issued expiry/deadline. The Windows wrapper retries only
transient/pending exit codes for the bounded recovery window; release
directories are immutable; install, upgrade, and rollback leave the named task
disabled until the explicit credential/config/checksum/rehearsal promotion gate.

Migration 017 creates these records without changing existing public readers.
The collector routes are narrow HTTP adapters under `/api/collector`, while
reasoned Firebase-admin mutations live under `/api/admin/collection`; raw
observations and credentials are never returned. Machine discovery/polling is
environment-, owner-, provider-, and surface-bound, deterministic, and bounded;
bootstrap status and
catalog publication complete the executable Request -> Catalog -> Manifest
handshake.
Manifest discovery additively expands frozen authorized surfaces into bounded
`scope_descriptors`; each descriptor fixes the team, category, Season/L15
window, and cutoff-derived `date_to`. Collector status reports contain only
the release version/checksum; Railway owns the persisted `last_seen_at`.
Every operator mutation is coordinated by one service transaction that writes
the state change, a durable `OperatorJob`, and its audit event together; a
failed mutation cannot leave a succeeded job or audit trail. Publication
composition locks its per-stream pointer row on PostgreSQL and checks the
worker's expected fence before advancing it. Completeness filters accepted
observations by manifest, provider, and registered scope, then applies the
canonical 30-team or registered Base evidence gate. Catalog publication enters
through the same bounded, gzip Observation Envelope path as other collector
evidence; the accepted catalog observation and its governed publication are one
transaction, so a direct complete flag cannot bypass row validation. Event
Catalog validation requires unique canonical game IDs, canonical home/away
teams, phase/status/date evidence, and configurable whole-season volume/team
bounds. Athlete Catalog validation requires unique identity/team rows with
season-coverage evidence and the identities derived from accepted Event/Railway
evidence; an optional caller list cannot assert completeness and an empty Event
Catalog cannot establish a no-game cycle.

Collector ingestion is serialized by a database-backed identity lease rather
than a process-local semaphore. PostgreSQL acquires the lease row with
`SELECT ... FOR UPDATE`, increments its fence, and expires it after a bounded
interval for crash recovery; a busy worker receives explicit retry timing. The
owner/fence pair is rechecked under the row lock immediately before accepted
observation and composition-enqueue commit, so an expired worker that was
taken over fails closed with `stale_lease`.
Usage counters reset locked rows in place at the 24-hour boundary and use the
same row-lock discipline. Event/Athlete Catalog completeness is proven by
exact equality with governed Active Season/Event schedule and roster evidence;
only Regular Season rows qualify, and provider/env floors never assert a whole
season. Lifecycle audits are
append-only and include token issue/use, rotation/revocation, and rejected
same-ID/different-checksum observations. Maintenance emits deterministic
first-failure, stale-threshold, six-hour attention, and recovery alerts while
suppressing false failure/stale alerts when work is queued or running. A cycle
owes a publishing stream until the stream's publication for the cycle's season
reaches the cycle's cutoff, so a later cutoff's publication settles it. After a
season cutover that is the season's retained publication; another season's
publication never settles it. Only a collecting
cycle moves to `attention`, through `finish_cycle` under a row lock; a failed or
complete cycle keeps its status, and a superseded one is left alone.

Publication versions retain normalized references to exact accepted
Observation IDs in `publication_observations`. Garbage collection follows
active, previous, and rollback pointer relations instead of searching payload
JSON, and pruning removes old rendered facts while preserving immutable
provenance/audit metadata. Identity-unresolved validation writes one bounded,
deduplicated Reconciliation Item before rejecting the input.

Catalog publication and keyed reconciliation share one transaction. Additions
and corrections update governed EventCatalog/AthleteCatalog rows for the next
complete snapshot; missing rows remain untouched unless an explicit complete
snapshot supplies an exact tombstone set. A complete athlete snapshot without
tombstones tombstones the governed athletes it omits when they are at most a
quarter of the governed roster (`MAX_IMPLICIT_ATHLETE_TOMBSTONE_SHARE`), so
roster cuts do not block publication. Incomplete attempts are retained as
incomplete evidence without destructive reconciliation. A changed event ID or
completed-game set supersedes affected frozen manifests/cycles. Catalog reads
select the newest complete Event publication and the newest fresh complete
Athlete publication that covers every Event-derived identity, skipping newer
incomplete attempts. Maintenance runs publication pruning after reconciliation
and observation GC, while active/previous/rollback provenance remains
protected.

A successful complete reconciliation also advances the canonical
`event_catalog_refreshes` or `athlete_catalog_freshness` sidecar in that same
transaction. This keeps governed publications compatible with downstream
services that enforce the canonical catalog freshness contract. Migration 035
backfills those sidecars from the newest complete governed publication for
each catalog type and season, including catalogs published before this bridge
was introduced.

Migration 036 creates `publication_player_game_logs`, an immutable normalized
query projection with `ON DELETE CASCADE` provenance to
`publication_versions`. It backfills every valid existing player-log
publication and leaves malformed historical versions unprojected so their
existing fail-closed unavailable behavior is preserved. New composition and
rollback transactions insert projection rows before advancing or returning a
publication.

Collector release health crosses a separate machine-authenticated status seam.
It persists only a validated 64-character release identifier/checksum pair and
the report time on `collector_identities`; arbitrary fields, secrets, payloads,
and player data do not cross that seam. Migration 023 adds the checksum column
for existing deployments.

Admin diagnostics join publication streams to their active pointer/version and
join usage to the database lease. Stream availability is registry-derived:
`never_schedule` is always `unavailable` and cannot be activated. Otherwise a
missing active version is `missing`; active versions use the closed freshness
rule thresholds (`cutoff_current` one hour, `daily_recheck` 24 hours,
`seven_day` seven days) against the injected clock. Age and retry values are
clamped to finite non-negative integers. Usage reports the configured 24-hour
poll/envelope/byte ceilings, one active database lease as concurrency, the
counter reset instant, and lease retry timing. Diagnostics expose identifiers
and operational metadata only.

Credential rotation returns only a durable status to the admin console. A
short-lived machine token plus the old secret during the configured overlap
window claims an encrypted one-time delivery; the admin metadata endpoint
cannot decrypt or expose the replacement.

### Game rotations from NBA LiveData (crf04/statsplus#223)

`app/services/rotation_derivation.py` is a pure function from a final LiveData
box score and play-by-play (`NBALiveDataBoxscoreAdapter.fetch_game_stats` and
`fetch_play_by_play`, both `provider_call`-wrapped on the shared NBA session) to
every box-score player's starter flag, box-score minutes, closing status,
minutes by period and on-court stints. Q1 starts with the box-score starters,
substitutions are applied in feed order, and a player on court at the end of a
period stays on court into the next. The derivation is a gate: a game is
rejected (`RotationRejected`) when a substitution contradicts the floor state,
any player's stints are more than one second from his box-score minutes, or a
team ever has other than five players on court. Times are integer centiseconds.

`RotationCollectionService` selects completed, non-postponed regular-season
Event Catalog games with no stored rotation and, per game, fetches, derives and
stores (`rotation_games`, `rotation_player_games`, `rotation_stints`, migration
066, plus `rotation_attempts`), and each game's lineup segments (migration
084), which serve on/off splits for covered seasons; a game whose segments are
refused keeps its rotation and is reported as `segments_rejected`. One game's
failure never blocks another:
`rejected` games (documents read, rotation untrustworthy), `failed` games (not
fetched) and `given_up` games (3 rejections) are reported in the run summary.
Attempted games queue behind never-tried ones, so none can starve newer games. `RotationRepository.replace_game` deletes and rewrites one game in
a single transaction, so a rerun leaves identical rows. `scripts/rotation_refresh.py`
runs nightly after `scripts/ledger_refresh.py` in the `ledger-refresh` Railway
service and is also the season backfill. `RotationService` serves
`GET /api/games/rotation`, computing every average and comparison from the
stored centiseconds.

### Daily lineups from NBA.com (crf04/statsplus#492)

NBA.com's daily lineups feed is one static document per US Eastern day
(`stats.nba.com/js/data/leaders/00_daily_lineups_YYYYMMDD.json`, sent with
`nba_api`'s `STATS_HEADERS`; a day not published yet redirects to `/error/`).
`app/providers/nba_daily_lineups.py` fetches and parses it: a starter is a row
whose `position` is set, and its `lineupStatus` (`Expected`, then `Confirmed`)
is the lineup's state; until confirmation each starter is also listed as a
bench row, which the parser drops. `timestamp` is Eastern wall time.

`collect_team_lineups` (`app/services/team_lineups.py`) reads today's
document and, in one transaction (one DELETE, one INSERT), replaces the
`team_lineups` row (migration 088, `app/models/team_lineup.py`) of every team it lists, keyed by game and
team, with the document's Eastern date. A rerun leaves the same rows. One
request, no retry (the next run is the retry): it runs on a daemon thread
that is abandoned after ten seconds however slowly the server answers
(five-second socket reads inside), and on
Postgres the transaction sets a five-second `lock_timeout` and
`statement_timeout` (`bound_postgres_transaction`, shared with the game-lines
step), so a locked table fails the step instead of holding the odds beat. It never raises; an unpublished day, a failed request, a malformed document or a
database error is reported in its result and changes no row.
`scripts/collect_odds.py` runs it after every odds beat and after the game
lines step, each in its own guard and each bounded at 30 s (the `*/5 * * * *`
odds cron, whatever `ODDS_API_ENABLED` says), so a lineup confirmed about 30
minutes before tip is stored within about five minutes. Staging runs no
collectors, so staging stores no lineups.

`TeamLineupRepository.read` serves the rotation team view's `lineup`: the
team's first non-postponed Event Catalog game on the asked Eastern day (or from
today on), and its stored row only when the row's date is that game's Eastern
date, so a moved game is not served an old lineup. The request never fetches
the feed.

### Stored game context (crf04/statsplus#466)

`game_contexts` heads one Event Catalog game and `game_context_teams` holds one
row per team in it (migration 086, `app/models/game_context.py`): rest before
the game, Season and Last 10 pace and offensive, defensive and net ratings with
their game counts, and the last five results. `GameContextRepository.refresh`
(`app/services/game_context.py`) recomputes every eligible game of a season
(not Preseason, All-Star or postponed) from the Canonical Game Ledger's final
games strictly before the game's Eastern date and the Event Catalog's schedule,
in one transaction. It writes only the games whose values changed, keeps
`computed_at` on the rest, and deletes the rows of a game that left the
schedule, so a rerun reports every game `unchanged`. It calls no provider.
`scripts/game_context_refresh.py` runs it nightly in the `ledger-refresh`
service after the ledger and rotation steps, and by hand for an earlier season.
`MatchupService` reads the two rows per game as `game_context`, on the
request's own connection, and computes nothing.

### Stored game lines (crf04/statsplus#493)

`game_lines` (migration 087, `app/models/game_lines.py`) holds one row per Event
Catalog game: the home team's spread, the total, the sportsbook ESPN names, the
ESPN event id and `read_at`. `game_lines.collect` (`app/services/game_lines.py`)
reads ESPN's scoreboard
(`site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=`) once
for the current Eastern date, with a 5 s connect and 10 s read timeout and a
15 s deadline on the whole read (the request runs on a daemon thread the step
stops waiting for), and takes `competitions[0].odds[0]` of every game whose
state is `pre`. A line is stored only when both `spread` and `overUnder` are
finite numbers, the total is positive, and `details` ("NY -15.5", or
"EVEN"/"PK" with a zero spread) does not contradict the spread. ESPN's
abbreviations are mapped to NBA tricodes (NY, GS, SA, NO, UTAH, WSH, PHO) and
each line is matched to the single non-postponed Event Catalog game on the same
Eastern date between the same two teams, either way round; anything else is
reported `unmatched`. A matched row is inserted or rewritten with the new
`read_at` in one upsert that keeps a stored row read at the same time or later
(counted `stale`), so overlapping runs that finish out of order never move a
line back; a started game, or one ESPN shows no line for, is not written, so it
keeps its last pre-tip line. On Postgres its transaction sets a five-second
`lock_timeout` and `statement_timeout` (`bound_postgres_transaction`), so a
locked table fails the step and no abandoned transaction outlives its run by
more than five seconds. `scripts/collect_odds.py` runs it after every odds
beat in the `odds-collector` cron (every five minutes); a failure prints
`game_lines failed: ...` and never changes the exit code. The Matchup reads the
row as `game_context.game_line` and never calls ESPN; the favourite and implied
totals are computed from the stored spread and total on read.

### Player tracking (crf04/statsplus#349)

`player_game_tracking` (migration 078, `app/models/player_tracking.py`) holds
NBA.com rebound chances (total, offensive, defensive) and potential assists per
(game, player), plus, since migration 092 (crf04/statsplus#564), the other
values the same two calls return (touches, passes, secondary and free-throw
assists, assist points created, contested, uncontested and rim-defended shots,
distance and speed), all nullable, with the season, game date and fetch time. It is a
plain table outside the publication pipeline: tracking arrives separately from
the box score and can lag it by hours, so it never holds up or alters ledger
checksums or publications. `StoredGameLogsSource` joins it onto game-log rows by
(game, player) when Game Logs is read; no stored row serves `null`, never `0`.
Game Logs responses are not cached, so a row gains its values on the first read
after collection (only the link-preview card facts cache for an hour).

`app/providers/nba_tracking.py` fetches `boxscoreplayertrackv3` (one call per
game) and the `leaguedashptstats` Passing day feed (one call per game day) with
`nba_api`'s `STATS_HEADERS`, retrying empty bodies and timeouts. The `Rebounding`
day feed is not used: it omits every player with 0 rebounds.
`PlayerTrackingCollectionService` collects each completed regular-season Event
Catalog game with no stored rows, oldest first, and stores a game only once both
feeds have published for it (the box score has a player with minutes and the day
feed lists one of them); otherwise the game is reported as `not_published` and a
later run retries it. Each unsuccessful attempt is remembered in `player_tracking_attempts` (also migration 078); candidates run never-tried first, then least recently tried, so games whose tracking never publishes cannot starve newer ones under `--max-games`. `replace_game` takes a per-game Postgres advisory lock, so a backfill overlapping the cron serializes instead of raising a duplicate key. A player missing from the day feed stores
`potential_ast = NULL`. `PlayerTrackingRepository.replace_game` rewrites one game
in a single transaction and writes nothing when the values are unchanged, so
reruns leave identical rows. `scripts/tracking_refresh.py` is the nightly step
(`railway.tracking.json`, 10:30 and 14:30 UTC) and the season backfill;
`--refill` re-reads stored games that hold none of migration 092's values.

### Season player stats (crf04/statsplus#277)

`player_season_stats` (migration 074, `app/models/player_season_stats.py`) holds
NBA `LeagueDashPlayerStats` Base totals and Advanced stats, one row per player
per season and season type, keyed `(season, season_type, player_id)`; the
advanced columns are nullable. It is a plain table outside the publication
pipeline: `scripts/load_player_season_stats.py` fetches a season through
`NBAStatsAdapter.fetch_player_totals_stats` and `fetch_player_advanced_stats`,
joins them on `PLAYER_ID` (a Base player with no Advanced row stores nulls), and
`PlayerSeasonStatsRepository.replace_season` deletes and rewrites that season in
one transaction, so a rerun leaves the same rows and a failed or malformed fetch
of either call (no rows, a missing column, a repeated player) writes nothing.
NBA's percent-scaled `TM_TOV_PCT` is stored divided by 100 so every `*_pct` is a
0-1 fraction. `PlayerSeasonStatsService` serves `GET /api/players/season_stats`,
deriving every per-game value and shooting percentage from the stored totals and
serving the advanced values as stored.

## Schema maintenance

Application-owned tables are versioned by `app.migrations.run_migrations` and
the `scripts/migrate.py` command. Migration 004 adds the canonical
`athlete_catalog` and `athlete_catalog_freshness` tables. A fresh or existing
application database can
be created or upgraded with an explicit `--database-url` argument or
`DATABASE_URL`; the CLI has no database-file fallback and fails if neither is
provided. Rerunning the command is idempotent because applied versions are
recorded in `schema_migrations`. PostgreSQL migration runs acquire one
transaction-scoped advisory lock before inspecting or changing the migration
table. Status output masks database passwords.

Production Gunicorn workers never run migrations from `create_app()`. Railway
owns the deployment boundary: each database-backed service runs
`python scripts/migrate.py` as a pre-deploy command (recorded in
`railway.web.json` and set on the service instance, because a root
`railway.json` would also impose the web `/health` healthcheck on the non-HTTP
workers and fail their deploys), and a nonzero result prevents the new application
workers from starting. Local and test app factories retain automatic schema
initialization for their disposable databases. Migration 031 idempotently
recreates the five Canonical Game Ledger tables from migration 024, repairing
the production drift caused by the former concurrent worker-startup path.

The pre-deploy command must run in the built deploy image so bare `python`
resolves to the interpreter that already has SQLAlchemy and psycopg2 installed,
and `DATABASE_URL` must be present in the pre-deploy context; otherwise
`scripts/migrate.py` cannot import `app.migrations`' dependencies or resolve a
target and exits non-zero. `scripts/migrate.py` is fail-closed by construction:
`argparse` exits 2 when no target is supplied, and any exception from
`run_migrations` propagates out of `main` (never a zero status), so a failed
migration exits non-zero and Railway does not promote the release. Its output
is the retrievable deploy-log record of the outcome — either
`Applied N migration(s) to <url>: ...` or `Database is already up to date at
version N: <url>` with the password redacted.

Because a pre-deploy step can still be skipped, misconfigured, or edited after
a release (the exact 45-vs-046 drift that motivated issue #189, whose root
cause is not confirmable from the repository and remains the operator's to
read from a real pre-deploy log), `create_app()` runs a boot-time schema-drift
guard (`app.startup_schema_guard.verify_schema_is_current`) as a fail-closed
backstop. Before serving, it compares the live schema head (max `version` in
`schema_migrations`) with the code's expected head
(`max(m.version for m in MIGRATIONS)`): if the database is strictly behind, it
raises `SchemaBehindError` so the worker fails to boot, the Railway healthcheck
fails, and the behind-schema release is not promoted. A database at or ahead of
the expected head boots normally, so a mid-rollout worker running older code
against a newer schema is never blocked. The guard is deliberately narrow — it
is inert for the local/testing environments, the read-only demo fixture, and
any database that records no migration head (the offline test suite's
mock-engine app factories) — so it engages only for a real, non-demo,
non-testing deployment database. The emergency override `ALLOW_SCHEMA_DRIFT=true`
downgrades the fatal error to a loud warning; it defaults to enforcing and
should be removed once the schema is migrated.

Recovery from drift: run `python scripts/migrate.py` with `DATABASE_URL` set to
the affected database (or pass `--database-url`); it applies the pending
migrations idempotently and prints the resulting head. Then redeploy so the
boot guard passes. The Railway service settings cannot be changed from this
repository; the operator must confirm the `statsplus-backend` production deploy
manifest keeps `preDeployCommand: "python scripts/migrate.py"` (asserted by
`tests/test_railway_config.py`) running fail-closed in the built environment.

Migration 005 creates the writable `event_catalog` and
`event_catalog_refreshes` tables. Migrations are applied in order. Event
refreshes upsert by NBA game ID in one transaction without replacing the
table; omitted historical rows remain available and replacement IDs remain
distinct. Provider event mapping state is owned by migration 008 below, and
provider-athlete mapping state by migration 006. Event freshness is
independent from Athlete Catalog freshness and defaults to 72 hours through
`EVENT_CATALOG_MAX_AGE_HOURS`. Operators use
`scripts/refresh_event_catalog.py` with one or more explicit seasons; each
season is independent and the command exits nonzero if any season fails.

Migration 006 creates the provider athlete mapping, append-only decision,
decision candidate, and durable rejection tables. Migration 007 adds
`athlete_mapping_decision_contradictions`, the typed evidence a fail-closed
observation contradicted itself over, keyed by decision and ordered by the same
deterministic evidence order the conflict was recorded in; the decision itself
carries only the representative evidence, so without those rows the rest of the
contradiction would be missing from history and the conflict queue. Those rows
are `ON DELETE CASCADE` children of the decision, and SQLite ignores declared
foreign keys unless `PRAGMA foreign_keys` is set per connection, so
`app.utils.db` registers one SQLAlchemy `connect` listener on the `Engine`
class that sets the pragma on every SQLite DBAPI connection in the process —
including engines scripts and tests build directly, because referential
integrity is a property of the schema rather than of one caller's engine. The
listener recognizes the SQLite driver connection by type and does nothing for
PostgreSQL, which enforces its own constraints. Operators
use
`scripts/athlete_mappings.py` for
read-only listing, dry runs, audited approve/override/reject/clear actions,
and history. `list` reports current mappings, active rejections, every
identity whose latest decision is still unresolved, with the candidates an
operator has to choose between, and the `conflicts` review queue of identities
whose current state is a mapping conflict. `history` and the conflict queue
report each decision's `contradictory_evidence` alongside its candidates, so an
operator reviews everything the markets asserted rather than the one evidence
the conflict happened to be recorded on. These commands require an
explicit writable database URL and never contact a provider.

Migration 008 creates the provider event mapping, append-only decision,
decision candidate, decision contradiction, durable rejection, and per-identity
lock tables (`provider_event_mappings`, `event_mapping_decisions`,
`event_mapping_decision_candidates`,
`event_mapping_decision_contradictions`, `event_mapping_rejections`, and
`event_mapping_locks`). Its database checks mirror migration 006's for the event
vocabulary: the closed mapping-state set (`ambiguous`, `auto`,
`manual_approved`, `manual_override`, `mapping_conflict`, `rejected`,
`replacement_pending`, `unmatched`), the closed decision-state set, active-state
coherence — only `auto`, `manual_approved`, and `manual_override` may be active
— cleared-rejection coherence, and conflict-column coherence, so a row that has
left `mapping_conflict` may not keep naming a conflicting game. The boolean
literals are `true`/`false`, so the checks are valid on PostgreSQL as well as
SQLite, and the candidate and contradiction rows are `ON DELETE CASCADE`
children of their decision, each keyed by it and ordered by the deterministic
evidence order the observation was recorded in. Migration 008 is applied by
model-driven creates, so re-running it is a no-op on a database that already
has the tables. `tests/integration/test_postgres.py` exercises the schema, the
cascade, the savepoint/row-lock concurrency, and the idempotency and manual
precedence rules against a real PostgreSQL database when `TEST_DATABASE_URL` is
set, and is skipped otherwise so the default suite stays offline.
Operators use `scripts/event_mappings.py` for read-only listing, dry
runs, audited approve/override/reject/clear actions, and history, with the same
writable-URL requirement and no provider contact; the command builds the
catalog read seam with a provider that refuses every call, so it is offline by
construction.

Migration 012 creates the raw window-aware team matchup tables described
above after migration 011's canonical player game logs. Migration tests pin
that order and exercise a fresh apply plus an idempotent rerun.
Migration 013 then creates the Season player Diet fact and observation tables.

The tracked `nba_play_types.db` file is a public read-only fixture. Run
`scripts/validate_demo_db.py` to check its required tables and columns without
opening it for writes. Migration 009 creates the surface-keyed
`stats_refreshes` completion records; migration 010 creates Player Pool
snapshots; migration 011 creates normalized phase-aware player-game-log facts
and their season freshness record.
Migration tests must use a temporary database, and the validator must not be
used to repair the fixture.

## Test seams

- App and route behavior: use the `app` and `client` fixtures in `tests/conftest.py`.
- Route/service interaction: replace methods on the dependency graph supplied
  through the `DEPENDENCIES` app-factory override.
- Provider failures: raise the relevant `requests` timeout/error from a patched service or endpoint constructor.
- Provider response contracts: run the recorded fixtures in `tests/fixtures/nba_stats` and `tests/fixtures/pbp_stats` through the production parse seams (`parse_recorded_game_logs`, `parse_recorded_player_roster`, `parse_recorded_schedule`, `PBPTotalsAdapter.parse_totals`, `PBPGameLogAdapter.parse_game_logs`, `PBPGameLogAdapter.parse_game_stats`) with no network.
- Player Diet provider contracts: run `tests/fixtures/player_diets/` through
  `parse_recorded_player_diet` and
  `PBPTotalsAdapter.parse_player_diet_totals`; these fixtures pin canonical
  player IDs and raw Season share, volume, and game fields without network.
- DFS provider contracts: run each Dabble, PrizePicks, Underdog, Kalshi, Polymarket,
  and Novig adapter against its recorded fixtures through `get_snapshot`; the shared
  compliance suite verifies the same immutable `ProviderSnapshot` boundary for
  all of them.
- `PBPTotalsAdapter.parse_totals` validates the operation-specific columns
  consumed by the existing PBP Season publication/assist transforms. The #57
  rolling matchup path separately requires `TeamId`, `SecondsPlayed`, and
  `GamesPlayed`, so exact Last-15 publication fails closed on absent identity,
  denominator, or game-count evidence without widening the shared Season
  parser contract. A nonempty row set missing a Season-required column is a
  malformed provider response; an empty result is materialized with that
  declared schema so refresh publication cannot replace a valid table with a
  schema-less frame.
- Live provider contracts: `tests/live/test_provider_contracts.py` hits the real providers and is excluded from the default gate by the registered `live` marker (`addopts = -m "not live and not integration"`). Opt in with `LIVE_CONTRACT_TESTS=true` plus `-m live`. The `integration` marker is excluded the same way and needs a disposable Postgres named by `TEST_DATABASE_URL` (see "Postgres integration tests" in the README).
- Parser behavior: use the bundled SQLite data and patch static NBA lookups when the parser needs a deterministic team list.
- LLM behavior: inject or mock the OpenAI client; the default suite must not require an API key.

`./scripts/check.sh` is the local gate and the CI test gate; CI also runs a Postgres 16 `integration` job (`pytest -m integration`) that `check.sh` skips.

## Known seams to improve incrementally

- The app-scoped dependency graph keeps app-factory isolation explicit while
  avoiding database, Redis, and parser initialization during route imports.
- The game-log request path is fully synchronous and bounded: the route
  parses query parameters into one typed `GameLogQuery`, and the service runs
  under Flask's threaded gunicorn model (`gunicorn.conf.py`: `WEB_CONCURRENCY` workers, default 8, times
  `GUNICORN_THREADS` threads, default 2). That path
  reaches no provider client: player logs and Team Filters come from durable
  publications, and a structural test walks the dependency graph and asserts
  an empty provider path list. Diet facts arrive
  through a read-only reader bound to the Diet repository, not the
  refresh-capable service that owns the adapters.  Wherever an NBA Stats call
  is made, it goes through
  `NBAStatsAdapter`, which applies a
  process-shared `threading.BoundedSemaphore` sized by
  `NBA_STATS_MAX_CONCURRENCY` (default 10) and shares the provider timeout from
  `NBA_STATS_TIMEOUT_SECONDS`.  All adapter instances using the same configured
  limit in one worker reuse that gate.
- The `NBA_STATS_MAX_CONCURRENCY` bound is per worker **process**, not global:
  all adapters in each worker share one gate, so worst-case provider
  concurrency is `workers × NBA_STATS_MAX_CONCURRENCY` (8 × 10 = 80 with the
  Procfile defaults). A true cross-process bound would need shared locking
  (e.g. Redis) and is intentionally out of scope; operators scale the bound and
  worker count together.
- `app.utils.db.get_engine()` applies `DatabaseSettings` pool configuration
  (`pool_size`, `max_overflow`, `pool_recycle_seconds`,
  `connect_timeout_seconds`) only to Postgres engines, so the worst-case
  Postgres connection count is `processes × (pool_size + max_overflow)` — with
  the default 8 gunicorn workers (`WEB_CONCURRENCY`) and the documented
  defaults, `8 × (3 + 4) = 56`; the pre-forking master closes the connections
  it opened while building the app before it forks the first worker. The whole
  deployment stays under 200: 56 web, plus at most 15 for the nightly (a bare
  `create_engine` pool of 5 + 10 overflow) and 7 for the collector, and the MCP
  server holds none (it reads through `/api`). Scale workers with that
  arithmetic: 25 workers is the ceiling (`25 × 7 + 22 = 197`).
  `create_app` alone sets `statement_timeout` (`WEB_STATEMENT_TIMEOUT_MS`,
  default 30000) on its engine's connections, and a cancelled statement
  answers `503 query_timeout`; the nightly, the collector and migrations never
  set it. Work that legitimately runs long inside a web worker is exempt: a
  connection checked out under `app.utils.db.statement_timeout_lifted` runs
  with `statement_timeout = 0` (one committed `SET` when the scope changes),
  and the scope covers every data-refresh job handler (`_run_claimed`) and
  every request on the `collection` (collector and `/admin/collection`) and
  `data` (`/api/data`) blueprints. It reaches only the calling thread, so a
  helper thread that issues statements would start limited; none does today.
  The job heartbeat stays limited because its statements are short. Scripts that call `create_engine` directly
  (`scripts/migrate.py`, `scripts/nightly_refresh.py`, and similar
  one-shot/operator scripts) are not governed by these settings.
- Several services catch broad exceptions and return sentinel values, which can hide provider-specific failures.
- The bundled provider-generated tables are validated as a public fixture; they
  are not application migration targets.

Keep these constraints visible when changing nearby code. Improve them behind tests in small slices instead of combining them with unrelated feature work.
