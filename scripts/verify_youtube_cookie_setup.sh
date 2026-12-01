#!/bin/bash
# verify_youtube_cookie_setup.sh — Check YouTube cookie infrastructure is correctly installed
# Run this on each production Linux host after deployment.
#
# Exit codes:
#   0 = All checks passed
#   1 = One or more checks failed (printed to stderr)
#
# Usage: ./scripts/verify_youtube_cookie_setup.sh

set -euo pipefail

ERRORS=0

echo "=== YouTube Cookie Setup Verification ==="
echo

# Check 1: Chrome CDP service exists
echo -n "1. Chrome CDP service installed: "
if systemctl --user list-unit-files musicstream-youtube-chrome.service &>/dev/null; then
    echo "✓ OK"
else
    echo "✗ MISSING"
    echo "   Fix: systemctl --user link ~/Projects/musicstream/systemd/musicstream-youtube-chrome.service" >&2
    ((ERRORS++))
fi

# Check 2: Chrome CDP is running and listening
echo -n "2. Chrome CDP endpoint responding: "
if curl -s --connect-timeout 5 http://127.0.0.1:9224/json/version &>/dev/null; then
    echo "✓ OK"
else
    echo "✗ NOT RESPONDING"
    echo "   Fix: systemctl --user start musicstream-youtube-chrome.service" >&2
    echo "   Then sign into YouTube in the Chrome window that opens" >&2
    ((ERRORS++))
fi

# Check 3: Cookie sync service exists
echo -n "3. Cookie sync service installed: "
if systemctl list-unit-files musicstream-youtube-cookie-sync.service &>/dev/null; then
    echo "✓ OK"
else
    echo "✗ MISSING"
    echo "   Fix: sudo systemctl link ~/Projects/musicstream/systemd/musicstream-youtube-cookie-sync.service" >&2
    ((ERRORS++))
fi

# Check 4: Cookie sync timer exists
echo -n "4. Cookie sync timer installed: "
if systemctl list-unit-files musicstream-youtube-cookie-sync.timer &>/dev/null; then
    echo "✓ OK"
else
    echo "✗ MISSING"
    echo "   Fix: sudo systemctl link ~/Projects/musicstream/systemd/musicstream-youtube-cookie-sync.timer" >&2
    ((ERRORS++))
fi

# Check 5: Cookie sync timer is active
echo -n "5. Cookie sync timer active: "
if systemctl is-active musicstream-youtube-cookie-sync.timer &>/dev/null; then
    echo "✓ OK"
else
    echo "✗ INACTIVE"
    echo "   Fix: sudo systemctl enable --now musicstream-youtube-cookie-sync.timer" >&2
    ((ERRORS++))
fi

# Check 6: cookies.txt exists and is recent
echo -n "6. cookies.txt exists and recent (<24h): "
COOKIE_FILE="${HOME}/Projects/musicstream/cookies.txt"
if [[ -f "$COOKIE_FILE" ]]; then
    COOKIE_AGE_HOURS=$(( ($(date +%s) - $(stat -c %Y "$COOKIE_FILE")) / 3600 ))
    if [[ $COOKIE_AGE_HOURS -lt 24 ]]; then
        echo "✓ OK (${COOKIE_AGE_HOURS}h old)"
    else
        echo "✗ STALE (${COOKIE_AGE_HOURS}h old)"
        echo "   Fix: sudo systemctl start musicstream-youtube-cookie-sync.service" >&2
        ((ERRORS++))
    fi
else
    echo "✗ MISSING"
    echo "   Fix: sudo systemctl start musicstream-youtube-cookie-sync.service" >&2
    ((ERRORS++))
fi

# Check 7: cookies.txt has content
echo -n "7. cookies.txt has YouTube cookies: "
if [[ -f "$COOKIE_FILE" ]] && grep -q "youtube.com\|google.com" "$COOKIE_FILE"; then
    COOKIE_COUNT=$(grep -c "youtube.com\|google.com" "$COOKIE_FILE" 2>/dev/null || echo "0")
    echo "✓ OK ($COOKIE_COUNT cookies)"
else
    echo "✗ NO YOUTUBE COOKIES"
    echo "   Fix: Ensure Chrome is signed into YouTube, then run sync manually" >&2
    ((ERRORS++))
fi

# Check 8: Daemon can use cookies (if running)
echo -n "8. Daemon YouTube requests working: "
if docker ps --format "{{.Names}}" 2>/dev/null | grep -q "musicstream-daemon"; then
    YT_STATUS=$(curl -s http://localhost:9079/health/deep 2>/dev/null | \
        python3 -c "import json,sys; d=json.load(sys.stdin); p=d.get('provider_limiter',{}).get('providers',{}).get('youtube',{}); print(f\"{p.get('request_count',0)},{p.get('failure_count',0)}\")" 2>/dev/null || echo "0,0")
    REQUESTS=${YT_STATUS%,*}
    FAILURES=${YT_STATUS#*,}
    if [[ "$REQUESTS" -gt 0 && "$FAILURES" -eq 0 ]]; then
        echo "✓ OK (${REQUESTS} requests, 0 failures)"
    elif [[ "$REQUESTS" -gt 0 && "$FAILURES" -gt 0 ]]; then
        echo "⚠ DEGRADED (${REQUESTS} requests, ${FAILURES} failures)"
        echo "   Check: docker logs musicstream-daemon 2>&1 | grep bot_challenge" >&2
        # Not counting as error - may be transient
    else
        echo "⚠ NO YOUTUBE ACTIVITY YET"
        echo "   Wait for downloads to start, then re-run this check" >&2
    fi
else
    echo "⚠ DAEMON NOT RUNNING (skip)"
fi

echo
if [[ $ERRORS -eq 0 ]]; then
    echo "=== All checks passed ✓ ==="
    exit 0
else
    echo "=== $ERRORS check(s) failed ✗ ===" >&2
    echo "Run the fixes above, then re-run this script." >&2
    exit 1
fi
