#!/bin/sh
# Tear down the LTE default bearer and clean the ccmni interfaces.
#
# Handles both modes: interfaces in the host netns and interfaces moved to
# a data netns (they are moved back to the host first).
#
# Usage: data_down.sh
set -u
D=${MD1D_AT:-/usr/local/bin/md1d}

echo "data_down: deactivate PDN"
$D at -t 20000 'AT+EAPNACT=0,0' 2>&1 | tail -2

# Move any ccmni back from data namespaces (netns 1 == host).
for ns in $(ip netns list 2>/dev/null | awk '{print $1}'); do
    for i in 0 1 2 3 4 5; do
        if ip netns exec "$ns" ip link show "ccmni$i" >/dev/null 2>&1; then
            ip netns exec "$ns" ip link set "ccmni$i" netns 1 2>/dev/null
        fi
    done
done

for i in 0 1 2 3 4 5; do
    IF="ccmni$i"
    ip route del default dev "$IF" 2>/dev/null
    ip addr flush dev "$IF" 2>/dev/null
    ip link set "$IF" down 2>/dev/null
done
echo "DATA_DOWN_OK"
