"""Bounded, categorized, readable server logging."""
import logging
import re
from pathlib import Path
from logging.handlers import TimedRotatingFileHandler

CATEGORIES = {
    'combat': ('HIT ', 'PLAYER HIT', 'DAMAGE ', 'KILL ', 'DEATH ', 'ROCKET ', 'EXPLOSION ', 'ANIMAL HIT', 'ANIMAL attack', 'GUNTRAP FIRE'),
    'players': ('LOGIN ', 'LOGOUT ', 'DISCONNECT ', 'NAME ', 'PRESPAWN ', 'RESPAWN ', 'PUNISH ', 'BAN ', 'UNBAN '),
    'buildings': ('CONSTRUCTION ', 'PIECE ', 'COLLAPSE ', 'DOOR ', 'LOCK ', 'UPGRADE ', 'REMOVE ', 'CUPBOARD ', 'BACKPACK ', 'BAG ', 'BAGS '),
    'economy': ('CRAFT ', 'HARVEST ', 'RESOURCE HIT', 'QUARRY ', 'FURNACE ', 'RECYCLER ', 'DROP WORLD', 'LOOT '),
    'world': ('WORLD ', 'ANIMAL ', 'ANIMALS ', 'NIGHT ', 'SNOW '),
    'network': ('SLOW PACKET', 'PACKET ', 'PING ', 'CLIENT ', 'CLIENT>', 'PLAYFAB ', 'PLAYFAB:'),
}

class DailyReplaceHandler(TimedRotatingFileHandler):
    """At local midnight discard previous day's log, then write a fresh file."""
    def doRollover(self):
        if self.stream:
            self.stream.close()
            self.stream = None
        if self.baseFilename:
            Path(self.baseFilename).write_text('', encoding='utf-8')
        current = int(__import__('time').time())
        self.rolloverAt = self.computeRollover(current)
        while self.rolloverAt <= current:
            self.rolloverAt += self.interval
        if not self.delay:
            self.stream = self._open()

class HumanFormatter(logging.Formatter):
    def format(self, record):
        original = record.getMessage()
        msg = original
        hit = re.search(r'(?:PLAYER HIT|PVP HIT|HIT PLAYER|DAMAGE).*?(?:attacker|player|from|shooter|source|player_id)=(\S+).*?(?:target|victim|to)=(\S+).*?(?:weapon|tool|item)=(\S+).*?(?:damage|dmg)=(\S+)', original, re.I)
        if hit:
            a, b, weapon, dmg = hit.groups()
            msg = 'Игрок {} нанёс {} урона игроку {} из оружия {}'.format(a, dmg, b, weapon)
        elif original.startswith('LOGIN '):
            msg = 'Подключение игрока: ' + original[6:]
        elif original.startswith('HARVEST '):
            msg = 'Добыча ресурсов: ' + original[8:]
        elif original.startswith('CRAFT '):
            msg = 'Крафт: ' + original[6:]
        elif original.startswith('WORLD saved'):
            msg = 'Мир сохранён: ' + original[12:]
        elif original.startswith('SLOW PACKET'):
            msg = 'Медленная обработка пакета: ' + original[11:]
        output = logging.Formatter('%(asctime)s | %(levelname)s | %(message)s', '%d.%m.%Y %H:%M:%S')
        clone = logging.makeLogRecord({**record.__dict__, 'msg': msg, 'args': ()})
        return output.format(clone)

class CategoryFilter(logging.Filter):
    def __init__(self, category):
        super().__init__()
        self.category = category
    def filter(self, record):
        message = record.getMessage().upper()
        for category, prefixes in CATEGORIES.items():
            if any(message.startswith(p.upper()) for p in prefixes):
                return category == self.category
        return self.category == 'system'

def configure_logging(folder, console=True, max_megabytes=None, backups=None):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(logging.INFO)
    formatter = HumanFormatter()
    for category in (*CATEGORIES, 'system'):
        handler = DailyReplaceHandler(folder / (category + '.log'), when='midnight', interval=1, backupCount=0, encoding='utf-8', utc=False)
        handler.namer = lambda name: name  # ежедневные архивы сохраняются, очистка ниже
        handler.setFormatter(formatter)
        handler.addFilter(CategoryFilter(category))
        root.addHandler(handler)
    if console:
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        stream.setLevel(logging.WARNING)
        root.addHandler(stream)
