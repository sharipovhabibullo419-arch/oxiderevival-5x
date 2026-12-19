"""Free, once-per-linked-account case. Only server-recognized donor entitlements.
No paid random draws: currency purchases remain deterministic.
"""
import secrets
from config import DONOR_CRAFT_KEYS

NAMES = {
    'quarry':'Карьер', 'copter':'Коптер', 'buggy':'Багги', 'turret':'Турель',
    'snow.machine':'Снежная машина', 'snowman':'Снеговик', 'scarecrow':'Пугало',
    'christmas':'Рождественский декор', 'fireworks':'Фейерверк',
    'hq.metal':'Премиальная постройка', 'pumpkin.head':'Шапка тыквы',
    'santa.hat':'Шапка Санты', 'witch.hat':'Шапка ведьмы',
    'elf.hat':'Шапка эльфа', 'candy.cane':'Рождественский посох',
    'halloween.candy':'Хэллоуинские сладости',
}

def reward_pool():
    from bot_wallet_settings import get_settings
    selected = get_settings().get('free_case_keys') or DONOR_CRAFT_KEYS
    valid = set(DONOR_CRAFT_KEYS)
    return [{'key':key,'title':NAMES.get(key,key)} for key in dict.fromkeys(selected) if key in valid]

def draw(excluded=()):
    pool=reward_pool()
    # Prefer a new entitlement when player already owns part of the catalog.
    eligible=[entry for entry in pool if entry['key'] not in excluded]
    return secrets.choice(eligible or pool)
