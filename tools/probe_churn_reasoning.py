#!/usr/bin/env python3
"""Small, secret-safe capability probe for explicit reasoning effort."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request


TARGETS = {
    "astra": {
        "url": "https://sub.scitrace.cc/v1/chat/completions",
        "model": "openai/gpt-6-astra",
        "key_env": "ASTRA_API_KEY",
    },
    "deepseek": {
        "url": "https://api.deepseek.com/v1/chat/completions",
        "model": "deepseek-v4-pro",
        "key_env": "DEEPSEEK_KEY",
    },
    "qwen": {
        "url": "https://aigc-api.hkust-gz.edu.cn/api/v2/chat/completions",
        "model": "Qwen3.8-27B",
        "key_env": "HKUST_GZ_API_KEY",
    },
}


def redact(value: str, key: str) -> str:
    return value.replace(key, "***") if key else value


def probe(name: str, target: dict[str, str]) -> dict:
    key = os.environ.get(target["key_env"], "")
    if not key:
        return {"target": name, "ok": False, "error": f"{target['key_env']} is empty"}

    payload = {
        "model": target["model"],
        "messages": [
            {"role": "user", "content": "What is 17 * 23? Reply with only the number."}
        ],
        "max_tokens": 512,
        "reasoning_effort": "medium",
    }
    request = urllib.request.Request(
        target["url"],
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "authorization": f"Bearer {key}",
            "content-type": "application/json",
            "user-agent": "harbor-reasoning-probe/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        return {
            "target": name,
            "ok": False,
            "http_status": exc.code,
            "error": redact(raw, key)[:1200],
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "target": name,
            "ok": False,
            "error": redact(f"{type(exc).__name__}: {exc}", key)[:1200],
        }

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {
            "target": name,
            "ok": False,
            "http_status": status,
            "error": redact(raw, key)[:1200],
        }

    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content = message.get("content") or ""
    provider = choice.get("provider_specific_fields") or {}
    return {
        "target": name,
        "ok": True,
        "http_status": status,
        "requested_reasoning_effort": "medium",
        "response_model": data.get("model"),
        "system_fingerprint": data.get("system_fingerprint"),
        "finish_reason": choice.get("finish_reason"),
        "message_keys": sorted(message),
        "content_chars": len(content),
        "has_inline_think_tag": ("<think" in content or "</think>" in content),
        "reasoning_content_chars": len(message.get("reasoning_content") or ""),
        "provider_reasoning_chars": len(provider.get("reasoning") or ""),
        "usage": data.get("usage"),
    }


def main() -> int:
    selected = sys.argv[1:] or list(TARGETS)
    results = [probe(name, TARGETS[name]) for name in selected]
    rendered = json.dumps(results, indent=2, ensure_ascii=False)
    print(rendered)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write("## Reasoning-effort capability probe\n\n```json\n")
            handle.write(rendered)
            handle.write("\n```\n")
    return 0 if all(item["ok"] for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
