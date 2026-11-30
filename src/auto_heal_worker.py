#!/usr/bin/env python3
"""Dual-AI Maker-Checker Auto-Heal Worker (runs inside codex-agent container).
Watches /ai-briefing/heal-queue/pending/*.json:
  1. Daily circuit breaker: max 1 auto-heal per job per day (except test_drill).
  2. Backup target script to /ai-briefing/backups/.
  3. Maker: tries agy first; if agy hits a network/CLI error without editing, falls back to codex.
  4. Guardrails: single-file scope check + py_compile syntax check.
  5. Checker: always a DIFFERENT AI from Maker (codex reviews agy; codebuddy reviews codex).
  6. Keep fix only on APPROVE; otherwise auto-rollback from backup.
"""
import difflib
import hashlib
import json
import os
import py_compile
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ_CN = timezone(timedelta(hours=8))
BASE_DIR = Path("/ai-briefing")
PENDING_DIR = BASE_DIR / "heal-queue/pending"
DONE_DIR = BASE_DIR / "heal-queue/done"
STATE_FILE = BASE_DIR / "heal-queue/state.json"
BACKUP_DIR = BASE_DIR / "backups"
LOG_FILE = BASE_DIR / "logs/auto_heal_worker.log"
PROTECTED_FILES = {"scheduler.py", "auto_heal_worker.py"}
CODEBUDDY_PERSIST_EXT = Path("/root/.codebuddy/CodeBuddyExtension")
CODEBUDDY_LOCAL_EXT = Path("/root/.local/share/CodeBuddyExtension")
CODEBUDDY_AUTH_REL = Path("Data/Public/auth/Tencent-Cloud.coding-copilot.info")
RULES_SOURCE = Path("/workspace/AGENTS.md")
RULES_TARGETS = [
    Path("/root/.codex/AGENTS.md"),
    Path("/root/.gemini/GEMINI.md"),
    Path("/root/.codebuddy/AGENTS.md"),
]
PROXY_CHECK_URLS = (
    "https://api.openai.com",
    "https://www.google.com/generate_204",
)
PROXY_WATCHDOG_INTERVAL_SEC = 40
RETENTION_DAYS = 30
MAX_WORKER_LOG_BYTES = 5 * 1024 * 1024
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


def export_recent_chat_context(days: int = 7) -> None:
    """Export sanitized 7-day chat prompts (NAS + Mac sync) and personal study topics for writing_daily_nas.py."""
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
        log(f"export_recent_chat_context warning: {type(exc).__name__}: {exc}")


def sync_agent_rules() -> None:
    """Keep Codex / AGY / CodeBuddy rule files synced from /workspace/AGENTS.md when source is newer."""
    try:
        if not RULES_SOURCE.is_file():
            return
        src_hash = file_sha256(RULES_SOURCE)
        src_mtime = RULES_SOURCE.stat().st_mtime
        for dst in RULES_TARGETS:
            try:
                if not dst.parent.exists():
                    continue
                if dst.is_file():
                    if file_sha256(dst) == src_hash:
                        continue
                    if dst.stat().st_mtime >= src_mtime:
                        continue
                shutil.copy2(RULES_SOURCE, dst)
                log(f"Synced rules {RULES_SOURCE} -> {dst}")
            except Exception as exc:
                log(f"sync_agent_rules warning ({dst}): {type(exc).__name__}: {exc}")
    except Exception as exc:
        log(f"sync_agent_rules warning: {type(exc).__name__}: {exc}")


def prune_old_artifacts(retention_days: int = RETENTION_DAYS) -> None:
    """Prune dated logs, backups, and done tickets older than retention_days; cap worker log size."""
    cutoff = time.time() - retention_days * 86400
    removed = 0
    try:
        candidates = [
            *BASE_DIR.glob("logs/*-20??-??-??.log"),
            *BACKUP_DIR.glob("*.bak"),
            *DONE_DIR.glob("*.json"),
        ]
        for p in candidates:
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
            except OSError:
                pass
        if removed:
            log(f"Pruned {removed} artifact(s) older than {retention_days} days")
        if LOG_FILE.is_file() and LOG_FILE.stat().st_size > MAX_WORKER_LOG_BYTES:
            lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
            LOG_FILE.write_text("\n".join(lines[-2000:]) + "\n", encoding="utf-8")
            log("Trimmed auto_heal_worker.log to last 2000 lines")
    except Exception as exc:
        log(f"prune_old_artifacts warning: {type(exc).__name__}: {exc}")


def is_proxy_reachable(env: dict | None = None, max_time: int = 4) -> bool:
    """Return True if at least one overseas endpoint responds through the local proxy."""
    for url in PROXY_CHECK_URLS:
        try:
            c = subprocess.run(
                ["curl", "-sI", "--max-time", str(max_time), url],
                env=env,
                capture_output=True,
                text=True,
                timeout=max_time + 4,
            )
            if c.returncode == 0:
                return True
        except Exception:
            continue
    return False


def ensure_codebuddy_auth_link() -> None:
    """Keep /root/.local/share/CodeBuddyExtension symlinked to persistent /root/.codebuddy/CodeBuddyExtension."""
    try:
        persist = CODEBUDDY_PERSIST_EXT
        local = CODEBUDDY_LOCAL_EXT
        local.parent.mkdir(parents=True, exist_ok=True)

        if local.is_symlink():
            try:
                if os.readlink(local) == str(persist):
                    persist.mkdir(parents=True, exist_ok=True)
                    return
            except OSError:
                pass
            local.unlink()
        elif local.exists():
            local_auth = local / CODEBUDDY_AUTH_REL
            persist_auth = persist / CODEBUDDY_AUTH_REL
            if local_auth.exists() and (
                not persist_auth.exists()
                or local_auth.stat().st_mtime > persist_auth.stat().st_mtime
            ):
                persist.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(local, persist, dirs_exist_ok=True)
                try:
                    os.chmod(persist_auth, 0o600)
                except OSError:
                    pass
            ts = datetime.now(TZ_CN).strftime("%Y%m%d-%H%M%S")
            backup = local.parent / f"{local.name}.prelink-{ts}"
            local.rename(backup)

        persist.mkdir(parents=True, exist_ok=True)
        local.symlink_to(persist)
        log(f"Linked {local} -> {persist} for persistent CodeBuddy login")
    except Exception as exc:
        log(f"ensure_codebuddy_auth_link warning: {type(exc).__name__}: {exc}")


def log(msg: str) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S CST")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")
        f.flush()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def snapshot_py_files() -> dict:
    return {p.name: file_sha256(p) for p in BASE_DIR.glob("*.py") if p.is_file()}


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_checker_decision(text: str) -> tuple:
    for m in re.finditer(r"\{[^{}]*\"decision\"[^{}]*\}", text, re.S):
        try:
            obj = json.loads(m.group(0))
            dec = str(obj.get("decision", "")).strip().upper()
            reason = str(obj.get("reason", "")).strip()
            if dec in ("APPROVE", "REJECT"):
                return dec, reason
        except Exception:
            continue
    upper = text.upper()
    if "REJECT" in upper:
        return "REJECT", text.strip()[-400:]
    if "APPROVE" in upper:
        return "APPROVE", text.strip()[-400:]
    return "REJECT", f"无法解析审核结论，保守回滚。原始输出：{text.strip()[-300:]}"


def run_agy(prompt: str, env: dict, timeout: int = 120) -> tuple:
    proc = subprocess.run(
        [
            "/root/.local/bin/agy",
            "--dangerously-skip-permissions",
            "--print-timeout", f"{max(timeout - 15, 30)}s",
            "--disable-slash-commands",
            "-p", prompt,
        ],
        cwd=str(BASE_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    out = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode, out


def run_codex(prompt: str, env: dict, timeout: int = 150) -> tuple:
    with tempfile.NamedTemporaryFile(mode="w+", suffix=".txt", delete=False) as tf:
        out_path = tf.name
    try:
        proc = subprocess.run(
            [
                "codex", "exec",
                "--skip-git-repo-check",
                "-C", str(BASE_DIR),
                "-o", out_path,
                prompt,
            ],
            cwd=str(BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = Path(out_path).read_text(encoding="utf-8", errors="replace").strip()
        if not out:
            out = (proc.stdout or proc.stderr or "").strip()
        return proc.returncode, out
    finally:
        Path(out_path).unlink(missing_ok=True)


def run_codebuddy(prompt: str, env: dict, timeout: int = 90) -> tuple:
    ensure_codebuddy_auth_link()
    cb_env = env.copy()
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        cb_env.pop(k, None)
    proc = subprocess.run(
        [
            "/root/.local/bin/codebuddy",
            "-p", prompt,
            "--no-session-persistence",
            "--tools", "",
        ],
        cwd=str(BASE_DIR),
        env=cb_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    out = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode, out


def ensure_proxy_healthy(env: dict) -> None:
    if is_proxy_reachable(env=env, max_time=4):
        return
    log("Proxy tunnel check failed on all endpoints; resetting ssh tunnel and waiting 8s...")
    subprocess.run(["pkill", "-f", "127.0.0.1:8888:127.0.0.1:8888"], capture_output=True)
    time.sleep(8)


def process_ticket(ticket_path: Path) -> None:
    ticket_id = ticket_path.stem
    try:
        ticket = json.loads(ticket_path.read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"Invalid ticket {ticket_path.name}: {exc}")
        ticket_path.unlink(missing_ok=True)
        return

    job_name = str(ticket.get("job_name", "unknown"))
    script_name = Path(str(ticket.get("script_name", ""))).name
    error_tail = str(ticket.get("error_tail", ""))
    today = datetime.now(TZ_CN).strftime("%Y-%m-%d")

    result = {
        "ticket_id": ticket_id,
        "job_name": job_name,
        "script_name": script_name,
        "date": today,
        "status": "rejected",
        "maker": "agy",
        "checker": "codex",
        "checker_decision": "REJECT",
        "checker_reason": "",
        "maker_summary": "",
        "diff": "",
        "backup_path": "",
        "finished_at": "",
    }

    def finish() -> None:
        result["finished_at"] = datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S CST")
        DONE_DIR.mkdir(parents=True, exist_ok=True)
        (DONE_DIR / f"{ticket_id}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ticket_path.unlink(missing_ok=True)
        st = result["status"]
        dec = result["checker_decision"]
        log(f"Ticket {ticket_id} finished: status={st} decision={dec} maker={result['maker']} checker={result['checker']}")

    target = BASE_DIR / script_name
    if not script_name.endswith(".py") or script_name in PROTECTED_FILES or not target.exists():
        result["checker_reason"] = f"目标脚本不受自动修复允许或不存在: {script_name}"
        finish()
        return

    state = load_state()
    day_counts = state.setdefault(today, {})
    if job_name != "test_drill" and day_counts.get(job_name, 0) >= 1:
        result["status"] = "skipped_limit"
        result["checker_reason"] = f"今日任务 {job_name} 已触发过自动修复（每日上限 1 次），触发熔断保护。"
        finish()
        return
    if job_name != "test_drill":
        day_counts[job_name] = day_counts.get(job_name, 0) + 1
        save_state(state)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts_tag = datetime.now(TZ_CN).strftime("%Y%m%d-%H%M%S")
    backup_path = BACKUP_DIR / f"{script_name}.{ts_tag}.bak"
    shutil.copy2(target, backup_path)
    result["backup_path"] = str(backup_path)
    before_hashes = snapshot_py_files()
    before_text = target.read_text(encoding="utf-8", errors="replace")

    env = os.environ.copy()
    cur_path = env.get("PATH", "")
    env["PATH"] = f"/root/.local/bin:{cur_path}"

    ensure_proxy_healthy(env)

    MAX_ROUNDS = 2
    rework_feedback = ""
    maker_used = "agy"

    for round_idx in range(1, MAX_ROUNDS + 1):
        # Always start each round from clean backed-up baseline
        if round_idx > 1:
            shutil.copy2(backup_path, target)

        feedback_section = ""
        if rework_feedback:
            feedback_section = (
                f"\n上一轮修复未通过审查/语法校验，请务必针对以下具体问题修正后重新修改（第 {round_idx}/{MAX_ROUNDS} 轮，最后机会）：\n"
                f"{rework_feedback}\n"
            )

        maker_prompt = (
            f"你是群晖定时任务的自动修复助手。任务 `{job_name}` 运行脚本 `/ai-briefing/{script_name}` 时报错。\n"
            f"报错日志末尾如下：\n```\n{error_tail[-2500:]}\n```\n"
            f"{feedback_section}\n"
            f"严格要求：\n"
            f"1. 只允许修改 `/ai-briefing/{script_name}` 这一个文件，绝对不要修改、新建或删除任何其他文件。\n"
            f"2. 只做最小化精准修复以解决上述报错，不要重构无关代码。\n"
            f"3. 不要执行飞书推送或发送任何外部通知。\n"
            f"4. 如果报错明显是外部网络/接口故障而非代码 bug，请不要修改代码，直接说明原因即可。\n"
            f"5. 修改完成后，用简短中文说明你改了什么。"
        )

        # Step 1: Maker (try agy first; if agy hits CLI/network/permission error with no edit, fallback to codex)
        if maker_used == "agy":
            log(f"[{ticket_id}] Round {round_idx}/{MAX_ROUNDS}: Invoking agy (Maker) on {script_name}...")
            agy_failed_net = False
            try:
                rc, out = run_agy(maker_prompt, env, timeout=100)
                result["maker_summary"] = out[-1200:]
                out_low = out.lower()
                agy_blocked = (rc != 0) or ("no output produced" in out_low) or ("auto-denied" in out_low) or (not out.strip())
                if agy_blocked and target.read_text(encoding="utf-8", errors="replace") == before_text:
                    agy_failed_net = True
                    log(f"[{ticket_id}] agy blocked/failed (rc={rc}) without edits; falling back to codex as Maker...")
            except Exception as exc:
                agy_failed_net = True
                result["maker_summary"] = f"agy 调用异常: {type(exc).__name__}: {exc}"
                log(f"[{ticket_id}] agy exception ({exc}); falling back to codex as Maker...")

            if agy_failed_net:
                maker_used = "codex"
                result["maker"] = "codex"
                result["checker"] = "codebuddy"

        if maker_used == "codex":
            log(f"[{ticket_id}] Round {round_idx}/{MAX_ROUNDS}: Invoking codex (Maker) on {script_name}...")
            try:
                rc2, out2 = run_codex(maker_prompt, env, timeout=130)
                result["maker_summary"] = f"[codex 修复 R{round_idx}]\n{out2[-1000:]}"
            except Exception as exc:
                shutil.copy2(backup_path, target)
                result["checker_reason"] = f"Maker 调用异常: {type(exc).__name__}: {exc}"
                finish()
                return

        # Scope guardrail
        after_hashes = snapshot_py_files()
        unexpected = [
            name for name, h in after_hashes.items()
            if name != script_name and before_hashes.get(name) != h
        ]
        if unexpected:
            shutil.copy2(backup_path, target)
            result["checker_reason"] = f"安全拦截：Maker 改动了非目标文件 {unexpected}，已回滚目标文件。"
            finish()
            return

        after_text = target.read_text(encoding="utf-8", errors="replace")
        if after_text == before_text:
            result["status"] = "no_change"
            result["checker_reason"] = f"{maker_used} 判断无需修改代码或未产生改动。"
            finish()
            return

        diff_lines = list(difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=f"{script_name} (before)",
            tofile=f"{script_name} (after)",
            n=3,
        ))
        diff_text = "".join(diff_lines)
        result["diff"] = diff_text[:4000]
        result["rounds"] = round_idx

        # Syntax guardrail (retryable on Round 1)
        try:
            py_compile.compile(str(target), doraise=True)
        except py_compile.PyCompileError as exc:
            if round_idx < MAX_ROUNDS:
                rework_feedback = f"语法检查未通过（py_compile）：{exc}"
                log(f"[{ticket_id}] Round {round_idx} syntax error; retrying Round {round_idx + 1}...")
                continue
            shutil.copy2(backup_path, target)
            result["checker_reason"] = f"语法检查未通过（已自动回滚）: {exc}"
            finish()
            return

        # Step 2: Adversarial Checker (always a DIFFERENT AI from Maker)
        checker_name = "codex" if maker_used == "agy" else "codebuddy"
        result["checker"] = checker_name
        log(f"[{ticket_id}] Round {round_idx}/{MAX_ROUNDS}: Invoking {checker_name} (Checker) to review diff of {script_name}...")
        checker_prompt = (
            f"你是严格但务实的对抗式代码审查员（Checker）。请只做只读审查，绝对不要修改任何文件或运行外部推送命令。\n"
            f"原则：只报真实 Bug 与安全隐患，不因代码风格、注释或个人偏好打回。\n"
            f"定时任务 `{job_name}` 运行 `{script_name}` 报以下错误：\n```\n{error_tail[-1800:]}\n```\n\n"
            f"另一位 AI（{maker_used}，第 {round_idx}/{MAX_ROUNDS} 轮）提出了如下修复 diff：\n```diff\n{diff_text[:3500]}\n```\n\n"
            f"对抗式审查清单（逐项挑刺）：\n"
            f"1. 精准度与边界：是否真正修复了上述报错？是否处理了 None / 空值 / 缺失字段边界，避免引入新异常？\n"
            f"2. 飞书与吞错：若涉及飞书卡片，是否避开了 Schema 2.0 非法属性（如 column_set/column 不支持 padding），且未静默吞掉 code!=0 报错？\n"
            f"3. 最小改动：是否只做了最小化修改，没有误改无关逻辑？\n"
            f"4. 安全性：无删文件、无泄露密钥、无死循环刷飞书风险？\n\n"
            f"请只输出一行合法 JSON（不要多余文字）：\n"
            f"{{\"decision\": \"APPROVE\" 或 \"REJECT\", \"reason\": \"简短中文审查意见（若 REJECT 请给出明确可执行的修正点）\"}}"
        )
        pre_check_hash = file_sha256(target)
        try:
            if checker_name == "codex":
                _, checker_out = run_codex(checker_prompt, env, timeout=120)
            else:
                _, checker_out = run_codebuddy(checker_prompt, env, timeout=90)
        except Exception as exc:
            shutil.copy2(backup_path, target)
            result["checker_reason"] = f"{checker_name} 审查调用异常（保守回滚）: {type(exc).__name__}: {exc}"
            finish()
            return

        if file_sha256(target) != pre_check_hash:
            shutil.copy2(backup_path, target)
            result["checker_reason"] = "安全拦截：Checker 修改了文件，已保守回滚。"
            finish()
            return

        decision, reason = parse_checker_decision(checker_out)
        result["checker_decision"] = decision
        result["checker_reason"] = reason

        if decision == "APPROVE":
            result["status"] = "approved"
            break

        if round_idx < MAX_ROUNDS:
            rework_feedback = f"Checker ({checker_name}) 打回意见：{reason}"
            log(f"[{ticket_id}] Round {round_idx} REJECTED ({reason[:120]}); retrying Round {round_idx + 1}...")
            continue

        shutil.copy2(backup_path, target)
        result["status"] = "rejected"

    finish()


_feishu_bot_proc = None
_FEISHU_BOT_MTIME_FILE = BASE_DIR / "logs/.feishu_bot_mtime"


def ensure_feishu_ai_bot() -> None:
    global _feishu_bot_proc
    bot_script = BASE_DIR / "feishu_ai_bot.py"
    cfg_file = BASE_DIR / "feishu_ai_config.json"
    deps_dir = BASE_DIR / "feishu_deps"
    if not bot_script.exists() or not cfg_file.exists():
        return
    if not (deps_dir / "lark_oapi").exists() or not (deps_dir / "docx").exists() or not (deps_dir / "openpyxl").exists() or not (deps_dir / "pptx").exists():
        log("Installing lark-oapi + Office libs into /ai-briefing/feishu_deps...")
        deps_dir.mkdir(parents=True, exist_ok=True)
        clean_env = os.environ.copy()
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            clean_env.pop(k, None)
        res = subprocess.run(
            ["python3", "-m", "pip", "install", "--no-cache-dir", "--break-system-packages", "--upgrade",
             "--target", str(deps_dir), "-i", "https://pypi.tuna.tsinghua.edu.cn/simple",
             "lark-oapi", "requests", "python-docx", "openpyxl", "python-pptx"],
            env=clean_env, capture_output=True, text=True, timeout=180,
        )
        if res.returncode != 0:
            log("deps install failed: " + (res.stderr or res.stdout)[-400:])
            return
        log("lark-oapi + Office libs installed OK; restarting feishu_ai_bot.py to pick up PYTHONPATH")
        subprocess.run(["pkill", "-f", "/ai-briefing/feishu_ai_bot.py"], capture_output=True)
        time.sleep(1)

    cur_mtime = f"{bot_script.stat().st_mtime:.3f}"
    loaded_mtime = _FEISHU_BOT_MTIME_FILE.read_text(encoding="utf-8").strip() if _FEISHU_BOT_MTIME_FILE.exists() else ""
    chk = subprocess.run(["pgrep", "-f", "/ai-briefing/feishu_ai_bot.py"], capture_output=True)
    running = (chk.returncode == 0) or (_feishu_bot_proc is not None and _feishu_bot_proc.poll() is None)

    if running and loaded_mtime == cur_mtime:
        return

    try:
        py_compile.compile(str(bot_script), doraise=True)
    except py_compile.PyCompileError as exc:
        log(f"feishu_ai_bot.py syntax error (skip reload): {exc}")
        return

    if running:
        log(f"feishu_ai_bot.py updated ({loaded_mtime or 'legacy'} -> {cur_mtime}); reloading...")
        subprocess.run(["pkill", "-f", "/ai-briefing/feishu_ai_bot.py"], capture_output=True)
        time.sleep(1.5)

    bot_log = open(BASE_DIR / "logs/feishu_ai_bot.log", "a", encoding="utf-8")
    clean_env = os.environ.copy()
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        clean_env.pop(k, None)
    _feishu_bot_proc = subprocess.Popen(
        ["python3", str(bot_script)],
        cwd="/workspace", env=clean_env, stdout=bot_log, stderr=bot_log,
    )
    _FEISHU_BOT_MTIME_FILE.parent.mkdir(parents=True, exist_ok=True)
    _FEISHU_BOT_MTIME_FILE.write_text(cur_mtime, encoding="utf-8")
    log(f"Started feishu_ai_bot.py (PID={_feishu_bot_proc.pid}, mtime={cur_mtime})")


def main() -> None:
    ensure_codebuddy_auth_link()
    sync_agent_rules()
    ensure_feishu_ai_bot()
    prune_old_artifacts()
    export_recent_chat_context()
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    DONE_DIR.mkdir(parents=True, exist_ok=True)
    start_mtime = Path(__file__).stat().st_mtime
    log(f"Auto-heal worker started (PID={os.getpid()})")
    try:
        tlog = Path("/var/log/proxy-tunnel.log").read_text(encoding="utf-8", errors="replace").splitlines()[-8:]
        log("proxy-tunnel.log tail: " + " | ".join(tlog))
        ok = is_proxy_reachable(max_time=5)
        log(f"proxy startup dual-target health: ok={ok}")
    except Exception as exc:
        log(f"diag error: {exc}")
    last_proxy_check = 0.0
    last_rules_sync = time.time()
    last_chat_export = time.time()
    last_prune = time.time()
    proxy_fail_streak = 0
    while True:
        try:
            if Path(__file__).stat().st_mtime != start_mtime:
                log("auto_heal_worker.py updated on disk; exiting to reload...")
                return
            for p in sorted(PENDING_DIR.glob("*.json")):
                process_ticket(p)
            now_ts = time.time()
            if now_ts - last_proxy_check >= PROXY_WATCHDOG_INTERVAL_SEC:
                last_proxy_check = now_ts
                if is_proxy_reachable(max_time=8):
                    proxy_fail_streak = 0
                else:
                    proxy_fail_streak += 1
                    log(f"Proxy watchdog dual-target check failed ({proxy_fail_streak}/3)")
                    if proxy_fail_streak >= 3:
                        log("Proxy watchdog resetting stalled SSH tunnel...")
                        subprocess.run(["pkill", "-f", "127.0.0.1:8888:127.0.0.1:8888"], capture_output=True)
                        proxy_fail_streak = 0
                        time.sleep(6)
            ensure_feishu_ai_bot()
            if now_ts - last_rules_sync >= 300:
                last_rules_sync = now_ts
                sync_agent_rules()
            if now_ts - last_chat_export >= 1800:
                last_chat_export = now_ts
                export_recent_chat_context()
            if now_ts - last_prune >= 86400:
                last_prune = now_ts
                prune_old_artifacts()
        except Exception as exc:
            log(f"Worker loop error: {type(exc).__name__}: {exc}")
        time.sleep(5)


if __name__ == "__main__":
    main()
