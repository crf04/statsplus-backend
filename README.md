# StatsPlus NBA Backend

Flask API for NBA player stats, game logs, team context, and natural-language stat queries. The backend exposes conventional REST endpoints and a hybrid natural-language parser that can turn prompts such as "Stephen Curry last 10 home games with 25+ points" into structured filters for the game-log API.

## What is included

- Flask app factory with blueprints for players, teams, games, data refreshes, health checks, users, and natural-language queries.
- Bundled SQLite demo database, `nba_play_types.db`, so the project can run immediately after install.
- NBA data integrations through the injectable, instrumented NBA Stats adapter
  (`nba_api` → `stats.nba.com`) and the shared-session PBP Stats adapter.
- Deterministic NLP parsing with spaCy, aliases, fuzzy matching, date parsing, and optional OpenAI fallback.
- Firebase Admin authentication for protected routes, with an explicit local-only bypass for credential-free development.
- Optional Redis-backed caching for NBA API responses.

## Prerequisites

- Python 3.11.9. The exact supported runtime is pinned in `runtime.txt` as `python-3.11.9`.
- A shell with virtualenv support.
- Optional: Redis if you want shared caching through `REDIS_URL`.
- Optional for read-only local exploration: Firebase Admin credentials. Protected and admin routes require Firebase unless the explicit local-only bypass is enabled.
- Optional: OpenAI API key if you want LLM fallback for harder NL queries.

## Setup

```bash
git clone https://github.com/crf04/statsplus-backend.git
cd statsplus-backend
./scripts/bootstrap.sh
source .venv/bin/activate
```

The bootstrap script creates `.venv`, installs the hashed, fully resolved `requirements-lock.txt`, and copies `.env.example` to `.env` when needed. It uses `uv` when available and falls back to Python's standard virtual-environment tooling.

`requirements.txt` includes the spaCy English model wheel used by the parser. If your environment blocks wheel installation from GitHub, install dependencies after allowing that download or install `en_core_web_sm` manually with `python -m spacy download en_core_web_sm`.

`requirements-lock.txt` is generated from `requirements-dev.txt` for Python 3.11.9. After changing either requirements input, regenerate it with `uv`:

```bash
uv pip compile requirements-dev.txt \
  --python-version "$(sed -n '1s/^python-//p' runtime.txt | tr -d '[:space:]')" \
  --generate-hashes \
  --output-file requirements-lock.txt
```

For a manual installation without the bootstrap script:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements-lock.txt
cp .env.example .env
```

## Configuration

The app loads `.env` automatically through `python-dotenv`. The authoritative
interface is the typed `RuntimeSettings` object; see
[docs/SETTINGS.md](docs/SETTINGS.md) for the complete model, environment
mapping, defaults, production validation, and current-season rule. These are
the most important variables:

| Variable | Required | Default or behavior |
| --- | --- | --- |
| `DATABASE_URL` | No | `sqlite:///nba_play_types.db` |
| `DATABASE_POOL_SIZE` | No | `3`; Postgres-only connection pool size |
| `DATABASE_MAX_OVERFLOW` | No | `4`; Postgres-only pool overflow above `DATABASE_POOL_SIZE` |
| `DATABASE_POOL_RECYCLE_SECONDS` | No | `300`; Postgres-only max connection age before recycling |
| `DATABASE_CONNECT_TIMEOUT_SECONDS` | No | `5`; Postgres-only `psycopg2` connect timeout |
| `WEB_STATEMENT_TIMEOUT_MS` | No | `30000`; Postgres `statement_timeout` on the web app's connections only (`0` disables); the nightly, the collector, migrations, data-refresh jobs and the collector and admin refresh/collection routes run without it. A cancelled statement answers `503 query_timeout` |
| `WEB_CONCURRENCY` | No | `8`; Gunicorn worker count |
| `GUNICORN_THREADS` | No | `2`; threads per Gunicorn worker |
| `PORT` | No | `5000` |
| `FLASK_DEBUG` | No | `1` in `run.py` |
| `LOG_LEVEL` | No | `INFO` |
| `SENTRY_DSN` | No | Unset, error reporting is off and `sentry-sdk` is never imported. When set, each Gunicorn worker starts the SDK after fork; unhandled exceptions and ERROR logs become events tagged `request_id`, with no bodies, cookies, `Authorization` headers or PII, and tracing sampled by `SENTRY_TRACES_SAMPLE_RATE` |
| `SENTRY_TRACES_SAMPLE_RATE` | No | Fraction of user requests traced, 0 to 1; default `0.05`. A value that is not a number in that range falls back to the default. Collector, health and internal routes are never traced |
| `SENTRY_ENVIRONMENT` | No | Event environment; falls back to `RAILWAY_ENVIRONMENT_NAME`, then `FLASK_ENV`. The release is `RAILWAY_GIT_COMMIT_SHA` |
| `OPENAI_API_KEY` | No | If absent, NL queries stay in NLP-only mode |
| `LLM_MODEL` | No | `gpt-5.4-mini` |
| `ENABLE_LLM_FALLBACK` | No | Enabled only when `OPENAI_API_KEY` is present |
| `LLM_CONFIDENCE_THRESHOLD` | No | `0.9` |
| `REDIS_URL` | No | If unavailable, caching falls back without blocking app startup |
| `TARGET_BACKTEST_CACHE_ENABLED` | No | `true`; the saved-Target Backtest result cache (#279) served from and written to Redis under the Publication generation key |
| `TARGET_BACKTEST_CACHE_TTL_SECONDS` | No | `86400`; TTL carried by every key the result cache writes |
| `TARGET_BACKTEST_PRECOMPUTE_BUDGET_SECONDS` | No | `180`; wall-clock cap on the `player_shooting_refresh` cron's result-cache precompute (#363), checked between Targets |
| `SLATE_EDGES_CACHE_ENABLED` | No | `true`; the `/api/games/slate/edges` response cache (#402) in Redis, keyed on the Publication generation and the slate's game states |
| `SLATE_EDGES_CACHE_TTL_SECONDS` | No | `300`; TTL of each cached edges response, which also bounds how long a stored injury or Player Pool change can go unseen |
| `ON_OFF_CACHE_ENABLED` | No | `true`; the `/api/on_off` PBPStats WOWY cache (#424) in Redis, keyed by team, season, on-set and off-set |
| `ON_OFF_CACHE_TTL_SECONDS` | No | `86400`; how long an entry is fresh. It is kept 7 days longer as the stale fallback for a failed fetch |
| `ON_OFF_MIN_INTERVAL_SECONDS` | No | `2`; minimum spacing between upstream PBPStats WOWY calls, shared across workers and the warm through a Redis key |
| `MATCHUP_CACHE_ENABLED` | No | `true`; the composed-Matchup cache (#422) in Redis shared by Target resolution and the slate edges, keyed on the Publication generation, season, game id, state and tip time, and the score settings |
| `MATCHUP_CACHE_TTL_SECONDS` | No | `300`; TTL of each cached Matchup, which also bounds how long a stored injury or Player Pool change can go unseen |
| `SNAPSHOT_REUSE_MAX_AGE_SECONDS` | No | `60`; how long a process reuses one captured Publication snapshot while the live generation is unchanged (#422); `0` captures on every request |
| `NBA_STATS_TIMEOUT_SECONDS` | No | `10`; timeout for `stats.nba.com` requests |
| `CORS_ALLOWED_ORIGINS` | Local default only; required in production | Comma-separated exact `http://` or `https://` origins; local default is `http://localhost:3000` and `http://localhost:5173` (the Vite dev server) |
| `NBA_STATS_MAX_CONCURRENCY` | No | `10`; process-shared bound for in-flight NBA Stats calls |
| `ATHLETE_CATALOG_FRESHNESS_DAYS` | No | `7`; TTL for the last successful explicit-season athlete catalog refresh |
| `NBA_CURRENT_SEASON` | No | Unset, collectors follow the calendar (the next season starts October 1) while reads follow the published season and the Slate its date's season; `YYYY-YY` pins the season every read and collector uses |
| `SLATE_SCHEDULE_MAX_AGE_HOURS` | No | `30`; freshness window for the nightly slate schedule surface |
| `PLAYER_GAME_LOG_MAX_AGE_HOURS` | No | `30`; maximum age for configured-current-season durable player-log reads |
| `PLAYER_GAME_LOG_MIN_ACTIVE_PLAYERS_PER_TEAM_GAME` | No | `5`; required positive-minute players for each team in a completed game |
| `MATCHUP_SCORE_MIN_GAMES` | No | `5`; Season player sample below this marks affected score cells thin |
| `MATCHUP_SCORE_<BASE>_MIN_VOLUME_PER_GAME` | No | `1` for play types, shot zones, and assist locations; `4` for shot types |
| `NBA_API_TIMEOUT_CONNECT` / `NBA_API_TIMEOUT_READ` | No | `10` / `30`; PBP Stats connect/read timeouts |
| `NBA_API_MAX_RETRIES` | No | `3`; retries for safe PBP Stats requests |
| `DFS_ENABLED_PROVIDERS` | Empty by default in local/test; production requires the variable explicitly | Comma-separated internal DFS provider registry (`dabble`, `prizepicks`, `underdog`, `kalshi`, `polymarket`, `novig`); an explicit empty value disables all providers |
| `DFS_BOARD_DEADLINE_SECONDS` | No | `15`, at most `15`; one absolute deadline for a request-time DFS board read |
| `PROJECTION_COLLECTION_BOARD_DEADLINE_SECONDS` | No | `45`; the projection collector's own board deadline. `PROJECTION_COLLECTION_LEASE_SECONDS` (`180`) must be at least this plus `90` |
| `DFS_PROVIDER_CONNECT_TIMEOUT_SECONDS` / `DFS_PROVIDER_READ_TIMEOUT_SECONDS` | No | `3` / `8`; DFS GET caps, reduced to remaining deadline |
| `DFS_COMPARISON_MAX_MARKETS` | No | `10000`; post-filter Comparison Board ceiling |
| `PROJECTION_ARCHIVE_MAX_MARKETS` | No | `10000`; independent pre-persistence ceiling for one normalized provider snapshot |
| `INJURY_REPORT_ENABLED` | No | `false`; the NBA official injury-report adapter exists only when this gate is true |
| `PROJECTION_ARCHIVE_READ_ENABLED` | No | `false` default; operator-controlled activation switch flipped on at cutover. Selects the sole database-only projection reader for Slate/Matchup/Selection (no legacy request-time fallback after the #110 cutover) and requires an application database with the archive schema |
| `PROJECTION_ARCHIVE_READ_PROVIDER` | No | Deprecated compatibility/default recorder identity (`dabble`); it never authorizes recording or enables reads/failure fallback. Historical reads still scan every supported archive-provider scope; only `DFS_ENABLED_PROVIDERS` authorizes application writes |
| `INJURY_REPORT_CONNECT_TIMEOUT_SECONDS` / `INJURY_REPORT_READ_TIMEOUT_SECONDS` / `INJURY_REPORT_DEADLINE_SECONDS` | No | `3` / `8` / `12`; connect/read caps per report GET (each also capped by the time left) and one absolute deadline for the whole newest-report search |
| `INJURY_REPORT_FAILURE_COOLDOWN_SECONDS` / `INJURY_REPORT_PROBE_DELAY_SECONDS` | No | `300` / `0.1`; after a failed search a worker makes no new request for the cooldown, and probes within one search are paced |
| `FIREBASE_ADMIN_DISABLED` | No | `false`; local/test-only credential bypass, rejected outside those environments |
| `FIREBASE_SERVICE_ACCOUNT_PATH` | No | Path to local Firebase Admin JSON |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | No | Inline service-account JSON for hosted deploys |
| `FIREBASE_PROJECT_ID`, `FIREBASE_PRIVATE_KEY`, `FIREBASE_CLIENT_EMAIL` | No | Alternative Firebase credential form |

Never commit `.env`, Firebase service-account JSON, OpenAI keys, database dumps containing private users, or provider credentials.

The internal DFS board loads the reviewed statistic definitions from
`app/config/statistic_catalog.yaml` during dependency assembly. The immutable
catalog supports full-game points, rebounds, assists, three-pointers made,
steals, blocks, turnovers, PRA, PA, PR, RA, STKS, FGA, FG3A, FG2A, FTA, FTM,
FGM, and FG2M. Unknown, period-specific, and
provider fantasy labels remain visible as unmapped evidence; they are not
silently compared. Invalid catalog schema or conflicting mappings fail startup.

## Demo database

`nba_play_types.db` is intentionally tracked for public demos and local onboarding. It should contain public NBA-derived data only. The local `users` table is created by the app and should not be populated with real user data in public snapshots.

The default SQLite URL is relative to the repository root, so run commands from the project directory unless you set an absolute `DATABASE_URL`.

## Database schema and migrations

Application-owned tables are managed by repeatable migrations. Create a fresh
schema or upgrade an existing application database by passing an explicit
database URL or setting `DATABASE_URL`:

```bash
python scripts/migrate.py --database-url sqlite:////tmp/statsplus.sqlite3
# Or: DATABASE_URL=sqlite:////tmp/statsplus.sqlite3 python scripts/migrate.py
```

The migration command has no database-file fallback: it fails when neither
target is provided. It also rejects the tracked `nba_play_types.db` fixture as
a read-only demo database. Status output preserves the non-secret parts of a
URL while masking its password.

Running the command again is safe; applied versions are recorded in the
`schema_migrations` table. PostgreSQL runs take a transaction-scoped advisory
lock, so overlapping deploy jobs cannot apply the schema concurrently. Keep
migration databases disposable in tests.

Production application workers do not run migrations during Flask startup.
Railway runs `python scripts/migrate.py` once as its pre-deploy command and
only starts the new deployment after that command succeeds. Migration 031
repairs databases where migration 024 was recorded but its five Canonical Game
Ledger tables were lost during a concurrent startup race. Migration 032 adds
the immutable complete-PBP-row evidence archive
(`canonical_game_ledger_raw_rows`) and a `raw_checksum` on the canonical game
row for every accepted game; existing canonical reads are unchanged.

Refresh one or more explicit seasons into the writable canonical event catalog
with (repeat `--season` as needed):

```bash
python scripts/refresh_event_catalog.py \
  --database-url sqlite:////tmp/statsplus.sqlite3 \
  --season 2025-26 \
  --season 2024-25
```

Each season is fetched and published independently in one atomic upsert, and
the command exits nonzero if any season fails; it does not run a worker or
timer. Set `EVENT_CATALOG_MAX_AGE_HOURS` to change the default 72-hour
freshness window. For offline verification, pass `--fixture` with a recorded
`ScheduleLeagueV2` JSON payload.

### Railway Nightly Refresh

Configure a separate Railway cron service from this repository with the same
`DATABASE_URL` as the API and this start command:

```bash
python scripts/nightly_refresh.py --hosted-only
```

Set its Cron Schedule to `0 10 * * *`. Railway evaluates cron expressions in
UTC, so this runs at about 5:00 AM Eastern during standard time and 6:00 AM
during daylight time. Railway schedules are not timezone-aware; use `0 9 * * *`
instead if the deployment prefers 5:00 AM during daylight time (4:00 AM during
standard time), or change the UTC hour seasonally for an exact 5:00 AM ET run.

The Railway command runs two independent, retried steps. The metadata step
refreshes the remaining legacy player metadata through the activation-aware
`update_all_data` path after preflighting the four replacement streams
(`player_per36`, `exact_shot_zones_opponent_season`, `exact_shot_zones`, and
`assist_locations_season`); a disabled, missing, or unreadable stream fails the
step closed before any provider is called, so it publishes only the offline
`player_information` list and never constructs or calls the NBA Stats adapter.
The player-log step runs the PBP-backed durable player-game-log refresh. It
reads the already governed Event and Athlete Catalogs from Postgres and never
constructs or calls the NBA Stats adapter, because hosted Railway egress cannot
reliably reach `stats.nba.com`. NBA-owned catalogs and statistical surfaces are
collected by the residential collector.

After both steps it runs projection archive retention once
(`ProjectionArchiveRetention.run_nightly`). Retention skips until an operator's
`scripts/projection_retention.py --execute` run of the current retention policy
version has succeeded (see
[docs/PROJECTION_RETENTION_OPERATIONS.md](docs/PROJECTION_RETENTION_OPERATIONS.md)),
and its failure is logged without changing the exit status. For 2026-27 and
later it then names any started game with no closing quotes on stderr, with the
`scripts/backfill_closing_lines.py --season` command that buys it; the check
reads only and never changes the exit status.

Running the command without `--hosted-only` retains the legacy operator mode.
That mode runs six named current-season steps in this exact order: stats
tables, Event Catalog schedule, Athlete Catalog, durable player game logs,
Season player Diet facts, then internal Season/exact-team-Last-15 matchup facts.
If a step fails, later steps in that attempt do not run and the whole unit
starts over once. A failed Athlete Catalog therefore never suppresses the
required schedule refresh that precedes it, while player logs remain untouched.
The player-log step uses PBP per-game observations and publishes both phases
and current freshness atomically.
The player-Diet step makes exactly 16 league-wide Season calls: 11 offensive
player Synergy play types, three `LeagueDashPlayerPtShot` GeneralRange calls,
one `LeagueDashPlayerShotLocations` call, and one PBP player-totals call. It
never fans out by player and has no request-time provider fallback.
After the single retry the process exits nonzero and names the failed step;
success exits zero. Each owning service preserves its prior publication on
failure. The two matchup windows publish together. Matchup reads distinguish
each surface's last fact-bearing scope and retrieval time from the newest
availability observation, so a failed same-day rerun cannot make older facts
look newly retrieved. The admin `POST /api/data/update_database` path uses the
same stats publication service and remains the manual backstop.

Current-season player-log reads require the named Nightly stats observation to
remain within `PLAYER_GAME_LOG_MAX_AGE_HOURS` (30 hours by default). Historical
season backfills retain independent season freshness and are not hidden when
the current observation expires.

Early in a season, the same successful unit publishes Season facts and an
explicitly missing Last-15 observation until every team has 15 governed
completed games; it never substitutes a shorter or mixed-phase window.
An incomplete governed 30-team catalog is also recorded as a fact-free missing
observation without failing the Nightly unit. Failed or incomplete surface
observations do not replace the most recent usable facts.

Validate the bundled fixture without changing it:

```bash
python scripts/validate_demo_db.py
```

### Residential NBA Collector

The pull-only Residential Collector is a separately installable command. It
does not start Flask, import routes, accept a database URL, or retain a
provider response. It exchanges a short-lived Railway token, executes only
authorized unexpired work, writes normalized gzip envelopes to a bounded
SQLite Outbox, and deletes each item only after a matching durable receipt.

```powershell
python -m pip install .
python -m statsplus_collector validate-config
python -m statsplus_collector status
python -m statsplus_collector run
```

Production runs it as the `nba-collector` Railway cron through a residential
proxy; see "Railway cron service" in
[docs/RESIDENTIAL_COLLECTOR.md](docs/RESIDENTIAL_COLLECTOR.md). That document
and the PowerShell scripts under `scripts/` also cover the retired Windows
Task Scheduler fallback: installation,
conditional recovery, staged upgrade, rollback, Credential Manager setup, and
Historical Rehearsal probes. The machine secret is never committed or stored
in `.env`, the Outbox, release metadata, or diagnostics.

The validator checks the required public tables and columns and fails if the
`users` table contains records.

Refresh the canonical athlete catalog from an operator or deployment process
for explicit seasons. The command requires a writable database target and
never uses the bundled demo database or a wall-clock season default:

```bash
python scripts/refresh_athlete_catalog.py \
  --database-url sqlite:////tmp/statsplus.sqlite3 \
  --season 2024-25 --season 2025-26
```

`AthleteCatalogService.get_catalog()` and `get_freshness()` read the persisted
season rows and independent success/failure metadata. Provider or publication
failures preserve the last successful catalog. The command prints each
season's outcome and exits nonzero if any requested season fails.

Provider athlete identity is resolved conservatively from typed DFS evidence
and the requested season's active canonical catalog. Inspect or operate the
durable mapping state with the offline operator CLI:

```bash
python scripts/athlete_mappings.py list \
  --database-url sqlite:////tmp/statsplus.sqlite3
python scripts/athlete_mappings.py dry-run \
  --database-url sqlite:////tmp/statsplus.sqlite3 \
  --provider prizepicks --provider-athlete-id pp-123 \
  --season 2024-25 --name "Nikola Jokic"
```

Automatic decisions are idempotent and retain provider name/team evidence.
`list` also reports every provider identity whose latest decision is still
ambiguous, inactive-only, unmatched, or team-conflict, together with the
canonical candidates that observation could not choose between, so unresolved
evidence is visible instead of silently dropped. A later automatic or operator
decision removes the identity from that list. An identity the board can no
longer place — its canonical athlete is not active for the requested season,
the season lists two athletes with that exact name, or the season no longer
lists the mapped athlete at all — is also withdrawn from board comparisons: its
mapping becomes `inactive_only`, `ambiguous`, or `unmatched` and inactive while
keeping the canonical player it was mapped to, and a later unambiguous
observation of the same athlete maps it back. A further withdrawal for a
different reason updates that state, so the row always says why the identity is
out of comparisons now; a withdrawal that names the reason already recorded
changes nothing. Unmatched evidence that withdrew a claim queues the athlete
that disappeared as its candidate, which is what distinguishes it from an
ordinary unmatched observation of an identity that never had a claim. Because a mapping conflict is
inactive and is not one of those observations, `list` reports it in a separate
`conflicts` review queue that names the provider identity and its evidence, the
approved or established canonical side, the conflicting candidate, and the
decision that recorded the conflict — everything an approve, override, or
history command needs. Approving or overriding the identity empties the queue.
Manual approve, override, reject, and
clear commands require `--operator` and `--reason`; approve and override
accept the same `--name` and `--team-*` evidence options as `dry-run` and
retain them on the mapping and in the audit log. Rejected identities stay
suppressed until cleared. The CLI is
read-only with respect to providers and rejects the bundled demo database.
Read-only commands never run migrations; initialize or upgrade the writable
schema explicitly with `python scripts/migrate.py` first.

Provider event identity is resolved the same way, from canonical home and away
teams plus schedule proximity to the canonical event catalog. Inspect or operate
the durable mapping state with its own offline operator CLI:

```bash
python scripts/event_mappings.py list \
  --database-url sqlite:////tmp/statsplus.sqlite3
python scripts/event_mappings.py dry-run \
  --database-url sqlite:////tmp/statsplus.sqlite3 \
  --provider underdog --provider-event-id ud-123 --season 2025-26 \
  --starts-at 2025-10-23T00:00:00+00:00 \
  --home-team-abbreviation LAL --away-team-abbreviation SAS
```

An event maps automatically only when both canonical teams are identified in the
orientation the provider reported and exactly one scheduled NBA game sits within
`EVENT_MAPPING_MATCH_WINDOW_HOURS` (default six, boundary included) of the
reported start time. Two equally near games are `ambiguous`, none is
`unmatched`, and a matchup label is retained as evidence rather than parsed into
teams. A market with teams and a start time but no provider event ID is matched
for the current board and reevaluated on the next read; it never receives a
fabricated durable identity, so nothing is stored for it. When the schedule
stops listing the game an identity was mapped to, the mapping becomes
`replacement_pending` and keeps that game while the queue names every nearby
replacement — a replacement NBA game ID never inherits the mapping, and an
ambiguous replacement stays unresolved until an operator approves one. Later
evidence naming a different scheduled game, or contradicting a governed manual
decision, reports `mapping_conflict` and stops the mapping pending review, while
a reschedule inside the window is the same game. Missing or over-age event
catalog data leaves the normalized markets visible with no event comparison
identity and records nothing. `list`, `dry-run`, `approve`, `override`,
`reject`, `clear`, and `history` behave exactly as the athlete commands do,
including the `unresolved` and `conflicts` review queues, the `--operator` and
`--reason` requirements, and the retained provider evidence
(`--canonical-event-claim`, `--label`, `--starts-at`, `--status-label`, and the
`--home-*`/`--away-*` team options). A conflict reports every evidence the
markets asserted, not only the one it was recorded on.

## Run locally

```bash
source .venv/bin/activate
python run.py
```

The API listens on `http://localhost:5000`.

Useful smoke checks:

```bash
curl http://localhost:5000/api/health/db
curl http://localhost:5000/api/players
curl "http://localhost:5000/api/teams/stats?team=Los%20Angeles%20Lakers&category=Traditional"
```

`GET /api/health/nba-api` checks `stats.nba.com`; `GET /api/health/pbp-api`
checks `api.pbpstats.com`; and `/api/health/detailed` reports both providers
under distinct `nba_api` and `pbp_stats` keys. These endpoints can fail if the
network or either upstream API is unavailable.

The app factory assembles one `ApplicationDependencies` graph containing the
database, cache, provider adapters, services, durable refresh coordinator, and
health service. Routes resolve those injected objects from the active app;
tests can replace the graph with the `DEPENDENCIES` override. CORS uses exact
origins from `CORS_ALLOWED_ORIGINS` (with `http://localhost:3000` and `http://localhost:5173`, the Vite
dev server, as the local defaults); production requires an explicit allow-list.

Every response carries an `X-Request-ID` used to correlate a request, its
provider calls, and its logs; safe inbound values are echoed, otherwise one is
generated. Every call to `stats.nba.com` (via `nba_api`) and
`api.pbpstats.com` is recorded as one sanitized provider event with outcome,
duration, retry count, cache status, and HTTP status — operator counters and
recent events are available on the admin-only `GET /api/data/telemetry`.

Live requests to `stats.nba.com` use a 10-second timeout by default; override it
with `NBA_STATS_TIMEOUT_SECONDS` when needed. Log Workspace game-log requests
do not make those live calls: they read the active durable publication and
return the normal empty result when complete, valid coverage is unavailable.

`NBA_STATS_MAX_CONCURRENCY` bounds in-flight NBA Stats provider calls per
worker process: all adapters in one worker share the configured gate, while
each Gunicorn worker has its own gate. The maximum calls the whole application
can issue at once is workers × `NBA_STATS_MAX_CONCURRENCY` (the Procfile runs
`WEB_CONCURRENCY` workers, default 8, so up to 8 × the bound). This is a per-process bound, not a
cluster-global lock.

Application failures use a documented structured JSON error response with
stable category codes, including `invalid_input`, `resource_not_found`,
`provider_unavailable`, `authentication_required`, `invalid_token`, and
`forbidden`. See the [API error contract](docs/API_DOCUMENTATION.md#error-responses)
for statuses and examples; internal exception details are logged but not
returned to clients.

## Authentication behavior

The code uses Firebase ID tokens in `Authorization: Bearer <token>` headers.

- Protected routes fail closed when Firebase Admin is unavailable (`503 Service Unavailable`). Requests without a valid Firebase ID token receive `401 Unauthorized`.
- Protected routes include `GET /api/games/matchup`, `GET /api/games/game_logs`, `POST /api/nl-query`, `GET /api/diet/baselines`, `GET /api/teams/<tricode>/season-minutes`, and most `/api/user/*` routes. `GET /api/games/slate`, `/slate/edges`, `/ladder` and the `preview.png` routes are anonymous (see [API_DOCUMENTATION.md](docs/API_DOCUMENTATION.md#authentication)).
- Admin routes include `/api/user/admin/stats`, all `/api/data/*` endpoints, `PUT /api/players/fetch`, `/api/admin/*`, `/api/admin/collection/*`, and `GET /api/health/{nba-api,pbp-api,pbp-stats,detailed}`. They require a verified Firebase ID token with one of these custom claims: `admin=true`, `role=admin`, or `roles` containing `admin`.
- For local, credential-free development only, set `FLASK_ENV=development` and `FIREBASE_ADMIN_DISABLED=true`. This explicit bypass uses a synthetic `dev-user`, is rejected outside development/tests and in production, and must not be enabled in a deployed environment. On a non-demo database it provisions a `users` row for `dev-user` once per process (so Target writes satisfy `targets_firebase_uid_fkey`); the public read-only demo fixture is never written.
- Player and team read routes remain optional-auth. `POST /api/user/activity/ping` also remains optional-auth.

## API examples

Base URL:

```text
http://localhost:5000/api
```

Players:

```bash
curl http://localhost:5000/api/players
curl "http://localhost:5000/api/players/profile?player_name=LeBron%20James&category=Playtypes"
```

Teams:

```bash
curl http://localhost:5000/api/teams
curl "http://localhost:5000/api/teams/stats?team=Los%20Angeles%20Lakers&category=Traditional"
```

Game logs:

```bash
curl "http://localhost:5000/api/games/game_logs?player_name=LeBron%20James&minutes_filter=25,48&location_filter=Home&self_filters[PTS]=25,60" \
  -H "Authorization: Bearer <firebase-id-token>"
```

When using the local-only bypass, set `FIREBASE_ADMIN_DISABLED=true` in `.env` instead of sending a token. Do not use that bypass outside local development.

Natural-language parsing:

```bash
curl -X POST http://localhost:5000/api/nl-query \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <firebase-id-token>" \
  -d '{"query": "Stephen Curry last 10 home games with 25+ points"}'
```

Admin data refresh endpoints:

```bash
curl -X POST http://localhost:5000/api/data/update_database \
  -H "Authorization: Bearer <firebase-admin-token>"
curl -X POST http://localhost:5000/api/data/fetch_players_with_teams \
  -H "Authorization: Bearer <firebase-admin-token>"
curl -X PUT http://localhost:5000/api/data/player_PBP \
  -H "Authorization: Bearer <firebase-admin-token>"
curl -X PUT http://localhost:5000/api/data/opponent_PBP \
  -H "Authorization: Bearer <firebase-admin-token>"
curl -X PUT http://localhost:5000/api/players/fetch \
  -H "Authorization: Bearer <firebase-admin-token>"
curl http://localhost:5000/api/data/fetch_playtypes \
  -H "Authorization: Bearer <firebase-admin-token>"
curl http://localhost:5000/api/data/jobs/<job_id> \
  -H "Authorization: Bearer <firebase-admin-token>"
curl http://localhost:5000/api/data/telemetry \
  -H "Authorization: Bearer <firebase-admin-token>"
```

Refresh endpoints schedule durable jobs: they return `202 Accepted` with a
`job_id`, and the refresh runs afterward; poll
`GET /api/data/jobs/<job_id>` (admin-only) for status. They call external
NBA/PBP APIs and may replace local tables. The bundled database is enough for
exploring read-only routes. Jobs are stored in the application database and
claimed with expiring leases by the app-scoped dispatcher, so queued work and
work abandoned by a crashed process can be recovered after restart. Operation
names and request IDs are persisted; executable handlers are registered at app
startup. `progress` moves through fetch/transform/publish phases and remains
safe to retry after a failed attempt. Execution is at-least-once: an expired
lease may rerun a handler. Every claim has an `attempt_count` fencing token;
the publisher renews that token inside the same database transaction as the
live-table swap, so stale attempts cannot overwrite a newer publication. This
fences publication but does not cancel provider calls that were already in
flight when the lease expired.

See [docs/API_DOCUMENTATION.md](docs/API_DOCUMENTATION.md) for endpoint details and [docs/NLP_SYSTEM.md](docs/NLP_SYSTEM.md) for the natural-language pipeline.

## Tests

Run the public test suite from the repository root:

```bash
python -m pytest
```

More verbose output:

```bash
python -m pytest -v --tb=short
```

Run the lint and test gate CI uses for its test jobs:

```bash
./scripts/check.sh
```

While iterating, run only the lint and tests the diff against `origin/master`
can affect (tests that import a changed module, directly or through `app/` and
`scripts/`). It falls back to the full suite when a change can reach tests in
ways imports do not show, such as `conftest.py`, test helpers or fixtures,
dependencies, configuration, or migrations. A changed doc or workflow file runs
the tests that name it:

```bash
./scripts/check-changed.sh
```

`./run_tests.sh` remains available when only pytest is needed.

### Postgres integration tests

CI also runs a Postgres 16 `integration` job (`pytest -m integration`,
`.github/workflows/tests.yml`) that `./scripts/check.sh` skips: the default
`addopts` exclude the `integration` marker, and those tests skip unless
`TEST_DATABASE_URL` is set. To run them locally against a throwaway database:

```bash
docker run --rm -d --name statsplus-pg -p 5432:5432 \
  -e POSTGRES_USER=statsplus -e POSTGRES_PASSWORD=statsplus \
  -e POSTGRES_DB=statsplus_test postgres:16
TEST_DATABASE_URL=postgresql+psycopg2://statsplus:statsplus@localhost:5432/statsplus_test \
  python -m pytest -m integration
docker stop statsplus-pg
```

`TEST_DATABASE_URL` is deliberately separate from `DATABASE_URL`: these tests
are destructive, so point it only at a disposable database. Under pytest-xdist
(`-n 4`, which CI uses) each worker creates and uses its own
`<database>_<worker>` copy on the same server, so parallel workers never share
a schema; see `pytest_configure` in `tests/conftest.py`.

Tests should not require real Firebase, OpenAI, Redis, or NBA network calls unless a specific test explicitly mocks or opts into that behavior.

Live provider-contract tests hit the real providers and are excluded from the
default gate (registered `live` marker). Opt in explicitly:

```bash
LIVE_CONTRACT_TESTS=true python -m pytest -m live
```

## Project map

```text
app/
  __init__.py              Flask app factory and blueprint registration
  routes/                  HTTP route handlers
  providers/               Injectable NBA Stats, PBP Stats, DFS and odds seams
  services/                Business logic, refresh queue, NL/LLM services
  services/nl_query/       Deterministic parser and typed query models
  models/                  SQLAlchemy models for the application schema
  config/                  Typed runtime settings, statistic catalog, aliases
  collector/               Residential collector package (pull-only, one-shot)
  domain/                  Pure domain rules (statistics, teams, freshness, taxonomies)
  utils/                   Auth, database, cache, date, and helper utilities
docs/
  ARCHITECTURE.md          Runtime interfaces, data sources, and test seams
  API_DOCUMENTATION.md     Endpoint reference
  NLP_SYSTEM.md            Natural-language query architecture
  SETTINGS.md              Runtime settings and environment variables
  RESIDENTIAL_COLLECTOR.md Residential collector operation
  DATABASE_FIRST_ACTIVATION.md  Activate, roll back, and clean up a Publication
  PUBLICATION_REPAIR_GROUPS.md  Atomic publication repair groups
  LEDGER_CORRECTION_OPERATIONS.md  Canonical ledger correction runbook
  MATCHUP_PARITY_OPERATIONS.md  Matchup materializer parity runbook
  PROJECTION_RETENTION_OPERATIONS.md  Projection archive retention runbook
  contracts/               Shared contract fixtures (Target statistic catalogue)
  agents/                  Issue-tracker and triage-label rules for agents
prompts/
  system_prompt_optimized.txt  Production prompt loaded by LLMService
tests/
  pytest suite
scripts/
  bootstrap.sh             Create the Python 3.11 development environment
  check.sh                 Run the authoritative Ruff and pytest gate
  check-changed.sh         Run Ruff and pytest on what the diff can affect
  migrate.py               Create or upgrade the application schema
  validate_demo_db.py      Validate the public demo database read-only
```

## Deployment notes

The included `Procfile` starts Gunicorn with the committed configuration:

```bash
gunicorn --config gunicorn.conf.py wsgi:app
```

`gunicorn.conf.py` runs `WEB_CONCURRENCY` workers (default 8) × `GUNICORN_THREADS` threads (default 2) (timeout 180 s, keep-alive 5 s,
recycling after 1000 ± 100 requests, bind `0.0.0.0:$PORT`) and preloads the app
in the master so workers share it copy-on-write. Because the app is built in
the master, an import or startup failure stops the whole server; see
"Pre-forking process model" in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### Deployment

- A merge to `master` deploys to the Railway `staging` environment: a
  twice-weekly copy of production with caching off and no collectors, behind the
  `staging.courtai.app` frontend.
- Production services deploy from the `production` branch. It is only
  fast-forwarded, on release, to a commit staging has already run, by the
  coordination repository's Nightly Release workflow
  (`crf04/statsplus` `.github/workflows/nightly-release.yml`), its only writer.
  Never push or force-push `production`, and never redeploy production in
  Railway by hand.

For production:

- Set `DATABASE_URL` to your managed database if you are not using SQLite.
- Run schema migrations before application workers start; Railway uses the
  `python scripts/migrate.py` pre-deploy command recorded in `railway.web.json`
  and set on each database-backed service.
- Set Firebase credentials so protected and admin routes enforce real tokens and claims.
- Keep `FIREBASE_ADMIN_DISABLED=false`; the bypass is accepted only in development/tests. Never enable it in a deployed environment.
- Set `OPENAI_API_KEY` only if LLM fallback should be enabled.
- Configure `REDIS_URL` if you want cache sharing across processes or instances.
- Rotate any credentials that were ever committed or shared outside your secret manager.
