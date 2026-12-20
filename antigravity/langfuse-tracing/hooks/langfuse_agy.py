#!/usr/bin/env python3
"""Langfuse tracing for the Antigravity CLI (agy).

Runs as an agy `Stop` hook. agy pipes a JSON payload on stdin when a turn
ends. The hook answers `{}` at once, so the agent never waits on Langfuse,
then a detached child reads the conversation's transcript_full.jsonl and
uploads each new turn as one Langfuse trace over OTLP/HTTP JSON:

    Antigravity Turn            (agent)       user prompt -> final answer
      <model>                   (generation)  one per model call, with usage
        <tool name>             (tool)        one per tool call, with result

Langfuse v4 in events_only mode appends spans rather than updating them, so
each step is sent once: ~/.gemini/langfuse-state/<conversation>.json keeps
the last uploaded step and any opt-out ranges. Later additions go out as a
continuation trace (metadata agy.continuation = true).

Config: ~/.gemini/langfuse.json, same keys as ~/.codex/langfuse.json:
    enabled, public_key, secret_key, base_url, environment, user_id, tags,
    debug (optional), max_chars (optional, default 100000)

Environment overrides, read from agy's environment:
    LANGFUSE_AGY_ENABLED=0     skip tracing for this run
    LANGFUSE_AGY_TAGS          comma list; replaces the config tags
    LANGFUSE_AGY_METADATA      JSON object merged into trace metadata
    LANGFUSE_AGY_DEBUG=1       log to ~/.gemini/langfuse-hook.log
    LANGFUSE_AGY_SYNC=1        upload in the foreground (for testing)

Stdlib only; works with the macOS system python3.
"""

import base64
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone

VERSION = "0.2.1"
HOME = os.path.expanduser("~")
CONFIG_PATH = os.path.join(HOME, ".gemini", "langfuse.json")
STATE_DIR = os.path.join(HOME, ".gemini", "langfuse-state")
LOG_PATH = os.path.join(HOME, ".gemini", "langfuse-hook.log")
BRAIN_DIR = os.path.join(HOME, ".gemini", "antigravity-cli", "brain")

DEBUG = os.environ.get("LANGFUSE_AGY_DEBUG") == "1"

# Steps that carry the user's words, and steps that are bookkeeping rather
# than the result of a tool call.
USER_TYPES = {"USER_INPUT"}
MODEL_TYPES = {"PLANNER_RESPONSE"}
NON_TOOL_TYPES = USER_TYPES | MODEL_TYPES | {
    "SYSTEM_MESSAGE", "EPHEMERAL_MESSAGE", "CHECKPOINT", "CONVERSATION_HISTORY",
    "ERROR_MESSAGE", "TASK_BOUNDARY", "SUGGESTED_RESPONSES", "KI_INSERTION",
    "DIRECTORY_RULES", "BRAIN_UPDATE", "PLAN_INPUT", "MANAGER_FEEDBACK",
    "KNOWLEDGE_ARTIFACTS", "KNOWLEDGE_GENERATION", "RETRIEVE_MEMORY", "MEMORY",
    "CONFIG", "DUMMY", "FINISH", "NOTIFY_USER",
}
UNFINISHED_STATUSES = {"GENERATING", "PENDING", "QUEUED", "RUNNING", "WAITING", "UNSPECIFIED"}
USAGE_KEYS = {
    "input_tokens": "input",
    "output_tokens": "output",
    "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
}
TOOL_TIME_RE = re.compile(r"^Created At: (\S+)\s*\nCompleted At: (\S+)\s*\n?")


def log(msg):
    if not DEBUG:
        return
    try:
        with open(LOG_PATH, "a") as f:
            f.write("%s [%d] %s\n" % (datetime.now().isoformat(timespec="seconds"), os.getpid(), msg))
    except OSError:
        pass


# ---------------------------------------------------------------- config

def load_config():
    global DEBUG
    # An explicit opt-out must persist across resumes, even without keys.
    # Missing or temporarily unreadable settings leave prior uploads retryable.
    if os.environ.get("LANGFUSE_AGY_ENABLED") == "0":
        return {"enabled": False}
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        log("no usable config at %s: %s" % (CONFIG_PATH, e))
        return None
    if cfg.get("debug"):
        DEBUG = True
    if not cfg.get("enabled", True):
        log("tracing disabled")
        return {"enabled": False}
    if not cfg.get("public_key") or not cfg.get("secret_key"):
        log("config lacks public_key or secret_key")
        return None
    cfg.setdefault("base_url", "http://localhost:3100")
    cfg.setdefault("max_chars", 100000)
    tags = os.environ.get("LANGFUSE_AGY_TAGS")
    if tags is not None:
        cfg["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
    extra = os.environ.get("LANGFUSE_AGY_METADATA")
    cfg["extra_metadata"] = {}
    if extra:
        try:
            parsed = json.loads(extra)
            if isinstance(parsed, dict):
                cfg["extra_metadata"] = parsed
        except ValueError:
            log("LANGFUSE_AGY_METADATA is not JSON; ignored")
    return cfg


# ---------------------------------------------------------------- transcript

def transcript_path(payload):
    """Prefer transcript_full.jsonl: it keeps tool output and typed args."""
    given = payload.get("transcriptPath") or ""
    candidates = []
    if given:
        candidates.append(os.path.join(os.path.dirname(given), "transcript_full.jsonl"))
        candidates.append(given)
    conv = payload.get("conversationId")
    if conv:
        logs = os.path.join(BRAIN_DIR, conv, ".system_generated", "logs")
        candidates.append(os.path.join(logs, "transcript_full.jsonl"))
        candidates.append(os.path.join(logs, "transcript.jsonl"))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def wait_until_stable(path, settle=1.0, limit=8.0):
    """agy may still be writing the last steps when Stop fires."""
    deadline = time.time() + limit
    last = None
    while time.time() < deadline:
        try:
            st = os.stat(path)
            cur = (st.st_size, st.st_mtime)
        except OSError:
            return
        if cur == last:
            return
        last = cur
        time.sleep(settle)


def read_steps(path, stop_size=None):
    by_index = {}
    with open(path, "rb") as f:
        for raw in f:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                s = json.loads(line)
            except ValueError:
                continue  # a partial last line
            # A detached uploader may still be waiting on the lock when the
            # next turn starts with tracing disabled. Leave it to its own Stop.
            if stop_size is not None and s.get("type") in USER_TYPES and f.tell() - len(raw) >= stop_size:
                break
            by_index[s.get("step_index", len(by_index))] = s  # a rewritten step wins
    return [by_index[k] for k in sorted(by_index)]


def finished_prefix(steps):
    """Steps up to the first one still in progress."""
    out = []
    for s in steps:
        if s.get("status") in UNFINISHED_STATUSES:
            break
        out.append(s)
    return out


# The transcript's created_at has whole seconds only, which ties steps that
# happen in the same second, and Langfuse then shows them in reverse. agy's
# conversation database keeps nanosecond times in each step's metadata, a
# CortexStepMetadata protobuf; these are its google.protobuf.Timestamp fields.
STEP_TIME_FIELDS = {1: "created", 7: "finished", 32: "started", 8: "completed"}


def _varint(b, i):
    r = s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        s += 7
        if not c & 0x80:
            return r, i


def _pb_fields(b):
    """Top-level fields of a protobuf message: {field: [(wire_type, value)]}."""
    out, i = {}, 0
    while i < len(b):
        key, i = _varint(b, i)
        f, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(b, i)
        elif wt == 1:
            v, i = b[i:i + 8], i + 8
        elif wt == 5:
            v, i = b[i:i + 4], i + 4
        elif wt == 2:
            n, i = _varint(b, i)
            v, i = b[i:i + n], i + n
        else:
            raise ValueError("unsupported wire type %d" % wt)
        out.setdefault(f, []).append((wt, v))
    return out


def _step_times(meta):
    times = {}
    fields = _pb_fields(meta)
    for num, name in STEP_TIME_FIELDS.items():
        for wt, body in fields.get(num, [])[:1]:
            if wt != 2:
                continue
            ts = _pb_fields(body)
            secs = next((v for w, v in ts.get(1, []) if w == 0), 0)
            nanos = next((v for w, v in ts.get(2, []) if w == 0), 0)
            if secs:
                times[name] = secs + nanos / 1e9
    return times


def load_step_times(payload, transcript):
    """{step_index: {"created"|"finished"|"started"|"completed": epoch seconds}}, or {}."""
    conv = payload.get("conversationId")
    if not conv:
        return {}
    # <root>/brain/<conv>/.system_generated/logs/transcript*.jsonl -> <root>/conversations/<conv>.db
    candidates = []
    if transcript:
        root = transcript
        for _ in range(5):
            root = os.path.dirname(root)
        candidates.append(os.path.join(root, "conversations", conv + ".db"))
    candidates.append(os.path.join(os.path.dirname(BRAIN_DIR), "conversations", conv + ".db"))
    db_path = next((c for c in candidates if os.path.isfile(c)), None)
    if not db_path:
        log("no conversation database for %s; using whole-second transcript times" % conv)
        return {}
    # The database is in WAL mode. While agy has it open, a read-only
    # connection works. Once agy closes it, the -wal and -shm files are gone
    # and SQLite cannot open it read-only; everything is then in the main
    # file, so it is read as immutable instead.
    uri = "file:%s?mode=ro" % urllib.parse.quote(db_path)
    for attempt in (uri, uri + "&immutable=1"):
        out = {}
        try:
            db = sqlite3.connect(attempt, uri=True, timeout=2)
            try:
                for idx, meta in db.execute("SELECT idx, metadata FROM steps"):
                    if meta:
                        try:
                            out[idx] = _step_times(bytes(meta))
                        except (ValueError, IndexError):
                            pass
            finally:
                db.close()
            return out
        except sqlite3.Error as e:
            log("reading %s (%s) failed: %s" % (db_path, attempt.split("?", 1)[1], e))
    return {}


def split_turns(steps):
    turns, cur = [], []
    for s in steps:
        if s.get("type") in USER_TYPES and cur:
            turns.append(cur)
            cur = []
        cur.append(s)
    if cur:
        turns.append(cur)
    return turns


# ---------------------------------------------------------------- helpers

def parse_ts(value):
    if not value:
        return None
    try:
        v = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def ns(ts):
    return str(int(ts * 1e9))


def hex_id(seed, n):
    return hashlib.sha256(seed.encode()).hexdigest()[:n]


def clip(text, limit):
    if text is None:
        return None
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False)
    if len(text) > limit:
        return text[:limit] + "\n...[truncated %d chars]" % (len(text) - limit)
    return text


def strip_user_request(text):
    if not isinstance(text, str):
        return text
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.S)
    return m.group(1) if m else text


def tool_times(step):
    content = step.get("content")
    if isinstance(content, str):
        m = TOOL_TIME_RE.match(content)
        if m:
            return parse_ts(m.group(1)), parse_ts(m.group(2)), content[m.end():]
    return None, None, content


def attr(key, value):
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, (list, tuple)):
        return {"key": key, "value": {"arrayValue": {"values": [{"stringValue": str(v)} for v in value]}}}
    return {"key": key, "value": {"stringValue": value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}}


# ---------------------------------------------------------------- trace build

def build_turn_spans(turn, payload, cfg, turn_end_hint, step_times=None):
    step_times = step_times or {}

    def pt(step, key):
        """Precise time of a step event from the conversation database, if known."""
        return step_times.get(step.get("step_index"), {}).get(key)

    limit = int(cfg.get("max_chars", 100000))
    conv = payload.get("conversationId") or "unknown"
    root_conv = payload.get("rootConversationId") or conv
    is_sub = root_conv != conv
    trace_name = "Antigravity Subagent Turn" if is_sub else "Antigravity Turn"
    first_idx = turn[0].get("step_index", 0)
    seed = "agy:%s:%s" % (conv, first_idx)
    trace_id = hex_id(seed, 32)
    root_id = hex_id(seed + ":root", 16)

    times = [t for t in (pt(s, "created") or parse_ts(s.get("created_at")) for s in turn) if t]
    start = min(times) if times else time.time()
    precise_ends = [t for s in turn for t in (pt(s, "completed"), pt(s, "finished")) if t]
    if precise_ends:
        end = max(times + precise_ends)
    else:
        end = max(times + [turn_end_hint or 0]) if times else start

    user_steps = [s for s in turn if s.get("type") in USER_TYPES]
    user_text = strip_user_request(user_steps[0].get("content")) if user_steps else None
    planner = [s for s in turn if s.get("type") in MODEL_TYPES]
    final = next((s.get("content") for s in reversed(planner) if s.get("content")), None)
    models = sorted({s.get("model") for s in planner if s.get("model")})

    metadata = {
        "agy.conversation_id": conv,
        "agy.root_conversation_id": root_conv,
        "agy.turn_first_step": first_idx,
        "agy.cwd": payload.get("cwd"),
        "agy.workspace_paths": payload.get("workspacePaths"),
        "agy.models": models,
        "agy.termination_reason": payload.get("terminationReason"),
        "agy.hook_version": VERSION,
    }
    if not user_steps:
        metadata["agy.continuation"] = True  # later steps of an already-uploaded turn
    metadata.update(cfg.get("extra_metadata") or {})
    trace_attrs = [
        attr("langfuse.trace.name", trace_name),
        attr("session.id", root_conv),
    ]
    if cfg.get("user_id"):
        trace_attrs.append(attr("user.id", cfg["user_id"]))
    if cfg.get("tags"):
        trace_attrs.append(attr("langfuse.trace.tags", list(cfg["tags"])))
    if cfg.get("environment"):
        trace_attrs.append(attr("langfuse.environment", cfg["environment"]))

    spans = []

    def span(span_id, parent, name, kind, t0, t1, attrs, level=None, status_msg=None):
        a = list(trace_attrs) + [attr("langfuse.observation.type", kind)] + attrs
        if level:
            a.append(attr("langfuse.observation.level", level))
        if status_msg:
            a.append(attr("langfuse.observation.status_message", status_msg))
        s = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": name,
            "kind": 1,
            "startTimeUnixNano": ns(t0),
            "endTimeUnixNano": ns(max(t0, t1)),
            "attributes": a,
        }
        if parent:
            s["parentSpanId"] = parent
        if level == "ERROR":
            s["status"] = {"code": 2, "message": status_msg or ""}
        spans.append(s)

    # Walk the turn: each model call is a generation; the tool-result steps
    # after it are matched, in order, to its tool calls.
    pending_ctx = []  # what is new in the model's context since the last call
    if user_text:
        pending_ctx.append({"role": "user", "content": clip(user_text, limit)})
    i = 0
    n_steps = len(turn)
    while i < n_steps:
        s = turn[i]
        stype = s.get("type")
        if stype not in MODEL_TYPES:
            # Only steps before the segment's first model call reach here, as
            # when a turn continues after an earlier upload.
            if stype not in NON_TOOL_TYPES:
                pending_ctx.append({"role": "tool", "name": (stype or "").lower(), "content": clip(s.get("content"), limit)})
            i += 1
            continue
        idx = s.get("step_index", i)
        g_id = hex_id("%s:gen:%s" % (seed, idx), 16)
        g_start = pt(s, "created") or parse_ts(s.get("created_at")) or start
        # Collect this call's tool results: following steps until the next
        # model call or user input.
        j = i + 1
        results = []
        while j < n_steps and turn[j].get("type") not in MODEL_TYPES | USER_TYPES:
            if turn[j].get("type") not in NON_TOOL_TYPES:
                results.append(turn[j])
            j += 1
        nxt = turn[j] if j < n_steps else None
        g_end_candidates = [parse_ts(r.get("created_at")) for r in results[:1]]
        if nxt is not None:
            g_end_candidates.append(parse_ts(nxt.get("created_at")))
        g_end = (pt(s, "finished") or pt(s, "completed")
                 or next((t for t in g_end_candidates if t), None) or (end if nxt is None else g_start))

        usage = {}
        for k, v in s.items():
            if k.endswith("_tokens") and isinstance(v, (int, float)):
                usage[USAGE_KEYS.get(k, k)] = int(v)
        if usage:
            usage["total"] = sum(usage.get(k, 0) for k in ("input", "output", "cache_read_input_tokens", "cache_creation_input_tokens"))

        tool_calls = s.get("tool_calls") or []
        output = {"role": "assistant"}
        if s.get("content"):
            output["content"] = clip(s.get("content"), limit)
        if s.get("thinking"):
            output["thinking"] = clip(s.get("thinking"), limit)
        if tool_calls:
            output["tool_calls"] = [{"name": tc.get("name"), "args": tc.get("args")} for tc in tool_calls]

        status = s.get("status")
        level = "WARNING" if status == "CANCELED" else ("ERROR" if status == "ERROR" else None)
        g_attrs = [
            attr("langfuse.observation.input", json.dumps(pending_ctx, ensure_ascii=False)),
            attr("langfuse.observation.output", clip(json.dumps(output, ensure_ascii=False), limit * 3)),
            attr("langfuse.observation.metadata.agy.step_index", idx),
            attr("langfuse.observation.metadata.agy.status", status or ""),
        ]
        if s.get("model"):
            g_attrs.append(attr("langfuse.observation.model.name", s["model"]))
        if usage:
            g_attrs.append(attr("langfuse.observation.usage_details", json.dumps(usage)))
        span(g_id, root_id, s.get("model") or "model", "generation", g_start, g_end, g_attrs,
             level=level, status_msg=("step %s" % status.lower()) if level else None)

        pending_ctx = []
        for k, tc in enumerate(tool_calls):
            res = results[k] if k < len(results) else None
            t_id = hex_id("%s:tool:%s:%s" % (seed, idx, k), 16)
            t0 = t1 = None
            body = None
            if res is not None:
                t0, t1, body = tool_times(res)
                t0 = pt(res, "started") or pt(res, "created") or t0 or parse_ts(res.get("created_at")) or g_end
                nxt_after = results[k + 1] if k + 1 < len(results) else nxt
                t1 = pt(res, "completed") or t1 or (parse_ts(nxt_after.get("created_at")) if nxt_after else None) or t0
            else:
                t0 = t1 = g_end
            t_level = None
            t_msg = None
            if res is None:
                t_level, t_msg = "WARNING", "no result recorded"
            elif res.get("status") in ("ERROR", "CANCELED"):
                t_level = "ERROR" if res.get("status") == "ERROR" else "WARNING"
                t_msg = "tool %s" % res.get("status").lower()
            t_attrs = [
                attr("langfuse.observation.input", clip(json.dumps(tc.get("args"), ensure_ascii=False), limit)),
                attr("langfuse.observation.metadata.agy.tool_name", tc.get("name") or ""),
            ]
            if body is not None:
                t_attrs.append(attr("langfuse.observation.output", clip(body, limit)))
            if res is not None:
                t_attrs.append(attr("langfuse.observation.metadata.agy.step_index", res.get("step_index", -1)))
                t_attrs.append(attr("langfuse.observation.metadata.agy.step_type", res.get("type") or ""))
            span(t_id, g_id, tc.get("name") or "tool", "tool", t0, t1, t_attrs, level=t_level, status_msg=t_msg)
            pending_ctx.append({"role": "tool", "name": tc.get("name"), "content": clip(body, limit)})
        # Results beyond the declared tool calls still belong in the context.
        for extra in results[len(tool_calls):]:
            pending_ctx.append({"role": "tool", "name": (extra.get("type") or "").lower(), "content": clip(extra.get("content"), limit)})
        i = j

    root_level = None
    reason = payload.get("terminationReason")
    if any(s.get("status") == "ERROR" for s in planner) or reason == "ERROR":
        root_level = "ERROR"
    elif reason == "USER_CANCELED" or any(s.get("status") == "CANCELED" for s in planner):
        root_level = "WARNING"
    root_attrs = [
        attr("langfuse.observation.input", clip(user_text, limit) or ""),
        attr("langfuse.observation.output", clip(final, limit) or ""),
        attr("langfuse.trace.input", clip(user_text, limit) or ""),
        attr("langfuse.trace.output", clip(final, limit) or ""),
    ]
    for k, v in metadata.items():
        if v is None:
            continue
        root_attrs.append(attr("langfuse.trace.metadata." + k, v if isinstance(v, (str, int, float, bool)) else json.dumps(v)))
    span(root_id, None, trace_name, "agent", start, end, root_attrs, level=root_level,
         status_msg=reason if root_level else None)
    # The root is built last but starts first.
    spans.insert(0, spans.pop())
    enforce_order(spans)
    return trace_id, spans


def enforce_order(spans):
    """Make start times strictly increase, at Langfuse's millisecond resolution,
    in the order the spans were built: turn, model call, its tools in call
    order, next model call. Langfuse shows tied spans in reverse, and agy can
    give several steps the same time (whole-second fallback, or tool calls
    that never ran)."""
    prev_ms = None
    for s in spans:
        start = int(s["startTimeUnixNano"])
        if prev_ms is not None and start // 1000000 <= prev_ms:
            start = (prev_ms + 1) * 1000000
            s["startTimeUnixNano"] = str(start)
        if int(s["endTimeUnixNano"]) < start:
            s["endTimeUnixNano"] = str(start)
        prev_ms = start // 1000000


# ---------------------------------------------------------------- upload

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirect refused (%d)" % code, headers, fp)


def post_spans(cfg, spans):
    body = {
        "resourceSpans": [{
            "resource": {"attributes": [attr("service.name", "antigravity-cli")]},
            "scopeSpans": [{"scope": {"name": "langfuse-agy-hook", "version": VERSION}, "spans": spans}],
        }]
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    url = cfg["base_url"].rstrip("/") + "/api/public/otel/v1/traces"
    auth = base64.b64encode(("%s:%s" % (cfg["public_key"], cfg["secret_key"])).encode()).decode()
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json",
        "x-langfuse-sdk-name": "agy-langfuse-hook",
        "x-langfuse-sdk-version": VERSION,
        "x-langfuse-public-key": cfg["public_key"],
    })
    req.add_unredirected_header("Authorization", "Basic " + auth)
    # Proxies from the environment only: the default lookup asks macOS
    # SystemConfiguration, which is not safe in the forked child.
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler(urllib.request.getproxies_environment()),
        _NoRedirect(),
    )
    with opener.open(req, timeout=15) as resp:
        return resp.status, resp.read(2000).decode("utf-8", "replace")


def pending_steps(steps, state, disabled):
    """Keep opted-out steps separate from enabled uploads awaiting retry."""
    last = state.get("last_step", -1)
    seen = state.get("seen_step", last)
    skipped = state.get("skipped", [])
    # Without a transcript there is no trustworthy boundary. Exclude the
    # unseen batch on the next readable Stop, even if tracing has resumed.
    skip_batch = disabled or state.get("skip_unseen")
    if skip_batch and not steps:
        state["skip_unseen"] = True
        return []
    state.pop("skip_unseen", None)
    if skip_batch or state.get("skip_continuation"):
        # Include unfinished steps and late additions to a private turn.
        # A new USER_INPUT after tracing resumes starts the next public turn.
        state["skip_continuation"] = True
        end = seen
        for s in steps:
            idx = s.get("step_index", -1)
            if idx <= seen:
                continue
            if not skip_batch and s.get("type") in USER_TYPES:
                del state["skip_continuation"]
                break
            end = idx
        if end > seen:
            if skipped and skipped[-1][1] == seen:
                skipped[-1][1] = end
            else:
                skipped.append([seen + 1, end])
            state["skipped"] = skipped
            state["seen_step"] = end
    if disabled:
        return []
    pending = finished_prefix(s for s in steps if s.get("step_index", -1) > last
                              and not any(lo <= s["step_index"] <= hi for lo, hi in skipped))
    if pending:
        # Remember the enabled batch before posting. Even a failed first
        # upload can then be retried after intervening disabled turns.
        state["seen_step"] = max(state.get("seen_step", last), pending[-1]["step_index"])
    return pending


@contextmanager
def locked_state(path):
    # Never hold this lock over a network call. An opt-out must be durable
    # before the Stop hook's timeout even when earlier turns are uploading.
    with open(path + ".state.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path) as f:
                state = json.load(f)
        except FileNotFoundError:
            state = {}
        yield state
        if state:
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(state, f)
            os.replace(tmp, path)


def run(payload, stop_time, detach=False):
    cfg = load_config()
    if cfg is None:
        return
    disabled = not cfg.get("enabled", True)
    path = transcript_path(payload)
    if not path and not (disabled and payload.get("conversationId")):
        log("no transcript for conversation %s" % payload.get("conversationId"))
        return
    conv = payload.get("conversationId") or os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))
    payload.setdefault("conversationId", conv)
    stop_size = None if disabled else os.stat(path).st_size
    # Commit the opt-out before agy can resume this conversation. Only the
    # enabled upload path needs a background worker.
    if detach and not disabled:
        detach_child()

    os.makedirs(STATE_DIR, exist_ok=True)
    safe_conv = re.sub(r"[^A-Za-z0-9_-]", "_", conv) or "unknown"
    state_path = os.path.join(STATE_DIR, "%s.json" % safe_conv)
    with (nullcontext() if disabled else open(state_path + ".lock", "a")) as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        if path:
            wait_until_stable(path)
        try:
            steps = read_steps(path, stop_size) if path else []
        except OSError:
            if not disabled:
                raise
            steps = []
        with locked_state(state_path) as state:
            new = pending_steps(steps, state, disabled)
        if disabled:
            return
        turns = split_turns(new)
        step_times = load_step_times(payload, path) if turns else {}
        # The transcript's last write marks when the latest turn ended; it is
        # also right when the hook runs late or uploads an older conversation.
        try:
            last_write = min(os.stat(path).st_mtime, stop_time)
        except OSError:
            last_write = stop_time
        sent = 0
        for n, turn in enumerate(turns):
            is_last = n == len(turns) - 1
            hint = last_write if is_last else parse_ts(turns[n + 1][0].get("created_at"))
            trace_id, spans = build_turn_spans(turn, payload, cfg, hint, step_times)
            status, text = post_spans(cfg, spans)
            log("turn@%s steps=%d spans=%d trace=%s -> HTTP %s %s" % (
                turn[0].get("step_index"), len(turn), len(spans), trace_id, status, text[:120]))
            if not 200 <= status < 300:
                break
            # Reload to retain opt-outs committed while this POST was in flight.
            with locked_state(state_path) as state:
                state["last_step"] = turn[-1]["step_index"]
                if "skipped" in state:
                    state["skipped"] = [r for r in state["skipped"] if r[1] > state["last_step"]]
            sent += 1
        log("conversation %s: %d trace(s) uploaded, last step %s" % (conv, sent, state.get("last_step")))


def detach_child():
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    if devnull > 2:
        os.close(devnull)


def main():
    raw = sys.stdin.read()
    stop_time = time.time()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    sys.stdout.write("{}\n")
    sys.stdout.flush()
    log("hook %s conversation=%s root=%s reason=%s transcript=%s" % (
        payload.get("hookEventName"), payload.get("conversationId"), payload.get("rootConversationId"),
        payload.get("terminationReason"), payload.get("transcriptPath")))

    sync = os.environ.get("LANGFUSE_AGY_SYNC") == "1"
    try:
        run(payload, stop_time, detach=not sync)
    except urllib.error.HTTPError as e:
        body = e.read(500).decode("utf-8", "replace")
        log("upload failed with HTTP %d %s: %s" % (e.code, e.reason, body))
    except urllib.error.URLError as e:
        log("upload failed (is Langfuse reachable at base_url?): %s" % e)
    except Exception:
        log("error: " + traceback.format_exc())
    if not sync:
        os._exit(0)


if __name__ == "__main__":
    main()
