# Memory M.4: concurrency and idempotency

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
