#!/usr/bin/env bash
# adsb-feed-tunnel.sh - make a Raspberry Pi's adsb.lol feed arrive from a server's IP address.
#
#   on the server:  sudo bash adsb-feed-tunnel.sh server [--endpoint PUBLIC_IP] [--port 51820]
#   on the Pi:      sudo bash adsb-feed-tunnel.sh pi feed-tunnel.conf
#   on either:      sudo bash adsb-feed-tunnel.sh uninstall
#
# WireGuard, for Debian, Ubuntu and Raspberry Pi OS. Only the feed's TCP ports go through the
# server. Everything else on the Pi keeps using its normal internet connection.
set -euo pipefail
umask 077

IF=wg0
CONF=/etc/wireguard/$IF.conf
NET=10.66.66                      # server is .1, Pi is .2
TABLE=51820                       # routing table on the Pi for the feed
PORTS="30004 1337 64004 31090"    # adsb.lol: position feed, its fallbacks, MLAT
UNITS="adsblol-feed adsblol-mlat" # services made by adsb.lol's own install script
DROPIN=feed-tunnel.conf

die() { echo "error: $*" >&2; exit 1; }
usage() { sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }
no_existing() {
    [ ! -e "$CONF" ] || die "$CONF already exists. If this script made it, run 'uninstall' first."
}
packages() {
    apt-get update -q
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "$@"
}

install_server() {
    local endpoint="" port=51820 wan src skey ppriv psk owner home out rules r
    while [ $# -gt 0 ]; do
        [ $# -ge 2 ] || usage
        case $1 in
            --endpoint) endpoint=$2 ;;
            --port) port=$2 ;;
            *) usage ;;
        esac
        shift 2
    done
    [[ $port =~ ^[0-9]+$ ]] || die "bad port: $port"
    no_existing
    if ip -4 route show | grep -q "^10\.66\.66\."; then die "$NET.0/24 is already in use here"; fi

    read -r wan src < <(ip -4 route get 1.1.1.1 |
        sed -n 's/.* dev \([^ ]*\).* src \([^ ]*\).*/\1 \2/p') || die "no IPv4 default route"
    if [ -z "$endpoint" ]; then
        case $src in
            10.*|192.168.*|172.1[6-9].*|172.2?.*|172.3[01].*|100.*)
                die "$src does not look public; pass --endpoint PUBLIC_IP" ;;
        esac
        endpoint=$src
    fi

    packages wireguard-tools iptables
    skey=$(wg genkey) ppriv=$(wg genkey) psk=$(wg genpsk)

    # These exist only while the tunnel is up, and go ahead of existing (e.g. ufw) rules
    # without changing them. The Pi can reach only the feed ports, so its key is no use as
    # a general proxy.
    rules="INPUT -i $wan -p udp --dport $port -j ACCEPT
FORWARD -i %i -j DROP
FORWARD -i %i -o $wan -p tcp -m multiport --dports ${PORTS// /,} -j ACCEPT
FORWARD -i $wan -o %i -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
POSTROUTING -t nat -s $NET.0/24 -o $wan -j MASQUERADE"

    mkdir -p /etc/wireguard
    {
        echo "# made by adsb-feed-tunnel.sh"
        echo "[Interface]"
        echo "Address = $NET.1/24"
        echo "ListenPort = $port"
        echo "PrivateKey = $skey"
        echo "PostUp = sysctl -q -w net.ipv4.ip_forward=1"
        while read -r r; do
            echo "PostUp = iptables -I $r"
            echo "PostDown = iptables -D $r"
        done <<<"$rules"
        echo
        echo "[Peer]"
        echo "PublicKey = $(wg pubkey <<<"$ppriv")"
        echo "PresharedKey = $psk"
        echo "AllowedIPs = $NET.2/32"
    } > "$CONF"

    owner=${SUDO_USER:-root}
    home=$(getent passwd "$owner" | cut -d: -f6)
    out=$home/feed-tunnel.conf
    rm -f "$out"
    cat > "$out" <<CFG
[Interface]
Address = $NET.2/32
PrivateKey = $ppriv

[Peer]
PublicKey = $(wg pubkey <<<"$skey")
PresharedKey = $psk
Endpoint = $endpoint:$port
AllowedIPs = 0.0.0.0/0
PersistentKeepalive = 25
CFG
    chown "$owner:" "$out"

    systemctl enable -q "wg-quick@$IF"
    systemctl restart "wg-quick@$IF"

    echo
    echo "Server is up on $endpoint, UDP port $port."
    if systemctl is-active -q firewalld; then
        echo "NOTE: firewalld is running and may still block this; allow UDP $port and forwarding there."
    fi
    echo "If a Linode Cloud Firewall is attached, add an inbound rule: UDP $port, ACCEPT."
    echo "Copy $out to the Pi, then delete it here: it holds the Pi's private key."
}

install_pi() {
    if [ $# -ne 1 ] || [ ! -f "$1" ]; then usage; fi
    local in=$1 server extra p u hs
    grep -q '^PrivateKey' "$in" || die "$in is not the file the server step made"
    server=$(sed -n 's/^Endpoint = \(.*\):[0-9]*$/\1/p' "$in")
    no_existing
    packages wireguard-tools iproute2 iptables

    # Table = off: the default route is left alone. Per feed port: local networks first (a
    # receiver elsewhere on the LAN), then the tunnel. IPv6 is refused so clients use IPv4.
    # MASQUERADE is for feed clients in Docker.
    extra="Table = off
PostUp = sysctl -q -w net.ipv4.conf.%i.rp_filter=2
PostUp = ip -4 route add default dev %i table $TABLE
PostUp = iptables -t nat -A POSTROUTING -o %i -j MASQUERADE
PostDown = iptables -t nat -D POSTROUTING -o %i -j MASQUERADE"
    for p in $PORTS; do
        extra+="
PostUp = ip -4 rule add pref 101 ipproto tcp dport $p lookup main suppress_prefixlength 0
PostUp = ip -4 rule add pref 102 ipproto tcp dport $p lookup $TABLE
PostDown = ip -4 rule del pref 101 ipproto tcp dport $p
PostDown = ip -4 rule del pref 102 ipproto tcp dport $p"
        if [ -e /proc/net/if_inet6 ]; then
            extra+="
PostUp = ip -6 rule add pref 101 ipproto tcp dport $p lookup main suppress_prefixlength 0
PostUp = ip -6 rule add pref 102 ipproto tcp dport $p unreachable
PostDown = ip -6 rule del pref 101 ipproto tcp dport $p
PostDown = ip -6 rule del pref 102 ipproto tcp dport $p"
        fi
    done

    mkdir -p /etc/wireguard
    awk -v extra="$extra" 'NR==1 {print "# made by adsb-feed-tunnel.sh"}
        {print} /^PrivateKey/ {print extra}' "$in" > "$CONF"

    # At boot, start the feed after the tunnel so it never connects from the home address first.
    for u in $UNITS; do
        mkdir -p "/etc/systemd/system/$u.service.d"
        printf '[Unit]\nWants=wg-quick@%s.service\nAfter=wg-quick@%s.service\n' "$IF" "$IF" \
            > "/etc/systemd/system/$u.service.d/$DROPIN"
        chmod 755 "/etc/systemd/system/$u.service.d"
        chmod 644 "/etc/systemd/system/$u.service.d/$DROPIN"
    done
    systemctl daemon-reload
    systemctl enable -q "wg-quick@$IF"
    systemctl restart "wg-quick@$IF"
    for u in $UNITS; do systemctl try-restart "$u" 2>/dev/null || true; done

    echo
    for _ in 1 2 3 4 5 6 7 8; do
        hs=$(wg show "$IF" latest-handshakes | awk '{print $2}')
        [ "${hs:-0}" -eq 0 ] || break
        sleep 2
    done
    [ "${hs:-0}" -ne 0 ] || die "installed, but the server is not answering. Usually UDP is blocked:
check the Linode Cloud Firewall. It connects by itself once that is fixed."
    timeout 10 bash -c '</dev/tcp/feed.adsb.lol/30004' 2>/dev/null ||
        die "the tunnel is up, but feed.adsb.lol port 30004 did not answer through it."
    echo "Working: this Pi reaches feed.adsb.lol through $server. It starts at boot."
    echo "Delete $in: it holds a private key."
}

uninstall() {
    local u
    if [ -e "$CONF" ] && ! grep -q "adsb-feed-tunnel.sh" "$CONF"; then
        die "$CONF was not made by this script"
    fi
    systemctl disable -q --now "wg-quick@$IF" || true
    rm -f "$CONF"
    for u in $UNITS; do
        rm -f "/etc/systemd/system/$u.service.d/$DROPIN"
        rmdir "/etc/systemd/system/$u.service.d" 2>/dev/null || true
    done
    systemctl daemon-reload
    for u in $UNITS; do systemctl try-restart "$u" 2>/dev/null || true; done
    echo "Removed the tunnel (packages are left installed)."
}

[ $# -gt 0 ] || usage
[ "$(id -u)" -eq 0 ] || die "run this with sudo"
cmd=$1; shift
case $cmd in
    server) install_server "$@" ;;
    pi) install_pi "$@" ;;
    uninstall) uninstall ;;
    *) usage ;;
esac
