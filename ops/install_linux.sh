#!/usr/bin/env bash
# One-shot installer for a fresh Debian/Ubuntu adapter host.
#
# Prerequisites (uploaded beforehand):
#   /opt/onebot-adapter/onebot_adapter/    <- adapter package
#   /etc/onebot-adapter/adapter.json       <- configuration
#
# The script is idempotent: re-running it only refreshes deps/unit/state.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

ADAPTER_DIR=/opt/onebot-adapter
CONFIG_DIR=/etc/onebot-adapter
LOG_DIR=/var/log/onebot-adapter
RUN_DIR=/run/onebot-adapter
CONFIG=$CONFIG_DIR/adapter.json

echo "== 1/6 prerequisites =="
command -v python3 >/dev/null || { echo "python3 missing"; exit 1; }
python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    sys.exit("python >= 3.10 required, found " + sys.version.split()[0])
print("python", sys.version.split()[0])
PY

echo "== 2/6 python dependency (websockets) =="
if ! python3 -c "import websockets" 2>/dev/null; then
    apt-get update -qq
    apt-get install -y -qq python3-websockets
fi
python3 -c "import websockets; print('websockets', websockets.__version__)"

echo "== 3/6 directories =="
install -d -m 755 "$ADAPTER_DIR" "$CONFIG_DIR" "$LOG_DIR" "$RUN_DIR"
[ -f "$CONFIG" ] || { echo "missing $CONFIG (upload it first)"; exit 1; }
if [ -d "$ADAPTER_DIR/ops" ]; then
  chmod +x "$ADAPTER_DIR"/ops/*.sh 2>/dev/null || true
  ln -sf "$ADAPTER_DIR/ops/status.sh" /usr/local/bin/onebot-status
  ln -sf "$ADAPTER_DIR/ops/headed_up.sh" /usr/local/bin/onebot-up
fi

echo "== 4/6 config check =="
cd "$ADAPTER_DIR"
python3 -m onebot_adapter --config "$CONFIG" --check

echo "== 5/6 systemd unit =="
cat > /etc/systemd/system/onebot-adapter.service <<'UNIT'
[Unit]
Description=OneBot V11 adapter gateway for AstrBot
After=network-online.target docker.service
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
WorkingDirectory=/opt/onebot-adapter
ExecStart=/usr/bin/python3 -m onebot_adapter --config /etc/onebot-adapter/adapter.json
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1
MemoryHigh=96M
MemoryMax=160M
OOMScoreAdjust=-400
NoNewPrivileges=true
ProtectHome=read-only
ProtectSystem=full
StateDirectory=onebot-adapter
ReadWritePaths=/run/onebot-adapter /var/log/onebot-adapter /var/lib/onebot-adapter
StandardOutput=journal
StandardError=journal
SyslogIdentifier=onebot-adapter

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable onebot-adapter >/dev/null 2>&1 || true
systemctl restart onebot-adapter

echo "== 6/6 health =="
for _ in $(seq 1 10); do
    sleep 1
    systemctl is-active --quiet onebot-adapter && break
done
systemctl --no-pager --lines=12 status onebot-adapter || true
echo
echo "gateway status:"
python3 -m onebot_adapter --config "$CONFIG" --status || true
echo
echo "next: point NapCat's OneBot reverse-WS client at ws://127.0.0.1:6700/ws"
echo "      and enable the aiocqhttp platform in AstrBot (port 6199, matching token)."
