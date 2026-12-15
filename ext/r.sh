#!/bin/bash
set -e
mkdir -p ~/relay
cd ~/relay
wget -q https://goma-works.github.io/grimeage2-guide/ext/relay.py -O relay.py
cat > config.json <<'JSON'
{"characters": ["muse","sibylla","euterpe","chorus","nike","erato","techne","panacea","sicarius","sub6","sub7"]}
JSON
cp ~/relay-key.txt ./relay-key.txt
chmod 600 relay-key.txt
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/grimeage-relay.service <<'UNIT'
[Unit]
Description=Grimeage relay
After=network.target
[Service]
ExecStart=/usr/bin/python3 /home/sub/relay/relay.py --host 0.0.0.0 --port 8765
WorkingDirectory=/home/sub/relay
Restart=always
RestartSec=5
[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now grimeage-relay
sleep 2
curl -s http://127.0.0.1:8765/health; echo
echo RELAY-DONE
