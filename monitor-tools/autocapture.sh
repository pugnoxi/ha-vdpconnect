#!/bin/sh
# Selbstabkoppelnder, telnet-abbruchsicherer UART-Mitschnitt mit Auto-Reset.
# Nutzung:  sh autocapture.sh [fenster_sekunden]
BASE=/mnt/nand1-2/temp
DEV=/dev/ttySAK2
REALD=/dev/ttySAK2.real
TAP=$BASE/uarttap
LOG=$BASE/uart.log
TAPOUT=$BASE/tap.out
AUTOOUT=$BASE/auto.out

# --- sich selbst von der Telnet-Sitzung abkoppeln ---------------------------
if [ "$1" != "__inner" ]; then
  WIN=${1:-240}
  if command -v setsid >/dev/null 2>&1; then
    setsid sh "$0" __inner "$WIN" >"$AUTOOUT" 2>&1 </dev/null &
  else
    nohup  sh "$0" __inner "$WIN" >"$AUTOOUT" 2>&1 </dev/null &
  fi
  sleep 1
  echo "AUTOCAPTURE gestartet (abgekoppelt). Fenster ${WIN}s. Log: $LOG"
  echo ">>> ~30s warten, Tuer-Kamera oeffnen, dann Oeffner 3x druecken (je ~5s Pause)."
  exit 0
fi
shift
WIN=${1:-240}

hup_safe() {
  if   command -v setsid >/dev/null 2>&1; then setsid "$@" </dev/null >>"$BASE/child.out" 2>&1 &
  elif command -v nohup  >/dev/null 2>&1; then nohup  "$@" </dev/null >>"$BASE/child.out" 2>&1 &
  else "$@" </dev/null >>"$BASE/child.out" 2>&1 & fi
}
start_dx() {
  cd /
  hup_safe env memsize=128M HOME=/ USER=root PATH=/sbin:/usr/sbin:/bin:/usr/bin /mnt/nand1-1/App/DX482
}
up() { cut -d' ' -f1 /proc/uptime; }

chmod +x "$TAP" 2>/dev/null
[ -e "$TAP" ] || { echo "$(up) FEHLER: $TAP fehlt"; exit 1; }

echo "$(up) start, window=${WIN}s"
kill $(pidof uarttap) 2>/dev/null
kill $(pidof DX482)   2>/dev/null
sleep 2
[ -e "$REALD" ] || mv "$DEV" "$REALD"

# Tap abgekoppelt starten; stdout -> TAPOUT (enthaelt SLAVE=...)
if   command -v setsid >/dev/null 2>&1; then setsid "$TAP" "$REALD" "$LOG" </dev/null >"$TAPOUT" 2>&1 &
elif command -v nohup  >/dev/null 2>&1; then nohup  "$TAP" "$REALD" "$LOG" </dev/null >"$TAPOUT" 2>&1 &
else "$TAP" "$REALD" "$LOG" </dev/null >"$TAPOUT" 2>&1 & fi
sleep 2
SLAVE=$(sed -n 's/^SLAVE=//p' "$TAPOUT" | tail -1)
if [ -z "$SLAVE" ]; then
  echo "$(up) FEHLER: kein SLAVE"; cat "$TAPOUT" 2>/dev/null
  rm -f "$DEV"; [ -e "$REALD" ] && mv "$REALD" "$DEV"; start_dx; exit 1
fi
echo "$(up) SLAVE=$SLAVE"
rm -f "$DEV"; ln -s "$SLAVE" "$DEV"
start_dx
echo "$(up) tap aktiv, DX482 neu gestartet; Fenster laeuft ${WIN}s"

sleep "$WIN"

echo "$(up) AUTO-RESET"
kill $(pidof DX482)   2>/dev/null
kill $(pidof uarttap) 2>/dev/null
sleep 2
rm -f "$DEV"
[ -e "$REALD" ] && mv "$REALD" "$DEV"
start_dx
echo "$(up) fertig, Normalzustand wiederhergestellt"
