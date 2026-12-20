#!/usr/bin/env python3
"""Tests for install.py. They use temp directories and a fake Langfuse server.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

import base64
import copy
import importlib.util
import io
import json
import os
import plistlib
import shutil
import stat
import tempfile
import threading
import unittest
import urllib.error
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("install", os.path.join(ROOT, "install.py"))
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)

SETTINGS = {"url": "http://localhost:3100", "public_key": "pk-lf-new", "secret_key": "sk-lf-new-secret",
            "user_id": "me", "environment": "local-development"}


class Sandboxed(unittest.TestCase):
    """Points every home-derived path in the installer at a temp dir."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="install-test-")
        self.addCleanup(shutil.rmtree, self.home, True)
        claude_dir = os.path.join(self.home, ".claude")
        codex_dir = os.path.join(self.home, ".codex")
        gemini_dir = os.path.join(self.home, ".gemini")
        agents = copy.deepcopy(install.AGENTS)
        agents["claude"]["rules"] = os.path.join(claude_dir, "CLAUDE.md")
        agents["codex"]["rules"] = os.path.join(codex_dir, "AGENTS.md")
        agents["agy"]["rules"] = os.path.join(gemini_dir, "config", "AGENTS.md")
        paths = {
            "HOME": self.home,
            "CLAUDE_DIR": claude_dir,
            "CODEX_DIR": codex_dir,
            "GEMINI_DIR": gemini_dir,
            "CODEX_CONFIG": os.path.join(codex_dir, "langfuse.json"),
            "AGY_CONFIG": os.path.join(gemini_dir, "langfuse.json"),
            "AGY_INSTALLED_DIR": os.path.join(gemini_dir, "config", "plugins", install.AGY_PLUGIN),
            "TUNNEL_KEY": os.path.join(self.home, ".ssh", "vps_tunnel"),
            "TUNNEL_LOG": os.path.join(self.home, "Library", "Logs", "vps-tunnel.log"),
            "LAUNCH_AGENTS": os.path.join(self.home, "Library", "LaunchAgents"),
            "NOTIFY_SCRIPT": os.path.join(self.home, "bin", "vps-tunnel-notify.sh"),
            "AGENTS": agents,
            "COLOR": False,
        }
        for name, value in paths.items():
            patcher = mock.patch.object(install, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        install.FAILURES.clear()

    def path(self, *parts):
        return os.path.join(self.home, *parts)

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def quiet(self, fn, *args, **kwargs):
        out = io.StringIO()
        with redirect_stdout(out):
            result = fn(*args, **kwargs)
        return result, out.getvalue()


class CodexConfigTest(unittest.TestCase):

    CONFIG = "\n".join([
        'model = "x"',
        '[marketplaces.codex-observability-plugin]',
        'source = "langfuse/codex-observability-plugin"',
        '[plugins."tracing@codex-observability-plugin"]',
        'enabled = true  # on',
        '[plugins."other@x"]',
        'enabled = false',
        '[hooks.state."tracing@codex-observability-plugin:hooks/hooks.json:stop:0:0"]',
        'trusted_hash = "sha256:abc"',
        '[[profiles]]',
        'name = "p"',
        'enabled = true',
    ])

    def test_tables_and_values(self):
        tables = install.toml_tables(self.CONFIG)
        self.assertIn("marketplaces.codex-observability-plugin", tables)
        self.assertIn("[[profiles]]", tables)
        self.assertTrue(install.toml_is_true(tables, 'plugins."tracing@codex-observability-plugin"', "enabled"))
        self.assertFalse(install.toml_is_true(tables, 'plugins."other@x"', "enabled"))
        self.assertFalse(install.toml_is_true(tables, "features", "hooks"))

    def test_array_table_does_not_bleed_into_preceding_table(self):
        cfg = '\n'.join([
            '[plugins."tracing@codex-observability-plugin"]',
            'enabled = false',
            '[[profiles]]',
            'enabled = true',
        ])
        tables = install.toml_tables(cfg)
        self.assertFalse(install.toml_is_true(tables, 'plugins."tracing@codex-observability-plugin"', "enabled"))
        parsed = install.parse_toml(cfg)
        self.assertIs(parsed["plugins"]["tracing@codex-observability-plugin"]["enabled"], False)

    def test_parse_toml_alternate_quoting_and_dotted_keys(self):
        cfg = "\n".join([
            'features.hooks = true',
            "[plugins.'tracing@codex-observability-plugin']",
            "enabled = true",
        ])
        parsed = install.parse_toml(cfg)
        self.assertIs(parsed["plugins"]["tracing@codex-observability-plugin"]["enabled"], True)
        self.assertIs(parsed["features"]["hooks"], True)

    def test_hook_trust_rejects_disabled_or_empty(self):
        self.assertTrue(install.codex_hook_trusted(install.toml_tables(self.CONFIG)))
        self.assertTrue(install.codex_hook_trusted(install.parse_toml(self.CONFIG)))
        untrusted = self.CONFIG.replace('trusted_hash = "sha256:abc"', "enabled = true")
        self.assertFalse(install.codex_hook_trusted(install.toml_tables(untrusted)))
        self.assertFalse(install.codex_hook_trusted(install.parse_toml(untrusted)))
        disabled = self.CONFIG.replace('trusted_hash = "sha256:abc"', 'trusted_hash = "sha256:abc"\nenabled = false')
        self.assertFalse(install.codex_hook_trusted(install.toml_tables(disabled)))
        self.assertFalse(install.codex_hook_trusted(install.parse_toml(disabled)))


class RuleTest(Sandboxed):

    def test_claude_rule_tags_codex_and_agy_runs(self):
        self.write(install.CODEX_CONFIG, json.dumps({"tags": ["coding-activity", "agent:codex", "team:x"]}))
        rule = install.render_rule("claude", ["codex", "agy"])
        self.assertTrue(rule.startswith(install.RULE_START) and rule.endswith(install.RULE_END + "\n"))
        self.assertIn("LANGFUSE_CODEX_TAGS='coding-activity,agent:codex,team:x,initiator:claude' \\", rule)
        self.assertIn("LANGFUSE_AGY_TAGS='coding-activity,agent:antigravity,initiator:claude' \\", rule)
        self.assertIn('\\"claude_session\\":\\"$CLAUDE_CODE_SESSION_ID\\"', rule)
        self.assertIn("--ephemeral", rule)

    def test_string_tags_and_quotes_are_normalized_and_escaped(self):
        self.write(install.CODEX_CONFIG, json.dumps({"tags": "coding-activity, team:O'Reilly, bad\nline, ```fence"}))
        tags = install.child_tags("codex")
        self.assertEqual(tags, ["coding-activity", "team:O'Reilly"])
        rule = install.render_rule("claude", ["codex"])
        self.assertIn("LANGFUSE_CODEX_TAGS='coding-activity,team:O'\"'\"'Reilly,initiator:claude' \\", rule)
        self.assertEqual(rule.count("```"), 2)

    def test_codex_rule_tags_claude_runs(self):
        rule = install.render_rule("codex", ["claude"])
        self.assertIn("CC_LANGFUSE_TRACE_TAGS='coding-activity,agent:claude,initiator:codex' \\", rule)
        self.assertNotIn("--ephemeral", rule)
        self.assertEqual(rule.count("```"), 2)

    def test_upsert_appends_once_and_replaces(self):
        rule = install.render_rule("codex", ["agy"])
        text = install.upsert_rule("# Mine\n\nkeep this\n", rule)
        self.assertEqual(text, "# Mine\n\nkeep this\n\n" + rule)
        self.assertEqual(install.upsert_rule(text, rule), text)
        newer = install.render_rule("codex", ["agy", "claude"])
        replaced = install.upsert_rule(text + "after\n", newer)
        self.assertEqual(replaced, "# Mine\n\nkeep this\n\n" + newer + "after\n")
        self.assertEqual(install.upsert_rule("", rule), rule)

    def test_upsert_rejects_malformed_markers(self):
        rule = install.render_rule("codex", ["agy"])
        with self.assertRaises(ValueError):
            install.upsert_rule(install.RULE_START + "\nno end\n", rule)
        with self.assertRaises(ValueError):
            install.upsert_rule(install.RULE_END + "\n" + install.RULE_START + "\n", rule)
        with self.assertRaises(ValueError):
            install.upsert_rule(rule + "\n" + rule, rule)

    def test_own_rule_is_found_outside_the_markers_only(self):
        rule = install.render_rule("claude", ["codex"])
        self.assertFalse(install.has_own_rule("notes\n\n" + rule))
        self.assertTrue(install.has_own_rule("Use LANGFUSE_AGY_TAGS when...\n" + rule))


class TunnelTest(Sandboxed):

    def test_plist_has_host_home_ports_and_end_of_options(self):
        text = install.render_plist(install.TUNNEL_JOB, "me@vps&co", 3200, 3100)
        plist = plistlib.loads(text.encode())
        args = plist["ProgramArguments"]
        self.assertEqual(args[-2:], ["--", "me@vps&co"])
        forwards = [args[i + 1] for i, a in enumerate(args) if a == "-L"]
        self.assertEqual(forwards, ["127.0.0.1:3200:127.0.0.1:3100", "127.0.0.1:9090:127.0.0.1:9090"])
        self.assertEqual(plist["StandardErrorPath"], os.path.join(self.home, "Library", "Logs", "vps-tunnel.log"))
        notify = plistlib.loads(install.render_plist(install.NOTIFY_JOB, "vps", 3100, 3100).encode())
        self.assertEqual(notify["ProgramArguments"], [os.path.join(self.home, "bin", "vps-tunnel-notify.sh")])

    def test_plist_omits_minio_forward_when_disabled(self):
        text = install.render_plist(install.TUNNEL_JOB, "my-vps", 9090, 3100, forward_minio=False)
        plist = plistlib.loads(text.encode())
        args = plist["ProgramArguments"]
        forwards = [args[i + 1] for i, a in enumerate(args) if a == "-L"]
        self.assertEqual(forwards, ["127.0.0.1:9090:127.0.0.1:3100"])

    def test_key_line_allows_forwarding_only(self):
        self.write(install.TUNNEL_KEY + ".pub", "ssh-ed25519 AAAAbody someone@laptop\n")
        line, body = install.tunnel_key_line(3100)
        self.assertEqual(body, "AAAAbody")
        self.assertEqual(line, 'restrict,command="/bin/false",port-forwarding,permitopen="127.0.0.1:3100",'
                               'permitopen="127.0.0.1:9090" ssh-ed25519 AAAAbody langfuse-tunnel')
        line_no_minio, _ = install.tunnel_key_line(9090)
        self.assertEqual(line_no_minio,
                         'restrict,command="/bin/false",port-forwarding,permitopen="127.0.0.1:9090" '
                         'ssh-ed25519 AAAAbody langfuse-tunnel')

    def test_key_line_rejects_malformed_pubkey(self):
        self.write(install.TUNNEL_KEY + ".pub", "ssh-ed25519 AAAA'evil someone\n")
        with self.assertRaises(ValueError):
            install.tunnel_key_line(3100)

    def test_valid_ssh_host(self):
        self.assertTrue(install.valid_ssh_host("my-vps"))
        self.assertTrue(install.valid_ssh_host("user@192.0.2.1"))
        self.assertFalse(install.valid_ssh_host("-oProxyCommand=id"))
        self.assertFalse(install.valid_ssh_host("host name"))
        self.assertFalse(install.valid_ssh_host("host\nline"))

    def test_ssh_hosts_skips_patterns_and_hostname_lines(self):
        self.write(self.path(".ssh", "config"), "Host my-vps backup\n  HostName 192.0.2.1\nHost *\nhost other\nHost !x *.lan\n")
        self.assertEqual(install.ssh_hosts(), ["my-vps", "backup", "other"])

    def test_declined_tunnel_plist_does_not_reload_job(self):
        self.write(install.TUNNEL_KEY + ".pub", "ssh-ed25519 AAAAbody someone@laptop\n")
        plist_path = os.path.join(install.LAUNCH_AGENTS, install.TUNNEL_JOB + ".plist")
        self.write(plist_path, "old plist\n")
        with mock.patch.object(install, "ask", return_value="my-vps"), \
             mock.patch.object(install, "ask_port", return_value=3100), \
             mock.patch.object(install, "_local_port_in_use", return_value=False), \
             mock.patch.object(install, "confirm", side_effect=[False, False]), \
             mock.patch.object(install, "read_line", return_value=""), \
             mock.patch.object(install, "load_job") as m_load, \
             mock.patch.object(install.subprocess, "run", return_value=mock.Mock(returncode=0)):
            ok, _ = self.quiet(install.setup_tunnel, "http://localhost:3100", 3100)
        self.assertFalse(ok)
        m_load.assert_not_called()


class FilesTest(Sandboxed):

    def test_new_file_gets_the_mode(self):
        path = self.path("a", "secret.json")
        ok, _ = self.quiet(install.write_file, path, "x\n", mode=0o600)
        self.assertTrue(ok)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_unchanged_file_still_fixes_mode(self):
        path = self.path("bin", "notify.sh")
        self.write(path, "#!/bin/sh\n")
        os.chmod(path, 0o644)
        ok, _ = self.quiet(install.write_file, path, "#!/bin/sh\n", mode=0o755)
        self.assertTrue(ok)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o755)

    def test_change_is_shown_backed_up_and_secrets_hidden(self):
        path = self.path("cfg.json")
        self.write(path, '{"secret_key": "sk-old"}\n')
        os.chmod(path, 0o644)
        with mock.patch.object(install, "confirm", return_value=True):
            ok, out = self.quiet(install.write_file, path, '{"secret_key": "sk-new"}\n',
                                 mode=0o600, hide=("sk-new", "sk-old"), redact_keys=("secret_key",))
        self.assertTrue(ok)
        self.assertNotIn("sk-old", out)
        self.assertNotIn("sk-new", out)
        with open(path + ".bak") as f:
            self.assertEqual(f.read(), '{"secret_key": "sk-old"}\n')
        self.assertEqual(stat.S_IMODE(os.stat(path + ".bak").st_mode), 0o600)

    def test_preexisting_tmp_is_not_deleted_and_bak_symlink_is_refused(self):
        path = self.path("cfg.json")
        self.write(path, "old\n")
        sibling_tmp = path + ".tmp"
        self.write(sibling_tmp, "keep me\n")
        with mock.patch.object(install, "confirm", return_value=True):
            ok, _ = self.quiet(install.write_file, path, "new\n")
        self.assertTrue(ok)
        with open(sibling_tmp) as f:
            self.assertEqual(f.read(), "keep me\n")

        # Symlink .bak must be refused without overwriting its target.
        victim = self.path("victim.txt")
        self.write(victim, "precious\n")
        os.unlink(path + ".bak")
        os.symlink(victim, path + ".bak")
        with mock.patch.object(install, "confirm", return_value=True):
            ok2, _ = self.quiet(install.write_file, path, "newer\n")
        self.assertFalse(ok2)
        with open(victim) as f:
            self.assertEqual(f.read(), "precious\n")

    def test_malformed_json_stops_without_leaking_secret(self):
        self.write(install.CODEX_CONFIG, '{\n  "secret_key": "sk-super-secret",\n}\n')
        ok, out = self.quiet(install.write_langfuse_json, install.CODEX_CONFIG, SETTINGS, {"tags": ["t"]})
        self.assertFalse(ok)
        self.assertNotIn("sk-super-secret", out)
        self.assertIn("not valid JSON", out)

    def test_declined_change_leaves_the_file(self):
        path = self.path("rules.md")
        self.write(path, "old\n")
        with mock.patch.object(install, "confirm", return_value=False):
            ok, _ = self.quiet(install.write_file, path, "new\n")
        self.assertFalse(ok)
        with open(path) as f:
            self.assertEqual(f.read(), "old\n")
        self.assertFalse(os.path.exists(path + ".bak"))

    def test_langfuse_json_merge_keeps_other_keys_and_secures_backup(self):
        self.write(install.AGY_CONFIG, json.dumps({"debug": True, "tags": ["mine"], "public_key": "pk-old", "secret_key": "sk-old"}))
        os.chmod(install.AGY_CONFIG, 0o644)
        with mock.patch.object(install, "confirm", return_value=True):
            self.quiet(install.write_langfuse_json, install.AGY_CONFIG, SETTINGS, {"tags": ["default"], "max_chars": 100000})
        cfg = install.read_json(install.AGY_CONFIG)
        self.assertEqual(cfg, {"debug": True, "tags": ["mine"], "public_key": "pk-lf-new", "enabled": True,
                               "secret_key": "sk-lf-new-secret", "base_url": "http://localhost:3100",
                               "environment": "local-development", "user_id": "me", "max_chars": 100000})
        self.assertEqual(stat.S_IMODE(os.stat(install.AGY_CONFIG).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(install.AGY_CONFIG + ".bak").st_mode), 0o600)
        # Same values again: nothing to write.
        os.remove(install.AGY_CONFIG + ".bak")
        _, out = self.quiet(install.write_langfuse_json, install.AGY_CONFIG, SETTINGS, {"tags": ["default"]})
        self.assertIn("already up to date", out)
        self.assertFalse(os.path.exists(install.AGY_CONFIG + ".bak"))

    def test_existing_settings_prefer_codex_keys_and_never_mix_url_across_files(self):
        self.write(install.CODEX_CONFIG, json.dumps({"public_key": "pk-c", "secret_key": "sk-c", "base_url": "http://h:1/"}))
        self.write(install.AGY_CONFIG, json.dumps({"public_key": "pk-a", "secret_key": "sk-a", "user_id": "u"}))
        found = install.existing_settings()
        self.assertEqual(found, {"public_key": "pk-c", "secret_key": "sk-c", "source": "~/.codex/langfuse.json",
                                 "url": "http://h:1", "key_url": "http://h:1", "user_id": "u"})

    def test_existing_settings_skips_disabled_codex_url_when_using_agy_keys(self):
        self.write(install.CODEX_CONFIG, json.dumps({"enabled": False, "base_url": "https://other.example"}))
        self.write(install.AGY_CONFIG, json.dumps({"public_key": "pk-a", "secret_key": "sk-a", "base_url": "http://localhost:3100"}))
        found = install.existing_settings()
        self.assertEqual(found["url"], "http://localhost:3100")
        self.assertEqual(found["key_url"], "http://localhost:3100")
        self.assertEqual(found["public_key"], "pk-a")

    def test_version_order(self):
        self.assertGreater(install.version_key("0.10.0"), install.version_key("0.9.1"))
        self.assertGreater(install.version_key("0.2.0"), install.version_key(None))


class UrlAndAgentWorkflowTest(Sandboxed):

    def test_normalize_url(self):
        url, _, err = install.normalize_url("https://lf.example/sub/")
        self.assertIsNone(err)
        self.assertEqual(url, "https://lf.example/sub")
        for bad_url in ("", "ftp://x", "http://localhost:abc", "http://[::1", "http://u:p@localhost:3100",
                        "https://lf.example?a=1", "https://lf.example#frag", 123):
            norm, _, err = install.normalize_url(bad_url)
            self.assertIsNone(norm, "expected rejection for %r" % (bad_url,))
            self.assertIsNotNone(err)

    def test_no_redirect_handler_refuses_redirects(self):
        handler = install._NoRedirect()
        req = install.urllib.request.Request("https://lf.example/api/public/projects")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/")
        self.assertEqual(cm.exception.code, 302)

    def test_api_shape_validation(self):
        with mock.patch.object(install, "request_json", return_value=["not-a-dict"]):
            self.assertIsNone(install.langfuse_version("http://localhost:3100"))
        with mock.patch.object(install, "request_json", return_value={}):
            with self.assertRaises(ValueError):
                install.project_name("http://localhost:3100", "pk", "sk")
        with mock.patch.object(install, "request_json", return_value={"partialSuccess": {"rejectedSpans": 1}}):
            with self.assertRaises(ValueError):
                install.send_test_trace(SETTINGS)

    def test_setup_agy_fails_when_manifest_missing(self):
        with mock.patch.object(install, "AGY_PLUGIN_DIR", self.path("missing-plugin")), \
             mock.patch.object(install, "json_output", return_value=[]):
            ok, out = self.quiet(install.setup_agy, SETTINGS)
        self.assertFalse(ok)
        self.assertIn("unusable", out)
        self.assertFalse(os.path.exists(install.AGY_CONFIG))

    def test_setup_codex_does_not_activate_on_declined_config(self):
        self.write(install.CODEX_CONFIG, json.dumps({"public_key": "pk-old", "secret_key": "sk-old", "base_url": "http://old:3100"}))
        with mock.patch.dict(os.environ, {"LANGFUSE_CODEX_BASE_URL": SETTINGS["url"]}), \
             mock.patch.object(install, "output", return_value=""), \
             mock.patch.object(install, "confirm", return_value=False) as confirm, \
             mock.patch.object(install, "run") as m_run:
            ok, _ = self.quiet(install.setup_codex, SETTINGS)
        self.assertFalse(ok)
        confirm.assert_called_once()
        m_run.assert_not_called()

    def test_codex_setup_requires_matching_endpoint_before_changes(self):
        settings = dict(SETTINGS, url="https://lf.example/team")
        for pin in (None, "", "https://lf.example", "https://lf.example/other",
                    "http://lf.example/team", "https://lf.example:8443/team",
                    "https://user:private@lf.example/team"):
            env = {"LANGFUSE_BASE_URL": settings["url"]}
            if pin is not None:
                env["LANGFUSE_CODEX_BASE_URL"] = pin
            with self.subTest(pin=pin), mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(install, "output", return_value=""), \
                 mock.patch.object(install, "run") as run:
                ok, out = self.quiet(install.setup_codex, settings)
                self.assertFalse(ok)
                self.assertIn("export LANGFUSE_CODEX_BASE_URL=https://lf.example/team", out)
                self.assertNotIn("private", out)
                self.assertNotIn(settings["secret_key"], out)
                self.assertFalse(os.path.exists(install.CODEX_CONFIG))
                run.assert_not_called()

    def test_codex_rerun_accepts_official_marketplace_and_pinned_url(self):
        for source in (install.CODEX_MARKETPLACE, "https://github.com/langfuse/codex-observability-plugin",
                       "https://github.com/langfuse/codex-observability-plugin.git"):
            config = CodexConfigTest.CONFIG.replace('source = "langfuse/codex-observability-plugin"',
                                                   'source_type = "git"\nsource = "%s"' % source)
            self.write(self.path(".codex", "config.toml"), config)
            with self.subTest(source=source), \
                 mock.patch.dict(os.environ, {"LANGFUSE_CODEX_BASE_URL": SETTINGS["url"] + "/"}), \
                 mock.patch.object(install, "output", return_value="hooks stable true"), \
                 mock.patch.object(install, "run") as run:
                ok, out = self.quiet(install.setup_codex, SETTINGS)
                self.assertTrue(ok, out)
                self.assertTrue(install.read_json(install.CODEX_CONFIG)["enabled"])
                run.assert_not_called()

    def test_codex_blocks_unverified_marketplace_before_writing_keys(self):
        for entry in ('source = "https://mirror.example/langfuse/codex-observability-plugin.git"',
                      'source = "https://github.com@mirror.example/langfuse/codex-observability-plugin"',
                      'source = "https://github.com/other/codex-observability-plugin"',
                      'source = "https://github.com/langfuse/codex-observability-plugin/other"',
                      'source_type = "local"\nsource = "langfuse/codex-observability-plugin"', ''):
            self.write(self.path(".codex", "config.toml"), '[marketplaces.codex-observability-plugin]\n' + entry)
            with self.subTest(entry=entry), \
                 mock.patch.dict(os.environ, {"LANGFUSE_CODEX_BASE_URL": SETTINGS["url"]}), \
                 mock.patch.object(install, "output", return_value=""), \
                 mock.patch.object(install, "run") as run:
                ok, out = self.quiet(install.setup_codex, SETTINGS)
                self.assertFalse(ok, out)
                self.assertFalse(os.path.exists(install.CODEX_CONFIG))
                run.assert_not_called()

    def test_codex_check_requires_pin_before_sending_keys(self):
        self.write(self.path(".codex", "config.toml"), CodexConfigTest.CONFIG)
        self.write(install.CODEX_CONFIG, json.dumps(dict(SETTINGS, enabled=True, base_url=SETTINGS["url"])))
        os.chmod(install.CODEX_CONFIG, 0o600)
        for pin, expected in (("", 1), ("https://other.example", 1), (SETTINGS["url"], 0)):
            with self.subTest(pin=pin), mock.patch.dict(os.environ, {"LANGFUSE_CODEX_BASE_URL": pin}), \
                 mock.patch.object(install.shutil, "which", side_effect=lambda name: name in ("codex", "npm")), \
                 mock.patch.object(install, "output", return_value="hooks stable true"), \
                 mock.patch.object(install, "node_major", return_value=22), \
                 mock.patch.object(install, "langfuse_version", return_value="4.78.0"), \
                 mock.patch.object(install, "project_name", return_value="demo") as project:
                rc, out = self.quiet(install.check)
                self.assertEqual(rc, expected, out)
                if expected:
                    self.assertIn("LANGFUSE_CODEX_BASE_URL", out)
                    project.assert_not_called()
                else:
                    project.assert_called_once_with(SETTINGS["url"], SETTINGS["public_key"], SETTINGS["secret_key"])

    def test_setup_claude_blocks_marketplace_conflict(self):
        fake_st = {
            "error": None, "marketplace": False, "marketplace_conflict": True,
            "installed": False, "enabled": False, "values": {}, "configured": [], "secret_sensitive": True,
        }
        with mock.patch.object(install, "claude_status", return_value=fake_st), \
             mock.patch.object(install, "run") as m_run:
            ok, out = self.quiet(install.setup_claude, SETTINGS)
        self.assertFalse(ok)
        self.assertIn("different source", out)
        m_run.assert_not_called()

    def test_check_binds_each_agent_key_to_its_own_url_and_handles_trailing_slash(self):
        self.write(install.CODEX_CONFIG, json.dumps({"enabled": False, "base_url": "https://codex-only.example"}))
        self.write(install.AGY_CONFIG, json.dumps({
            "enabled": True, "public_key": "pk-agy", "secret_key": "sk-agy", "base_url": "http://localhost:3100",
        }))
        os.chmod(install.CODEX_CONFIG, 0o600)
        os.chmod(install.AGY_CONFIG, 0o600)
        claude_st = {
            "error": None, "marketplace": True, "marketplace_conflict": False,
            "installed": True, "enabled": True,
            "values": {"LANGFUSE_BASE_URL": "http://localhost:3100/"},
            "configured": ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"],
            "secret_sensitive": True,
        }
        agy_st = {
            "error": None, "version": "0.2.0", "enabled": True, "repo_version": "0.2.0",
            "manifest_error": None, "files_match": True,
            "config": install.read_json(install.AGY_CONFIG), "config_state": "ok", "config_error": None,
        }
        seen_project_calls = []

        def fake_project(url, pk, sk):
            seen_project_calls.append((url, pk, sk))
            return "demo"

        def fake_which(name):
            return "/usr/bin/" + name if name in ("claude", "agy", "uv") else None

        with mock.patch.object(install.shutil, "which", side_effect=fake_which), \
             mock.patch.object(install, "claude_status", return_value=claude_st), \
             mock.patch.object(install, "agy_status", return_value=agy_st), \
             mock.patch.object(install, "langfuse_version", return_value="4.78.0"), \
             mock.patch.object(install, "project_name", side_effect=fake_project):
            rc, out = self.quiet(install.check)
        self.assertEqual(rc, 0, out)
        self.assertEqual(seen_project_calls, [("http://localhost:3100", "pk-agy", "sk-agy")])

    def test_check_fails_when_zero_agents_configured(self):
        with mock.patch.object(install.shutil, "which", return_value=None), \
             mock.patch.object(install, "langfuse_version", return_value="4.78.0"):
            rc, out = self.quiet(install.check)
        self.assertEqual(rc, 1)
        self.assertIn("No agents are configured", out)
        self.assertNotIn("All set.", out)

    def test_agent_version_fails_on_nonzero_exit(self):
        with mock.patch.object(install.shutil, "which", return_value="/usr/bin/codex"), \
             mock.patch.object(install, "run_capture", return_value=(1, "", "boom")):
            self.assertIsNone(install.agent_version("codex"))

    def test_iter_keys_splits_combined_input(self):
        self.assertEqual(list(install._iter_keys(b"\033[B \r")), [b"\033[B", b" ", b"\r"])


class FakeLangfuse(BaseHTTPRequestHandler):
    AUTH = "Basic " + base64.b64encode(b"pk-good:sk-good").decode()
    received = []

    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/public/health":
            return self.reply(200, {"status": "OK", "version": "4.78.0"})
        if self.path == "/api/public/projects":
            if self.headers.get("Authorization") != self.AUTH:
                return self.reply(401, {"message": "Invalid credentials"})
            return self.reply(200, {"data": [{"id": "p1", "name": "coding-activity"}]})
        if self.path == "/redirect/api/public/projects":
            self.send_response(302)
            self.send_header("Location", "/api/public/projects")
            self.end_headers()
            return
        self.reply(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).received.append((self.path, self.headers.get("Authorization"), body))
        self.reply(200, {})

    def log_message(self, *args):
        pass


class LangfuseApiTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeLangfuse)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_health(self):
        self.assertEqual(install.langfuse_version(self.url), "4.78.0")
        closed = ThreadingHTTPServer(("127.0.0.1", 0), FakeLangfuse)
        port = closed.server_port
        closed.server_close()
        self.assertIsNone(install.langfuse_version("http://127.0.0.1:%d" % port))

    def test_key_pair_and_redirect_refusal(self):
        self.assertEqual(install.project_name(self.url, "pk-good", "sk-good"), "coding-activity")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            install.project_name(self.url, "pk-good", "sk-bad")
        self.assertEqual(cm.exception.code, 401)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            install.project_name(self.url + "/redirect", "pk-good", "sk-good")
        self.assertEqual(cm.exception.code, 302)

    def test_test_trace(self):
        FakeLangfuse.received.clear()
        trace_id = install.send_test_trace(dict(SETTINGS, url=self.url, public_key="pk-good", secret_key="sk-good"))
        self.assertEqual(len(trace_id), 32)
        (path, auth, body), = FakeLangfuse.received
        self.assertEqual((path, auth), ("/api/public/otel/v1/traces", FakeLangfuse.AUTH))
        span = body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        attrs = {a["key"]: a["value"] for a in span["attributes"]}
        self.assertEqual(attrs["langfuse.trace.tags"], {"arrayValue": {"values": [{"stringValue": "install-check"}]}})
        self.assertEqual(attrs["user.id"], {"stringValue": "me"})
        self.assertEqual((len(span["traceId"]), len(span["spanId"])), (32, 16))


if __name__ == "__main__":
    unittest.main()
