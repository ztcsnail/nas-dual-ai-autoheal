#!/bin/sh
# Idempotent boot starter for Synology host services (scheduler.py + home-proxy sing-box)
if ! ps -ef | grep "${APP_DIR:-/volume1/homes/YOUR_NAS_USER/ai-briefing}/scheduler.py" | grep -v grep >/dev/null 2>&1; then
  nohup /usr/bin/python3 ${APP_DIR:-/volume1/homes/YOUR_NAS_USER/ai-briefing}/scheduler.py >/dev/null 2>&1 &
fi
if ! ps -ef | grep "/volume1/docker/home-proxy/run-home-proxy.sh" | grep -v grep >/dev/null 2>&1; then
  nohup /volume1/docker/home-proxy/run-home-proxy.sh >/dev/null 2>&1 &
fi
