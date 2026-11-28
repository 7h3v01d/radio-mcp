#!/usr/bin/env bash
# Control RADIO//MCP from any program over plain HTTP (no MCP needed).
# The CLI does the same thing:  radio-mcp play 3 · radio-mcp vol 40 · radio-mcp status
R=${R:-http://127.0.0.1:8765}
AUTH=${RADIO_MCP_TOKEN:+-H "Authorization: Bearer $RADIO_MCP_TOKEN"}
J='-H content-type:application/json'
curl -s $AUTH "$R/api/state" | head -c 300; echo
curl -s $AUTH $J -d '{"target":"3"}'                     "$R/api/play"
curl -s $AUTH $J -d '{"level":40}'                       "$R/api/volume"
curl -s $AUTH $J -d '{"text":"Build passed","seconds":8}' "$R/api/message"
curl -s $AUTH $J -d '{"max_volume":60}'                  "$R/api/permissions"   # cap what the AI may set
curl -s $AUTH "$R/api/search?tag=lofi&limit=5"
# live updates (Server-Sent Events):  curl -N $R/api/events
# full API docs in your browser:       $R/api/docs
