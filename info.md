<p align="center">
  <img src="https://raw.githubusercontent.com/pugnoxi/ha-vdpconnect/main/images/logo.png" alt="VDPConnect" width="520">
</p>

# VDPConnect Door Intercom

Fully local Home Assistant integration for **DT / 2EASY** video door intercoms
that use the **VDPConnect** app (sold under brands such as Mathfel). No cloud.

- 🔓 **Open the door** — `button.open_door` / `lock.door` (one tap, great for a widget)
- 🔔 **Doorbell** — `binary_sensor.doorbell` + `vdpconnect_doorbell` event
- 📷 **Camera** — live view while someone is at the door, last picture otherwise
- 📞 **SIP calls** — answer / reject / hang up services, call-state sensor (no sound)
- 🩺 **Diagnostics** — SIP registration, last ring, firmware/hardware

The door opener needs only the monitor's IP and its Telnet login — SIP and camera
are optional. See the [README](https://github.com/pugnoxi/ha-vdpconnect) for setup
and for capturing your own door frames.

> Independent, unofficial interoperability project for hardware **you own**.
