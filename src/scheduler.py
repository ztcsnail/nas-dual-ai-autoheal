#!/usr/bin/env python3
"""6-job user-space scheduler for Synology NAS (Asia/Shanghai) with:
  - Automatic retry (2 retries, 90s apart) for transient failures
  - Dual-AI Maker-Checker auto-heal handoff (agy fixes -> codex reviews)
  - Automatic rollback on rejection or failed re-run
  - Markdown fix log archive + Feishu notification ONLY when a fix/failure occurs
"""
import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ_CN = timezone(timedelta(hours=8))
HOME = Path.home()
APP_DIR = HOME / "ai-briefing"
CFG_DIR = HOME / ".config/ai-briefing"
LOG_FILE = APP_DIR / "logs/scheduler.log"
PID_FILE = APP_DIR / "scheduler.pid"
PENDING_DIR = APP_DIR / "heal-queue/pending"
DONE_DIR = APP_DIR / "heal-queue/done"
REPORT_DIR = Path(os.environ.get("AUTOHEAL_REPORT_DIR", str(HOME / "AI-Output/NAS-AutoHeal")))
FEISHU_WEBHOOK_FILE = CFG_DIR / "feishu_webhook.txt"
FEISHU_SECRET_FILE = CFG_DIR / "feishu_secret.txt"

MAX_RETRIES = 2
RETRY_DELAY_SEC = 90
HEAL_TIMEOUT_SEC = 540

# (name, allowed_weekdays_set, hour, minute, cmd, target_script)  Mon=0 .. Sun=6
JOBS = [
    # Format: (job_name, weekdays_set(0=Mon..6=Sun), hour, minute, command_list, target_script_name)
    ("morning_briefing", {0, 1, 2, 3, 4},       7, 30, ["/usr/bin/python3", str(APP_DIR / "morning_briefing.py")], "morning_briefing.py"),
    ("fitness_daily",    {0, 1, 2, 3, 4, 5, 6}, 6, 30, ["/usr/bin/python3", str(APP_DIR / "fitness_daily.py")],    "fitness_daily.py"),
    ("weekly_review",    {6},                  20,  0, ["/usr/bin/python3", str(APP_DIR / "weekly_review.py")],    "weekly_review.py"),
    ("daily_output_audit", {0, 1, 2, 3, 4, 5, 6}, 8, 45, ["/usr/bin/python3", str(APP_DIR / "daily_output_audit.py")], "daily_output_audit.py"),
]


def log(msg: str) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S CST")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")
        f.flush()


def next_occurrence(now, weekdays, hour, minute):
    cand = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand <= now:
        cand += timedelta(days=1)
    while cand.weekday() not in weekdays:
        cand += timedelta(days=1)
    return cand


def tail_file(path: Path, lines: int = 60) -> str:
    if not path.exists():
        return ""
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(content[-lines:])
    except Exception as exc:
        return f"(读取日志失败: {exc})"


def send_feishu_card(title: str, color: str, md_body: str, footer: str) -> None:
    if not FEISHU_WEBHOOK_FILE.exists():
        log("Feishu webhook file missing; skip notification")
        return
    webhook = FEISHU_WEBHOOK_FILE.read_text(encoding="utf-8").strip()
    secret = FEISHU_SECRET_FILE.read_text(encoding="utf-8").strip() if FEISHU_SECRET_FILE.exists() else ""
    if not webhook:
        return

    payload = {
        "msg_type": "interactive",
        "card": {
            "schema": "2.0",
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": color,
            },
            "body": {
                "elements": [
                    {"tag": "markdown", "content": md_body[:3800]},
                    {"tag": "markdown", "content": f"<font color='grey'>{footer}</font>"},
                ]
            },
        },
    }
    if secret:
        ts = str(int(time.time()))
        string_to_sign = f"{ts}\n{secret}"
        sign = base64.b64encode(
            hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        payload["timestamp"] = ts
        payload["sign"] = sign

    req = urllib.request.Request(
        webhook,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            log(f"Feishu auto-heal report sent: code={res.get('code')} msg={res.get('msg')}")
    except Exception as exc:
        log(f"Feishu auto-heal report failed: {type(exc).__name__}: {exc}")


def run_once(job_cmd, jlog: Path) -> int:
    try:
        with open(jlog, "a", encoding="utf-8") as lf:
            res = subprocess.run(job_cmd, stdout=lf, stderr=subprocess.STDOUT, timeout=600)
        return res.returncode
    except Exception as exc:
        with open(jlog, "a", encoding="utf-8") as lf:
            lf.write(f"\n[scheduler exception] {type(exc).__name__}: {exc}\n")
        return -1


def request_auto_heal(job_name: str, target_script: str, job_cmd, jlog: Path) -> None:
    today = datetime.now(TZ_CN).strftime("%Y-%m-%d")
    ts_tag = datetime.now(TZ_CN).strftime("%Y%m%d-%H%M%S")
    ticket_id = f"{ts_tag}-{job_name}"
    error_tail = tail_file(jlog, 60)

    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    DONE_DIR.mkdir(parents=True, exist_ok=True)
    ticket = {
        "ticket_id": ticket_id,
        "job_name": job_name,
        "script_name": target_script,
        "date": today,
        "error_tail": error_tail,
    }
    ticket_target = PENDING_DIR / f"{ticket_id}.json"
    fd, tmp_name = tempfile.mkstemp(dir=str(PENDING_DIR), prefix=".tmp-ticket-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tf:
            json.dump(ticket, tf, ensure_ascii=False, indent=2)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_name, ticket_target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    log(f"Submitted auto-heal ticket {ticket_id}, waiting up to {HEAL_TIMEOUT_SEC}s...")

    done_file = DONE_DIR / f"{ticket_id}.json"
    deadline = time.time() + HEAL_TIMEOUT_SEC
    heal_res = None
    while time.time() < deadline:
        if done_file.exists():
            try:
                heal_res = json.loads(done_file.read_text(encoding="utf-8"))
                break
            except Exception:
                pass
        time.sleep(3)

    if heal_res is None:
        heal_res = {
            "status": "timeout",
            "checker_decision": "TIMEOUT",
            "checker_reason": "等待容器内双 AI 自愈响应超时（请确认 codex-agent 容器是否正常运行）。",
            "diff": "",
            "backup_path": "",
            "maker_summary": "",
        }
        (PENDING_DIR / f"{ticket_id}.json").unlink(missing_ok=True)

    post_heal_rc = None
    final_status = heal_res.get("status", "rejected")
    maker_name = heal_res.get("maker", "agy")
    checker_name = heal_res.get("checker", "codex")
    if final_status == "approved":
        log(f"Ticket {ticket_id} APPROVED by {checker_name}; re-running {job_name} once...")
        post_heal_rc = run_once(job_cmd, jlog)
        log(f"Post-heal run of {job_name} finished with exit code {post_heal_rc}")
        if post_heal_rc == 0:
            final_status = "healed_and_succeeded"
        else:
            # Roll back if re-run still failed
            bak_container = heal_res.get("backup_path", "")
            if bak_container.startswith("/ai-briefing/"):
                host_bak = APP_DIR / bak_container[len("/ai-briefing/"):]
                if host_bak.exists():
                    shutil.copy2(host_bak, APP_DIR / target_script)
                    log(f"Post-heal run failed; rolled back {target_script} from {host_bak}")
            final_status = "healed_but_rerun_failed_rolled_back"

    # Save full Markdown log
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    md_path = REPORT_DIR / f"{today}-{job_name}-修复日志.md"
    status_label_map = {
        "healed_and_succeeded": "✅ 已自动修复并补跑成功",
        "healed_but_rerun_failed_rolled_back": "⚠️ 审核通过但补跑仍失败（已自动回滚原文件）",
        "rejected": f"🛑 {checker_name} 审核打回（已自动回滚原文件）",
        "no_change": f"ℹ️ {maker_name} 判断无需修改代码（可能为外部网络/接口故障）",
        "skipped_limit": "⏸️ 已触发每日 1 次自愈熔断上限",
        "timeout": "⏱️ 自愈响应超时",
    }
    status_label = status_label_map.get(final_status, final_status)
    diff_block = heal_res.get("diff", "").strip() or "(无代码改动)"
    md_doc = (
        f"# 群晖定时任务自动修复日志：{job_name}（{today}）\n\n"
        f"- **最终状态**：{status_label}\n"
        f"- **目标脚本**：`{target_script}`\n"
        f"- **修复方（Maker）**：`{maker_name}`\n"
        f"- **审查方（Checker）**：`{checker_name}`（结论：`{heal_res.get('checker_decision', '')}`）\n"
        f"- **审查意见**：{heal_res.get('checker_reason', '')}\n"
        f"- **备份路径**：`{heal_res.get('backup_path', '')}`\n"
        f"- **补跑退出码**：`{post_heal_rc}`\n\n"
        f"## 1. 原始报错（末尾）\n\n```\n{error_tail[-2000:]}\n```\n\n"
        f"## 2. 代码改动（Diff）\n\n```diff\n{diff_block}\n```\n\n"
        f"## 3. {maker_name} 修复说明\n\n{heal_res.get('maker_summary', '(无)')}\n"
    )
    md_path.write_text(md_doc, encoding="utf-8")

    # Send concise Feishu summary card
    card_color = "green" if final_status == "healed_and_succeeded" else ("orange" if final_status in ("no_change", "skipped_limit") else "red")
    short_err = "\n".join(error_tail.splitlines()[-8:])
    short_diff = "\n".join(diff_block.splitlines()[:25])
    feishu_md = (
        f"**状态**：{status_label}\n"
        f"**任务**：`{job_name}`（`{target_script}`）\n"
        f"**{checker_name} 审查**：`{heal_res.get('checker_decision', '')}` — {heal_res.get('checker_reason', '')}\n\n"
        f"**报错摘要**：\n```\n{short_err[:700]}\n```\n"
        f"**改动 Diff**：\n```diff\n{short_diff[:1200]}\n```"
    )
    send_feishu_card(
        f"🔧 群晖任务自愈日志｜{job_name}（{today}）",
        card_color,
        feishu_md,
        f"完整日志已归档：AI-Output/NAS-AutoHeal/{md_path.name}",
    )


def execute_job(job_name: str, job_cmd, target_script: str) -> None:
    today = datetime.now(TZ_CN).strftime("%Y-%m-%d")
    jlog = APP_DIR / f"logs/{job_name}-{today}.log"
    for attempt in range(1, MAX_RETRIES + 2):
        log(f"Running job: {job_name} (attempt {attempt}/{MAX_RETRIES + 1})")
        rc = run_once(job_cmd, jlog)
        log(f"Job {job_name} attempt {attempt} finished with exit code {rc}")
        if rc == 0:
            return
        if attempt <= MAX_RETRIES:
            log(f"Job {job_name} failed; retrying in {RETRY_DELAY_SEC}s...")
            time.sleep(RETRY_DELAY_SEC)

    log(f"Job {job_name} failed after {MAX_RETRIES + 1} attempts; triggering dual-AI auto-heal...")
    request_auto_heal(job_name, target_script, job_cmd, jlog)


def main() -> None:
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    try:
        import drive_docker_sync_bridge
        if drive_docker_sync_bridge.DEFAULT_WATCH_ROOT.is_dir():
            interval = int(os.environ.get("DRIVE_BRIDGE_INTERVAL_SEC", "45"))
            threading.Thread(
                target=drive_docker_sync_bridge.run_forever,
                kwargs={"interval_sec": interval},
                name="drive-sync-bridge",
                daemon=True,
            ).start()
            log(f"Started drive-sync-bridge daemon thread (interval={interval}s)")
    except Exception as exc:
        log(f"Failed to start drive-sync-bridge: {exc}")
    log(f"6-job auto-heal scheduler started (PID={os.getpid()})")
    while True:
        now = datetime.now(TZ_CN)
        upcoming = [(next_occurrence(now, wds, h, m), name, cmd, script) for name, wds, h, m, cmd, script in JOBS]
        upcoming.sort(key=lambda x: x[0])
        nxt_time, job_name, job_cmd, target_script = upcoming[0]
        log(f"Next job: {job_name} at {nxt_time.strftime('%Y-%m-%d %H:%M:%S CST')}")
        while True:
            rem = (nxt_time - datetime.now(TZ_CN)).total_seconds()
            if rem <= 0:
                break
            time.sleep(min(rem, 300))
        execute_job(job_name, job_cmd, target_script)
        time.sleep(5)


if __name__ == "__main__":
    main()
