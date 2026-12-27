#!/bin/sh
# Wait for MD1 to be READY/attached and bring the LTE default bearer up.
# Used by x676b-data.service at boot; safe to run by hand.
set -u
D=/usr/local/bin/md1d
HERE=$(dirname "$0")
APN=${1:-internet.mts.ru}

wait_ready() {
    i=0
    while [ $i -lt 60 ]; do
        grep -q 'md1:4' /sys/kernel/ccci/boot 2>/dev/null && return 0
        i=$((i + 1))
        sleep 2
    done
    return 1
}

wait_attached() {
    i=0
    while [ $i -lt 30 ]; do
        A=$($D at -t 8000 'AT+CGATT?' 2>/dev/null | grep -o 'CGATT: [0-9]')
        [ "$A" = "CGATT: 1" ] && return 0
        i=$((i + 1))
        sleep 4
    done
    return 1
}

wait_ready || { echo "data_auto: modem not ready"; exit 1; }

if ! wait_attached; then
    echo "data_auto: not attached, CFUN=1"
    $D at -t 40000 -l 15000 'AT+CFUN=1' >/dev/null 2>&1
    wait_attached || { echo "data_auto: still not attached"; exit 1; }
fi

# Already up?  Keep it.
for i in 0 1 2 3 4 5; do
    if ip -4 addr show "ccmni$i" 2>/dev/null | grep -q 'inet '; then
        echo "data_auto: ccmni$i already configured"
        exit 0
    fi
done

# Optional netns mode: set DATA_NETNS=<name> in /etc/default/x676b-data
if [ -n "${DATA_NETNS:-}" ]; then
    exec sh "$HERE/data_netns.sh" "$APN"
fi

sh "$HERE/data_up.sh" "$APN"
