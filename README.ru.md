# x676b-modem-stack

[English version](README.md)

Полностью нативный, **без Android-блобов** набор модемных и телефонных скриптов для **Infinix Note 12 Pro (X676B, MediaTek MT6789 / Helio G99)** на mainline **Linux 7.4**.

Никакого Android RIL, никаких `volte_imcb`/`volte_stack`/`volte_ua`, никакого Binder/HIDL — всё работает напрямую поверх ядерных интерфейсов CCCI/DPMAIF/ALSA/XFRM и демона `md1d`.

## Связанные проекты
- **Ядро (Linux 7.4, ветка `x676b-7.4`):** <https://github.com/mnnoee/linux-mainline-mt6789-x676b>
- **U-Boot:** <https://github.com/mnnoee/u-boot-x676b> (также <https://github.com/mnnoee/u-boot-mtk-g99>)

## Что работает на Linux 7.4 (`7.4.0-x676b+ #5`)
- **Запуск MD1 (`md1:4 READY`)** через `boot/boot_modem.py` (`clr_shm.bin` + `mpu_md.bin` + `boot_arch.py` со всеми флагами `AMD=1`).
- **Мобильный интернет LTE (`ccmni0` / DPMAIF)** через `data/mtk_data_up.py`, работающий строго через `md1d at` (без гонки за `/dev/ttyC0`).
- **CS-звонки** (полный дуплекс, исходящие и входящие) через `cs/x676b-outcall` и `cs/x676b-incall` на **`8000 Hz, 2 ch`**.
- **SMS** — отправка произвольного текста (ASCII text mode + кириллица/Unicode UCS-2 PDU) через `sms/x676b-sms-send` и чтение входящих `+CMT:` (включая concat UCS-2) через `sms/x676b-sms-list`.
- **USSD** (`AT+CUSD=1,"*100#",15` через `md1d at`).
- **Нативный VoLTE / IMS HD Voice (`AMR-WB/16000`, `23.85 kbps`)** через `volte/volte_rtp_call.py`:
  - `ims` PDN на LTE + SLAAC global IPv6 + обнаружение P-CSCF (`AT+CGCONTRDP`).
  - `SIP REGISTER` → `401 Unauthorized` (`AKAv1-MD5` + `Security-Server: ipsec-3gpp`).
  - Настоящий 3GPP AKA на `ISIM` (`AT+CCHO` / `AT+CGLA`).
  - Нативный Linux IPsec ESP (`ip xfrm`, `hmac-md5-96`, `cipher_null`) → **`SIP/2.0 200 OK`**.
  - `SIP INVITE` → `100 Trying` → `180 Ringing` → **`200 OK`** → `ACK` → **`BYE`** → `200 OK`.
  - Двусторонний RTP аудио-мост через `libvo-amrwbenc.so.0` (энкодер) + `libopencore-amrwb.so.0` (декодер) + `aplay`/`arecord` (`16 kHz`), с fallback на `AMR-NB/8000` (`libopencore-amrnb.so.0`).

## Структура репозитория
- `boot/` — `boot_modem.py` (`clr_shm`/`mpu_md` + обёртка над `boot_arch.py`)
- `data/` — `mtk_data_up.py`, `data_auto.sh`, `data_up.sh`, `data_down.sh`, `data_netns.sh`
- `cs/` — `x676b-outcall`, `x676b-incall` (проверенный чистый дуплекс `8000 Hz, 2 ch` на разговорный динамик)
- `sms/` — `x676b-sms-send`, `x676b-sms-list`
- `volte/` — `volte_register.py`, `volte_call.py`, `volte_rtp_call.py`

## Быстрый старт
```bash
# 1. Загрузка Linux 7.4 с модемом MD1 из U-Boot (18d1:4ee0)
python3 boot/boot_modem.py

# 2. Проверка модема и LTE-интернета
cat /sys/kernel/ccci/boot          # ожидается: md1:4
ip netns exec lte ping -c 3 1.1.1.1

# 3. CS-звонки (полный дуплекс 8000 Hz / 2 ch)
./cs/x676b-outcall +12345678901 20
./cs/x676b-incall 60

# 4. Отправка SMS (ASCII или кириллица) и просмотр входящих
./sms/x676b-sms-send +12345678901 "Привет из Linux 7.4!"
./sms/x676b-sms-list

# 5. Нативный VoLTE HD Voice звонок (AMR-WB/16000)
python3 volte/volte_rtp_call.py +12345678901 20
```

## Требования и известные особенности
- **Опции ядра для VoLTE IPsec:** `CONFIG_XFRM_USER=y`, `CONFIG_NET_KEY=y`, `CONFIG_INET_ESP=y`, `CONFIG_INET6_ESP=y`, `CONFIG_CRYPTO_NULL=y`, `CONFIG_CRYPTO_HMAC=y`, `CONFIG_CRYPTO_MD5=y`, `CONFIG_CRYPTO_SHA1=y`, `CONFIG_CRYPTO_CBC=y`, `CONFIG_CRYPTO_AES=y`.
- **Фикс `MD_BOOT_HS1_FAIL` на Linux 7.4:** флаг `GENPD_FLAG_NO_STAY_ON` для `MTK_SCPD_MODEM_PWRSEQ` в `drivers/pmdomain/mediatek/mtk-pm-domains.c`.
- **Особенность CS-аудио:** на `32000`/`48000 Hz` в `AFIFO` `PCM_2` возникает 4-слотовое повторение (роботизированный голос и гудки). Режим **`8000 Hz, 2 ch`** полностью устраняет проблему. Избегайте `16000 Hz, 1 ch` + `speechd voice 0 1` в CS (вызывает сбой ядра).
- **Энкодер AMR-WB:** `libopencore-amrwb` содержит только декодер; для HD Voice uplink соберите `https://github.com/mstorsjo/vo-amrwbenc` под `aarch64` и положите `libvo-amrwbenc.so.0` в `/usr/local/lib/`.
- **`md1d`:** `sms/x676b-sms-send` использует расширение SOH (`\x01`) сокета `at.sock` (`AT+CMGS=...\x01<body>\n`).

## Лицензия
GPL-2.0
