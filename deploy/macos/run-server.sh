#!/bin/sh
# Started by launchd. The Fernet key lives in the login keychain, never in the plist.
set -eu
SEOULTECH_AUTH_KEY=$(security find-generic-password -s seoultech-mail-mcp -a auth-key -w)
export SEOULTECH_AUTH_KEY
exec "$(dirname "$0")/../../.venv/bin/seoultech-mail-mcp" --http --host 127.0.0.1 --port "${SEOULTECH_PORT:-8000}"
