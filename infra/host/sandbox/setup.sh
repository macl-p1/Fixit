#!/usr/bin/env bash
# BuildFix sandbox host bootstrap (Phase 6.3 S7). Ubuntu 24.04 LTS, x86_64, run as root.
# Idempotent: a second run changes nothing and restarts nothing.
#
#   1. Packages: Docker Engine + Compose plugin (Docker's apt repo, signing key pinned by
#      fingerprint, version >= 28 for isolated bridge gateways), gVisor runsc (pinned release,
#      archive SHA-512 pinned here), unattended-upgrades, zstd, iptables, the AWS CLI.
#   2. Files: daemon.json (runsc registered, runc stays default), the DOCKER-USER firewall and its
#      unit, the buildfix-sandbox.slice that caps all runs together, the cleanup timer, the runner
#      unit + start script, the compose file, the CloudWatch agent config.
#   3. Services: restart Docker only if daemon.json changed; (re)apply the firewall; enable the
#      sweep timer and the runner. The runner starts only when the firewall unit is active.
#
# The CloudWatch agent itself is installed by SSM (AWS-ConfigureAWSPackage, S8); this script
# writes its config and loads it if the agent is present. The SSM agent ships with Ubuntu AMIs.
#
# Usage:
#   sudo ./setup.sh [--config FILE]           configure this host (default /etc/buildfix/sandbox-host.env)
#   ./setup.sh --render-only DIR [--config FILE]
#        write every managed file under DIR (DIR/etc/..., DIR/usr/...) and nothing else:
#        no packages, no systemctl, no firewall. Used by the tests and for review.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FILES="$HERE/files"
COMPOSE_SRC="$HERE/../../docker-compose.sandbox.yml"
CONFIG=/etc/buildfix/sandbox-host.env
ROOT=""
RENDER_ONLY=0

# Pinned releases. Change only together with a re-run of `make test-docker-runsc`.
GVISOR_RELEASE=20261214.0
GVISOR_SHA512=0017f87e94d855d103158a2d506933ba9ea047010d3edeaba5c8e93a6813a18c5fdb0e9e6c98b9605d8e8377244a121a9937eb0aec4154b4fa6d3c3bef6c51fb
GVISOR_DIR=/usr/local/lib/gvisor
DOCKER_KEY_FINGERPRINT=9DC858229FC7DD38854AE2D88D81803C0EBFCD88
DOCKER_MIN_MAJOR=28

while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG="$2"; shift 2 ;;
    --render-only) RENDER_ONLY=1; ROOT="${2%/}"; shift 2 ;;
    -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
    *) echo "usage: $0 [--config FILE] [--render-only DIR]" >&2; exit 2 ;;
  esac
done

log() { echo "setup: $*"; }
die() { echo "setup: $*" >&2; exit 1; }

[ -r "$CONFIG" ] || die "config $CONFIG not found (copy sandbox-host.env.example)"
if [ "$RENDER_ONLY" = 1 ]; then
  [ -n "$ROOT" ] && [ -d "$ROOT" ] || die "--render-only needs an existing directory"
else
  [ "$(id -u)" = 0 ] || die "run as root (or use --render-only DIR)"
fi

value() { sed -n "s/^$1=//p" "$CONFIG" | tail -n 1; }
need() {
  local v
  v=$(value "$1")
  [[ "$v" =~ $2 ]] || die "$1 missing or malformed in $CONFIG"
  printf '%s' "$v"
}

VPC_CIDR=$(need VPC_CIDR '^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$')
DNS_SERVERS=$(need DNS_SERVERS '^([0-9]{1,3}\.){3}[0-9]{1,3}(,([0-9]{1,3}\.){3}[0-9]{1,3})*$')
SLICE_CPU_QUOTA=$(value SLICE_CPU_QUOTA)
SLICE_MEMORY_MAX=$(value SLICE_MEMORY_MAX)
if [ -z "$SLICE_CPU_QUOTA" ]; then
  cpus=$(nproc)
  SLICE_CPU_QUOTA="$(( (cpus > 1 ? cpus - 1 : 1) * 100 ))%"
fi
if [ -z "$SLICE_MEMORY_MAX" ]; then
  total_mib=$(( $(sed -n 's/^MemTotal: *\([0-9]*\) kB$/\1/p' /proc/meminfo) / 1024 ))
  mem=$(( total_mib - 1536 ))
  [ "$mem" -ge 1024 ] || mem=1024
  SLICE_MEMORY_MAX="${mem}M"
fi
[[ "$SLICE_CPU_QUOTA" =~ ^[0-9]{2,4}%$ ]] || die "SLICE_CPU_QUOTA malformed (e.g. 100%)"
[[ "$SLICE_MEMORY_MAX" =~ ^[0-9]+[KMG]$ ]] || die "SLICE_MEMORY_MAX malformed (e.g. 6144M)"

CHANGED=()
# put SRC DEST MODE: install SRC at $ROOT/DEST only if the content or mode differs.
put() {
  local src="$1" dest="$ROOT$2" mode="$3"
  if [ -f "$dest" ] && cmp -s "$src" "$dest" && [ "$(stat -c %a "$dest")" = "${mode#0}" ]; then
    return 0
  fi
  install -D -m "$mode" "$src" "$dest"
  CHANGED+=("$2")
  log "updated $2"
}
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
# render SRC DEST MODE: substitute @NAME@ placeholders (values validated above), then put.
render() {
  sed -e "s#@SLICE_CPU_QUOTA@#$SLICE_CPU_QUOTA#g" \
      -e "s#@SLICE_MEMORY_MAX@#$SLICE_MEMORY_MAX#g" \
      -e "s#@RUNSC_PATH@#$GVISOR_DIR/runsc#g" \
      "$1" > "$TMP/rendered"
  put "$TMP/rendered" "$2" "$3"
}
changed() { # changed PATH...: did any of these change in this run?
  local c p
  for c in "${CHANGED[@]}"; do
    for p in "$@"; do [ "$c" = "$p" ] && return 0; done
  done
  return 1
}

# --- 1. packages ---------------------------------------------------------------------------------

os_field() { # os_field NAME: a value from /etc/os-release, parsed (never sourced), quotes removed
  sed -n "s/^$1=//p" /etc/os-release | tail -n 1 | tr -d '"'
}

install_packages() {
  local os_id os_version codename
  os_id=$(os_field ID)
  os_version=$(os_field VERSION_ID)
  codename=$(os_field VERSION_CODENAME)
  [ "$os_id" = ubuntu ] && [ "$os_version" = 24.04 ] || die "Ubuntu 24.04 required"
  [ "$(uname -m)" = x86_64 ] || die "x86_64 required"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get install -y -q ca-certificates curl gnupg zstd iptables unattended-upgrades

  # Docker's apt repository, its key checked against the published fingerprint.
  local keyring=/etc/apt/keyrings/docker.asc
  if [ ! -s "$keyring" ]; then
    install -d -m 0755 /etc/apt/keyrings
    curl -fsSL --proto '=https' https://download.docker.com/linux/ubuntu/gpg -o "$TMP/docker.asc"
    local fpr
    fpr=$(gpg --show-keys --with-colons "$TMP/docker.asc" | awk -F: '$1=="fpr"{print $10; exit}')
    [ "$fpr" = "$DOCKER_KEY_FINGERPRINT" ] || die "Docker apt key fingerprint mismatch: $fpr"
    install -m 0644 "$TMP/docker.asc" "$keyring"
  fi
  echo "deb [arch=amd64 signed-by=$keyring] https://download.docker.com/linux/ubuntu ${codename} stable" \
    > "$TMP/docker.list"
  put "$TMP/docker.list" /etc/apt/sources.list.d/docker.list 0644
  if changed /etc/apt/sources.list.d/docker.list || ! command -v docker >/dev/null; then
    apt-get update -q
    apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-compose-plugin
  fi
  local major
  major=$(docker version --format '{{.Server.Version}}' 2>/dev/null | cut -d. -f1 || true)
  [ -n "$major" ] && [ "$major" -ge "$DOCKER_MIN_MAJOR" ] \
    || die "Docker Engine >= $DOCKER_MIN_MAJOR required (isolated bridge gateways)"

  # gVisor: the pinned release archive, verified against the SHA-512 pinned above.
  local installed=""
  if [ -x "$GVISOR_DIR/runsc" ]; then
    installed=$("$GVISOR_DIR/runsc" --version 2>/dev/null || true)
  fi
  if [[ "$installed" != *"release-$GVISOR_RELEASE"* ]]; then
    local url="https://storage.googleapis.com/gvisor/releases/release/$GVISOR_RELEASE/x86_64/gvisor.tar.zstd"
    curl -fsSL --proto '=https' "$url" -o "$TMP/gvisor.tar.zstd"
    echo "$GVISOR_SHA512  $TMP/gvisor.tar.zstd" | sha512sum -c --quiet - || die "gVisor archive checksum mismatch"
    install -d -m 0755 "$TMP/gvisor"
    tar --zstd -xf "$TMP/gvisor.tar.zstd" -C "$TMP/gvisor"
    # The archive holds runsc, its gvisor-bin/ sidecars (runsc needs them next to it) and a
    # containerd shim that Docker doesn't use.
    [ -f "$TMP/gvisor/runsc" ] && [ -d "$TMP/gvisor/gvisor-bin" ] || die "unexpected gVisor archive layout"
    rm -rf "$GVISOR_DIR.new"
    install -d -m 0755 "$GVISOR_DIR.new"
    cp -a "$TMP/gvisor/runsc" "$TMP/gvisor/gvisor-bin" "$GVISOR_DIR.new/"
    chown -R root:root "$GVISOR_DIR.new"
    rm -rf "$GVISOR_DIR"
    mv "$GVISOR_DIR.new" "$GVISOR_DIR"
    CHANGED+=("$GVISOR_DIR")
    log "installed gVisor release-$GVISOR_RELEASE"
  fi

  if ! command -v aws >/dev/null; then
    snap install aws-cli --classic
  fi
}

# --- 2. files ------------------------------------------------------------------------------------

render_files() {
  render "$FILES/daemon.json.in" /etc/docker/daemon.json 0644
  render "$FILES/buildfix-sandbox.slice.in" /etc/systemd/system/buildfix-sandbox.slice 0644
  printf 'VPC_CIDR=%s\nDNS_SERVERS=%s\n' "$VPC_CIDR" "$DNS_SERVERS" > "$TMP/firewall.env"
  put "$TMP/firewall.env" /etc/buildfix/firewall.env 0644
  put "$CONFIG" /etc/buildfix/sandbox-host.env 0644
  put "$FILES/buildfix-sandbox-firewall" /usr/local/sbin/buildfix-sandbox-firewall 0755
  put "$FILES/buildfix-sandbox-firewall.service" /etc/systemd/system/buildfix-sandbox-firewall.service 0644
  put "$FILES/buildfix-sandbox-sweep" /usr/local/sbin/buildfix-sandbox-sweep 0755
  put "$FILES/buildfix-sandbox-sweep.service" /etc/systemd/system/buildfix-sandbox-sweep.service 0644
  put "$FILES/buildfix-sandbox-sweep.timer" /etc/systemd/system/buildfix-sandbox-sweep.timer 0644
  put "$FILES/buildfix-sandbox-runner-up" /usr/local/sbin/buildfix-sandbox-runner-up 0755
  put "$FILES/buildfix-sandbox-runner.service" /etc/systemd/system/buildfix-sandbox-runner.service 0644
  put "$COMPOSE_SRC" /opt/buildfix/docker-compose.sandbox.yml 0644
  put "$FILES/20auto-upgrades" /etc/apt/apt.conf.d/20auto-upgrades 0644
  put "$FILES/cloudwatch-agent.json" /etc/buildfix/cloudwatch-agent.json 0644
}

# --- 3. services ---------------------------------------------------------------------------------

apply_services() {
  if changed /etc/systemd/system/buildfix-sandbox.slice /etc/systemd/system/buildfix-sandbox-firewall.service \
      /etc/systemd/system/buildfix-sandbox-sweep.service /etc/systemd/system/buildfix-sandbox-sweep.timer \
      /etc/systemd/system/buildfix-sandbox-runner.service; then
    systemctl daemon-reload
  fi
  if changed /etc/docker/daemon.json "$GVISOR_DIR"; then
    log "restarting Docker (daemon.json or runsc changed)"
    systemctl restart docker
  fi
  local runtimes
  runtimes=$(docker info --format '{{json .Runtimes}}')
  [[ "$runtimes" == *'"runsc"'* ]] || die "runsc is not registered with Docker"
  systemctl enable docker >/dev/null 2>&1
  systemctl enable buildfix-sandbox-firewall.service >/dev/null 2>&1
  if changed /usr/local/sbin/buildfix-sandbox-firewall /etc/buildfix/firewall.env \
      /etc/systemd/system/buildfix-sandbox-firewall.service /etc/docker/daemon.json; then
    systemctl restart buildfix-sandbox-firewall.service
  else
    systemctl start buildfix-sandbox-firewall.service
  fi
  systemctl is-active --quiet buildfix-sandbox-firewall.service || die "firewall unit is not active"
  systemctl enable --now buildfix-sandbox-sweep.timer >/dev/null 2>&1
  if command -v amazon-cloudwatch-agent-ctl >/dev/null && changed /etc/buildfix/cloudwatch-agent.json; then
    amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c file:/etc/buildfix/cloudwatch-agent.json >/dev/null
  fi
  systemctl enable buildfix-sandbox-runner.service >/dev/null 2>&1
  if changed /usr/local/sbin/buildfix-sandbox-runner-up /etc/buildfix/sandbox-host.env \
      /opt/buildfix/docker-compose.sandbox.yml /etc/systemd/system/buildfix-sandbox-runner.service; then
    systemctl restart buildfix-sandbox-runner.service
  else
    systemctl start buildfix-sandbox-runner.service
  fi
}

if [ "$RENDER_ONLY" = 1 ]; then
  render_files
else
  install_packages
  render_files
  apply_services
fi
log "${#CHANGED[@]} change(s)"
