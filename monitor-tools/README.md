# monitor-tools — capture & build helpers

These run **on the intercom monitor** (a small busybox/Linux board) and help you
record the exact serial frame your door station expects, in case it differs from
the defaults shipped in the integration.

## Files

- `uarttap.c` + `shims.c` — a transparent tap for the monitor's serial line. It
  inserts a PTY between the monitor app and the real `/dev/ttySAK2`, logging every
  TX/RX frame with timestamps so you can see what the app sends when you press
  unlock. `shims.c` supplies single‑threaded `__sync_*` builtins the ARMv5 target
  lacks.
- `uarttap.arm` — the same, pre‑compiled for the Anyka ARMv5 SoC (rename to
  `uarttap` on the device).
- `autocapture.sh` — self‑detaching, self‑healing capture: stops the app, inserts
  the tap, restarts the app, records for a window, then restores everything. It
  survives a dropped Telnet session (no more frozen monitor).
- `restore.sh` — bring the monitor back to normal.
- `capture.sh` — manual (non‑auto‑reset) variant.

## Cross-compiling uarttap

Using zig as the cross‑compiler (no toolchain to install):

```sh
python3 -m ziglang cc -target arm-linux-musleabi -mcpu=arm926ej_s -static \
    -O2 uarttap.c shims.c -o uarttap
```

Any `arm-linux-gnueabi`/`musleabi` gcc with `-static` works too.

## Capturing the unlock frame

1. Upload `uarttap` and `autocapture.sh` to a writable, persistent folder on the
   monitor (e.g. via the busybox FTP server).
2. `sh autocapture.sh 300` — starts a 5‑minute capture, detached.
3. Open the door view in the app and press **unlock three times** with pauses.
4. Download the log; the frame that appears three times at your press interval is
   the unlock command. Put its hex into the integration's **Options**.

See [`../tools/telnet_monitor.py`](../tools/telnet_monitor.py) `--open` for a ready
opener and `--cmd` for scripted one‑shot commands.

> Only ever run this against hardware you own.
