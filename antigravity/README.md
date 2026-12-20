# langfuse-tracing (Antigravity CLI)

An agy `Stop` hook that uploads each finished turn to Langfuse as OTLP/HTTP JSON (`/api/public/otel/v1/traces`). It uses only the Python 3 standard library and runs on macOS. It should also work on Linux (untested), but not on Windows.

```text
Antigravity Turn      agent        user prompt -> final answer
  <model>             generation   one per model call, with token usage
    <tool name>       tool         one per tool call, with its result
```

- The session id is the root conversation id. A subagent's turns upload as `Antigravity Subagent Turn` in the same session once the subagent finishes.
- The hook answers `{}` and forks, so agy does not wait for the upload.
- It ships as a plugin instead of an entry in `~/.gemini/config/hooks.json`, because tools like `cmux` rewrite that file on launch.

## Config

`~/.gemini/langfuse.json` keys: `enabled` (default true), `public_key`, `secret_key`, `base_url` (default `http://localhost:3100`), `environment`, `user_id`, `tags`, `debug`, `max_chars` (default 100000).

| Env var | Effect |
|---|---|
| `LANGFUSE_AGY_ENABLED=0` | skips this run, even if you later resume the conversation with tracing enabled |
| `LANGFUSE_AGY_TAGS` | comma list; replaces the config tags |
| `LANGFUSE_AGY_METADATA` | JSON object merged into the trace metadata |
| `LANGFUSE_AGY_DEBUG=1` | logs to `~/.gemini/langfuse-hook.log` |
| `LANGFUSE_AGY_SYNC=1` | uploads in the foreground |

## Inputs

- Steps come from `~/.gemini/antigravity-cli/brain/<conv>/.system_generated/logs/transcript_full.jsonl`.
- The transcript's `created_at` has whole seconds only. Precise times come from `~/.gemini/antigravity-cli/conversations/<conv>.db`, table `steps`, column `metadata`. That column is a CortexStepMetadata protobuf: field 1 is created, 7 finished generating, 32 started, 8 completed. A generation spans created to finished; a tool spans started to completed.
- Start times are then forced to increase strictly at millisecond resolution, because Langfuse shows tied spans in reverse order.
- The database is in WAL mode. Once agy closes it, the `-wal` and `-shm` files are gone and a `mode=ro` open fails, so the hook retries with `immutable=1`.

## Send-once state

Langfuse v4 does not upsert re-sent spans, so `~/.gemini/langfuse-state/<conv>.json` records the last uploaded step. Steps that a turn gains after its upload go out as a continuation trace (`agy.continuation = true`).

With `LANGFUSE_AGY_ENABLED=0` or `"enabled": false`, the Stop hook records skipped step numbers locally before returning. It saves no transcript text. On resume, the hook skips late additions to the private turn until the next user prompt. Earlier failed uploads remain eligible for retry.

If the transcript is missing or unreadable during an opt-out, the hook skips all unseen steps at the next readable Stop. This can exclude the first turn after tracing resumes.

Keep the state file for any conversation containing private turns. Deleting it also removes the exclusions and makes the full transcript eligible for upload. Versions before 0.2.1 did not record exclusions, so start a fresh conversation if you opted out under an older version.

Only re-upload a conversation if every turn is safe to share.
1. Run `DELETE /api/public/traces/{id}` for each of its traces.
2. Wait until `GET /api/public/v2/observations?traceId={id}` returns nothing.
3. Remove the conversation's state file.

## Test

```sh
cd antigravity/langfuse-tracing && python3 -m unittest discover -s tests -v
```

- `tests/test_hook.py` runs on fixtures and needs neither agy nor a Langfuse server. It covers the protobuf times and the read-only database fallback, turn splitting, span tree and order, continuation traces, error and canceled steps, config overrides, and the send-once state. Uploads are faked, and `~/.gemini` is never touched.
- `tests/test_local_transcripts.py` is a smoke test. It builds the spans of every agy conversation on the machine, without uploading anything, and checks their order and end times. It is skipped when there are none.

The hook has not been tested with the Antigravity IDE, which reportedly runs hooks only in the CLI.
