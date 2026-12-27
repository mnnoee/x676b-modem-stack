#!/bin/sh
# Put the LTE bearer into a dedicated network namespace.
#
# The host keeps its normal default route (WiFi/USB), so SSH and LAN stay
# intact, while any command can use LTE via:
#
#     ip netns exec lte <command>
#
# Usage: data_netns.sh [apn]
#        DATA_NETNS=name data_netns.sh   (default namespace name: lte)
set -u
NS=${DATA_NETNS:-lte}
HERE=$(dirname "$0")
APN=${1:-internet.mts.ru}

ns_iface() {
    ip netns exec "$NS" sh -c '
        for i in 0 1 2 3 4 5; do
            if ip -4 addr show ccmni$i 2>/dev/null | grep -q "inet "; then
                echo ccmni$i; exit 0
            fi
        done'
}

if ip netns list 2>/dev/null | grep -qw "$NS"; then
    IF=$(ns_iface)
    if [ -n "$IF" ]; then
        IP=$(ip netns exec "$NS" ip -4 addr show "$IF" | sed -n 's/.*inet \([0-9.]*\).*/\1/p')
        echo "DATA_NETNS_OK $NS $IF $IP"
        exit 0
    fi
else
    ip netns add "$NS" || exit 1
fi

OUT=$("$HERE/data_up.sh" "$APN" 2>&1)
echo "$OUT" | tail -3
IF=$(echo "$OUT" | sed -n 's/^DATA_UP_OK \([^ ]*\) .*/\1/p' | tail -1)
IP=$(echo "$OUT" | sed -n 's/^DATA_UP_OK [^ ]* \(.*\)/\1/p' | tail -1)
if [ -z "$IF" ] || [ -z "$IP" ]; then
    echo "data_netns: bearer did not come up" >&2
    exit 1
fi

ip link set "$IF" netns "$NS" || exit 1
ip netns exec "$NS" ip link set "$IF" up
ip netns exec "$NS" ip addr add "$IP"/32 dev "$IF" || exit 1
ip netns exec "$NS" ip route add default dev "$IF" 2>/dev/null
echo "DATA_NETNS_OK $NS $IF $IP"
