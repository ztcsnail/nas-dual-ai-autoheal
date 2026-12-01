#!/usr/bin/env python3
"""Daily 08:45 CST Post-Delivery Output Auditor for Synology NAS (Python 3.8+ compatible).

Codex-reviewed hardened version:
- Missing expected outputs -> reported as incomplete notice (never silently 'all clean').
- Feishu non-zero codes -> ONLY explicit card schema errors (200621 / 11246 / parse card json) trigger code-fix tickets;
  rate limits, network errors, and auth errors become external notices.
- Per-job aggregated, idempotent, atomically written heal tickets (max 1 per job per day across pending+done).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, List, Tuple

TZ_CN = timezone(timedelta(hours=8))
HOME = Path.home()
APP_DIR = HOME / "ai-briefing"
CFG_DIR = HOME / ".config/ai-briefing"
PENDING_DIR = APP_DIR / "heal-queue/pending"
DONE_DIR = APP_DIR / "heal-queue/done"
LOG_DIR = APP_DIR / "logs"

HEALTH_DIR = Path(os.environ.get("AUDIT_HEALTH_DIR", str(HOME / "AI-Output/Health-Fitness")))
BRIEFING_DIR = Path(os.environ.get("AUDIT_BRIEFING_DIR", str(HOME / "AI-Output/Morning-Briefing")))
STOCK_CACHE = Path(os.environ.get("AUDIT_STOCK_CACHE", str(HOME / "Financial/.live-performance-cache.json")))
FEISHU_WEBHOOK_FILE = CFG_DIR / "feishu_webhook.txt"
FEISHU_SECRET_FILE = CFG_DIR / "feishu_secret.txt"


def send_audit_card(title: str, color: str, md_body: str) -> None:
    if not FEISHU_WEBHOOK_FILE.exists():
        return
    webhook = FEISHU_WEBHOOK_FILE.read_text(encoding="utf-8").strip()
    if not webhook:
        return
    secret = FEISHU_SECRET_FILE.read_text(encoding="utf-8").strip() if FEISHU_SECRET_FILE.exists() else ""
    payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
            "elements": [
                {"tag": "markdown", "content": md_body[:3400]},
                {"tag": "hr"},
                {"tag": "note", "elements": [{"tag": "plain_text", "content": "群晖 08:45 成品自动巡检 · 仅异常时提醒"}]},
            ],
        },
    }
    if secret:
        ts = str(int(time.time()))
        sign = base64.b64encode(hmac.new(f"{ts}\n{secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()).decode("utf-8")
        payload["timestamp"] = ts
        payload["sign"] = sign
    req = urllib.request.Request(
        webhook,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    code = res.get("code")
    msg = res.get("msg")
    print(f"AUDIT_FEISHU: code={code} msg={msg}", flush=True)


def _already_ticketed_today(job_name: str, day_tag: str) -> bool:
    for d in (PENDING_DIR, DONE_DIR):
        if not d.exists():
            continue
        for p in d.glob(f"{day_tag}*-{job_name}.json"):
            return True
    return False


def submit_heal_ticket_idempotent(job_name: str, script_name: str, reasons: List[str], now: datetime) -> str:
    """Submit at most 1 aggregated heal ticket per job per day using atomic write."""
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    day_tag = now.strftime("%Y%m%d")
    if _already_ticketed_today(job_name, day_tag):
        print(f"AUDIT_TICKET_SKIPPED_DUP: {job_name} already ticketed on {day_tag}", flush=True)
        return "already_ticketed"
    tid = f"{day_tag}-audit-{job_name}"
    ticket = {
        "ticket_id": tid,
        "job_name": job_name,
        "script_name": script_name,
        "error_tail": "[08:45 成品自动巡检发现内容缺陷]\n" + "\n".join(f"- {r}" for r in reasons),
        "created_at": now.isoformat(),
    }
    target = PENDING_DIR / f"{tid}.json"
    fd, tmp_name = tempfile.mkstemp(dir=str(PENDING_DIR), prefix=".tmp-audit-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(ticket, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    print(f"AUDIT_TICKET_SUBMITTED: {tid} -> {script_name}", flush=True)
    return tid


def audit_today(now: datetime) -> Tuple[Dict[Tuple[str, str], List[str]], List[str]]:
    """Return (code_defects_by_job{(job, script): [reasons]}, external_notices[msg])."""
    today = now.strftime("%Y-%m-%d")
    min_year = (now - timedelta(days=60)).year
    stale_pat = re.compile(
        r"(?:^|[^0-9])(" + "|".join(str(y) for y in range(2018, min_year)) + r")(?:年|[-/.](?:0?[1-9]|1[0-2]))"
    )

    code_defects: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    external_notices: List[str] = []

    # 1. Audit today's fitness output (expected every day by 06:30)
    fit_md = HEALTH_DIR / f"{today}-运动睡眠日报.md"
    if not fit_md.exists():
        external_notices.append(f"⚠️ **巡检不完整**：未找到今日健康日报 `{fit_md.name}`。")
    else:
        txt = fit_md.read_text(encoding="utf-8", errors="replace")
        if "睡眠：待同步" in txt:
            if re.search(r"昨晚睡眠\s*\d+(?:\.\d+)?\s*(?:h|小时)", txt):
                code_defects[("fitness_daily", "fitness_daily_nas.py")].append(
                    "健康日报顶部显示睡眠待同步，但解读误写了昨晚睡眠时长"
                )
            else:
                external_notices.append("🏃 **高驰健康数据**：今早睡眠/HRV 暂未同步至 Intervals.icu，记得打开高驰 App 同步。")
        if "```json" in txt.lower() or "traceback (most recent call last)" in txt.lower():
            code_defects[("fitness_daily", "fitness_daily_nas.py")].append("健康日报疑似泄露原始 JSON 或 Traceback")

    # 2. Audit today's morning briefing (expected weekdays by 07:30)
    if now.weekday() < 5:
        mb_md = BRIEFING_DIR / f"{today}-晨间简报.md"
        if not mb_md.exists():
            external_notices.append(f"⚠️ **巡检不完整**：未找到今日晨间简报 `{mb_md.name}`。")
        else:
            txt = mb_md.read_text(encoding="utf-8", errors="replace")
            sec3_idx = txt.find("## 三、")
            if sec3_idx != -1:
                tail_sec = txt[sec3_idx:]
                for ln in tail_sec.splitlines():
                    s = ln.strip()
                    if s.startswith(("-", "*", "•", "|")) and not s.startswith("|---") and "[待核验]" not in s:
                        if stale_pat.search(s):
                            external_notices.append(f"🔎 **晨报商机待复核**：商机/中标区出现往年年份文本，请确认是否正常引用：`{s[:90]}`")
                            break

    # 3. Audit stock live performance cache (only latest v2 key for current month)
    if STOCK_CACHE.exists():
        try:
            cache = json.loads(STOCK_CACHE.read_text(encoding="utf-8"))
            ym = f"{now.year}-{now.month:02d}"
            v2_keys = sorted(k for k in cache.keys() if k.startswith(f"v2:{ym}-"))
            if v2_keys:
                latest_vals = cache.get(v2_keys[-1], {})
                if isinstance(latest_vals, dict):
                    unconfirmed = sorted(
                        sym for sym, info in latest_vals.items()
                        if isinstance(info, dict) and info.get("month_confirmed") is False
                    )
                    if unconfirmed:
                        sample = ", ".join(unconfirmed[:4])
                        external_notices.append(
                            f"📈 **股票月末基准**：{sample} 等 {len(unconfirmed)} 只标的月末日线暂未更新，已保持待确认，将在下次收盘报自动重试。"
                        )
        except Exception as exc:
            external_notices.append(f"⚠️ **股票缓存读取异常**：{type(exc).__name__}")

    # 4. Audit today's Feishu push logs: ONLY schema/parse errors become code defects; other non-zero codes become external notices
    log_map = [
        ("fitness_daily", "fitness_daily_nas.py", LOG_DIR / f"fitness_daily-{today}.log"),
        ("writing_daily", "writing_daily_nas.py", LOG_DIR / f"writing_daily-{today}.log"),
        ("morning_briefing", "morning_nas.py", LOG_DIR / f"{today}.log"),
    ]
    for job, script, lp in log_map:
        if not lp.exists():
            continue
        lines = [x.strip() for x in lp.read_text(encoding="utf-8", errors="replace").splitlines() if x.strip()]
        code_lines = [x for x in lines if re.search(r"code=-?\d+", x)]
        if not code_lines:
            continue
        last_line = code_lines[-1]
        m_err = re.search(r"code=(-?[1-9]\d*)", last_line)
        if m_err:
            if any(tok in last_line.lower() for tok in ("200621", "parse card json", "11246", "unknown property")):
                code_defects[(job, script)].append(f"飞书卡片 Schema 报错：{last_line[:160]}")
            else:
                external_notices.append(f"⚠️ **{job} 飞书投递非 0**（非代码错误，未改代码）：`{last_line[:120]}`")

    return code_defects, external_notices


def main() -> None:
    now = datetime.now(TZ_CN)
    today_str = now.strftime("%Y-%m-%d")
    code_defects, external_notices = audit_today(now)
    if not code_defects and not external_notices:
        print(f"DAILY_AUDIT_OK ({today_str}): all outputs clean", flush=True)
        return

    lines = []
    if code_defects:
        lines.append("**🔧 已自动派单触发双 AI 互审修复：**")
        for (job, script), reasons in code_defects.items():
            tid = submit_heal_ticket_idempotent(job, script, reasons, now)
            lines.append(f"- `{job}`（`{script}`）：{'；'.join(reasons)}（工单 `{tid}`）")
    if external_notices:
        if lines:
            lines.append("")
        lines.append("**ℹ️ 外部数据与巡检提醒（未改动代码）：**")
        for n in external_notices:
            lines.append(f"- {n}")

    color = "red" if code_defects else "orange"
    suffix = "已触发自动修复" if code_defects else "外部数据/巡检提醒"
    title = f"🔎 {today_str} 群晖成品巡检｜{suffix}"
    send_audit_card(title, color, "\n".join(lines))


if __name__ == "__main__":
    main()
