#!/usr/bin/env bash
# First deployment step on the adapter host (Debian 12).
# Installs the runtime dependency, registers the systemd unit and starts the
# gateway. Files are uploaded beforehand by ops/upload.js.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

ADAPTER_DIR=/opt/onebot-adapter
CONFIG_DIR=/etc/onebot-adapter
LOG_DIR=/var/log/onebot-adapter
RUN_DIR=/run/onebot-adapter

echo "===== 1. python dependency ====="
if python3 -c "import websockets" 2>/dev/null; then
  echo "python3-websockets already present: $(python3 -c 'import websockets;print(websockets.__version__)')"
else
  apt-get update -qq
  apt-get install -y -qq python3-websockets
  python3 -c "import websockets;print('installed', websockets.__version__)"
fi

echo "===== 2. directories ====="
install -d -m 755 "$ADAPTER_DIR" "$CONFIG_DIR" "$LOG_DIR" "$RUN_DIR"

echo "===== 3. config sanity ====="
cd "$ADAPTER_DIR"
python3 -m onebot_adapter --config "$CONFIG_DIR/adapter.json" --check

echo "===== 4. systemd unit ====="
cat > /etc/systemd/system/onebot-adapter.service <<'UNIT'
[Unit]
Description=OneBot V11 adapter gateway for AstrBot
Documentation=https://github.com/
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
sleep 3

echo "===== 5. status ====="
systemctl --no-pager --lines=25 status onebot-adapter || true
echo
echo "===== 6. gateway status json ====="
cat "$RUN_DIR/status.json" 2>/dev/null || echo "(status file not written yet)"
echo
echo "===== 7. listening port ====="
ss -lntp | grep -E ':6700|onebot' || true
echo "(deploy step 1 done)"
