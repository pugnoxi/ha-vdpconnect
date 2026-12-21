# Contributing

Thanks for helping improve VDPConnect! This is a community interoperability
project for door intercoms of the DT / 2EASY family.

## Ways to help

- **Report your hardware.** Open an issue with your monitor model, firmware
  (`uname -a`), and whether the default door frames worked. This builds a
  compatibility list.
- **Share captured frames.** If your door station uses different `engage` /
  `unlock` frames, post the hex (see [`monitor-tools/`](monitor-tools/)). Never
  post captures, `probe.ini` or anything with your SIP credentials.
- **Code.** Keep it local-first and dependency-light. Run `ruff check` before a PR.

## Development

- The integration lives in `custom_components/vdpconnect/`.
- The SIP/SWITCH protocol library is vendored in `vdpconnect/vdpsip/` and has
  standalone tests: `python3 tests/run_fake_tests.py`.
- Please don't commit firmware images, packet captures, or credentials — they are
  already covered by `.gitignore`.

## Scope & ethics

Only ever target hardware you own. This project does not bypass or circumvent any
manufacturer protection; the door opener was found by observing the monitor's own
serial traffic to its bus controller.
