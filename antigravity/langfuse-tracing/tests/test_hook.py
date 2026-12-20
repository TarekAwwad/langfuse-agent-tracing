#!/usr/bin/env python3
"""Unit tests for hooks/langfuse_agy.py on hand-made fixtures.

They need no agy install and no Langfuse server, and never touch ~/.gemini:
each test points the hook's paths at a temporary directory, and uploads are
faked.

Run from antigravity/langfuse-tracing:

    python3 -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("langfuse_agy", os.path.join(HERE, "..", "hooks", "langfuse_agy.py"))
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


# ---------------------------------------------------------------- fixtures

T0 = hook.parse_ts("2026-12-01T10:00:00+00:00")


def step(idx, type_, sec, status="DONE", **fields):
    """A transcript_full.jsonl step created `sec` seconds after T0."""
    s = {"step_index": idx, "type": type_, "status": status,
         "created_at": "2026-12-01T10:%02d:%02dZ" % divmod(sec, 60)}
    s.update(fields)
    return s


def tool_result(idx, sec, done_sec, body, status="DONE"):
    """A tool result. agy starts its content with local-time start and end lines."""
    content = "Created At: 2026-12-01T11:%02d:%02d+01:00\nCompleted At: 2026-12-01T11:%02d:%02d+01:00\n%s" % (
        divmod(sec, 60) + divmod(done_sec, 60) + (body,))
    return step(idx, "GENERIC", sec, status, content=content)


def first_turn():
    return [
        step(0, "USER_INPUT", 0, content="<USER_REQUEST>\nlist the files\n</USER_REQUEST>"),
        step(1, "PLANNER_RESPONSE", 0, model="m1", input_tokens=100, output_tokens=20, cache_read_tokens=50,
             thinking="look first",
             tool_calls=[{"name": "run_command", "args": {"cmd": "ls"}},
                         {"name": "read_file", "args": {"path": "a.txt"}}]),
        tool_result(2, 1, 2, "a.txt\n"),
        tool_result(3, 2, 2, "hello\n"),
        step(4, "PLANNER_RESPONSE", 3, model="m1", content="There is one file.", input_tokens=10, output_tokens=5),
    ]


def second_turn():
    return [
        step(5, "USER_INPUT", 60, content="thanks"),
        step(6, "PLANNER_RESPONSE", 61, model="m1", content="You're welcome."),
    ]


PAYLOAD = {"conversationId": "conv-1", "rootConversationId": "conv-1", "cwd": "/work"}
CFG = {"public_key": "pk", "secret_key": "sk", "max_chars": 1000, "tags": ["t1", "t2"],
       "environment": "test", "user_id": "u1", "extra_metadata": {"initiator": "claude-code"}}


def build(turn, payload=None, cfg=None, hint=None, times=None):
    return hook.build_turn_spans(turn, dict(payload or PAYLOAD), dict(cfg or CFG), hint, times)


def attrs(span):
    """A span's OTLP attributes as a plain dict."""
    out = {}
    for a in span["attributes"]:
        v = a["value"]
        if "arrayValue" in v:
            out[a["key"]] = [x["stringValue"] for x in v["arrayValue"]["values"]]
        elif "intValue" in v:
            out[a["key"]] = int(v["intValue"])
        else:
            out[a["key"]] = next(iter(v.values()))
    return out


def start_ms(span):
    return int(span["startTimeUnixNano"]) // 10**6


# Protobuf encoding, to build CortexStepMetadata blobs.

def varint(n):
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb_field(num, wire_type, value):
    key = varint(num << 3 | wire_type)
    if wire_type == 0:
        return key + varint(value)
    if wire_type == 2:
        return key + varint(len(value)) + value
    return key + value  # wire types 1 and 5: fixed-width bytes


def pb_timestamp(num, secs, nanos=0):
    """A google.protobuf.Timestamp in field `num`."""
    return pb_field(num, 2, pb_field(1, 0, secs) + (pb_field(2, 0, nanos) if nanos else b""))


# created (1), finished (7), started (32) and completed (8), among fields the hook must skip.
STEP_META = (pb_timestamp(1, 1800000000, 250000000) + pb_field(3, 0, 7) + pb_field(4, 1, b"\0" * 8)
             + pb_field(5, 5, b"\0" * 4) + pb_timestamp(7, 1800000001) + pb_timestamp(32, 1800000002, 5)
             + pb_timestamp(8, 1800000003, 999999999) + pb_field(9, 2, b"unrelated"))
STEP_META_TIMES = {"created": 1800000000 + 250000000 / 1e9, "finished": 1800000001.0,
                   "started": 1800000002 + 5 / 1e9, "completed": 1800000003 + 999999999 / 1e9}


class Sandboxed(unittest.TestCase):
    """Points the hook's paths at a temp dir and clears LANGFUSE_AGY_* env vars."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="langfuse-agy-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        gemini = os.path.join(self.tmp, ".gemini")
        for name, value in {
            "CONFIG_PATH": os.path.join(gemini, "langfuse.json"),
            "STATE_DIR": os.path.join(gemini, "langfuse-state"),
            "LOG_PATH": os.path.join(gemini, "langfuse-hook.log"),
            "BRAIN_DIR": os.path.join(gemini, "antigravity-cli", "brain"),
            "DEBUG": False,
        }.items():
            patcher = mock.patch.object(hook, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in [k for k in os.environ if k.startswith("LANGFUSE_AGY_")]:
            del os.environ[key]

    def write_transcript(self, conv, steps, name="transcript_full.jsonl"):
        logs = os.path.join(hook.BRAIN_DIR, conv, ".system_generated", "logs")
        os.makedirs(logs, exist_ok=True)
        path = os.path.join(logs, name)
        with open(path, "w") as f:
            f.writelines(json.dumps(s) + "\n" for s in steps)
        return path

    def write_config(self, cfg):
        os.makedirs(os.path.dirname(hook.CONFIG_PATH), exist_ok=True)
        with open(hook.CONFIG_PATH, "w") as f:
            json.dump(cfg, f)


# ---------------------------------------------------------------- tests

class ProtobufTimesTest(Sandboxed):

    def test_reads_the_four_step_timestamps_and_skips_other_fields(self):
        self.assertEqual(hook._step_times(STEP_META), STEP_META_TIMES)

    def test_timestamp_without_seconds_is_ignored(self):
        self.assertEqual(hook._step_times(pb_timestamp(1, 0, 5)), {})

    def test_malformed_metadata_raises(self):
        with self.assertRaises(ValueError):
            hook._step_times(bytes([0x0F]))  # wire type 7 does not exist
        with self.assertRaises(IndexError):
            hook._step_times(bytes([0x08]))  # varint field cut off

    def test_loads_times_from_a_closed_wal_database(self):
        transcript = self.write_transcript("conv-db", first_turn())
        db_dir = os.path.join(os.path.dirname(hook.BRAIN_DIR), "conversations")
        os.makedirs(db_dir)
        db_path = os.path.join(db_dir, "conv-db.db")
        db = sqlite3.connect(db_path)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE steps (idx integer PRIMARY KEY, metadata blob)")
        db.executemany("INSERT INTO steps VALUES (?, ?)", [(0, STEP_META), (1, bytes([0x0F])), (2, None)])
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()
        # What agy leaves behind: everything in the main file, no -wal or -shm.
        for suffix in ("-wal", "-shm"):
            if os.path.exists(db_path + suffix):
                os.remove(db_path + suffix)
        # The corrupt row and the empty row are skipped.
        self.assertEqual(hook.load_step_times({"conversationId": "conv-db"}, transcript), {0: STEP_META_TIMES})

    def test_no_database_gives_no_times(self):
        transcript = self.write_transcript("conv-nodb", first_turn())
        self.assertEqual(hook.load_step_times({"conversationId": "conv-nodb"}, transcript), {})
        self.assertEqual(hook.load_step_times({}, transcript), {})


class TranscriptTest(Sandboxed):

    def test_read_steps_orders_by_index_keeps_rewrites_and_skips_a_partial_line(self):
        path = self.write_transcript("conv-r", [])
        with open(path, "w") as f:
            f.write(json.dumps(step(1, "PLANNER_RESPONSE", 1, status="RUNNING")) + "\n\n")
            f.write(json.dumps(step(0, "USER_INPUT", 0, content="hi")) + "\n")
            f.write(json.dumps(step(1, "PLANNER_RESPONSE", 1, content="done")) + "\n")
            f.write('{"step_index": 2, "ty')
        steps = hook.read_steps(path)
        self.assertEqual([s["step_index"] for s in steps], [0, 1])
        self.assertEqual(steps[1]["status"], "DONE")

    def test_finished_prefix_stops_at_the_first_unfinished_step(self):
        steps = first_turn()
        steps[2]["status"] = "RUNNING"
        self.assertEqual([s["step_index"] for s in hook.finished_prefix(steps)], [0, 1])

    def test_split_turns_starts_a_turn_at_each_user_input(self):
        turns = hook.split_turns(first_turn() + second_turn())
        self.assertEqual([[s["step_index"] for s in t] for t in turns], [[0, 1, 2, 3, 4], [5, 6]])
        # Steps before any user input (a continuation) form their own group.
        turns = hook.split_turns(first_turn()[3:] + second_turn())
        self.assertEqual([[s["step_index"] for s in t] for t in turns], [[3, 4], [5, 6]])

    def test_transcript_path_prefers_the_full_transcript(self):
        full = self.write_transcript("conv-p", first_turn())
        short = self.write_transcript("conv-p", first_turn(), name="transcript.jsonl")
        self.assertEqual(hook.transcript_path({"transcriptPath": short}), full)
        self.assertEqual(hook.transcript_path({"conversationId": "conv-p"}), full)
        self.assertIsNone(hook.transcript_path({"conversationId": "missing"}))

    def test_tool_times_parses_the_prefix_and_returns_the_body(self):
        t0, t1, body = hook.tool_times(tool_result(2, 1, 2, "a.txt\n"))
        self.assertEqual((t0, t1, body), (T0 + 1, T0 + 2, "a.txt\n"))
        self.assertEqual(hook.tool_times({"content": "plain"}), (None, None, "plain"))

    def test_text_helpers(self):
        self.assertEqual(hook.strip_user_request("x <USER_REQUEST>\n hi \n</USER_REQUEST> y"), "hi")
        self.assertEqual(hook.strip_user_request("hi"), "hi")
        self.assertEqual(hook.clip("abcdef", 4), "abcd\n...[truncated 2 chars]")
        self.assertEqual(hook.clip({"a": 1}, 100), '{"a": 1}')
        self.assertIsNone(hook.clip(None, 4))


class EnforceOrderTest(unittest.TestCase):

    def test_ties_move_one_millisecond_later_and_ends_follow(self):
        def span(start, end):
            return {"startTimeUnixNano": str(start * 10**6), "endTimeUnixNano": str(end * 10**6)}
        spans = [span(1000, 5000), span(1000, 1000), span(1000, 1000), span(900, 2000), span(3000, 3500)]
        hook.enforce_order(spans)
        self.assertEqual([start_ms(s) for s in spans], [1000, 1001, 1002, 1003, 3000])
        self.assertEqual([int(s["endTimeUnixNano"]) // 10**6 for s in spans], [5000, 1001, 1002, 2000, 3500])


class BuildTurnSpansTest(Sandboxed):

    def assertIncreasing(self, spans):
        starts = [start_ms(s) for s in spans]
        self.assertEqual(starts, sorted(set(starts)), "start times must strictly increase")
        for s in spans:
            self.assertGreaterEqual(int(s["endTimeUnixNano"]), int(s["startTimeUnixNano"]), s["name"])

    def test_span_tree(self):
        trace_id, spans = build(first_turn(), hint=T0 + 60)
        self.assertEqual([s["name"] for s in spans], ["Antigravity Turn", "m1", "run_command", "read_file", "m1"])
        root, gen1, run_cmd, read, gen2 = spans
        self.assertNotIn("parentSpanId", root)
        self.assertEqual([s["parentSpanId"] for s in spans[1:]],
                         [root["spanId"], gen1["spanId"], gen1["spanId"], root["spanId"]])
        self.assertEqual({s["traceId"] for s in spans}, {trace_id})
        self.assertEqual(len({s["spanId"] for s in spans}), len(spans))
        self.assertEqual([attrs(s)["langfuse.observation.type"] for s in spans],
                         ["agent", "generation", "tool", "tool", "generation"])
        self.assertIncreasing(spans)

    def test_trace_attributes(self):
        _, spans = build(first_turn(), hint=T0 + 60)
        a = attrs(spans[0])
        self.assertEqual(a["langfuse.trace.name"], "Antigravity Turn")
        self.assertEqual(a["langfuse.trace.input"], "list the files")
        self.assertEqual(a["langfuse.trace.output"], "There is one file.")
        self.assertEqual(a["session.id"], "conv-1")
        self.assertEqual(a["user.id"], "u1")
        self.assertEqual(a["langfuse.trace.tags"], ["t1", "t2"])
        self.assertEqual(a["langfuse.environment"], "test")
        self.assertEqual(a["langfuse.trace.metadata.initiator"], "claude-code")
        self.assertEqual(a["langfuse.trace.metadata.agy.cwd"], "/work")
        self.assertEqual(a["langfuse.trace.metadata.agy.models"], '["m1"]')
        self.assertNotIn("langfuse.trace.metadata.agy.continuation", a)
        self.assertNotIn("langfuse.observation.level", a)

    def test_generations_carry_usage_context_and_output(self):
        _, (root, gen1, run_cmd, read, gen2) = build(first_turn(), hint=T0 + 60)
        a = attrs(gen1)
        self.assertEqual(a["langfuse.observation.model.name"], "m1")
        self.assertEqual(json.loads(a["langfuse.observation.usage_details"]),
                         {"input": 100, "output": 20, "cache_read_input_tokens": 50, "total": 170})
        self.assertEqual(json.loads(a["langfuse.observation.input"]), [{"role": "user", "content": "list the files"}])
        out = json.loads(a["langfuse.observation.output"])
        self.assertEqual(out["thinking"], "look first")
        self.assertEqual([c["name"] for c in out["tool_calls"]], ["run_command", "read_file"])
        # The next model call's input is what the tools returned.
        self.assertEqual(json.loads(attrs(gen2)["langfuse.observation.input"]),
                         [{"role": "tool", "name": "run_command", "content": "a.txt\n"},
                          {"role": "tool", "name": "read_file", "content": "hello\n"}])
        self.assertEqual(json.loads(attrs(run_cmd)["langfuse.observation.input"]), {"cmd": "ls"})
        self.assertEqual(attrs(run_cmd)["langfuse.observation.output"], "a.txt\n")

    def test_times_from_the_transcript(self):
        _, (root, gen1, run_cmd, read, gen2) = build(first_turn(), hint=T0 + 60)
        self.assertEqual(start_ms(root), int(T0) * 1000)
        self.assertEqual(start_ms(gen1), start_ms(root) + 1)  # tied with the turn, so pushed 1 ms later
        self.assertEqual(run_cmd["startTimeUnixNano"], hook.ns(T0 + 1))  # from the Created At line
        self.assertEqual(run_cmd["endTimeUnixNano"], hook.ns(T0 + 2))  # from the Completed At line
        self.assertEqual(root["endTimeUnixNano"], hook.ns(T0 + 60))  # the turn-end hint

    def test_precise_database_times_win(self):
        times = {1: {"created": T0 + 0.2, "finished": T0 + 0.5},
                 2: {"started": T0 + 0.6002, "completed": T0 + 0.9},
                 3: {"started": T0 + 0.6007, "completed": T0 + 1.25}}
        _, spans = build(first_turn(), hint=T0 + 60, times=times)
        root, gen1, run_cmd, read, gen2 = spans
        self.assertEqual((gen1["startTimeUnixNano"], gen1["endTimeUnixNano"]), (hook.ns(T0 + 0.2), hook.ns(T0 + 0.5)))
        self.assertEqual((run_cmd["startTimeUnixNano"], run_cmd["endTimeUnixNano"]),
                         (hook.ns(T0 + 0.6002), hook.ns(T0 + 0.9)))
        # read_file starts in the same millisecond as run_command, so it is pushed 1 ms later.
        self.assertEqual(start_ms(read), start_ms(run_cmd) + 1)
        self.assertEqual(read["endTimeUnixNano"], hook.ns(T0 + 1.25))
        # With precise times the turn ends at the last step, not at the hint.
        self.assertEqual(root["endTimeUnixNano"], hook.ns(T0 + 3))
        self.assertIncreasing(spans)

    def test_ids_are_deterministic(self):
        self.assertEqual(build(first_turn(), hint=T0 + 60), build(first_turn(), hint=T0 + 60))
        self.assertNotEqual(build(first_turn())[0], build(second_turn())[0])
        other_conv = dict(PAYLOAD, conversationId="conv-2", rootConversationId="conv-2")
        self.assertNotEqual(build(first_turn())[0], build(first_turn(), payload=other_conv)[0])

    def test_subagent_turn_joins_the_root_session(self):
        _, spans = build(second_turn(), payload={"conversationId": "sub-1", "rootConversationId": "conv-1"})
        a = attrs(spans[0])
        self.assertEqual(spans[0]["name"], "Antigravity Subagent Turn")
        self.assertEqual(a["session.id"], "conv-1")
        self.assertEqual(a["langfuse.trace.metadata.agy.conversation_id"], "sub-1")

    def test_continuation_turn(self):
        # Steps 2-4 of a turn whose first two steps were uploaded earlier.
        _, spans = build(first_turn()[2:], hint=T0 + 60)
        self.assertEqual([s["name"] for s in spans], ["Antigravity Turn", "m1"])
        a = attrs(spans[0])
        self.assertIs(a["langfuse.trace.metadata.agy.continuation"], True)
        self.assertEqual(a["langfuse.trace.input"], "")
        self.assertEqual(a["langfuse.trace.output"], "There is one file.")
        # The earlier tool results are the model call's new context.
        ctx = json.loads(attrs(spans[1])["langfuse.observation.input"])
        self.assertEqual([(m["role"], m["name"]) for m in ctx], [("tool", "generic"), ("tool", "generic")])


class ErrorAndCancelTest(Sandboxed):

    def test_failed_model_call(self):
        turn = [step(0, "USER_INPUT", 0, content="go"), step(1, "PLANNER_RESPONSE", 1, status="ERROR", model="m1")]
        _, (root, gen) = build(turn, hint=T0 + 5)
        self.assertEqual(attrs(gen)["langfuse.observation.level"], "ERROR")
        self.assertEqual(gen["status"], {"code": 2, "message": "step error"})
        self.assertEqual(attrs(root)["langfuse.observation.level"], "ERROR")
        self.assertEqual(root["status"]["code"], 2)

    def test_canceled_model_call(self):
        turn = [step(0, "USER_INPUT", 0, content="go"), step(1, "PLANNER_RESPONSE", 1, status="CANCELED", model="m1")]
        _, (root, gen) = build(turn, hint=T0 + 5)
        self.assertEqual(attrs(gen)["langfuse.observation.level"], "WARNING")
        self.assertEqual(attrs(gen)["langfuse.observation.status_message"], "step canceled")
        self.assertNotIn("status", gen)  # only errors set the OTLP status
        self.assertEqual(attrs(root)["langfuse.observation.level"], "WARNING")

    def test_failed_canceled_and_missing_tool_results(self):
        turn = [
            step(0, "USER_INPUT", 0, content="go"),
            step(1, "PLANNER_RESPONSE", 1, model="m1",
                 tool_calls=[{"name": "a", "args": {}}, {"name": "b", "args": {}}, {"name": "c", "args": {}}]),
            tool_result(2, 2, 3, "boom", status="ERROR"),
            tool_result(3, 3, 3, "", status="CANCELED"),
            step(4, "PLANNER_RESPONSE", 5, model="m1", content="gave up"),
        ]
        _, spans = build(turn, hint=T0 + 10)
        tools = {s["name"]: s for s in spans if attrs(s)["langfuse.observation.type"] == "tool"}
        a, b, c = (attrs(tools[n]) for n in "abc")
        self.assertEqual((a["langfuse.observation.level"], a["langfuse.observation.status_message"]), ("ERROR", "tool error"))
        self.assertEqual(tools["a"]["status"]["code"], 2)
        self.assertEqual((b["langfuse.observation.level"], b["langfuse.observation.status_message"]), ("WARNING", "tool canceled"))
        self.assertEqual((c["langfuse.observation.level"], c["langfuse.observation.status_message"]),
                         ("WARNING", "no result recorded"))
        # Tool failures alone do not mark the turn.
        self.assertNotIn("langfuse.observation.level", attrs(spans[0]))

    def test_termination_reason_marks_the_turn(self):
        for reason, level in (("USER_CANCELED", "WARNING"), ("ERROR", "ERROR")):
            with self.subTest(reason=reason):
                _, spans = build(second_turn(), payload=dict(PAYLOAD, terminationReason=reason))
                a = attrs(spans[0])
                self.assertEqual(a["langfuse.observation.level"], level)
                self.assertEqual(a["langfuse.observation.status_message"], reason)
                self.assertEqual(a["langfuse.trace.metadata.agy.termination_reason"], reason)


class ConfigTest(Sandboxed):

    def test_defaults(self):
        self.write_config({"public_key": "pk", "secret_key": "sk", "tags": ["a"]})
        cfg = hook.load_config()
        self.assertEqual((cfg["base_url"], cfg["max_chars"], cfg["tags"], cfg["extra_metadata"]),
                         ("http://localhost:3100", 100000, ["a"], {}))

    def test_tracing_off(self):
        self.assertIsNone(hook.load_config())  # no config file
        self.write_config({"public_key": "pk"})
        self.assertIsNone(hook.load_config())  # no secret key
        self.write_config({"public_key": "pk", "secret_key": "sk", "enabled": False})
        self.assertEqual(hook.load_config(), {"enabled": False})
        self.write_config({"public_key": "pk", "secret_key": "sk"})
        os.environ["LANGFUSE_AGY_ENABLED"] = "0"
        self.assertEqual(hook.load_config(), {"enabled": False})

    def test_env_overrides(self):
        self.write_config({"public_key": "pk", "secret_key": "sk", "tags": ["a"]})
        os.environ["LANGFUSE_AGY_TAGS"] = "x, y,,z"
        os.environ["LANGFUSE_AGY_METADATA"] = '{"initiator": "codex"}'
        cfg = hook.load_config()
        self.assertEqual((cfg["tags"], cfg["extra_metadata"]), (["x", "y", "z"], {"initiator": "codex"}))
        os.environ["LANGFUSE_AGY_TAGS"] = ""
        self.assertEqual(hook.load_config()["tags"], [])  # set but empty clears the tags
        for bad in ("not json", "[1, 2]"):
            os.environ["LANGFUSE_AGY_METADATA"] = bad
            self.assertEqual(hook.load_config()["extra_metadata"], {})


class SendOnceTest(Sandboxed):
    """run() end to end, with the upload faked."""

    CONV = "conv-run"

    def setUp(self):
        super().setUp()
        self.write_config({"public_key": "pk", "secret_key": "sk"})
        self.path = self.write_transcript(self.CONV, first_turn() + second_turn())
        self.posted = []
        self.statuses = []  # HTTP statuses to answer, in order; 200 once empty
        for name, fake in (("post_spans", self.fake_post), ("wait_until_stable", lambda path: None)):
            patcher = mock.patch.object(hook, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_post(self, cfg, spans):
        self.posted.append(spans)
        return (self.statuses.pop(0) if self.statuses else 200), "ok"

    def run_hook(self):
        """Run the hook as agy's Stop would; return the traces it uploaded."""
        before = len(self.posted)
        hook.run({"conversationId": self.CONV, "transcriptPath": self.path}, time.time())
        return self.posted[before:]

    def append(self, *steps):
        with open(self.path, "a") as f:
            f.writelines(json.dumps(s) + "\n" for s in steps)

    def last_step(self):
        try:
            with open(os.path.join(hook.STATE_DIR, self.CONV + ".json")) as f:
                return json.load(f).get("last_step")
        except OSError:
            return None

    def test_each_turn_is_uploaded_once(self):
        traces = self.run_hook()
        self.assertEqual([attrs(t[0])["langfuse.trace.input"] for t in traces], ["list the files", "thanks"])
        self.assertEqual(self.last_step(), 6)
        self.assertEqual(self.run_hook(), [])

    def test_steps_added_after_an_upload_go_out_as_a_continuation(self):
        first_ids = {t[0]["traceId"] for t in self.run_hook()}
        self.append(step(7, "PLANNER_RESPONSE", 62, model="m1", content="Anything else?"))
        (trace,) = self.run_hook()
        self.assertNotIn(trace[0]["traceId"], first_ids)
        self.assertIs(attrs(trace[0])["langfuse.trace.metadata.agy.continuation"], True)
        self.assertEqual(attrs(trace[0])["langfuse.trace.output"], "Anything else?")
        self.assertEqual(self.last_step(), 7)

    def test_unfinished_steps_wait_until_done(self):
        self.append(step(7, "USER_INPUT", 120, content="more"), step(8, "PLANNER_RESPONSE", 121, status="RUNNING"))
        self.run_hook()
        self.assertEqual(self.last_step(), 7)
        self.append(step(8, "PLANNER_RESPONSE", 121, model="m1", content="here"))  # agy rewrites the step
        (trace,) = self.run_hook()
        self.assertEqual([s["name"] for s in trace], ["Antigravity Turn", "m1"])
        self.assertEqual(self.last_step(), 8)

    def test_failed_upload_is_retried_on_the_next_stop(self):
        self.statuses = [500]
        self.assertEqual(len(self.run_hook()), 1)  # stops after the first failure
        self.assertIsNone(self.last_step())
        self.assertEqual(len(self.run_hook()), 2)
        self.assertEqual(self.last_step(), 6)

    def test_turns_before_a_failed_upload_are_kept(self):
        self.statuses = [200, 500]
        self.run_hook()
        self.assertEqual(self.last_step(), 4)
        (trace,) = self.run_hook()
        self.assertEqual(attrs(trace[0])["langfuse.trace.input"], "thanks")

    def test_opt_out_survives_resume_without_storing_content(self):
        with mock.patch.dict(os.environ, LANGFUSE_AGY_ENABLED="0"):
            self.assertEqual(self.run_hook(), [])
        with open(os.path.join(hook.STATE_DIR, self.CONV + ".json")) as f:
            self.assertEqual(json.load(f), {"seen_step": 6, "skipped": [[0, 6]], "skip_continuation": True})
        self.append(step(7, "USER_INPUT", 70, content="resume"), step(8, "PLANNER_RESPONSE", 71, content="ok"))
        (trace,) = self.run_hook()
        self.assertEqual(attrs(trace[0])["langfuse.trace.input"], "resume")
        self.assertNotIn("list the files", json.dumps(trace))
        self.assertNotIn("a.txt", json.dumps(trace))
        self.assertEqual(self.run_hook(), [])

    def test_config_opt_out_includes_unfinished_and_late_steps(self):
        self.run_hook()
        self.write_config({"enabled": False})
        self.append(step(7, "USER_INPUT", 70, content="private"), step(8, "PLANNER_RESPONSE", 71, status="RUNNING"))
        self.assertEqual(self.run_hook(), [])
        self.write_config({"public_key": "pk", "secret_key": "sk"})
        self.append(step(8, "PLANNER_RESPONSE", 71, content="private reply"), tool_result(9, 72, 73, "private file"),
                    step(10, "USER_INPUT", 80, content="resume"))
        (trace,) = self.run_hook()
        self.assertEqual(attrs(trace[0])["langfuse.trace.input"], "resume")
        self.assertNotIn("private", json.dumps(trace))

    def test_opt_out_keeps_failed_enabled_uploads_retryable(self):
        self.statuses = [500]
        self.run_hook()
        self.append(step(7, "USER_INPUT", 70, content="private"))
        with mock.patch.dict(os.environ, LANGFUSE_AGY_ENABLED="0"):
            self.assertEqual(self.run_hook(), [])
            self.append(step(8, "PLANNER_RESPONSE", 71, content="private reply"))
            self.assertEqual(self.run_hook(), [])
        self.append(step(9, "USER_INPUT", 72, content="resume"))
        self.assertEqual([attrs(t[0])["langfuse.trace.input"] for t in self.run_hook()],
                         ["list the files", "thanks", "resume"])
        self.assertEqual(self.run_hook(), [])

    def test_waiting_uploader_leaves_new_turn_for_its_own_stop(self):
        self.write_transcript(self.CONV, first_turn())
        with mock.patch.object(hook, "wait_until_stable", lambda path: self.append(*second_turn())):
            (trace,) = self.run_hook()
        self.assertEqual(attrs(trace[0])["langfuse.trace.input"], "list the files")
        with mock.patch.dict(os.environ, LANGFUSE_AGY_ENABLED="0"):
            self.assertEqual(self.run_hook(), [])
        self.assertEqual(self.run_hook(), [])

    def test_opt_out_during_post_is_preserved(self):
        self.write_transcript(self.CONV, first_turn())
        flock = hook.fcntl.flock

        def nonblocking_lock(fd, op):
            return flock(fd, op | hook.fcntl.LOCK_NB)

        def overlapping_post(cfg, spans):
            self.append(*second_turn())
            with mock.patch.dict(os.environ, LANGFUSE_AGY_ENABLED="0"):
                self.assertEqual(self.run_hook(), [])
            return self.fake_post(cfg, spans)

        with mock.patch.object(hook, "post_spans", overlapping_post), mock.patch.object(hook.fcntl, "flock", nonblocking_lock):
            self.assertEqual(len(self.run_hook()), 1)
        self.append(step(7, "USER_INPUT", 70, content="resume"))
        (trace,) = self.run_hook()
        self.assertEqual(attrs(trace[0])["langfuse.trace.input"], "resume")

    def test_missing_keys_are_not_an_opt_out(self):
        self.write_config({})
        self.assertEqual(self.run_hook(), [])
        self.assertFalse(os.path.exists(hook.STATE_DIR))
        self.write_config({"public_key": "pk", "secret_key": "sk"})
        self.assertEqual(len(self.run_hook()), 2)

    def test_missing_transcript_on_opt_out_skips_first_readable_batch(self):
        with mock.patch.dict(os.environ, LANGFUSE_AGY_ENABLED="0"), mock.patch.object(hook, "transcript_path", return_value=None):
            self.assertEqual(self.run_hook(), [])
        self.assertEqual(self.run_hook(), [])
        self.append(step(7, "USER_INPUT", 70, content="resume"))
        (trace,) = self.run_hook()
        self.assertEqual(attrs(trace[0])["langfuse.trace.input"], "resume")


if __name__ == "__main__":
    unittest.main()
