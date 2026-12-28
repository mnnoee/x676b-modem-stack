# x676b-modem-stack

**English** · [Русский](README.ru.md) · [User guide](CLI.md) · [IMS internals](volte/IMS.md)

> [!IMPORTANT]
> **Linux telephony works on the X676B and has been tested on MTS.**
> The telephony stack may also work on other devices with the MediaTek Helio G99 (MT6789),
> but we have not tested it on those devices.
>
> This repository does not yet include a bootable Linux image for the phone.
> If you are starting from stock Android, you will need to set up Linux boot,
> a kernel with device support, the modem and audio yourself.
> This requires experience with embedded Linux.
> The `install.sh` script installs the telephony tools and IMS service on a running Linux system.

`x676b-modem` provides Linux telephony on the Infinix Note 12 Pro
(X676B, MediaTek MT6789). Use one command to make and receive calls,
read and send SMS, issue USSD requests and check internet access over LTE.

The `x676b-imsd` service keeps VoLTE registered and handles incoming calls
after you close the terminal. Voice travels over RTP with AMR-WB.
Circuit-switched (CS) calling is also available. The stack runs without
Android RIL, Binder or Android libraries.

Other carriers have not been tested.

## Prerequisites

Start with a working MD1 modem on the phone. Provision the kernel,
modem firmware, `md1d` and device audio profile separately.

| Component | Requirements |
| --- | --- |
| System | Linux with CCCI and CCMNI, systemd, Python 3.12+, Bash, iproute2 |
| Modem | [`md1d`](https://github.com/mnnoee/md1d_mt6789) with an AT socket, URC events and SMS body support |
| VoLTE | SIM provisioned for VoLTE, IPv6 SLAAC, network namespaces, XFRM ESP |
| VoLTE audio | alsa-utils, a UCM2 profile for `mt6789mt6366` with `VoiceCall` and `Earpiece`, [AMR-WB libraries](volte/IMS.md) |
| CS calls | `pcm2ctl`, `speechd`, `x676b-sph-param` |
| Internet checks | A working data connection in the `lte` namespace, `ping`, `curl` and CA certificates |

## Install

On the phone, open the repository directory as root. End any active call
before running these commands.

```sh
./install.sh
systemctl daemon-reload
systemctl enable --now x676b-imsd.service
x676b-modem status
```

The installer places the command in `/usr/local/bin`, modules in
`/usr/local/lib/x676b-modem` and the service unit in `/etc/systemd/system`.
Configure mobile internet access separately.

## Take your first call

Run `x676b-modem status` and wait for `md1 = READY`, `ims.state = REGISTERED`
and `call.call_state = IDLE`. Call the device. When the call state changes
to `RINGING`, run `x676b-modem call answer`. Check that both parties can
hear each other, then run `x676b-modem call hangup`. The line should return to `IDLE`.

See the [user guide](CLI.md) for outgoing calls, SMS, USSD and LTE checks.
If registration stalls, follow the [IMS troubleshooting guide](volte/IMS.md).

## Upgrade

When the line is idle, run these commands from the new version's directory.

```sh
./install.sh
systemctl daemon-reload
x676b-modem ims restart
x676b-modem status
```

## Development

The tests use Python 3.12+ and local Unix sockets on Linux. They run without
a modem or SIM. Run both commands from the repository root.

```sh
python3 -m unittest
(cd volte && python3 -m unittest)
```

When reporting a problem, include the revision, action, expected result and
observed state. Remove phone numbers, SIM identifiers, messages, network
addresses and keys. Use fictional data in reproductions.

## License

GPL-2.0
