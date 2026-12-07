#!/bin/bash
# The notification rule editor in a real (headless) Chrome: several edits in a row must all be saved and stay on the
# page. Each save once replaced the rules with the server's copies, so the open editor kept editing a stale object
# and every edit after the first was lost. Needs google-chrome and node >= 22. usage: tests/notify_ui/run.sh
DIR=$(dirname "$(readlink -f "$0")"); ROOT=$(readlink -f "$DIR/../..")
TMP=$(mktemp -d); PORT=$((18700 + RANDOM % 80))
mkdir -p "$TMP/.config/FalconSDR"
cat > "$TMP/.config/FalconSDR/config.json" <<JSON
{"debug_mode": true, "language": "en", "device": {"driver": "simulated"}, "recording": {"output_dir": "$TMP/rec"},
 "transcription": {"enabled": true}, "updates": {"check": false},
 "legal_disclaimer": {"launch_seen_languages": ["en"], "recording_seen_languages": ["en"]},
 "notify": {"enabled": true,
  "channels": [{"id": "c1", "type": "webhook", "name": "Phone", "settings": {"url": "http://127.0.0.1:9/a"}},
               {"id": "c2", "type": "webhook", "name": "Home", "settings": {"url": "http://127.0.0.1:9/b"}}],
  "rules": [{"id": "r1", "name": "Speech", "source": "recording", "channels": ["c1"], "speech_only": true}]}}
JSON
HOME=$TMP USERPROFILE=$TMP python3 "$ROOT/main.py" --server --host 127.0.0.1 --no-browser --port $PORT > "$TMP/app.log" 2>&1 & APP=$!
for _ in $(seq 60); do curl -s -o /dev/null "http://127.0.0.1:$PORT/" && break; sleep 0.5; done
node "$DIR/check.mjs" "http://127.0.0.1:$PORT" "$TMP/chrome"; RC=$?
kill $APP; wait $APP 2>/dev/null; rm -rf "$TMP"
exit $RC
