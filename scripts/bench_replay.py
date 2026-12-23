"""Compare recorded tool results across two trusted Token Optimizer checkouts."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import math
import os
import re
import runpy
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path("skills/token-optimizer/scripts")
_REPO_ROOT = Path(__file__).resolve().parents[1]
# Use a single yardstick even when a candidate changes its estimator.
_TOKEN_EST_MOD = runpy.run_path(str(_REPO_ROOT / SCRIPTS / "token_estimate.py"))
estimate = _TOKEN_EST_MOD["estimate_tokens"]
size_content = _TOKEN_EST_MOD["size_content"]
estimate_billed = _TOKEN_EST_MOD["estimate_host_billed_tokens"]
estimate_image_block_tokens = _TOKEN_EST_MOD["estimate_image_block_tokens"]
estimate_pdf_pages = _TOKEN_EST_MOD["estimate_pdf_pages"]
decode_image_dimensions = _TOKEN_EST_MOD["decode_image_dimensions"]
is_media_block = _TOKEN_EST_MOD["is_media_block"]
DEFAULT_IMAGE_TOKENS = _TOKEN_EST_MOD["DEFAULT_IMAGE_TOKENS"]
DEFAULT_DOCUMENT_TOKENS = _TOKEN_EST_MOD["DEFAULT_DOCUMENT_TOKENS"]
_COMPACT_MOD = runpy.run_path(str(_REPO_ROOT / SCRIPTS / "compact_markers.py"))
_compact_boundary_id = _COMPACT_MOD["compact_boundary_id"]
_should_invalidate_for_id = _COMPACT_MOD["should_invalidate_for_id"]
try:
    from scripts import replay_vfs as _replay_vfs
except ImportError:
    _SCRIPTS_DIR = str(Path(__file__).resolve().parent)
    if _SCRIPTS_DIR not in sys.path:
        sys.path.insert(0, _SCRIPTS_DIR)
    import replay_vfs as _replay_vfs
SESSION = "045b9650-e37a-42a4-8ad4-68ba4270c352"
SAFE_KEY = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,127}")


def checked(path):
    """Reject private trees even through a symlink or case-insensitive alias."""
    path = path.resolve()
    parts = [p.casefold() for p in path.parts]
    if ".codex" in parts or any(a == ".claude" and b in ("projects", "token-optimizer")
                               for a, b in zip(parts, parts[1:])):
        raise ValueError("private path")
    return path


def exports(folder):
    for path in sorted(checked(folder).iterdir()):
        if path.is_symlink():
            if path.suffix == ".jsonl":
                raise ValueError("linked transcript")
            continue
        checked(path)
        if path.is_dir():
            yield from exports(path)
        elif path.suffix == ".jsonl" and path.is_file():
            yield path


def render(value):
    """Keep plain text verbatim, including final newlines and CRs."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(render(block) for block in value)
    if isinstance(value, dict):
        if "stdout" in value or "stderr" in value:
            return "\n".join(s for s in (value.get("stdout"), value.get("stderr")) if s)
        for key in ("text", "content", "output", "result", "filenames"):
            if key in value:
                return render(value[key])
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@dataclass
class Call:
    number: int
    key: str
    name: str
    args: dict
    result: object = None
    error: bool = False
    cwd: str = ""
    compact_before: int = 0


def blocks(row):
    content = row.get("message", {}).get("content") if isinstance(row.get("message"), dict) else None
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get("type") in ("tool_use", "tool_result"):
            yield "claude", block
    if row.get("type") == "response_item":
        yield "codex", row["payload"]


def codex_input(block):
    name = block.get("name", "")
    namespace = block.get("namespace", "")
    if namespace.startswith("mcp__") and not name.startswith("mcp__"):
        name = namespace.rstrip("_") + "__" + name
    if block["type"] == "local_shell_call":
        name, args = "shell", block["action"]
    elif block["type"] == "custom_tool_call":
        args = {"input": block.get("input", "")}
    else:
        args = block.get("arguments", {})
        if isinstance(args, str):
            args = json.loads(args or "{}")
    name = name.removeprefix("functions.")
    base_name = name.removeprefix("container.")
    if base_name in ("exec_command", "exec", "shell_command", "shell", "local_shell"):
        command = args.get("cmd")
        if command is None:
            command = args.get("command")
        if command is None:
            command = args.get("argv")
        if command is None:
            command = args.get("script", "")
        if isinstance(command, list):
            parts = [str(x) for x in command]
            flag_idx = next(
                (i for i, tok in enumerate(parts[:-1]) if tok in ("-c", "-lc", "-cl", "-ec", "-elc")),
                None,
            )
            command = parts[flag_idx + 1] if flag_idx is not None else shlex.join(parts)
        elif not isinstance(command, str):
            command = str(command or "")
        out = dict(args, command=command)
        if not out.get("workdir") and isinstance(out.get("cwd"), str) and out["cwd"]:
            out["workdir"] = out["cwd"]
        return "Bash", out
    return name, args


ORPHANS = {"results": 0, "calls": 0}


def read_run(path):
    """Join by host id while keeping the original order of overlapping events."""
    pending = {}
    events = []
    runtime = None
    number = 0
    last_cwd = ""
    compact_count = 0
    seen_cb = []
    cm_watermark = [0, 0, 0]
    with checked(path).open(encoding="utf-8-sig") as lines:
        for lineno, line in enumerate(lines, 1):
            if not line.strip():
                continue
            bid = _compact_boundary_id(line.encode("utf-8", errors="replace"), f"l{lineno}")
            if bid and _should_invalidate_for_id(bid, seen_cb, [], cm_watermark):
                seen_cb.append(bid)
                compact_count += 1
            row = json.loads(line)
            if isinstance(row, dict):
                row_cwd = row.get("cwd")
                if isinstance(row_cwd, str) and row_cwd.strip():
                    last_cwd = row_cwd.strip()
                elif row.get("type") == "session_meta" and isinstance(row.get("payload"), dict):
                    pcwd = row["payload"].get("cwd")
                    if isinstance(pcwd, str) and pcwd.strip():
                        last_cwd = pcwd.strip()
            for host, block in blocks(row):
                kind = block.get("type")
                start = kind in ("tool_use", "function_call", "custom_tool_call", "local_shell_call")
                if not start and kind not in ("tool_result", "function_call_output", "custom_tool_call_output"):
                    continue
                if runtime and runtime != host:
                    raise ValueError("mixed runtime")
                runtime = host
                key = (block.get("id" if start else "tool_use_id") if host == "claude"
                       else block.get("call_id") or block.get("id"))
                if not isinstance(key, str) or not key:
                    raise ValueError("missing id")
                if start:
                    if key in pending:
                        raise ValueError("ambiguous id")
                    name, args = ((block["name"], block.get("input", {}))
                                  if host == "claude" else codex_input(block))
                    if not isinstance(name, str) or not name or not isinstance(args, dict):
                        raise ValueError("invalid call")
                    number += 1
                    call_cwd = ""
                    if name == "Bash":
                        wd = args.get("workdir") or args.get("cwd")
                        if isinstance(wd, str) and wd.strip():
                            call_cwd = wd.strip()
                    if not call_cwd:
                        call_cwd = last_cwd
                    call = Call(number, key, name, args, cwd=call_cwd, compact_before=compact_count)
                    pending[key] = call
                else:
                    # Real logs hold results whose call was compacted away or
                    # came from a resumed parent; skip them and count them.
                    call = pending.pop(key, None)
                    if call is None:
                        ORPHANS["results"] += 1
                        continue
                    call.result = block["content" if host == "claude" else "output"]
                    call.error = bool(block.get("is_error") or block.get("isError"))
                events.append((start, call))
    if pending:
        # Interrupted calls never got a result: drop them, keep the rest.
        ORPHANS["calls"] += len(pending)
        dropped = set(id(call) for call in pending.values())
        events = [event for event in events if id(event[1]) not in dropped]
    return runtime, events


# Use the selected checkout's actual __main__ in a fresh interpreter. No shell
# parsing of commands in a transcript or in a recovery hint. These are trusted
# checkouts, but even incidental subprocess and socket use is off limits.
BOOTSTRAP = """
import os, runpy, sys
def offline(event, args):
    if event.startswith("socket.") or event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"):
        raise PermissionError("offline replay")
    if event in ("open", "os.scandir", "os.listdir", "sqlite3.connect") and args and isinstance(args[0], (str, bytes)):
        path = os.path.abspath(os.fsdecode(args[0])).replace(chr(92), "/").casefold() + "/"
        if any(t in path for t in ("/.codex/", "/.claude/projects/", "/.claude/token-optimizer/")):
            raise PermissionError("private path")
sys.addaudithook(offline)
sys.argv.pop(0)
sys.path.insert(0, os.path.dirname(sys.argv[0]))
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class Hooks:
    def __init__(self, tree, home, runtime):
        self.tree = checked(tree)
        self.home = home
        self.runtime = runtime
        self.snap = home / "state"
        self.snap.mkdir(mode=0o700)
        (home / "codex").mkdir(mode=0o700, exist_ok=True)
        (home / "claude").mkdir(mode=0o700, exist_ok=True)
        self.env = dict(HOME=str(home), USERPROFILE=str(home), TMPDIR=str(home),
                        CODEX_HOME=str(home / "codex"), CLAUDE_CONFIG_DIR=str(home / "claude"),
                        CLAUDE_PLUGIN_ROOT=str(self.tree), CLAUDE_PROJECT_DIR=str(home),
                        TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(self.snap),
                        TOKEN_OPTIMIZER_RUNTIME=runtime, PATH=os.defpath + os.pathsep + str(Path(sys.executable).parent))
        if os.name == "nt":
            self.env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        if runtime == "codex":
            self.env["TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT"] = "1"
        self.files = {}
        self.vfs = _replay_vfs.ReplayVFS(home / "vfs")
        self.transcript = home / "session.jsonl"
        self.transcript.write_text('{"type":"session_meta"}\n', encoding="utf-8")
        try:
            os.chmod(str(self.transcript), 0o600)
        except OSError:
            pass
        self.compactions_written = 0
        self.offset = 0
        self.started = set()
        self.times = defaultdict(list)

    def _sync_compactions(self, call):
        while self.compactions_written < call.compact_before:
            self.compactions_written += 1
            marker = json.dumps({
                "type": "system",
                "subtype": "compact_boundary",
                "uuid": f"cb_{self.compactions_written}",
            })
            with self.transcript.open("a", encoding="utf-8") as fh:
                fh.write(marker + "\n")

    def invoke(self, script, args, data=b""):
        program = checked(self.tree / script)
        if not program.is_relative_to(self.tree) or not program.is_file():
            raise ValueError("missing entry point")
        return subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c",
                               BOOTSTRAP, str(program), *args], env=self.env, cwd=self.home,
                              input=data, capture_output=True, timeout=60)

    def inputs(self, call, start):
        args = call.args.copy()
        # Never stat a recorded host path. Serve a per-session Virtual File System
        # reconstructed strictly from in-session Read/Write/Edit/MultiEdit/cat
        # observations, failing closed when content is unknown.
        if call.name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit"):
            if start and call.name == "Read":
                self.vfs.prepare_read(call.args, render(call.result), call.error, call.cwd)
            elif not start and not call.error:
                if call.name == "Write":
                    self.vfs.apply_write(call.args, call.cwd)
                elif call.name == "Edit":
                    self.vfs.apply_edit_call(call.args, call.cwd)
                elif call.name == "MultiEdit":
                    self.vfs.apply_multiedit_call(call.args, call.cwd)
                elif call.name == "NotebookEdit":
                    for field in ("file_path", "notebook_path"):
                        if call.args.get(field):
                            self.vfs.invalidate(call.args[field], call.cwd)
            for field in ("file_path", "notebook_path"):
                original = args.get(field)
                if not original:
                    continue
                _, vfs_path = self.vfs.map_vpath(original, call.cwd)
                self.files[original] = vfs_path
                args[field] = str(vfs_path)
        elif call.name == "Bash":
            if not start and not call.error:
                self.vfs.observe_bash_post(
                    str(call.args.get("command") or ""),
                    render(call.result),
                    call.cwd,
                    call.error,
                    self.runtime,
                )
            cmd = args.get("command")
            if isinstance(cmd, str) and cmd:
                args["command"] = self.vfs.rewrite_bash_command(cmd, call.cwd)
        elif call.name == "apply_patch" and not start and not call.error:
            self.vfs.invalidate_all()
        return args

    def event(self, start, call):
        self._sync_compactions(call)
        event = "PreToolUse" if start else ("PostToolUseFailure" if call.error else "PostToolUse")
        args = []
        if start:
            if call.name == "Read":
                script = SCRIPTS / "read_cache.py"
            elif call.name.startswith("mcp__"):
                script = SCRIPTS / "refetch_guard.py"
            else:
                return {}
            args = ["--quiet"]
        else:
            script = Path("hooks/posttooluse_runner.py")
        mapped_cwd = str(self.vfs.ensure_cwd(call.cwd))
        payload = dict(tool_use_id=call.key, tool_name=call.name, tool_input=self.inputs(call, start),
                       hook_event_name=event, session_id=SESSION, cwd=mapped_cwd,
                       transcript_path=str(self.transcript))
        if not start:
            if call.error:
                payload.update(error=render(call.result), is_error=True)
            elif call.name in ("Bash", "Read") and isinstance(call.result, list) and all(
                    isinstance(part, dict) and part.get("type") == "text" for part in call.result):
                payload.update(tool_response=render(call.result))
            else:
                payload.update(tool_response=call.result)
        data = json.dumps(payload, ensure_ascii=False).encode()
        entry = event, script
        state = "warm" if entry in self.started else "cold"
        before = time.perf_counter_ns()
        result = self.invoke(script, args, data)
        self.times[event, state].append((time.perf_counter_ns() - before) / 1e6)
        self.started.add(entry)
        if result.returncode or b"Traceback (most recent call last)" in result.stderr:
            raise ValueError("failed hook")
        envelope = json.loads(result.stdout) if result.stdout.strip() else {}
        return envelope.get("hookSpecificOutput", {})

    def archived(self):
        """Read only new manifest rows, including silent native archives."""
        manifest = self.snap / "tool-archive" / SESSION / "manifest.jsonl"
        if not manifest.exists():
            return []
        with manifest.open("rb") as source:
            if self.offset <= os.fstat(source.fileno()).st_size:
                source.seek(self.offset)
            keys = [json.loads(line)["tool_use_id"] for line in source if line.strip()]
            self.offset = source.tell()
        return keys

    def orphan_checks(self, events, checks):
        # A failed manifest append can leave a real sidecar. Account for it
        # without trusting the stored body or rescanning the directory per call.
        known = {key for _, key, _ in checks}
        by_id = {call.key: call for start, call in events if start}
        for file in sorted((self.snap / "tool-archive" / SESSION).glob("*.json")):
            key = file.stem
            if key in known:
                continue
            call = by_id.get(key) or by_id.get(key.rsplit("_mcp_", 1)[0])
            if call:
                yield call.number, key, render(call.result)
            else:
                # No evidence of which original to compare against.
                yield 0, None, ""

    def expands(self, key, expected):
        if not key or not SAFE_KEY.fullmatch(key):
            return False
        try:
            result = self.invoke(SCRIPTS / "measure.py",
                                 ["--runtime", self.runtime, "expand", key, "--session", SESSION])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return False
        if result.returncode:
            return False
        if printed(expected.encode("utf-8"), result.stdout):
            return True
        # Intended real-secret masking is its own outcome, judged by this tree's own redactor.
        return "redacted" if self.redacts(expected, result.stdout) else False

    def redacts(self, expected, output):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from credential_patterns import redact_credentials as r;"
                "t = sys.stdin.buffer.read().decode(); m = r(t); sys.stdout.buffer.write(m.encode() if m != t else b'')")
        try:
            result = subprocess.run([sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c", code,
                                     str(self.tree / SCRIPTS)], env=self.env, cwd=self.home,
                                    input=expected.encode("utf-8"), capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0 and bool(result.stdout) and printed(result.stdout, output)


def printed(text, output):
    """The whole text came out, as written or with the line ends text output gets on this system."""
    return output in (text, text.replace(b"\n", os.linesep.encode()))


def latency(samples):
    """Nearest-rank percentiles over individual events, in milliseconds."""
    ordered = sorted(samples)
    n = len(ordered)
    return {
        "events": n,
        **{f"p{p}_ms": ordered[math.ceil(n * p / 100) - 1] if n else None
           for p in (50, 95)},
    }


class Stats:
    def __init__(self):
        self.counts = Counter(dict.fromkeys((
            "calls", "raw_tokens", "model_tokens", "allowance", "replacements",
            "identical_denials", "identical_repeats", "other_denials", "checked", "redacted", "failed"), 0))
        self.failures = []
        self.unsafe = []
        self.times = defaultdict(list)

    def add(self, other):
        self.counts.update(other.counts)
        self.failures.extend(other.failures)
        self.unsafe.extend(other.unsafe)
        for group, times in other.times.items():
            self.times[group].extend(times)

    def report(self):
        gross = self.counts["raw_tokens"] - self.counts["model_tokens"]
        timing = {event: {state: latency(self.times[event, state]) for state in ("cold", "warm")}
                  for event in sorted({key[0] for key in self.times})}
        return dict(self.counts, gross_saved=gross, net_saved=gross - self.counts["allowance"],
                    failure_calls=self.failures, other_denial_calls=self.unsafe, latency=timing)


def pointer(text, runtime):
    """Only inspect the last hint. A preview can itself contain example commands."""
    for line in reversed(text.splitlines()):
        match = re.search(r"""measure\.py['"]?(?: --runtime (\S+))? expand (\S+)""", line)
        if match:
            host, key = match.groups()
            session = re.search(r" --session (\S+)", line)
            if (host and host != runtime) or (session and session[1] != SESSION):
                return None, line.strip()
            return key.removesuffix("]"), line.strip()
    return None, ""


def run_tree(hooks, events, run_id):
    stats = Stats()
    stats.times = hooks.times
    counts = stats.counts
    pending = {}
    delivered = {}
    prior = {}
    checks = []
    for start, call in events:
        identity = call.name, json.dumps(call.args, sort_keys=True)
        if start:
            pre = hooks.event(True, call)
            pending[call.number] = pre, hooks.archived(), prior.get(identity)
            continue
        pre, keys, previous = pending.pop(call.number)
        raw = render(call.result)
        # Rendering can erase boundaries between blocks and metadata. Compare
        # the complete result for the denial oracle, never its flattened text.
        original = json.dumps(call.result, ensure_ascii=False), call.error
        denied = pre.get("permissionDecision") == "deny"
        reason = pre.get("permissionDecisionReason", "") if denied else ""
        if denied:
            post = {}
            body = ""
        else:
            post = hooks.event(False, call)
            keys.extend(hooks.archived())
            native = call.result if hooks.runtime == "codex" else post.get("updatedToolOutput", call.result)
            body = render(post.get("updatedMCPToolOutput", native))
            prior[identity] = original

        messages = tuple(part for part in (pre.get("additionalContext"), reason,
                                          body, post.get("additionalContext")) if part)
        delivered[call.number] = messages
        counts["calls"] += 1
        counts["raw_tokens"] += estimate_billed(call.result, args=call.args)
        counts["model_tokens"] += sum(estimate_billed(part) for part in messages)
        # A first-read substitute is delivered via a deny with a new archive.
        first_read = call.name == "Read" and previous is None and bool(keys)
        substituted = first_read if denied else body != raw
        if denied and not first_read:
            if previous == original:
                counts["identical_denials"] += 1
            else:
                counts["other_denials"] += 1
                stats.unsafe.append([run_id, call.number])
        if substituted:
            counts["replacements"] += 1
            # A repeat delivered as a pointer after it ran, never denied.
            counts["identical_repeats"] += not denied and previous == original
        if substituted or denied:
            key, hint = pointer("\n".join(messages), hooks.runtime)
            # Reserve one framed call (96 minimum) and an extra turn. Count
            # actual denial text once, never hypothetical repeat savings.
            counts["allowance"] += max(96, estimate(hint) + 16) + 192
            if (substituted or hint) and key not in keys:
                keys.append(key)
        checks.extend((call.number, key, raw) for key in keys)

    # expand records debits. Doing this inline can demote the very tool under
    # measurement, and miss overwrites by a later call in this session.
    checks.extend(hooks.orphan_checks(events, checks))
    for number, key, expected in checks:
        counts["checked"] += 1
        verdict = hooks.expands(key, expected)
        if verdict == "redacted":
            counts["redacted"] += 1
        elif not verdict:
            counts["failed"] += 1
            stats.failures.append([run_id, number])
    return stats, delivered


def comparison(pair, changed):
    old, new = (stats.report() for stats in pair)
    return dict(old=old, new=new, changed_outputs=changed,
                net_gain=new["net_saved"] - old["net_saved"])


def compare(folder, old, new):
    totals = Stats(), Stats()
    runs = []
    empty = 0
    for path in exports(folder):
        runtime, events = read_run(path)
        if not events:
            empty += 1
            continue
        number = len(runs) + 1
        pair = []
        results = []
        for tree, total in zip((old, new), totals):
            with tempfile.TemporaryDirectory(dir=checked(Path.cwd()), prefix=".replay-") as work:
                stats, delivered = run_tree(Hooks(tree, Path(work), runtime), events, number)
            total.add(stats)
            pair.append(stats)
            results.append(delivered)
        before, after = results
        changed = sum(before[i] != after[i] for i in before)
        runs.append(dict(run=number, runtime=runtime, **comparison(pair, changed)))
    if not runs:
        raise ValueError("no calls")
    total = comparison(totals, sum(row["changed_outputs"] for row in runs))
    return dict(runs=runs, total=total, empty_files=empty, skipped_unpaired=dict(ORPHANS))


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Directory of exported JSONL transcripts")
    parser.add_argument("--old", type=Path, required=True)
    parser.add_argument("--new", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv=None):
    args = arguments(argv)
    try:
        report = compare(args.folder, args.old, args.new)
    except (OSError, ValueError, AttributeError, TypeError, KeyError, subprocess.SubprocessError):
        # Exception messages, hook stderr, paths and call ids can all contain user text.
        # Name only the failure class and stage, never the message text.
        import traceback
        frame = traceback.extract_tb(sys.exc_info()[2])[-1]
        print(json.dumps({"error": "Check exports, paired calls and hook entry points",
                          "kind": type(sys.exc_info()[1]).__name__, "at": f"{frame.name}:{frame.lineno}"}))
        return 2
    print(json.dumps(report, ensure_ascii=True))
    print("tree  calls  model_tokens  checked  redacted  failed  identical  repeats  other  net_saved", file=sys.stderr)
    failure = False
    for label in ("old", "new"):
        row = report["total"][label]
        print(f"{label:4} {row['calls']:6} {row['model_tokens']:13} {row['checked']:8} {row['redacted']:9} "
              f"{row['failed']:7} {row['identical_denials']:10} {row['identical_repeats']:8} {row['other_denials']:6} "
              f"{row['net_saved']:+10}", file=sys.stderr)
        failure |= bool(row["failed"] or row["other_denials"])
    print(f"Net gain {report['total']['net_gain']:+d} tokens", file=sys.stderr)
    return int(failure)


if __name__ == "__main__":
    sys.exit(main())
