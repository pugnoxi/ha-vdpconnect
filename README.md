<p align="center">
  <img src="images/logo.png" alt="VDPConnect — door intercom for Home Assistant" width="560">
</p>

<p align="center">
  <a href="https://github.com/hacs/integration"><img src="https://img.shields.io/badge/HACS-Custom-41BDF5.svg" alt="HACS Custom"></a>
  <img src="https://img.shields.io/badge/Home%20Assistant-2024.4%2B-41BDF5.svg" alt="HA 2024.4+">
  <img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT">
  <img src="https://img.shields.io/badge/local-no%20cloud-0ca678.svg" alt="Local, no cloud">
</p>

# VDPConnect Door Intercom for Home Assistant

A fully local Home Assistant integration for 2‑wire video door intercoms of the
**DT / 2EASY** family that ship with the **VDPConnect** iOS/Android app (sold
under various brands, e.g. Mathfel). It gives you the door opener, the doorbell,
the camera and SIP calls **without the cloud** — everything runs on your LAN.

> ⚠️ This is an independent, unofficial interoperability project for hardware you
> own. It talks to **your own** monitor with credentials **you** provide. It does
> not bypass, crack or circumvent any manufacturer protection.

## Features

| Capability | Entity / Service | Status |
|---|---|---|
| **Open the door** | `lock.door`, `button.open_door`, service `vdpconnect.open_door` | ✅ stable, fully local |
| **Doorbell ring** | `binary_sensor.doorbell`, event `vdpconnect_doorbell` | ✅ via SIP |
| **Camera** | `camera.door_camera`: live during a door call, otherwise the last picture | ✅ local SWITCH stream |
| **SIP calls** | `button.answer_call`, `button.hang_up`, services `answer` / `reject` / `hangup`, `sensor.call_state` | ✅ |
| **Audio** | listen and talk in the camera's live view after answering | 🧪 new, tested with a simulated door station |
| **Diagnostics** | `binary_sensor.sip_registered`, `sensor.last_doorbell`, firmware/hardware sensors | ✅ |

The **door opener needs only the monitor's IP and its Telnet login** — SIP and
camera are optional and configured separately.

## How the door opener works

The monitor is a small Linux board (busybox) that drives the 2‑wire bus through
a serial line (default `/dev/ttySAK2`) to an STM8 controller. Opening the door is
just two framed messages written to that serial line:

```
engage:  02 07 02 07 00 84 34 86 3e 85 03
unlock:  02 07 02 07 00 84 34 81 39 7b 03
```

Frame format: `STX | len | type | payload… | checksum | ETX`, checksum =
`(type + Σpayload) & 0xff`. The integration logs in over Telnet and emits the
bytes with `printf`, so **nothing is stored on the monitor**.

These exact bytes were captured on one device. Other door stations may use a
different station address or opcode — see **[Capturing your own frames](#capturing-your-own-frames)**
and override them in the integration options.

## Requirements

- Home Assistant 2024.4 or newer.
- The monitor reachable on your LAN with Telnet (busybox `telnetd`) enabled.
- `ffmpeg` on the host (bundled with HA OS / Container) for camera snapshots.
- For the doorbell/SIP: the account values from the VDPConnect app.

## Installation

### HACS (recommended)

1. HACS → ⋮ → *Custom repositories* → add this repo, category **Integration**.
2. Install **VDPConnect Door Intercom**, then restart Home Assistant.
3. *Settings → Devices & Services → Add Integration → VDPConnect*.

### Manual

Copy `custom_components/vdpconnect` into your HA `config/custom_components/`
directory and restart.

## Configuration

The setup dialog asks for:

- **Monitor IP** and **Telnet** port / user / password (door opener).
- Optional **SIP** (doorbell & calls): server, port, username, token/password.
- Optional **Camera**: the monitor's Home ID.

Everything can be changed later under the integration's **Options**, including the
raw door frames and the engage→unlock delay.

## Entities & services

- `button.open_door` — one tap to release the strike (great for an iOS widget).
- `lock.door` — same, modelled as a momentary lock.
- `binary_sensor.doorbell` — on for ~15 s when the bell rings; also fires the
  `vdpconnect_doorbell` event (`{entry_id, caller}`) for automations.
- `button.answer_call` / `button.hang_up` — available while the bell rings / while a
  call is active.
- `camera.door_camera` — state `streaming` with a live view while someone is at the
  door, otherwise the last picture.
- `sensor.call_state` — `idle` / `ringing` / `active` / `ended`.
- `sensor.last_doorbell`, `binary_sensor.sip_registered`, firmware/hardware
  diagnostics.
- Services `vdpconnect.open_door`, `.answer`, `.reject`, `.hangup`
  (`device_id` only needed with more than one intercom).

Example automation:

```yaml
automation:
  - alias: Announce the doorbell
    trigger:
      - platform: event
        event_type: vdpconnect_doorbell
    action:
      - service: notify.mobile_app_phone
        data:
          message: "Someone is at the door"
          data:
            image: "/api/camera_proxy/camera.door_camera"
```

## Live view, listening and talking

When the bell rings, open the camera: the live picture runs right away. Press
**Answer call** to switch on the sound of the door, **Hang up** to end the call. An
answered call is ended after 5 minutes at the latest.

- Sound uses WebRTC through the go2rtc that is built into Home Assistant. The HLS
  fallback shows the picture without sound.
- To talk, enable the two-way audio preview feature under *Settings → System → Labs*
  (recent Home Assistant versions). The camera's dialog then has a talk button. The
  browser only allows the microphone over HTTPS.
- The picture comes straight from the monitor on your LAN. The sound is part of the SIP
  call and takes the route your SIP account uses, usually the vendor's server.
- After you answer, the integration also asks the monitor for its sound directly on your
  LAN (experimental, not confirmed on a real monitor yet). It uses whichever path
  delivers sound first and sends your microphone back the same way.
- No sound? A few seconds after answering, the log says what arrived on both paths, SIP
  and LAN. Please include that line in a bug report.

## Capturing your own frames

If your door station uses different codes, use the tools in [`tools/`](tools/) and
[`monitor-tools/`](monitor-tools/):

1. `tools/telnet_monitor.py` — log in to the monitor; `--open` triggers the door.
2. `monitor-tools/autocapture.sh` + `uarttap` — tap the serial line and record the
   exact frame your monitor sends when *you* press unlock in the app.
3. Put the captured `engage` / `unlock` hex into the integration **Options**.

The capture apparatus is self‑detaching and self‑healing (survives a dropped
Telnet session). See [`monitor-tools/README.md`](monitor-tools/README.md).

## Security & scope

- Local only. No cloud, no third‑party servers.
- The integration contacts **your** device with **your** credentials.
- It does **not** decrypt or bypass the vendor's encrypted cloud channel; the door
  opener was found by observing the monitor's own serial traffic to its bus
  controller — classic interoperability on hardware you own.
- Keep `probe.ini`, captures and any `*.pcap` out of git (already in
  `.gitignore`).

## Credits & licence

Built by reverse‑engineering a DT/2EASY monitor for personal use, then generalised
for others. MIT licensed — see [LICENSE](LICENSE). Not affiliated with any
manufacturer. "VDPConnect", "DT" and "2EASY" are trademarks of their respective
owners.
