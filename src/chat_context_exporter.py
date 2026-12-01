#!/usr/bin/env python3
"""Optional helper: export sanitized recent AI CLI prompts & study topics for downstream writing/reflection jobs."""
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

TZ_CN = timezone(timedelta(hours=8))
BASE_DIR = Path("/ai-briefing")
CHAT_CONTEXT_FILE = BASE_DIR / "recent_chat_context.json"
MAC_CHAT_SYNC_DIR = Path("/workspace/AI-Output/.chat-sync/mac")
AI_OUTPUT_DIR = Path("/workspace/AI-Output")

_CHAT_IGNORE_RE = re.compile(
    r"(?i)(\b\d{1,3}(?:\.\d{1,3}){3}\b|api[_-]?key|secret|token|password|webhook|"
    r"保密|内部合同|客户报价|身份证|手机号|银行卡|"
    r"断了|正常了吗|登录|重启|代理|节点|隧道|云服务器|shadowrocket|clash|飞书提醒|修复一下|"
    r"切换模型|选中.*文本|测一下速度|测试.*速度|压力大吗|能用吗|能看到我的|能访问哪些)"
)
_STUDY_DIR_SKIP = {
    "Morning-Briefing", "Writing-Coach", "Health-Fitness",
    "NAS-AutoHeal", "Shadowrocket-Config", "@eaDir", ".chat-sync",
}
_WORK_DIR_RE = re.compile(r"(?i)(confidential|private|secret|contract|client|customer)")


def _read_jsonl_prompts(path: Path, source_label: str, cutoff_ts: float) -> list:
    items = []
    if not path.is_file():
        return items
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
    except OSError:
        return items
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        raw_ts = obj.get("ts") or obj.get("timestamp") or 0
        try:
            ts_val = float(raw_ts)
            if ts_val > 1e12:
                ts_val /= 1000.0
        except Exception:
            ts_val = 0.0
        if ts_val and ts_val < cutoff_ts:
            continue
        text = str(obj.get("text") or obj.get("display") or obj.get("prompt") or "").strip()
        text = re.sub(r"\s+", " ", text)
        if len(text) < 8 or text.startswith("/"):
            continue
        if _CHAT_IGNORE_RE.search(text):
            continue
        dt_str = datetime.fromtimestamp(ts_val, TZ_CN).strftime("%m-%d") if ts_val else ""
        items.append({"date": dt_str, "ts": ts_val, "source": source_label, "text": text[:160]})
    return items


def export_recent_chat_context(days: int = 7, logger: Optional[Callable[[str], None]] = None) -> None:
    """Export sanitized 7-day chat prompts (NAS + Mac sync) and personal study topics."""
    try:
        cutoff = time.time() - days * 86400
        sources = [
            (Path("/root/.codex/history.jsonl"), "NAS-Codex"),
            (Path("/root/.gemini/antigravity-cli/history.jsonl"), "NAS-AGY"),
            (Path("/root/.codebuddy/history.jsonl"), "NAS-CodeBuddy"),
            (BASE_DIR / "feishu_chat_history.jsonl", "Feishu-Bot"),
            (MAC_CHAT_SYNC_DIR / "codex-history.jsonl", "Mac-Codex"),
            (MAC_CHAT_SYNC_DIR / "agy-history.jsonl", "Mac-AGY"),
            (MAC_CHAT_SYNC_DIR / "codebuddy-history.jsonl", "Mac-CodeBuddy"),
            (MAC_CHAT_SYNC_DIR / "claude-history.jsonl", "Mac-Claude"),
        ]
        all_items = []
        mac_synced = False
        for p, label in sources:
            if label.startswith("Mac-") and p.is_file():
                mac_synced = True
            all_items.extend(_read_jsonl_prompts(p, label, cutoff))

        all_items.sort(key=lambda x: x["ts"], reverse=True)
        seen = set()
        deduped = []
        for it in all_items:
            key = re.sub(r"\W+", "", it["text"])[:24]
            if key and key not in seen:
                seen.add(key)
                deduped.append({"date": it["date"], "source": it["source"], "text": it["text"]})
            if len(deduped) >= 35:
                break

        study_topics = []
        if AI_OUTPUT_DIR.is_dir():
            for d in sorted(AI_OUTPUT_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
                if d.name in _STUDY_DIR_SKIP or d.name.startswith("."):
                    continue
                if d.stat().st_mtime < cutoff:
                    continue
                if _WORK_DIR_RE.search(d.name):
                    continue
                sub_mds = []
                if d.is_dir():
                    sub_mds = [f.stem for f in sorted(d.glob("*.md"))[:5]]
                study_topics.append({
                    "date": datetime.fromtimestamp(d.stat().st_mtime, TZ_CN).strftime("%m-%d"),
                    "topic": d.name,
                    "files": sub_mds,
                })
                if len(study_topics) >= 8:
                    break

        payload = {
            "updated_at": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S CST"),
            "window_days": days,
            "mac_synced": mac_synced,
            "recent_prompts": deduped,
            "recent_study_topics": study_topics,
        }
        tmp = CHAT_CONTEXT_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CHAT_CONTEXT_FILE)
    except Exception as exc:
        if logger:
            logger(f"export_recent_chat_context warning: {type(exc).__name__}: {exc}")
