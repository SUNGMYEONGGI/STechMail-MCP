#!/bin/sh
# Run the OAuth server as a macOS login agent: deploy/macos/install.sh https://mail-mcp.example.com
set -eu
PUBLIC_URL=${1:?"usage: $0 https://mail-mcp.example.com"}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
LABEL=kr.ac.seoultech.mail-mcp
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

case "$ROOT" in
  "$HOME/Desktop"* | "$HOME/Documents"* | "$HOME/Downloads"*)
    echo "macOS가 로그인 에이전트의 $ROOT 접근을 막습니다(Operation not permitted). ~/seoultech-mcp처럼 다른 폴더에 clone한 뒤 다시 실행하세요." >&2
    exit 1 ;;
esac

if ! security find-generic-password -s seoultech-mail-mcp -a auth-key >/dev/null 2>&1; then
  # Fed through stdin so the key never shows up in the process list.
  printf 'add-generic-password -s seoultech-mail-mcp -a auth-key -T /usr/bin/security -w %s\n' \
    "$("$ROOT/.venv/bin/seoultech-mail-mcp" --generate-key)" | security -i
  echo "새 SEOULTECH_AUTH_KEY를 로그인 키체인(seoultech-mail-mcp)에 저장했습니다. DB와 다른 곳에 백업하세요."
fi

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$ROOT/deploy/macos/run-server.sh</string></array>
  <key>EnvironmentVariables</key>
  <dict><key>SEOULTECH_PUBLIC_URL</key><string>$PUBLIC_URL</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/seoultech-mail-mcp.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/seoultech-mail-mcp.log</string>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "실행 중: $LABEL (로그: ~/Library/Logs/seoultech-mail-mcp.log)"
