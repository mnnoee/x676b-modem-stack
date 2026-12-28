# x676b-modem

[Installation](README.md) · [Русский](CLI.ru.md) · [IMS](volte/IMS.md)

Run commands as root on the phone. Add `--help` to any command group for usage details.

```sh
x676b-modem --help
x676b-modem call --help
x676b-modem status
```

The `status` command returns JSON. This abbreviated example shows a ready modem, registered IMS and an idle line.

```json
{
  "md1": "READY",
  "ims": {"state": "REGISTERED"},
  "call": {"call_state": "IDLE", "bearer": "none"}
}
```

## Calls

Calls use VoLTE by default. Enter an international number with a leading `+` and 7–15 digits. The `dial` command starts a call immediately. Calls, SMS and USSD may incur charges.

```sh
read -r NUMBER
x676b-modem call dial "$NUMBER"
```

After dialing, run `x676b-modem call status`. Look for `DIALING` while placing the call and `ACTIVE` once connected. Successful command delivery to the daemon does not guarantee that the other party answered.

| Action | Command |
| --- | --- |
| Answer an incoming call | `x676b-modem call answer` |
| Decline a call (603) | `x676b-modem call reject` |
| Return busy (486) | `x676b-modem call busy` |
| Cancel dialing or end a call | `x676b-modem call hangup` |

Answering or declining requires `call_state=RINGING` and `bearer=ims`. After you answer, the phone waits for network acknowledgement in `ANSWERING`. Hangup remains available if registration drops.

### Circuit-switched calls

Select CS explicitly with `--cs`. The CLI never redials over CS automatically. Choose one command below. For an outgoing call, set `NUMBER` as above.

| Action | Command |
| --- | --- |
| Place a 20-second call | `x676b-modem call dial "$NUMBER" --cs --seconds 20` |
| Wait up to 60 seconds and automatically answer | `x676b-modem call answer --cs --seconds 60` |

These are the defaults. For incoming calls, `--seconds` only limits the wait for a call.

## SMS

```sh
x676b-modem sms list --summary
x676b-modem sms list
x676b-modem sms list --limit 5
x676b-modem sms list --all
```

The summary counts events, messages, incomplete messages and decoding errors. By default the command shows the last 20 messages. Use `--all` for all incoming SMS in the current on-device `md1d` event journal. The reader does not query SIM storage or rotated files.

Multipart messages are reassembled. A `[part N/M]` marker indicates missing parts. If `errors` is nonzero, the command returns a failure code and still shows decoded messages unless you requested `--summary`.

To send a message, enter the destination number and then one line of text.

```sh
read -r NUMBER
read -r TEXT
x676b-modem sms send "$NUMBER" "$TEXT"
```

ASCII uses text mode. Other messages use PDU mode with a 140-byte limit on the UTF-16BE payload. Long outgoing messages are not split automatically.

## USSD

Check the code with your carrier. Enter the complete code including the final `#`.

```sh
read -r CODE
x676b-modem ussd "$CODE"
```

Add `--summary` when submitting the request to hide the reply text. Running the command again sends another request. After a timeout, check incoming SMS before retrying. Only single requests are supported. Interactive menus are unavailable.

## LTE

```sh
x676b-modem data status
x676b-modem data ping example.org
x676b-modem data https example.org
```

Checks use the connection in the `lte` namespace. Supply a hostname or IP address without a scheme or path. The default is `ya.ru`. The ping check sends five packets. Some servers block ICMP, so test HTTPS separately. Look for an HTTP 2xx response and `TLS=0` on success.

## IMS service

Run `x676b-modem ims status` to inspect the service. Use `x676b-modem ims logs` to read the last 60 service entries from the current boot on the phone.

Use `x676b-modem ims start`, `x676b-modem ims stop` or `x676b-modem ims restart` to manage the service. End any VoLTE call before stopping or restarting it. Incoming VoLTE calls are unavailable while the service is stopped.
