#!/bin/sh
# Renode without a GUI for RenodeMonitor (mlps.renode.exe).
# RenodeMonitor calls "<exe> --plain -P <port>"; there is no display in the
# container, so as in the Eclipse prototype (containers/renode, container-flags)
# --disable-xwt is added. Renode and the monitor run in the same container, no
# socat bridge is needed.
exec renode --disable-xwt "$@"
