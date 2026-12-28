# VoLTE and IMS on X676B

[Installation](../README.md) · [Commands](../CLI.md) · [Русский](IMS.ru.md)

> [!IMPORTANT]
> VoLTE has been tested on the X676B on MTS. This repository does not include
> a bootable Linux image. This guide assumes Linux already boots on the phone,
> the modem works through `md1d` and audio is configured. See [prerequisites](../README.md).

## Registration

The `x676b-imsd.service` unit runs `x676b-modem imsd`. The daemon accesses
the SIM through `md1d` and uses data context CID 2 for the `ims` APN.
Reserve this context for IMS. Mobile internet uses a separate `lte` namespace.

Check `ims.state` in the output of `x676b-modem status`.

| State | Daemon activity |
| --- | --- |
| `PDN_WAIT` | Connects to IMS, obtains a global IPv6 address via SLAAC and discovers the carrier proxy (P-CSCF) |
| `REGISTERING` | Sends SIP REGISTER, performs AKA through the SIM and configures IPsec |
| `REGISTERED` | Accepts calls and waits for the scheduled refresh |
| `RE_REGISTERING` | Refreshes registration using existing IPsec rules when available |
| `BACKOFF` | Waits before retrying. The delay increases from 2 to 60 seconds |

An initial SIP 401 requests authentication. A 200 OK confirms registration.
After registration, `ims.expires` reports the negotiated lifetime in seconds.
It stays constant as time passes. By default the daemon schedules a refresh
halfway through that lifetime, capped at 24 hours. Each successful registration
increments `ims.registrations`.

The daemon checks IPv6, P-CSCF and XFRM rules on modem events and every
30 seconds. A change triggers reconnection to IMS. Scheduled refreshes
leave the mobile internet service running. During a normal shutdown with
working IPsec, the daemon sends REGISTER with a zero lifetime.

## Signaling and audio

The daemon uses UDP ports 5061 and 5062 and listens on TCP port 5062 in
the `ims` namespace. An incoming INVITE with a supported SDP offer receives
100 Trying and 180 Ringing. When you answer, the daemon sends 200 OK
and waits for ACK. Ending an established dialog with BYE releases the audio devices.

| Parameter | Value |
| --- | --- |
| RTP | IPv6, AMR-WB at 16 kHz, mode 8 (23.85 kbps), 20 ms frames |
| Incoming SDP | Octet-aligned or bandwidth-efficient, RTCP mux when negotiated |
| PCM | S16_LE, 16 kHz, mono |
| ALSA | Playback `hw:0,0`, capture `hw:0,9` |
| UCM2 | Card `mt6789mt6366`, verb `VoiceCall`, device `Earpiece` |
| Encoder | `/usr/local/lib/libvo-amrwbenc.so.0` |
| Decoder | `libopencore-amrwb.so.0` on the dynamic loader search path |

The service handles one call at a time. Call hold, PRACK, SDP preconditions
and media migration after a local address change are unsupported.
CS calls use a separate two-channel 8 kHz path.

## Troubleshooting

```sh
x676b-modem status
x676b-modem ims status
x676b-modem ims logs
```

| Symptom | What to check |
| --- | --- |
| `md1` never reaches `READY` | Check that `md1d` is running and can access the SIM |
| Persistent `PDN_WAIT` | Verify VoLTE provisioning, CID 2 assignment and IPv6 availability |
| Repeated `BACKOFF` | Inspect `ims.error` and the last REGISTER response code. Verify kernel XFRM ESP support |
| The call stays in `RINGING` | Run `x676b-modem call answer`. If the state remains `ANSWERING`, check for ACK |
| `ACTIVE` with no audio | Check codec libraries, the UCM2 profile and availability of both PCM devices. Hang up before changing settings |

For public reports, share the sequence of states and SIP response codes.
Full SIP messages, SMS content, packet captures and XFRM output may expose
personal information or session keys.
