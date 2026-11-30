#!/usr/bin/env bash
set -euo pipefail

mkdir -p /root/.ssh /root/.codex
chmod 700 /root/.ssh

if [[ -f /run/secrets/id_ed25519_overseas ]]; then
  cp /run/secrets/id_ed25519_overseas /root/.ssh/id_ed25519_overseas
  chmod 600 /root/.ssh/id_ed25519_overseas
fi

cat > /etc/profile.d/proxy.sh << "PENV"
export PATH="/root/.local/bin:$PATH"
export HTTP_PROXY="http://127.0.0.1:8888"
export HTTPS_PROXY="http://127.0.0.1:8888"
export ALL_PROXY="http://127.0.0.1:8888"
export http_proxy="http://127.0.0.1:8888"
export https_proxy="http://127.0.0.1:8888"
export NO_PROXY="localhost,127.0.0.1,codebuddy.cn,.codebuddy.cn,.tencent.com,.qq.com"
export no_proxy="localhost,127.0.0.1,codebuddy.cn,.codebuddy.cn,.tencent.com,.qq.com"
PENV

grep -q "/etc/profile.d/proxy.sh" /root/.bashrc 2>/dev/null || echo "source /etc/profile.d/proxy.sh" >> /root/.bashrc

# 开启 tmux 触屏滚动，手机 Termius 直接手指上滑翻历史
printf "set -g mouse on\nset -g history-limit 20000\n" > /root/.tmux.conf
touch /var/log/proxy-tunnel.log

# 后台守护 1：可选的 SSH 加密隧道出海（不在公网暴露代理端口）
if [[ -f /root/.ssh/id_ed25519_overseas && -n "${PROXY_SSH_HOST:-}" && "${PROXY_SSH_HOST}" != *"YOUR_PROXY_VPS_IP"* ]]; then
  (
    while true; do
      echo "[$(date "+%F %T")] Starting SSH proxy tunnel to ${PROXY_SSH_HOST}..." >> /var/log/proxy-tunnel.log
      ssh -N \
        -i /root/.ssh/id_ed25519_overseas \
        -o BatchMode=yes \
        -o ExitOnForwardFailure=yes \
        -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=3 \
        -o StrictHostKeyChecking=accept-new \
        -L 127.0.0.1:8888:127.0.0.1:8888 \
        "${PROXY_SSH_HOST}" >> /var/log/proxy-tunnel.log 2>&1 || true
      echo "[$(date "+%F %T")] Tunnel exited, retrying in 5s..." >> /var/log/proxy-tunnel.log
      sleep 5
    done
  ) &
fi

# 后台守护 2：双 AI 互审自愈 Worker + 飞书长连接机器人（支持热重载）
(
  while true; do
    if [ -f /ai-briefing/auto_heal_worker.py ]; then
      python3 /ai-briefing/auto_heal_worker.py >> /ai-briefing/logs/auto_heal_worker.log 2>&1 || true
    fi
    sleep 5
  done
) &

exec tail -f /var/log/proxy-tunnel.log
