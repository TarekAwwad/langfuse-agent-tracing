#!/usr/bin/env python3
"""Set up Langfuse tracing for Claude Code, Codex and the Antigravity CLI on this machine.

    ./install.py           set up, step by step
    ./install.py --check   inspect what is set up (does not edit config files)
"""

import base64
import difflib
import getpass
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

try:
    import tomllib
except ImportError:
    tomllib = None

REPO = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
CLAUDE_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
CODEX_DIR = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
GEMINI_DIR = os.path.join(HOME, ".gemini")

DEFAULT_URL = "http://localhost:3100"
DEFAULT_ENVIRONMENT = "local-development"
MINIO_PORT = 9090
TUNNEL_KEY = os.path.join(HOME, ".ssh", "vps_tunnel")
TUNNEL_LOG = os.path.join(HOME, "Library", "Logs", "vps-tunnel.log")
LAUNCH_AGENTS = os.path.join(HOME, "Library", "LaunchAgents")
TUNNEL_JOB = "local.vps-tunnel"
NOTIFY_JOB = "local.vps-tunnel-notify"
NOTIFY_SCRIPT = os.path.join(HOME, "bin", "vps-tunnel-notify.sh")

CLAUDE_MARKETPLACE = "langfuse/claude-observability-plugin"
CLAUDE_MARKETPLACE_NAME = "langfuse-observability"
CLAUDE_PLUGIN = "langfuse-observability@langfuse-observability"
CODEX_MARKETPLACE = "langfuse/codex-observability-plugin"
CODEX_MARKETPLACE_NAME = "codex-observability-plugin"
CODEX_PLUGIN = "tracing@codex-observability-plugin"
AGY_PLUGIN = "langfuse-tracing"
AGY_PLUGIN_DIR = os.path.join(REPO, "antigravity", "langfuse-tracing")
AGY_INSTALLED_DIR = os.path.join(GEMINI_DIR, "config", "plugins", AGY_PLUGIN)

CODEX_CONFIG = os.path.join(CODEX_DIR, "langfuse.json")
AGY_CONFIG = os.path.join(GEMINI_DIR, "langfuse.json")

RULE_START = "<!-- langfuse-coding-agents:start -->"
RULE_END = "<!-- langfuse-coding-agents:end -->"
RULE_VARS = ("LANGFUSE_CODEX_TAGS", "LANGFUSE_AGY_TAGS", "CC_LANGFUSE_TRACE_TAGS")

AGENTS = {
    "claude": {"name": "Claude Code", "short": "claude", "initiator": "claude-code",
               "tags": ["coding-activity", "agent:claude"], "rules": os.path.join(CLAUDE_DIR, "CLAUDE.md")},
    "codex": {"name": "Codex", "short": "codex", "initiator": "codex",
              "tags": ["coding-activity", "agent:codex"], "rules": os.path.join(CODEX_DIR, "AGENTS.md")},
    "agy": {"name": "Antigravity CLI", "short": "antigravity", "initiator": "antigravity",
            "tags": ["coding-activity", "agent:antigravity"], "rules": os.path.join(GEMINI_DIR, "config", "AGENTS.md")},
}

COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
FAILURES = []
STEP = [0]
NETWORK_ERRORS = (OSError, ValueError, http.client.HTTPException)
MAX_RESPONSE_BYTES = 1024 * 1024


# ---------------------------------------------------------------- output

def paint(text, code):
    return "\033[%sm%s\033[0m" % (code, text) if COLOR else text


def tilde(path):
    return "~" + path[len(HOME):] if path.startswith(HOME + os.sep) else path


def heading(text):
    print("\n" + paint(text, "1"))


def step(title):
    STEP[0] += 1
    heading("%d. %s" % (STEP[0], title))


def ok(text, level=1):
    print("  " * level + paint("✓", "32") + " " + text)


def bad(text, level=1, record=True):
    if record:
        FAILURES.append(text)
    print("  " * level + paint("✗", "31") + " " + text)


def warn(text, level=1):
    print("  " * level + paint("!", "33") + " " + text)


def todo(text, level=1):
    print("  " * level + paint("→", "33") + " " + text)


def note(text, level=1):
    print("  " * level + "  " + text)


def flag(good, yes, no, level=1):
    if good:
        ok(yes, level)
    else:
        bad(no, level)


# ---------------------------------------------------------------- input

def read_line(prompt):
    try:
        return input(prompt).strip()
    except EOFError:
        sys.exit("\nInput ended. Stopped.")


def ask(prompt, default="", level=1):
    answer = read_line("  " * level + "%s%s: " % (prompt, " [%s]" % default if default else ""))
    return answer or default


def ask_port(prompt, default):
    while True:
        answer = ask(prompt, str(default))
        if answer.isdigit() and 0 < int(answer) < 65536:
            return int(answer)
        bad("Enter a port number (1-65535)", record=False)


def confirm(prompt, default=True, level=1):
    while True:
        answer = read_line("  " * level + "%s %s " % (prompt, "[Y/n]" if default else "[y/N]")).lower()
        if not answer:
            return default
        if answer in ("y", "yes", "n", "no"):
            return answer.startswith("y")


def ask_secret(prompt):
    if sys.stdin.isatty():
        try:
            return getpass.getpass("  %s: " % prompt).strip()
        except EOFError:
            sys.exit("\nInput ended. Stopped.")
    return read_line("  %s: " % prompt)


def _iter_keys(buf):
    # Split a raw TTY read into individual key tokens so combined reads are not dropped.
    i = 0
    n = len(buf)
    while i < n:
        if buf[i:i + 3] in (b"\033[A", b"\033[B", b"\033[C", b"\033[D"):
            yield buf[i:i + 3]
            i += 3
        elif buf[i:i + 1] == b"\033":
            # Consume unrecognized CSI sequence if present.
            j = i + 1
            if j < n and buf[j:j + 1] == b"[":
                j += 1
                while j < n and not (0x40 <= buf[j] <= 0x7E):
                    j += 1
                if j < n:
                    j += 1
            yield buf[i:j]
            i = j
        else:
            yield buf[i:i + 1]
            i += 1


def checklist(title, items):
    # Show checkboxes and return the keys of the checked items.
    available = {i["key"] for i in items if i["available"]}
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        default = ",".join(i["key"] for i in items if i["checked"])
        while True:
            raw = read_line("  %s (comma list, or 'none')%s: " % (title, " [%s]" % default if default else ""))
            if not raw:
                raw = default
            if raw.lower() == "none":
                return []
            wanted = [k.strip() for k in raw.split(",") if k.strip()]
            invalid = [k for k in wanted if k not in available]
            if invalid:
                bad("Unknown or unavailable selection: %s (choose from: %s)" % (
                    ", ".join(invalid), ", ".join(sorted(available))), record=False)
                continue
            return [i["key"] for i in items if i["available"] and i["key"] in wanted]

    import termios
    import tty

    print("  %s   %s" % (title, paint("↑/↓ move · space toggle · enter confirm", "2")))
    pos = 0
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)

    def draw(again):
        if again:
            sys.stdout.write("\033[%dA" % len(items))
        for n, item in enumerate(items):
            row = "%s [%s] %-16s %s" % (">" if n == pos else " ", "x" if item["checked"] else " ",
                                        item["label"], item["detail"])
            sys.stdout.write("\r\033[2K    " + (row if item["available"] else paint(row, "2")) + "\n")
        sys.stdout.flush()

    eof = False
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\033[?25l")
        draw(False)
        done = False
        while not done:
            chunk = os.read(fd, 32)
            if not chunk:
                eof = True
                break
            for key in _iter_keys(chunk):
                if key == b"\x03":
                    raise KeyboardInterrupt
                if key == b"\x04":
                    eof = True
                    done = True
                    break
                if key in (b"\n", b"\r"):
                    done = True
                    break
                if key in (b"\033[A", b"k"):
                    pos = (pos - 1) % len(items)
                elif key in (b"\033[B", b"j"):
                    pos = (pos + 1) % len(items)
                elif key == b" " and items[pos]["available"]:
                    items[pos]["checked"] = not items[pos]["checked"]
            draw(True)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()
    if eof:
        sys.exit("\nInput ended. Stopped.")
    return [i["key"] for i in items if i["checked"]]


# ---------------------------------------------------------------- commands and files

def run_capture(cmd, timeout=30):
    # Run a command quietly; return (returncode, stdout, stderr_or_error).
    try:
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "", "timed out after %ds" % timeout
    except OSError as e:
        return None, "", str(e)
    return res.returncode, res.stdout, res.stderr


def output(cmd, timeout=30):
    # Run a command quietly; return its stdout, or None if it fails.
    rc, stdout, _ = run_capture(cmd, timeout=timeout)
    return stdout if rc == 0 else None


def json_output(cmd, timeout=30):
    raw = output(cmd, timeout)
    if raw is None or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def run(cmd, stdin_text=None):
    # Run a command in the foreground; return whether it succeeded.
    print("    " + paint("$ " + shlex.join(cmd), "2"))
    try:
        if stdin_text is None:
            return subprocess.run(cmd).returncode == 0
        return subprocess.run(cmd, input=stdin_text, text=True).returncode == 0
    except OSError as e:
        print("    " + str(e))
        return False


def read_text_state(path):
    # Return (state, text, error) where state is "ok", "missing", or "error".
    try:
        with open(path, encoding="utf-8") as f:
            return "ok", f.read(), None
    except FileNotFoundError:
        return "missing", None, None
    except (OSError, UnicodeDecodeError) as e:
        return "error", None, str(e)


def read_text(path):
    state, text, _ = read_text_state(path)
    return text if state == "ok" else None


def read_json_state(path):
    # Return (state, data, error) where state is "ok", "missing", "malformed", or "error".
    state, text, err = read_text_state(path)
    if state != "ok":
        return state, {}, err
    try:
        data = json.loads(text)
    except ValueError as e:
        return "malformed", {}, str(e)
    if not isinstance(data, dict):
        return "malformed", {}, "expected a JSON object"
    return "ok", data, None


def read_json(path):
    state, data, _ = read_json_state(path)
    return data if state == "ok" else {}


def _redact_diff_row(row, hide, redact_keys):
    for secret in hide:
        if isinstance(secret, str) and secret:
            row = row.replace(secret, "••••••")
    for key in redact_keys:
        row = re.sub(
            r'("%s"\s*:\s*")((?:\\.|[^"\\])*)(")' % re.escape(key),
            r"\1••••••\3",
            row,
        )
    return row


def _write_private_backup(path, bak_mode):
    # Atomically write a backup copy of path to path + ".bak" without following a .bak symlink.
    bak = path + ".bak"
    if os.path.lexists(bak) and (os.path.islink(bak) or not os.path.isfile(bak)):
        raise OSError("refusing to overwrite non-regular backup path %s" % bak)
    parent = os.path.dirname(path) or "."
    with open(path, "rb") as src:
        raw = src.read()
    fd, tmp_bak = tempfile.mkstemp(dir=parent, prefix=".%s.bak." % os.path.basename(path))
    try:
        with os.fdopen(fd, "wb") as dst:
            dst.write(raw)
        os.chmod(tmp_bak, bak_mode)
        os.replace(tmp_bak, bak)
    except BaseException:
        try:
            os.unlink(tmp_bak)
        except OSError:
            pass
        raise


def write_file(path, text, mode=None, hide=(), redact_keys=(), level=2, preview_new=False):
    # Write a file atomically. Changes to existing files are shown, confirmed and backed up first.
    state, old, err = read_text_state(path)
    if state == "error":
        bad("Could not read %s: %s" % (tilde(path), err), level)
        return False

    if old == text:
        if mode is not None and not os.path.islink(path):
            try:
                cur_mode = stat.S_IMODE(os.lstat(path).st_mode)
                if cur_mode != mode:
                    os.chmod(path, mode)
                    ok("%s already up to date (mode updated to %04o)" % (tilde(path), mode), level)
                    return True
            except OSError as e:
                bad("Could not update permissions on %s: %s" % (tilde(path), e), level)
                return False
        ok("%s already up to date" % tilde(path), level)
        return True

    if os.path.islink(path):
        warn("%s is a symlink (-> %s); updating will replace the symlink with a regular file" % (
            tilde(path), os.readlink(path)), level)
        if not confirm("Replace this symlink?", False, level + 1):
            todo("%s left unchanged" % tilde(path), level)
            return False

    if old is not None:
        note("Changes to %s:" % tilde(path), level)
        for row in difflib.unified_diff(old.splitlines(), text.splitlines(), lineterm="", n=1):
            if row.startswith(("---", "+++")):
                continue
            row = _redact_diff_row(row, hide, redact_keys)
            note("  " + paint(row, "32" if row[:1] == "+" else "31" if row[:1] == "-" else "2"), level)
        if not confirm("Apply this change?", True, level + 1):
            todo("%s left unchanged" % tilde(path), level)
            return False
        try:
            old_mode = stat.S_IMODE(os.stat(path).st_mode)
            bak_mode = mode if mode is not None else old_mode
            _write_private_backup(path, bak_mode)
        except OSError as e:
            bad("Could not back up %s: %s" % (tilde(path), e), level)
            return False
    elif preview_new:
        note("New file %s:" % tilde(path), level)
        for row in text.splitlines():
            note("  " + paint("+" + _redact_diff_row(row, hide, redact_keys), "32"), level)
        if not confirm("Create this file?", True, level + 1):
            todo("%s not created" % tilde(path), level)
            return False

    parent = os.path.dirname(path)
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent or ".", prefix=".%s.tmp." % os.path.basename(path))
    except OSError as e:
        bad("Could not create temporary file for %s: %s" % (tilde(path), e), level)
        return False

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        elif old is not None:
            shutil.copymode(path, tmp)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        bad("Could not write %s: %s" % (tilde(path), e), level)
        return False

    ok("%s %s" % (tilde(path), "updated (old copy in .bak)" if old is not None else "written"), level)
    return True


def write_langfuse_json(path, s, defaults):
    # Merge the URL, keys and IDs into a langfuse.json, keeping its other keys.
    state, current, err = read_json_state(path)
    if state == "malformed":
        bad("%s is not valid JSON (%s). Fix or remove it before updating." % (tilde(path), err), 2)
        return False
    if state == "error":
        bad("Could not read %s: %s" % (tilde(path), err), 2)
        return False

    cfg = dict(current)
    cfg.update(enabled=True, public_key=s["public_key"], secret_key=s["secret_key"], base_url=s["url"],
               environment=s["environment"], user_id=s["user_id"])
    for key, value in defaults.items():
        cfg.setdefault(key, value)
    if state == "ok" and cfg == current:
        try:
            cur_mode = stat.S_IMODE(os.lstat(path).st_mode)
            if cur_mode != 0o600:
                os.chmod(path, 0o600)
                ok("%s already up to date (mode updated to 0600)" % tilde(path), 2)
                return True
        except OSError as e:
            bad("Could not verify permissions on %s: %s" % (tilde(path), e), 2)
            return False
        ok("%s already up to date" % tilde(path), 2)
        return True

    old_secret = current.get("secret_key") if isinstance(current.get("secret_key"), str) else ""
    return write_file(path, json.dumps(cfg, indent=2) + "\n", mode=0o600,
                      hide=(s["secret_key"], old_secret), redact_keys=("secret_key",))


# ---------------------------------------------------------------- URL and Langfuse API

def is_loopback_host(hostname):
    return (hostname or "").lower() in ("localhost", "127.0.0.1", "::1")


def normalize_url(raw):
    # Validate and normalize a Langfuse base URL. Return (url, parsed, error).
    if not isinstance(raw, str):
        return None, None, "URL must be a string"
    text = raw.strip()
    if not text:
        return None, None, "URL is empty"
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in text):
        return None, None, "URL contains whitespace or control characters"
    try:
        parsed = urllib.parse.urlsplit(text)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as e:
        return None, None, str(e)
    if parsed.scheme not in ("http", "https"):
        return None, None, "URL must use http or https"
    if not hostname:
        return None, None, "URL is missing a hostname"
    if parsed.username is not None or parsed.password is not None:
        return None, None, "URL must not include embedded credentials"
    if parsed.query or parsed.fragment:
        return None, None, "URL must not include a query string or fragment"
    if port is not None and not (0 < port < 65536):
        return None, None, "URL port is out of range"
    normalized = text.rstrip("/")
    return normalized, parsed, None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirect refused (%d)" % code, headers, fp)


def request_json(url, auth=None, body=None, timeout=5):
    headers = {"Content-Type": "application/json"}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers)
    if auth:
        token = base64.b64encode(("%s:%s" % auth).encode()).decode()
        req.add_unredirected_header("Authorization", "Basic " + token)
        opener = urllib.request.build_opener(_NoRedirect())
        resp_cm = opener.open(req, timeout=timeout)
    else:
        resp_cm = urllib.request.urlopen(req, timeout=timeout)
    with resp_cm as resp:
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("Response exceeded %d bytes" % MAX_RESPONSE_BYTES)
    return json.loads(raw) if raw.strip() else {}


def langfuse_version(url):
    # Call the health endpoint; return the Langfuse version, or None.
    norm, _, err = normalize_url(url)
    if err:
        return None
    try:
        data = request_json(norm + "/api/public/health")
    except NETWORK_ERRORS:
        return None
    if not isinstance(data, dict) or data.get("status") != "OK":
        return None
    ver = data.get("version")
    return ver if isinstance(ver, str) and ver.strip() else "unknown version"


def project_name(url, public_key, secret_key):
    # Return the name of the project the key pair belongs to.
    norm, _, err = normalize_url(url)
    if err:
        raise ValueError("Invalid URL: %s" % err)
    data = request_json(norm + "/api/public/projects", auth=(public_key, secret_key))
    if not isinstance(data, dict):
        raise ValueError("Unexpected response from /api/public/projects")
    projects = data.get("data")
    if not isinstance(projects, list) or not projects or not isinstance(projects[0], dict):
        raise ValueError("No project returned by /api/public/projects")
    name = projects[0].get("name")
    return name if isinstance(name, str) and name.strip() else "unnamed"


def send_test_trace(s):
    # Send one span named "install check" over OTLP; return the trace ID.
    def attr(key, value):
        if isinstance(value, list):
            return {"key": key, "value": {"arrayValue": {"values": [{"stringValue": str(v)} for v in value]}}}
        return {"key": key, "value": {"stringValue": str(value)}}

    norm, _, err = normalize_url(s["url"])
    if err:
        raise ValueError("Invalid URL: %s" % err)

    trace_id = os.urandom(16).hex()
    now = time.time_ns()
    span = {
        "traceId": trace_id, "spanId": os.urandom(8).hex(), "name": "install check", "kind": 1,
        "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 10**6),
        "attributes": [attr("langfuse.trace.name", "install check"), attr("langfuse.trace.tags", ["install-check"]),
                       attr("user.id", s["user_id"]), attr("langfuse.environment", s["environment"])],
    }
    body = {"resourceSpans": [{
        "resource": {"attributes": [attr("service.name", "langfuse-coding-agents-installer")]},
        "scopeSpans": [{"scope": {"name": "install.py"}, "spans": [span]}],
    }]}
    resp = request_json(norm + "/api/public/otel/v1/traces",
                        auth=(s["public_key"], s["secret_key"]), body=body, timeout=15)
    if isinstance(resp, dict):
        ps = resp.get("partialSuccess")
        if isinstance(ps, dict):
            rejected = ps.get("rejectedSpans")
            if isinstance(rejected, (int, float)) and rejected > 0:
                msg = ps.get("errorMessage")
                detail = ": %s" % msg if msg else ""
                raise ValueError("OTLP partialSuccess rejected %d span(s)%s" % (int(rejected), detail))
    return trace_id


def _nonempty_str(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def existing_settings():
    # Read saved defaults without mixing a URL from one config with keys from another.
    found = {}
    fallback_url = None
    for path in (CODEX_CONFIG, AGY_CONFIG):
        state, cfg, _ = read_json_state(path)
        if state != "ok":
            continue
        if cfg.get("enabled") is False:
            continue
        norm_url, _, _ = normalize_url(cfg.get("base_url")) if isinstance(cfg.get("base_url"), str) else (None, None, "x")
        pk = _nonempty_str(cfg.get("public_key"))
        sk = _nonempty_str(cfg.get("secret_key"))
        if pk and sk and "public_key" not in found:
            found.update(public_key=pk, secret_key=sk, source=tilde(path))
            if norm_url:
                found["url"] = norm_url
                found["key_url"] = norm_url
        elif norm_url and fallback_url is None:
            fallback_url = norm_url
        for key in ("user_id", "environment"):
            val = _nonempty_str(cfg.get(key))
            if val and key not in found:
                found[key] = val
    if "url" not in found and "public_key" not in found and fallback_url:
        found["url"] = fallback_url
    return found


# ---------------------------------------------------------------- tunnel

def ssh_hosts():
    hosts = []
    for row in (read_text(os.path.join(HOME, ".ssh", "config")) or "").splitlines():
        m = re.match(r"\s*Host\s+(.+)", row, re.I)
        if m:
            hosts += [h for h in m.group(1).split() if not re.search(r"[*?!]", h)]
    return hosts


def valid_ssh_host(host):
    if not isinstance(host, str) or not host or host.startswith("-"):
        return False
    return not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in host)


def _parse_pubkey_text(text):
    parts = (text or "").strip().split()
    if len(parts) < 2:
        raise ValueError("public key file is missing key type or key data")
    kind, body = parts[0], parts[1]
    if not re.fullmatch(r"[A-Za-z0-9@._+-]+", kind) or not re.fullmatch(r"[A-Za-z0-9+/=]+", body):
        raise ValueError("public key contains invalid characters")
    return kind, body


def tunnel_key_line(remote_port, include_minio=True):
    # Build the authorized_keys line that allows port forwarding only.
    pub_path = TUNNEL_KEY + ".pub"
    derived = None
    if os.path.exists(TUNNEL_KEY):
        derived_text = output(["ssh-keygen", "-y", "-f", TUNNEL_KEY], timeout=15)
        if derived_text:
            derived = _parse_pubkey_text(derived_text)

    if derived is not None:
        kind, body = derived
        if os.path.exists(pub_path):
            try:
                pub_kind, pub_body = _parse_pubkey_text(read_text(pub_path))
                if (pub_kind, pub_body) != derived:
                    warn("%s does not match %s; using the key derived from the private key" % (
                        tilde(pub_path), tilde(TUNNEL_KEY)))
            except ValueError:
                warn("%s is malformed; using the key derived from %s" % (tilde(pub_path), tilde(TUNNEL_KEY)))
    else:
        text = read_text(pub_path)
        if text is None:
            raise FileNotFoundError("Missing %s" % pub_path)
        kind, body = _parse_pubkey_text(text)

    ports = [remote_port]
    if include_minio and remote_port != MINIO_PORT:
        ports.append(MINIO_PORT)
    opens = ",".join('permitopen="127.0.0.1:%d"' % p for p in ports)
    return 'restrict,command="/bin/false",port-forwarding,%s %s %s langfuse-tunnel' % (opens, kind, body), body


def add_key_on_server(host, key_line, key_body):
    # Append the key line to the server's authorized_keys unless already active with matching options.
    if not valid_ssh_host(host):
        return None
    # Key data is passed over stdin, separated from the remote shell script.
    script = (
        'set -e; umask 077; '
        'IFS= read -r body; IFS= read -r line; '
        'mkdir -p ~/.ssh; chmod 700 ~/.ssh; '
        'ak=~/.ssh/authorized_keys; '
        'if [ -f "$ak" ]; then '
        '  found=0; '
        '  while IFS= read -r cur || [ -n "$cur" ]; do '
        '    trimmed=$(printf "%s" "$cur" | sed "s/^[[:space:]]*//"); '
        '    case "$trimmed" in ""|"#"*) continue ;; esac; '
        '    if [ "$cur" = "$line" ]; then echo present; exit 0; fi; '
        '    case "$cur" in *"$body"*) found=1 ;; esac; '
        '  done < "$ak"; '
        '  if [ "$found" = 1 ]; then echo conflict; exit 0; fi; '
        '  if [ -s "$ak" ] && [ "$(tail -c 1 "$ak" | wc -l)" -eq 0 ]; then printf "\\n" >> "$ak"; fi; '
        'fi; '
        'printf "%s\\n" "$line" >> "$ak"; chmod 600 "$ak"; echo added'
    )
    try:
        res = subprocess.run(
            ["ssh", "--", host, script],
            input="%s\n%s\n" % (key_body, key_line),
            stdout=subprocess.PIPE,
            text=True,
        )
    except OSError:
        return None
    return res.stdout.strip() if res.returncode == 0 else None


def render_plist(job, host, local_port, remote_port, forward_minio=True):
    # Fill in a plist template from tunnel/.
    text = read_text(os.path.join(REPO, "tunnel", job + ".plist"))
    if text is None:
        raise FileNotFoundError("Missing plist template for %s" % job)
    text = text.replace("__HOME__", escape(HOME)).replace("__SSH_HOST__", escape(host))
    text = text.replace("127.0.0.1:3100:127.0.0.1:3100", "127.0.0.1:%d:127.0.0.1:%d" % (local_port, remote_port))
    if not forward_minio:
        text = re.sub(
            r"\n?[ \t]*<string>-L</string><string>127\.0\.0\.1:9090:127\.0\.0\.1:9090</string>",
            "",
            text,
        )
    return text


def _local_port_in_use(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def load_job(job, path):
    # Unload the launchd job if loaded, then load it from its plist.
    domain = "gui/%d" % os.getuid()
    subprocess.run(["launchctl", "bootout", "%s/%s" % (domain, job)], capture_output=True)
    for _ in range(10):
        if subprocess.run(["launchctl", "bootstrap", domain, path], capture_output=True).returncode == 0:
            return True
        time.sleep(0.5)
    return False


def job_running(job):
    out = output(["launchctl", "print", "gui/%d/%s" % (os.getuid(), job)])
    return bool(out) and "state = running" in out


def setup_tunnel(url, local_port):
    # Ask for the server.
    hosts = ssh_hosts()
    if hosts:
        note("Host aliases in ~/.ssh/config: " + ", ".join(hosts))
    host = ""
    while not valid_ssh_host(host):
        host = ask("SSH host (alias or user@host)")
        if host and not valid_ssh_host(host):
            bad("Enter a valid SSH host (cannot start with '-' or contain whitespace)", record=False)
    remote_port = ask_port("Langfuse port on the server", 3100)

    forward_minio = True
    if local_port == MINIO_PORT or remote_port == MINIO_PORT:
        forward_minio = False
        note("Skipping the separate MinIO forward on port %d (conflicts with Langfuse port)" % MINIO_PORT)
    elif _local_port_in_use(MINIO_PORT):
        warn("Local port %d is already in use; forwarding it would prevent the tunnel from starting" % MINIO_PORT)
        forward_minio = confirm("Still include the MinIO forward on 127.0.0.1:%d?" % MINIO_PORT, False)

    # Create the tunnel key.
    if os.path.exists(TUNNEL_KEY):
        ok("Using %s" % tilde(TUNNEL_KEY))
    else:
        os.makedirs(os.path.dirname(TUNNEL_KEY), mode=0o700, exist_ok=True)
        if subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "langfuse-tunnel",
                           "-f", TUNNEL_KEY]).returncode != 0:
            bad("ssh-keygen failed", record=False)
            return False
        ok("Created %s (ed25519, no passphrase)" % tilde(TUNNEL_KEY))

    # Put the key on the server.
    try:
        key_line, key_body = tunnel_key_line(remote_port, include_minio=forward_minio)
    except (OSError, ValueError) as e:
        bad("Could not read tunnel public key: %s" % e, record=False)
        return False

    note("The server must accept this key, for port forwarding only:")
    note("  " + key_line)
    note("For full restriction on the server, set AllowTcpForwarding local in sshd_config (see README).")
    if confirm("Add it to %s:~/.ssh/authorized_keys over your usual SSH login?" % host, True):
        result = add_key_on_server(host, key_line, key_body)
        if result == "added":
            ok("Key added on %s" % host)
        elif result == "present":
            ok("Key already on %s with matching restrictions" % host)
        elif result == "conflict":
            warn("That public key already exists on %s with different options or ports" % host)
            read_line("  Review ~/.ssh/authorized_keys on the server and update it to the line above, then press Enter. ")
        else:
            bad("Could not add the key on %s" % host, record=False)
            read_line("  Add the line above to ~/.ssh/authorized_keys on the server, then press Enter. ")
    else:
        read_line("  Add the line above to ~/.ssh/authorized_keys on the server, then press Enter. ")

    # Write and load the tunnel launchd job.
    tunnel_plist = os.path.join(LAUNCH_AGENTS, TUNNEL_JOB + ".plist")
    try:
        plist_text = render_plist(TUNNEL_JOB, host, local_port, remote_port, forward_minio=forward_minio)
    except OSError as e:
        bad("Could not render tunnel plist: %s" % e, record=False)
        return False
    if not write_file(tunnel_plist, plist_text, level=1):
        todo("Tunnel plist not updated; launchd job %s was not reloaded" % TUNNEL_JOB)
        return False
    if not load_job(TUNNEL_JOB, tunnel_plist):
        bad("launchctl could not load %s" % TUNNEL_JOB, record=False)
        return False
    ok("launchd job %s loaded" % TUNNEL_JOB)

    # Optional desktop notification job (must not fail the working tunnel).
    if confirm("Desktop notifications when the tunnel goes up or down?", True):
        notify_src = read_text(os.path.join(REPO, "tunnel", "vps-tunnel-notify.sh"))
        if notify_src is None:
            warn("Missing tunnel/vps-tunnel-notify.sh; skipping notifications")
        elif write_file(NOTIFY_SCRIPT, notify_src, mode=0o755, level=1):
            notify_plist = os.path.join(LAUNCH_AGENTS, NOTIFY_JOB + ".plist")
            try:
                notify_text = render_plist(NOTIFY_JOB, host, local_port, remote_port, forward_minio=forward_minio)
            except OSError as e:
                warn("Could not render %s plist: %s" % (NOTIFY_JOB, e))
            else:
                if write_file(notify_plist, notify_text, level=1):
                    if load_job(NOTIFY_JOB, notify_plist):
                        ok("launchd job %s loaded" % NOTIFY_JOB)
                    else:
                        warn("launchctl could not load optional job %s" % NOTIFY_JOB)
                else:
                    todo("Notification plist left unchanged; %s not reloaded" % NOTIFY_JOB)

    # Wait for Langfuse to answer through the tunnel.
    for _ in range(20):
        version = langfuse_version(url)
        if version:
            if not job_running(TUNNEL_JOB):
                warn("Something answered at %s, though launchd job %s does not report running yet" % (url, TUNNEL_JOB))
            ok("%s answers: Langfuse %s" % (url, version))
            return True
        time.sleep(1)
    bad("Still nothing at %s. Last lines of %s:" % (url, tilde(TUNNEL_LOG)), record=False)
    for row in (read_text(TUNNEL_LOG) or "").splitlines()[-5:]:
        note(row)
    return False


# ---------------------------------------------------------------- agents

def agent_version(key):
    if not shutil.which(key):
        return None
    rc, stdout, _ = run_capture([key, "--version"], timeout=15)
    if rc != 0:
        return None
    m = re.search(r"\d+(?:\.\d+)+", stdout or "")
    return m.group(0) if m else "installed"


def _marketplace_matches(entry, expected_repo):
    # Check whether a Claude marketplace entry matches the expected GitHub repo/source.
    if not isinstance(entry, dict):
        return True
    candidates = []
    for k in ("source", "repo", "repository", "url"):
        v = entry.get(k)
        if isinstance(v, str) and v.strip():
            candidates.append(v.strip())
        elif isinstance(v, dict):
            for sub in ("repo", "url", "path", "source"):
                sv = v.get(sub)
                if isinstance(sv, str) and sv.strip():
                    candidates.append(sv.strip())
    if not candidates:
        return True
    norm_expected = expected_repo.lower().rstrip("/")
    for c in candidates:
        lc = c.lower().rstrip("/")
        if lc.endswith(".git"):
            lc = lc[:-4]
        if lc == norm_expected or lc.endswith("/" + norm_expected):
            return True
    return False


def _claude_secret_is_sensitive(conf):
    # Return False only if schema metadata explicitly declares LANGFUSE_SECRET_KEY non-sensitive.
    if not isinstance(conf, dict):
        return True
    for key in ("schema", "options", "userConfig", "fields"):
        section = conf.get(key)
        if isinstance(section, dict) and "LANGFUSE_SECRET_KEY" in section:
            meta = section["LANGFUSE_SECRET_KEY"]
            if isinstance(meta, dict) and "sensitive" in meta:
                return bool(meta["sensitive"])
        elif isinstance(section, list):
            for item in section:
                if isinstance(item, dict) and item.get("name") == "LANGFUSE_SECRET_KEY" and "sensitive" in item:
                    return bool(item["sensitive"])
    return True


def claude_status():
    marketplaces = json_output(["claude", "plugin", "marketplace", "list", "--json"])
    plugins = json_output(["claude", "plugin", "list", "--json"])
    if not isinstance(marketplaces, list) or not isinstance(plugins, list):
        return {
            "error": "Could not query claude plugins (CLI failed or returned invalid JSON)",
            "marketplace": False,
            "marketplace_conflict": False,
            "installed": False,
            "enabled": False,
            "values": {},
            "configured": [],
            "secret_sensitive": True,
        }
    mkt = next((m for m in marketplaces if isinstance(m, dict) and m.get("name") == CLAUDE_MARKETPLACE_NAME), None)
    mkt_conflict = mkt is not None and not _marketplace_matches(mkt, CLAUDE_MARKETPLACE)
    plugin = next((p for p in plugins if isinstance(p, dict) and p.get("id") == CLAUDE_PLUGIN), None)
    conf = {}
    if plugin is not None:
        raw_conf = json_output(["claude", "plugin", "configure", CLAUDE_PLUGIN, "--json"])
        if isinstance(raw_conf, dict):
            conf = raw_conf
    return {
        "error": None,
        "marketplace": mkt is not None and not mkt_conflict,
        "marketplace_conflict": mkt_conflict,
        "installed": plugin is not None,
        "enabled": bool(plugin and plugin.get("enabled")),
        "values": conf.get("inputs") if isinstance(conf.get("inputs"), dict) else {},
        "configured": conf.get("configured") if isinstance(conf.get("configured"), list) else [],
        "secret_sensitive": _claude_secret_is_sensitive(conf),
    }


def setup_claude(s):
    st = claude_status()
    if st["error"]:
        bad(st["error"], 2)
        return False
    if st["marketplace_conflict"]:
        bad("Marketplace %s already exists with a different source. Review with 'claude plugin marketplace list'." %
            CLAUDE_MARKETPLACE_NAME, 2)
        return False

    # Preview changes if the plugin is already configured.
    existing_values = st["values"]
    existing_configured = set(st["configured"])
    already_configured = bool(existing_configured & {"LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL"})

    values = {
        "LANGFUSE_PUBLIC_KEY": s["public_key"],
        "LANGFUSE_SECRET_KEY": s["secret_key"],
        "LANGFUSE_BASE_URL": s["url"],
        "LANGFUSE_USER_ID": s["user_id"],
    }
    cur_max = existing_values.get("CC_LANGFUSE_MAX_CHARS")
    if cur_max in (None, ""):
        values["CC_LANGFUSE_MAX_CHARS"] = "200000"
    elif str(cur_max) == "20000":
        if confirm("Raise Claude CC_LANGFUSE_MAX_CHARS from 20000 to 200000?", False, 2):
            values["CC_LANGFUSE_MAX_CHARS"] = "200000"

    if already_configured:
        note("Claude Code plugin settings to apply:", 2)
        note("  LANGFUSE_BASE_URL: %s -> %s" % (existing_values.get("LANGFUSE_BASE_URL") or "(unset)", s["url"]), 2)
        note("  LANGFUSE_USER_ID: %s -> %s" % (existing_values.get("LANGFUSE_USER_ID") or "(unset)", s["user_id"]), 2)
        note("  LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY: will be updated (secret hidden)", 2)
        if "CC_LANGFUSE_MAX_CHARS" in values:
            note("  CC_LANGFUSE_MAX_CHARS: %s -> %s" % (cur_max or "(default)", values["CC_LANGFUSE_MAX_CHARS"]), 2)
        if not confirm("Update Claude Code plugin settings?", True, 2):
            todo("Claude Code settings left unchanged", 2)
            return False

    note("Note: Environment (%s) is not a Claude plugin setting and applies to Codex/Antigravity only." % s["environment"], 2)

    # Add the Langfuse marketplace and install the plugin.
    if not st["marketplace"] and not run(["claude", "plugin", "marketplace", "add", CLAUDE_MARKETPLACE]):
        bad("Could not add the marketplace %s" % CLAUDE_MARKETPLACE, 2)
        return False
    if not st["installed"]:
        if not run(["claude", "plugin", "install", CLAUDE_PLUGIN]):
            bad("Could not install %s" % CLAUDE_PLUGIN, 2)
            return False
    elif not st["enabled"] and not run(["claude", "plugin", "enable", CLAUDE_PLUGIN]):
        bad("Could not enable %s" % CLAUDE_PLUGIN, 2)
        return False
    ok("Plugin %s installed" % CLAUDE_PLUGIN, 2)

    # Re-check schema sensitivity after installation before passing secret over stdin.
    post = claude_status()
    if not post["secret_sensitive"]:
        bad("Refusing to send LANGFUSE_SECRET_KEY: plugin schema does not mark it sensitive", 2)
        return False

    # Save the plugin settings. The secret key goes to the keychain.
    if run(["claude", "plugin", "configure", CLAUDE_PLUGIN, "--values-stdin"], json.dumps(values)):
        ok("Settings saved (secret key in the keychain)", 2)
    else:
        bad("Could not save the plugin settings", 2)
        return False
    if not shutil.which("uv"):
        if shutil.which("python3"):
            note("uv not found; the Claude plugin can fall back to python3 (install uv for faster startup)", 2)
        else:
            todo("Install uv (or python3): the Claude plugin runs with it", 2)
    return True


def toml_tables(text):
    # Split a config.toml into {table name: lines}, handling both [table] and [[array]] headers.
    tables, name = {"": []}, ""
    for row in text.splitlines():
        m = re.match(r"\s*\[\[([^\[\]]+)\]\]\s*(#.*)?$", row)
        if m:
            name = "[[" + m.group(1).strip() + "]]"
            tables.setdefault(name, [])
            continue
        m = re.match(r"\s*\[([^\[\]]+)\]\s*(#.*)?$", row)
        if m:
            name = m.group(1).strip()
            tables.setdefault(name, [])
        else:
            tables[name].append(row)
    return tables


def _split_toml_key_path(raw):
    # Split a TOML key path like 'plugins."a.b"' or "plugins.'a.b'" into segment strings.
    parts, cur, quote, i = [], [], None, 0
    while i < len(raw):
        ch = raw[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(raw):
                cur.append(raw[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == ".":
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        i += 1
    parts.append("".join(cur).strip())
    return [p for p in parts if p]


def _parse_toml_scalar(val):
    # Strip trailing comment outside quotes, then parse basic TOML scalars.
    in_q = None
    out = []
    i = 0
    while i < len(val):
        ch = val[i]
        if in_q:
            if ch == "\\" and in_q == '"' and i + 1 < len(val):
                out.append(ch + val[i + 1])
                i += 2
                continue
            if ch == in_q:
                in_q = None
            out.append(ch)
        else:
            if ch == "#":
                break
            if ch in ('"', "'"):
                in_q = ch
            out.append(ch)
        i += 1
    s = "".join(out).strip()
    if s == "true":
        return True
    if s == "false":
        return False
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return json.loads(s)
        except ValueError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    return s


def parse_toml(text):
    # Parse TOML using stdlib tomllib when available, with a fallback for Python 3.9/3.10.
    if not text or not text.strip():
        return {}
    if tomllib is not None:
        try:
            return tomllib.loads(text)
        except ValueError:
            return None
    root = {}
    cur = root
    for row in text.splitlines():
        stripped = row.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m_arr = re.match(r"^\[\[([^\[\]]+)\]\]\s*(#.*)?$", stripped)
        if m_arr:
            keys = _split_toml_key_path(m_arr.group(1))
            node = root
            for k in keys[:-1]:
                node = node.setdefault(k, {})
            arr = node.setdefault(keys[-1], [])
            if isinstance(arr, list):
                item = {}
                arr.append(item)
                cur = item
            continue
        m_tbl = re.match(r"^\[([^\[\]]+)\]\s*(#.*)?$", stripped)
        if m_tbl:
            keys = _split_toml_key_path(m_tbl.group(1))
            node = root
            for k in keys:
                if not isinstance(node.get(k), dict):
                    node[k] = {}
                node = node[k]
            cur = node
            continue
        if "=" in stripped:
            k_raw, v_raw = stripped.split("=", 1)
            keys = _split_toml_key_path(k_raw.strip())
            if not keys:
                continue
            node = cur
            for k in keys[:-1]:
                if not isinstance(node.get(k), dict):
                    node[k] = {}
                node = node[k]
            node[keys[-1]] = _parse_toml_scalar(v_raw)
    return root


def toml_is_true(tables, table, key):
    return any(re.match(r"\s*%s\s*=\s*true\s*(#.*)?$" % re.escape(key), row) for row in tables.get(table, []))


def codex_hook_trusted(tables_or_parsed):
    # Accepts either parsed TOML dict or legacy toml_tables() dict.
    if isinstance(tables_or_parsed, dict) and isinstance(tables_or_parsed.get("hooks"), dict):
        state = tables_or_parsed.get("hooks", {}).get("state")
        if isinstance(state, dict):
            prefix = CODEX_PLUGIN + ":"
            for name, entry in state.items():
                if isinstance(name, str) and name.startswith(prefix) and isinstance(entry, dict):
                    th = entry.get("trusted_hash")
                    if isinstance(th, str) and th.strip() and entry.get("enabled") is not False:
                        return True
        return False
    prefix = 'hooks.state."%s:' % CODEX_PLUGIN
    for name, rows in tables_or_parsed.items():
        if not name.startswith(prefix):
            continue
        has_hash = any(re.match(r'\s*trusted_hash\s*=\s*"[^"]+"', r) for r in rows)
        disabled = any(re.match(r"\s*enabled\s*=\s*false\s*(#.*)?$", r) for r in rows)
        if has_hash and not disabled:
            return True
    return False


def node_major():
    m = re.match(r"v(\d+)", output(["node", "--version"]) or "")
    return int(m.group(1)) if m else None


def _codex_home_mismatch():
    return os.path.realpath(CODEX_DIR) != os.path.realpath(os.path.join(HOME, ".codex"))


def _codex_marketplace_matches(entry):
    # Codex stores the GitHub shorthand as the full Git URL after installation.
    if not isinstance(entry, dict) or entry.get("source_type", "git") != "git":
        return False
    source = _nonempty_str(entry.get("source"))
    if not source:
        return False
    source = source.rstrip("/").lower().removesuffix(".git")
    return source in (CODEX_MARKETPLACE, "https://github.com/" + CODEX_MARKETPLACE)


def _require_codex_endpoint_pin(base_url, level=1):
    # The plugin overlays repository settings on global credentials, then applies the environment.
    expected, _, err = normalize_url(base_url)
    if err:
        bad("Invalid Codex base URL (%s)" % err, level)
        return False
    pinned, _, _ = normalize_url(os.environ.get("LANGFUSE_CODEX_BASE_URL"))
    if pinned != expected:
        bad("LANGFUSE_CODEX_BASE_URL is missing, invalid or different from the selected URL.", level)
        note("A repository could redirect Codex traces and API keys. Set this in your shell profile", level)
        note("and every Codex launcher, then restart them and rerun the installer.", level)
        note("export LANGFUSE_CODEX_BASE_URL=%s" % shlex.quote(expected), level)
        return False
    ok("Codex endpoint pinned in this environment", level)
    return True


def codex_status():
    cfg_toml_path = os.path.join(CODEX_DIR, "config.toml")
    toml_state, toml_text, toml_err = read_text_state(cfg_toml_path)
    parsed = parse_toml(toml_text or "") if toml_state == "ok" else {}
    toml_invalid = toml_state == "ok" and parsed is None
    if parsed is None:
        parsed = {}

    marketplaces = parsed.get("marketplaces") if isinstance(parsed.get("marketplaces"), dict) else {}
    mkt = marketplaces.get(CODEX_MARKETPLACE_NAME)
    mkt_conflict = mkt is not None and not _codex_marketplace_matches(mkt)

    plugins = parsed.get("plugins") if isinstance(parsed.get("plugins"), dict) else {}
    plugin_entry = plugins.get(CODEX_PLUGIN)
    installed = isinstance(plugin_entry, dict) and plugin_entry.get("enabled") is True

    features = output(["codex", "features", "list"])
    hooks_enabled = False
    if features is not None:
        hooks_enabled = any(re.match(r"hooks\s+\S+\s+true\s*$", row) for row in features.splitlines())
    elif isinstance(parsed.get("features"), dict):
        hooks_enabled = parsed["features"].get("hooks") is True

    cfg_state, cfg_data, cfg_err = read_json_state(CODEX_CONFIG)
    return {
        "toml_error": toml_err or ("invalid TOML in %s" % tilde(cfg_toml_path) if toml_invalid else None),
        "marketplace": mkt is not None and not mkt_conflict,
        "marketplace_conflict": mkt_conflict,
        "installed": installed,
        "hooks": hooks_enabled,
        "features_ok": features is not None,
        "trusted": codex_hook_trusted(parsed),
        "config": cfg_data,
        "config_state": cfg_state,
        "config_error": cfg_err,
        "codex_home_mismatch": _codex_home_mismatch(),
    }


def setup_codex(s):
    st = codex_status()
    if st["toml_error"]:
        bad(st["toml_error"], 2)
        return False
    if st["marketplace_conflict"]:
        bad("Marketplace %s in %s points to a different source." % (
            CODEX_MARKETPLACE_NAME, tilde(os.path.join(CODEX_DIR, "config.toml"))), 2)
        return False
    if st["codex_home_mismatch"]:
        warn("CODEX_HOME is %s, but codex-observability-plugin 0.4.3 reads ~/.codex/langfuse.json." % tilde(CODEX_DIR), 2)

    if not _require_codex_endpoint_pin(s["url"], 2):
        return False

    # Confirm and write ~/.codex/langfuse.json BEFORE installing/enabling so a declined write activates nothing.
    if not write_langfuse_json(CODEX_CONFIG, s, {"tags": AGENTS["codex"]["tags"]}):
        todo("Codex plugin not activated because %s was not updated" % tilde(CODEX_CONFIG), 2)
        return False

    # Add the Langfuse marketplace and install the plugin.
    if not st["marketplace"] and not run(["codex", "plugin", "marketplace", "add", CODEX_MARKETPLACE]):
        bad("Could not add the marketplace %s" % CODEX_MARKETPLACE, 2)
        return False
    if not st["installed"] and not run(["codex", "plugin", "add", CODEX_PLUGIN]):
        bad("Could not install %s" % CODEX_PLUGIN, 2)
        return False
    ok("Plugin %s installed" % CODEX_PLUGIN, 2)

    # Turn on Codex hooks.
    if not st["hooks"] and not run(["codex", "features", "enable", "hooks"]):
        bad("Could not turn on Codex hooks", 2)
        return False
    ok("Hooks turned on", 2)

    if (node_major() or 0) < 22:
        todo("Install Node 22 or later: the plugin runs with it", 2)
    if not shutil.which("npm"):
        todo("Install npm (bundled with Node 22+): the Codex plugin may need it", 2)
    if st["trusted"]:
        ok("Hook trusted in Codex", 2)
    else:
        todo("Open codex, run /hooks and trust the Langfuse hook", 2)
    return True


def version_key(version):
    return tuple(int(x) if x.isdigit() else 0 for x in (version or "0").split("."))


def _agy_plugin_files_match(repo_dir, installed_dir):
    # Compare key plugin files between repo and installed copy when both exist.
    if not os.path.isdir(installed_dir):
        return True
    for rel in ("plugin.json", "hooks.json", os.path.join("hooks", "langfuse_agy.py")):
        a = os.path.join(repo_dir, rel)
        b = os.path.join(installed_dir, rel)
        if os.path.isfile(a):
            if not os.path.isfile(b):
                return False
            try:
                with open(a, "rb") as fa, open(b, "rb") as fb:
                    if fa.read() != fb.read():
                        return False
            except OSError:
                return False
    return True


def agy_status():
    plugins = json_output(["agy", "plugin", "list", "--json"])
    cli_error = None if isinstance(plugins, list) else "Could not query agy plugins (CLI failed or returned invalid JSON)"
    plugin = next((p for p in (plugins or []) if isinstance(p, dict) and p.get("name") == AGY_PLUGIN), None)
    manifest_state, manifest, manifest_err = read_json_state(os.path.join(AGY_PLUGIN_DIR, "plugin.json"))
    repo_version = _nonempty_str(manifest.get("version")) if manifest_state == "ok" else None
    cfg_state, cfg_data, cfg_err = read_json_state(AGY_CONFIG)
    have = _nonempty_str(plugin.get("version")) if plugin else None
    installed_dir = (plugin.get("path") or plugin.get("dir")) if isinstance(plugin, dict) else None
    if not isinstance(installed_dir, str) or not os.path.isdir(installed_dir):
        installed_dir = AGY_INSTALLED_DIR
    files_match = _agy_plugin_files_match(AGY_PLUGIN_DIR, installed_dir) if (have and have == repo_version) else True
    return {
        "error": cli_error,
        "version": have,
        "enabled": bool(plugin and plugin.get("enabled")),
        "repo_version": repo_version,
        "manifest_error": manifest_err or ("missing version in plugin.json" if not repo_version else None),
        "files_match": files_match,
        "config": cfg_data,
        "config_state": cfg_state,
        "config_error": cfg_err,
    }


def setup_agy(s):
    st = agy_status()
    if st["error"]:
        bad(st["error"], 2)
        return False
    if st["manifest_error"]:
        bad("Bundled Antigravity plugin is unusable (%s): %s" % (tilde(AGY_PLUGIN_DIR), st["manifest_error"]), 2)
        return False

    # Write/confirm ~/.gemini/langfuse.json BEFORE installing/enabling so a declined write activates nothing.
    if not write_langfuse_json(AGY_CONFIG, s, {"tags": AGENTS["agy"]["tags"], "max_chars": 100000}):
        todo("Antigravity plugin not activated because %s was not updated" % tilde(AGY_CONFIG), 2)
        return False

    have, repo = st["version"], st["repo_version"]
    installed_now = False
    # Install the plugin from this repo.
    if have == repo and st["files_match"]:
        ok("Plugin %s %s installed" % (AGY_PLUGIN, have), 2)
    elif have == repo and not st["files_match"]:
        if confirm("Installed plugin %s %s differs from this repo. Reinstall from this repo?" % (AGY_PLUGIN, have), True, 2):
            if not run(["agy", "plugin", "install", AGY_PLUGIN_DIR]):
                bad("Could not install %s" % AGY_PLUGIN, 2)
                return False
            installed_now = True
            ok("Plugin %s %s reinstalled" % (AGY_PLUGIN, repo), 2)
        else:
            todo("Kept the installed plugin %s" % have, 2)
    elif have is None or confirm("Replace the installed plugin %s with %s from this repo?" % (have, repo),
                                 version_key(repo) > version_key(have), 2):
        if not run(["agy", "plugin", "install", AGY_PLUGIN_DIR]):
            bad("Could not install %s" % AGY_PLUGIN, 2)
            return False
        installed_now = True
        ok("Plugin %s %s installed" % (AGY_PLUGIN, repo), 2)
    else:
        todo("Kept the installed plugin %s" % have, 2)

    # Confirm the plugin is enabled after installation.
    post = agy_status() if installed_now else st
    if not post["enabled"]:
        if not run(["agy", "plugin", "enable", AGY_PLUGIN]):
            bad("Could not enable %s" % AGY_PLUGIN, 2)
            return False
    return True


SETUP = {"claude": setup_claude, "codex": setup_codex, "agy": setup_agy}


# ---------------------------------------------------------------- rules for runs one agent starts from another

def _sanitize_tags(raw, fallback):
    if isinstance(raw, str):
        items = [t.strip() for t in raw.split(",") if t.strip()]
    elif isinstance(raw, list):
        items = [t.strip() for t in raw if isinstance(t, str) and t.strip()]
    else:
        items = []
    cleaned = []
    for tag in items:
        if any(ord(c) < 32 or ord(c) == 127 for c in tag) or "```" in tag:
            continue
        cleaned.append(tag)
    return cleaned or list(fallback)


def child_tags(agent):
    if agent == "codex":
        return _sanitize_tags(read_json(CODEX_CONFIG).get("tags"), AGENTS["codex"]["tags"])
    if agent == "agy":
        return _sanitize_tags(read_json(AGY_CONFIG).get("tags"), AGENTS["agy"]["tags"])
    return list(AGENTS["claude"]["tags"])


def _quote_sh_value(value):
    quoted = shlex.quote(value)
    return quoted if quoted.startswith("'") else "'%s'" % quoted


def render_rule(caller, children):
    # Build the instructions block for one agent's global instructions file.
    agent = AGENTS[caller]
    if caller == "claude":
        meta = '"{\\"initiator\\":\\"claude-code\\",\\"claude_session\\":\\"$CLAUDE_CODE_SESSION_ID\\"}"'
    else:
        meta = "'%s'" % json.dumps({"initiator": agent["initiator"]}, separators=(",", ":"))
    lines = [RULE_START, "## Tag runs you start in other coding agents", "",
             "When you start another coding agent from the shell, set these variables "
             "so its Langfuse trace shows that you started it:", "", "```sh"]
    for child in children:
        tags = ",".join(list(child_tags(child)) + ["initiator:" + agent["short"]])
        quoted_tags = _quote_sh_value(tags)
        if child == "codex":
            lines += ["LANGFUSE_CODEX_TAGS=%s \\" % quoted_tags, "LANGFUSE_CODEX_METADATA=%s \\" % meta, "codex exec ...", ""]
        elif child == "agy":
            lines += ["LANGFUSE_AGY_TAGS=%s \\" % quoted_tags, "LANGFUSE_AGY_METADATA=%s \\" % meta, 'agy -p "..."', ""]
        else:
            lines += ["CC_LANGFUSE_TRACE_TAGS=%s \\" % quoted_tags, 'claude -p "..."', ""]
    lines[-1] = "```"
    if "codex" in children:
        lines += ["", "Do not use `codex exec --ephemeral`: those runs are not traced."]
    return "\n".join(lines + [RULE_END]) + "\n"


def upsert_rule(text, rule):
    # Replace the block between the markers, or append it. Reject malformed markers.
    starts = text.count(RULE_START)
    ends = text.count(RULE_END)
    if (starts, ends) not in ((0, 0), (1, 1)):
        raise ValueError("Malformed tagging rule markers (found %d start and %d end markers)" % (starts, ends))
    start, end = text.find(RULE_START), text.find(RULE_END)
    if starts == 1:
        if end <= start:
            raise ValueError("Malformed tagging rule markers (end marker appears before start marker)")
        rest = text[end + len(RULE_END):]
        return text[:start] + rule + (rest[1:] if rest.startswith("\n") else rest)
    if not text.strip():
        return rule
    return text.rstrip("\n") + "\n\n" + rule


def has_own_rule(text):
    # Look for a tagging rule written outside the markers.
    start, end = text.find(RULE_START), text.find(RULE_END)
    if start != -1 and end > start:
        text = text[:start] + text[end + len(RULE_END):]
    return any(var in text for var in RULE_VARS)


# ---------------------------------------------------------------- steps

def step_url(found):
    # Ask for the Langfuse URL and check that it answers.
    step("Langfuse URL")
    while True:
        raw = ask("Base URL", found.get("url") or DEFAULT_URL)
        url, parsed, err = normalize_url(raw)
        if err:
            bad("Enter a valid URL such as %s (%s)" % (DEFAULT_URL, err), record=False)
            continue
        if parsed.scheme == "http" and not is_loopback_host(parsed.hostname):
            warn("Plain HTTP to remote host %s sends API keys and traces unencrypted." % parsed.hostname)
            if not confirm("Use plain HTTP to %s anyway?" % parsed.hostname, False):
                continue
        version = langfuse_version(url)
        if version:
            ok("%s answers: Langfuse %s" % (url, version))
            return url
        bad("Nothing answers at %s" % url, record=False)
        # Offer the SSH tunnel for a localhost URL.
        if is_loopback_host(parsed.hostname) and parsed.port and sys.platform == "darwin":
            if confirm("Set up an SSH tunnel to your server?", True):
                if setup_tunnel(url, parsed.port):
                    return url
                continue
        if confirm("Use this URL anyway?", False):
            return url


def step_keys(url, found):
    # Ask for the API keys and check them against Langfuse.
    step("API keys")
    public_key, secret_key = found.get("public_key"), found.get("secret_key")
    key_url = found.get("key_url")
    if public_key and secret_key:
        if key_url == url:
            if not confirm("Use the key pair from %s (%s…)?" % (found["source"], public_key[:14]), True):
                public_key = secret_key = None
        else:
            origin = key_url or "an unknown URL"
            warn("The saved key pair in %s was configured for %s, not %s." % (found["source"], origin, url))
            if not confirm("Reuse that key pair against %s?" % url, False):
                public_key = secret_key = None
    while True:
        if not public_key or not secret_key:
            note("Langfuse UI → your project → Settings → API keys")
            public_key = ask("Public key")
            secret_key = ask_secret("Secret key (hidden)")
            if not public_key or not secret_key:
                bad("Both public key and secret key are required", record=False)
                public_key = secret_key = None
                continue
        try:
            ok("Key pair accepted: project %s" % project_name(url, public_key, secret_key))
            break
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                bad("Langfuse refused the key pair (HTTP %d)" % e.code, record=False)
            else:
                bad("Unexpected HTTP %d from %s/api/public/projects" % (e.code, url), record=False)
        except NETWORK_ERRORS as e:
            bad("Could not check the key pair: %s" % e, record=False)
            if confirm("Keep it unchecked?", False):
                break
        public_key = secret_key = None
    user_id = ask("User ID", found.get("user_id") or getpass.getuser())
    environment = ask("Environment", found.get("environment") or DEFAULT_ENVIRONMENT)
    return {"url": url, "public_key": public_key, "secret_key": secret_key,
            "user_id": user_id, "environment": environment}


def step_agents(s):
    # Let the user pick the agents, then set up each one. Return (succeeded, failed).
    step("Agents")
    note("Traces sent to %s include prompts, tool arguments and command outputs (which may contain secrets)." % s["url"])
    items = []
    for key, agent in AGENTS.items():
        version = agent_version(key)
        items.append({"key": key, "label": agent["name"], "detail": version or "not installed",
                      "available": bool(version), "checked": bool(version)})
    if not any(i["available"] for i in items):
        bad("None of claude, codex or agy is installed")
        return [], ["none"]
    chosen = checklist("Which agents should send traces?", items)
    if not chosen:
        todo("No agents selected")
        return [], []
    succeeded, failed = [], []
    for key in chosen:
        print("  " + paint(AGENTS[key]["name"], "1"))
        if SETUP[key](s):
            succeeded.append(key)
        else:
            failed.append(key)
    return succeeded, failed


def step_rules(chosen):
    # Add the tagging rule to each chosen agent's global instructions.
    if len(chosen) < 2:
        return
    step("Runs that one agent starts from another")
    note("A rule in each agent's global instructions tags the runs it starts in the others:")
    for key in chosen:
        note("  " + tilde(AGENTS[key]["rules"]))
    if not confirm("Add it?", False):
        return
    for caller in chosen:
        path = AGENTS[caller]["rules"]
        state, text, err = read_text_state(path)
        if state == "error":
            bad("Could not read %s: %s" % (tilde(path), err))
            continue
        text = text or ""
        if has_own_rule(text):
            todo("%s already has a tagging rule of its own; left unchanged" % tilde(path))
            continue
        try:
            updated = upsert_rule(text, render_rule(caller, [c for c in chosen if c != caller]))
        except ValueError as e:
            bad("%s: %s; left unchanged" % (tilde(path), e))
            continue
        write_file(path, updated, level=1, preview_new=True)


def step_check(s, succeeded):
    # Send an API probe trace and say what to do next. Return True if probe succeeded or was skipped.
    step("Check")
    probe_ok = True
    if confirm('Send an API probe trace named "install check" to %s?' % s["url"], True):
        try:
            trace_id = send_test_trace(s)
            ok("API probe accepted (trace %s). See it at %s" % (trace_id, s["url"]))
        except NETWORK_ERRORS as e:
            bad("Langfuse did not accept the test trace: %s" % e)
            probe_ok = False
    if succeeded:
        todo("Run a prompt in each configured agent (%s) to verify its hook end-to-end." %
             ", ".join(AGENTS[k]["name"] for k in succeeded))
    note("Run ./install.py --check at any time to inspect what is set up.")
    return probe_ok


# ---------------------------------------------------------------- --check

def _check_secret_perms(path, level=1):
    # Report overly broad permissions on a credential file and its .bak without modifying them.
    for target in (path, path + ".bak"):
        if not os.path.exists(target):
            continue
        try:
            mode = stat.S_IMODE(os.lstat(target).st_mode)
        except OSError:
            continue
        if mode & 0o077:
            bad("%s has broad permissions (%04o); run chmod 600 %s" % (tilde(target), mode, tilde(target)), level)


def _check_endpoint_and_keys(agent_label, source_label, raw_url, pk, sk, reachability_cache):
    norm_url, parsed, err = normalize_url(raw_url)
    if err:
        bad("%s has an invalid base_url (%s)" % (source_label, err))
        return
    if parsed.scheme == "http" and not is_loopback_host(parsed.hostname):
        warn("%s uses plain HTTP to remote host %s" % (source_label, parsed.hostname))
    already_checked = norm_url in reachability_cache
    if not already_checked:
        reachability_cache[norm_url] = langfuse_version(norm_url)
    version = reachability_cache[norm_url]
    if not version:
        if not already_checked:
            bad("Nothing answers at %s (configured in %s)" % (norm_url, source_label))
        else:
            note("Skipping key check for %s: %s did not answer" % (source_label, norm_url))
        return
    if pk and sk:
        try:
            proj = project_name(norm_url, pk, sk)
            ok("Key pair in %s accepted by %s: project %s" % (source_label, norm_url, proj))
        except urllib.error.HTTPError as e:
            bad("Key pair in %s refused by %s (HTTP %d)" % (source_label, norm_url, e.code))
        except NETWORK_ERRORS as e:
            bad("Could not verify key pair in %s against %s: %s" % (source_label, norm_url, e))


def check():
    FAILURES.clear()
    claude = claude_status() if shutil.which("claude") else None
    codex = codex_status() if shutil.which("codex") else None
    agy = agy_status() if shutil.which("agy") else None

    # Collect distinct valid configured URLs (each normalized) without cross-binding keys.
    configured_urls = []

    def add_url(raw):
        norm, _, err = normalize_url(raw)
        if not err and norm not in configured_urls:
            configured_urls.append(norm)

    if codex and codex["config_state"] == "ok" and codex["config"].get("enabled") is True:
        add_url(codex["config"].get("base_url"))
    if agy and agy["config_state"] == "ok" and agy["config"].get("enabled", True):
        add_url(agy["config"].get("base_url"))
    if claude and not claude["error"] and claude["installed"]:
        add_url(claude["values"].get("LANGFUSE_BASE_URL"))

    # Check Langfuse reachability for each configured URL (or DEFAULT_URL if none configured yet).
    heading("Langfuse")
    reachability = {}
    targets = configured_urls or [DEFAULT_URL]
    for target_url in targets:
        version = langfuse_version(target_url)
        reachability[target_url] = version
        flag(version, "%s answers: Langfuse %s" % (target_url, version), "Nothing answers at %s" % target_url)

    # Check the tunnel, if it was set up.
    if os.path.exists(os.path.join(LAUNCH_AGENTS, TUNNEL_JOB + ".plist")):
        heading("Tunnel")
        flag(job_running(TUNNEL_JOB), "launchd job %s running" % TUNNEL_JOB,
             "launchd job %s not running (log: %s)" % (TUNNEL_JOB, tilde(TUNNEL_LOG)))

    configured_agents = 0

    # Check Claude Code.
    heading("Claude Code")
    if claude is None:
        note("not installed")
    elif claude["error"]:
        bad(claude["error"])
    elif not claude["installed"] and not claude["configured"]:
        note("not configured (skipped)")
    else:
        configured_agents += 1
        if claude["marketplace_conflict"]:
            bad("Marketplace %s points to an unexpected source" % CLAUDE_MARKETPLACE_NAME)
        flag(claude["installed"] and claude["enabled"], "Plugin %s installed" % CLAUDE_PLUGIN,
             "Plugin %s not installed or disabled" % CLAUDE_PLUGIN)
        raw_base = claude["values"].get("LANGFUSE_BASE_URL") or ""
        norm_base, parsed_base, base_err = normalize_url(raw_base)
        if base_err:
            bad("Base URL is invalid (%r: %s)" % (raw_base, base_err))
        else:
            ok("Base URL %s" % norm_base)
            if parsed_base.scheme == "http" and not is_loopback_host(parsed_base.hostname):
                warn("Claude Code uses plain HTTP to remote host %s" % parsed_base.hostname)
        has_keys = {"LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"} <= set(claude["configured"])
        flag(has_keys, "Key pair configured (secret in keychain; not verified by --check)", "Key pair not set")
        if shutil.which("uv"):
            ok("uv found")
        elif shutil.which("python3"):
            note("uv not found (Claude plugin can fall back to python3)")
        else:
            bad("Neither uv nor python3 found: the plugin needs one to run")

    # Check Codex.
    heading("Codex")
    if codex is None:
        note("not installed")
    else:
        cfg = codex["config"]
        cfg_state = codex["config_state"]
        if not codex["installed"] and cfg_state == "missing":
            note("not configured (skipped)")
        else:
            configured_agents += 1
            if codex["toml_error"]:
                bad(codex["toml_error"])
            if codex["marketplace_conflict"]:
                bad("Marketplace %s points to an unexpected source" % CODEX_MARKETPLACE_NAME)
            if codex["codex_home_mismatch"]:
                warn("CODEX_HOME is %s, but codex-observability-plugin 0.4.3 reads ~/.codex/langfuse.json" %
                     tilde(CODEX_DIR))
            flag(codex["installed"], "Plugin %s installed" % CODEX_PLUGIN, "Plugin %s not installed" % CODEX_PLUGIN)
            flag(codex["hooks"], "Hooks turned on", "Hooks turned off")
            if cfg_state == "malformed":
                bad("%s is not valid JSON (%s)" % (tilde(CODEX_CONFIG), codex["config_error"]))
            elif cfg_state == "error":
                bad("Could not read %s (%s)" % (tilde(CODEX_CONFIG), codex["config_error"]))
            else:
                _check_secret_perms(CODEX_CONFIG)
                pk = _nonempty_str(cfg.get("public_key"))
                sk = _nonempty_str(cfg.get("secret_key"))
                enabled = cfg.get("enabled") is True
                flag(bool(pk and sk and enabled),
                     "%s enabled with a key pair" % tilde(CODEX_CONFIG),
                     "%s missing, disabled (enabled must be true), or without keys" % tilde(CODEX_CONFIG))
                if enabled and _require_codex_endpoint_pin(cfg.get("base_url")):
                    _check_endpoint_and_keys("Codex", tilde(CODEX_CONFIG), cfg.get("base_url"), pk, sk, reachability)
            flag(codex["trusted"], "Hook trusted", "Hook not trusted yet: open codex and run /hooks")
            node = node_major()
            flag((node or 0) >= 22, "Node %s" % node, "Node 22 or later needed, found %s" % (node or "none"))
            if not shutil.which("npm"):
                warn("npm not found on PATH")

    # Check the Antigravity CLI.
    heading("Antigravity CLI")
    if agy is None:
        note("not installed")
    elif agy["error"]:
        bad(agy["error"])
    else:
        cfg = agy["config"]
        cfg_state = agy["config_state"]
        have, repo = agy["version"], agy["repo_version"]
        if not have and cfg_state == "missing":
            note("not configured (skipped)")
        else:
            configured_agents += 1
            extra = ""
            if have and repo and have != repo:
                extra = " (this repo has %s)" % repo
            elif have and repo and not agy["files_match"]:
                extra = " (installed files differ from this repo)"
            flag(bool(have and agy["enabled"]), "Plugin %s %s installed%s" % (AGY_PLUGIN, have, extra),
                 "Plugin %s not installed or disabled" % AGY_PLUGIN)
            if cfg_state == "malformed":
                bad("%s is not valid JSON (%s)" % (tilde(AGY_CONFIG), agy["config_error"]))
            elif cfg_state == "error":
                bad("Could not read %s (%s)" % (tilde(AGY_CONFIG), agy["config_error"]))
            else:
                _check_secret_perms(AGY_CONFIG)
                pk = _nonempty_str(cfg.get("public_key"))
                sk = _nonempty_str(cfg.get("secret_key"))
                enabled = cfg.get("enabled", True) is not False
                flag(bool(pk and sk and enabled),
                     "%s enabled with a key pair" % tilde(AGY_CONFIG),
                     "%s missing, off, or without keys" % tilde(AGY_CONFIG))
                if enabled:
                    _check_endpoint_and_keys("Antigravity CLI", tilde(AGY_CONFIG), cfg.get("base_url"), pk, sk, reachability)

    # Show which instructions files have a tagging rule.
    heading("Rules for runs one agent starts from another")
    for key, agent in AGENTS.items():
        if shutil.which(key):
            text = read_text(agent["rules"]) or ""
            state = "rule from this script" if RULE_START in text else "own rule" if has_own_rule(text) else "no rule"
            note("%s: %s" % (tilde(agent["rules"]), state))

    print()
    if configured_agents == 0:
        bad("No agents are configured for Langfuse tracing.")
    if FAILURES:
        print("%d problem%s found." % (len(FAILURES), "" if len(FAILURES) == 1 else "s"))
        return 1
    print("All set.")
    return 0


def main():
    args = sys.argv[1:]
    if args == ["--check"]:
        sys.exit(check())
    if args:
        print(__doc__.strip())
        sys.exit(0 if args[0] in ("-h", "--help") else 2)
    sys.stdout.reconfigure(line_buffering=True)
    FAILURES.clear()
    try:
        found = existing_settings()
        url = step_url(found)
        s = step_keys(url, found)
        succeeded, failed = step_agents(s)
        step_rules(succeeded)
        probe_ok = True
        if succeeded:
            probe_ok = step_check(s, succeeded)
        if failed or not succeeded or not probe_ok or FAILURES:
            sys.exit(1)
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(130)


if __name__ == "__main__":
    main()
