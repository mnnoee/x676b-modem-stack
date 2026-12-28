#!/bin/sh
# Install on X676B. Keep md1d, the data service and current call untouched.
set -eu
cd "$(dirname "$0")"
prefix=${DESTDIR:-}/usr/local
lib=$prefix/lib/x676b-modem
bin=$prefix/bin
unit=${DESTDIR:-}/etc/systemd/system
install -d "$bin" "$lib/sms" "$lib/volte" "$lib/cs" "$unit"
install -m 755 x676b-modem "$lib/"
install -m 755 sms/x676b-sms-* "$lib/sms/"
install -m 644 sms/pdu.py "$lib/sms/"
install -m 755 cs/x676b-*call "$lib/cs/"
install -m 644 volte/urc.py volte/imsd.py volte/media.py volte/calls.py volte/pdn.py \
    volte/volte_register.py volte/volte_rtp_call.py "$lib/volte/"
for f in x676b-modem sms/x676b-sms-list sms/x676b-sms-send cs/x676b-incall cs/x676b-outcall; do
    ln -sfn "../lib/x676b-modem/$f" "$bin/${f##*/}"
done
install -m 644 volte/x676b-imsd.service "$unit/"

# Remove only the previous installer’s link and private helper on upgrade.
if [ "$(readlink "$bin/x676b-imsctl" || :)" = "../lib/x676b-modem/volte/x676b-imsctl" ]; then
    rm -f "$bin/x676b-imsctl"
fi
rm -f "$lib/volte/x676b-imsctl"
