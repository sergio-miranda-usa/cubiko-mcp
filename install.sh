#!/usr/bin/env bash
# Installs or updates the Cubiko MCP server on a Raspberry Pi.
#
#   sudo bash install.sh              headless, or as it was set up before
#   sudo bash install.sh --ui         with a screen, for a Pi with a desktop
#   sudo bash install.sh --headless   without the screen again
#
# Safe to run again at any time, including after some of the manual steps: it
# keeps an existing account, key, token and settings, and only adds what is
# missing. It never opens the USB connection to the Cubiko.
set -euo pipefail

PUBLIC_REPO="https://github.com/sergio-miranda-usa/cubiko-mcp.git"
PRIVATE_REPO="git@github.com:sergio-miranda-usa/cubiko-mcp.git"
KEYS_PAGE="https://github.com/sergio-miranda-usa/cubiko-mcp/settings/keys/new"
# From https://api.github.com/meta, so the first connection needs no "yes".
GITHUB_HOST_KEY="github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
HOME_DIR=/opt/cubiko
APP="$HOME_DIR/app"
VENV="$HOME_DIR/venv"
KEY="$HOME_DIR/.ssh/id_ed25519"
ENV_FILE=/etc/cubiko-mcp.env
UNIT=/etc/systemd/system/cubiko-mcp.service
CHECK=/usr/local/bin/cubiko-check
LOG=/usr/local/bin/cubiko-log
LAUNCHER=/usr/share/applications/cubiko-monitor.desktop
INBOX=/srv/cubiko-jobs
UDEV_RULES=/etc/udev/rules.d/99-cubiko.rules
COMPILED=cffi,cryptography,pydantic-core,rpds-py

step() { printf '\n==> %s\n' "$*"; }
die() { printf '\nStopped: %s\n' "$*" >&2; exit 1; }
as_cubiko() { sudo -H -u cubiko "$@"; }
ask() { read -r -p "$1" REPLY </dev/tty || die "this needs a terminal. Run it over 'ssh -t'."; }

get_setting() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1; }

set_setting() {
    local temporary
    temporary="$(mktemp "$ENV_FILE.XXXXXX")" # mktemp makes it readable by root only
    { grep -v "^$1=" "$ENV_FILE" || true; printf '%s=%s\n' "$1" "$2"; } >"$temporary"
    mv "$temporary" "$ENV_FILE"
}

install_packages() {
    step "Checking system packages"
    local missing=() package
    for package in git python3-venv openssh-client openssl curl; do
        [[ "$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null)" == *"ok installed" ]] || missing+=("$package")
    done
    if ((${#missing[@]})); then
        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
    fi
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
        die "Python 3.11 or later is needed. Use the current Raspberry Pi OS (Debian Trixie)."
}

create_account() {
    step "Checking the cubiko account"
    id cubiko >/dev/null 2>&1 || useradd --system --home-dir "$HOME_DIR" --groups dialout cubiko
    usermod --append --groups dialout cubiko
    install -d -o cubiko -g cubiko "$HOME_DIR"
    install -d -m 700 -o cubiko -g cubiko "$HOME_DIR/.ssh"
    # Repairs ownership if an earlier step was run as another user.
    chown -R cubiko:cubiko "$HOME_DIR"
}

can_read_repo() {
    as_cubiko env GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes" git ls-remote "$1" HEAD 2>&1
}

# Uses plain HTTPS if the repo is public. If not, falls back to a read-only deploy key.
connect_github() {
    step "Checking access to the GitHub repo"
    REPO="$PUBLIC_REPO"
    if can_read_repo "$REPO" >/dev/null; then
        return
    fi
    REPO="$PRIVATE_REPO"
    [[ -f "$KEY" ]] || as_cubiko ssh-keygen -q -t ed25519 -N "" -C "cubiko@$(hostname)" -f "$KEY"
    local known="$HOME_DIR/.ssh/known_hosts"
    grep -qsF "$GITHUB_HOST_KEY" "$known" || printf '%s\n' "$GITHUB_HOST_KEY" | as_cubiko tee -a "$known" >/dev/null
    local output
    until output="$(can_read_repo "$REPO")"; do
        cat <<TEXT

This Pi can't read the repo yet. In your browser:

  1. Open $KEYS_PAGE
  2. Paste this line as the key. Leave "Allow write access" unticked:

$(cat "$KEY.pub")

  3. Click "Add key".

If you already did that, this is the error:

$output

TEXT
        ask "Press Enter once the key is added (Ctrl-C to stop): "
    done
}

make_inbox() {
    step "Making the folder for big job files"
    # Yours to write to. The server only reads it.
    install -d -m 755 -o "${SUDO_USER:-root}" "$INBOX"
}

install_app() {
    step "Getting the server from GitHub"
    if [[ -d "$APP/.git" ]]; then
        as_cubiko git -C "$APP" remote set-url origin "$REPO"
        as_cubiko git -C "$APP" pull --ff-only
    elif [[ -e "$APP" ]]; then
        die "$APP exists but is not a git copy of the server. Move it away and run this again."
    else
        as_cubiko git clone "$REPO" "$APP"
    fi
    step "Installing the server (a few minutes on an older Pi)"
    [[ -x "$VENV/bin/pip" ]] || as_cubiko python3 -m venv --clear "$VENV"
    local options=(--only-binary "$COMPILED")
    if [[ "$(dpkg --print-architecture)" == armhf ]]; then
        options+=(--extra-index-url https://www.piwheels.org/simple)
    fi
    as_cubiko "$VENV/bin/pip" install --quiet --disable-pip-version-check --upgrade "${options[@]}" "$APP"
}

find_device() {
    local all=() cubiko=() choice
    shopt -s nullglob
    all=(/dev/serial/by-id/*)
    cubiko=(/dev/serial/by-id/usb-1a86_*) # 1a86 is the maker of the Cubiko's USB chip
    shopt -u nullglob
    if ((${#cubiko[@]} == 1)); then
        DEVICE="${cubiko[0]}"
    elif ((${#all[@]})); then
        echo "Which of these is the Cubiko?"
        for choice in "${!all[@]}"; do printf '  %s) %s\n' "$((choice + 1))" "${all[choice]}"; done
        ask "Number: "
        if [[ ! "$REPLY" =~ ^[1-9][0-9]?$ ]] || ((REPLY > ${#all[@]})); then
            die "that is not one of the numbers listed."
        fi
        DEVICE="${all[REPLY - 1]}"
    fi
}

protect_port() {
    step "Keeping other programs off the Cubiko's USB port"
    install -m 644 "$APP/deploy/99-cubiko.rules" "$UDEV_RULES"
    udevadm control --reload || echo "Restart the Pi to finish this step."
}

configure() {
    step "Checking the settings file"
    [[ -f "$ENV_FILE" ]] || install -m 600 "$APP/deploy/cubiko-mcp.env.example" "$ENV_FILE"
    chown root:root "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    local token
    token="$(get_setting CUBIKO_TOKEN)"
    ((${#token} >= 32)) || set_setting CUBIKO_TOKEN "$(openssl rand -hex 32)"
    [[ -z "$MONITOR" ]] || set_setting CUBIKO_MONITOR "$MONITOR"
    DEVICE="$(get_setting CUBIKO_DEVICE)"
    if [[ -z "$DEVICE" || "$DEVICE" == *CHANGE_ME* || "$DEVICE" == *YOUR_DEVICE* ]]; then
        DEVICE=""
        find_device
        [[ -z "$DEVICE" ]] || set_setting CUBIKO_DEVICE "$DEVICE"
    fi
}

set_up_screen() {
    MONITOR="$(get_setting CUBIKO_MONITOR)"
    MONITOR_PORT="$(get_setting CUBIKO_MONITOR_PORT)"
    MONITOR_PORT="${MONITOR_PORT:-8766}"
    if [[ "$MONITOR" == 1 ]]; then
        step "Adding the Cubiko monitor to the desktop menu"
        install -d /usr/share/applications
        sed "s/:8766/:$MONITOR_PORT/" "$APP/deploy/cubiko-monitor.desktop" >"$LAUNCHER"
        chmod 644 "$LAUNCHER"
    else
        rm -f "$LAUNCHER"
    fi
}

start_service() {
    step "Setting up start on boot"
    install -m 644 "$APP/deploy/cubiko-mcp.service" "$UNIT"
    install -m 755 "$APP/deploy/cubiko-check" "$CHECK"
    install -m 755 "$APP/deploy/cubiko-log" "$LOG"
    systemctl daemon-reload
    [[ -n "$DEVICE" ]] || return 0
    systemctl enable --quiet cubiko-mcp
    systemctl restart cubiko-mcp
    local port code=""
    port="$(get_setting CUBIKO_PORT)"
    PORT="${port:-8765}"
    for _ in {1..60}; do
        # 401 means it is running and asking for the token.
        code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:$PORT/mcp" || true)"
        [[ "$code" == 401 ]] && return 0
        sleep 1
    done
    die "the server did not start. See: sudo journalctl -u cubiko-mcp -n 50"
}

finish() {
    if [[ -z "$DEVICE" ]]; then
        cat <<TEXT

Almost done. The Cubiko was not found on USB.
Connect its USB cable, switch it on, and run this installer again.
TEXT
        return
    fi
    cat <<TEXT

Installed. The server is running and starts on every boot.
Cubiko USB device: $DEVICE
Audit log: sudo cubiko-log
Big job files: copy them to $INBOX
TEXT
    if [[ "$MONITOR" == 1 ]]; then
        echo "Screen: http://127.0.0.1:$MONITOR_PORT/ on this Pi, or Accessories > Cubiko monitor in the desktop menu"
    else
        echo "Screen: off. To add it on a Pi with a desktop, run this installer with --ui"
    fi
    cat <<TEXT

NEXT, on this Pi. Only while the Cubiko is idle and you can reach its emergency
stop, because connecting may restart its controller:

  sudo cubiko-check

THEN, on your own computer, open the tunnel:

  ssh -fN -L $PORT:127.0.0.1:$PORT ${SUDO_USER:-YOUR_PI_USER}@$(hostname).local

and add the server to Claude Code. This contains your access token, so keep it private:

  claude mcp add --transport http cubiko http://127.0.0.1:$PORT/mcp --header "Authorization: Bearer $(get_setting CUBIKO_TOKEN)"
TEXT
}

main() {
    MONITOR=""
    case "${1:-}" in
        "") ;;
        --ui) MONITOR=1 ;;
        --headless) MONITOR=0 ;;
        *) die "unknown option $1. Use --ui, --headless or nothing." ;;
    esac
    ((EUID == 0)) || die "run this with sudo: sudo bash install.sh"
    if systemctl is-active --quiet cubiko-mcp; then
        ask "This restarts the server. Press Enter if the Cubiko is not running a job (Ctrl-C to stop): "
    fi
    cd /
    DEVICE=""
    PORT=8765
    MONITOR_PORT=8766
    REPO=""
    install_packages
    create_account
    connect_github
    install_app
    protect_port
    make_inbox
    configure
    set_up_screen
    start_service
    finish
}

main "$@"
