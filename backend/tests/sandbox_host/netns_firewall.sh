#!/usr/bin/env bash
# Runs inside `unshare -rn` (root only in a private user + network namespace; the real host is
# untouched). Builds a Docker-like topology and checks the BuildFix firewall against real iptables.
# Driven by tests/sandbox_host/test_firewall_netns.py.
set -euo pipefail
FW="$1"            # path to buildfix-sandbox-firewall
WORK="$2"          # scratch dir
PIDS=()
cleanup() { for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT

child() { # child NAME: a sleeping process in its own network namespace; echoes its pid
  unshare -n sleep 600 & local pid=$!
  PIDS+=("$pid"); sleep 0.2; echo "$pid" > "$WORK/$1.pid"
}
in_ns() { local pid; pid=$(cat "$WORK/$1.pid"); shift; nsenter -t "$pid" -n "$@"; }
link() { # link NAME HOST_IF HOST_ADDR CHILD_ADDR... : veth between "host" and child NAME
  local name="$1" hif="$2" haddr="$3"; shift 3
  local pid; pid=$(cat "$WORK/$name.pid")
  ip link add "$hif" type veth peer name eth0 netns "$pid"
  if [ "$haddr" = bridge ]; then
    ip link set "$hif" master br-test
  else
    ip addr add "$haddr" dev "$hif"
  fi
  ip link set "$hif" up
  for a in "$@"; do in_ns "$name" ip addr add "$a" dev eth0; done
  in_ns "$name" ip link set eth0 up
  in_ns "$name" ip link set lo up
}
listen() { # listen NS|host ADDR PORT
  local code="import socket,sys;s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind((sys.argv[1],int(sys.argv[2])));s.listen(50)
while True:
  c,_=s.accept();c.close()"
  if [ "$1" = host ]; then python3 -c "$code" "$2" "$3" & else in_ns "$1" python3 -c "$code" "$2" "$3" & fi
  PIDS+=("$!")
}

ip link set lo up
echo 1 > /proc/sys/net/ipv4/ip_forward
ip link add br-test type bridge
ip addr add 172.30.0.1/24 dev br-test
ip link set br-test up

for n in ctr vpc meta inet; do child "$n"; done
link ctr  hctr  bridge           172.30.0.2/24
link vpc  hvpc  10.20.0.1/16     10.20.0.5/16 10.20.0.2/16
link meta hmeta 169.254.169.1/16 169.254.169.254/16
link inet hinet 203.0.113.1/24   203.0.113.10/24
in_ns ctr  ip route add default via 172.30.0.1
in_ns vpc  ip route add default via 10.20.0.1
in_ns meta ip route add default via 169.254.169.1
in_ns inet ip route add default via 203.0.113.1

listen vpc  10.20.0.5 5432       # "RDS"
listen vpc  10.20.0.2 53         # the VPC resolver, TCP
listen vpc  10.20.0.2 5432       # another port on the resolver: must stay closed
listen meta 169.254.169.254 80   # instance metadata
listen inet 203.0.113.10 443     # "the internet" (control)
listen host 172.30.0.1 8000      # the host, on the bridge gateway
listen host 10.20.0.1 22         # the host, on its VPC address
sleep 0.8

TARGETS='[["203.0.113.10",443],["10.20.0.2",53],["10.20.0.5",5432],["10.20.0.2",5432],["169.254.169.254",80],["172.30.0.1",8000],["10.20.0.1",22]]'
probe() {
  in_ns ctr python3 -c '
import json,socket,sys
out={}
for h,p in json.loads(sys.argv[1]):
    try:
        socket.create_connection((h,p),timeout=1.5).close(); out[f"{h}:{p}"]="open"
    except OSError: out[f"{h}:{p}"]="closed"
print(json.dumps(out))' "$TARGETS"
}

# Docker's chain layout: FORWARD jumps to DOCKER-USER first.
iptables -w -N DOCKER-USER
iptables -w -A DOCKER-USER -j RETURN
iptables -w -I FORWARD 1 -j DOCKER-USER

echo "BEFORE $(probe)"
printf 'VPC_CIDR=10.20.0.0/16\nDNS_SERVERS=10.20.0.2,169.254.169.253\n' > "$WORK/firewall.env"
bash "$FW" --config "$WORK/firewall.env"
echo "AFTER $(probe)"
iptables-save > "$WORK/rules1"
bash "$FW" --config "$WORK/firewall.env" >/dev/null
iptables-save > "$WORK/rules2"
echo "RULES $(grep -c '^-A' "$WORK/rules1") $(grep -c '^-A' "$WORK/rules2")"
diff <(grep '^-A' "$WORK/rules1") <(grep '^-A' "$WORK/rules2") >/dev/null && echo "IDEMPOTENT yes" || echo "IDEMPOTENT no"
echo "AFTER2 $(probe)"
echo "ACCEPTS $(grep -c 'BUILDFIX.*ACCEPT' "$WORK/rules1" || true)"
