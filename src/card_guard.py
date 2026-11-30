#!/usr/bin/env python3
"""Shared Feishu card delivery & content self-check guard for NAS scheduled jobs.

Any Feishu API error (code != 0) or content quality defect raises RuntimeError
so scheduler.py automatically retries and triggers dual-AI (agy fix / codex review) auto-heal.
External data staleness (e.g., COROS not synced yet) returns a non-fatal reminder
instead of falsely triggering code edits.
"""
import json
import re


def parse_feishu_response(raw_bytes_or_str):
    if isinstance(raw_bytes_or_str, bytes):
        raw_bytes_or_str = raw_bytes_or_str.decode("utf-8", errors="replace")
    if isinstance(raw_bytes_or_str, dict):
        return raw_bytes_or_str
    return json.loads(raw_bytes_or_str)


def assert_feishu_ok(res, label="feishu_card"):
    parsed = parse_feishu_response(res)
    if not isinstance(parsed, dict) or parsed.get("code") != 0:
        code = parsed.get("code") if isinstance(parsed, dict) else "INVALID"
        msg = parsed.get("msg") if isinstance(parsed, dict) else str(parsed)[:200]
        raise RuntimeError(f"[{label}] 飞书卡片推送失败: code={code} msg={msg}")
    return parsed


def validate_card_text(label, text, min_len=20):
    s = (text or "").strip()
    if len(s) < min_len:
        raise RuntimeError(f"[{label}] 卡片内容过短或为空 (len={len(s)} < {min_len})")
    if re.search(r"^\s*```json\b", s, flags=re.I | re.M):
        raise RuntimeError(f"[{label}] 卡片内容疑似泄露原始 JSON 代码块")
    if s.startswith("{") and s.endswith("}"):
        raise RuntimeError(f"[{label}] 卡片内容疑似泄露原始 JSON 对象")
    if "Traceback (most recent call last)" in s:
        raise RuntimeError(f"[{label}] 卡片内容包含 Python Traceback")
    return True


def validate_fitness_card(metrics, coach_sections):
    plan = (coach_sections or {}).get("plan", "")
    status = (coach_sections or {}).get("status", "")
    validate_card_text("fitness_daily.plan", plan, min_len=15)
    validate_card_text("fitness_daily.status", status, min_len=15)
    if metrics.get("sleep_hours") is None:
        if re.search(r"昨晚睡眠\s*\d+(?:\.\d+)?\s*(?:h|小时)", status):
            raise RuntimeError(
                "[fitness_daily] 内容自检矛盾: sleep_hours=None(待同步)，但状态解读误写了昨晚睡眠时长"
            )
        return "💡 提醒：今早高驰睡眠/HRV 暂未同步，记得打开高驰 App 同步云端"
    return ""
