# x676b-modem-stack

[Русская версия](README.ru.md)

Native, **Android-free** modem & telephony userspace scripts for the **Infinix Note 12 Pro (X676B, MediaTek MT6789 / Helio G99)** running mainline **Linux 7.4**.

No proprietary Android RIL, no `volte_imcb`/`volte_stack`/`volte_ua` blobs, no Binder/HIDL — everything talks directly to the kernel CCCI/DPMAIF/ALSA/XFRM interfaces and `md1d`.

## Related projects
- **Kernel (Linux 7.4, branch `x676b-7.4`):** <https://github.com/mnnoee/linux-mainline-mt6789-x676b>
- **U-Boot:** <https://github.com/mnnoee/u-boot-x676b> (also <https://github.com/mnnoee/u-boot-mtk-g99>)

## What works on Linux 7.4 (`7.4.0-x676b+ #5`)
- **MD1 bring-up (`md1:4 READY`)** via `boot/boot_modem.py` (`clr_shm.bin` + `mpu_md.bin` + `boot_arch.py` with full `AMD=1` flags).
- **LTE data (`ccmni0` / DPMAIF)** via `data/mtk_data_up.py` routed through `md1d at` (no `/dev/ttyC0` race conditions).
- **CS voice calls** (full-duplex outgoing & incoming) via `cs/x676b-outcall` and `cs/x676b-incall` at **`8000 Hz, 2 ch`**.
- **SMS** — sending arbitrary text (ASCII text mode + Cyrillic/Unicode UCS-2 PDU) via `sms/x676b-sms-send` and decoding incoming `+CMT:` (including concatenated UCS-2) via `sms/x676b-sms-list`.
- **USSD** (`AT+CUSD=1,"*100#",15` via `md1d at`).
- **Native VoLTE / IMS HD Voice (`AMR-WB/16000`, `23.85 kbps`)** via `volte/volte_rtp_call.py`:
  - `ims` PDN on LTE + SLAAC global IPv6 + P-CSCF discovery (`AT+CGCONTRDP`).
  - `SIP REGISTER` → `401 Unauthorized` (`AKAv1-MD5` + `Security-Server: ipsec-3gpp`).
  - Real 3GPP AKA on SIM `ISIM` (`AT+CCHO` / `AT+CGLA`).
  - Linux IPsec ESP transport SAs (`ip xfrm`, `hmac-md5-96`, `cipher_null`) → **`SIP/2.0 200 OK`**.
  - `SIP INVITE` → `100 Trying` → `180 Ringing` → **`200 OK`** → `ACK` → **`BYE`** → `200 OK`.
  - Full-duplex RTP audio bridge using `libvo-amrwbenc.so.0` (encoder) + `libopencore-amrwb.so.0` (decoder) + `aplay`/`arecord` (`16 kHz`), with `AMR-NB/8000` (`libopencore-amrnb.so.0`) fallback.

## Repository layout
- `boot/` — `boot_modem.py` (pre-boot `clr_shm`/`mpu_md` + `boot_arch.py` wrapper)
- `data/` — `mtk_data_up.py`, `data_auto.sh`, `data_up.sh`, `data_down.sh`, `data_netns.sh`
- `cs/` — `x676b-outcall`, `x676b-incall` (verified `8000 Hz, 2 ch` full-duplex earpiece routing)
- `sms/` — `x676b-sms-send`, `x676b-sms-list`
- `volte/` — `volte_register.py`, `volte_call.py`, `volte_rtp_call.py`

## Quick start
```bash
# 1. Boot Linux 7.4 with MD1 modem from U-Boot (18d1:4ee0)
python3 boot/boot_modem.py

# 2. Check modem & LTE data
cat /sys/kernel/ccci/boot          # expect: md1:4
ip netns exec lte ping -c 3 1.1.1.1

# 3. CS voice call (full-duplex 8000 Hz / 2 ch)
./cs/x676b-outcall +12345678901 20
./cs/x676b-incall 60

# 4. SMS send (ASCII or Cyrillic/Unicode) & list incoming
./sms/x676b-sms-send +12345678901 "Hello from Linux 7.4!"
./sms/x676b-sms-list

# 5. Native VoLTE HD Voice call (AMR-WB/16000)
python3 volte/volte_rtp_call.py +12345678901 20
```

## Notes & requirements
- **Kernel config for VoLTE IPsec:** `CONFIG_XFRM_USER=y`, `CONFIG_NET_KEY=y`, `CONFIG_INET_ESP=y`, `CONFIG_INET6_ESP=y`, `CONFIG_CRYPTO_NULL=y`, `CONFIG_CRYPTO_HMAC=y`, `CONFIG_CRYPTO_MD5=y`, `CONFIG_CRYPTO_SHA1=y`, `CONFIG_CRYPTO_CBC=y`, `CONFIG_CRYPTO_AES=y`.
- **Kernel fix for `MD_BOOT_HS1_FAIL` on Linux 7.4:** set `GENPD_FLAG_NO_STAY_ON` for `MTK_SCPD_MODEM_PWRSEQ` in `drivers/pmdomain/mediatek/mtk-pm-domains.c`.
- **CS audio quirk:** `PCM_2` at `32000`/`48000 Hz` exhibits a 4-slot `AFIFO` sample-and-hold artifact (robotic voice & ringback). Using **`8000 Hz, 2 ch`** completely eliminates it. Avoid `16000 Hz, 1 ch` with `speechd voice 0 1` on CS (reproduces a kernel DIE).
- **AMR-WB encoder:** `libopencore-amrwb` provides the decoder only; cross-compile `https://github.com/mstorsjo/vo-amrwbenc` for `aarch64` and install `libvo-amrwbenc.so.0` to `/usr/local/lib/` for HD Voice uplink.
- **`md1d`:** `sms/x676b-sms-send` expects `md1d`'s `at.sock` SOH (`\x01`) extension (`AT+CMGS=...\x01<body>\n`).

## License
GPL-2.0
