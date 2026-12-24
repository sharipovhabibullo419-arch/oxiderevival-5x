"""REVOKED five-island profiles. Every instance has its own state directory.

Only access entitlements (TG V3 subscriptions) are shared across instances.
"""
from __future__ import annotations
import os

PROFILES = {
    'survival_1x': {'id':'survival_1x', 'name':'[GLOBAL] REVOKED SURVIVAL 1X', 'port':7778, 'rate':1, 'anticheat':True, 'client_version':369744028, 'ac_mode':'full', 'fun':False, 'pvp':False},
    'survival_3x': {'id':'survival_3x', 'name':'[GLOBAL] REVOKED SURVIVAL 3X [HVH]', 'port':7777, 'rate':3, 'anticheat':True, 'client_version':1337, 'ac_mode':'movement', 'fun':False, 'pvp':False},
    'fun_clean': {'id':'fun_clean', 'name':'[GLOBAL] REVOKED FUN [AC]', 'port':7779, 'rate':1, 'anticheat':True, 'client_version':369744028, 'ac_mode':'full', 'fun':True, 'pvp':False},
    'fun_hvh': {'id':'fun_hvh', 'name':'[GLOBAL] REVOKED FUN HVH', 'port':7771, 'rate':1, 'anticheat':True, 'client_version':1337, 'ac_mode':'movement', 'fun':True, 'pvp':False},
    'pvp': {'id':'pvp', 'name':'[GLOBAL] REVOKED PVP', 'port':7717, 'rate':1, 'anticheat':True, 'client_version':369744028, 'ac_mode':'full', 'fun':False, 'pvp':True},
}


def current():
    return PROFILES.get(os.environ.get('REVOKED_MODE','survival_3x'), PROFILES['survival_3x'])


def grant_fun_progress(player):
    if not (current()['fun'] or current()['pvp']):
        return False
    # Real recipe names are from gameplay_manifest.json, not guessed unlock IDs.
    player.blueprints.update(player.server.gameplay.get('research', {}))
    player.blueprints.update(name for name, item in getattr(player.server, 'items', {}).items()
                             if isinstance(item, dict) and item.get('blueprint'))
    if current()['fun']:
        player.coins = 999999
    return True


def pvp_starter(player, Item):
    """Fresh kit on each PvP death/spawn; never rely on an admin command."""
    srv = player.server
    def make(name, count=1):
        if name not in srv.items:
            raise KeyError('Missing actual game item %s' % name)
        dur = srv.default_durability(name)
        magazine = srv.mag_size(name)
        return Item(name, amount=count, durability=dur if dur else -1.0,
                    ammo=magazine if magazine else -1)
    # Inventory slots 0..23, hotbar 24..29, armor 30..33.
    items = {
        24: make('hunting.rifle'), 25: make('assault.rifle'),
        26: make('medkit', 10),
        30: make('metal.helmet'), 31: make('metal.chestplate'),
        32: make('metal.leggings'), 33: make('metal.boots'),
    }
    ammo = 500
    stack = max(1, int(srv.items['556.bullet'].get('stack', 100)))
    for slot in range(24):
        if ammo <= 0:
            break
        quantity = min(ammo, stack)
        items[slot] = make('556.bullet', quantity)
        ammo -= quantity
    if ammo:
        raise RuntimeError('PvP loadout cannot fit 500 cartridges in inventory')
    player.slots = items
    player.selected = 0
