#!/bin/sh
# Normalzustand wiederherstellen (HUP-sicher), Log bleibt erhalten.
BASE=/mnt/nand1-2/temp
DEV=/dev/ttySAK2
REALD=/dev/ttySAK2.real
kill $(pidof DX482)   2>/dev/null
kill $(pidof uarttap) 2>/dev/null
sleep 2
rm -f "$DEV"
[ -e "$REALD" ] && mv "$REALD" "$DEV"
cd /
if command -v setsid >/dev/null 2>&1; then
  setsid env memsize=128M HOME=/ USER=root PATH=/sbin:/usr/sbin:/bin:/usr/bin /mnt/nand1-1/App/DX482 </dev/null >/dev/null 2>&1 &
else
  nohup  env memsize=128M HOME=/ USER=root PATH=/sbin:/usr/sbin:/bin:/usr/bin /mnt/nand1-1/App/DX482 </dev/null >/dev/null 2>&1 &
fi
sleep 1
echo "Normalzustand wiederhergestellt. Log bleibt: $BASE/uart.log"
