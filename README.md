<p align="center">
  <b>English</b> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="README.ja.md">日本語</a>
</p>

<p align="center">
  <img src="skills/token-optimizer/assets/logo.svg" alt="Token Optimizer" width="780">
</p>

<p align="center">
  <a href="https://github.com/alexgreensh/token-optimizer/releases/latest"><img src="https://badgen.net/github/release/alexgreensh/token-optimizer?label=version&color=green" alt="Latest stable version"></a>
  <a href="https://github.com/alexgreensh/token-optimizer/commits/main"><img src="https://badgen.net/github/last-commit/alexgreensh/token-optimizer?label=last%20commit" alt="Last commit"></a>
</p>
<p align="center">
  <img src="https://img.shields.io/badge/cuts%20context%20waste-3fb950" alt="Cuts context waste">
  <img src="https://img.shields.io/badge/survives%20compaction-checkpoint%20%2B%20restore-58a6ff" alt="Survives compaction">
  <img src="https://img.shields.io/badge/savings-API--equivalent%20value-2ea043" alt="Savings shown as API-equivalent value">
  <img src="https://img.shields.io/badge/live%20dashboard-tokens%20%2B%20%24%20%2B%20turns-8B5CF6?logo=chartdotjs&logoColor=white" alt="Live dashboard">
  <img src="https://img.shields.io/badge/context%20quality-live%20score-blue" alt="Live context quality score">
  <img src="https://img.shields.io/badge/tests-passing-brightgreen" alt="Tests passing">
</p>
<p align="center">
  <img src="https://img.shields.io/badge/dependencies-zero-brightgreen" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/telemetry-none-brightgreen" alt="Zero Telemetry">
  <img src="https://img.shields.io/badge/python-3.9+-blue" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-lightgrey" alt="Platform">
  <a href="https://github.com/alexgreensh/token-optimizer/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-PolyForm%20Noncommercial-blue.svg" alt="License: PolyForm Noncommercial"></a>
  <a href="https://github.com/alexgreensh/token-optimizer/stargazers"><img src="https://badgen.net/github/stars/alexgreensh/token-optimizer" alt="GitHub Stars"></a>
  <a href="https://github.com/alexgreensh/token-optimizer/commits/main"><img src="https://badgen.net/github/commits/alexgreensh/token-optimizer?label=commits" alt="Commits"></a>
  <a href="https://linkedin.com/in/alexgreensh"><img src="https://img.shields.io/badge/LinkedIn-Connect-0A66C2?logo=linkedin&logoColor=white" alt="Connect on LinkedIn"></a>
</p>
<p align="center">
  <a href="https://trendshift.io/repositories/25856?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-25856"><img src="https://trendshift.io/api/badge/repositories/25856" alt="alexgreensh/token-optimizer | Trendshift" width="250" height="55"></a>
</p>
<p align="center">
  <a href="https://github.com/sponsors/alexgreensh"><img src="https://img.shields.io/badge/%E2%99%A5%20Support%20this%20project%20to%20keep%20it%20open%20source-ea4aaa?style=for-the-badge&logo=githubsponsors&logoColor=white" alt="Support this project to keep it open source"></a>
</p>

<h2 align="center">Cut the tokens you waste. Keep the work you'd lose.</h2>

<p align="center"><em>It runs automatically in the background. You keep working as usual. Run the audit when you want the full picture.</em></p>

<p align="center">
  <a href="https://alexgreensh.github.io/token-optimizer/"><img src="https://img.shields.io/badge/%F0%9F%93%96%20Read%20the%20Docs-alexgreensh.github.io%2Ftoken--optimizer-e85329?style=for-the-badge&logoColor=white" alt="Read the documentation"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/start/quickstart/"><img src="https://img.shields.io/badge/Quickstart-2%20minutes-3fb950?style=for-the-badge" alt="Quickstart in 2 minutes"></a>
</p>

## The 30-Second Version

Token Optimizer cuts the tokens your AI coding assistant wastes, keeps your work alive across sessions and compactions, and shows you where every dollar went on a live dashboard. **Most of it runs automatically. You install it, run the audit once, and the hooks do the rest.**

**Why not just use Headroom or RTK?** They compress command output, which covers 15-25% of your context. Token Optimizer covers that plus the other 75%: bloated configs, unused skills, stale memory, compaction loss, model misrouting, behavioral waste. Savings are cache-safe and counted on eligible sessions, in API-equivalent dollars: on a flat plan that is capacity, not cash back. Some rows are estimates, and they are labeled. The dashboard updates after every session, automatically.

Works on the AI coding tools below, with a [Devin output-filter beta](https://github.com/alexgreensh/token-optimizer/blob/main/devin/README.md) (manual skill, or `install.sh --devin --auto` for automatic compression):

<p align="center">
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/claude-code/"><img src="skills/token-optimizer/assets/platforms/claude-code.svg" width="96" alt="Claude Code"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/codex/"><img src="skills/token-optimizer/assets/platforms/codex.svg" width="96" alt="Codex"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/opencode/"><img src="skills/token-optimizer/assets/platforms/opencode.svg" width="96" alt="OpenCode"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/openclaw/"><img src="skills/token-optimizer/assets/platforms/openclaw.svg" width="96" alt="OpenClaw"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/hermes/"><img src="skills/token-optimizer/assets/platforms/hermes.svg" width="96" alt="Hermes"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/copilot/"><img src="skills/token-optimizer/assets/platforms/copilot.svg" width="96" alt="GitHub Copilot"></a>
  <picture><source media="(max-width: 767px)" srcset="skills/token-optimizer/assets/platforms/row-break-none.svg"><img src="skills/token-optimizer/assets/platforms/row-break.svg" alt=""></picture>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/pi/"><img src="skills/token-optimizer/assets/platforms/pi.svg" width="96" alt="Pi Coding Agent"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/cursor/"><img src="skills/token-optimizer/assets/platforms/cursor.svg" width="96" alt="Cursor"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/antigravity/"><img src="skills/token-optimizer/assets/platforms/antigravity.svg" width="96" alt="Google Antigravity (beta)"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/grok/"><img src="skills/token-optimizer/assets/platforms/grok.svg" width="96" alt="Grok Build (beta)"></a>
  <a href="https://alexgreensh.github.io/token-optimizer/platforms/devin/"><img src="skills/token-optimizer/assets/platforms/devin.svg" width="96" alt="Devin (beta)"></a>
</p>

## What You Get

**Runs automatically, every session, you do nothing:**

- 🔄 **Smart Compaction**: checkpoints before auto-compact, and afterwards only the rules and checks the summary left out
- 🗄️ **Session Continuity**: pick up earlier work when you ask for it, cold-resume, checkpoint scoring
- 📦 **Active Compression**: 9 features, all on by default (delta diffs, skeletons, bash/search compression, lean-output nudges, quality nudges, loop detection, activity mode, decision extraction)
- 📊 **Quality Scoring**: 7 signals, real-time, letter grades S–F
- 🗃️ **Session Database**: SQLite, 15 tables, full audit trail, no telemetry
- 🔍 **Progressive Disclosure**: large outputs archived, expand on demand
- 🧠 **Context Intel Digest**: short summaries of large tool outputs, kept in the checkpoint
- 🔀 **Model Routing Nudges**: steers to the right tier for the task

**When you ask for it:**

- 🩺 `/token-optimizer`: full audit with guided fixes
- 📈 `/token-coach`: 30-day trend analysis with specific fixes
- ⚡ `quick`: 10-second health check
- `/token-optimizer:next` lists what to change and the estimated monthly dollars of each, with a total that counts each dollar once
- `/token-optimizer:apply-safe` previews safe changes for your approval
- 🎯 `route`: the model and effort this task actually needs, before you spend
- 🔧 `doctor`: installation check
- 💰 `savings`: dollar savings report
- 📊 `pilot-report`: weekly Slack-ready savings report
- 📋 `report`: per-component token breakdown
- 🌐 `dashboard`: open the full dashboard
- 📝 `memory-review`: MEMORY.md structural audit
- 📂 `expand`: retrieve archived tool result
- 🔙 `resume-lean`: reopen a cold session

Install, run `/token-optimizer` once, everything else runs automatically.

## A Status Bar Inside the Claude Desktop App

<p align="center">
  <a href="https://token-optimizer.dev/media/token-optimizer-desktop-status-bar.mp4"><img src="https://raw.githubusercontent.com/alexgreensh/token-optimizer/main/docs-site/public/media/token-optimizer-desktop-status-bar.gif" alt="The Token Optimizer status bar inside the Claude desktop app: Clawd reacts to the session while quality, context, cache and usage limits update live" width="720"></a>
  <br><sub>A 30-second preview. <a href="https://token-optimizer.dev/media/token-optimizer-desktop-status-bar.mp4">Watch the full film with sound</a> (50 seconds).</sub>
</p>

Claude Code now lets a plugin add its own piece of interface, called a mod. Token Optimizer uses one to put your session's health right above the prompt: a quality grade, how full the context is, how long the cache stays warm, and both usage limits. One plain sentence tells you what needs attention, and one button fixes it. Clawd, the small orange mascot, acts out what the session is doing, so you can tell at a glance whether Claude is reading, editing, waiting for your OK, or done.

It comes with the plugin, nothing extra to install. [Everything the bar does](#desktop-status-bar).

## Install

**Claude Code (recommended):**

```
/plugin marketplace add alexgreensh/token-optimizer
/plugin install token-optimizer@alexgreensh-token-optimizer
```

Then in Claude Code: `/token-optimizer`

> **Enable auto-update after installing.** Claude Code ships third-party marketplaces with auto-update off by default. `/plugin` → **Marketplaces** tab → select `alexgreensh-token-optimizer` → **Enable auto-update**. One-time, 10 seconds.
>
> After install, run `/token-optimizer` once to set up hooks. From there, everything runs automatically: compression, checkpoints, quality scoring, dashboard updates. You don't need to run any command again unless you want an audit.

> **Claude Code cloud sessions (claude.ai/code).** Cloud sessions load no plugins, not yours and not ones a repo enables, so the commands above don't reach them. Paste one setup script into your cloud environment instead and every session in it, any repo, runs the real Token Optimizer:
>
> 1. Run `python3 measure.py cloud-setup-script` (or ask Claude for "the Token Optimizer cloud setup script").
> 2. Paste the output into claude.ai/code → your environment → **Setup script**.
>
> The script fetches the `@alexgreensh/token-optimizer` npm package (the plugin itself, same version), checks its sha512 before running anything, and wires the same hooks as `hooks/hooks.json` into the VM. Nothing is committed to your repos, and it never fails your setup. State lives in the VM, so each cloud session starts fresh. [Details](https://alexgreensh.github.io/token-optimizer/install/claude-code-cloud/)

<details>
<summary><b>Other platforms and install methods</b></summary>

**Codex:**
```bash
codex plugin marketplace add alexgreensh/token-optimizer
```
Then in the Codex TUI: `/plugins` and install Token Optimizer. See [`docs/codex.md`](docs/codex.md).

**OpenCode V2:** add `token-optimizer-opencode` to the `plugins` array in your `opencode.json` (V1 1.18.29+ uses `plugin`):
```jsonc
{ "$schema": "https://opencode.ai/config.json", "plugins": ["token-optimizer-opencode"] }
```
See [`opencode/README.md`](opencode/README.md).

**OpenClaw:**
```bash
openclaw plugins install github:alexgreensh/token-optimizer
```
See [`openclaw/README.md`](openclaw/README.md).

**Hermes:**
```bash
git clone https://github.com/alexgreensh/token-optimizer.git
token-optimizer/install.sh --hermes
```
Terminal output compression, cheaper re-reads, loop warnings, checkpoints that survive compaction, prior-session hints, and the dashboard, through Hermes's own plugin hooks. See [`hermes/README.md`](hermes/README.md).

**Pi Coding Agent:**
```bash
pi install git:github.com/alexgreensh/token-optimizer
```
Then run `/token-optimizer enable` to opt in. Native model costs are reported on the active branch; local tool archives and continuity markers require separate opt-in. See [`pi/README.md`](pi/README.md) for commands, privacy, update, uninstall, and limits.

**GitHub Copilot:**
```bash
git clone --depth 1 https://github.com/alexgreensh/token-optimizer.git
cd token-optimizer
bash install.sh --copilot
```
See [`docs/copilot.md`](docs/copilot.md).

**Cursor:**
```bash
git clone --depth 1 https://github.com/alexgreensh/token-optimizer.git
cd token-optimizer
bash install.sh --cursor
```
See [`docs/cursor.md`](docs/cursor.md).

**Google Antigravity:**
```bash
git clone --depth 1 https://github.com/alexgreensh/token-optimizer.git
cd token-optimizer
bash install.sh --antigravity
```
See [`docs/antigravity.md`](docs/antigravity.md).

**Grok Build (beta, contract-only):**
```bash
git clone --depth 1 https://github.com/alexgreensh/token-optimizer.git
cd token-optimizer
bash install.sh --grok
```
See [`docs/grok.md`](docs/grok.md).

**macOS/Linux script install (alternative to plugin):**
```bash
tmp="$(mktemp -d)"
release_json="$(curl -fsSL https://api.github.com/repos/alexgreensh/token-optimizer/releases/latest)"
tag="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])' <<<"$release_json")"
git clone --branch "$tag" --depth 1 https://github.com/alexgreensh/token-optimizer.git ~/.claude/token-optimizer
bash ~/.claude/token-optimizer/install.sh
rm -rf "$tmp"
```

**Windows users:** Use the plugin install only. Do not run `install.sh` on Windows. If you hit `EBUSY` errors, close all Claude Code and Git Bash windows, kill lingering `git.exe` processes, delete `C:\Users\<you>\.claude\token-optimizer` and `C:\Users\<you>\.claude\plugins\marketplaces\alexgreensh-token-optimizer`, then retry.

**If `install.sh` fails with `$'\r': command not found`** (a clone made before LF line endings were enforced converted the script to CRLF), strip the carriage returns once and re-run — the repo now ships a `.gitattributes` that prevents this on fresh clones:
```bash
sed -i 's/\r$//' ~/.claude/token-optimizer/install.sh
# already have the repo? re-normalize line endings in place:
git -C ~/.claude/token-optimizer add --renormalize . && git -C ~/.claude/token-optimizer checkout -- .
```

</details>

<details>
<summary>Uninstall</summary>

Token Optimizer is additive and reversible. Every runtime has a clean uninstall
that removes only what we installed, leaving your own hooks, config, and session
data intact. Full per-runtime steps live in **[docs/uninstall.md](docs/uninstall.md)**.

Quickest path (Claude Code plugin install):

```
/plugin uninstall token-optimizer@alexgreensh-token-optimizer
```

</details>

## How It's Different

Most token tools compress command output. That covers 15-25% of your context. The other 75% goes untouched.

**Compression coverage.** Headroom, RTK, and JFrog Boost compress bash and command output. Token Optimizer compresses eight surfaces of the output stack. Status: 🟢 supported, 🟡 partial, 🔴 not supported.

| Compression surface | Token Optimizer | Headroom | RTK | Boost |
|---|---|---|---|---|
| **Bash / command output** (git, tests, lint, build, logs) | 🟢 89 built-in allowlist entries and 25 registered output handlers; 564 → 115 tokens on a pytest run | 🟢 SmartCrusher, CodeCompressor, Kompress-v2 | 🟢 100+ filters | 🟢 Command-aware filters |
| **Search / grep output** | 🟢 Top hits plus a count; 500 lines → 20 | 🔴 | 🔴 | — |
| **Tabular / JSON output** (jq, yq, csvtool, mlr) | 🟢 Value-preserving columnar | 🟢 SmartCrusher | 🔴 | — |
| **File re-reads, delta mode** | 🟢 Diff only; 2,000-token re-read → ~50 | 🔴 | 🔴 | — |
| **File re-reads, structure map** | 🟢 Skeleton of signatures and imports; 720KB → 250 tokens | 🔴 | 🔴 | — |
| **Large tool results** (over 4K chars) | 🟢 Archived to disk, expandable on demand | 🔴 | 🔴 | — |
| **Model output verbosity** | 🟢 Lean-output nudge, cache-safe (savings estimated, not metered) | 🔴 | 🔴 | 🔴 |
| **Structural context** (configs, skills, MCP, memory) | 🟢 Per-component audit, each source scored | 🔴 | 🔴 | 🔴 |

RTK and Boost reach the first surface. Headroom reaches the first and the third. Token Optimizer covers all eight, then keeps going into what happens around compression:

- **Three kinds of waste, not one.** Structural (bloated configs, unused skills, stale memory), runtime (verbose output, re-reads), and behavioral (model misrouting, cache expiry, retry loops). [How each works →](https://alexgreensh.github.io/token-optimizer/features/active-compression/)
- **Your work survives compaction.** Token Optimizer saves a checkpoint before every auto-compact. In Claude Code, only rules and checks the summary left out come back afterwards.
- **Measures whether it helped.** Before/after token deltas, dollar savings across four pricing tiers, quality scores that track degradation. Not just "we compressed stuff."
- **Zero baseline overhead.** External process, no always-on instructions in your context, no MCP server, no dependencies, no telemetry.

<p align="center">
  <img src="skills/token-optimizer/assets/automated-flow.svg" alt="How Token Optimizer works automatically every session" width="900">
</p>

These ten rows are the ones where Token Optimizer is the only 🟢 in the row: what survives beyond compression, and the waste no compressor looks for. Compression mechanics, cost and safety, and the two rows where we lose are behind the fold.

|  | Token Optimizer | Headroom | RTK | Boost | context-mode | `/context` |
|---|---|---|---|---|---|---|
| Session continuity | 🟢 Progressive checkpoints before compaction, missing rules restored after, earlier work on request, cold-resume | 🔴 | 🔴 | — | 🟡 Session guide only | 🔴 |
| Structural waste audit | 🟢 Deep per-component (CLAUDE.md, skills, MCP, memory) | 🔴 | 🔴 | 🔴 | 🔴 | 🟡 Summary only |
| CLAUDE.md and MEMORY.md health | 🟢 8 auditors + attention-curve scoring | 🔴 | 🔴 | 🔴 | 🔴 | 🔴 |
| Model routing and behavioral coaching | 🟢 12 detectors, subagent cost breakdown, anti-patterns | 🔴 | 🔴 | — | 🔴 | 🟡 Basic suggestions |
| Historical trend analysis | 🟢 30-day trends, quality/cost/cache/duration correlation, model-switch detection | 🔴 | 🔴 | — | 🔴 | 🔴 |
| Context quality scoring | 🟢 7-signal quality score with grades | 🔴 | 🔴 | — | 🔴 | 🟡 Capacity % only |
| Loop and spin detection | 🟢 Catches behavioral loops before they burn | 🔴 | 🔴 | — | 🔴 | 🔴 |
| Measures if compression helped | 🟢 Local telemetry, before/after tokens, dollar savings | 🔴 | 🟡 `rtk gain` (token counts only) | 🟡 `boost report`, vendor-side | 🔴 | 🔴 |
| Fleet-level cross-agent analysis | 🟢 | 🔴 | 🔴 | — | 🔴 | 🔴 |

<details>
<summary><b>Show the remaining 13 rows</b> (compression mechanics; cost, safety and reach; tuning, proof and install)</summary>

|  | Token Optimizer | Headroom | RTK | Boost | context-mode | `/context` |
|---|---|---|---|---|---|---|
| No command rewriting required | 🟢 Hook-wired, fires automatically | 🟢 Transparent proxy | 🟢 Hook-based rewrite | 🟢 `boost init` wires supported agents; terminal use can be prefixed | 🟡 Automatic on hook-capable platforms | N/A Native command |
| Full original recoverable | 🟢 Raw archived before compression, `expand` retrieves it; failures never compressed | 🟢 Reversible retrieval | 🟡 Full output saved on command failure | 🟢 Vendor documents command-output recovery | — | N/A Does not compress |
| Register a custom command filter | 🟢 Custom TOML filters (`command-filters.toml`, additive + exclude, safety-gated) | — | 🟢 Custom TOML filters | 🟢 TOML filters | — | N/A |
| User-tunable configuration | 🟢 137 code-referenced `TOKEN_OPTIMIZER_*` names, explicitly split into user-facing and internal controls; additive allowlist; `.contextignore` | 🟢 Documented configuration | 🟢 `config.toml` and environment controls | 🟢 Filter TOML | 🟢 Documented configuration | N/A |
| Cache-safe | 🟢 Never modifies existing context prefix | 🟡 Proxy mode rewrites in-flight | 🟢 Pre-shell only | 🟢 Pre-shell only | 🟡 MCP overhead | 🟢 |
| Zero baseline context overhead | 🟢 External process, no context injection | 🔴 Injects instructions | 🟢 Shell-level only | 🟢 Shell-level only | 🔴 MCP server overhead | 🟢 Native |
| Zero runtime dependencies | 🟢 Pure stdlib (Python/TypeScript) | 🟡 Python + Rust + optional model | 🟢 Single Rust binary | 🟢 Single binary | 🟡 SQLite adapter required | 🟢 N/A |
| Zero telemetry | 🟢 No telemetry; local measurement | 🟡 `HEADROOM_TELEMETRY` opt-in, off by default | 🟡 Opt-in | 🔴 Collects commands invoked, command arguments, exit codes, duration, CI attributes, IP | 🟡 Varies | 🟢 |
| Multi-platform | 🟢 Claude Code, VS Code, Codex, OpenClaw, OpenCode, Hermes, Copilot, Cursor, Antigravity; Cowork experimental (unverified on a live build) | 🟢 Claude Code, Cursor, Codex, Aider, Copilot | 🟢 15 integrations | 🟡 Cursor, Claude Code, Copilot, Codex CLI | 🟢 17 integrations | 🔴 Claude Code only |
| Per-task model and effort advice | 🟢 `route` sizes the task before you spend | — | — | — | — | — |
| Keep-Warm (cache TTL refresh) | 🟢 On inside a daily dollar limit, after a notice; manual desktop refresh | 🔴 | 🔴 | — | 🔴 | 🔴 |
| End-to-end task-outcome benchmark | 🟡 Controlled A/B on 7 real tasks (output tokens) + measured real-session with/without savings; pass-rate study not yet run | — | — | 🟢 Vendor reports Terminal-Bench 2.0 with the same pass rate and ~12% lower cost | — | N/A |
| Signed and checksum-verified install | 🟢 `CHECKSUMS.sha256` per release, verified at install, CI-enforced | — | — | 🔴 Installer verifies neither a checksum nor a signature | — | N/A |

</details>
An em dash means the capability was not verified from first-party material in the 2026-07-26 source audit (Boost's first-party material re-verified 2026-08-26); it is not a claim that the capability is absent. This page scores command-output compression only; JFrog Boost's separately-shipped BoostGraph, a local code-map its agent queries on request, is a different capability and out of scope here. Boost's "pre-shell" and "shell-level" cells are sourced from its documented wrapper form (`boost <command>`); the mechanism `boost init` uses to wire an agent is not described in its first-party material. Token Optimizer's compression claims are tested against real sessions and a 91-fixture suite you can run yourself. **[Full benchmark methodology and results →](BENCHMARK.md)** Compaction timing now has a separate, session-grouped evaluator for advisory precision, future context need, and checkpoint/cold-resume coverage. **[Run the compaction timing evaluator →](docs/evals/README.md)**

<p align="center">
  <a href="https://alexgreensh.github.io/token-optimizer/reference/comparison/"><img src="https://img.shields.io/badge/Read%20the%20official%20full%20comparison-in%20our%20docs-0b7285?style=for-the-badge" alt="Read the official full comparison page in our documentation"></a>
</p>

## The Dashboard

![Token Optimizer Dashboard](skills/token-optimizer/assets/dashboard-demo.gif)

One HTML page, auto-regenerates after every session via the SessionEnd hook, no manual trigger needed. The bookmarkable URL `http://localhost:24842/token-optimizer` is opt-in: it only works after you run `python3 skills/token-optimizer/scripts/measure.py setup-daemon` to start the local server. Until then, open the file path that `measure.py dashboard --user` prints on the `  Dashboard: ` line.

Per-turn token breakdowns, cost across four pricing tiers, cache analysis with TTL mix and hit rate, quality scores overlaid on every session, subagent cost breakdown, savings tracker with metered and estimated tiers kept apart. Zero setup after install. [Full dashboard docs →](https://alexgreensh.github.io/token-optimizer/features/dashboard/)

## What It Saves

**About $597.72 in all-in API-rate-equivalent value, a priced subtotal for the 30-day snapshot ending 2026-11-01.** The components keep their evidence labels:

- **Logged actions: $78.59.** Metered token changes across 4,945 events, valued at API rates.
- **Model routing: $422.88.** Estimated comparison using a frozen pre-tool mix and fixed reference model cards.
- **Repeat reads avoided: $60.69.** Modeled from observed turns until the next real compaction, using known per-turn rates.
- **Other estimates: $35.56.** All eight estimate categories are listed in the [methodology](BENCHMARK.md), including zero-valued categories.

**Pricing is incomplete.** Unpriced repeat-read credits and debits are excluded; the complete net dollar value is unavailable. The four components add up to the total.

The same snapshot's token card shows **24.80M tokens saved** (9,831,072 metered + 14,966,284 estimated), about **8% of spent + saved**: 286.22M spent + 24.80M saved = 311.02M. Its scope is logged tokens plus MCP caps, hint-served reads, verbosity nudges and lean resumes (snapshot taken under v5.13.63 rules; checkpoint restores have since moved to the estimated tier). Modeled repeat-read tokens and routing are outside that token-card total; the dollar subtotal has the broader scope above.

<p align="center">
  <img src="skills/token-optimizer/assets/real-savings.svg" alt="Snapshot 2026-11-01: $597.72 priced API-rate-equivalent subtotal with incomplete pricing; 24.80M tokens saved, about 8% of spent plus saved. Logged actions $78.59, estimated routing $422.88, modeled rereads $60.69, other estimates $35.56." width="900">
</p>

Based on 1,644 main work sessions and 3 delegated sessions. Your dashboard computes the report from your own history; results differ. [Full methodology →](BENCHMARK.md)

<p align="center">
  <img src="skills/token-optimizer/assets/user-profiles.svg" alt="What happens inside a 1M session" width="800">
</p>

## Active Compression

Nine features that actively reduce context, all on by default, all automatic, all toggleable from the dashboard or CLI.

Under the hood, **PreToolUse hooks** intercept every Read call before it enters your context. If the file was already read, only the diff comes back. If it's a code file re-read, a structural skeleton replaces the full content. **PostToolUse hooks** compress CLI command output, archive the full original to disk, and log a compression event to SQLite. Nothing is lost, and everything is retrievable. **You do nothing. The hooks handle it all.**

![Active Compression overview](skills/token-optimizer/assets/active-compression-hero.svg)

| Feature | What it does | Savings |
|---|---|---|
| Delta Mode | Re-reads return only what changed | ~20% on re-reads |
| Structure Map | Unchanged file re-reads return a structural skeleton | ~30% (up to 99% per file) |
| Bash Compression | CLI output condensed to essentials | ~10% |
| Search Compression | grep/web results condensed to top hits + counts | ~15% |
| Lean-Output Nudges | Steers model to concise output when context fills | Estimated 10-15%; not counterfactually measured |
| Quality Nudges | Warns when context quality drops | Prevents compaction loss |
| Loop Detection | Catches retry loops before they burn tokens | Measured per loop |
| Activity Mode | Adapts compaction to your session phase | Aims to prevent decision loss |
| Decision Extraction | Asks the compaction summary to keep your decisions | Aims to prevent decision drift |

Toggle from the dashboard Manage tab, CLI (`measure.py v5 enable|disable <feature>`), or env vars. The `v5` verb is a legacy command name that controls current features.

[Read how each feature works →](https://alexgreensh.github.io/token-optimizer/features/active-compression/)

<details>
<summary><b>Per-feature details</b></summary>

### Delta Mode

When the AI re-reads a file after editing it, the Read call returns only the diff. 65%+ of Read calls in real sessions are re-reads. A 2,000-token file re-read becomes a 50-token diff.

![Delta Mode: smart re-reads](skills/token-optimizer/assets/delta-mode.svg)

Disable: `TOKEN_OPTIMIZER_READ_CACHE_DELTA=0`

### Structure Map

When Claude re-reads a code file it already saw, the Read call is blocked and replaced with a structural summary: function signatures, class hierarchies, imports. A 720KB Python file (180,000 tokens) becomes a 250-token skeleton.

Disable: `TOKEN_OPTIMIZER_READ_CACHE_MODE=shadow`

### First-Read Skeleton

As of v5.12, the target file is always served in full on the first read; optional periphery skeletons (one-hop relationships, PageRank-ordered) can come alongside the target, which is never withheld. This eliminates the re-read flip-flop that demoted cohorts under the old tripwire.

This applies to **code only**. Markdown and other prose are **not** skeletoned on first read (as of v5.11.27): a headings-only outline drops load-bearing prose, so docs always come back complete. A runtime tripwire auto-demotes a code cohort back to measure-only if its live edit-rate climbs.

The maps are off by default: they add context to every such read, and no saving from them has been measured. Turn them on with `TOKEN_OPTIMIZER_FIRST_READ_ACTIVE=1`. Disable entirely: `TOKEN_OPTIMIZER_FIRST_READ_SHADOW=0`. Both are also visible and toggleable via `measure.py v5 status` and the dashboard Manage tab.

### Bash Output Compression

Rewrites common CLI commands to return compressed summaries. Covers lint, log tails, tree, docker pull, long listings, build output, and test runners. A 564-token pytest output becomes 115 tokens.

Build and test commands (gcc, cargo, npm, make, go, mvn, and more) are compressed PostToolUse even when they are not read-only: the command already ran, so the hook collapses repetition in the captured output while preserving every distinct error line, exit status, and summary. The full original is archived behind an expand pointer.

![Bash Output Compression](skills/token-optimizer/assets/bash-compression.svg)

Disable: `TOKEN_OPTIMIZER_BASH_COMPRESS=0`

### Custom Command Filters (TOML)

You can extend the bash-compression allowlist with your own read-only commands
and exclude commands you don't want compressed, via a TOML file at
`<runtime-home>/token-optimizer/command-filters.toml` (override the path with
`TOKEN_OPTIMIZER_COMMAND_FILTERS`).

```toml
# Add a read-only command to an existing compression handler.
# handler must be one of the built-in pattern names (pytest, lint, ls, etc.).
[filters.add]
my-tests = { command = "cargo test", handler = "pytest" }
my-lint = { command = "ruff check", handler = "lint" }

# Exclude commands from compression (glob patterns supported).
[filters.exclude]
commands = ["git status", "ls -la"]
```

Custom additions are checked when loaded and again when matched. The guard rejects known destructive commands, dangerous wildcard matches, shell substitutions and redirects. Its lists are bounded, so it is not a general shell-safety proof. Built-in detection runs first, so a user `add` extends the set rather than replacing a built-in handler.

### Search Result Compression

Long grep and rg results show up to three matches per file for the first 20 files, with omissions identified. If no verified archive is available, search output stays whole.

Disable: `TOKEN_OPTIMIZER_BASH_COMPRESS=0` (search compression is part of bash compression; it has no separate switch)

### Lean-Output Nudges

At 25–74% fill, a lean-output nudge also requires session efficiency below 75. At 75–89% fill, the stronger nudge uses fill alone. At 90% or above, no nudge is injected. Savings are estimated from later output when available, not measured against an observable counterfactual. The nudge is cache-safe: it does not modify the existing prefix.

No on/off switch today (not a `v5` feature). Tune the trigger point with `TOKEN_OPTIMIZER_VERBOSITY_MIN_FILL` (default `25`).

### Quality Nudges

Watches context quality in real time. When the score drops more than 15 points or crosses below 60, an inline note enters the context. Claude sees it on the next turn and surfaces the warning or adjusts behavior. Cooldown of 5 minutes, max 3 per session.

Disable: `TOKEN_OPTIMIZER_QUALITY_NUDGES=0`

### Loop Detection

Catches the AI getting stuck on a retry loop. Compares the last 4 user messages and last 5 tool results for similarity. Fires at confidence ≥0.7, session cap of 2 notes. Savings measured from actual loop turn content.

Also catches the edit-compile-fail cycle: when the same command fails 3 times in a row with different output, a nudge suggests changing approach instead of re-running. Tunable with `TOKEN_OPTIMIZER_FAIL_STREAK_THRESHOLD` (default `3`).

Also catches inline-script repeats: when a command with a heredoc body >= 300 chars has been run 8 times in a session, a nudge suggests saving the script to a file and running that instead, so the body is not re-sent as input tokens every turn. Tunable with `TOKEN_OPTIMIZER_INLINE_SCRIPT_THRESHOLD` (default `8`).

Disable: `TOKEN_OPTIMIZER_LOOP_DETECTION=0`

### UserPromptSubmit Hook

Every prompt fires the `UserPromptSubmit` hook, which runs the per-turn work: prompt-continuity hint, verbosity steer, quality-cache warn tick, and (in remote/container/Cowork and Codex sessions) the once-per-session ensure-health, forced cache warm, and compact-restore pointer. These six subcommands share one `measure.py` import inside a single dispatcher (`hooks/userpromptsubmit_runner.py`), so one prompt spawns three processes, not eighteen. The dispatcher uses one shared deadline (18s, 2s margin under the 20s hooks.json timeout) with fair-share budgeting across subcommands, and buffers all stdout through a single emitter for controlled, host-consumable output.

Disable the entire `UserPromptSubmit` path: `TOKEN_OPTIMIZER_HOOKS_USERPROMPTSUBMIT=0`. Checked before `measure.py` is imported, so the opt-out costs zero per prompt. The other hook events (PreToolUse, PostToolUse, SessionStart, Stop, etc.) are unaffected.

### Warm Hook Worker

On macOS and Linux, a small background process keeps Python and the hook code loaded, so a hook does not start Python each time. Each hook runs in its own short-lived child and does exactly what it did before. The process starts by itself with the first hook, leaves after 30 idle minutes, and any problem with it sends the hook the ordinary way. How it works: [docs/state-machines/hook-worker.md](docs/state-machines/hook-worker.md).

Disable: `TOKEN_OPTIMIZER_HOOK_WORKER=0`, or `touch ~/.cache/token-optimizer/hook-worker/off` to switch it off for running sessions too.

### Activity Mode Detection

Classifies your session into one of five modes (code, debug, review, infra, general) using the last 10 tool calls. The mode feeds into compaction guidance so PRESERVE/DROP priorities adapt to what you're doing.

### Decision Extraction

Detects decision statements in real-time from tool outputs and stores them in the session database. At compaction time, these decisions are injected as CRITICAL DECISIONS that the compaction summary must preserve verbatim. Capped at 10 per session.

### Measuring real savings

All compression features log to a local SQLite table. Nothing leaves your machine.

```bash
python3 measure.py compression-stats --days 30
```

</details>

## The Session Database

Everything Token Optimizer measures lives in two local SQLite databases on your machine. It sends no telemetry.

<p align="center">
  <img src="skills/token-optimizer/assets/session-database-flow.svg" alt="Session database flow: tool calls compressed, archived, logged to SQLite, retrievable" width="900">
</p>

**Per-session DB** (`~/.claude/token-optimizer/snapshots/session-store/<session>.db`) holds 8 tables tracking file reads, tool outputs, command outputs, cached content, context intel events, activity log, decision log, and hint serves. WAL mode for concurrent read/write from hook processes. 50MB cap per session.

**Trends DB** (`~/.claude/token-optimizer/snapshots/trends.db`) holds 7 tables tracking session history, daily aggregates, skill/model/subagent usage, savings events, and compression events. Indexed by session UUID for O(log n) joins. This is what powers the dashboard, coach mode, and 30-day trend analysis.

Every compression event, every saving, every quality measurement is a row you can query. The dashboard is a read-only view of this data. `measure.py compression-stats` is a SQL query. Your data is your data.

## Progressive Disclosure

Large tool results (>4KB) are archived to disk and replaced with a short preview plus a retrieval pointer. The full output survives compaction. When the model needs it, it pulls the original via `expand`, with no command re-run and no lost output.

Recovery is not compressed a second time. The optimizer's own `measure.py expand <id>` command (including `--session <id>`) and known original-recovery tools pass through without a new archive, dedup replacement or re-fetch denial. Ordinary memory search and document retrieval keep their existing behavior.

This isn't just storage. The system tracks how many results were archived vs re-expanded, so you can see the net tokens that stayed collapsed. Re-expansions are netted out of the savings total, so you only count what actually stayed compressed.

```bash
python3 measure.py expand --list          # List archived tool results
python3 measure.py expand <tool-use-id>   # Retrieve a specific result
python3 measure.py expand --search <query>  # Search archived results by keyword/lineage
python3 measure.py expand <id> --lines 50:120        # Just lines 50-120 of the archive
python3 measure.py expand <id> --start 4000 --chars 2000  # A 2KB char window
python3 measure.py expand <id> --match "ERROR" --context 3  # Literal-substring context windows
```

`--match` is a literal substring (`grep -F` semantics), not a regex, and line
numbers count `\n` breaks the way `grep -n`/`sed -n` do.

`expand --search` runs a full-text search (FTS5 with a `LIKE` fallback) over
the entire archived response body — not just a prefix — plus tool name,
command, source file path, language, and archive origin. Each hit prints the
key, lineage, capture time, content hash, total length, truncation state, and
a snippet. `expand <key>` still returns the full stored output; the bounded
flags above return only the requested window, print a command for the next
window, and debit re-expansion savings only for the tokens actually returned.

Some MCP tools are *documented* to return large verbatim payloads (source fetchers, doc retrievers) where a metadata preview defeats the point. Allowlist those so their full result reaches context instead of being replaced (it's still archived, so `expand` works). Set a comma-separated list of `fnmatch` globs matched against the full tool name:

`TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_TOOLS="mcp__context7__*,*github_repository_file"`

Default is empty — nothing is exempt unless you opt a tool in.

## Session Continuity

Your work stays available across sessions and compactions, and it costs next to nothing until you need it.

When you end a session, Token Optimizer checkpoints your state to SQLite: active task, key decisions, modified files, git branch, recent reads. Ask to continue earlier work in a new session, and it scores all recent checkpoints against your prompt and brings back the one that fits best.

**What you get:**

- **Earlier work on request**: ask for it ("continue where we left off") and the best matching checkpoint comes back with its task, decisions, files and branch, fenced as RECOVERED DATA, never instructions. Hints nobody asked for are off, because Claude hardly ever used them. `TOKEN_OPTIMIZER_PRIOR_SESSION_HINTS=1` turns them on.
- **Cold-resume-lean**: reopen a stale session without paying the full transcript cost. Token Optimizer reconstructs a lean context from its checkpoint. No LLM call, no full-transcript cold-resume. Token-free reconstruction from SQLite.
- **Hint-follow estimate**: when a continuity hint surfaces file paths and the model subsequently reads one, Token Optimizer estimates an avoided exploratory search. The hint->read pair is observed; the avoided-search size is a fixed estimate, reported in the estimated tier, not the measured total.

```bash
python3 measure.py resume-lean                    # list reopenable cold sessions
python3 measure.py resume-lean <#|session_id> --print  # emit lean context block
```

A checkpoint costs no tokens while it sits on your disk. It costs something only when it is read back in.

## Smart Compaction

Auto-compact rewrites the conversation into a summary. How much useful detail survives depends on the compaction and the restore, not on a fixed percentage: the paired-window event study in `research/arxiv-2611.05306/` measured real sessions and found compaction count alone does not predict recovery quality. What Token Optimizer measures instead is what happens *after* each boundary: whether the restore was delivered, whether tool errors spike, whether the session re-reads unchanged files, repeats failed actions, or falls into loops. This release logs that evidence for calibration and shows a neutral `observing` status on every surface. Missing evidence stays unknown, and compaction count carries no quality penalty.

Token Optimizer checkpoints your session before compaction, automatically, via hooks. Claude Code then writes its own summary and keeps your last messages word for word. So in Claude Code, only the rules you stated, open requirements, errors whose fix was never confirmed and the commands and checks that ran can come back, and only when the summary and the kept messages don't have them. Everything else stays in the checkpoint. Other tools keep the longer note.

**Activity mode detection** classifies your session in real time (code, debug, review, infra, general) using the last 10 tool calls. The mode feeds into compaction guidance so PRESERVE/DROP priorities adapt to what you're doing right now, not a generic heuristic.

**Decision extraction** captures decision statements from tool outputs as they happen and stores them in the session DB. At compaction time, these are injected as CRITICAL DECISIONS the summary must preserve verbatim. Capped at 10 per session.

The checkpoint is there for the rare case: if a decision is missing after a compaction, ask for it and it comes back from the file.

<p align="center">
  <img src="skills/token-optimizer/assets/quality-nudges-loops.svg" alt="Quality Nudges and Loop Detection in action" width="800">
</p>

<details>
<summary><b>How Smart Compaction works</b></summary>

### Progressive Checkpoints

Captures session state at multiple thresholds: 20%, 35%, 50%, 65%, 80% context fill, plus quality drops below 80, 70, 50, and 40. Also snapshots before agent fan-out and after large edit batches. On restore, picks the richest eligible checkpoint.

### Context Intel Digest

The checkpoint holds a digest of the session's largest tool outputs: file paths touched, errors detected, line counts. It is generated heuristically in under 30 ms, with no LLM call. In Claude Code it stays in the checkpoint. Tools with the longer note get it after a compaction.

```bash
python3 measure.py setup-smart-compact    # checkpoint + restore hooks
```

</details>

## Output Tokens: Lean vs Verbose

Output tokens are the most expensive part of your session. They cost 5x more than input tokens on Opus and are billed per generation, not per cache read. A verbose response to a simple question burns dollars you never needed to spend.

Token Optimizer handles this with **lean-output nudges**. At 25–74% fill they also require session efficiency below 75; at 75–89% fill they use fill alone. At 90% or above no nudge is injected. Savings are estimated from later output when available.

**How it works:**

- The nudge is injected as `additionalContext`, never modifying the existing prefix, so your cache stays intact
- It only fires when context is filling up, not when you have plenty of room
- The model still thinks through the problem; it just produces a more concise visible answer
- No on/off switch today; tune the trigger point with `TOKEN_OPTIMIZER_VERBOSITY_MIN_FILL` (default `25`)

This is one of the 9 active compression features, and it's the one that saves on the output side, where tokens cost the most.

## Quality Scoring

The quality score tracks two things: **Resource Health** (how close you are to the degradation cliff) and **Session Efficiency** (whether your tokens are doing useful work). Letter grades from S to F make triage instant.

The score is a resource-pressure indicator: it reads context fill, waste and compactions, not the accuracy of any single answer. Long-context benchmarks on a separate workload show why pressure matters: MRCR falls from 93% to 76% between 256K and 1M context. The score shows when your session is heading into that range.

![Real session quality breakdown](skills/token-optimizer/assets/quality-example.svg)

The status bar shifts color as quality degrades: green, yellow, orange, red. When quality drops below 75, session duration appears as a warning. Running subagents show with their model and elapsed time.

![Status Bar Degradation](skills/token-optimizer/assets/status-bar.svg)

```bash
python3 measure.py setup-quality-bar      # one-time install
```

[Read how scoring works →](https://alexgreensh.github.io/token-optimizer/features/quality-signals/)

<details>
<summary><b>Quality score details</b></summary>

| Score | Signals | What it means |
|--------|--------|----------------|
| **Resource Health** | Context fill, absolute waste tokens | How close you are to the degradation cliff |
| **Session Efficiency** | Stale reads, bloated results, decision density, agent efficiency | Whether the session is using tokens well right now |
| **Compaction recovery** | Restore delivery, post-boundary errors, re-reads, repeats, loops (matched 20-call windows) | Whether the session actually recovered after each compaction; count alone carries no weight |

| Grade | Range | Meaning |
|-------|-------|---------|
| **S** | 90-100 | Peak efficiency |
| **A** | 80-89 | Healthy, minor optimization possible |
| **B** | 70-79 | Degradation starting |
| **C** | 55-69 | Significant waste |
| **D** | 40-54 | Serious problems |
| **F** | 0-39 | Context is rotting, immediate action needed |

**Quality bar disappeared?** Running Claude Code's `/statusline` overwrites Token Optimizer's entry. SessionStart auto-restores it. Just start a new session and it's back.

**Want it off for good?**
```bash
python3 measure.py setup-quality-bar --uninstall
```

</details>

## Desktop Status Bar

Using the Claude desktop app? The status bar comes with the Token Optimizer plugin: once it is installed, the bar appears above your prompt. Nothing extra to install.

It needs Claude Code 2.1.287 or newer and Anthropic's mods feature. Anthropic can switch mods off remotely; if that happens nothing breaks, the bar just doesn't appear. The terminal keeps its existing status line. VS Code is not supported. To hide it, add `"TOKEN_OPTIMIZER_STATUS_BAR": "0"` to the `env` block of `~/.claude/settings.json`; `"TOKEN_OPTIMIZER_STATUS_BAR_ANIMATE": "0"` keeps Clawd still, and `"TOKEN_OPTIMIZER_STATUS_BAR_SAVINGS": "0"` hides the savings figures on the bar and in the terminal status line (the dashboard and the savings figures are unchanged).

- **One sentence, one button**: the most urgent thing about your session, with at most one button to act on it.
- **Five marks**: quality grade, context fill, cache countdown, 5-hour limit and weekly limit, each with its label. Click a mark's words for its explanation.
- **The ▾ button** at the end of the buttons unfolds one more line: branch, session time, tool calls, compactions (when there are any), and when the last checkpoint was saved (any kind, or a relevant one from an earlier session).
- **The headline** shows what you have saved since install when all is calm, and the warning instead when something needs you. **Dashboard ↗**, with the buttons, opens the dashboard.
- **Clawd acts out the session**: thinking, reading, typing, subagents, waiting for your permission, writing, compacting, done, stopped, API error, cold cache, napping.
- **Clean up**: compacts with Token Optimizer's guidance.
- **Start fresh**: asks for a second click, then saves a checkpoint, clears, and hands the checkpoint to your first message.
- **Keep warm**: a manual, one-click cache refresh. It is offered only while the cache is still warm, the button never presses itself, and it uses a small amount of your usage. [Automatic keep-warm](#keep-warm) is a separate feature. Afterwards it tells you how many tokens it re-read from the cache.
- **Fits the window**: the headline sits over the five marks, which wrap onto more lines when the window is narrow, and the buttons move under them. The savings line shortens to fit; the arrow's row has it in full. `TOKEN_OPTIMIZER_STATUS_BAR_SIZE=slim` affects only the terminal status line, making it print one line.
- **Cache expiry in the terminal**: the status line shows when the prompt cache expires (`cache until 3:42p`, or minutes left when your `statusLine` sets a `refreshInterval` of 60 or less). `TOKEN_OPTIMIZER_STATUS_CACHE=0` hides it.

The cache countdown is an estimate, because Claude does not publish the exact expiry: 1 hour on Claude plans, 5 minutes on the API, measured from the session itself when possible.

## Coach Mode

```
> /token-coach
```

Tell it your goal. Get back specific, prioritized fixes with exact token savings. It reads 30 days of your session data and surfaces what no single session can show: quality drifting down, sessions getting longer, cache hit rates falling, cost per session climbing.

Every insight is grounded in your actual numbers. "Your short sessions score 68 vs 60 for long ones" hits differently than "consider shorter sessions." Coach Mode also identifies project-level optimization opportunities (skills you never use, MCP servers that load eagerly, CLAUDE.md patterns that break your cache) and teaches you how to fix them so future sessions start leaner.

[Read about Coach Mode →](https://alexgreensh.github.io/token-optimizer/features/token-coach/)

<details>
<summary><b>Coach Mode details</b></summary>

### Historical patterns detected

| Pattern | What it detects |
|---|---|
| Quality drift | Average quality dropping week over week |
| Session duration creep | Sessions getting longer, filling context faster |
| Cache degradation | Cache hit rate falling (and whether model switches cause it) |
| Grade distribution | Too many D-grade sessions piling up |
| Cost awareness | Cost per session climbing, with routing advice |
| Duration-quality correlation | Short sessions scoring higher, suggesting you break up long ones |
| Compression gap | Shadow-only savings far exceeding active compression |
| Model switching | Frequent mid-session model switches invalidating the prompt cache |

### Waste detectors

12 detectors: the 10 in the session registry (`detectors/registry.py`) and 2 separate checks that run where the content arrives, PDF ingestion in the Read hook and web search in the audit.

| Detector | What it catches |
|---|---|
| PDF/binary ingestion (separate check) | Large files consuming context (recorded only, no note to the model) |
| Web search overhead (separate check) | Too many web results dumped into context |
| Retry churn | Same tool retried 3+ times with errors |
| Tool cascade | 3+ consecutive tool errors |
| Looping | Repeated similar messages |
| Overpowered model | Opus used for simple edits |
| Weak model | Haiku on complex tasks |
| Bad decomposition | Monolithic 500+ word prompts |
| Wasteful thinking | Extended thinking >2x output for small edits |
| Output waste | Verbose responses to simple operations |
| Cache instability | CLAUDE.md patterns that break the prompt cache |
| Bash replies | A model reply after every `!bash` or slash-command output (`respondToBashCommands`) |

### Keep-Warm

Keep-Warm can refresh a paused session's one-hour cache before it expires. In Claude Code it is on by default. On API billing it has a $3.00 rolling 24-hour budget you can raise, checked before each ping; an in-flight reply can run past it, after which automatic pings pause for 24 hours. A subscription uses plan allowance, not dollars. Unless you turned it on yourself, it pings nothing until it has shown you one line saying so. Each automatic ping spends plan limits or API credits (a cache read of the whole session), at most 2 per pause, 4 per session and 8 in total per 24 hours. The open session sends it, in the terminal and the desktop app, so nothing is spent once Claude Code is closed. It covers every model with a known price. If a ping does not keep the cache, it is booked as a loss and pings stop for that session, and a second miss on the same model within a week stops that model.

```bash
python3 measure.py keepwarm-decide set off        # turn off any time
python3 measure.py keepwarm-decide set budget 3   # dollars per 24 hours; 0 is off
python3 measure.py keepwarm-report                # net savings, spend, tripwire state
```

Prefer a button? The [desktop status bar](#desktop-status-bar) has a manual **Keep warm** refresh. It is a separate one-click action and never fires unless you click it.

### Subagent prompt cache

Claude Code only. Subagents get a 5-minute prompt cache even on a subscription, so a subagent returned to after five minutes rewrites its whole prefix. On Claude Code 2.1.243+, Token Optimizer measures whether `subagentPromptCacheTtl: "1h"` would pay on your own transcripts -- at least 200 subagent requests in the last 30 days and an estimated saving of at least 1.15x the 1-hour write premium -- and **recommends** it; it never sets the key for you. The recommendation carries your numbers and the exact command, in `status`, `doctor`, `quick`, `coach`, and the audit. Anyone whose subagents run once, or too rarely, gets a neutral verdict instead. The scan reads your transcripts in a background process, never inside session start. `enable` never overrides a value you set, never fights a `CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL` or `FORCE_PROMPT_CACHING_5M` override, and `disable` is final. Under the `=1` opt-in (the only automatic write), a 14-day tripwire (needs at least 200 subagent requests, else "not enough data") reverts a Token Optimizer set if your own transcripts show the 1h write premium costing more than the rewrites it avoids, counting reuse across spawns as well as within one agent.

```bash
python3 measure.py subagent-cache status    # state, the verdict and why, the advice, estimated net
python3 measure.py subagent-cache enable    # take the recommendation, whatever the estimate says
python3 measure.py subagent-cache disable   # undo (only what Token Optimizer set; final)
TOKEN_OPTIMIZER_SUBAGENT_CACHE_1H=1           # opt in to the automatic write + tripwire
TOKEN_OPTIMIZER_SUBAGENT_CACHE_1H=0           # never: opt out permanently
```

### Usage recommendations

Claude Code only. Once a day, Token Optimizer re-measures the two settings your own history can answer -- the auto-compact window and the subagent cache lifetime -- against your last 30 days and writes one `usage_recommendations.json` record in its own data directory. The measurement runs as a detached background process (spawned at session start or when the dashboard collects its data), never inside a hook, and a partial run retries the next day. The record shows in `quick`, `doctor`, `status`, `coach`, the audit, and the dashboard's Coach view under "From your own usage". When you act on a recommendation and the measured numbers move, the record says so as a "since you changed it" win -- observational, never causal. Token Optimizer never writes either setting: every command it prints is one you run yourself.

```bash
python3 measure.py recommendations            # the daily record: state, numbers, the exact command
python3 measure.py recommendations --json     # machine-readable
python3 measure.py recommendations refresh    # re-measure now (bounded; locks against a second run)
```

### Fleet Auditor

Scans across Claude Code, Codex, and custom transcript setups to find idle burns, model misrouting, and config bloat with dollar savings per finding.

### CLAUDE.md Routing Injection

Generate model routing instructions from your actual usage data and inject them into CLAUDE.md. 48-hour staleness guard auto-removes stale advice.

```bash
python3 measure.py inject-routing --dry-run   # Preview
python3 measure.py inject-routing              # Inject
```

</details>

## FAQ

<details>
<summary><b>🔒 Can it degrade my context quality?</b></summary>

No. Structural optimization only removes genuinely unused components. Active Compression controls can be disabled with a single command or env var. The quality score tracks context pressure in real time.

</details>

<details>
<summary><b>💾 Does it break the prompt cache?</b></summary>

No. Token Optimizer never touches content already in your context. It works on new content entering your window and on the compaction boundary. Your cache prefix stays intact, which means it saves you money twice: less input per turn, and cheaper cache reads on every turn forward.

</details>

<details>
<summary><b>📡 Does it send any data anywhere?</b></summary>

No analytics, no telemetry endpoint, no product data leaves your machine unless you open the dashboard to your network with a LAN host. Measurement events are local SQLite rows you own. Keep-warm pings, when on, are ordinary requests your host sends to its model provider.

</details>

<details>
<summary><b>⚠️ Can it hurt my session?</b></summary>

No. Hooks fail open: if a Token Optimizer script errors, your command runs normally. One substitution is by design: a repeat read of an unchanged file can return a structural summary instead of the full file. Turn that off with `TOKEN_OPTIMIZER_READ_CACHE_MODE=shadow`.

</details>

<details>
<summary><b>📦 Any runtime dependencies?</b></summary>

No. Pure Python stdlib on Claude Code and Codex. TypeScript with zero runtime deps on OpenCode and OpenClaw.

</details>

<details>
<summary><b>🔐 How does install.sh verify file integrity?</b></summary>

Resolves the latest GitHub Release tag, checks out that tag, fetches CHECKSUMS.sha256 from the same release, and verifies every script file. Out-of-band verification means a compromised commit cannot swap both code and checksums simultaneously.

</details>

## All Commands

<details>
<summary><b>Show all commands</b></summary>

| Command | What it does | Docs |
|---|---|---|
| `/token-optimizer` | Full audit with 6 parallel agents, guided fixes | [→](https://alexgreensh.github.io/token-optimizer/start/quickstart/) |
| `/token-coach` | 30-day trend analysis, prioritized fixes | [→](https://alexgreensh.github.io/token-optimizer/features/token-coach/) |
| `/token-optimizer:next` | Ranked savings actions | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `/token-optimizer:apply-safe` | Preview and approve safe savings changes | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `quick` | 10-second health check | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `doctor` | Installation check, score out of 10 | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `dashboard` | Open the HTML dashboard | [→](https://alexgreensh.github.io/token-optimizer/features/dashboard/) |
| `savings` | Dollar savings report | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `report` | Per-component token breakdown | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `quality` | Context-quality analysis of live session | [→](https://alexgreensh.github.io/token-optimizer/features/quality-signals/) |
| `trends` | Skill adoption, model mix, overhead over time | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `compression-stats` | Measured savings from active compression | [→](https://alexgreensh.github.io/token-optimizer/features/active-compression/) |
| `memory-review` | MEMORY.md structural audit | [→](https://alexgreensh.github.io/token-optimizer/features/memory-health/) |
| `git-context` | Suggest files for your current diff | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `drift` | Side-by-side comparison vs your last snapshot | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `conversation` | Per-message token and cost breakdown | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `pricing-tier` | View or switch pricing tiers | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `expand` | Retrieve an archived tool result (progressive disclosure) | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |
| `resume-lean` | Reopen a cold session with token-free reconstruction | [→](https://alexgreensh.github.io/token-optimizer/reference/cli/) |

[Full CLI reference →](https://alexgreensh.github.io/token-optimizer/reference/cli/)

</details>

## License

**PolyForm Noncommercial 1.0.0**, plus a written [small business permission](LICENSE-SMALL-BUSINESS.md). Source-available.

### Personal / hobby / research / education?
Go for it. Full source, runs locally, no license purchase needed. That includes your own open-source side projects. What counts is who the work is for, not where it runs: work for your employer is your employer's use, even from home.

### Small business (fewer than 5 people AND under $20k/month revenue)?
No-cost commercial license, in writing: [LICENSE-SMALL-BUSINESS.md](LICENSE-SMALL-BUSINESS.md). Both limits apply to your **whole company** (including any parent or sister companies), not to the team or the number of people using Token Optimizer. A small team inside a larger company needs a commercial license.

### Started personal, now it's turning into a business?
Your past use is totally fine. You get 32 days after you stop qualifying to sort out a commercial license.

### Larger company / commercial use?
Contact [Alex Greenshpun](https://linkedin.com/in/alexgreensh) or me@alexgreenshpun.com. Terms are reasonable and scale with company size.

---

Created by [Alex Greenshpun](https://linkedin.com/in/alexgreensh).
