# langfuse-coding-agents

Traces from Claude Code, Codex and the Antigravity CLI (`agy`) go to a self-hosted Langfuse on a VPS. The Mac reaches it through an SSH tunnel kept up by launchd. If you already run Langfuse elsewhere (or use Langfuse Cloud), skip sections 1–2 and point the base URL at your instance.

```text
Claude Code ─┐
Codex ───────┼─> localhost:3100 ── SSH tunnel ──> VPS 127.0.0.1:3100 ──> Langfuse (Docker Compose)
agy ─────────┘
```

| Agent | Exporter | Config |
|---|---|---|
| Claude Code | [langfuse/claude-observability-plugin](https://github.com/langfuse/claude-observability-plugin) | `/plugin configure` (secret goes to the macOS keychain) |
| Codex | [langfuse/codex-observability-plugin](https://github.com/langfuse/codex-observability-plugin) | `~/.codex/langfuse.json`, `<repo>/.codex/langfuse.json` |
| Antigravity CLI | [`antigravity/langfuse-tracing`](antigravity/) (this repo) | `~/.gemini/langfuse.json` |

Tested with Langfuse 4.78.0, Claude Code 2.1.340 with plugin 1.2.0, Codex CLI 0.174.0 with plugin 0.4.3, agy 1.5.26. The launchd tunnel is macOS-only. The Antigravity hook should also work on Linux (untested).

## Quick setup

Once Langfuse is running, choose the URL your agents will use. **For Codex**, add the following line to your shell profile with your actual URL. Start a new shell and make sure any IDE or other launcher that starts Codex inherits it too.

```sh
export LANGFUSE_CODEX_BASE_URL=http://localhost:3100
```

Run the installer from the repo on each machine.

```sh
./install.py
```

The script asks for the Langfuse URL. If that URL is on `localhost` and nothing answers, it offers to set up the tunnel (section 2, macOS only). It then checks your API key pair, and installs and configures the plugin for each agent you tick (sections 3–5). It can also add the rule for runs one agent starts from another, and send a test trace. Before it changes a file you already have, it shows the diff and keeps a `.bak` copy. Running it again only fixes what is missing. Codex still needs you to trust its hook in `/hooks`.

`./install.py --check` inspects what is set up without editing config files. Both setup and `--check` require the Codex URL to match the pin in the current environment when configuring or checking enabled Codex tracing. They cannot verify other running apps. The sections below are the manual steps the script automates. Requires Python 3.9+.

## 1. Server

On the VPS (Docker Engine with the Compose plugin):

```sh
mkdir -p ~/local-services/langfuse && cd ~/local-services/langfuse
# Replace main with a release tag (e.g. v4.78.0) to pin the Compose file:
curl -fL https://raw.githubusercontent.com/langfuse/langfuse/main/docker-compose.yml -o docker-compose.yml
cp docker-compose.yml docker-compose.upstream.yml
```

In `docker-compose.yml`, bind the public mappings to loopback:

| Service | Upstream | Change to |
|---|---|---|
| `langfuse-web` | `3000:3000` | `127.0.0.1:3100:3000` |
| `minio` | `9090:9000` | `127.0.0.1:9090:9000` |
| `langfuse-ai-gateway` | `${LANGFUSE_AI_GATEWAY_PORT:-3031}:${LANGFUSE_AI_GATEWAY_PORT:-3031}` | same, prefixed with `127.0.0.1:` |

Every other published port should already start with `127.0.0.1`. If host port 5432 is taken, change only the `postgres` host port (e.g. `127.0.0.1:5433:5432`). `DATABASE_URL` stays `postgres:5432`.

Copy `server/make-env.py` from this repo into that directory, then:

```sh
python3 make-env.py      # writes ./.env (mode 600), refuses to overwrite
docker compose up -d
```

`make-env.py` sets random secrets, `NEXTAUTH_URL=http://localhost:3100`, `TELEMETRY_ENABLED=false` and `LANGFUSE_IN_APP_AGENT_ENABLED=false`. Regenerating `.env` does not change the passwords of databases that are already initialized, so back it up with the volumes.

The images follow `LANGFUSE_IMAGE_TAG` (default `4`, the latest 4.x), whatever the Compose file version. To pin them, add e.g. `LANGFUSE_IMAGE_TAG=4.78.0` to `.env`.

Once the tunnel is up, open http://localhost:3100, sign up, and create an organization, a project and an API key pair. All three agents use that key pair.

## 2. Tunnel (Mac)

Use a dedicated key without a passphrase, because launchd runs ssh with `BatchMode=yes`:

```sh
ssh-keygen -t ed25519 -N '' -f ~/.ssh/vps_tunnel
```

Add `~/.ssh/vps_tunnel.pub` to `~/.ssh/authorized_keys` on the server, restricted to the two forwarded ports. `command="/bin/false"` blocks remote commands; `ssh -N` never runs it. Because `port-forwarding` re-enables both local (`-L`) and remote (`-R`) forwarding, also restrict the server account in `/etc/ssh/sshd_config` (ideally a dedicated tunnel user) with `AllowTcpForwarding local` and `AllowStreamLocalForwarding no`.

```text
restrict,command="/bin/false",port-forwarding,permitopen="127.0.0.1:3100",permitopen="127.0.0.1:9090" ssh-ed25519 AAAA...
```

The plist connects to a `Host` alias, so user, hostname and port come from `~/.ssh/config`.

```sh
HOST=my-vps    # Host alias in ~/.ssh/config
mkdir -p ~/bin && install -m 755 tunnel/vps-tunnel-notify.sh ~/bin/
for f in local.vps-tunnel local.vps-tunnel-notify; do
  sed -e "s#__HOME__#$HOME#g" -e "s#__SSH_HOST__#$HOST#g" tunnel/$f.plist > ~/Library/LaunchAgents/$f.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/$f.plist
done
```

- `local.vps-tunnel` runs `ssh -N` and forwards `127.0.0.1:3100` (UI and ingestion) and `127.0.0.1:9090` (MinIO: media uploads, exports). `KeepAlive` restarts it, and stderr goes to `~/Library/Logs/vps-tunnel.log`.
- `local.vps-tunnel-notify` runs `vps-tunnel-notify.sh` every 10 s and posts a notification when the tunnel job starts or stops running. It checks the launchd job state, not the health endpoint. The last state is kept in the user's per-boot temp dir (`$TMPDIR` / `DARWIN_USER_TEMP_DIR`), so a notification also appears after each reboot.

```sh
curl -s http://127.0.0.1:3100/api/public/health        # {"status":"OK","version":"..."}
launchctl kickstart -k gui/$(id -u)/local.vps-tunnel   # restart
launchctl bootout gui/$(id -u)/local.vps-tunnel        # unload (repeat for local.vps-tunnel-notify)
```

## 3. Claude Code

```sh
claude plugin marketplace add langfuse/claude-observability-plugin
claude plugin install langfuse-observability@langfuse-observability
```

Then in a session, run `/plugin configure langfuse-observability@langfuse-observability`:

| Setting | Value |
|---|---|
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | project key pair |
| `LANGFUSE_BASE_URL` | `http://localhost:3100` (default is Langfuse Cloud) |
| `LANGFUSE_USER_ID` | any |
| `CC_LANGFUSE_MAX_CHARS` | `200000` (default 20000) |

The plugin needs `uv`. Log: `~/.claude/state/langfuse_hook.log`. Do not also install the older manual Stop-hook script, because two exporters duplicate observations.

## 4. Codex

Before enabling the hook or adding keys, [pin the endpoint](#quick-setup) in every environment that runs Codex. Use the same URL, including any deployment path, for `LANGFUSE_CODEX_BASE_URL` and `base_url` in `~/.codex/langfuse.json`. Restart existing Codex and IDE processes after setting or changing the pin.

Plugin 0.4.3 reads global settings, then `<cwd>/.codex/langfuse.json`, then environment variables. Without the pin, a repository can redirect your global API keys and traces to another server. Setting the variable only for the installer leaves later Codex sessions exposed. If you cannot ensure a launcher passes it through, leave global tracing off and keep the keys out of the global config.

```sh
codex plugin marketplace add langfuse/codex-observability-plugin
codex plugin add tracing@codex-observability-plugin
```

Merge into `~/.codex/config.toml`:

```toml
[features]
hooks = true

[plugins."tracing@codex-observability-plugin"]
enabled = true
```

```sh
cp codex/langfuse.json.example ~/.codex/langfuse.json && chmod 600 ~/.codex/langfuse.json   # add the keys
```

Trust the hook in `/hooks`; a plugin update can ask again. The plugin needs Node 22+.

Per repo, a non-secret `<repo>/.codex/langfuse.json` adds tags and metadata (`codex/repo-langfuse.json.example`), or turns tracing off with `"enabled": false`. For debugging, set `"debug": true`.

## 5. Antigravity CLI

```sh
agy plugin install "$PWD/antigravity/langfuse-tracing"
cp antigravity/langfuse.json.example ~/.gemini/langfuse.json && chmod 600 ~/.gemini/langfuse.json   # add the keys
```

agy copies the plugin to `~/.gemini/config/plugins/langfuse-tracing`; reinstall after changing it. Details: [antigravity/README.md](antigravity/README.md).

## Runs started by another agent

When one agent starts another from the shell, pass env vars to tag the child run. To have agents do this automatically, add the rule to each tool's global instructions file:

- Claude Code: `~/.claude/CLAUDE.md`
- Codex: `~/.codex/AGENTS.md`
- Antigravity CLI: `~/.gemini/config/AGENTS.md` (or `GEMINI.md`)

The tag list replaces the config tags, so repeat them. Example for Claude Code invoking Codex or `agy` (adjust `initiator` and metadata when Codex or `agy` is the caller):

```sh
LANGFUSE_CODEX_TAGS='coding-activity,agent:codex,initiator:claude' \
LANGFUSE_CODEX_METADATA="{\"initiator\":\"claude-code\",\"claude_session\":\"$CLAUDE_CODE_SESSION_ID\"}" \
codex exec ...

LANGFUSE_AGY_TAGS='coding-activity,agent:antigravity,initiator:claude' \
LANGFUSE_AGY_METADATA="{\"initiator\":\"claude-code\",\"claude_session\":\"$CLAUDE_CODE_SESSION_ID\"}" \
agy -p "..."
```

`codex exec --ephemeral` runs are not traced, because the hook builds the trace from the saved session.

## Notes

- Traces include prompts, tool arguments, and file or command outputs, which may contain secrets from your workspace. Self-hosting over a loopback tunnel keeps them off third-party services.
- Langfuse v4 runs in events_only mode. The legacy `GET /api/public/traces` and `/api/public/sessions` return 404; ingestion is not affected.
- v4 does not upsert a re-sent span id. It adds a duplicate observation.
- VS Code extensions run hooks with VS Code's environment. If traces come from the CLI but not the extension, start VS Code from a shell where `node` 22+ and `uv` are on `PATH`.
- Back up the Postgres, ClickHouse and MinIO volumes together with `docker-compose.yml` and `.env`.

## Tests

```sh
python3 -m unittest discover -s tests                                       # install.py
cd antigravity/langfuse-tracing && python3 -m unittest discover -s tests   # Antigravity hook
```

Neither suite needs a Langfuse server or changes anything in your home directory.

## License

MIT. See [LICENSE](LICENSE).
