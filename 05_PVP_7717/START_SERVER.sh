#!/bin/sh
# [GLOBAL] REVOKED PVP / port 7717 / LoginMsg 369744028
set -eu
HERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec python3 "$HERE/../network_manager.py" serve pvp
