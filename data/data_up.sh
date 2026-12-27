#!/bin/sh
# Bring up the LTE default bearer and configure ccmni<id % 100>.
#
# Usage: data_up.sh [apn] [--route]
#
#   apn      APN name (default internet.mts.ru)
#   --route  also replace the main default route with the cellular one
#            (only for tests: it breaks WiFi/USB routing)
#
# The modem must already be READY (md1:4) and attached (AT+CGATT? -> 1).
set -u
APN="internet.mts.ru"
ROUTE=0
for a in "$@"; do
    case "$a" in
        --route) ROUTE=1 ;;
        *) APN="$a" ;;
    esac
done

HERE=$(dirname "$0")
OUT=$(python3 "$HERE/mtk_data_up.py" "$APN" 2>&1)
echo "$OUT" | tail -6
ID=$(echo "$OUT" | sed -n 's/^EIFID=//p' | tail -1)
IP=$(echo "$OUT" | sed -n 's/^EIFIP=//p' | tail -1)
if [ -z "$ID" ] || [ -z "$IP" ]; then
    echo "data_up: no +EIF (modem not attached or APN rejected)" >&2
    exit 1
fi

IF="ccmni$((ID % 100))"
echo "data_up: id=$ID ip=$IP if=$IF"

ip addr flush dev "$IF" 2>/dev/null
ip addr add "$IP"/32 dev "$IF" || exit 1
ip link set "$IF" mtu 1400
ip link set "$IF" up

if [ "$ROUTE" = "1" ]; then
    ip route replace default dev "$IF"
fi
echo "DATA_UP_OK $IF $IP"
