#!/usr/bin/env bash
# Prepare a fresh Debian or Ubuntu server to run lookout jobs.
#
# Run it once as the login user (not root; it uses sudo), from the machine that will deploy to it:
#
#   ssh -i ~/.config/lookout/deploy_ed25519 <user>@<host> 'bash -s' -- [options] < scripts/bootstrap-debian.sh
#
# or copy it to the server and run `bash bootstrap-debian.sh [options]` there. It is safe to run again: every
# step checks first, says what it did or that it was already done, and a second run changes nothing.

set -euo pipefail
# A non-root login over ssh often has no sbin directories on PATH, where swapon, sshd, and ufw live.
export PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin"

usage() {
  cat <<'EOF'
Usage: bootstrap-debian.sh [options]

Prepares a Debian or Ubuntu server for `lookout deploy`: packages, uv, lingering, swap, unattended
upgrades (the distribution's default updates, security fixes included) with a nightly reboot window, and (unless
--no-harden) key-only ssh and a firewall.

Options:
  --timezone ZONE      set the timezone (a name from `timedatectl list-timezones`); default: leave it alone
  --swap SIZE          create a /swapfile of SIZE (for example 2G or 512M) when the machine has no active swap;
                       default 2G, and 0 skips swap
  --reboot-time HH:MM  when unattended-upgrades may reboot for an update; default 03:30
  --chromium           also install the system libraries Playwright's Chromium needs
  --cloudflared        also install cloudflared from Cloudflare's apt repository, for a tunnel run as a job, and
                       let unattended upgrades update it
  --rclone             also install rclone, for a backup to cloud storage
  --no-harden          skip the ssh and firewall changes
  -h, --help           show this help
EOF
}

die() {
  echo "bootstrap: error: $*" >&2
  exit 1
}

say() {
  echo "bootstrap: $*"
}

warn() {
  echo "bootstrap: warning: $*" >&2
}

TIMEZONE=""
SWAP_SIZE="2G"
REBOOT_TIME="03:30"
CHROMIUM=0
CLOUDFLARED=0
RCLONE=0
HARDEN=1

parse_args() {
  while [ "$#" -gt 0 ]; do
    case "$1" in
      -h|--help)
        usage
        exit 0
        ;;
      --timezone|--swap|--reboot-time)
        [ "$#" -ge 2 ] || die "$1 needs a value (see --help)"
        case "$1" in
          --timezone) TIMEZONE="$2" ;;
          --swap) SWAP_SIZE="$2" ;;
          --reboot-time) REBOOT_TIME="$2" ;;
        esac
        shift 2
        ;;
      --chromium)
        CHROMIUM=1
        shift
        ;;
      --cloudflared)
        CLOUDFLARED=1
        shift
        ;;
      --rclone)
        RCLONE=1
        shift
        ;;
      --no-harden)
        HARDEN=0
        shift
        ;;
      *)
        usage >&2
        die "unknown option: $1"
        ;;
    esac
  done
  [[ "$SWAP_SIZE" =~ ^(0|[0-9]+[KMG])$ ]] || die "--swap takes a size like 2G or 512M, or 0 (got: $SWAP_SIZE)"
  [[ "$REBOOT_TIME" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || die "--reboot-time takes HH:MM (got: $REBOOT_TIME)"
}

LOG_DIR="$HOME/.cache/lookout-bootstrap"

# run_logged NAME CMD...: run CMD with its output in $LOG_DIR/NAME.log, and print the log's tail if it fails.
# Standard input is closed so a command can't read the rest of this script when it arrives over ssh.
run_logged() {
  local name=$1
  shift
  local logfile="$LOG_DIR/$name.log"
  if "$@" >"$logfile" 2>&1 </dev/null; then
    return 0
  fi
  echo "bootstrap: $name failed; the last lines of $logfile:" >&2
  tail -n 20 "$logfile" >&2
  return 1
}

# put_file PATH CONTENT: write a root-owned 0644 file unless it already holds exactly CONTENT.
# Sets FILE_CHANGED to 1 when it wrote the file and 0 when it was already right.
FILE_CHANGED=0
put_file() {
  local path=$1 content=$2 tmp
  tmp=$(mktemp)
  printf '%s\n' "$content" >"$tmp"
  if [ -f "$path" ] && cmp -s "$tmp" "$path"; then
    FILE_CHANGED=0
  else
    sudo install -m 0644 "$tmp" "$path" </dev/null
    FILE_CHANGED=1
  fi
  rm -f "$tmp"
}

check_sudo() {
  [ "$(id -u)" -ne 0 ] || die "run this as your login user, not root; it uses sudo where it needs to"
  command -v sudo >/dev/null 2>&1 || die "sudo isn't installed"
  # A password prompt reads the terminal, not stdin, so this works from `bash -s` when there is a terminal.
  if ! sudo -n true 2>/dev/null; then
    sudo -v </dev/null || die "sudo needs a password and there is no terminal to ask on. Give $USER passwordless sudo, or copy this script to the server and run it there"
  fi
}

step_packages() {
  local wanted="rsync curl git ca-certificates dbus-user-session tzdata unattended-upgrades ufw fonts-dejavu-core"
  local missing="" pkg status
  for pkg in $wanted; do
    status=$(dpkg-query -W -f='${db:Status-Status}' "$pkg" 2>/dev/null || true)
    [ "$status" = "installed" ] || missing="$missing $pkg"
  done
  if [ -z "$missing" ]; then
    say "packages: already installed"
    return
  fi
  # A fresh VPS often has cloud-init or apt-daily holding the dpkg lock for a few minutes, so wait for it.
  run_logged apt-update sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 update
  # shellcheck disable=SC2086  # $missing is a list of package names
  run_logged apt-install sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y $missing
  say "packages: installed$missing (log: $LOG_DIR/apt-install.log)"
}

step_uv() {
  if [ -x "$HOME/.local/bin/uv" ]; then
    say "uv: already installed ($("$HOME/.local/bin/uv" --version))"
    return
  fi
  run_logged uv-install sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
  [ -x "$HOME/.local/bin/uv" ] || die "the uv installer ran but $HOME/.local/bin/uv isn't there (see $LOG_DIR/uv-install.log)"
  say "uv: installed ($("$HOME/.local/bin/uv" --version))"
}

linger_state() {
  loginctl show-user "$USER" --property=Linger --value 2>/dev/null || true
}

step_linger() {
  if [ "$(linger_state)" = "yes" ]; then
    say "linger: already on for $USER"
    return
  fi
  sudo loginctl enable-linger "$USER" </dev/null
  [ "$(linger_state)" = "yes" ] || die "lingering is still off for $USER after loginctl enable-linger"
  say "linger: turned on for $USER"
}

step_timezone() {
  [ -n "$TIMEZONE" ] || return 0
  local zones current
  zones=$(timedatectl list-timezones)
  grep -Fxq -- "$TIMEZONE" <<<"$zones" || die "$TIMEZONE isn't a timezone; the names are in \`timedatectl list-timezones\`"
  current=$(timedatectl show --property=Timezone --value)
  if [ "$current" = "$TIMEZONE" ]; then
    say "timezone: already $TIMEZONE"
    return
  fi
  sudo timedatectl set-timezone "$TIMEZONE" </dev/null
  say "timezone: $current -> $TIMEZONE"
}

step_swap() {
  if [ "$SWAP_SIZE" = "0" ]; then
    say "swap: skipped (--swap 0)"
    return
  fi
  if [ -n "$(swapon --show --noheadings)" ]; then
    say "swap: already active, so no swapfile added"
  else
    if [ ! -f /swapfile ]; then
      # Built under another name and moved into place once it is a valid swap area, so a failure partway
      # (a full disk, a filesystem without fallocate) can't leave an empty /swapfile for the next run to trip on.
      sudo rm -f /swapfile.new </dev/null
      sudo fallocate -l "$SWAP_SIZE" /swapfile.new </dev/null
      sudo chmod 600 /swapfile.new </dev/null
      run_logged mkswap sudo mkswap /swapfile.new
      sudo mv /swapfile.new /swapfile </dev/null
    fi
    sudo swapon /swapfile </dev/null
    say "swap: $SWAP_SIZE /swapfile created and on"
  fi
  if [ -f /swapfile ]; then
    if grep -Eqs '^/swapfile[[:space:]]' /etc/fstab; then
      say "swap: /swapfile already in /etc/fstab"
    else
      echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
      say "swap: /swapfile added to /etc/fstab"
    fi
  fi
  put_file /etc/sysctl.d/99-lookout-swappiness.conf "vm.swappiness=10"
  if [ "$FILE_CHANGED" = 1 ]; then
    run_logged sysctl sudo sysctl --load=/etc/sysctl.d/99-lookout-swappiness.conf
    say "swap: vm.swappiness set to 10"
  else
    say "swap: vm.swappiness already 10"
  fi
}

step_unattended() {
  put_file /etc/apt/apt.conf.d/52lookout-unattended \
"Unattended-Upgrade::Automatic-Reboot \"true\";
Unattended-Upgrade::Automatic-Reboot-Time \"$REBOOT_TIME\";
Unattended-Upgrade::Remove-Unused-Dependencies \"true\";"
  local first=$FILE_CHANGED
  put_file /etc/apt/apt.conf.d/20auto-upgrades \
'APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";'
  if [ "$first" = 1 ] || [ "$FILE_CHANGED" = 1 ]; then
    say "unattended-upgrades: daily upgrades on, reboot allowed at $REBOOT_TIME"
  else
    say "unattended-upgrades: already set (reboot at $REBOOT_TIME)"
  fi
}

# True when authorized_keys holds at least one line ssh-keygen can read as a key (options before the key are fine).
has_authorized_key() {
  [ -f "$HOME/.ssh/authorized_keys" ] && ssh-keygen -lf "$HOME/.ssh/authorized_keys" >/dev/null 2>&1
}

# sshd_value KEYWORD: the first value sshd -T reports for KEYWORD (lowercase), or nothing when sshd -T fails.
# The output is captured before awk reads it, so awk never closes a pipe on sshd.
sshd_value() {
  local config
  config=$(sudo sshd -T </dev/null) || return 0
  awk -v key="$1" '$1 == key && !seen { print $2; seen = 1 }' <<<"$config"
}

RELOADED=""
reload_ssh() {
  local service=ssh
  [ -n "$(systemctl list-unit-files --no-legend ssh.service)" ] || service=sshd
  sudo systemctl reload "$service" </dev/null
  RELOADED=$service
}

step_ssh() {
  if ! has_authorized_key; then
    warn "ssh: $HOME/.ssh/authorized_keys has no usable key, so password login stays on. Add one from your machine with: ssh-copy-id -i <key>.pub $USER@<host>, then run this again"
    return
  fi
  # sshd uses the first value it reads for a keyword, and reads drop-ins in lexical order, so 10- beats a
  # 50-cloud-init.conf that sets PasswordAuthentication yes.
  local dropin=/etc/ssh/sshd_config.d/10-lookout.conf
  sudo mkdir -p /etc/ssh/sshd_config.d </dev/null
  put_file "$dropin" \
'PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no'
  local changed=$FILE_CHANGED
  if [ "$changed" = 1 ]; then
    if ! sudo sshd -t </dev/null; then
      sudo rm -f "$dropin" </dev/null
      die "sshd rejected the new config, so I removed $dropin and changed nothing else"
    fi
  fi
  # Key login must still work under the merged config, or turning passwords off would lock the user out.
  if [ "$(sshd_value pubkeyauthentication)" != "yes" ] || [ "$(sshd_value authenticationmethods)" != "any" ]; then
    sudo rm -f "$dropin" </dev/null
    [ "$changed" = 1 ] || reload_ssh || true  # a drop-in from an earlier run is already live
    warn "ssh: sshd doesn't allow plain public-key login (PubkeyAuthentication or AuthenticationMethods is set otherwise), so I removed $dropin and password login stays on"
    return
  fi
  if [ "$changed" = 1 ]; then
    reload_ssh
    say "ssh: key-only login, no root login ($dropin, $RELOADED reloaded)"
  else
    say "ssh: already key-only"
  fi
  if [ "$(sshd_value passwordauthentication)" != "no" ]; then
    warn "ssh: sshd still reports PasswordAuthentication $(sshd_value passwordauthentication); another file may set it before $dropin"
  fi
}

step_firewall() {
  local config ports port status need=0
  config=$(sudo sshd -T </dev/null) || die "couldn't read sshd's config with sshd -T, so I won't turn the firewall on"
  ports=$(awk '$1 == "port" { print $2 }' <<<"$config")
  # sshd -T reports Port 22 even when a ListenAddress names another port or a socket unit sets the listener, so
  # also allow the port this session came in on (the last field of SSH_CONNECTION).
  local connection=${SSH_CONNECTION:-} session_port
  session_port=${connection##* }
  if [[ "$session_port" =~ ^[0-9]+$ ]] && ! grep -qx "$session_port" <<<"$ports"; then
    ports=${ports:+$ports$'\n'}$session_port
  fi
  [ -n "$ports" ] || die "couldn't find sshd's port, so I won't turn the firewall on"
  status=$(sudo ufw status verbose </dev/null || true)
  grep -q '^Status: active' <<<"$status" || need=1
  grep -q '^Default: deny (incoming), allow (outgoing)' <<<"$status" || need=1
  for port in $ports; do
    grep -Eq "^$port/tcp +ALLOW IN" <<<"$status" || need=1
  done
  if [ "$need" = 0 ]; then
    say "firewall: already on (deny incoming, ssh allowed on port ${ports//$'\n'/ })"
    return
  fi
  run_logged ufw-defaults sudo sh -c 'ufw default deny incoming && ufw default allow outgoing'
  for port in $ports; do
    run_logged ufw-allow sudo ufw allow "$port/tcp"
  done
  if run_logged ufw-enable sudo ufw --force enable; then
    say "firewall: on (deny incoming, ssh allowed on port ${ports//$'\n'/ })"
  else
    warn "firewall: ufw couldn't turn on (some containers lack the kernel support); the rules are set and the server stays open"
  fi
}

step_chromium() {
  [ "$CHROMIUM" = 1 ] || return 0
  local marker="$LOG_DIR/chromium-deps.done"
  if [ -f "$marker" ]; then
    say "chromium: system libraries already installed (delete $marker to run it again)"
    return
  fi
  # Playwright's installer runs apt as root. -H gives root its own home, so root-owned files stay out of ~/.cache.
  run_logged chromium-deps sudo -H env DEBIAN_FRONTEND=noninteractive "$HOME/.local/bin/uvx" --from playwright playwright install-deps chromium
  touch "$marker"
  say "chromium: system libraries installed (log: $LOG_DIR/chromium-deps.log)"
}

step_cloudflared() {
  [ "$CLOUDFLARED" = 1 ] || return 0
  # Unattended upgrades cover only the distribution's own packages unless another origin is named. An upgrade
  # replaces the binary; the running tunnel picks it up at its next restart.
  put_file /etc/apt/apt.conf.d/53lookout-cloudflared 'Unattended-Upgrade::Origins-Pattern { "origin=cloudflared"; };'
  if [ "$FILE_CHANGED" = 1 ]; then
    say "cloudflared: unattended upgrades now cover it"
  fi
  if [ -x /usr/bin/cloudflared ]; then
    say "cloudflared: already installed ($(/usr/bin/cloudflared --version | awk '{ print $3 }'))"
    return
  fi
  # Only the binary. The tunnel runs as a job, with its token a job secret that `lookout deploy` sends.
  local keyring=/usr/share/keyrings/cloudflare-main.gpg tmp
  tmp=$(mktemp)
  run_logged cloudflared-key curl -fsSL -o "$tmp" https://pkg.cloudflare.com/cloudflare-main.gpg
  [ -s "$tmp" ] || die "Cloudflare's signing key came back empty (see $LOG_DIR/cloudflared-key.log)"
  sudo install -m 0644 "$tmp" "$keyring" </dev/null
  rm -f "$tmp"
  put_file /etc/apt/sources.list.d/cloudflared.list \
    "deb [signed-by=$keyring] https://pkg.cloudflare.com/cloudflared any main"
  run_logged cloudflared-update sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 update
  run_logged cloudflared-install sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y cloudflared
  [ -x /usr/bin/cloudflared ] || die "apt installed cloudflared but /usr/bin/cloudflared isn't there (see $LOG_DIR/cloudflared-install.log)"
  say "cloudflared: installed ($(/usr/bin/cloudflared --version | awk '{ print $3 }'))"
}

step_rclone() {
  [ "$RCLONE" = 1 ] || return 0
  if command -v rclone >/dev/null 2>&1; then
    say "rclone: already installed ($(rclone version | sed -n 1p))"
    return
  fi
  run_logged rclone-update sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 update
  run_logged rclone-install sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y rclone
  say "rclone: installed ($(rclone version | sed -n 1p))"
}

summary() {
  local swap tz ufw reboot password
  swap=$(swapon --noheadings --show=NAME,SIZE | awk '{print $1 " " $2}' | paste -sd, -)
  tz=$(timedatectl show --property=Timezone --value)
  reboot=$(awk -F'"' '/Automatic-Reboot-Time/ { print $2 }' /etc/apt/apt.conf.d/52lookout-unattended 2>/dev/null || true)
  if [ "$HARDEN" = 1 ]; then
    password=$(sshd_value passwordauthentication)
    ufw=$(sudo ufw status </dev/null | sed -n 1p || true)
  else
    password="unchanged (--no-harden)"
    ufw="unchanged (--no-harden)"
  fi
  echo
  echo "Summary"
  echo "  uv:                   $("$HOME/.local/bin/uv" --version)"
  echo "  linger:               $(linger_state)"
  echo "  timezone:             $tz"
  echo "  swap:                 ${swap:-none}"
  echo "  upgrade reboot time:  ${reboot:-unset}"
  echo "  ssh password login:   $password"
  echo "  ufw:                  ${ufw:-unknown}"
}

main() {
  parse_args "$@"
  USER=${USER:-$(id -un)}
  check_sudo
  mkdir -p "$LOG_DIR"
  step_packages
  step_uv
  step_linger
  step_timezone
  step_swap
  step_unattended
  if [ "$HARDEN" = 1 ]; then
    step_ssh
    step_firewall
  else
    say "ssh and firewall: skipped (--no-harden)"
  fi
  step_chromium
  step_cloudflared
  step_rclone
  summary
}

main "$@"
