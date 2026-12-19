from dataclasses import dataclass


@dataclass
class Item:
    name: str
    amount: int = 1
    durability: float = -1.0
    ammo: int = -1
    skin: int = -1


AMMO_NAME_MARKERS = ('ammo', 'arrow', 'bullet', 'cartridge', 'shell')


def is_ammo_name(name):
    low = (name or '').lower()
    return any(m in low for m in AMMO_NAME_MARKERS)