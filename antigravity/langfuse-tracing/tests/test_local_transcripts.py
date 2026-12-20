#!/usr/bin/env python3
"""Smoke test on this machine's agy conversations, if there are any.

Builds the spans of every conversation under ~/.gemini/antigravity-cli/brain,
without uploading anything, and checks each trace: the root span comes first,
start times strictly increase at Langfuse's millisecond resolution (ties let
Langfuse show spans in reverse), and no span ends before it starts.

Skipped when there are no local conversations, as on a clean machine or in CI.
"""

import glob
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("langfuse_agy", os.path.join(HERE, "..", "hooks", "langfuse_agy.py"))
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
hook.DEBUG = False  # never write to the hook log from a test

CFG = {"public_key": "pk", "secret_key": "sk", "max_chars": 2000, "tags": [], "extra_metadata": {}}


class LocalTranscriptsTest(unittest.TestCase):

    def test_span_order_in_every_local_trace(self):
        paths = sorted(glob.glob(os.path.join(hook.BRAIN_DIR, "*", ".system_generated", "logs", "transcript_full.jsonl")))
        if not paths:
            self.skipTest("no agy conversations under %s" % hook.BRAIN_DIR)
        failures, n_traces = [], 0
        for path in paths:
            conv = path.split(os.sep)[-4]
            payload = {"conversationId": conv, "rootConversationId": conv, "transcriptPath": path}
            times = hook.load_step_times(payload, path)
            turns = hook.split_turns(hook.read_steps(path))
            for n, turn in enumerate(turns):
                hint = hook.parse_ts(turns[n + 1][0].get("created_at")) if n + 1 < len(turns) else os.stat(path).st_mtime
                trace_id, spans = hook.build_turn_spans(turn, payload, CFG, hint, times)
                n_traces += 1
                where = "%s trace %s" % (conv[:8], trace_id[:8])
                if not spans[0]["name"].startswith("Antigravity") or "parentSpanId" in spans[0]:
                    failures.append("%s: root span is not first" % where)
                for a, b in zip(spans, spans[1:]):
                    a_ms, b_ms = int(a["startTimeUnixNano"]) // 10**6, int(b["startTimeUnixNano"]) // 10**6
                    if a_ms >= b_ms:
                        failures.append("%s: '%s' (%d) does not start before '%s' (%d)" % (where, a["name"], a_ms, b["name"], b_ms))
                for s in spans:
                    if int(s["endTimeUnixNano"]) < int(s["startTimeUnixNano"]):
                        failures.append("%s: '%s' ends before it starts" % (where, s["name"]))
        print("\n%d local conversations, %d traces checked" % (len(paths), n_traces))
        self.assertEqual(failures[:15], [], "%d problem(s)" % len(failures))


if __name__ == "__main__":
    unittest.main()
