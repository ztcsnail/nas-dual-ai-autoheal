#!/usr/bin/env python3
"""
Host-side Synology Drive sync bridge for Docker bind-mounted writes.

Why: On Synology DSM (e.g. DS220+ / DSM 7.x / Drive Server 4.x), files written inside
Docker bind mounts often bypass host-level Synology Drive change notifications
(fanotify/synotify mount-level blind spot). Running a timestamp-preserving
`touch -c -m -r` on the host triggers Synology Drive indexing without modifying
file content, mtime, inode, ACL, or creating conflict copies.
"""
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ_CN = timezone(timedelta(hours=8))
DEFAULT_WATCH_ROOT = Path(
    os.environ.get("DRIVE_WATCH_ROOT")
    or os.environ.get("NAS_WORKSPACE_DIR")
    or (Path.home() / "workspace")
)
CFG_DIR = Path(os.environ.get("AI_BRIEFING_CFG_DIR") or (Path.home() / ".config/ai-briefing"))
STATE_PATH = CFG_DIR / "drive_sync_bridge_state.json"
LOG_PATH = Path(os.environ.get("AI_BRIEFING_LOG_DIR") or (Path.home() / "ai-briefing/logs")) / "drive_sync_bridge.log"

SKIP_DIRS = {"@eaDir", "#recycle", ".git", ".venv", "__pycache__", "node_modules", ".visit-state"}
SKIP_PREFIXES = (".", "~$")
SKIP_SUFFIXES = (".tmp", ".part", ".crdownload", ".sync_tmp", ".swp")

WINDOW_SEC = int(os.environ.get("DRIVE_BRIDGE_WINDOW_SEC", "900"))    # 15 min
QUIET_SEC = int(os.environ.get("DRIVE_BRIDGE_QUIET_SEC", "3"))        # >=3s quiet after write
PRUNE_AGE_SEC = int(os.environ.get("DRIVE_BRIDGE_PRUNE_SEC", "86400"))


def _log(msg: str, log_path: Path = LOG_PATH) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S CST")
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")


def _load_state(state_path: Path = STATE_PATH) -> dict:
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict, state_path: Path = STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(state_path.parent), prefix=".drive_bridge.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, str(state_path))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _should_skip_file(name: str) -> bool:
    if any(name.startswith(p) for p in SKIP_PREFIXES):
        return True
    lower = name.lower()
    return any(lower.endswith(s) for s in SKIP_SUFFIXES)


def _touch_preserve_mtime(fpath: str) -> subprocess.CompletedProcess:
    touch_bin = "/bin/touch" if os.path.exists("/bin/touch") else "touch"
    return subprocess.run(
        [touch_bin, "-c", "-m", "-r", fpath, fpath],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def scan_once(
    watch_root: Path = DEFAULT_WATCH_ROOT,
    state_path: Path = STATE_PATH,
    log_path: Path = LOG_PATH,
    window_sec: int = WINDOW_SEC,
    quiet_sec: int = QUIET_SEC,
    dry_run: bool = False,
) -> int:
    if not watch_root.is_dir():
        return 0
    now = time.time()
    state = _load_state(state_path)
    changed = False
    triggered = 0

    for root, dirs, files in os.walk(str(watch_root)):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for fname in files:
            if _should_skip_file(fname):
                continue
            fpath = os.path.join(root, fname)
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            age = now - st.st_mtime
            if age < quiet_sec or age > window_sec:
                continue
            sig = [st.st_mtime_ns, st.st_size]
            prev = state.get(fpath)
            if prev and prev.get("sig") == sig:
                continue
            if not dry_run:
                res = _touch_preserve_mtime(fpath)
                if res.returncode != 0:
                    _log(f"TOUCH_ERR rc={res.returncode} file={fpath} err={res.stderr.strip()}", log_path)
                    continue
            state[fpath] = {"sig": sig, "seen_at": int(now)}
            changed = True
            triggered += 1
            rel = os.path.relpath(fpath, str(watch_root))
            tag = "(dry)" if dry_run else ""
            _log(f"SYNC_TRIGGERED{tag}: {rel} (size={st.st_size})", log_path)

    stale = [k for k, v in state.items() if now - float(v.get("seen_at", 0)) > PRUNE_AGE_SEC]
    for k in stale:
        del state[k]
        changed = True

    if changed and not dry_run:
        _save_state(state, state_path)
    return triggered


def run_forever(interval_sec: int = 45, watch_root: Path = DEFAULT_WATCH_ROOT) -> None:
    _log(f"drive_docker_sync_bridge thread started (interval={interval_sec}s, root={watch_root})")
    while True:
        try:
            scan_once(watch_root=watch_root)
        except Exception as exc:
            _log(f"SCAN_ERR: {type(exc).__name__}: {exc}")
        time.sleep(interval_sec)


if __name__ == "__main__":
    count = scan_once()
    print(f"drive_docker_sync_bridge scan_once complete: triggered={count}")
