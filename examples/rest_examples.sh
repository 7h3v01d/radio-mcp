#!/usr/bin/env bash
# Control RADIO//MCP from any program over plain HTTP (no MCP needed).
R=${R:-http://127.0.0.1:8765}
curl -s "$R/api/state" | head -c 400; echo
curl -s -XPOST "$R/api/play"    -H 'content-type: application/json' -d '{"target":"3"}'
curl -s -XPOST "$R/api/volume"  -H 'content-type: application/json' -d '{"level":40}'
curl -s -XPOST "$R/api/message" -H 'content-type: application/json' -d '{"text":"Build passed ✔","seconds":8}'
curl -s "$R/api/search?tag=lofi&limit=5"
# live updates (Server-Sent Events):  curl -N $R/api/events
