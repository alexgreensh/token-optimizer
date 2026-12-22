# Security Policy

Token Optimizer is a local-first developer tool that optimizes AI coding assistant context windows. This document describes its security architecture, data handling practices, and known limitations.

## Architecture Overview

Token Optimizer **runs on your machine** and has no hosted service; the dashboard is a local listener, and LAN access is off unless you turn it on (see PRIVACY.md for its network use). It runs as a set of Python hook scripts invoked by the host platform (Claude Code, Codex, OpenCode, Hermes) during normal tool call lifecycle events.

- **No telemetry.** No analytics, no crash reporting, no phone-home. Keep-warm pings, when on, are ordinary requests the host sends to its model provider.
- **Zero runtime dependencies.** Pure Python stdlib. No pip packages, no node_modules, no native binaries.
- **Single-user.** Designed for individual developer workstations, not multi-tenant servers.

Data flow: `Host platform tool call -> Hook event -> Token Optimizer script -> Local file write (SQLite / JSON / markdown)`

No data leaves the machine at any point in this flow.

---

## Data Handling

### What Token Optimizer Reads

- Host platform session transcripts (JSONL files) for trend analysis
- `settings.json`, `CLAUDE.md`, `MEMORY.md` for audit measurements
- Skill and MCP server directories for token inventory
- Tool call inputs/outputs passed via hook stdin
- Google Antigravity's `~/.gemini/{antigravity-cli,antigravity,antigravity-ide}/`
  conversation stores: only `gen_metadata.data`, `steps.step_type` and step
  timestamps, and a fixed set of summaries columns (`title`, `workspace_uris`,
  `killed`, `not_fully_idle`, `last_modified_time`, `nesting_depth`). Prompt
  text, tool arguments, and `trajectory_metadata_blob` are never selected.

### What Token Optimizer Writes

| Store | Contents | Retention | Path Pattern |
|-------|----------|-----------|--------------|
| trends.db (SQLite) | Per-session aggregates: token counts, model usage, cost estimates, session UUIDs, session topics (up to 120 characters, credential-redacted) | Configurable (`TOKEN_OPTIMIZER_TRENDS_RETENTION_DAYS`, default: unlimited) | `<plugin-data>/data/trends.db` |
| Report cache (SQLite) | Parsed results per transcript: counts, costs, times, names, session topics and the start of the most expensive prompts (up to 300 characters), credential-redacted; transcript paths hashed | No time limit; replaced when a transcript changes, removed by purge | `<plugin-data>/data/report-inputs.db` |
| Connector records (SQLite) | Connector and tool names, timestamps, sizes, hashed tool-call ids, hashed transcript paths; no text | Capped at 32 MB of records, oldest first | `<plugin-data>/data/connector-records-v1.db` |
| Session stores (SQLite) | File read records, content hashes, cached file content (up to 50KB/file, credential-redacted), activity log | Expires after `TOKEN_OPTIMIZER_CACHE_RETENTION_HOURS` (default: 48, 1 to 720); expired stores are removed by `measure.py read-cache-clear` | `<plugin-data>/data/session-store/<id>.db` |
| Checkpoints (Markdown + JSON) | Credential-redacted conversation context: last user message (up to 4,000 characters), last assistant message (up to 500 characters), task start and recent messages, extracted decisions, error snippets, commands run, file paths | Configurable (`TOKEN_OPTIMIZER_CHECKPOINT_RETENTION_DAYS`, default: 7 days); the newest 5 per session plus the newest of each trigger, and 400 checkpoints in total. The newest checkpoint of each session is kept past these limits until purge | `~/.claude/token-optimizer/checkpoints/` |
| Tool archives (JSON) | Credential-redacted tool output for retrieval | Configurable (`TOKEN_OPTIMIZER_ARCHIVE_RETENTION_HOURS`, default: up to 7 days); sooner past the aggregate caps of 1,000 files / 100 MiB | `<plugin-data>/data/tool-archive/` |
| Quality cache (JSON) | Per-session quality score snapshots | Configurable (`TOKEN_OPTIMIZER_QUALITY_CACHE_RETENTION_DAYS`, default: 7 days) | `~/.claude/token-optimizer/quality-cache-*.json` |
| Config (JSON) | Feature flags, consent status, pricing tier | Persistent until purge | `~/.claude/token-optimizer/config.json` |
| Savings policies and receipts (JSON) | Names of tools, connectors and skills, sizes, shortened skill and tool descriptions; no conversation text | Policies are replaced; receipts deleted after 60 days | `~/.claude/token-optimizer/{tool-loading,listing-trim,skill-bodies}.json` and `*-receipts/` |
| Skill list policy (JSON, off by default) | Skill names, copies of `settings.json` made before a change | Persistent until cleanup or purge | `<plugin-data>/data/skill-listing-policy/` |
| Dashboard restart log (JSON lines) | Times and reasons of dashboard restarts | At most 64 KB | `dashboard-restarts.jsonl` in the daemon's log folder |
| Dashboard (HTML) | Generated visualization, including session topics and credential-redacted prompt excerpts (up to 300 characters) | Regenerated on demand | `<plugin-data>/data/dashboard.html` |
| Hermes hook-delivery heartbeat (JSON) | Per-hook call counts and last-call times, Python version, 12-character hash of the Hermes home key (no path or user name) | Replaced on each write; removed by `hermes-install`, `--uninstall` and purge | `<hermes-home>/token-optimizer/hook-delivery.json` |
| Antigravity adapter (JSON) | Consent flag (R20) + capped-context restore file, under `~/.gemini/token-optimizer/` | Persistent until purge | `~/.gemini/token-optimizer/` |
| Antigravity plugin (payload) | Copied adapter modules + `hooks.json` + `plugin.json` | Removed by `antigravity-uninstall` | `~/.gemini/config/plugins/token-optimizer/` |

### What Token Optimizer Never Does

- Send your data to us or to any analytics service (keep-warm, when on, has the host send the paused session to its model provider)
- Access browser data, SSH keys, Keychain, or credentials outside the host platform directory
- Modify source code files or project content
- Execute user code or eval any content from transcripts
- Run an interpreter that fails the shared path trust check (`py_trust.py`): `hermes-doctor`'s hook-delivery probe checks every candidate (`TOKEN_OPTIMIZER_HERMES_PYTHON`, the Python next to the `hermes` launcher or named by its shebang, and its own) and reports a WARN instead of running an untrusted one. On macOS and Linux the check covers the owner and write permissions of the interpreter and of every folder from the root to it, including those reached through symlinks, and the owner of each symlink; a group-writable folder passes only when everyone in the group is you or root, or the group is root's or, on macOS, admin. On Windows it only checks that the file exists: ownership and permissions are not checked there. What protects Windows is where the doctor looks: it searches PATH without empty, relative or current-folder entries, and it refuses any interpreter or `hermes` launcher in the current folder or in a git checkout that contains it (only `TOKEN_OPTIMIZER_HERMES_PYTHON` may point there). A Python installed in a folder other accounts can write to is not detected on Windows. The probe runs in an empty private folder, so it does not import modules from the folder the doctor was started in

---

## Access Controls

### File Permissions

On macOS and Linux, files that hold text, file paths or tool output from your sessions are mode `0o600` (owner read/write only), and the checkpoint and per-session archive folders are mode `0o700`. Small bookkeeping files (timers, counters, version marks) and the shared parent folders get the system's default permissions. On Windows, Python cannot apply these POSIX modes (`os.chmod` only toggles the read-only flag), so the stores inherit the access rules of your user profile folder, which by default grants access only to your account, Administrators, and SYSTEM.

### Dashboard API Security

The optional dashboard HTTP server:

- Binds to loopback (`127.0.0.1` / `[::1]`) unless you set a LAN host, which makes it reachable from your network
- Requires `X-TO-Token` header with a per-install 32-byte cryptographically random secret (`secrets.token_urlsafe(32)`) for all state-mutating POST endpoints
- Token comparison uses `hmac.compare_digest()` (constant-time, prevents timing attacks)
- Token file stored at `<plugin-data>/data/daemon-token` with `0600` permissions
- With or without a LAN host, POST requires a local Origin header: a localhost address, or `file://` on the daemon (DNS rebinding guard)
- With or without a LAN host, POST requires a localhost Host header
- POST body capped at 64KB
- Response headers: `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Content-Security-Policy` set
- JSONL path access restricted to `~/.claude/projects/` subtree

### Consent Gate

First-run data collection requires acknowledgment. Hooks exit early (fail-open, no data collection) until the consent notice has been shown during initial session startup. Existing users who already saw the v5 welcome are automatically backfilled. Consent status can be checked and reset via `measure.py consent --show` / `--reset`.

---

## Input Validation

- **No `shell=True`** in any subprocess call across the entire codebase
- **Shell metacharacters rejected:** Commands containing `;|&$(){}><\n\r\x00` are categorically excluded from processing
- **Session IDs sanitized** to `[a-zA-Z0-9_-]` only with UUID fallback for invalid inputs
- **Path traversal guards:** All plugin data directory paths are verified to resolve inside the runtime home. Symlinks are rejected.
- **Environment variable whitelist:** Only a predefined set of safe env vars can be passed through command rewrites
- **Marketplace name validation:** Must match `[A-Za-z0-9._-]+`

---

## Credential Protection

Token Optimizer scans for and redacts 35 credential patterns before writing content to disk:

AWS access key ids and secret keys, OpenAI/Anthropic keys (`sk-...`), GitHub tokens (all 5 prefix types + fine-grained), GitLab tokens, npm tokens, Slack tokens (bot/user/app) and webhook URLs, Stripe keys (live/test/restricted), HuggingFace tokens, Bearer headers, Google API keys, Google OAuth tokens, JWTs, PEM private keys, database URIs with embedded passwords, database passwords in environment variables, HTTP basic auth and token URLs, passwords passed as command-line flags (MySQL and general, long and short), and credentials passed as URL query/fragment parameters (`?token=`, `?api_key=`, `#access_token=`, and similar; value redacted, parameter name preserved).

Credentials are replaced with `[CREDENTIAL REDACTED: <type>]` in:
- Read cache (session store SQLite)
- Tool archives (JSON)
- Checkpoints (Markdown and JSON; if redaction fails, no checkpoint is written)
- Session topics and prompt excerpts (trends.db, report-inputs.db, dashboard)

File names and paths are stored as they are, so a secret used as a file name is not redacted.

Bash compression output preserves credential-containing lines verbatim (not redacted) to ensure compressed output doesn't mangle secrets that appear in command output.

---

## Encryption

**At rest:** Token Optimizer does not encrypt local data stores. Data protection relies on filesystem permissions (`0o700` directories, `0o600` files on macOS and Linux; the user profile folder's access rules on Windows). For environments requiring encryption at rest, enable FileVault (macOS), LUKS (Linux), or BitLocker (Windows) at the OS level.

**In transit:** No telemetry is transmitted. The dashboard server uses plain HTTP and is bound to loopback (`127.0.0.1`) unless you set a LAN host. An open dashboard page loads Google Fonts and the GitHub star count over HTTPS.

---

## Data Retention and Deletion

Each data store has a configurable retention period (see Data Handling table above). Retention enforcement runs at session end and during smart compaction.

To delete all Token Optimizer data across all platforms:
```
python3 measure.py purge          # dry-run: shows what would be deleted
python3 measure.py purge --confirm  # actually delete
```

The purge command does NOT delete host platform data (transcripts, settings.json).

---

## Change Management

- All releases are git-tagged with semantic versioning
- Plugin distributed via Claude Code marketplace with automatic updates
- npm package published with Sigstore provenance attestation where available
- No hot-patching: all changes require a version bump and release

---

## Incident Response

**Email:** me@alexgreenshpun.com

- Acknowledgment within 48 hours
- Fix or mitigation within 7 days for critical issues
- Only the latest release is supported with security updates

---

## Supply Chain

- **Zero runtime dependencies** across all components (Python core, TypeScript OpenClaw plugin, VS Code extension). No `requirements.txt`, no runtime npm packages.
- **No `eval()` or `exec()`** on any content derived from user transcripts or tool output
- **No dynamic code loading** from external sources

---

## Known Scanner Findings

Security scanners (including repo-forensics) will flag the following patterns. These are documented here for transparency:

### "Config write request: modify auto-executed file" (HIGH)

Token Optimizer's skills instruct the AI assistant to modify `CLAUDE.md` and `settings.json` as part of optimization workflows (e.g., adding model routing instructions, configuring compaction settings). This is the tool's intended behavior. All such modifications go through the host platform's permission system, which requires user approval before any file write.

### "Tainted data reaches sink" (CRITICAL, false positive)

The dataflow scanner flags `os.environ.get()` values flowing into `subprocess.run()` calls. All subprocess calls use **list arguments** (never `shell=True`), and the env values set `cwd`, `capture_output`, or other kwargs, not command strings. No user-controlled input reaches a shell interpreter.

### "Potential data exfiltration" (CRITICAL, false positive)

The correlation engine flags files that read environment variables AND contain network-related code. The "network code" is the dashboard HTTP server, on `127.0.0.1` by default, and the Claude cloud kit's package lookup. Neither sends session data out.

### "Hook installation directive" (HIGH)

Token Optimizer installs hooks into the host platform's `settings.json` via the `ensure-health` command. This is part of the standard plugin installation lifecycle. Hooks are registered in the JSON hooks array, not as executable files.

---

## Limitations and Transparency

| Limitation | Mitigation |
|-----------|------------|
| No encryption at rest | Filesystem permissions (0o600 for stores with session content). Use OS-level encryption for additional protection. |
| POSIX permission modes not applied on Windows | Stores inherit the user profile folder's access rules (your account, Administrators, SYSTEM by default). Use BitLocker for encryption at rest. |
| No admin policy enforcement / MDM | Single-user local tool. Config is per-user, no org-wide lockdown. |
| No structured audit log | Functional telemetry (checkpoint events, compression events) provides partial coverage. |
| No TLS on dashboard | Loopback binding by default, so its traffic stays on the machine. With a LAN host set, it crosses your network unencrypted. |
| settings.json is user-writable | Hook registrations have no integrity verification. A local attacker with filesystem access could modify hook configuration. |
| Transcript preservation | Token Optimizer sets `cleanupPeriodDays=99999` once in settings.json to preserve transcripts for trend analysis. This is intentional and documented. You can change it, and if you remove it, it stays removed. Transcripts are the host platform's data, not Token Optimizer's. |

---

## Security Self-Assessment

Enterprise IT can generate a machine-readable security report:
```
python3 measure.py security-report        # human-readable
python3 measure.py security-report --json  # machine-readable
```

The report covers: runtime environment, data stores inventory with permissions, consent status, retention configuration, hook configuration, credential scanning coverage, dashboard security, and version information.
