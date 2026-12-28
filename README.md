# x676b-modem-stack

[Русский](README.ru.md) · [Command reference (Russian)](CLI.ru.md) · [IMS (Russian)](volte/IMS.md)

Linux telephony tools for the Infinix Note 12 Pro (X676B, MediaTek MT6789).
The `x676b-modem` CLI uses `md1d` for calls, SMS and USSD.
The `x676b-imsd` service maintains IMS registration and handles incoming
VoLTE calls. The stack runs without Android RIL, Binder or proprietary Android libraries.

**Tested on MTS.** Other carriers have not been tested.

## Requirements

- Linux with MD1, CCCI, CCMNI, IPv6, network namespaces and XFRM ESP support.
- A configured `md1d` with its AT socket and SMS body support. VoLTE requires an IMS-enabled SIM.
- Python 3.12 or later, systemd and iproute2. Network checks use ping and curl.
- VoLTE audio uses ALSA, the VoiceCall/Earpiece UCM2 profile, the OpenCORE AMR-WB decoder and the vo-amrwbenc encoder.
- Circuit-switched calls require pcm2ctl, speechd and x676b-sph-param.

## Install

On the phone, with the modem running and no active call, run these commands
as root from the repository directory.

```sh
./install.sh
systemctl daemon-reload
systemctl enable --now x676b-imsd.service
x676b-modem status
```

When updating a running service, run `x676b-modem ims restart`.
The installer provides the CLI, compatibility commands and IMS service.
Provision the kernel, firmware, md1d and carrier data connection separately.

## Usage

```sh
x676b-modem --help
x676b-modem ims status
x676b-modem call status
x676b-modem sms list --summary
x676b-modem data status
```

Voice calls use VoLTE with AMR-WB by default. Use `--cs` for circuit-switched
calls. The CLI also supports sending SMS, reading text and PDU messages,
issuing single USSD requests and testing mobile connectivity.

Call details, messages and carrier replies may contain personal data.
Use synthetic examples in public bug reports.

## License

GPL-2.0
