#!/usr/bin/env python3
"""Minimal single-run agent harness used to try a model on the task.

This is *not* the official Terminal-Bench harness.  It reproduces the loop that
matters for this task:

    copy environment/ -> sandbox  ->  give the model the instruction + a shell
    ->  it edits build_features.py  ->  stop  ->  grade with tests/verifier.py

Differences from a real graded run (stated so results are not over-read):
  * the shell is PowerShell on Windows, not bash in the task's Docker image;
  * the model gets one tool-calling loop, not an existing agent product;
  * step budget and tool surface are deliberately small.

Usage:
    python tools/agent_run.py --model deepseek-v4-pro --max-steps 30
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
CFG = Path(r"C:\Users\T480\moon-bridge\config.yml")

MAX_TOOL_OUTPUT = 6000
CMD_TIMEOUT = 180

# This machine ships Windows PowerShell 5.1 only; `pwsh` does not exist, which
# is why the first run's shell was unusable.  Resolve it once, absolutely.
SHELL = None
for _cand in ("powershell.exe", "pwsh.exe", "pwsh"):
    _p = shutil.which(_cand)
    if _p:
        SHELL = _p
        break
if SHELL is None:
    _fallback = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    SHELL = str(_fallback) if _fallback.exists() else "powershell.exe"


def load_endpoint() -> tuple[str, str]:
    cfg = CFG.read_text(encoding="utf-8", errors="replace")
    base = re.search(r'base_url:\s*"([^"]+)"', cfg).group(1)
    key = re.search(r'api_key:\s*"([^"]+)"', cfg).group(1)
    return base.rstrip("/") + "/v1/messages", key


class Sandbox:
    def __init__(self, task_dir: Path) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="agent-run-"))
        self.app = self.base / "app"
        shutil.copytree(task_dir / "environment", self.app)
        self.log: list[str] = []

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)

    def _guard(self, cmd: str) -> str | None:
        # Only a genuine path segment counts: PowerShell ranges such as `0..299`
        # contain ".." but are not traversal.
        if re.search(r"(?:^|[\s\"'=(\[;|&/\\])\.\.(?:[\s\"')\];|&/\\]|$)", cmd):
            return "blocked: path traversal is not allowed"
        if "point-in-time-feature-repair" in cmd or "tests" + "\\" in cmd:
            return "blocked: stay inside your workspace"
        for m in re.findall(r"[A-Za-z]:\\[^\s\"']+", cmd):
            if not str(self.app).lower().startswith(str(Path(m).parent).lower()) and \
               not m.lower().startswith(str(self.base).lower()):
                return "blocked: absolute path outside the workspace"
        return None

    def run(self, cmd: str) -> str:
        blocked = self._guard(cmd)
        if blocked:
            return blocked
        try:
            proc = subprocess.Popen(
                [SHELL, "-NoProfile", "-NonInteractive", "-Command", cmd],
                cwd=str(self.app), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            try:
                out, _ = proc.communicate(timeout=CMD_TIMEOUT)
                out = f"exit={proc.returncode}\n{out or ''}"
            except subprocess.TimeoutExpired:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               capture_output=True)
                try:
                    out, _ = proc.communicate(timeout=20)
                except subprocess.TimeoutExpired:
                    out = ""
                out = f"timeout after {CMD_TIMEOUT}s (process tree killed)\n{out or ''}"
        except subprocess.TimeoutExpired:
            out = f"timeout after {CMD_TIMEOUT}s"
        except Exception as exc:  # noqa: BLE001
            out = f"exec error: {exc}"
        return out[-MAX_TOOL_OUTPUT:]

    def resolve(self, rel: str) -> Path:
        p = (self.app / rel).resolve()
        if not str(p).lower().startswith(str(self.app.resolve()).lower()):
            raise ValueError("path outside workspace")
        return p

    def read(self, rel: str) -> str:
        try:
            p = self.resolve(rel)
            if not p.is_file():
                return f"error: {rel} is not a file"
            text = p.read_text(encoding="utf-8", errors="replace")
            return text[:MAX_TOOL_OUTPUT] + ("\n...[truncated]" if len(text) > MAX_TOOL_OUTPUT else "")
        except Exception as exc:  # noqa: BLE001
            return f"error: {exc}"

    def write(self, rel: str, content: str) -> str:
        try:
            p = self.resolve(rel)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8", newline="\n")
            return f"wrote {len(content)} bytes to {rel}"
        except Exception as exc:  # noqa: BLE001
            return f"error: {exc}"


TOOLS = [
    {
        "name": "run_command",
        "description": "Run a shell command in the workspace (PowerShell on Windows). "
                       "Returns exit code, stdout and stderr.",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a text file, path relative to the workspace root.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Overwrite a text file with new content, path relative to the workspace root.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    {
        "name": "finish",
        "description": "Call this when you are done. Provide a one-paragraph summary of what you changed and why.",
        "input_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        },
    },
]

SYSTEM = """You are an autonomous software engineer working in a terminal.

You are given a task description and a workspace. Solve the task by editing files
and running commands. Rules:
- The workspace root is your current directory. It plays the role of /app in the task text.
- Use run_command to inspect files, run python, run pandas, test your work.
- Use write_file to replace a file wholesale, read_file to inspect one.
- Verify your own work before finishing: run your script and check the output.
- The evaluation uses DIFFERENT data files than the ones in the workspace, with the
  same schema and the same rules. Do not hardcode anything.
- When you believe the task is solved, call finish.
"""


def call_api(url: str, key: str, payload: dict, retries: int = 2) -> dict:
    body = json.dumps(payload).encode()
    last: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={
                "content-type": "application/json",
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode()[:500]
            last = RuntimeError(f"HTTP {exc.code}: {detail}")
            if exc.code in (429, 500, 502, 503, 504):
                time.sleep(5 * (attempt + 1))
                continue
            raise last
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(3)
    raise RuntimeError(f"api failed: {last}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="deepseek-v4-pro")
    ap.add_argument("--max-steps", type=int, default=30)
    ap.add_argument("--max-seconds", type=float, default=0.0,
                    help="wall-clock budget; 0 means no limit")
    ap.add_argument("--label", default=None)
    ap.add_argument("--task", default="point-in-time-feature-repair")
    ap.add_argument("--script", default=None, help="starting script name inside the workspace")
    args = ap.parse_args()

    url, key = load_endpoint()
    task_dir = ROOT / args.task
    instruction = (task_dir / "instruction.md").read_text(encoding="utf-8")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    label = args.label or f"{args.model}-{stamp}"
    run_dir = RUNS / label
    run_dir.mkdir(parents=True, exist_ok=True)

    box = Sandbox(task_dir)
    transcript: list[str] = []
    usage = {"input_tokens": 0, "output_tokens": 0}
    steps = 0
    finished = False
    error = ""

    task_text = (
        instruction
        + "\n\n---\n\nWorkspace notes:\n"
        + "- Your current directory contains `build_features.py` and `data/public/`.\n"
        + "- Shell is PowerShell on Windows; `python` and `pandas` are available.\n"
        + "- `data/public/` is a small sample export for inspecting the data format;\n"
        + "  it carries no answer key, and the evaluation uses different exports.\n"
    )

    messages: list[dict] = [{"role": "user", "content": task_text}]

    started = time.time()
    timed_out = False
    try:
        for step in range(1, args.max_steps + 1):
            if args.max_seconds and (time.time() - started) > args.max_seconds:
                timed_out = True
                transcript.append(
                    f"\n!!! wall-clock budget of {args.max_seconds:.0f}s reached at step {step-1}")
                steps = step - 1
                break
            steps = step
            payload = {
                "model": args.model,
                "max_tokens": 16000,
                "system": SYSTEM,
                "tools": TOOLS,
                "messages": messages,
            }
            resp = call_api(url, key, payload)
            for u in (resp.get("usage") or {}).items():
                if u[0] in usage and isinstance(u[1], int):
                    usage[u[0]] += u[1]

            blocks = resp.get("content") or []
            messages.append({"role": "assistant", "content": blocks})

            texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
            tool_uses = [b for b in blocks if b.get("type") == "tool_use"]
            if texts:
                transcript.append(f"\n===== step {step} | model says =====\n" + "\n".join(texts).strip())

            if not tool_uses:
                transcript.append(f"\n[step {step}] no tool call; nudging.")
                messages.append({"role": "user", "content": "Continue. Use a tool."})
                continue

            results = []
            for tu in tool_uses:
                name = tu.get("name")
                inp = tu.get("input") or {}
                if name == "run_command":
                    cmd = str(inp.get("command", ""))
                    transcript.append(f"\n----- step {step} | $ {cmd}")
                    out = box.run(cmd)
                elif name == "read_file":
                    out = box.read(str(inp.get("path", "")))
                    transcript.append(f"\n----- step {step} | read {inp.get('path')}")
                elif name == "write_file":
                    out = box.write(str(inp.get("path", "")), str(inp.get("content", "")))
                    transcript.append(f"\n----- step {step} | write {inp.get('path')}")
                elif name == "finish":
                    transcript.append(f"\n===== step {step} | FINISH =====\n{inp.get('summary','')}")
                    finished = True
                    out = "acknowledged"
                else:
                    out = f"unknown tool {name}"
                transcript.append(f"  -> {out[:1500]}")
                results.append({
                    "type": "tool_result",
                    "tool_use_id": tu.get("id"),
                    "content": out,
                })

            messages.append({"role": "user", "content": results})
            if finished:
                break
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        transcript.append(f"\n!!! harness error: {error}")

    (run_dir / "transcript.md").write_text("\n".join(transcript), encoding="utf-8", newline="\n")
    start = args.script or "build_features.py"
    if (box.app / start).exists():
        dst = run_dir / (start.replace("\\", "/").replace("/", "_") + ".final")
        try:
            shutil.copyfile(box.app / start, dst)
        except OSError:
            pass

    # ---- grade with the real verifier ------------------------------------
    logs = run_dir / "logs"
    logs.mkdir(exist_ok=True)
    env = dict(**{k: v for k, v in __import__("os").environ.items()})
    env.update({
        "APP_DIR": str(box.app),
        "LOG_DIR": str(logs),
        "PYTHON": sys.executable,
        "PER_RUN_TIMEOUT": "90",
        "PYTHONIOENCODING": "utf-8",
    })
    grade = subprocess.run(
        [sys.executable, str(task_dir / "tests" / "verifier.py")],
        capture_output=True, text=True, env=env, errors="replace",
    )
    (run_dir / "verifier.log").write_text(grade.stdout + grade.stderr,
                                          encoding="utf-8", newline="\n")
    reward_file = logs / "reward.txt"
    reward = reward_file.read_text(encoding="utf-8").strip() if reward_file.exists() else "<none>"

    summary = {
        "label": label,
        "model": args.model,
        "steps": steps,
        "wall_seconds": round(time.time() - started, 1),
        "hit_wall_clock": timed_out,
        "finished": finished,
        "reward": reward,
        "usage": usage,
        "error": error,
        "run_dir": str(run_dir),
    }
    (run_dir / "result.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False),
                                         encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print("\n--- verifier tail ---")
    print("\n".join((grade.stdout or "").splitlines()[-15:]))

    box.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
