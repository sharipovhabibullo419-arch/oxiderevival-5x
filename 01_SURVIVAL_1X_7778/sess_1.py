import time
import re
import zlib
from boot import *
from boot import _optional_module, _StubCrafting, _StubStore, _HERE_DIR
import config
from config import *
from wire import stable_hash


# Габариты установленных предметов для ракет/C4: (ключ в префабе, полуширина X, полуглубина Z, низ, верх) в метрах
# относительно позиции предмета (она у основания). Первое совпадение по подстроке. Можно переопределить
# DEPLOY_SHAPES в config.py. Подгоняйте по месту: взрывается раньше предмета - уменьшите, пролетает сквозь - увеличьте.
_DEPLOY_SHAPES_DEFAULT = (
    ('sleeping', 0.45, 0.95, -0.05, 0.30), ('candle', 0.15, 0.15, -0.05, 0.4), ('xmas', 0.3, 0.3, -0.05, 0.5),
    ('storage_box_large', 0.60, 0.40, -0.05, 0.80), ('large_box', 0.60, 0.40, -0.05, 0.80),
    ('storage_box', 0.45, 0.35, -0.05, 0.55), ('box', 0.45, 0.35, -0.05, 0.60), ('chest', 0.45, 0.35, -0.05, 0.60),
    ('furnace_large', 0.9, 0.9, -0.05, 2.4), ('furnace', 0.50, 0.50, -0.05, 1.25),
    ('campfire', 0.45, 0.45, -0.05, 0.45), ('cupboard', 0.50, 0.25, -0.05, 1.20),
    ('workbench', 0.95, 0.50, -0.05, 1.00), ('anvil', 0.35, 0.35, -0.05, 0.9),
    ('vending', 0.60, 0.50, -0.05, 2.0), ('turret', 0.35, 0.35, -0.05, 0.9),
    ('guntrap', 0.30, 0.30, -0.05, 0.45), ('recycler', 0.6, 0.6, -0.05, 1.5), ('quarry', 1.8, 1.8, -0.05, 3.0),
    # Лут-ящики (обычный и военный): точные хитбоксы. Раньше попадали в ветку 'deployable'->box 0.45x0.35,
    # но ящики зон не помечены как deployable, и использовался огромный MAP_PIECE_DEFAULT (3.0x8.0 м).
    ('Military Box', 0.45, 0.35, -0.05, 0.60), ('Crate', 0.40, 0.30, -0.05, 0.55),
    ('military_crate', 0.45, 0.35, -0.05, 0.60), ('loot_crate', 0.40, 0.30, -0.05, 0.55),
)


def deploy_shape(prefab_low):
    for key, hw, hd, y0, y1 in globals().get('DEPLOY_SHAPES', _DEPLOY_SHAPES_DEFAULT):
        if key in prefab_low:
            return hw, hd, y0, y1
    return 0.5, 0.5, -0.05, 1.0



class SessPart1:
    def __init__(self, server, reader, writer, net_id):
        self.server, self.reader, self.writer, self.net_id = server, reader, writer, net_id
        # Потоковая запись с ограниченной очередью: медленный клиент не блокирует
        # обработку команд и не раздувает буфер asyncio StreamWriter.
        self._outbox = deque()
        self._priority_outbox = deque()
        self._chat_outbox = deque()      # items: (frame_bytes, monotonic_enqueue_time)
        self._last_stamp = 0.0
        self._chat_outbox_bytes = 0
        self._chat_spawn_barrier = None
        self._outbox_bytes = 0
        self._priority_outbox_bytes = 0
        self._outbox_high_water = 0
        self._slow_packet_count = 0
        self._outbox_event = None
        self._pending_moves = {}
        self._writer_task = None
        self._closing = False
        self.account = ''
        self.trace = deque(maxlen=40)   # последние события сессии: печатаются при отключении клиента
        self.authenticated = False
        self.spawned = False
        self.initialized = False
        self.client_active = False # клиент уже присылал игровые команды (значит, загрузился и отвечает)
        self.kicked = False        # сессию вытеснил новый вход с того же аккаунта
        self._late_ready = False   # инициализация прошла по таймеру, CmdPlayerReady ещё ждём
        self.position = server.pick_spawn()
        self.move = None
        self.selected = 0
        self.equipped_key = None
        self.slots = {24: Item('stone.hatchet', durability=128.0), 25: Item('torch', durability=300.0)}
        self.name = f'Survivor {net_id}'
        self.last_move_log = 0.0
        self.dead = False
        self.health = 100.0
        self.last_player_hit = -100.0
        # Combat state: every new Session must initialize these before commands arrive.
        self._combat_position_history = deque(maxlen=64)
        self._combat_pose_history = deque(maxlen=64)
        self._combat_flood_window = 0.0
        self._combat_flood_count = 0
        self._combat_last_reject_log = {}
        self._combat_last_melee = -100.0
        self._combat_last_gun = -100.0
        self._combat_last_launch = -100.0
        self._combat_last_anim = -100.0
        self._combat_ray_cache = None
        self._combat_ray_slow_at = 0.0
        self.visible = set()
        self.last_resource_hit = -100
        _crafting = _optional_module('crafting')
        self.crafting = (_crafting.Crafting if _crafting else _StubCrafting)(self)
        self.blueprints = set()
        self.coins = 0
        self.skin_entitlements = set()
        self.old_ids = set()      # прежние netId (после респавна)
        self.respawn_at = None    # точка респавна (спальный мешок)
        self.respawning = False
        self.vehicle_id = None
        self.in_vehicle = False
        self.open_box = None      # netId открытого контейнера (ящик/печь)
        self.lock_target = None   # netId двери/ящика, для которого открыта клавиатура кода
        self._deny_last = {}      # netId -> время последнего отказа по замку (клиент шлёт команды пачкой)
        self._code_fails = 0      # неверные коды подряд
        self._code_block_until = 0.0
        self._look_state = None   # какие детали брони сейчас видят остальные клиенты
        self._look_timer = None
        self.build_piece = None   # ручной выбор детали: /piece wall (auto - сбросить)

        # Админские флаги
        self.admin = False
        self.tag = ''
        self.fly_mode = False
        self.noclip_mode = False
        self.speed_multiplier = 1.0
        self.rad_poison = 0.0
        self.rad_level_sent = None
        self.in_safe = False
        self.invisible = False
        self._motion = None        # состояние серверного управления движением (/speed, /fly, /noclip)
        self.ac_normal = False     # /acnormal: временно полноценные правила обычного игрока
        self.god_mode = False
        self.hunger = 100.0
        self.thirst = 100.0
        self.last_damage = -100.0
        self._last_consume = -100.0
        self._no_look = False
        self.last_container = None   # netId последнего открытого ящика/рюкзака
        self.look_angle = None   # последний CmdSetLookAngle (для калибровки прицела)
        # Прогресс (не должен сбрасываться при смерти/респавне)
        self.level = 1
        self.exp = 0.0
        self.new_level = 2
        self.new_exp = 100

    @property
    def is_admin(self):
        from network_shared_state import get_role
        if self.account in MEDIA_ADMIN_ACCOUNTS and not getattr(self, 'ac_normal', False):
            return True
        global_role = get_role(self.account)
        if global_role == 'media':
            return not getattr(self, 'ac_normal', False)      # media = admin rights, not DEV
        if global_role is not None:
            return global_role == 'admin' and not getattr(self, 'ac_normal', False)
        return not getattr(self, 'ac_normal', False) and (bool(self.admin) or 'admin' in str(self.tag or '').lower())

    @property
    def role(self):
        from network_shared_state import get_role
        global_role = get_role(self.account)
        if global_role is not None:
            return '' if global_role == 'none' else global_role
        return self.server.roles().get(self.account, '')

    @property
    def privilege(self):
        return self.server.__dict__.setdefault('_privileges', {}).get(self.account, '')

    @property
    def is_moderator(self):
        return self.role == 'moderator'

    @property
    def is_donor(self):
        return True  # All players have donor access

    def has_donate(self, name):
        """Есть ли доступ к донатному предмету: админ/NEKROZ или выдан командой /donate <игрок> <предмет>."""
        return True  # All donate items are available to everyone

    def donate_denied(self, name, action):
        """True (и сообщение игроку), если предмет донатный, а доната у игрока нет."""
        if not name or not self.server.donate_required(name) or self.has_donate(name):
            return False
        low_name = str(name).lower()
        if globals().get('UNLOCK_ALL_DONATE', False):
            return False
        if globals().get('UNLOCK_ALL_SKINS', False) and any(k in low_name for k in globals().get('UNLOCK_COSMETIC_KEYS', ())):
            return False
        self.tell(f'Недоступно без доната: {action} «{name}»')
        return True

    @property
    def tag_label(self):
        if self.account in MEDIA_ADMIN_ACCOUNTS or self.role == 'media':
            return MEDIA_ADMIN_LABEL
        return str(self.tag) if self.tag else 'Admin'

    @property
    def is_dev(self):
        if DEV_ACCOUNTS:
            return self.account in DEV_ACCOUNTS
        return (self.name or '').strip().lower() in DEV_NAMES

    @property
    def god_mode(self):
        """Годмод: включён вручную (/god) ИЛИ игрок - DEV (DEV всегда бессмертен, сброс при входе его не снимает)."""
        return not self.ac_normal and (bool(self.__dict__.get('_god_mode')) or self.dev_immortal)

    @god_mode.setter
    def god_mode(self, value):
        self.__dict__['_god_mode'] = bool(value)

    @property
    def dev_immortal(self):
        try:
            return bool(self.is_dev) and not self.__dict__.get('_dev_mortal')   # /god выключает бессмертие DEV
        except Exception:
            return False

    @property
    def team(self):
        return self.server.team_of_account(self.account)

    def name_prefix(self):
        """Теги перед ником: красный [DEV], серая тима."""
        out = ''
        if self.is_dev and not getattr(self, 'hide_dev', False):    # /hide on: префикс [DEV] скрыт, права остаются
            out += f'<color={DEV_COLOR}>[DEV]</color> '
        role = self.role
        if role == 'media' and self.account not in MEDIA_ADMIN_ACCOUNTS and not self.is_admin:
            out += f'<color={MEDIA_COLOR}>[{MEDIA_LABEL}]</color> '
        elif role == 'moderator':
            out += f'<color={MODERATOR_COLOR}>[{MODERATOR_LABEL}]</color> '
        team = self.team
        if team:
            out += f'<color={TEAM_COLOR}>[{team["name"]}]</color> '
        return out

    def name_suffix(self):
        if self.is_admin and not self.is_dev and not getattr(self, 'hide_dev', False):
            return f' <color={ADMIN_COLOR}>[{self.tag_label}]</color>'
        return ''

    @property
    def display_name(self):
        return f'{self.name_prefix()}{self.name}{self.name_suffix()}'

    def display_name_for(self, observer):
        """Ник для конкретного зрителя: тиммейту - зелёный (над головой и в списке игроков). Чат не затрагивает."""
        if observer is not None and observer is not self and self.account and self.account == observer.account:
            return self.display_name
        team = self.team
        if team and observer is not None and observer is not self and observer.team is team:
            return f'{self.name_prefix()}<color={TEAM_NICK_COLOR}>{self.name}</color>{self.name_suffix()}'
        return self.display_name

    @property
    def chat_name(self):
        return f'{self.name_prefix()}<color={NICK_COLOR}>{self.name}</color>{self.name_suffix()}'

    def refresh_name(self):
        """Ник/теги изменились: список игроков и метка над головой у остальных."""
        self.server.update_server_info()
        self.refresh_look()

    def send(self, *messages):
        if self._closing or self.writer.is_closing():
            return
        chunk, size = [], 8
        for raw in messages:
            if not raw:
                continue
            needed = len(varuint(len(raw))) + len(raw)
            if chunk and size + needed > 12 * 1024:
                self._enqueue_frame(frame(batch(chunk, self.server.now())))
                chunk, size = [], 8
            chunk.append(raw)
            size += needed
        if chunk:
            self._enqueue_frame(frame(batch(chunk, self.server.now())))

    def send_frame(self, data):
        """Готовый (уже закодированный) кадр: одна копия на всех получателей, без повторного batch/frame."""
        if self._closing or self.writer.is_closing():
            return
        self._enqueue_frame(data)

    def send_priority(self, *messages):
        """Ставит управляющие ответы перед обычными игровыми кадрами."""
        if self._writer_task is None:
            self.send(*messages)
            return
        raw = [item for item in messages if item]
        if not raw or self._closing or self.writer.is_closing():
            return
        self._enqueue_frame(frame(batch(raw, self.server.now())), priority=True)

    def _mark_chat_spawn_barrier(self):
        # The last normal frame contains the end of the self-spawn batch.
        self._chat_spawn_barrier = self._outbox[-1] if self._writer_task is not None and self._outbox else None

    def _next_stamp(self):
        """Strictly increasing batch timestamp for this connection (chat, ping and world share it)."""
        t = self.server.now()
        if t <= self._last_stamp:
            t = self._last_stamp + 1e-4
        self._last_stamp = t
        return t

    def _restamp(self, data):
        """Re-stamp a ready 4-byte-length + 8-byte-timestamp frame at write time, so frames
        written out of enqueue order (chat first) never carry a decreasing timestamp."""
        if len(data) < 12:
            return data
        return data[:4] + struct.pack('<d', self._next_stamp()) + data[12:]

    def world_throttled(self):
        """True when this client's TCP buffer is already >256 KB: skip droppable world updates."""
        transport = getattr(self.writer, 'transport', None)
        buffered = transport.get_write_buffer_size() if transport is not None else 0
        if buffered > 256 * 1024:
            now_m = time.monotonic()
            if now_m - self.__dict__.get('_throttle_log', 0.0) >= 2.0:
                self._throttle_log = now_m
                LOG.info('WORLD THROTTLE netId=%s buffered=%s', self.net_id, buffered)
            return True
        return False

    def send_chat(self, *messages):
        """Queue complete chat frames on the dedicated chat queue (written before priority and
        world frames by the writer loop, FIFO). Never closes the connection."""
        if self._closing or self.writer.is_closing():
            LOG.info('CHAT send_chat refused: closing netId=%s', self.net_id)
            return False
        raw = [item for item in messages if item]
        if not raw:
            LOG.info('CHAT send_chat refused: empty netId=%s', self.net_id)
            return False
        t = self._next_stamp()
        LOG.debug('CHAT STAMP netId=%s t=%.6f', self.net_id, t)
        data = frame(batch(raw, t))
        transport = getattr(self.writer, 'transport', None)
        buffered = transport.get_write_buffer_size() if transport is not None else 0
        if buffered + len(data) > 16 * 1024 * 1024:
            dropped = self._outbox_bytes
            LOG.warning('CHAT BACKPRESSURE netId=%s buffered=%s dropped_world=%s', self.net_id, buffered, dropped)
            self._outbox.clear()
            self._outbox_bytes = 0
            self._chat_spawn_barrier = None
        # Flush only frames up to the required spawn, never the whole world backlog.
        barrier = getattr(self, '_chat_spawn_barrier', None)
        if barrier is not None:
            if any(item is barrier for item in self._outbox):
                while self._outbox:
                    item = self._outbox.popleft()
                    self._outbox_bytes = max(0, self._outbox_bytes - len(item))
                    self.writer.write(self._restamp(item))
                    if item is barrier:
                        break
            self._chat_spawn_barrier = None
        if self._writer_task is None:
            self.writer.write(self._restamp(data))
            return True
        now_m = time.monotonic()
        self._chat_outbox.append((data, now_m))
        self._chat_outbox_bytes += len(data)
        while self._chat_outbox and (self._chat_outbox_bytes > 1024 * 1024 or now_m - self._chat_outbox[0][1] > 60.0):
            old = self._chat_outbox.popleft()
            self._chat_outbox_bytes = max(0, self._chat_outbox_bytes - len(old[0]))
            LOG.warning('CHAT QUEUE DROP netId=%s age=%.1fs oldest dropped', self.net_id, now_m - old[1])
        if self._outbox_event is not None:
            self._outbox_event.set()
        return True

    def defer_respawn_chat(self, sender, shown):
        # Recipient is loading/respawning: queue logical text, re-encode after self-spawn.
        pending = self.__dict__.setdefault('_respawn_chat', deque())
        cost = len(sender.encode('utf-8')) + len(shown.encode('utf-8')) + 32
        total = self.__dict__.get('_respawn_chat_bytes', 0) + cost
        while pending and total > 2 * 1024 * 1024:
            old = pending.popleft()
            total -= len(old[0].encode('utf-8')) + len(old[1].encode('utf-8')) + 32
            LOG.warning('CHAT DEFER OVERFLOW netId=%s dropped oldest', self.net_id)
        pending.append((sender, shown, time.monotonic()))
        self._respawn_chat_bytes = max(0, total)
        self._ensure_chat_sweeper()
        return True

    def flush_respawn_chat(self):
        pending = self.__dict__.pop('_respawn_chat', ())
        self._respawn_chat_bytes = 0
        for item in pending:
            sender, shown = item[0], item[1]
            if not self.send_chat(self.rpc('Oxide.PlayerManager', 'RpcSay', sender, shown)):
                LOG.warning('CHAT DEFER flush failed netId=%s', self.net_id)
                break

    def _ensure_chat_sweeper(self):
        task = self.__dict__.get('_chat_sweeper_task')
        if task is None or task.done():
            try:
                self._chat_sweeper_task = asyncio.get_running_loop().create_task(self._chat_sweeper())
            except RuntimeError:
                pass

    async def _chat_sweeper(self):
        """Every 2 s: flush deferred chat once spawned; drop (with log) after 15 s TTL."""
        try:
            while not self._closing and not self.writer.is_closing():
                await asyncio.sleep(2.0)
                pending = self.__dict__.get('_respawn_chat')
                if not pending:
                    return
                if self.spawned and not getattr(self, 'respawning', False):
                    self.flush_respawn_chat()
                    return
                now_m = time.monotonic()
                while pending and now_m - pending[0][2] > 15.0:
                    old = pending.popleft()
                    LOG.warning('CHAT DEFER TTL netId=%s age=%.1fs dropped=%s', self.net_id, now_m - old[2], 1)
                self._respawn_chat_bytes = sum(len(i[0].encode('utf-8')) + len(i[1].encode('utf-8')) + 32 for i in pending)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('CHAT sweeper failed netId=%s', self.net_id)

    def _enqueue_frame(self, data, priority=False):
        """Ограниченная очередь записи с отдельным резервом для ping/chat/control."""
        if self._writer_task is None:
            self.writer.write(data)
            return
        if self._closing or self.writer.is_closing():
            return
        if priority:
            # Резерв для pong и чата: обычные игровые обновления его не занимают.
            limit = 4 * 1024 * 1024
            while self._priority_outbox and self._priority_outbox_bytes + len(data) > limit:
                old = self._priority_outbox.popleft()
                self._priority_outbox_bytes = max(0, self._priority_outbox_bytes - len(old))
                LOG.warning('PRIORITY BACKPRESSURE netId=%s bytes=%s: oldest priority frame dropped',
                            self.net_id, self._priority_outbox_bytes)
            # NEVER call writer.write here: the sole writer coroutine owns the TCP
            # stream, preserving order and preventing interleaved Mirror frames.
            # Priority queue is drained BEFORE bulk world snapshots.
            self._priority_outbox.append(data)
            self._priority_outbox_bytes += len(data)
        else:
            # Меньшая очередь ограничивает накопление устаревших обновлений.
            limit = 2 * 1024 * 1024
            if self._outbox_bytes + len(data) > limit:
                LOG.warning('BACKPRESSURE netId=%s queue=%s: closing slow client',
                            self.net_id, self._outbox_bytes)
                self._closing = True
                self.writer.close()
                self._outbox_event.set()
                return
            self._outbox.append(data)
            self._outbox_bytes += len(data)
        total = self._outbox_bytes + self._priority_outbox_bytes
        self._outbox_high_water = max(self._outbox_high_water, total)
        self._outbox_event.set()

    async def _writer_loop(self):
        """Один writer на сессию; pong/chat имеют приоритет над обычными кадрами."""
        try:
            while True:
                await self._outbox_event.wait()
                self._outbox_event.clear()
                while self._chat_outbox or self._priority_outbox or self._outbox:
                    frames, originals = [], []
                    byte_count = 0
                    # strict order: chat, then priority, then world
                    source = (self._chat_outbox if self._chat_outbox else
                              self._priority_outbox if self._priority_outbox else self._outbox)
                    is_chat = source is self._chat_outbox
                    chunk_limit = 64 * 1024 if is_chat else 16 * 1024
                    now_m = time.monotonic()
                    while source:
                        item = source[0]
                        data = item[0] if is_chat else item
                        if frames and byte_count + len(data) > chunk_limit:
                            break
                        source.popleft()
                        if is_chat and now_m - item[1] > 60.0:
                            self._chat_outbox_bytes = max(0, self._chat_outbox_bytes - len(data))
                            LOG.warning('CHAT QUEUE TTL netId=%s age=%.1fs dropped', self.net_id, now_m - item[1])
                            continue
                        originals.append(data)
                        frames.append(self._restamp(data))
                        byte_count += len(data)
                    if not frames:
                        continue
                    self.writer.write(frames[0] if len(frames) == 1 else b''.join(frames))
                    barrier = getattr(self, '_chat_spawn_barrier', None)
                    if barrier is not None and any(item is barrier for item in originals):
                        self._chat_spawn_barrier = None
                    await asyncio.wait_for(self.writer.drain(), timeout=15.0)
                    if is_chat:
                        self._chat_outbox_bytes = max(0, self._chat_outbox_bytes - byte_count)
                    elif source is self._priority_outbox:
                        self._priority_outbox_bytes = max(0, self._priority_outbox_bytes - byte_count)
                    else:
                        self._outbox_bytes = max(0, self._outbox_bytes - byte_count)
                    await asyncio.sleep(0)
                if self._closing:
                    return
        except asyncio.CancelledError:
            raise
        except (ConnectionError, OSError, asyncio.TimeoutError):
            self._closing = True
            self._outbox.clear()
            self._priority_outbox.clear()
            self._chat_outbox.clear()
            self._outbox_bytes = self._priority_outbox_bytes = self._chat_outbox_bytes = 0
            with contextlib.suppress(Exception):
                self.writer.close()
            return
        except Exception:
            LOG.exception('WRITE failed netId=%s', self.net_id)
            self._closing = True
            with contextlib.suppress(Exception):
                self.writer.close()

    def rpc(self, owner, method, *values, target=None):
        spec = RPCS[owner + '$$' + method]
        if len(values) != len(spec['fields']):
            raise ProtocolError(f'argument count for {owner}.{method}')
        payload = b''.join(encode(field[0], value) for field, value in zip(spec['fields'], values))
        net_id = self.net_id if target is None else target
        component = self.server.component_index(spec['class'])
        if component is None:
            raise ProtocolError(f'{spec["class"]} не является сетевым компонентом (RPC {method})')
        line = f'RPC>> {owner}.{method} target={net_id} comp={component} hash={spec["hash"]} args={values!r}'
        self.trace.append(line)
        if method not in ('RpcFixedMove', 'RpcSetLookAngle', 'RpcFireAnim', 'RpcHitFx', 'RpcForcePosition'):
            # Подробные RPC включаются через DEBUG; INFO должен оставаться дешёвым
            # даже при нескольких клиентах и частых инвентарных обновлениях.
            LOG.debug('[netId=%s] %s', self.net_id, line)
        return message('Mirror.RpcMessage', varuint(net_id) + bytes([component])
                       + struct.pack('<H', spec['hash']) + blob(payload))

    def team_data_message(self, team):
        """RpcUpdateTeamData(bool status, string tn, string tl, string[] ids, string[] nicks, int[] lvls).
        В манифесте у метода записан один string[], поэтому payload собираем вручную по сигнатуре из IL2CPP."""
        spec = RPCS['Oxide.PlayerTeam$$RpcUpdateTeamData']
        component = self.server.component_index(spec['class'])
        if component is None:
            raise ProtocolError('PlayerTeam не является сетевым компонентом')
        if team:
            ordered = [team['leader']] + [m for m in team['members'] if m != team['leader']]
            ids = ordered
            nicks = [self.server.member_name(a) for a in ordered]
            lvls = []
            for a in ordered:
                s = self.server.session_by_pid(a)
                lvls.append(int(s.level) if s else 1)
            payload = (b'\x01' + string(team['name']) + string(team['leader'])
                       + varuint(len(ids) + 1) + b''.join(string(v) for v in ids)
                       + varuint(len(nicks) + 1) + b''.join(string(v) for v in nicks)
                       + varuint(len(lvls) + 1) + b''.join(struct.pack('<i', v) for v in lvls))
        else:
            payload = b'\x00' + string('') + string('') + b'\x00' + b'\x00' + b'\x00'
        LOG.info('[netId=%s] RPC>> Oxide.PlayerTeam.RpcUpdateTeamData team=%r', self.net_id,
                 team['name'] if team else None)
        return message('Mirror.RpcMessage', varuint(self.net_id) + bytes([component])
                       + struct.pack('<H', spec['hash']) + blob(payload))

    def spawn_message(self, observer):
        manager = (string(self.account) + string('') + varuint(int(getattr(self, 'vehicle_id', 0) or 0) if getattr(self, 'in_vehicle', False) else 0) + varuint(int(globals().get('DRIVER_SEAT_ID', 0)) if getattr(self, 'in_vehicle', False) else 0)
                   + b'\x00\x00' + struct.pack('<f', 0) + bytes([1 if getattr(self, 'in_vehicle', False) else 0, 1 if getattr(self, 'in_vehicle', False) else 0, 0]) + string(self.display_name_for(observer)))   # buildingAllowed/Blocked/Protected, inVehicle/onSeat/inSafeZone
        state = varuint((1 << COMPONENTS['PlayerDeathHandler']) | (1 << COMPONENTS['PlayerManager'])
                        | (1 << COMPONENTS['PlayerCrafter'])
                        | (1 << COMPONENTS['PlayerEquipment']) | (1 << COMPONENTS['PlayerWeapon']))
        state += b'\x01' + bytes([self.dead]) + bytes([len(manager) & 255]) + manager
        crafter = self.crafting.initial()
        state += bytes([len(crafter) & 255]) + crafter
        states = self.piece_states()
        self._look_state = [vis for vis, _skin in states]
        equipment = struct.pack('<I', len(states)) + b''.join(bytes([int(vis)]) + varint(skin) for vis, skin in states) + struct.pack('<I', 0)
        state += bytes([len(equipment) & 255]) + equipment
        item = self.slots.get(24 + self.selected)
        weapon = self.server.fp_ids.get(item.name, -1) if item else -1
        weapon_state = varint(weapon) + b'\x01'
        state += bytes([len(weapon_state)]) + weapon_state
        local = observer is self
        return message('Mirror.SpawnMessage', varuint(self.net_id) + bytes([local, local])
                       + varuint(0) + varuint(MANIFEST['player_asset_id'])
                       + struct.pack('<3f4f3f', *self.position, 0, 0, 0, 1, 1, 1, 1) + blob(state))

    def _private_gate_kick(self):
        if not getattr(self, '_private_gate', False) or self.writer.is_closing():
            return
        reason = self._private_gate_reason
        try:
            self.send_priority(self.rpc('Oxide.PlayerManager', 'RpcSay', 'SERVER', reason),
                               self.rpc('Oxide.PlayerManager', 'TargetKick', reason))
        except Exception:
            LOG.exception('PRIVATE GATE kick RPC failed netId=%s', self.net_id)
        asyncio.get_running_loop().call_later(2.5, self.writer.close)

    def _private_gate_timeout(self):
        if getattr(self, '_private_gate', False) and not self.writer.is_closing():
            LOG.warning('PRIVATE GATE timeout netId=%s; client never sent Ready', self.net_id)
            self.writer.close()

    def spawn(self):
        if getattr(self, '_private_gate', False):
            if not getattr(self, '_private_gate_sent', False):
                self._private_gate_sent = True
                # Self-only network object, no world/scene objects and no broadcasts.
                # Needed because TargetKick/RpcSay are entity RPCs in this client.
                self.spawned = True
                self.send_priority(message('Mirror.ObjectSpawnStartedMessage'),
                                   self.spawn_message(self),
                                   message('Mirror.ObjectSpawnFinishedMessage'))
                asyncio.get_running_loop().call_later(1.0, self._private_gate_kick)
            return
        if self.spawned:
            return
        self.spawned = True
        self._ac_prev = None
        self._ac_authorized_teleport_until = time.monotonic() + 3.0
        self.__dict__.pop('_ac_wall_sides', None)
        # A previous anticheat kick must force a fresh spawn on reconnect.
        # Read the marker once; never repeatedly teleport a connected player.
        try:
            import json
            from pathlib import Path
            marker_path = Path(__file__).resolve().parent / 'anticheat_spawn_reset.json'
            if self.account and marker_path.is_file():
                markers = json.loads(marker_path.read_text(encoding='utf-8'))
                if isinstance(markers, dict) and markers.pop(str(self.account), None) is not None:
                    # Anti-cheat kick is not death: preserve health, armor,
                    # hotbar and every inventory slot from the persisted session.
                    self.position = self.server.pick_spawn(self)
                    self._ac_authorized_teleport_until = time.monotonic() + 4.0
                    marker_path.write_text(json.dumps(markers), encoding='utf-8')
                    LOG.warning('ANTICHEAT RESPAWN netId=%s after kick (inventory preserved)', self.net_id)
        except (OSError, ValueError, TypeError, AttributeError):
            LOG.exception('ANTICHEAT respawn marker failed')
        from mode_profile import current as _game_mode
        if _game_mode()['pvp']:
            self.give_starter_kit()  # PvP: always issue a fresh approved spawn kit
        # Вход после смерти / с пустым инвентарём: чистый старт, иначе игрок "никто"
        if self.dead or self.health <= 0:
            self.dead = False
            self.health = 100.0
            self.position = self.server.pick_spawn(self)
            self.give_starter_kit()
        elif not self.slots:
            self.give_starter_kit()
        try:
            self._fix_login_position()
        except Exception:
            LOG.exception('LOGIN position fix failed netId=%s', self.net_id)
        existing = [s for s in self.server.sessions.values()
                    if s is not self and s.spawned and not s.respawning
                    and s.account != self.account]
        self.send(message('Mirror.ObjectSpawnStartedMessage'),
                  self.server.scene_spawn(),
                  *(s.spawn_message(self) for s in existing if not s.invisible), self.spawn_message(self),
                  message('Mirror.ObjectSpawnFinishedMessage'))
        self._mark_chat_spawn_barrier()
        for other in existing:
            if not self.invisible:
                other.send(self.spawn_message(other))
        LOG.info('SPAWN netId=%s position=%s; waiting for CmdPlayerReady', self.net_id, self.position)
        asyncio.get_running_loop().call_later(READY_FALLBACK, self._fallback_initialize)
        if self.server.world:
            purged = self.purge_upgraded_stairs()
            if purged:
                LOG.info('PURGE: убрано улучшенных лестниц: %s', purged)
            self.server.world.update_visibility(self)
            LOG.info('WORLD visible netId=%s position=%s объектов=%s', self.net_id,
                     tuple(round(c, 1) for c in self.position), len(self.visible))
        self.server.update_server_info()

    def _fix_login_position(self):
        """Вход после выхода под фундаментом / на крыше / в технике на крыше.
        1) Позиция внутри плиты (фундамент/пол/потолок/крыша) или под ней -> поднимаем на её верх: раньше игрок
           оказывался наполовину в доме.
        2) Коллайдеры построек клиент подгружает уже после появления игрока, и он проваливался сквозь крышу в дом.
           Поэтому первые секунды держим игрока на месте повторной RpcForcePosition, пока он не «осел»."""
        world = self.server.world
        if world is None or self.dead:
            return
        x, y, z = self.position
        # REVOKED_FOUNDATION_RELOG_V1
        from vehicle_safety import below_wooden_foundation
        if below_wooden_foundation(self.server, self.position):
            _old_foundation_pos = self.position
            self.position = self.server.pick_spawn(self)
            self._ac_authorized_teleport_until = time.monotonic() + 4.0
            LOG.warning('FOUNDATION RELOG RESPAWN netId=%s old=%s new=%s',
                        self.net_id, _old_foundation_pos, self.position)
            return
        slabs = []
        cx, cz = world.cell((x, y, z))
        for gx in (cx - 1, cx, cx + 1):
            for gz in (cz - 1, cz, cz + 1):
                for net_id in tuple(world.cells.get((gx, gz), ())):
                    e = world.entities.get(net_id)
                    if e is None or e.kind != 'piece':
                        continue
                    ex, ey, ez = e.position
                    if abs(ex - x) > 1.7 or abs(ez - z) > 1.7:
                        continue
                    low = (getattr(e, 'prefab', '') or self.server.piece_info.get(e.net_id, '')).lower()
                    if any(k in low for k in ('foundation', 'floor', 'ceiling', 'roof')):
                        slabs.append((ey, 'foundation' in low))
        fixed = False
        for _ in range(4):                                    # несколько плит друг над другом
            for ey, is_found in sorted(slabs):
                top = ey + 0.6
                low_edge = ey - (4.0 if is_found else 1.8)    # под фундаментом игрок мог уйти глубже
                if low_edge <= y < top - 0.15:
                    y = top + 0.15
                    fixed = True
                    break
            else:
                break
        terrain = getattr(world, 'terrain', None)
        if terrain is not None:
            ground = terrain.height(x, z)
            if y < ground - 0.5 and not slabs:
                y, fixed = ground + 0.3, True                 # провалился под землю
        hold_y = y
        supported = bool(slabs) or (terrain is not None and y - terrain.height(x, z) > 1.0)
        if fixed or supported:
            y += 0.3                                           # запас: приземлится, а не застрянет в плите
            hold = (x, y, z)
            if fixed:
                LOG.info('LOGIN position fixed netId=%s %s -> %s', self.net_id, self.position, hold)
            self.position = hold
            loop = asyncio.get_running_loop()
            for delay in (1.0, 1.8, 2.6, 3.4, 4.5, 6.0):
                loop.call_later(delay, self._hold_login_position, hold, hold_y)

    def _hold_login_position(self, hold, hold_y):
        if self.kicked or self.dead or self.writer.is_closing() or not self.spawned or not self.initialized:
            return
        if getattr(self, 'in_vehicle', False):
            return
        px, py, pz = self.position
        if math.hypot(px - hold[0], pz - hold[2]) < 2.5 and py < hold_y - 0.5:    # проваливается сквозь ещё не загруженную постройку
            self.position = hold
            self.send(self.rpc('Oxide.PlayerManager', 'RpcForcePosition', hold))
            LOG.info('LOGIN hold netId=%s py=%.1f -> %.1f', self.net_id, py, hold[1])

    def _login_watchdog(self):
        if not self.spawned and not self.kicked and not self.writer.is_closing():
            LOG.warning('WATCHDOG netId=%s account=%s: 20 с после входа клиент не прислал Ready/AddPlayer '
                        '(не загрузил сцену %r?)', self.net_id, self.account, MANIFEST['scene'])

    def _fallback_initialize(self):
        if self.initialized or self.kicked or not self.spawned or self.respawning or self.writer.is_closing():
            return
        LOG.warning('CmdPlayerReady не пришёл за %.0f с netId=%s - инициализация по таймеру', READY_FALLBACK, self.net_id)
        self._late_ready = True
        self.initialize()

    def initialize(self):
        if self.initialized:
            return
        self._initialize_inner()
        self.flush_respawn_chat()

    def _initialize_inner(self):
        self.initialized = True
        self.__dict__.pop('_armor_observer_states', None)
        asyncio.get_running_loop().call_later(5.0, self.team_sync)     # тима: состав после входа в игру
        if not self.slots:
            self.give_starter_kit()
        from mode_profile import grant_fun_progress
        grant_fun_progress(self)
        self.send(self.rpc('PlayerBlueprints', 'RpcUpdateTechTree', sorted(self.blueprints)))
        self.send(self.rpc('Oxide.PlayerManager', 'TargetUpdateServerInfo', self.server.server_name, self.server.max_players),
                  self.rpc('Oxide.PlayerManager', 'TargetSyncTime', 2026, 10, 17, self.server.game_hour(), 0),
                  self.rpc('Oxide.PlayerVitals', 'RpcSetStats', self.health, self.hunger, self.thirst),
                  self.rpc('Oxide.PlayerVitals', 'RpcSetMetabolism', 20.0, 0.0, 0.0),
                  # Рабочий сервер шлёт (1, 0.0, 2, 100). Уровень 999 - главный подозреваемый в сломанной полоске.
                  self.rpc('Oxide.PlayerVitals', 'RpcSetLevelData',
                           *((self.level, self.exp, self.new_level, self.new_exp) if SEND_REAL_LEVEL
                             else (1, 0.0, 2, 100))),
                  self.rpc('Oxide.PlayerManager', 'RpcForcePosition', self.position))
        for slot in sorted(self.slots):
            self.update_slot(slot)
        self.equip(self.selected)
        self.send(self.rpc('Oxide.PlayerPurchases', 'TargetUpdateBalance', self.coins))
        self.send_protection()
        self.send_vitals()
        # Броня в обе стороны: клиент применяет SyncList экипировки только после того, как сам создал объект игрока.
        # Новичок мог получить чужие объекты раньше, чем загрузил сцену (и наоборот), поэтому повторяем несколько раз.
        loop = asyncio.get_running_loop()
        for delay in (0.5, 1.5, 3.0, 6.0):
            loop.call_later(delay, self._sync_armor_both_ways)
        self.server.update_server_info(force=self)     # новичку - список игроков, остальным - его
        asyncio.get_running_loop().call_later(2.0, self.server.update_server_info, self)   # повтор, когда UI клиента готов
        if getattr(self.server, 'tg_store', None) is not None:
            loop.call_soon(self._claim_telegram_grants_on_ready)
        if hasattr(self.server, 'schedule_play_history'):
            self.server.schedule_play_history(self)
        LOG.info('PLAYER READY netId=%s; starter hatchet + torch sent', self.net_id)

    def _claim_telegram_grants_on_ready(self):
        if self.kicked or not self.initialized or self.dead or self.writer.is_closing():
            return
        try:
            from tg_store import apply_pending
            result = apply_pending(self.server, self)
            if result:
                LOG.info('TELEGRAM grants delivered account=%s count=%s', self.account, len(result))
        except Exception:
            LOG.exception('TELEGRAM grant delivery failed netId=%s', self.net_id)

    def update_slot(self, slot):
        item = self.slots.get(slot)
        self.send(self.rpc('Oxide.PlayerInventory', 'TargetUpdateItemHolder',
                          item.name if item else 'null', item.amount if item else 0,
                          item.durability if item else -1.0, item.ammo if item else -1,
                          item.skin if item else -1, slot))
        if 30 <= slot <= 33:
            self.send_protection()
            self.refresh_look()

    def update_properties(self, slot):
        item = self.slots.get(slot)
        if item:
            self.send(self.rpc('Oxide.PlayerInventory', 'RpcUpdateItemProperties',
                               slot, item.durability, item.ammo))

    def can_fit(self, item):
        """Влезет ли item целиком в инвентарь (слоты 0-29)."""
        max_stack = self.server.items.get(item.name, {}).get('stack', 1)
        room = sum(max_stack - h.amount for h in (self.slots.get(i) for i in range(30))
                   if h and h.name == item.name and h.skin == item.skin and h.amount < max_stack)
        room += sum(max_stack for i in range(30) if i not in self.slots)
        return room > 0          # хоть что-то влезает - подбираем часть, остаток остаётся на земле

    def safe_world_pickup(self, target):
        """Validated pickup, using the world's existing partial-stack semantics."""
        from interaction_guard import access
        if access(self, target, LOOT_REACH) is not None:
            return False
        # World.pickup already leaves the original entity untouched on a full
        # inventory and updates partial stacks in place. No world-wide set copy.
        guard = self._pickup_guard = {'denied': None}
        try:
            ok = self.server.world.pickup(self, target)
        finally:
            self._pickup_guard = None
        if guard['denied'] is not None:
            self.admin_say('Нет места в инвентаре')
        return ok

    def give_item(self, item):
        guard = getattr(self, '_pickup_guard', None)
        if guard is not None and guard['denied'] is None and not self.can_fit(item):
            guard['denied'] = item          # подбор с земли: всё или ничего, чтобы предмет не размножался
            return item.amount
        pend = self.__dict__.get('_craft_skins')
        if pend and guard is None and item.skin < 0 and pend.get(item.name):
            # очередь заказов крафта по предмету: каждый заказ со своим скином, срок жизни 15 мин (отмена крафта и т.п.)
            queue = [q for q in pend[item.name] if time.monotonic() - q[2] < 900]
            if queue:
                skin, left_n, stamp = queue[0]
                item = replace(item, skin=skin)
                if left_n - item.amount <= 0:
                    queue.pop(0)
                else:
                    queue[0] = [skin, left_n - item.amount, stamp]
            if queue:
                pend[item.name] = queue
            else:
                pend.pop(item.name, None)
        if item.durability < 0:                 # инструмент без прочности: иначе он "обнулялся" после 1 удара
            start = self.server.default_durability(item.name)
            if start:
                item = replace(item, durability=start)
        remaining = item.amount
        max_stack = self.server.items.get(item.name, {}).get('stack', 1)
        modified = set()
        for slot in range(30):
            held = self.slots.get(slot)
            if held and held.name == item.name and held.skin == item.skin and held.amount < max_stack:
                count = min(remaining, max_stack-held.amount)
                held.amount += count
                remaining -= count
                modified.add(slot)
                if not remaining:
                    break
        for slot in range(30):
            if not remaining:
                break
            if slot not in self.slots:
                count = min(remaining, max_stack)
                self.slots[slot] = replace(item, amount=count)
                remaining -= count
                modified.add(slot)
        for slot in sorted(modified):
            self.update_slot(slot)
        received = item.amount-remaining
        if received and self.server.world and item.name in self.server.world.items:
            self.send(self.rpc('Oxide.PlayerInventory', 'TargetPickupNotice', self.server.world.items[item.name]['id'], received))
        return remaining

    def slot_id(self, container, index):
        sizes = self.server.containers
        # Нормализация регистра и удаление пробелов для совместимости с клиентом
        clean_container = container.lower().replace(" ", "")
        normalized = next((k for k in sizes if k.lower().replace(" ", "") == clean_container), None)
        
        if normalized is None:
            raise ProtocolError(f'unknown item container {container!r}')
            
        offset, size = sizes[normalized]
        if offset and offset <= index < offset + size:
            return index
        if not 0 <= index < size:
            raise ProtocolError('slot index out of range')
        return offset + index

    async def resolve_real_name(self, ticket):
        """Настоящий ник игрока из PlayFab (DisplayName). Свой ник через /name важнее."""
        if self.account in self.server.names:
            return
        real = await self.server.playfab_display_name(ticket)
        if not real:
            real = await self.server.playfab_admin_display_name(self.account)
        if not real:
            return
        real = clean_text(real, 24)
        if not real:
            return
        if real != self.name:
            self.server.set_nickname(self.account, real)   # cache the account nickname in names.json
        if real == self.name or self.writer.is_closing():
            return
        LOG.info('NAME resolved netId=%s %r -> %r', self.net_id, self.name, real)
        self.name = real
        if getattr(self, '_ac_normal_login_restore', False) and self.is_dev and not self.ac_normal:
            self.set_ac_normal(True)
            LOG.warning('ACNORMAL restored on reconnect netId=%s account=%s', self.net_id, self.account)
        self.refresh_name()      # метка с ником и тегами над головой у остальных игроков

    async def handle(self, raw):
        reader = Reader(raw)
        ident, = reader.unpack('H')
        name = MESSAGES.get(ident, f'unknown:{ident}')
        self._packet_label = name
        if name == 'Mirror.NetworkPingMessage':
            local, predicted = reader.unpack('2d')
            reader.done()
            if not all(math.isfinite(x) for x in (local, predicted)):
                raise ProtocolError('invalid ping timestamp')
            now = self.server.now()
            pong = message('Mirror.NetworkPongMessage', struct.pack('<3d', local, now - local, now - predicted))
            # Пинг — контроль задержки: отправляем ответ перед обычной очередью
            # снапшотов, иначе измерение превращается в задержку очереди клиента.
            self.send_priority(pong)
            return
        if name == 'Mirror.TimeSnapshotMessage':
            reader.done()
            return
        if self.authenticated and not self.spawned:
            LOG.info('PRESPAWN netId=%s получено %s (%s байт)', self.net_id, name, reader.remaining)
        if name == 'LoginMsg':
            if self.authenticated:
                raise ProtocolError('duplicate LoginMsg')

            account = reader.string()
            ticket = reader.string()
            version = reader.integer() if reader.remaining > 0 else 0

            requested_version = os.environ.get('REVOKED_CLIENT_VERSION')
            if requested_version:
                values = [v.strip() for v in requested_version.split(',')]
                if not values or any(not v.isdecimal() for v in values):
                    raise ProtocolError('invalid required client version configuration')
                required_version = tuple(map(int,values)) if len(values)>1 else int(values[0])
            else:
                required_version = client_vers
            if requested_version and client_vers is not None:
                cfg = client_vers if isinstance(client_vers, (tuple, list, set)) else (client_vers,)
                required_version = tuple(sorted(set(cfg) | set(required_version if isinstance(required_version, tuple) else (required_version,))))
            if required_version is not None:
                allowed = required_version if isinstance(required_version, (tuple, list, set)) else (required_version,)
                if version not in allowed:
                    LOG.info('LOGIN rejected: client version=%s allowed=%s account=%s', version, allowed, account)
                    raise ProtocolError(CLIENT_VERS_MSG)

            if len(account.encode('utf-8')) > 128:
                raise ProtocolError('account too long')
            self.ip = (self.writer.get_extra_info('peername') or ('',))[0]
            # 1) Быстрый отказ по заявленному аккаунту (до сетевых запросов)
            if account and account not in ADMIN_ACCOUNTS and self.server.ban_reason(account):
                left = self.server.ban_left(account)
                when = 'бан навсегда' if left is None else f'до разбана: {self.server.fmt_span(left)}'
                LOG.info('BANNED login rejected account=%s', account)
                raise ProtocolError(f'banned: {self.server.ban_reason(account)} ({when})')
            # 2) Настоящий аккаунт - из PlayFab по билету (а не со слов клиента) + все его устройства/привязки
            verified, self.device_ids = await self.server.login_identity(account, ticket)
            if self.writer.is_closing() or self._closing:
                return
            self.account = verified or f'local-{self.net_id}'
            self._verified_playfab_account = verified
            self._ac_normal_login_restore = verified in self.server.__dict__.setdefault('_acnormal_accounts', set())
            self.server.__dict__.setdefault('_privileges', self.server.load_privileges())
            if len(self.account.encode('utf-8')) > 128:
                raise ProtocolError('account too long')
            access = self.server.access_config()
            if access['mode'] in ('allowlist', 'testers') and self.account not in ADMIN_ACCOUNTS and self.account not in access['creators'] and self.account not in access['testers']:
                LOG.info('LOGIN rejected by allowlist account=%s', self.account)
                raise ProtocolError('server is private: creator/tester access required')
            # 3) Ban only the authenticated, explicitly banned account.
            if self.account not in ADMIN_ACCOUNTS:
                hit = self.server.ban_find(self.account, self.ip, self.device_ids)
                if hit is not None:
                    origin, entry = hit
                    why = (entry.get('reason') if isinstance(entry, dict) else str(entry)) or 'бан'
                    LOG.warning('BANNED login rejected account=%s by=%s ip=%s devices=%s', self.account, origin, self.ip, self.device_ids)
                    raise ProtocolError(f'banned: {why} (аккаунт {origin})')
            # Private gate: let the client finish loading its scene, but do not
            # register a playable player or reveal any world/network entities.
            from paid_access import denial
            self._private_gate_reason = await asyncio.to_thread(denial, self.server, self.account)
            if self._private_gate_reason:
                self._private_gate = True
                self._private_gate_started = time.monotonic()
                self.authenticated = True  # permits ReadyMessage after scene load
                self.kicked = True  # never save an uninitialized/quarantined session
                self.name = self.account
                # Remove from live session registry: no online count, no player
                # list, no chat, no snapshots, no other-player spawn broadcasts.
                if self.server.sessions.get(self.net_id) is self:
                    self.server.sessions.pop(self.net_id, None)
                self.send_priority(message('LoginSuccessMsg'), message('Mirror.SceneMessage',
                                   string(MANIFEST['scene']) + b'\x00\x00'))
                asyncio.get_running_loop().call_later(18.0, self._private_gate_timeout)
                LOG.info('PRIVATE GATE scene loading netId=%s account=%s', self.net_id, self.account)
                return
            self.server.ident_record(self.account, self.ip, self.device_ids)
            self.name = self.account
            self.authenticated = True
            self.server.kick_duplicates(self)      # старое соединение этого аккаунта = призрак-двойник
            self.server.store.restore(self)
            from mode_profile import grant_fun_progress
            grant_fun_progress(self)
            if self.account in ADMIN_ACCOUNTS and not self.is_admin:
                self.server.set_tag(self.account, 'Admin')
                self.admin, self.tag = True, 'Admin'
            if self.account in MEDIA_ADMIN_ACCOUNTS:
                self.admin, self.tag = True, MEDIA_ADMIN_LABEL
            if self.server.wipe_seen.get(self.account, 0) != self.server.wipe_id:
                if not self.is_admin:
                    self.wipe_player()
                self.server.wipe_seen[self.account] = self.server.wipe_id
                self.server.save_wipe()
            if self.role == 'media' and not getattr(self, 'ac_normal', False):
                self.admin, self.tag = True, MEDIA_ADMIN_LABEL
            LOG.info('ADMIN check account=%s admin=%s tag=%r', self.account, self.is_admin, self.tag)
            # Админ-режимы не переживают вход: сохранённый годмод давал "HP всегда 100 и урона нет"
            self.god_mode = False
            self.fly_mode = False
            self.noclip_mode = False
            self.speed_multiplier = 1.0
            self.invisible = False
            self._motion = None
            if self.health <= 0 or self.health > 100:
                self.health = 100.0
            # Нормальный ник вместо PlayFab-ID (меняется командой /name <ник>)
            self.name = self.server.nickname(self.account)
            asyncio.get_running_loop().create_task(self.resolve_real_name(ticket))
            self.sanitize_slots()
            self.server.update_server_info()
            LOG.info('LOGIN netId=%s version=%s name=%s (local development login)', self.net_id, version, self.name)

            self.send(message('LoginSuccessMsg'), message('Mirror.SceneMessage',
                      string(MANIFEST['scene']) + b'\x00\x00'))
            asyncio.get_running_loop().call_later(20.0, self._login_watchdog)
            return

        if not self.authenticated:
            raise ProtocolError('message before login: ' + name)
        if name == 'Mirror.ReadyMessage':
            reader.done()
            self.spawn()
        elif name == 'Mirror.AddPlayerMessage':
            reader.done()
            self.spawn()
        if getattr(self, '_private_gate', False):
            # No commands, inventory, movement, interactions or world access.
            # Only Ready/AddPlayer and protocol-level ping are accepted.
            return
        elif name == 'Mirror.CommandMessage':
            net_id = reader.uint()
            component = reader.take(1)[0]
            function, = reader.unpack('H')
            payload = reader.blob() or b''
            reader.done()
            if (self.spawned and getattr(self, 'in_vehicle', False)
                    and net_id == getattr(self, 'vehicle_id', None)):
                self.vehicle_command(component, function, payload)      # CmdCarMove/CmdHeliMove водителя
                return
            if self.spawned and net_id != self.net_id and net_id not in self.old_ids and self.server.world:
                late = self.server.world.entities.get(net_id)
                if late is not None and any(k in (late.prefab or '').lower() for k in VEHICLE_KEYS):
                    return          # запоздавший CmdCarMove/CmdHeliMove после выхода из техники: игнорируем, не отключаем
            if net_id in self.old_ids:
                # A late packet from a retired player object is harmless,
                # but must never be executed against the new player identity.
                return
            if net_id != self.net_id or not self.spawned:
                raise ProtocolError('command for unowned player')

            self.client_active = True
            spec = COMMANDS.get((component, function))
            if spec is not None:
                self._packet_label = spec['method']

            # Reject oversized command payloads before decoding or logging them.
            # Visual effects are server-owned: no client may request arbitrary
            # chop/blood/footstep particle broadcasts.
            if len(payload) > 8192:
                LOG.warning('FX_GUARD oversized command netId=%s component=%s hash=%s bytes=%s',
                            self.net_id, component, function, len(payload))
                return
            if spec is not None:
                effect_name = str(spec.get('method', '')).lower()
                if any(token in effect_name for token in (
                        'createchopfx', 'chopfx', 'bloodfx', 'createblood',
                        'footstepfx', 'createfootstep', 'spawnparticle',
                        'spawnfx', 'createeffect')):
                    LOG.warning('FX_GUARD rejected client effect netId=%s method=%s',
                                self.net_id, spec.get('method'))
                    return
            if spec is None:
                LOG.debug('UNKNOWN CMD%s component=%s hash=%s bytes=%s payload=%s',
                         ' [PlayerBuilder]' if component == COMPONENTS.get('PlayerBuilder') else '',
                         component, function, len(payload), payload[:32].hex())
                # Постройки: PlayerBuilder не попал в манифест RPC - обрабатываем сами
                if component == COMPONENTS.get('PlayerBuilder'):
                    self.builder_command(function, payload)
                    return
                # Фолбэк: мёртвый игрок шлёт неизвестную пустую команду PlayerManager/DeathHandler
                # (кнопка "Возродиться") - респавним.
                if self.dead and len(payload) <= 4 and component in (
                        COMPONENTS.get('PlayerManager'), COMPONENTS.get('PlayerDeathHandler')):
                    LOG.info('RESPAWN fallback via unknown cmd component=%s hash=%s', component, function)
                    self.respawn()
                return

            args = Reader(payload)
            values = [decode(args, field[0]) for field in spec['fields']]
            args.done()
            try:
                await self.command(spec, values)
            except ProtocolError as exc:
                LOG.warning('REJECTED ACTION %s args=%r: %s', spec['method'], values, exc)
            except Exception:       # ошибка в обработчике не должна рвать сессию клиента
                self.open_box = None
                LOG.exception('COMMAND FAILED netId=%s %s args=%r', self.net_id, spec['method'], values)
        else:
            LOG.info('UNHANDLED %s bytes=%s', name, reader.remaining)

    # ------------------------------------------------------------------
    # Бой: удары по ресурсам и игрокам
    # ------------------------------------------------------------------
    def start_fireworks(self, target, entity):
        """Запускает штатный Fireworks.RpcStartFireworks из client dump."""
        if math.dist(self.position, entity.position) > LOOT_REACH:
            self.admin_say('Слишком далеко')
            return True
        prefab = entity.prefab
        components = (self.server.world.pieces.get(prefab) or {}).get('components', [])
        try:
            component = [str(c).split('.')[-1] for c in components].index('Fireworks')
        except ValueError:
            return True
        signature = 'System.Void Oxide.Fireworks::RpcStartFireworks()'
        raw = message('Mirror.RpcMessage', varuint(target) + bytes([component])
                      + struct.pack('<H', stable_hash(signature) & 65535) + blob(b''))
        for observer in list(self.server.sessions.values()):
            if observer.spawned and target in observer.visible:
                observer.send(raw)
        LOG.info('FIREWORKS start by=%s target=%s', self.net_id, target)
        return True

    def set_vehicle_owner(self, target, owned):
        """Mirror.ChangeOwnerMessage: водитель получает authority на технику, иначе клиент не шлёт CmdCarMove/CmdHeliMove."""
        try:
            self.send(message('Mirror.ChangeOwnerMessage', varuint(target) + bytes([1 if owned else 0, 0])))
        except Exception:
            LOG.exception('VEHICLE ChangeOwnerMessage не отправлен')

    def enter_vehicle(self, target, entity):
        placed = self.server.__dict__.get('placed_at', {}).get(target)
        if placed is not None and time.time() - placed < 1.0:
            # у только что поставленной техники через ~1 с идёт пересоздание у клиента: сев раньше, игрок застревает в ней
            self.admin_say('Техника ещё устанавливается, подождите секунду')
            return True
        if math.dist(self.position, entity.position) > LOOT_REACH:
            self.admin_say('Слишком далеко от транспорта')
            return True
        owner = self.server.owners.get(target)
        if owner and owner != self.account:
            self.admin_say('Это не ваша техника: ездить может только тот, кто её поставил')
            return True
        drivers = self.server.__dict__.setdefault('vehicle_drivers', {})
        other = drivers.get(target)
        if (other is not None and other is not self and other in self.server.sessions.values()
                and getattr(other, 'vehicle_id', None) == target and not other.dead):
            self.admin_say('Техника занята')
            return True
        drivers[target] = self
        self.vehicle_id = target
        self.in_vehicle = True
        self._veh_logged = False
        self.send(self.rpc('Oxide.PlayerInteraction', 'RpcEnterVehicle', target),
                  self.rpc('Oxide.PlayerInteraction', 'RpcMountSeat', target))
        self.set_vehicle_owner(target, True)
        self._broadcast_vehicle_rpc(target, enter=True)
        self._broadcast_seat_state(True)
        for delay in (0.4, 1.2):          # повтор: у наблюдателя объект техники/игрока мог ещё не появиться
            asyncio.get_running_loop().call_later(
                delay, lambda t=target: getattr(self, 'in_vehicle', False) and getattr(self, 'vehicle_id', None) == t
                and self._broadcast_seat_state(True))
        # клиент мог ещё пересоздавать технику (refresh через 1 с после установки) и потерять authority - повторяем
        loop = asyncio.get_running_loop()
        for delay in (0.3, 1.0, 2.5):
            loop.call_later(delay, self._resend_vehicle_owner, target)
        LOG.info('VEHICLE enter player=%s vehicle=%s', self.net_id, target)
        return True

    def _broadcast_seat_state(self, seated, vehicle=None):
        """SyncVar PlayerManager (по манифесту): vehicleID(бит 2), seatID(бит 3), inVehicle(7), onSeat(8).
        По ним остальные клиенты сажают копию игрока на место водителя."""
        try:
            flag = 1 if seated else 0
            vid = int(vehicle if vehicle is not None else (getattr(self, 'vehicle_id', 0) or 0)) if seated else 0
            sid = int(globals().get('DRIVER_SEAT_ID', 0)) if seated else 0
            data = (struct.pack('<Q', 0) + varuint((1 << 2) | (1 << 3) | (1 << 7) | (1 << 8))
                    + varuint(vid) + varuint(sid) + bytes([flag, flag]))
            payload = varuint(1 << COMPONENTS['PlayerManager']) + bytes([len(data)]) + data
            raw = message('Mirror.EntityStateMessage', varuint(self.net_id) + blob(payload))
            for o in list(self.server.sessions.values()):
                if o is not self and o.spawned and not o.respawning and not o.writer.is_closing():
                    o.send(raw)
        except Exception:
            LOG.exception('VEHICLE: поза сидя не отправлена')

    def _broadcast_vehicle_rpc(self, target, enter, pos=None):
        """Остальные клиенты должны видеть водителя в технике (иначе техника летит сама, а игрок стоит рядом)."""
        try:
            if enter:
                msgs = (self.rpc('Oxide.PlayerInteraction', 'RpcEnterVehicle', target),
                        self.rpc('Oxide.PlayerInteraction', 'RpcMountSeat', target))
            else:
                msgs = (self.rpc('Oxide.PlayerManager', 'RpcExitVehicle', pos, (0.0, 0.0, 0.0)),)
            for o in list(self.server.sessions.values()):
                if o is not self and o.spawned and not o.respawning and not o.writer.is_closing() \
                        and self.net_id in o.visible and (not enter or target in o.visible):
                    o.send(*msgs)
        except Exception:
            LOG.exception('VEHICLE rpc для остальных не отправлен')

    def _resend_vehicle_owner(self, target):
        if getattr(self, 'in_vehicle', False) and getattr(self, 'vehicle_id', None) == target \
                and self.spawned and not getattr(self, '_veh_logged', False):
            if target in self.visible:
                self.set_vehicle_owner(target, True)

    def exit_vehicle(self):
        if not getattr(self, 'in_vehicle', False):
            return True
        vid = getattr(self, 'vehicle_id', 0)
        entity = self.server.world.entities.get(vid) if self.server.world else None
        pos = entity.position if entity else self.position
        self.in_vehicle = False
        self.vehicle_id = None
        drivers = self.server.__dict__.get('vehicle_drivers', {})
        if drivers.get(vid) is self:
            drivers.pop(vid, None)
        self.set_vehicle_owner(vid, False)
        self.position = (pos[0], pos[1] + 1.0, pos[2])
        self.send(self.rpc('Oxide.PlayerManager', 'RpcExitVehicle', self.position, (0.0, 0.0, 0.0)))
        self._broadcast_seat_state(False)
        self._broadcast_vehicle_rpc(vid, enter=False, pos=self.position)
        LOG.info('VEHICLE exit player=%s position=%s', self.net_id, self.position)
        if entity is not None:
            self.server.vehicle_fall(entity)
        return True

    def vehicle_command(self, component, function, payload):
        """Команды водителя: CarMove (10 float) / HeliMove (11 float). Двигаем технику и рассылаем остальным RpcCarMove/RpcHeliMove."""
        entity = self.server.world.entities.get(self.vehicle_id) if self.server.world else None
        if entity is None:
            return
        found = None
        for ns in ('', 'Oxide.'):       # namespace класса в дампе не виден: подходящий находим по хешу
            for cmd, rpc, arg, size in (('CmdCarMove', 'RpcCarMove', 'CarMove', 40),
                                        ('CmdHeliMove', 'RpcHeliMove', 'HeliMove', 44)):
                if stable_hash(f'System.Void {ns}VehicleManager::{cmd}({arg})') & 0xFFFF == function:
                    found = (ns, rpc, arg, size)
                    break
            if found:
                break
        if found is None or len(payload) != found[3]:
            if not getattr(self, '_veh_logged', False):
                self._veh_logged = True
                LOG.info('VEHICLE неизвестная команда водителя component=%s hash=%s bytes=%s payload=%s',
                         component, function, len(payload), payload.hex())
            return
        vals = struct.unpack('<%df' % (found[3] // 4), payload)
        if not all(math.isfinite(v) and abs(v) < 1e5 for v in vals):
            return
        if not getattr(self, '_veh_logged', False):
            self._veh_logged = True
            LOG.info('VEHICLE drive player=%s vehicle=%s %s component=%s ns=%r', self.net_id, self.vehicle_id,
                     found[1], component, found[0])
        self.server.vehicle_move(self, entity, vals, found, component, payload)

    def interact(self, target, component=None):
        """Использование интерактивных объектов (верстак, наковальня и т.д.).
        Возвращает True, если объект обработан и подбирать его не нужно."""
        world = self.server.world
        entity = world.entities.get(target) if world else None
        if entity is None:
            return False
        from interaction_guard import access
        prefab = str(getattr(entity, 'prefab', '')).lower()
        reach = DOOR_REACH if ('door' in prefab or 'gate' in prefab) else LOOT_REACH
        if access(self, target, reach) is not None:
            return True
        if target in self.server.__dict__.get('pumpkin_ids', ()):
            return self.pick_pumpkin(target, entity)
        if target in self.server.special_ids and target not in self.server.boxes:
            return True              # поставленный заряд подобрать нельзя
        handler = getattr(world, 'interact', None)
        if handler and handler(self, target):
            return True
        text = ' '.join([self.server.piece_info.get(target, '')]
                        + [str(getattr(entity, attr, '')) for attr in ('prefab', 'name', 'kind')]).lower()
        if self.lock_denies(target):
            self.deny_locked(target)
            return True
        if 'gate' in text and 'cupboard' not in text and 'quarry' not in text:
            # ворота обрабатываем до общего разбора контейнеров: иначе префаб с 'box'/'storage' в имени открывал окно вместо створки
            LOG.info('GATE interact netId=%s target=%s kind=%s text=%s', self.net_id, target, getattr(entity, 'kind', ''), text[:120])
            return self.toggle_door(target)
        if 'fireworks' in text:
            return self.start_fireworks(target, entity)
        if any(k in text for k in ('copter', 'helicopter', 'buggy', 'vehicle')):
            return self.enter_vehicle(target, entity)
        kind = next((k for k in ('turret', 'guntrap', 'quarry', 'recycler', 'furnace', 'campfire', 'backpack', 'lootbag', 'loot_bag', 'duffel', 'box', 'chest',
                                 'storage', 'locker', 'stash', 'crate', 'cabinet', 'wardrobe', 'closet', 'dresser',
                                 'barrel')
                     if k in text), None)
        if 'quarry' in text:
            if self.donate_denied('quarry', 'пользоваться карьером'):
                return True
            if component == 1:
                return self.open_container(target, 'quarry')      # главный контейнер с добытым
            return self.open_quarry_fuel(target)                   # второй контейнер - топливо
        if kind and 'cupboard' in text:
            kind = None          # инструментальный шкаф - авторизация, не контейнер
        if kind:
            return self.open_container(target, kind)
        if any(key in text for key in ('workbench', 'research', 'techtree')):
            self.send(self.rpc('PlayerBlueprints', 'RpcUpdateTechTree', sorted(self.blueprints)),
                      self.rpc('PlayerBlueprints', 'RpcSetPurchasedItems', self.server.all_purchased()),
                      self.rpc('Oxide.PlayerInteraction', 'RpcShowTechTreeUI'))
            return True
        if 'anvil' in text:
            # AnvilGUI работает как контейнер (m_InputContainer/m_ResultContainer): окно открывает TargetSetContainer,
            # а RpcUpdateAnvilInfo без открытого окна роняет клиент - его не шлём, пока не известен формат items.
            box = self.server.boxes.setdefault(target, {'panel': ANVIL_PANEL, 'slots': {}, 'size': ANVIL_SLOTS})
            self.open_box = target
            self.last_container = target
            self.send(self.server.loot_set_message(self, ANVIL_PANEL, box, 0, ANVIL_SLOTS, target))
            LOG.info('CONTAINER open netId=%s panel=%s target=%s', self.net_id, ANVIL_PANEL, target)
            return True
        if 'cupboard' in text:
            accounts = self.server.cupboards.setdefault(target, set())
            accounts.add(self.account)
            comps = self.server.piece_comp_names(target)
            LOG.info('CUPBOARD interact netId=%s target=%s components=%s authorized=%s',
                     self.net_id, target, comps, len(accounts))
            self.cupboard_info(target)
            self.server.cupboard_update(target, False)
            opened = self.open_container(target, 'cupboard')
            return opened    # panelName='cupboard', m_Capacity - из Cupboard в манифесте
        if 'snow_machine' in text or 'snowmachine' in text:
            return self.server.toggle_snow_machine(target)
        if ('gate' in text and getattr(entity, 'kind', '') != 'piece') or (
                'door' in text and 'doorway' not in text and getattr(entity, 'kind', '') == 'piece'):   # ворота - deployable, не piece
            return self.toggle_door(target)
        if ('door' in text and 'doorway' not in text or 'gate' in text) and getattr(entity, 'kind', '') == 'piece':
            return self.toggle_door(target)
        if getattr(entity, 'kind', '') == 'piece':
            return True  # детали построек не подбираем
        return False

    def open_quarry_fuel(self, target):
        """Бак топлива карьера: отдельное окно loot (QUARRY_FUEL_SLOTS слотов), класть можно только топливо."""
        denied = self.box_access(target)
        if denied:
            self.open_box = None
            if denied == 'far':
                self.admin_say('Слишком далеко от контейнера')
            return True
        server = self.server
        key = QUARRY_FUEL_BASE + target
        box = server.boxes.setdefault(key, {'panel': 'loot', 'slots': {}, 'size': QUARRY_FUEL_SLOTS, 'only': QUARRY_FUEL_KEY})
        box['only'] = QUARRY_FUEL_KEY
        box['size'] = QUARRY_FUEL_SLOTS
        offset = server.containers.get(box['panel'], (0, box['size']))[0]
        self.open_box = key
        self.last_container = key
        self.send(server.loot_set_message(self, box['panel'], box, offset, box['size'], target))
        LOG.info('CONTAINER open quarry fuel netId=%s target=%s', self.net_id, target)
        return True

    # --- Замки (дверь, ящики, шкафы-контейнеры) ---------------------------
    LOCKABLE_KEYS = ('gate', 'door', 'box', 'chest', 'storage', 'locker', 'stash', 'crate', 'cabinet',
                     'wardrobe', 'closet', 'dresser', 'cupboard')

    @staticmethod
    def is_lock_item(name):
        n = (name or '').lower().replace('locker', '')
        return 'lock' in n and 'block' not in n

    def lockable_text(self, target):
        world = self.server.world
        entity = world.entities.get(target) if world else None
        if entity is None or target in self.server.special_ids:      # ящики в зонах и рюкзаки не запираются
            return None
        text = ' '.join([self.server.piece_info.get(target, '')]
                        + [str(getattr(entity, attr, '')) for attr in ('prefab', 'name', 'kind')]).lower()
        if 'doorway' in text and 'door_' not in text.replace('doorway', ''):
            return None
        return text if any(k in text for k in self.LOCKABLE_KEYS) else None

    def nearest_lockable(self, target, position):
        world = self.server.world
        if target and self.lockable_text(target) and target not in self.server.locks:
            return target
        best, best_d = None, 4.0
        for nid, e in list(world.entities.items()):
            if nid in self.server.locks or not self.lockable_text(nid):
                continue
            d = math.dist(e.position, position)
            if d < best_d:
                best, best_d = nid, d
        return best

    def lock_denies(self, target):
        lock = self.server.locks.get(target)
        if not lock or not lock.get('locked'):
            return False
        return self.account != lock['owner'] and self.account not in lock.get('auth', [])

    def place_lock(self, item_name, position, target):
        say = self.admin_say
        if math.dist(self.position, position) > 12:
            position = self.position
        found = self.nearest_lockable(target, position)
        from interaction_guard import access
        if found is None or access(self, found, LOOT_REACH) is not None:
            say('Замок: рядом нет двери/ящика без замка')
            return False
        self.server.locks[found] = {'owner': self.account, 'item': item_name,
                                    'code': None, 'locked': True, 'auth': [self.account]}
        LOG.info('LOCK placed netId=%s item=%s owner=%s', found, item_name, self.account)
        self.server.send_lock_visual(found, self.server.locks[found], mount_first=True)
        say('Замок поставлен')
        if 'code' in item_name.lower():
            self.show_keypad(found)      # владелец сразу задаёт код
        return True

    def keypad_fallback_target(self):
        server = self.server
        last = getattr(self, '_last_denied', None)
        world = server.world
        if last in server.locks and world and last in world.entities \
                and math.dist(self.position, world.entities[last].position) < 10.0:
            return last
        best, best_d = None, 6.0
        for nid, lock in list(server.locks.items()):
            e = world.entities.get(nid) if world else None
            if e is None or lock.get('code') is None or self.account in lock.get('auth', []) \
                    or self.account == lock.get('owner'):
                continue
            d = math.dist(self.position, e.position)
            if d < best_d:
                best, best_d = nid, d
        return best

    def show_keypad(self, target):
        """CmdEnterLockCode несёт только строку кода, поэтому цель запоминаем здесь."""
        self.lock_target = target
        self.send(self.rpc('Oxide.PlayerInteraction', 'RpcShowKeypadUI'))

    def deny_locked(self, target):
        """Дверь/ящик заперты, а доступа нет."""
        lock = self.server.locks.get(target) or {}
        now = time.monotonic()
        self._last_denied = target            # запоминаем всегда: по нему найдём ящик, если клавиатуру открыли без нас
        if now - self._deny_last.get(target, -100.0) < 0.8:      # клиент шлёт команду пачкой
            return
        self._deny_last[target] = now
        if lock.get('code') is not None:
            self.admin_say('Заперто на кодовый замок')
            self.show_keypad(target)
        else:
            self.admin_say('Заперто на ключ')

    def attach_lock_from_hand(self, target, anywhere=False):
        """Замок в руках (или, при anywhere, в любом слоте) + использование по двери или ящику."""
        server = self.server
        slot, item = 24 + self.selected, self.selected_item()
        if (item is None or not self.is_lock_item(item.name)) and anywhere:
            slot, item = next(((sl, it) for sl, it in sorted(self.slots.items())
                               if sl < 30 and self.is_lock_item(it.name)), (None, None))
        if item is None or not self.is_lock_item(item.name):
            return False
        if target in server.locks or not self.lockable_text(target):
            return False
        entity = server.world.entities.get(target) if server.world else None
        if entity is None or math.dist(self.position, entity.position) > 6.0:
            return False
        if not self.place_lock(item.name, tuple(entity.position), target):
            return False
        item.amount -= 1
        if item.amount <= 0:
            self.slots.pop(slot, None)
        self.update_slot(slot)
        self.equip_visual()
        return True

    def cupboard_lock_state(self, target, locked):
        lock = self.server.locks.get(target)
        if lock is None or bool(lock.get('locked')) == locked:
            return
        lock['locked'] = locked
        self.server.send_lock_visual(target, lock)

    def lock_command(self, method, values):
        LOG.info('LOCK cmd netId=%s %s', self.net_id, method)
        server = self.server
        if method == 'CmdKeylock':
            target = int(values[0]) if values else 0
            from interaction_guard import access
            if access(self, target, DOOR_REACH) is not None:
                return
            lockable = self.lockable_text(target)
            if not lockable and target not in server.locks:
                return
            lock = server.locks.get(target)
            item = self.slots.get(24 + self.selected) if self.selected >= 0 else None
            held = item.name if item else ''
            if lock is None:
                # иконка ключа: ставим замок из руки или из любого слота инвентаря;
                # дверь при этом больше не открываем/закрываем
                if not self.attach_lock_from_hand(target, anywhere=True):
                    self.admin_say('Нет замка в инвентаре (скрафтите keylock/codelock)')
                return
            if self.lock_denies(target):
                if lock.get('code') is not None:
                    self.show_keypad(target)         # чужой кодовый замок: ввод кода
                else:
                    self.admin_say('Заперто на ключ')
            elif lock['code'] is None and 'code' in lock.get('item', '').lower():
                self.show_keypad(target)             # владелец ещё не задал код
            else:
                lock['locked'] = not lock.get('locked')   # владелец/авторизован: кнопка замка запирает/отпирает
                self.admin_say('Замок закрыт' if lock['locked'] else 'Замок открыт')
                LOG.info('LOCK toggle netId=%s locked=%s by=%s', target, lock['locked'], self.net_id)
                server.send_lock_visual(target, lock)
            return
        # CmdEnterLockCode(codeString)
        target = getattr(self, 'lock_target', None)
        lock = server.locks.get(target)
        if lock is None:
            # клавиатуру открыл сам клиент (или цель потеряна): берём последний отказ либо ближайший кодовый замок
            target = self.keypad_fallback_target()
            lock = server.locks.get(target)
            LOG.info('LOCK keypad fallback netId=%s target=%s', self.net_id, target)
        self.send(self.rpc('Oxide.PlayerInteraction', 'RpcHideKeypadUI'))
        from interaction_guard import access
        if lock is None or not values or access(self, target, DOOR_REACH) is not None:
            self.lock_target = None
            return
        code = str(values[0]).strip()
        if not code:
            return
        now = time.monotonic()
        if now < self._code_block_until:
            self.admin_say('Слишком много неверных кодов, подождите немного')
            return
        opened = False
        if lock['code'] is None and self.account == lock['owner']:
            lock['code'] = code
            lock['locked'] = True
            server.send_lock_visual(target, lock)
            self.admin_say(f'Код замка установлен: {code}')
        elif lock['code'] is not None and lock['code'] == code:
            if self.account not in lock['auth']:
                lock['auth'].append(self.account)
            server.send_lock_visual(target, lock, session=self)
            self.admin_say('Код верный, доступ открыт')
            self._code_fails = 0
            opened = True
        else:
            if now - getattr(self, '_code_fail_at', 0.0) > 60.0:
                self._code_fails = 0                  # старые промахи не копятся: раньше блок ловили и по редким ошибкам
            self._code_fail_at = now
            self._code_fails += 1
            if self._code_fails >= 5:
                self._code_fails = 0
                self._code_block_until = now + 10.0
            self.admin_say('Неверный код')
            self.lock_target = target                 # цель не теряем: можно сразу ввести код ещё раз
            return
        self.lock_target = None
        if opened:
            # клиент как раз закрывает клавиатуру (RpcHideKeypadUI) - окно ящика, открытое в тот же момент, он гасил:
            # поэтому большие ящики открывались «через раз». Открываем чуть позже.
            def open_later(t=target):
                try:
                    if self.spawned and not self.dead:
                        self.interact(t)
                except Exception:
                    LOG.exception('LOCK open after code failed netId=%s', t)
            asyncio.get_running_loop().call_later(0.3, open_later)

    def toggle_door(self, target):
        server = self.server
        now = time.monotonic()
        if now - server.door_last.get(target, -100.0) < DOOR_COOLDOWN:
            return True                       # клиент может слать команду пачкой
        entity = server.world.entities.get(target) if server.world else None
        from interaction_guard import access
        if access(self, target, DOOR_REACH) is not None or self.lock_denies(target):
            return True
        if entity is not None and math.dist(self.position, entity.position) > DOOR_REACH:
            LOG.info('DOOR too far netId=%s target=%s dist=%.1f reach=%.1f', self.net_id, target,
                     math.dist(self.position, entity.position), DOOR_REACH)
            return True
        server.door_last[target] = now
        opened = not server.doors.get(target, False)
        server.doors[target] = opened
        sent = server.send_door_state(target, opened)
        LOG.info('DOOR toggle netId=%s open=%s sent_to=%s', target, opened, sent)
        if entity is not None and 'gate' in (getattr(entity, 'prefab', '') or '').lower():
            self.send_gate_state(target, entity, opened)
        return True

    def send_gate_state(self, target, entity, opened):
        """Ворота: Door.RpcInteract(bool) напрямую, на индекс Door из манифеста + сдвиги GATE_DOOR_SHIFTS.
        Обычный send_door_state у ворот не двигает створку (индекс компонента Door у них отличается)."""
        world = self.server.world
        prefab = entity.prefab
        components = [str(c).split('.')[-1] for c in (world.pieces.get(prefab) or {}).get('components', [])]
        try:
            base = components.index('Door')
        except ValueError:
            LOG.info('GATE door: в компонентах %s нет Door: %s', prefab, components)
            return
        payload = blob(bytes([1 if opened else 0]))
        indexes = []
        for shift in GATE_DOOR_SHIFTS:
            idx = base + shift
            if idx not in indexes and 0 <= idx < 256:
                indexes.append(idx)
        observers = 0
        for obs in list(self.server.sessions.values()):
            if not obs.spawned or target not in obs.visible:
                continue
            observers += 1
            for idx in indexes:
                obs.send(message('Mirror.RpcMessage', varuint(target) + bytes([idx])
                                 + struct.pack('<H', DOOR_RPC_HASH) + payload))
        LOG.info('GATE door netId=%s open=%s manifest_idx=%s sent_idx=%s observers=%s components=%s',
                 target, opened, base, indexes, observers, components)

    # --- Тима (Oxide.PlayerTeam) ---------------------------------------------------------------
    def team_say(self, text):
        self.send(self.rpc('Oxide.PlayerManager', 'RpcSay', 'Server', text))

    def team_reply(self, ok, text):
        self.send(self.rpc('Oxide.PlayerTeam', 'RpcCreateTeamResponse', bool(ok), text))

    def team_sync(self):
        team = self.team
        if team and config.TEAM_SYNC_ON_JOIN:
            self.server.team_push(team)

    def team_create(self, name):
        srv = self.server
        name = (name or '').strip()
        if self.team:
            return self.team_reply(False, 'Вы уже состоите в команде')
        if not TEAM_NAME_RE.match(name):
            return self.team_reply(False, 'Название: 2-12 символов, буквы, цифры, пробел, - и _')
        key = name.lower()
        if key in srv.teams:
            return self.team_reply(False, 'Команда с таким названием уже существует')
        srv.teams[key] = {'name': name, 'leader': self.account, 'members': [self.account]}
        srv.team_of[self.account] = key
        srv.save_teams()
        LOG.info('TEAM created %r by %s', name, self.account)
        self.team_reply(True, f'Команда {name} создана')
        srv.team_push(srv.teams[key])
        self.refresh_name()

    def team_invite(self, pid):
        srv = self.server
        team = self.team
        if not team:
            return self.team_say('Вы не состоите в команде')
        if team['leader'] != self.account:
            return self.team_say('Приглашать может только лидер команды')
        target = srv.session_by_pid(pid)
        if target is None or target is self:
            return self.team_say('Игрок не найден')
        if target.team:
            return self.team_say(f'{target.name} уже состоит в команде')
        if len(team['members']) >= TEAM_MAX_MEMBERS:
            return self.team_say(f'Команда заполнена (максимум {TEAM_MAX_MEMBERS})')
        srv.team_invites[target.account] = (team['name'].lower(), time.monotonic() + TEAM_INVITE_TTL)
        target.send(target.rpc('Oxide.PlayerTeam', 'RpcSendTeamInvite', team['name']))
        self.team_say(f'Приглашение отправлено: {target.name}')
        LOG.info('TEAM invite %r %s -> %s', team['name'], self.account, target.account)

    def team_invitation(self, accept):
        srv = self.server
        invite = srv.team_invites.pop(self.account, None)
        if invite is None:
            return
        key, expires = invite
        team = srv.teams.get(key)
        leader = srv.session_by_pid(team['leader']) if team else None
        if not accept:
            if leader:
                leader.team_say(f'{self.name} отклонил приглашение')
            return
        if team is None or time.monotonic() > expires:
            return self.team_say('Приглашение устарело')
        if self.team:
            return self.team_say('Вы уже состоите в команде')
        if len(team['members']) >= TEAM_MAX_MEMBERS:
            return self.team_say('Команда заполнена')
        team['members'].append(self.account)
        srv.team_of[self.account] = key
        srv.save_teams()
        LOG.info('TEAM join %r %s', team['name'], self.account)
        srv.team_push(team)
        for acc in team['members']:
            member = srv.session_by_pid(acc)
            if member:
                member.refresh_name()
                if member is not self:
                    member.team_say(f'{self.name} вступил в команду')
        self.team_say(f'Вы вступили в команду {team["name"]}')

    def team_chat_command(self, args):
        sub = args[0].lower() if args else 'help'
        rest = args[1:]
        srv = self.server
        if sub in ('create', 'создать') and rest:
            self.team_create(' '.join(rest))
        elif sub in ('invite', 'пригласить') and rest:
            target = next((s for s in srv.sessions.values() if s.spawned and not s.kicked and
                           (rest[0].lower() in s.name.lower() or str(s.net_id) == rest[0])), None)
            if target is None:
                return self.team_say('Игрок не найден')
            self.team_invite(target.account)
            if target.account in srv.team_invites:
                target.team_say('Вас пригласили в команду. Напишите /team accept или /team decline')
        elif sub in ('accept', 'принять'):
            self.team_invitation(True)
        elif sub in ('decline', 'отклонить'):
            self.team_invitation(False)
        elif sub in ('leave', 'выйти'):
            if not self.team:
                return self.team_say('Вы не состоите в команде')
            srv.team_leave(self.account)
        elif sub in ('kick', 'выгнать') and rest:
            team = self.team
            if team:
                acc = next((a for a in team['members'] if rest[0].lower() in srv.member_name(a).lower()), None)
                if acc:
                    return self.team_kick(acc)
            self.team_say('Игрок не найден в вашей команде')
        elif sub in ('list', 'список', 'info'):
            team = self.team
            if not team:
                return self.team_say('Вы не состоите в команде')
            names = ', '.join(('* ' if a == team['leader'] else '') + srv.member_name(a) for a in team['members'])
            self.team_say(f"Команда {team['name']}: {names}")
        else:
            self.team_say('/team create <имя> | invite <игрок> | accept | decline | leave | kick <игрок> | list')

    def team_kick(self, pid):
        srv = self.server
        team = self.team
        if not team or team['leader'] != self.account:
            return self.team_say('Исключать может только лидер команды')
        target = next((acc for acc in team['members']
                       if acc == pid or (srv.session_by_pid(acc) and str(srv.session_by_pid(acc).net_id) == pid)), None)
        if target is None or target == self.account:
            return self.team_say('Игрок не найден в вашей команде')
        srv.team_leave(target, kicked=True)

    # --- Оружие: перезарядка и стрельба -------------------------------
    def mag_size(self, name):
        stats = self.server.items.get(name, {})
        for key in ('magazine', 'mag', 'clip', 'ammo_max', 'max_ammo'):
            if isinstance(stats.get(key), int) and stats[key] > 0:
                return stats[key]
        low = name.lower()
        if is_ammo_name(low):
            return 0
        return next((size for key, size in WEAPON_MAG if key in low), 0)

    def selected_item(self):
        return self.slots.get(24 + self.selected) if self.selected >= 0 else None

    def ammo_keys(self, weapon):
        low = weapon.lower()
        stats = self.server.items.get(weapon, {})
        for key in ('ammo_type', 'ammo_item', 'ammunition', 'ammo'):
            value = stats.get(key)
            if isinstance(value, str) and value:
                return (value.lower(),)
        return next((keys for k, keys in AMMO_FOR if k in low), AMMO_FALLBACK)

    def ammo_known(self, name):
        """Патроны можно использовать только изученные (админам - любые)."""
        return self.is_admin or name in self.blueprints

    def ammo_slots(self, weapon):
        """Слоты инвентаря (0-29) с подходящими ИЗУЧЕННЫМИ боеприпасами именно этого типа оружия."""
        keys = self.ammo_keys(weapon)
        found = []
        for slot in range(30):
            it = self.slots.get(slot)
            if not it or it.amount <= 0 or it.name == weapon or self.mag_size(it.name):
                continue                # само оружие и другие стволы - не патроны
            if not self.ammo_known(it.name):
                continue                # неизученные патроны перезарядить нельзя
            low = it.name.lower()
            if any(k == low or k in low for k in keys):
                found.append(slot)
        return found

    def take_ammo(self, weapon, need):
        """Списывает до need боеприпасов из инвентаря, возвращает сколько реально взято."""
        taken = 0
        for slot in self.ammo_slots(weapon):
            if taken >= need:
                break
            it = self.slots[slot]
            count = min(need - taken, it.amount)
            it.amount -= count
            taken += count
            if it.amount <= 0:
                del self.slots[slot]
            self.update_slot(slot)
        return taken

    def reload_weapon(self):
        item = self.selected_item()
        mag = self.mag_size(item.name) if item else 0
        if not mag:
            return
        slot = 24 + self.selected
        have = max(0, item.ammo)
        if have >= mag:
            self.update_properties(slot)
            return
        taken = self.take_ammo(item.name, mag - have)
        if taken <= 0:
            self.update_properties(slot)      # патронов нет: возвращаем клиенту прежнее значение
            self.admin_say(f'Нет патронов для {item.name}')
            LOG.info('RELOAD refused netId=%s item=%s: нет боеприпасов', self.net_id, item.name)
            return
        item.ammo = have + taken
        self.relay(self.rpc('PlayerWeapon', 'RpcReload'))
        # RpcUpdateSelectedItem ронял клиент (другая нумерация слотов) - шлём только проверенные сообщения
        self.update_slot(slot)
        self.update_properties(slot)
        LOG.info('RELOAD netId=%s item=%s ammo=%s (взято %s)', self.net_id, item.name, item.ammo, taken)

    def god_active(self, item):
        """Спец-оружие стреляет ракетами, пока не истекли игровые часы (счёт идёт, пока сервер работает)."""
        if item is None or item.god_left <= 0:
            return False
        srv = self.server
        now = srv.abs_game_hours()
        if item.god_run == srv.run_id:
            item.god_left -= max(0.0, now - item.god_t)
        item.god_t, item.god_run = now, srv.run_id
        if item.god_left <= 0:
            item.god_left = -1.0
            self.tell('Спец-оружие потеряло силу: игровое время вышло')
            return False
        return True

    def fire_weapon(self, method, values):
        # AUTHORITY GATE: every projectile and firearm must pass rate, ammo,
        # selected-weapon and command-flood checks BEFORE animation or damage.
        # Previously command dispatch called fire_weapon directly and skipped
        # combat_accept_fire entirely.
        if method not in ('CmdVerifyShot', 'CmdTryLaunch') or not values:
            return
        item = self.selected_item()
        if method == 'CmdTryLaunch':
            # Do not permit clients to spawn a rocket/arrow far from their body.
            try:
                origin = tuple(float(x) for x in values[1])
                valid_origin = (len(origin) == 3 and all(math.isfinite(x) for x in origin)
                                and math.dist(self.position, origin) <= 12.0)
            except (ValueError, TypeError, IndexError, OverflowError):
                valid_origin = False
            if not valid_origin:
                self.combat_reject('projectile_teleport')
                self._ac_combat_violation('projectile_teleport', None)
                return
        if not self.combat_accept_fire(method, item):
            return
        loaded = bool(item and item.ammo > 0)
        LOG.debug('FIRE netId=%s method=%s item=%s ammo=%s mag=%s', self.net_id, method,
                  item.name if item else None, item.ammo if item else None,
                  self.mag_size(item.name) if item else 0)
        if method == 'CmdVerifyShot' and item and self.mag_size(item.name) and not loaded:
            self.update_properties(24 + self.selected)   # пусто: возвращаем клиенту 0 патронов, урона нет
            return
        if item and item.ammo > 0:
            item.ammo -= 1
            self.update_properties(24 + self.selected)
            if 'spear' not in item.name.lower() and self.mag_size(item.name):
                if item.durability < 0:
                    item.durability = self.server.default_durability(item.name) or -1.0
                if item.durability > 0:
                    self.wear_tool(globals().get('GUN_WEAR', 1.0))   # оружие изнашивается и ломается (GUN_WEAR из config.py, иначе 1.0)
        self.relay(self.rpc('PlayerWeapon', 'RpcFireAnim'))
        if (method == 'CmdVerifyShot' and loaded and item and self.god_active(item)
                and re.search(r'(^|\.)ak(47)?($|\.)|assault', item.name.lower())):
            yaw = self.move['yRotation'] if self.move else 0.0     # /godaka: каждый патрон - ракета
            self.launch_rocket([0, [self.position[0], self.position[1] + 1.6, self.position[2]],
                                (self.look_angle or 0.0, yaw, 0.0)])
            return
        if method == 'CmdVerifyShot' and loaded and item:
            troll = self.troll_victim()
            if troll is not None:       # /troll: каждый выстрел - в голову ближайшему игроку, без дальности и преград
                dmg = next((d for k, d in GUN_DAMAGE if k in item.name.lower()), 40)
                gst = self.server.gameplay.get('tools', {}).get(item.name, {})
                dmg = gst.get('pvp_damage', gst.get('damage', dmg)) * GUN_DAMAGE_SCALE
                if not getattr(self, 'ac_self', False) or self.ac_hit(troll, True, True):     # /devach: античит проверяет и /troll
                    self.hit_player(troll, headshot=True, ranged=True, damage=dmg, force=True)
                return
        if method == 'CmdTryLaunch' and item:
            LOG.info('LAUNCH item=%s ammo=%s amount=%s euler=%s look=%s up_positive=%s', item.name, item.ammo,
                     item.amount, tuple(round(c, 1) for c in values[2]), self.look_angle,
                     AIM_PITCH_UP_POSITIVE)
            low = item.name.lower()
            fuse = next((f for k, f in THROWN_ITEMS if k in low), None)
            if fuse is not None:
                self.throw_explosive(item, values, fuse)
            elif 'spear' in low:
                self.throw_spear(item, values)
            elif loaded and self.god_active(item) and 'bow' in low:
                self.launch_rocket(values)         # /godbow: лук стреляет ракетами
            elif loaded and ('launcher' in low or 'rocket' in low):
                self.launch_rocket(values)
            elif loaded and 'bow' in low:          # лук и арбалет: стрела, без взрыва
                self.launch_arrow(item, values)
            elif loaded:
                LOG.info('LAUNCH ignored: нет логики снаряда для %s', item.name)
        if method == 'CmdVerifyShot' and not (values[1] and values[2] and self.server.resolve_player(values[2])):
            self._ac_streak = 0         # промах (или попадание не по игроку) обнуляет серию попаданий
        if method == 'CmdVerifyShot' and values[1] and values[2]:
            victim = self.server.resolve_player(values[2])
            if victim is None and values[2] in self.server.animals:
                gun = next((d for k, d in GUN_DAMAGE if item and k in item.name.lower()), 40)
                gstats = self.server.gameplay.get('tools', {}).get(item.name, {}) if item else {}
                self.hit_animal(values[2], ranged=True,
                                damage=gstats.get('pvp_damage', gstats.get('damage', gun)) * GUN_DAMAGE_SCALE)
            if victim is None and self.struct_target(values[2]) is not None:
                base = next((d for k, d in GUN_DAMAGE if item and k in item.name.lower()), 40)
                stats = self.server.gameplay.get('tools', {}).get(item.name, {}) if item else {}
                base = stats.get('pvp_damage', stats.get('damage', base)) * GUN_DAMAGE_SCALE
                self.hit_structure(values[2], self.gun_struct_damage(item), gun=True)
            if victim is not None and victim is not self:
                headshot = self.is_headshot(victim, values)
                damage = next((d for k, d in GUN_DAMAGE if item and k in item.name.lower()), 40)
                stats = self.server.gameplay.get('tools', {}).get(item.name, {}) if item else {}
                damage = stats.get('pvp_damage', stats.get('damage', damage)) * GUN_DAMAGE_SCALE
                LOG.info('SHOT hit player=%s hitbox=%s headshot=%s damage=%s', victim.net_id, values[3], headshot, damage)
                if self.ac_hit(victim, headshot, True):
                    self.hit_player(victim, headshot=headshot, ranged=True, damage=damage)

    # --- Хедшот ---------------------------------------------------------
    def is_headshot(self, victim, values):
        # values: weaponId, hit, targetId, hitboxId, vec1, vec2, frameCount.
        # v28/v29 из клиента не являются надёжными мировыми координатами на близкой
        # дистанции: прежняя проверка высоты ошибочно превращала попадание в корпус в хедшот.
        hitbox = values[3]
        LOG.debug('HITBOX shooter=%s victim=%s hitbox=%s head_ids=%s vec1=%s vec2=%s victim_pos=%s', self.net_id,
                 victim.net_id, hitbox, HEAD_HITBOXES, values[4] if len(values) > 4 else None,
                 values[5] if len(values) > 5 else None, tuple(round(c, 2) for c in victim.position))
        return hitbox in HEAD_HITBOXES

    # --- Взрывы: ракетница и C4 -----------------------------------------
    def zone_safe_at(self, pos):
        """Точка pos (x, y, z) внутри сейфзоны?"""
        world = self.server.world
        if not world:
            return False
        return any(zn['kind'] == 'safe' and math.hypot(pos[0] - zn['center'][0], pos[2] - zn['center'][1]) < zn['radius']
                   for zn in world.zones)

    def explode(self, pos, radius=ROCKET_RADIUS, damage=ROCKET_DAMAGE,
                struct_radius=ROCKET_STRUCT_RADIUS, piece_mult=ROCKET_PIECE_MULT, direct=None, splash=False,
                direct_player=None):
        server, world = self.server, self.server.world
        self.show_explosion(pos)
        self._blast_ctx = self.blast_context(pos, max(radius, struct_radius) + 4.0)
        try:
            return self._explode_inner(pos, radius, damage, struct_radius, piece_mult, direct, splash, server, world,
                                       direct_player=direct_player)
        finally:
            self._blast_ctx = None

    def profiled(self, label, fn, *args):
        """Вызывает fn(*args). При BLAST_PROFILE и времени >= BLAST_PROFILE_MIN пишет в лог топ функций по времени (cProfile)."""
        if not globals().get('BLAST_PROFILE'):
            return fn(*args)
        import cProfile, io, pstats
        pr = cProfile.Profile()
        t = time.perf_counter()
        try:
            pr.enable()
        except ValueError:                       # профилировщик уже включён выше по стеку
            return fn(*args)
        try:
            return fn(*args)
        finally:
            pr.disable()
            dt = time.perf_counter() - t
            if dt >= BLAST_PROFILE_MIN:
                buf = io.StringIO()
                pstats.Stats(pr, stream=buf).strip_dirs().sort_stats('cumulative').print_stats(14)
                LOG.warning('PROFILE SLOW %s %.3fs\n%s', label, dt, buf.getvalue())

    def _explode_inner(self, pos, radius, damage, struct_radius, piece_mult, direct, splash, server, world,
                       direct_player=None):
        # Сейфзона: ни ракета, ни C4 не наносят урон, если взрыв в сейфзоне, стрелок в сейфзоне
        # или жертва в сейфзоне (как в hit_player для обычного PvP)
        _t0 = time.perf_counter()
        _slow = []                                   # (prefab, секунд, снесена ли) - самые долгие вызовы damage_piece

        def dmg_piece(ent, value):
            if any(k in (getattr(ent, 'prefab', '') or '').lower() for k in VEHICLE_KEYS):
                value = VEHICLE_ROCKET_DAMAGE if rocket_rules else 1e9      # техника: ракета -200 HP, C4 ломает сразу
            _t = time.perf_counter()
            res = self.profiled('damage_piece ' + (getattr(ent, 'prefab', '') or '').split('/')[-1], server.damage_piece, ent, value, True)
            _dt = time.perf_counter() - _t
            if _dt >= 0.02:
                _slow.append(((getattr(ent, 'prefab', '') or '').split('/')[-1], round(_dt, 3), bool(res)))
            return res
        safe_blast = self.in_safe or self.zone_safe_at(pos)
        rocket_rules = piece_mult == ROCKET_PIECE_MULT and damage == ROCKET_DAMAGE   # только ракета, не C4
        for s in list(server.sessions.values()):
            if not s.spawned or s.dead:
                continue
            d = math.dist(s.position, pos)
            if d < radius:
                if self.blast_blocked(pos, (s.position[0], s.position[1] + 1.0, s.position[2])):
                    LOG.info('EXPLODE BLOCKED wall victim=%s', s.net_id)
                    continue
                if safe_blast or s.in_safe or self.zone_safe_at(s.position):
                    LOG.info('EXPLODE BLOCKED safezone victim=%s dist=%.1f', s.net_id, d)
                    continue
                dmg = damage * (1.0 - d / radius) * (1.0 - s.equipment_defense() / 100.0)
                if rocket_rules:
                    if direct_player is not None and s is direct_player:
                        dmg = max(s.health, 1000.0)          # прямое попадание ракеты: мгновенная смерть
                    elif d <= ROCKET_DIRECT_RADIUS:
                        dmg = max(s.health, 1000.0)          # точное попадание: смерть в любой броне
                    elif d > ROCKET_FAR_DISTANCE:
                        dmg = ROCKET_FAR_DAMAGE * max(0.0, (radius - d) / max(radius - ROCKET_FAR_DISTANCE, 0.1))
                    else:
                        dmg = ROCKET_FAR_DAMAGE
                    if dmg <= 0:
                        continue
                LOG.info('EXPLODE victim=%s dist=%.1f dmg=%.1f', s.net_id, d, dmg)
                s.take_damage(dmg, self.name, killer=self.name, weapon='explosion', distance=d)
        _t_players = time.perf_counter() - _t0
        destroyed = 0
        if world and direct is None and piece_mult == C4_PIECE_MULT:
            direct = self.c4_target_piece(pos)       # деталь, к которой прилип C4, получает полный урон
        if world:
            if direct is not None and direct.net_id in world.entities and direct.net_id not in server.special_ids:
                if not (SAFE_ZONE_PROTECTS_PIECES and (safe_blast or self.zone_safe_at(direct.position))):
                    if dmg_piece(direct, damage * piece_mult):    # основной урон - туда, куда попали
                        destroyed += 1
            for e in list(world.entities.values()):
                is_quarry = 'quarry' in (e.prefab or '').lower()
                if (e.kind != 'piece' and not is_quarry) or e.net_id in server.special_ids or e is direct:
                    continue
                d = math.dist(e.position, pos)
                if d < (max(struct_radius, 6.0) if is_quarry else struct_radius):
                    aim_pt = e.position
                    if any(k in (e.prefab or '').lower() for k in ('wall', 'door', 'window')):
                        aim_pt = (e.position[0], e.position[1] + 1.2, e.position[2])   # центр стены, а не её низ (низ закрывает фундамент)
                    if self.blast_blocked(pos, aim_pt, ignore=e.net_id):
                        continue
                    if SAFE_ZONE_PROTECTS_PIECES and (safe_blast or self.zone_safe_at(e.position)):
                        continue
                    dmg = random.uniform(50.0, 80.0) if splash else damage * piece_mult * (1.0 - 0.5 * d / struct_radius)
                    if is_quarry:
                        dmg = QUARRY_ROCKET_DAMAGE if rocket_rules else QUARRY_C4_DAMAGE   # ракета 200, C4 400 фиксированно
                    if dmg_piece(e, dmg):
                        destroyed += 1
        _total = time.perf_counter() - _t0
        LOG.info('EXPLODE by=%s at=%s radius=%s destroyed_pieces=%s', self.name,
                 tuple(round(v, 1) for v in pos), radius, destroyed)
        if _total >= BLAST_LOG_SLOW:
            LOG.warning('EXPLODE SLOW total=%.3fs players=%.3fs pieces=%.3fs slow_damage_piece=%s',
                        _total, _t_players, _total - _t_players, _slow[:8])

    def c4_target_piece(self, pos):
        world, server = self.server.world, self.server
        best, best_d = None, 1.2
        for e in world.entities.values():
            if e.kind != 'piece' or e.net_id in server.special_ids:
                continue
            if not any(k in (e.prefab or '').lower() for k in ('wall', 'door', 'window', 'floor', 'foundation', 'ceiling')):
                continue
            dy = pos[1] - e.position[1]
            if dy < -0.3 or dy > 3.5:
                continue
            d = math.hypot(e.position[0] - pos[0], e.position[2] - pos[2])
            if d < best_d:
                best, best_d = e, d
        return best

    def blast_context(self, src, reach):
        """Преграды (стены/полы/двери) в радиусе reach от точки src: [(entity, prefab_lower, yaw)]. Считается один раз на взрыв."""
        world, server = self.server.world, self.server
        if world is None:
            return []
        # Не сканируем весь resource_world (тысячи деревьев/камней) на каждый выстрел.
        # World.cells — сетка 100 м; выбираем только клетки вокруг луча.
        built = {b['id']: b.get('yaw', 0.0) for b in server.built}
        out = []
        cell_size = 100.0
        min_x, max_x = int((src[0] - reach) // cell_size), int((src[0] + reach) // cell_size)
        min_z, max_z = int((src[2] - reach) // cell_size), int((src[2] + reach) // cell_size)
        for gx in range(min_x, max_x + 1):
            for gz in range(min_z, max_z + 1):
                for net_id in tuple(world.cells.get((gx, gz), ())):
                    e = world.entities.get(net_id)
                    if e is None or e.kind != 'piece' or e.net_id in server.special_ids:
                        continue
                    yaw = built.get(e.net_id)
                    if yaw is None:
                        continue
                    if abs(e.position[0] - src[0]) > reach or abs(e.position[2] - src[2]) > reach:
                        continue
                    low = (getattr(e, 'prefab', '') or server.piece_info.get(e.net_id, '')).lower()
                    if not any(k in low for k in ('wall', 'floor', 'foundation', 'ceiling', 'roof', 'door')):
                        continue
                    if 'doorway' in low or 'window' in low:
                        continue
                    out.append((e, low, yaw))
        return out

    def blast_blocked(self, src, dst, ignore=None):
        """Луч от центра взрыва к цели пересекает стену/пол/дверь (не проём и не окно)? Тогда урона нет."""
        world = self.server.world
        if world is None:
            return False
        dist = math.dist(src, dst)
        if dist < 0.8:
            return False
        # Explosive splash cannot ignore hills or travel through the terrain.
        from combat_visibility import terrain_between
        if terrain_between(world, src, dst):
            return True
        ctx = getattr(self, '_blast_ctx', None)
        if ctx is None:
            ctx = self.blast_context(src, dist + 4.0)
        mid = [(src[i] + dst[i]) / 2 for i in range(3)]
        blockers = [(e, low, yaw) for e, low, yaw in ctx
                    if e.net_id != ignore and e.net_id in world.entities and math.dist(e.position, mid) < dist / 2 + 3.0]
        if not blockers:
            return False
        steps = max(2, int(dist / BLAST_RAY_STEP))
        for n in range(1, steps):
            t = n / steps
            if t * dist < 0.35 or (1 - t) * dist < 0.35:
                continue                      # заряд стоит вплотную к своей стене
            q = [src[i] + (dst[i] - src[i]) * t for i in range(3)]
            for e, low, yaw in blockers:
                if self.piece_touched(e, low, q, 2.0, yaw):
                    return True
        return False

    def aim_direction(self, euler):
        """Единичный вектор прицела из (pitch, yaw, roll) клиента в градусах."""
        pitch = (euler[0] + 180.0) % 360.0 - 180.0       # 352 -> -8
        pitch_r, yaw_r = math.radians(pitch), math.radians(euler[1])
        vertical = math.sin(pitch_r) if AIM_PITCH_UP_POSITIVE else -math.sin(pitch_r)
        flat = math.cos(pitch_r)
        return (math.sin(yaw_r) * flat, vertical, math.cos(yaw_r) * flat)

    def simulate_flight(self, pos, euler, speed, gravity, hit_players=True,
                        piece_radius=ROCKET_HIT_RADIUS, player_radius=1.3, max_time=ROCKET_MAX_TIME,
                        solids_always=False, sample=0.1, shape_scale=1.0, player_capsule=False):
        """Возвращает (точка, время). Что задето - в self._flight_hit: ('player', сессия),
        ('piece', деталь) или None (земля/дерево/таймаут). self._flight_end: 'terrain'|'player'|'solid'|
        'piece'|'timeout'. self._flight_surface - точка на поверхности препятствия (последняя свободная
        точка, уточнённая бисекцией): туда прилипает C4."""
        direction = self.aim_direction(euler)
        self._flight_hit = None
        self._flight_end = 'timeout'
        world = self.server.world
        terrain = getattr(world, 'terrain', None) if world else None
        info = self.server.piece_info
        built_ids = {b['id'] for b in self.server.built}
        yaws = {b['id']: b.get('yaw', 0.0) for b in self.server.built}
        start = tuple(pos)
        straight = gravity <= 0.01
        # Ящики зон хранятся в special_ids (не гниют и т.д.), но снаряды должны их задевать.
        crate_ids = set(getattr(self.server, 'crate_meta', {}).keys())
        pieces = [e for e in world.entities.values()
                  if (e.kind == 'piece' or e.net_id in crate_ids)
                  and (e.net_id not in self.server.special_ids or e.net_id in crate_ids)] if world else []
        # Область, где вообще может оказаться снаряд: луч (прямой полёт) или круг дальности (баллистика)
        far = speed * max_time
        end = [start[i] + direction[i] * far for i in range(3)]
        seg = [end[i] - start[i] for i in range(3)]
        seg2 = sum(c * c for c in seg) or 1.0
        reach = far if straight else min(far, speed * speed / max(gravity, 0.01) * 1.2 + 30.0)

        def near_path(position, corridor):
            if straight:
                rel = [position[i] - start[i] for i in range(3)]
                k = max(0.0, min(1.0, sum(rel[i] * seg[i] for i in range(3)) / seg2))
                return math.dist(position, [start[i] + seg[i] * k for i in range(3)]) < corridor
            return math.hypot(position[0] - start[0], position[2] - start[2]) < reach + corridor

        # Объекты карты (город, заправки) могут быть большими - берём широкий коридор вокруг луча
        pieces = [e for e in pieces if near_path(e.position, 5.0 if e.net_id in built_ids else 14.0)]
        # Index projectile candidates once per throw. A ballistic flight used to
        # test every nearby building at EVERY 0.2m step, which blocked asyncio
        # for hundreds of milliseconds on large bases.
        flight_cell = 12.0
        piece_cells = {}
        for entity in pieces:
            ex, _, ez = entity.position
            key = (math.floor(ex / flight_cell), math.floor(ez / flight_cell))
            piece_cells.setdefault(key, []).append(entity)

        def nearby_pieces(point):
            gx = math.floor(point[0] / flight_cell)
            gz = math.floor(point[2] / flight_cell)
            # 24m conservative margin for wide map props and rotated pieces.
            for ix in range(gx - 2, gx + 3):
                for iz in range(gz - 2, gz + 3):
                    yield from piece_cells.get((ix, iz), ())

        # Деревья, бочки и прочие твёрдые сущности
        solids = []
        if world and (straight or solids_always):
            for e in world.entities.values():
                if e.net_id in self.server.special_ids or getattr(e, 'health', 1) <= 0 and e.kind in ('tree', 'barrel'):
                    continue
                known = e.kind in ('tree', 'barrel') + tuple(ROCKET_EXTRA_SOLID_KINDS)
                if not known and any(k in str(e.kind).lower() for k in SOLID_SKIP_KINDS):
                    continue          # остальные виды (стены города, заправки и т.д.) - твёрдые
                if not near_path(e.position, 6.0):
                    continue
                if e.kind == 'tree':
                    solids.append((e.position, 0.9 * shape_scale, 14.0))   # C4: ствол тоньше кроны
                elif e.kind == 'barrel':
                    solids.append((e.position, 0.8, 1.3))
                else:
                    pf = str(getattr(e, 'prefab', '') or '').lower()
                    r_, h_ = MAP_PIECE_DEFAULT
                    if shape_scale < 1.0 and e.kind in ('rock', 'node', 'ore'):
                        r_, h_, shape_scale_ = THROW_ROCK_RADIUS, 2.5, 1.0   # C4: настоящий размер камня
                    else:
                        shape_scale_ = shape_scale
                    for key, kr, kh in MAP_PIECE_SHAPES:
                        if key in pf:
                            r_, h_ = kr, kh
                            break
                    solids.append((e.position, r_ * shape_scale_, h_))
        learned = [pt for pt in (getattr(self.server, 'wall_points', None) or []) if near_path(pt, 3.0)]
        self._flight_path = [start]
        # Шаг не больше 0.2 м: при 405 м/с и dt=0.01 снаряд делал 4 м за шаг и пролетал сквозь стены.
        # В прямом полёте мелкий шаг только рядом с постройками/деревьями, вдали - крупный (рельеф).
        fine_dt = min(0.01, 0.2 / max(speed, 1.0))
        coarse_dt = min(0.01, 1.5 / max(speed, 1.0))
        windows = []
        if straight:
            player_spots = ([v.position for v in self.server.sessions.values()
                             if v is not self and v.spawned and not v.dead] if (hit_players and player_capsule) else [])
            for obstacle in [e.position for e in pieces] + [c[0] for c in solids] + learned + player_spots:   # рядом с игроком шаг мелкий
                along = sum((obstacle[i] - start[i]) * direction[i] for i in range(3))
                windows.append(((along - 16.0) / speed, (along + 16.0) / speed))
        cols = getattr(self.server, 'colliders', [])
        if straight:
            for cl in cols:
                along = sum((cl['pos'][i] - start[i]) * direction[i] for i in range(3))
                windows.append(((along - 16.0) / speed, (along + 16.0) / speed))
        p, v, t = list(pos), [c * speed for c in direction], 0.0
        # Спавним снаряд чуть впереди камеры, чтобы он не бил по собственному полу
        p = [p[i] + direction[i] * 0.4 for i in range(3)]      # было 1.0: у самой стены снаряд стартовал уже за ней
        next_sample = sample
        self._flight_prev = tuple(p)
        self._flight_surface = tuple(p)

        flight_victims = tuple(v for v in self.server.sessions.values()
                               if v is not self and v.spawned and not v.dead) if hit_players else ()

        def probe(q):
            """Что находится в точке q: ('terrain'|'player'|'solid'|'piece', объект) или None."""
            if terrain is not None and terrain.height(q[0], q[2]) >= q[1]:
                return ('terrain', None)
            if hit_players:
                if player_capsule:
                    # Стрела/копьё: вертикальная капсула по росту игрока (ноги -> макушка). Раньше была сфера радиусом
                    # 0.9 вокруг центра тела: снаряд "касался" её сверху на высоте головы, и попадание в корпус
                    # засчитывалось в голову.
                    victim = next((s for s in flight_victims
                                   if s.spawned and not s.dead
                                   and math.hypot(s.position[0] - q[0], s.position[2] - q[2]) < PLAYER_BODY_RADIUS
                                   and -0.05 <= q[1] - s.position[1] <= PLAYER_HEIGHT), None)
                else:
                    victim = next((s for s in flight_victims
                                   if s.spawned and not s.dead
                                   and math.dist((s.position[0], s.position[1] + 1.0, s.position[2]), q) < player_radius),
                                  None)
                if victim is not None:
                    return ('player', victim)
            if any(math.hypot(c[0] - q[0], c[2] - q[2]) < r and -0.3 <= q[1] - c[1] <= h for c, r, h in solids):
                return ('solid', None)
            if learned and any(abs(w[0] - q[0]) < WALL_POINT_RADIUS and abs(w[2] - q[2]) < WALL_POINT_RADIUS
                               and abs(w[1] - q[1]) < WALL_POINT_RADIUS
                               and math.dist(w, q) < WALL_POINT_RADIUS for w in learned):
                return ('solid', None)          # стена, в которую раньше попала пуля
            for cl in cols:
                c = cl['pos']
                dy = q[1] - c[1]
                if dy < -0.5 or dy > cl['h']:
                    continue
                if 'r' in cl:
                    if math.hypot(q[0] - c[0], q[2] - c[2]) <= cl['r']:
                        return ('solid', None)
                else:
                    a = math.radians(cl.get('yaw', 0.0))
                    dx, dz = q[0] - c[0], q[2] - c[2]
                    fwd = dx * math.sin(a) + dz * math.cos(a)       # вдоль взгляда при установке
                    side = dx * math.cos(a) - dz * math.sin(a)
                    if abs(fwd) <= cl['len'] / 2.0 and abs(side) <= cl['thick'] / 2.0:
                        return ('solid', None)
            for e in nearby_pieces(q):
                mapped = e.net_id not in built_ids
                prefab = getattr(e, 'prefab', '') or info.get(e.net_id, '')
                if self.piece_touched(e, prefab, q, piece_radius, yaws.get(e.net_id, 0.0), mapped, shape_scale):
                    return ('piece', e)
            return None

        while t < max_time:
            dt = coarse_dt if (straight and not any(a <= t <= b for a, b in windows)) else fine_dt
            v[1] -= gravity * dt
            self._flight_prev = tuple(p)          # последняя точка до столкновения (для прилипания C4)
            p = [p[i] + v[i] * dt for i in range(3)]
            t += dt
            if t >= next_sample:
                self._flight_path.append(tuple(p))
                next_sample += sample
            if math.dist(p, start) < ROCKET_ARM_DISTANCE:   # не взрываемся о собственные ноги/пол
                continue
            hit = probe(p)
            if hit is None:
                continue
            # Уточняем границу препятствия бисекцией между свободной точкой и точкой внутри
            lo, hi = list(self._flight_prev), list(p)
            for _ in range(9):
                mid = [(lo[i] + hi[i]) / 2.0 for i in range(3)]
                if probe(mid) is None:
                    lo = mid
                else:
                    hi = mid
            self._flight_surface = tuple(lo)
            self._flight_prev = tuple(lo)
            self._flight_end = hit[0]
            if hit[0] in ('player', 'piece'):
                self._flight_hit = (hit[0], hit[1])
                if hit[0] == 'piece' and hit[1].net_id not in built_ids:
                    LOG.info('ROCKET hit map prefab=%s netId=%s center=%s', getattr(hit[1], 'prefab', ''),
                             hit[1].net_id, tuple(round(c, 1) for c in hit[1].position))
            break
        return tuple(p), t

    @staticmethod
    def piece_touched(entity, prefab, p, base_radius, yaw=0.0, mapped=False, shape_scale=1.0):
        """Попадание точки p в деталь: плиты (фундамент/пол/потолок) - плоская коробка, мелкие
        предметы - маленькая сфера, остальное - сфера по типу детали (не больше base_radius).
        mapped=True - объект карты (город/заправка): вертикальный цилиндр из MAP_PIECE_SHAPES."""
        low = prefab.lower()
        c = entity.position
        if mapped:
            radius, height = MAP_PIECE_DEFAULT
            for key, r_, h_ in MAP_PIECE_SHAPES:
                if key in low:
                    radius, height = r_, h_
                    break
            return math.hypot(p[0] - c[0], p[2] - c[2]) <= radius * shape_scale and -0.5 <= p[1] - c[1] <= height
        if any(k in low for k in ('foundation', 'floor', 'ceiling', 'roof')):
            return abs(p[0] - c[0]) <= 1.7 and abs(p[2] - c[2]) <= 1.7 and -0.7 <= p[1] - c[1] <= 0.6
        if ('construction' in low and 'deployable' not in low
                and any(k in low for k in ('wall', 'doorway', 'door', 'window', 'gate'))):
            # стены/двери/окна: тонкая плита 3.2 x 3.2 м по повороту детали + шар у центра
            # (на случай, если поворот в клиенте отсчитывается иначе)
            dx, dy, dz = p[0] - c[0], p[1] - c[1], p[2] - c[2]
            r = math.radians(yaw)
            lx = dx * math.cos(r) - dz * math.sin(r)
            lz = dx * math.sin(r) + dz * math.cos(r)
            # Центр стены - её НИЗ (в _explode_inner целятся на +1.2 м): плита занимает высоту 0..3.2 м над позицией.
            # Раньше проверялось |dy| <= 1.6, и верхняя половина стены пропускала ракету насквозь.
            if abs(lx) <= 1.6 and -0.4 <= dy <= 3.4 and abs(lz) <= 0.6:
                return True
            return math.hypot(dx, dz) < 1.0 and -0.4 <= dy <= 3.4
        if 'deployable' in low or not any(k in low for k in ('construction', 'wall', 'door', 'window', 'stairs', 'gate')):
            # Установленные предметы: точная коробка по размеру предмета (повёрнута по yaw).
            # Раньше у всех был цилиндр r=1.0 м и высотой 2.2 м: ракета, пущенная выше спальника, взрывалась в воздухе.
            hw, hd, y0, y1 = deploy_shape(low)
            dx, dy, dz = p[0] - c[0], p[1] - c[1], p[2] - c[2]
            r = math.radians(yaw)
            lx = dx * math.cos(r) - dz * math.sin(r)
            lz = dx * math.sin(r) + dz * math.cos(r)
            return abs(lx) <= hw and abs(lz) <= hd and y0 <= dy <= y1
        elif 'stairs' in low:
            radius = 1.8
        else:
            radius = 1.5
        return math.dist(c, p) < min(base_radius, radius)
