#!/bin/sh
# mlps-renode-bridge.sh - TCP-Bruecke fuer den Renode-Monitor im Container (D65).
#
# Problem: Bindet Renodes Telnet-Monitor im Container nur auf 127.0.0.1,
# laeuft podmans Port-Publish (zeigt auf die Container-IP) ins Leere - die
# Verbindung wird von gvproxy angenommen, dahinter antwortet nichts.
# Loesung: socat lauscht garantiert auf 0.0.0.0:<PORT> und reicht nach
# 127.0.0.1:3900 durch; Renode haengt mit seinem Monitor auf 3900.
# retry=120,interval=1 haelt die erste Client-Verbindung, bis Renode nach dem
# Boot wirklich lauscht (kein EOF-Fruehstart).
#
# Aufruf (via --entrypoint):  mlps-renode-bridge.sh <PORT> [renode-flags...]
PORT="$1"
shift
socat "TCP-LISTEN:${PORT},fork,reuseaddr" "TCP:127.0.0.1:3900,retry=120,interval=1" &
exec renode "$@" -P 3900
