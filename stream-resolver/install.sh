#!/usr/bin/env bash
# Run ON the VM (sudo bash install.sh) from a checkout that contains this folder.
set -euo pipefail
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
sudo mkdir -p /opt/stream-resolver
sudo cp "$SRC_DIR/stream_resolver.py" /opt/stream-resolver/
if [ ! -f /opt/stream-resolver/.env ]; then
  sudo cp "$SRC_DIR/.env.example" /opt/stream-resolver/.env
  echo "Created /opt/stream-resolver/.env — fill RESOLVER_API_KEY there."
fi
sudo cp "$SRC_DIR/stream-resolver.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now stream-resolver
sleep 1
curl -s http://127.0.0.1:8798/api/health && echo && echo "stream-resolver is up on 127.0.0.1:8798"
