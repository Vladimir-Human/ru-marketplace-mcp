#!/usr/bin/env bash
# Start Chrome with remote debugging for the authenticated (tier-2) transport.
#
# Some Russian marketplaces refuse datacenter TLS fingerprints outright, so the
# reliable way to read their catalogs is from inside a real browser session. This
# script launches a Chrome dedicated to that job.
#
# Your everyday Chrome can stay open: this starts a separate Chrome with its own
# --user-data-dir, which Chrome allows next to another profile.
#
# SECURITY — the profile this creates is a scraping profile, not your browser:
#   * CDP grants any local process full control of every session in the profile
#     it is attached to. That is why this uses a SEPARATE user-data-dir.
#   * Log into marketplaces here and nothing else. No banking, no email, no work
#     accounts — that is the entire point of the separation.
#   * The debugging port binds to 127.0.0.1 only and is never exposed to a LAN.
#
# Usage:
#   ./scripts/start_chrome_cdp.sh                 # default profile + port 9222 (auto fallback on held 9222)
#   ./scripts/start_chrome_cdp.sh --port 9333
#   ./scripts/start_chrome_cdp.sh --profile ~/my-scraping-profile
#   ./scripts/start_chrome_cdp.sh --headless      # no display (detectable!)
#   ./scripts/start_chrome_cdp.sh --hidden        # on macOS hide the app after launch
#
# Windows users: run scripts/start_chrome_cdp.ps1 instead.

set -euo pipefail

PORT="9222"
PORT_EXPLICIT=0
if [[ -n "${CHROME_CDP_PORT:-}" ]]; then
    ENV_PORT_LOWER="$(printf '%s' "$CHROME_CDP_PORT" | tr '[:upper:]' '[:lower:]')"
    if [[ "$ENV_PORT_LOWER" != "auto" && "$CHROME_CDP_PORT" =~ ^[0-9]+$ ]] && (( CHROME_CDP_PORT >= 1 && CHROME_CDP_PORT <= 65535 )); then
        PORT="$CHROME_CDP_PORT"
        PORT_EXPLICIT=1
    fi
fi
HEADLESS=0
HIDDEN=0
USED_FALLBACK=0

case "$(uname -s)" in
    Darwin) DEFAULT_PROFILE="$HOME/Library/Application Support/Chrome-Scraping" ;;
    *)      DEFAULT_PROFILE="${XDG_DATA_HOME:-$HOME/.local/share}/chrome-scraping" ;;
esac
PROFILE="${CHROME_SCRAPING_PROFILE:-$DEFAULT_PROFILE}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --port)     PORT="$2"; PORT_EXPLICIT=1; shift 2 ;;
        --profile)  PROFILE="$2"; shift 2 ;;
        --headless) HEADLESS=1; shift ;;
        --hidden)   HIDDEN=1; shift ;;
        -h|--help)  sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done

FALLBACK_ENV="$(printf '%s' "${CHROME_CDP_PORT_FALLBACK:-1}" | tr '[:upper:]' '[:lower:]')"
FALLBACK_ENABLED=0
if [[ "$PORT_EXPLICIT" == "0" && "$FALLBACK_ENV" != "0" && "$FALLBACK_ENV" != "false" && "$FALLBACK_ENV" != "no" && "$FALLBACK_ENV" != "off" ]]; then
    FALLBACK_ENABLED=1
fi

find_chrome() {
    if [[ -n "${CHROME_BINARY:-}" && -x "${CHROME_BINARY}" ]]; then
        echo "$CHROME_BINARY"; return 0
    fi
    local candidates=()
    if [[ "$(uname -s)" == "Darwin" ]]; then
        candidates=(
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
            "/Applications/Chromium.app/Contents/MacOS/Chromium"
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
            "$HOME/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        )
    else
        for name in google-chrome google-chrome-stable chromium chromium-browser microsoft-edge; do
            local resolved
            resolved="$(command -v "$name" 2>/dev/null || true)"
            [[ -n "$resolved" ]] && candidates+=("$resolved")
        done
        candidates+=("/usr/bin/google-chrome" "/usr/bin/chromium" "/snap/bin/chromium")
    fi
    for candidate in "${candidates[@]}"; do
        [[ -x "$candidate" ]] && { echo "$candidate"; return 0; }
    done
    return 1
}

port_is_listening() {
    local check_port="$1"
    local count=0
    if command -v ss >/dev/null 2>&1; then
        count="$(ss -ltn "sport = :$check_port" 2>/dev/null | grep -c LISTEN || true)"
    elif command -v lsof >/dev/null 2>&1; then
        count="$(lsof -iTCP:"$check_port" -sTCP:LISTEN -t 2>/dev/null | wc -l || true)"
    fi
    [[ "${count:-0}" -gt 0 ]]
}

read_persisted_port() {
    local port_file="$PROFILE/.cdp-port.json"
    [[ -f "$port_file" && ! -L "$port_file" ]] || return 1
    local raw
    raw="$(head -c 4096 "$port_file" 2>/dev/null || true)"
    if [[ "$raw" =~ \"host\"[[:space:]]*:[[:space:]]*\"([^\"]+)\" ]]; then
        case "${BASH_REMATCH[1]}" in
            127.0.0.1|localhost|::1) ;;
            *) return 1 ;;
        esac
    fi
    if [[ "$raw" =~ \"port\"[[:space:]]*:[[:space:]]*([0-9]+) ]]; then
        local p="${BASH_REMATCH[1]}"
        if (( p >= 1 && p <= 65535 )); then
            echo "$p"
            return 0
        fi
    fi
    return 1
}

write_persisted_port() {
    local active_port="$1"
    local pid_val="${2:-null}"
    local port_file="$PROFILE/.cdp-port.json"
    [[ ! -L "$port_file" ]] || return 0
    local tmp_file="$PROFILE/.cdp-port.$$.tmp"
    printf '{"host":"127.0.0.1","pid":%s,"port":%s,"updated_at":%s,"version":1}\n' \
        "$pid_val" "$active_port" "$(date +%s)" >"$tmp_file" && mv -f "$tmp_file" "$port_file" || rm -f "$tmp_file"
}

pick_free_fallback_port() {
    local exclude_port="$1"
    local candidates=()
    local raw_range="${CHROME_CDP_PORT_RANGE:-}"
    if [[ -n "$raw_range" ]]; then
        local valid=1
        local IFS=','
        for chunk in $raw_range; do
            chunk="${chunk// /}"
            if [[ "$chunk" =~ ^([0-9]+)-([0-9]+)$ ]]; then
                local s="${BASH_REMATCH[1]}" e="${BASH_REMATCH[2]}"
                if (( s < 1 || e > 65535 || s > e || (e - s + 1) > 64 )); then valid=0; break; fi
                for (( p=s; p<=e; p++ )); do candidates+=("$p"); done
            elif [[ "$chunk" =~ ^[0-9]+$ ]] && (( chunk >= 1 && chunk <= 65535 )); then
                candidates+=("$chunk")
            else
                valid=0; break
            fi
            (( ${#candidates[@]} <= 64 )) || { valid=0; break; }
        done
        [[ "$valid" == "1" ]] || candidates=()
    fi
    if [[ ${#candidates[@]} -eq 0 ]]; then
        candidates=(9223 9224 9225 9226 9227 9228 9229 9230 9231 9232)
    fi
    for cand in "${candidates[@]}"; do
        [[ "$cand" == "$exclude_port" ]] && continue
        if ! port_is_listening "$cand"; then
            echo "$cand"
            return 0
        fi
    done
    if command -v python3 >/dev/null 2>&1; then
        python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()' 2>/dev/null && return 0
    fi
    return 1
}

CHROME="$(find_chrome)" || {
    echo "ERROR: Chrome/Chromium not found." >&2
    echo "Install Chrome, or point CHROME_BINARY at the executable." >&2
    exit 1
}

# 1. A CDP endpoint that already answers means the browser is up: nothing to do.
if curl -sf -m 1 "http://127.0.0.1:$PORT/json/version" >/dev/null 2>&1; then
    echo "Chrome with CDP is already running on port $PORT - nothing to start."
    echo "To bring its window on-screen: marketplace-mcp browser show"
    exit 0
fi

if [[ "$FALLBACK_ENABLED" == "1" ]]; then
    if PERSISTED_PORT="$(read_persisted_port)" && [[ "$PERSISTED_PORT" != "$PORT" ]]; then
        if curl -sf -m 1 "http://127.0.0.1:$PERSISTED_PORT/json/version" >/dev/null 2>&1; then
            echo "Chrome with CDP is already running on port $PERSISTED_PORT - nothing to start."
            echo "To bring its window on-screen: marketplace-mcp browser show"
            exit 0
        fi
    fi
fi

# A listener that does not answer as CDP would make Chrome's bind fail; fall back
# automatically when port 9222 is not pinned, or refuse explicitly pinned ports.
if command -v ss >/dev/null 2>&1; then
    LISTENING="$(ss -ltn "sport = :$PORT" 2>/dev/null | grep -c LISTEN || true)"
elif command -v lsof >/dev/null 2>&1; then
    LISTENING="$(lsof -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null | wc -l || true)"
else
    LISTENING=0
fi
if [[ "${LISTENING:-0}" -gt 0 ]]; then
    if [[ "$FALLBACK_ENABLED" == "1" ]]; then
        ORIG_PORT="$PORT"
        if PORT="$(pick_free_fallback_port "$ORIG_PORT")"; then
            USED_FALLBACK=1
            echo "WARNING: port $ORIG_PORT is taken by another program; falling back to free CDP port $PORT." >&2
        else
            echo "ERROR: port $ORIG_PORT is taken by a process that does not answer as a CDP endpoint and no free fallback port was found." >&2
            echo "Free the port, or pass --port <another port>." >&2
            exit 2
        fi
    else
        echo "ERROR: port $PORT is taken by a process that does not answer as a CDP endpoint." >&2
        echo "Free the port, or pass --port <another port>." >&2
        exit 2
    fi
fi

# A Chrome that already holds THIS profile would refuse to start a second one
# with the same --user-data-dir. Other Chrome windows are fine.
if pgrep -f -- "--user-data-dir=${PROFILE}( |\$)" >/dev/null 2>&1; then
    echo "ERROR: another Chrome is already using the profile $PROFILE." >&2
    echo "Close that window (or choose another --profile) and re-run." >&2
    exit 2
fi

mkdir -p "$PROFILE"

ARGS=(
    "--remote-debugging-port=$PORT"
    "--remote-debugging-address=127.0.0.1"
    "--user-data-dir=$PROFILE"
    "--no-first-run"
    "--no-default-browser-check"
    "--disable-features=Translate"
)
[[ "$HEADLESS" == "1" ]] && ARGS+=("--headless=new" "--disable-gpu")
# Chrome's sandbox cannot run as root, and containers routinely do.
[[ "$(id -u)" == "0" ]] && ARGS+=("--no-sandbox")
# Anchor a tab so Chrome survives a connector closing its last page.
ARGS+=("about:blank")

echo "Chrome     : $CHROME"
echo "Profile    : $PROFILE"
echo "CDP        : http://127.0.0.1:$PORT"
echo
echo "Launching… log into the marketplaces you need IN THIS WINDOW ONLY."
echo "Keep banking and email out of this profile."

nohup "$CHROME" "${ARGS[@]}" >/dev/null 2>&1 &
CHROME_PID=$!
disown || true

for _ in $(seq 1 30); do
    sleep 0.4
    if curl -sf -m 1 "http://127.0.0.1:$PORT/json/version" >/dev/null 2>&1; then
        if [[ "$USED_FALLBACK" == "1" ]]; then
            write_persisted_port "$PORT" "$CHROME_PID"
        elif [[ "$PORT" == "9222" && -f "$PROFILE/.cdp-port.json" && ! -L "$PROFILE/.cdp-port.json" ]]; then
            rm -f "$PROFILE/.cdp-port.json" || true
        fi
        echo
        echo "CDP is up. Verify with: curl -s http://127.0.0.1:$PORT/json/version"
        if [[ "$USED_FALLBACK" == "1" ]]; then
            echo "Saved active fallback port $PORT in the scraping profile so marketplace-mcp finds it automatically."
        fi
        # macOS: only tuck the fresh window away (⌘H) when --hidden was asked
        # for. The default launch is on-screen so a human can log in; the
        # connector's own autostart still hides its window.
        if [[ "$(uname -s)" == "Darwin" && "$HIDDEN" == "1" ]]; then
            sleep 1
            osascript -e "tell application \"System Events\" to set visible of (first process whose unix id is $CHROME_PID) to false" >/dev/null 2>&1 || true
            echo "Window hidden (⌘H) because of --hidden. Unhide it from the Dock when you need to log in."
        fi
        exit 0
    fi
done

echo
echo "WARNING: Chrome was launched but CDP did not bind within ~12s." >&2
echo "Check for an existing Chrome using this profile, or try another --port." >&2
exit 1
