#!/usr/bin/env bash
# Start Lanterna (if not running) and open the remote in the browser.
cd "$(dirname "$0")"
if ! curl -s -o /dev/null http://localhost:8765/; then
  nohup ./run.sh > data/castreader.log 2>&1 &
  for i in $(seq 1 30); do curl -s -o /dev/null http://localhost:8765/ && break; sleep 0.5; done
fi
xdg-open http://localhost:8765/
