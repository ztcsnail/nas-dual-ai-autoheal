#!/usr/bin/env python3
"""Feishu WebSocket Long-Connection Bot for controlling Synology AI CLIs
(codex / agy / codebuddy) directly from mobile/desktop Feishu chat.
Runs inside codex-agent container:
  - Connects directly to Feishu (NO overseas proxy)
  - Spawns codex/agy with overseas proxy, codebuddy direct
  - Operates in /workspace (mounted NAS workspace directory)
"""
import collections
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Ensure proxy env vars are NOT set for Feishu WebSocket / REST calls
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(_k, None)

DEPS_DIR = "/ai-briefing/feishu_deps"
if os.path.isdir(DEPS_DIR) and DEPS_DIR not in sys.path:
    sys.path.insert(0, DEPS_DIR)

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

TZ_CN = timezone(timedelta(hours=8))
BASE_DIR = Path("/ai-briefing")
CFG_FILE = BASE_DIR / "feishu_ai_config.json"
LOG_FILE = BASE_DIR / "logs/feishu_ai_bot.log"
STATE_FILE = BASE_DIR / "feishu_ai_state.json"
CHAT_LOG_FILE = BASE_DIR / "feishu_chat_history.jsonl"


def append_chat_history(engine: str, prompt: str) -> None:
    try:
        rec = {"ts": int(time.time()), "engine": engine, "text": prompt[:500]}
        with open(CHAT_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
    except Exception as exc:
        log(f"append_chat_history warning: {exc}")


def log(msg: str) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S CST")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")
        f.flush()


def load_cfg() -> dict:
    return json.loads(CFG_FILE.read_text(encoding="utf-8"))


def save_cfg(cfg: dict) -> None:
    CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"chats": {}}


def save_state(st: dict) -> None:
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


class FeishuAIBot:
    def __init__(self) -> None:
        self.cfg = load_cfg()
        self.client = (
            lark.Client.builder()
            .app_id(self.cfg["app_id"])
            .app_secret(self.cfg["app_secret"])
            .log_level(lark.LogLevel.WARNING)
            .build()
        )
        self.seen_ids = collections.deque(maxlen=500)
        self.seen_lock = threading.Lock()
        self.chat_locks: dict = {}
        self.state = load_state()

    def _get_chat_lock(self, chat_id: str) -> threading.Lock:
        with self.seen_lock:
            if chat_id not in self.chat_locks:
                self.chat_locks[chat_id] = threading.Lock()
            return self.chat_locks[chat_id]

    def _build_card_json(self, title: str, color: str, content: str, footer: str = "") -> str:
        elements = [{"tag": "markdown", "content": content[:3800]}]
        if footer:
            elements.append({"tag": "markdown", "content": f"<font color='grey'>{footer}</font>"})
        card = {
            "schema": "2.0",
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": color,
            },
            "body": {"elements": elements},
        }
        return json.dumps(card, ensure_ascii=False)

    def reply_text(self, message_id: str, text: str) -> None:
        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self.client.im.v1.message.reply(req)
        if not resp.success():
            log(f"reply_text failed: code={resp.code} msg={resp.msg}")

    def send_card(self, chat_id: str, title: str, color: str, content: str, footer: str = "") -> None:
        # Split long output cleanly
        chunks = []
        remaining = content.strip() or "(无输出)"
        while len(remaining) > 3500:
            cut = remaining.rfind("\n", 0, 3500)
            if cut < 1000:
                cut = 3500
            chunks.append(remaining[:cut])
            remaining = remaining[cut:].lstrip("\n")
        chunks.append(remaining)

        for idx, chunk in enumerate(chunks, 1):
            t = title if len(chunks) == 1 else f"{title}（{idx}/{len(chunks)}）"
            req = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("interactive")
                    .content(self._build_card_json(t, color, chunk, footer))
                    .build()
                )
                .build()
            )
            resp = self.client.im.v1.message.create(req)
            if not resp.success():
                log(f"send_card failed: code={resp.code} msg={resp.msg}")

    def _ai_env(self, use_proxy: bool) -> dict:
        env = os.environ.copy()
        cur_path = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["PATH"] = f"/root/.local/bin:{cur_path}"
        env["PYTHONPATH"] = "/ai-briefing/feishu_deps"
        if use_proxy:
            px = self.cfg.get("proxy_url", "http://127.0.0.1:8888")
            env["HTTP_PROXY"] = px
            env["HTTPS_PROXY"] = px
            env["ALL_PROXY"] = px
            env["http_proxy"] = px
            env["https_proxy"] = px
            env["NO_PROXY"] = "localhost,127.0.0.1,codebuddy.cn,.codebuddy.cn,.tencent.com,.qq.com"
            env["no_proxy"] = env["NO_PROXY"]
        return env

    def _run_engine(self, engine: str, prompt: str, history: list) -> tuple:
        workspace = self.cfg.get("workspace", "/workspace")
        # Include recent 3 turns of context for natural multi-turn chat
        ctx_block = ""
        if history:
            parts = []
            for h in history[-3:]:
                parts.append(f"用户：{h['u']}\n助手：{h['a'][:600]}")
            ctx_block = "【最近对话上下文】\n" + "\n---\n".join(parts) + "\n\n【当前用户指令】\n"
        full_prompt = ctx_block + prompt

        t0 = time.time()
        if engine in ("codex", "deep"):
            env = self._ai_env(use_proxy=True)
            effort = "high" if engine == "deep" else "low"
            with tempfile.NamedTemporaryFile(mode="w+", suffix=".txt", delete=False) as tf:
                out_path = tf.name
            try:
                proc = subprocess.run(
                    [
                        "codex", "exec",
                        "--ephemeral",
                        "--skip-git-repo-check",
                        "-c", f'model_reasoning_effort="{effort}"',
                        "-C", workspace,
                        "-o", out_path,
                        full_prompt,
                    ],
                    cwd=workspace, env=env, capture_output=True, text=True, timeout=240,
                )
                out = Path(out_path).read_text(encoding="utf-8", errors="replace").strip()
                if not out:
                    out = (proc.stdout or proc.stderr or "").strip()
                return proc.returncode, out, round(time.time() - t0, 1)
            finally:
                Path(out_path).unlink(missing_ok=True)

        elif engine == "agy":
            env = self._ai_env(use_proxy=True)
            proc = subprocess.run(
                ["/root/.local/bin/agy", "--mode", "accept-edits", "--print-timeout", "200s", "-p", full_prompt],
                cwd=workspace, env=env, capture_output=True, text=True, timeout=220,
            )
            out = (proc.stdout or proc.stderr or "").strip()
            return proc.returncode, out, round(time.time() - t0, 1)

        elif engine == "cb":
            env = self._ai_env(use_proxy=False)
            proc = subprocess.run(
                [
                    "/root/.local/bin/codebuddy",
                    "--no-session-persistence",
                    "--permission-mode", "acceptEdits",
                    "-p", full_prompt,
                ],
                cwd=workspace, env=env, capture_output=True, text=True, timeout=220,
            )
            out = (proc.stdout or proc.stderr or "").strip()
            return proc.returncode, out, round(time.time() - t0, 1)

        return 1, f"未知引擎: {engine}", 0.0

    def handle_message_async(self, chat_id: str, message_id: str, sender_open_id: str, text: str) -> None:
        # Check / auto-bind owner allowlist
        allowed = self.cfg.get("allowed_open_ids") or []
        if not allowed and self.cfg.get("auto_bind_first_user", True) and sender_open_id:
            self.cfg["allowed_open_ids"] = [sender_open_id]
            save_cfg(self.cfg)
            log(f"Auto-bound owner open_id: {sender_open_id}")
        elif allowed and sender_open_id not in allowed:
            log(f"Ignored message from unauthorized open_id={sender_open_id}")
            return

        # Strip @mentions
        clean = re.sub(r"@_user_\d+\s*", "", text).strip()
        if not clean:
            return

        chat_state = self.state.setdefault("chats", {}).setdefault(
            chat_id, {"engine": self.cfg.get("default_engine", "codex"), "history": []}
        )

        # Built-in commands
        if clean in ("/help", "帮助", "?"):
            help_md = (
                "**群晖 AI 飞书遥控指令**\n"
                "- 直接发文字：使用当前默认引擎（当前：`{eng}`）\n"
                "- `/cb 你的问题`：单次用 CodeBuddy（国内直连，速度最快）\n"
                "- `/codex 你的问题`：单次用 Codex 快速模式处理\n"
                "- `/deep 你的问题`：单次用 Codex 高深度思考处理复杂任务\n"
                "- `/agy 你的问题`：单次用 Antigravity (`agy`) 处理\n"
                "- `/engine cb|codex|agy`：切换默认引擎（日常推荐 `/engine cb`）\n"
                "- `/new`：清空当前对话上下文，开新话题\n"
                "- 工作目录：`/workspace`（群晖挂载工作目录）"
            ).format(eng=chat_state.get("engine", "codex"))
            self.send_card(chat_id, "🤖 群晖 AI 助手｜使用说明", "blue", help_md)
            return

        if clean == "/new":
            chat_state["history"] = []
            save_state(self.state)
            self.reply_text(message_id, "✅ 已清空上下文，开启新对话。")
            return

        m_eng = re.match(r"^/engine\s+(codex|agy|cb|codebuddy)$", clean, re.I)
        if m_eng:
            eng = m_eng.group(1).lower()
            if eng == "codebuddy":
                eng = "cb"
            chat_state["engine"] = eng
            save_state(self.state)
            self.reply_text(message_id, f"✅ 默认引擎已切换为：{eng}")
            return

        engine = chat_state.get("engine", "codex")
        prompt = clean
        m_pref = re.match(r"^/(codex|deep|agy|cb|codebuddy)(?:\s+|(?=[^\x00-\x7f]))(.+)$", clean, re.I | re.S)
        if m_pref:
            eng_raw = m_pref.group(1).lower()
            engine = "cb" if eng_raw == "codebuddy" else eng_raw
            prompt = m_pref.group(2).strip()

        append_chat_history(engine, prompt)

        lock = self._get_chat_lock(chat_id)
        with lock:
            self.reply_text(message_id, f"⏳ 收到，正在用 {engine} 处理（工作区 /workspace）…")
            log(f"Running engine={engine} chat={chat_id} prompt={prompt[:80]}")
            try:
                rc, out, elapsed = self._run_engine(engine, prompt, chat_state.get("history", []))
            except subprocess.TimeoutExpired:
                log(f"Timeout engine={engine} chat={chat_id}")
                self.send_card(chat_id, f"⏱️ {engine} 处理超时", "orange", "任务执行超过 4 分钟已自动中止，建议拆小任务或在 Termius 里运行。")
                return
            except Exception as exc:
                log(f"Error engine={engine} chat={chat_id}: {type(exc).__name__}: {exc}")
                self.send_card(chat_id, f"❌ {engine} 执行异常", "red", f"`{type(exc).__name__}: {exc}`")
                return

            log(f"Finished engine={engine} rc={rc} elapsed={elapsed}s out_len={len(out)}")

            if rc == 0 and out:
                hist = chat_state.setdefault("history", [])
                hist.append({"u": prompt[:500], "a": out[:1500]})
                chat_state["history"] = hist[-6:]
                save_state(self.state)

            color = "turquoise" if rc == 0 else "orange"
            title = f"🤖 群晖 {engine.upper()} 回复"
            footer = f"耗时 {elapsed}s · 退出码 {rc} · 引擎 {engine} · 发 /new 可开新话题"
            self.send_card(chat_id, title, color, out or "(无输出)", footer)

    def on_message_received(self, data: P2ImMessageReceiveV1) -> None:
        try:
            event = data.event
            msg = event.message
            msg_id = msg.message_id
            with self.seen_lock:
                if msg_id in self.seen_ids:
                    return
                self.seen_ids.append(msg_id)

            if msg.message_type != "text":
                return
            content = json.loads(msg.content or "{}")
            text = str(content.get("text", "")).strip()
            chat_id = msg.chat_id
            sender_open_id = ""
            if event.sender and event.sender.sender_id:
                sender_open_id = event.sender.sender_id.open_id or ""

            t = threading.Thread(
                target=self.handle_message_async,
                args=(chat_id, msg_id, sender_open_id, text),
                daemon=True,
            )
            t.start()
        except Exception as exc:
            log(f"on_message_received error: {type(exc).__name__}: {exc}")

    def run(self) -> None:
        log(f"Starting Feishu AI Bot WebSocket (app_id={self.cfg['app_id']})...")
        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self.on_message_received)
            .register_p2_im_message_message_read_v1(lambda _data: None)
            .build()
        )
        ws_client = lark.ws.Client(
            self.cfg["app_id"],
            self.cfg["app_secret"],
            event_handler=handler,
            log_level=lark.LogLevel.INFO,
        )
        ws_client.start()


if __name__ == "__main__":
    FeishuAIBot().run()
