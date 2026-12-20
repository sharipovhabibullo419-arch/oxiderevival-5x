# Telegram settings: bundled for direct file replacement. Keep this file private.
import os as _telegram_os
_telegram_os.environ.setdefault('TG_BOT_TOKEN', '')  # keep the bot token in a private environment file
_telegram_os.environ.setdefault('TG_OWNER_ID', '8037256132')
_telegram_os.environ.setdefault('TG_SHOP_ENABLED', '1')

# --- Фильтр логов: убирает мусор при старте сервера (префабы, манифесты, мир и т.п.) ----------------
# Стоит ПЕРВЫМ в файле, до `from boot import *`, чтобы успеть до загрузки префабов. Действует на все логгеры процесса.
import logging as _logging
import re as _re
import time as _time

LOG_QUIET_STARTUP = 90.0      # с: после запуска INFO/DEBUG скрыты (WARNING и ошибки видны всегда). 0/None - выключено.
                              # Окно закрывается раньше, как только кто-то заходит на сервер (LOGIN / SPAWN netId)
LOG_KEEP = ('listening', 'started', 'serving', 'запущен', 'слушаю', 'порт', 'port ', 'server ready', 'LOGIN netId', 'SPAWN netId', 'PLAYFAB')   # эти строки видны и в тихом окне
LOG_HIDE = ()                 # regex-строки, которые скрываются ВСЕГДА, например ('^COMPONENTS ', 'prefab.*loaded', '^DEPLOYABLE lookup')

_LOG_T0 = _time.monotonic()
_LOG_STATE = {'quiet': bool(LOG_QUIET_STARTUP)}
_LOG_HIDE_RE = [_re.compile(p) for p in LOG_HIDE]

# Keep ERROR messages and important warnings. Routine events are sampled
# to avoid millions of QueueHandler records when 30+ clients are online.
_ROUTINE_LOG_PREFIXES = (
    'HARVEST ', 'CRAFT delivered ', 'BUILDER ', 'CONSUME unknown ',
    'HUD netId=', 'LOCK delta ', 'VITALS send ', 'SKIN check ',
    'PLAYFAB: игроков ', 'INTERACT unhandled ', 'RELOAD netId=',
)
_ROUTINE_LOG_LAST = {}

def _routine_logging_dropped(msg, now):
    for prefix in _ROUTINE_LOG_PREFIXES:
        if msg.startswith(prefix):
            last = _ROUTINE_LOG_LAST.get(prefix, -1e10)
            if now - last < 1.5:
                return True
            _ROUTINE_LOG_LAST[prefix] = now
            return False
    return False


def _log_hidden(record):
    try:
        msg = record.getMessage()
    except Exception:
        return False
    if record.levelno <= _logging.INFO and _routine_logging_dropped(msg, _time.monotonic()):
        return True
    # Rate-limit ONLY noisy diagnostic warnings per affected player; the
    # anticheat's decisions, counters and rollback logic are left unchanged.
    if record.levelno == _logging.WARNING:
        prefixes = ('ANTICHEAT speedhack ', 'ANTICHEAT teleport ',
                    'ANTICHEAT WALL CROSS ', 'MOVE ROLLBACK ',
                    'COMBAT REJECT ', 'SLOW PACKET ')
        prefix = next((v for v in prefixes if msg.startswith(v)), None)
        if prefix is not None:
            key_match = _re.search(r'netId=(\d+)', msg)
            key = (prefix, key_match.group(1) if key_match else '*')
            now = _time.monotonic()
            cache = globals().setdefault('_WARNING_LOG_LAST', {})
            if now - cache.get(key, -1e10) < 2.0:
                return True
            cache[key] = now
            if len(cache) > 2048:
                cache.clear()
    if not globals().get('LOG_NOISY_NET_EVENTS', False) and record.levelno <= _logging.INFO:
        if msg.startswith(('VITALS send ', 'LOCK delta ', 'LOGIN hold ', 'HUD netId=')):
            return True
    if _LOG_STATE['quiet']:
        if _time.monotonic() - _LOG_T0 > (LOG_QUIET_STARTUP or 0):
            _LOG_STATE['quiet'] = False
        elif any(k in msg for k in ('LOGIN netId', 'SPAWN netId')):
            _LOG_STATE['quiet'] = False
        elif record.levelno < _logging.WARNING and not any(k in msg for k in LOG_KEEP):
            return True
    return any(r.search(msg) for r in _LOG_HIDE_RE)


# --- Асинхронное логирование ---------------------------------------------------------------------------
# Запись в файл/консоль из главного потока блокирует event loop (при большом онлайне это основной источник
# «пинга»). Хендлеры root-логгера переносятся в отдельный поток через QueueHandler/QueueListener.
LOG_ASYNC = True
_ASYNC_STATE = {'done': False, 'listener': None}


def _ensure_async_logging():
    if _ASYNC_STATE['done'] or not LOG_ASYNC:
        return
    try:
        import queue as _queue
        import logging.handlers as _lh
        root = _logging.getLogger()
        handlers = list(root.handlers)
        if not handlers:
            return                                  # логирование ещё не настроено - попробуем при следующей записи
        _ASYNC_STATE['done'] = True
        if any(isinstance(h, _lh.QueueHandler) for h in handlers):
            return
        q = _queue.SimpleQueue()
        listener = _lh.QueueListener(q, *handlers, respect_handler_level=True)
        root.handlers[:] = [_lh.QueueHandler(q)]
        listener.start()
        _ASYNC_STATE['listener'] = listener
        import atexit as _atexit
        _atexit.register(listener.stop)             # дописать очередь при выходе
    except Exception:
        _ASYNC_STATE['done'] = True                 # при любой проблеме остаёмся на синхронном логировании


if not getattr(_logging.Logger, '_quiet_patched', False):
    _orig_handle = _logging.Logger.handle

    def _quiet_handle(self, record):
        if _log_hidden(record):
            return
        if not _ASYNC_STATE['done']:
            _ensure_async_logging()
        _orig_handle(self, record)

    _logging.Logger.handle = _quiet_handle
    _logging.Logger._quiet_patched = True

from boot import *
from boot import _optional_module


# Чат: имя отправителя добавляется перед текстом ("Ник: сообщение").
CHAT_PREFIX = True
CHAT_PLAIN_TEXT = False   # True: oddiy matn, <color> teglarisiz
# --- Админы: приписка в players.json (поле tag/prefix/role... со словом Admin) ---------------------
ADMIN_COLOR = '#FF2A2A'                    # красная приписка рядом с ником
# --- Теги перед ником: DEV (красный) и тима (серый); сам ник синий как у всех ---
NICK_COLOR = '#2A9EEF'
DEV_NAMES = ('nekroz',)                    # ник (без учёта регистра), которому полагается красный [DEV] перед ником
DEV_ACCOUNTS = ('C6CEAED2E702F31E', '3502AEAA55361059')                          # если заполнить (PlayFab/аккаунт-id), [DEV] получит только этот аккаунт: ник подделать легко
DEV_COLOR = '#FF2A2A'
# --- Admin huquqi + [MEDIA] belgisi (DEV bermang: DEV bo'lsa [MEDIA] yashiriladi) ---
MEDIA_ADMIN_ACCOUNTS = ('67B78F42039329A7',)
MEDIA_ADMIN_LABEL = 'MEDIA'
TEAM_NICK_COLOR = '#3CD23C'                  # зелёный ник тиммейта: виден в игре над головой и в списке игроков (не в чате)
TEAM_COLOR = '#9A9A9A'                     # серая приписка с названием тимы
TEAM_MAX_MEMBERS = 6
TEAM_NAME_RE = re.compile(r'^[\w\- ]{2,12}$')
TEAM_INVITE_TTL = 60.0                     # секунд до устаревания приглашения
# Формат Oxide.PlayerTeam.RpcUpdateTeamData(string[] items) в манифесте не описан. Режимы (меняются командой /teamfmt):
# 'ids' - id участников (лидер первым); 'names' - ники; 'pairs' - id, ник, id, ник...; 'name_ids' - название тимы, затем id
TEAM_DATA_MODE = 'ids'
# Слать состав тимы при заходе в игру. Формат RpcUpdateTeamData угадан: если он неверный, клиент падает при входе.
# Включайте (/teamsync on) только после того, как /teamfmt подобран и окно тимы в игре работает.
TEAM_SYNC_ON_JOIN = True
# Слать RpcUpdateTeamData клиенту (сигнатура: bool, string tn, string tl, string[] ids, string[] nicks, int[] lvls).
# Если клиент снова падает после создания тимы - поставьте False: тима останется серверной (ник, чат, /team ...).
TEAM_SEND_RPC = True
# --- Флай ---
FLY_SPEED = 18.0                           # м/с при /speed 1 (множитель /speed умножает)
TAG_KEYS = ('tag', 'Tag', 'prefix', 'suffix', 'title', 'role', 'group', 'rank', 'status', 'admin', 'isAdmin')
# служебные/отладочные сообщения чата: видят только админы
DIAG_MARKERS = ('netid', 'manifest', 'json', 'префаб', 'использование:', 'контейнер недоступен', 'piece', 'hash')
# Player List: PlayersList отсутствует в манифесте компонентов. Если в клиенте он
# висит на сцен-объекте, поправьте эти значения (netId объекта и индекс компонента).
PLAYERS_LIST_NET_ID = 1000000
# Индекс компонента PlayersList на сцен-объекте (netId PLAYERS_LIST_NET_ID). Неверный индекс внутри объекта
# клиент игнорирует, а индекс за пределами числа компонентов - отключает игрока. Подбор вживую по возрастанию:
# админ-команда /listcomp 0, /listcomp 1, ... (в меню паузы счётчик игроков станет 1/32); /listcomp off - выключить.
PLAYERS_LIST_COMPONENT = 2      # /listcomp 2 вызывал вылет из-за неверных аргументов RPC; с 4 массивами должен работать
MAX_PLAYERS = 80
MOVE_RELAY_RADIUS = 150.0       # м: в этом радиусе движение игрока шлётся каждый сетевой тик (было жёстко 150 м)
RELAY_RADIUS = 150.0            # м: look/aim/fire-события игрока шлются только тем, кто в этом радиусе (или уже видит его). Раньше - ВСЕМ (O(N^2))
MOVE_FAR_INTERVAL = 0.4         # с: дальше радиуса движение всё равно шлётся, но не чаще этого (иначе игрок "застывает" у других)
MAX_PLAYER_SHOT_DISTANCE = 350.0   # м: попадания по игрокам с большей дистанции игнорируются (убийства "за 500 м")
IDLE_TIMEOUT = 60.0        # секунд тишины от УЖЕ активного клиента -> соединение считается мёртвым
LOAD_TIMEOUT = 300.0       # секунд тишины, пока клиент ещё грузит сцену (до спавна) - он может молчать долго
READY_FALLBACK = 8.0       # если CmdPlayerReady не пришёл - инициализируем игрока по таймеру
# Строка списка игроков. Поля: {name} {tag} {id} (netId) {account}. Админы видят вариант с аккаунтом.
PLAYERS_LIST_FORMAT = '{name}{tag}  #{id}'
PLAYERS_LIST_FORMAT_ADMIN = '{name}{tag}  #{id}  ({account})'
# Аккаунты, которые всегда админы (PlayFab ID). Выдаётся при входе и сохраняется в players.json.
ADMIN_ACCOUNTS = ('B60F4B3FCFEC63BE', 'C6CEAED2E702F31E', '3502AEAA55361059')
# ПВП стартовый набор: оружие + патроны + аптечки в инвентарь (слоты 0-5),
# броня МВК надевается сразу в слоты брони (30-33) через give_starter_kit.
# Формат: (имя, прочность/патроны) - для инвентаря.
STARTER_KIT = (
    ('stone.hatchet', 128.0),
    ('torch', 300.0),
)
# --- Точки спавна по пляжам ------------------------------------------------------------------
# Список (x, y, z). Реальные координаты пляжей ставятся на месте: встаньте на пляже и напишите /addspawn <имя>
# (сохраняется в spawns.json и подхватывается без правки кода). Если spawns.json нет, берутся эти точки.
# y можно указать любой: при спавне высота подтягивается к рельефу.
SPAWN_POINTS = (('beach_default', (-1266.22,3.37, -533.13)),)
# --- Ящики с лутом в зонах (города, радтаун, заправки) ------------------------------------------
# Зоны строит build_world.py (слой Concrete) и /zone <town|radtown|gas> (ручные, перебивают найденные).
CRATE_PREFABS = {'crate': 'Resources/objects/Crate.prefab', 'military': 'Resources/objects/Military Box.prefab'}
# тип зоны -> {тип ящика: (минимум, максимум, м2 площади зоны на один ящик)}
ZONE_CRATES = {'town': {'crate': (4, 30, 2500.0)},
               'radtown': {'crate': (3, 15, 3000.0), 'military': (3, 12, 2500.0)},
               'gas': {'crate': (2, 4, 1500.0)}}   # обычные ящики есть в каждой зоне, военные - в радтаунах
LOOTBOX_FILE = 'lootbox.json'   # создаётся сам: лут, время респауна, ручные позиции ящиков
CRATE_RESPAWN = {'crate': 900.0, 'military': 1500.0}    # с после опустошения
CRATE_MIN_GAP = 4.0                                      # м между ящиками
# сколько разных предметов в ящике: таблица -> (минимум, максимум); таблица 'gas' - для ящиков на заправках
LOOT_ROLLS = {'crate': (2, 4), 'gas': (1, 3), 'military': (3, 5)}
# (предмет, мин, макс, вес). '~слово' - любой предмет игры, имя которого начинается с этого слова (еда/вода)
LOOT_TABLES = {
    'crate': [('scrap', 3, 10, 30), ('metal.fragment', 10, 40, 25), ('bandage', 1, 3, 22), ('syringe', 1, 2, 12),
              ('medkit', 1, 1, 6), ('44.bullet', 6, 18, 14), ('shell', 4, 10, 10), ('556.bullet', 8, 25, 8),
              ('sulfur', 10, 40, 10), ('~can', 1, 2, 14), ('~chocolate', 1, 2, 10), ('~water', 1, 2, 12),
              ('log', 20, 80, 10), ('stone', 30, 100, 10), ('pickaxe', 1, 1, 4), ('axe', 1, 1, 5),
              ('revolver', 1, 1, 2), ('metal.helmet', 1, 1, 1.5)],
    'gas': [('scrap', 2, 8, 30), ('~can', 1, 3, 25), ('~chocolate', 1, 3, 20), ('~water', 1, 3, 25),
            ('~cola', 1, 2, 12), ('bandage', 1, 3, 20), ('syringe', 1, 1, 8), ('metal.fragment', 8, 25, 15),
            ('44.bullet', 4, 12, 8)],
    'military': [('556.bullet', 20, 60, 28), ('44.bullet', 12, 30, 18), ('shell', 8, 20, 14),
                 ('assault.rifle', 1, 1, 4), ('hunting.rifle', 1, 1, 6), ('shotgun', 1, 1, 7), ('revolver', 1, 1, 8),
                 ('large.medkit', 1, 1, 10), ('medkit', 1, 2, 16), ('metal.helmet', 1, 1, 6),
                 ('metal.chestplate', 1, 1, 5), ('metal.leggings', 1, 1, 5), ('metal.boots', 1, 1, 6),
                 ('hazmat', 1, 1, 4), ('explosive.charge', 1, 1, 2.5), ('rocket', 1, 2, 3),
                 ('rocket.launcher', 1, 1, 1), ('sulfur', 30, 100, 16), ('metal.fragment', 40, 120, 20),
                 ('scrap', 10, 30, 18)],
}
SPAWN_MODE = 'spread'        # 'random' - случайная точка; 'spread' - точка, дальше всего от других игроков
SPAWN_MIN_GROUND = -1000.0       # м: точки спавна ниже этой высоты рельефа (вода/край карты) не используем, если есть другие
SPAWN_TREE_RADIUS = 300.0    # м: рядом со спавном должны быть деревья (иначе у игрока "пустой мир")
SPAWN_MIN_PLAYER_DIST = 60.0 # м: 'spread' старается не спавнить ближе этого к живым игрокам
# Размер магазина по ключевому слову в имени предмета (если нет в gameplay_manifest.json)
WEAPON_MAG = (('revolver', 7), ('pistol', 12), ('shotgun', 2), ('hunting', 2), ('bolt', 5),
              ('assault', 30), ('rifle', 30), ('smg', 24), ('thompson', 30), ('mp5', 30),
              ('bow', 1), ('crossbow', 1), ('launcher', 1))
# Сетка построек (метры)
GRID = 3.0
FLOOR_HEIGHT = 3.0
# Порядок по логу клиента: 0 фундамент, 5 проём, 7 лестница, 8 Г-образная лестница
# (раньше 7 было окном, 8 - лестницей, из-за чего приходилось делать /map).
DEFAULT_ARG_MAP = {0: 'foundation_wood', 1: 'foundation_triangle', 2: 'floor_wood', 3: 'floor_triangle',
                   4: 'wall_wood', 5: 'doorway_wood', 6: 'window_frame_wood', 7: 'stairs_wood',
                   8: 'l_shaped_stairs_wood', 9: 'u_shaped_stairs_wood', 10: 'window_wood',
                   11: 'wooden.door', 12: 'door.metal', 13: 'door.armored'}
MELEE_DAMAGE = (('pickaxe', 18), ('hatchet', 20), ('axe', 20), ('hammer', 12), ('knife', 25),
                ('spear', 30), ('torch', 8))
ARMOR_MATERIAL = (('metal', 1.6), ('hazmat', 1.4), ('road', 1.2), ('wood', .9), ('leather', .7), ('cloth', .5))
FALL_SAFE_SPEED = 16.0      # скорость приземления (из CmdOnLanded), до которой урона нет (раньше 9 - урон даже с невысоких прыжков)
FALL_DAMAGE_MULT = 4.0      # HP за каждую единицу скорости сверх безопасной
# Зоны: radtown - радиация, safe - сейфзона (ручная: /zone safe [радиус]). Единицы radlvl/radpsn/rad клиент
# в манифесте не описывает: значения подобраны наугад, при необходимости поправьте здесь.
RADTOWN_RAD_LEVEL = 25.0       # radlvl, который видит клиент внутри радтауна
RAD_POISON_RATE = 0.5          # прирост radpsn в секунду на единицу (уровень - защита)
RAD_POISON_DECAY = 3.0         # спад radpsn в секунду вне радиации
RAD_POISON_MAX = 100.0
RAD_DAMAGE_PER_SEC = 0.06      # HP/с на единицу radpsn
RAD_PROTECTION_ITEMS = (('hazmat', 100.0),)   # части одежды с таким словом в названии: защита от радиации, %
WALK_SPEED_GUESS = 5.0        # м/с: скорость бега, если клиент не прислал velocity
ADMIN_MOTION_RESET = 25.0    # м: дальше этого от виртуальной позиции клиент считается телепортированным
CUPBOARD_RADIUS = 30.0
QUARRY_FUEL_BASE = 1_000_000_000   # ключ server.boxes для бака топлива карьера = BASE + netId карьера
QUARRY_ANIM_SYNC = True            # лампа/звук/анимация карьера: SyncVar-флаг компонента Quarry (как у печки)
QUARRY_ONFLAG_BIT = 0              # если не горит лампа - подберите бит командой /quarrybit <n>
QUARRY_HQ_CHANCE = 0.2             # шанс, что очередная добыча карьера - руда высшего качества (1-2 шт)
SKIN_INITIAL_STATE = True          # слать скин детали в начальном состоянии спавна (иначе клиент его не рисует); /skininit - вкл/выкл
QUARRY_FUEL_SLOTS = 8             # столько же слотов, сколько рисует клиентское окно loot (иначе в бак нельзя перетащить)
QUARRY_FUEL_SECONDS = 15.0         # сколько секунд работает карьер на 1 единице топлива
QUARRY_FUEL_KEY = 'fuel'           # подходит любой предмет, в имени которого есть это слово (lowgradefuel)
HQ_ORE_ON_DEPLETE = 2              # сколько руды высшего качества падает, когда выбита металлическая руда
LOOT_REACH = 6.0               # макс. расстояние до ящика/рюкзака, пока он открыт (м)
SAVE_INTERVAL_TICKS = 100      # автосохранение мира: 100 тиков по 0.1 с = 10 с
# Лог клиента Unity: после отключения сервер копирует Player.log в client_logs/ и пишет его хвост в server.log.
# Работает, если сервер запущен на том же компьютере, что и игра. None - искать в %USERPROFILE%\AppData\LocalLow\*\*\Player.log
PLAYER_LOG_PATH = None
PLAYER_LOG_TAIL = 80           # сколько последних строк клиентского лога писать в server.log
NO_PERSIST_KEYS = ('explosive', 'c4', 'satchel', 'grenade')   # взрывчатка с таймером не сохраняется
# Что мёртвый игрок вообще может слать серверу; остальное (лут, крафт, стройка, экипировка) игнорируется
DEAD_ALLOWED = frozenset({'CmdPlayerReady', 'CmdBlueprintsRequest', 'CmdSuicide', 'CmdRespawn',
                          'CmdRespawnAt', 'CmdSendCommand', 'CmdSay', 'CmdSendInfo', 'CmdFixedMove',
                          'CmdSetLookAngle', 'CmdOnLanded', 'CmdStopLooting'})
EXTRA_ITEMS = ('building.plan', 'building.hammer', 'stone.hatchet', 'torch', 'log', 'scrap')
HEAD_HITBOXES = (2,)       # В старых комментариях было 1; фактический ID головы клиента = 2
PLAYER_HEIGHT = 1.8        # рост игрока (м): капсула попадания стрел/копий
PLAYER_BODY_RADIUS = 0.45  # радиус тела (м)
HEAD_MIN_REL_Y = 1.55      # точка попадания выше (от ног) этого значения = голова
ROCKET_GRAVITY = 0.0       # ракета летит строго прямо (раньше 1.0 тянуло к земле)
LOOT_UI = True             # True: окно лута; False (/lootui off): содержимое сразу переходит в инвентарь
ROCKET_VIS_PREFAB_KEYS = ('rocket',)   # префаб видимого снаряда (без explosion/launcher/icon)
ROCKET_VIS_STEP = 0.1      # с: шаг обновления позиции видимого снаряда
ROCKET_SPEED = 60.0         # м/с (было 405 - ракета долетала мгновенно)
THROW_SPEED = 14.0         # бросок C4/гранат, м/с
THROW_GRAVITY = 9.81
# метаемые предметы: ключевое слово в имени -> задержка до взрыва (с)
THROWN_ITEMS = (('explosive', 10.0), ('explosive.charge', 10.0), ('satchel', 10.0),
                ('grenade', 5.0), ('dynamite', 5.0))
SEND_SHOW_BAGS = True      # RpcShowSleepingBags(uint[] ids, Vector3[] coords): по дампу клиента аргументы обязательны
SHOW_BAGS_DELAY = 1.2      # с: показывать спальники не сразу после RpcOnDeath, а когда экран смерти открылся
ROCKET_VISUAL = True       # видимая ракета: ОДИН объект на выстрел, убирается в момент взрыва
ROCKET_VIS_MOVE = False    # True: двигать объект по шагам (клиент оставляет копии - след из ракет)
PIECE_COMP = 1             # подобрано по /piecescan: BuildingPiece = компонент 1 (в манифесте его нет). Индекс компонента BuildingPiece в префабах построек (/piececomp <n>); None - HP не синхронизируется
PIECE_BIT_HEALTH, PIECE_BIT_MAXHEALTH = 3, 4   # порядок SyncVar в дампе: stability, grade, skin, health, maxHealth
ROCKET_ARM_DISTANCE = 0.2  # м: ближе этого от стрелка ракета ни во что не врезается
ROCKET_MAX_TIME = 10.0
# --- Столкновения ракеты/C4 с объектами КАРТЫ (город, заправки, монументы) ---
# Объект карты = деталь (piece), которой нет в списке построенных игроками. Реальных габаритов в сервере нет,
# поэтому берётся вертикальный цилиндр: (ключевое слово в префабе, радиус м, высота м). Первое совпадение.
# Подгоняйте по логам: 'ROCKET hit map prefab=...' пишет имя префаба, в который попала ракета/C4.
MAP_PIECE_SHAPES = (('gas', 5.0, 6.0), ('station', 5.0, 6.0), ('pump', 1.5, 3.0), ('house', 4.5, 7.0),
                    ('building', 5.0, 8.0), ('shop', 4.5, 6.0), ('tower', 3.0, 12.0), ('container', 3.0, 3.0),
                    ('fence', 2.0, 3.0), ('barrier', 1.5, 2.0), ('door', 1.5, 3.0), ('wall', 2.5, 4.0))
MAP_PIECE_DEFAULT = (3.0, 5.0)
ROCKET_EXTRA_SOLID_KINDS = ('rock', 'node', 'ore', 'prop', 'monument', 'building', 'wall')   # доп. виды сущностей-преград
# Обучение стенам по пулям: клиент сам считает попадания пуль (калаш не проходит сквозь стены) и шлёт CmdHitFx с точкой удара.
# Эти точки пишутся в wall_points.json и становятся преградами для ракет и C4. Постреляйте по стенам города/ТД из калаша.
WALL_POINT_RADIUS = 1.1      # м: радиус преграды вокруг каждой точки попадания
WALL_POINT_GRID = 0.7        # м: точки ближе этого считаются одной
WALL_POINT_MIN_AGL = 0.4     # м: удары ниже этого над землёй игнорируются (земля)
WALL_POINT_MAX = 20000
THROW_VIS_STEP = 0.05          # с: шаг показа летящего C4
# Какие виды сущностей НЕ являются преградой для ракеты/C4 (всё остальное на карте - город, заправки, стены - твёрдое)
SOLID_SKIP_KINDS = ('piece', 'pickup', 'item', 'drop', 'loot', 'corpse', 'bag', 'fx', 'effect', 'player', 'animal', 'npc')
# Множитель габаритов объектов карты для брошенного C4: меньше 1 - заряд липнет вплотную к стене
THROW_MAP_SHAPE_SCALE = 0.55
# Поворот модели C4 при прилипании к стене/объекту: 180 - лицом к бросавшему (спиной к стене). Если висит боком/задом наперёд - пробуйте 0, 90, -90
C4_STICK_YAW_OFFSET = 180.0
# Насколько вдавить заряд в поверхность вдоль полёта (м), чтобы он касался объекта, а не висел рядом. Если всё ещё висит - увеличьте, если уходит внутрь - уменьшите
C4_STICK_INSET = 0.0
THROW_ROCK_RADIUS = 1.4     # радиус камня/руды для C4 (м): камни обычно меньше общего MAP_PIECE_DEFAULT
THROW_PLAYER_RADIUS = 0.8      # м: C4 цепляется к игроку в этом радиусе от центра тела
CHARGE_FOLLOW_STEP = 0.2       # с: как часто прилипший к игроку заряд следует за ним
SAFE_ZONE_PROTECTS_PIECES = True   # True: взрывы не повреждают постройки/детали внутри сейфзоны
# Клиент шлёт pitch в CmdTryLaunch так, что положительное значение = взгляд ВВЕРХ
# (по логу: выстрелы вверх попадали в пол под ногами). Если снаряды пойдут зеркально - /aimflip.
AIM_PITCH_UP_POSITIVE = False   # Unity: положительный euler.x = взгляд ВНИЗ (по логу ракета при взгляде вниз улетала вверх)
ARROW_SPEED = 60.0         # м/с
ARROW_GRAVITY = 9.81
ARROW_MAX_TIME = 6.0
ARROW_PIECE_RADIUS = 1.5   # попадание стрелы в деталь постройки (м от центра)
ARROW_PLAYER_RADIUS = 0.9
RESEARCH_IGNORE_LEVEL = True   # верстак: уровень не нужен, только scrap + соседний узел
SEND_REAL_LEVEL = False  # True - слать клиенту self.level (999); False - как в рабочем сервере: уровень 1
HP_SCALE = 1.0             # во сколько раз умножать HP при отправке клиенту (пробуйте /hpscale 0.01)
HURT_FX_TYPE = None        # type для RpcHitFx при получении урона (подобрать: /fx <число>)
ROCKET_HIT_RADIUS = 2.2    # столкновение ракеты с деталью постройки (м)
ROCKET_RADIUS = 6.0        # радиус урона по игрокам
ROCKET_DAMAGE = 200
ROCKET_DIRECT_RADIUS = 1.5   # м: попадание ракеты в игрока в пределах этого радиуса от взрыва = мгновенная смерть, броня не учитывается
ROCKET_FAR_DISTANCE = 5.0    # м: дальше этого от центра взрыва урон 90 HP и убывает до 0 к краю ROCKET_RADIUS
ROCKET_FAR_DAMAGE = 90.0
ROCKET_STRUCT_RADIUS = 3.5 # радиус разрушения построек
C4_FUSE = 10.0
C4_WALL_FACE = 0.15          # на сколько C4 отстоит от оси стены, на стороне бросавшего (м)
C4_RADIUS = 8.0
C4_DAMAGE = 200.0
C4_STRUCT_RADIUS = 4.0
HEADSHOT_MULT = 2.0
GUN_DAMAGE = (('hunting', 50), ('bolt', 90), ('shotgun', 50), ('assault', 20), ('rifle', 35),
              ('smg', 28), ('thompson', 32), ('mp5', 30), ('revolver', 35), ('pistol', 32),
              ('crossbow', 60), ('bow', 30), ('launcher', 200))
# --- Баланс урона -----------------------------------------------------
GUN_DAMAGE_SCALE = 1.7     # общий множитель урона огнестрела/луков (винтовки и т.д.)
ROCKET_PIECE_MULT = 1.0       # урон ракеты по HP построек = ROCKET_DAMAGE * множитель
C4_PIECE_MULT = 3.0
# --- HP и гниение построек -------------------------------------------
# Порядок важен: берётся первое совпадение по имени префаба
PIECE_HP_TABLE = (('copter', 350), ('buggy', 350), ('turret', 200), ('guntrap', 100), ('MiningQuarry', 1000), ('mining_quarry',1000), ('military', 250), ('crate', 100), ('door_armored', 800), ('door_metal', 400), ('door_wood', 200), ('door.armored', 800), ('door.metal', 400), ('door.wood', 200),
                  ('armored.door', 800), ('armoured', 800), ('door.armoured', 800),
                  ('metal.door', 400), ('door_iron', 400), ('iron_door', 400), ('door_steel', 400),
                  ('wooden.door', 200), ('wooden.door', 200), ('doorway', 200),
                  ('l_shaped', 250), ('u_shaped', 250), ('stairs', 250),
                  ('foundation', 250), ('floor', 200), ('ceiling', 300), ('roof', 300),
                  ('wall', 200), ('window', 200), ('cupboard', 100), ('door', 200),
                  ('box', 150), ('chest', 150), ('workbench', 100), ('furnace', 100), ('anvil', 100),
                  ('bag', 100))
PIECE_HP_DEFAULT = 200
# Карьер: 1000 HP; ломается инструментами по 0.5 HP за удар, ракета снимает 200, C4 - 400
QUARRY_MELEE_DAMAGE = 0.5
# Техника (коптер, багги): 350 HP, любой инструмент снимает 0.8 HP, ракета - 200, C4 ломает сразу
VEHICLE_KEYS = ('copter', 'buggy')
VEHICLE_MELEE_DAMAGE = 0.8
VEHICLE_ROCKET_DAMAGE = 200.0
# Роли (/media <ник> on|off, /moderator <ник> on|off): приписка перед ником
MEDIA_LABEL, MEDIA_COLOR = 'Media', '#FF2A2A'
MODERATOR_LABEL, MODERATOR_COLOR = 'Moderator', '#FF9A00'
MODERATOR_COMMANDS = ('help', 'команды', 'tp', 'tphere', 'tpspawn', 'item', 'give', 'god', 'ban', 'unban', 'banlist')
QUARRY_ROCKET_DAMAGE = 200.0
QUARRY_C4_DAMAGE = 400.0
# Постоянные найденные через /skinscan значения: часть префаба -> номер компонента или (номер, 'hp'). Пример: {'furnace': (3, 'hp'), 'storage_box': 2}
DEFAULT_COMP_OVERRIDE = {'furnace': 2, 'campfire': 2, 'anvil': 2, 'cauldron': 2, 'storage_box': 2, 'quarry': 2, 'copter': 2, 'buggy': 1}
# Здесь BuildingPiece (SyncVar stability, grade, skin, health, maxHealth) стоит на индексе PieceVitals из манифеста (2), формат ПОЛНЫЙ:
# при отправке двух float в формате hp клиент как раз показал мусорные 'стабили' - значит, компонент 2 и есть BuildingPiece
# Деталям из списка скрытый BuildingPiece НЕ вставляется: индексы компонентов манифеста у них верные без сдвига +1
NO_HIDDEN_PIECE_KEYS = ('furnace', 'campfire', 'anvil', 'cauldron', 'storage_box', 'gate', 'quarry', 'copter', 'buggy')   # gate: ворота - deployable, Door на индексе манифеста
DEPLOY_HP_KEYS = ('gate', 'furnace', 'storage_box', 'storage.box', 'box_', 'chest', 'cupboard', 'anvil', 'vending', 'turret', 'quarry', 'campfire', 'guntrap', 'recycler')   # установленные предметы: HP шлём в BuildingPiece на PIECE_COMP
# Только три уровня, как в оригинале: дерево -> камень -> металл
PIECE_TIERS = (('дерево', 1.0), ('камень', 2.0), ('металл', 3.5))
# Id для BuildingPiece.RpcUpdateGrade(int gradeId) по уровню детали (визуальная смена материала).
# Если материалы не совпали: /grade <id> на ближайшей детали и /gradeids <дерево> <камень> <металл>
GRADE_ID_BY_TIER = {1: 0, 2: 1, 3: 2}
# Дверь: Oxide.Building.Door, SyncVar opened и ClientRpc RpcInteract(bool)
DOOR_RPC_HASH = 10908
# Lock (компонент на двери/шкафу/ящике): [ClientRpc] RpcMountLock(string lockType) показывает замок на двери,
# RpcKeylock(bool locked_) - анимация запирания. Хеши берутся из дампа (Lock$$RpcMountLock RVA 0x960734,
# Lock$$RpcKeylock RVA 0x96030C): задайте здесь или на лету /lockhash mount <n> и /lockhash key <n>
LOCK_MOUNT_RPC_HASHES = (28751, 4160, 30804)    # 'Lock' и 'Oxide.Building.Lock': пространство имён в дампе не видно, лишний хеш клиент игнорирует
LOCK_KEYLOCK_RPC_HASHES = (2612, 43513, 42501)
LOCK_MOUNT_RPC_HASH = 28751     # FNV-1a 'System.Void Lock::RpcMountLock(System.String)' & 0xFFFF (схема проверена на RpcForcePosition)
LOCK_KEYLOCK_RPC_HASH = 2612    # 'System.Void Lock::RpcKeylock(System.Boolean)'
LOCK_VISUAL_NAMES = {'keylock': 'keylock', 'codelock': 'codelock', 'lock.code': 'codelock'}
# Броня на модели: True - дельта SyncList PlayerEquipment (EntityStateMessage), игрок НЕ пересоздаётся
# (пересоздание под тем же netId оставляло у клиентов двойника). False - старый способ. Переключение: /armormode
ARMOR_DELTA = True    # Native Mirror SyncList<EquipPiece> updates. No player Destroy/Spawn.
ARMOR_OBSERVER_DISTANCE = 220.0  # send to currently network-visible players; catch-up if returning
EQUIP_OP_SET = 1         # Mirror SyncList.Operation<EquipPiece>.OP_SET = 1 (dump.cs type 10591)
# Замок показывается через SyncVar компонента Lock (lockType, locked - см. layouts в entity_manifest.json),
# как у PlayerWeapon. Хеши RpcMountLock/RpcKeylock (56241/48154) в схему wire.stable_hash не ложатся
# (хеш Door.RpcInteract 10908 - ложится), поэтому RPC замка выключены. Подбор id: /locktype <keylock> <codelock>
LOCK_USE_RPC = True    # дополнительно к SyncVar шлём Lock.RpcMountLock(string) / RpcKeylock(bool): монтирует модель замка и играет звук
# off - ничего не слать (клиент не падает); byte/varint/int32 - формат Lock в SpawnMessage (подбор: /lockmode <режим>)
LOCK_DOOR_MODE = 'unlock'     # как открыть дверь с замком: 'unlock' - на миг снимаем флаг замка у клиентов, шлём RPC двери и
                            # возвращаем флаг (дверь не пропадает); 'snap' - пересоздание двери (пропадает на пару секунд);
                            # 'rpc' - просто RPC двери
LOCK_DOOR_SNAP = LOCK_DOOR_MODE == 'snap'
LOCK_MOUNT_RESPAWN = True    # при установке замка деталь один раз пересоздаётся у клиентов: только так клиент рисует замок
# сообщения чата про постройки/замки/коды скрыты (кроме ответов на админ-команды)
HIDDEN_CHAT_KEYS = ('замок', 'замк', 'код', 'заперт', 'ключ', 'поставлен', 'поднят', 'поднимать', 'снесен',
                    'строить', 'постро', 'улучш', 'недавно били', 'слишком далеко', 'прочност', 'нет места',
                    'префаб', 'деталь', 'ремонт')
LOCK_DOOR_UNLOCK_HOLD = 0.7  # с: сколько клиент видит замок «открытым» при открытии двери (режим 'unlock')
PLAYFAB_SECRET_FILE = 'playfab_secret.txt'   # секретный ключ тайтла PlayFab (или переменная PLAYFAB_SECRET_KEY)
PLAYFAB_REPORT_KEY = 'server_players'        # ключ Title Data, куда пишется {name, players, max}
PLAYFAB_LIVE_SYNC = True                     # брать имя сервера и макс. игроков из LIVE-ревизии CloudScript (PlayFab -> Automation -> Revisions)
PLAYFAB_LIVE_INTERVAL = 60.0                 # с: как часто перечитывать live-ревизию
SERVER_NAME = 'Python Island'                # запасное имя, если live-ревизия недоступна
# Как искать значения в тексте live-ревизии (первая группа - значение). Подстройте под свой скрипт, если не находит
PLAYFAB_SERVER_ID = 'srv_1'                  # id записи сервера в GetServersList: из неё берётся имя (не [LOCAL] ADMIN SERVER)
PLAYFAB_NAME_PATTERNS = (r'id\s*:\s*["\']srv_2["\'][\s\S]*?\bname\s*:\s*["\']([^"\'\n]{1,64})["\']',)
PLAYFAB_MAX_PATTERNS = (r'\b(?:var|let|const)\s+maxPlayers\s*=\s*(\d{1,4})',)   # значение по умолчанию в GetServersList
PLAYFAB_REPORT_INTERVAL = 30.0
PLAYFAB_STATS_KEY = 'server_stats_srv_1'               # с: как часто обновлять число игроков, даже если оно не менялось
LOCK_RESPAWN_DELAY = 0.4    # с между удалением и новым появлением двери/шкафа (клиент не успевает показать пустое место)
LOCK_DOOR_SNAP_DELAY = 0.1   # с: через сколько дверь с замком принудительно пересоздаётся в нужном состоянии
LOCK_DELTA = True           # состояние замка точечным пакетом; /lockdelta off - пересоздание двери
LOCK_DOOR_RESPAWN = True   # дверь с замком открываем пересозданием (RPC Door на ней клиент игнорировал)
LOCK_MODE = 'varint'   # Lock в манифесте: VarInt lockType, Bool locked (в префабе по умолчанию -1 / 1)
LOCK_TYPE_IDS = {'keylock': 0, 'codelock': 1}   # значения enum не видны в манифесте - подбор /locktype
GRADE_RPC_HASH = 15022
BUILD_SOUND_RPC_HASH = 35224
GATE_DOOR_SHIFTS = (0, 1)      # ворота: к индексу компонента Door из манифеста добавляем эти сдвиги и шлём RpcInteract на каждый
                               # (клиент ставит скрытый BuildingPiece на PIECE_COMP, из-за чего Door у ворот может оказаться на +1).
                               # Когда по логу 'GATE door' станет ясно, какой сдвиг рабочий, оставьте только его, например (1,)
DOOR_COOLDOWN = 0.35           # с: защита от пачки команд при удержании кнопки
DOOR_REACH = 8.0               # м: дальше от двери её не открыть
# В entity_manifest.json у деталей нет компонента BuildingPiece, а в клиенте он стоит на индексе PIECE_COMP,
# поэтому все компоненты манифеста с индексом >= PIECE_COMP на клиенте сдвинуты на +1
HIDDEN_PIECE_SHIFT = True
DECAY_PCT_PER_MIN = 0.25      # % от максимума HP в минуту (~6.5 ч до полного гниения)
DECAY_INTERVAL_TICKS = 100    # раз в 10 с
DOOR_DECAY_MULT = 0.2         # двери вне защиты гниют в 5 раз медленнее остальных деталей
DOOR_LOOT_RADIUS = 20.0       # дверь не гниёт, если в этом радиусе есть ящик/печь с вещами или любой шкаф
REGEN_DELAY = 8.0              # секунд без урона до начала регенерации
REGEN_PER_SEC = 1.0
REPAIR_PCT = 25.0             # молоток: сколько % HP возвращает один ремонт
# --- Рюкзак с лутом ---------------------------------------------------
# Панель лута по умолчанию (ящики/рюкзаки); реальная берётся из LootObject.panelName префаба.
LOOT_PANEL_NAME = 'loot'   # из entity_manifest.json: LootObject.panelName (storage_box = loot, storage_box_large = bigloot, Backpack = playerloot)
# Синхронизация через EntityStateMessage (формат неизвестен, подбирается командами):
VITALS_SYNC_BIT = None     # /vitalsync <бит>: номер SyncVar здоровья в PlayerVitals (0,1,2...), None - выкл
DOOR_SYNC = None           # /doorsync <компонент> <бит>: где у двери SyncVar "открыта", None - выкл
FURNACE_PANEL = 'furnace'   # у SmeltingStation в entity_manifest.json нет panelName: подставьте реальное имя панели печки
# Клиент перетаскивает предметы в именованные части панели (CmdDragItem 'Furnace Input', 4 и т.п.); индекс = слот панели
BOX_SUBPANELS = {'furnace': ('furnace input', 'furnace fuel', 'furnace loot', 'furnace output', 'furnace result'),
                 'anvil': ('anvil input', 'anvil result', 'anvil output'),
                 'recycler': ('recycler input', 'recycler output')}
# --- Печь: слоты панели furnace (cap=5): 0-2 выход, 3 топливо, 4 вход (так клиент шлёт CmdDragItem) ---
FURNACE_OUT_SLOTS, FURNACE_FUEL_SLOT, FURNACE_INPUT_SLOT = (0, 1, 2), 3, 4
FURNACE_FUEL = {'log': 10.0}                  # предмет -> секунд горения одной штуки
SMELT_TIME = 3.0                              # секунд на одну единицу
SMELT_RECIPES = {'metal.ore': 'metal.fragment', 'sulfur.ore': 'sulfur', 'hq.metal.ore': 'hq.metal'}   # raw.X -> cooked.X подбирается само
# --- Уголь: дерево плавится в уголь; при плавке любой руды (имя заканчивается на .ore) дополнительно даётся уголь ---
SMELT_TO_CHARCOAL = ()           # что плавится в уголь (1 шт -> 1 уголь)
CHARCOAL_KEYS = ('charcoal',)          # как может называться уголь в списке предметов клиента
ORE_CHARCOAL_BONUS = 0                        # угля за каждую расплавленную единицу руды
# Анимация печки: SyncVar-флаг "горит" компонента SmeltingStation (EntityStateMessage). Номер бита в маске SyncVar
# подбирается на живом клиенте командой /furnacebit <n> (0 - первый SyncVar компонента). None/False - не слать.
FURNACE_ANIM_SYNC = True
FURNACE_ONFLAG_BIT = 0
# --- Время суток как в Rust: день длиннее ночи. Реальные секунды на игровой день и ночь ---
DAY_REAL_SEC, NIGHT_REAL_SEC = 1800.0, 900.0  # 30 мин день, 15 мин ночь (цикл 45 мин)
DAY_START_HOUR, DAY_END_HOUR = 7.0, 19.0      # игровые часы восхода и заката
# --- Опрос "сделать день?" ночью: в чат пишут + (да) или - (нет). Плюсов больше - наступает день, иначе время не меняется ---
NIGHT_POLL = True
NIGHT_POLL_SECONDS = 30.0        # сколько длится голосование
NIGHT_POLL_DAY_HOUR = 8.0        # игровой час, на который переводим время при успехе
TIME_SYNC_TICKS = 30                          # как часто слать время клиентам (тик = 0.1 с)
# --- Животные: ИИ на сервере. Префаб Resources/objects/animals/<имя>_ai.prefab должен быть в entity_manifest.json ---
ANIMAL_STATS = {
    'boar': {'hp': 100.0, 'speed': 3.5, 'dmg': 0.0, 'aggro': 11.0, 'reach': 2.2, 'cd': 2.0},
    'bear': {'hp': 400.0, 'speed': 3.5, 'dmg': 0.0, 'aggro': 7.0, 'reach': 2.8, 'cd': 2.2},
    'wolf': {'hp': 100.0, 'speed': 3.0, 'dmg': 0.0, 'aggro': 22.0, 'reach': 2.3, 'cd': 1.2},
    'deer': {'hp': 200.0, 'speed': 3.5, 'dmg': 0.0, 'aggro': 0.0, 'reach': 0.0, 'cd': 9.0, 'flee': 16.0},
}
# что падает с туши: предмет -> (мин, макс); имена предметов подбираются из списка клиента (meat/fat/bone/cloth)
ANIMAL_LOOT = {
    'boar': {'meat': (3, 5), 'fat': (2, 4), 'bone': (2, 4), 'cloth': (1, 3), 'leather': (1, 2)},
    'bear': {'meat': (6, 10), 'fat': (5, 9), 'bone': (4, 7), 'cloth': (3, 6), 'leather': (3, 5)},
    'wolf': {'meat': (3, 6), 'fat': (2, 4), 'bone': (2, 5), 'cloth': (1, 3), 'leather': (1, 3)},
    'deer': {'meat': (3, 5), 'fat': (2, 4), 'bone': (2, 4), 'cloth': (2, 4), 'leather': (1, 3)},
}
ANIMAL_MAX = 8                 # одновременно животных в мире
ANIMAL_SPAWN_RING = (40.0, 90.0)   # появляются на таком расстоянии от случайного игрока
ANIMAL_DESPAWN_DIST = 220.0    # пропадают, если все игроки дальше
ANIMAL_MIN_HEIGHT = 1.0        # ниже этой высоты рельефа (вода) не спавним
# Животные расставляются на старте как руды (пропорционально числу деревьев, чуть меньше руд), стоят на месте и не бьют
ANIMAL_ROAM = True  # REVOKED scene animal movement patch
ANIMAL_ATTACK_PLAYERS = True   # wildlife attacks players
ANIMAL_DAMAGE = {'bear': 30.0, 'boar': 20.0, 'deer': 0.0}   # HP per hit
ANIMAL_AI_ENABLED = True
            # True - старое поведение: ходят, нападают, спавнятся/пропадают вокруг игроков
ANIMAL_SEED = 55021
ANIMAL_PER_TREE = {'boar': 0.10, 'deer': 0.08, 'bear': 0.04}   # руды: 0.40/0.15/0.12
ANIMAL_NEAR_TREES = 0.6        # доля животных рядом с деревьями
ANIMAL_TREE_RADIUS = 70.0
ANIMAL_RESPAWN = 900.0         # с до возрождения убитого животного на том же месте
# Мешки при разрушении печи/шкафа/ящиков: вместимость как у обычного ящика
BAG_CAPACITY = 8
BAG_DROP_KEYS = ('furnace', 'cupboard', 'storage_box')   # storage_box включает storage_box_large; ящики зон - через crate_meta
# Переработчики (Resources/objects/recycler.prefab) ставятся в городах и радтаунах
RECYCLER_PREFAB = 'Resources/objects/recycler.prefab'
RECYCLER_ZONES = ('radtown', 'town')
RECYCLER_SEED = 91337
RECYCLER_SLOTS = 12            # 0-5 вход, 6-11 выход (индексы панели; если клиент шлёт другие - поправьте)
RECYCLER_IN, RECYCLER_OUT = (0, 1, 2, 3, 4, 5), (6, 7, 8, 9, 10, 11)
# (ключ в имени предмета, что выдаётся, сколько) за 1 единицу; первое совпадение. Значения подобраны наугад
RECYCLE_YIELDS = (('rifle', 'metal.fragment', 25), ('shotgun', 'metal.fragment', 20), ('revolver', 'metal.fragment', 10),
                  ('pistol', 'metal.fragment', 10), ('metal', 'metal.fragment', 8), ('door', 'metal.fragment', 6))
RECYCLE_DEFAULT = None  # предметы без рецепта и без записи в RECYCLE_YIELDS не перерабатываются
# Сырьё и ресурсы: переработчик их не принимает (иначе дюп: металл -> металл, дерево -> дерево и т.д.)
RECYCLE_RAW = ('wood', 'log', 'stone', 'metal.fragment', 'metal.ore', 'hq.metal', 'sulfur', 'charcoal', 'gun.powder', 'cloth',
               'leather', 'fat', 'bone', 'scrap', 'lowgradefuel', 'low.grade', 'fuel', 'ore', 'plant', 'seed', 'water', 'meat')
PUMPKIN_PER_TREE = 5    # тыкв на дерево (~2% от числа деревьев), редкий спавн
PUMPKIN_MAX = 1500
PUMPKIN_PER_TICK = 2   # тыкв за один тик при доспавне (раньше все сразу -> фриз сервера ~250 мс)
PUMPKIN_SEED = 77123
SPEAR_SPEED = 35.0           # м/с бросок копья
SPEAR_WEAR = 8.0             # прочность, теряемая за бросок
DEMOLISH_WINDOW = 600.0        # снести свою постройку можно в течение 10 минут после установки
# Донатные предметы (ваш список - не менялся): без доната нельзя крафтить, ставить, использовать и покупать.
# Выдача: /donate <игрок> <предмет> (all - всё; NEKROZ и админы - автоматически). Ключ - часть имени предмета. Карьер защищён всегда.
DONOR_CRAFT_KEYS = ('quarry', 'copter', 'buggy', 'turret', 'snow.machine', 'snowman', 'scarecrow',
                    'christmas', 'fireworks', 'hq.metal', 
                    'pumpkin.head', 'santa.hat', 'witch.hat', 'elf.hat', 'candy.cane', 'halloween.candy')
# Магазин за монеты: сколько штук выдаётся за ОДНУ покупку (цена - за всю пачку). Раньше всегда выдавалась 1 шт.
# Если клиент сам шлёт количество третьим аргументом CmdBuyItem - берётся оно. Допишите свои предметы.
SHOP_PACKS = {'log': 500, 'stone': 500, 'metal.fragments': 150,'sulfur': 100,'cloth': 50,'leather': 40, 'bone': 70, 'scrap':50,'animal.fat':40,'hq.metal':5}
ANIMAL_LOOT_MULT = 3                 # х3 ткань, кожа и жир с трупов животных
ANIMAL_MULT_KEYS = ('cloth', 'leather', 'fat')
GUN_STRUCT_KEYS = ('rifle', 'assault', 'smg', 'pistol', 'revolver', 'shotgun', 'hunting', 'machine', 'lmg')
GUN_STRUCT_MULT = 0.35               # огнестрел по постройкам: 35% от прежнего урона
CRATE_GUN_MULT = 6.0                 # ящики/бочки от пуль (вместо CRATE_DAMAGE_MULT)
BANNED_DEPLOY = ('')  # ставить нельзя никому (кроме /place админа)
TPA_TIMEOUT = 60.0
KIT_FILE = 'kit_cooldowns.json'
# имя -> (кулдаун сек, [(предмет, кол-во)]); имена предметов подбираются под список клиента
KITS = {
    'scrap': (5400, [('scrap', 600)]),
    'home': (7200, [('wood', 1000), ('stone', 700), ('metal.fragment', 200), ('cupboard.tool', 1),
                    ('storage.box.large', 2), ('furnace', 2)]),
    'pvp': (7200, [('hq.metal', 20), ('metal.fragment', 300), ('gun.powder', 300)]),
}
RECYCLE_RATIO = 0.8            # переработка отдаёт 80% стоимости крафта (на 20% меньше)
RECYCLE_TIME = 2.0             # секунд на переработку одной единицы предмета
# Анимация и звук работы: SyncVar-флаг "включён" компонента Recycler (как у печки). Бит подбирается /recyclerbit <n>
RECYCLER_ANIM_SYNC = True
RECYCLER_ONFLAG_BIT = 0
CRATE_DAMAGE_MULT = 25.0       # ящики ломаются от инструментов/пуль: урон по постройкам умножается на это
UPKEEP_ITEMS = ('log', 'stone', 'metal.fragment')   # чем платят за защиту шкафа
CUPBOARD_UPKEEP = 0.01       # единиц ресурса в минуту на одну деталь в зоне шкафа
ANVIL_PANEL = 'anvil'    # AnvilGUI: вход + результат
ANVIL_SLOTS = 2
LOOT_SLOTS = 8           # обычный ящик
LOOT_MAX_SLOTS = 40      # потолок для рюкзака с лутом игрока
BACKPACK_LIFETIME = 1800.0     # 30 минут с момента появления (считается по настенным часам, переживает рестарт)
BACKPACK_KEYS = ('backpack', 'lootbag', 'loot_bag', 'duffel')
# Если префаба рюкзака в entity_manifest.json нет - берём любой подходящий контейнер, чтобы лут лежал на месте смерти
BACKPACK_FALLBACK_KEYS = ('corpse', 'deathbag', 'death_bag', 'playerbag', 'player_bag', 'bag', 'crate',
                          'storage', 'chest', 'box')
BACKPACK_SKIP = ('icon', 'explosion', 'decal', 'sleep', 'effect')
BACKPACK_FALLBACK_SKIP = ('pickup', 'ammo', 'mail', 'door', 'wall', 'floor', 'foundation', 'gate', 'window',
                          'stairs', 'cupboard', 'roof', 'ceiling', 'furnace', 'vending', 'recycler',
                          'workbench', 'lock', 'barrel', 'sign', 'bed', 'fire', 'sand')
# --- Патроны ------------------------------------------------------------
# Что тратится при перезарядке: (ключ в имени оружия) -> (подстроки имени боеприпаса по приоритету)
AMMO_FOR = (('launcher', ('rocket',)), ('crossbow', ('arrow', 'bolt')), ('bow', ('arrow',)),
            ('shotgun', ('shell',)),
            ('revolver', ('44',)),
            ('pistol', ('pistol', '9mm')), ('smg', ('pistol', '9mm')),
            ('thompson', ('pistol', '9mm')), ('mp5', ('pistol', '9mm')),
            ('hunting', ('556',)), ('bolt', ('556',)), ('rifle', ('556',)), ('assault', ('556',)),
            ('ak', ('556',)), ('lmg', ('556',)))
AMMO_FALLBACK = ('556', 'bullet', 'ammo', 'arrow', 'shell')
# Имена боеприпасов (ammo.pistol, ammo.shotgun, ammo.rifle...) содержат слова-названия оружия, из-за чего
# раньше считались стволами (mag_size > 0) и пропускались при поиске патронов для перезарядки.
AMMO_NAME_MARKERS = ('ammo', 'arrow', 'bullet', 'cartridge', 'shell')


def is_ammo_name(name):
    low = (name or '').lower()
    return any(m in low for m in AMMO_NAME_MARKERS)
# --- Постройки: урон по ним от оружия, апгрейд -------------------------
STRUCT_MELEE = (('pickaxe', 0.4), ('hatchet', 0.2), ('axe', 0.4), ('spear', 0.5), ('bone.club', 0.2), ('torch', 0))
STRUCT_MELEE_DEFAULT = 0.3
STRUCT_NO_DAMAGE = ('hammer', 'building.plan', 'plan')   # этими предметами постройки не бьют
STRUCT_BULLET_DAMAGE = 1.0     # урон по постройке от одного выстрела из огнестрела (1 патрон = 1 HP)
# цена апгрейда до тира N: (предмет, количество). None - бесплатно
UPGRADE_COSTS = {2: ('stone', 50), 3: ('metal.fragment', 50)}
# цена постройки детали (подстрока префаба -> (предмет, количество)); первое совпадение. Двери/ящики ставятся из предметов
BUILD_COSTS = (('foundation', ('log', 25)), ('doorway', ('log', 15)), ('wall', ('log', 20)),
               ('window', ('log', 15)), ('floor', ('log', 15)), ('ceiling', ('log', 15)),
               ('roof', ('log', 20)), ('stairs', ('log', 15)))
BUILD_FREE = False             # True - строить бесплатно
REPAIR_COSTS = {1: ('log', 10), 2: ('stone', 10), 3: ('metal.fragment', 10)}   # цена одного ремонта по тиру детали
REPAIR_FREE = False
UPGRADE_FREE = False           # True - апгрейд без затрат
UPGRADE_COOLDOWN = 1.0         # с: клиент шлёт команду кнопки в цикле, пока её держат
HP_MSG_COOLDOWN = 0.8          # с: не спамить чатом прочностью
# Короткие команды PlayerBuilder (хеш -> действие): upgrade | repair | info | remove.
# Какой хеш какая кнопка молота, по логу неизвестно: меняется командой /bhash <действие> <хеш>
BUILDER_ACTIONS = {29902: 'upgrade', 29351: 'remove', 29496: 'pickup'}   # 29496 - 'поднять' (если не тот, поправьте в learned json)
# --- Лаги от взрывов ----------------------------------------------------
BLAST_LOG_SLOW = 0.05         # с: если взрыв обрабатывался дольше - пишем в лог EXPLODE SLOW с разбивкой по фазам и самыми долгими damage_piece
BLAST_PROFILE = False         # профилировать снос деталей (damage_piece / retire_entity / collapse_unsupported); долгие вызовы -> лог 'PROFILE SLOW'
BLAST_PROFILE_MIN = 0.2       # с: порог, после которого печатается профиль (топ функций по времени)
BLAST_RAY_STEP = 0.4          # м: шаг проверки луча взрыв -> цель сквозь стены (было 0.25; больше шаг - меньше нагрузки на сервер)
# --- Крафт --------------------------------------------------------------
CRAFT_TIME_MULT = 1         # во сколько раз быстрее крафт: время = база / это число (1 - без ускорения). Предметы, у которых итог <= CRAFT_SPEED, выдаются сразу.
CRAFT_SPEED = 10             # с: если на крафт предмета нужно столько секунд или меньше - предмет выдаётся сразу (ингредиенты списываются).
                              # None или 0 - выключено, всё идёт через обычную очередь крафта
# Имена полей со временем крафта в данных предмета (server.items[имя]); берётся первое найденное
CRAFT_TIME_KEYS = ('craft_time', 'craftTime', 'craft_seconds', 'craftSeconds', 'crafttime', 'time')
# --- Эффект взрыва ----------------------------------------------------
EXPLOSION_FX_TYPE = None      # type для PlayerWeapon.RpcHitFx (подберите по логу клиента), None - не слать
EXPLOSION_PREFAB_KEYS = ('rocket_explosion', 'explosion', 'c4_', 'boom')
EXPLOSION_FX_LIFETIME = 3.0
# --- Расходники: лечение/еда -----------------------------------------
CONSUME_COOLDOWN = 2.0      # с между использованиями еды/аптечек
HEAL_ITEMS = (('large.medkit', 100.0), ('medkit', 50.0), ('syringe', 30.0), ('bandage', 15.0))
HUNGER_ITEMS = (('cooked', 35.0), ('can', 25.0), ('chocolate', 20.0), ('apple', 15.0),
                ('corn', 15.0), ('pumpkin', 15.0), ('meat', 15.0), ('mushroom', 10.0))
THIRST_ITEMS = (('water', 30.0), ('cola', 25.0), ('tea', 20.0))
PLAYFAB_TITLE_ID = '139632'      # TitleId игры в PlayFab (для настоящих ников); пусто - угадываем по билету
# Прочность инструментов, выданных без неё (ключ в имени -> прочность)
DEPLOY_DURABILITY = (('furnace', 100.0), ('anvil', 100.0), ('quarry', 1000.0))   # установленные предметы с полоской HP: инвентарь <-> мир
TOOL_DURABILITY = (('pickaxe', 200.0), ('hatchet', 128.0), ('axe', 160.0), ('bone.club', 100.0),
                   ('sickle', 120.0), ('machete', 150.0))
NAMES_ADJ =('Bold', 'Brave','Quiet', 'Lucky', 'Rusty', 'Sneaky', 'Wild', 'Swift', 'Grim', 'Sunny')
NAMES_NOUN = ('Wolf', 'Raven', 'Bear', 'Fox', 'Lynx', 'Hawk', 'Boar', 'Viper', 'Moose', 'Otter')


@dataclass
class Item:
    name: str
    amount: int = 1
    durability: float = -1.0
    ammo: int = -1
    skin: int = -1     # -1 - без скина (по умолчанию у всех предметов)
    god_left: float = -1.0    # спец-оружие: осталось игровых часов стрельбы ракетами (-1 - обычное)
    god_t: float = 0.0        # метка игрового времени последнего списания
    god_run: int = 0          # номер запуска сервера, в котором поставлена метка

    def __post_init__(self):
        if self.skin is None or self.skin < 0:
            self.skin = -1      # без скина = -1; 0 и больше - настоящий скин


def item_dict(item):
    """Быстрая замена dataclasses.asdict для Item (все поля - простые типы): сохранения мира/игроков ~10x быстрее."""
    return {n: getattr(item, n) for n in item.__dataclass_fields__}


# --- Восстановлено: эти значения отсутствовали в config.py (из-за этого пропадал урон и ломались админ-команды) ---
GUN_WEAR = 0.5             # прочность, теряемая оружием за выстрел
RATE_GATHER = 10   # ЕДИНЫЙ коэффициент всех рейтов: добыча, ящики, животные, крафт, печи, карьер
RATE_ITEMS = {}  # устаревшая настройка: ради единого рейта больше не применяется
# Админ-команды чата (/команда): всё, что обрабатывает _handle_chat_command в sess_3.py
ADMIN_COMMANDS = frozenset((
    'help', 'команды', 'admin', 'skins', 'donate', 'coins', 'givecoins', 'list', 'item', 'give', 'items', 'tp', 'tphere', 'heal', 'kill', 'god',
    'fly', 'noclip', 'speed', 'spawn', 'pos', 'day', 'night', 'time', 'furnacebit', 'teamsync', 'teamfmt',
    'team', 'тима', 'команда', 'delcycler', 'quarrybit', 'skininit', 'seatstate', 'recyclerbit', 'recycler', 'переработчик',
    'respawn', 'name', 'map', 'piece', 'prefabs', 'hp', 'upgrade', 'wipe', 'save', 'ban', 'unban', 'banlist',
    'kick', 'listtest', 'zone', 'zones', 'delzone', 'col', 'wall', 'delcol', 'cols', 'createpos', 'delpos',
    'animal', 'lockinvert', 'crates', 'addspawn', 'spawns', 'delspawn', 'tpspawn', 'listcomp', 'skincomp', 'skinscan', 'invis', 'vanish',
    'place', 'build', 'поставить', 'box', 'put', 'take', 'godaxe', 'godbow', 'mute', 'unmute', 'turret',
    'godaka', 'boom', 'healall', 'bringall', 'ammo', 'repair', 'nuke', 'clear', 'млрс', 'mlrs', 'vtest', 'media', 'moderator', 'hide', 'troll', 'devach', 'acnormal', 'kitpvp', 'actest', 'spawnbot', 'removebot'))
ADMIN_COMMANDS_HELP = ('help', 'admin', 'skins', 'coins', 'givecoins', 'list', 'item', 'tp', 'tphere', 'heal', 'kill', 'god', 'fly', 'noclip',
                       'speed', 'spawn', 'pos', 'day', 'night', 'time', 'team', 'upgrade', 'hp', 'wipe', 'save',
                       'ban', 'unban', 'kick', 'zone', 'zones', 'animal', 'place', 'invis', 'godaxe', 'godbow', 'mute', 'unmute', 'turret',
                       'godaka', 'boom', 'healall', 'bringall', 'ammo', 'repair', 'nuke', 'clear', 'млрс', 'media', 'moderator', 'troll', 'devach', 'acnormal', 'kitpvp', 'actest', 'spawnbot', 'removebot')


# SmeltingStation.RpcBurn(bool) - ClientRpc, включает огонь/свет/звук печки. Пространство имён класса в дампе не видно,
# поэтому шлём хеши для нескольких вариантов (лишний хеш клиент игнорирует, как у замка). Точный хеш можно задать в FURNACE_RPC_HASH.
FURNACE_RPC_HASH = 23092      # 'System.Void Oxide.SmeltingStation::RpcBurn(System.Boolean)' (namespace Oxide из дампа)
FURNACE_RPC_NAMESPACES = ('', 'Oxide.', 'Oxide.Building.', 'Oxide.Deployables.', 'Oxide.Items.', 'Oxide.Crafting.',
                          'Oxide.Interaction.', 'Oxide.Gameplay.', 'Oxide.Inventory.', 'Oxide.Smelting.')


def furnace_burn_hashes():
    if FURNACE_RPC_HASH:
        return [FURNACE_RPC_HASH]
    out = []
    for ns in FURNACE_RPC_NAMESPACES:
        value = 2166136261
        for char in f'System.Void {ns}SmeltingStation::RpcBurn(System.Boolean)':
            value = ((value ^ (ord(char) & 255)) * 16777619) & 0xffffffff
        if value & 0xffff not in out:
            out.append(value & 0xffff)
    return out


def rpc_hash(signature):
    """Mirror: FNV-1a от 'System.Void Namespace.Class::Method(Type,Type)' & 0xFFFF (схема проверена на Door.RpcInteract = 10908)."""
    value = 2166136261
    for char in signature:
        value = ((value ^ (ord(char) & 255)) * 16777619) & 0xffffffff
    return value & 0xffff


TURRET_AIM_HASH = rpc_hash('System.Void Oxide.AutoTurret::RpcAimDirection(UnityEngine.Vector3)')
TURRET_SHOT_EFFECTS_HASH = rpc_hash('System.Void Oxide.AutoTurret::RpcShotEffects()')
TURRET_SHOT_FX_HASH = rpc_hash('System.Void Oxide.AutoTurret::RpcShotFx(UnityEngine.Vector3,UnityEngine.Quaternion,System.Int32)')
TURRET_MUZZLE_HEIGHT = 1.0      # м над основанием турели: откуда считается направление прицела
TURRET_TARGET_HEIGHT = 1.2      # м над ногами игрока: куда целится турель

# --- Автотурель: настройки (меняются в игре командой /turret, значения сохраняются в turret_settings.json) ----
TURRET_RANGE = 15               # м: дальность стрельбы
TURRET_FIRE_INTERVAL = 0.1       # с между выстрелами (меньше - быстрее; 0.1 - минимум, шаг тика сервера)
TURRET_DAMAGE = 20.0              # урон выстрела по умолчанию (до учёта брони)
TURRET_ALLOWED_AMMO = ()          # какие патроны берёт турель: части имён, например ('ammo.rifle', 'ammo.pistol'); пусто - любые
TURRET_AMMO_DAMAGE = {}           # урон по типу патрона: {'ammo.rifle': 20, 'ammo.pistol': 10}
TURRET_REQUIRE_LOS = True         # стрелять только если цель видна (нет стен/полов/дверей/рельефа/объектов на линии огня)
TURRET_INDESTRUCTIBLE = False     # True: турель не ломается ничем
TURRET_HIT_DAMAGE = 40        # HP, которые снимает с турели ЛЮБОЙ удар/выстрел/взрыв (оружие и инструменты одинаково)
TURRET_HP = 200                   # справочно: реальная прочность задаётся в PIECE_HP_TABLE выше (('turret', 200)); 200 / 25 = 8 ударов


# --- Очистка мусора (трупы, мешки с лутом) ---------------------------------
CLEANUP_INTERVAL = 600.0       # с: период очистки (10 минут)
CLEANUP_WARNINGS = (60.0, 10.0)  # за сколько секунд до очистки писать предупреждение в чат
CLEANUP_MIN_AGE = 120.0        # с: трупы и мешки младше этого возраста при очистке не удаляются


# --- Ловушка с дробовиком (guntrap): панель как у турели, стреляет по игрокам рядом ----
GUNTRAP_RANGE = 3.0              # м: на каком расстоянии срабатывает (у клиента sensorRadius 1.25)
GUNTRAP_FIRE_INTERVAL = 1.0      # с между выстрелами (шаг тика сервера 0.1)
GUNTRAP_PELLETS = 6              # дробин в выстреле (numPellets из манифеста)
GUNTRAP_DAMAGE = 15.0            # урон одной дробины (до учёта брони); весь выстрел = дробины * урон
GUNTRAP_ALLOWED_AMMO = ('shell',)  # какие патроны берёт ловушка: части имён; пусто - любые
GUNTRAP_AMMO_DAMAGE = {}         # урон дробины по типу патрона: {'shell': 12}
GUNTRAP_REQUIRE_LOS = True       # стрелять только если цель видна (нет стен на линии)
GUNTRAP_INDESTRUCTIBLE = False
GUNTRAP_HIT_OWNER = False        # True: стреляет и по владельцу/авторизованным (удобно для проверки в одиночку)
GUNTRAP_DEBUG = True             # писать в лог причину, почему ловушка не стреляет (строки 'GUNTRAP ...')
GUNTRAP_HIT_DAMAGE = 25.0        # HP, снимаемые с ловушки любым ударом/выстрелом (взрыв - сразу)
# Звук и вспышка выстрела (как у дробовика): ClientRpc GunTrap.RpcShotEffects() и RpcShotFx(Vector3, Quaternion, int index) на каждую дробину.
# Если у вас GunTrap в другом пространстве имён (не Oxide.), поправьте префикс ниже.
GUNTRAP_RPC_NS = 'Oxide.'
GUNTRAP_SHOT_EFFECTS_HASH = rpc_hash(f'System.Void {GUNTRAP_RPC_NS}GunTrap::RpcShotEffects()')
GUNTRAP_SHOT_FX_HASH = rpc_hash(f'System.Void {GUNTRAP_RPC_NS}GunTrap::RpcShotFx(UnityEngine.Vector3,UnityEngine.Quaternion,System.Int32)')
GUNTRAP_MUZZLE_HEIGHT = 0.8      # м над основанием: откуда вылетает дробь

# Анти-лагсвитч (clumsy): пауза пакетов движения > LAG_GAP_SEC -> урон игрока не засчитывается LAG_BLOCK_SEC
LAG_GAP_SEC = 1.0       # пауза между пакетами движения, после которой игрок считается лагающим (clumsy lag/drop/throttle)
LAG_STALE_SEC = 1.5      # удар при отсутствии пакетов движения дольше этого - отклоняется
LAG_BLOCK_SEC = 0.0      # не отнимать честные попадания после сетевой паузы: безопасность обеспечивается геометрией/частотой
# SERVER-AUTHORITATIVE COMBAT: клиент только сообщает намерение и цель.
COMBAT_MELEE_PLAYER_REACH = 4.6   # метры, небольшая погрешность синхронизации
COMBAT_MELEE_WORLD_REACH = 6.5    # центр большого дерева/постройки может быть дальше точки удара
COMBAT_MELEE_MIN_COOLDOWN = 0.30  # даже отсутствующий в манифесте инструмент не бьёт мгновенно
COMBAT_MELEE_COOLDOWN_FACTOR = 0.92
COMBAT_GUN_MIN_INTERVAL = 0.09   # максимально 11.1 выстрелов/с для неизвестного огнестрела
COMBAT_GUN_INTERVALS = (('shotgun', 0.65), ('hunting', 1.10), ('bolt', 1.1),
                        ('revolver', 0.28), ('pistol', 0.19), ('smg', 0.095),
                        ('thompson', 0.095), ('mp5', 0.095), ('assault', 0.105),
                        ('rifle', 0.105))
COMBAT_LAUNCH_INTERVAL = 0.55
COMBAT_PROJECTILE_ORIGIN_TOLERANCE = 3.0  # launch point cannot teleport across the map

COMBAT_MAX_COMMANDS_PER_SECOND = 35
COMBAT_HIT_REWIND = 0.34        # seconds of SERVER-recorded target history; never client positions
COMBAT_AIM_REWIND = 0.25        # prevent replaying old aim while accounting for normal packet jitter
COMBAT_POSE_MATCH_SKEW = 0.16  # maximum timestamp mismatch between shooter/target observations
COMBAT_POSE_HISTORY_SAMPLES = 48
COMBAT_POSE_SAMPLE_LIMIT = 16  # bounded per shot to prevent PvP frame spikes
COMBAT_RAY_CACHE_SEC = 0.03    # within one verification only; invalidated on CmdVerifyShot
COMBAT_RAY_BODY_RADIUS = 0.66  # чуть больше капсулы для интерполяции/пинга
COMBAT_RAY_HEAD_RADIUS = 0.37
      # сколько секунд урон игрока не засчитывается после лага
CHAT_MAX_WORDS = 5000# максимум слов в сообщении чата


# --- Разблокировка донатных предметов/скинов ------------------------------------------------------
UNLOCK_ALL_SKINS = True      # косметика (шапки, рождественское, тыква) доступна всем без доната
UNLOCK_COSMETIC_KEYS = ('pumpkin.head', 'santa.hat', 'witch.hat', 'elf.hat', 'candy.cane', 'halloween.candy', 'christmas')
UNLOCK_ALL_DONATE = False    # True: вообще всё из DONOR_CRAFT_KEYS (коптер, багги, турель, карьер...) доступно всем
ARMOR_INPLACE = False        # смена брони: SpawnMessage поверх существующего объекта (игрок не мигает). False - старое удаление+создание
ARMOR_REFRESH_GAP = 0.12   # пауза между удалением и созданием игрока при смене брони. 0 (одним пакетом) плодит клонов - не ставить; меньше мигание: 0.08, но не ниже 0.05
DRIVER_MOVE_STATE = None   # state движения водителя для остальных клиентов (поза). None - как у игрока; подбор: /seatstate <n>, /seatstate off
DRIVER_SEAT_ID = 0           # seatID водителя в PlayerManager (если водитель не садится: попробуйте 1)
DRIVER_RELAY_MOVE = False    # True: сервер сам двигает копию водителя у других (нужно, только если посадка по vehicleID/seatID не сработала)


# --- Версия клиента: если версия из LoginMsg не совпадает - кик с сообщением об обновлении ---
# TODO(distribution): PROVERKA APK hammaga tarqalgach (2-3 kun), quyidagini
#   client_vers = 20261219    # eski (modsiz) APK bloklanadi
# ga almashtirish kerak - bu egasining alohida qarori.
client_vers = (369744028, 20261219)  # REVOKED: matching client mode
CLIENT_VERS_MSG = 'Вышло обновление, скачайте актуальную версию'

# --- Античит (kick + красный SERVER в чат). Админы не проверяются. Пороги щадящие: при ложных кикax увеличьте AC_STRIKES ---
AC_ENABLED = _telegram_os.environ.get('REVOKED_AC_MODE', 'full') != 'off'
AC_STRIKE_WINDOW = 60.0     # с: нарушения старше этого срока забываются
AC_STRIKES = {'undermap': 4, 'speedhack': 6, 'jumphack': 4, 'flyhack': 4, 'teleport': 5, 'aimbot': 6, 'aimbot_snap': 7, 'aimbot_head': 5, 'killaura': 6, 'wallhack': 2, 'wallshot': 3}   # aim-проверки дают ложные срабатывания в обычном PvP, поэтому нужно несколько нарушений за окно
AC_LABELS = {'aimbot_snap': 'аимбота (резкий поворот)', 'flyhack': 'флай хака', 'undermap': 'прохода под картой', 'speedhack': 'спидхака', 'jumphack': 'джамп хака', 'aimbot': 'аимбота (пуля мимо прицела)',
             'magic_bullet': 'магических пуль (несовпадение с серверным лучом)', 'aimbot_head': 'аимбота (хедшоты подряд)', 'killaura': 'аим килла', 'wallhack': 'валлхака (проход через стены)', 'wallshot': 'стрельбы через стены'}
AC_MAX_SPEED = 14.0         # м/с: только для полного античита
AC_MOVEMENT_MAX_SPEED = 25.0  # м/с: потолок средней скорости на режимах HVH (movement), включая админов
AC_SPEED_WINDOW = 1.0       # с
AC_TELEPORT_DIST = 60.0     # м за один пакет: больше - считаем телепортом сервера (респавн, /tp), не проверяем
AC_JUMP_VY = 5.5            # м/с вертикальной скорости вверх, выше которой подъём копится
AC_JUMP_RISE = 3.5          # м непрерывного быстрого подъёма = джамп хак (обычный прыжок ~1.5 м)
AC_AIM_YAW_ERR = 65.0       # град: выстрел попал в игрока, а прицел (поворот) смотрит мимо на столько
AC_AIM_PITCH_ERR = 65.0     # град по вертикали (проверяется, если известен угол взгляда)
AC_MELEE_YAW_ERR = 40.0     # град: удар по игроку вне поля зрения (kill aura)
AC_HEAD_STREAK = 8          # хедшотов подряд с дистанции > AC_HEAD_MIN_DIST
AC_HEAD_MIN_DIST = 25.0
AC_STREAK_RESET = 12.0     # с: пауза без попаданий обнуляет серии (хедшоты/попадания подряд)
AC_WALL_MIN_DIST = 4.0      # м: ближе стрельбу через стену не проверяем
AC_WALL_MAX_STEP = 3.0      # м: проход сквозь стену проверяем только на коротких отрезках между пакетами (длинные - лаг)
AC_WALL_SIDE_EPS = 0.12     # м: до/после стены игрок должен быть заметно по разные стороны плоскости
AC_WALL_HALF_WIDTH = 1.4    # м: половина ширины стены, в пределах которой пересечение засчитывается
AC_FLY_RISE = 6.0          # м: подъём круче AC_FLY_SLOPE без лестницы (state=4) и без построек рядом = флай/паук
AC_FLY_SLOPE = 1.5         # dy/горизонталь: ходьба и лестницы положе, лазание по лестнице (state=4) не проверяется
AC_FLY_NEAR_PIECE = 10.0   # м: если рядом есть любая постройка игроков - подъём по ней не считается флаем
AC_FLY_AIR_HEIGHT = 10.0   # м над рельефом: дальше это 'в воздухе' (мост/крыша тоже, поэтому порог высокий)
AC_FLY_AIR_SEC = 8.0       # с подряд в воздухе при движении
AC_FLY_AIR_TRAVEL = 40.0   # м пройдено по горизонтали за это время - флай (стоять на крыше можно сколько угодно)
AC_SNAP_YAW = 150.0          # град за один пакет: резкий поворот ('снап' аимбота)
AC_LAG_GRACE = 1.5           # с: после паузы пакетов движения (лаг клиента/сервера) скорость не проверяется - иначе пачка пакетов = «спидхак»
AC_SNAP_WINDOW = 0.12       # с: выстрел/удар по игроку сразу после снапа = аимбот
AC_HIT_STREAK = 10           # попаданий по игрокам подряд без единого промаха с дистанции > AC_HIT_STREAK_DIST
AC_HIT_STREAK_DIST = 40.0
AC_SNAP_MIN_DIST = 15.0    # м: резкий поворот + попадание проверяем только с этой дистанции (вблизи флик - норма)
AC_MULTI_HIT_WINDOW = 0.6   # с: удары по 2+ разным игрокам за это время = kill aura
AC_PUNISH = 'kick'          # 'kick' или 'ban': что делает античит. ban - бан на сервере, в PlayFab, по IP и по устройству
AC_BAN_SECONDS = 7 * 86400  # срок бана античита, с (0 - навсегда)
AC_MELEE_REACH = 5.5       # м: удар по игроку дальше этого = kill aura (обычный предел ближнего боя 5 м)

# --- Чат: защита от дублей и флуда ----------------------------------------------------------------
CHAT_DUP_WINDOW = 0.0# с: одинаковое сообщение от одного игрока в этом окне отбрасывается (дубль команды)
CHAT_RATE_COUNT = 0# не больше стольких сообщений ...
CHAT_RATE_WINDOW = 0.0# ... за столько секунд от одного игрока

# --- Баны: проверка личности и обход ----------------------------------------------------------------
PLAYFAB_VERIFY_TICKET = True        # проверять сессионный билет через PlayFab: account берётся ИЗ PlayFab, а не от клиента
PLAYFAB_VERIFY_FAIL_OPEN = False    # PlayFab недоступен: False - вход отклоняется (безопасно), True - пускаем без проверки
BAN_BY_IP = False                    # бан по публичным IP (все IP, с которых заходил аккаунт) + бан IP в PlayFab
BAN_BY_DEVICE = False                # бан по ID устройств/привязанных аккаунтов из PlayFab (Android/iOS/CustomId/Steam/...)
BAN_LINK_ALTS = False                # при бане банить и все альт-аккаунты с тем же устройством
IDENTITY_FILE = 'identities.json'   # {аккаунт: {ips, devices, seen}}: история заходов, нужна для бана по связям

# --- Производительность ------------------------------------------------------------------------
GC_TUNE = True                      # реже запускать сборщик мусора (главный источник микрофризов/пинга при большом онлайне)
PLAYFAB_THREADS = max(1, min(6, int(_telegram_os.environ.get('REVOKED_PLAYFAB_THREADS', '3'))))

# --- Очистка текста игроков (чат, ники): без Unity rich text и невидимых символов ----------------------
CHAT_MAX_CHARS = 4000
import re as _re_ct
import unicodedata as _ud_ct
_TAG_RE = _re_ct.compile(r'<[^<>]*>?')


def clean_text(text, limit=CHAT_MAX_CHARS):
    """Убирает <size=..>, <quad ..>, <color> и любые теги, управляющие/невидимые/bidi-символы; режет длину."""
    text = _TAG_RE.sub('', str(text or ''))
    text = text.replace('<', '').replace('>', '')
    text = ''.join(' ' if ch.isspace() else ch for ch in text if _ud_ct.category(ch) not in ('Cc', 'Cf', 'Cs', 'Co', 'Cn') or ch.isspace())
    return ' '.join(text.split())[:limit]

# --- /opti: режим экономии для слабых устройств (команда для всех) ------------------------------------
OPTI_MOVE_RADIUS = 120.0     # м: движение других игроков шлётся «оптимизированному» клиенту только в этом радиусе
OPTI_RELAY_RADIUS = 100.0    # м: look/aim/fire-события - тоже только вблизи

# Shared loot multiplier for crates and animal drops.
RATE_X = RATE_GATHER  # совместимый псевдоним: других независимых множителей нет

# True: sulfur ore smelts directly into gunpowder.
FURNACEMOD = False

# RevokedShop v7: persisted game rates, defaults x3 unless overridden in server_rates.json.
from rate_control import get_rates as _get_game_rates
_CURRENT_GAME_RATES = _get_game_rates()
RATE_GATHER = RATE_X = _CURRENT_GAME_RATES['gather']
CRAFT_TIME_MULT = 1.0  # All crafting time scaling is handled only by Crafting.enqueue.
CRAFT_SPEED = 0          # Disable the legacy bypass that delivers items before queue completion.

# Animal carcass loot multiplier, independent of tree/ore gather.
RATE_ANIMAL_LOOT = RATE_GATHER

# Prevent nearby duplicate animal spawns.
ANIMAL_MIN_SPAWN_SPACING = 12.0
ANIMAL_DYNAMIC_SPAWN = False  # populated world already has animals

# Movement compatibility: explicitly destroy the old visual replica and
# spawn the same authoritative netId. No native NetworkTransform in prefab.
ANIMAL_SYNC_ENABLED = True  # REVOKED scene animal movement patch
ANIMAL_SYNC_INTERVAL = 0.60  # REVOKED scene animal movement patch
ANIMAL_SYNC_MAX_UPDATES_PER_TICK = 28
ANIMAL_SYNC_EPSILON = 0.30  # REVOKED scene animal movement patch
ANIMAL_SYNC_MAX_QUEUE = 64 * 1024


# Independent CPU snapshots (visibility/proximity), not shared mutable game state.
CPU_WORKERS = max(1, min(2, int(_telegram_os.environ.get('REVOKED_CPU_WORKERS', '1'))))
# File, persistence, HTTP and other blocking I/O only.
IO_WORKERS = max(2, min(4, int(_telegram_os.environ.get('REVOKED_IO_WORKERS', '2'))))

# Animal visuals: AIBrain RPCs from the 32-bit IL2CPP dump.
# Unity animator PARAMETER names are serialized into client assets and cannot be
# proven from dump.cs/global-metadata.dat alone. Adjust name if animation stays idle.
ANIMAL_MOVE_ANIM_BOOL = 'Run'
ANIMAL_CORPSE_TTL = 180.0  # prefab's EntityDeathHandler has 300s destruction timer
ANIMAL_HARVEST_HITS = 5
ANIMAL_VISIBLE_SYNC_NEAR = 45.0  # quick snapshots near viewer; farther use slower cadence
ANIMAL_VISIBLE_SYNC_FAR_INTERVAL = 0.3
# Anti-cheat: no automatic kick solely from a possibly delayed angle snapshot.
AC_RAY_MISMATCH_AUTO_KICK = False

# Response-time and diagnostics knobs (CPU-heavy tasks never mutate game state).
CPU_WORKERS_MAX = CPU_WORKERS
CRAFT_TICK_EVERY = 2          # 5Hz crafting progress; still updates every 200ms
NETWORK_SNAPSHOT_QUEUE_SKIP = 64 * 1024 # stale TimeSnapshot is disposable
LOG_NOISY_NET_EVENTS = False  # disable repetitive LOGIN hold / VITALS / LOCK delta records
AC_LATENCY_ONLY_KICKS = False # missing aim/pose packets cannot alone trigger a kick
ANIMAL_YAW_MAX_DEG_PER_SEC = 260.0 # soften abrupt animation direction snaps

# Keep AI replica positions updated on clients without NetworkTransform.
ANIMAL_CLIENT_POSE_REFRESH = "destroy_spawn"

ANIMAL_ACTIVITY_RADIUS = 85.0  # Only move wildlife near players

ANIMAL_POSE_BUDGET = 6  # Maximum animal pose messages per player per tick
