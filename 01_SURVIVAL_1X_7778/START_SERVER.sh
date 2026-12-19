#!/bin/sh
# [GLOBAL] REVOKED SURVIVAL 1X / port 7778 / LoginMsg 369744028
set -eu
HERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec python3 "$HERE/../network_manager.py" serve survival_1x
