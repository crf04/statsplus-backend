# Database-first Matchups activation, rollback, and cleanup

How an operator turns a validated inactive Publication into the served source
for a Matchups surface, how to reverse that, and what stays deliberately
undone until a separate approved cleanup.

This is the runbook [MATCHUP_PARITY_OPERATIONS.md](MATCHUP_PARITY_OPERATIONS.md)
hands off to. That document ends once approved parity artifacts exist and the
legacy writers are fenced; everything below starts from that state.

Activation is per stream. Nothing here composes data, and nothing here is
reversible by editing a table: every transition goes through an audited
operator command that moves the fenced pointer atomically.

## Before you start

Activation refuses to run without the evidence #117 produced. Confirm you have,
for the stream you are about to activate:

- the exact candidate `publication_id` and its payload checksum;
- the parity `artifact_id`, with status `exact` or decision `approved` (an
  artifact is approvable only when its differences are all soft — including
  in-bound `official_scorekeeper_correction` differences recorded under the
  parent-approved rule — see `MATCHUP_PARITY_OPERATIONS.md`);
- the manifest and Event Catalog identities both are bound to;
- proof that the production pointer has not moved since the artifact was cut.

A parity artifact that was rejected, superseded, cut against a different
season, cutoff, or publication, or whose checksum no longer matches the
candidate, cannot authorize activation. Recomposing a candidate changes its
checksum and invalidates the artifact, so a correction means a new parity run
and a new adjudication.

The ledger-owned streams activate as one governed cohort. Activation of any
member requires a validated artifact for every sibling — traditional
Season and L15 and `player_per36`, plus assist Season and L15 whenever the
bound candidate carries assist primitives — all on a single manifest and
catalog authority, against a complete 82-game Regular Season. A partial cohort
fails closed with `ledger_parity_cohort_incomplete`.

## What is and is not ledger-owned

| Stream key | Owner | Activation fences the legacy writer? |
| --- | --- | --- |
| `traditional_opponent_season` | ledger | yes |
| `traditional_opponent_l15` | ledger | yes |
| `assist_locations_season` | ledger | yes |
| `assist_locations_l15` | ledger | yes |
| `player_per36` | ledger | yes |
| `player_assist_locations` | ledger | yes |
| `rebound_types_season` | ledger | no (no legacy writer exists) |
| `rebound_types_l15` | ledger | no (no legacy writer exists) |
| `player_rebound_types` | ledger | no (no legacy writer exists) |
| `exact_shot_zones_opponent_*` | nba | no |
| `grouped_shot_types_opponent_*` | nba | no |
| `synergy_play_types_opponent_season` | nba | no |
| `defensive_rating_season` | nba | no |
| `defensive_rating_l15` | nba | no |
| `synergy_play_types_opponent_l15` | nba | never activates; `provider_window_unsupported` |

NBA-owned surfaces are written through the governed publication capability and
are not touched by the legacy write fence. Activating a ledger stream must
never disable an NBA-owned writer.

That column describes the governed publication writers. It does not describe
the nightly *legacy* refresh: `DataService` checks the fence for the legacy
opponent tables against their NBA-owned streams as well, so enabling
`synergy_play_types_opponent_season`, `grouped_shot_types_opponent_season`, or
`exact_shot_zones_opponent_season` refuses the corresponding legacy table in
the nightly refresh. See the inventory below.

`traditional_opponent` and `assist_locations` are legacy aggregate keys, not
activation targets. Activation rejects them with `stream_unavailable`; use the
explicit Season or L15 key.

`player_game_logs` is parity-gated in the same way and needs the same evidence
fields, but it is not part of the Matchups cohort: its database-first path and
response parity were completed separately, and activating it neither requires
nor is required by the streams above.

## What activation does to the nightly legacy refresh

`DataService.update_all_data` (the `update_database` durable job and the
Nightly Refresh `stats` step) collects every legacy table in memory, then
partitions the collected frames against the fence before publishing:

- a table whose stream is activated is **refused and skipped** — it is never
  written, and the refusal is logged as `legacy_write_fenced` with the table
  and the stream whose activation fenced it;
- every remaining table is published in one atomic set with the stats
  freshness completion, exactly as before.

One activated stream therefore fences only its own table(s). It cannot abort
the publication of a table that is still the only source for its readers, and
the refresh reports success. The authoritative fence check still runs inside
the publication transaction, on the connection that swaps the tables, so a
stream activated between the partition and the swap still fails that
publication closed rather than overwriting a publication.

When *every* collected table is fenced, the refresh publishes nothing,
logs that it published nothing, and still succeeds: no retry can change the
outcome, and failing would fail the whole nightly unit. Stats freshness is
deliberately **not** advanced in that case, because no legacy table was
written.

A fence that cannot be read (an unregistered stream, an unreachable control
plane) is not a refusal: it fails the whole refresh closed, as before.

### Inventory of the `update_database` tables

Production state is the 2026-08-24 activation cycle recorded on backend #87.

"Fenced" means the nightly refresh refuses the table. "Dropped" means migration
`048_drop_legacy_ranking_tables` removed the storage, so there is no row left to
read or roll back to. "Reader cut over" says whether the surface that reads it
now serves the publication instead — a fenced table whose reader is *not* cut
over is frozen, not superseded.

| Legacy table | Stream | Activated in production | Nightly refresh | Reader cut over | Reader(s) |
| --- | --- | --- | --- | --- | --- |
| `general_opponent_stats` | `traditional_opponent_season` | yes | dropped (#199) | yes — superseded | none |
| `player_per36_stats` | `player_per36` | yes | fenced | yes — superseded | `PlayerService._per36_frame`, only when the publication does not serve |
| `team_play_types` | `synergy_play_types_opponent_season` | yes | dropped (#199) | yes — superseded | none |
| `catch_and_shoot`, `pullups`, `less_than_10_ft` | `grouped_shot_types_opponent_season` | yes | dropped (#199) | yes — superseded | none |
| `opp_shooting_zone` | `exact_shot_zones_opponent_season` | yes | fenced | yes — superseded | none |
| `processed_team_assists` | `assist_locations_season` | yes | dropped (#199) | yes — superseded | none |
| `pbp_opponent_stats` | `assist_locations_season` | yes | fenced | n/a (refresh input) | `DataService.process_assist_data` input |
| `player_play_types` | `synergy_play_types` | no | still refreshed | n/a | NL parser player names; player HTTP reads use Athlete Catalog + Player Diet (#231) |
| `player_shooting_zones` | `exact_shot_zones` | no | still refreshed | yes — publication-first | `PlayerService._zone_shooting_frame`, only while the stream is disabled |
| `processed_player_assists` | `player_assist_locations` (ledger-composed) | no | not collected by `update_database` (#231); activation also fences the separate nightly Diet refresh's `assist_locations` base | yes — superseded | none |
| `pbp_player_stats` | `player_assist_locations` (ledger-composed) | no | not collected by `update_database` (#231); activation also fences the separate nightly Diet refresh's `assist_locations` base | n/a (retired refresh input) | none |
| `player_information` | — (no stream) | n/a | always refreshed | n/a | player name resolution, `GameService` allowed tables |

No **frozen** row remains: the Team Profile read cutover (crf04/statsplus#45)
moved `GET /api/teams/stats` onto the Season publications, so its Traditional,
Playtypes, Shooting Type, Zone Shooting, and Assists categories now serve the
same values the Matchups Defense Sheet does. `stats_freshness` advancing after
a nightly refresh still does **not** cover the fenced tables — it records only
the tables that were actually published, which excludes every fenced row.

The fenced rows stay in the refresh code and in this table on purpose: they
are refused per night rather than deleted, so a rollback that disables a
stream restores that table's refresh with no code change. The **dropped** rows
are the exception and are one-way: their collectors are deleted and their
storage is gone, so disabling a stream does not bring them back. Removing a
legacy writer is the separately approved cleanup below.

Team Filter rankings and the Team Profile categories read the traditional,
shot-type, shot-zone, play-type, and assist-location **publications**, not
these tables; the legacy tables above are read only by the surfaces named in
the last column.

## Activating one stream

```
POST /admin/collection/streams/<stream_key>/activate
```

Admin authentication is required. The body carries the evidence:

| Field | Required | Meaning |
| --- | --- | --- |
| `reason` | yes | Why this stream is being activated now. Recorded as immutable evidence. |
| `season` | yes for ledger streams | Season the candidate belongs to. |
| `cutoff` | yes for ledger streams | ISO-8601 with a timezone. A naive timestamp is rejected. |
| `artifact_id` | yes for ledger streams | The adjudicated parity artifact. |
| `candidate_publication_id` | yes | The exact inactive candidate being promoted. |

The call returns `202` with a `job_id`. Activation is recorded once per
stream: repeating it with the same candidate returns
`activation_already_recorded` rather than advancing a second generation.

Activate in dependency order and one stream at a time, confirming each before
the next. Season before L15 within a surface, and traditional before assist
locations, so a failure leaves the smallest possible mixed state.

### Enabling an NBA-owned stream for its first collection

NBA-owned streams are registered disabled, and ingestion refuses observations
for a disabled stream with `provider_not_registered`. Their first candidate
therefore cannot exist before the stream is enabled. For an NBA-owned
`snapshot_replace` stream that has no active pointer yet, activation accepts a
body carrying only `reason`:

```
POST /admin/collection/streams/synergy_play_types_opponent_season/activate
{"reason": "enable for first collection"}
```

The response reads `enabled: true` and no pointer moves; public reads for the
surface stay `missing` until composition produces and activates a candidate.
This is an enable, not a promotion. It applies to nothing else: a ledger stream
and an NBA-owned stream that is already bound to a publication both still
require `candidate_publication_id`, and every parity gate below is unchanged.

### When activation refuses

Every one of these is the gate working. None should be worked around.

| Code | HTTP | What it means |
| --- | --- | --- |
| `ledger_parity_evidence_required` | 400 | A parity-gated stream is missing or has a blank `season`, `cutoff`, `artifact_id`, or `candidate_publication_id`, or the cutoff has no timezone. |
| `ledger_parity_pending` | 400 | Artifact is not `exact` and not `approved`, or is bound to a different candidate or checksum. |
| `ledger_parity_hard_failure` | 400 | Artifact records a blocking difference. |
| `ledger_parity_cohort_incomplete` | 400 | A sibling stream lacks validated evidence, the authorities disagree, or the season is not a complete 82-game Regular Season. |
| `ledger_provenance_not_accepted` | 400 | Candidate cites provenance the ledger has not accepted. |
| `publication_candidate_required` | 400 | No `candidate_publication_id`. |
| `publication_candidate_invalid` | 400 | Candidate is not a promotable candidate for this stream. |
| `publication_checksum_mismatch` | 400 | Candidate payload changed after the artifact was cut. Re-run parity. |
| `stream_unavailable` | 400 | Legacy aggregate key, or a stream that cannot be activated. |
| `activation_already_recorded` | 400 | This activation is already recorded. |
| `stream_not_found` | 404 | Unknown stream key. |

### Backfilling `usage_pct` into `player_game_logs`

`USG_PCT` (crf04/statsplus#236, backend #450) is PBPStats' per-game `Usage`,
extracted from the archived raw rows into the nullable
`canonical_game_ledger_player_facts.usage_pct` (migration
`071_ledger_player_usage_pct`, which invents no value). It is outside the typed
game checksum and accepts no observation, so the backfill alone changes no
checksum, queues no composition job, and publishes nothing: reconciliation and
`ledger_refresh --compose-only` see every succeeded job as current. The
explicit `--requeue-player-game-logs` step is what republishes. After the
deploy applies the migration, the operator runs, from the repository root:

```bash
export DATABASE_URL='postgresql://...'   # the production database
export SEASON=2025-26
python -m scripts.ledger_usage_backfill "$SEASON" --database-url "$DATABASE_URL" --dry-run
python -m scripts.ledger_usage_backfill "$SEASON" --database-url "$DATABASE_URL" --requeue-player-game-logs
python -m scripts.ledger_refresh "$SEASON" --database-url "$DATABASE_URL" --compose-only
```

* The dry run reports `updated` equal to the number of games with `Usage`.
* The second command writes the values and then queues a fresh
  `player_game_logs` job under the newest manifest the stored games' accepted
  evidence was collected under (`requeued_games` is the season's game count).
  That manifest may be superseded or past its collection deadline: the job
  keeps the games' own provenance and rewrites none of it. It requeues only
  when no game was `rejected`, and exits 2 with `governing_manifest_required`
  when some game's evidence has no manifest or two manifests share the newest
  cutoff.
* `--compose-only` composes that job and prints `"composed_jobs": 1`. The new
  publication is made only if the composed rows differ from the active one.

Both commands are rerunnable. A second backfill reports `updated: 0`; a second
requeue plus compose publishes nothing new (the identical payload is
recognised), so a rerun after a crash at any point is harmless. Compose a
single stream at a time: the other ledger streams' jobs are untouched, and the
nightly `ledger_refresh --compose` cron composes them as usual. Until the
compose step, rows carry `USG_PCT: null`.

Independence. The rebound-type and usage backfills may run in either order
while the other field is still NULL: each validates its own result and treats
the other field as awaiting its backfill.

### Activating `player_assist_locations`

The player assist-location Diet stream is ledger-composed, like `player_per36`
and `player_game_logs`, but it is not part of the Matchups parity cohort and
has no ledger-parity artifact: `activate_stream` does not list it in
`parity_stream`, so its activation body needs only `reason` and
`candidate_publication_id`. The operator sequence:

1. Deploy. `register_default_streams` reconciles the registry row on boot.
2. Run `PublicationService.reconcile_pending(season=..., cutoff=<the active
   traditional publication's cutoff>)`, or wait for the next accepted game to enqueue the composition
   job.
3. Run `scripts/ledger_refresh.py <season> --compose-only` to compose the
   inactive candidate from already-accepted ledger evidence.
4. Run `scripts/player_assist_parity.py --season <season> --players <ids>` to
   compare the candidate against the legacy `player_diet_facts` rows before
   activating. Expect the sampled players to be `exact`. A league-wide run
   (no `--players`) exits 1 with `candidate_only` rows and that is not a
   defect: the legacy table holds at most the 500 players the PBP totals
   response returns, while the ledger covers every player who appeared, so
   the candidate is a strict superset. Only `differs` or `legacy_only` rows
   block activation. The 2026-09-11 rehearsal against the production snapshot
   read 2412/2412 legacy rows exact and 174 candidate-only rows.
5. `POST /admin/collection/streams/player_assist_locations/activate` with the
   candidate's `candidate_publication_id`.
6. Activation also fences the nightly Diet refresh's `assist_locations` base
   (`PlayerDietService.refresh` skips it once `is_activated` reads true), and
   Targets with an assist-location Qualifier become result-cache eligible
   automatically.

### Activating the Rebound Types streams

Production activated these streams on 2026-10-17 at cutoff 2026-08-21T16:26:09Z on manifest 82cbff0a.

`rebound_types_season`, `rebound_types_l15` and `player_rebound_types`
(crf04/statsplus#234, backend #446) are ledger-composed like the assist-location
streams, but they have no legacy source, so there is nothing to run a parity
artifact against. They are outside the Matchups parity cohort
(`MATCHUP_REQUIRED_STREAMS` does not name them and activating the traditional
and assist streams never waits on them), and their activation body needs only
`reason` and `candidate_publication_id`. The evidence is an identity: in every
window, each team's six slices add up to the active traditional
`OPP_REB` count. The operator sequence, after the frontend decoder that accepts
both Matchup shapes is merged **and promoted in Vercel**:

Every command below is complete as written; run them from the repository root
(`python -m scripts.<name>` needs no `PYTHONPATH`). Set the target once:

```bash
export DATABASE_URL='postgresql://...'        # the production database (read the value, never paste it into a ticket)
export SEASON=2025-26
export API=https://<backend host>              # the deployed backend
export TOKEN='<an admin Firebase ID token>'    # Authorization: Bearer for the admin routes
```

1. **Deploy.** Migrations `069_ledger_rebound_types` (six nullable fact columns)
   and `070_player_diet_rebound_types_base` (the Diet base constraints) apply at
   boot, and `register_default_streams` registers the three streams disabled.
   Nothing user-visible changes: no stored fact has the counts yet, and a
   disabled stream's base is never served, so each Matchup lists `rebound_types`
   as `missing` with empty rows.
2. **Backfill** the counts from the archived raw rows. No provider is called and
   no composition job is queued:

   ```bash
   python -m scripts.ledger_rebound_types_backfill "$SEASON" --database-url "$DATABASE_URL" --dry-run
   python -m scripts.ledger_rebound_types_backfill "$SEASON" --database-url "$DATABASE_URL"
   python -m scripts.ledger_rebound_types_backfill "$SEASON" --database-url "$DATABASE_URL"
   ```

   The dry run reports `updated` equal to the number of games; the second run
   writes them (the same `updated`, `rejected: []`, `not_observed: 0`); the third
   reports `updated: 0`. Each exits 0 (exit 2 means `rejected` is non-empty or
   migration 069 has not applied). The command is idempotent because the counts
   are a pure function of the archive and only differing columns are written, so
   it can be rerun after any interruption. A game in `rejected` has archived
   parts that do not add up (or, for ordinary PBP evidence, no split at all):
   nothing is written for it and the streams below stay unavailable until it is
   resolved.
3. **Compose** the candidates. The cutoff is the active traditional
   publication's, not the newest manifest's: a later manifest may have
   collected only NBA snapshot streams, and `reconcile_pending` creates jobs only
   for accepted observations at the exact cutoff it is given.

   ```bash
   CUTOFF=$(psql "$DATABASE_URL" -Atc "SELECT replace(to_char(v.cutoff AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'), ' ', 'T') || '+00:00' FROM publication_pointers p JOIN publication_versions v ON v.publication_id = p.active_publication_id WHERE p.stream_key = 'traditional_opponent_season' AND v.season = '$SEASON'")
   echo "$CUTOFF"
   python -m scripts.collection_maintenance --reconcile-only --database-url "$DATABASE_URL" --season "$SEASON" --cutoff "$CUTOFF"
   python -m scripts.ledger_refresh "$SEASON" --database-url "$DATABASE_URL" --compose-only
   ```

   `--reconcile-only` enqueues the composition jobs the backfill deliberately
   does not and prints `jobs_enqueued` (only jobs inserted or requeued);
   `ledger_refresh.py --compose-only` composes the queued jobs from
   already-accepted ledger evidence. `echo` must print one timestamp; if it
   prints nothing there is no active traditional publication to compose against.
   A job that fails `rebound_type_evidence_incomplete` means a game has not
   derived the counts or a team's slices do not add up to `OPP_REB`.

   **Do not run `collection_maintenance` without `--reconcile-only` here.** It
   also runs 30-day observation retention (`gc_observations`), which
   irrecoverably deletes observations, and cycle alerting. Its first production
   run deleted 526 observations and opened critical alerts.

   To re-evaluate cycle alerts without any of that, run
   `python -m scripts.collection_maintenance --alerts-only --database-url "$DATABASE_URL"`,
   optionally with `--cycle-id <id>` (no `--season` or `--cutoff` needed). It
   runs only the per-cycle evaluation that `run_maintenance` ends with: it
   writes a validation summary per cycle, opens or resolves `first_failure`,
   `stale_threshold`, `cycle_attention` and `recovery` alerts, and never calls
   `reconcile_pending`, `gc_observations` or `prune_history`. Rerunning it opens
   no duplicate alert and no second `recovery`. A cycle left in `attention`
   whose publishing streams are now all active is finished as `complete` through
   the same validated transition as `POST .../finish` (status only; it clears
   `attention_reason`). Each new alert records an `alert.notify_pending` audit
   event in its own transaction; notifications are sent after that commit, each
   under a row claim (`FOR UPDATE SKIP LOCKED`) and then recorded as
   `alert.notified`, so overlapping runs do not double-send. A failed send
   raises, keeps the alert pending and is retried on the next run; a crash
   between send and record resends (at least once). Alerts that predate the
   pending event are never sent. It
   prints `cycles_evaluated` (cycles in `collecting`, `attention`, `failed` or
   `complete`; a `superseded` cycle is skipped), `cycles_attention` (alerts
   newly opened) and `cycles_completed`. A cycle owes an active publication at its cutoff only for
   streams that publish: `request_time`, `never_schedule` and `atomic_replace`
   (the `canonical_game_ledger` evidence stream) are excluded. The legacy
   `traditional_opponent` and `assist_locations` keys are `never_schedule`.
4. **Produce the identity evidence** and record its output on
   crf04/statsplus#234:

   ```bash
   python -m scripts.rebound_types_activation_evidence --season "$SEASON" --database-url "$DATABASE_URL" | tee rebound-evidence.json
   ```

   It decodes each candidate through the strict read-side decoder and checks, for
   every team in both windows, the same 30 teams and game IDs against the
   ACTIVE `traditional_opponent_*` publication, the six counts summing to its
   `counts.rebounds`, and the six per-48 values summing to its `per48.rebounds`.
   Exit 0 with `passed: true` and `teams_checked: 60` is the evidence; any
   failure names the team, window and the two counts. A candidate composed at a
   different cutoff than the active traditional publication fails
   `game_set_mismatch`: rerun step 3, do not work around it.
5. **Activate**, Season before L15, then the Diet. Activation re-runs the same
   identity inside its own transaction against the traditional publication it
   locks, so a candidate that fails it, a league short of 30 teams, a missing
   active traditional publication, or a traditional pointer that moved since the
   evidence (`traditional_publication_id` names the one the evidence used) is
   refused:

   ```bash
   for WINDOW in season l15; do
     CANDIDATE=$(jq -r ".windows.$WINDOW.candidate_publication_id" rebound-evidence.json)
     TRADITIONAL=$(jq -r ".windows.$WINDOW.traditional_publication_id" rebound-evidence.json)
     curl -fsS -X POST "$API/api/admin/collection/streams/rebound_types_$WINDOW/activate" \
       -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
       -d "{\"reason\": \"Rebound Types identity evidence passed (statsplus#234)\", \"candidate_publication_id\": \"$CANDIDATE\", \"traditional_publication_id\": \"$TRADITIONAL\"}"
   done
   DIET=$(psql "$DATABASE_URL" -Atc "SELECT publication_id FROM publication_versions WHERE stream_key = 'player_rebound_types' AND season = '$SEASON' AND status = 'candidate' ORDER BY cutoff DESC, version DESC LIMIT 1")
   curl -fsS -X POST "$API/api/admin/collection/streams/player_rebound_types/activate" \
     -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d "{\"reason\": \"Rebound Types diet after the team streams (statsplus#234)\", \"candidate_publication_id\": \"$DIET\"}"
   ```

   The strict decoders (`decode_team_window`, `decode_player_diet`) must also
   accept the exact candidate before its pointer moves. `curl -f` fails the loop
   on any refusal; the refusal codes are `rebound_identity_failed`,
   `rebound_identity_evidence_unavailable` and `traditional_pointer_moved`.

Do steps 2 to 5 promptly after the deploy. The collection lifecycle treats every
stream frozen into a manifest as owed an active publication at the cycle cutoff
(the same rule that applied to `player_assist_locations` before its activation),
so until the three streams are activated it reports them as `missing` for the
open cycle, and a composition job that fails `rebound_type_evidence_incomplete`
because the backfill has not run raises the lifecycle's job-failure alert. Run the
backfill before the next accepted game queues composition.

The Matchup serves the base from an activated publication only: while a stream is
disabled the base is listed as unavailable even though the ledger-materialized
facts exist, because there is no legacy source and no identity evidence until
activation. Activating these streams fences no writer and changes no other base,
row or market.

## Confirming an activation

After each stream, verify before moving on:

1. The pointer names the intended publication and the stream reads `enabled`.
2. A public Matchups read for that surface reports the ledger publication as
   its source, with a real `retrieved_at` and `publication_id` — not
   `legacy_database`.
3. Sibling streams that were not activated still read from their previous
   source, with independent freshness. Activation of one surface must not
   change another's provenance.
4. The legacy writer for that surface now fails closed. `DataService` and
   `TeamMatchupRefreshService` raise `legacy_write_fenced` for the activated
   stream, while NBA-owned writers still succeed.
5. Public responses still decode for existing clients across the
   success, degraded, missing, and stale cases.

The authenticated Slate → Matchup → Selection journey is the end-to-end check
that the activated generation serves consistently.

## Rolling back

```
POST /admin/collection/streams/<stream_key>/rollback
```

| Field | Required | Meaning |
| --- | --- | --- |
| `reason` | yes | Non-empty; `reason_required` otherwise. |
| `expected_fence` | recommended | The fence value you observed. Guards against rolling back a pointer that moved underneath you. |

Rollback returns the stream to the immediately previous complete Publication
under the existing fence. It deliberately does **not**:

- disable the stream;
- un-fence any legacy writer;
- restore provider fallback for a ledger-owned surface.

A rolled-back stream is still database-first, serving its prior publication.
If the prior publication is itself unusable, the correct move is a governed
recomposition and a new parity run, not re-enabling the legacy writer.

| Code | HTTP | What it means |
| --- | --- | --- |
| `rollback_unavailable` | 409 | No previous complete publication to return to. |
| `stale_composition` | 409 | `expected_fence` does not match; re-read and retry. |
| `publication_checksum_mismatch` | 400 | Target publication payload does not match its checksum. |
| `reason_required` | 400 | Empty reason. |
| `publication_family_coupled` | 409 | This stream belongs to a coupled publication family; use the family route below. |

### Coupled publication families

`traditional_opponent_season` and `traditional_opponent_l15` are one product
fact: the Opposing Team Profile, Team Filters, and the Matchups Defense Sheet
would otherwise observe two rendered generations of the same surface at once.
Both the per-stream rollback route above and `activate_stream` therefore
refuse them with `publication_family_coupled` once the family is bound, and
recovery goes through the family route, which moves both windows or neither.

**Do not invoke that route for `traditional_opponent` before reading
"Recovering the traditional-opponent family to v1" below.** This release reads
only v2, so rolling the family back to v1 requires restoring the retained
dual-format release — master merge commit
`88945eb1f2238744ce768424f2eb9710b95e9ce5` (PR #239), Railway deployment
`fd8d71b3-58cf-418c-8af2-4e28299d4820` — *first*. Invoked under this release
the route refuses with `publication_format_unsupported` and moves nothing.

```
POST /admin/collection/publication-rebuilds/<family>/rollback
```

The same coupling applies in the forward direction: after the initial ledger
cutover binds each pointer, the only way to advance this family is a durable
Publication Rebuild, never a per-stream activation.

### Recovering the traditional-opponent family to v1

The deployed code reads **only** the v2 and v3 traditional-opponent formats. Recovery
to v1 is therefore code first, data second, and must be done in this order:

| Step | Action |
| --- | --- |
| 1 | Restore the retained dual-format application release: master merge commit `88945eb1f2238744ce768424f2eb9710b95e9ce5` (PR #239), Railway deployment `fd8d71b3-58cf-418c-8af2-4e28299d4820`. That release reads both v1 and v2. |
| 2 | Under that release, roll the family back atomically: `POST /admin/collection/publication-rebuilds/traditional_opponent/rollback`. |

Attempting step 2 first is refused, not half-completed. Under the strict
release the family rollback fails with `publication_format_unsupported` before
either pointer moves, because activating a pair the running code cannot read
would take the Opposing Team Profile, Team Filters, and the Matchups Defense
Sheet down rather than restore them.

Production now deploys from the `production` branch, so roll back by
redeploying the previous successful Railway deployment, then land a forward
revert through master, staging and production; never force-push `production`.
Redeploying a previous production deployment is an operator action the user
approves; agents never redeploy production. The forward revert reaches
production through the coordination repository's Nightly Release.

The retained dual-format release must not be pruned while any v1 publication
is still a possible rollback destination. The v1 pair remains the
`previous_publication_id` of both pointers; this contraction modifies and
deletes nothing — neither the immutable v1 payloads nor their audit evidence.

| Code | HTTP | What it means |
| --- | --- | --- |
| `publication_format_unsupported` | 400 | The target pair is in a format this release does not read. Restore the retained dual-format release first. |
| `publication_family_coupled` | 409 | A per-stream operation would split the family. |
| `publication_family_authority_mismatch` | 400 | The target pair does not rest on one season, cutoff, and authority. |

### Activating NBA.com Defensive Rating

`DRTG` reads `defensive_rating_season`, NBA.com's `DEF_RATING`
(crf04/statsplus#447). Until that stream serves a season, `DRTG` is omitted
from the Team Profile, ranks nothing as a Team Filter, and has no Next
Opponent entry for that season. The streams compose from the residential
collector's `defensive_rating` observation; nothing else changes. In order:

1. Deploy. Both streams register disabled.
2. Enable each for its first collection (admin, reason only):
   `POST /admin/collection/streams/defensive_rating_season/activate` and the
   same for `defensive_rating_l15`, each with
   `{"reason": "enable for first collection"}`.
3. Collect the finished 2025-26 season first, from a machine with the
   residential proxy in `COLLECTOR_NBA_PROXY_URL` (it rides on the manifest of
   the active 2025-26 `exact_shot_zones_opponent_season` Publication and
   publishes both streams; a stream with no Publication activates its first
   composition whatever its season, so 2025-26 goes first):

   ```bash
   python scripts/defensive_rating_backfill.py --database-url "$DATABASE_URL" --dry-run
   python scripts/defensive_rating_backfill.py --database-url "$DATABASE_URL"
   ```

   The dry run reports 30 teams per window, `games_played` `[82]` for the
   Season and `[15]` for the Last 15. The run reports `serving: true` for both
   streams; a rerun reports `new_observations: 0`.
4. For 2026-27, add `defensive_rating` to the residential collector identity's
   surfaces (a new surface needs a new identity; see RESIDENTIAL_COLLECTOR.md),
   then issue one 2026-27 manifest whose scopes are the current manifest's plus
   `defensive_rating_season` and `defensive_rating_l15`.
   `player-shooting-refresh` copies them forward from then on. Each 2026-27
   composition is held as a candidate (`publication.held`, `season_held`)
   until the Season Cutover.
5. Confirm: `GET /api/teams/stats?category=Traditional&season=2025-26&team=...`
   serves `DRTG` equal to NBA.com's `DEF_RATING` to 0.1, with rank 1 the
   lowest; `teams_against[]=DRTG&rank_filter[]=10` keeps only the ten highest.

A collector run NBA refuses (empty, partial or 5xx) uploads nothing, and
composition refuses an incomplete league, so the active Publication keeps
serving.

### Backfilling possessions for Defensive Rating

No reader uses possessions since crf04/statsplus#447: `DRTG` reads NBA.com's
`DEF_RATING` above. This section is kept for the `offensive_possessions` column,
which stays. It was written when `DRTG` (crf04/statsplus#433) needed the opponent's offensive possessions:
PBPStats' per-player `OffPoss`, extracted from the archived raw rows into the
nullable `offensive_possessions` columns of the ledger player and team facts
(migration `085_ledger_offensive_possessions`, which invents no value). A
team's value is its players' sum over five. Both are outside the typed game
checksum, and a re-derived game whose checksum would move is rejected, never
written. The backfill publishes nothing; a traditional-opponent rebuild then
recomposes the active Season and L15 pair in `traditional_opponent.v3`. After
the deploy applies the migration, from the repository root:

```bash
export DATABASE_URL='postgresql://...'   # the production database
for SEASON in 2025-26 2026-27; do
  python -m scripts.ledger_possessions_backfill "$SEASON" --database-url "$DATABASE_URL" --dry-run
  python -m scripts.ledger_possessions_backfill "$SEASON" --database-url "$DATABASE_URL"
done
```

* The dry run reports `updated` equal to the number of games whose rows carry
  `OffPoss`; `not_observed` counts LiveData fallback games, which keep NULL.
* Every report carries `checksums_changed: 0`. A rerun reports `updated: 0`.
* Any `not_observed` game in a window keeps that window in v2: Defensive
  Rating stays unavailable rather than counting the game's possessions as
  zero.

Then start a rebuild of the active pair (`POST
/api/admin/collection/publication-rebuilds` with family
`traditional_opponent`, a reason, and the active pair's ids and fences) and
drive it with `scripts/publication_rebuild.py`, below. Its status reports
`target_format` `traditional_opponent.v3`. An unpublished season's held
candidates become v3 at their next composition.

## Driving a publication rebuild

Starting a rebuild records the approved intent and returns `202`; it does not
execute it, exactly as accepting an observation enqueues a composition job
without composing it. A worker pass drives the durable row through
`composing`, `validating`, and `promoting`:

```
python scripts/publication_rebuild.py --database-url … --family traditional_opponent
python scripts/publication_rebuild.py --database-url … --status <rebuild_id>
```

The pass is restart-safe. A worker that dies mid-phase leaves a row whose
lease expires; the next pass reclaims it and resumes from the phase the row
records, and every state write is fenced by the writer's claimed generation,
so a revived worker can never overwrite the successor that took over.

## Starting a new season

The Published Season is the season of the active `player_game_logs`
Publication; readers follow it (`research_season`). A new season reaches the
site only through one operator Season Cutover, never by composition alone.

**Serving Seasons.** Each family of Matchup inputs has its own Serving Season
(crf04/statsplus#304, `app/services/serving_season.py`). One table,
`READINESS_RULES`, names each family's streams and its Readiness Rule:

| Family | Streams | Takes the Published Season when |
| --- | --- | --- |
| `game_logs` | `player_game_logs`, `player_per36` | At the Season Cutover |
| `player_diets` | `grouped_shot_types`, `exact_shot_zones`, `player_assist_locations`, `player_rebound_types` | Every team has played at least 10 games |
| `team_defense` | `traditional_opponent_season`, `grouped_shot_types_opponent_season`, `exact_shot_zones_opponent_season`, `synergy_play_types_opponent_season`, `assist_locations_season`, `rebound_types_season`, `defensive_rating_season` | Every team has played at least one game (crf04/statsplus#350) |
| `synergy` | `synergy_play_types` | A candidate of the season exists (NBA has published) and every team has played at least 10 games |
| `last_15` | the six `*_l15` streams | At its first composition in the season (unchanged until crf04/statsplus-backend#548) |

A family with a game count is *trailing* until its rule holds: its streams
keep their previous-season Publication, and a read in the Published Season
(the season the `player_game_logs` pointer names) serves it as available, with
`status: "prior_season"` and its own `season`. A read in any other season,
including an `NBA_CURRENT_SEASON` pin ahead of the publications, serves no
trailing family.
The rule counts each team's governed games at the composition's own cutoff and
manifest; governance that cannot be read keeps the family trailing. Any other
read of a different season keeps its refusal (`window_not_ready` for an
earlier one, `publication_season_mismatch` for a later one). A stream in no
family behaves like `game_logs`.

The rules govern what the default serves, so they gate composition and the
Season Cutover only. A reader who selects the next season before its cutover
(an Unpublished Season read, Targets Backtests included) is served each
family's held candidate that passes the cutover's other per-publication
checks, however few games each team has played, except that a game the ledger
corrected after the candidate was built is judged by the source the ledger
held at the candidate's `created_at`, so a later correction does not drop the
season (crf04/statsplus#528; the cutover keeps the strict lineage check); the
season's `team_games` in `/api/games/seasons` is that sample (crf04/statsplus#386).

**Hold.** Composition for an enabled stream activates a candidate of season S
only when the stream has no active Publication yet, or S is the published
season (while no season is published, only the stream's own current season).
Any other season is stored as an inactive, *held* candidate: the pointer does
not move, the composition job succeeds (it is not retried), and every hold —
including an identical recomposition — writes an audit event
`publication.held` with the stream, season, published season, candidate,
cutoff, and `composition_job_id`, so each job's held outcome is traceable.
Only the newest governed cutoff of a season stays held: a newer candidate
supersedes earlier ones, and a delayed earlier-cutoff composition is itself
superseded rather than displacing the newer one. Same-season auto-advance is
unchanged, and the hold applies to `player_game_logs` itself.

A trailing family's composition for the Published Season is held the same way
until its Readiness Rule holds, with the `publication.held` reason
`serving_season_not_ready` instead of `season_held`. The first composition
after the rule holds activates.

**Collect.** Two scheduled jobs build a new season's held candidates:

- `player-shooting-refresh` (`python scripts/player_shooting_refresh.py`, every
  5 minutes; it ticks the one season active in `active_seasons`, and an optional
  season argument overrides that) requests the day's Event and Athlete Catalogs and issues the
  day's manifest for 03:45-11:00 Central. It copies every scope except its own
  two player-shooting streams forward from the season's current manifest, so
  seed the season once with a manifest whose scopes include
  `canonical_game_ledger` and every collector stream (Synergy, shot types and
  shot zones, player and opponent). `canonical_game_ledger` is what lets the
  ledger collect: `LedgerRuntime.read_for_collection` refuses a manifest
  without it.
- `ledger-refresh` (settings in `railway.ledger.json`, `LEDGER_SEASON=<season>`,
  plus `DATABASE_URL`) runs `scripts/ledger_refresh.py --compose` at 10:15,
  12:15 and 14:15 UTC, inside that window. The day's manifest opens between the
  10:15 and 12:15 runs, so a run before 12:00 UTC that finds no open collection
  manifest prints `"skipped": "no_active_manifest"` and exits 0; from noon on,
  the missing manifest fails the run (#789). It accepts the completed games up to
  the manifest cutoff from pbpstats.com, with the NBA live-data CDN as fallback;
  Railway egress reaches both, so it needs no residential proxy. It then
  composes the ledger streams (`player_game_logs`, `player_per36`,
  `traditional_opponent_*`, `assist_locations_*`, `player_assist_locations`).
  For a season other than the published one these are held, as below. Season
  streams compose once all thirty teams have a completed game; L15 streams
  compose once every team has fifteen. A rerun in the same window fetches only
  games not yet stored; stored games are rechecked for stat corrections once a
  day while recent and once a week after that (`daily_recheck_days`,
  `weekly_recheck_days`). The same service then runs
  `scripts/rotation_refresh.py` (at most 60 games a run), which stores each
  completed regular-season game's starters and on-court stints for
  `GET /api/games/rotation` (crf04/statsplus#223), and then
  `scripts/game_context_refresh.py`, which stores each scheduled game's team
  context for the Matchup's `game_context` (crf04/statsplus#466). Each step runs
  whatever the earlier steps' outcome, and the run fails if any step failed.
- `tracking-refresh` (settings in `railway.tracking.json`, plus `DATABASE_URL`)
  runs `scripts/tracking_refresh.py --season 2025-26 --season 2026-27
  --max-games 80` at 10:30 and 14:30 UTC (crf04/statsplus-backend#604). It
  stores NBA.com rebound chances and potential assists for each completed
  regular-season game without them; a game whose tracking is not published yet
  is retried by the next run, and the run fails only when a feed could not be
  fetched. Backfill a season by hand, repeating until `remaining` is 0:
  `python scripts/tracking_refresh.py --season 2025-26 --database-url
  "$DATABASE_URL" --max-games 400 --throttle 0.6` (about 1,230 box-score calls
  and 164 day calls, roughly 20 minutes). It needs only `DATABASE_URL` and
  egress to `stats.nba.com`.

A game's identity, including its date, never changes once accepted, so a
recheck that observes a different date fails that game on every run. Before
the LiveData date fix (crf04/statsplus#142), the LiveData fallback stored a tip
at 8 PM ET or later on its UTC date. `scripts/ledger_withdraw_misdated_games.py`
lists every stored game whose date differs from its Event Catalog tip's Eastern
date. It withdraws only fallback evidence stored on the tip's UTC date, and the
next `ledger-refresh` run re-accepts that game as a missing game. A game any
publication version contains is reported as `referenced_by_publication` and
left for the correction path; any other disagreement is reported as
`needs_investigation`. `--dry-run` reads any season; a withdrawal is refused
unless the season is the active season. Accepted observations are kept.

`statsplus-nightly-refresh` writes the legacy `player_game_logs` tables for the
calendar season. No reader uses them while the stream is enabled, and the
cutover does not read them.

**Verify.** Before the cutover, check the held candidates against NBA.com's
figures for the same games (read-only; no writes, pointer moves, or artifacts):

```
python scripts/season_verify.py --season 2026-27 [--database-url …] \
  [--proxy-url "$COLLECTOR_NBA_PROXY_URL"] [--output report.json]
```

For each ledger stream it takes the newest held candidate (the one the dry run
would move) and bounds NBA.com to the US-Eastern date of the latest game its
bound manifest and Event Catalog govern (never the payload's own games), Regular
Season: `player_game_logs` per player-game against PlayerGameLogs, `player_per36`
against LeagueDashPlayerStats `Per36`, and `traditional_opponent_*` team counts
against LeagueDashTeamStats `Opponent` totals (`LastNGames=15` for L15). It
reports rows compared, exact and within-tolerance matches, ledger-only and
NBA-only identities, governed games the payload lacks or that it holds without
governance (either fails the stream), and the ten largest mismatches with both values. Assist
streams have no NBA.com reference and are reported as `no_reference`. It exits 1
unless every reference stream matches every identity (`--threshold` lowers the
required match rate). NBA.com games outside the governed set are dropped from
the game-log reference; an aggregate whose NBA.com games-played exceeds the
governed count is reported `window_incomparable` (also exit 1) rather than as
stat mismatches, and a null NBA.com statistic aborts the run (exit 2). stats.nba.com blocks datacenter IPs: run it from a
residential machine or pass `--proxy-url`, which is never printed. Attach the
report to the cutover issue.

**Cutover.** Once the new season's collection is composing nightly:

1. Plan it, which writes nothing:

   ```
   POST /admin/collection/seasons/2026-27/cutover
   {"dry_run": true}
   ```

   The response lists every enabled stream with its current season,
   publication, and fence, the held candidate it would move to (or `null`),
   per-team completed-game counts for the season, and `refusal` — the code the
   real cutover would refuse with, or `null`. Each stream with a candidate
   carries `action`: `move`, or `leave_behind` when its candidate fails the
   checks below. `leave_behind` lists those streams with their reason codes;
   they do not make `refusal` non-null.
2. Run it with the fences the plan reported:

   ```
   POST /admin/collection/seasons/2026-27/cutover
   {"reason": "open 2026-27", "expected_fences": {"player_game_logs": 41, ...},
    "leave_behind": ["player_assist_locations"]}
   ```

   `leave_behind` must name exactly the streams the dry run planned to leave
   behind (omit it when there are none); any other list refuses with
   `cutover_leave_behind_mismatch`, so a stale list never skips a stream
   silently.

   It first proves every candidate it would move complete and bound: a
   verified manifest and Event Catalog identity shared with the
   `player_game_logs` candidate, a governed roster of all thirty teams, ledger
   lineage that is exactly the authority's governed games (and still the
   accepted evidence), and a payload whose decoder accepts it and covers
   exactly the governed games (for `player_game_logs`, rows for both teams of
   every governed game) — the checks composition and operator activation already
   apply. A candidate other than `player_game_logs` that fails them is left
   behind: its stream keeps its pointer and reads `window_not_ready` until its
   next composition in the season activates it. A candidate whose family's
   Readiness Rule does not hold at its own cutoff is left behind with reason
   `serving_season_not_ready`; its stream keeps serving its previous season,
   labelled `prior_season`, until a composition after the rule holds. A coupled family
   (`traditional_opponent_season` and `traditional_opponent_l15`) is left behind
   whole: members that would move are left behind with reason
   `publication_family_coupled`. `player_game_logs` can never be left behind;
   it is the authority every moved candidate must match. Then, in one
   transaction, it moves `player_game_logs` and every other enabled stream
   that has a held candidate of the season and was not left behind to its
   latest one, with
   pointer history and activation evidence for each move, under one audit
   event `season.cutover` (whose `operator_job_id` is the cutover id) that
   also records `left_behind`: each stream left behind and its reason. Stream rows
   and pointers are locked in key order, as composition locks them, so a
   concurrent composition either finishes first or waits for the cutover.
3. Confirm the moved streams read the new season, the trailing families read
   `prior_season`, and the other unmoved streams read `window_not_ready`
   (below).

The parity gate (`require_completed_regular_season`) belongs to
`activate_stream` and is unchanged for 2025-26; the cutover does not use it.

| Code | HTTP | What it means |
| --- | --- | --- |
| `cutover_player_game_logs_candidate_required` | 400 | `player_game_logs` has no held candidate of the season. Nothing can move without it. |
| `publication_governance_unavailable` | 400 | A candidate has no verifiable manifest and Event Catalog binding, or its governance cannot be resolved (including an authority that does not govern all thirty teams). |
| `cutover_authority_mismatch` | 400 | A candidate rests on a different manifest or Event Catalog than the `player_game_logs` candidate, usually because it was composed on another night. For a stream other than `player_game_logs` this is a `leave_behind` reason, not a refusal. |
| `cutover_leave_behind_mismatch` | 400 | `leave_behind` is not exactly the set of streams the checks leave behind (missing, stale, or extra). Plan again and pass the dry run's list. |
| `serving_season_not_ready` | — | Only a `leave_behind` reason: the stream's family Readiness Rule does not hold at the candidate's cutoff. |
| `publication_game_set_mismatch` | 400 | The `player_game_logs` candidate's lineage or payload games differ from the governed games (for example, composed before the ledger caught up). For other streams it is a `leave_behind` reason. |
| `ledger_provenance_*` | 400 | As above: a refusal for `player_game_logs`, a `leave_behind` reason elsewhere. |
| `publication_checksum_mismatch` / `publication_candidate_invalid` | 400 | As above for a candidate's bytes or decoded payload. |
| `stale_composition` | 409 | A moving pointer advanced since the dry run. Plan again. |

Every refusal moves nothing, and the admin route names it in
`error.details.reason`.

**After the cutover.** A trailing family serves its previous season, labelled
`prior_season`, and each of its streams switches at the first composition
after its Readiness Rule holds, with no operator action. Matchup sections
carry the `season` they were served from, and Matchup and Slate edges
responses list the trailing families in `trailing`. Any other stream with no
candidate of the new season — typically the `*_l15` windows until every team
has 15 games — stays on its old Publication, and its first new-season
candidate activates on its own. Until then readers report it `missing` with
`unavailable_reason: "window_not_ready"` instead of
`publication_season_mismatch`. Where the nightly composition has
already stored a new-season Last-15 observation, the Matchup keeps reporting
that observation's `insufficient_governed_games`.

The `traditional_opponent` family is deliberately split during this window
(Season on the new season, L15 on the old). Family rollback still works: in a
split it rolls back only the window on the newest season, so the family
returns to its pre-cutover pair. Once the L15 window has joined, family
rollback moves both windows back one generation as usual, which returns L15 to
the old season and the family to the split. A Publication Rebuild needs both windows on
one season and refuses with `publication_family_authority_mismatch` until the
family reunites.

**Revert.**

```
POST /admin/collection/seasons/2026-27/cutover/<cutover_id>/revert
{"reason": "2026-27 opened too early"}
```

returns every stream the cutover moved (not the ones it left behind) to its exact pre-cutover state in one
transaction, under the audit event `season.cutover_revert`: the pointer names
the same active and previous publications as before the cutover (with a new
fence and a history row), the promoted candidates are superseded, and their
pointer-history rows are revoked. The reverted season therefore keeps no
retained authority — an explicit-season read of it is unavailable — and
retention stops keeping its payload. While a cutover is still reversible,
`prune_history` keeps every publication its revert would restore (kept reason
`cutover_restore`). Before writing anything the revert checks that each
restoration target still exists intact, and otherwise refuses with
`cutover_restore_unavailable` (409). It refuses with `cutover_superseded` (409) once any
stream that was enabled at the cutover has moved since — including the first
new-season L15 activation, a trailing family's switch, and the next nightly
advance — so revert promptly or
recover per family instead. An unknown cutover id is `cutover_not_found` (404).

**Cutover day.** The revert closes at the first composition after the cutover,
so cut over after the day's scheduled compositions have finished: the
`ledger-refresh` run at 14:15 UTC and the last `nba-collector` run at 16:30
UTC (`railway.ledger.json`, `railway.collector.json`). That leaves until the
next collector run at 09:00 UTC to revert.

1. Dry-run on each of the days before. Every enabled stream must have a bound
   pointer: an enabled stream with none activates a new-season candidate
   directly instead of holding it. Once candidates exist, every held candidate
   must name the `player_game_logs` candidate's manifest. A stream from
   another night is left behind with `cutover_authority_mismatch` (the dry run
   lists it under `leave_behind`; the cutover must pass that list). Check that
   each stream left behind is one you can live without until its next
   composition.
2. Run `scripts/season_verify.py` on the candidates the dry run would move and
   attach the report to the cutover issue.
3. After 16:30 UTC, dry-run again and check that `refusal` is `null` and that
   `leave_behind` lists only streams you accept leaving on the old season. Then
   cut over with that plan's fences and that `leave_behind` list, and record the cutover id on the issue.
4. Within the window, check the published reads and revert at the first wrong
   answer:
   - the Slate and a Matchup for the next game day show the new season, the
     L15 rows read `window_not_ready`, every trailing family's sections are
     available with `season` set to the previous season, and `trailing` lists
     those families;
   - Search and the default game logs list new-season games;
   - Targets resolve, and an MCP game-log query is labelled with the new season;
   - `prod-diagnose.py health` in the coordination repository is clean.

## Evidence that must exist before production activation

These are operator runs against real infrastructure. Each writes a report that
is the record of the run; none of them can be replaced by the offline test
suite, and the suite cannot substitute for them.

| Evidence | Command |
| --- | --- |
| Historical Rehearsal over the final seven Eastern dates of the completed season, in chronological cutoff order, against an isolated database | `scripts/database_first_rehearsal.py --database-url … --season 2025-26 --report …` |
| Deterministic failure drills — outage, duplicate delivery, reboot and Outbox replay, expired credentials, provider failure, alert recovery | `scripts/database_first_drills.py --database-url … --report …` |
| Isolated Postgres restore proving ledger completeness, pointer state, audit evidence, idempotent replay, and measured recovery time | `scripts/database_first_drills.py --production-database-url … --restored-database-url … --restore-expectations … --report …` |
| Production-like Matchups benchmark with retained query plans | `scripts/benchmark_matchups.py --database-url … --game-id … --iterations 20 --report …` |

The rehearsal runs against an isolated restore or disposable database and must
leave production pointers byte-for-byte unchanged; its report records whether
that held. The benchmark must show zero request-time provider calls, bounded
indexed queries, and a p95 under one second within 10% of the recorded
baseline.

## Cleanup — deliberately not now

Legacy tables stay present and readable after activation. They are the
diagnostic and rollback-investigation surface, and #117's fencing makes them
inert for writes rather than absent.

Do not, in this activation:

- drop or truncate `player_per36_stats`, `opp_shooting_zone`, or
  `pbp_opponent_stats`;
- remove the legacy writer code paths that are now fenced;
- enable any Playoff or Play-In behavior.

The six nightly ranking tables are the one completed exception, and they are
now gone. Under #199 `general_opponent_stats`, `catch_and_shoot`, `pullups`,
`less_than_10_ft`, `team_play_types`, and `processed_team_assists` are refused
at the publication boundary unconditionally, their collectors are deleted, and
migration `048_drop_legacy_ranking_tables` drops the storage — the activation
fence no longer decides their fate. The refresh refuses them with the reason
`retired_table`, ahead of and independently of any activation check, so a
revived collector never reaches the publisher. `opp_shooting_zone` is **not**
part of that drop: it is fenced, not retired.

One consequence for operators: `LegacyParityDiagnosticReader` no longer offers
a `traditional_opponent` read at all. With `general_opponent_stats` dropped
there is nothing to compare a candidate against, so the materialization records
an unavailable parity report for `traditional_opponent_season` — the same
treatment `traditional_opponent_l15` already had — rather than raising on a
missing table. `player_game_logs` and `player_per36` parity are unaffected.

Removal happens only under a separately approved cleanup issue, after the
activated streams have served a full cycle and rollback is no longer expected
to need the legacy read path.
