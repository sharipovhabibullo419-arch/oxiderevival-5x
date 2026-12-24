from boot import *
from boot import _optional_module, _StubCrafting, _StubStore, _HERE_DIR
import config
from config import *


class SrvPart1:
    def load_bans(self):
        from network_shared_state import load_kind
        now = time.monotonic()
        if getattr(self, '_bans', None) is None or now >= getattr(self, '_bans_refresh_at', 0.0):
            self._bans = load_kind('ban')
            self._bans_baseline = dict(self._bans)
            self._bans_refresh_at = now + 0.4
        return self._bans

    def ban_reason(self, account):
        """Возвращает причину активного бана и удаляет истёкшие записи."""
        bans = self.load_bans()
        entry = bans.get(account)
        if entry is None:
            return None
        if isinstance(entry, dict):
            expires = entry.get('expires')
            if expires is not None and float(expires) <= time.time():
                bans.pop(account, None)
                self.save_bans()
                return None
            return str(entry.get('reason') or 'забанен администратором')
        return str(entry)

    @staticmethod
    def fmt_span(seconds):
        """Секунды -> '2 д 3 ч 5 мин 10 с' (нули пропускаются)."""
        seconds = max(1, int(seconds))
        parts = []
        for size, label in ((86400, 'д'), (3600, 'ч'), (60, 'мин'), (1, 'с')):
            n, seconds = divmod(seconds, size)
            if n:
                parts.append(f'{n} {label}')
        return ' '.join(parts[:3]) or '1 с'

    def ban_left(self, account):
        """Сколько осталось до разбана: секунды, None - бессрочно; False - бана нет."""
        if self.ban_reason(account) is None:
            return False
        entry = self.load_bans().get(account)
        if isinstance(entry, dict) and entry.get('expires'):
            return max(1.0, float(entry['expires']) - time.time())
        return None

    def announce_punish(self, text):
        """One red SERVER prefix, then white reason; never duplicate the prefix."""
        text = str(text)
        prefix = '<color=red>SERVER:</color>'
        if text.startswith(prefix):
            text = text[len(prefix):].lstrip()
        for s in list(self.sessions.values()):
            if s.spawned and s.initialized and not s.writer.is_closing():
                s.send_priority(s.rpc('Oxide.PlayerManager', 'RpcSay', 'Server',
                                    f'<color=red>SERVER:</color> <color=#FFFFFF>{text}</color>'))

    # --- Муты (mutes.json: {аккаунт: {reason, expires, by}}) ------------------------------------
    def load_mutes(self):
        from network_shared_state import load_kind
        now = time.monotonic()
        if getattr(self, '_mutes', None) is None or now >= getattr(self, '_mutes_refresh_at', 0.0):
            self._mutes = load_kind('mute')
            self._mutes_baseline = dict(self._mutes)
            self._mutes_refresh_at = now + 0.4
        return self._mutes

    def save_mutes(self):
        from network_shared_state import save_delta
        current = getattr(self, '_mutes', None)
        if current is None:
            return
        save_delta('mute', getattr(self, '_mutes_baseline', {}), current)
        self._mutes_baseline = dict(current)
        self._mutes_refresh_at = 0.0

    def mute_info(self, account):
        """(причина, секунд осталось или None - бессрочно) активного мута; None - не в муте. Истёкшие удаляются."""
        mutes = self.load_mutes()
        entry = mutes.get(account)
        if not isinstance(entry, dict):
            return None
        expires = entry.get('expires')
        if expires is not None and float(expires) <= time.time():
            mutes.pop(account, None)
            self.save_mutes()
            return None
        left = None if expires is None else max(1.0, float(expires) - time.time())
        return str(entry.get('reason') or 'мут'), left

    async def chat_mute_info(self, account):
        """Refresh shared moderation without blocking the game loop.

        One refresh per server; preserve newer local moderation changes.
        Expired entries are ignored, not synchronously deleted on chat.
        """
        from network_shared_state import load_kind
        lock = self.__dict__.get('_chat_mute_lock')
        if lock is None:
            lock = self._chat_mute_lock = asyncio.Lock()
        if getattr(self, '_mutes', None) is None or time.monotonic() >= getattr(self, '_mutes_refresh_at', 0.0):
            async with lock:
                while getattr(self, '_mutes', None) is None or time.monotonic() >= getattr(self, '_mutes_refresh_at', 0.0):
                    before = getattr(self, '_mutes', None)
                    baseline = getattr(self, '_mutes_baseline', None)
                    stamp = getattr(self, '_mutes_refresh_at', 0.0)
                    fresh = await asyncio.to_thread(load_kind, 'mute')
                    if (getattr(self, '_mutes', None) is not before or
                            getattr(self, '_mutes_baseline', None) is not baseline or
                            getattr(self, '_mutes_refresh_at', 0.0) != stamp):
                        continue
                    self._mutes = fresh
                    self._mutes_baseline = dict(fresh)
                    self._mutes_refresh_at = time.monotonic() + 0.4
        entry = self._mutes.get(account)
        if not isinstance(entry, dict):
            return None
        expires = entry.get('expires')
        now = time.time()
        if expires is not None and float(expires) <= now:
            return None
        return str(entry.get('reason') or 'мут'), (None if expires is None else max(1.0, float(expires) - now))

    def chat_state_cached(self, account):
        """Read-only fast path, on event loop. No I/O or await here."""
        entry = (getattr(self, '_mutes', None) or {}).get(account)
        role = getattr(self, '_chat_roles', {}).get(account)
        if not isinstance(entry, dict):
            return None, role
        expires = entry.get('expires')
        if expires is not None and float(expires) <= time.time():
            return None, role
        return (str(entry.get('reason') or 'мут'), None if expires is None else
                max(1.0, float(expires) - time.time())), role

    async def refresh_chat_state(self):
        # Both tables in one background SQLite connection. Do not overwrite
        # an admin update that took place while the snapshot was loading.
        from network_shared_state import connect
        before = getattr(self, '_mutes', None)
        baseline = getattr(self, '_mutes_baseline', None)
        stamp = getattr(self, '_mutes_refresh_at', 0.0)
        def read():
            with connect() as db:
                mutes = {a: json.loads(v) for a, v in db.execute(
                    "SELECT account,entry FROM moderation WHERE kind='mute'")}
                roles = dict(db.execute('SELECT account,role FROM staff'))
            return mutes, roles
        fresh, roles = await asyncio.to_thread(read)
        if (getattr(self, '_mutes', None) is before and
                getattr(self, '_mutes_baseline', None) is baseline and
                getattr(self, '_mutes_refresh_at', 0.0) == stamp):
            self._mutes = fresh
            self._mutes_baseline = dict(fresh)
            self._mutes_refresh_at = time.monotonic() + 0.4
        self._chat_roles = roles

    async def chat_state_loop(self):
        while True:
            try:
                await self.refresh_chat_state()
            except Exception:
                LOG.exception('CHAT moderation snapshot failed; keeping last known state')
            await asyncio.sleep(0.5)

    def skin_users(self):
        """skins_users.json: {аккаунт: true} - кому выдан /skins (крафт и установка скинов)."""
        if self.__dict__.get('_skin_users') is None:
            try:
                self._skin_users = dict(json.loads((HERE / 'skins_users.json').read_text(encoding='utf-8')))
            except (OSError, ValueError, TypeError):
                self._skin_users = {}
        return self._skin_users

    def set_skin_access(self, account, on):
        users = self.skin_users()
        if on:
            users[account] = True
        else:
            users.pop(account, None)
        with contextlib.suppress(OSError):
            (HERE / 'skins_users.json').write_text(json.dumps(users, ensure_ascii=False, indent=1), encoding='utf-8')

    def save_bans(self):
        from network_shared_state import save_delta
        current = getattr(self, '_bans', None)
        if current is None:
            return
        save_delta('ban', getattr(self, '_bans_baseline', {}), current)
        self._bans_refresh_at = 0.0

    def load_donors(self):
        """donors.json: {аккаунт: [предметы]}, '*' = всё. Старый формат (список аккаунтов) = всё."""
        self.donors_path = HERE / 'donors.json'
        self.donors = {}
        try:
            data = json.loads(self.donors_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self.donors = {str(a): {str(i).lower() for i in items} for a, items in data.items() if items}
        elif isinstance(data, list):
            self.donors = {str(a): {'*'} for a in data}

    def save_donors(self):
        try:
            self.donors_path.write_text(
                json.dumps({a: sorted(i) for a, i in sorted(self.donors.items())}, ensure_ascii=False, indent=1),
                encoding='utf-8')
        except OSError:
            LOG.warning('donors.json не записан')

    @staticmethod
    def donate_required(name):
        """Нужен ли донат: ключ из DONOR_CRAFT_KEYS (config.py) есть в имени предмета/префаба; карьер - всегда."""
        low = str(name or '').lower()
        if not low:
            return False
        return 'quarry' in low or any(k.lower() in low for k in DONOR_CRAFT_KEYS)

    def donor_has(self, account, name):
        items = self.donors.get(account)
        if not items:
            return False
        low = str(name or '').lower()
        return '*' in items or any(g in low or low in g for g in items)

    def set_donor(self, account, item, on):
        """Выдать/снять донат-предмет; item='*' - всё. Снятие '*' чистит всё."""
        item = item.lower()
        items = self.donors.setdefault(account, set())
        if on:
            items.add(item)
        elif item == '*':
            items.clear()
        else:
            items.discard(item)
        if not items:
            self.donors.pop(account, None)
        self.save_donors()

    def save_wipe(self):
        try:
            self.wipe_path.write_text(json.dumps({'id': self.wipe_id, 'seen': self.wipe_seen}), encoding='utf-8')
        except OSError:
            LOG.warning('wipe.json не записан')

    def wipe_world(self):
        """Снос всех построек и мешков; игроки (кроме админов) сбрасываются."""
        self._bulk_wipe_in_progress = True
        for nid in [b['id'] for b in self.built]:
            ent = self.world.entities.get(nid) if self.world else None
            if ent is not None:
                self.retire_entity(ent)
            else:
                self.forget_piece(nid)
        self._bulk_wipe_in_progress = False
        self.built = []
        for nid in list(self.backpacks):
            self.remove_special(nid)
        self.owners.clear()
        self.cupboards.clear()
        self.locks.clear()
        self.wipe_id = int(time.time())
        for s in list(self.sessions.values()):
            if s.account:
                self.wipe_seen[s.account] = self.wipe_id
            if s.spawned and not s.is_admin:
                s.wipe_player(live=True)
        self.save_wipe()
        self.save_world(force=True)

    def save_colliders(self):
        self.colliders_path.write_text(json.dumps(self.colliders, ensure_ascii=False, indent=1), encoding='utf-8')

    def __init__(self, spawn=None, world_enabled=True, persistence_path=None):
        _store = _optional_module('player_store')
        self.store = (_store.PlayerStore if _store else _StubStore)(persistence_path)
        self.players_path = Path(persistence_path) if persistence_path else HERE / 'players.json'
        # Unified bot/WebApp SQLite. Missing bot dependencies must NOT crash the game.
        self.tg_store = None
        try:
            from tg_store import TelegramStore
            from access_db_path import resolve_access_db
            self.tg_store = TelegramStore(resolve_access_db(HERE))
            from paid_access import initialize
            initialize(self.tg_store)
            from tg_group_access import initialize as init_group_access
            init_group_access(self.tg_store)
            LOG.info('Telegram SQLite store ready: %s', self.tg_store.path)
        except Exception:
            LOG.exception('Telegram storage initialization failed; game remains online')
        self.started = time.monotonic()
        self.spawn = tuple(spawn) if spawn is not None else (-205.2, 14.1, 743.0)
        self.spawn_forced = spawn is not None      # --spawn X Y Z перебивает список точек
        self.spawns_path = HERE / 'spawns.json'
        self.colliders_path = HERE / 'colliders.json'   # ручные стены/объекты карты для ракет и C4 (/col, /wall)
        self.colliders = []
        try:
            if self.colliders_path.exists():
                self.colliders = json.loads(self.colliders_path.read_text(encoding='utf-8'))
        except Exception:
            LOG.exception('colliders.json не прочитан')
        self.spawn_points = []
        self.sessions = {}
        self.access_path = HERE / 'server_access.json'
        self.next_id = 1

        self.list_comp = PLAYERS_LIST_COMPONENT
        self.containers = {'inventory': (0, 24), 'hotbar': (24, 6)}
        self.fp_ids = {'stone.hatchet': 0, 'torch': 11}
        self.equipment_pieces = ['body', 'default.skirt']
        world = HERE / 'world_manifest.json'
        if world.exists():
            data = json.loads(world.read_text(encoding='utf-8'))
            self.containers.update({k: tuple(v) for k, v in data.get('containers', {}).items()})
            self.fp_ids.update(data.get('fp_object_ids', {}))
            self.equipment_pieces = data.get('equipment_pieces', self.equipment_pieces)
            if spawn is None:
                self.spawn = tuple(data.get('default_spawn', self.spawn))
        for _panel, _cap in (('loot', 8), ('bigloot', 16), ('playerloot', 34)):   # LootObject.panelName / m_Capacity
            self.containers.setdefault(_panel, (0, _cap))
        if not any(any(w in k.lower() for w in ('box', 'storage', 'chest', 'loot')) for k in self.containers):
            self.containers[LOOT_PANEL_NAME] = (0, LOOT_MAX_SLOTS)
        self.built = []          # построенные детали (для привязки к сетке)
        self.piece_info = {}     # netId -> prefab
        self.piece_skins = {}    # netId постройки -> skin id предмета
        self.owners = {}         # netId постройки -> аккаунт владельца
        self.cupboards = {}      # netId шкафа -> авторизованные аккаунты
        self.recyclers = {}
        self.furnaces = {}       # netId печи -> {'on', 'burn', 'prog'}
        self.animals = {}        # netId животного -> {'kind', 'hp', 'pos', 'target', 'last_atk'}
        self.clock_phase = self._phase_of(12.0)      # серверные часы: полдень при запуске
        self.clock_t0 = time.monotonic()
        self.run_id = int(time.time())
        self.backpacks = {}      # netId рюкзака/трупа -> {'prefab', 'pos', 'born'} (для сохранения)
        self.boxes = {}          # netId -> содержимое ящика/печи
        self.doors = {}          # netId двери -> открыта
        self.locks = {}          # netId двери/ящика -> {owner, code, locked, auth}
        self.bags = {}           # netId спальника -> (аккаунт, позиция)
        self.piece_hp = {}       # netId детали -> [hp, max_hp]
        self.piece_last_hit = {} # netId детали -> время последнего урона (для ремонта)
        self.upgrade_last = {}   # (netId игрока, netId детали) -> время последнего апгрейда
        self.builder_actions = dict(BUILDER_ACTIONS)   # хеш короткой команды молота -> действие
        self.learned_path = HERE / 'learned_hashes.json'
        try:    # хеши, которые сервер определил сам (например, кнопка "поставить замок")
            for h, act in json.loads(self.learned_path.read_text(encoding='utf-8')).items():
                self.builder_actions[int(h)] = str(act)
            LOG.info('LEARNED hashes loaded: %s', {k: v for k, v in self.builder_actions.items()
                                                    if k not in BUILDER_ACTIONS})
        except (OSError, ValueError):
            pass
        self._comp_logged = set()
        self.door_last = {}      # netId двери -> время последнего переключения
        self.special_ids = set() # рюкзаки/эффекты: не гниют и не ломаются взрывами
        self.crate_meta = {}     # netId ящика в зоне -> {'kind', 'zone_kind', 'pos', 'gen'} (для респавна)
        self._crates_on = True
        self.lootbox = None
        self._lootbox_broken = False
        self.lock_mounted = {}          # сессия -> замки, уже смонтированные у неё RPC
        self._crate_gen = 0
        self._loot_missing = set()
        self._fx_prefab = False
        self._bag_prefab = False     # кэш префаба рюкзака (False - ещё не искали)
        self.bag_prefab_override = None
        self.world_save_path = HERE / 'world_save.json'
        self._world_loaded = False   # пока мир не загружен, файл не перезаписываем
        self._last_save = None
        self.names_path = HERE / 'names.json'
        try:
            self.names = json.loads(self.names_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            self.names = {}
        LOG.info('CONTAINERS %s', self.containers)
        LOG.info('EQUIPMENT PIECES %s', self.equipment_pieces)
        self.world = None
        gameplay = HERE / 'gameplay_manifest.json'
        self.gameplay = json.loads(gameplay.read_text(encoding='utf-8')) if gameplay.exists() else {}
        self.items = self.gameplay.get('items', {})
        if world_enabled and (HERE/'resource_world.json').exists():
            _world = _optional_module('world')
            if _world:
                self.world = _world.World(self)
        try:
            self.build_map = json.loads((HERE / 'build_map.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            self.build_map = {}
        self.load_spawns()
        self.load_donors()
        self.wipe_path = HERE / 'wipe.json'
        try:
            _w = json.loads(self.wipe_path.read_text(encoding='utf-8'))
            self.wipe_id, self.wipe_seen = int(_w.get('id', 0)), dict(_w.get('seen', {}))
        except (OSError, ValueError):
            self.wipe_id, self.wipe_seen = 0, {}
        self.load_teams()
        if self.world:
            for i, p in enumerate(p for p in list(self.world.pieces) if '/construction/' in p):
                LOG.info('CONSTRUCTION %s %s', i, p)

    # --- Тимы -----------------------------------------------------------------------------------
    def load_teams(self):
        self.teams_path = HERE / 'teams.json'
        self.teams, self.team_of, self.team_invites = {}, {}, {}
        try:
            data = json.loads(self.teams_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            LOG.exception('TEAMS: teams.json повреждён, начинаю с пустого списка')
            return
        for rec in data if isinstance(data, list) else []:
            members = [m for m in rec.get('members', []) if isinstance(m, str)]
            name = str(rec.get('name', '')).strip()
            if not members or not name or name.lower() in self.teams:
                continue
            self.teams[name.lower()] = {'name': name, 'leader': rec.get('leader') if rec.get('leader') in members
                                        else members[0], 'members': members}
            for m in members:
                self.team_of[m] = name.lower()
        LOG.info('TEAMS loaded: %s', len(self.teams))

    def save_teams(self):
        try:
            self.teams_path.write_text(json.dumps(list(self.teams.values()), ensure_ascii=False, indent=1),
                                       encoding='utf-8')
        except OSError:
            LOG.warning('teams.json не записан')

    def team_of_account(self, account):
        return self.teams.get(self.team_of.get(account))

    def session_by_pid(self, pid):
        """Сессия по id из PlayersList (аккаунт или netId строкой)."""
        pid = str(pid or '')
        for s in self.sessions.values():
            if s.spawned and not s.kicked and (s.account == pid or str(s.net_id) == pid):
                return s
        return None

    def member_name(self, account):
        s = self.session_by_pid(account)
        return s.name if s else self.names.get(account, account)

    def team_items(self, team):
        ordered = [team['leader']] + [m for m in team['members'] if m != team['leader']]
        mode = config.TEAM_DATA_MODE
        if mode == 'names':
            return [self.member_name(a) for a in ordered]
        if mode == 'pairs':
            return [x for a in ordered for x in (a, self.member_name(a))]
        if mode == 'name_ids':
            return [team['name']] + ordered
        return list(ordered)

    def team_push(self, team, only=None):
        """RpcUpdateTeamData всем онлайн-участникам (или одному)."""
        items = self.team_items(team)
        if TEAM_SEND_RPC:
            for acc in team['members']:
                s = self.session_by_pid(acc)
                if s and (only is None or s is only):
                    s.send(s.team_data_message(team))
        for acc in team['members']:
            s = self.session_by_pid(acc)
            if s and (only is None or s is only):
                s.refresh_name()
        LOG.info('TEAM data %r members=%s (rpc=%s)', team['name'], items, TEAM_SEND_RPC)

    def team_leave(self, account, kicked=False):
        key = self.team_of.pop(account, None)
        team = self.teams.get(key)
        if team is None:
            return
        team['members'] = [m for m in team['members'] if m != account]
        if not team['members']:
            self.teams.pop(key, None)
        elif team['leader'] == account:
            team['leader'] = team['members'][0]
        self.save_teams()
        LOG.info('TEAM %s %r %s', 'kick' if kicked else 'leave', team['name'], account)
        gone = self.session_by_pid(account)
        if gone:
            if TEAM_SEND_RPC:
                gone.send(gone.team_data_message(None))
            gone.team_say('Вас исключили из команды' if kicked else 'Вы покинули команду')
            gone.refresh_name()
        if team['members']:
            self.team_push(team)
            for acc in team['members']:
                member = self.session_by_pid(acc)
                if member:
                    who = self.member_name(account)
                    member.team_say(f'{who} исключён из команды' if kicked else f'{who} покинул команду')

    # --- Ящики с лутом в городах, радтауне и на заправках ----------------------
    def mag_size(self, name):
        stats = self.items.get(name, {})
        for key in ('magazine', 'mag', 'clip', 'ammo_max', 'max_ammo'):
            if isinstance(stats.get(key), int) and stats[key] > 0:
                return stats[key]
        low = name.lower()
        if is_ammo_name(low):
            return 0
        return next((size for key, size in WEAPON_MAG if key in low), 0)

    def loot_pool(self, prefix):
        skip = ('pickup', 'icon', 'building', 'wall', 'door')
        return sorted(n for n in self.known_items().values()
                      if n.lower().startswith(prefix) and not any(b in n.lower() for b in skip))

    def roll_loot(self, key, rng, bonus=0, loot=None, rolls=None):
        """Случайное содержимое ящика: {слот: Item}. Неизвестные игре предметы пропускаются."""
        from rate_control import current_rate
        LOOT_RATE_X = max(1, int(round(current_rate())))  # single multiplier shared by loot/gather/craft/furnace/quarry
        table = []
        rows = []
        for row in (loot if loot else LOOT_TABLES[key]):
            try:
                name, lo, hi, weight = str(row[0]), int(row[1]), int(row[2]), float(row[3])
            except (TypeError, ValueError, IndexError):
                LOG.warning('LOOT: строка %r в %s не разобрана (нужно [предмет, мин, макс, вес])', row, LOOTBOX_FILE)
                continue
            if weight > 0 and hi >= lo >= 1:
                rows.append((name, lo, hi, weight))
        for name, lo, hi, weight in rows:
            if name.startswith('~'):
                names = self.loot_pool(name[1:])
            else:
                canon = self.canonical_item(name)
                names = [canon] if canon else []
            if not names:
                if name not in self._loot_missing:
                    self._loot_missing.add(name)
                    LOG.info('LOOT: предмета %r нет в игре, из таблицы %s пропущен', name, key)
                continue
            table.append((names, lo, hi, weight))
        if not table:
            return {}
        lo_r, hi_r = rolls or LOOT_ROLLS[key]
        rolls = rng.randint(lo_r, max(lo_r, hi_r)) + bonus
        slots, used = {}, set()
        for _ in range(rolls * 4):
            if len(slots) >= rolls:
                break
            names, lo, hi, _w = rng.choices(table, weights=[t[3] for t in table])[0]
            name = rng.choice(names)
            if name in used:
                continue
            used.add(name)
            amount = rng.randint(lo, hi)
            if hi > 1:
                amount *= LOOT_RATE_X
            stack = ((self.world.items.get(name, {}).get('stack') if self.world else None)
                     or self.items.get(name, {}).get('stack'))
            if stack:
                amount = min(amount, int(stack))
            mag = self.mag_size(name)
            slots[len(slots)] = Item(name, max(1, amount), self.default_durability(name) or -1.0,
                                     mag if mag else -1)
        return slots

    def crate_point(self, zone, placed, rng):
        """Точка (x, z) в зоне: на бетоне (из найденных build_world.py) или в круге ручной зоны."""
        terrain = getattr(self.world, 'terrain', None)
        points = zone.get('points') or []
        cx, cz = zone['center']
        for _ in range(40):
            if points:
                px, pz = rng.choice(points)
                x, z = px + rng.uniform(-2, 2), pz + rng.uniform(-2, 2)
            else:
                ang, dist = rng.uniform(0, 2 * math.pi), zone['radius'] * 0.75 * math.sqrt(rng.random())
                x, z = cx + math.cos(ang) * dist, cz + math.sin(ang) * dist
            if terrain is not None and terrain.height(x, z) < 1.0:
                continue
            if any(math.hypot(x - ox, z - oz) < CRATE_MIN_GAP for ox, oz in placed):
                continue
            return x, z
        return None

    def spawn_crate(self, ckind, zone_kind, pos, rng, zone_name=''):
        world = self.world
        prefab = CRATE_PREFABS.get(ckind)
        if world is None or prefab not in world.pieces:
            return None
        key = 'gas' if zone_kind == 'gas' else ckind
        cfg = self.box_settings(zone_name, zone_kind, ckind)
        slots = self.roll_loot(key, rng, bonus=1 if (zone_kind == 'radtown' and ckind == 'crate') else 0,
                               loot=cfg['loot'], rolls=cfg['rolls'])
        if not slots:
            return None
        x, z = pos[0], pos[1]
        lift = float(pos[2]) if len(pos) > 2 else 0.0      # высота над землёй (ручные ящики)
        expected = world.next_id
        self.special_ids.add(expected)               # до показа клиентам: не гниёт, не ломается, не подбирается
        terrain = getattr(world, 'terrain', None)
        if lift > 0 and terrain is not None:
            entity = world.place(prefab, (x, terrain.height(x, z) + lift, z), rng.uniform(0, 360), ground=False)
        else:
            entity = world.place(prefab, (x, 0.0, z), rng.uniform(0, 360))
        if entity is None:
            self.special_ids.discard(expected)
            return None
        nid = entity.net_id
        self.special_ids.add(nid)
        self.piece_info[nid] = prefab
        self.boxes[nid] = {'panel': 'loot', 'slots': slots, 'size': 8}
        self.crate_meta[nid] = {'kind': ckind, 'zone_kind': zone_kind, 'zone': zone_name, 'pos': tuple(pos),
                                'gen': self._crate_gen}
        return entity

    def respawn_crate(self, meta):
        world = self.world
        if not self._crates_on or meta.get('gen') != self._crate_gen or world is None:
            return
        x, z = meta['pos'][0], meta['pos'][1]
        if not world.in_zone(x, z):
            return                       # зону удалили - ящик не возвращаем
        self.spawn_crate(meta['kind'], meta['zone_kind'], meta['pos'], random.Random(), meta.get('zone', ''))

    def clear_crates(self):
        self._crate_gen += 1             # отложенные респавны старых ящиков устаревают
        for nid in list(self.crate_meta):
            self.crate_meta.pop(nid, None)
            self.remove_special(nid)

    # --- lootbox.json: лут, респаун и ручные позиции ящиков ---------------------------------------
    def lootbox_defaults(self):
        return {
            '_help': ('defaults - лут по умолчанию: crate (обычный ящик), gas (обычный ящик на заправке), military. '
                      'Строка лута: [предмет, мин, макс, вес]; "~слово" - любой предмет, имя которого начинается с него. '
                      'rolls - сколько разных предметов в ящике [мин, макс]. respawn - секунд до возврата ящика. '
                      'zones.<имя зоны>.crate/military - переопределение для одной зоны (respawn, rolls, loot - что не '
                      'указано, берётся из defaults). respawn_all - один общий респаун (секунды) для ВСЕХ ящиков, обычных и военных; null - брать время из '
                      'defaults и zones. random_crates: false - не ставить случайные ящики нигде (только ручные из '
                      '/createpos); в зоне "random": false отключает случайные ящики только в ней. positions - ручные ящики (/createpos), gas_positions - смещения '
                      'от центра заправки, общие для всех заправок. После правки файла: /crates.'),
            'defaults': {key: {'respawn': CRATE_RESPAWN['military' if key == 'military' else 'crate'],
                               'rolls': list(LOOT_ROLLS[key]), 'loot': [list(r) for r in LOOT_TABLES[key]]}
                         for key in ('crate', 'gas', 'military')},
            'random_crates': True,
            'respawn_all': 900,
            'zones': {}, 'positions': {}, 'gas_positions': {'crate': [], 'military': []}}

    def load_lootbox(self):
        path = HERE / LOOTBOX_FILE
        data = self.lootbox_defaults()
        self._lootbox_broken = False
        if path.exists():
            try:
                user = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(user, dict):
                    raise ValueError('корень файла должен быть объектом {...}')
                for part, value in user.items():
                    if part == 'defaults' and isinstance(value, dict):
                        for table, cfg in value.items():
                            if isinstance(cfg, dict):
                                data['defaults'].setdefault(table, {}).update(cfg)
                    elif part == 'random_crates' and isinstance(value, bool):
                        data[part] = value
                    elif part == 'respawn_all' and (value is None or (isinstance(value, (int, float))
                                                                      and not isinstance(value, bool))):
                        data[part] = value
                    elif part in ('zones', 'positions', 'gas_positions') and isinstance(value, dict):
                        data[part] = value
            except (OSError, ValueError) as exc:
                self._lootbox_broken = True        # битый файл не затираем: поправьте и сделайте /crates
                LOG.error('LOOTBOX: %s не прочитан (%s), используются значения по умолчанию', LOOTBOX_FILE, exc)
        self.lootbox = data
        return data

    def save_lootbox(self):
        if self._lootbox_broken:
            return False
        try:
            (HERE / LOOTBOX_FILE).write_text(json.dumps(self.lootbox, ensure_ascii=False, indent=1), encoding='utf-8')
            return True
        except OSError:
            LOG.exception('LOOTBOX: не удалось записать %s', LOOTBOX_FILE)
            return False

    def sync_lootbox_zones(self):
        """Для каждой зоны с ящиками добавляет в lootbox.json заготовку (respawn), чтобы её можно было править."""
        if self.lootbox is None:
            self.load_lootbox()
        before = json.dumps(self.lootbox, sort_keys=True, ensure_ascii=False)
        zones = self.lootbox['zones']
        for zone in (self.world.zones if self.world else []):
            spec = ZONE_CRATES.get(zone['kind'])
            if not spec:
                continue
            entry = zones.setdefault(zone['name'], {})
            if not isinstance(entry, dict):
                continue
            entry['_info'] = f"{zone['kind']} ({zone['center'][0]:.0f}, {zone['center'][1]:.0f}) r={zone['radius']:.0f}"
            for ckind in spec:
                entry.setdefault(ckind, {'respawn': CRATE_RESPAWN[ckind]})
        if (not (HERE / LOOTBOX_FILE).exists()
                or json.dumps(self.lootbox, sort_keys=True, ensure_ascii=False) != before):
            self.save_lootbox()

    def box_settings(self, zone_name, zone_kind, ckind):
        """respawn / rolls / loot ящика: defaults -> переопределение зоны из lootbox.json."""
        if self.lootbox is None:
            self.load_lootbox()
        key = 'gas' if (zone_kind == 'gas' and ckind == 'crate') else ckind
        merged = {'respawn': CRATE_RESPAWN.get(ckind, 900.0), 'rolls': LOOT_ROLLS[key], 'loot': None}
        entry = (self.lootbox['zones'].get(zone_name) or {}).get(ckind)
        for src in (self.lootbox['defaults'].get(key, {}), entry if isinstance(entry, dict) else {}):
            value = src.get('respawn')
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                merged['respawn'] = float(value)
            rolls = src.get('rolls')
            if (isinstance(rolls, (list, tuple)) and len(rolls) == 2
                    and all(isinstance(v, int) and v >= 0 for v in rolls)):
                merged['rolls'] = (rolls[0], max(rolls[0], rolls[1]))
            if isinstance(src.get('loot'), list) and src['loot']:
                merged['loot'] = src['loot']
        common = self.lootbox.get('respawn_all')
        if isinstance(common, (int, float)) and not isinstance(common, bool) and common >= 0:
            merged['respawn'] = float(common)       # общий кулдаун для всех ящиков
        return merged

    def random_crates_enabled(self, zone):
        if self.lootbox.get('random_crates') is False:
            return False
        entry = self.lootbox['zones'].get(zone['name'])
        return not (isinstance(entry, dict) and entry.get('random') is False)

    def lootbox_points(self, zone, ckind):
        """Ручные позиции ящиков зоны: заправки - смещения от центра (одинаково везде), остальные - координаты."""
        if self.lootbox is None:
            self.load_lootbox()
        points = []
        if zone['kind'] == 'gas':
            cx, cz = zone['center']
            raw = (self.lootbox['gas_positions'] or {}).get(ckind) or []
            shift = (cx, cz)
        else:
            raw = ((self.lootbox['positions'] or {}).get(zone['name']) or {}).get(ckind) or []
            shift = (0.0, 0.0)
        for item in raw:
            try:
                points.append((float(item[0]) + shift[0], float(item[1]) + shift[1],
                               max(0.0, float(item[2])) if len(item) > 2 else 0.0))
            except (TypeError, ValueError, IndexError):
                LOG.warning('LOOTBOX: позиция %r не разобрана (нужно [x, z])', item)
        return points

    def lootbox_add_point(self, zone, ckind, x, z, y=None):
        if self.lootbox is None:
            self.load_lootbox()
        terrain = getattr(self.world, 'terrain', None)
        lift = 0.0
        if y is not None and terrain is not None:
            lift = round(y - terrain.height(x, z), 2)       # высота над землёй: ящик может висеть в воздухе
            lift = lift if lift >= 0.3 else 0.0
        if zone['kind'] == 'gas':
            dx, dz = round(x - zone['center'][0], 2), round(z - zone['center'][1], 2)
            self.lootbox['gas_positions'].setdefault(ckind, []).append([dx, dz, lift])
            where = 'на всех заправках (смещение %.1f, %.1f от центра)' % (dx, dz)
        else:
            self.lootbox['positions'].setdefault(zone['name'], {}).setdefault(ckind, []).append(
                [round(x, 2), round(z, 2), lift])
            where = f"в зоне {zone['name']}"
        saved = self.save_lootbox()
        if lift:
            where += f', высота над землёй {lift:.1f} м'
        return (f"{'Военный' if ckind == 'military' else 'Обычный'} ящик добавлен {where}"
                + ('' if saved else f' (но {LOOTBOX_FILE} не записан)'))

    def lootbox_remove_point(self, zone, x, z):
        """Убирает ближайшую ручную позицию (до 5 м) в зоне."""
        if self.lootbox is None:
            self.load_lootbox()
        best = None
        for ckind in CRATE_PREFABS:
            if zone['kind'] == 'gas':
                store = self.lootbox['gas_positions'].get(ckind) or []
            else:
                store = ((self.lootbox['positions'].get(zone['name']) or {}).get(ckind)) or []
            for i, point in enumerate(self.lootbox_points(zone, ckind)):
                d = math.hypot(point[0] - x, point[1] - z)
                if d <= 5.0 and (best is None or d < best[0]) and i < len(store):
                    best = (d, store, i)
        if best is None:
            raise ProtocolError('рядом (до 5 м) нет ручных ящиков этой зоны')
        best[1].pop(best[2])
        saved = self.save_lootbox()
        return 'Ручная позиция ящика удалена' + ('' if saved else f' (но {LOOTBOX_FILE} не записан)')

    def populate_crates(self, reset=False):
        """Расставляет ящики по зонам мира. reset=True - убрать прежние, перечитать lootbox.json и расставить заново."""
        world = self.world
        if world is None:
            return 0
        if reset or self.lootbox is None:
            self.load_lootbox()
        self.sync_lootbox_zones()
        if reset:
            self.clear_crates()
        rng = random.Random()
        total = {}
        if not any(z['kind'] in ZONE_CRATES for z in getattr(world, 'zones', [])):
            LOG.info('CRATES: зон нет (запустите build_world.py или /zone town|radtown|gas), ящики не созданы')
            return 0
        for zone in world.zones:
            spec = ZONE_CRATES.get(zone['kind'])
            if not spec:
                continue
            area = zone.get('area') or math.pi * zone['radius'] ** 2
            placed = []
            for ckind in CRATE_PREFABS:
                if CRATE_PREFABS[ckind] not in world.pieces:
                    LOG.warning('CRATES: префаба %s нет в entity_manifest.json', CRATE_PREFABS[ckind])
                    continue
                fixed = self.lootbox_points(zone, ckind)
                if fixed:                       # ручные позиции (/createpos) заменяют случайные
                    positions = fixed
                elif ckind in spec and self.random_crates_enabled(zone):
                    lo, hi, per = spec[ckind]
                    positions = []
                    for _ in range(max(lo, min(hi, int(round(area / per))))):
                        pos = self.crate_point(zone, placed, rng)
                        if pos is not None:
                            placed.append(pos)
                            positions.append(pos)
                else:
                    continue
                for pos in positions:
                    if self.spawn_crate(ckind, zone['kind'], pos, rng, zone['name']):
                        total[(zone['kind'], ckind)] = total.get((zone['kind'], ckind), 0) + 1
        LOG.info('CRATES spawned: %s', {f'{z}/{c}': n for (z, c), n in sorted(total.items())})
        return sum(total.values())

    # --- Спавны по пляжам -----------------------------------------------
    def load_spawns(self):
        points = []
        try:
            raw = json.loads(self.spawns_path.read_text(encoding='utf-8'))
            for rec in raw:
                if isinstance(rec, dict) and len(rec.get('pos', ())) == 3:
                    points.append((str(rec.get('name') or f'spawn{len(points) + 1}'),
                                   tuple(float(c) for c in rec['pos'])))
        except (OSError, ValueError, TypeError):
            pass
        if not points:
            points = [(n, tuple(p)) for n, p in SPAWN_POINTS]
            if self.spawn not in [p for _, p in points] and len(points) == 1 and points[0][0] == 'beach_default':
                points[0] = ('beach_default', self.spawn)
        self.spawn_points = points
        LOG.info('SPAWNS loaded: %s', [(n, tuple(round(c, 1) for c in p)) for n, p in points])

    def save_spawns(self):
        data = [{'name': n, 'pos': [round(float(c), 3) for c in p]} for n, p in self.spawn_points]
        try:
            self.spawns_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
        except OSError:
            LOG.exception('SPAWNS: не удалось записать %s', self.spawns_path)
            return False
        return True

    def usable_spawns(self, points):
        """Отсеиваем точки в воде/на краю карты и без деревьев вокруг: там у клиента пустой мир.
        Если подходящих нет - остаются менее строгие уровни, в крайнем случае все точки."""
        terrain = getattr(self.world, 'terrain', None) if self.world else None
        if terrain is None:
            return points
        trees = [e.position for e in self.world.entities.values() if e.kind == 'tree' and e.health > 0]

        def ground(p):
            try:
                return terrain.height(p[0], p[2]) >= SPAWN_MIN_GROUND
            except Exception:
                return True

        def forest(p):
            return any(abs(t[0] - p[0]) < SPAWN_TREE_RADIUS and abs(t[2] - p[2]) < SPAWN_TREE_RADIUS for t in trees)
        good = [p for p in points if ground(p) and forest(p)]
        if good:
            return good
        land = [p for p in points if ground(p)]
        if land:
            return land
        LOG.warning('SPAWNS: ни одна точка не стоит на суше (проверьте spawns.json) - использую все')
        return points

    def access_config(self):
        try:
            value = json.loads(self.access_path.read_text(encoding='utf-8'))
            return {'mode': value.get('mode', 'all'),
                    'creators': {str(x) for x in value.get('creators', [])},
                    'testers': {str(x) for x in value.get('testers', [])}}
        except (OSError, ValueError, AttributeError):
            return {'mode': 'all', 'creators': set(), 'testers': set()}

    def load_privileges(self):
        try:
            return json.loads((HERE / 'privileges.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def pick_spawn(self, session=None):
        """Точка респавна: --spawn перебивает всё; иначе случайная или самая удалённая от игроков."""
        if self.spawn_forced or not self.spawn_points:
            return self.spawn
        points = self.usable_spawns([p for _, p in self.spawn_points])
        others = [s.position for s in self.sessions.values()
                  if s is not session and s.spawned and not s.dead and not s.respawning]
        if SPAWN_MODE == 'spread' and others:
            def clearance(p):
                return min(math.dist((p[0], p[2]), (o[0], o[2])) for o in others)
            far = [p for p in points if clearance(p) >= SPAWN_MIN_PLAYER_DIST]
            point = random.choice(far) if far else max(points, key=clearance)
        else:
            point = random.choice(points)
        terrain = getattr(self.world, 'terrain', None) if self.world else None
        if terrain is not None:
            try:
                point = (point[0], terrain.height(point[0], point[2]) + 0.3, point[2])
            except Exception:
                pass
        return tuple(point)

    def forget_piece(self, net_id):
        self.__dict__.get('_vehicle_proto_by_id', {}).pop(net_id, None)
        # Убираем все серверные записи о детали (снос/взрыв)
        meta = self.crate_meta.pop(net_id, None)
        if meta is not None and self._crates_on and meta.get('gen') == self._crate_gen:
            try:
                asyncio.get_running_loop().call_later(
                    self.box_settings(meta.get('zone', ''), meta['zone_kind'], meta['kind'])['respawn'],
                    self.respawn_crate, meta)
            except RuntimeError:
                pass
        for s in list(self.sessions.values()):      # у тех, кто смотрел в этот контейнер, закрываем его
            if s.open_box in (net_id, QUARRY_FUEL_BASE + net_id):
                s.open_box = None
        if not getattr(self, '_bulk_wipe_in_progress', False):
            self.built = [b for b in self.built if b['id'] != net_id]
        self.backpacks.pop(net_id, None)
        self.furnaces.pop(net_id, None)
        self.recyclers.pop(net_id, None)
        self.__dict__.setdefault('recycler_meta', {}).pop(net_id, None)
        self.boxes.pop(net_id, None)
        self.boxes.pop(QUARRY_FUEL_BASE + net_id, None)
        self.piece_skins.pop(net_id, None)
        self.doors.pop(net_id, None)
        self.locks.pop(net_id, None)
        self.piece_info.pop(net_id, None)
        self.cupboards.pop(net_id, None)
        self.bags.pop(net_id, None)
        self.piece_hp.pop(net_id, None)
        self.__dict__.setdefault('placed_at', {}).pop(net_id, None)
        self.piece_last_hit.pop(net_id, None)
        for key in [k for k in self.upgrade_last if k[1] == net_id]:
            self.upgrade_last.pop(key, None)
        self.special_ids.discard(net_id)

    # --- HP / гниение построек ------------------------------------------
    def piece_hp_entry(self, net_id):
        ent = self.piece_hp.get(net_id)
        if ent is None:
            low = self.piece_info.get(net_id, '').lower().split('/')[-1].replace('.prefab', '')
            mx = float(next((hp for k, hp in PIECE_HP_TABLE if k in low), PIECE_HP_DEFAULT))
            ent = self.piece_hp[net_id] = [mx, mx, 1, mx]   # hp, max, тир, базовый max
        return ent

    def upgrade_piece(self, entity):
        ent = self.piece_hp_entry(entity.net_id)
        if ent[2] >= len(PIECE_TIERS):
            return None
        ent[2] += 1
        ent[1] = ent[3] * PIECE_TIERS[ent[2] - 1][1]
        ent[0] = ent[1]
        self.sync_piece_hp(entity.net_id)
        self.send_piece_grade(entity.net_id, ent[2], sound=True)
        return ent

    def sync_piece_hp(self, net_id):
        """Шлёт клиентам SyncVar health/maxHealth компонента BuildingPiece - по ним клиент рисует прочность."""
        raw = self.piece_hp_message(net_id)
        if raw is None:
            return
        for s in list(self.sessions.values()):
            if s.spawned and net_id in s.visible:
                s.send(raw)

    def default_durability(self, name):
        """Стартовая прочность инструмента, выданного без неё (/item, дроп и т.п.). None - не инструмент."""
        stats = self.items.get(name, {})
        low_n = name.lower()
        for key, value in DEPLOY_DURABILITY:
            if key in low_n:
                return value
        for key in ('durability', 'max_durability', 'condition'):
            if isinstance(stats.get(key), (int, float)) and stats[key] > 0:
                return float(stats[key])
        low = name.lower()
        for key, value in TOOL_DURABILITY:
            if key in low:
                return value
        return None

    def comp_override_for(self, prefab):
        merged = {**getattr(config, 'DEFAULT_COMP_OVERRIDE', {}), **self.__dict__.get('comp_override', {})}
        for key, val in merged.items():
            if prefab and key in prefab.lower():
                return val                     # int или (int, 'hp')
        return None

    def piece_layout(self, net_id):
        prefab = self.piece_info.get(net_id)
        if prefab is None:
            entity = self.world.entities.get(net_id) if self.world else None
            prefab = entity.prefab if entity else None
        val = self.comp_override_for(prefab)
        return 'hp' if isinstance(val, tuple) and val[1] == 'hp' else 'full'

    def piece_comp_index(self, net_id):
        """Индекс компонента BuildingPiece в префабе детали (из entity_manifest.json)."""
        if net_id in self.special_ids or not self.world:
            return None
        prefab = self.piece_info.get(net_id)
        if prefab is None:
            entity = self.world.entities.get(net_id)
            prefab = entity.prefab if entity else None
        comps = (self.world.pieces.get(prefab) or {}).get('components', []) if prefab else []
        if prefab and any(k in prefab.lower() for k in ('copter', 'buggy', 'helicopter', 'vehicle')) \
                and 'BuildingPiece' not in [str(c).split('.')[-1] for c in comps] \
                and self.comp_override_for(prefab) is None:
            return None        # транспорт: первым стоит VehicleManager, HP-состояние в чужой компонент не даёт технике заспавниться
        val = self.comp_override_for(prefab)         # /skincomp: ручной индекс для типа деталей
        if val is not None:
            return val[0] if isinstance(val, tuple) else val
        for i, name in enumerate(comps):
            if str(name).split('.')[-1] == 'BuildingPiece':
                return i
        for i, name in enumerate(comps):          # запасной вариант: что-то похожее на деталь постройки
            low = str(name).lower()
            if 'buildingpiece' in low or low.endswith('piece'):
                return i
        if prefab and any(k in prefab.lower() for k in DEPLOY_HP_KEYS):
            return PIECE_COMP        # печка/ящики/шкаф и т.п.: PieceVitals в манифесте нет, но скрытый BuildingPiece стоит на PIECE_COMP, как у верстака
        if prefab and 'PieceVitals' not in [str(c) for c in comps]:
            return None      # рюкзак, взрыв и т.п. - не BuildingPiece: HP-состояние на чужой компонент ломало спавн
        if prefab and prefab not in self._comp_logged:
            self._comp_logged.add(prefab)
            LOG.info('PIECE COMP не найден: prefab=%s components=%s PIECE_COMP=%s', prefab, comps, PIECE_COMP)
        return PIECE_COMP

    def piece_hp_message(self, net_id):
        comp = self.piece_comp_index(net_id)
        if comp is None:
            return None
        ent = self.piece_hp_entry(net_id)
        if self.piece_layout(net_id) == 'hp':
            data = struct.pack('<Q', 0) + varuint(3) + struct.pack('<ff', max(0.0, ent[0]), ent[1])
            return message('Mirror.EntityStateMessage', varuint(net_id)
                           + blob(varuint(1 << comp) + bytes([len(data)]) + data))
        skin = self.piece_skins.get(net_id, -1)
        mask = (1 << PIECE_BIT_HEALTH) | (1 << PIECE_BIT_MAXHEALTH)
        head = b''
        if skin >= 0 or net_id in self.piece_skins or True:   # без скина шлём -1 явно (0 - уже скин); SyncVar skin (бит 2, раньше health) - тот же скин, что был у предмета
            mask |= 1 << 2
            head = varint(skin if skin >= 0 else -1)
        data = (struct.pack('<Q', 0) + varuint(mask) + head
                + struct.pack('<ff', max(0.0, ent[0]), ent[1]))
        return message('Mirror.EntityStateMessage', varuint(net_id)
                       + blob(varuint(1 << comp) + bytes([len(data)]) + data))

    def send_piece_hp(self, session, net_id):
        """Шлёт игроку прочность и материал детали сразу после её появления у него."""
        raw = self.piece_hp_message(net_id)
        if raw is not None:
            session.send(raw)
        qst = self.__dict__.get('quarries', {}).get(net_id)
        if qst and qst.get('anim'):                 # карьер уже работает - новичок сразу видит лампу
            self.send_quarry_anim(net_id, True, session)
        fst = self.furnaces.get(net_id)
        if fst and fst.get('on'):                   # печь уже горит - новичок сразу видит огонь и слышит звук
            self.furnace_anim(net_id, True, session)
        if net_id in self.locks:
            self.send_lock_visual(net_id, self.locks[net_id], session=session)
        tier = self.piece_hp_entry(net_id)[2] if net_id not in self.special_ids else 1
        if tier > 1:                    # новичку показываем камень/металл, а не дерево
            self.send_piece_grade(net_id, tier, session=session)
        self.send_vehicle_move(session, net_id)

    def vehicle_move(self, session, entity, vals, found, component, payload):
        """Водитель двигает технику: обновляем позицию сущности (и сохранение) и шлём RpcCarMove/RpcHeliMove остальным."""
        from wire import stable_hash
        ns, rpc, arg, size = found
        world = self.world
        if getattr(self,'vehicle_drivers',{}).get(entity.net_id) is not session:
            return
        pos = tuple(vals[0:3])
        heli = 'copter' in str(entity.prefab).lower()
        if (rpc == 'RpcHeliMove') != heli:
            return
        # Physical sweep shared by both types; no invalid coordinate is relayed.
        from collision_v3 import vehicle_decision, correct_vehicle
        safe, reason = vehicle_decision(self, entity, pos)
        if reason is not None:
            correct_vehicle(self, session, entity, safe, found, component, payload)
            return
        rot = tuple(vals[3:7])
        norm = math.sqrt(sum(c * c for c in rot))
        world.relocate_entity(entity, pos)
        if norm > 0.5:
            x, y, z, w = (c / norm for c in rot)
            entity.rot = (x, y, z, w)
            entity.yaw = math.degrees(math.atan2(2 * (w * y + x * z), 1 - 2 * (y * y + z * z))) % 360
        for b in self.built:
            if b['id'] == entity.net_id:
                b['pos'], b['rot'], b['yaw'] = pos, entity.rot, entity.yaw
                break
        session.position = pos
        # остальные клиенты двигают копию водителя только по RpcFixedMove: без этого игрок стоит там, где сел в технику
        try:
            base = getattr(session, 'move', None)
            if base and getattr(config, 'DRIVER_RELAY_MOVE', False):
                mv = dict(base)
                mv['position'] = (pos[0], pos[1] + 0.5, pos[2])
                mv['velocity'] = (0.0, 0.0, 0.0)
                mv['yRotation'] = float(entity.yaw)      # смотрит по ходу техники, а не спиной
                st = getattr(config, 'DRIVER_MOVE_STATE', None)
                if st is not None:
                    mv['state'] = int(st)
                session.move = mv
                self.queue_movement(session, session.rpc('Oxide.CCDrivenController', 'RpcFixedMove', mv))
        except Exception:
            LOG.exception('VEHICLE: движение водителя не передано остальным')
        self.vehicle_proto = (ns, component)
        self.__dict__.setdefault('_vehicle_proto_by_id', {})[entity.net_id] = (ns, component)
        world.update_visibility(session, force=False)
        raw = message('Mirror.RpcMessage', varuint(entity.net_id) + bytes([component])
                      + struct.pack('<H', stable_hash(f'System.Void {ns}VehicleManager::{rpc}({arg})') & 0xFFFF)
                      + blob(payload))
        for s in list(self.sessions.values()):
            if s is not session and s.spawned and entity.net_id in s.visible:
                s.send(raw)

    def _set_vehicle_position(self, entity, pos, heli, ns, comp, vy=0.0):
        """Сервер сам двигает технику (падение): позиция сущности + RpcCarMove/RpcHeliMove всем, кто её видит."""
        from wire import stable_hash
        world = self.world
        world.relocate_entity(entity, pos)
        for b in self.built:
            if b['id'] == entity.net_id:
                b['pos'] = entity.position
                break
        quat = tuple(entity.rot) if getattr(entity, 'rot', None) else (
            0.0, math.sin(math.radians(entity.yaw) / 2), 0.0, math.cos(math.radians(entity.yaw) / 2))
        body = struct.pack('<3f4f', *entity.position, *quat)
        if heli:
            body += struct.pack('<4f', 0.0, -vy, 0.0, 0.0)
        else:
            body += struct.pack('<3f', 0.0, 0.0, 0.0)
        method, arg = ('RpcHeliMove', 'HeliMove') if heli else ('RpcCarMove', 'CarMove')
        raw = message('Mirror.RpcMessage', varuint(entity.net_id) + bytes([comp])
                      + struct.pack('<H', stable_hash(f'System.Void {ns}VehicleManager::{method}({arg})') & 0xFFFF)
                      + blob(body))
        for s in list(self.sessions.values()):
            if s.spawned and entity.net_id in s.visible:
                s.send(raw)

    def vehicle_fall(self, entity):
        """После выхода водителя техника в воздухе падает на землю."""
        world = self.world
        terrain = getattr(world, 'terrain', None) if world else None
        if terrain is None:
            return
        net_id = entity.net_id
        falling = self.__dict__.setdefault('vehicle_falling', set())
        x, y, z = entity.position
        if net_id in falling:
            return
        from collision_v3 import vehicle_floor
        ground = vehicle_floor(self, entity, x, y, z)
        heli = 'copter' in (entity.prefab or '').lower()
        if y < ground-.02:
            ns0, comp0 = self.__dict__.get('_vehicle_proto_by_id', {}).get(net_id, ('', self.real_comp(entity.prefab, 'VehicleManager') or 0))
            self._set_vehicle_position(entity, (x, ground, z), heli, ns0, comp0)
            return
        if y <= ground+.02:
            return
        falling.add(net_id)
        ns, comp = self.__dict__.get('_vehicle_proto_by_id', {}).get(net_id, ('', self.real_comp(entity.prefab, 'VehicleManager') or 0))
        heli = 'copter' in (entity.prefab or '').lower()

        async def run():
            vy, dt = 0.0, 0.1
            try:
                while True:
                    await asyncio.sleep(dt)
                    if world.entities.get(net_id) is not entity or entity.health <= 0:
                        break
                    drv = self.__dict__.get('vehicle_drivers', {}).get(net_id)
                    if drv is not None and drv in self.sessions.values() and getattr(drv, 'vehicle_id', None) == net_id:
                        break          # в технику снова сел водитель
                    x, y, z = entity.position
                    ground = vehicle_floor(self, entity, x, y, z)
                    vy += 9.81 * dt
                    y -= vy * dt
                    landed = y <= ground
                    if landed:
                        y = ground
                    self._set_vehicle_position(entity, (x, y, z), heli, ns, comp, 0.0 if landed else vy)
                    if landed:
                        break
            finally:
                falling.discard(net_id)
        asyncio.get_running_loop().create_task(run())

    # --- Роли (/media, /moderator): хранятся в roles.json -------------------------------------------
    def roles(self):
        from network_shared_state import list_roles
        return list_roles()

    def set_role(self, account, role):
        from network_shared_state import set_role
        set_role(account,role or 'none','in-game')

    def send_vehicle_move(self, session, net_id):
        """Техника: клиент держит последний RpcCarMove/RpcHeliMove (по умолчанию нули: позиция 0,0,0 и пустой кватернион)
        и двигает по нему машину, пока нет водителя, - из-за этого она не видна. Шлём ей её настоящую позицию."""
        entity = self.world.entities.get(net_id) if self.world else None
        low = (entity.prefab or '').lower() if entity else ''
        heli = 'copter' in low or 'heli' in low
        if entity is None or not (heli or 'buggy' in low):
            return
        from wire import stable_hash
        quat = tuple(entity.rot) if getattr(entity, 'rot', None) else (
            0.0, math.sin(math.radians(entity.yaw) / 2), 0.0, math.cos(math.radians(entity.yaw) / 2))
        body = struct.pack('<3f4f', *entity.position, *quat)
        body += struct.pack('<4f', 0.0, 0.0, 0.0, 0.0) if heli else struct.pack('<3f', 0.0, 0.0, 0.0)
        method, arg = ('RpcHeliMove', 'HeliMove') if heli else ('RpcCarMove', 'CarMove')
        raws = []
        for ns in ('', 'Oxide.'):          # namespace класса в дампе не виден: лишний хеш клиент игнорирует
            sig = f'System.Void {ns}VehicleManager::{method}({arg})'
            for comp in (0, 1):            # VehicleManager первый в манифесте; скрытый BuildingPiece мог сдвинуть его на 1
                raws.append(message('Mirror.RpcMessage', varuint(net_id) + bytes([comp])
                                    + struct.pack('<H', stable_hash(sig) & 65535) + blob(body)))

        def send(s=session):
            if s.spawned and net_id in s.visible:
                for raw in raws:
                    s.send(raw)
        send()
        loop = asyncio.get_running_loop()
        for delay in (0.5,):      # клиент мог ещё не успеть создать объект
            loop.call_later(delay, send)
        LOG.info('VEHICLE move rpc netId=%s %s pos=(%.1f, %.1f, %.1f)', net_id, method, *entity.position)

    def real_comp(self, prefab, class_name):
        """Индекс компонента на клиенте: манифест не знает BuildingPiece, из-за чего всё правее сдвинуто."""
        comps = [str(c).split('.')[-1] for c in (self.world.pieces.get(prefab) or {}).get('components', [])] \
            if self.world and prefab else []
        if class_name not in comps:      # компонент может называться иначе (KeyLock, CodeLock, DoorController...)
            alt = next((c for c in comps if class_name.lower() in c.lower()), None)
            if alt is None:
                return None
            class_name = alt
        index = comps.index(class_name)
        if (HIDDEN_PIECE_SHIFT and PIECE_COMP is not None and 'BuildingPiece' not in comps
                and index >= PIECE_COMP and not any(k in (prefab or '').lower() for k in NO_HIDDEN_PIECE_KEYS)):
            index += 1
        return index

    def piece_comp_names(self, net_id):
        prefab = self.piece_info.get(net_id)
        if prefab is None and self.world:
            entity = self.world.entities.get(net_id)
            prefab = entity.prefab if entity else None
        if not (self.world and prefab):
            return []
        return [str(c) for c in (self.world.pieces.get(prefab) or {}).get('components', [])]

    def piece_rpc(self, net_id, class_name, rpc_hash, payload=b''):
        prefab = self.piece_info.get(net_id)
        if prefab is None and self.world:
            entity = self.world.entities.get(net_id)
            prefab = entity.prefab if entity else None
        comp = self.piece_comp_index(net_id) if class_name == 'BuildingPiece' else self.real_comp(prefab, class_name)
        if comp is None and class_name == 'Door':      # у ворот компонент может называться иначе
            for alt in ('Gate', 'DoubleDoor', 'Gates'):
                comp = self.real_comp(prefab, alt)
                if comp is not None:
                    break
        if comp is None:
            if class_name == 'Door':
                LOG.warning('DOOR rpc: у префаба %s нет компонента Door/Gate', prefab)
            return None
        return message('Mirror.RpcMessage', varuint(net_id) + bytes([comp])
                       + struct.pack('<H', rpc_hash) + blob(payload))

    def learn_builder_action(self, function, action):
        if self.builder_actions.get(function) == action:
            return
        self.builder_actions[function] = action
        learned = {str(k): v for k, v in self.builder_actions.items() if k not in BUILDER_ACTIONS}
        try:
            self.learned_path.write_text(json.dumps(learned, ensure_ascii=False, indent=1), encoding='utf-8')
        except OSError:
            LOG.exception('LEARNED: не удалось записать %s', self.learned_path)
        LOG.info('LEARNED PlayerBuilder hash=%s -> %s (сохранено в %s)', function, action, self.learned_path.name)

    def lock_initial_bytes(self, net_id, lock, account):
        """Состояние Lock для SpawnMessage (lockType, locked) в выбранном формате."""
        item = str(lock.get('item', 'keylock')).lower()
        name = next((v for k, v in LOCK_VISUAL_NAMES.items() if k in item), item)
        t = LOCK_TYPE_IDS.get(name, 1)
        closed = 1 if lock.get('locked') else 0     # замок виден закрытым/открытым всем одинаково; E по замку переключает
        if getattr(self, 'lock_invert', False):     # /lockinvert: если клиент читает флаг наоборот
            closed ^= 1
        if LOCK_MODE == 'byte':
            return bytes([t & 255, closed])
        if LOCK_MODE == 'varint':
            return varint(t) + bytes([closed])
        if LOCK_MODE == 'int32':
            return struct.pack('<i', t) + bytes([closed])
        return None

    def piece_initial(self, entity):
        """Добавка к начальному состоянию детали в SpawnMessage (вызывается из world.spawn_message)."""
        extra = {}
        skin = self.piece_skins.get(entity.net_id, -1)
        low_prefab = (entity.prefab or '').lower()
        forced = any(k in low_prefab for k in {**getattr(config, 'DEFAULT_COMP_OVERRIDE', {}), **self.__dict__.get('comp_override', {})})
        hp_deploy = entity.net_id not in self.special_ids and any(
            k in low_prefab for k in ('furnace', 'box', 'chest', 'workbench', 'anvil', 'cupboard', 'quarry', 'bag'))
        if config.SKIN_INITIAL_STATE and (skin >= 0 or forced or hp_deploy):
            # BuildingPiece: stability(float), grade(varint), skin(varint), health, maxHealth - клиент берёт скин при спавне
            pc = self.piece_comp_index(entity.net_id)
            if pc is not None:
                ent = self.piece_hp_entry(entity.net_id)
                if self.piece_layout(entity.net_id) == 'hp':
                    extra[pc] = struct.pack('<ff', max(0.0, ent[0]), ent[1])
                    pc = None
            if pc is not None:
                ent = self.piece_hp_entry(entity.net_id)
                extra[pc] = (struct.pack('<f', 1.0) + varint(GRADE_ID_BY_TIER.get(ent[2], 0)) + varint(skin if skin >= 0 else -1)
                             + struct.pack('<ff', max(0.0, ent[0]), ent[1]))
        cup = self.real_comp(entity.prefab, 'Cupboard')
        if cup is not None:     # layouts.Cupboard: Float protectedTime, VarInt costItemLogs/Stones/Metal
            minutes, cost = self.__dict__.get('cup_state', {}).get(entity.net_id, (0.0, (0, 0, 0)))
            extra[cup] = struct.pack('<f', minutes) + b''.join(varint(c) for c in cost)
        lock = self.locks.get(entity.net_id)
        if not lock or LOCK_MODE == 'off':
            return extra
        comp = self.real_comp(entity.prefab, 'Lock')
        data = self.lock_initial_bytes(entity.net_id, lock, getattr(self, '_spawn_account', None))
        if comp is not None and data is not None:
            extra[comp] = data
        return extra

    def respawn_entity(self, net_id, targets):
        """Удаляет объект у клиентов и показывает заново (с текущим Door.opened и Lock из начального состояния)."""
        pend = self.__dict__.setdefault('_resp_pending', set())
        for s in targets:
            if not (s.spawned and net_id in s.visible) or (id(s), net_id) in pend:
                continue
            pend.add((id(s), net_id))
            s.send(message('Mirror.ObjectDestroyMessage', varuint(net_id)))

            def again(s=s):
                pend.discard((id(s), net_id))
                entity = self.world.entities.get(net_id) if self.world else None
                if entity is not None and s.spawned and net_id in s.visible:
                    self._spawn_account = s.account
                    s.send(self.world.spawn_message(entity))
                    self._spawn_account = None
                    self.send_piece_hp(s, net_id)       # SpawnMessage не несёт HP: без этого у детали 0 HP
            asyncio.get_running_loop().call_later(LOCK_RESPAWN_DELAY, again)
