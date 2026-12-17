# Memory M.4: concurrency and idempotency

## M.4.1c intermediate acceptance (2026-12-17)

At `75702a6c3355` the full isolated backend suite passed **428/428**, including
the OpenAPI snapshot (with the four administrative analytics additions) and the
HTTP/NDJSON examples. The isolated PostgreSQL/S3 suite passed **40/40**. No
frontend files changed relative to `main`, so the previously successful frontend
tests, lint, and build were not repeated. `git diff --check` passed. The first
attempts exposed only mistakes in new acceptance tests (an Inspector assertion and
a duplicate schema fixture); corrected tests passed. No application regression was
found.

The new migration cases cover a fresh schema, a populated schema before M.4.1a,
and a populated schema after M.4.1a, on both SQLite and PostgreSQL. Running the
complete migration list twice preserves synthetic users, conversations, messages,
GenerationRuns, Memory, and AI Usage. SQLite additionally reruns the database
startup initializer twice. SQLAlchemy can read the upgraded Memory row; its three
source fields remain NULL. The extraction receipt table starts empty, with the
GenerationRun primary key, user/GenerationRun cascade foreign keys, status check,
and user index. The named Memory uniqueness constraint remains in place. No
historical extraction receipt is backfilled or enqueued. Existing Memory tests
cover new eligible runs, legacy skipping, source freshness, concurrent claims,
atomic patch/receipt completion, rollback, replay, restart, cancellation, queue
limits, and done before extraction. The PostgreSQL tests exercise concurrent
upserts and receipt claims with independent sessions; all AI calls use mocks.

The durable claim is deliberately at most once for a run. A process crash after
claiming can leave an extraction unperformed; startup marks processing as
interrupted, without automatic replay. This preserves the no-duplicate-call
policy but does not guarantee eventual extraction. Provenance from simultaneous
source timestamps remains conservatively ambiguous as described below.

### Local migration and recovery procedure

The current local `.env` selects SQLite at
`/Users/apple/Desktop/velorian/backend/data/velorian.db` and local uploads at
`/Users/apple/Desktop/velorian/backend/data/uploads`. The default URL in
`app/core/config.py` also points into `backend/data`, but an environment override
can change this; a relative SQLite URL is resolved from the process working
directory. Check the effective `DATABASE_URL` and `UPLOAD_DIR` before backup.
For the **current** SQLite/local-storage configuration, copying all of
`backend/data` while the backend is stopped includes the database, any SQLite
WAL/SHM sidecars, and uploads. It is insufficient if either path is moved outside
that directory or storage changes to S3. This acceptance did not read or migrate
the working database.

Stop all backend processes before backup, manual migration, or restore. From the
repository root, create a backup outside the repository:

```sh
cd backend
backup_dir="$HOME/velorian-backups/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$backup_dir"
cp -a data "$backup_dir/data"
```

Keep `backup_dir` available for recovery. The exact manual command to apply all
pending migrations to the **configured local database** is:

```sh
cd backend
.venv/bin/python -c 'from app.core.database import engine
from app.core.migrations import run_migrations
with engine.begin() as connection:
    run_migrations(connection)'
```

`init_database()` already applies pending migrations at backend startup, so the
manual command is optional. Back up before the first startup with new code. To
restore the saved SQLite database and local files, stop the backend again and use
the same `backup_dir` from above:

```sh
cd backend
replaced_dir="../velorian-data-before-restore-$(date +%Y%m%d-%H%M%S)"
mv data "$replaced_dir"
cp -a "$backup_dir/data" data
```

Keep `replaced_dir` until the restored application is verified. A PostgreSQL
installation needs its own consistent database backup and restore procedure; a
copy of `backend/data` does not cover PostgreSQL.

## M.4.1b update: durable extraction receipts

Migration `20261217_02_memory_extraction_runs` creates `memory_extraction_runs`.
Its primary key is `generation_run_id`; other fields are `user_id`, `status`,
`created_at`, nullable `started_at`/`finished_at`, and a safe `error_code`. Both
GenerationRun and user references cascade on deletion. No message text, patch,
prompt, or provider response is stored in the receipt.

After the existing preliminary filter, the worker validates the completed run's
server-side source/ownership and atomically inserts a receipt using conflict-ignore
SQL. Only the caller receiving the newly inserted processing row can dispatch AI,
and only after its claim commit is acknowledged. Existing rows in any state prevent
another dispatch. Connections, SQL sessions and the Memory SQL execution slot are
released before waiting for the provider. All DB work uses the existing M.2 limiter.
This remains background work after done and does not change queue limits.

| State | Meaning and policy |
| --- | --- |
| processing | Durable dispatch right granted; another caller cannot take over. |
| completed | Valid patch and receipt committed together, including empty, fully filtered, stale or duplicate-only patches. |
| skipped | Known pre-dispatch exclusion: legacy history unknown or provider unavailable. No automatic retry. |
| failed | Provider failure/invalid output or persistence not confirmed. No automatic retry. |
| interrupted | Cancellation or unfinished processing found at startup. No automatic retry. |

The transition to completed shares the patch's transaction. On a confirmed rollback,
facts and completed both roll back; a separate best-effort transition records failure.
On ambiguous claim commit, no AI call is made. On ambiguous final commit, the worker
does not repeat AI or the patch; a conditional failure transition cannot overwrite
completed. If the DB remains unavailable, processing may remain until startup.

Startup reconciles processing to interrupted before accepting Memory tasks, without
an age timeout, invoking AI, or modifying GenerationRun. Graceful shutdown uses the
existing queue cancellation and M.2 SQL drain; a late successful completion cannot
be changed to interrupted. If cancellation obscures the claim result, its durable
processing row is also reconciled at next startup. Queued work discarded before
claim has no receipt and has not spent AI tokens.

Legacy policy: a run created at or before this migration's recorded `applied_at`
has no reliable extraction history. If explicitly resubmitted, it gets skipped with
`LEGACY_HISTORY_UNKNOWN`. The migration does not backfill fictional completed rows,
enqueue historical work, or touch existing Memory. New retry/edit generations have
new IDs and remain eligible. The same HTTP request/reconnect cannot create another
extraction. Standalone Memory helpers without a GenerationRun retain their existing
behavior; durable extraction idempotency applies to the GenerationRun-backed path.

Verification: **237 SQLite/profile tests passed**, including a new Python process
reading the same isolated DB, manager recreation, concurrent claims, atomic rollback,
ambiguous commits, cancellation/shutdown, legacy exclusion and startup reconciliation.
The M.4 replay regression changed from **2 to 1 extractor calls and usage rows**.
**4 PostgreSQL tests passed** for cumulative migrations, concurrent claim and source
freshness. Temporary schemas, container and network were removed; S3 was not used.

Limitations: a DB receipt cannot make an external provider call exactly-once. A
process crash after claiming may lose an extraction even if no provider call started;
after dispatch, outcome/usage may be uncertain. This policy avoids automatic repeated
token spend. Failed/interrupted/skipped receipts are terminal, without automatic
recovery or a user retry UI. No in-memory set of processed IDs or arbitrary dedup
window is used. Further recovery policy belongs to a separate stage.

The manual migration command documented below applies both M.4.1a and M.4.1b;
it was not executed against the working user database.

## M.4.1a update: fact freshness is protected

Migration `20261217_01_memory_provenance` adds nullable `source_message_id`,
`source_generation_run_id`, and `source_created_at` to `structured_memory_items`.
Legacy rows keep their original contents and NULL provenance. These are historical
references without foreign keys, so deleting a source conversation/message neither
deletes Memory nor erases its freshness guard. User deletion retains its existing
cascade behavior. Sources that no longer exist cannot authorize new writes.

The background worker resolves a completed GenerationRun's original user message
and validates its role, conversation, and user ownership inside its own SQL worker
session. Only independent scalar metadata reaches the Memory upsert. Neither AI
output nor prompts/context contain provenance. Retry/edit use the new source user
messages already created by the existing routes.

SQLite and PostgreSQL use `INSERT ... ON CONFLICT DO UPDATE ... WHERE` for named
facts. The same statement checks provenance and writes the value: only a strictly
newer source `Message.created_at` may replace a sourced value. A newer confirmation
of the same value advances provenance. Reprocessing the same source is a no-op for
that named fact. A confirmed source may upgrade a legacy row; standalone writes
without provenance may create/update legacy facts but cannot overwrite sourced
ones. Stale keys are skipped independently of other keys in an atomic patch.
New decisions carry provenance and keep existing accumulation/exact deduplication.

Timestamps use UTC with the database's existing microsecond precision. Different
messages with identical timestamps are ambiguous: keep the already stored sourced
fact, without sorting random UUIDs. This is deliberately conservative and does not
claim a total order for simultaneous source statements. Changing message timestamps
after extraction is not an ordering mechanism.

The reverse-completion regression below now expects the newer value to survive.
Verification: the final SQLite profile passed **159 tests**, followed by **1**
additional UTC/microsecond regression. The PostgreSQL-only isolated run passed
**3 tests**: legacy migration and concurrent upserts for both absent and existing
keys. All temporary schemas, container, and compose network were removed; S3 was
not started. The work did not apply migrations to a working user database.

Apply the migration manually from the repository root, using your intended local
environment configuration:

```sh
cd backend
.venv/bin/python -c 'from app.core.database import engine
from app.core.migrations import run_migrations
with engine.begin() as connection:
    run_migrations(connection)'
```

The command is documented only; it was not run against the local user database.
Durable MemoryJob dispatch/processing deduplication remains **M.4.1b**. AI Usage is
not a Memory commit receipt. This stage does not suppress repeated extractor calls
on internal replay, add a processing ledger, or implement fact-version history.

## Historical M.4 verification

Base: `549df32902e7a9a753aaa39e7cfb899067bc265e`, branch `fix/memory-reliability`.
Tests use isolated SQLite, independent read sessions, mock AI providers, and explicit
asyncio events. No production data or external services are used.

## Verified guarantees

- Two jobs of one user run sequentially through the existing MemoryTaskManager.
  Another user's extraction and persistence can complete while the first is blocked.
- Updating the same preference through this queue leaves one named record.
  Identical decisions in successive queued patches produce one decision per user.
- A failed extraction releases the user's slot; the next job persists successfully.
  AI Usage records the failed and successful attempts separately.
- HTTP replay with the same X-Request-ID and reconnect do not repeat extraction,
  create additional runs, or update existing Memory timestamps.
- Calling the generation executor again for a completed run does not repeat either
  the chat or Memory provider call (the existing state transition rejects execution).
- Retry and edit with new request IDs remain new operations. Three deliberate
  generations produce three chat calls and three Memory calls with their own usage.
- Applying an identical patch preserves row identities and values and does not
  append identical decisions. This is content idempotency, not a strict SQL no-op:
  existing named upserts update `updated_at` and commit again.

## Confirmed limitation: source order differs from completion order

`test_reverse_generation_completion_characterizes_missing_fact_provenance` creates
two source messages of the same user in different conversations. The old message
has an earlier explicit `created_at`. Its chat provider is held on an event while
the newer generation finishes, extracts Memory, and stores the new preference.
Releasing the old generation causes its later Memory job to overwrite that value.
Both GenerationRuns remain completed. The final old value is asserted explicitly
as a characterization of the defect, not as the desired freshness contract.

Cause: generation_worker reserves the Memory job only after response finalization;
memory_tasks serializes submission order; the named Memory record has no source
message/run identity or source order. Its `updated_at` describes persistence time.
Sorting the currently queued jobs cannot protect against an older generation that
has not yet finished, or against a previously applied patch after process restart.

M.4.1 should persist source provenance for named facts and compare source order
atomically with each upsert. Define a stable order across conversations using
existing message creation metadata plus a unique tie breaker; retry/edit must refer
to their newly created source messages. Do not infer freshness from AI completion.
This needs a schema migration and is deliberately not implemented in M.4.

## Confirmed boundary: no durable Memory job deduplication

`test_finished_memory_job_replay_characterizes_missing_durable_dedup` submits the
same MemoryJob again after it has finished. Its ID is no longer in `_active` or
`_pending`; the queue accepts it and calls the extractor twice. AI Usage correctly
records two real calls with the same correlation ID. Row identities/values and the
decision count remain unchanged for an identical patch.

This is an internal replay, not an HTTP replay/reconnect: the existing HTTP path
does not resubmit a completed run. It nevertheless means the queue cannot promise
durable exactly-once extraction. A changed replay could also overwrite newer facts.
Do not use AI Usage as a commit receipt: provider success does not establish that
Memory persistence committed. A bounded cache or time window would not solve this.

M.4.1 can add a persistent processing receipt keyed by GenerationRun and atomically
commit it with the patch, with explicit semantics for extraction failure, rejected
patches, and uncertain commits. A provider call and a database commit cannot be
made one atomic operation: crash-safe at-most-once AI dispatch additionally requires
an explicit durable claim/recovery policy and may trade away automatic retries.

## Scope and acceptance

No application logic changed. These two boundaries require provenance/processing
state and should be addressed in M.4.1 before claiming full freshness or durable
idempotency. Existing single-process queue limits (2 active, 32 waiting), atomic
patches, SQL thread/session isolation, security filters, and done-before-Memory
remain covered by the profile regression run. Concurrent writes for the same user
are tested through the production queue, which serializes them; this is not a
claim about uncoordinated direct transactions or multi-process PostgreSQL writers.
PostgreSQL/S3 were not started because no new database-level concurrency guarantee
or SQL implementation was introduced in this stage.

Final profile run: **213 passed** (Memory, Context Builder, generation state,
persistence, reconnect, orphan recovery, independent generations, backend contracts).
`git diff --check` passed. The passing characterization tests intentionally expose
the two unresolved boundaries above; they do not certify those defects as fixed.
