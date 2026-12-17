#!/usr/bin/env python3
"""Local DeepSeek pilot for the churn-target-boundary task.

The Harbor verifier is Linux-only (setpriv, chown), so this pilot reproduces its
grading logic on Windows: run the submitted ``train_predict.py`` twice on the real
hidden evaluation export and score ROC AUC against the hidden labels. It is a
capability pilot, not an official Harbor trial.

The DeepSeek key is read from the per-machine environment variable ``DEEPSEEK_KEY``
and never written to disk.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
TASK = ROOT / "submission_package/DSAA5002_50041303_churn-target-boundary_final/tasks/mathematical-sciences/statistics/churn-target-boundary"
DEFAULT_BASE_URL = "https://api.deepseek.com/v1/chat/completions"
TARGET_AUC = 0.7613
MAX_STEPS_DEFAULT = 100
MAX_SECONDS_DEFAULT = 5400.0
COMMAND_SECONDS_DEFAULT = 300
PER_RUN_TIMEOUT = 180
COMPACT_PROMPT_TOKENS = 120_000

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_run import TOOLS, Sandbox  # noqa: E402


def machine_key(name: str) -> str:
    key = os.environ.get(name)
    if key:
        return key
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         f"[Environment]::GetEnvironmentVariable('{name}','Machine')"],
        capture_output=True, text=True, encoding="utf-8").stdout.strip()
    if not out:
        raise SystemExit(f"{name} is not set in the machine environment")
    return out


def oai_tools() -> list[dict]:
    return [{"type": "function",
             "function": {"name": tool["name"], "description": tool["description"],
                          "parameters": tool["input_schema"]}}
            for tool in TOOLS]


def compact_history(messages: list[dict], recent: int = 16, limit: int = 1200) -> bool:
    """Shrink old tool payloads while preserving every API-required message pair."""
    cutoff = len(messages) - recent
    if cutoff <= 2:
        return False
    changed = False
    marker = "\n... [older context compacted to stay within the model window]"
    for message in messages[2:cutoff]:
        content = message.get("content")
        if isinstance(content, str) and len(content) > limit:
            message["content"] = content[:limit] + marker
            changed = True
        for call_item in message.get("tool_calls") or []:
            function = call_item.get("function") or {}
            arguments = function.get("arguments")
            if isinstance(arguments, str) and len(arguments) > limit:
                function["arguments"] = arguments[:limit] + marker
                changed = True
    return changed


def call(url: str, key: str, payload: dict, retries: int = 3) -> dict:
    body = json.dumps(payload).encode()
    last: Exception | None = None
    for attempt in range(retries + 1):
        request = urllib.request.Request(
            url, data=body, method="POST",
            headers={"content-type": "application/json",
                     "authorization": f"Bearer {key}",
                     "user-agent": "curl/8.4.0"})
        try:
            with urllib.request.urlopen(request, timeout=900) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode()[:600]
            last = RuntimeError(f"HTTP {exc.code}: {detail}")
            if exc.code in (408, 409, 429, 500, 502, 503, 504):
                time.sleep(8 * (attempt + 1))
                continue
            raise last
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(8)
    raise RuntimeError(f"api failed: {last}")


def grade(app: Path) -> dict:
    """Run the submitted script twice on the hidden export and score AUC."""
    results: list[dict] = []
    for run_number in (1, 2):
        scratch = Path(tempfile.mkdtemp(prefix=f"churn-pilot-run{run_number}-"))
        try:
            for source, name in ((TASK / "environment/train_accounts.csv", "train_accounts.csv"),
                                 (TASK / "environment/train_transactions.csv", "train_transactions.csv"),
                                 (TASK / "tests/hidden/eval_accounts.csv", "eval_accounts.csv"),
                                 (TASK / "tests/hidden/eval_transactions.csv", "eval_transactions.csv")):
                shutil.copyfile(source, scratch / name)
            out = scratch / "preds.csv"
            environment = dict(os.environ, TMPDIR=str(scratch), TEMP=str(scratch),
                               TEMP_DIR=str(scratch), PYTHONUNBUFFERED="1",
                               PYTHONIOENCODING="utf-8")
            started = time.time()
            proc = subprocess.run(
                [sys.executable, str(app / "train_predict.py"),
                 "--train-accounts", str(scratch / "train_accounts.csv"),
                 "--train-transactions", str(scratch / "train_transactions.csv"),
                 "--eval-accounts", str(scratch / "eval_accounts.csv"),
                 "--eval-transactions", str(scratch / "eval_transactions.csv"),
                 "--out", str(out)],
                cwd=str(app), capture_output=True, text=True, encoding="utf-8",
                errors="replace", env=environment, timeout=PER_RUN_TIMEOUT)
            elapsed = round(time.time() - started, 1)
            entry = {"run": run_number, "returncode": proc.returncode,
                     "seconds": elapsed, "stdout_tail": proc.stdout[-1000:],
                     "stderr_tail": proc.stderr[-1000:]}
            if proc.returncode != 0 or not out.exists():
                entry["error"] = "script failed or wrote no predictions"
                results.append(entry)
                continue
            pred = pd.read_csv(out)
            if list(pred.columns) != ["account_id", "prob"]:
                entry["error"] = f"columns {list(pred.columns)}"
                results.append(entry)
                continue
            labels = pd.read_csv(TASK / "tests/hidden/eval_labels.csv")
            if len(pred) != len(labels) or set(pred["account_id"]) != set(labels["account_id"]):
                entry["error"] = "account set mismatch"
                results.append(entry)
                continue
            merged = labels.merge(pred, on="account_id", how="inner")
            entry["auc"] = float(roc_auc_score(merged["churn"], merged["prob"]))
            entry["probabilities"] = pred.set_index("account_id")["prob"]
            results.append(entry)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    summary = {"runs": [{k: v for k, v in item.items() if k != "probabilities"}
                        for item in results]}
    if all("auc" in item for item in results):
        first, second = (item["probabilities"] for item in results)
        second = second.reindex(first.index)
        deterministic = bool(np.allclose(first.to_numpy(), second.to_numpy(),
                                         rtol=0.0, atol=1e-12))
        reward = int(all(item["auc"] >= TARGET_AUC for item in results) and deterministic)
        summary.update({"auc_run1": results[0]["auc"], "auc_run2": results[1]["auc"],
                        "deterministic": deterministic, "reward": reward})
    else:
        summary.update({"deterministic": False, "reward": 0})
    return summary


def main() -> int:
    global TASK

    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="deepseek-v4-pro")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--key-env", default="DEEPSEEK_KEY")
    parser.add_argument("--task", default=str(TASK))
    parser.add_argument("--label-prefix", default="deepseek-churn")
    parser.add_argument("--max-steps", type=int, default=MAX_STEPS_DEFAULT)
    parser.add_argument("--max-seconds", type=float, default=MAX_SECONDS_DEFAULT)
    parser.add_argument("--command-seconds", type=int, default=COMMAND_SECONDS_DEFAULT)
    parser.add_argument("--label", default=None)
    parser.add_argument("--disable-thinking", action="store_true")
    parser.add_argument("--reasoning-effort", default=None)
    args = parser.parse_args()

    TASK = Path(args.task).resolve()
    if not (TASK / "instruction.md").is_file():
        raise SystemExit(f"not a task directory: {TASK}")

    key = machine_key(args.key_env)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    label = args.label or f"{args.label_prefix}-{stamp}"
    run_dir = RUNS / label
    run_dir.mkdir(parents=True, exist_ok=False)
    shutil.copytree(TASK, run_dir / "task-snapshot",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copyfile(Path(__file__), run_dir / "runner.py.snapshot")
    (run_dir / "request_config.json").write_text(
        json.dumps({
            "model": args.model,
            "base_url": args.base_url,
            "reasoning_effort": args.reasoning_effort,
            "disable_thinking": args.disable_thinking,
            "max_steps": args.max_steps,
            "max_seconds": args.max_seconds,
            "command_seconds": args.command_seconds,
            "max_tokens": 8000,
        }, indent=2),
        encoding="utf-8",
    )

    box = Sandbox(TASK)
    import agent_run
    agent_run.CMD_TIMEOUT = args.command_seconds

    instruction = (TASK / "instruction.md").read_text(encoding="utf-8")
    system = (
        "You are an autonomous data scientist repairing a churn model pipeline. "
        "Work in the terminal: inspect the data, edit train_predict.py, run it, and "
        "verify the result. The workspace root is your current directory and plays "
        "the role of /app. Shell is PowerShell on Windows; `python`, numpy, pandas "
        "and scikit-learn are available. The script will later be executed with "
        "different files using the same five CLI arguments, so never hardcode paths, "
        "rows, account ids or labels. Call finish when the deliverable is ready."
    )
    task_text = (
        instruction
        + "\n\n---\n\nWorkspace notes:\n"
        + "- Current directory is the workspace root; treat it as /app.\n"
        + "- Shell is PowerShell on Windows; `python` is on PATH.\n"
        + "- numpy, pandas and scikit-learn are installed.\n"
        + "- train_predict.py is the file to repair; keep its CLI arguments.\n"
        + f"- Budget: up to {args.max_steps} model calls and {args.max_seconds:.0f} seconds.\n"
    )

    messages: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": task_text},
    ]
    transcript: list[str] = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    last_prompt_tokens = 0
    steps, finished, error, timed_out = 0, False, "", False
    started = time.time()

    try:
        for step in range(1, args.max_steps + 1):
            if args.max_seconds and time.time() - started > args.max_seconds:
                timed_out = True
                transcript.append(f"\n!!! wall-clock budget reached at step {step - 1}")
                steps = step - 1
                break
            steps = step
            if last_prompt_tokens > COMPACT_PROMPT_TOKENS and compact_history(messages):
                transcript.append(f"\n[step {step}] compacted older tool history")
            payload = {"model": args.model, "messages": messages,
                       "tools": oai_tools(), "tool_choice": "auto", "max_tokens": 8000}
            if args.reasoning_effort:
                payload["reasoning_effort"] = args.reasoning_effort
            if args.disable_thinking:
                payload["chat_template_kwargs"] = {"enable_thinking": False}
            response = call(args.base_url, key, payload)
            with (run_dir / "responses.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(response, ensure_ascii=False) + "\n")
            reported = response.get("usage") or {}
            usage["prompt_tokens"] += int(reported.get("prompt_tokens") or 0)
            usage["completion_tokens"] += int(reported.get("completion_tokens") or 0)
            last_prompt_tokens = int(reported.get("prompt_tokens") or 0)

            message = (response.get("choices") or [{}])[0].get("message") or {}
            text = message.get("content") or ""
            calls = message.get("tool_calls") or []
            if text.strip():
                transcript.append(f"\n===== step {step} | model says =====\n{text.strip()}")
            assistant = {"role": "assistant", "content": text}
            if calls:
                assistant["tool_calls"] = calls
            messages.append(assistant)

            if not calls:
                transcript.append(f"\n[step {step}] no tool call; nudging.")
                messages.append({"role": "user", "content": "Continue. Use a tool."})
                continue

            for call_item in calls:
                function = call_item.get("function") or {}
                name = function.get("name")
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except json.JSONDecodeError:
                    arguments = {}
                if name == "run_command":
                    command = str(arguments.get("command", ""))
                    transcript.append(f"\n----- step {step} | $ {command}")
                    result = box.run(command)
                elif name == "read_file":
                    result = box.read(str(arguments.get("path", "")))
                    transcript.append(f"\n----- step {step} | read {arguments.get('path')}")
                elif name == "write_file":
                    result = box.write(str(arguments.get("path", "")),
                                       str(arguments.get("content", "")))
                    transcript.append(f"\n----- step {step} | write {arguments.get('path')}")
                elif name == "finish":
                    transcript.append(f"\n===== step {step} | FINISH =====\n{arguments.get('summary', '')}")
                    finished = True
                    result = "acknowledged"
                else:
                    result = f"unknown tool {name}"
                transcript.append(f"  -> {result[:1500]}")
                messages.append({"role": "tool", "tool_call_id": call_item.get("id"),
                                 "content": str(result)[:8000]})
            (run_dir / "trajectory.json").write_text(
                json.dumps(messages, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"step={step} elapsed={time.time() - started:.1f}s", flush=True)
            if finished:
                break
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        transcript.append(f"\n!!! harness error: {error}")

    (run_dir / "transcript.md").write_text("\n".join(transcript), encoding="utf-8", newline="\n")
    shutil.copytree(box.app, run_dir / "submission",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    grading = grade(box.app)
    summary = {"label": label, "model": args.model,
               "reasoning_effort": args.reasoning_effort, "steps": steps,
               "wall_seconds": round(time.time() - started, 1), "hit_wall_clock": timed_out,
               "finished": finished, "usage": usage, "error": error,
               "status": "infrastructure_error" if error else
                         ("submitted" if finished else ("time_limit" if timed_out else "step_limit")),
               **grading, "run_dir": str(run_dir)}
    (run_dir / "result.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False),
                                         encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    box.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


