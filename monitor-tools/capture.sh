#!/bin/sh
# Serielle Leitung ueber einen PTY-Tap mitschneiden. Log liegt im dauerhaften
# Speicher, ueberlebt also auch einen Neustart. Als root auf dem Monitor starten.
BASE=/mnt/nand1-2/temp
DEV=/dev/ttySAK2
REALD=/dev/ttySAK2.real
TAP=$BASE/uarttap
LOG=$BASE/uart.log
TAPOUT=$BASE/tap.out
chmod +x "$TAP" 2>/dev/null
if [ ! -e "$TAP" ]; then echo "FEHLER: $TAP fehlt (erst hochladen)."; exit 1; fi

echo "[1/5] DX482 stoppen"
kill $(pidof DX482) 2>/dev/null
sleep 2
echo "[2/5] echte serielle Leitung umbenennen"
if [ -e "$REALD" ]; then echo "      ($REALD existiert schon)"; else mv "$DEV" "$REALD"; fi
echo "[3/5] Tap starten"
"$TAP" "$REALD" "$LOG" >"$TAPOUT" 2>&1 &
sleep 2
SLAVE=$(sed -n 's/^SLAVE=//p' "$TAPOUT")
if [ -z "$SLAVE" ]; then echo "FEHLER: kein SLAVE. Tap-Ausgabe:"; cat "$TAPOUT"; exit 1; fi
echo "      Slave = $SLAVE"
echo "[4/5] $DEV auf den Tap zeigen lassen"
rm -f "$DEV"; ln -s "$SLAVE" "$DEV"
echo "[5/5] DX482 wieder starten"
cd /
memsize=128M HOME=/ USER=root PATH=/sbin:/usr/sbin:/bin:/usr/bin /mnt/nand1-1/App/DX482 &
sleep 1
echo
echo "=== MITSCHNITT LAEUFT (Log: $LOG) ==="
echo ">>> 30 Sekunden warten, bis Monitor/App wieder laufen."
echo ">>> Dann EINMAL den Tueroeffner druecken (am Monitor-Bildschirm oder in der App), Schnapper abwarten."
echo ">>> Danach:   cat $LOG     (und mir schicken). Erst danach restore.sh."
