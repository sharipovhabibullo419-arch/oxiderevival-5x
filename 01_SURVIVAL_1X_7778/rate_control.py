"""One authoritative persisted multiplier, with backwards-compatible calls."""
from __future__ import annotations
import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path

PATH = Path(__file__).resolve().parent / 'server_rates.json'
_LOCK = threading.RLock()
DEFAULT_RATE = 3.0 if os.environ.get('REVOKED_MODE') == 'survival_3x' else 1.0

def _valid(raw):
    value = float(raw)
    if not math.isfinite(value) or not 0.25 <= value <= 20:
        raise ValueError('Рейт должен быть от x0.25 до x20')
    return value

def get_rates():
    with _LOCK:
        try:
            obj = json.loads(PATH.read_text('utf-8'))
            value = _valid(obj.get('gather', DEFAULT_RATE))
        except (OSError, ValueError, TypeError, AttributeError):
            value = DEFAULT_RATE
    return {'gather':value, 'craft':value}

def set_rates(gather, craft=None):
    rate = _valid(gather)
    if craft is not None and _valid(craft) != rate:
        raise ValueError('Все рейты теперь единые: укажи одинаковый множитель')
    with _LOCK:
        fd, temp = tempfile.mkstemp(prefix='.rates-',dir=str(PATH.parent))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                os.fchmod(f.fileno(),0o600)
                json.dump({'gather':rate},f,indent=2)
                f.flush();os.fsync(f.fileno())
            os.replace(temp, PATH)
        finally:
            if os.path.exists(temp): os.unlink(temp)
    apply_rates({'gather':rate})
    return get_rates()

GATHER = get_rates()['gather']
_LAST_POLL = 0.0

def current_rate():
    # Cross-process updates: both X3 and HVH read the same file, at most once/s.
    global _LAST_POLL
    now = time.monotonic()
    if now - _LAST_POLL >= 1.0:
        _LAST_POLL = now
        latest = get_rates()['gather']
        if latest != GATHER:
            apply_rates({'gather':latest})
    return GATHER

def apply_rates(vals=None):
    import sys
    global GATHER
    vals = get_rates() if vals is None else vals
    GATHER = _valid(vals['gather'])
    for name in ('config','server','srv_1','srv_2','srv_3','sess_1','sess_2','sess_3','world','crafting'):
        mod = sys.modules.get(name)
        if mod is not None:
            mod.RATE_GATHER = mod.RATE_X = mod.RATE_ANIMAL_LOOT = GATHER
            mod.CRAFT_TIME_MULT = 1.0
            mod.CRAFT_SPEED = 0
    return {'gather':GATHER,'craft':GATHER}
