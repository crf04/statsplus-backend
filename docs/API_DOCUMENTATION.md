# NBA Backend API Documentation

## Overview

This Flask API exposes NBA player, team, game-log, data-refresh, health, user, DFS Board, and natural-language query endpoints. The natural-language endpoint uses deterministic NLP first and can fall back to OpenAI when configured.

Base URL for local development:

```text
http://localhost:5000/api
```

All POST and PUT examples use `Content-Type: application/json`.

## Authentication

Firebase Admin verifies `Authorization: Bearer <firebase-id-token>` on protected
routes. Protected routes fail closed when Firebase Admin cannot initialize:
the service returns `503 Service Unavailable`. Missing or invalid tokens return
`401 Unauthorized`.

Authentication levels:

- Anonymous (crf04/statsplus#211): `GET /api/games/slate`, `GET /api/games/slate/edges`, `GET /api/games/ladder`, `GET /api/games/game_logs/preview.png` (crf04/statsplus#285), `GET /api/games/slate/preview.png` and `GET /api/games/matchup/preview.png` (crf04/statsplus#320), `GET /api/reports/<id>/meta` and `GET /api/reports/<id>/preview.png` (crf04/statsplus#342), and `GET /api/research` and `GET /api/research/authors/<handle>` (crf04/statsplus#372). They carry no auth check, so any `Authorization` header (a waitlisted user's token included) is ignored, never refused, and the [rate limiter](#rate-limits) counts the caller by client IP in the unauthenticated bucket.
- Required: `GET /api/usage/mcp-status`, `GET /api/games/matchup`, `GET /api/games/board`, `GET /api/injuries`, `GET /api/injury_scenarios`, `GET /api/games/rotation`, `GET /api/games/seasons`, `GET /api/players/season_stats`, `GET /api/games/matchup/selection`, `GET /api/dfs/board`, `POST /api/nl-query`, `POST /api/usage/mcp-tool-calls`, `GET /api/diet/baselines`, `GET /api/teams/<tricode>/season-minutes`, `GET /api/minutes/slates` and `GET /api/minutes/slates/<date>` (crf04/statsplus#534), and most `/api/user/*` routes.
- Admin-only: `GET`/`PUT /api/admin/signups`, `GET /api/admin/users`, `POST /api/admin/users/<uid>/admit`, `PUT /api/admin/users/<uid>/cohort`, `GET /api/admin/research-activity`, `PUT /api/admin/users/<uid>/public-handle`, `POST /api/admin/reports/<id>/takedown`, `PUT /api/admin/reports/<id>/featured`, `PUT /api/admin/minutes/slates/<date>` (crf04/statsplus#534), `GET /api/user/admin/stats`, every `/api/data/*` endpoint (including `GET /api/data/jobs/<job_id>`), and `PUT /api/players/fetch`.
- Optional: player and team read routes, plus `POST /api/user/activity/ping`.
- Optional, waitlisted accepted: `GET /api/reports/<id>` (crf04/statsplus#342). A valid token only adds `is_author`; a waitlisted account's token is attached, never refused.
- Optional, waitlisted accepted: `GET /api/games/game_logs` (crf04/statsplus#381), so a shared Log Workspace link loads for anyone. Only a signed-in, non-waitlisted caller gets prices in `posted_line` (see [Get Game Logs](#get-game-logs)). An invalid token reads as anonymous, and without Firebase Admin (the local bypass) every call is anonymous.
- Admin claims: an authenticated token must contain `admin=true`, `role=admin`,
  or `roles` containing `admin` for admin-only routes. Missing claims return
  `403 Forbidden`.

## Beta sign-ups and the waitlist

Every user row has `access_status`, either `active` or `waitlisted` (separate
from `is_active`, a legacy flag nothing sets since the deactivation route was removed). Migration 062 adds the column and
backfills every existing row to `active`; it also creates the `app_settings`
table that holds the sign-up switch. The switch defaults to open, and it lives in
Postgres, so flipping it needs no deploy and every worker sees it on its next
read.

- While sign-ups are open, a first authenticated request creates an `active`
  user. While paused, it creates a `waitlisted` user. Concurrent first requests
  for one uid produce exactly one row; the loser adopts the winner's row.
- Pausing never changes an existing user: status is only ever set at creation
  or by an admit. A user who is already `active` keeps working.
- A `waitlisted` user gets this on every authenticated `/api` route, with
  `403` and no other effect:

```json
{"error": {"code": "waitlisted", "message": "The beta is full right now. You're on the waitlist and we'll let you in soon."}}
```

  `POST /api/user/attribution` accepts waitlisted accounts so their first-touch
  source is recorded, `POST /api/user/feedback` accepts their feedback, and `GET /api/reports/<id>` reads a report for them too
  ([Reports](#reports)); publishing one is still refused. Users with an admin claim are exempt, so the admin endpoints below stay
  reachable even for an admin whose own first sign-in landed while paused.
  Optional-auth routes apply the same check whenever a valid token is sent. If
  the user row could not be synced, the stored status (or, with no row, the
  sign-up switch) decides; only a database outage on an optional route lets the
  request through.
- The switch is read from the database only when a first sign-in creates a user
  and by the admin endpoints (at most once per request); there is no
  per-process cache, so a change takes effect immediately.

Admin endpoints (`require_admin`; non-admins get `403 forbidden`, anonymous
callers `401`):

| Request | Response |
| --- | --- |
| `GET /api/admin/signups` | `{"open": true}` |
| `PUT /api/admin/signups` with `{"open": false}` | `{"open": false}`. `open` must be a JSON boolean, else `400 invalid_input`. |
| `GET /api/admin/users?status=waitlisted` (default; `active` also accepted) | `{"users": [{"uid", "email", "display_name", "created_at", "cohort", "report_id"}]}`, oldest first. `cohort` is the account's tag or `null`; `report_id` is the id the account has in the research activity report (below). Other values are `400`. |
| `POST /api/admin/users/<uid>/admit` | `{"uid": "<uid>", "status": "active"}`. Idempotent; an unknown uid is `404`. The user's next request succeeds. |

## Weekly active researchers

The go-to-market goal counts accounts outside the founder's circle that are
*active in 3 of 4 weeks* (crf04/statsplus#213). Neither `users.last_login` nor
the request logs show that, so the backend keeps a small tally of research
actions and serves a report from it.

**Research action.** A successful (`2xx`) authenticated read on one of the routes
below. Anonymous reads (the optional-auth routes accept them), local-bypass
requests, and every request that fails or is refused (including `403
waitlisted` and `429`) are not counted, nor is a waitlisted account's game-log
read (crf04/statsplus#381). Connector (MCP) tool calls arrive on
the same routes with the user's own token, so they count like the web app's
reads.

| Counts | Route | Why |
| --- | --- | --- |
| Matchup | `GET /api/games/matchup`, `GET /api/games/matchup/selection`, `GET /api/matchups/unscheduled` | Opening a Matchup, its selection card, or a Matchup with no Slate game. |
| Player profile | `GET /api/players/profile` | A Player profile read. |
| Opposing Team Profile | `GET /api/teams/stats` | The Opposing Team Profile read. The web app also reads it beside a Player profile and in a Target's opponent context; the tally needs one read a day, so the repeat is harmless. Anonymous calls do not count. |
| Search | `GET /api/games/game_logs`, `POST /api/nl-query` | A game-log query, and a natural-language search. |
| Target run, Backtest | `POST /api/user/targets/preview`, `GET /api/user/targets/<id>/backtest`, `GET /api/user/targets/backtests` | The Lab's Draft Target run (Backtest plus tonight's fit count), and a saved Target's Backtest. The batch read counts only when at least one Target's Backtest was served (`ok`); an answer of only `uncached` or `error` items loaded nothing. |

| Does not count | Route | Why |
| --- | --- | --- |
| Slate and home | `GET /api/games/slate`, `GET /api/games/slate/edges`, `GET /api/games/ladder` | Slate and home loads are not research. These reads are anonymous, so there is no account to count them for. |
| Link previews | `GET /api/games/game_logs/preview.png`, `GET /api/games/slate/preview.png`, `GET /api/games/matchup/preview.png` | Chat apps fetch them signed out to unfurl a shared link; there is no account to count. |
| Target resolve | `GET /api/user/targets/resolve` | The Slate page reads it on every load to show live Targets, so counting it would count Slate loads. This also means the connector's `get_targets` call is not counted. |
| Reference lists | `GET /api/players`, `GET /api/teams`, `GET /api/games/seasons`, `GET /api/diet/baselines`, `GET /api/teams/<tricode>/season-minutes`, `GET /api/players/next-opponent` | Pickers and reference data. |
| Other research reads | `GET /api/games/board`, `GET /api/games/rotation`, `GET /api/players/season_stats`, `GET /api/on_off`, `GET /api/injuries`, `GET /api/injury_scenarios`, `GET /api/teams/defense-ranks` | Not among the surfaces #213 names, so not counted. To count one, add its endpoint to `RESEARCH_ENDPOINTS`. |
| Account | every other `/api/user/*` route, `POST /api/user/attribution` | Account management, not research. |

`RESEARCH_ENDPOINTS` in `app/services/research_activity.py` is the single list
the code counts from; a test proves each entry is a real route.

**Game day and week.** A *game day* is the US Eastern calendar date (the date at
the moment the read arrives). A week runs Monday to Sunday, Eastern.

**Active week.** Research actions on two or more game days in one week. (Two days
with an action each also means two actions, so "2 actions on 2 game days" and "2
game days" are the same rule.) Many actions on one day do not make a week active.

**Storage.** Migration 068 adds `research_activity_days`
(`firebase_uid`, `game_day`, `actions`; primary key on the first two) and
`account_cohorts` (`firebase_uid`, `cohort`, `tagged_at`). There is no per-request
event log. A counted read adds one to its day's count after its response has
been sent, so a slow or failing database never delays or changes the read; the
write's statements each wait at most 2 seconds on PostgreSQL, and a failure is
logged and dropped. History before this migration is not recoverable.

**Cohorts.** An admin tags an account `internal`, `friend` or `friend_of_friend`;
untagged means outside. `internal` and `friend` accounts are excluded from the
goal. `friend_of_friend` accounts count, up to 10 of the 30.

| Request | Response |
| --- | --- |
| `PUT /api/admin/users/<uid>/cohort` with `{"cohort": "friend"}` | `{"uid", "cohort", "report_id"}`. `cohort` must be `internal`, `friend`, `friend_of_friend` or `null` (clears the tag), else `400 invalid_input`. Idempotent; an unknown uid is `404`. |
| `GET /api/admin/research-activity[?as_of=YYYY-MM-DD]` | The report below. Any other query parameter, or a malformed or impossible `as_of`, is `400 invalid_input`. |

**Report.** The last four Monday-to-Sunday Eastern weeks, ending with the week
that contains `as_of` (default: today, so the newest week is in progress and has
`"complete": false`). For four finished weeks on a Monday, pass the previous
Sunday as `as_of`.

```json
{
  "timezone": "America/New_York",
  "weeks": [{"start": "2026-09-21", "end": "2026-09-27", "complete": true}, "... four, oldest first"],
  "accounts": [
    {
      "id": "63de1d3f69de",
      "cohort": null,
      "source": "x-picks",
      "ref": "x-picks",
      "utm_source": "twitter",
      "weeks": [{"start": "2026-09-21", "game_days": 2, "actions": 9, "active": true}, "... four"],
      "active_weeks": 3
    }
  ],
  "goal": {
    "target": 30,
    "min_active_weeks": 3,
    "friend_of_friend_cap": 10,
    "untagged_accounts": 4,
    "friend_of_friend_accounts": 2,
    "total": 6
  }
}
```

- `accounts` has every account, sorted by `active_weeks` (most first), then `id`.
  `id` is the first 12 hex digits of SHA-256 of `statsplus-research-report:<uid>`:
  stable and free of names, but not a secret. `GET /api/admin/users` shows each
  account's `report_id`, so an admin can tag the account a row describes.
- `source` is the first-touch `ref`, else `utm_source`, from `user_attributions`
  (`null` if the account has none).
- `goal.untagged_accounts` and `goal.friend_of_friend_accounts` count accounts
  active in at least `min_active_weeks` of the four weeks; `internal` and
  `friend` accounts are excluded. `goal.total` is `untagged_accounts` plus
  `friend_of_friend_accounts`, capped at `friend_of_friend_cap`.
- The admin's own account is a user too: tag it `internal`.

## Usage events

The backend records first-party usage events (crf04/statsplus#261) in
`usage_events`; see [ARCHITECTURE.md](ARCHITECTURE.md#usage-events-261) for what
is recorded and when. The only HTTP surface is the connector's report:

`GET /api/usage/mcp-status` requires a signed-in, admitted account and takes no
parameters. A 200 response returns `{"last_success_at":"2026-10-15T01:30:00+00:00"}`
(UTC) for the caller's latest recorded successful MCP tool call across clients
within the past 24 hours (both endpoints inclusive),
or `{"last_success_at":null}` when none is recorded. Responses use
`Cache-Control: no-store`. Reporting is asynchronous and best effort. This is
historical activity only. It cannot confirm current access or a particular
client. Standard error responses apply (401, 403, 500).

`POST /api/usage/mcp-tool-calls` (required auth) stores one `mcp_tool_call` row
for the signed-in account.

```json
{"tool": "get_matchup", "outcome": "ok", "latency_ms": 840}
```

- The request must carry `X-CourtAI-Client: mcp` (exact value), else `400 invalid_input`.
- `tool` matches `^[a-z_]{1,64}$`; `outcome` is `ok`, `error`, `limit` or `needs_choice`;
  `latency_ms` is an integer from 0 to 600000. Anything else is `400 invalid_input`
  and stores nothing.
- Success is `204 No Content`. A storage failure is logged and still answers `204`;
  the local bypass user and the demo database store nothing.
- Repeated posts store repeated rows.

The read-only report is a command, not an endpoint:
`python scripts/usage_report.py --database-url "$DATABASE_URL" [--weeks 8] [--exclude <email>]...`.

## Correlation headers

Every response carries an `X-Request-ID`. If the request sends a safe inbound
`X-Request-ID` (letters, digits, `_`, `.`, `:`, `-`, up to 128 characters) it is
echoed back and used as the correlation ID; otherwise the server generates one.
Provider-telemetry events raised during the request carry the same ID, so a
response header, a duration, and a provider event share one key.
`X-Request-ID` is always set, including on error responses. CORS responses
send `Access-Control-Expose-Headers: X-Request-ID`, so browser code on an
allowed origin can read it.

## Error responses

Expected application failures use one stable JSON shape:

```json
{
  "error": {
    "code": "invalid_input",
    "message": "The request contains invalid input."
  }
}
```

The public error categories and HTTP statuses are:

| Category | Code | Status | Use |
| --- | --- | ---: | --- |
| Invalid input | `invalid_input` | 400 | Query parameters or request bodies cannot be parsed or validated. |
| Invalid attribution | `invalid_attribution` | 400 | `POST /api/user/attribution` got a body that is not a JSON object, or a known field that is neither a string nor null. |
| Feedback unavailable | `feedback_unavailable` | 503 | `POST /api/user/feedback` could not deliver the email: no `RESEND_API_KEY` is configured, or Resend failed or timed out (10 s). Nothing was sent; retry later. |
| Missing resource | `resource_not_found` | 404 | The requested player, profile, or other resource does not exist. |
| Season not loaded | `season_not_loaded` | 404 | `GET /api/players/season_stats` for a season with no stored rows; `details.loaded_seasons` lists the loaded seasons. |
| Provider unavailable | `provider_unavailable` | 503 | A required NBA or other upstream provider cannot be reached. |
| Query timeout | `query_timeout` | 503 | A database statement ran past the web `statement_timeout` (`WEB_STATEMENT_TIMEOUT_MS`, default 30000 ms). The query was cancelled; retry with a narrower request. |
| Invalid configuration | `invalid_configuration` | 500 | Server configuration cannot safely support the request. |
| Authentication required | `authentication_required` | 401 | Credentials are missing or malformed. |
| Invalid token | `invalid_token` | 401 | The supplied Firebase token cannot be verified. |
| Forbidden | `forbidden` | 403 | The authenticated user lacks the required permission. |
| Waitlisted | `waitlisted` | 403 | The user signed in while sign-ups were paused and has not been admitted. Returned on every authenticated `/api` route except for admins, `POST /api/user/attribution`, `POST /api/user/feedback` and `GET /api/reports/<id>`. See "Beta sign-ups and the waitlist". |
| Rate limited | `rate_limited` | 429 | The caller exceeded a request limit (see [Rate limits](#rate-limits)). The response carries `Retry-After: <seconds>` and no `details`. |
| Payload too large | `payload_too_large` | 413 | The request body exceeds 1 MB (collector envelope uploads keep their own 2 MB bound, `POST /api/user/reports` accepts 2 MB and `POST /api/user/feedback` 4 MB). |
| Operation failed | `operation_failed` | 500 | A requested application operation could not be completed. |
| Duplicate active operation | `duplicate_active_operation` | 409 | A data refresh or publication rebuild for the same operation is already queued or running. |
| Collection operation conflict | `operation_conflict` | 409 | A collection fence, immutable cycle, retry state, or idempotency key conflicts with durable current state. |
| Board too large | `board_too_large` | 400 | The post-filter DFS Board exceeds the configured market ceiling. |
| DFS Board disabled | `dfs_board_disabled` | 404 | The deployment does not publish the DFS Board. |
| Season after the game | `season_after_game` | 400 | An explicit `season` on a Matchup, selection, Slate or slate edges is later than the game's own season (crf04/statsplus#330 AC9): a game's schedule, Player Pool, injuries and lines are its own season's, so 2026-27 evidence for a 2025-26 game is refused. `details` is `{selected_season, game_season}`. |
| Season unavailable | `season_unavailable` | 503 | A Backtest's season retains no readable Publication of one of its streams; the message names the stream, and `details` is `{season, published_season, stream}`. A selected season that is not offered (crf04/statsplus#330) has `details` `{selected_season, published_season}`. |

An error may carry an optional `details` object when a caller cannot act on the
failure without structured facts. It is present only where this document says
so, and contains only bounded, closed-vocabulary values.

Unexpected failures return `internal_error` with status `500`. Internal
exception details are logged for operators and are never included in the
response. Game-log records and averages are ordinary JSON arrays, not nested
pandas JSON strings.
For local, credential-free development only, set
`FIREBASE_ADMIN_DISABLED=true`. This explicitly enables a synthetic `dev-user`
for local requests. The bypass is rejected when `FLASK_ENV=production`; never
enable it in a deployed environment. It is accepted only in an explicit
development or test environment.

## Rate limits

Limits are counted in Redis, so every worker shares them. A signed-in caller is
limited by Firebase uid (also on routes where sign-in is optional), an unauthenticated one by client IP (the first
`X-Forwarded-For` hop behind Railway's proxy). A request over a limit is
refused with HTTP `429`, a `Retry-After` header (whole seconds until the window
reopens), and this body:

```json
{"error": {"code": "rate_limited", "message": "Too many requests. Try again in a few seconds."}}
```

| Endpoint | Limit |
| --- | --- |
| `POST /api/user/targets/preview` | 60/min per user |
| `GET /api/user/targets/<id>/backtest` | 60/min per user |
| `POST /api/nl-query` | 30/min per user |
| `GET /api/dfs/board` | 30/min per user |
| `POST /api/user/feedback` | 10/hour per user |
| `POST /api/user/reports` | 10/hour and 30/day per user |
| `GET /api/games/game_logs` without a signed-in user | 30/min per IP, also counted in the 60/min unauthenticated bucket; signed-in callers keep the shared 300/min bucket |
| every other authenticated `/api` route | 300/min per user, one shared bucket |
| unauthenticated routes, except `/health` | 60/min per IP |

CORS preflights, `/health`, and the collector's own credentialed routes (which
have their own lease limits) are not counted. If Redis is unreachable, requests
are allowed and a warning is logged.

The OpenAI fallback for `POST /api/nl-query` is capped separately at 50 calls
per user per UTC day (every OpenAI request counts, retries included). Past the cap the route still answers `200`, with the
rule-based parse (`parsed_by: "nlp"`), never a `429`.

## Response provenance

Every route the StatsPlus MCP reads, except [Get Rotation](#get-rotation),
returns one top-level `provenance` block (crf04/statsplus#107): [Get Slate](#get-slate), [Get Matchup](#get-matchup),
[Get Unscheduled Matchup](#get-unscheduled-matchup),
[Get Game Logs](#get-game-logs),
[Resolve every Target](#resolve-every-target-against-one-slate-date), and
[Preview a Draft Target](#preview-a-draft-target). Player search
(`GET /api/players`) returns names only and carries none. `GET /api/games/rotation`
is the exception: rotations are not a published stream, so it carries no block,
and its newest `game_date` shows how fresh it is. Error responses are
unchanged and carry no block. The block is additive: no existing field changes.

```json
"provenance": {
  "generation": [
    {
      "stream_key": "player_game_logs",
      "publication_id": "535c64bb-f7ff-451b-99bb-afa554a02fae",
      "season": "2025-26",
      "coverage_cutoff": "2026-01-15T10:00:00+00:00",
      "version": 1,
      "status": "active",
      "freshness": "stale",
      "age_seconds": 7200,
      "source": "database",
      "legacy_fallback_allowed": false,
      "payload_checksum": "be9334f6...",
      "retrieved_at": "2026-01-15T10:00:00+00:00",
      "fence": 1,
      "unavailable_reason": null,
      "manifest_id": null,
      "event_catalog_publication_id": null,
      "event_catalog_checksum": null
    }
  ],
  "sources": {
    "schedule": {"status": "fresh", "retrieved_at": "2026-01-15T10:00:00+00:00"},
    "pool": {"status": "fresh", "retrieved_at": "2026-01-15T10:00:00+00:00"},
    "injuries": {"status": "unavailable", "retrieved_at": null}
  }
}
```

`generation` lists one entry per Publication stream the read depended on,
taken from the request's own Publication snapshot -- the same capture its facts
were read from, never a second one -- plus any retained prior-season
Publication described below. Each entry is the
per-stream shape the Matchup's stream-keyed `provenance` map already uses,
with no new fields, and every field except `freshness` passes through
unchanged. `freshness` is normalised to exactly one of:

- `fresh` or `stale` when the stream was served. The label is the age of the
  stored Publication against the stream's registered freshness rule, the same
  rule the operations diagnostics use (`cutoff_current` 1 hour,
  `daily_recheck` 24 hours, `seven_day` 7 days).
- `unavailable` for every read that could not be served: a missing pointer, an
  unregistered or disabled stream, an inactive stream on its legacy fallback, a
  season mismatch (`unavailable_reason` `window_not_ready` for a stream still
  on an earlier season after a cutover, `publication_season_mismatch` for a
  later one), or a checksum, payload, projection, or authority refusal.

A trailing family's stream (see [Trailing inputs](#trailing-inputs)) serves
its previous-season Publication after a Season Cutover: its entry has that
`season` and `status: "prior_season"`, and its `freshness` is the served
`fresh` or `stale` label.
  This holds even when the reader computed an age-based label for the refused
  row (the stream-keyed Matchup map keeps that raw label).

A stream the registry can never serve (`unavailable_reason`
`provider_window_unsupported`, for example `synergy:l15`, Synergy opponent
L15) is not a dependency and is omitted.

**Retained prior-season Publications.** A completed game from a season before
the active player-log Publication's season (a 2025-26 game read after 2026-27
activates) takes its participants and focal lines from the Publication the
pointer history retains for that season, not from the snapshot. `generation`
then also lists that retained Publication, in the same read shape: its own
`publication_id`, `season`, `coverage_cutoff`, `version`, version `status`,
the `fence` its activation recorded, and `freshness`/`age_seconds` from the
same per-stream rule. It is listed because its rows were served, so its
`freshness` is `fresh` or `stale`. The same `stream_key` can therefore appear
twice, once per season; `season` tells the entries apart, and entries are
sorted by `stream_key`, then `season`. The snapshot's entry for that stream is
unchanged and still listed. This applies to the Matchup and to every Targets
resolve or preview that composes such a game. The Matchup's stream-keyed map
and `coverage` still describe the snapshot alone.

Which streams each route lists:

| Route | `generation` | `sources` |
| --- | --- | --- |
| Slate | `[]` (reads no Publication) | `schedule`, `pool`, `injuries` |
| Matchup | the Matchup snapshot's streams, plus a past-season game's retained `player_game_logs` Publication | `schedule`, `pool`, `injuries` |
| Unscheduled Matchup | the Matchup snapshot's streams | `{}` |
| Game logs | `player_game_logs`, the four Player Diet streams, and the five Season Defense Sheet streams | `{}` |
| Targets resolve | the one snapshot every composed Matchup shared, plus any retained Publication a composed Matchup read; `[]` when no Target composed a Matchup | the Slate's `schedule`; `pool`, `injuries` of the composed Matchups' own reads (the Slate's when none was composed) |
| Draft Target preview | the preview's single union capture, narrowed to the Backtest's streams when no Matchup was composed (idle opponent, or a preview whose `today` is `null` because it reads a season before the published one or a retained Publication) | as Targets resolve; `{}` when `today` is `null` for a past-season or retained read, which reads no Slate |

Game logs list the Season Defense Sheet streams whether or not the query has
`teams_against` filters: every row's `PLAYTYPE_RTG` crosses the player's
play-type Diet with that Season window, and Team Filters rank from it.
Without a configured Publication reader, or when a read captured no snapshot,
`generation` is `[]`.

`sources` names the dependencies that are not Publications, each as
`{status, retrieved_at}` copied from the response's own `freshness` surface
with its status unchanged (`fresh`, `stale`, `missing`, `unavailable`, ...).
Each source is the read the answer's facts came from. The Slate's `injuries` is
the least fresh of its games' stored injury reads (`unavailable`, with
`retrieved_at: null`, when no read was made). When several composed Matchups
report one source differently, Targets report the least fresh: the worst status
(`fresh`, then `stale`/`stale-served`, then anything else), then the oldest
`retrieved_at`.

**Matchup reconciliation.** Get Matchup and Get Unscheduled Matchup already
return a top-level `provenance` object keyed by `stream_key`. Those entries
stay byte-for-byte; `generation` and `sources` are two more keys inside the
same object (no stream is named either). `coverage` and `freshness` are
unchanged. Every other route's `provenance` holds only those two keys. Targets
resolve and preview carry one block for the whole response, not one per
Target.

## Health Endpoints

### Liveness

```http
GET /health
```

Unauthenticated. Returns `200 {"status": "ok"}` and touches no Postgres, Redis, or provider, so it answers while a dependency is down. Railway uses it as the deploy health check (`railway.web.json`, `healthcheckPath`).

### Database Health

```http
GET /api/health/db
```

Runs `SELECT 1` against the configured SQLAlchemy engine and returns the dialect, driver, timestamp, and status.

The NBA API, PBP Stats, and Detailed checks call outside providers, so they
require an administrator: `401` without a valid token, `403` for a signed-in
user without the admin claim (the same rule as the data-refresh routes).
`/api/health/db` stays unauthenticated.

### NBA API Health

```http
GET /api/health/nba-api
```

Checks connectivity to `stats.nba.com` through `NBAStatsAdapter`. This endpoint
depends on external network access.

### PBP Stats Health

```http
GET /api/health/pbp-api
```

Checks connectivity to `api.pbpstats.com` through its own adapter and
connect/read timeout settings. `/api/health/pbp-stats` is an equivalent
compatibility path.

### Detailed Health

```http
GET /api/health/detailed
```

Combines database, `stats.nba.com`, and `api.pbpstats.com` checks. The response
distinguishes them as `checks.nba_api` and `checks.pbp_stats` and returns `503`
when a dependency is degraded.

## Natural Language Query

### Parse Natural Language Query

```http
POST /api/nl-query
```

`season` is the season the query names (for example `2024-25`), or `null`
when it names none, so the reader applies its own default season.

The default research season (including “this year”) follows the active,
available player-game-log publication, so an October rollover does not select
an unpublished season. Every read that serves published data uses the same
default: player and team profiles, Matchups (scheduled and Unscheduled),
Matchup Selection, Target resolution, preview, Backtests, season minutes and
defender validation, Diet baselines, the next opponent's ranks, and game logs
requested without `season_filter` (an explicit `season_filter` never looks the
default up). A request that captures its own Publication snapshot takes the
season from that same capture, so a season activation cannot split it, and
reads every seam of the snapshot in that season. The Slate (and the next
opponent's game) instead reads the season containing its date, falling back to
the previous season while the new one has no stored schedule, and its Player
Pool is read in that same season. A Matchup and a Matchup Selection read their
game's own schedule facts (event, Player Pool, injuries) in the season its game
ID names, and only their evidence in the published season, so every game a
Slate shows is readable: on opening night the new season's game composes from
last season's published evidence. A completed Historical game of an
earlier season than the published one reads its participants and focal record
from the player-game-log publication most recently activated for that season
and never revoked, as the retained publication history records it; a candidate
that never activated and a publication a rollback withdrew are never read. A
game of a later season than the published one (a rolled-back newer season), or
of an earlier season with no such activation, reports its participants
unavailable (`game_logs_incomplete`; Matchup Selection `503
provider_unavailable`) rather than guessing rows. Scoring evidence still comes
from the published season. Collectors and schedule ingestion retain
their calendar-season defaults. An explicit
`NBA_CURRENT_SEASON` pin overrides every one of these defaults, and a new
publication takes effect on the next request without restarting the
application.

The `query` must be a non-empty string of at most 500 characters after runs of
whitespace are collapsed to single spaces. A longer query is refused with
`400 invalid_input` ("The query must be at most 500 characters.") before the
parser runs.

Request:

```json
{
  "query": "Show me LeBron James games with 30+ points against top 5 defenses"
}
```

Response shape:

```json
{
  "player_name": "LeBron James",
  "team_name": null,
  "game_count": null,
  "location": null,
  "players_on": [],
  "players_off": [],
  "player_choices": [],
  "teams_against": ["OPP_PTS"],
  "opponent_tricode": null,
  "minutes_filter": null,
  "date_filter": null,
  "date_to": null,
  "self_filters": [
    {
      "stat_column": "PTS",
      "operator": "gte",
      "value": 30
    }
  ],
  "rank_filter": ["5"],
  "season": null,
  "confidence": 0.95,
  "intent": "game_logs",
  "time_period": null,
  "original_query": "Show me LeBron James games with 30+ points against top 5 defenses",
  "parsed_by": "nlp"
}
```

`parsed_by` can be `nlp`, `llm`, or `hybrid`.

`opponent_tricode` (crf04/statsplus#401) is always present: the tricode of one
team the query names after `vs`, `vs.`, `v`, `versus` or `against` (an
optional `the` allowed), or `null`. The team may be written as its full name,
nickname, city or region, tricode or a common short form ("jokic against the
blazers" is `"POR"`, "Tatum vs MIA" is `"MIA"`, "Sixers", "Cavs", "Mavs",
"Wolves" and "Pels" are understood). A city two teams share ("LA", "Los
Angeles") is `null`, as is a ranked group ("against top 10 defenses"), which
stays in `teams_against`/`rank_filter`. It maps directly onto the game-log
`opponent_tricode` filter.

`player_choices` (crf04/statsplus#264) is always present and is `[]` when every
player name resolved. A name that matches more than one current-season player
("Ball", "Curry", "Williams") is never resolved to the first match; it comes
back as a choice for the client to settle:

```json
{
  "player_name": null,
  "players_on": ["Karl-Anthony Towns"],
  "players_off": [],
  "player_choices": [
    {
      "role": "main",
      "text": "Ball",
      "candidates": [
        { "name": "LaMelo Ball", "team": "CHA" },
        { "name": "Lonzo Ball", "team": "CLE" }
      ]
    }
  ]
}
```

- `role` is `"main"`, `"with"` or `"without"`; `text` is the query text that
  was ambiguous.
- `candidates` has at least two entries ordered by `name`. `name` is the exact
  `athlete_catalog.display_name` the rest of the API accepts; `team` is the
  player's `team_abbreviation` or `null`. Players with an identical display
  name are told apart by `team`.
- An ambiguous main player leaves `player_name` `null`; an ambiguous
  `with`/`without` player is left out of `players_on`/`players_off`. The client
  puts the chosen `name` in the slot named by `role`.
- A full name or alias, and a last or first name only one player has, resolve
  without a choice. Matching ignores case, accents, punctuation and a
  generational suffix (`sengun`, `deaaron fox`, `porter jr`). The same rules
  apply to names returned by the LLM fallback.
- A team is detected only from a whole-word team name or abbreviation.

Common query types:

- Player performance: "LeBron last 10 games with 30+ points"
- Opponent rankings: "Curry vs top 5 defenses"
- Location: "Dame home games"
- Teammates: "LeBron with Anthony Davis on court"
- Dates: "Curry games since January 1"
- Stat thresholds: "25+ points and 10+ assists"

## Game Endpoints

### Get Slate

```http
GET /api/games/slate?date=YYYY-MM-DD
GET /api/games/slate?fallback=previous_game_day
GET /api/games/slate?fallback=next_game_day
```

Anonymous (crf04/statsplus#211): no authentication, and an `Authorization`
header is ignored. `date` is optional only by omission
and defaults to today's Slate Date in US Eastern time; an explicitly empty
`?date=` is malformed input. The route reads the persisted Event Catalog of the
season containing the Slate Date, or of the previous season while that one has
no stored events, so a past date reads its own season and an offseason date
before the new schedule is collected is an empty `games` list carrying the
previous season's schedule freshness. An `NBA_CURRENT_SEASON` pin replaces this
choice with the pinned season for every date. It converts the requested day's two US Eastern
midnights to a half-open UTC query window, including across DST transitions,
so it does not read the whole season per request. Games are ordered by tip
time, then `game_id`.

When neither that season nor the one before has stored events (a date whose
season was never collected, such as `2024-12-25` or `2027-10-25` against a
catalog holding only 2025-26), the route returns `404 resource_not_found` with
message `No NBA schedule is stored for the <season> season.` and
`error.details.season` set to the date's own season (`"2024-25"`), or to the
pinned season when `NBA_CURRENT_SEASON` pins one without a stored schedule;
retrying cannot change it. `503 provider_unavailable` remains only for an unconfigured
Event Catalog.

A team's `name` (on Slate and Matchup `game.away_team`, `game.home_team`, and
`teams[]`) is a string or `null`. It is the stored catalog name, else the NBA's
name for `team_id`, else `null`; it is never the string `"None"`.

Each game also carries `injury_counts` (crf04/statsplus#220): the number of
players on the stored official injury report by status, an object with the keys
`Out`, `Doubtful`, `Questionable`, `Probable` and `Available` (zero when none),
or `null` when no report is stored for the game or `INJURY_REPORT_ENABLED` is
off. It reads the same stored snapshots as [Get Injuries](#get-injuries) and
never starts a provider request.

The response also carries the shared [`provenance`](#response-provenance)
block: an empty `generation` and the `schedule`, `pool` and `injuries` sources.

`trailing` lists the input families the Slate's game Matchups read from their
previous season, in the [Matchup `trailing`](#trailing-inputs) shape and order.
It is read from the same Publication capture those Matchups read, each game's
as of its tip when a past game of an Unpublished Season reads an earlier
version, so the two cannot disagree; `[]` when nothing trails or the Slate has
no game.

```json
{
  "slate_date": "2026-01-02",
  "previous_game_date": "2026-01-01",
  "next_game_date": "2026-01-04",
  "fallback": null,
  "freshness": {
    "schedule": {
      "status": "fresh",
      "retrieved_at": "2026-01-02T10:00:00+00:00"
    },
    "pool": {
      "state": "live",
      "observed_at": "2026-01-02T10:04:00+00:00",
      "retrieved_at": "2026-01-02T10:04:00+00:00",
      "providers": {
        "prizepicks": {
          "status": "fresh",
          "retrieved_at": "2026-01-02T10:04:00+00:00"
        },
        "underdog": {
          "status": "missing",
          "retrieved_at": null
        }
      }
    }
  },
  "trailing": [],
  "games": [
    {
      "game_id": "0022500001",
      "away_team": {
        "team_id": 1610612747,
        "tricode": "LAL",
        "name": "Los Angeles Lakers",
        "targetable_player_count": 4
      },
      "home_team": {
        "team_id": 1610612759,
        "tricode": "SAS",
        "name": "San Antonio Spurs",
        "targetable_player_count": 3
      },
      "scheduled_at": "2026-01-03T00:00:00+00:00",
      "projection_state": {
        "state": "live",
        "observed_at": "2026-01-02T10:04:00+00:00"
      },
      "status": {
        "state": "scheduled",
        "label": "7:00 pm ET"
      },
      "classification": null,
      "preseason": false
    }
  ]
}
```

`fallback` (crf04/statsplus#217, `next_game_day` crf04/statsplus#242) is
optional and valid only without `date`: `date` together with `fallback`, or any
`fallback` value other than `previous_game_day` or `next_game_day` (an empty
one included), is `400 invalid_input`. With `previous_game_day`: when the
current ET Slate Date lists no game and `previous_game_date` is not null, the
route answers exactly as if called with `date=<previous_game_date>`; otherwise
exactly as with no parameters. With `next_game_day`, in order: (1) the current
ET Slate Date lists a game, the current Slate, `fallback: null`; (2) else
`next_game_date` is not null, the Slate of that date, `fallback:
"next_game_day"`; (3) else `previous_game_date` is not null, the Slate of that
date, `fallback: "previous_game_day"`; (4) else the current Slate, `fallback:
null`. `fallback` is present on every `200`: `null`, `"previous_game_day"` or
`"next_game_day"`, naming the rule that moved the day.

`previous_game_date` and `next_game_date` (crf04/statsplus#368) are present on
every `200`: `"YYYY-MM-DD"` US Eastern Slate Dates, or `null` when none is
stored. `previous_game_date` is the latest Slate Date strictly before
`slate_date` whose Slate lists at least one game, and `next_game_date` the
earliest strictly after it. Requesting `?date=` with either value returns a
non-empty `games` list: a candidate counts only if the Slate of its own ET date
would list it (the season that date reads, per the rule above, and not an
All-Star event), so a game of a season that date's Slate does not read, such as
a next-season preseason game on a date still read from the previous season, is
skipped. With an `NBA_CURRENT_SEASON` pin only the pinned season's events
count. Each side is a short, indexed read of the Event Catalog, never a season
scan.

`status.state` is `scheduled`, `postponed`, or `final`; `status.label` retains
the Event Catalog label. `classification` is `null` for an ordinary Regular
Season game and contains meaningful provider display classification for
unusual games, including reviewed event sublabels such as `Emirates NBA Cup`
and `NBA Mexico City Series`. Generic series-state/record text such as
`LAL leads 2-1` or `LAL wins series 4-2`, game-number text, and postponement
sublabels are not badges. Recognized `001` through `004` game-ID prefixes
determine canonical kind before the stored display classification is
considered, so an arbitrary badge cannot turn a known regular-season or
playoff game into an All-Star exclusion. Stored display classification is the
kind fallback only for an unknown prefix. Thus `001` games are included with
`preseason: true`, and `003` All-Star exhibitions are excluded even when the
display classification is branded differently. Postponed games remain on
their ET slate. Output is always ordered by UTC tip and then game ID,
independently of repository row order.

Each team count is the number of canonical players in the live Player Pool for
that slate game. The pool is the union of usable PrizePicks, Underdog, Dabble,
Kalshi, Polymarket, and Novig observations. A market qualifies only when it is available, standard,
full-game, and explicitly mapped to PTS, REB, AST, 3PM, TOV, STL, BLK, PRA, PA,
PR, RA, STKS, FGA, FG3A, FG2A, FTA, FTM, FGM, or FG2M. Suspended, alternate, promotional,
period-specific, fantasy-points, DD2/TD3, unknown-stat, unjoined-player, and
other-slate markets do not affect counts.
When a prior Matchup read has stored a still-fresh or permitted-stale injury
snapshot, a matched Out player is also removed from the corresponding Slate
count. This is Slate's existing stored-snapshot count contract: Slate never
calls the injury provider, and an expired or unavailable injury snapshot
cannot change counts. Matchup Injury Reports serve their own stored
snapshot contract.

`freshness.pool.providers` uses the closed vocabulary `fresh | stale-served |
missing` and retains each usable provider snapshot's actual retrieval time. A
successful empty board is fresh information and produces zero counts. The
aggregate is `fresh` only when every provider is fresh, `stale-served` when
every usable provider is stale-served, and `unavailable` when none is usable.
For any mixed state—including fresh plus stale-served, or usable plus
missing—aggregate `status` is omitted so the frontend derives its documented
partial/degraded presentation from the provider entries. The union uses every
usable observation. Every configured provider required by the archive reader
is represented; one with no eligible current row is emitted as
`{ "status": "missing", "retrieved_at": null }` rather than omitted.
The Player Pool is read entirely from stored projection evidence; a request
never fetches a provider board or refreshes a legacy snapshot. A confirmed
offering no more than 15 minutes old (90 for `prizepicks`) is served as `fresh`
and retains each provider's actual `retrieved_at`. This is an inclusive reuse maximum age, not
the provider cache's exclusive fresh window. Partial coverage marks absent
providers `missing`. On total failure, the last confirmed evidence is served
through six hours with aggregate and contributing-provider status
`stale-served`; beyond six hours the pool is empty and `unavailable`. A
required provider whose latest successful poll is itself past its live window,
with no newer poll recorded, is overdue and is treated as failed: what that
poll confirmed is `stale-served` through the same six hours. No synthetic pool
is produced.
Aggregate `retrieved_at` is the oldest usable contributor snapshot, so its age
never understates any provider observation included in the union, with one
declared exception: a provider that the provider registry gives its own, longer
live window (`prizepicks`, polled at most hourly through The Odds API, 90 minutes
instead of 15) is served as `fresh` through that window and reports its own
`retrieved_at` and status under `providers`, but does not set the aggregate
`retrieved_at` (nor a game's `observed_at`, live or closing) while any
default-window provider has evidence. Its hourly cadence would otherwise make the whole pool read as
old between its polls; when it is the only provider with evidence it sets the
aggregate itself.

`PROJECTION_ARCHIVE_READ_ENABLED` is the operator-controlled activation switch
that selects one database-only reader for Slate, Matchup, and Matchup Selection.
The #110 cutover removed the legacy request-time reader, so when the operator
enables the gate this reader is the sole source with no per-request fallback.
While the gate is off, Slate and Matchup return zero targetable players with no
`projection_state` and Matchup Selection returns `503 provider_unavailable`. The
empty legacy `player_pool_snapshots` table is retired by construction — nothing
writes it — pending its #111 removal.
Each Slate game then adds `projection_state` with `state: live | closing | missing` and a
timezone-aware `observed_at` or null. `freshness.pool` adds the same `state` and
`observed_at` fields. Current archived Latest Player Projections produce
`live` while their per-offering confirmation is no more than 15 minutes old.
When governed Event Catalog status first says a game is in progress or final,
the Event Catalog persists that observation time. The scheduled projection
collector—not a GET request—uses it to freeze one immutable Closing Projection
Set per provider, exact query, and game from the materialized pre-start state.
Legacy started events without an observed transition time use `scheduled_at`
as the fence. Slate and Matchup then report `closing` with the oldest
observation time in that set; a contributing provider reports status
`closing`, never live `fresh`. Closing membership points at immutable
Projection Observations, is never aged by the live 15-minute or six-hour
windows, and is not changed by a late-arriving pregame poll. A started or final
game whose collector has not created a set yet, or whose set has no members,
reports `missing` and zero targetable players. Reads use only the requested
game IDs and never create or freeze a set.
After a failed provider poll, prior confirmed offerings may be served as
`stale-served` only through the inclusive six-hour fallback. An overdue
required provider gets the same fallback for the offerings, or the
Complete-empty evidence, its latest successful poll confirmed. Partial polls
update and confirm only included references; omissions retain their prior
evidence and confirmation, and an omitted offering still expires at the live
window even when the poll that omitted it is overdue. Complete empty snapshots
retire only the same provider/query scope and remain fresh successful provider
evidence. When every
required provider is current and Complete-empty, the database-first pool is
`live`/`fresh` with zero players rather than unavailable, and each requested
Slate game's `projection_state` is `live` with that accepted evidence time and
zero targetable players. Empty evidence from a disabled/non-required provider
is still reported at provider level but cannot make missing required coverage
aggregate `live`; with every provider disabled it expires after the inclusive
15-minute live window. A direct Matchup
Selection request for a player outside that derived empty pool returns the
existing `404 resource_not_found`; never-polled or failed-without-successful-
evidence scopes remain missing and keep the documented `503 provider_unavailable`.
Changes to canonical statistic
resolution or category authority can retire or add eligible Latest rows without
duplicating unchanged provider evidence. The response `observed_at` and
provider `retrieved_at` come from each selected Latest row's `observed_at`, never
from its replay/promotion `confirmed_at`; an ordinary newer promoted poll
advances that read-model timestamp, while replay retains the source observation
time. Aggregate times are the oldest included source observations. Only absent current evidence produces `missing` with zero
targetable players. For a multi-game request with both live and missing games,
`freshness.pool.status` is explicitly `partial`, and each game's
`projection_state` remains authoritative; the pool retains `state: live`
because it contains live rows. Aggregate and per-provider observation times
are the oldest included times, so neither understates the age of evidence in
that live union. When a request spans live, closing, and missing phases, live
evidence alone controls aggregate and provider freshness, closing time never
ages that live aggregate, and aggregate `status` is omitted. Without live
evidence, a non-empty closing pool takes precedence over missing games.
An unchanged provider poll is recognized from canonical market, coverage, and
query content even though its retrieval time is newer; it confirms existing
Latest references without duplicating observations while the immutable snapshot
remains the content authority. Enabled providers are unioned; an unpolled or
disabled provider expires independently and cannot erase another contribution.
An approved athlete, event, or statistic mapping may replay matching unresolved
observations into a deterministic materialization generation, or reactivate an
existing generation when a decision returns to an earlier materialized state.
This is an internal database operation: it does not add a route, change any
Slate, Matchup, or Matchup Selection payload, call a provider, or rewrite the
source snapshot and its observations. It preserves the provider-reported player
name, recomputes an ID-less market reference from the rematerialized identities,
and retains the source `observed_at`/`retrieved_at` for public freshness. Replay
does not grant a new live window: affected rows expire with the provider board,
while `confirmed_at` remains an internal eligibility clock. A snapshot fetched
before that decision whose observations still carry the pre-decision unresolved
identity cannot promote after replay and erase the recovered state; evidence
with a newer source retrieval identity may promote normally. Until replay
succeeds, unresolved observations remain archive evidence only and do not
contribute to Latest or Player Pool.
Late valid polls remain archived but do not refresh eligibility or mask a newer
failure; the failure attempt's actual start time (or its completion time when
the start is unavailable) fences evidence retrieved earlier, even when that
evidence arrives later or waited behind that failure's database fence after
capturing an earlier acceptance time. Confirmation timestamps never move
backward. A success retrieved after the failed attempt may promote and recover
provider health,
including when that success is accepted before the older failed attempt finishes.
The request does not fall back to the legacy Player Pool or call a projection
provider. Enabling the gate with the read-only demo database is refused at
startup. With the gate left at its default `false`, the existing response and
legacy reader remain unchanged during expansion.
Matchup Selection uses the Closing Projection Set for an in-progress or final
game and keeps the market categories from that set without applying live
freshness. A selected player outside the derived closing pool returns the
existing `404 resource_not_found`; a scheduled game with no usable stored pool
retains the existing `503 provider_unavailable` contract. Slate and Matchup
still expose the explicit missing projection state described above.

A stale but populated schedule remains a `200` with
`freshness.schedule.status: "stale"`. Stored
catalog rows without successful-refresh metadata remain servable and report
`freshness.schedule` as `{ "status": "missing", "retrieved_at": null }`.
Availability is determined from actual stored Event Catalog rows, not the
refresh record's informational `event_count`.
Schedule freshness uses the nightly schedule surface's independent
`SLATE_SCHEDULE_MAX_AGE_HOURS` window (30 hours by default), not the broader
Event Catalog eligibility TTL. The exact boundary is fresh; an older retrieval
is stale.

Empty and error behavior:

| Case | Response |
| --- | --- |
| Populated catalog has no games on the requested date | `200` with `games: []` and freshness blocks |
| `date` is empty or not exactly `YYYY-MM-DD` | `400 invalid_input` |
| `fallback` is not `previous_game_day` or `next_game_day`, or is sent with `date` | `400 invalid_input` |
| Event Catalog dependency is unavailable at runtime | `503 provider_unavailable` |
| Catalog events are stored but successful-refresh metadata is missing | `200` with schedule freshness `missing` |
| No catalog events are stored | `503 provider_unavailable` |
| Authentication is missing or invalid | existing `401` authentication error contract |

### Get Injuries

```http
GET /api/injuries?date=YYYY-MM-DD[&team=ABBR]
```

Authenticated (crf04/statsplus#220). Lists the official NBA injury report as
stored for the games on one US Eastern date; it reads stored snapshots only and
never starts a provider request. `date` is required and must be `YYYY-MM-DD`;
`team` is an optional NBA tricode (case-insensitive). Any other parameter, a
malformed date or an unknown team is `400 invalid_input`. While
`INJURY_REPORT_ENABLED` is off the route answers `503 provider_unavailable`.

A date with no stored report (no games, or none collected) is
`"injuries": []`. Entries are ordered by team, then status severity (Out,
Doubtful, Questionable, Probable, Available), then player name; the minutes
fields do not change that order.

```json
{
  "date": "2026-11-10",
  "team": null,
  "minutes_season": "2026-27",
  "minutes_published_season": "2025-26",
  "injuries": [
    {
      "player": "Giannis Antetokounmpo",
      "player_id": 203507,
      "team": "MIA",
      "game_id": "0022600150",
      "status": "Probable",
      "reason": "Left knee soreness",
      "report_time": "2026-11-10T17:00:00-05:00",
      "retrieved_at": "2026-11-10T22:30:00+00:00",
      "stale": false,
      "average_minutes": 32.8,
      "games_played": 9,
      "minutes_season": "2026-27",
      "prior_average_minutes": 28.9,
      "prior_games_played": 36,
      "prior_minutes_season": "2025-26"
    }
  ]
}
```

- `status` is the report's own status: `Out`, `Doubtful`, `Questionable`,
  `Probable` or `Available`.
- `player_id` is the canonical athlete id, or `null` when the report's name
  matches no single Athlete Catalog player.
- `report_time` is the report's own time, read from its file name (US Eastern
  offset), or `null` when it cannot be read.
- `retrieved_at` is when the stored report was last confirmed current.
- `stale` is `true` when the game has not started and `retrieved_at` is more
  than 45 minutes old (one missed 30-minute refresh).
- `average_minutes` is the player's regular-season minutes per game in the
  season of the report date's games, `games_played` the games it averages (`0`
  when `average_minutes` is `null`) and `minutes_season` that season, or `null`
  with no minutes (crf04/statsplus#230, #488). `prior_average_minutes`,
  `prior_games_played` and `prior_minutes_season` are the same for the season
  before it. There is no minimum game count: one game is an average over one
  game. The report date's season is read before its Season Cutover, from its
  held candidate, as an Unpublished Season is; the two seasons are never the
  same. Games match on `player_id` across every team he played for that
  season. A row with no `player_id` has `null` / `0` / `null` in both. A season
  whose game logs cannot be read (`season_unavailable`) gives `null` / `0` /
  `null` in that season's fields only; the list is still returned. A player
  whose stored game rows in a season are corrupt gets `null` / `0` / `null` in
  that season's fields.
- `minutes_season` (top level) is the season of the report date's games, the
  one every row's `minutes_season` names when it has minutes, or `null` with no
  minutes service.
- `minutes_published_season` (top level) is the Published Season when the
  minutes were read, or `null` when it could not be read (then every row has
  `null` minutes in both seasons).

#### One player's statuses over a date range

```http
GET /api/injuries?player=<name or player id>&from_date=YYYY-MM-DD[&to_date=YYYY-MM-DD]
```

Lists one player's stored statuses by game, oldest first (crf04/statsplus#494),
so a reader can see why he missed a past game. `player` is a canonical player
id or a full name matched against the season's Athlete Catalog (case,
punctuation and diacritics ignored, no fuzzy match). `from_date` is required;
`to_date` defaults to today's US Eastern date, or the last day of
`from_date`'s season (September 30) when that is earlier; with no `to_date`, a
`from_date` after today is `400 invalid_input` with
`details.parameters: ["from_date"]`. Both are US Eastern
game dates and must fall in one season (October 1 to September 30): a range
that ends before it starts or crosses seasons, which includes any range longer
than a season, is `400 invalid_input` with `details.parameters: ["to_date"]`.
`player` cannot be combined with `date` or `team`, and `from_date` or
`to_date` without `player` is rejected; `details.parameters` names the
offending parameters. A name no catalog athlete has is `400 invalid_input`
with `details.parameters: ["player"]`; a name two catalog athletes share is
`400 invalid_input` with `details.candidates` (`player_id`, `name`, `team`,
sorted by `player_id`), the shape `/api/injury_scenarios` uses for
`teammate`: ask again by `player_id`.

```json
{
  "player": {"player_id": 1628402, "name": "Isaiah Jackson", "team": "LAC"},
  "season": "2026-27",
  "from_date": "2026-11-01",
  "to_date": "2026-11-09",
  "report_coverage": [{"team": "LAC", "team_games": 4, "games_with_report": 3}],
  "statuses": [
    {
      "game_date": "2026-11-08",
      "game_id": "0022600150",
      "matchup": "LAC @ DEN",
      "team": "LAC",
      "status": "Out",
      "reason": "Right ankle sprain",
      "report_time": "2026-11-08T17:30:00-05:00"
    }
  ]
}
```

- `player.team` is his Athlete Catalog team for the season, or `null`.
- `statuses` has one row per game and team whose stored report lists him, in
  game-date order. A game whose stored report does not list him has no row:
  he was not on that report. `game_date` is the game's US Eastern date;
  `matchup` is `TEAM @ HOME` away and `TEAM vs. AWAY` at home; `status`,
  `reason` and `report_time` mean what they mean in the date listing.
- When the stored report lists him twice for one game, the later
  `report_time` is the row. A report row printed for the same teams' game on
  another day does not describe this one.
- A report row whose name matched no single catalog player (`player_id` null
  in the date listing) is never taken for him, even when the name is his.
- `report_coverage` has one entry per team: each team a row lists him for,
  plus his catalog team. `team_games` is that team's stored games in the
  range and `games_with_report` how many of them have a stored report. For a
  traded player both teams appear, each over the whole range.

#### Scheduled refresh

`scripts/injury_refresh.py` stores the report for every game still to tip on
today's Eastern date. Run it as the cron service defined by
`railway.injuries.json` (`0,30 15-23,0-4 * * *` UTC); the service itself acts
only from 11:00 to 23:30 Eastern (so late tips keep fresh evidence), and the UTC
span is wide enough for both halves of the year: extra ticks do nothing. The same report seen again adds no
source snapshot: it only moves `retrieved_at` forward. A provider failure exits
non-zero and leaves the previously stored report in place. It is the only
caller of the NBA injury report; Matchup reads what it stored and never fetches.

### Get Injury Scenarios

```http
GET /api/injury_scenarios?date=YYYY-MM-DD[&game_id=ID][&player=ID_OR_NAME][&teammate=ID_OR_NAME]
```

Authenticated (crf04/statsplus#220, #425). One scenario for each player the
stored report ([Get Injuries](#get-injuries)) lists as Questionable, Doubtful
or Out on that date; Probable and Available get none. Parameters and refusals
are those of Get Injuries, plus the optional `game_id` and `player` (a player
id or full name, case-insensitive) filters. Nothing is stored: every request
rebuilds from the stored injury snapshot.

An absence whose report `reason` starts `G League` (a G League or two-way
assignment) opens no scenario unless `player` names him; the response's
`g_league_skipped` counts those left out (crf04/statsplus#485). `teammate` (a
player id or full name, case-insensitive) keeps only that teammate's rows,
`replacement_starters` and `minutes_jumps` entries in every scenario. It is
matched against the team rosters (either season of the window) of the selected
scenarios, or, when none is selected, of every team on the report. A value that
matches no player there is `400 invalid_input` with
`details.parameters: ["teammate"]`; a full name two players there share is
`400 invalid_input` with `details` `{parameter: "teammate", parameters:
["teammate"], candidates: [{player_id, name, team}]}`, and naming one of them
by `player_id` selects him.

With `player`, a missing or expired on/off split of that scenario (on and off,
this season and, when it joins the window, last season) is fetched from
PBPStats during the request (crf04/statsplus#267): it waits for the shared
upstream slot (all of the request's fetches share one 12 s deadline; it does
not fetch while a warm has reserved the next slot; each provider call is one
attempt that ends, body included, by the deadline; past the deadline a split
fails as an upstream failure does), counts against the caller's
[on/off](#get-onoff-splits) upstream budget, and is cached for 24 hours, so an
identical request makes no upstream call. Its rows never carry
`on_off_not_warmed`; when the fetch fails they carry `on_off_stale` or
`on_off_unavailable` and the response still returns. Without `player` the
request reads the cache only and makes no upstream call. Without Redis, where the budget and spacing cannot be
shared, a named request does not reach PBPStats either: its rows carry `on_off_unavailable`.

Each scenario has `injured` (player, player_id, team, game_id, status,
`reason`, report_time, and `seasons`: `[{season, missed, played}]`, the
Slate season then last season, counting his team's games he missed and played
by the game-log absence rule, team window evidence included
(crf04/statsplus#450); `[]` when unresolved), `limits` (`stale_report`, or `player_unresolved` when the
report's name matched no Athlete Catalog player, in which case there are no
branches) and `branches`: `plays` then `sits` for Questionable or Doubtful,
`sits` only for Out. A branch's `rows` hold one row per rotation teammate
(averaging 15 or more minutes in the window) and market. Scored markets are
`PTS`, `REB`, `AST`, `PRA` and `3PM`; `MIN`, `FGA` and `USG` are `context` rows
that are never flagged.

- `baseline`: the teammate with the injured player: game-log `avg`/`games`,
  on-floor `per36`/`minutes` (on/off `on[]`), and `season_span`.
- `without` (sits only): `avg`, `games`, `season_span` in games the injured
  player missed, by the game-log `players_off` absence rule, team window
  evidence included.
- `off_floor` (sits only): `per36`, `minutes`, `season_span` from
  [on/off](#get-onoff-splits) with the injured player in `off[]`.
- `line`: `value`, `source` and `beat`/`of` counted in the `without` games
  against today's posted line, or `null`. A provider line labelled `alternate`
  or `unpriced` (crf04/statsplus#495) is never today's posted line.
- `shift`: `full_game` and `on_off_per36`, each against its own baseline, with
  the `season_span` each was computed over. `baseline.on_floor_season_span` and
  `off_floor.season_span` name only the seasons that supplied on/off minutes.
- `flagged`: both shifts at least +10%, or both at most -10%.
- `flag_season` (sits, scored rows; crf04/statsplus#485): the one season the
  flag is computed on; the flag is the `seasons` entry for that season (its
  `shift`, `flagged` and `limits`). It is the Slate season when the teammate
  has at least 3 games on each side in it (without him and with him),
  otherwise last season; with no last season in the window it stays the Slate
  season.
- `seasons` (crf04/statsplus#485): one entry per season of the window, the
  Slate season first, so no figure in it spans two seasons. In `plays`, each
  is `{season, baseline: {avg, games, per36, minutes}}` (`USG`:
  `{usage, minutes}`). In `sits`, a scored entry also has
  `without: {avg, games}`, `off_floor: {per36, minutes}`, `line: {beat, of}`
  (`null` without today's line), `shift` (`{full_game, on_off_per36}` or
  `null` when not computed), `flagged` and that season's `limits`; a context
  entry has `without` (MIN, FGA), `off_floor` (`null` for MIN) and `limits`.
  Example (Austin Reaves PTS, LeBron James sits):

  ```json
  "flag_season": "2026-27",
  "seasons": [
    {"season": "2026-27", "baseline": {"avg": 20.0, "games": 5, "per36": 19.8, "minutes": 400},
     "without": {"avg": 25.0, "games": 3}, "off_floor": {"per36": 25.2, "minutes": 200},
     "line": {"beat": 2, "of": 3}, "shift": {"full_game": 0.25, "on_off_per36": 0.2727},
     "flagged": true, "limits": []},
    {"season": "2025-26", "baseline": {"avg": 20.0, "games": 2, "per36": 19.8, "minutes": 300},
     "without": {"avg": 26.0, "games": 2}, "off_floor": {"per36": 24.75, "minutes": 80},
     "line": {"beat": 2, "of": 2}, "shift": null, "flagged": false,
     "limits": ["insufficient", "insufficient_baseline"]}
  ]
  ```

  **Legacy pooled fields, removed in the next release.** On every row,
  `baseline`, `without`, `off_floor`, `line`, `shift`, `flagged` and `limits`
  (with their `season_span` fields) keep their earlier meaning: they sum the
  window's seasons and flag under the earlier rule (no baseline floor, so
  never `insufficient_baseline`). A row can be flagged there and not in its
  `flag_season` entry, or the reverse. Read the flag from `flag_season` and
  `seasons`.
- `on_off_sources` and `on_off_games_missing` (crf04/statsplus#410): the
  sorted, distinct `source` values (`pbpstats`, `statsplus`) of the on/off
  splits the row's numbers summed (the on-floor split, plus the off-floor one
  in `sits` where the row has `off_floor`), and the union of their
  `games_missing` entries (`{game_id, game_date, matchup}`, oldest first;
  `[]` when none). A split with no copy adds nothing to either.
- `pair_window` (crf04/statsplus#467), the same on every row of a teammate in
  both branches: `from`, the date of the first game on either side, and
  `excluded_games`, the teammate's games for this team in the seasons read
  that are on neither side because the two were not teammates then (before
  the injured player joined, or before either player's last team change).
- `limits` (pooled, on the row; one season's, on a `seasons` entry):
  `insufficient` (under 3 games without or under 150 off-floor minutes; never
  flagged), `insufficient_baseline` (`seasons` entries only: under 3 games with
  him or under 150 on-floor minutes; never flagged), `no_line` and
  `stale_report` (row only), `no_baseline`, and the
  on/off limits `on_off_not_warmed` (no cached split; a request without
  `player` never calls PBPStats, the scheduled warm fills the cache, and
  naming the injured player fetches it), `on_off_unavailable` (no cache, or
  the fetch failed with no copy), `on_off_stale` (an expired cached copy,
  kept when the fetch failed), `on_off_unsliceable` (a
  player changed teams in that season, so its whole-season totals cannot match
  the window) and `on_off_seasons_differ` (the on and off states cover
  different seasons). Any on/off limit other than `on_off_stale` blocks the
  flag it is listed beside; the full-game numbers are still returned.

The window is the current season plus last season, each read scoped to its
season (`season_scoped`), so a current season after the Published Season counts
its games as a selected season does. It starts after the later of
the two players' last appearance for a different team, and last season also
needs the injured player's team window for this team that season (a game for
it, or the membership evidence of `players_off[]`; crf04/statsplus#450), the
same window `injured.seasons` counts. Without a team change the
`without` games are those `GET /api/games/game_logs?players_off[]=` returns.
Teammates are the players with a game for the team in the Slate season, minus
players the Athlete Catalog has since placed on another team; before the
team's first game of the Slate season the catalog decides among last season's
roster (an unreadable or empty catalog leaves that roster as the game logs
have it). Teammates listed Out on the same report get no rows
(crf04/statsplus#485). Pooled totals are summed across the window's seasons
before per-36 is derived.

Rotation context (crf04/statsplus#239, from the stored [rotations](#get-rotation);
context only, it never changes which rows are flagged). Every row of a
teammate carries `rotation`, in both branches: the split of
[Rotation without a player](#rotation-without-a-player) for that teammate with
the injured player absent, over the same window, plus `seasons` (the span of
seasons that supplied games), `missing_games` (his game-log `without` games
that have no stored rotation) and `by_season` (crf04/statsplus#485): the same
split for each season that supplied games, Slate season first, each with its
`season` and `missing_games`. Each side carries `minutes_per_game_played`
beside `minutes`. Seasons with no stored rotations contribute
nothing; `rotation` is `null` when no stored game in the window gives the
teammate a line. A scenario also has:

- `rotation_starts`: `{starts, games, by_season}`, the injured player's own
  starts over the stored games he played (after his own last team change), so
  "started in his place" is only claimed for a regular starter; `{0, 0}` with
  no stored games. `by_season` is `[{season, starts, games}]`, Slate season
  first.
- `replacement_starters`: teammates in the window whose start rate is higher
  without him than with him (a side with no games counts as rate 0) and who
  started at least one without game, by `starts_without` high to low, then name.
  Each has `name`, `starts_without`, `games_without`, `starts_with`,
  `games_with`, and `by_season` with those counts per season. A teammate whose split is insufficient is never listed.
- `minutes_jumps`: teammates in the window who are not in the 15+ MPG set, whose
  split is sufficient (3 or more without games) and whose `minutes_change` is
  6.0 or more, by `minutes_change` high to low. Each has `name` and `rotation`;
  they carry no scored rows and are never flagged.

### Get Slate Edges

```http
GET /api/games/slate/edges?date=YYYY-MM-DD
GET /api/games/slate/edges?fallback=previous_game_day
GET /api/games/slate/edges?fallback=next_game_day
```

Anonymous (crf04/statsplus#211), like [Get Slate](#get-slate). One read for the home page in place of
one Matchup read per game (crf04/statsplus#204). `date` means exactly what it
means on [Get Slate](#get-slate): absent is the current ET Slate Date, and a
malformed value (including an empty `?date=`) is the same `400 invalid_input`.
Every other Slate refusal (such as `404 resource_not_found` for a season with no
stored schedule) is returned unchanged. `fallback=previous_game_day` and
`fallback=next_game_day` resolve the day through the same rules as [Get Slate](#get-slate), and the response's
`slate_date` names the day it answered; the body has no other change.

The route composes the Slate for the date and, for each of its games, the
Matchup document [Get Matchup](#get-matchup) serves, so a ticker cell and a
Matchup page cannot disagree about one game. Every Matchup is composed from one
Publication snapshot with a stored-only injury reader: the route calls no NBA or
DFS provider and writes nothing.

```json
{
  "slate_date": "2026-04-10",
  "games": [
    {
      "game_id": "0022501171",
      "effects": [
        { "canonical_id": 1628970, "name": "Miles Bridges", "tricode": "CHA",
          "season_scoring": 17.1, "value": -0.0823, "thin": false }
      ],
      "leaders": [
        { "canonical_id": 1628970, "name": "Miles Bridges", "tricode": "CHA",
          "season_scoring": 17.1, "market": "REB", "value": 0.1104, "thin": false }
      ],
      "scores": [ { "canonical_id": 1628970, "value": -0.0823 } ]
    }
  ],
  "spotlight": {
    "best": {
      "game_id": "0022501172", "canonical_id": 1630539, "name": "Jaime Jaquez Jr.",
      "tricode": "MIA", "opponent": "WAS", "season_scoring": 15.4, "value": 0.0674,
      "reason": { "base": "play_types", "slice_key": "Transition", "share": 0.291,
                  "league_average_share": 0.183, "opponent_rank": 29,
                  "opponent_percent_vs_league": 18.8 }
    },
    "toughest": null
  },
  "trailing": []
}
```

- `games` has one entry per Slate game, in the Slate's order; it is empty when
  the Slate has none, and `spotlight` is then `{ "best": null, "toughest": null }`.
- `trailing` lists the input families the scores read from their previous
  season, merged from the games' Matchups in the
  [Matchup `trailing`](#trailing-inputs) shape and order; `[]` when nothing
  trails or the Slate has no game.
- A player's season PTS score is the Matchup's `scores.PTS.season` Blend
  `value`; when that market has no Blend and names no `missing_inputs`, its
  single component's `value` (the rule the Matchup page uses). A player with no
  such score is unscored. `thin` is that cell's thin flag.
- `scores` lists every scored player of the game's Matchup as
  `{ canonical_id, value }` with no scoring floor, in the Matchup's own player
  order, Rotation Players (crf04/statsplus#459) included; so do `effects` and
  `leaders`.
- `effects` holds up to three of those players whose `season_scoring` is at
  least 8, ordered by `|value|` descending (ties: higher `season_scoring`, then
  lower `canonical_id`). A thin player is included, flagged `thin`.
- `leaders` (crf04/statsplus#470, the home ticker) holds up to five rows of the
  same shape plus `market`, one of the player-level markets `PTS`, `REB`, `AST`,
  `3PM`, `PRA`, `PR`, `PA`, `RA`, `FGA`, `FGM`, `FG2A`, `FG2M`, `FG3A`. Each
  player whose `season_scoring` is at least 8 contributes at most one row: his
  season cell with the largest `|value|` across those markets (ties: that
  market order), each market's cell read by the rule above from
  `scores.<market>.season`. A market with a volume floor (crf04/statsplus#514)
  is a candidate only when the Matchup row's `season_per_game` reaches it:
  `3PM` and `FG3A` need 2.0 `FG3A`, `FG2M` and `FG2A` 3.0 `FG2A`, `AST` 2.0
  `AST`, and `REB` 3.0 `REB` per game; an unknown rate clears none. Rows are
  ordered as `effects` are and the first five kept. STL, BLK and their sum STKS are left out because they always score the
  opponent's team rate, so every player on a team carries the same value; TOV,
  FTA and FTM are left out because they fall back to the team rate for about
  half the teams early in a season.
- `spotlight.best` is the largest positive season PTS Blend `value` across all
  games among non-thin Blends (a single component never qualifies) of players
  with a line (never a Matchup row whose `player_source` is `rotation`) whose
  `season_scoring` is at least 12; `spotlight.toughest` is the most negative by
  the same filter. Each is `null` when no player qualifies. `opponent` is the
  tricode of the side the player does not play for.
- `reason` chooses between the pick's two largest `play_types` slices by Season
  `share`: the slice whose opponent Defense Sheet `<slice>:PTS` Season
  `percent_vs_league_average` pushes hardest in the score's direction (largest
  for a positive score, most negative for a negative one). `share` and
  `league_average_share` are the player's Season diet values;
  `opponent_rank` and `opponent_percent_vs_league` are that Defense Sheet row's
  `rank` (the existing scale, 30 = allows the most) and
  `percent_vs_league_average`. `reason` is `null` when neither of the pick's two
  slices has an opponent PTS reading; the pick is still the extreme.
- A game whose Matchup cannot be read (a refused or incomplete stored read)
  contributes `effects: []`, `leaders: []`, `scores: []` and no pick; the response is still
  `200`.
- The per-game Matchups are composed one at a time in Slate order, from the one
  Publication snapshot, each reduced to its game's entry before the next. With
  Redis enabled (`ENABLE_CACHE`, and
  `SLATE_EDGES_CACHE_ENABLED`, default `true`) the whole response is also
  cached under `slate:edges:v9:<sha256>`, keyed on the slate date, the
  evidence season, the Publication generation (live pointers and retained
  history rows), each game's id, status and tip time, every Matchup score and
  Diet baseline setting (game-count and per-Base volume floors), and the
  8/12 PPG, top-three and leader limits (markets and top five), so a new publication or a game starting or finishing misses.
  The key has no user: the response is the same for every caller. A stored
  injury or Player Pool change moves none of those, so a cached response can
  lag such a change by up to `SLATE_EDGES_CACHE_TTL_SECONDS` (default 300)
  before it expires. A Redis failure is a miss, never an error.
- Composed Matchups are also cached (crf04/statsplus-backend#422) under
  `matchup:composed:v5:<sha256>` by `MATCHUP_CACHE_ENABLED` (default `true`)
  for `MATCHUP_CACHE_TTL_SECONDS` (default 300), and
  [Resolve every Target](#resolve-every-target-against-one-slate-date) reads
  them. The key is the evidence season; the Publication generation (live
  pointers and retained history rows); for a game of an earlier season, the
  retained prior-season Publication its participants come from (a correction
  or revocation there misses; a game whose retained Publication cannot be
  named is not cached); the whole Slate game (id, teams, tip time, status state and label, so a live
  clock or period misses, projection state and each team's targetable count,
  which move with every stored Out); whether the tip time has passed; the
  Slate's pool freshness block with
  each provider's own status and `retrieved_at`, so one provider's new poll
  misses though the oldest stamp holds); each snapshot stream's freshness
  label (a fresh and a stale capture of one generation compose different
  `freshness` sections); the `freshness.stats` block (stats completion and its
  stale or fresh status), read on the same repeatable-read snapshot as the
  compose stored under it, so a hit reports its own document's stats
  freshness; and every Matchup score, Diet baseline, schedule-age
  and pinned-season setting. A retained Publication that composition reads
  but the key did not name (activated in between) is returned uncached. Four stored inputs are not keyed and can lag a cached Matchup by
  `MATCHUP_CACHE_TTL_SECONDS` (accepted on crf04/statsplus#217, each being rare
  and without a cheap identity): stored injuries and Outs that do not move the
  Slate's targetable counts; durable Last-15 governance observations; projection
  statistic-mapping replays; and canonical-log sync completion for a final
  game. `SECTION_TREATMENT` and `ACCEPTED_LAG_INPUTS` in
  `app/services/matchup_reuse.py` classify every section of the Matchup as
  keyed, rebuilt per read, or reading one of those inputs. The edges miss path
  composes every Matchup fresh and only writes the cache, so its own
  `SLATE_EDGES_CACHE_TTL_SECONDS` never stacks on a cached Matchup. The stored
  document is the JSON round trip of the composed one, but its `provenance`
  and `coverage` (each stream's `age_seconds` and freshness) are rebuilt from
  the request's own snapshot on every read, and every schedule stamp
  (`provenance.sources.schedule`, `freshness.schedule`, the schedule section's
  `collected_at`) comes from the request's own Slate, so a hit equals an
  uncached read and a schedule refresh does not miss.
  Within a process the captured Publication snapshot is reused while the live
  generation (one payload-free statement) is unchanged, for at most
  `SNAPSHOT_REUSE_MAX_AGE_SECONDS` (default 60; `0` captures every request),
  because a capture stamps each stream's `age_seconds`.

### Get Board

```http
GET /api/games/board?date=YYYY-MM-DD[&season=YYYY-YY][&market=CODE][&game=<nba_game_id>][&team=ABBR][&sources=a,b,...][&moves=true]
Authorization: Bearer <firebase-id-token>
```

Authenticated and read-only (crf04/statsplus#373). Every posted line on one US
Eastern date, for the connector's `get_board`. It reads stored data only: the
date's games, one Player Pool read covering all of them, the stored injury
report in one statement, every game's latest sportsbook rows in one statement,
and the athlete catalog rows of players outside the pool in one statement, all
on one repeatable-read snapshot. It composes no Matchup and calls no provider.

- `date` is required, `YYYY-MM-DD`.
- `season` (optional, canonical) names the schedule that holds the date; omitted,
  it is the date's own season, as on the Slate.
- `market` is one Statistic Catalog market category (`PTS`, `FG3A`, `FTA`, ...),
  exact case. Without it the response is the market index.
- `game` (a 10-digit NBA game ID) and `team` (an NBA tricode, any case) keep only
  that game, or that team's game and its players.
- `sources` is a comma-separated list of providers (`dabble`, `prizepicks`,
  `underdog`, `novig`, `kalshi`, `polymarket`) and books (`draftkings`,
  `fanduel`, `betmgm`, `williamhill_us`, `betrivers`, `fanatics`,
  `hardrockbet`, `pinnacle`, `prophetx`). It narrows the
  rows, each row's `lines`, `line_prices` and `book_lines.books`, the index's
  counts, and the top-level `sources` list.
- `moves` is `true` or `false` (the default). `true` needs `market`; see
  [Line moves](#line-moves).
- An unknown market, a malformed value, a repeated parameter (other than
  `sources`) or any other parameter is `400 invalid_input` with
  `details.parameters` naming it. A date with no games is `200` with
  `"games": []`.

Index (no `market`):

```json
{
  "date": "2026-01-15",
  "season": "2025-26",
  "games": [
    {"game_id": "0022500601", "label": "GSW @ LAL", "tip": "2026-01-15T23:30:00Z", "status": "live"}
  ],
  "sources": [
    {"source": "dabble", "kind": "provider", "status": "fresh", "retrieved_at": "2026-01-15T23:58:00Z"},
    {"source": "prizepicks", "kind": "provider", "status": "stale-served", "retrieved_at": "2026-01-15T23:40:00Z"},
    {"source": "draftkings", "kind": "sportsbook", "status": "fresh", "retrieved_at": "2026-01-15T23:57:00Z"},
    {"source": "fanduel", "kind": "sportsbook", "status": "stale-served", "retrieved_at": "2026-01-15T22:40:00Z"}
  ],
  "markets": [
    {"market": "PTS", "players": 4, "book_only_unnamed": 1, "sources": ["dabble", "prizepicks", "draftkings"]},
    {"market": "FG3A", "players": 2, "book_only_unnamed": 0, "sources": ["dabble"]}
  ]
}
```

Market mode (`market=PTS`) drops `markets`, adds `players_total` (rows after
filters) and `"omitted": {"book_only_unnamed": 1}`, and gives each game its
`players`:

```json
{
  "player_id": 1628369,
  "name": "Jayson Tatum",
  "team": "BOS",
  "injury_status": "Questionable",
  "lines": {"dabble": 27.5, "novig": 9.5, "prizepicks": 28.5},
  "line_prices": {"dabble": {"over": -122, "under": -122}},
  "line_labels": {"novig": "alternate", "prizepicks": "line-only"},
  "book_lines": {
    "as_of": "2026-01-15T23:57:00Z",
    "closing": false,
    "books": [
      {"book": "draftkings", "line": 27.5, "over": -128, "under": 100, "updated_at": "2026-01-15T23:57:00Z",
       "stale": false}
    ]
  }
}
```

- Games are ordered by tip, then label. `status` is `final` once the game is
  final, `live` once it has started (its tip has passed or the catalog says it
  is in progress), else `scheduled`.
- Players are ordered within a game by team tricode, then name, then player
  ID. Paging relies on this order being stable. A player appears only when at
  least one source posts the market. A player ruled Out stays in, with
  `injury_status` `"Out"`; `injury_status` is the stored report's `Out`,
  `Doubtful`, `Questionable` or `Probable`, else `null` (not listed,
  `Available`, or no usable report).
- Players come from the Player Pool for the date's games, plus every player a
  book quotes for the market in a game whose pool has no row for him (a late
  call-up or a rookie the DFS providers do not post). Such a row has
  `"lines": {}` and `"line_prices": {}`, and its `name` and `team` are the
  athlete catalog's for the season. `team`, `game` and `sources` apply to these
  rows as to any: a player quoted only by books `sources` drops is not listed.
  The index's `players` counts include them.
- A quoted player outside the pool whom the athlete catalog lacks, or lists
  without a team, is not a row, since without a team it can be neither filtered
  by `team` nor ordered. Market mode counts these players in
  `omitted.book_only_unnamed` and the index in each market's
  `book_only_unnamed`, after `game` and `sources`. A `team` filter keeps them in
  the count, because they are quoted in that team's game. A market quoted only
  for such players is still listed in the index, with `"players": 0`.
- `lines` and `line_prices` are the Matchup row's, for this market only.
  `line_prices` holds American prices as posted, `null` for a missing side; a
  provider with no per-pick price (PrizePicks, or Dabble on a line that is not
  near-even) is absent from it.
- `line_labels` (crf04/statsplus#495) is the Matchup row's `line_labels` for
  this market only, `{provider: label}`: `line-only`, `alternate` or
  `unpriced` for each `lines` entry with no `line_prices` entry, `{}` when
  every line is priced. An `alternate` or `unpriced` line is not that
  provider's line for the player and does not disagree with the other sources.
- `book_lines` is the Matchup's `book_lines` entry for this market without the
  best-price flags, or `null` when no book quotes it. `as_of` is the newest
  book's update and `closing` is `true` when every listed book's quote is a
  closing quote. Each book carries the Matchup's `stale` (crf04/statsplus#496):
  its quote is more than 60 minutes old and its game has not started.
- A started game reads its closing set, as every pool read does, so a line
  posted after the tip is not shown.
- `sources` lists each provider the pool reports (the
  `freshness.pool.providers` vocabulary: `fresh`, `stale-served`, `missing`,
  and `closing` when every game read has started), then each book quoting a
  game read in the same vocabulary (crf04/statsplus#496). A book is judged on
  its quotes for the games that have not started: `retrieved_at` is the newest
  of their updates, and its status is `stale-served` when that is more than 60
  minutes old, else `fresh`. A book whose every quoted game has started is
  `closing`, with the newest update of all its quotes. A book can be `fresh`
  while its quotes for one game are stale; each row's `book_lines.books[].stale`
  says which. Times are UTC with a `Z` suffix.

#### Line moves

With `moves=true` (crf04/statsplus#491), each row adds `moves` and the board
adds `moves_sources` and `pulled`. Every other field is unchanged, and without
`moves` the response is exactly the one above. Only the sportsbooks have line
history: the DFS and prediction-market providers have none yet.

```json
"moves": {
  "draftkings": {
    "open": {"line": 27.5, "over": -110, "under": -110, "seen_at": "2026-01-15T03:00:00Z"},
    "previous": {"line": 28.5, "over": -115, "under": -105, "changed_at": "2026-01-15T23:57:00Z"},
    "unchanged": false
  },
  "fanduel": {
    "open": {"line": 28.5, "over": -105, "under": -115, "seen_at": "2026-01-15T03:00:00Z"},
    "previous": null,
    "unchanged": true
  }
}
```

```json
"moves_sources": ["betmgm", "betrivers", "draftkings", "fanatics", "fanduel", "hardrockbet",
                  "pinnacle", "prophetx", "williamhill_us"],
"pulled": {
  "draftkings": [
    {"game_id": "0022500602", "player_id": 1630573, "name": "Sam Hauser", "team": "BOS",
     "line": 9.5, "over": -120, "under": 100, "seen_at": "2026-01-15T15:00:00Z"}
  ]
}
```

- `moves_sources` names the sources with line history: the books `sources`
  keeps. A provider in `lines` never has a `moves` key, so a row whose only
  cells are providers' has `"moves": {}`.
- "Today" is the date's US Eastern day, from 00:00 ET. A value is a line with
  its Over and Under prices (`null` for a side with no price).
- `moves` has one key per book in the row's `book_lines.books`, by name. `open`
  is the value in force at 00:00 ET, or the first value for a line first
  posted later that day; its `seen_at` is when that value was stored, the
  evening before for a book's opening line. `previous` is the value before the
  current one, with `changed_at` the time the current value replaced it, or
  `null` when the value never changed today. `unchanged` is `true` exactly
  when `previous` is `null`. A book re-posting the same line and prices, after
  a pull or not, is not a move; a change to either price is. A line that moved
  and moved back is `unchanged: false` with the intermediate value as
  `previous`.
- `pulled` lists, per book, each player and market the book posted today, or
  that was in force at 00:00 ET, and no longer posts (a line pulled the evening
  before is listed too), in game, team, name and player ID order, with its last
  value and `seen_at`, when that value was stored. When the book pulled it is not
  stored: a pull writes no history row. A book with nothing pulled is absent.
  `game`, `team` and `sources` narrow it as they narrow rows, and a player the
  catalog cannot name or place on a team is not listed.
- Book history is `sportsbook_prop_quotes`: a row per change of a book's line or
  price, first post, re-post after a pull, and closing; it is never pruned, so
  any date is served. The extra read is one statement on the board's snapshot,
  through the table's series index for the date's games and the market.

The board is not a research action and records no usage event.

### Get Matchup

```http
GET /api/games/matchup?game_id=<nba_game_id>
Authorization: Bearer <firebase-id-token>
```

Returns one complete stored matchup document. `game_id` is one nonempty NBA
string. Missing, empty, repeated, whitespace-padded, or extra parameters return
`400 invalid_input`; an unknown game in a populated current-season Event
Catalog returns `404 resource_not_found`. If no schedule is stored at all, the
route returns `503 provider_unavailable`.

The request makes no NBA Stats, PBP Stats, or DFS Board call. It composes the
Event Catalog, newest reusable stored Player Pool containing the game, durable
player-log summaries, Season Player Diet facts, and the newest stored team
Season and exact team Last-15 windows no later than the Slate Date. Before tip,
the separately gated injury service reads stored evidence only (fresh through
35 minutes, stale through two hours) and never calls the NBA injury report; the
scheduled refresh stores it. At or after tip it retains the final stored
observation.
A missing/degraded pool or stats surface remains a truthful `200` with empty or
nullable data and explicit freshness/availability; no request-time provider
fallback, fabricated zero, Season-for-Last-15 substitution, or estimate is
used. This rule also governs past games: only a Player Pool snapshot still
servable under its landed stored-pool rules may populate `players`.

Top-level fields are required:

```text
game, experience, as_of, league, teams, players, injuries, game_context, freshness
```

`game_context` is described under [Game context](#game-context).

`as_of` has the [Unscheduled Matchup's](#get-unscheduled-matchup) shape and
meaning: `season` is the Published Season (a trailing section's own `season`
can be the previous one), and `season_defense`, `last_15_defense` and
`player_diets` are the Eastern dates of the windows and Diet evidence used, or
`null` when that section is not `available` or no Diet is stored.

`experience` is the additive Historical Matchup declaration (#208, #209). It is
always present, so a client never infers the mode from tip dates, empty arrays,
or freshness markers:

```json
{
  "mode": "historical",
  "player_source": "game_logs",
  "sections": {
    "schedule": {
      "status": "available",
      "source": "event_catalog",
      "context": "completed_season_catalog",
      "unavailable_reason": null,
      "collected_at": "2026-03-30T04:10:00+00:00"
    },
    "participants": {
      "status": "available",
      "source": "player_game_logs",
      "context": "completed_season",
      "unavailable_reason": null
    },
    "season_defense": {
      "status": "available",
      "source": "team_matchup_publication",
      "context": "completed_season",
      "unavailable_reason": null,
      "season": "2025-26",
      "window_games": null
    },
    "last_15_defense": {
      "status": "unavailable",
      "source": null,
      "context": null,
      "unavailable_reason": "no_point_in_time_snapshot",
      "season": null,
      "window_games": null
    },
    "injuries": {
      "status": "unavailable",
      "source": null,
      "context": null,
      "unavailable_reason": "no_pregame_snapshot"
    }
  }
}
```

`mode` is `historical` for a completed, non-postponed Regular Season game whose
governed Player Pool contributes no player for either team; it is `current`
otherwise. A closing projection set with memberships always contributes
players, so this is exactly "a final Regular Season game with no archived
closing projections". A final game with governed archived projection evidence,
or with any still-servable stored Player Pool, therefore keeps the
evidence-appropriate existing experience, as does every scheduled or live game.
`player_source` is `game_logs` in historical mode and `player_pool` otherwise.
It names the source of the Participants: in current mode a player row's own
`player_source` may also be `rotation` (a Rotation Player, below), which never
changes the experience, the `participants` section or the targetable counts.

`sections` always contains exactly `schedule`, `participants`,
`season_defense`, `last_15_defense`, and `injuries`. Every section carries its
own `status` (`available | unavailable | missing`), `source`, `context`, and
`unavailable_reason`; no section's evidence governs another's. The two defense
sections also carry `season`, the `YYYY-YY` Serving Season of the Publications
the window was served from (the earliest when a trailing family's Base sits
beside a switched one; `null` when the section is not available), and
`window_games`, always `null` until Last 15 serves a window shorter than 15
games (crf04/statsplus-backend#548). Each `league.surface_availability` Base
window carries the same two keys for that Base alone (`season` is `null`
unless the Base window is available), so a section that mixes a trailing Base
with a switched one still names each Base's own season. After a Season
Cutover a trailing section's `season` is the previous season while the
top-level `as_of.season` stays the Published Season. `source` is one
of `event_catalog`, `player_game_logs`, `player_pool`,
`team_matchup_publication`, `rotowire`, or `null`. The injuries section still
reports `rotowire` although the data is the NBA official report: the web
decoder pins that literal, so renaming it is a coordinated web change. `context` is one of
`completed_season_catalog`, `current_season_catalog`, `completed_season`,
`pregame`, `posted_markets`, `current`, `latest`, or `null`;
`completed_season` is the label a client renders beside a completed-season
window (hindsight in a Historical Matchup). `latest` appears only in an
Unscheduled Matchup (see Get Unscheduled Matchup).

The Schedule section is always `available` and additionally carries
`collected_at`, the same Event Catalog collection time reported by
`freshness.schedule`. Completed-season Schedule evidence is immutable, so that
age never makes the section stale; the unchanged `freshness.schedule` surface
keeps its existing age-based `fresh`/`stale`/`missing` status.

A Defense Sheet section is `available` whenever any of its five governed Bases
is available for that window, so an unavailable Last-15 window, a missing
Player Pool, missing participants, unavailable injuries, and a missing legacy
`stats_tables` freshness marker can none of them suppress an available Season
Defense Sheet. `league.surface_availability` remains the sole per-Base
authority, and a section that is not available repeats the first governed Base
reason. In historical mode a Last-15 window with no available Base reports
`no_point_in_time_snapshot`, because no point-in-time snapshot was captured for
a completed game.

The Participants section reports `game_logs_incomplete` when the game's
canonical player-log synchronization is not complete and `no_game_log_rows`
when it is complete but names nobody on either team; in current mode it reports
`player_pool_unavailable` when no stored pool player belongs to the game. In
historical mode the Injuries section never presents current injury data. A
stopped game serves only its retained pre-tip snapshot, so a retained snapshot
is `available` with context `pregame` and anything else is
`unavailable/no_pregame_snapshot`.

This block is purely additive. Every other field, value, and error contract on
this route is unchanged in both modes, so a frontend that ignores `experience`
behaves exactly as it did before backend-first rollout.

`game` is the same header as a Slate card. `teams` is ordered away then home,
and its targetable counts reflect the returned stored pool players. Canonical
NBA player IDs are JSON integers; NBA game IDs remain strings.

`league.defense_sheet` and every `teams[].defense_sheet` contain exactly these
six Bases, in this order:

```text
play_types, shot_zones, shot_types, assist_locations, traditional, rebound_types
```

`shot_types` lists no `Less Than 10 ft:FG3A` or `Less Than 10 ft:FG3M` row
(crf04/statsplus#437): no three is taken inside 10 ft, so those stored metrics
hold only stray mis-tags whose ranks would read −100% or thousands of percent.
The scores still read them, where the player's own threes there weigh nothing.

Each shot type also has three derived rows, summed at read time from its
published stats and never part of a publication: `<slice>:PTS`
(`2 x FG2M + 3 x FG3M`, crf04/statsplus#315), and `<slice>:FGM`
(`FG2M + FG3M`) and `<slice>:FGA` (`FG2A + FG3A`, crf04/statsplus#454). They
rank and compare to the league like every other row. `<slice>:FGM` lists only
`["FGM"]` and `<slice>:FGA` only `["FGA"]` in `markets`: each is the overall row
those markets display, and no Matchup Score reads a derived row.

`rebound_types` (crf04/statsplus#234) is the ledger-owned Rebound Types Base,
listed directly after `traditional`. Its rows have exactly the shape of the
`assist_locations` rows above and are keyed, like every Base's rows, in
ascending key order. There are six, keyed by the provider field names, and each
is the rebounds the team's opponents collected per 48 off one kind of miss:

| `key` | What the opponent collected |
| --- | --- |
| `DefTwoPtRebounds` | defensive rebounds off two-point misses |
| `DefThreePtRebounds` | defensive rebounds off three-point misses |
| `FTDefRebounds` | defensive rebounds off free-throw misses |
| `OffTwoPtRebounds` | offensive rebounds off two-point misses |
| `OffThreePtRebounds` | offensive rebounds off three-point misses |
| `FTOffRebounds` | offensive rebounds off free-throw misses |

Every row's `markets` is `["REB", "PR", "RA", "PRA"]`. A team's six `season`
values add up to its `traditional` `OPP_REB` row, and likewise for `last_15`:
both count only player-credited rebounds, so team-only rebounds are in neither.
A slice includes both how often the team misses that shot type and how well it
secures those misses. Rank, `percent_vs_league_average` and `sigma_deviation`
use the same convention as every other row (rank 1 allows the fewest). When the
Base cannot be served (its streams are not yet activated, a game has not
derived the split, or the six slices fail to add up to `OPP_REB`) the Base is
still listed: its `league.surface_availability` window is `missing` or
`unavailable` with a reason (for example `rebound_type_evidence_incomplete`),
its rows are `[]`, and it is never zero-filled. Because the Base was added after
this response's contract was set, it is outside the aggregate `status` and
`retrieved_at` of `freshness.team_matchups[window]` and `freshness.player_diets`
and outside the Defense Sheet section status; it is still listed per Base in
their `surfaces`. A window or Diet that was `fresh` stays `fresh` while the
Base is unavailable. The REB, PR, RA and PRA Matchup Scores read this Base as
a second component beside `traditional`; when it is unavailable they use
`traditional` alone, with `missing_inputs` unchanged.

Each league row is `{ key, season, last_15 }`; an available window is
`{ average_allowed_per_48, sigma }`. Each team row is
`{ key, label, markets, season, last_15 }`; an available window is
`{ allowed_per_48, percent_vs_league_average, sigma_deviation, rank }`.
`markets` lists the Stat Categories whose Matchup Score reads the row, combined
markets (PA, PR, PRA) included.
Keys match exactly between team and league rows. Values, population sigma,
sigma deviation, and rank are backend-derived from the stored 30-team raw fact
set. `league.defensive_columns` and `teams[].defensive_columns` contain exactly
`OPP_TOV`, `OPP_STL`, and `OPP_BLK`; their league windows use
`{ average_per_48, sigma }` and their team windows use
`{ per_48, percent_vs_league_average }`.

`league.surface_availability[base][season|last_15]` is the sole team-window
status authority:

```json
{
  "status": "available | unavailable | missing",
  "unavailable_reason": null,
  "season": "2025-26",
  "window_games": null
}
```

When the status is not `available`, every metric value for that Base/window is
`null`. In particular, exact Synergy play types Last-15 is always `null` with
`status: "unavailable"` and `unavailable_reason: "provider_window_unsupported"`;
Season values are never substituted. Before every canonical team has 15
completed governed games the Last-15 window has not opened: each Last-15
defense Base reports `status: "missing"` with
`unavailable_reason: "insufficient_governed_games"` league-wide, while Synergy
play types keeps its permanent `provider_window_unsupported` precedence. After
a season cutover, a Base of a trailing family (team defense Season window,
Synergy) serves its previous-season Publication as `available`; see
[Trailing inputs](#trailing-inputs). Any other Base whose Publication is still
on the previous season (typically Last-15, until its first new-season
composition) reports `status: "missing"` with
`unavailable_reason: "window_not_ready"` when no stored new-season observation
already names it `insufficient_governed_games`; a
Publication on a later season than the published one reports
`publication_season_mismatch`. Independently published Season and
Last-15 scopes can contain different metric identities; the affected
Base/window becomes `unavailable/legacy_surface_incomplete` rather than making
the request fail or inventing the absent metric. An event team outside the
governed franchise fact set makes otherwise available Base/windows
`missing/team_not_in_governed_roster`, while the known game header and other
stored response sections still return.

There are exactly two row-level exceptions while a Base/window remains
`available`. A `play_types` window may omit every `<PlayType>:TOV` and
`<PlayType>:FTT` row (crf04/statsplus#416): a Synergy Publication composed
before them carries only `PTS` and `POSS`, its new rows are absent (or `null`
in a window when the other window supplies them), and the TOV, FTA and FTM
scores reading them have no `play_types` component and name no gap. The other
is that a legacy traditional Season or Last-15 snapshot may omit any
traditional row other than `OPP_TOV`, `OPP_STL` and `OPP_BLK`. That covers a
pre-OPP_REB snapshot and every stored legacy snapshot's missing
`OPP_PTS`, `OPP_AST`, `OPP_FGM`, `OPP_FGA`, `OPP_FG3M`, `OPP_FG3A`, `OPP_FTM`
and `OPP_FTA` (crf04/statsplus#407): only the ledger team-window Publication
carries those eight. If the other window supplies such an identity, its league
and team row windows are `null` only for the legacy scope, while traditional
availability and the `OPP_TOV`, `OPP_STL`, and `OPP_BLK` rows and defensive
columns stay available. A score window that reads the absent row has no
`traditional` component and names `team_defense:traditional` in
`missing_inputs` (REB then has `components: {}` / `blend: null`); the other
window remains computable. Every other missing or divergent metric identity
still downgrades the entire affected Base/window to
`unavailable/legacy_surface_incomplete` and nulls all of its row windows. The
expected traditional identity set is the union across the independently stored
windows (plus the required defensive columns), with those nine rows excluded
for the compatibility carveout; for example, an `OPP_PF` row present in only
one window downgrades the other window locally.

Shot-zone row markets are constrained by the slice as well as the statistic.
Restricted Area, In The Paint (Non-RA), and Mid-Range FGA rows target only FGA
and FG2A; Corner 3 and Above the Break 3 FGA rows target only FGA and FG3A.
Two-point-zone FGM lists `["PTS","FGM","FG2M","PA","PR","PRA"]`, while
three-point-zone FGM lists `["PTS","3PM","FGM","PA","PR","PRA"]`. Shot-type
FG2M lists `["PTS","FGM","FG2M","PA","PR","PRA"]` and FG3M lists
`["3PM","PTS","FGM","PA","PR","PRA"]`: the PA, PR, and PRA scores build their
shot components from the PTS part, which reads those rows. Traditional rows
list the markets whose `traditional` component reads them: `OPP_PTS`
`["PTS","PA","PR","PRA"]`, `OPP_AST` `["AST","PA","RA","PRA"]`, `OPP_REB`
`["REB","PR","RA","PRA"]`, `OPP_FGM` `["FGM"]`, `OPP_FGA` `["FGA"]`,
`OPP_FG3M` `["3PM"]`, `OPP_FG3A` `["FG3A"]`, `OPP_FTM` `["FTM"]`, `OPP_FTA`
`["FTA"]`, `OPP_TOV` `["TOV"]`, `OPP_STL` `["STL","STKS"]` and `OPP_BLK`
`["BLK","STKS"]`. Order is part of the contract.
Those five slices are the complete nonoverlapping shot-zone response vocabulary;
stored Left/Right Corner 3 children, Backcourt, and unknown duplicate slices are
not emitted or aggregated. If any of the five aggregate slices is absent, the
affected Base/window is `unavailable/legacy_surface_incomplete`.

Shot-type response keys canonicalize the stored lookup vocabulary to the same
three slice names used by Player Diets: `Catch and Shoot`, `Pullups`, and
`Less Than 10 ft`. Team and league keys retain their stat suffix after that
canonical slice. A missing or unknown stored shot type makes only that
Base/window `unavailable/legacy_surface_incomplete`; divergent keys never leak.

Each stored pool player has this shape:

```json
{
  "canonical_id": 2544,
  "name": "LeBron James",
  "team_id": 1610612747,
  "tricode": "LAL",
  "player_source": "player_pool",
  "stat_categories": ["FGA", "PTS"],
  "focal_game_line": null,
  "posted_markets": ["FGA", "PTS"],
  "provenance": {
    "prizepicks": ["FGA", "PTS"],
    "underdog": ["PTS"]
  },
  "lines": {
    "prizepicks": { "FGA": 19.5, "PTS": 27.5 },
    "underdog": { "PTS": 27.5 }
  },
  "line_prices": {
    "underdog": { "PTS": { "over": -112, "under": -112 } }
  },
  "season_scoring": 25.4,
  "last_five_games": [
    {
      "game_id": "0022500570",
      "game_date": "2026-01-12",
      "matchup": "LAL vs. MIA",
      "minutes": 36.0,
      "stats": { "FGA": 19.0, "PTS": 28.0 }
    }
  ],
  "season_averages": { "FGA": 18.6, "PTS": 25.4 },
  "season_per_game": { "AST": 7.9, "FG3A": 6.1, "FGA": 18.6, "PTS": 25.4, "REB": 7.2 },
  "last_10_minutes": [35.0, 36.0],
  "diet_shares": {
    "play_types": [
      {
        "key": "Transition",
        "season": {
          "share": 0.19,
          "volume": 95.0,
          "games_played": 20,
          "volume_unit": "possessions",
          "league_average_share": 0.321,
          "sigma_deviation": 1.08
        }
      }
    ],
    "shot_zones": [],
    "shot_types": [],
    "assist_locations": [],
    "rebound_types": []
  },
  "diet_thin": {
    "play_types": false,
    "shot_zones": true,
    "shot_types": true,
    "assist_locations": true,
    "rebound_types": true
  },
  "scores": {
    "PTS": {
      "season": {
        "components": {
          "play_types": { "value": 0.08, "thin": false },
          "shot_zones": { "value": 0.12, "thin": false }
        },
        "blend": { "value": 0.10, "thin": false },
        "missing_inputs": ["player_diet:shot_types"]
      },
      "last_15": {
        "components": {
          "shot_zones": { "value": -0.03, "thin": true }
        },
        "blend": { "value": -0.03, "thin": true },
        "missing_inputs": ["team_defense:play_types", "player_diet:shot_types"]
      }
    },
    "FGA": {
      "season": {
        "components": {
          "shot_zones": { "value": 0.04, "thin": false }
        },
        "blend": { "value": 0.04, "thin": false },
        "missing_inputs": ["player_diet:shot_types"]
      },
      "last_15": {
        "components": {
          "shot_zones": { "value": -0.02, "thin": false }
        },
        "blend": { "value": -0.02, "thin": false },
        "missing_inputs": ["player_diet:shot_types"]
      }
    }
  },
  "injury_badge_ref": null,
  "book_lines": {}
}
```

`lines` is additive and always present: each provider's posted line per
market, keyed like `provenance`. A provider's markets are a subset of its
`provenance` markets, and each value is a finite number of at least 0: the
standard full-game line, from the same markets that make a player targetable
(available, standard variant, full game, priced; alternates and other periods
never appear). A provider with no known line is absent. When one provider
posts more than one distinct line for the same player and market in the pool
being served, that market is omitted for that provider rather than choosing
one; equal duplicates collapse to the one value. Projection rows stored before
lines were recorded carry no line, so such a provider is absent until its next
changed board. Game-log participants (historical mode, and the Unscheduled
Matchup) carry `"lines": {}`.

`line_prices` (crf04/statsplus-backend#477, crf04/statsplus#247) is additive and
always present: the Over and Under price of the pick behind each `lines` entry,
`{provider: {market: {"over": int | null, "under": int | null}}}`.

- Provider keys are limited to `underdog`, `dabble`, `novig`, `polymarket` and
  `kalshi`, the sources whose price is on one pick. PrizePicks states a slip
  payout (entry scope), so it never appears. Dabble is priced only on a
  near-even line, both sides priced at 1.88 or more in its feed: the flat
  default, 1.817 (a 3-pick 6x entry, −122) on both sides (crf04/statsplus#317).
  Dabble's feed decimals are fair odds, not the per-pick badge its app pays, so
  every other Dabble line states only its 2-pick 3x entry, as PrizePicks does,
  and appears in `lines` with no `line_prices` entry (crf04/statsplus#435).
- A `line_prices[provider][market]` exists only when `lines[provider][market]`
  exists, and prices that line. A market `lines` omits (for example one posted
  at two distinct lines) is omitted here too, as is one the provider stated with
  two different price pairs.
- `over` and `under` are integer American prices, or `null` when that side has
  no price. A market with both sides `null` is omitted. Underdog's quoted
  American price is served as quoted. A decimal price converts, rounded half
  away from zero: `d >= 2` is `+round((d - 1) * 100)` and `d < 2` is
  `-round(100 / (d - 1))`.
- `novig`, `polymarket` and `kalshi` are served only when both sides are priced
  and `1/d_over + 1/d_under <= 1.10`; a wider market is omitted because its asks
  are not a usable price.
- Rows stored before prices were recorded (migration 072) carry no price, so
  the provider is absent until its next changed board. Game-log participants
  (historical mode, and the Unscheduled Matchup) carry `"line_prices": {}`.

`line_labels` (crf04/statsplus#495) is additive and always present: a label for
every `lines` entry with no `line_prices` entry, `{provider: {market: label}}`.
A priced line has no label, and a row with every line priced carries `{}`.

- `line-only`: a `dabble` or `prizepicks` line. Both price the entry, never the
  pick, so their line has no per-pick price and is still that provider's line.
- `alternate`: a `novig`, `polymarket`, `kalshi` or `underdog` line with no
  price whose poll priced a different line for the same player, game and
  market (an available full-game market, any variant). The provider's
  standard-line pick chose an unpriced number beside a priced one. The poll is
  the line's stored snapshot, so a statistic-mapping replay keeps it, and each
  of its markets counts under its newest mapping. Retention
  keeps a started game's closing set but prunes that poll's other markets, so
  once they are pruned a frozen alternate reads `unpriced`, which is skipped
  the same way.
- `unpriced`: any other line with no price, typically a prediction market with
  one side bid or a book wider than the 1.10 overround rule. A market the
  provider's feed marks suspended or not accepting orders is never served, so
  a served line is never labelled suspended: the feed cannot tell a suspended
  main line from an unpriced one.

An `alternate` or `unpriced` line stays in `lines` but is never reported as the
player's line: the game-log `posted_line.lines` majority and the injury
scenarios' `line` skip it, and a client should not count it as a source
disagreeing with the others.

`player_source`, `stat_categories`, and `focal_game_line` are additive and
always present. `player_source` is `player_pool` for a stored pool player,
`rotation` for a Rotation Player, and `game_logs` for a Historical Matchup
participant. In current mode `stat_categories` equals `posted_markets` and the
key set of `scores` is a superset of it (crf04/statsplus#457); in historical
mode `stat_categories` is exactly the key set of `scores`, the governed
Statistic Catalog crossed with the score-input contract rather than any DFS
archive. `focal_game_line` is `null` in current mode.

**Rotation Players** (crf04/statsplus#459). A current-mode Matchup also lists
each player with no line in CourtAI's books who played recent minutes: a
player who is not in the game's Player Pool, played 10 or more minutes for his
team in at least one of its 5 most recent Regular Season games before the
game's date in the game's own season (read from that season's game logs
whether or not the request selects it, so an unselected read of a game in a
season not yet published still lists them), is placed on that team by the season's
active Athlete Catalog, and is not listed `Out` on the game's stored injury
report (a `Doubtful` or `Questionable` player stays, with his
`injury_badge_ref`). Only the team's own logs count, so a team's first game of
the season lists none, a player traded to a team is listed once he has played
10 minutes for it, and a player traded or waived away is not listed for his
old team. A Historical or Unscheduled Matchup lists none. Every pool row comes
before every Rotation Player row; each group keeps the order above. A
Rotation Player row has the pool row's shape with:

| Field | Rotation Player row |
|---|---|
| `player_source` | `rotation` |
| `stat_categories`, `posted_markets` | `[]` |
| `provenance`, `lines`, `line_prices` | `{}` |
| `book_lines` | his sportsbook quotes, as a pool row's |
| `scores` | every scoreable category, as a pool row's |
| `season_averages` | `{}` |
| `season_per_game` | every market his season rate counts, as a pool row's |
| `last_five_games` | his last five games, each with `stats: {}` |
| `season_scoring`, `last_10_minutes`, `diet_shares`, `diet_thin`, `injury_badge_ref` | as a pool row's |

```json
{
  "canonical_id": 1641001,
  "name": "Example Rotation Player",
  "team_id": 1610612752,
  "tricode": "NYK",
  "player_source": "rotation",
  "stat_categories": [],
  "focal_game_line": null,
  "posted_markets": [],
  "provenance": {},
  "lines": {},
  "line_prices": {},
  "season_scoring": 4.2,
  "last_five_games": [
    { "game_id": "0022600140", "game_date": "2026-11-08", "matchup": "NYK @ MIL",
      "minutes": 18.5, "stats": {} }
  ],
  "season_averages": {},
  "last_10_minutes": [6.1, 18.5],
  "diet_shares": { "play_types": [], "shot_zones": [], "shot_types": [],
                   "assist_locations": [], "rebound_types": [] },
  "diet_thin": { "play_types": true, "shot_zones": true, "shot_types": true,
                 "assist_locations": true, "rebound_types": true },
  "scores": { "PTS": { "season": { "...": "every scoreable category, as a pool row" } } },
  "injury_badge_ref": null,
  "book_lines": {}
}
```

A Rotation Player is never targetable: `targetable_player_count`, the Slate's
counts, the Matchup Selection route (`404` for him), the DFS board, posted
lines and Injury Scenarios lines keep to the pool.

`last_five_games` and `season_averages` (crf04/statsplus#395) are additive and
always present. Both read the rows behind `season_scoring`: the player's
Evidence-season Regular Season game logs (preseason is never stored).
`last_five_games` is the last five of those rows by `game_date`, then
`game_id`, oldest first, so it holds fewer than five entries when the season
has fewer games. Each entry has the `focal_game_line` shape
`{ game_id, game_date, matchup, minutes, stats }`, with one `stats` key per
`stat_categories` entry the governed Statistic Catalog defines.
`season_averages` is the season per-game rate for each `stat_categories`
entry, rounded as `season_scoring` is, so `season_averages.PTS` equals
`season_scoring` whenever `PTS` is a category. With no season rate (no logs,
or no minutes) they are `[]` and `{}`. A Historical Matchup serves `[]` and
`{}`: its evidence includes the focal game and the games after it. Older
backends omit both fields.

`season_per_game` (crf04/statsplus#514) is additive and always present: the
same season per-game rate for every Statistic Catalog market the rate counts,
posted or not, so it holds `season_averages` and the markets no provider
posts. It is `{}` only without a season rate. A Historical Matchup serves the
completed-season rate its `scores` read, focal game included, although its
`season_averages` is `{}`. The Slate edges' `leaders` read their volume floors
from it.

`book_lines` (#377, crf04/statsplus#185) is additive and always present: sportsbook
player-prop lines keyed by category (a subset of `PTS`,
`REB`, `AST`, `3PM`, `PRA`, `PR`, `PA`, `RA`, `FGM`, `STL`, `BLK`, `STKS`,
`TOV`, in that contract order; the last five come from BestBook only,
crf04/statsplus#544). It is `{}` for a Historical or Unscheduled
Matchup, for a game with no quotes, and whenever collection is off. It is a
sibling of `provenance`, not part of it: a book never appears in `provenance`,
`posted_markets`, `stat_categories`, the Targets pool, or the DFS board, so a
market only books post is not targetable.

```json
"book_lines": {
  "PTS": {
    "as_of": "2026-10-21T21:04:11Z",
    "closing": false,
    "books": [
      { "book": "draftkings", "line": 27.5, "over": -115, "under": -105,
        "updated_at": "2026-10-21T21:02:40Z", "stale": false,
        "best_over": false, "best_under": true },
      { "book": "fanduel", "line": 27.5, "over": -110, "under": -110,
        "updated_at": "2026-10-21T21:03:02Z", "stale": false,
        "best_over": true, "best_under": false }
    ]
  }
}
```

`book` is the Odds API bookmaker key of one of nine books: the regulated US
books `draftkings`, `fanduel`, `betmgm`, `williamhill_us`, `betrivers`,
`fanatics` and `hardrockbet`, plus `pinnacle` and the `prophetx` exchange
(crf04/statsplus#533); no other book is served. BestBook supplies every book but
`williamhill_us` every 5 minutes in the night window (22:00 to 02:00 ET the
night before), from 10:00 ET (or tip-3 hours, if earlier), and in the closing
snapshot (crf04/statsplus#530, #533). The Odds API supplies `williamhill_us`
(Caesars) and the six books it carries only when BestBook has not answered for
over 15 minutes, so while BestBook is healthy no Caesars quote is collected.
The response shape does not say which source a quote came from. `line` is a
finite number >= 0. `over` and `under` are integer American prices, either
`null` when the book posts one side only (a BestBook quote is always
two-sided: the one line a sportsbook prices both ways, or for `prophetx` the
two-sided line closest to even odds). `updated_at` is The Odds API's last update of
that book's market, else the poll that read it; a BestBook quote always dates
from the poll that read it. `stale` (crf04/statsplus#496) is
`true` when `updated_at` is more than 60 minutes before the read while the game
has not started; once it has started no quote is stale. `best_over` and
`best_under` are computed only among the books that are not stale and post the
same `line`: the higher American price wins (+120 beats +110 beats -105 beats
-115; +100 and -100 tie), ties all flag, and a book alone at its line (or
alone on that side) is never flagged. A stale book is never flagged. `books` is sorted
by `line` ascending, then `book`. `as_of` is the newest `updated_at`.
`closing` is true only when every entry comes from the game's closing snapshot
(taken between tip-10 and tip-5 minutes; a missed closing fetch is not
marked). A book that posted two distinct lines for one player and market in
its latest poll is omitted for that market. A store read error yields `{}`
with a logged error and never fails the route.

`diet_thin` carries one verdict per Diet Base: whether that Base's evidence for
this player is too slight to lean on. It is the same rule a score component
marks itself `thin` with, asked of the whole Base rather than of the slices one
component consumed, and it is always present for all five Bases -- a component
only exists where its inputs were stored and its window available, so `scores`
cannot answer this on its own. A Base is thin when its stored Diet is not a
usable partition of that Base (including a Base with no stored fact at all,
which no score would consume), when exact Synergy play-type coverage falls
below 0.85, when any stored fact in the Base has fewer than
`MATCHUP_SCORE_MIN_GAMES` (default 5) games, when the player's total Base
volume per game falls below `MATCHUP_SCORE_<BASE>_MIN_VOLUME_PER_GAME`, or when
the player has no Season rate or fewer than `MATCHUP_SCORE_MIN_GAMES` Season
games. It is additive; it filters nothing and changes no other field.

Player Diet facts are unthresholded raw Season shares and volumes; `share` and
`volume` are never filtered or floored. Each fact additionally carries
`league_average_share` and `sigma_deviation`, backend-derived against a
per-Base league population and always present together: `league_average_share`
is the arithmetic mean of `share` across the population for that (Base,
slice), and `sigma_deviation` is `(share - league_average_share)` divided by
the population standard deviation (`statistics.pstdev`), mirroring the team
Defense Sheet convention -- `0.0` when the population sigma is zero. Both
fields are `null` together when the population has fewer than two players. A
player's own fact belongs to its (Base, slice) population when that fact's
own `games_played` clears `PLAYER_DIET_BASELINE_MIN_GAMES` (default 5), and
their total Base volume per game -- the sum, over every stored fact of that
player in the Base, of that fact's own `volume ÷ games_played` -- clears the
Base's floor: `PLAYER_DIET_BASELINE_PLAY_TYPES_MIN_VOLUME_PER_GAME` (default
6.0 possessions), `PLAYER_DIET_BASELINE_SHOT_ZONES_MIN_VOLUME_PER_GAME`
(default 6.0 FGA), `PLAYER_DIET_BASELINE_SHOT_TYPES_MIN_VOLUME_PER_GAME`
(default 6.0 FGA), `PLAYER_DIET_BASELINE_ASSIST_LOCATIONS_MIN_VOLUME_PER_GAME`
(default 2.0 assists), and `PLAYER_DIET_BASELINE_REBOUND_TYPES_MIN_VOLUME_PER_GAME`
(default 4.0 rebounds). Summing each fact's own `volume ÷ games_played`, rather
than dividing total volume by one shared games-played value, keeps this total
equal to total volume divided by games played when games played is uniform
across the Base, and keeps it independent of fact order and of which slice is
being baselined when it is not. The population is the whole stored season
fact set for the Base -- the activated publication payload when a Base is
served from a publication, otherwise the `player_diet_facts` rows for the
season, never mixed within a Base -- so a delivered fact is scored against the
full population even when its own player fails that Base's floors. There is no
player Last-15 field and no manufactured traditional Diet Base. Missing player
logs yield `season_scoring: null` and an empty minutes series rather than zero.

Each `shot_types` fact's `season` also carries `shot_values`: `{"2": ..., "3": ...}`,
the shot type's two- and three-point attempts, each in the same shape as
`season` itself (no nested `shot_values`). Each `share` is that value's
attempts as a share of all the player's FGA (the provider's
`FG2A_FREQUENCY`/`FG3A_FREQUENCY`, so the two sum to the shot type's `share`),
`volume` is those attempts, and each is baselined against its own population:
the shot type's population, restricted to players whose fact has a stored
split. `shot_values` is `null` when the stored fact has no split. Other Bases
carry no `shot_values` key.

From 2026-27 the ledger publishes NBA's official box-score counts
(crf04/statsplus-backend#763), and a correction never makes a Diet
unavailable. A player-game whose assists that box score corrected reads the
official AST in game logs, but keeps the provider's assist locations, and its
`assist_locations` Diet counts the provider's assists, the count those
locations describe, so the shares still add up to 1. Rebounds are not
corrected: a differing REB, OREB or DREB is recorded and the provider's count
stays published everywhere, so the `rebound_types` Diet is unchanged.

The `rebound_types` Diet (crf04/statsplus#234) is derived from the Canonical
Game Ledger like the assist-location Diet and has the same fact shape, in the
unit `rebounds`: a player with any rebounds in the Season has all six slices
(`DefTwoPtRebounds` .. `FTOffRebounds`, the same keys as the Defense Sheet rows),
his `share`s sum to 1, and a slice he never collected is `share: 0` with
`volume: 0`; a player with no Season rebounds has no `rebound_types` facts. Its
`diet_thin` verdict is true when his rebounds per game fall below
`MATCHUP_SCORE_REBOUND_TYPES_MIN_VOLUME_PER_GAME` (default `2.0`, twice the
assist-location floor because six slices dilute a share faster than five and
team rebounds outnumber assists about 1.7 to 1), on top of the shared
rules above. Targets and Qualifiers do not use this Base.

`scores` has one row for every scoreable category in the governed Statistic
Catalog, posted or not, plus any posted market outside it
(crf04/statsplus#457): CourtAI holds lines from only some books, so a market
with no line in its data may still be offered. A stored pool player's
`stat_categories` and `posted_markets` stay the markets with a line, so its
`scores` keys are a superset of them; a market whose score inputs are missing
reads as on an Unscheduled Matchup (`missing_inputs`, no `blend`). A
Historical Matchup participant carries `posted_markets: []` and is keyed by the
governed categories. Each row always carries independent `season` and
`last_15` windows. A
component cell's `value` is the fractional difference from a league-average
matchup (`0.08` renders as `+8%`), calculated as the sum across that Base's
slices of:

```text
player Season Diet Share ×
  (opponent allowed-per-48 / league average allowed-per-48 - 1)
```

Equivalently, the score subtracts the actual applied Diet `weight_total`, not a
hard-coded `1`. Any unobserved residual in an admitted provider-rounded
partition is neutral: it contributes zero matchup difference. The backend
preserves the raw shares, does not normalize a materially partial Diet, does not
fabricate concession evidence for that residual, and makes no request-time
estimate. Provider shares are rounded, so
Base-specific completeness bounds admit the observed complete partitions:
play types `0.995..1.005`, shot types `0.900..1.010`, and derived shot-zone,
assist-location and rebound-type shares within `0.000001` of one. Unknown/duplicate slices and
missing governed slices or shares outside those bounds fail closed. A non-defensive Blend is the simple
mean of its computable Base components. An unavailable Base is omitted, not
emitted as a null cell. Thus provider-unsupported play-types Last-15 never
receives the Season component, while other available Last-15 Bases still score.
Within an otherwise complete Base, a slice whose league and opponent values are
both exactly zero is a structural zero and contributes a neutral zero matchup
difference; supported slices still score at their raw shares. A non-positive
league value paired with nonzero opponent evidence fails the component closed,
and a component with only structural-zero slices remains unavailable rather
than fabricating numeric zero.

For every blendable offensive window, `components: {}` and `blend: null`
truthfully mean that zero components were computable. Whenever at least one
offensive component is present, `blend` is a score cell with `value` and
`thin`; the backend never fabricates a numeric Blend merely to avoid `null`.

The stored Diet/sheet intersection supports PTS through play types, shot zones,
and shot types; FGA, 3PM and FG3A through shot zones and shot types; FGM through
shot zones (`FGM`, every zone) and shot types (`FG2M` and `FG3M`); FG2M through
shot zones (`FGM`, the two-point zones) and shot types (`FG2M`); AST through
assist locations; and FG2A through shot zones and shot types.

Every market with a Traditional row (crf04/statsplus#407) also has a
`traditional` component: the opponent's row allowed per 48 over the league
average, minus one, `thin: false`. The rows are `OPP_PTS` (PTS), `OPP_AST`
(AST), `OPP_FGM` (FGM), `OPP_FGA` (FGA), `OPP_FG3M` (3PM), `OPP_FG3A` (FG3A),
`OPP_FTM` (FTM), `OPP_FTA` (FTA), `OPP_REB` (REB), `OPP_TOV` (TOV), `OPP_STL`
(STL) and `OPP_BLK` (BLK). It joins the Blend as one more component of the
plain mean, and FTA and FTM score from it alone. FG2A has no Traditional row.
A pool player's posted FGM, FG2M, FTA or FTM is scored like any other
category, and a Historical Matchup lists them among its scored categories.

PTS shot-type concessions derive stored points as `2 × FG2M + 3 × FG3M`, FGM
derives `FG2M + FG3M`, and FGA derives `FG2A + FG3A`. Each shot type's twos and
threes are weighted by the player's own mix, not the opponent's:
`ratio = p2 * (T_FG2 / L_FG2) + p3 * (T_FG3 / L_FG3)`, with `p2` the player's
share of the slice's made shots, each weighed by the market's stat weight
(`2 * FG2M` against `3 * FG3M` for PTS, `FG2M` against `FG3M` for FGM),
falling back to his attempts on the same weights when he made none; FGA uses
his attempt shares instead. A slice whose league allows no
threes (Less Than 10 ft) reduces to the twos ratio, and a slice with no stored
shooting split keeps the opponent-mix ratio. The single-stat markets (3PM,
FG2M, FG2A, FG3A) weigh each shot type by the player's own count of that stat
there over his total, rather than his share of all attempts: 3PA for FG3A, 2PA
for FG2A, makes for 3PM and FG2M (his attempts when he made none in any shot
type). A shot type where he has none of the stat weighs nothing; when any shot
type lacks a stored shooting split, or he has none of the stat, his overall
shares stand (statsplus#436). In the PTS, FGM and FGA markets each window's `components.shot_types`
cell also carries `slices`, one entry per slice the component used, in Player
Diet order: `{"key": "Pullups", "percent_vs_league_average": 20.84}`, the
slice's ratio minus one in percent (the Defense Sheet's units). A slice the
component did not use, or scored without his own split (opponent-mix
fallback), is omitted; no other cell carries `slices`, including
the PA, PR and PRA combos, whose MCP reads take the PTS cell's.
The attempt markets use their matching stored shot stat;
3PM uses stored `FGM` in the two three-point zones and `FG3M` by shot type.
For zone-specific attempt/make markets, the player's stored FGA volumes derive
the exact conditional Diet across the applicable two- or three-point zones;
this is not normalization of missing evidence. REB blends two components with equal weight: `traditional` (the stored
`OPP_REB` aggregate with implicit share one) and `rebound_types` (the sum over
the six miss-type slices of the player's rebound share times the opponent's
slice allowed per 48 over the league average, minus one). This is the
blend decided on crf04/statsplus#234. A player with no complete rebound diet, or a window whose
`rebound_types` Base is unavailable, has the `traditional` component alone and
his Blend is that cell. `rebound_types` is an optional component, never a
required input: its absence adds nothing to `missing_inputs`, and a Historical
Matchup keeps its REB Blend, so a response without the Base is exactly the
response from before it existed.
Legacy traditional windows without `OPP_REB` keep their valid
OPP_TOV/OPP_STL/OPP_BLK surface and defensive scores; only REB and
rebound-containing combos degrade locally (REB then has `components: {}`). This
is the traditional row-level null exception described above. The
`traditional` cell consumes no Player Diet or player Season sample evidence, so
it is not thin merely because the player has fewer than
`MATCHUP_SCORE_MIN_GAMES`; the `rebound_types` cell is thin by the same diet
rule as the other diet components (see `MATCHUP_SCORE_REBOUND_TYPES_MIN_VOLUME_PER_GAME`),
and the Blend is thin when either component is. PR, RA and PRA inherit both
components through their REB part, and combos that consume REB still apply the
combo-level Season game minimum described below.

PRA, PA, PR, and RA combine PTS/REB/AST part scores using the player's stored
Season per-game volumes. Every component and Blend uses the fixed denominator
of all required parts with positive Season volume. An unavailable part supplies
a neutral zero-delta numerator without renormalizing the surviving parts; if
some parts remain computable, the truthful partial numeric result is retained
and every delivered combo component and Blend is thin. `blend` remains null
when no part contributes. Each combo's `traditional` component is built the
same way from its parts' `traditional` cells (`OPP_PTS`, `OPP_REB`, `OPP_AST`).
STL and BLK have only a `traditional` component against their matching
`OPP_*` column. TOV, FTA and FTM (crf04/statsplus#416) also blend an optional
`play_types` component: the sum over play types of the player's own turnovers
(TOV) or free-throw trips (FTA and FTM; Synergy has no makes by play type) in
that play type over his observed total, times the opponent's `<PlayType>:TOV`
or `<PlayType>:FTT` allowed per 48 over the league average, minus one. A play
type he never turns it over in (or never reaches the line from) weighs
nothing. It is thin by the same rule as the PTS `play_types` cell (possession
coverage, games, possessions per game). Like `rebound_types`, it is never a
required input: a Season Publication or player Diet composed before #416, or a
player with no turnovers (or trips) on record, leaves the Blend Traditional
alone and adds nothing to `missing_inputs`. STKS Season-volume-weights the stored OPP_STL and OPP_BLK
comparisons into one `traditional` component, thin when the player's Season
sample is below `MATCHUP_SCORE_MIN_GAMES`. Each defensive window's `blend`
equals its one component, `thin` included, and is `null` when the component is
absent (crf04/statsplus#407).

Every score window additionally carries `missing_inputs`, an always-present
list naming the score-contract inputs that window could not consume. Its values
are `team_defense:<base>` when that Base/window is not available,
`player_diet:<base>` when an available Base had no complete stored player Diet,
and `player_season_rate` when a combo or STKS window lacked the player's stored
Season rate. `<base>` is one of the five governed Bases. An empty list means
every required input was present.

In current mode `missing_inputs` only names the gaps: every score formula,
threshold, and blend rule above is unchanged, and a current window's cells are
identical to what they were before. In historical mode the Blend is
additionally **withheld** whenever `missing_inputs` is nonempty, so `blend` is
`null` and a mean of the surviving Bases is never presented as a complete
blended score. Component evidence still ships, and the named gaps explain the
withheld Blend. Combos withhold
their own Blend under the same rule rather than inheriting a partial one
through their parts. A combo counts a Base as present only when every part
with Season volume that requires it supplied it, so a window without `OPP_AST`
names `team_defense:traditional` on PA, RA and PRA although `OPP_REB` or
`OPP_PTS` still fills their `traditional` cell. The score formulas themselves are unchanged: a historical
window whose `missing_inputs` is empty carries exactly the cells it always
did.

Every numeric cell carries `thin`. The backend marks a Diet component thin when
the player's Season sample is below `MATCHUP_SCORE_MIN_GAMES` (default `5`) or
its total Base volume per game is below the matching named floor: play types
`1`, shot zones `1`, shot types `4`, and assist locations `1` by default. A
Blend is thin when any contributor is thin; every combo component and Blend
also uses the Season-rate game minimum. Thin cells retain their numeric values. Team
window unavailability omits a component rather than mislabeling it thin.

Injury collection is disabled by default. The disabled state remains
present-but-unavailable and makes no provider request:

```json
{
  "status": "unavailable",
  "unavailable_reason": "disabled",
  "retrieved_at": null,
  "source": "nba_official",
  "source_url": "https://official.nba.com/nba-injury-report-2025-26-season/",
  "teams": []
}
```

Set `INJURY_REPORT_ENABLED=true` to collect. The source is the NBA's public
injury report (PDFs under `https://ak-static.cms.nba.com/referee/injury/`), so
no permission assertion exists; `permission_required` remains in the closed
reason vocabulary but is not produced. There is no fallback provider.

A Matchup never calls the NBA injury report: only the
[scheduled refresh](#scheduled-refresh), which runs every 30 minutes, fetches.
Before tip, a stored injury snapshot (or, failing that, the newest stored
official report, which the request copies to the game) is `fresh` through an
inclusive 35 minutes (one refresh interval plus slack). Older evidence is
served with `status: "stale"` through an inclusive two hours; past that, or
with nothing stored, the block is `unavailable/fetch_failed` and cannot change
Player Pool membership. At tip or
when the game is final, collection stops and the last snapshot is retained as
historical evidence. A snapshot captured at or before the tip, or whose
entries' `report_time` are all at or before the tip (a backfilled report), stays
`fresh` and keeps applying its Out override and badges; the 35-minute and two-hour
limits above apply only to games that have not tipped (Slate and Target
stored-only reads use the same limits). A snapshot that fits
neither condition ages as before and, once expired, remains stored but
cannot apply an Out override or badge. If none was collected, the historical
block is `unavailable/fetch_failed` and no post-tip request is attempted.

The official report is league-wide. One append-only raw source observation is
shared by every game read inside its 35-minute fresh window; each game stores
only its reconciled entries plus a reference to that source observation. This
prevents another full-table fetch and raw-payload copy for each matchup while
preserving the exact evidence referenced by a game's retained snapshot.
Concurrent scheduled-refresh suppression is local to one process; the Matchup
request path holds no lock because it fetches nothing. Referenced observations are retained indefinitely as game evidence.
Of observations no game references, only the newest 12 per provider are kept.

An entry's `source_url` is the report PDF it was read from. The report prints
`Last, First` names and a team per row; `source_player_name` is rewritten to
`First Last` and `source_player_id` is derived from team and name because the
report carries no player id. A row with status `Available` is kept with
`canonical_status: null` and `raw_status: "Available"`. Teams the report lists
as `NOT YET SUBMITTED` contribute no entries.

A usable report has exactly the away and home teams, in that order:

```json
{
  "status": "fresh",
  "unavailable_reason": null,
  "retrieved_at": "2026-01-03T00:55:00+00:00",
  "source": "nba_official",
  "source_url": "https://official.nba.com/nba-injury-report-2025-26-season/",
  "teams": [
    {
      "team_id": 1610612747,
      "tricode": "LAL",
      "submission_state": "unknown",
      "entries": [
        {
          "entry_id": "nba_official:2026-01-02:SAS@LAL:lebronjames",
          "source_player_id": "LAL:lebronjames",
          "source_player_name": "LeBron James",
          "canonical_player_id": 2544,
          "team_id": 1610612747,
          "tricode": "LAL",
          "canonical_status": "Questionable",
          "raw_status": "Questionable",
          "reason": "Left ankle soreness",
          "source_url": "https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-01-02_07_45PM.pdf"
        }
      ]
    },
    {
      "team_id": 1610612759,
      "tricode": "SAS",
      "submission_state": "unknown",
      "entries": []
    }
  ]
}
```

`canonical_status` is strictly `Probable | Questionable | Doubtful | Out |
null`. An unfamiliar value remains visible in `raw_status` with a null
canonical value; `GTD` is never invented. `submission_state` is always the
literal `unknown`. An unmatched or ambiguous athlete stays visible with
`canonical_player_id: null` and cannot override the pool. A matched Out entry
removes that player from `players` and decrements the corresponding returned
team's targetable count; other
canonical statuses retain the player and set `injury_badge_ref` to the entry
ID. Neither path changes scores, Diet Shares, scoring history, or projected
roles.

Slate targetable counts use the same stored-snapshot reader and freshness
rules. Slate never starts injury collection: it subtracts matched Out players
only when a prior matchup read left a still-usable snapshot, so Slate and
Matchup agree without turning one Slate request into per-game provider calls.
Team dialects `GS`, `NY`, `SA`, `PHO`, and `NO` normalize to the NBA
tricodes `GSW`, `NYK`, `SAS`, `PHX`, and `NOP`. A source row whose team cannot
be resolved cannot truthfully be assigned to either matchup team; it remains
in durable raw evidence, is excluded from overrides, and increments bounded
unresolved-team telemetry instead of disappearing silently.

`freshness` retains the existing `schedule`, `pool`, `stats`, and `injuries`
surfaces and additionally reports `player_game_logs`, per-Base
`player_diets.surfaces`, and Season/Last-15
`team_matchups[window].surfaces`. A valid stored observation carries its actual
stored timestamp even when its routine status is `unavailable` (for example,
unsupported Synergy L15). Missing evidence and invalid/corrupt publication
evidence carry null; request time is never synthesized as freshness. Switching
between equivalent legacy and ledger sources preserves the established public
matchup freshness timestamp byte-for-byte where the compatibility contract
requires it. Source-specific publication timestamps and lineage remain in the
additive provenance envelope.
The same `provenance` object also carries the shared
[`generation` and `sources`](#response-provenance) keys.

#### Game context

`game_context` (crf04/statsplus#466) is each team's context before the game:
rest, Season and Last 10 pace and ratings, and the last five results. The
request reads it from `game_contexts` and `game_context_teams` and computes
nothing. `scripts/game_context_refresh.py` stores it on the ledger cron (see
[ARCHITECTURE.md](ARCHITECTURE.md#stored-game-context-crf04statsplus466)).

```json
"game_context": {
  "status": "available",
  "computed_at": "2026-11-08T14:16:02+00:00",
  "teams": [
    {
      "team_id": 1610612740,
      "tricode": "NOP",
      "is_home": false,
      "season": "2026-27",
      "through_game_date": "2026-11-06",
      "rest": {"previous_game_date": "2026-11-06", "rest_days": 1, "back_to_back": false},
      "ratings": {
        "season": {"games": 9, "possession_games": 9, "pace": 101.8, "offensive_rating": 113.9, "defensive_rating": 113.0, "net_rating": 0.9},
        "last_10": {"games": 9, "possession_games": 9, "pace": 101.8, "offensive_rating": 113.9, "defensive_rating": 113.0, "net_rating": 0.9}
      },
      "last_5": [
        {"game_date": "2026-11-06", "opponent_tricode": "MIN", "is_home": true, "points": 109, "opponent_points": 115, "result": "L", "margin": -6}
      ]
    }
  ],
  "game_line": {
    "status": "available",
    "source": "espn_scoreboard",
    "provider": "DraftKings",
    "read_at": "2026-11-11T00:25:04+00:00",
    "favorite_team_id": 1610612752,
    "favorite_tricode": "NYK",
    "spread": -15.5,
    "total": 222.5,
    "teams": [
      {"team_id": 1610612749, "tricode": "MIL", "is_home": false, "spread": 15.5, "implied_total": 103.5},
      {"team_id": 1610612752, "tricode": "NYK", "is_home": true, "spread": -15.5, "implied_total": 119.0}
    ]
  }
}
```

- `status` is `available` when both teams' rows are stored, otherwise
  `unavailable` with `computed_at: null` and `teams: []`. `teams` lists the
  away team, then the home team.
- `computed_at` is when the stored values last changed.
- Every value counts only games strictly before the game's Eastern date, so a
  past game's context never includes the game itself. Ratings and results come
  from the team's final Regular Season games in the Canonical Game Ledger.
  `through_game_date` is the newest one counted, or null when there is none.
- `rest` comes from the team's previous Event Catalog game of the same season,
  excluding Preseason, All-Star and postponed games, so a game the ledger has not
  ingested yet still counts. `rest_days` is the calendar days between the two
  games minus 1, and `back_to_back` is true when that is 0. The season's first
  game has null `previous_game_date` and `rest_days` and `back_to_back: false`.
- `ratings.season` covers every counted game; `ratings.last_10`, the newest 10.
  `games` is the window's game count and `possession_games` the games whose
  ledger `offensive_possessions` both sides carry; only those enter the ratings:
  offensive rating = 100 x points / own possessions, defensive rating = 100 x
  points allowed / opponent possessions, net = offensive - defensive (computed
  from the unrounded ratings), pace = 48 x (own + opponent possessions) / 2 /
  team minutes. Each is rounded to 1 decimal, and null when
  `possession_games` is 0.
- `last_5` holds up to five results, newest first; `margin` is points minus
  opponent points and `result` is `W` or `L`.
- `game_line` (crf04/statsplus#493) is the game's line from ESPN's scoreboard,
  read from `game_lines` whatever `status` says about the team rows.
  `source` is always `espn_scoreboard`; `provider` is the sportsbook ESPN
  names. `read_at` is the last time the line was read: the odds cron reads it
  every five minutes until ESPN lists the game as started, so after tip, and
  once the game is final, it is the last line read before tip, and a line ESPN
  stops showing before tip keeps its last value and `read_at`.
  `spread` is the favourite's spread (negative), `favorite_team_id` and
  `favorite_tricode` name the favourite, and `total` is the game total. A
  pick'em has `spread: 0.0` and null favourite fields. `teams` lists the away
  team, then the home team, each with its own `spread` (negative when
  favoured) and `implied_total` = (`total` - its `spread`) / 2. With no stored
  line, `status` is `unavailable`, `source` stays `espn_scoreboard`, every
  other value is null and `teams` is `[]`.

The Unscheduled Matchup has no game and carries no `game_context`.

#### Trailing inputs

Each family of Matchup inputs has its own Serving Season
(crf04/statsplus#304). After a Season Cutover, a family whose Readiness Rule
does not hold yet keeps serving its previous season's Publication, and the
Matchup scores it against that season's own population. The game Matchup and
the [Unscheduled Matchup](#get-unscheduled-matchup) carry a top-level
`trailing` list, `[]` when nothing trails:

```json
"trailing": [
  {"family": "player_diets", "serving_season": "2025-26", "rule": "every team has played 10 games"},
  {"family": "team_defense", "serving_season": "2025-26", "rule": "every team has played a game"}
]
```

`family` is `player_diets`, `team_defense` or `synergy`, in that order;
`serving_season` is the season it serves; `rule` is the Readiness Rule it
waits on (`team_defense`: `"every team has played a game"`; `synergy`: `"NBA
has published the season and every team has played 10 games"`). Each family switches at its first composition after its rule
holds, so `trailing` shrinks with no operator action. Last 15 never trails: it
reads `window_not_ready` until its first new-season composition. The exception
is a selected Unpublished Season (crf04/statsplus#330), where `last_15` trails
with `rule` `"its first window of the season is composed"`.

Under an explicit [Evidence season](#evidence-season) each entry also carries
its sample, `team_games: {min, max}`: the fewest and most governed games any
team has in the game logs of the season the entry serves. A response without a
selection never has `team_games`.
### Historical Matchup participants

In historical mode `players` is not a Player Pool. It is populated from the
complete canonical player-log rows for that exact game, one row per player who
appeared, and carries no inferred DNP or inactive roster. Each participant has
the same shape as a stored pool player, with these differences:

- `player_source` is `game_logs`, `posted_markets` is `[]`, and `provenance`
  `lines` and `line_prices` are `{}`. There is no posted-market claim, and both
  `game.away_team.targetable_player_count` and
  `game.home_team.targetable_player_count` are `0`.
- `team_id` and `tricode` are the identity recorded for that game. A later
  trade or a newer Athlete Catalog team cannot override it, so
  `players[]` filtered by `team_id` deterministically renders the offense
  opposing a selected Defense Sheet.
- `focal_game_line` is that participant's actual line in the focal game:
  `{ game_id, game_date, matchup, minutes, stats }`, where `stats` covers the
  governed Stat Categories. It is display-only.
- crf04/statsplus#47 supersedes the earlier focal-free scoring rule from #42.
  Display and score inputs now read the participant's completed-season
  summary once, together: `season_scoring`, `last_10_minutes`, and Matchup
  Score inputs all come from the same read and all include the focal game.
  `last_five_games` is `[]` and `season_averages` is `{}`: recent games read
  from that summary would include the focal game and later games.
  Hindsight is disclosed by the `completed_season` label, not by excluding the
  focal game from an input. The selection route's comparison samples and delta
  baseline are unaffected by #47 and keep dropping the focal row, so a
  participant's result never grades itself there.
- A historical Matchup Score input is the same completed-season evidence the
  page already displays:
  - **Team defense.** Scores read the same season Defense Sheet window
    `league` and `teams` display — the newest stored window honoring the #41
    completed-season exemption. When that window is unavailable or missing,
    the window reports `team_defense:<base>` in `missing_inputs` and computes
    no component; `league.surface_availability` is unchanged.
  - **Last 15.** There is still no point-in-time Last-15 snapshot for a
    completed season, so a historical Last-15 score reports
    `team_defense:<base>` in `missing_inputs` and computes no component,
    exactly as before #47.
  - **Player Diet.** `player_diet_facts` is the one completed-season aggregate
    per `(season, player, base, slice)` the `diet_shares` field already
    displays, and it is now consumed as a Matchup Score input too, exactly as
    a current-mode pool player's Diet would be. Genuinely absent Diet evidence
    still reports `player_diet:<base>` in `missing_inputs` and contributes no
    component.
  - A historical participant whose completed-season evidence is complete gets
    a complete Blend for a governed Stat Category, exactly as a current-mode
    pool player with the same evidence would.
- Injury evidence never removes or badges a participant: a canonical row means
  the player appeared.
- Participants with unavailable scores stay in the response, sort after
  complete scores under the unchanged ordering, and name their gaps through
  `missing_inputs`. A historical Blend is withheld whenever `missing_inputs`
  is nonempty, so no historical participant is ever shown a partial blended
  score.

If the game's canonical log synchronization is not complete, `players` is `[]`
and only the Participants section is unavailable; every other section,
including an available Season Defense Sheet, still returns.

Pool freshness and per-provider status are passed through from the selected
stored snapshot. Under the projection archive gate, `freshness.player_pool`
also carries `state: live | closing | missing` and `observed_at`. For a started
or final game, `closing` is historical evidence and does not expire under the
live freshness windows. A request for a player outside that closing pool is
`404 resource_not_found`; a scheduled game without a usable stored pool remains
`503 provider_unavailable`.
When the projection-archive reader is activated, this block additionally
contains `state: live | closing | missing` and `observed_at`; the Matchup
`game` header does not duplicate the Slate-only `projection_state` block.
The stats-table surface is `stale` when its last successful publication
predates the newest completed, non-postponed stored game; it is `missing` when
no successful publication exists. Team facts for a started or past game are
bounded by its Eastern Slate Date; a future tip requests the latest current
stored team scopes without passing a future cutoff.

### Get Unscheduled Matchup

```http
GET /api/matchups/unscheduled?player_id=<canonical_id>&opponent=<tricode>
GET /api/matchups/unscheduled?player_name=<name>&opponent=<tricode>
GET /api/matchups/unscheduled?team=<tricode>&opponent=<tricode>
Authorization: Bearer <firebase-id-token>
```

An Unscheduled Matchup (crf04/statsplus#95) is a player, or a team's players,
seen against one opponent's Defense Sheet with no Slate game, as of the latest
published data. It is a sibling of the game Matchup, not a game Matchup read
without a date: it answers "how does this player match up against Charlotte?"
at any time of year, including the offseason and before a meeting is
scheduled.

Parameters:

| Parameter | Required | Meaning |
| --- | --- | --- |
| `player_id` | One selector | Canonical NBA player ID, a positive decimal integer |
| `player_name` | One selector | A display name, matched against the current-season Athlete Catalog without regard to case, punctuation, spacing, or diacritics, exactly as the Playtypes player profile resolves a name. There is no fuzzy or nickname match |
| `team` | One selector | Three-letter NBA tricode; scores that team's players |
| `player_team` | No | Three-letter NBA tricode; only with `player_name`, keeps only the namesake on that current-season Athlete Catalog team |
| `opponent` | Yes | Three-letter NBA tricode of the defense |
| `season` | No | The [Evidence season](#evidence-season), canonical `YYYY-YY` |

Tricodes are case-insensitive. Exactly one of `player_id`, `player_name`, or
`team` is required, and each parameter may appear once. Every invalid request
returns `400 invalid_input` whose `details.parameters` lists the offending
parameter names, which the message also names:

- no selector (all three are listed) or more than one selector (the given
  ones are listed);
- a missing, repeated, or malformed value: `opponent` or `team` that is not
  three letters, a `player_id` that is not a canonical ID, or a blank
  `player_name`;
- `team` equal to `opponent` (`opponent` is listed);
- `player_team` with `player_id` or `team`, or a `player_team` that is not
  three letters (`player_team` is listed);
- any other parameter, such as `date` (that name is listed).

A `player_name` that matches more than one current-season catalog athlete with
a Diet (after any `player_team` narrowing) is also `400 invalid_input`, naming
the candidates sorted by name, then team, so the caller can retry with
`player_team`. Namesakes without a Diet cannot be scored and never make a name
ambiguous.

```json
{
  "error": {
    "code": "invalid_input",
    "message": "The player_name matches more than one player; narrow it with player_team.",
    "details": {
      "parameter": "player_name",
      "parameters": ["player_name"],
      "candidates": [
        {"name": "Jalen Williams", "team": "DEN"},
        {"name": "Jalen Williams", "team": "OKC"}
      ]
    }
  }
}
```

A candidate's `team` is `null` when the catalog names no team for them.

`404 resource_not_found` carries `details.reason`, one of:

| `details.reason` | Message | When |
| --- | --- | --- |
| `team_not_found` | The requested team was not found. | `opponent`, `team`, or `player_team` is a well-formed tricode naming no NBA team |
| `player_not_found` | The requested player was not found. | No current-season Athlete Catalog athlete has that ID, or that name (on `player_team`, when given) |
| `no_player_diet` | The requested player has no current-season Player Diet. | The player exists but has no stored current-season Diet, so nothing can be scored |

A team with no player holding a Diet is not an error: it returns `200` with
`players: []`.

The request makes no NBA Stats, PBP Stats, DFS, or injury-provider call and
reads no Player Pool or Event Catalog game (the Event Catalog supplies only the
newest completed-game tip time behind `freshness.stats`). It captures one Publication
snapshot for the whole request and reads, from it:

- **Season:** the configured current season, the same one the game Matchup
  reads. In the offseason that is the completed season, and `as_of.season`
  says so.
- **Defense Sheet:** the newest stored Season and Last-15 windows, read with
  no as-of date. The completed-season fallback, which lets a later Season
  publication answer for an earlier date, never applies to that read; only
  its governance check is shared (see the section contexts below).
- **Diets and Season summaries:** keyed by season, read exactly as the game
  Matchup reads them.
- **Players:** in player mode, the one named player; in team mode, every
  current-season Athlete Catalog player on `team` with a stored Diet. Each
  player's team is their current-season Athlete Catalog team.

The reads it shares with the game Matchup are cached as the game Matchup's
are: Diet decodes, Diet baselines, and Season summaries are held per
Publication generation by their repositories, so a repeated question in the
same generation reuses them. Two reads are not cached: the Defense Sheet
windows (as in the game Matchup) and the season-completeness governance
check behind the section contexts, which is read afresh on every request.

The response is the game Matchup document without its per-game parts:

```text
experience, as_of, league, teams, players, freshness, provenance, coverage
```

**Absent, and why.** `game` and `injuries` are absent because there is no
game to head or to report injuries for. `experience.sections.schedule`,
`participants`, and `injuries` are absent because no schedule row, pool, or
game-log appearance chose these players. `freshness.schedule`, `pool`, and
`injuries` are absent for the same reason. Each player row omits
`focal_game_line`, `posted_markets`, and `injury_badge_ref`: there is no focal
game, no posted line, and no injury report. Nothing per-game is invented in
their place. `provenance`, `lines` and `line_prices` stay present and empty (`{}`).

`experience`:

```json
{
  "mode": "unscheduled",
  "player_source": "athlete_catalog",
  "sections": {
    "season_defense": {
      "status": "available",
      "source": "team_matchup_publication",
      "context": "latest",
      "unavailable_reason": null
    },
    "last_15_defense": {
      "status": "unavailable",
      "source": null,
      "context": null,
      "unavailable_reason": "provider_window_unsupported"
    }
  },
  "participants_basis": {
    "source": "athlete_catalog",
    "context": "season_roster_with_player_diet"
  }
}
```

`sections` contains exactly `season_defense` and `last_15_defense`, each shaped
and derived as in the game Matchup, with the same `status` and
`unavailable_reason` vocabulary: a window is `available` whenever any governed
Base is, and otherwise repeats the first governed Base reason (Synergy's
permanent `provider_window_unsupported` comes first). Its `context` is
`latest`, because the window is the newest published one rather than a
pregame reading, except in the offseason: when the configured current season
is over, `context` is `completed_season` on both sections, so a reader knows
the answer is last season's data (with no game date, it is not hindsight).
"Over" is the same signal the completed-season fallback uses: the Season
window publications' own governance proves every governed game of that season
final. Without a Publication generation, or without that proof, it stays
`latest`. A section that is not `available` keeps `context: null` in both
cases. `participants_basis` is present only in team mode and states how the
player set was chosen.

`as_of` states what the answer is as of:

```json
{
  "season": "2025-26",
  "season_defense": "2026-04-12",
  "last_15_defense": "2026-04-12",
  "player_diets": "2026-04-13"
}
```

`season_defense` and `last_15_defense` are the Eastern as-of dates of the
Defense Sheet windows used, or `null` when that window's section is not
`available`. `player_diets` is the Eastern date of the Diet evidence's
publication: the date of `freshness.player_diets.retrieved_at` (the earliest
across Bases) in `America/New_York`, or `null` when none is stored. All three
dates are `YYYY-MM-DD`.

`league` has the game Matchup's shape and values. `teams` holds the opponent's
Defense Sheet and defensive columns in player mode, and `[team, opponent]` in
team mode, each in the game Matchup team shape with `name` the team's full
name. Rank direction is unchanged: `rank` 1 = allows the fewest.

Each player row has the game Matchup player shape without the three per-game
keys. `player_source` is `athlete_catalog`, `provenance` is `{}` (no DFS
provider posted anything), and `team_id` and `tricode` are the player's
current-season Athlete Catalog team (`null` when the catalog names none).
`stat_categories` is every scoreable category in the governed Statistic
Catalog, as in a Historical Matchup, because there is no Player Pool to name
posted markets.

`scores`, `diet_shares`, `diet_thin`, `season_scoring`, `last_10_minutes`,
`last_five_games`, and `season_averages` are computed by the same code the
game Matchup uses (the last two over every `stat_categories` entry), with the opponent named
by the request rather than by a game. For a game whose Defense Sheet as-of is
the latest window, a player's Unscheduled `scores` equal that game's `scores`
for the player, market by market and window by window. The Blend follows the
current-mode rules: the historical rule that withholds a Blend when
`missing_inputs` is nonempty applies only to game-log participants, so it does
not apply here. Defensive markets (TOV, STL, BLK, STKS) carry no Blend, as
documented above.

`freshness` carries `stats`, `team_matchups`, `player_diets`, and
`player_game_logs`, shaped as in the game Matchup. `provenance` and `coverage`
are the same additive publication envelope.
Its `provenance` also carries the shared
[`generation`](#response-provenance) and an empty `sources`.

### Get Matchup Selection

```http
GET /api/games/matchup/selection?game_id=<nba_game_id>&player_id=<canonical_player_id>
Authorization: Bearer <firebase-id-token>
```

Returns the selected Player Pool player's stored H2H games against the game's
opponent and the stored games for the player's archetype peers against that
opponent. `game_id` is one nonempty string and `player_id` is one positive
canonical integer. Unknown, repeated, empty, noncanonical, or extra parameters
are refused rather than ignored.

```json
{
  "player_id": 2544,
  "experience": {
    "mode": "current",
    "player_source": "player_pool",
    "focal_game": null,
    "samples": {"context": "season_to_date", "excludes_focal_game": false},
    "baseline": {"context": "season_to_date", "hindsight": false}
  },
  "freshness": {
    "player_pool": {
      "status": "fresh",
      "state": "live",
      "observed_at": "2026-01-05T18:00:00+00:00",
      "retrieved_at": "2026-01-05T18:00:00+00:00",
      "providers": {}
    },
    "player_game_logs": {
      "status": "fresh",
      "retrieved_at": "2026-01-05T18:00:00+00:00"
    }
  },
  "h2h": {
    "thin": false,
    "rows": [
      {
        "row_type": "game",
        "player_id": 2544,
        "player_name": "LeBron James",
        "game_date": "2026-01-05",
        "matchup": "LAL @ BOS",
        "minutes": 36.0,
        "stats": {"PTS": 31.0, "PRA": 48.0, "FGA": 19.0, "FG3A": 7.0},
        "deltas": {"PTS": 0.083, "PRA": 0.102, "FGA": 0.018, "FG3A": 0.013}
      },
      {
        "row_type": "average",
        "player_id": null,
        "player_name": null,
        "game_date": null,
        "matchup": null,
        "minutes": 36.0,
        "stats": {"PTS": 31.0, "PRA": 48.0, "FGA": 19.0, "FG3A": 7.0},
        "deltas": {"PTS": 0.083, "PRA": 0.102, "FGA": 0.018, "FG3A": 0.013}
      }
    ]
  },
  "archetype": {"thin": true, "rows": []}
}
```

`experience` is the additive selection-side declaration and is always present.
In current mode it is exactly the block above. In historical mode — a
completed, non-postponed Regular Season game whose governed Player Pool names
nobody — it becomes:

```json
{
  "mode": "historical",
  "player_source": "game_logs",
  "focal_game": {
    "game_id": "0022501082",
    "game_date": "2026-03-29",
    "matchup": "LAC @ MIL",
    "minutes": 34.5,
    "stats": {"PTS": 24.0, "REB": 5.0, "AST": 7.0}
  },
  "samples": {"context": "pregame", "excludes_focal_game": true},
  "baseline": {"context": "completed_season", "hindsight": true}
}
```

In historical mode a canonical participant of the focal game is selectable with
no Player Pool membership at all, and `404 resource_not_found` means only that
the player has no canonical row in a game whose logs are complete. Selection
reads the same completeness evidence the Matchup route does: while the focal
game's canonical log synchronization is absent or not complete, it fails closed
with `503 provider_unavailable` rather than resolving a participant from rows
that may still be partial, and rather than claiming a player did not appear in
a game nobody has finished collecting. The requested Market Categories
come from the governed Statistic Catalog rather than a stored pool. `h2h` and
`archetype` rows are restricted to games strictly before the focal game's date,
so the focal game never appears in either table and its result cannot leak into
a pregame sample; `focal_game` presents that line separately. Each row's delta
baseline is the sampled player's stored Regular Season rate with the focal game
excluded, and `baseline.hindsight` marks it completed-season evidence rather
than pregame evidence. When no stored Player Pool exists at all,
`freshness.player_pool` is the truthful
`{"status": "unavailable", "state": "missing", "observed_at": null,
"retrieved_at": null, "providers": {}}` document instead of a `503`.

Both tables carry backend-owned `thin` booleans. A nonempty table contains
newest-first `game` rows followed by exactly one `average` row; an empty table
contains no rows. Game rows always carry ISO game date and stored team/opponent
matchup identity. The average row always carries null date and matchup.
Game rows also identify the sampled canonical player; this makes archetype peer
rows attributable. Average-row player identity is null because it is an
aggregate across the delivered sample.

Each row's `stats` and `deltas` maps contain every Market Category posted for
the selected player, including PRA/PA/PR/RA/STKS, FGA/FG3A/FG2A and
FTA/FTM/FGM/FG2M. A delta is
`game stat / game minutes - sample player's Regular Season stat / Regular
Season minutes`; it is a ±STAT/MIN difference, not a percentage. H2H and
archetype game chronology may include stored Regular Season and Playoffs rows,
but each baseline is derived only from that row's player's stored Regular
Season logs. Average stats and minutes are per-game means. Average deltas are
minutes-weighted against the contributing players' own rates. Numeric outputs
are rounded to six decimal places.

Thinness uses named positive-integer settings:
`MATCHUP_SELECTION_H2H_MIN_GAMES` (default `1`) and
`MATCHUP_SELECTION_ARCHETYPE_MIN_GAMES` (default `5`). A table is thin below
its threshold; an empty table is always thin. Missing logs or a missing usable
Regular Season baseline exclude rows and remain an honest `200` empty/thin
response. The request consumes persisted Player Pool facts, `player_clusters`,
and durable `player_game_logs`; it never calls NBA Stats per player and never
uses recorded test fixtures in production.

`freshness.player_game_logs.status` is `fresh`, `stale`, or `missing`, and its
`retrieved_at` is the timezone-aware durable publication timestamp when one
exists. Stale or missing logs degrade to an honest `200` empty/thin response,
so consumers can distinguish unavailable history from genuinely empty history
under a fresh publication. `freshness.player_pool` preserves the governed
Player Pool freshness document. Mixed provider truth may omit its aggregate
`status`; the per-provider states remain authoritative. The selection lookup
reads the newest reusable stored slate scope containing the game and may serve
it as `stale-served` only within the existing six-hour stale window. It never
acquires a refresh lease or invokes a DFS provider.

| Case | Response |
| --- | --- |
| Known selection with no usable H2H or archetype rows | `200` with the affected `rows: []`, `thin: true` |
| Unknown game in a nonempty Event Catalog, or player absent from a usable stored Player Pool | `404 resource_not_found` |
| Historical Matchup selection for a player with no canonical row in a game whose logs are complete | `404 resource_not_found` |
| Historical Matchup selection while the focal game's canonical log synchronization is absent or not complete | `503 provider_unavailable` |
| Missing, empty, repeated, noncanonical, or extra query parameter | `400 invalid_input` |
| Authentication is missing or invalid | existing `401` authentication error contract |
| Event Catalog is unavailable or empty | `503 provider_unavailable` |
| No contract-valid stored Player Pool contains the valid game | `503 provider_unavailable` |
| Stored Player Pool category is absent from the current Statistic Catalog | `503 provider_unavailable` |

### Get Seasons

```http
GET /api/games/seasons
```

Requires Firebase bearer authentication, the same as
[Get Game Logs](#get-game-logs). It takes no parameters and lists the seasons
whose `player_game_logs` can be read through a published Publication
(crf04/statsplus#368).

```json
{
  "seasons": ["2025-26", "2024-25"],
  "default_season": "2025-26",
  "choices": [
    {
      "season": "2026-27",
      "mode": "unpublished",
      "families": {
        "game_logs": {"served_season": "2026-27", "state": "serving"},
        "player_diets": {"served_season": "2025-26", "state": "trailing", "reason": "season_not_composed"},
        "team_defense": {"served_season": "2025-26", "state": "trailing", "reason": "readiness_not_met"},
        "last_15": {"served_season": "2025-26", "state": "trailing", "reason": "season_not_composed"}
      },
      "team_games": {"min": 2, "max": 4}
    },
    {"season": "2025-26", "mode": "published", "families": {"game_logs": {"served_season": "2025-26", "state": "serving"}}},
    {"season": "2024-25", "mode": "retained", "families": {"game_logs": {"served_season": "2024-25", "state": "serving"}}}
  ]
}
```

- `seasons`: each season a game-log read can succeed for: the active
  Publication's season when the reader serves it (stream enabled, projection
  ready), and any other season whose latest retained, unrevoked, unretired
  Publication still has its projection; newest first, no
  duplicates, each a valid `season_filter` value. A candidate that never
  activated and a revoked or retired Publication are not listed.
- `default_season`: the season `GET /api/games/game_logs` reads when
  `season_filter` is omitted (the active Publication's season; an
  `NBA_CURRENT_SEASON` pin wins).
- `choices` (crf04/statsplus#330): every season a request may select, newest
  first; clients derive their season options from it. Each listed season is
  `published` (the active Publication's season) or `retained`. The season
  after the Published Season is added as `unpublished` while its
  `player_game_logs` candidate passes the Season Cutover's per-publication
  checks (authority, checksum, decode, every governed game of all thirty
  teams), with `team_games`, the fewest and most games any team has in it.
  `families` names, per Readiness Rule family with a published stream, what a
  read of that season serves: `serving` its own season, `trailing` its
  previous season, or `unavailable` (`served_season` `null`). `reason` is one
  of `window_not_ready`, `season_not_composed`, `readiness_not_met` and
  `upstream_missing`, when one applies; an `unpublished` choice never reports
  `readiness_not_met`, because a selected season serves each family's
  candidate whatever its sample (crf04/statsplus#386). A family is reported as its
  furthest-behind stream: one `unavailable` stream makes the family
  `unavailable`, otherwise one `trailing` stream makes it `trailing`, and the
  reason is that stream's. A family whose streams are all disabled is left
  out. In an `unpublished` choice, Last 15 trails on its previous season's
  window until a window of the selected season serves: `season_not_composed`
  with no candidate, `window_not_ready` with one that fails its checks. It is
  `unavailable` only when the previous season's window is missing too. After a
  real Season Cutover, Last 15 still never trails.

| Case | Response |
| --- | --- |
| No season is published | `200` with `"seasons": []` and the `default_season` |
| Authentication is missing or invalid | existing `401` authentication error contract |
| The publication store cannot be read | `503 provider_unavailable` |

### Evidence season

`GET /api/games/matchup`, `/api/games/matchup/selection`,
`/api/matchups/unscheduled`, `/api/games/slate`, `/api/games/slate/edges`,
`/api/players/profile`, `/api/teams/stats`, `/api/diet/baselines` and
`/api/players/next-opponent` take an optional `season` (canonical `YYYY-YY`), the Evidence season
(crf04/statsplus#330, #369, #415). Game logs keep `season_filter`, which follows the same
rules. Without `season` every response is byte for byte what it was.

- A selected season reads as game logs' `season_filter` does: the Published
  Season reads live, an earlier one its retained Publications, and the season
  after the Published Season, while [`/seasons`](#get-seasons) offers it, reads
  its held candidates as if its Season Cutover had run, except that no
  Readiness Rule applies: each family serves its candidate however few games
  each team has played, and the choice's `team_games` in `/seasons` is that
  sample (crf04/statsplus#386). A family with no candidate that passes the
  cutover's per-publication checks serves its previous season labelled
  `prior_season` and is listed in `trailing` with its `team_games` sample.
- A Matchup or selection of a game on an earlier slate day reads every
  stream of that held season (game logs, Diets, Defense Sheet windows) as of
  the game: the newest version cut before it tipped that passes the same
  checks, never one cut after the tip and never one a reverted cutover
  withdrew (crf04/statsplus-backend#626). With none, a stream reads as with no
  composition of the season: a trailing family serves its previous season,
  and game logs read `window_not_ready`. `provenance`, `coverage` and
  `trailing` describe those reads. Superseded versions older than 14 days are
  kept only as the newest of each week, so such a game reads the newest kept
  version cut before its tip. A past game with no Player Pool still
  lists who played from the newest game logs, which `provenance` lists too.
- The response adds `season_context: {selected_season, published_season}`.
  `/api/players/profile` and `/api/teams/stats`, whose bodies can be arrays,
  instead answer `{data: <today's body>, season_context, trailing}`, `trailing` naming each
  family the body's facts were read from that serves an earlier season (empty
  when none does). Game logs, both Matchups and the Slate also list
  `trailing`; slate edges list the trailing families of the Matchups they
  scored. A Matchup's `as_of.season` stays the Published Season, equal to
  `season_context.published_season`; each section's own `season` names the
  season it serves.
- `/api/players/next-opponent` ranks the opponent in the selected season and
  adds only `season_context`; its `next_game` is still the schedule covering
  today.
- `/api/diet/baselines` adds `bases`, each Diet base's family and the season
  it serves (`null` when it serves nothing), and `trailing` for the families
  that serve an earlier one. `season` is the latest season any base serves,
  so it is the selected season unless every base trails. Beside `captured_at`
  and `shares`, a 2026-27 selection whose Synergy shares trail answers:

  ```json
  {
    "season_context": {"selected_season": "2026-27", "published_season": "2025-26"},
    "season": "2026-27",
    "bases": {
      "assist_locations": {"family": "player_diets", "season": "2026-27"},
      "play_types": {"family": "synergy", "season": "2025-26"},
      "shot_types": {"family": "player_diets", "season": "2026-27"},
      "shot_zones": {"family": "player_diets", "season": "2026-27"}
    },
    "trailing": [
      {"family": "synergy", "serving_season": "2025-26", "rule": "NBA has published the season and every team has played 10 games", "team_games": {"min": 82, "max": 82}}
    ]
  }
  ```
- The game's own schedule, Player Pool, injuries, posted lines and rotations
  follow the game whatever the evidence. A season later than the game's own is
  `400 season_after_game`, judged by the date's season on the Slate and by
  each game on the date for slate edges. An Unscheduled Matchup has no game,
  so it is never refused this way.
- A malformed `season` is `400 invalid_input` (`details.parameters:
  ["season"]`). A season not offered is `503 season_unavailable` with
  `details: {selected_season, published_season}`.
- The Slate and slate edges select any offered season (see
  [`/seasons`](#get-seasons)) for every caller, anonymous included, so the home page shows the
  Matchup's numbers. Profile and team stats also answer anonymous callers; one
  without a valid token may name the Published Season or an earlier one, and a
  later season is `503 season_unavailable` before anything is read or cached,
  as for a [game-log preview](#get-game-log-preview-image).
- Matchup, Unscheduled Matchup, selection, selected profile and selected
  slate-edges reads share one connection and, on PostgreSQL, one
  `REPEATABLE READ` snapshot, so a composition or prune that
  commits after the capture cannot change the answer. Slate edges compose
  every game from one capture, so a selected request judges each held
  candidate once.
- Caches: the slate-edges response cache keys on the selected season, and the
  per-process snapshot reuse never serves a selected request, which captures
  its own. A Backtest reads exactly the season it names: a requested 2026-27
  reads its held candidates once every Backtest stream's candidate serves in
  this read, and is `season_unavailable` while any of them has none (see
  [Backtest one Target](#backtest-one-target-over-the-season-to-date)).

### Get Ladder

```http
GET /api/games/ladder
```

Anonymous (crf04/statsplus#211): no authentication, `Authorization` ignored,
limited by client IP. Takes no query parameters; any parameter is
`400 invalid_input`. The backend owns three Filter Sets, each computed through
the same path as [Get Game Logs](#get-game-logs) with `season_filter=2025-26`
pinned on every rung, so the answer is 2025-26 whatever the current season is:

| id | Filter Set (game_logs parameters) |
|---|---|
| `start` | `player_name=Jalen Johnson` |
| `narrow` | `player_name=Jalen Johnson&players_off[]=Trae Young` |
| `stack` | `player_name=Jalen Johnson&players_off[]=Trae Young&teams_against[]=OPP_PTS&rank_filter[]=10&minutes_filter=25,48` |

```json
{
  "rungs": [
    { "id": "start", "points": 22.4, "games": 61, "series": [18, 25, 31] },
    { "id": "narrow", "points": 24.1, "games": 9, "series": [27, 22] },
    { "id": "stack", "points": null, "games": 0, "series": [] }
  ]
}
```

`rungs` always holds the three ids in that order. `points` is
`averages[0].PTS` of the game-logs response (the average over the kept games),
or `null` when the rung kept no games; `games` is the number of kept games;
`series` is each kept game's `PTS` in the order game logs returns them. Errors
follow Get Game Logs: a provider timeout is `503 provider_unavailable` and a
missing player is `404 resource_not_found`. The answer is permanent: a process
computes it once and serves that answer afterwards (crf04/statsplus#217). A
failure, or an answer with an empty rung, is not remembered, so the next
request computes it again.

### Get Game Logs

```http
GET /api/games/game_logs
```

Returns filtered game logs, filtered averages, and season averages. The
`next_game` field remains `null` under the existing contract. The `game_logs`
array contains one object per game, and `averages` / `season_averages` are
arrays holding a single averages object; all three fields are ordinary JSON
arrays, never JSON strings.

Season game count (crf04/statsplus#88): `season_game_count` is an integer
≥ 0, always present on a successful response. It counts the games in the
player's log for the requested `season_filter`, which are exactly the games
`season_averages` averages. It follows the season-to-date rule: with no
`date_to` it is the whole season and no filter changes it; with `date_to` it
counts only the season's games on or before that date (inclusive), and no other
filter, `date_filter` included, changes it. It is `0` when no such games exist
(and `season_averages` is then `[]`).
The filtered count is the length of `game_logs`. Together they let a caller
state a sample as "12 of 71 games".

Player id: `player_id` is the player's NBA person id, the id NBA's headshot
images are named by. It comes from the player's season log, so no filter
changes it, including one that matches no games. It is `null` when the season
holds no games for the player.

Opponent ranks (crf04/statsplus#456): `opponent_ranks` maps a chart line type
to a `label` and `ranks`, each team tricode's whole-season rank in that metric
per 48, 1-30 with 30 = allows the most. The ranks are the Matchup Defense
Sheet's Traditional row ranks, so tied teams share a rank exactly as the Sheet
shows them. The line types are `PTS` (Points Allowed), `REB`, `AST`, `FGM`,
`FGA`, `FG3M`, `FG3A`, `FTM`, `FTA`, `STL`, `BLK`, `TOV`, `STKS` (Steals +
Blocks, ranked as the Opposing Team Profile ranks it), and the combos `PR`,
`PA`, `RA` and `PRA`, each ranked by the sum of its stats allowed per 48
(crf04/statsplus#505). The label is the metric's opponent-filter label, or
`FG Made Allowed`, `FG Attempts Allowed` or `FT Made Allowed` where no Team
Filter offers the metric. A combo's label names its stats, as in `Rebounds +
Assists Allowed`. `FD_PTS` has no entry. The ranks come from the same Season publication
generation the response reads, and no filter changes them. A metric the
publication lacks has no entry, and the object is `{}` when the season cannot
be ranked.

Filter ranks (crf04/statsplus#498): when the request has `teams_against[]`
filters, every `game_logs[]` row carries `teams_against_ranks`, an object keyed
by each `teams_against[]` value exactly as the request named it (a Team Filter
token such as `OPP_AST`, or a Defense Sheet row such as
`sheet:assist_locations:Arc3Assists`). Each value is that game's opponent's
rank on the filter's ranking, 1-30 with 30 = allows the most: the number the
filter compared against its `rank_filter[]` entry. It is a whole-season rank
from the same Season publication the filter read, not the rank on the game's
date. Ranking position p (1 = the highest value) is rank `31 - p`, so tied
teams hold distinct ranks in tricode order, and a tied team's number can
differ from its shared `opponent_ranks` rank. Without `teams_against[]` the
rows carry no `teams_against_ranks`.

```json
{
  "game_logs": [
    {
      "GAME_DATE": "2026-11-08",
      "MATCHUP": "ORL vs. NYK",
      "AST": 9,
      "teams_against_ranks": { "sheet:assist_locations:Arc3Assists": 27, "OPP_PTS": 22 }
    }
  ]
}
```

Every successful response also carries the shared
[`provenance`](#response-provenance) block naming the Publications it read.

```json
{
  "game_logs": [{ "GAME_DATE": "2026-01-15", "PTS": 31, "closing_line": null, "closing_lines": {} }],
  "averages": [{ "PTS": 31.0 }],
  "season_averages": [{ "PTS": 27.4 }],
  "season_game_count": 71,
  "next_game": null,
  "player_id": 2544,
  "posted_line": null,
  "opponent_ranks": { "PTS": { "label": "Points Allowed", "ranks": { "BOS": 27, "LAL": 3 } } }
}
```

The request-time game-log source is database-only. A complete, valid durable
`player_game_logs` publication supplies the response; a season without one
returns the normal successful empty result and never calls NBA Stats or PBP
Stats. Historical seasons are not a supported Log Workspace outcome and may
therefore return empty. The HTTP parameters, success payload, filter
vocabulary, authentication, and error schema are unchanged. Player game logs
do not pass through Redis.

The durable implementation resolves the active immutable publication
and queries its publication-keyed player projection; a cold request does not
load or decode the season-wide publication payload. This is an internal read
optimization and does not change the endpoint parameters or response schema.
The stored rows retain the whole-minute presentation and composite/fantasy
averages established by durable ingestion.

Play-type matchup rating (#37): every `game_logs` row carries `PLAYTYPE_RTG`,
the play-type matchup between the player's Season Synergy Diet Share and that
game's opponent's Season play-type window, rounded to one decimal place. The
scale is centered on the league: `100` is a league-average matchup, above `100`
is a favorable one, and below `100` an unfavorable one. It uses the same
definition as the Matchup page's play-types `PTS` score, so
`PLAYTYPE_RTG = 100 x (1 + m)` for that score `m`. A row whose player or
opponent has no usable play-type facts carries `null`; the read-only demo
database has none, so every row carries `null` there. `playstyle_RTG_min` /
`playstyle_RTG_max` filter on this column, and a non-default range excludes
`null` rows rather than treating them as neutral.

Usage (crf04/statsplus#236): every `game_logs` row carries `USG_PCT`, the
player's PBPStats per-game `Usage` on the provider's own 0-100 scale (`28.57`
means 28.57%), unrounded, or `null`:

```json
{ "GAME_DATE": "2026-01-15", "PTS": 31, "USG_PCT": 28.57 }
```

* StatsPlus does not compute it. The value comes from the ledger player facts,
  extracted from the archived FullGame player rows. PBPStats omits a
  zero-valued field, so when any player row of a game carries `Usage`, a row
  without it is an observed `0.0`; a game whose rows never carry it (a LiveData
  fallback) is `null` for every player.
* A publication composed before the `usage_pct` backfill has no such value, so
  its rows carry `null`.
* `self_filters[USG_PCT]=min,max` filters on it. A `null` value fails any range,
  the way a `NaN` comparison does. It is not a Game Logs table column or an
  opponent-defense category.
* Both `averages` and `season_averages` carry `USG_PCT`, weighted by minutes:
  sum(`USG_PCT` x `MIN`) / sum(`MIN`) over games with a usage and `MIN` above
  0, 0-100, 2 decimals. 30 at 30 minutes and 10 at 10 minutes average 25.0.
  It is `null` when no game qualifies.

Play-by-play metrics come from the archived FullGame evidence at publication time.
Each game row, filtered average and season average can include these nullable numbers.

| Key | Game value | Summary |
| --- | --- | --- |
| `PBP_SHOT_QUALITY` | PBPStats expected effective FG fraction (0 to 1.5) | Mean of game values, equally weighted because eligible shot counts are unavailable |
| `PBP_SELF_FG_PCT` | Unassisted makes divided by all field goals made | Total unassisted makes divided by total makes across eligible games |
| `PBP_AST_POINTS` | Points scored on credited assists | Mean per covered game |
| `PBP_SHOOTING_FOULS_DRAWN` | Shooting fouls drawn on twos and threes | Mean per covered game |
| `PBP_PUTBACK_PTS`, `PBP_SECOND_CHANCE_PTS`, `PBP_PENALTY_PTS` | Points from putbacks, second chances and penalty situations, which can overlap | Mean per covered game |
| `PBP_AVG_2PT_DISTANCE`, `PBP_AVG_3PT_DISTANCE` | Average attempt distance in feet for each shot type | Equally weighted mean of game values |
| `PBP_SELF_OREB` | Rebounds of the player's own misses | Mean per covered game |
| `PBP_LIVE_TOV`, `PBP_DEAD_TOV` | Live and dead ball turnovers | Mean per covered game |
| `PBP_BAD_PASS_TOV`, `PBP_LOST_BALL_TOV` | Turnovers by cause, including out of bounds | Mean per covered game |
| `PBP_2PT_FOULS_DRAWN`, `PBP_3PT_FOULS_DRAWN` | Shooting fouls drawn by shot type | Mean per covered game |
| `PBP_AND_ONE_PCT` | And-one trips divided by made field goals | Total trips divided by total makes across eligible games |
| `PBP_BAD_PASS_STL`, `PBP_LOST_BALL_STL`, `PBP_RECOVERED_BLK` | Steals by cause and recovered blocks | Mean per covered game |

All these fields support inclusive self filters in the units above. For example,
`self_filters[PBP_AND_ONE_PCT]=0,0.25` includes games from 0% through 25%.
Games with missing values fail the range.

Each summary includes `PBP_COVERAGE`, an object with a game count for each key
and `TOTAL` for the complete sample. Missing evidence, inconsistent splits and
zero denominators yield null and do not contribute to that metric's average.
An observed zero counts. Older publications and NBA-only fallback games have
no PBP metrics. Fractions in summaries round to six decimals and counts to two.

Player tracking (crf04/statsplus#349): every `game_logs` row carries four NBA.com
player-tracking counts, each an integer or `null`:

```json
{ "GAME_DATE": "2026-04-12", "REB": 0, "REB_CHANCES": 2, "OREB_CHANCES": 0, "DREB_CHANCES": 2, "POTENTIAL_AST": 2 }
```

* `REB_CHANCES`, `OREB_CHANCES` and `DREB_CHANCES` are `boxscoreplayertrackv3`'s
  `reboundChancesTotal`, `reboundChancesOffensive` and `reboundChancesDefensive`
  (one call per game); `POTENTIAL_AST` is `leaguedashptstats` Passing
  `POTENTIAL_AST` for the game's date. A player who played with 0 rebounds
  still has his tracked chances.
* The values are stored in `player_game_tracking` (migration 078), apart from the
  ledger, and joined onto rows at read time; they never change a publication or
  a ledger checksum. A game not yet collected, or a player absent from a feed,
  serves `null`, never `0`. Regular-season games of 2025-26 and 2026-27 only.
* Two derived per-game conversion rates on a 0-1 scale, like `FG_PCT`:
  `REB_CONV_PCT` = `REB` / `REB_CHANCES` and `AST_CONV_PCT` = `AST` /
  `POTENTIAL_AST`. Each is `null` when its denominator is `null` or 0.
* `self_filters[REB_CHANCES]`, `[POTENTIAL_AST]`, `[REB_CONV_PCT]` and
  `[AST_CONV_PCT]` (`=min,max`) filter on them, with the conversion ranges on
  the 0-1 scale; a `null` value fails any range. The offensive and defensive
  counts are served but not filterable, and none is an opponent-defense category.
* Both `averages` and `season_averages` gain `REB_CHANCES` and `POTENTIAL_AST`
  (mean over games where the stat is not `null`, 2 decimals) and `REB_CONV_PCT`
  and `AST_CONV_PCT` (a ratio of sums over games whose chances are not `null`,
  3 decimals, not the mean of per-game ratios). Chances `[10, 20, null]` with
  `REB` `[5, 15, 9]` average `REB_CHANCES` 15.0 and `REB_CONV_PCT` 0.667. Each
  is `null` when no game qualifies.
* `python scripts/tracking_refresh.py --season <season> [--season ...]
  --database-url "$DATABASE_URL" [--max-games N] [--throttle SECONDS]
  [--game-id ID | --refill]` collects every completed regular-season game without stored
  tracking (see "Player tracking" in [ARCHITECTURE.md](ARCHITECTURE.md)).

Further tracking values (crf04/statsplus#564), from the same two calls; each
row carries every key below, `null` when not collected (a game stored before
migration 092 until a refill re-reads it, or a player absent from the feed),
never `0`:

| Key | Source | Meaning |
| --- | --- | --- |
| `TOUCHES` | box track `touches` | touches |
| `PASSES_MADE` | day Passing `PASSES_MADE` | passes made |
| `PASSES_RECEIVED` | day Passing `PASSES_RECEIVED` | passes received |
| `SECONDARY_AST` | box track `secondaryAssists` | secondary assists |
| `FT_AST` | box track `freeThrowAssists` | free-throw assists |
| `AST_PTS_CREATED` | day Passing `AST_PTS_CREATED` | points created by assists |
| `CONTESTED_FGM`, `CONTESTED_FGA` | box track `contestedFieldGoals*` | contested shots |
| `UNCONTESTED_FGM`, `UNCONTESTED_FGA` | box track `uncontestedFieldGoals*` | uncontested shots |
| `RIM_DFGM`, `RIM_DFGA` | box track `defendedAtRimFieldGoals*` | shots defended at the rim |
| `DIST_MILES` | box track `distance` | miles run |
| `AVG_SPEED` | box track `speed` | average speed, mph |

* `DIST_MILES` and `AVG_SPEED` are JSON numbers with decimals; the rest are
  integers.
* Both `averages` and `season_averages` carry every key: the mean over games
  where the value is not `null` (2 decimals), `null` when no game has one.
* Each is a `self_filters` stat (`=min,max`); a `null` value fails any range.
* `--refill` re-reads the stored games of each `--season` whose rows hold none
  of these values, oldest first, bounded by `--max-games`, reusing one Passing
  day-feed request per date. A game the feeds fill is no longer a candidate,
  so a second run reads and writes nothing.

Closing line (crf04/statsplus#216): every `game_logs` row carries
`closing_line`, the player's closing **points** line for that game, or `null`:

```json
{ "GAME_DATE": "2025-11-04", "PTS": 27, "closing_line": { "value": 24.5, "book": "draftkings" } }
```

* `value` is the line as a number (`24.5`). The line is the points market only,
  whichever stat a caller charts.
* `book` is the sportsbook it came from, as The Odds API names it:
  `draftkings`, `fanduel`, `betmgm`, `williamhill_us` (Caesars), `betrivers`,
  `fanatics`, `hardrockbet`, `pinnacle` or `prophetx` (the last three from
  2026-12 on, crf04/statsplus#533). One line is stored per player per game:
  DraftKings' where it posted him, else FanDuel's, then the others in that order.
* For 2025-26 it is the last snapshot The Odds API held before tip (snapshots
  are about 5 minutes apart), bought once by `scripts/backfill_closing_lines.py`
  and never refreshed. From 2026-27 on it is the live odds collector's closing
  poll, taken 5 to 10 minutes before tip (a game it missed is bought at the
  last snapshot before tip by the same script, `--season 2026-27`). Earlier
  seasons, a game with no stored close, a player no regulated book posted and
  a name that did not match a rostered player carry `null`. A storage fault
  also reads as `null`; the rest of the response is unaffected.
* The field is additive and always present. No filter, average or `provenance`
  entry depends on it, and a filter does not change it: each kept row carries
  its own game's line. Counting games against it is the caller's job.
* It is always `closing_lines.PTS` (below), or `null` when that is absent.

Closing lines by market (crf04/statsplus#429): every `game_logs` row also
carries `closing_lines`, the player's closing line in each market that has one
for that game, keyed by market, or `{}`:

```json
{ "GAME_DATE": "2026-11-01", "REB": 9, "closing_line": { "value": 24.5, "book": "draftkings" },
  "closing_lines": { "PTS": { "value": 24.5, "book": "draftkings" }, "REB": { "value": 7.5, "book": "fanduel" } } }
```

* Markets are `PTS`, `REB`, `AST`, `3PM`, `PRA`, `PR`, `PA`, `RA`, `FGM`, `STL`, `BLK`, `STKS`
  and `TOV` (the last five from BestBook's closing snapshots only,
  crf04/statsplus#544); a market without a line is
  absent, never `null`. Each entry is `{value, book}` exactly as `closing_line`
  is, one book per market by the same order (DraftKings, FanDuel, BetMGM,
  Caesars, BetRivers, Fanatics, Hard Rock, Pinnacle, ProphetX: the first that
  posted him in that market).
* 2026-27 onward: the closing quotes the live collector stored for that game,
  player and market (`PR`, `PA` and `RA` only for games closed after they
  were added; `FGM`, `STL`, `BLK`, `STKS` and `TOV` only for games closed after
  crf04/statsplus#544 shipped), from the game's close: its newest
  closing poll for its current tip that stored a quote (an empty poll never
  replaces an earlier close for the same tip). A player that close did not
  carry, and a game closed only for a tip a postponement moved, carry `{}`
  (and `closing_line` `null`). 2025-26: the backfilled table, which holds points only, so
  a 2025-26 row carries `PTS` or nothing. Earlier seasons carry `{}`.
* Additive, always present, unaffected by filters, averages and `provenance`,
  like `closing_line`. A storage fault reads as `{}` on every row; the rest of
  the response is unaffected.

Posted line (crf04/statsplus#238): the response carries `posted_line`, the
player's lines for his team's game on the **line day**, or `null`. The optional
`line_date` query parameter (strictly `YYYY-MM-DD`; anything else is a 400 like other filters)
names the line day; it defaults to today's slate date (Eastern). Without
`line_date`, when the player has no line today, the line day moves to his next
game within the next 7 days that has a line, unless his team plays an earlier
game in that window. His team is the Athlete Catalog's for the schedule's season
(a summer trade moves it), else the team of his latest game by date; postponed
games are skipped (`game_date` names the day). It filters no game and
changes no average.

```json
"posted_line": {
  "game_id": "0022600012",
  "game_date": "2026-10-21",
  "matchup": "LAL vs GSW",
  "lines": { "PTS": { "value": 27.5, "provider": "prizepicks" } },
  "provider_lines": { "prizepicks": { "PTS": 27.5 }, "underdog": { "PTS": 27.5 } },
  "line_prices": { "underdog": { "PTS": { "over": -112, "under": -112 } } },
  "line_labels": { "prizepicks": { "PTS": "line-only" } },
  "book_lines": {
    "PTS": {
      "as_of": "2026-10-21T21:04:11Z",
      "closing": false,
      "books": [
        { "book": "draftkings", "line": 27.5, "over": -115, "under": -105,
          "updated_at": "2026-10-21T21:02:40Z", "stale": false,
          "best_over": false, "best_under": true }
      ]
    }
  }
}
```

* `provider_lines`, `line_prices` and `book_lines` (crf04/statsplus#265) are
  additive and always present whenever `posted_line` is non-null; `lines` is
  unchanged. `provider_lines` and `line_prices` are the player's `lines` and
  `line_prices` from the pool the posted line was read from, with the Matchup
  row's semantics (the `line_prices` rules above: provider set, null sides, the
  1.10 overround rule). A provider's lines and prices both come from the
  same source: its closing set, or the replayed archive when it has no set.
  `book_lines` is the Matchup row's `book_lines` for the
  player in the posted line's game (same shape and rules); `{}` when the book
  store is off, has no quotes, or fails to read (logged; the logs and
  `posted_line` are unaffected). On the closing-line fallback `provider_lines`
  and `line_prices` are `{}` and `book_lines` is still read for that game.
  `book_lines` judges `stale` at the request's time, against the posted line's
  game.
* `line_labels` (crf04/statsplus#495) is additive and always present whenever
  `posted_line` is non-null: the Matchup row's `line_labels` for
  `provider_lines`. It is `{}` on the closing-line fallback and is served to
  every caller, prices or not.
* Anonymous and waitlisted callers (crf04/statsplus#381) get `posted_line`
  without prices: `line_prices` is absent, and each `book_lines[<market>].books`
  entry keeps `book`, `line` and `updated_at` but has no `over`, `under`,
  `best_over` or `best_under`. `lines`, `provider_lines`, `as_of` and `closing`
  are unchanged. Any offered `season_filter` reads for them as for a signed-in
  caller, including the season after the Published Season while
  [`/seasons`](#get-seasons) offers it. With no `season_filter` they read the
  page season (crf04/statsplus#477): the season after the Published Season
  once today's ET date falls in it, as the signed-in Log Workspace defaults to,
  with its `season_context`; while that season serves no game logs, the
  Published Season as before.
* `matchup` reads from the player's side: `LAL vs GSW` at home, `LAL @ GSW` away.
* `lines` has one entry per market the stored player pool holds for that game
  (`PTS`, `REB`, `AST`, `PRA`, `3PM`, ...), one value each: the majority line
  (crf04/statsplus#274). Each provider in `provider_lines` posting the market,
  except one whose line `line_labels` marks `alternate` or `unpriced`
  (crf04/statsplus#495), and each book in `book_lines[<market>].books` is one
  source with one vote; a market whose only lines are such lines and no book
  quotes is not in `lines`;
  `value` is the line the most sources post. Sources are ordered providers first
  (PrizePicks, then alphabetical), then books in served order; a tie between
  lines goes to the line of the first source posting one of them, and
  `provider` is the first source posting `value`, a provider key or a book key
  (`draftkings`, ...). Seven sources at 29.5 and one at 30.5 give 29.5.
* A game that has started reads its frozen closing pool (the last projections
  before tip, kept without an age limit), so a past `line_date` carries every
  market the pool held. A provider that froze a set for the game is read from
  that set only, as on the Matchup; a line it posted or mapped after the freeze
  is not his posted line. A provider that never froze one is replayed
  read-only from the same pre-tip archive (crf04/statsplus-backend#554). Only when that pool has no line for the player does the
  entry fall back to the game's stored closing line: `PTS` only, `provider` the
  sportsbook key (`draftkings`, ...).
* `null` when the player's team has no game that day (without `line_date`: in
  the next 7 days), his next game has no line yet, no line exists, no
  pool or event source is configured (the read-only demo database), or the
  lookup fails. A lookup failure never fails the logs. The field is additive.

Explicit contract amendment (#66): plus/minus is removed from the game-log
contract. `PLUS_MINUS` is no longer a supported `self_filters[STAT]`, the
averages no longer include a `PLUS_MINUS` cell, and response rows carry no
`+/-` value. This is a deliberate simplification of the previously pinned
contract so the durable PBP per-game path (whose upstream boxscore seam exposes
no plus/minus) is database-first without fabricating evidence.

One specific opponent (#243): `opponent_tricode` names a single opponent by NBA
tricode, so a caller can read a player's games against one team without ranking
opponents. Its value must be one of the 30 canonical NBA tricodes; anything else
joins the malformed values of the #9 note and returns a `400` `invalid_input`.

Defense Sheet row filters (#308): a `teams_against[]` entry may also name one
Matchup Defense Sheet row as `sheet:<base>:<row key>`, where `<base>` is
`play_types`, `shot_types`, `shot_zones`, `assist_locations`, or `traditional`
(`rebound_types` rows are not Team Filters)
and `<row key>` is exactly a `defense_sheet[<base>][].key` from
`GET /api/games/matchup` (for example `sheet:play_types:PRBallHandler:PTS` or
`sheet:shot_zones:Restricted Area:FGM`). It ranks the 30 opponents by that
row's Season **allowed per 48**, with no denominator, which is the value behind
the Sheet row's Season `rank`. Rank 1 is the highest value (allows the most),
on the same scale as every `rank_filter[]`, so a team at Sheet Season rank `r`
(ascending, 1 = allows the fewest) holds rank `31 - r` under the matching
filter; see the tie rule under Filtering Reference. It pairs with
`rank_filter[]` one per one and composes with every other filter,
`date_filter`, and `date_to`. An unknown base or row key is rejected with `400`
`invalid_input`, naming `teams_against` and the submitted value. Named filters
keep their own definitions and rankings (play types still rank points per
possession), and the web app never sends this form.

Inclusive end date (#307): `date_to` is an optional `YYYY-MM-DD` end date that
pairs with `date_filter` (the start date). A game is kept when its calendar
date is on or before `date_to`, so `date_filter` plus `date_to` selects an
inclusive range, and `date_to` alone trims only the end. Like `date_filter`, it
trims only the player's own game logs: Team Filter rankings stay
whole-Regular-Season, and `averages` cover only the trimmed rows. By the
season-to-date rule, `season_averages` and `season_game_count` cover only the
season's games on or before `date_to` (inclusive, by calendar day), so a past
Slate's season average excludes later games; `date_filter` and every other
filter still take no part in them. A range that keeps no games is the normal
successful empty result. An unparsable `date_to`, or a `date_to` earlier than
`date_filter`, joins the malformed values of the #9 note and returns a `400`
`invalid_input` whose `details` name `date_to`. The response schema and every
other parameter are unchanged.

### Contract and migration note (#9)

- Filters are validated into one typed `GameLogQuery` before the service runs.
  Malformed values (non-numeric `minutes_filter`, an unparsable `date_filter`
  or `date_to`, a `date_to` earlier than `date_filter`, `game_filter` below 1, or `rank_filter[]` not matching `teams_against[]` one
  per one) return a `400` error with code `invalid_input` and message:
  `One or more game log filters are invalid.`
- Rejected filter details (#145): a rejected game-log filter names the
  parameter that failed and the offending submitted values in a bounded
  `details` object:

  ```json
  {
    "code": "invalid_input",
    "message": "One or more game log filters are invalid.",
    "details": {
      "filters": [
        {
          "parameter": "teams_against",
          "values": ["NotAFilter"],
          "supported_values": ["OPP_PTS", "..."],
          "supported_aliases": ["<10 Ft"]
        }
      ]
    }
  }
  ```

  Each entry's `parameter` is the canonical filter name: `teams_against`,
  `rank_filter`, `opponent_tricode`, `minutes_filter`, `game_filter`,
  `season_filter`, `date_filter`, `date_to`, `location_filter`,
  `playstyle_RTG_min`/`playstyle_RTG_max` (the reversed range names only
  the bounds the caller actually submitted, each as its own entry), or
  `self_filters[STAT]` with the actual stat. `values` lists the unusable
  submitted values, redacted and length-bounded like the diagnostics: only
  the unusable entries appear, so a `teams_against` request mixing
  supported and unsupported names reports only the unsupported ones, and a
  reversed `minutes_filter` range reports the submitted `min,max` pair,
  and a `date_to` earlier than `date_filter` reports the `date_to` value
  exactly as submitted (never a normalized date).
  Failures that identify no single value (for example `rank_filter[]` not
  matching `teams_against[]`) report the submitted ranks. For
  `teams_against`, `supported_values` carries the authoritative canonical
  vocabulary from the backend's own constant and `supported_aliases` the
  accepted legacy spellings, so a caller never needs a copy of either;
  other entries omit them. `supported_values` lists the named filters only:
  Defense Sheet row references (#308) are data-shaped, validated against the
  Sheet's own row keys, and never enumerated there. Each rejection is translated separately, so one
  failure with no safely actionable detail (unknown internal shapes) is
  skipped rather than blanking the known ones, and if nothing is
  actionable the generic message stands alone with no `details` object.
  Parameter names are redacted and length-bounded the same way values are,
  because caller-controlled text can appear inside one (a self_filter's
  stat). No validation-library context, raw input dump, or provider
  material is ever included, and anything credential-shaped is redacted
  the same way the diagnostics are. The presence of `details` never
  changes the message.
- `game_logs`, `averages`, and `season_averages` are ordinary JSON arrays.
  Earlier versions nested pandas JSON strings in these fields; callers that
  parsed those strings must instead read the arrays directly. `next_game`
  remains `null` under the existing contract.
- Empty result sets return empty arrays (`[]`) for `game_logs` and `averages`;
  `season_averages` still carries the season aggregate (season-to-date when
  `date_to` is set) when those games exist, and `season_game_count` still counts
  them. `next_game` may be `null`.

Query parameters:

| Parameter | Required | Notes |
| --- | --- | --- |
| `player_name` | Yes | Player name; resolved against the requested `season_filter`'s Athlete Catalog first (exact case-insensitive match, then fuzzy), preferring the namesake active for that season when multiple catalog rows share a display name, falling back to the legacy `player_information` table when no catalog exists for that season |
| `minutes_filter` | No | Comma-separated min,max minutes. Default `0,48` |
| `players_on[]` | No | Teammates that must have a game-log appearance in the same game for the same team; this is game-level played/didn't-play evidence, not lineup-stint evidence |
| `players_off[]` | No | Teammates that must have no game-log appearance in the same game for the same team, counted only inside each one's team window: from his first game for that team in the season until his first later game for another team (crf04/statsplus#449). A team game before his first game for the team (any team game, when he has none) is inside the window only on membership evidence, report evidence first (crf04/statsplus#450): it is inside when the game's stored official injury report lists him for the team (any status); outside when a stored report on that day or an earlier day of the season lists him for another team, which also ends carry-over; otherwise inside when his last game of the previous season was for the team and he has played for no other team before that game. When any read that evidence needs fails (the stored reports, the previous season's logs, or the Athlete Catalog read that identifies a name with no game), the window opens at his first game for the team and the request still succeeds. A game outside the window is excluded; multiple names keep only games inside every window with no appearance by any of them |
| `date_filter` | No | `YYYY-MM-DD` start date that trims the player's own game logs. It never reshapes Team Filter rankings, which are always whole-Regular-Season |
| `date_to` | No | `YYYY-MM-DD` inclusive end date that trims the player's own game logs; with `date_filter` it selects an inclusive range (#307). It never reshapes Team Filter rankings, which are always whole-Regular-Season. An unparsable value, or one earlier than `date_filter`, is rejected with `400` `invalid_input` |
| `teams_against[]` | No | Opponent filter names such as `OPP_PTS`. Every filter ranks opponents from the durable Season publications for the requested `season_filter` (#198); a request-time provider call is no longer made for any combination of filters. A season with no Season publication ranks no opponents, so the filter resolves to an empty result rather than borrowing another season's rankings. The authoritative accepted set (and its legacy aliases) is not enumerated here except by example: a rejection's `details` carry the full canonical `supported_values` and `supported_aliases` (#145). An entry may instead be a Defense Sheet row reference, `sheet:<base>:<row key>`, which ranks that Sheet row's Season allowed per 48 (#308; see Filtering Reference) |
| `rank_filter[]` | No | One rank per opponent filter: `N` keeps the N teams with the highest value of the filter's metric, `-N` the N with the lowest, and `low,high` the inclusive ranks low through high, rank 1 being the highest value (see Ranking convention). A range needs `1 <= low <= high`; anything else is rejected with `400` `invalid_input` |
| `opponent_tricode` | No | One NBA team tricode (for example `OKC`; surrounding whitespace and letter case are normalized) that keeps only games played against that opponent. Unlike `teams_against[]` it names a team rather than ranking one, and the two compose as a conjunction: a game must be against the named opponent *and* against a ranked opponent. A value that is not an NBA tricode is rejected with `400` `invalid_input` |
| `location_filter` | No | `Home`, `Away`, or `Both`. Default `Both` |
| `game_filter` | No | Last N games |
| `season_filter` | No | Canonical NBA season in `YYYY-YY` form, with `YY` equal to the following calendar year's final two digits (for example, `2024-25`). Whitespace is trimmed. Default is the current season. A season before the active Publication's season is read from that season's latest retained, unrevoked, unretired Publication (the seasons [`GET /api/games/seasons`](#get-seasons) lists): the logs, averages, `season_game_count`, Diets, rankings and `provenance` all come from that one retained generation. A revoked, retired, pruned or projection-less season, or a disabled stream, reads no games with an unavailable `provenance` entry. The active season and an omitted `season_filter` are unchanged. An explicit `season_filter` is a Selected Season (crf04/statsplus#330): the response adds `season_context: {selected_season, published_season}`, and the season after the Published Season reads its held candidates as if the Season Cutover had run, with no Readiness Rule (game logs and every family from its candidate however few games each team has played, crf04/statsplus#386; a family with no servable candidate, Last 15 included until a window of the selected season serves, from its previous season labelled `prior_season`; `provenance.generation[].status` may be `candidate`). A selected season that is not offered (the next season before `GET /api/games/seasons` lists it, or any later one) is `503 season_unavailable` with `details: {selected_season, published_season}`, never another season's answer |
| `playstyle_RTG_min` | No | Finite numeric lower bound on `PLAYTYPE_RTG`. Default `0` |
| `playstyle_RTG_max` | No | Finite numeric upper bound on `PLAYTYPE_RTG`. Default `200` |
| `self_filters[STAT]` | No | Ordered inclusive stat range as `min,max` (normalized to a typed `between` filter); repeat the parameter to combine multiple constraints for one stat. Supported stats include `MIN`, `PTS`, `REB`, `AST`, `FGM`, `FGA`, `FG_PCT`, `FG3M`, `FG3A`, `FG2M`, `FG2A`, `FTM`, `FTA`, `OREB`, `DREB`, `TOV`, `STL`, `BLK`, `PF`, `PRA`, `PA`, `PR`, `RA`, `STKS`, `FD_PTS`, `USG_PCT` (0-100), `REB_CHANCES`, `POTENTIAL_AST`, `REB_CONV_PCT` and `AST_CONV_PCT` (both 0-1), and the tracking values `TOUCHES`, `PASSES_MADE`, `PASSES_RECEIVED`, `SECONDARY_AST`, `FT_AST`, `AST_PTS_CREATED`, `CONTESTED_FGM`, `CONTESTED_FGA`, `UNCONTESTED_FGM`, `UNCONTESTED_FGA`, `RIM_DFGM`, `RIM_DFGA`, `DIST_MILES` and `AVG_SPEED`. `PLUS_MINUS` is not supported per the #66 contract amendment |

Example:

```bash
curl "http://localhost:5000/api/games/game_logs?player_name=LeBron%20James&minutes_filter=25,48&location_filter=Home&self_filters[PTS]=25,60" \
  -H "Authorization: Bearer <firebase-id-token>"
```

### Get Game Log Preview Image

```http
GET /api/games/game_logs/preview.png?player_name=Jalen%20Brunson&line_type=PTS&line_date=2026-10-21
```

Anonymous (crf04/statsplus#285): no authentication, `Authorization` ignored,
limited by client IP in the unauthenticated bucket. Chat apps fetch it to
unfurl a shared game-log link; it returns only a PNG, never the game logs. The
contract is crf04/statsplus `docs/contracts/game-log-preview.md`.

Every [Get Game Logs](#get-game-logs) parameter is accepted and parsed by the
same code, plus:

- `line_type`: one of `PTS`, `FD_PTS`, `PRA`, `PA`, `RA`, `PR`, `AST`, `REB`,
  `FTM`, `FTA`, `STL`, `BLK`, `STKS`, `FG3M`, `FG3A`, `FG2M`, `FG2A`, `FGM`,
  `FGA`, `TOV`. Omitted means `PTS`; anything else (`None` included) is
  `400 invalid_input` naming `line_type`.
- `line`: the sender's line, matching `^\d{1,3}(\.\d{1,2})?$` and greater
  than 0 (`24.5`, `24`, `24.25`). Anything else, an empty value included, is
  `400 invalid_input` naming `line`. Omitted means the default line.
- `line_date`: the posted-line day, as for game logs. The web app sends the
  current ET date so each day's links get a new image URL.

The card reads the link's games as a caller without an account reads
[Get Game Logs](#get-game-logs) (crf04/statsplus#477): any offered
`season_filter`, and with none the page season.

The card leads with every game the link's filters match. It shows the player,
the stat and line as `PTS - 22.5`, the filters in the words of the link's title
(`2025-26 season, without Trae Young`, or `Every logged game`), and the
headline `14 of 31` with `over · 45%`: the games strictly over the line out of
every matching game. Three tiles give the sample's per-game mean, its stat
total over its minutes total times 36 (hidden when the minutes total is 0),
and its mean minutes, each to one decimal. When the filters match fewer games
than `season_game_count`, each tile shows its change against
`season_averages` (`+7%`, `-3%`, `0%`, rounded half up from unrounded values),
except against a season value of 0 or none. Up to fifteen bars show the newest
matching games under `LAST 15` (oldest on the left; green strictly over the
line, red otherwise). A `line` from the link is the line as given, drawn
without trailing zeros (`24.50` reads `24.5`, `24.0` reads `24`). Otherwise
the line is the posted default for the stat's market
(`FG3M` reads `3PM`), else the season average, else none, rounded once to one
decimal half up. With no line, or a line of 0.0, the stat line reads `PTS`
alone, the bars are neutral and the headline is the game count (`31 games`).

| Case | Status | Body | `Cache-Control` |
| --- | --- | --- | --- |
| Player with matching games | 200 | Data card PNG | `public, max-age=3600` |
| Known player, no matching games | 200 | "No games match these filters" card | `public, max-age=3600` |
| Uncached render over the global budget | 200 | Brand fallback PNG | `public, max-age=60` |
| Provider, database or query-timeout failure, including resolving the default season | 200 | Brand fallback PNG | `public, max-age=60` |
| Bad filter, `line_type` or `line` | 400 | `invalid_input` | `no-store` |
| Unknown player | 404 | `resource_not_found` | `no-store` |
| `season_filter` not offered | 503 | `season_unavailable` | `no-store` |
| Per-IP limit | 429 | `rate_limited`, `Retry-After` | `no-store` |

Every PNG is 1200×630 `image/png`. The card's facts (not the PNG) are cached in
Redis for 3600 s under a schema version, the player name, the parsed query,
the filter wording (an omitted season and the default season it resolves to
read differently), `line_type`, the link's `line` without trailing zeros and the line day (today's ET date when the link names none), so
parameter order and unknown parameters share one entry. Uncached renders share
one budget of 120 per minute across every caller and worker; cache hits do not
count. The fallback is never cached in Redis. Without Redis, or while it is
unreachable or its circuit breaker is open, nothing is cached and each server
process enforces its own budget of 30 uncached renders per minute instead.

### Get Slate and Matchup Preview Images

```http
GET /api/games/slate/preview.png?date=2026-10-24&v=2026-10-24
GET /api/games/matchup/preview.png?game_id=0022600105&v=2026-10-24
```

Anonymous (crf04/statsplus#320), like [Get Game Log Preview
Image](#get-game-log-preview-image): no authentication, `Authorization`
ignored, limited by client IP in the unauthenticated bucket. Chat apps fetch
them to unfurl a shared Slate (`/matchups`) or Matchup (`/matchups/<game_id>`)
link. The contract is crf04/statsplus `docs/contracts/matchup-slate-preview.md`.

Parameters:

- Slate: `date`, optional `YYYY-MM-DD`, read as [Get Slate](#get-slate)
  reads it. Without it the card is the day the Slate page shows: the current
  ET Slate Date, or by the `next_game_day` rule the next game day (else the
  previous one) when it has no games.
- Matchup: `game_id`, required, ten digits. The game and its day's Slate are read
  from the season the id names, even while `NBA_CURRENT_SEASON` pins another.
- Both: `v`, optional and ignored (the web app sends the current ET date so
  each day's links get a new image URL). Any other parameter, or a repeated
  one, is `400 invalid_input`.

Both cards draw the Season points (PTS) scores [Get Slate
Edges](#get-slate-edges) lists in each game's `scores`, read through the same
service and its Redis response cache. A `thin` score is not drawn or counted.
A score is drawn as a whole percent, its fraction times 100 rounded half up
exactly (`0.025` is `+3%`, `-0.0551` is `-6%`): green when positive, red when
negative, dim `0%` with no bar when it rounds to 0. Scores are ordered by score
descending (unrounded), then Season points per game descending, then canonical
id ascending.

The Matchup card has the game's ET date and `Matchup` in the brand row, the
away team on the left and the home team on the right (tricode, then
`Nets · away`), and one row per drawn score: name, a diverging bar (one scale
for the card: the largest absolute percent fills the half-width) and the
percent. A team with more than 10 drawn scores shows its 5 highest and 5
lowest, then `+N more players`. The footer reads `Points Matchup Score vs
league · all N scored players`. With no drawn score for either team the card
reads `No Matchup Scores yet`.

The Slate card has the date, the game count and `ET` in the brand row and one
tile per game, in the Slate's order, four to a row. A tile shows `BKN @ CLE`
and the tip time in ET without a suffix (`7:30`), or `Final`, `Live` (a
scheduled game whose status label is a game clock or `Halftime`) or the status label; the
game's highest drawn score when it is `+2%` or more after rounding
(else `nothing above +2%`) and its lowest when it is `-2%` or less (else
`nothing below -2%`), or `No scores yet`; and `N listed Out` or `No one Out`
from `injury_counts.Out`, left off when no report is stored and on nights of
more than 12 games. A date without games is the `No games on Saturday, Oct 24`
card.

| Case | Status | Body | `Cache-Control` |
| --- | --- | --- | --- |
| Slate date with games, or a known game | 200 | Card PNG | `public, max-age=3600` |
| Slate date with no games, including a season with no stored schedule | 200 | "No games on ..." card | `public, max-age=3600` |
| A known game with no drawable scores | 200 | "No Matchup Scores yet" card | `public, max-age=3600` |
| Uncached render over the budget | 200 | Brand fallback PNG | `public, max-age=60` |
| Provider, database or query-timeout failure | 200 | Brand fallback PNG | `public, max-age=60` |
| Malformed `date` or `game_id`, or an unknown or repeated parameter | 400 | `invalid_input` | `no-store` |
| Unknown `game_id` (not in the event catalog for the season its id names, or not on its day's Slate; decided before the render budget) | 404 | `resource_not_found` | `no-store` |
| Per-IP limit | 429 | `rate_limited`, `Retry-After` | `no-store` |

Every PNG is 1200×630 `image/png`. The PNG is drawn per request; a request
whose slate edges are not in the Redis response cache is an uncached render.
Uncached renders of these two routes share one budget of 60 per minute across
every caller and worker; without Redis, or while it is unreachable, each
server process allows 15 per minute instead.

### Get On/Off Splits

`GET /api/on_off?team=ABBR&season=YYYY-YY&on[]=ID&off[]=ID` (authenticated;
#424, part of statsplus#220). For one team and season, returns every player
with minutes while all `on[]` players were on the floor and all `off[]`
players were off it. Ids are StatsPlus player ids (NBA person ids), with no id on both sides. A missing or invalid
`team`, `season` or id is a 400. With neither `on[]` nor `off[]` the answer is
the team's full season: every player with minutes for the team, each with all
of his minutes whatever the lineup, from the same source and cached under the
same key shape with both lists empty (crf04/statsplus#460).

```json
{
  "status": "ok", "source": "pbpstats", "team": "DEN", "season": "2025-26",
  "on": [], "off": [203999],
  "cached_at": "2026-10-16T18:00:00+00:00", "stale": false,
  "players": [{
    "player_id": 1627750, "name": "Jamal Murray", "minutes": 946,
    "possessions": 1856, "usage": 29.62,
    "totals": {"pts": 677, "reb": 112, "ast": 222, "fg3m": 75, "fga": 493,
               "fg3a": 177, "tov": 88, "fta": 160},
    "per36": {"pts": 25.76, "reb": 4.26, "ast": 8.45, "fg3m": 2.85, "fga": 18.76,
              "fg3a": 6.74, "tov": 3.35, "fta": 6.09}
  }]
}
```

`totals` are the provider's raw counts (`fg3a` three-point attempts, `tov`
turnovers, `fta` free-throw attempts); `per36` is `total * 36 / minutes`
rounded to two places, from PBPStats' whole-number minutes. A split cached
before `fg3a`, `tov` and `fta` existed is refetched on its next read, and while
PBPStats cannot be reached it is still served (stale) without those keys. `usage` is a
percentage. Players are ordered by minutes. The result is cached in Redis for
24 hours. When a refresh fails the cached copy is served with `"stale": true`
(its original `cached_at`); with no copy the response is HTTP 200 with
`"status": "unavailable"`, `"cached_at": null` and an empty `players`.
Upstream calls are throttled through a Redis slot shared by every worker and the warm (`ON_OFF_MIN_INTERVAL_SECONDS`). A request never waits for that slot: when it is taken, the cached copy is served with `"stale": true`, or with no copy the `unavailable` response above, at once. A request's upstream call is one attempt that stops after 15 seconds, under the MCP client's 20-second timeout; when it fails or runs out, the request is answered the same way. A split with no players is not cached by a request. Only the scheduled warm waits for the slot. A waiting warm is first in line for the next slot, and one user's requests may start at most 10 upstream calls a minute (cache hits are free); past that the request is answered as when the slot is busy. `on[]` takes at most 5 ids (all on the floor together), `off[]` at most 15.
`python scripts/on_off_warm.py [--date YYYY-MM-DD]` (default: today, Eastern)
warms the cache for the stored injury report's Out, Doubtful and Questionable
players; run it after every scheduled injury refresh (`railway.on_off_warm.json`,
five minutes past each refresh). It fetches only splits not already cached and
exits 1 if it cannot write to Redis.

**Seasons served from StatsPlus segments** (crf04/statsplus#410). A season
whose lineup segments are recorded as complete is answered from them instead
of PBPStats: one SQL aggregate over the stored LiveData play-by-play, with no
cache, throttle, per-user budget or deadline. The response has the same
shape, except `"source": "statsplus"`, `"stale": false` always, `cached_at`
when the newest game with a row in the split had its segments written (`null`
when the split includes no game), and
`games_missing`, the team-season's completed regular-season games with no
segments (a game whose rotation or segments the derivation rejected, whose
LiveData fetch failed, or that the nightly job has not collected yet), oldest
first, `[]` when none:

```json
"games_missing": [{"game_id": "0022500093", "game_date": "2025-11-14", "matchup": "DET @ HOU"}]
```

`game_date` is the Eastern date and `matchup` is `AWAY @ HOME`, both from the
Event Catalog. Five more fields say which games the split covers
(crf04/statsplus-backend#761): `team_games`, the team-season's completed
regular-season games in the Event Catalog; `games_included`, how many of them
have stored segments (`team_games` minus the `games_missing`); `games_through`,
the Eastern date of the newest included game; `split_games`, the games in which
the asked lineup state occurred; and `last_split_game_date`, the Eastern date of
the newest of those. Each date is `null` when there is no such game. `cached_at`
is a write time, not a cache: a game rewritten later moves it without changing
the split, so read currency from these fields instead.

```json
"team_games": 10, "games_included": 9, "games_through": "2026-11-08",
"split_games": 7, "last_split_game_date": "2026-11-06",
"games_missing": [{"game_id": "0022600142", "game_date": "2026-10-28", "matchup": "OKC @ DAL"}]
``` `minutes` round half up from the segments' seconds, as
PBPStats rounds. `usage` is StatsPlus usage: 100 · (FGA + 0.44·FTA + TOV) /
(team on-floor FGA + player-less heaves + 0.44·FTA + TOV). Free throws count
for the lineup on the floor at the foul; from 2026-27 a heave counts as its
shooter's missed FGA and 3PA. Each player's `totals` and `per36` also carry
`fg2a`, two-point attempts (`fga - fg3a`; crf04/statsplus#500), last and with
the same rounding, `0.0` per 36 for a player with minutes and none; a split
from PBPStats has no `fg2a`. After it come the makes (crf04/statsplus#500):
`fgm`, made field goals; `fg2m`, made twos (`fgm - fg3m`); and `ftm`, made
free throws, with the same rounding. Segments stored before migration 089 have
no makes until `lineup_segment_backfill.py --makes` fills their game, so the
three keys appear only when every segment in the split has them: a split that
holds any segment without them omits all three for every player, never a
partial count. A split from PBPStats has none of them:

```json
"totals": {"pts": 55, "reb": 15, "ast": 5, "fg3m": 5, "fga": 46, "fg3a": 15,
           "tov": 11, "fta": 14, "fg2a": 31, "fgm": 20, "fg2m": 15, "ftm": 10},
"per36": {"pts": 26.76, "reb": 7.3, "ast": 2.43, "fg3m": 2.43, "fga": 22.38,
          "fg3a": 7.3, "tov": 5.35, "fta": 6.81, "fg2a": 15.08, "fgm": 9.73,
          "fg2m": 7.3, "ftm": 4.86}
```

Every other season, and every season before 2025-26, keeps the PBPStats path
above unchanged, and the warm skips covered seasons. The nightly rotation job writes a game's segments with its stints;
`python scripts/lineup_segment_backfill.py YYYY-YY --database-url ...` fills a
season (resumable, about one LiveData request a second) and records its
coverage once every completed game is stored or rejected. With `--makes` it
instead fills the makes of games stored before migration 089, refetching each
and writing only when every count already stored is unchanged.

### Get Rotation

```http
GET /api/games/rotation?player_name=<name>[&player_team=<tricode>][&last_n=5][&season=YYYY-YY]
GET /api/games/rotation?team=<tricode>[&last_n=5][&season=YYYY-YY][&date=YYYY-MM-DD][&game_logs=true]
GET /api/games/rotation?game_id=<NBA game id>
GET /api/games/rotation?player_name=<name>&without=<name>[&without=<name>][&season=YYYY-YY]
GET /api/games/rotation?team=<tricode>&without=<name>[&without=<name>][&season=YYYY-YY][&date=YYYY-MM-DD]
GET /api/games/rotation?(player_name=<name>|team=<tricode>)&with=<name>[&with=<name>][&without=<name>][&season=YYYY-YY][&date=YYYY-MM-DD (team only)]
Authorization: Bearer <firebase-id-token>
```

Starters, minutes and on-court stints from the stored NBA LiveData rotations
(crf04/statsplus#223, backend#432): who starts, how many minutes a player
plays, when he plays, and what changed recently. Regular-season games only.
The backend computes every average and recent-versus-season comparison.

| Parameter | Required | Meaning |
| --- | --- | --- |
| `player_name` | One selector | Matched against the season's Athlete Catalog exactly as [Get Unscheduled Matchup](#get-unscheduled-matchup) matches it (case, punctuation and diacritics ignored, no fuzzy match) |
| `player_team` | No | Tricode; only with `player_name`, keeps only the namesake on that current catalog team |
| `team` | One selector | Tricode; the team view |
| `game_id` | One selector | The 10-digit NBA game id the Slate returns (for example `0022501171`); the game view. Rejects `last_n` and `season` |
| `last_n` | No | Whole number 1-82, default 5 (82 reads a whole season, crf04/statsplus#520). Counts his current team's games inside his team window. Outside 1-82 it is a `400 invalid_input` naming `last_n` and the range |
| `season` | No | `YYYY-YY`. Default: the current season, or the latest season with rotation data when the current one has none |
| `without` | No | Repeatable (crf04/statsplus#239). A player name; with `player_name` or `team`, switches to the [without split](#rotation-without-a-player). Rejected with `game_id` and with `last_n` |
| `with` | No | Repeatable (crf04/statsplus#499). A player name; with `player_name` or `team`, switches to the [with split](#rotation-with-a-player), alone or beside `without`. Rejected with `game_id` and with `last_n` |
| `game_logs` | No | `true` or `false`, default `false`. With `team` (crf04/statsplus#504) or a split ([`game_logs`](#rotation-without-a-player)) adds per-game box scores; rejected with `game_id` and on the plain player view |
| `date` | No | `YYYY-MM-DD`, a US Eastern day; only with `team`. Picks the game whose [lineup](#tonights-lineup) the team view reports. Default: the team's game today (US Eastern), or its next scheduled game |

Exactly one of `player_name`, `team` and `game_id` is required, each parameter except `with` and `without` may appear
once, and an unknown parameter is rejected. Every rejected request is
`400 invalid_input` whose `details.parameters` lists the offending names (a
tricode that is not an NBA team lists nothing but the message names the
parameter). A `player_name` shared by more than one catalog athlete that has
rotation data in the season (after any `player_team`) is also
`400 invalid_input`, with `details.candidates` sorted by name then team exactly
as in the Unscheduled Matchup; namesakes without rotation data never make a
name ambiguous.

A player's *team window* for a team runs from his first stored game for it in
the season until his first later game for another team, open-ended if he never
moves (crf04/statsplus#449). *Recent* is the last `last_n` stored
regular-season games of his current team (the team of his latest stored game)
inside his window there; *Season* is every stored game of each team he played
for inside his window for it (crf04/statsplus#483). A team game in the window
counts whether or not its box score lists him: a DNP or box-score inactive line
is a 0-minute game, and a game with no line for him (2026-27 LiveData box
scores list only active players) is a *missed* game, also 0 minutes. A game
before his first game for the team, such as one before a trade, is outside his
window and left out.
The player and team views carry `team_games_counted: true`
(crf04/statsplus#483): `recent.games` and `season_summary.games` count the
team's games inside his team window and the averages are per game played. A
response without the field comes from a backend whose `games` counted only the
games whose box score lists him, averaged over those games.
The `without` and `with` splits and the one-game view never carry it: they have no
`recent` or `season_summary`.
In the team view each player's `recent` is the same rule applied to that team,
while `games` lists the team's own last `last_n` games. *Played* is minutes above 0, *started* is the box-score starter
flag, and *closed* is on court at the end of the fourth period. Minutes are
rounded half-up to one decimal, `minutes_by_period` covers `Q1`-`Q4` and `OT`
(every overtime summed), and clocks are game-clock `"M:SS"` strings.

Player view:

```json
{
  "season": "2025-26",
  "last_n": 5,
  "team_games_counted": true,
  "player": {"name": "Ausar Thompson", "team": "DET"},
  "recent": {"games": 5, "played": 5, "starts": 5, "minutes": 31.2, "stints": 3.4, "closed": 4,
             "minutes_by_period": {"Q1": 8.1, "Q2": 6.0, "Q3": 8.4, "Q4": 8.7, "OT": 0.0}},
  "season_summary": {"games": 82, "played": 76, "starts": 60, "minutes": 27.9, "stints": 3.6, "closed": 41,
             "minutes_by_period": {"Q1": 7.0, "Q2": 5.9, "Q3": 7.2, "Q4": 7.8, "OT": 0.0}},
  "games": [
    {"game_date": "2026-04-12", "matchup": "DET @ CHA", "started": true, "minutes": 33.1, "closed": true,
     "on_box_score": true, "injury_status": null, "injury_reason": null,
     "minutes_by_period": {"Q1": 9.4, "Q2": 5.0, "Q3": 9.6, "Q4": 9.1, "OT": 0.0},
     "stints": [{"in": {"period": 1, "clock": "12:00"}, "out": {"period": 1, "clock": "2:36"}, "minutes": 9.4}]}
  ]
}
```

`games` lists the `recent` games newest first, DNPs and missed games included
(`minutes: 0.0`, `stints: []`, `started: false`). Each game's `on_box_score` is
`false` for a missed game (no box-score line for him) and `true` otherwise.
`injury_status` and `injury_reason` (crf04/statsplus#494) are a missed game's
status and reason from that game's stored official injury report when it lists
him for his team (`reason` is `""` when the report gives none), and `null`
when it does not list him, no report is stored, or the reports cannot be read
(the rest of the answer is unchanged). They are `null` on every game whose box
score lists him. The `game_date` of a report row must match the game's.
`matchup` is `TEAM @ HOME` for an away game and `TEAM vs. AWAY` for a home
game. In the summaries `games` is the team games counted, `played` the games he
played, and `starts` and `closed` are counts; `minutes`, `stints` and
`minutes_by_period` are averages over the games he played (`null` when he
played none). A stint that continues across a
period break is one stint (`out` in a later period than `in`); a change made at
the start of a period ends the earlier stint at the end of the previous period.

Team view:

```json
{
  "season": "2025-26", "last_n": 5, "team_games_counted": true, "team": "DET",
  "games": [{"game_date": "2026-04-12", "matchup": "DET @ CHA", "starters": ["Cade Cunningham", "..."]}],
  "players": [
    {"name": "Ausar Thompson",
     "recent": {"games": 5, "played": 5, "starts": 5, "minutes": 31.2, "closed": 4},
     "season_summary": {"games": 82, "played": 76, "starts": 60, "minutes": 27.9, "closed": 41},
     "minutes_change": 3.3}
  ]
}
```

`players` is everyone on the team's box score (active, DNP or inactive) in at
least one of the team's last `last_n` games, plus each player with a stored game
for the team who missed all of them inside his open team window (`recent.played:
0`, his counts the player view's). Such a player is left out only when the
season's Athlete Catalog says he left: its `team_id` names another team, or its
`roster_status` is `inactive` or `historical` (off every NBA roster) or
`tombstone` (cut from the team's roster). A missing
catalog row or a `null` `team_id` is unknown, and he stays. Players whose window
closed before the team's last `last_n` games drop out.
They are sorted by `abs(minutes_change)` descending, then by name, with a `null`
`minutes_change` last. `minutes_change` is `recent.minutes -
season_summary.minutes` (both per game played) computed from the unrounded
averages, then rounded to one decimal; `null` when either side has no game
played. `starters` are sorted by name.

`game_logs=true` (crf04/statsplus#504) adds `game_logs` to every entry of
`players`, so one call reads the whole team's minutes and box scores game by
game. It lists his game in each of the team's last `last_n` games (the
top-level `games`) inside his team window, newest first:

```json
"game_logs": [
  {"game_date": "2026-04-12", "matchup": "DET @ CHA", "started": true, "minutes": 33.1,
   "box": {"minutes": 33.0, "PTS": 18.0, "REB": 5.0, "AST": 4.0, "3PM": 2.0, "PRA": 27.0,
           "FGA": 15.0, "FGM": 7.0, "FG3A": 6.0, "FTM": 2.0, "FTA": 2.0, "OREB": 1.0, "DREB": 4.0,
           "STL": 1.0, "BLK": 0.0, "TOV": 2.0, "PF": 3.0, "PLUS_MINUS": 6.0}},
  {"game_date": "2026-04-10", "matchup": "DET vs. ORL", "started": false, "minutes": 0.0, "box": null}
]
```

- `game_date`, `matchup` and `started` are the player view's; `minutes` is the
  rotation's, rounded to one decimal.
- `box` is his stored game-log row for the team, unrounded, in the keys of the
  split's `stats` (`minutes` is the game log's whole-minute figure, `3PM` its
  `FG3M`, `PRA` the sum of PTS, REB and AST); a column missing from the row is
  `null`.
- A team game he missed (no box-score line), a DNP and an inactive line are
  each an entry with `minutes: 0.0`, `started: false` and `box: null`, never a
  gap. `box` is also `null` when the rotation shows minutes but no game-log row
  is stored; `minutes` above 0 tells the two apart.
- A team game outside his team window (before his first game for the team, or
  after he moved) has no entry, so a player who joined or left inside the
  window has fewer entries than `games`.
- The game logs are read once per request for every listed player, through the
  season's publication snapshot, as for the split's `stats`.

Without `game_logs=true` the team view carries no `game_logs` and reads no
game logs; `game_logs=false` is the same answer.

#### Tonight's lineup

Every team view (plain, `with` and `without` splits) carries `lineup` (crf04/statsplus#492):
the starters and inactive players NBA.com's daily lineups feed lists for the
team's game on `date`, or by default its game today (US Eastern) or its next
scheduled game. It reports what the feed says and projects nothing. The
request reads only stored rows; the five-minute odds cron stores today's feed.
`season` does not change it.

```json
"lineup": {
  "status": "posted",
  "game_id": "0022600216",
  "game_date": "2026-11-10",
  "matchup": "OKC @ POR",
  "feed_timestamp": "2026-11-10T22:29:43-05:00",
  "collected_at": "2026-11-11T03:30:00+00:00",
  "starters": [
    {"player_id": 1628983, "name": "Shai Gilgeous-Alexander", "position": "PG", "lineup_status": "Expected"}
  ],
  "inactive": [{"player_id": 1631096, "name": "Chet Holmgren"}]
}
```

- `status`: `posted` when a lineup with starters is stored for the game;
  `not_posted` when the game exists but none is stored yet (or the feed lists
  no starters for the team); `no_game` when the team has no game on `date`
  (or none from today on). A postponed game counts as no game.
- `game_id`, `game_date` (US Eastern) and `matchup` (`TEAM @ HOME` or
  `TEAM vs. AWAY`) name the game; all three are `null` for `no_game`.
- `starters`: the feed's starters in feed order, each with `player_id` (the NBA
  person id), `name`, `position` (`PG`, `SG`, `SF`, `PF` or `C`) and
  `lineup_status`, the feed's own word: `Expected` before the team confirms,
  then `Confirmed`. The list holds as many starters as the feed names, normally
  five; it is `[]` unless `status` is `posted`. Names come from the feed, so a
  player missing from the Athlete Catalog is still listed.
- `inactive`: players the feed marks inactive, `{player_id, name}`, in feed order.
- `feed_timestamp`: the newest timestamp the feed gives the team's rows, US
  Eastern with its offset. `collected_at`: the collection run that last read
  the team from the feed (UTC). Both are `null` when nothing is stored. A
  lineup changed after it was confirmed replaces the stored one at the next
  run, so the stored lineup is at most about five minutes behind the feed.
- A lineup stored for a game that has since moved to another date is not
  served (`not_posted` on the new date).
- A team view that answers `404 no_rotation_data` (a team with no stored
  rotation in the season, such as before its first game) keeps that status;
  its `details.lineup` carries this block.

Game view (crf04/statsplus#233): every box-score player of one stored game, both
teams, with the stints the player view returns.

```json
{
  "game": {"game_id": "0022501171", "game_date": "2026-04-10", "season": "2025-26",
           "away": "DET", "home": "CHA", "periods": 4},
  "teams": [
    {"team": "DET",
     "players": [
       {"name": "Ausar Thompson", "started": true, "minutes": 33.1, "closed": true,
        "minutes_by_period": {"Q1": 9.4, "Q2": 5.0, "Q3": 9.6, "Q4": 9.1, "OT": 0.0},
        "stints": [{"in": {"period": 1, "clock": "12:00"}, "out": {"period": 1, "clock": "2:36"}, "minutes": 9.4}]}
     ]},
    {"team": "CHA", "players": ["..."]}
  ]
}
```

`teams` lists the away team first. Each team lists every box-score player,
DNPs and inactives included (`minutes: 0.0`, `stints: []`, `started: false`):
starters first, then by minutes high to low, ties by name. `periods` is the
number of periods played (5 or more after overtime; every overtime is period
5 or later in the stints and summed in `minutes_by_period.OT`). Stint clocks
and the period-break rules are the player view's. A `game_id` that is not 10
digits, or that is combined with another selector, `last_n` or `season`, is a
`400 invalid_input` listing the offending names; a game with no stored rotation
(unknown, not collected yet, or given up) is a `404`.

A `404 resource_not_found` is returned for an unknown player, a player or team
with no stored rotation rows in the season, a game with no stored rotation, or a
season with no rotation data; `details.reason` is `no_rotation_data` for all
but the unknown player. The response carries
no `provenance` block (see [Response provenance](#response-provenance)).

#### Rotation without a player

`without` (crf04/statsplus#239) compares a team's stored rotation games with the
named player or players **absent** against those with them **present**, over the
whole `season`; `last_n` is rejected because a "last 5" without sample is rarely
a sample. A named player's *team window* runs from his first game for the team
in the season until his first later game for another team, open-ended if he
never moves (crf04/statsplus#449). A team game before his first game for the
team (any team game, when he has none) is inside it only on membership
evidence, report evidence first (crf04/statsplus#450): inside when the game's
stored official injury report lists him for the team (any status); outside when
a stored report on that day or an earlier day of the season lists him for
another team, which also ends carry-over; otherwise inside when his last game of
the previous season was for the team and he has played for no other team before
that game. When any read that evidence needs fails, the window opens at his
first game for the team. Inside it he is *absent* in a game when he
has no box-score line for the team (inactive) or a 0-minute line (DNP), and
*present* when his line shows more than 0; a game outside his window is
excluded. *Without games* are those where every named player is absent, *with games*
those where every one is present; a mixed game is excluded. A subject's line is
his box-score line for the team, a DNP counts as 0 minutes, and a game where he
has no line for the team is excluded from his split.

Names resolve against players with a box-score line for the team in the season
(case, punctuation and diacritics ignored); a name with no line resolves through
the season's Athlete Catalog, read only for such a name, when that evidence puts
one of the team's games in his window, as for an injured player who has not
played (crf04/statsplus#450). An unreadable catalog leaves the name unresolved, as with no evidence. An unknown name is `400
invalid_input` with `details.parameter: "without"`; an ambiguous one adds
`details.candidates` (`name`, `team`); naming the `player_name` subject is a
`400` too. `without` with `game_id` or `last_n` is a `400` whose
`details.parameter` is `"without"`.

Each side has `games`, `played`, `starts`, `minutes` (per game, DNPs as 0,
rounded half-up to 0.1 from exact centiseconds; `null` for a side with no
games), `minutes_per_game_played` (the same minutes over `played` games only;
`null` when he played none, crf04/statsplus#485) and `closed`. `minutes_change` is without minus with per-game minutes
from exact values, rounded once (`null` when a side has no games). A split with
fewer than 3 without games is returned with `insufficient: true`.

Each side also carries `stats` (crf04/statsplus#252): the subject's box-score
averages over the side's games in which he has a stored game-log row for the
team, matched on NBA `game_id`. The logs are read through the season's
publication snapshot (the reads `GET /api/games/game_logs` uses), once per
request for every subject of the response, scoped to the response's `season`,
so a season after the Published Season (2026-27 while 2025-26 is published)
has its stats too (crf04/statsplus#484). The game set is unchanged.

- `played`: side games with a game-log row for him. A DNP has none, so it is
  left out of `stats` while the rotation `minutes` beside it still counts it as 0.
- Every counting column of the stored game log, per game played, rounded half-up
  (away from zero) to 0.1 once from exact sums: `minutes`, `PTS`, `REB`, `AST`,
  `3PM` (the game log's `FG3M`), `PRA` (PTS + REB + AST), `FGA`, `FGM`, `FG3A`,
  `FTM`, `FTA`, `OREB`, `DREB`, `STL`, `BLK`, `TOV`, `PF` and `PLUS_MINUS`.
  `minutes` is the game log's whole-minute figure, as in `game_logs`, not the
  rotation's. A stat missing from any played game's row is `null` for the side
  rather than an average of the rest. The examples below show the first eight.
- `missing_logs`: side games where his rotation line shows more than 0 minutes
  but no game-log row exists. They are excluded from the averages.
- `stats` is `null` for a side where he has no game-log row in any game.

`game_logs=true` (with `without` or `with`, or on the plain team view; `true` or `false`, anything else is a
`400` naming `game_logs`) adds `game_logs` to each side, beside `stats`: the
side's games, newest first, each with `game_date`, `started`, `minutes` (the
rotation's, a DNP as 0) and `box`, the game-log row in the same keys as
`stats` (unrounded; `PRA` summed) or `null` where he has no game-log row, so a
caller can count any line or minutes band without a game-logs call per player.
Absent by default, which keeps the team view small.

On the team split (`team` with `with` and/or `without`), `game_logs` are the
team view's [`game_logs`](#get-rotation) rows (crf04/statsplus#520): each side
lists every game of that side inside the player's team window, newest first,
with `matchup`, and a game he missed while on the team (no box-score line) is a
`minutes: 0.0`, `box: null` row; a game outside his window has no row, and a
mixed game is on neither side. `players` then also lists every player on the
team in a game of either side (his team window holds it), even one with no
box-score line in those games (his side counts stay over box-score lines, so
`games` can be lower than the rows). A window that a later game for another
team closes is trusted as is; only a window that never closes defers to the
Athlete Catalog, as in the team view, which drops a player it says left unless
he has a box-score line in one of those games. The player split's `game_logs` are
unchanged: his box-score lines in the side's games.

For the same player, absent teammate and season, `without.stats` matches
`GET /api/games/game_logs` with `players_off[]` (same games, same averages) for
games on the split's team, with two exceptions. `players_off` also counts games
for a player's previous team in the season (a traded player), which `stats`
leaves out, and games with no stored rotation, which the response's game counts
show, are in `players_off` but not in the split.

Player view (`recent`, `season_summary` and per-game stints are omitted; the
player side also carries `minutes_by_period` and `stints` per game):

```json
{
  "season": "2025-26",
  "player": {"name": "Ausar Thompson", "team": "DET"},
  "without": {
    "absent": ["Cade Cunningham"],
    "without": {"games": 5, "played": 4, "starts": 4, "minutes": 21.0, "closed": 1,
                "minutes_by_period": {"Q1": 1.8, "Q2": 1.8, "Q3": 1.8, "Q4": 1.8, "OT": 0.0}, "stints": 0.4,
                "stats": {"played": 3, "minutes": 27.3, "PTS": 18.3, "REB": 4.0, "AST": 8.3, "3PM": 2.0,
                          "PRA": 30.7, "FGA": 14.0, "missing_logs": 1}},
    "with": {"games": 2, "played": 2, "starts": 1, "minutes": 24.0, "closed": 1,
             "minutes_by_period": {"Q1": 0.0, "Q2": 0.0, "Q3": 0.0, "Q4": 0.0, "OT": 0.0}, "stints": 0.0,
             "stats": {"played": 2, "minutes": 27.0, "PTS": 12.0, "REB": 5.0, "AST": 3.0, "3PM": 1.5,
                       "PRA": 20.0, "FGA": 10.0, "missing_logs": 0}},
    "minutes_change": -3.0,
    "insufficient": false,
    "games": [{"game_date": "2026-01-09", "matchup": "DET vs. BOS", "started": true, "minutes": 24.0, "closed": false}]
  }
}
```

`without.games` lists the without games, newest first.

Team view: `starters` lists the players who started at least one without game
(by `starts_without` high to low, then name); `players` lists every other player
with a line in a without game, by absolute `minutes_change` high to low (a
`null` change last), then name. The named absent players are not listed. Each
entry has its own `insufficient`: true when that player's own `without.games` is
under 3 (a player traded in can have fewer without games than the team). Every
`players` entry carries `stats` on both sides.

```json
{
  "season": "2025-26",
  "team": "DET",
  "without": {
    "absent": ["Cade Cunningham"],
    "games_without": 5,
    "games_with": 2,
    "insufficient": false,
    "starters": [{"name": "Ausar Thompson", "starts_without": 4, "starts_with": 1}],
    "players": [{"name": "Isaiah Stewart",
                 "without": {"games": 5, "played": 5, "starts": 3, "minutes": 20.4, "closed": 1,
                             "stats": {"played": 5, "minutes": 20.4, "PTS": 8.2, "REB": 5.0, "AST": 1.2,
                                       "3PM": 0.4, "PRA": 14.4, "FGA": 6.6, "missing_logs": 0}},
                 "with": {"games": 2, "played": 2, "starts": 0, "minutes": 12.0, "closed": 0,
                          "stats": {"played": 2, "minutes": 12.0, "PTS": 4.5, "REB": 3.0, "AST": 0.5,
                                    "3PM": 0.0, "PRA": 8.0, "FGA": 3.5, "missing_logs": 0}},
                 "minutes_change": 8.4, "insufficient": false}]
  }
}
```

#### Rotation with a player

`with` (crf04/statsplus#499) reads the same team games, windows and name
resolution as `without`, from the other side. A named player *played* a game
inside his team window when his line shows more than 0 and *missed* it
otherwise (no line, or a 0-minute line).

- `with` alone: the *asked* games are those every `with` player played, the
  *other* games those every one of them missed. A game where they disagree is
  *mixed* and on neither side. `with=X` is `without=X` with the sides swapped.
- `with` and `without` together: the asked games are those every `with` player
  played and every `without` player missed; every other game inside every
  named player's window is an other game, so `games_mixed` is 0.

A game outside any named player's window is on neither side and not counted. A
`with` player who has not played for the team resolves on membership evidence
as a `without` player does, and leaves the asked side empty. Name errors are the
`without` errors with `details.parameter: "with"`; `with` with `game_id` or
`last_n` is a `400` whose `details.parameter` is `"with"`. A player named in
both `with` and `without` (case, punctuation and diacritics ignored) is a `400`
whose `details.parameters` is `["with", "without"]`. A request with `with`
answers `split` in place of `without`; a request with `without` alone answers
the `without` document above, unchanged.

`split` has `with` and `without` (the resolved names in request order, `[]` for
a list not given), `games_asked`, `games_other` and `games_mixed` (stored team
games), and the sides `asked` and `other`, each exactly a `without` side (counts,
`minutes_per_game_played`, `stats`, `game_logs` on request).
`minutes_change` is asked minus other per-game minutes, from exact values
(`null` when a side has no games). `insufficient` is true when the asked side
has fewer than 3 games: the subject's own asked games in the player view, the
team's `games_asked` at the top of the team view and each player's own in
`players`. The player view lists the asked games in `games`, newest first. The
team view's `starters` are the players who started an asked game (`starts_asked`,
`starts_other`, by `starts_asked` high to low, then name) and `players` every
player with a line in an asked game; named players are in neither list.

```json
{
  "season": "2025-26",
  "team": "DET",
  "split": {
    "with": ["Jalen Duren"],
    "without": ["Cade Cunningham"],
    "games_asked": 2,
    "games_other": 4,
    "games_mixed": 0,
    "insufficient": true,
    "starters": [{"name": "Ausar Thompson", "starts_asked": 2, "starts_other": 2},
                 {"name": "Isaiah Stewart", "starts_asked": 1, "starts_other": 2}],
    "players": [{"name": "Ausar Thompson",
                 "asked": {"games": 2, "played": 2, "starts": 2, "minutes": 22.0,
                           "minutes_per_game_played": 22.0, "closed": 0, "stats": null},
                 "other": {"games": 4, "played": 3, "starts": 2, "minutes": 21.0,
                           "minutes_per_game_played": 28.0, "closed": 2, "stats": null},
                 "minutes_change": 1.0, "insufficient": true}]
  }
}
```

Rotations are stored whole or not at all (see "Game rotations" in
[ARCHITECTURE.md](ARCHITECTURE.md)): `python scripts/rotation_refresh.py
<season> --database-url "$DATABASE_URL" [--max-games N] [--throttle SECONDS]
[--game-id ID]` collects every completed regular-season game without a stored
rotation, runs nightly after the ledger refresh (`railway.ledger.json`), and
is also the season backfill (run it repeatedly with `--max-games` until
`remaining` is 0). Its JSON summary lists `rejected` games (the LiveData did not
yield a trustworthy rotation; nothing stored), `segments_rejected` games (the
rotation is stored, but its on/off segments were refused, so the game counts in
`games_missing`), `failed` games (not fetched;
retried later, behind games not yet tried) and `given_up` games. Rejections are
remembered in `rotation_attempts`; a game rejected 3 times is no longer an
automatic candidate (it stays in `given_up` until `--game-id <id>` forces a
retry), and fetch failures never count toward that limit. It exits 1 only when a
game failed to fetch.

## Player Endpoints

### Get Players

```http
GET /api/players
```

Returns a JSON array of canonical current-season Athlete Catalog display names
that have at least one durable Player Diet fact of any base. While the next
season is offered (`GET /api/games/seasons`), the array also includes that
season's players, so a rookie with only next-season games is listed before the
cutover; a player in both seasons keeps his current-season name. Pinning the
season with `NBA_CURRENT_SEASON` lists the current season only. A traded player
whose Synergy play types are withheld (an ambiguous team stint) is still listed
through his assist-location or shot Diets; his `Playtypes` profile stays
`resource_not_found`. The request is database-only and
does not call an upstream provider. The bundled read-only demo database carries
no durable Athlete Catalog or Player Diet schema, so this route returns `[]`
there instead of consulting its legacy `player_play_types` table.

### Get Player Profile

```http
GET /api/players/profile
```

Query parameters:

- `player_name` is required.
- `category` is required by the service. Supported values include `Playtypes`, `assists`, `Archetype`, `Shooting Type`, and `Zone Shooting`.
- `opp_team` is used by `Archetype`.

For `Playtypes`, `assists`, and `Shooting Type`, player names are matched
against the current-season Athlete Catalog without regard to case,
punctuation, or diacritics. `Archetype` and `Zone Shooting` retain their
historical name lookup.
`Playtypes` keeps the historical object shape while its `<PlayType>%` values
are durable Synergy possession shares multiplied by 100; its player name and
team are the current canonical catalog values. `assists` keeps its historical
one-element array shape and derives two-point, three-point, and `+` values from
durable assist-location facts and Player Diet league baselines. Missing
play-type slices are returned as zero. Playtype profiles use the shared Synergy
partition validator: totals above 1.005 (the provider rounding allowance),
unknown or duplicate slices, and invalid shares report a missing profile rather
than displaying or rescaling invalid evidence. Sparse valid shares remain raw.
The legacy Diet refresh excludes a player's playtype facts when differing
stint game counts also produce an invalid partition; other players and Bases
remain available. Existing aggregates lack the original team-stint denominators,
so this quarantine does not repair source numbers; restoring affected players
requires source evidence with consistent season denominators. The assist object retains its fixed key
set, using JSON `null` for a missing location, a total requiring a missing
location, or a `+` value whose complete league baseline is unavailable; those
states are never represented by a synthetic zero. On the
bundled demo database these two durable-only categories report a missing player;
they never fall back to `player_play_types` or `processed_player_assists`.

`Shooting Type` keeps its historical array shape, one object per shot type
labelled `C&S`, `Pullup`, or `<10 Ft`, carrying `SHOT_TYPE`, `FGA_FREQUENCY`,
`FGM`, `FGA`, `FG_PCT`, `FG2A_FREQUENCY`, `FG2M`, `FG2A`, `FG2_PCT`,
`FG3A_FREQUENCY`, `FG3M`, `FG3A`, and `FG3_PCT`. Counts are per game,
frequencies and percentages are fractions, and every value is projected from
the durable `shot_types` Player Diet Base: the stored season totals divided by
that fact's own games played, and the percentages from its stored makes and
attempts. A shot type whose made/attempted split was never observed is omitted
rather than reported with an invented two- and three-point division, so the
category can return `[]`.

`Zone Shooting` keeps its historical single-object shape and its historical
values: `PLAYER_NAME` plus `FGM`, `FGA`, `FG_PCT`, `PTS`, `PTS%`, and `PTS%+`
for each of the seven published source zones, which is 43 fields in all. Six of
those zones are the rows the tab displays, and they keep the two corner sides
separate; the response also carries the provider's combined `Corner 3` zone,
which the tab ignores. An eighth source zone, `Backcourt`, contributes to the
calculation and is then dropped, so it reaches no field of the response. Counts
are per game. It is served publication-first from
`exact_shot_zones`, following the `player_per36` precedent: while that stream
is disabled the legacy `player_shooting_zones` table is read, and once it is
enabled the publication is the only source. Both render the same profile
through one transformation, so the cutover changes where the numbers come from
and not what they are. The name is still resolved by the historical
`player_information` lookup, and an unknown player, an unavailable publication,
or a publication the strict decoder refuses all return `404`.

`Archetype` returns the same array of per-36 cluster game logs it always has,
now read from the governed `player_game_logs` publication rather than from an
upstream provider. Membership is the selected player's `player_clusters`
cluster, including the selected player, and only regular-season rows against
`opp_team` are compared. Every column on the tab is a percentage difference
against a season baseline, so a comparison row whose baseline is zero or
missing has no answer to report and is omitted; with no comparable rows the
category returns `[]`. Every returned cell is a number, never `null`.

No player profile category calls an upstream provider at request time; the
service holds no provider client at all.

Example:

```bash
curl "http://localhost:5000/api/players/profile?player_name=LeBron%20James&category=Playtypes"
```

### Get Season Stats

```http
GET /api/players/season_stats?season=YYYY-YY[&player_id=<nba player id>]
```

Requires Firebase authentication, like the other connector reads. Returns the
stored regular-season totals of NBA `LeagueDashPlayerStats` (`MeasureType=Base`,
`PerMode=Totals`) and its advanced stats (`MeasureType=Advanced`,
`PerMode=Totals`) for one season (crf04/statsplus#277, crf04/statsplus-backend#509).
The table holds only the seasons loaded with `scripts/load_player_season_stats.py`
(2023-24 and 2024-25 at launch), covers every player NBA lists for the season,
retired players included, and never calls an upstream provider. A player traded
in-season has one combined row, and `team` is the last team NBA reports.

| Parameter | Required | Meaning |
| --- | --- | --- |
| `season` | yes | A canonical `YYYY-YY` season such as `2023-24`. |
| `player_id` | no | An NBA player id. Keeps only that player's row. |

```json
{
  "season": "2023-24",
  "season_type": "Regular Season",
  "players": [
    {
      "player_id": 203999, "player_name": "Nikola Jokić", "team": "DEN", "age": 29,
      "gp": 79, "w": 55, "l": 24,
      "totals": {"min": 2736.5333333333333, "pts": 2085, "reb": 976, "oreb": 223, "dreb": 753, "ast": 708,
                 "stl": 108, "blk": 68, "tov": 237, "pf": 194, "fgm": 822, "fga": 1411, "fg3m": 83,
                 "fg3a": 231, "ftm": 358, "fta": 438, "plus_minus": 682},
      "per_game": {"min": 34.6, "pts": 26.4, "reb": 12.4, "oreb": 2.8, "dreb": 9.5, "ast": 9.0, "stl": 1.4,
                   "blk": 0.9, "tov": 3.0, "pf": 2.5, "fgm": 10.4, "fga": 17.9, "fg3m": 1.1, "fg3a": 2.9,
                   "ftm": 4.5, "fta": 5.5, "plus_minus": 8.6},
      "pct": {"fg": 0.583, "fg3": 0.359, "ft": 0.817},
      "advanced": {"off_rating": 122.4, "def_rating": 110.6, "net_rating": 11.8, "ts_pct": 0.65,
                   "efg_pct": 0.612, "usg_pct": 0.288, "ast_pct": 0.391, "ast_to": 2.99,
                   "ast_ratio": 27.9, "oreb_pct": 0.086, "dreb_pct": 0.27, "reb_pct": 0.182,
                   "tov_pct": 0.093, "pace": 98.05, "pie": 0.211, "poss": 5599}
    }
  ]
}
```

- `players` is ordered by `player_id`. A `player_id` with no row in a loaded
  season answers `200` with `"players": []`.
- Every `per_game` value is the matching `totals` value divided by `gp` and
  rounded half-up to one decimal (a tie rounds away from zero, and a result that
  rounds to zero prints `0.0`). `totals.min` is NBA's minutes total, not rounded.
- `pct` values are made divided by attempted, rounded half-up to three decimals,
  and `null` when the player attempted none.
- `advanced` is NBA's own value for the full season, served as stored: ratings
  and `pace` per 100 possessions, `ast_to` and `ast_ratio` as NBA reports them,
  `poss` a count. Every `*_pct` and `pie` is a 0-1 fraction; NBA reports
  `TM_TOV_PCT` as a percent (9.3), so the loader stores `tov_pct` divided by 100
  (0.093). `advanced` is `null` for a player with no Advanced row, and one
  value is `null` when NBA sends none.
- A season with no stored rows answers `404` with the standard
  [error envelope](#error-responses): `code` `season_not_loaded` and
  `details.loaded_seasons` listing the seasons that are loaded (an empty list when
  nothing is loaded):

  ```json
  {"error": {"code": "season_not_loaded",
             "message": "No player stats are loaded for the requested season.",
             "details": {"loaded_seasons": ["2023-24", "2024-25"]}}}
  ```

- A missing or malformed `season` (not `YYYY-YY`, years not consecutive, repeated,
  or padded), a non-numeric `player_id`, or any other parameter answers `400`
  `invalid_input` with `details.parameters` naming the offenders.

Load a season (idempotent; the season's rows are replaced in one transaction, so
a rerun leaves the same rows, and a failed Base or Advanced fetch writes
nothing):

```bash
python scripts/load_player_season_stats.py --season 2023-24 --database-url "$DATABASE_URL"
```

It prints `{"season": "2023-24", "players": 572}` and exits 0, or prints the
error and exits 1 with the previous rows intact. Any `YYYY-YY` season loads the
same way.

### Fetch or Update Player Data

```http
PUT /api/players/fetch
```

Requires an admin claim. Fetches current NBA player metadata through
`nba_api` and replaces the local `player_information` table.  Returns
`202 Accepted` with a durable job (`operation: "fetch_players"`); the refresh
runs after the response is sent.  Its completion can be observed through
`GET /api/data/jobs/<job_id>`.

## Team Endpoints

### Get Teams

```http
GET /api/teams
```

Returns a JSON array of NBA team full names from `nba_api`.

### Get Team Stats

```http
GET /api/teams/stats
```

Query parameters:

- `team`: full team name, such as `Los Angeles Lakers`.
- `category`: `Traditional`, `Playtypes`, `Playtype Points`, `Assists`, `Zone Shooting`, or `Shooting Type`.
- `date`: accepted and ignored.  Rankings are always whole-season.
- `season`: optional Evidence season; see [Evidence season](#evidence-season).
  With it the body is `{data, season_context, trailing}`, read from one
  capture of the category's Season stream. Opponent streams are the
  `team_defense` family, so `trailing` is empty once every team has played a
  game. An empty `data` is `200`, not `404`.

Example:

```bash
curl "http://localhost:5000/api/teams/stats?team=Los%20Angeles%20Lakers&category=Traditional"
```

Every category is served from the durable Season team matchup publications
(`traditional_opponent_season`, `synergy_play_types_opponent_season`,
`assist_locations_season`, `exact_shot_zones_opponent_season`, and
`grouped_shot_types_opponent_season`).  There is no request-time NBA Stats
call and no legacy ranking table read, so a picked date cannot reshape the
answer: it is accepted for compatibility with the panel and ignored.

Values are per-48 on nominal minutes, the same unit the Matchups Defense
Sheet reports, so "opponent points allowed" is the same number on both
surfaces.  Each column carries a `_RANK` computed over all thirty published
rows -- ascending, so rank 1 allows the fewest, and tied teams share a rank --
and, except for `Playtypes` and `Assists`, a `_vs_avg_pct` of
`(value / league average - 1) * 100`.  `Playtypes` and `Assists` carry their
values as a ratio to the league average instead, because the panel's charts
are centred on `1.0`.

`Playtype Points` returns points allowed per 48 for every play type, under
keys such as `Spotup`, `Spotup_RANK`, and `Spotup_vs_avg_pct`. It reads the
same Season `Spotup_PTS` league column as the Matchup Defense Sheet. This is
an additive category: `Playtypes` continues to return its existing PPP
league index and rank, not points volume. A zero league mean yields a null
percentage difference; missing publications retain the existing 404 behavior.

`Traditional` derives `OPP_STL+BLK`, `OPP_FG_PCT`, and `OPP_FG3_PCT` from the
published counts; `Assists` derives `AssistPoints` as
`2 x TwoPtAssists + 3 x ThreePtAssists`; `Shooting Type` returns one object
per shot type with a derived `PTS` of `2 x FG2M + 3 x FG3M` and additive
`FGA`, `FGA_RANK`, `FGA_vs_avg_pct` fields. `FGA` is `FG2A + FG3A` per 48;
its rank and comparison are computed from the combined attempt totals for all
thirty teams, never averaged from component ranks. A zero league mean produces
a null percentage difference. Existing component fields remain unchanged.

`Traditional` also serves the opponent rebound split -- `OPP_OREB`,
`OPP_OREB_RANK`, `OPP_OREB_vs_avg_pct`, `OPP_DREB`, `OPP_DREB_RANK`, and
`OPP_DREB_vs_avg_pct` -- with the same ascending ranks, competition ties, and
league-average formula as every other column.  The values are player-credited
per-48 counts, and `OPP_OREB + OPP_DREB` always equals `OPP_REB` exactly.
The six properties are additive: the route, query parameters, optional
authentication, current-season selection, error contract, and every existing
response field are unchanged.  A publication whose format predates the split
omits all six rather than reporting zero, and the panel renders them as `N/A`;
a fabricated zero would be indistinguishable from a defense that allowed none.

`Traditional` also serves Defensive Rating -- `DRTG`, `DRTG_RANK`, and
`DRTG_vs_avg_pct` (crf04/statsplus#433). `DRTG` is NBA.com's own team
`DEF_RATING` for the Season (`LeagueDashTeamStats`, `MeasureType=Advanced`,
crf04/statsplus#447), read from the `defensive_rating_season` publication in
the same generation as the traditional one, so it is points allowed per 100
possessions as NBA.com shows it (for example `112.4`, not a fraction). Its
rank and comparison use the same ascending ranks and league-average formula,
so rank 30 is the highest DRTG. When that season has no `defensive_rating_season`
publication the three fields are omitted, and the panel renders `N/A`; the
rest of the category is unaffected. Possessions in a
`traditional_opponent.v3` publication are no longer read.
Team Filters and the Matchups Defense Sheet keep their existing projection
catalogs and do not expose the split.

A rate a team has no denominator for -- a play
type it faced zero possessions of -- is absent the same way, for that team
only: it is neither ranked as the stingiest defense nor counted in the league
average the other teams are measured against.

An unknown `category` is `400 invalid_input`.  A season with no published
generation -- including every request against the read-only demo database,
which carries no publication tables -- serves nothing, which the route
reports as `404 resource_not_found`.  A stale publication still serves its
last-good values.

### Get Defense Ranks

```http
GET /api/teams/defense-ranks
```

Every team's Season row of the Matchups Defense Sheet for one base
(crf04/statsplus#473): the league view the CourtAI MCP reads to answer "who
allows the most X".  Authentication is optional.

Query parameters:

- `base`: `play_types`, `shot_zones`, `shot_types`, `assist_locations`,
  `traditional`, or `rebound_types`.  Required.
- `metric`: optional.  A row's `metric` (every slice's row of it, such as
  `FGM`) or its full `row` reference (that one row).
- `season`: optional Evidence season, selected and refused exactly as on
  `GET /api/teams/stats`.  The body has no `season_context`: `season` names
  the season the base was served from, which is the previous one while the
  base trails.

```json
{
  "season": "2026-27",
  "base": "shot_zones",
  "window": "season",
  "status": "ok",
  "reason": null,
  "as_of": "2026-11-08",
  "provenance": {"generation": [{"stream_key": "exact_shot_zones_opponent_season", "...": "..."}], "sources": {}},
  "rows": [
    {
      "row": "sheet:shot_zones:Restricted Area:FGM",
      "slice": "Restricted Area",
      "metric": "FGM",
      "label": "Restricted Area FGM",
      "unit": "per48",
      "league_average": 14.2,
      "teams": [{"tricode": "ATL", "value": 18.7, "rank": 30, "vs_league": 0.3169}]
    }
  ]
}
```

Each row is the Defense Sheet row of the same reference in
`GET /api/games/matchup`, built from the same Season publication: `row` is
the `sheet:<base>:<row key>` a game-log Team Filter accepts (Rebound Types
rows are not Team Filters), `label` is the Sheet's label, `value` is its
`allowed_per_48`, `rank` its rank (1-30, 30 allows the most, ties share the
lower rank), and `vs_league` its `percent_vs_league_average` as a fraction.
Every row is per 48, so `unit` is `per48`.  `slice` is null for rows with no
slice part: Traditional, Assist Locations and Rebound Types.  Rows keep the
Sheet's order, and `teams` lists the league most-allowed first.  The Sheet
omits the threes inside 10 ft, and so does this route.  `as_of` is the
Eastern date (`YYYY-MM-DD`) the publication covers through, null when
unavailable.  `provenance` is the Matchup's `provenance` block for the one
Season stream read: its `generation` entry (the stream's publication,
`coverage_cutoff`, freshness and reason, `unavailable` when it could not
serve) and empty `sources`.

An unknown or missing `base`, or a `metric` that names no row of the base,
is `400 invalid_input` naming the parameter.  A base whose Season league is
unpublished, unproven or partial is `200` with `status: "unavailable"`, a
`reason` (such as `missing` or `league_incomplete`), and no rows, never a
partial league.

## Data Management Endpoints

These endpoints require an authenticated Firebase token with an admin claim.
They can call external NBA/PBP APIs or replace local tables.  All mutating
refreshes are durable jobs: the route returns `202 Accepted` immediately with
`job_id` and the queued job state, and the refresh runs in the background.  A
second request for an already active operation (queued or running) returns
`409 Conflict` with code `duplicate_active_operation`.

Queue execution is at-least-once.  A crashed worker or expired lease can
cause the registered handler to run again; `attempt_count` identifies each
claim.  Before replacing any live table, the handler renews that claim as a
fencing check inside the same database transaction as the table swap.  A
stale attempt is rejected and cannot overwrite the newer attempt, although
provider calls already in flight when a lease expires are not cancellable by
this mechanism.  A job is claimed at most three times: when the third attempt's
lease also expires, the next claim marks the job `failed` with the
`failure_summary` "The data refresh stopped responding 3 times and was not
retried.", and a new request for that operation is accepted.

The deployment-owned `scripts/nightly_refresh.py --hosted-only` command is not
an HTTP endpoint. It runs two independent steps, retrying each failed step once,
and makes zero NBA Stats calls. It ingests the one season active in
`active_seasons` (an optional `--season` overrides it). With no active season it
prints `{"status": "no_active_season"}` and exits 0 without running either step;
with several it prints `{"status": "ambiguous_active_season", "seasons": [...]}`
and exits 1. The metadata step refreshes the remaining legacy
player metadata through the activation-aware `update_all_data` path after
preflighting the four replacement streams (`player_per36`,
`exact_shot_zones_opponent_season`, `exact_shot_zones`, and
`assist_locations_season`). A disabled, missing, or unreadable stream fails that
step closed before any provider is collected, so only the offline
`player_information` list is published and `stats_tables` records only that
publication. NBA-owned surfaces remain the residential collector's
responsibility. The player-log step uses the PBP-based
incremental ingestion: it discovers governed completed `Regular Season` and
`Playoffs` games and requests one PBP per-game player observation per missing
game, plus a bounded recent-game reconciliation window
(`PLAYER_GAME_LOG_RECONCILIATION_DAYS`, default three days) that atomically
replaces a game's rows when upstream stat corrections change its checksum.
Each game must cover both exact teams with at least
`PLAYER_GAME_LOG_MIN_ACTIVE_PLAYERS_PER_TEAM_GAME` positive-minute players;
every target game is fetched, normalized, and validated before anything is
written, and a single transaction then replaces the staged games' rows and
advances season publication. An unchanged game is idempotently skipped. A
malformed, incomplete, identity-removing (including any unjoined athlete or
contradictory team), or provider-failed game fails the whole refresh, so
prior fact rows and the last complete publication are preserved exactly.
The season publication and the configured current season's
`player_game_logs` stats freshness advance only inside that same final
transaction, so a failed or incomplete refresh never stamps a partial union
fresh or leaks a staged correction; historical
backfills retain independent season freshness and never replace or gate the
current observation. Every result requires a present, fresh, nonempty Event
Catalog whose freshness count agrees with its actual season rows; a nonempty
result also requires a present, fresh, nonempty Athlete Catalog.
The season sidecar carries an explicit `complete`/`in_progress`
`publication_status`; legacy NBA-derived publications remain `in_progress`
until real PBP backfill verifies them, and a season serves database-first
game-log reads only when its publication is complete and valid.
`update_database` does not
publish the season-owned Athlete Catalog or its freshness, so Nightly's named
Athlete Catalog step is required. Schedule precedes that step, so an Athlete
Catalog failure skips player logs without suppressing the required schedule
refresh, and the prior player-log publication remains valid.
Failed, wholly unjoinable, malformed, or eligible-identity-removing cumulative
data preserves the last valid publication; individual well-formed unjoined
athlete, game, or team rows are excluded and counted without exposing their
identities. Rows governed as Play-In or another phase outside the explicit
`Regular Season`/`Playoffs` set are excluded under
`unsupported_phase_count`. Stable exclusions and source growth containing only
those governed unsupported phases may republish and advance freshness; they do
not represent an athlete, game, or team identity-join failure, including when
a previously observed unjoined identity remains stable. Governed event phase
is classified before athlete identity, so an unknown athlete on an exact
unsupported event remains an unsupported-phase exclusion.
Every completed, non-postponed governed `Regular Season` or `Playoffs` game
through the source observation time must have logs from its exact phase for
both exact teams and at least the configured
`PLAYER_GAME_LOG_MIN_ACTIVE_PLAYERS_PER_TEAM_GAME` distinct positive-minute
players per team (default `5`). This rejects a truncated first publication
without estimating a season total and does not require future games or DNPs.
The season sidecar stores canonical, bounded raw source-row, and
identity-relevant source-row counts. The identity count excludes only governed
unsupported phases, making prior and current denominators comparable. Stable
partial exclusions can therefore republish idempotently; source growth hidden
by an unjoined athlete, game, or team fails as incomplete canonical identity
evidence instead of republishing an unchanged cumulative snapshot as fresh,
and publication recovers when those exact governed identities arrive.
SQLAlchemy failures from prerequisite freshness/identity reads or publication
are re-raised and emit one bounded rejection aggregate with already-observed
coverage counts; publication failures first roll back.
Canonical athlete identity comes only from the fresh Athlete Catalog. A player
missing from that owner is excluded and counted; the incomplete replacement
fails while the prior publication remains readable until the catalog owner
recovers. Every publication compares the complete prior and candidate
player/game identity sets. Removed stored keys are accepted only when all of
their games were removed from the fresh Event Catalog or made ineligible by
phase/postponement; an eligible-game removal fails even if additions create net
growth. Recovery telemetry exposes the actual bounded admitted removed-key
count rather than the net row-count change.
An empty phase result requires a present schedule with no completed event in
that exact phase, so empty Playoffs is valid before the postseason but not after
a completed playoff game. Completed preseason, exhibition, All-Star, or other
unsupported-phase games do not count, and a postponed event with a terminal-
looking status is not completed evidence. Phase matching normalizes fallback
season-type case and separators when no canonical game-ID phase is available;
fallback stored/display classification spelling remains unchanged when no
closed game-ID prefix applies, while a known NBA game-ID prefix remains
authoritative. In particular, prefix `005` is
governed as Play-In and remains visibly unusual on Slate even if stored with a
misleading `Regular Season` provider label; it is never stored as a durable
player log. Empty union results cannot replace
nonempty facts. Configured-current-season reads also require the
named `stats_refreshes.player_game_logs` observation to exist and be no older
than `PLAYER_GAME_LOG_MAX_AGE_HOURS` (30 by default). Historical reads remain
governed only by their season sidecar and are not hidden by missing, stale, or
newer current-season observations.
These stored facts back future matchup rail and selection reads; this slice
adds no public matchup route and does not change `GET /api/games/game_logs`.

### Canonical Game Ledger rehearsal (#86)

The #86 ledger is an inactive scheduled/materialization seam, not an HTTP
surface. `LedgerBackfillService` reads only final, non-postponed Regular
Season Event Catalog games through an explicit cutoff and fetches PBP
`/get-game-stats` observations newest first with bounded concurrency. Missing
games are fetched before daily rechecks (through day seven); weekly rechecks
continue through day 30; older games require an explicit historical repair.
The service stores resumable cursor/completed/failed progress and reports an
incomplete season as unavailable rather than exposing a partial publication.

Each accepted observation is one atomic Canonical Game Ledger unit: one game
identity, two team fact sets, and exactly the FullGame players named by the
governed participant evidence, including zero-minute participants.
Repeated normalized checksums are idempotent. A correction with the same
canonical game identity replaces the complete game and all dependent facts in
one transaction. Invalid counts, missing active participants, contradictory
phase/team identity, or unresolved athletes fail closed and retain the prior
valid game.

Traditional opponent, assist-location, rebound-type, and player per-36 facts are
derived from ledger count primitives. Traded players aggregate counts by canonical
identity while retaining team-at-game evidence; provider percentages are never
summed. Season and exact Regular Season L15 team windows require League
Complete evidence for all 30 teams, normalize team count totals to per-48 from
the nominal game-length denominator, use population sigma and deterministic
competition ranks, and stay unavailable before the L15 15-game floor. These
streams persist complete derived payloads and inactive candidate publications
with normalized provenance; they do not activate a public Matchups reader or
change frontend behavior. Corrections atomically enqueue affected slices.
PBP-versus-legacy symmetric identity and semantic differences are retained as
adjudication evidence, and zero or unequal comparison sets cannot claim exact
parity.
PBP retrievals are accepted into immutable collection observations before a
ledger replacement; inactive publication provenance must resolve exactly to
those accepted rows. Each row is bound to the canonical-ledger manifest it was
accepted under, one of the same season with a cutoff no later than the
candidate's. The candidate is bound to the manifest whose cutoff is its own,
and every game's stored identity must agree with that manifest's Event
Catalog. Collection stops at each manifest's `collect_before`; later
composition of evidence accepted before its deadline remains allowed for
repair and rehearsal. Player game logs Season, traditional opponent Season and
L15, assist locations Season and L15, rebound types Season and L15, the player
assist-location and rebound-type Diets, and player per-36 each have independent
candidate payloads. A missing assist primitive cannot suppress the other
streams. Difference-free traditional/assist/per-36 parity artifacts become
`exact` automatically. Every difference artifact remains
`pending_adjudication` until an audited operator decision and prevents
activation while pending. Hard blockers may be audited as rejected but can
never be approved.
An invalid staged PBP response creates no accepted observation, ledger row, or
composition job. Successful initial games and corrections atomically enqueue
every governed slice at the active manifest cutoff. Traditional-opponent,
assist-location, and per-36 activation require an exact or operator-approved
parity artifact;
approval or rejection records actor, reason, time, and an audit event.
Parity-gated activation identifies the exact artifact, season, cutoff, and
candidate publication. The JSON body uses `artifact_id`,
`candidate_publication_id`, `season`, `cutoff`, and `reason`; the artifact's
bound publication ID and payload checksum must match that candidate. A
rejected artifact always blocks, including when its
raw comparison was exact; another season or cutoff is never reused. Unrelated
ledger streams do not require parity adjudication.

### Database-first Matchups activation (#87)

The first activation is additive. `POST
/api/admin/collection/streams/<stream_key>/activate` records an operator
reason and enables only that stream; `POST
/api/admin/collection/streams/<stream_key>/rollback` advances the same fenced
pointer to its immediately prior Publication. A stale composition or legacy
writer cannot overwrite a newer pointer. Activation evidence is retained in
the `publication_activations` table and never contains raw observations.

The authenticated Matchup and Matchup Selection routes read the durable
Regular Season catalog, Player Pool, game-log, Diet, injury, and team-window
seams. Activated statistical streams decode their immutable PublicationVersion
payloads independently for player game logs, per-36, each Player Diet Base,
and each Season/L15 team-window surface; an inactive stream alone permits its
legacy fallback. These reads make zero request-time NBA Stats, PBP, or DFS
calls. Injury
Reports retain their existing live/snapshot contract; statistical activation
does not change injury behavior. Existing fields remain
backward compatible. Additive `provenance` stream entries identify the exact
Publication ID, UTC Coverage Cutoff, age, source, and `fresh`/`stale` state for
player and diet streams. Team-window entries expose the selected stored
source's truthful availability, freshness, and retrieval metadata in the public
Matchups response; inactive streams explicitly report `legacy_database`
fallback with null publication, cutoff, age, and retrieval fields. Active or
stale publications report their exact Publication ID, authority, cutoff, age,
and stored creation timestamp. Consumers comparing legacy and ledger facts
should ignore this additive provenance envelope rather than treating
source-specific metadata as a semantic fact. Additive
`coverage.mixed_cutoff` and `coverage.mixed_freshness` flags remain independent
when one contributor is older or unavailable. A stale active Publication is
served as the last good fact with its real age; a failed partial attempt never
replaces it. Synergy L15 is always `unavailable/provider_window_unsupported`
and Playoff/Play-In requests are outside this first Regular Season activation.

The isolated `scripts/database_first_rehearsal.py` command requires a concrete
non-production environment, raw-facts collection/composition command,
completed-season Synergy candidate/facts command, and exactly seven ordered
dates; it derives parity from isolated publications and writes a validation
report without changing production pointers. Operator evidence requires an
explicit separate production snapshot database. `scripts/database_first_drills.py`
records deterministic outage, duplicate delivery, Outbox replay, expired
credential, provider failure, alert recovery, and restore/replay checks using
temporary control-plane state; SQLite restore is explicitly a local unit
adapter. Every URL-backed drill first opens a read-only target preflight and
requires an out-of-band `statsplus_disposable_control` marker nonce; the
`isolated` flag is not isolation evidence. A production gate additionally
requires a dedicated Postgres schema, expected IDs/checksums, direct restored
database verification, and explicit replay/repair evidence. The
PBP repair expectation names only its known preconditions (`season`,
`manifest_id`, `game_id`, and the expected ledger `checksum`). The drill
captures restored observation and composition-job identities before invoking
the repair, then reports only newly created IDs after binding the accepted PBP
ledger observation and every invalidated derived stream to that manifest's
cutoff. The observation must independently satisfy the runtime acceptance
contract for environment, canonical scope, authorized schema version, and
collection deadline; a pre-existing or merely inserted row cannot satisfy the
drill. The
marker is provisioned out-of-band (for example, a row in
`statsplus_disposable_control(marker_nonce, purpose, schema_name)` with
`purpose = 'database_first_drill'`) and the preflight rejects any existing
domain rows before migration. The
`scripts/benchmark_matchups.py` command requires a production-like fixture,
game identity, and an explicitly disposable database. It loads and validates
the fixture, invokes the complete legacy and activated MatchupService paths,
retains measured p95 latency and bounded indexed publication/ledger query
plans, and fails without plan evidence, instrumented zero provider calls, a
sub-second p95, and a
database-first p95 no greater than 110% of baseline. These artifacts claim no
formal recovery SLA.
Internal season rates default to Regular Season only unless a caller explicitly
requests Playoffs or all phases. Last-ten minutes and H2H rows include both
stored phases in deterministic chronology. The batch query seam returns
Regular Season rates and oldest-to-newest combined-phase last tens for multiple
canonical player IDs with one player-log rows query.

The internal `PlayerDietService` is not an HTTP endpoint. Its
`refresh(season)` operation joins only through the fresh Season Athlete
Catalog and publishes raw shares plus raw volumes for `play_types`,
`shot_zones`, `shot_types`, and `assist_locations`; the `rebound_types` Base is
ledger-composed and never collected by it. Its bulk read,
`get_for_players(season, player_ids)`, returns stored facts without display
thresholds, together with the latest per-Base `available | unavailable |
missing` observations and timezone-aware retrieval times. Player Diets are
Season-only: they have no Last-15 values and no traditional Base. Degraded
Bases remain explicit and never synthesize zero facts; request-time reads call
no provider. Invalid provider domains or duplicate fact identities are
`unavailable/provider_invalid_response` for only the affected Base. Because
shot zones carry no `GP`, a valid zone response becomes
`unavailable/missing_games_played_evidence` when the shot-type Base supplying
that evidence is unavailable.

The `../api/data/jobs/<job_id>` endpoint returns the current durable state of
one job, including `status` (`queued`, `running`, `succeeded`, `failed`),
`progress`, timestamps, and a sanitized `failure_summary` (provider or
exception text is never written there). It also includes the captured
`request_id`, `attempt_count`, and latest `heartbeat_at`; lease owner and
expiry remain internal queue metadata.

```http
POST /api/data/update_database
PUT /api/data/player_PBP
PUT /api/data/opponent_PBP
POST /api/data/fetch_players_with_teams
GET /api/data/jobs/<job_id>
GET /api/data/fetch_playtypes
GET /api/data/telemetry
```

`GET /api/data/telemetry` returns bounded, sanitized provider, board, and
application telemetry counters on the documented seams, with the most recent
50 provider events, internal board-collection events, published board request
events, `recent_player_pool_events`, and `recent_injury_events`. Player Pool entries contain only the
per-request `unknown_stat_label_count`, `unjoined_athlete_count`,
`unjoined_event_count`, and `team_mismatch_count`; the
corresponding `player_pool_events_total` and `player_pool_buffered_events`
metrics describe their total and bounded buffer. Board aggregates are kept in separate bounded scalar
collections and do not increment provider event or provider-failure
counters. Provider failures are counted at the provider seams and
application failures by the central error handler; neither list ever carries
credentials, URLs, bodies, or exception text.

The same endpoint includes `recent_player_game_log_events` plus
`player_game_log_events_total` and `player_game_log_buffered_events`. Each
entry contains only source/published row counts, the three unjoined-row counts,
unsupported-phase row count, plus malformed-row, rejected-publication,
exact-duplicate-row, and governed
shrink-recovery row counts;
player, game, team, and provider identities are never telemetry dimensions.

The injury event stream and its `injury_events_total` /
`injury_buffered_events` metrics contain only `unmatched_entry_count`,
`unresolved_team_entry_count`, and `board_conflict_count`. The injury provider invocation itself remains in the
ordinary provider event stream as provider `nba_injury_report`, operation
`get_injuries`; raw report rows, names, IDs, URLs, statuses, and reasons never
enter telemetry.

`recent_board_request_events` describes the published `GET /api/dfs/board`
route: exactly one entry per authenticated request, whatever it ended in.
`outcome` and `status_code` are one closed pair — `served`/`200`,
`not_modified`/`304`, `invalid`/`400`, `too_large`/`400`, `disabled`/`404`,
`error`/`500`, `unavailable`/`503` — and they are taken from the status the
caller actually received, so a board that was assembled but failed to render is
an `error`/`500` rather than the `served` it intended. A request refused at the
market ceiling reports the counts and provider facts its read had already
observed, matching the `observed_market_count` in its own 400 body. An
unauthenticated request records nothing,
because telemetry begins where the caller's identity does. Every label is a
closed vocabulary and every other field is a count: provider names may appear
as configured registry names, but no provider-source, athlete, event, market,
or selection ID and no upstream text can become a label. Example shape:

```json
{
  "provider_events_total": 1,
  "board_events_total": 0,
  "board_request_events_total": 1,
  "board_request_buffered_events": 1,
  "board_buffered_events": 0,
  "board_buffered_capacity": 5000,
  "provider_failures": { "nba_stats": { "timeout": 1 } },
  "application_failures": { "internal_error": 2 },
  "cache": { "nba_stats": { "hit": 3, "miss": 1 } },
  "buffered_events": 5,
  "buffered_capacity": 5000,
  "recent_provider_events": [
    {
      "provider": "nba_stats",
      "operation": "player_game_logs",
      "outcome": "malformed",
      "started_at": "2025-03-04T05:00:00+00:00",
      "duration_ms": 4.2,
      "retry_count": 2,
      "cache_status": "miss",
      "request_id": "a1b2…",
      "status_code": 200
    }
  ],
  "recent_board_events": [
    {
      "started_at": "2026-08-09T20:00:00+00:00",
      "duration_ms": 12.4,
      "request_id": "a1b2…",
      "outcome_complete": 2,
      "outcome_partial": 1,
      "outcome_failed": 0,
      "failure_timeout": 0,
      "failure_deadline_exceeded": 0,
      "failure_rate_limited": 0,
      "failure_access_denied": 0,
      "failure_upstream_error": 0,
      "failure_malformed_response": 0,
      "fetched_count": 20,
      "eligible_count": 12,
      "normalized_count": 12,
      "skipped_count": 8
    }
  ],
  "recent_board_request_events": [
    {
      "started_at": "2026-08-09T20:00:30+00:00",
      "duration_ms": 12.5,
      "request_id": "a1b2…",
      "outcome": "served",
      "status_code": 200,
      "comparison_availability": "available",
      "provider_status_counts": { "complete": 2 },
      "failure_reason_counts": {},
      "freshness_counts": { "fresh": 2 },
      "cache_counts": { "hit": 1, "miss": 1 },
      "group_count": 1,
      "market_count": 2,
      "unresolved_count": 0,
      "disabled_provider_count": 1
    }
  ]
}
```

## Canonical athlete catalog operations

The canonical athlete catalog is an application-owned, persisted read model,
not an HTTP board or Event Catalog route. Operators refresh it with explicit
seasons using:

```bash
python scripts/refresh_athlete_catalog.py \
  --database-url sqlite:////tmp/statsplus.sqlite3 \
  --season 2024-25
```

The command uses the instrumented NBA Stats `player_roster` seam, requires a
writable database, and has no wall-clock season default or background timer.
`AthleteCatalogService.get_catalog(season, active_only=...)` and
`get_freshness(season)` read the persisted catalog and independent success /
failure timestamps. `ATHLETE_CATALOG_FRESHNESS_DAYS` controls the default
seven-day freshness window. Nightly Refresh invokes the same service with its
explicit current season after Event Catalog and before player-game-log
publication; player logs also gate canonicalization on the resulting freshness
fact.

Provider athlete mappings are an internal, persisted read-side seam rather
than new HTTP mutation routes. `AthleteResolver` accepts typed provider
evidence plus an explicit season and only auto-qualifies one official-name
match among active season rows with non-conflicting team evidence: an exact
normalized match, or, when there is none, the one player on the athlete's team
(or the event's two teams) whose name agrees once a generational suffix is set
aside and a listed nickname is folded. Use the offline operator CLI for list/dry-run/history and audited
approve, override, reject, and clear actions:

```bash
python scripts/athlete_mappings.py dry-run \
  --database-url sqlite:////tmp/statsplus.sqlite3 \
  --provider prizepicks --provider-athlete-id pp-123 \
  --season 2024-25 --name "Nikola Jokic"
python scripts/athlete_mappings.py history \
  --database-url sqlite:////tmp/statsplus.sqlite3 \
  --provider prizepicks --provider-athlete-id pp-123
```

Manual commands require an operator identity and reason. Active rejections
suppress automatic mapping until cleared. The CLI never contacts an upstream
provider and rejects the bundled demo database.

Example start response (`202 Accepted`):

```json
{
  "job_id": "9f8c…",
  "operation": "update_database",
  "status": "queued",
  "progress": 0.0,
  "progress_note": null,
  "created_at": "2025-01-15T12:00:00+00:00",
  "started_at": null,
  "finished_at": null,
  "failure_summary": null,
  "request_id": "a1b2…",
  "attempt_count": 0,
  "heartbeat_at": null
}
```

`GET /api/data/fetch_playtypes` is unchanged: it still returns the defensively
shaped play-type table directly with `200 OK`.

Use the bundled database for read-only demo exploration before running refresh endpoints.

## DFS Board

```http
GET /api/dfs/board
Authorization: Bearer <firebase-id-token>
```

One authenticated endpoint exposes the central factual DFS Board. There are no
provider-specific public routes: Dabble, PrizePicks, Underdog, Kalshi,
Polymarket, and Novig are reached only through this board.

### Availability

The board is published only when the deployment sets both `DFS_BOARD_ENABLED=true`
and a non-empty `DFS_ENABLED_PROVIDERS`. Both default to off in every
environment, so development and tests opt in explicitly. An unpublished board
answers an authenticated request with `404 dfs_board_disabled` and calls no
provider. Startup fails if the flag is set without a provider registry.

Publication is decided immediately after authentication and before the query
string is read, so *every* authenticated request to an unpublished board is
`404 dfs_board_disabled` — including one carrying an unknown, malformed, or
empty filter, which would otherwise be `400`. No parser, provider, database, or
cache is reached. Authentication still comes first: without credentials the
answer is `401`, published or not.

### Filters

Every filter names an exact identity the board itself established. There is no
fuzzy or partial name filter. Values may repeat (`providers=dabble&providers=underdog`)
or be comma-separated (`providers=dabble,underdog`), and at most 100 values are
accepted per filter. Surrounding whitespace is trimmed, and naming one identity
twice (`providers=dabble,dabble`) is accepted and collapsed to one.

| Parameter | Type | Meaning |
| --- | --- | --- |
| `season` | canonical NBA season (`2025-26`) | Season to read; defaults to the current season. |
| `providers` | `dabble`, `prizepicks`, `underdog`, `kalshi`, `polymarket`, `novig` | Restrict retrieval; an excluded provider is never called. |
| `canonical_athlete_ids` | integer NBA player IDs | Restrict to these Canonical Athletes. |
| `canonical_event_ids` | NBA game IDs | Restrict to these Canonical Events. |
| `canonical_statistic_ids` | Statistic Catalog IDs | Restrict to these Canonical Statistics. |
| `market_statuses` | `available`, `suspended` | Restrict to these Market Statuses. |

Any other query parameter, an unsupported vocabulary value, an unparsable
identity, or a non-canonical season returns `400 invalid_input` in the shared
error shape. A misspelled filter is refused rather than ignored.

A supplied filter is never widened back to "no filter". An empty value or an
empty member of a comma-separated list is `400 invalid_input` too — `providers=`,
`providers=,`, `providers=dabble,`, `market_statuses=`, a blank canonical ID, and
`season=` are all refused, and none of them calls a provider or reads a
database. Omit the parameter entirely to accept the unfiltered board or the
default season.

### Response semantics

A `200` body states contract version `1`. Every exact decimal — thresholds,
spreads, modifiers, prices, ages — is a JSON **string** in the scale the
provider published, never a JSON number. Every timestamp is timezone-aware UTC.
Collections are deterministically ordered, so equivalent observations produce
identical JSON and identical entity tags.

The body carries `comparison_availability` with each canonical catalog's
identity, last success, age, and configured maximum age; `comparison_groups`
with exact minimum, maximum, Threshold Spread, counts, freshness, and sorted
market references; `unresolved_markets` with the closed exclusion vocabulary
that explains each; `markets` with the complete retained normalized evidence and
provenance for every observation; `provider_reports` with each provider's
status, stable failure reason, coverage counts and completion evidence, age,
freshness, and cache state; and `disabled_providers`.

Version 1 reports facts only. It produces no probability, expected value,
recommendation, average, preferred market, or entry payout.

### Statuses

| Status | When |
| --- | --- |
| `200` | At least one provider produced a *readable* snapshot — complete, partial, permitted-stale, or empty-complete. An empty complete snapshot is a valid empty board, not an outage. |
| `304` | The caller's `If-None-Match` already holds an equivalent board. |
| `400 invalid_input` | A filter cannot be parsed or is outside a supported vocabulary. |
| `400 board_too_large` | The post-filter board exceeds `DFS_COMPARISON_MAX_MARKETS` *and* at least one provider was readable. Nothing is truncated; `details` states `observed_market_count`, `market_limit`, and `supported_filters`. |
| `401` | Missing or invalid Firebase credentials. |
| `404 dfs_board_disabled` | The deployment does not publish the board. |
| `503 provider_unavailable` | No provider produced a readable snapshot, whatever the read's size. `details` states the sanitized Provider Outcomes and the disabled providers. |

A snapshot is *readable* only while the board can still compare it. A retrieval
that succeeded but is older than that provider's `DFS_<PROVIDER>_CACHE_STALE_IF_ERROR_SECONDS`
ceiling, or timestamped ahead of the board's own clock, resolves no market at
all — every market it carried is `stale_snapshot` or `future_snapshot` — so a
board carrying only those answers `503` rather than a `200` stating nothing. The
maximum age is inclusive: a snapshot exactly at the ceiling is still readable.

Readability is decided before size. A read no provider could be read from is
`503` however many markets it observed, because narrowing filters cannot make an
outage readable; `board_too_large` is only ever returned for a read at least one
provider *was* readable on.
Each sanitized Provider Outcome in the `503` body therefore also states its
`freshness` (`fresh`, `stale`, or `null`) and `future_observation`, so a caller
can tell a failed retrieval from an unreadable one.

### Caching

Responses carry a weak `ETag`. It identifies the board's stated facts: the
instant of observation and the ages derived from it are deliberately excluded,
so an unchanged board revalidates as `304` rather than resending a board that
differs only in how long ago it was read. Send the tag back verbatim in
`If-None-Match`.

An authenticated board is never shared. *Every* response from this route —
`200`, `304`, `400`, `401`, `404`, `503`, and a centrally handled `500` alike —
carries `Cache-Control: private, no-cache, max-age=0, must-revalidate`,
`Vary: Authorization`, `X-Content-Type-Options: nosniff`, and `X-Request-ID`, so
no failure for one caller can be served from a shared cache to another. `Vary`
is added rather than replaced, so a `Vary: Origin` from CORS survives beside it.

`ETag` is the exception: it identifies one board, so it appears on `200` and
`304` only and never on a failure.

### Executable response fixtures

The complete-success, mixed partial/stale, empty, oversized, unauthenticated,
disabled, total-failure, unreadable-snapshot, and unreadable-oversized responses
are recorded verbatim in
`tests/fixtures/dfs_board/` and asserted byte-for-byte by
`tests/test_dfs_routes.py`, so these examples cannot drift from behavior:

| Response | Fixture |
| --- | --- |
| Complete success | `tests/fixtures/dfs_board/complete.json` |
| Mixed partial/stale | `tests/fixtures/dfs_board/mixed_partial_stale.json` |
| Empty complete | `tests/fixtures/dfs_board/empty.json` |
| Oversized | `tests/fixtures/dfs_board/oversized.json` |
| Unauthenticated | `tests/fixtures/dfs_board/unauthenticated.json` |
| Disabled | `tests/fixtures/dfs_board/disabled.json` |
| Total failure | `tests/fixtures/dfs_board/total_failure.json` |
| Unreadable snapshot | `tests/fixtures/dfs_board/unusable_snapshot.json` |
| Unreadable and over the ceiling | `tests/fixtures/dfs_board/unreadable_oversized.json` |

Rerecord them with `RECORD_BOARD_FIXTURES=1 pytest tests/test_dfs_routes.py`
after an intended contract change, and review the diff.

### Operating the board

- **Configuration.** `DFS_BOARD_ENABLED`, `DFS_ENABLED_PROVIDERS`,
  `DFS_BOARD_DEADLINE_SECONDS`, `DFS_PROVIDER_CONNECT_TIMEOUT_SECONDS`,
  `DFS_PROVIDER_READ_TIMEOUT_SECONDS`, `DFS_COMPARISON_MAX_MARKETS`, and the
  `DFS_CACHE_*` windows. See `.env.example` for safe disabled defaults.
  `DFS_ENABLED_PROVIDERS` and the `providers` query filter accept exactly the
  names `app.providers.registry` admits; the disabled-provider list a board
  reports is the registered set minus the enabled one. See
  [ARCHITECTURE.md](ARCHITECTURE.md) for the registry and its admission rules.
- **Catalog refresh.** Comparisons need fresh Athlete and Event Catalogs.
  Deployment-owned scheduling runs `scripts/refresh_athlete_catalog.py` and
  `scripts/refresh_event_catalog.py` daily with explicit seasons; API workers
  run no scheduler. A missing or over-age catalog makes
  `comparison_availability.available` false and keeps normalized markets
  visible — it never turns a board into an outage. Windows are
  `ATHLETE_CATALOG_FRESHNESS_DAYS` (7) and `EVENT_CATALOG_MAX_AGE_HOURS` (72).
- **Redis degradation.** The snapshot cache fails open. With `ENABLE_CACHE=false`
  or an unreachable Redis, providers are retrieved directly and each provider
  report states its `cache` status and any refresh failure reason. Cache
  availability is not board availability.
- **Mapping review.** Ambiguous or conflicting provider identities are governed
  offline with `scripts/athlete_mappings.py` and `scripts/event_mappings.py`
  (list, dry-run, approve, reject, override, clear, history). Manual decisions
  require an operator identity and reason. Version 1 has no mapping mutation
  HTTP API.
- **Scope.** NBA pregame Player Projection Markets only. Live, closed, settled,
  team, match, futures, entry-placement, and non-NBA offerings are out of scope.

## Collection control-plane endpoints

The control plane is additive and does not alter existing public readers.
Collector routes use a machine-secret exchange for a short-lived signed bearer
token; tokens are bound to the deployment environment, audience, operation,
collector owner, provider set, and explicit surface set. `poll`, `ingest`, and
`catalog_publish` are operation capabilities only; they never authorize an
unrelated provider or surface. Discovery, manifest reads, bootstrap status,
catalog publication, and observation ingestion all re-check the persisted
identity binding.
Operator mutations require Firebase administrator authentication.
An invalid machine secret or bearer token is `401 invalid_token`; malformed
token input such as a non-integer TTL is `400 invalid_input`; a valid token
without the required collector scope is `403 forbidden`. Durable collection
state conflicts (stale publication/lease fences, immutable cycles, duplicate
idempotency keys, or non-retryable jobs) are `409 operation_conflict`.

```http
POST /api/collector/token
POST /api/collector/status
POST /api/collector/rehearsal-evidence
POST /api/collector/rehearsal-manifest
GET /api/collector/discovery
GET /api/collector/bootstrap
GET /api/collector/bootstrap/<request_id>
GET /api/collector/bootstrap/<request_id>/status
POST /api/collector/catalog/<request_id>
GET /api/collector/manifest/<manifest_id>
POST /api/collector/observations
POST /api/collector/credential-deliveries/<delivery_id>/claim
POST /api/admin/collection/seasons/<season>
POST /api/admin/collection/seasons/<season>/cutover
POST /api/admin/collection/seasons/<season>/cutover/<cutover_id>/revert
POST /api/admin/collection/streams/<stream_key>/rollback
POST /api/admin/collection/streams/<stream_key>/activate
POST /api/admin/collection/compositions/<job_id>/retry
POST /api/admin/collection/cycles/start
POST /api/admin/collection/repair
GET /api/admin/collection/manifests/<manifest_id>/repair-group
POST /api/admin/collection/manifests/<manifest_id>/repair-group/promote
POST /api/admin/collection/cycles/<cycle_id>/finish
POST /api/admin/collection/cycles/<cycle_id>/not-applicable
POST /api/admin/collection/bootstrap
POST /api/admin/collection/collectors/<identity_id>/revoke
POST /api/admin/collection/collectors/<identity_id>/rotate
GET /api/admin/collection/credential-deliveries/<delivery_id>
GET /api/admin/collection/reconciliation
GET /api/admin/collection/diagnostics
POST /api/admin/collection/reconciliation/<item_id>/resolve
POST /api/admin/collection/publication-rebuilds
GET /api/admin/collection/publication-rebuilds/<family>/<rebuild_id>
POST /api/admin/collection/publication-rebuilds/<family>/rollback
```

`GET /api/admin/collection/reconciliation` lists open items with `item_id`,
`season`, `kind`, `reason`, and `status`; diagnostics' `reconciliation` rows
have the same shape. Only a `ledger_fallback_evidence` item adds `details`
(`game_id` and the comma-separated `missing_families`), and a
`ledger_box_score_difference` item adds `details` with `game_id`, `player_id`,
`player_name`, `stat`, `ledger_value` (the provider's count), `box_score_value`
(NBA's official box score), `applied` (`true` when the box score's value is the
published one; `false` for REB, OREB and DREB, whose provider count stays
published) and `last_seen`; other kinds keep their details private.

`POST /api/admin/collection/publication-rebuilds` starts one durable
publication-format rebuild. The body names the publication `family`, an
operator `reason`, and the exact `expected` active pair and fences being
approved (`{"season": {"publication_id", "fence"}, "l15": {...}}`); optional
`season` and `cutoff` are assertions against that pair and are never accepted
as replacement authority. The request never names a rendered format: the
deployed code owns the target, so an operator cannot ask for one this
deployment cannot produce or validate. The response is `202` with
`job_id`, `rebuild_id`, `state`, and `target_format`.

The `202` records the approved rebuild; it does not execute it. A worker pass
(`scripts/publication_rebuild.py`) drives the durable row through its phases
and is safe to re-run after a restart.

`GET /api/admin/collection/publication-rebuilds/<family>/<rebuild_id>` returns
the bounded status: one of `queued`, `composing`, `validating`, `promoting`,
`succeeded`, or `failed`, plus counts, expected/staged/promoted publication
IDs and checksums, the target format fingerprint, an actor fingerprint,
timestamps, and a safe `error_code`. It never returns game identifiers,
provider payloads, credentials, actors, or stack traces.

`POST /api/admin/collection/publication-rebuilds/<family>/rollback` moves every
window of the family back one generation atomically. A per-stream rollback of
a coupled family is refused, and a target this deployment can no longer read
is refused as `publication_format_unsupported`.

`POST /api/admin/collection/seasons/<season>/cutover` switches the published
season. Composition never moves a bound stream to a season other than the one
the active `player_game_logs` Publication names (or, while no season is
published, to a season other than its own): it stores the composition as a
held candidate and the composition job succeeds, as is a trailing family's
composition for the published season until its Readiness Rule holds (audit
reason `serving_season_not_ready` instead of `season_held`). Every hold writes
an audit event `publication.held` naming the stream, season, published season, held
`publication_id`, cutoff, and `composition_job_id`. Only the newest cutoff of a
season stays held; a delayed earlier-cutoff composition never displaces it.
The cutover moves `player_game_logs` and every other enabled stream with a held
candidate of `<season>` to its latest held candidate in one transaction. The
body is `{"reason", "dry_run", "expected_fences", "leave_behind"}`;
`expected_fences` (optional) maps stream keys to the fences a dry run reported.
`leave_behind` (optional list of stream keys) must equal the streams other than
`player_game_logs` whose candidates fail the checks below, or whose family's
Readiness Rule does not hold at the candidate's cutoff (reason
`serving_season_not_ready`; see [Trailing inputs](#trailing-inputs)); those
streams keep their pointer and the cutover moves the rest. A coupled family
(`traditional_opponent_season`, `traditional_opponent_l15`) is left behind
whole, its healthy members with reason `publication_family_coupled`. The dry
run reports them as `leave_behind` (`stream_key`, `reason`) without setting
`refusal`, and each `streams` row carries `action` (`move`, `leave_behind` or
`null`); the `season.cutover` audit event records `left_behind`. With
`"dry_run": true` it writes nothing and returns `200` with `season`,
`dry_run`, `refusal` (the code a real cutover would refuse with, or `null`),
`streams` (every enabled stream: `stream_key`, current `season`,
`publication_id`, `fence`, and the `candidate_publication_id` and
`candidate_cutoff` it would move to, or `null`), `team_completed_games` (per
team `team_id`, `tricode`, `completed_games` in the canonical ledger for
`<season>`), and an empty `moved`. Otherwise it returns `202` with `job_id`
(the cutover id) and the same fields, `moved` listing each moved
`stream_key`, `from_publication_id`, `from_previous_publication_id`,
`from_season`, `to_publication_id`, and new `fence`.

Every moved candidate must be complete and bound: a verified manifest and
Event Catalog identity, the same for every candidate as for the
`player_game_logs` one; a governed roster of all thirty teams; ledger lineage
of accepted observations that is exactly the governed game set of that
authority; and a payload its decoder accepts that covers exactly the governed
games (team windows: exactly each team's governed games; `player_game_logs`:
rows for both teams of every governed game). Refusals move nothing and
name their reason in `error.details.reason`. A candidate check below that fails for a
stream other than `player_game_logs` is a `leave_behind` reason instead of a
refusal:

| `details.reason` | HTTP | Meaning |
| --- | --- | --- |
| `cutover_player_game_logs_candidate_required` | 400 | No held `player_game_logs` candidate of the season. |
| `publication_governance_unavailable` | 400 | A candidate has no verifiable manifest and Event Catalog binding, or its governance cannot be resolved (including an authority that does not govern all thirty teams). |
| `cutover_authority_mismatch` | 400 | Never a refusal now: a candidate that rests on a different manifest or Event Catalog than the `player_game_logs` candidate is a `leave_behind` reason. |
| `cutover_leave_behind_mismatch` | 400 | `leave_behind` is not exactly the set of streams the checks leave behind. |
| `publication_game_set_mismatch` | 400 | A candidate's lineage or payload games differ from the governed games. |
| `ledger_provenance_not_accepted` / `ledger_provenance_manifest_mismatch` / `ledger_provenance_scope_mismatch` | 400 | A ledger candidate's evidence is no longer the accepted source. |
| `publication_checksum_mismatch` / `publication_candidate_invalid` | 400 | A candidate's bytes or decoded payload are not sound. |
| `invalid_season` / `reason_required` | 400 | Malformed request. |
| `stale_composition` | 409 | A moving pointer's fence no longer matches `expected_fences`. |

`POST /api/admin/collection/seasons/<season>/cutover/<cutover_id>/revert`
(body `{"reason"}`) undoes that cutover in one transaction: each moved pointer
names its exact pre-cutover active and previous publications again (same
`publication_id`s), the promoted candidates are superseded, and their
pointer-history rows are revoked, so the reverted season keeps no retained
authority (an explicit-season read of it is unavailable, and retention no
longer keeps its payload). It returns `202` with `job_id` and `restored`
(`stream_key`, `publication_id`, `season`, `fence`). It is `409
operation_conflict` with `details.reason` `cutover_superseded` once any stream
enabled at the cutover has moved since, `409` with `cutover_restore_unavailable`
when a publication it must restore no longer exists intact (retention keeps
them while the cutover is reversible), and `404` with `cutover_not_found` for
an unknown cutover id.

A conflicting active rebuild for the family is `409
duplicate_active_operation`.  A stale expected pair, a held worker lease, and a
per-stream request that would split the family are `409 operation_conflict`; an
unknown rebuild is `404`.

`POST /api/collector/observations` accepts one complete normalized envelope
and payload as a gzip-compressed JSON document (`Content-Encoding: gzip`). The
server validates exact envelope fields, registered provider ownership, accepted
schema/window, manifest, environment, scope, checksum, finite/non-negative
payload values, size, and `collect_before` deadline before one atomic insert.
Repeating the same
collector/client observation ID and checksum returns the original receipt;
reusing the ID with a different checksum is rejected. Operator actions return
bounded durable identifiers and require a human-readable reason where they
mutate publication state. Raw observations and player-level
payloads are never returned by these routes. Collector limits return `429
rate_limited`, a bounded `retry_after_seconds`, and a `Retry-After` header.
The token exchange may request a subset of the identity's `providers` and
`surfaces` in addition to its operation `scopes`; omitting them uses the
identity's persisted binding, while an empty or unauthorized set is rejected.
`GET /api/collector/discovery` (also available as `GET /api/collector/bootstrap`)
is the machine-authenticated, bounded polling seam: it returns pending bootstrap
requests and active manifests authorized for the caller's owner/provider/surface
binding, in deterministic newest-first order.
Each returned manifest also contains additive `scope_descriptors`. Every
descriptor is bound to one authorized frozen scope and fixes its subject,
category, all-30-team opponent identity, Season/exact-L15 window, and
cutoff-derived `date_to`; the collector does not invent those parameters.
Each manifest also contains an additive `repair_group`, `null` unless the
manifest declares an atomic publication repair group. It carries `group_id`,
the operator `reason`, the declaration `checksum`, `execution` (`"grouped"`
while the declaration is waiting, `"promoted"` once a successful promotion has
consumed it), and
`members`: the group's stream keys filtered to the surfaces the caller's
owner/provider/surface binding already authorizes. Expected publication
identities and pointer fences are operator control-plane state and are never
returned to a collector; `repair_group` is `null` when the caller
authorizes none of its members. `GET /api/collector/manifest/<manifest_id>`
renders the identical object. A composition that belongs to a declared group
is held for grouped execution and refuses the scheduled publication path
with `409 operation_conflict` and detail `grouped_repair_pending`. That hold
covers the composition worker and `compose_from_observations`, not the pointer
itself: `POST /api/admin/collection/streams/<stream_key>/activate` still
promotes a candidate directly, which leaves the group `guard_stale` rather
than half-repaired.
`GET /api/admin/collection/manifests/<manifest_id>/repair-group` is the
operator read: unlike the collector object it returns every member's declared
and live publication identity and fence, `guard_satisfied`, `stale_members`,
`promoted_at`, `promotable`, and `state`. It is `404 resource_not_found` with
detail `repair_group_not_found` when the manifest declares no group, and
`manifest_not_found` when the manifest itself is unknown.
`POST /api/admin/collection/manifests/<manifest_id>/repair-group/promote`
publishes the whole declared group as one transaction and returns the durable
operator job beside the discarded and published publication identities. It is
`404` when the manifest declares no group, and `409` when the declaration was
already consumed (`repair_group_already_promoted`) or a member's active
publication or fence moved after it was declared
(`repair_group_guard_stale`), or the declaring manifest is no longer the
season's active authority (`repair_group_manifest_inactive`). A stream repaired this way reports
`rollback_unavailable` until a later ordinary publication establishes a
trustworthy previous version. See
[PUBLICATION_REPAIR_GROUPS.md](PUBLICATION_REPAIR_GROUPS.md).
Bootstrap status is a bounded response containing request state, season,
catalog type, cutoff, expiry, and version; it never returns catalog payload
facts. A collector with the bootstrap/catalog scope publishes one catalog using
the same gzip-compressed Observation Envelope contract at
`POST /api/collector/catalog/<request_id>`. The envelope carries the request's
catalog observation type, provider/environment, scope, season/cutoff, schema,
retrieval time, client observation ID, and checksum. The accepted observation
and governed catalog publication commit together; repeating the same ID and
checksum returns the original publication, while expired or already-completed
requests are rejected. Railway then creates the
immutable cutoff manifest only after both Event and Athlete Catalog
publications pass their governed freshness checks. Event Catalog rows must have
unique canonical game IDs, exactly two canonical teams, Regular Season phase,
recognized status, and a scheduled date. Completeness is exact equality with
the governed Active Season/Event Catalog schedule at the cutoff, not a mutable
environment floor; Playoffs, Play-In, mixed-phase, partial, and empty catalogs
remain `complete: false` and cannot authorize a manifest or no-game cycle.
Athlete Catalog rows must have unique canonical identities, team and
season-coverage evidence, and exactly cover the active governed roster plus
identities derived from accepted Event/Railway evidence. Caller-supplied
identity lists and `completed_game_count` values do not establish completeness.
Catalog publication also performs keyed reconciliation into the governed
EventCatalog/AthleteCatalog tables in the same transaction as the publication.
Additions and corrections are accepted into the next complete snapshot;
omitted rows are never destructively removed unless the payload explicitly
sets `complete_snapshot: true` and names matching `tombstones`. An Athlete
Catalog snapshot with `complete_snapshot: true` and no `tombstones` tombstones
the governed athletes it omits (roster cuts) when they are at most a quarter of
the governed roster; a larger omission stays incomplete. An incomplete
attempt is retained as `complete: false` and leaves governed rows, manifests,
and cycles unchanged. A changed event identity or completed-game set
supersedes affected active manifests/cycles rather than mutating their frozen
cutoff facts. Manifest selection orders only complete publications and skips
newer incomplete attempts; Athlete Catalog selection additionally requires all
Event-derived identities within its seven-day freshness window.

Observation ingestion uses a database-backed per-collector lease. PostgreSQL
acquires the identity row with `SELECT ... FOR UPDATE`; the short lease expires
after a bounded interval so a crashed Railway worker can be recovered. A live
lease returns `429 rate_limited` with an explicit `retry_after_seconds` and does
not rely on a process-local semaphore for correctness. The acquired owner and
monotonic fence are checked under the same row lock immediately before the
observation and composition enqueue commit; a worker taken over after expiry
fails closed with `stale_lease`. Collector usage counters reset the existing
locked row in place after 24 hours and retain the same row-lock discipline.

Every completed publication has normalized `publication_observations` rows
pointing to the exact accepted Observation IDs used for completeness. Retention
joins those references through active, previous, and rollback pointers; it
never searches arbitrary rendered payload JSON. History pruning removes old
rendered facts while retaining compact immutable provenance and audit metadata.
Unresolved identity rejection atomically appends a bounded, deduplicated
Reconciliation Item before returning `identity_unresolved`.

Lifecycle audit events are append-only and contain only bounded safe fields.
Successful token issuance/use, rotation, revocation, and same-ID/different-
checksum observation rejection are recorded. Maintenance emits one first-failure
alert, one stale-threshold alert, a six-hour `cycle_attention` alert, and one
`recovery` alert when state clears; queued/running work suppresses failure and
stale false positives.

`POST /api/collector/status` accepts the authoritative `release_version` and
`release_checksum` plus an optional closed `state`/stable `reason` pair. The version is 1-64 characters from the bounded release
identifier vocabulary (`A-Z`, `a-z`, digits, `.`, `_`, `+`, `-`), and the
checksum is exactly 64 hexadecimal characters. The authenticated identity's
`last_seen_at` and release evidence are persisted. Lifecycle reports append an
immutable transition, including an explicit recovery after retry/failure;
payloads, secrets, player data, and arbitrary status fields are rejected.
`POST /api/collector/rehearsal-evidence` is machine-authenticated and requires
the complete poll/ingest/catalog capability set. Its short-lived response binds
identity, environment, endpoint, audience, release version/checksum,
season/cutoff, contract version, operations, and issuance/expiry. Promotion
obtains this evidence directly; caller-authored evidence files are not trusted.
Railway first issues a ten-minute `rehearsal_validation` manifest in a
non-production environment. The collector submits one sanitized compressed
Observation Envelope twice. Normal observation persistence and the unique
collector/client ID constraint produce the durable receipt and replay receipt;
the validation scope is explicitly excluded from publication composition.
Evidence operations are derived from the persisted manifest audit, status
transition, and observation receipt rather than asserted by the caller.

`GET /api/admin/collection/diagnostics` returns bounded arrays (at most 50
rows per category). Its additive stream, collector, and usage rows have this
exact shape; projection collection diagnostics are also bounded and contain no
raw payloads or source identifiers. Absent evidence is JSON `null`:

```json
{
  "streams": [{
    "stream_key": "synergy_play_types",
    "provider": "nba",
    "owner": "residential_collector",
    "enabled": true,
    "available": true,
    "activation_status": "active",
    "freshness_rule": "cutoff_current",
    "publication_id": "publication-id",
    "coverage_cutoff": "2026-08-12T00:00:00+00:00",
    "fence": 4,
    "freshness_status": "fresh",
    "age_seconds": 30
  }],
  "collectors": [{
    "identity_id": "collector-id",
    "environment": "production",
    "revoked": false,
    "last_seen_at": "2026-08-12T00:00:00+00:00",
    "release_version": "collector-1.2.3",
    "release_checksum": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  }],
  "usage": [{
    "collector_id": "collector-id",
    "poll_count": 2,
    "envelope_count": 1,
    "byte_count": 1024,
    "concurrency_count": 0,
    "limits": {
      "poll_count": 100,
      "envelope_count": 5000,
      "byte_count": 52428800,
      "concurrency_count": 1
    },
    "window_started_at": "2026-08-12T00:00:00+00:00",
    "window_resets_at": "2026-08-13T00:00:00+00:00",
    "retry_after_seconds": 3600,
    "concurrency_retry_after_seconds": 0
  }],
  "projections": {
    "providers": [{
      "provider": "dabble",
      "last_poll_at": "2026-08-12T00:00:00+00:00",
      "last_changed_snapshot_at": "2026-08-12T00:00:00+00:00",
      "freshness_seconds": 30,
      "failure": {"last_at": null, "reason": null, "consecutive": 0},
      "backoff": {"active": false, "until": null},
      "active_count": 18,
      "unresolved_count": 0
    }],
    "active_count": 18,
    "unresolved_count": 0,
    "lease": {"active": false, "fence": 4, "expires_at": null}
  }
}
```

Projection collection is not an HTTP refresh operation. The dedicated Railway
service (`scripts/projection_collection_service.py`) starts one short-lived
child process every five minutes; each child builds settings, dependencies,
provider executors, and Redis/cache clients, runs the coordinator once, and
exits. The
coordinator applies the configured 30-minute/5-minute adaptive cadence,
governed event-status cutoff, database-time lease/renewal and provider-state
timestamps, provider backoff, and archive persistence path. The one-shot
`scripts/collect_projections.py` command uses the same run-once path and exits
nonzero when every due provider fails at board collection. Stale cache fallback,
omitted outcomes, and collector defects are health failures rather than
successful polls. API and browser reads remain database-only.

`freshness_status` is closed to `fresh`, `stale`, `missing`, or
`unavailable`. Age is the non-negative bounded age of the active publication;
`cutoff_current`, `daily_recheck`, and `seven_day` use one-hour, 24-hour, and
seven-day thresholds respectively, with the threshold instant still fresh. A
missing active pointer is `missing`. Registry `never_schedule` streams are
`unavailable`, report `available: false`, and remain rejected by activation.
Usage retry timing is the remaining 24-hour counter window; concurrency retry
timing is the remaining database lease.

The rotation endpoint returns only a durable job/identity status; the new
long-lived machine secret is never returned by an admin GET. During the
explicit overlap window, the rotated machine presents its old secret over the
machine-authenticated `POST /api/collector/credential-deliveries/<delivery_id>/claim`
route (with a short-lived token carrying `credential` or `ingest`) and receives
the replacement once. The delivery is encrypted at rest, expires, and is
invalidated atomically on retrieval. `GET
/api/admin/collection/credential-deliveries/<delivery_id>` returns metadata only.

## User Endpoints

Most user endpoints require Firebase auth:

```http
GET /api/user/profile
PUT /api/user/profile
GET /api/user/stats
GET /api/user/admin/stats
POST /api/user/sync
```

`GET /api/user/admin/stats` additionally requires an admin claim (`admin=true`,
`role=admin`, or `roles` containing `admin`).

Optional-auth endpoint:

```http
POST /api/user/activity/ping
```

### First-touch attribution

```http
POST /api/user/attribution
```

Records where the account's visitor first landed from (UTM parameters, `ref`
code, external referrer, landing path). It requires a Firebase bearer token,
verified exactly like any other authenticated route, and syncs the user row. It
is the one authenticated route that **accepts waitlisted accounts**, so their
source is recorded too; every other route still refuses them (see "Beta
sign-ups and the waitlist"). A stored `ref` is raw data, not a Referral.

The body is a JSON object; every field is optional, a string or `null`, and
unknown keys are ignored:

| Field | Meaning |
| --- | --- |
| `utm_source`, `utm_medium`, `utm_campaign`, `utm_content`, `utm_term` | Query parameters on the first landing URL |
| `ref` | `ref` query parameter on the first landing URL |
| `referrer` | `document.referrer` when its origin differs from the app's, else null |
| `landing_path` | `location.pathname` of the first landing |
| `landed_at` | ISO-8601 UTC timestamp of the first landing; unparseable is stored null |

Strings are trimmed, values over 512 characters are truncated to 512, and empty
strings are stored as null. A body whose fields are all null (or `{}`) is still
recorded: a direct visit.

| Status | Body | When |
| --- | --- | --- |
| 201 | `{"recorded": true}` | First record for this account |
| 200 | `{"recorded": false}` | The account already has a record; it is write-once and never overwritten |
| 400 | `{"error": {"code": "invalid_attribution", "message": "..."}}` | Body is not a JSON object, or a known field is neither string nor null |
| 401 | standard auth error | Missing or invalid token |

Storage is the `user_attributions` table (migration 065): one row per account,
keyed by `firebase_uid` (a foreign key to `users` that cascades on delete), with
the eight text columns above (`VARCHAR(512)`, nullable), `landed_at` (nullable
timestamptz) and `created_at` (server time of the first record). Only this
endpoint writes it.

### Feedback

```http
POST /api/user/feedback
```

Emails a user's feedback to support (`FEEDBACK_TO`, default
`support@courtai.app`) through the Resend HTTP API (crf04/statsplus#258).
Nothing is stored; the email is the record. It requires a Firebase bearer token
and **accepts waitlisted accounts**. Limit: 10 per hour per user (`429`).

Body (JSON object; only `message` is required; `null` or an empty string means absent):

| Field | Rule |
| --- | --- |
| `message` | trimmed, 1-4000 characters |
| `reply_ok` | boolean, default `false` when absent (`null` is refused) |
| `x_handle` | one leading `@` stripped; `^[A-Za-z0-9_]{1,15}$` |
| `page` | path and query only, at most 500 characters, starting with a single `/`, no `#` fragment; an absolute URL is refused |
| `app_version` | at most 64 characters |
| `error_ref` | `^[0-9a-f]{8}$` |
| `viewport` | `^\d{2,5}x\d{2,5}$` |
| `screenshot` | `data:image/jpeg;base64,...` or `data:image/png;base64,...`, at most 2 MB decoded |

This route accepts request bodies up to 4 MB (the 1 MB app cap would refuse a
valid screenshot); beyond that the answer is `413`.

The email is plain text only. Subject: `[CourtAI feedback] <path without query>`
plus ` · ref <error_ref>` when given (whole subject capped at 150 characters by truncating the path; `unknown
page` when absent). The body is the message, then name and account email, uid,
`https://x.com/<handle>`, page, app version, error ref, viewport (each only when
given), UTC time, whether replies are allowed, and the environment. `Reply-To`
is set only when `reply_ok` is true, and only to the account email from the
verified token. The screenshot is attached as `screenshot.jpg` or
`screenshot.png`. One log line per message records the uid, a feedback id and
the outcome; it never contains the message or screenshot. With
`FEEDBACK_DELIVERY=log` the composed email (without the screenshot) is logged
instead of sent.

| Status | Body | When |
| --- | --- | --- |
| 201 | `{"sent": true}` | Delivered |
| 400 | `{"error": {"code": "invalid_input", "message": "..."}}` | A field breaks its rule |
| 401 | standard auth error | Missing or invalid token |
| 429 | `rate_limited` | More than 10 messages in an hour |
| 503 | `{"error": {"code": "feedback_unavailable", "message": "..."}}` | No key configured, or Resend failed or timed out; the response carries `X-Request-ID` |

### Saved Filter Sets

A Saved Filter Set is an account-private bookmark of a Log Workspace URL: a
user-chosen name plus the bare query string that addresses the Filter Set. No
game-log data is stored. Every route requires Firebase auth and operates only
on the caller's own rows.

```http
GET    /api/user/saved-filter-sets
POST   /api/user/saved-filter-sets
PATCH  /api/user/saved-filter-sets/<id>
DELETE /api/user/saved-filter-sets/<id>
```

`GET` returns the caller's items newest-first:

```json
{
  "success": true,
  "saved_filter_sets": [
    {
      "id": 7,
      "name": "Jokic at home",
      "query_string": "player=Nikola+Jokic&location_filter=Home",
      "created_at": "2026-08-23T12:00:00+00:00",
      "updated_at": "2026-08-23T12:00:00+00:00"
    }
  ]
}
```

`POST {"name", "query_string"}` returns `201` with
`{"success": true, "saved_filter_set": {...}}`. `PATCH {"name"}` renames one
item and returns `200` with the same single-item envelope; the saved
`query_string` is immutable. `DELETE` returns
`{"success": true, "message": "Saved filter set deleted"}`.

Validation and conflicts:

- `name` is required and is 1–100 characters after trimming.
- `query_string` is required, at most 2048 characters, and must be a bare URL
  query string: no scheme, host, path, leading `?`, `#` fragment, or
  whitespace. Parameter names inside it are not validated; a query string that
  is no longer recognised surfaces the client's existing URL-entry error when
  it is opened.
- `400 invalid_input` for either validation failure.
- `404 resource_not_found` for an id that does not exist or belongs to another
  account. Foreign ids are never reported as `403`.
- `409 operation_conflict` for a duplicate name within the account (compared
  case-insensitively) and for exceeding the cap of 100 saved items per
  account.

### Reports

A CourtAI report (crf04/statsplus#342) is a public, unlisted dashboard an AI
assistant published through the CourtAI connector's `publish_report` tool: a
document of tabs and items with grades, the tool calls behind its cards with
their results, and each card's HTML as it was when published, so an old report
keeps rendering after a card's design changes. Anyone with the link reads it,
signed in or not, listed or not. A report is unlisted unless its author lists
it in the public [Research feed](#research-feed) (crf04/statsplus#372). A
report is kept until its author deletes it or an admin takes it down.

```http
POST   /api/user/reports                       require_auth (waitlisted refused)
PATCH  /api/user/reports/<id>                  require_auth; the author only (waitlisted may only unlist)
PUT    /api/user/reports/<id>/edits            require_auth; the author only (waitlisted accepted)
DELETE /api/user/reports/<id>                  require_auth; the author only
PUT    /api/user/public-handle                 require_auth (waitlisted refused)
GET    /api/reports/<id>                       anonymous; a token adds is_author
GET    /api/reports/<id>/meta                  anonymous
GET    /api/reports/<id>/preview.png           anonymous
GET    /api/research                           anonymous
GET    /api/research/authors/<handle>          anonymous
POST   /api/admin/reports/<id>/takedown        require_admin
PUT    /api/admin/reports/<id>/featured        require_admin
PUT    /api/admin/users/<uid>/public-handle    require_admin
```

The Research and edit refusals below (`handle_required`, `listed_limit`,
`invalid_handle`, `handle_taken`, `handle_already_set`, `410 removed`,
`notes_links`, `notes_too_long` and `invalid_edits`) use
the flat body the crf04/statsplus#372 contract names, not the standard `error`
object: `{"error": "<code>", "message": "<text>"}` plus their own fields.

#### Publish a report

`POST /api/user/reports`, body at most 2 MB (`413 payload_too_large` beyond):

```json
{
  "report": {
    "title": "Injury brief: Friday, Oct 24",
    "date": "2026-10-24",
    "opening": ["Three games carry a real absence."],
    "skill": {"name": "courtai-injury-brief", "url": "https://courtai.app/connect"},
    "footnote": "Facts about past games only.",
    "tabs": [
      {"title": "Spots", "layout": "rows", "items": [
        {"title": "Brunson points", "tag": "lean", "subtitle": "Randle sits",
         "key": "beat 9 of 12", "body": ["..."], "bullets": [["Sample", "12 games"]],
         "watch": "Minutes cap", "cards": ["brunson-logs"],
         "sources": [["Official report", "https://official.nba.com/nba-injury-report-2026-27-season/"]]}
      ]}
    ]
  },
  "calls": [
    {"id": "brunson-logs", "tool": "query_game_logs", "args": {"player": "Jalen Brunson"},
     "structured": {}, "meta": {}, "card": "game-logs"}
  ],
  "cards": {"game-logs": "<!doctype html>..."},
  "show_author": false,
  "listed": false,
  "notes": "My own take, in my words.",
  "origin": "assistant"
}
```

The server checks the body against the same schema and limits as the MCP tool
(`app/domain/report_document.py`):

| Field | Rule |
| --- | --- |
| `report.title` | 1-120 characters |
| `report.date` | optional, a valid `YYYY-MM-DD` |
| `report.opening` | at most 3 paragraphs of 1-600 characters |
| `report.skill` | optional `{name: 1-60, url?}`; `url` must start with `https://courtai.app/` (at most 500 characters) |
| `report.footnote` | optional, 1-300 characters |
| `report.tabs` | 1-5 tabs of `{title: 1-30, layout: tiles \| rows \| list, items: at most 60}` |
| item `title` | 1-120 characters |
| item `tag` | optional, `strong`, `lean`, `thin`, `pass` or `tipped` |
| item `subtitle`, `key` | optional, 1-240 characters |
| item `body` | at most 6 paragraphs of 1-1500 characters |
| item `bullets` | at most 10 `[label 1-80, text 1-300]` pairs |
| item `watch` | optional, 1-500 characters |
| item `cards` | at most 8 call ids, each naming a call in `calls` |
| item `sources` | at most 12 `[fact 1-200, url]` pairs; `url` is `http://` or `https://`, at most 500 characters |
| `calls` | at most 48 of `{id, tool, args, structured, meta?, card}`; `id` matches `[a-z0-9-]{1,40}` and is unique; `tool` is `query_game_logs`, `get_on_off`, `get_matchup`, `get_rotation` or `get_injuries`; `args` and `structured` are objects, `meta` an object or absent; `card` matches `[a-z0-9_-]{1,60}` and is a key of `cards` |
| `cards` | an object of card name to non-empty HTML string, holding only cards some call names |
| `show_author` | optional boolean, default `false` |
| `listed` | optional boolean, default `false`; `true` also lists the report in Research |
| `origin` | optional, `assistant` (the default: an AI assistant wrote it) or `builder` (its author wrote it in the Report Builder); any other value, `null` included, is `400 invalid_input` with `details.field: "origin"` (crf04/statsplus#382). Publishing a `builder` report records the `report_published` web action |
| `notes` | optional, top-level (not in `report`): the author's own words as plain text, at most 2,000 characters, with no link (`http://`, `https://` or `www.`, any case); missing, `null` or blank is no notes. Over-length is `400 {"error": "notes_too_long", ...}`, a link `400 {"error": "notes_links", ...}` (crf04/statsplus#377) |

Text is stored as given and the web app renders it escaped, so HTML in a text
field is shown, never run. Control characters other than tab and newline are
refused, and so are unknown keys. An omitted list is stored as `[]`, and an
omitted or `null` optional field is left out of the stored document. A refusal
is `400 invalid_input` whose `details.field` names the field, e.g.
`{"field": "report.tabs[1].items[0].sources[0][1]"}`.

**Block documents** (crf04/statsplus#380). `report` has exactly one of
`tabs` (above) or `blocks`; both or neither is `400 invalid_input` with
`details.field: "report"`. `blocks` is 1-120 blocks, counting those inside a
`tabs` group. Every block has an `id` matching `[a-z0-9-]{1,40}`, unique
across the whole document, and a `type`:

| `type` | Fields |
| --- | --- |
| `heading` | `text` 1-120 |
| `paragraph` | `text` 1-1500, `lede?` boolean |
| `list` | `items`: 1-12 strings of 1-300, `ordered?` boolean |
| `callout` | `title?` 1-40, `text` 1-1000, `tone?` `warn` or `plain` |
| `card` | `card`: a call id |
| `cards` | `cards`: 2-3 call ids (a row of cards) |
| `spot` | `tag?`, `title` 1-120, `subtitle?` and `key?` 1-240, `cards`: at most 8 call ids |
| `table` | `columns`: 1-6 strings of 1-40; `rows`: 1-20 rows of exactly one 1-200 cell per column |
| `items` | `layout` `tiles`, `rows` or `list`; `items`: at most 60 items as in a tab |
| `sources` | `sources`: 1-12 `[fact, url]` pairs as in an item |
| `tabs` | `tabs`: 2-5 of `{title: 1-30, blocks: 1-60 blocks}`; top level only, so a `tabs` block inside a tab is refused |

An unknown type or key is refused, and every call id must name a call in
`calls`. Paragraph and callout text may use `**bold**`, `*italic*` and lines
starting `- `; the web app renders that light formatting and nothing else.

`201`:

```json
{"success": true, "report": {"id": "k3x9q2mtzr", "url": "https://courtai.app/reports/k3x9q2mtzr", "created_at": "2026-10-25T18:04:11.204391+00:00", "origin": "assistant"}}
```

The id is 10 random base62 characters. An account may hold 1,000 reports that
it has not deleted (`409 operation_conflict` beyond); the limit is 10 an hour
and 30 a day per account (`429 rate_limited`). A waitlisted account gets
`403 waitlisted`. With `listed: true`, an account without a public handle gets
`409 {"error": "handle_required", ...}` and one past the [listing
cap](#list-or-unlist-a-report) `429 {"error": "listed_limit", ...}`; either
way nothing is stored.

#### Read a report

`GET /api/reports/<id>` (anonymous: 60/min per IP):

```json
{
  "report": {
    "id": "k3x9q2mtzr",
    "created_at": "2026-10-25T18:04:11.204391+00:00",
    "author": {"label": "@bighatprops", "handle": "bighatprops"},
    "is_author": false,
    "listed": true,
    "featured": false,
    "document": {"title": "...", "opening": [], "tabs": []},
    "calls": [{"id": "brunson-logs", "tool": "query_game_logs", "card": "game-logs", "structured": {}, "meta": null}],
    "cards": {"game-logs": "<!doctype html>..."},
    "notes": "My own take, in my words.",
    "edited_at": "2026-10-29T09:00:01+00:00",
    "origin": "assistant"
  }
}
```

`document` is the stored Report with the author's [edits](#edit-a-report)
applied: the edited title, hidden items left out and each overridden item's
`cards` filtered and ordered. `calls` holds only the calls some shown card
names, in published order, without their `args`; `cards` holds only the HTML
those calls draw. `notes` and `edited_at` are `null` until set. For the
author (`is_author: true`) the report also carries `original`, `{document,
calls}` exactly as published (its calls with their `args`), and `edits`, the stored edit body or `null`,
and `cards` holds every published card's HTML. A listed report's
`author` is `{"label": "@<handle>", "handle": "<handle>"}` whatever its
`show_author`. An unlisted one's is `{"label": "@<handle>"}` only when it was
published with `show_author: true` and the author's account has a public
handle, else `null` (the web app then says "Built by a CourtAI user"); the
Google display name is never shown. `listed` and `featured` say whether it is
in Research and pinned there. `origin` is who wrote it: `assistant` or
`builder` (crf04/statsplus#382). `is_author` is `true` only when the request
carries the author's own valid token. A waitlisted token is accepted.

A report its author deleted is `410` with `{"error": "removed", "by":
"author", "message": "This report was removed by its author."}`, and one an
admin took down `410` with `{"error": "removed", "by": "takedown", "message":
"This report was taken down."}` (a takedown wins when both apply).

#### Report meta

`GET /api/reports/<id>/meta`, for link previews:

```json
{"id": "k3x9q2mtzr", "title": "Injury brief: Friday, Oct 24", "date": "2026-10-24",
 "description": "Three games carry a real absence.", "tags": {"lean": 2, "pass": 1, "strong": 1},
 "origin": "assistant"}
```

`date` is `null` when the report has none. `description` is the first
`opening` paragraph with whitespace collapsed, cut on a word boundary to at most
200 characters ending in `…`, or `null` without one; a block document without
an opening uses its first `lede` paragraph, else its first paragraph, with the
light formatting removed. `tags` counts the items carrying each tag over every
tab (in a block document, the `spot` blocks and the items of `items` blocks);
a tag nothing carries is left out.

#### Report preview image

`GET /api/reports/<id>/preview.png` is a 1200×630 `image/png` on the same
canvas as the other [preview images](#get-slate-and-matchup-preview-images):
the CourtAI brand row with the report's date (or `Report`), its title (one
line, or two cut short), and the first three tagged items (or `spot` blocks)
in document order, each a grade chip and the item's title, above the footer "A spot is a place to
look, not a pick." A block document with nothing tagged draws its
`description` under the title instead. It is served with `Cache-Control: no-cache`, so a cached copy
is revalidated on every use and a deleted or taken-down report stops showing at
once; a refusal carries `no-store`.

#### Delete, take down and not found

`DELETE /api/user/reports/<id>` deletes the caller's own report:
`{"success": true, "message": "Report deleted"}`. Someone else's report, or
one already deleted, is `404 resource_not_found`.

`POST /api/admin/reports/<id>/takedown` hides a report for everyone:
`{"success": true, "report": {"id": "k3x9q2mtzr", "taken_down_at": "..."}}`.
It is idempotent and keeps the first time.

A report that does not exist is `404` on all three reads, to everyone, the
author included. One that was deleted or taken down is `410 removed` on
`GET /api/reports/<id>` (see [Read a report](#read-a-report)) and the same
`404` on the meta and preview image:

```json
{"error": {"code": "resource_not_found", "message": "This report isn't available."}}
```

Both are soft: the row stays, with `deleted_at` or `taken_down_at` set.
Deleting the account deletes its reports.

#### Public handles

A public handle is 3-20 characters of `a-z`, `0-9` and `_`, stored lowercase
without the `@` it is shown with, and unique case-insensitively. Surrounding
space, one leading `@` and capitals are accepted and dropped, so `@BigHat` is
stored as `bighat`.

`PUT /api/user/public-handle` with `{"handle": "bighatprops"}` sets the
caller's handle once and answers `{"handle": "bighatprops"}`. Anything that is
not a handle is `400 {"error": "invalid_handle", ...}`, another account's
handle `409 {"error": "handle_taken", ...}`, and a second call once a handle is
set `409 {"error": "handle_already_set", ...}`. A waitlisted account gets
`403 waitlisted`.

`PUT /api/admin/users/<uid>/public-handle` with `{"public_handle": "bighatprops"}`
sets or changes the account's handle with the same format (`400
invalid_handle`) and uniqueness (`409 handle_taken`) and answers `{"uid":
"<uid>", "public_handle": "bighatprops"}`; `null` clears it and also unlists
and unfeatures the account's reports, since a listed report always names its
author. It is how a handle changes. An unknown uid is `404`. A first claim
racing another is decided by one conditional update, so only one wins.

#### List or unlist a report

`PATCH /api/user/reports/<id>` with `{"listed": true}` or `{"listed": false}`
answers `{"success": true, "report": {"id": "k3x9q2mtzr", "listed": true,
"listed_at": "2026-10-28T12:00:02+00:00"}}`. Any other body is `400
invalid_input`; someone else's report, or a deleted or taken-down one, is `404
resource_not_found`.

Listing needs a public handle (`409 {"error": "handle_required", ...}`). An
account may move at most 5 reports to listed per rolling 24 hours, counting
`POST /api/user/reports` with `listed: true` and this endpoint together
(`429 {"error": "listed_limit", ...}`), and a waitlisted account gets `403
waitlisted`. Listing a report that is already listed changes nothing and
spends nothing. Unlisting is always allowed, a waitlisted author included; it
clears `listed_at` and Featured and does not give the listing back.

#### Edit a report

`PUT /api/user/reports/<id>/edits` (crf04/statsplus#377) saves the author's
edits, replacing every earlier edit (it is not a patch):

```json
{"title": "Brunson without Randle", "notes": "My own take.",
 "items": [{"tab": 0, "item": 2, "hidden": false, "cards": ["call-id-b", "call-id-a"]}]}
```

`title` is required, 1-120 characters (`400 invalid_input` with
`details.field: "title"`); `notes` is checked as on publish. `items` (omitted
is `[]`) overrides only the items it names, by tab and item index: `hidden`
hides the whole item and `cards` lists the cards it shows, in display order,
a subset of the cards it was published with and without duplicates. An item
named twice, an index out of range, or a card the item was not published with
is `400 {"error": "invalid_edits", ...}`. An item left out shows as
published. The published document and calls are never changed, so a removed
card or hidden item is restored by saving again without it; cards are never
added, moved between items or rerun.

A block document's edit body has `blocks` instead of `items` (the other key
is refused as unknown):

```json
{"title": "Reaves only", "notes": null,
 "blocks": [{"id": "spot-pts", "hidden": true}, {"id": "row", "hidden": false, "cards": ["c2", "c1"]}]}
```

Each entry names a published block by `id` (inside a `tabs` group too) at most
once. `hidden` hides the block; a hidden `tabs` block hides its whole group.
`cards`, optional and only on a `cards`, `spot` or `items` block, lists the
cards the block shows, in display order, a subset of its published cards
without duplicates; in an `items` block each item keeps only its own listed
cards, in that order. Anything else is `400 {"error": "invalid_edits", ...}`.

The answer is `{"report": ...}` exactly as `GET /api/reports/<id>` returns
it to the author. Saving sets `edited_at`; it never changes `listed` or
`listed_at`, so an edit does not move a report in Research, but a listed
report's feed `title` and `covers` follow the edited report, as do the meta
and the preview image. Someone else's report, or a deleted or taken-down one,
is `404 resource_not_found`. A waitlisted author may edit; editing lists
nothing.

#### Research feed

`GET /api/research?cursor=<opaque>` (anonymous: 60/min per IP) is the public
feed of listed reports:

```json
{
  "featured": [Entry],
  "reports": [Entry],
  "next_cursor": "MjAyNi0xMC0yOFQxMjowMDowMiswMDowMHxrM3g5cTJtdHpy"
}
```

`reports` holds 20 entries per page, newest `listed_at` first; pass
`next_cursor` back as `cursor` for the next page, and it is `null` on the last.
The first page's `featured` holds every Featured report, newest pin first;
later pages' is `[]`, and a Featured report is never repeated in `reports`. A
cursor the server did not issue is `400 invalid_input`.

```json
{
  "id": "k3x9q2mtzr",
  "title": "Injury brief: Friday, Oct 24",
  "listed_at": "2026-10-28T12:00:02+00:00",
  "created_at": "2026-10-28T11:58:40+00:00",
  "date": "2026-10-24",
  "author": {"handle": "bighatprops"},
  "covers": {"games": ["DET @ CHA"], "players": ["Cade Cunningham"]},
  "preview_url": "/api/reports/k3x9q2mtzr/preview.png",
  "origin": "assistant"
}
```

`date` is the report's own date or `null`. `title` is the report's title as
edited. `covers` comes from the `game` and `player` arguments of the calls its
shown cards name, after any edits, in call order and once each: a game as
its teams' tricodes (`DET @ CHA`, from a tricode, full name or nickname written
with `@` or `at`), a player without a `(TEAM)` suffix. A call with neither, or
a game naming no two known teams, adds nothing. `preview_url` is the report's
[preview image](#report-preview-image), relative to the site. `origin` is
`assistant` or `builder`, as on the report read.

`GET /api/research/authors/<handle>` is one author's listed reports in the
same shape and order, Featured ones included in `reports`, with `featured`
always `[]`. The handle is matched like a stored one (`@BigHat` finds
`bighat`). An unknown handle is `404 resource_not_found`; an author with no
listed reports is `200` with an empty `reports`.

Deleted and taken-down reports never appear in the feed or on author pages.
The feed and author pages also serve the crawler meta for `/research` and
`/research/@handle`: its image is the newest listed entry's `preview_url`.

`PUT /api/admin/reports/<id>/featured` with `{"featured": true}` pins a listed
report as Featured and answers `{"success": true, "report": {"id": "...",
"featured": true, "featured_at": "..."}}`; pinning again keeps the first time.
`{"featured": false}` unpins it. An unlisted report is `409
operation_conflict`; a missing, deleted or taken-down one `404`.

Storage: the `reports` table (migration 076): `id` (`VARCHAR(12)`), `firebase_uid`
(foreign key to `users`, `ON DELETE CASCADE`), `created_at`, `title`
(`VARCHAR(120)`), `document`, `calls` and `cards` (`JSONB` on PostgreSQL),
`show_author`, `deleted_at` and `taken_down_at`, indexed on
`(firebase_uid, created_at)`. Migration 077 adds the nullable
`users.public_handle` (`VARCHAR(40)`). Migration 080 adds the nullable
`reports.listed_at`, `featured_at` and `covers` (set when listed), a partial
index on `(listed_at, id)` over listed, visible reports, the
`report_listings` table the listing cap counts (one row per move to listed),
and a unique index on `lower(users.public_handle)`. It first normalises
existing handles (`@bighatprops` becomes `bighatprops`) and stops, changing
nothing, on a handle it cannot normalise or two that collide. Migration 082
adds `reports.origin` (`VARCHAR(16)`, `NOT NULL DEFAULT 'assistant'`, checked
to `assistant` or `builder`), so every earlier report is `assistant`.

### Minutes Slates

The Minutes page (crf04/statsplus#534) shows projected minutes from the
owner's role reads. The owner's local pipeline pushes one **Minutes Slate**
document per US Eastern Slate Date; the backend validates it, stores it in
`minutes_slates` (migration 090: `slate_date` primary key, the document as
JSON text, and `updated_at`, the time the stored document last changed) and
serves it unchanged. The document's fields and every validation rule are in
the contract, `docs/contracts/minutes-slates.md` in crf04/statsplus. Each team may carry an optional `out` list of
players ruled out (crf04/statsplus#545); documents without it stay valid.

`PUT /api/admin/minutes/slates/<date>` (admin) takes one document as the body,
within the app's 1 MB request cap, and answers `200 {"date": "<date>",
"stored": true}`. It replaces that date's document; pushing an identical
document again leaves the row, `updated_at` included, as it was. Any broken
rule refuses the whole document with `400 invalid_input` whose `details.path`
names the first failing field, such as
`teams.CHI.scenarios[1].players[0].lo`, `games[0].tip_at` or `body` (not a
JSON object, or a key the contract does not name). A path date that is not a
valid `YYYY-MM-DD` is `400 invalid_input`, and one that differs from the
document's `date` is `400 invalid_input` with `details.path` `date`. `401`
without a valid token, `403 forbidden` without the admin claim.

`GET /api/minutes/slates` (signed in; waitlisted accounts get `403
waitlisted`) lists every stored date, newest first:

```json
{
  "dates": [
    { "date": "2026-12-14", "games": 11, "flags": 33, "score": null },
    { "date": "2026-12-13", "games": 6, "flags": 13,
      "score": { "players": 114, "read": 4.19, "l5": 4.72, "flags": 2, "flag_hits": 2 } }
  ],
  "record": { "players": 2996, "read": 4.24, "l5": 4.57, "flags": 249, "flag_hits": 176 }
}
```

`games` and `flags` count the document's `games` and `flags`; `score` is its
`score`. `record` sums `players`, `flags` and `flag_hits` over dates with a
non-null `score`. `read` and `l5` are means weighted by each date's `players`
over the dates whose `read` (or `l5`) is not null, rounded to two decimals,
and `null` when that weight is 0. With nothing stored the answer is
`{"dates": [], "record": {"players": 0, "read": null, "l5": null, "flags": 0,
"flag_hits": 0}}`.

`GET /api/minutes/slates/<date>` (same authentication) returns the stored
document as pushed. `404 not_found` when the date has no document; `400
invalid_input` for a malformed date.

### Watchlist and changes

"What changed since I last checked" (crf04/statsplus#558). The contract, with
every field, status and example, is `docs/contracts/watchlist-changes.md` in
crf04/statsplus. Migration 091 adds `user_watchlist` (one row per watched
player: `firebase_uid`, `player_id`, the catalog `name` when added,
`added_at`), `user_change_checks` (one row per user: `checked_at`, the
newest `nba_official` injury source stored at that call, and the pulled line
cells it saw) and `user_change_windows` (one row per changes answer, kept 48
hours: its `check` token and the window it compared). All four routes are signed in (waitlisted accounts get `403
waitlisted`) and use the shared per-user rate limit. Nothing is metered or
gated by tier.

- `GET /api/user/watchlist` lists the watchlist, oldest addition first:
  `{"players": [{"player_id", "name", "team", "added_at"}], "limit": 100}`.
- `POST /api/user/watchlist` and `POST /api/user/watchlist/remove` take
  `{"players": [...]}`, 1-100 player ids or full names resolved in today's
  season Athlete Catalog as `GET /api/injuries?player=` resolves one, and
  answer one `results` entry per reference (`added`, `already_watched`,
  `limit_reached`, `removed`, `not_watched`, `ambiguous` with `candidates`,
  `not_found`) plus the watchlist after the call. Both are idempotent; an
  unresolved reference never fails the call. A malformed `players` is `400
  invalid_input` with `details.parameters: ["players"]`.
- `POST /api/user/changes` takes an optional `{"date", "since"}`, or
  `{"from_check"}`. `since`
  defaults to the previous call's `checked_at`, else 24 hours back, and is
  clamped to 48 hours back; a future or malformed `since`, or a malformed
  `date`, is `400 invalid_input`. Every call records itself as the user's
  last check. Injury items compare the report in force at `since` (with the
  stored check: the report stored at that call) with the newest stored report
  for the date's games; line items compare each watched player's sportsbook
  cells at `since` with what the book posts now (line changes only; a pull
  already seen by the previous check is not repeated). With an empty
  watchlist, `injuries` lists every status change on the date's report.
  `"changed": false` with empty lists is the nothing-changed answer. Line
  history is read up to `checked_at`. Each answer carries `check`, a token
  for the window it compared (start: `since`, the baseline report, the pulls
  already seen; end: the newest report, `checked_at`, the pulls then, the
  watchlist), and `recorded: true`. `from_check` with one of the caller's
  own tokens from the last 48 hours returns that answer again, exactly, with
  `recorded: false`, and records nothing; an unknown, another user's or an
  expired token, or one sent with `since` or another `date`, is `400
  invalid_input` naming `from_check`.

Unreferenced `injury_source_snapshots` rows are now kept for 120 hours after
they were last seen (besides the newest 12), so the changes read always finds
the report in force 48 hours back, and a re-read 48 hours later still finds
that answer's baseline.

### Targets

A Target is an account-private record pairing one opponent with the Qualifiers
a player has to meet, plus an optional note. It stores no defensive reading and
has no season. Every route requires Firebase auth and operates only on the
caller's own rows.

The first sign-in that creates an account also gives it the default Targets
(`DEFAULT_TARGETS` in `app/services/user_service.py`). They are ordinary rows
the owner can edit or delete; nothing re-adds a deleted one, and accounts
created before them never receive them.

```http
GET    /api/user/targets
POST   /api/user/targets
PATCH  /api/user/targets/<id>
DELETE /api/user/targets/<id>
GET    /api/user/targets/resolve?date=<YYYY-MM-DD>
GET    /api/user/targets/resolve?fallback=previous_game_day
GET    /api/user/targets/resolve?fallback=next_game_day
GET    /api/user/targets/resolve?date=<YYYY-MM-DD>&season=<YYYY-YY>
GET    /api/user/targets/<id>/backtest
GET    /api/user/targets/backtests
POST   /api/user/targets/preview
```

`GET` returns the caller's items newest-first:

```json
{
  "success": true,
  "targets": [
    {
      "id": 7,
      "opponent": "OKC",
      "title": "OKC vs Corner 3 ≥ 40%, Transition ≥ 20%",
      "note": "Leaks corner threes",
      "qualifiers": [
        {
          "base": "shot_zones",
          "slice_key": "Corner 3",
          "comparator": "at_or_above",
          "threshold": 0.4
        },
        {
          "base": "play_types",
          "slice_key": "Transition",
          "comparator": "at_or_above",
          "threshold": 0.2
        }
      ],
      "created_at": "2026-09-05T12:00:00+00:00",
      "updated_at": "2026-09-05T12:00:00+00:00"
    }
  ]
}
```

`POST {"opponent", "qualifiers", "note"}` returns `201` with
`{"success": true, "target": {...}}`. `PATCH {"qualifiers", "note"}` edits one
item with either key or both and returns `200` with the same single-item
envelope. `DELETE` returns
`{"success": true, "message": "Target deleted"}`.

A Qualifier is any rule a player must meet to fit the Target: a Diet share, a
Position, or a season average. `base` says which, and the object is one of
three shapes:

```jsonc
// Diet
{"base": "shot_zones|play_types|shot_types|assist_locations", "slice_key": "Corner 3", "comparator": "at_or_above|at_or_below", "threshold": 0.4}
// Position
{"base": "position", "groups": ["Wing", "Big"]}
// Average
{"base": "season_average", "stat": "3PA", "comparator": "at_or_above", "threshold": 0.3}
```

- A **Position** names a non-empty set of distinct groups from `Guard`, `Wing`
  and `Big`. A Target holds at most one. Groups are stored and returned in
  `Guard`, `Wing`, `Big` order whatever order was sent. A player's group is
  NBA.com's listed position for the season, mapped by a fixed rule: `G` is
  Guard; `G-F`, `F-G` and `F` are Wing; `F-C`, `C-F` and `C` are Big; any other
  or empty value is no Position. A player with no Position never fits a
  Position Qualifier.
- An **Average** reads the player's Regular Season average of one Target stat
  column (`stat` is any key of the stat catalogue, raw or `/36`, for example
  `3PA` or `3PA/36`), with the same two comparators, both inclusive. Its
  `threshold` is a number from 0 to 1000; it is not a share, so the 0-1
  limit does not apply. Counting stats are per game, `/36` stats are rates over
  total minutes, and efficiency stats (`FG%`, `3P%`, `TS%`, `PTS/FGA`) are
  ratios of season totals, percentages scaled to 0-100. It is read from the same
  season as the Diet shares.
- An Average may also name one of the catalogue's 20 play-by-play codes
  (`xEFG%` through `REC_BLK`, crf04/statsplus#563). Its value is the game logs'
  `season_averages` value for the matching `PBP_*` key: the mean over the
  Regular Season games that carry it, and for `UAST_FG%` and `AND1%` the ratio
  of sums over the made field goals of the games that carry it. `xEFG%`,
  `UAST_FG%` and `AND1%` are scaled to 0-100. A player with no play-by-play
  game does not fit (never read as 0), and the minimum-games thin rule counts
  only games with play-by-play. These codes are Qualifier-only: they add no
  Target column, and `stat_preferences` refuses them.

The rest of this list describes a Diet Qualifier:

- `base` is one of the player diet bases: `assist_locations`, `play_types`,
  `shot_types`, `shot_zones`.
- `slice_key` is a qualifiable slice of that base, for example `Corner 3` for
  `shot_zones` or `Transition` for `play_types`. A real slice key borrowed from
  another base is rejected. The accepted keys per base are exactly the rows of
  the label table below; the `Misc` play type is collected and reported but is
  a residual bucket rather than a shot profile, so it is not a Qualifier slice
  and is rejected with `400 invalid_input` like any unknown slice.
- `comparator` is `at_or_above` or `at_or_below`.
- `threshold` is the share of that base, a number from 0 to 1 inclusive.

Qualifiers within one Target are conjunctive; independent ideas are separate
Targets.

The `title` is always derived and is never submitted or stored: the opponent
tricode, `vs`, then each Qualifier as its slice label, the comparator symbol
(`≥` or `≤`), and the threshold as a percentage, comma-separated in the order
the author entered them. Percentages drop a trailing `.0`, so `0.4` reads as
`40%` and `0.405` reads as `40.5%`. A Position reads first as its groups joined
by `/` (`Wing/Big`), and an Average as `<stat> avg <symbol> <threshold>` at the
threshold's own precision, trailing zeros trimmed (`3PA avg ≥ 0.3`, `0.004`), so `MEM vs Wing/Big, Corner 3 ≥ 40%, 3PA
avg ≥ 0.3`. Editing the Qualifiers changes the title; editing the note never
does.

`slice_key` is provider vocabulary and is what gets stored; the title renders
its label instead. The backend holds one source for this mapping
(`PLAYER_DIET_SLICE_LABELS`), and every qualifiable slice must appear in it, so
this table is both the accepted `slice_key` vocabulary and how each key reads:

| Base | `slice_key` | Label |
| --- | --- | --- |
| `shot_zones` | `Restricted Area` | Restricted area |
| `shot_zones` | `In The Paint (Non-RA)` | Paint (non-RA) |
| `shot_zones` | `Mid-Range` | Mid-range |
| `shot_zones` | `Corner 3` | Corner 3 |
| `shot_zones` | `Above the Break 3` | Above-break 3 |
| `play_types` | `Transition` | Transition |
| `play_types` | `Isolation` | Isolation |
| `play_types` | `PRBallHandler` | P&R ball handler |
| `play_types` | `PRRollMan` | P&R roll man |
| `play_types` | `Spotup` | Spot up |
| `play_types` | `Cut` | Cut |
| `play_types` | `Handoff` | Handoff |
| `play_types` | `OffScreen` | Off screen |
| `play_types` | `Postup` | Post up |
| `play_types` | `OffRebound` | Putback |
| `shot_types` | `Catch and Shoot` | Catch & shoot |
| `shot_types` | `Pullups` | Pull-up |
| `shot_types` | `Less Than 10 ft` | Inside 10 ft |
| `assist_locations` | `Arc3Assists` | Arc 3 assists |
| `assist_locations` | `Corner3Assists` | Corner 3 assists |
| `assist_locations` | `AtRimAssists` | At-rim assists |
| `assist_locations` | `ShortMidRangeAssists` | Short mid assists |
| `assist_locations` | `LongMidRangeAssists` | Long mid assists |

Update semantics: an absent key means unchanged; explicit null clears
`note`, `conditions`, or `stat_preferences`. Conditions and stat preferences
may be updated independently of Qualifiers. `opponent` is fixed -- aiming the same Qualifiers at another team is a
different Target -- and is ignored if submitted.

Validation and conflicts:

- `400 invalid_input` for an opponent that is not an NBA team, an empty or
  missing `qualifiers` list, more than 10 Qualifiers, a repeated Qualifier, an
  unknown base or slice, a comparator outside the two accepted values, a
  Diet threshold outside 0-1, empty, repeated or unknown Position `groups`, a
  second Position Qualifier, an unknown Average `stat`, a negative, non-finite,
  above-1000 or non-numeric Average threshold, a note over 280 characters, and a `PATCH` body that
  changes none of Qualifiers, note, Conditions, or stat preferences. Invalid
  Conditions and stat preferences also return `400 invalid_input`; their
  schemas and validation are documented below.
- `404 resource_not_found` for an id that does not exist or belongs to another
  account. Foreign ids are never reported as `403`.
- `409 operation_conflict` when the account already aims the same Qualifier set
  at the same opponent -- the set is compared order-insensitively (and Position
  groups as a set, Average thresholds to two decimals), so reordering does not
  create a second Target -- and when the account already
  holds its cap of 50 Targets.

#### Resolve every Target against one Slate Date

```http
GET /api/user/targets/resolve?date=2026-01-16
Authorization: Bearer <firebase-id-token>
```

Returns every Target the account holds, evaluated against one ET Slate Date.
`date` is optional and means exactly what it means on
[Get Slate](#get-slate): absent is the current ET Slate Date, and a value that
is not `YYYY-MM-DD` is `400 invalid_input` with that route's message. The
optional `fallback=previous_game_day` or `fallback=next_game_day` (only without
`date`) resolves the day through the same rules as Get Slate; the response is otherwise unchanged. The
optional `season` selects the Evidence season every composed Matchup reads, as
on [Get Matchup](#get-matchup) and [Get Slate](#get-slate)
(crf04/statsplus#330): the Slate passes its own, so a Target fit under a Slate
game reads the same Matchup that game opens. Absent, the Published Season is
read as before. A season that is not offered is `503 season_unavailable`, one
after a Slate game's own season is `400 season_after_game`, and a selection
adds `season_context` (`{selected_season, published_season}`). The
response echoes the resolved `slate_date`. Each composed Matchup comes from the
shared Matchup cache described under [Get Slate Edges](#get-slate-edges).
It also carries one shared [`provenance`](#response-provenance) block for
the whole response.

The request makes no NBA, PBP, or DFS call. It composes the Slate for the date
and, for each game one of the caller's opponents plays, the same stored Matchup
document [Get Matchup](#get-matchup) serves -- read once per game however many
Targets name the teams in it, and never read at all for a game no Target names.
Every per-slice share, thin flag, posted-markets list, injury badge,
participant status, defense-sheet value, and player ordering below is therefore
the Matchup's own value for that game, including which evidence named that
game's players.

`targets` lists **live** Targets -- the opponent plays that date -- before
**idle** ones, each group keeping the newest-first order of `GET
/api/user/targets`.

```json
{
  "success": true,
  "slate_date": "2026-01-16",
  "targets": [
    {
      "target": {
        "id": 7,
        "opponent": "OKC",
        "title": "OKC vs Corner 3 ≥ 40%",
        "note": "Leaks corner threes",
        "qualifiers": [
          {
            "base": "shot_zones",
            "slice_key": "Corner 3",
            "comparator": "at_or_above",
            "threshold": 0.4
          }
        ],
        "created_at": "2026-09-05T12:00:00+00:00",
        "updated_at": "2026-09-05T12:00:00+00:00"
      },
      "game": {
        "game_id": "0022500584",
        "scheduled_at": "2026-01-17T00:30:00+00:00",
        "status": { "state": "scheduled", "label": "Scheduled" },
        "opponent": {
          "team_id": 1610612760,
          "tricode": "OKC",
          "name": "Oklahoma City Thunder"
        },
        "opposing_team": {
          "team_id": 1610612747,
          "tricode": "LAL",
          "name": "Los Angeles Lakers"
        },
        "away": {
          "team_id": 1610612747,
          "tricode": "LAL",
          "name": "Los Angeles Lakers"
        },
        "home": {
          "team_id": 1610612760,
          "tricode": "OKC",
          "name": "Oklahoma City Thunder"
        }
      },
      "stat_columns": ["3PA", "3PA/36", "PTS", "PTS/36"],
      "context": [
        {
          "base": "shot_zones",
          "slice_key": "Corner 3",
          "label": "Corner 3",
          "availability": {
            "season": { "status": "available", "unavailable_reason": null },
            "last_15": { "status": "available", "unavailable_reason": null }
          },
          "metrics": [
            {
              "key": "Corner 3:FGA",
              "label": "Corner 3 FGA",
              "markets": ["FGA", "FG3A"],
              "opponent": {
                "season": {
                  "allowed_per_48": 21.0,
                  "percent_vs_league_average": 5.0,
                  "sigma_deviation": 0.5,
                  "rank": 4
                },
                "last_15": {
                  "allowed_per_48": 23.0,
                  "percent_vs_league_average": 6.0,
                  "sigma_deviation": 0.33,
                  "rank": 2
                }
              },
              "league": {
                "season": { "average_allowed_per_48": 20.0, "sigma": 2.0 },
                "last_15": { "average_allowed_per_48": 22.0, "sigma": 2.5 }
              }
            }
          ]
        }
      ],
      "availability": {
        "status": "available",
        "source": "player_pool",
        "context": "posted_markets",
        "unavailable_reason": null
      },
      "players": [
        {
          "canonical_id": 2544,
          "name": "LeBron James",
          "team_id": 1610612747,
          "tricode": "LAL",
          "posted_markets": ["PTS", "3PM"],
          "injury_badge_ref": "nba_official:2026-01-02:SAS@LAL:lebronjames",
          "season_scoring": 25.4,
          "season_averages": { "3PA": 6.1, "3PA/36": 6.3, "PTS": 25.4, "PTS/36": 26.4, "...": null },
          "lines": { "prizepicks": { "FG3A": 5.5 }, "underdog": { "FG3A": 6.5 } },
          "line_prices": { "underdog": { "FG3A": { "over": 105, "under": -135 } } },
          "last_five_games": [
            { "game_id": "0022500570", "game_date": "2026-01-14", "value": 7.0 },
            { "game_id": "0022500551", "game_date": "2026-01-12", "value": 4.0 }
          ],
          "thin": false,
          "shares": [
            {
              "base": "shot_zones",
              "slice_key": "Corner 3",
              "share": 0.42,
              "league_average_share": 0.2
            }
          ]
        }
      ]
    },
    {
      "target": {
        "id": 8,
        "opponent": "MIA",
        "title": "MIA vs Transition ≥ 20%",
        "note": null,
        "qualifiers": [
          {
            "base": "play_types",
            "slice_key": "Transition",
            "comparator": "at_or_above",
            "threshold": 0.2
          }
        ],
        "created_at": "2026-09-04T12:00:00+00:00",
        "updated_at": "2026-09-04T12:00:00+00:00"
      },
      "game": null,
      "context": [],
      "availability": {
        "status": "unavailable",
        "source": null,
        "context": null,
        "unavailable_reason": "opponent_idle"
      },
      "players": []
    }
  ]
}
```

`target` is the same item `GET /api/user/targets` returns, derived title
included.

`game` is `null` exactly when the opponent is idle that date. Otherwise it
names the game, its tip time, its Slate status, the `opponent` the Target aims
at, and the `opposing_team` whose Player Pool `players` is filtered from.
`status` is the Slate card's own, so a postponed or final game is reported as
such rather than folded into the idle group.

The same two teams also appear as `away` and `home`, in the same
`{team_id, tricode, name}` shape and taken from the same Slate event, so a
client can print the Slate's `AWAY @ HOME` convention without knowing which
side the Target aims at. Exactly one of `away`/`home` equals `opponent` and the
other equals `opposing_team`; which way round depends on where the opponent is
playing, so neither pair can be derived from the other.

`context` is one entry per Qualifier of every kind, in the Target's own Qualifier order
(a Position or Average entry has `slice_key`, `label` and `availability` null and `metrics` empty), and
is empty for an idle Target -- a Defense Sheet window is read for a game, and
an idle opponent has none. Each entry carries every Defense Sheet row for that
Base and slice, with the opponent's window values, the league's, and the
`league.surface_availability[base][window]` state that governs them. When that
state is not `available`, the window value is `null` exactly as it is on
[Get Matchup](#get-matchup); exact Synergy play types therefore always report
`unavailable/provider_window_unsupported` and a `null` `last_15`, and a
completed game whose Last-15 window was never snapshotted reports its own
state there while its Season window still reads. Row `key`, `label`, and
`markets` are the Matchup's.

`availability` is the status of whatever named the opposing side's players, so
an empty `players` is never mistaken for "nobody qualifies". It repeats the
Matchup's own Participants section, with `source` restated in the
`experience.player_source` vocabulary that route uses:

- `player_pool` -- a scheduled game, resolved against the stored Player Pool.
  `player_pool_unavailable` when no stored pool player belongs to the game.
- `game_logs` -- a Historical Matchup, resolved against the canonical game-log
  participants the Matchup detail page lists for that completed game, so the
  two surfaces agree about the same game on the same date.
  `game_logs_incomplete` or `no_game_log_rows` when that evidence is not
  there.
- `null` with `opponent_idle` -- the opponent does not play on the viewed
  date, so no evidence named participants at all.

`players` is the opposing participants meeting **every** Qualifier, in the
Matchup's own order (Season scoring descending, canonical id breaking ties).
`players` is always empty when `availability.status` is not `available`.

- Comparators are inclusive on the player's Season Diet `share` for the slice:
  `at_or_above` is `share >= threshold` and `at_or_below` is
  `share <= threshold`.
- A player with no stored fact for a Qualifier's slice does not fit: an absent
  share is unjudged, not a share of zero.
- A Position Qualifier fits a player whose Position is one of its groups; a
  player with no Position never fits. An Average Qualifier is judged on the
  player's Regular Season log; a player with none does not fit. A player whose
  season is under the Matchup's minimum number of games is flagged `thin`, as a
  thin Diet is, and kept.
- `position` on every player is `"Guard"`, `"Wing"`, `"Big"` or `null`.
- `shares` is one entry per Qualifier of every kind, in the Target's Qualifier
  order, holding the player's Season `share` for that slice and its
  `league_average_share` (unthresholded Matchup values). A Position or Average
  entry is `{base, slice_key: null, share: null, league_average_share: null}`.
- `thin` is the Matchup's own `diet_thin` verdict for the Bases this Target's
  Qualifiers name, so the flag here and the flag there are one value. It is
  `true` when **any** named Base is thin, since a fit resting on one unusable
  Base is no better than the Base. See `diet_thin` under
  [Get Matchup](#get-matchup) for what makes a Base thin. A thin player is
  flagged, never removed, so this list never disagrees with the Matchup about
  who is in the game.
- `stat_columns` (on every Target, live or idle) is the Target's saved
  `stat_preferences.columns`, else the [Backtest](#backtest-one-target-over-the-season-to-date)
  default `stat_columns`; its grading stat is the saved `graded_by`, else the
  first column.
- `season_averages` holds the player's Regular Season average for every Target
  stat catalogue key, computed as the Backtest computes a season value, so a
  fit can show whichever stat its Target is graded by. A value is `null`
  without a season log, and a play-by-play code's is `null` without a
  play-by-play game. A client reading an older response with neither field
  shows `season_scoring`. The log, like each `position`, is the Evidence season
  the Matchup rows were composed in (the selected `season`), not `as_of.season`,
  which names the Published Season, and it is read from the same capture as the
  game's Matchup: a past game of an Unpublished Season reads as of its tip.
- `lines` and `line_prices` (crf04/statsplus#423) are the Matchup row's own
  `lines` and `line_prices` cut to the market the grading stat is posted in
  (`3PA` is posted as `FG3A`, `SB` as `STKS`), every provider kept: a client picks the majority
  line and the best price as the Matchup's posted-line picker does. Both are
  `{}` when no provider posts that market, including any `/36` or `%` grading
  stat.
- `last_five_games` is the grading stat in the player's last five Regular
  Season games of the same log as `season_averages`, newest first, each
  `{game_id, game_date, value}`; `value` is `null` where the stat has nothing
  to divide by. It is `[]` without a season log and for a completed game,
  whose Matchup withholds its rows' recent games. A client reading an older
  response without these three fields shows no line and no games.
- `posted_markets`, `injury_badge_ref`, and `season_scoring` are the Matchup's
  values for the same player, so the two surfaces agree. A game-log
  participant has no posted markets, so `posted_markets` is `[]` and
  `injury_badge_ref` is `null` for a completed game, exactly as on
  [Get Matchup](#get-matchup).

`401 authentication_required` for an unauthenticated caller. An account with no
Targets is `200` with an empty `targets` list, not an error.

#### Backtest one Target over the season to date

```http
GET /api/user/targets/7/backtest?season=2025-26
Authorization: Bearer <firebase-id-token>
```

Reports the season one Target has already had: every player **league-wide**
whose current-season Diet meets every Qualifier and is not thin, with their
games against that Target's opponent this season and their own season per-game
averages over the same columns. It is a separate read from
[Resolve](#resolve-every-target-against-one-slate-date) so the Slate stays
cheap -- the league-wide game-log scan only runs when a reader expands a
Target.

The request makes no NBA, PBP, or DFS call. A Target has no season of its
own; each request reads exactly one season, echoed as `season`, and says why
in `season_reason`:

| `season` query | Season read | `season_reason` |
| --- | --- | --- |
| absent | the player Diets' Serving Season | `default` |
| `2025-26` or `2026-27` | that season | `requested` |
| anything else, including `2024-25` or an empty value | none: `400 invalid_input`, `"season must be 2025-26 or 2026-27."` | -- |

A Backtest reads exactly one of the two supported seasons, `2025-26` and
`2026-27`. Without `season` it reads the Serving Season of the player Diets
(crf04/statsplus#304): the season before the published one while any Diet
stream still serves it, else the published season. Before a Season Cutover
that is `2025-26`; after it, `2025-26` until the Diets' Readiness Rule holds,
then `2026-27`.
Clients deployed before this rule may still see the retired `season_reason`
values `published` and `fallback_no_games` from an older deployment; this one
never sends them.

The **published season** is the `NBA_CURRENT_SEASON` pin when the deployment
sets one, else the season of the active `player_game_logs` Publication. It is
reported as `published_season` and decides where the requested season's
Publications are read from; without `season`, the Diets' Serving Season is
taken relative to it. A trailing Diet's previous-season Publication is never
read as the published season's: a requested published season whose Diets
still trail is `season_unavailable`.

A season other than the published one is read entirely from its **retained**
Publications, whatever the live pointers name: for each Backtest stream (`player_game_logs`,
`exact_shot_zones`, `grouped_shot_types`, `player_assist_locations`,
`synergy_play_types`), the latest activation of that season a rollback or
corrected evidence has not revoked and a restore has not retired. Its
Generation is therefore fixed until one of those rows is revoked. Shares,
games, season averages, thin-sample checks, and league baselines all come from
that season; seasons are never mixed, and nothing about today's players is
implied. The **published season** reads each stream's live pointer when it
names that season, and that stream's retained Publication otherwise -- a pin
set behind the live pointer, or one stream activating a new season before the
others.

A requested season **after** the published one, before its game logs activate
(`2026-27` while `2025-26` is published), reads as an Unpublished Season
(crf04/statsplus-backend#625): every Backtest stream's held candidate, judged
by the Season Cutover's own per-publication checks, with its ledger lineage
re-judged on every read. No Readiness Rule applies, so a Backtest reads the
Diets however few games each team has played, and a player with one game can
fit a Diet or Average Qualifier (crf04/statsplus#386). It is
served only when every
Backtest stream's candidate serves that season; a stream that trails (still on
`2025-26`), has no candidate, or whose candidate fails its checks is
`503 season_unavailable` naming it, so 2026-27 logs are never read with
2025-26 Diets. Each candidate serves at its own cutoff, so a Diet can trail
the game logs it is read with; the body (and the Draft Target preview's) adds
`lagging_inputs`, present only on this read, listing each such Diet in stream
order, `[]` when none trails (crf04/statsplus#386):

```json
"lagging_inputs": [
  {
    "stream_key": "grouped_shot_types",
    "coverage_cutoff": "2026-10-26T04:00:00+00:00",
    "game_log_cutoff": "2026-10-29T04:00:00+00:00"
  }
]
```

The result cache keys this read on the candidates it read and on its one-game
floor, so a newer candidate is a new entry, a withdrawn one is refused before
any entry is read, and no entry computed at another floor is served. The
default season is unchanged by held candidates.

If any Backtest stream has no readable Publication for the season in
either place -- none exists, or the one that exists cannot be read (corrupt,
unauthorised, or missing its projection) -- the request fails with
`503 season_unavailable` naming the stream, never an empty `players` list:

```json
{
  "error": {
    "code": "season_unavailable",
    "message": "The 2025-26 season is unavailable: no retained grouped_shot_types Publication can be read.",
    "details": {
      "season": "2025-26",
      "published_season": "2026-27",
      "stream": "grouped_shot_types"
    }
  }
}
```

`details.season` is the season the request resolved (requested or default),
`details.published_season` the published season it was resolved against, and
`details.stream` the first unavailable stream. A requested `2026-27` with no
readable Publication or serving candidate -- before its first composition, for
example -- is this `503`, never an empty Backtest.

Every successful Backtest body also carries `published_season`, the season
`season` was resolved against, so a client can tell a read of the published
season from a retained one without a second request.

```json
{
  "success": true,
  "target": {
    "id": 7,
    "opponent": "OKC",
    "title": "OKC vs Corner 3 ≥ 40%",
    "note": "Leaks corner threes",
    "qualifiers": [
      {
        "base": "shot_zones",
        "slice_key": "Corner 3",
        "comparator": "at_or_above",
        "threshold": 0.4
      }
    ],
    "created_at": "2026-09-04T12:00:00+00:00",
    "updated_at": "2026-09-04T12:00:00+00:00"
  },
  "season": "2025-26",
  "season_reason": "requested",
  "published_season": "2026-27",
  "proxy": "Outcomes are box-score proxies for the Qualifier slices, not slice-level results. Base columns are whole-game box-score stats, and /36 columns are derived from minutes. A Corner 3 Qualifier therefore reads as points and three-point attempts rather than as corner threes.",
  "stat_columns": ["PTS", "PTS/36", "3PA", "3PA/36"],
  "summary": {
    "players": 1,
    "games": 2,
    "columns": {
      "PTS": {"mean_difference": 1.0, "over_average_share": 0.5},
      "PTS/36": {"mean_difference": 1.058824, "over_average_share": 0.5},
      "3PA": {"mean_difference": 0.5, "over_average_share": 0.5},
      "3PA/36": {"mean_difference": 0.529412, "over_average_share": 0.5}
    }
  },
  "players": [
    {
      "canonical_id": 2544,
      "name": "LeBron James",
      "team_id": 1610612747,
      "tricode": "LAL",
      "season_scoring": 25.0,
      "shares": [
        {
          "base": "shot_zones",
          "slice_key": "Corner 3",
          "share": 0.42,
          "league_average_share": 0.2,
          "diet_season": "2025-26"
        }
      ],
      "season_averages": {"PTS": 25.0, "PTS/36": 26.470588, "3PA": 6.0, "3PA/36": 6.352941},
      "games": [
        {
          "game_id": "0022500584",
          "game_date": "2026-01-16",
          "matchup": "LAL vs. OKC",
          "minutes": 34.0,
          "stats": {"PTS": 30.0, "PTS/36": 31.764706, "3PA": 8.0, "3PA/36": 8.470588}
        },
        {
          "game_id": "0022500120",
          "game_date": "2025-11-03",
          "matchup": "LAL @ OKC",
          "minutes": 34.0,
          "stats": {"PTS": 22.0, "PTS/36": 23.294118, "3PA": 5.0, "3PA/36": 5.294118}
        }
      ]
    }
  ]
}
```

`target` is the same item `GET /api/user/targets` returns, derived title
included.

`proxy` is always present and always says the same thing: no per-game shot-zone
or play-type evidence exists, so a Qualifier's slice is measured through
box-score markets. Read `"PTS": 30` as thirty points, never as thirty corner
threes.

`stat_columns` is the union of the approved default columns for each
Qualifier, deduplicated and in the Target's own Qualifier order. An Average
Qualifier adds its own stat when the Backtest can read it per game (the box
score markets and their `/36` rates); a Target with no column that way
(a Position-only Target, or an Average on `FG%`) shows `PTS` and `PTS/36`.
`season_averages` and every game's `stats` carry exactly these columns, in this
order. The first column is what a Target with no saved `stat_preferences` is
graded by, so a shot slice's own attempts lead; a play type leads with points.

The defaults are selected by Qualifier family. Season `/36` values use the
player's all-season totals divided by total minutes, multiplied by 36. A
game's `/36` values use that game's minutes; zero or missing minutes yield a
`null` game per-36 value, and zero or missing season minutes yield a `null`
season per-36 value. `FG2A` is the governed two-point-attempt component,
derived from `FGA - 3PA`, `FG2M` the two-point makes, derived from
`FGM - 3PM`, and `3PA` is the Target display spelling for governed `FG3A`:

| Qualifier base | Default columns | Example |
| --- | --- | --- |
| `shot_zones` | the zone's attempts | two-point -> `FG2A`, `FG2A/36`, `PTS`, `PTS/36`; three-point -> `3PA`, `3PA/36`, `PTS`, `PTS/36` |
| `play_types` | the play's box score | `Transition` -> `PTS`, `FGA`, `PTS/36`, `FGA/36` |
| `shot_types` | the shot type's attempts | `Catch and Shoot` -> `FGA`, `FGA/36`, `PTS`, `PTS/36` |
| `assist_locations` | the slice's assists | `Corner3Assists` -> `AST`, `AST/36` |
| `season_average` | the averaged stat itself, where readable per game | `3PA` -> `3PA`; `3PA/36` -> `3PA/36` |
| `position` | none | `PTS`, `PTS/36` when no other Qualifier names columns |

`summary` reduces every game listed below to one line per stat column, so the
number that moves when a threshold moves is one glance away and the saved
detail and the [Lab](#preview-a-draft-target) show the same figure:

- `players` and `games` count the listed players and the games listed under
  them. A game two listed players both played counts once per player, since
  each row is one player's evidence.
- `columns` has one entry per `stat_columns` entry, in the same order.
  `mean_difference` is the mean of (game stat − that player's
  `season_averages` value) over every listed game, and `over_average_share`
  is the share of those games **at or above** the average -- a game exactly
  on the average counts, as both comparators are inclusive. Above, LeBron's
  30 and 22 against a 25.0 average give `(5 − 3) / 2 = 1.0` and one game of
  two over; his 8 and 5 three-point attempts against 6.0 give `0.5` and one
  game over. Per-36 differences use the same weighted season baseline.
- Both values are `null` when no game is listed, or when no listed game has a
  non-null game value and season baseline for that column: missing evidence is
  not a difference of zero.

`players` holds the qualifying players in the Matchup's own order -- Season
scoring descending, canonical id breaking ties.

- Players are drawn from the **whole league**, not from one team. A player is
  listed only if they have actually played the opponent this season, so
  `games` is never empty.
- Comparators are inclusive on the player's Season Diet `share` for the slice,
  and every Qualifier has to be met, exactly as under
  [Resolve](#resolve-every-target-against-one-slate-date). A player with no
  stored fact for a Qualifier's slice does not fit.
- **Thin-diet players are excluded**, which is where the backtest differs from
  resolution. The verdict is the same `diet_evidence_thin` rule, asked of each
  Base a Qualifier names; resolution flags such a player and keeps them so its
  list agrees with the Matchup about who is in tonight's game, while the
  backtest drops them, because a season-long production claim resting on an
  unusable Diet is worse than no claim. See `diet_thin` under
  [Get Matchup](#get-matchup) for what makes a Base thin. An Unpublished
  Season read (below) applies the rule with a one-game minimum instead of
  `MATCHUP_SCORE_MIN_GAMES`: a reader who chose that season judges each
  player's sample from `season_games` (crf04/statsplus#386). The volume
  floors still apply.
- **A thin Diet falls back to last season's** (crf04/statsplus#417). On a
  `2026-27` Backtest, a Diet Qualifier whose Base has no share for the slice
  this season, or whose Base is thin this season, is judged on the player's
  `2025-26` Diet for that Base instead: its shares, `league_average_share`,
  Regular Season log and thin rule, read where a `2025-26` Backtest would read
  them and never mixed with this season's. The fallback is decided per Base,
  so one player's Qualifiers can read different seasons. A share that exists,
  is not thin and fails the comparator never falls back, and a player missing
  or thin in both seasons is left out. Games, `season_averages`,
  `season_games`, and Average and Position Qualifiers stay on the Backtest
  season. A `2025-26` Backtest has no fallback season. If `2025-26` cannot be
  read, a `2026-27` Backtest judges its own season alone rather than failing.
- A Position Qualifier lists only players whose Position is one of its
  groups. A player with no Position never fits, and `summary.players_without_position`
  (present only when the Target holds a Position Qualifier) counts the players
  who met every other Qualifier but were left out for that reason. Positions
  are read from the athlete catalog for the Backtest's own season.
- An Average Qualifier is judged on the player's whole Regular Season (not only
  the games against this opponent), and a player whose season is under the
  Matchup's minimum number of games is left out under the same thin rule as a
  Diet share, one game on an Unpublished Season read. A Target with no Diet Qualifier reads no Diet at all.
- `shares` is one entry per Qualifier of every kind, in Qualifier order, with
  the player's Season `share` and `league_average_share` for a Diet slice and
  `diet_season`, the season both were read from: the Backtest season, or
  `2025-26` for a fallback share. A Position or Average entry has nulls for all
  four.
- `position` on every player is `"Guard"`, `"Wing"`, `"Big"` or `null`.
- Identity (`name`, `team_id`, `tricode`) is the player's identity **as of the
  most recent game against this opponent**, not necessarily their current team:
  a trade after that meeting is not reflected here. `season_scoring` is their
  Season rate.
- `games` are the player's **Regular Season** games against this opponent this
  season, newest-first, each with its `game_id`, `game_date`, `matchup`,
  `minutes`, and the `stat_columns`. Playoff games are excluded because
  `season_averages` is a Regular Season rate, and a playoff line read against a
  regular-season baseline compares two different populations. `matchup` uses
  the game-time identity, so a mid-season trade cannot rewrite who a player
  suited up for that night.

`players` is `[]` when nobody qualifies and when nobody has faced the opponent
yet; the two are not distinguished, because a player with no games has nothing
to backtest. It is also `[]` on a deployment carrying no stored Player Diet at
all -- the demo database, which has no Diet schema -- since no player has a
share for any slice there and so nobody fits. That is an accurate empty list
rather than a suppressed one; no Diet evidence exists to be withheld.

`401 authentication_required` for an unauthenticated caller.
`404 resource_not_found` for an id that does not exist or belongs to another
account -- foreign ids are never reported as `403`. `400 invalid_input` for a
`season` other than `2025-26` or `2026-27`, and `503 season_unavailable` as
above.

**Cache.** A season read from live pointers is cached under its pointer
generation. A `2026-27` entry for a Target with a Diet Qualifier is also keyed
on the identity of the `2025-26` Publications its fallback reads and the thin
floors `2025-26` is judged under, so a republished or revoked `2025-26` Diet,
or a changed floor, is never served from an older entry. A season read entirely from retained Publications -- always a
season other than the published one -- is cached under the season and its retained history-row
ids, so nightly publications of the published season leave its entry valid and
revoking one of its rows invalidates it. A published season read partly live
and partly retained is computed and not cached (`targets_cache` is `bypass`).
A hit is served only after the same pointer-only availability check the
batch makes -- on the live Publication or the retained one, wherever the
season is read -- and is keyed on the Publications that check read, so a
season whose Publication has become unreadable is `503 season_unavailable`
even with a warm entry, and a revocation or pointer move landing after the
check cannot select an entry for a Publication the request did not check. `season_reason` is
the request's own: the season's entry serves a request that named it and one
that defaulted to it.

#### Backtest every Target

```http
GET /api/user/targets/backtests
Authorization: Bearer <firebase-id-token>
```

Returns, in one request, every one of the caller's
[Backtests](#backtest-one-target-over-the-season-to-date) already held in the
per-Target result cache for the current Publication generation. It never
computes a Backtest: a Target that is not cached comes back `uncached`, and the
client reads it through `GET /api/user/targets/<id>/backtest` as before. It
covers all of the caller's Targets and takes one optional query parameter,
`season`, with exactly the single route's values and default; the season is
resolved once and every item is read in it. The path never
reaches `/api/user/targets/<id>`, whose id only matches integers.

```json
{
  "success": true,
  "season": "2025-26",
  "season_reason": "default",
  "published_season": "2026-27",
  "backtests": [
    {
      "target_id": 9,
      "status": "error",
      "error": {
        "code": "operation_failed",
        "message": "Failed to backtest the target."
      }
    },
    {"target_id": 8, "status": "uncached"},
    {
      "target_id": 7,
      "status": "ok",
      "backtest": {
        "target": {"id": 7, "opponent": "OKC", "title": "OKC vs Corner 3 ≥ 40%", "...": "..."},
        "season": "2025-26",
        "season_reason": "default",
        "published_season": "2026-27",
        "proxy": "Outcomes are box-score proxies for the Qualifier slices, ...",
        "stat_columns": ["PTS", "PTS/36", "3PA", "3PA/36"],
        "summary": {"players": 1, "games": 2, "columns": {"...": "..."}},
        "players": [{"canonical_id": 2544, "name": "LeBron James", "...": "..."}],
        "games_considered": {"played": 2, "kept": 2}
      }
    }
  ]
}
```

- `season`, `season_reason` and `published_season` are the request's resolved
  season, why, and the published season, as on the single route, and every
  `ok` item's Backtest echoes all three.
- `backtests` has one item per Target, in the order
  [`GET /api/user/targets`](#targets) lists them (newest first), each naming
  its `target_id`.
- `status: "ok"` carries `backtest`: exactly the body
  `GET /api/user/targets/<id>/backtest` returns for that Target, minus
  `success` -- the same keys in the same order, including `games_considered`.
- `status: "uncached"` means the result cache holds no entry for that Target in
  the current generation, or the cache is unavailable (disabled, no Redis, a
  failed generation read, or a Redis read error). Read that Target through the single route, which computes
  and caches it; the next batch then returns it `ok`.
- `status: "error"` isolates a failure to that Target in the standard
  `{code, message}` shape, so one failing Target never blanks the others.
  Today the only such failure is a stored entry that cannot compose a body,
  reported as `operation_failed`, `"Failed to backtest the target."`.
- The generation pointer is read once and every Target is looked up under it,
  so the `ok` items never mix generations.

**Why cache-only.** A version that computed misses inside the batch did so one
after another, and on a cold cache measured about 3.5 to 3.8 times slower than
the page's four concurrent single reads. Serving only hits keeps the batch a
strict improvement: a warm list costs one request, and a cold list costs one
cheap request plus exactly the previous per-Target reads.

**Cache.** Each lookup uses the single route's key and invalidation, so an
entry the single route files is a hit here. The request log's `targets_cache`
is `hit` when every item is `ok`, `miss` when any is `uncached`, and `-` when
there are no Targets or the cache is disabled or its generation read failed.

**Empty state.** A caller with no Targets gets `200` with `"backtests": []`.

**Errors.** `401 authentication_required` for an unauthenticated caller.
`400 invalid_input` for a `season` outside the two readable seasons, and
`503 season_unavailable` when a Backtest stream has no Publication for the
resolved season, live or retained, exactly as on the single route. The check
reads pointers and history only, and runs even when the cache is off.
Otherwise only a failure to read the caller's Target list fails the whole
request, with the standard error shape: `500 operation_failed`, `"Failed to
backtest the targets."`. A failed generation read is treated like a disabled cache: every
item is `uncached` and `targets_cache` is `-`, so the page degrades to the
per-Target reads instead of failing.

**Compatibility.** The single-Target route is unchanged and remains the Target
detail page's read and the read for every `uncached` item. A client deployed
ahead of this route gets `404` for the path and can fall back to the per-Target
route for every Target.

#### Preview a Draft Target

```http
POST /api/user/targets/preview
Authorization: Bearer <firebase-id-token>
Content-Type: application/json

{
  "opponent": "OKC",
  "qualifiers": [
    {
      "base": "shot_zones",
      "slice_key": "Corner 3",
      "comparator": "at_or_above",
      "threshold": 0.4
    }
  ],
  "note": "Leaks corner threes",
  "season": "2025-26"
}
```

Evaluates a **Draft Target** -- one the caller has not saved, and may never
save -- exactly as the saved reads would. The body is the `POST
/api/user/targets` body and is validated by the same rules, with the same
`400 invalid_input` messages, but nothing is stored, and neither the
per-account cap of 50 nor the duplicate rule applies: both are conflicts
between a write and the rows already held, and a preview is not a write. The
account's Targets are unchanged after any number of previews.

The optional body field `season` takes exactly the values, default, and
errors of the single Backtest's `season` query parameter. Only an omitted
`season` applies the default; a present one must be a season string, so
`"season": null` or any other non-string is `400 invalid_input`. A defender
Condition is validated against the season the preview reads: the defender
must have played for the opponent in **that** season. Saving a Target
validates its defender in the default season, the one its saved Backtest
reads, unless the create body carries the same optional `season`, which
`POST /api/user/targets` accepts with the same rules and uses only for that
validation: it is not stored and not returned.

The response is the [Backtest](#backtest-one-target-over-the-season-to-date)
shape for the draft plus `today` and one shared
[`provenance`](#response-provenance) block (omitted from the example below):

```json
{
  "success": true,
  "target": {
    "opponent": "OKC",
    "title": "OKC vs Corner 3 ≥ 40%",
    "note": "Leaks corner threes",
    "qualifiers": [
      {
        "base": "shot_zones",
        "slice_key": "Corner 3",
        "comparator": "at_or_above",
        "threshold": 0.4
      }
    ]
  },
  "season": "2025-26",
  "season_reason": "requested",
  "published_season": "2025-26",
  "proxy": "Outcomes are box-score proxies for the Qualifier slices, not slice-level results. Base columns are whole-game box-score stats, and /36 columns are derived from minutes. A Corner 3 Qualifier therefore reads as points and three-point attempts rather than as corner threes.",
  "stat_columns": ["PTS", "PTS/36", "3PA", "3PA/36"],
  "summary": {
    "players": 1,
    "games": 2,
    "columns": {
      "PTS": {"mean_difference": 1.0, "over_average_share": 0.5},
      "PTS/36": {"mean_difference": 1.058824, "over_average_share": 0.5},
      "3PA": {"mean_difference": 0.5, "over_average_share": 0.5},
      "3PA/36": {"mean_difference": 0.529412, "over_average_share": 0.5}
    }
  },
  "players": [
    {
      "canonical_id": 2544,
      "name": "LeBron James",
      "team_id": 1610612747,
      "tricode": "LAL",
      "season_scoring": 25.0,
      "shares": [
        {
          "base": "shot_zones",
          "slice_key": "Corner 3",
          "share": 0.42,
          "league_average_share": 0.2,
          "diet_season": "2025-26"
        }
      ],
      "season_averages": {"PTS": 25.0, "PTS/36": 26.470588, "3PA": 6.0, "3PA/36": 6.352941},
      "games": [
        {
          "game_id": "0022500584",
          "game_date": "2026-01-16",
          "matchup": "LAL vs. OKC",
          "minutes": 34.0,
          "stats": {"PTS": 30.0, "PTS/36": 31.764706, "3PA": 8.0, "3PA/36": 8.470588}
        },
        {
          "game_id": "0022500120",
          "game_date": "2025-11-03",
          "matchup": "LAL @ OKC",
          "minutes": 34.0,
          "stats": {"PTS": 22.0, "PTS/36": 23.294118, "3PA": 5.0, "3PA/36": 5.294118}
        }
      ]
    }
  ],
  "today": {
    "game": {
      "game_id": "0022500584",
      "scheduled_at": "2026-01-17T00:30:00+00:00",
      "status": { "state": "scheduled", "label": "Scheduled" },
      "opponent": {
        "team_id": 1610612760,
        "tricode": "OKC",
        "name": "Oklahoma City Thunder"
      },
      "opposing_team": {
        "team_id": 1610612747,
        "tricode": "LAL",
        "name": "Los Angeles Lakers"
      },
      "away": {
        "team_id": 1610612747,
        "tricode": "LAL",
        "name": "Los Angeles Lakers"
      },
      "home": {
        "team_id": 1610612760,
        "tricode": "OKC",
        "name": "Oklahoma City Thunder"
      }
    },
    "fit_count": 1
  }
}
```

`target` echoes the validated draft as `GET /api/user/targets` would list it
-- canonical tricode, derived title, trimmed note -- with no `id`,
`created_at`, or `updated_at`, because there is no row. `season`, `proxy`,
`stat_columns`, `summary`, and `players` are exactly what the saved Backtest
returns for a Target with the same opponent and Qualifiers: the same
league-wide scan, the same thin exclusion, the same one Publication snapshot.
Saving the draft and expanding its Backtest shows the same numbers.

`today` says whether the draft fires on the **current** ET Slate Date; there is
no date parameter, and the evaluation is season to date.

- `null` when the preview reads a season before `published_season`
  (requested or default), or a published season any of whose streams was read
  retained: neither is the Generation tonight's
  Matchup is in, and the preview never pairs it with a second capture. The
  next season, read Unpublished (`2026-27` while `2025-26` is published), is
  tonight's season: its one capture holds the Matchup's streams' candidates
  too, so its `today` counts tonight's players on that season
  (crf04/statsplus-backend#727).
- `null` when the opponent has no game today.
- Otherwise `game` is the resolve response's game object, and `fit_count` is
  the number of opposing participants meeting every Qualifier by the
  [Resolve](#resolve-every-target-against-one-slate-date) rule -- inclusive
  comparators, an absent share never fits, and a thin player is **counted**,
  as resolve lists them. It is `0` with a non-null `game` when nobody fits,
  and likewise when the game's participants are unavailable, since resolve
  lists nobody then either.

The request makes no NBA, PBP, or DFS call and writes nothing. It composes the
Backtest's seams and, for `today`, the Slate and that one game's Matchup, all
from **one** Publication snapshot -- the season's evidence and tonight's fit
count cannot come from two generations. The Matchup is composed with the
injury report **as stored**: where [Get Matchup](#get-matchup) may copy the newest stored
official report onto the game, a preview serves only what is stored on the game
or reports the section unavailable, so previewing writes nothing and starts no
collection. `401 authentication_required` for an
unauthenticated caller; the league-wide scan is not an open resource. Previews
are neither cached nor rate limited.



### League Diet Baselines

`GET /api/diet/baselines` requires Firebase bearer authentication (otherwise
`401 authentication_required` in the standard error envelope). It returns
`{season, captured_at, shares: {<base>: {<slice_key>: share}}}`. Every Qualifier
Base and slice is present. Shares are 0–1, or `null` when the Matchup cannot
establish a league baseline from the stored population. `captured_at` is the
latest Diet observation timestamp, or `null` without observations. The read
uses one Publication snapshot and the Matchup's baseline calculation; it
makes no provider calls. The immutable published facts supply the cached
source; no separate time-based response cache can outlive that generation.

### Target Conditions and Opponent Roster Minutes

Target create, PATCH, and preview accept nullable `conditions`:
`{"defender":{"player_id":99,"comparator":"under","minutes":20},"from":"2026-01-01","to":null,"player_minutes":10}`.
Each field may be null; omitted fields within the object are disabled. The
optional `player_minutes` field is an integer from 0 through 48 and is applied
with a strict greater-than comparison to each qualifying player's individual
game minutes. On PATCH, omitting the whole `conditions` field preserves the
existing object; submitting a `conditions` object replaces it. Omitted fields
within that object become null, so omitting `player_minutes` clears an existing
threshold; explicit null also clears it. List, resolve, backtest, and preview
echo the canonical object; legacy condition objects without the field remain
valid. The opponent remains fixed on PATCH.

Defender ids must occur on that opponent's Regular Season game logs for the
current season. Comparators are `under` (strict less than) and `at_least`
(inclusive); minutes must be an integer 0–48. Dates are ISO `YYYY-MM-DD`,
inclusive, and start must not follow end. Invalid input returns
`400 invalid_input` in the standard envelope.

Backtest and preview apply Conditions to the opponent's Regular Season games
before judging players. A defender absent from a game for this team contributes
zero minutes, including after a trade. Both reads add
`games_considered: {kept, played}` counting distinct opponent games, independent
of how many players fit. A saved Target and identical draft share evaluation.
When `player_minutes` is enabled, date and defender conditions still choose the
opponent games first, then each qualifying player's appearances in those games
are retained only when their minutes are finite and strictly greater than the
threshold. Players with no retained appearances are removed; `players[].games`,
the player and game counts, and summaries use the retained appearances.
Season totals and averages remain over the full Regular Season, while
`games_considered` remains the distinct opponent-game denominator before this
individual appearance filter. Resolution does not apply this condition because
future game minutes are unknown.
Resolve uses the Slate Date and the Matchup's stored availability evidence:
listed Out means zero minutes under the same comparator; unknown availability
passes the defender Condition. A game failing Conditions has no Fits; its game
identity is still shown. Thus `under 0` excludes an Out defender and
`at_least 0` includes him.

`GET /api/teams/<tricode>/season-minutes[?season=YYYY-YY]` requires Firebase
bearer auth and returns
`{season, season_reason, published_season, players:[{player_id,name,games_played,average_minutes}]}`.
The roster comes from the team's Regular Season game-time identity rows,
including players who have since left, ordered by average minutes descending
then player id. An empty season returns `players: []`; unknown team returns
`400 invalid_input`; unauthenticated calls return `401 authentication_required`.
It makes no provider calls.

The optional `season` query parameter takes exactly the
[Backtest](#backtest-one-target-over-the-season-to-date)'s values and
default, and the response's `season`, `season_reason` and `published_season`
mean what they mean there, so a defender is chosen from the roster of the
season the Backtest reads. The roster reads that season's game logs the way the
Backtest does: the live Publication when the pointer names the season, else
the retained one. A season other than `2025-26` or `2026-27` is
`400 invalid_input`; a season with no readable `player_game_logs` Publication
is `503 season_unavailable` with the details below.

The frontend endpoint catalogue and deterministic fixture are owned by the
linked frontend issues crf04/statsplus-frontend#101 (baselines) and #102
(Conditions and roster minutes), under crf04/statsplus#59.

### Target Stat Preferences and Complete Box Lines

Create, PATCH, and preview accept nullable `stat_preferences`:
`{"columns":["PTS/36","TS%"],"graded_by":"PTS/36"}`. Columns must be a
non-empty list from [the shared catalogue](contracts/target-stat-catalogue.json),
less its play-by-play codes, which are Average Qualifier stats only,
and the grading key must occur in the columns; invalid values return
`400 invalid_input`. Duplicate columns normalize to their first occurrence.
The exact uppercase keys use `/36` for per-36; `SB` denotes steals plus blocks.
List, resolve, backtest, and preview echo preferences, or null for legacy
Targets. PATCH preserves omitted fields, so changing preferences leaves
Qualifiers, Conditions, and note intact; explicit null clears preferences.
Backtest `stat_columns` uses the approved Qualifier defaults above even when a
Target has saved preferences; those preferences are stored and echoed for the
client to select. The complete game `line` and season totals remain available
so the client can derive custom combinations, per-36, and efficiency columns.

Backtest and preview add a `line` to every `players[].games[]`, containing
`points`, `rebounds`, `assists`, `field_goals_made`, `field_goals_attempted`,
`threes_made`, `threes_attempted`, `free_throws_made`, `free_throws_attempted`,
`steals`, `blocks`, `turnovers`, `offensive_rebounds`, `defensive_rebounds`,
`fouls`, and `minutes`. Each player carries `season_totals` with those same
fields summed over **all** their Regular Season log rows, across opponents
and teams, from the same publication snapshot. `season_games` counts those
same rows so the client can derive non-proxy per-game averages; a zero count
has no average. Conditions do not narrow these baseline totals.
Existing `stats`, `season_averages`, `stat_columns`, and `summary` retain their
proxy meanings unchanged. The shared catalogue mirror and fixture are aligned
with crf04/statsplus-frontend#103 by the coordination contract gate.

## Filtering Reference

### Opponent Filters

Common opponent filters include:

- Traditional: `OPP_PTS`, `OPP_REB`, `OPP_AST`, `OPP_STOCKS`, `OPP_FTA`, `OPP_TOV`, `OPP_BLK`, `OPP_STL`, `OPP_FG3M`, `OPP_FG3A`, `DRTG` (Defensive Rating: NBA.com's team `DEF_RATING`, highest first, from the `defensive_rating_season` publication; ranks nothing while that season has none)
- Shooting: `C&S PTS`, `C&S 3s`, `C&S 3A`, `PU PTS`, `PU 2s`, `PU 3s`, `Less Than 10 ft` (legacy `<10 Ft` is accepted and normalized)
- Play types: `PRBallHandler`, `PRRollMan`, `Transition`, `Isolation`, `Spotup`, `Cut`, `Handoff`, `OffScreen`, `Postup`, `OffRebound`, `Misc`

Ranking convention:

Each filter ranks all teams by one Season per-48 metric, highest value first
(`TeamFilterRanking._rank`), and the rank slices that list from either end
(`GameService._select_rank`):

- `rank_filter[]=5` keeps the 5 teams with the **highest** value of the metric.
- `rank_filter[]=-8` keeps the 8 teams with the **lowest** value of the metric.
- `rank_filter[]=11,20` keeps ranks 11 through 20 inclusive, rank 1 being the
  highest value. A range reaching past the last ranked team is clipped to it,
  so `21,30` on a filter that ranks 28 teams keeps ranks 21 through 28.

The sign says nothing about defensive quality on its own. For an allowed
metric such as `OPP_PTS`, the highest values are the weakest defenses, so "top
5 defenses by points allowed" is `-5`. Whether a high value is the tougher
defense depends on each metric, which is why the frontend labels ranks
"highest" and "lowest" rather than "best" and "worst".

Ties: teams with equal values are ordered by tricode (alphabetically) and each
holds its own consecutive rank, so a range boundary may fall inside a tie.

### Defense Sheet Row Filters

A `teams_against[]` entry of the form `sheet:<base>:<row key>` (#308) ranks
opponents by one Matchup Defense Sheet row, so a follow-up game-log query ranks
on exactly the metric the Matchup showed:

| `<base>` | Row keys (examples) |
| --- | --- |
| `play_types` | `PRBallHandler:PTS`, `Isolation:POSS`, `PRBallHandler:TOV`, `Isolation:FTT` (each play type with `PTS`, `POSS`, `TOV` and `FTT`; a Season Publication composed before #416 has no `TOV` or `FTT` rows, and a filter on one then ranks no opponent) |
| `shot_zones` | `Restricted Area:FGM`, `Mid-Range:FGA`, `Corner 3:FGM` (each governed zone with `FGM` and `FGA`) |
| `shot_types` | `Catch and Shoot:FG3M`, `Pullups:FG2A`, `Less Than 10 ft:FG2M` (each shot type with `FG2M`, `FG2A`, `FG3M`, `FG3A`, plus the derived `PTS`, e.g. `Catch and Shoot:PTS`, which ranks `2 x FG2M + 3 x FG3M`, the same order as the Sheet row and as the `C&S PTS` filter, and the derived `FGM` and `FGA`, e.g. `Pullups:FGA`, which rank `FG2M + FG3M` and `FG2A + FG3A`) |
| `assist_locations` | `Assists`, `Arc3Assists`, `Corner3Assists`, `AtRimAssists`, `ShortMidRangeAssists`, `LongMidRangeAssists` |
| `traditional` | `OPP_PTS`, `OPP_REB`, `OPP_AST`, `OPP_FGM`, `OPP_FGA`, `OPP_FG3M`, `OPP_FG3A`, `OPP_FTM`, `OPP_FTA`, `OPP_TOV`, `OPP_STL`, `OPP_BLK` (each ranks the per-48 allowed the Sheet row shows) |

The Matchup's `rebound_types` rows are not offered here: a `sheet:rebound_types:*`
entry is refused like any other unknown row.

`<row key>` is exactly a `defense_sheet[<base>][].key` from
`GET /api/games/matchup`; the backend resolves it through the same key and
publication-metric mapping the Sheet itself uses. The filter ranks the 30
opponents by that row's Season allowed per 48 (no denominator), highest first,
from the same Season publication the Sheet reads. It uses the ordinary ranking
convention and `rank_filter[]` forms above; URL-encode the spaces, for example
`teams_against[]=sheet%3Ashot_zones%3ARestricted%20Area%3AFGM&rank_filter[]=1,10`.

- **Relation to the Sheet rank.** The Sheet ranks ascending (1 = allows the
  fewest), so a team at Sheet Season rank `r` holds rank `31 - r` here.
- **Tie rule.** The Sheet gives the `m` teams tied at one value a shared
  competition rank `r`. Here they hold the distinct consecutive ranks
  `32 - r - m` through `31 - r` in tricode order, so only the last of them sits
  exactly at `31 - r`, and a `rank_filter[]` boundary inside that span keeps
  some of the tied teams and not others. Untied teams always hold `31 - r`.
- **Missing values.** A `sheet:` ranking has no denominator, so there is no
  per-team "no rate" exclusion as there is for the play-type filters. A row
  that any team lacks refuses the whole ranking (empty result), like an
  untrusted publication; the base's other rows still rank normally.
  Publication validation makes this unreachable for the NBA-owned bases
  (`play_types`, `shot_types`, `shot_zones`); it is possible for the
  ledger-owned bases (`assist_locations`, `traditional`). An untrustworthy or
  missing Season publication likewise ranks no team, so the filter resolves
  to an empty result, exactly like a named filter.
- **Errors.** An unknown base or row key returns `400` `invalid_input` whose
  `details` name `teams_against` and the submitted value (#145).
- **Named filters are unchanged.** For example, the `PRBallHandler` filter
  still ranks points per possession and `C&S PTS` still ranks `3 x FG3M +
  2 x FG2M`, while `sheet:play_types:PRBallHandler:PTS` and
  `sheet:shot_types:Catch and Shoot:FG3M` rank the Sheet's own per-48 rows.

### One Specific Opponent

`opponent_tricode` names a single opponent by NBA tricode instead of ranking
opponents, so `opponent_tricode=OKC` returns only the player's games against
Oklahoma City for the selected `season_filter`:

```text
opponent_tricode=OKC
```

Whitespace and letter case are normalized (` okc ` is `OKC`); any value that is
not one of the 30 NBA tricodes returns `400` `invalid_input`. It combines with
every other game-log filter, including the rank-based opponent filters above,
as a conjunction.

### Self Filters

Format (repeat the parameter when combining constraints for the same stat):

```text
self_filters[STAT]=min,max
self_filters[STAT]=min,max
```

Supported stats include `MIN`, `PTS`, `REB`, `AST`, `FGM`, `FGA`, `FG_PCT`, `FG3M`, `FG3A`, `FG2M`, `FG2A`, `FTM`, `FTA`, `OREB`, `DREB`, `TOV`, `STL`, `BLK`, `PF`, `PRA`, `PA`, `PR`, `RA`, `STKS`, `FD_PTS`, `USG_PCT` (0-100), `REB_CHANCES`, `POTENTIAL_AST`, `REB_CONV_PCT` and `AST_CONV_PCT` (both 0-1), and the tracking values `TOUCHES`, `PASSES_MADE`, `PASSES_RECEIVED`, `SECONDARY_AST`, `FT_AST`, `AST_PTS_CREATED`, `CONTESTED_FGM`, `CONTESTED_FGA`, `UNCONTESTED_FGM`, `UNCONTESTED_FGA`, `RIM_DFGM`, `RIM_DFGA`, `DIST_MILES` and `AVG_SPEED`. `PLUS_MINUS` is not supported per the #66 contract amendment.

The query-string form is retained for compatibility and means an inclusive
`between` comparison. Natural-language and typed executor inputs use an
ordered list of canonical comparison models with `operator` set to one of
`gte`, `gt`, `lt`, `lte`, `eq`, or `between`; `value2` is required only for
`between`. For example, `PTS >= 20` and `PTS < 30` are represented as two
list entries and are applied sequentially.

## Development Notes

- The app uses `DATABASE_URL` and defaults to `sqlite:///nba_play_types.db`.
- CORS is enabled globally.
- `OPENAI_API_KEY` is optional; without it the NL endpoint uses deterministic parsing only.
- Redis is optional; cache initialization should not be required for local development.
- Legacy routes from earlier versions are not currently registered in `app/__init__.py`; use the blueprint paths documented here.
- The recorded provider fixtures under `tests/fixtures/` are parsed through the
  production seams with no network. Live provider-contract tests in
  `tests/live/` are marked `live` and excluded from the default gate; opt in
  with `LIVE_CONTRACT_TESTS=true` plus `-m live`.

### Player's Next Opponent

`GET /api/players/next-opponent?player_name=LeBron%20James` requires Firebase
bearer authentication. `player_name` is the sole required parameter and resolves
through the game-log identity reader. Unknown players return the same `404
resource_not_found` error as game logs. Malformed or repeated parameters return
`400 invalid_input`. An optional `season` ranks the opponent in that
[Evidence season](#evidence-season) and adds `season_context`; without it the
ranks read the Published Season.

The response is `{next_game, opponent_ranks}`. `next_game` is null when the player
has no scheduled game (including unavailable team identity or schedule), otherwise
it contains `game_id`, ET `date` (`YYYY-MM-DD`), opponent `opponent` tricode,
`opponent_name`, and boolean `home`. The earliest future scheduled, non-postponed
stored event for the player's current team wins. Preseason and exhibition games
are included; a non-NBA opponent keeps its stored identity and has an empty
`opponent_ranks` list because it has no NBA Season ranking. No provider calls
or writes occur.

`opponent_ranks` is empty with no next game. Otherwise it carries every available
stat in the Opposing Team Profile's five Season categories, with play types as
points allowed per 48 (Playtype Points, not points per possession). A stat every
ranked team ties on, such as 3s inside 10 ft, is omitted, and so is a stat whose
per-team values repeat another's (Inside 10 ft attempts when its 3PA all tie);
of two copies, the one with a `team_filter` stays. Of the catch-and-shoot rows
only points and attempts are listed, and of the pull-up rows only 2PA, 3PA,
points and attempts. Each entry has
`group`, `label`, `value`, `vs_league_pct`, `most_rank`, `ranked_teams`,
`team_filter` (a named Team Filter, a `sheet:<base>:<row key>` reference such as
`sheet:play_types:Isolation:PTS`, or null), `unit` (`count`, `percent`, or
`league_ratio`), `family`, and `markets`. Entries that tell the same story share a
`family`: `points`, `defensive-rating` (Defensive Rating, crf04/statsplus#433), `rebounds` (with Putback points), `assists`, `2pt-assists`,
`3pt-assists`, `steals-blocks`, `turnovers`, `free-throws`, `field-goals`,
`threes`, `inside` (Restricted Area, In The Paint (Non-RA) and Inside 10 ft rows),
`zone:<zone>`, `shot-type:<stored slice>`, or `play-type:<key>`. `markets` lists
the base stat codes the entry bears on, drawn from `PTS`, `REB`, `AST`, `FG3M`,
`FTA`, `FTM`, `STL`, `BLK`, and `TOV`. Assist values are ratios to the league average; their
percentage is `(ratio - 1) * 100`. Percentage values such
as FG% are fractions. Missing or untrusted publications omit their categories.
All five categories read one publication generation and share the profile's
league-table calculations.

`most_rank` is the direct highest-first Team Filter position, with alphabetical
tricode tie breaking, never a reversal of the profile's competition rank. A
non-null `team_filter` can be passed to game logs as `teams_against[]`, using
`rank_filter[]=1,8` at the most end or
`rank_filter[]=<ranked_teams - 7>,<ranked_teams>` at the fewest end. Those tiers
include the opponent when its returned position belongs to the tier. The
existing game-log `next_game` contract remains null.
