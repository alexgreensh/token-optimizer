"""Complete a successful host Read after an allow in two-phase hook tests."""
import json
from pathlib import Path
import subprocess
import sys

POST = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts/context_intel.py"


def hermes_before(plugin, sid, path, call_id):
    return plugin.on_pre_tool_call(tool_name="read_file", args={"path": str(path)}, task_id="t",
                                   session_id=sid, tool_call_id=call_id)


def hermes_after(plugin, sid, path, call_id):
    plugin.on_transform_tool_result(tool_name="read_file", args={"path": str(path)}, task_id="t",
                                    session_id=sid, tool_call_id=call_id, result=path.read_text(), status="ok")


def success(payload):
    args = payload["tool_input"]
    content = Path(args["file_path"]).read_text(encoding="utf-8")
    start = max(0, args.get("offset", 0) - 1)
    limit = args.get("limit") or None
    lines = content.splitlines(keepends=True)[start:][:limit]
    return dict(payload, hook_event_name="PostToolUse", hookEventName="PostToolUse",
                tool_response={"type": "text", "file": {"content": "".join(lines)}})


def finish_allowed(proc, payload, env):
    if proc.returncode or payload.get("tool_name") != "Read":
        return proc
    result = json.loads(proc.stdout) if proc.stdout.strip() else {}
    if result.get("hookSpecificOutput", {}).get("permissionDecision") != "deny":
        subprocess.run([sys.executable, str(POST)], env=env, text=True, capture_output=True,
                       input=json.dumps(success(payload)), timeout=60, check=True)
    return proc
