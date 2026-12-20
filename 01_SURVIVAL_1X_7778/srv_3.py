import re

try:
    import urllib.request as _pf_urllib
    _pf_OrigRequest = _pf_urllib.Request

    class _PFRequest(_pf_OrigRequest):
        def __init__(self, *args, **kwargs):
            headers = dict(kwargs.get('headers') or {})
            headers.setdefault('User-Agent',
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
            headers.setdefault('Accept', 'application/json')
            headers.setdefault('Accept-Language', 'en-US,en;q=0.9')
            kwargs['headers'] = headers
            super().__init__(*args, **kwargs)

    _pf_urllib.Request = _PFRequest
except Exception:
    pass

import gc
from boot import *
from boot import _optional_module, _StubCrafting, _StubStore, _HERE_DIR
import config
from session import Session
from config import *


class SrvPart3:
    def _animal_despawn_completed(self, future, expected, player_snapshot):
        # The worker is advisory: never apply a stale proximity result.
        self._animal_despawn_pending = None
        try:
            batches = future.result()
        except Exception:
            LOG.exception('CPU animal proximity worker failed')
            return
        current_players = tuple((s.net_id, tuple(s.position)) for s in self.sessions.values()
                                if s.spawned and s.initialized and not s.dead and not s.respawning)
        if current_players != player_snapshot:
            return  # A player moved, joined, died or left while calculations ran.
        # Queue retirements for future ticks instead of processing a large
        # worker result synchronously in the completion callback.
        queued = self.__dict__.setdefault('_animal_retire_queue', [])
        for nid in batches:
            st = self.animals.get(nid)
            if st is not None and tuple(st['pos']) == expected.get(nid) and nid not in queued:
                queued.append(nid)

    def animal_spawn_tick(self):
        queued = self.__dict__.setdefault('_animal_retire_queue', [])
        if queued:
            nid = queued.pop(0)
            if nid in self.animals:
                self.remove_animal(nid)
            return
        if not ANIMAL_ROAM or not getattr(config, 'ANIMAL_DYNAMIC_SPAWN', False):
            return
        world = self.world
        if not world:
            return
        players = [s for s in self.sessions.values()
                   if s.spawned and s.initialized and not s.dead and not s.respawning]
        # No online players: do not run expensive entity removal/visibility
        # broadcasts. Keep the bounded population dormant until players return.
        if not players:
            return
        # Compare squared distances; avoid sqrt for every animal/player pair.
        despawn_sq = ANIMAL_DESPAWN_DIST * ANIMAL_DESPAWN_DIST
        player_xz = [(s.position[0], s.position[1], s.position[2]) for s in players]
        # Large independent proximity batches run in a separate CPU process.
        # Small batches stay local: IPC costs more than a few distance checks.
        animal_positions = {nid: tuple(st['pos']) for nid, st in list(self.animals.items())}
        pool = getattr(self, '_cpu_pool', None)
        pending = getattr(self, '_animal_despawn_pending', None)
        if pool is not None and len(animal_positions) * max(1, len(player_xz)) >= 400 and pending is None:
            try:
                import asyncio
                from cpu_workers import animal_despawn_batch
                loop = asyncio.get_running_loop()
                snapshot = tuple((s.net_id, tuple(s.position)) for s in players)
                # Spread independent immutable batches across available CPU workers.
                items = list(animal_positions.items())
                workers = max(1, int(getattr(self, '_cpu_workers', 1)))
                batch_size = max(1, (len(items) + workers - 1) // workers)
                jobs = [loop.run_in_executor(pool, animal_despawn_batch,
                        (items[i:i + batch_size], player_xz, despawn_sq))
                        for i in range(0, len(items), batch_size)]
                async def collect():
                    results = await asyncio.gather(*jobs)
                    return [nid for batch in results for nid in batch]
                job = asyncio.create_task(collect(), name='animal-proximity-cpu')
                self._animal_despawn_pending = job
                job.add_done_callback(lambda f, expected=animal_positions, players=snapshot:
                                      self._animal_despawn_completed(f, expected, players))
            except Exception:
                LOG.exception('CPU animal worker dispatch failed')
        elif pending is None:
            # Removing an entity updates world indexes and client visibility.
            # Never retire all animals in one synchronous tick: this previously
            # froze the event loop for ~0.8s even with ZERO players online.
            for nid, (ax, ay, az) in animal_positions.items():
                if not player_xz or all((ax-x)**2 + (ay-y)**2 + (az-z)**2 > despawn_sq
                                        for x, y, z in player_xz):
                    self.remove_animal(nid)
                    break  # at most one expensive removal per spawn cycle
        kinds = [k for k in ANIMAL_STATS if self.animal_prefab(k) in world.pieces]
        if not players or not kinds or len(self.animals) >= ANIMAL_MAX:
            return
        p = random.choice(players)
        ang, r = random.uniform(0, 2 * math.pi), random.uniform(*ANIMAL_SPAWN_RING)
        x, z = p.position[0] + math.cos(ang) * r, p.position[2] + math.sin(ang) * r
        terrain = getattr(world, 'terrain', None)
        try:
            if terrain is not None and terrain.height(x, z) < ANIMAL_MIN_HEIGHT:
                return
            if world.in_zone(x, z):
                return                         # в городах/радтаунах/сейфзонах животных нет
        except Exception:
            pass
        self.spawn_animal(random.choice(kinds), (x, z))

    def decay_tick(self, consume_upkeep=True):
        DOOR_DECAY_MULT, DOOR_LOOT_RADIUS = 0.2, 20.0
        world = self.world
        if not world:
            return
        step = DECAY_PCT_PER_MIN / 100.0 * (DECAY_INTERVAL_TICKS * 0.1 / 60.0)

        # Шкафы обрабатываем один раз, затем индексируем координаты защитных зон.
        guards = []
        door_guards = []
        for cid in tuple(self.cupboards):
            cupboard = world.entities.get(cid)
            if cupboard is None:
                continue
            door_guards.append(cupboard.position)
            if self.cupboard_update(cid, consume_upkeep):
                guards.append(cupboard.position)

        loot_pos = [
            world.entities[bid].position
            for bid, box in tuple(self.boxes.items())
            if bid in world.entities and bid not in self.special_ids and box.get('slots')
        ]

        # Локальные spatial buckets: одна постройка проверяет только соседние клетки,
        # а не все шкафы/ящики сервера. Клетка 32 м покрывает радиусы 30 и 20 м.
        cell_size = 32.0
        def build_grid(points):
            grid = {}
            for point in points:
                key = (int(point[0] // cell_size), int(point[2] // cell_size))
                grid.setdefault(key, []).append(point)
            return grid

        guard_grid = build_grid(guards)
        door_grid = build_grid(door_guards)
        loot_grid = build_grid(loot_pos)

        def near_grid(grid, pos, radius):
            cx, cz = int(pos[0] // cell_size), int(pos[2] // cell_size)
            reach = int(radius // cell_size) + 1
            r2 = radius * radius
            for gx in range(cx - reach, cx + reach + 1):
                for gz in range(cz - reach, cz + reach + 1):
                    for point in grid.get((gx, gz), ()):
                        dx, dz = point[0] - pos[0], point[2] - pos[2]
                        if dx * dx + dz * dz < r2:
                            return True
            return False

        for nid, e in tuple(world.entities.items()):
            if e.kind != 'piece' or nid in self.special_ids:
                continue
            low = (e.prefab or '').lower()
            if TURRET_INDESTRUCTIBLE and 'turret' in low:
                continue
            ent = self.piece_hp_entry(nid)
            is_door = ('door' in low and 'doorway' not in low) or 'gate' in low
            if is_door and (near_grid(door_grid, e.position, CUPBOARD_RADIUS)
                            or near_grid(loot_grid, e.position, DOOR_LOOT_RADIUS)):
                continue
            if near_grid(guard_grid, e.position, CUPBOARD_RADIUS):
                if ent[0] < ent[1]:
                    ent[0] = min(ent[1], ent[0] + ent[1] * step * 4)
                    self.sync_piece_hp(nid)
                continue
            ent[0] -= ent[1] * step * (DOOR_DECAY_MULT if is_door else 1.0)
            if ent[0] <= 0:
                LOG.info('PIECE rotted netId=%s', nid)
                self.spill_container(e)
                pos = tuple(e.position)
                self.retire_entity(e)
                self.queue_collapse(pos)

    async def decay_tick_sliced(self, consume_upkeep=True):
        DOOR_DECAY_MULT, DOOR_LOOT_RADIUS = 0.2, 20.0
        world = self.world
        if not world:
            return
        step = DECAY_PCT_PER_MIN / 100.0 * (DECAY_INTERVAL_TICKS * 0.1 / 60.0)

        # Шкафы обрабатываем один раз, затем индексируем координаты защитных зон.
        guards = []
        door_guards = []
        for _ci, cid in enumerate(tuple(self.cupboards)):
            if _ci and _ci % 1 == 0:
                await asyncio.sleep(0)
            cupboard = world.entities.get(cid)
            if cupboard is None:
                continue
            door_guards.append(cupboard.position)
            if self.cupboard_update(cid, consume_upkeep):
                guards.append(cupboard.position)

        loot_pos = [
            world.entities[bid].position
            for bid, box in tuple(self.boxes.items())
            if bid in world.entities and bid not in self.special_ids and box.get('slots')
        ]

        # Локальные spatial buckets: одна постройка проверяет только соседние клетки,
        # а не все шкафы/ящики сервера. Клетка 32 м покрывает радиусы 30 и 20 м.
        cell_size = 32.0
        def build_grid(points):
            grid = {}
            for point in points:
                key = (int(point[0] // cell_size), int(point[2] // cell_size))
                grid.setdefault(key, []).append(point)
            return grid

        guard_grid = build_grid(guards)
        door_grid = build_grid(door_guards)
        loot_grid = build_grid(loot_pos)

        def near_grid(grid, pos, radius):
            cx, cz = int(pos[0] // cell_size), int(pos[2] // cell_size)
            reach = int(radius // cell_size) + 1
            r2 = radius * radius
            for gx in range(cx - reach, cx + reach + 1):
                for gz in range(cz - reach, cz + reach + 1):
                    for point in grid.get((gx, gz), ()):
                        dx, dz = point[0] - pos[0], point[2] - pos[2]
                        if dx * dx + dz * dz < r2:
                            return True
            return False

        for _ei, (nid, e) in enumerate(tuple(world.entities.items())):
            if _ei and _ei % 16 == 0:
                await asyncio.sleep(0)
            if e.kind != 'piece' or nid in self.special_ids:
                continue
            low = (e.prefab or '').lower()
            if TURRET_INDESTRUCTIBLE and 'turret' in low:
                continue
            ent = self.piece_hp_entry(nid)
            is_door = ('door' in low and 'doorway' not in low) or 'gate' in low
            if is_door and (near_grid(door_grid, e.position, CUPBOARD_RADIUS)
                            or near_grid(loot_grid, e.position, DOOR_LOOT_RADIUS)):
                continue
            if near_grid(guard_grid, e.position, CUPBOARD_RADIUS):
                if ent[0] < ent[1]:
                    ent[0] = min(ent[1], ent[0] + ent[1] * step * 4)
                    self.sync_piece_hp(nid)
                continue
            ent[0] -= ent[1] * step * (DOOR_DECAY_MULT if is_door else 1.0)
            if ent[0] <= 0:
                LOG.info('PIECE rotted netId=%s', nid)
                self.spill_container(e)
                pos = tuple(e.position)
                self.retire_entity(e)
                self.queue_collapse(pos)

    async def decay_tick_parallel(self):
        """Keep upkeep and decay off the long synchronous CPU/IPC path.

        One invocation charges cupboards once and processes each building once.
        The sliced implementation yields to networking between batches.
        """
        await SrvPart3.decay_tick_sliced(self, consume_upkeep=True)

    # --- Сохранение мира в JSON --------------------------------------------------
    def snapshot_pieces(self):
        pieces = []
        for b in self.built:
            net_id = b['id']
            if net_id in self.__dict__.get('_revoked_piece_death_pending', {}):
                continue
            if net_id in self.special_ids or any(k in b['prefab'].lower() for k in NO_PERSIST_KEYS):
                continue
            if self.world and net_id not in self.world.entities:
                continue
            rec = {'prefab': b['prefab'], 'kind': b['kind'],
                   'pos': [round(float(c), 4) for c in b['pos']], 'yaw': round(float(b['yaw']), 4)}
            hp = self.piece_hp.get(net_id)           # [hp, max, тир, базовый max]
            if hp:
                rec['hp'] = [round(float(v), 2) for v in hp]
            if b.get('rot'):
                rec['rot'] = [round(float(v), 5) for v in b['rot']]
            if self.doors.get(net_id):
                rec['open'] = True
            if net_id in self.locks:
                rec['lock'] = self.locks[net_id]
            if self.piece_skins.get(net_id, -1) >= 0:
                rec['skin'] = self.piece_skins[net_id]
            if net_id in self.owners:
                rec['owner'] = self.owners[net_id]
            if net_id in self.__dict__.get('placed_at', {}):
                rec['placed'] = round(self.placed_at[net_id])
            if net_id in self.cupboards:
                rec['cupboard'] = sorted(str(a) for a in self.cupboards[net_id])
            bag = self.bags.get(net_id)
            if bag:
                rec['bag'] = {'owner': bag[0], 'pos': [round(float(c), 4) for c in bag[1]]}
            box = self.boxes.get(net_id)
            if box:
                rec['box'] = {'panel': box['panel'], 'size': box.get('size'),
                              'slots': {str(uid): item_dict(item) for uid, item in box['slots'].items()}}
            fbox = self.boxes.get(QUARRY_FUEL_BASE + net_id)
            if fbox and fbox['slots']:
                rec['qfuel'] = {'panel': fbox['panel'], 'size': fbox.get('size'),
                                'slots': {str(uid): item_dict(item) for uid, item in fbox['slots'].items()}}
            if net_id in self.furnaces:
                f = self.furnaces[net_id]
                rec['furnace'] = {'on': bool(f['on']), 'burn': round(f['burn'], 2), 'prog': round(f['prog'], 2)}
            pieces.append(rec)
        return pieces

    def snapshot_backpacks(self):
        out = []
        for nid, info in self.backpacks.items():
            box = self.boxes.get(nid)
            if (self.world and nid not in self.world.entities) or not box or not box['slots']:
                continue
            out.append({'prefab': info['prefab'], 'pos': [round(float(c), 4) for c in info['pos']],
                        'born': info['born'], 'owner_name': info.get('owner_name', ''),
                        'box': {'panel': box['panel'], 'size': box.get('size'),
                                'slots': {str(uid): item_dict(item) for uid, item in box['slots'].items()}}})
        return out

    def expire_backpacks(self):
        now = time.time()
        for nid, info in list(self.backpacks.items()):
            if now - info['born'] >= BACKPACK_LIFETIME:
                self.remove_special(nid)

    def _load_slots(self, raw):
        valid = {f.name for f in dc_fields(Item)}
        slots = {}
        for uid, data in raw.get('slots', {}).items():
            if isinstance(data, dict) and isinstance(data.get('name'), str):
                slots[int(uid)] = Item(**{k: v for k, v in data.items() if k in valid})
        return slots

    def _restore_backpack(self, rec):
        if time.time() - float(rec.get('born', 0)) >= BACKPACK_LIFETIME:
            return False
        prefab, pos = rec['prefab'], tuple(float(c) for c in rec['pos'])
        entity = self.world.place(prefab, pos, 0.0, ground=False, defer_visibility=True)
        if entity is None:
            return False
        nid = entity.net_id
        box = {'panel': rec['box']['panel'], 'slots': self._load_slots(rec['box'])}
        if rec['box'].get('size'):
            box['size'] = rec['box']['size']
        if box['panel'] == 'loot':
            box['fixed'] = True
        if not box['slots']:
            self.world.retire(entity)
            return False
        self.piece_info[nid] = prefab
        self.boxes[nid] = box
        self.special_ids.add(nid)
        self.backpacks[nid] = {'prefab': prefab, 'pos': list(pos), 'born': float(rec['born']),
                               'owner_name': rec.get('owner_name', '')}
        self.world.refresh_near(entity.position)
        return True

    def snapshot_payload(self):
        pieces = self.snapshot_pieces()
        rec_list = [{'pos': [round(float(c), 3) for c in self.world.entities[n].position], 'yaw': y}
                    for n, y in self.__dict__.get('recycler_meta', {}).items()
                    if self.world and n in self.world.entities]
        payload = json.dumps({'version': 1, 'pieces': pieces, 'backpacks': self.snapshot_backpacks(),
                              'recyclers': rec_list},
                             ensure_ascii=False, sort_keys=True)   # без indent -> C-кодировщик json (в разы быстрее)
        return payload, len(pieces)

    def _write_world(self, payload):
        path = self.world_save_path
        tmp = path.with_name(path.name + '.tmp')
        tmp.write_text(payload, encoding='utf-8')        # сначала во временный файл
        if path.exists():
            os.replace(path, path.with_name(path.name + '.bak'))
        os.replace(tmp, path)                            # атомарная подмена

    def save_world(self, force=False):
        """Синхронное сохранение (выход сервера, /save). Возвращает число деталей или -1."""
        if not self.world or not self._world_loaded:
            return -1
        payload, count = self.snapshot_payload()
        if payload == self._last_save and not force:
            return count
        try:
            self._write_world(payload)
        except OSError:
            LOG.exception('WORLD SAVE failed: %s', self.world_save_path)
            return -1
        self._last_save = payload
        LOG.info('WORLD saved pieces=%s file=%s', count, self.world_save_path.name)
        return count

    async def autosave(self):
        """Cooperative autosave: never run a whole-world json.dumps in the event loop.

        Encode individual records, yielding to network traffic every small batch.
        The world snapshot is captured before encoding, so the saved JSON is
        internally consistent even if players build while encoding runs.
        """
        if not self.world or not self._world_loaded:
            return
        if getattr(self, '_autosave_running', False):
            return
        self._autosave_running = True
        try:
            pieces = self.snapshot_pieces()
            backpacks = self.snapshot_backpacks()
            recyclers = [{'pos': [round(float(c), 3) for c in self.world.entities[n].position], 'yaw': y}
                         for n, y in self.__dict__.get('recycler_meta', {}).items()
                         if self.world and n in self.world.entities]
            # Serialize immutable snapshots outside asyncio. Thousands of
            # tiny json.dumps calls and list joins were starving socket I/O.
            payload = await asyncio.to_thread(
                lambda: json.dumps({'backpacks': backpacks, 'pieces': pieces,
                                    'recyclers': recyclers, 'version': 1},
                                   ensure_ascii=False, sort_keys=True))
            if payload == self._last_save:
                return
            try:
                await asyncio.to_thread(self._write_world, payload)
            except OSError:
                LOG.exception('WORLD SAVE failed: %s', self.world_save_path)
                return
            self._last_save = payload
            LOG.info('WORLD autosave pieces=%s', len(pieces))
        finally:
            self._autosave_running = False

    def _restore_piece(self, rec):
        prefab = rec['prefab']
        pos = tuple(float(c) for c in rec['pos'])
        yaw = float(rec.get('yaw', 0.0))
        rot = tuple(float(v) for v in rec['rot']) if isinstance(rec.get('rot'), list) and len(rec['rot']) == 4 else None
        try:
            entity = self.world.place(prefab, pos, yaw, rot=rot)
        except TypeError:
            entity = self.world.place(prefab, pos, yaw)
        if entity is None:
            LOG.warning('WORLD restore: префаб %s не создан, пропуск', prefab)
            return False
        if abs(entity.position[1] - pos[1]) > 0.02:      # world.place топит деталь по рельефу
            try:
                entity.position = pos
            except (AttributeError, TypeError):
                pass
        net_id = entity.net_id
        self.built.append({'prefab': prefab, 'kind': rec.get('kind', 'other'), 'pos': pos, 'yaw': yaw,
                           'id': net_id, 'dy': 0.0, 'rot': rot})
        self.piece_info[net_id] = prefab
        ent = self.piece_hp_entry(net_id)
        hp = rec.get('hp')
        if isinstance(hp, list) and len(hp) == 4 and all(isinstance(v, (int, float)) for v in hp):
            tier = max(1, min(len(PIECE_TIERS), int(hp[2])))     # старые сохранения с 4 уровнем -> металл
            top = float(hp[3]) * PIECE_TIERS[tier - 1][1]
            ent[:] = [max(1.0, min(float(hp[0]), top)), top, tier, float(hp[3])]
            low_p = prefab.lower().split('/')[-1]
            table = next((float(v) for k, v in PIECE_HP_TABLE if k in low_p), None)
            if tier == 1 and table is not None and abs(ent[3] - table) > 0.5:     # таблица HP изменилась
                full = any(k in low_p for k in VEHICLE_KEYS)       # техника при смене таблицы получает полное HP
                ent[:] = [table if full else min(ent[0], table), table, 1, table]
        if rec.get('open'):
            self.doors[net_id] = True
        if isinstance(rec.get('lock'), dict):
            self.locks[net_id] = rec['lock']
        if rec.get('skin') is not None and int(rec['skin']) >= 0:
            self.piece_skins[net_id] = int(rec['skin'])
        if rec.get('owner'):
            self.owners[net_id] = rec['owner']
        if rec.get('placed'):
            self.__dict__.setdefault('placed_at', {})[net_id] = float(rec['placed'])
        if rec.get('cupboard'):
            self.cupboards[net_id] = set(rec['cupboard'])
        if rec.get('bag'):
            self.bags[net_id] = (rec['bag']['owner'], tuple(float(c) for c in rec['bag']['pos']))
        if isinstance(rec.get('furnace'), dict):
            f = rec['furnace']
            self.furnaces[net_id] = {'on': bool(f.get('on')), 'burn': float(f.get('burn', 0)), 'prog': float(f.get('prog', 0))}
        if rec.get('qfuel'):
            self.boxes[QUARRY_FUEL_BASE + net_id] = {'panel': rec['qfuel'].get('panel', 'loot'),
                                                     'slots': self._load_slots(rec['qfuel']),
                                                     'size': QUARRY_FUEL_SLOTS,
                                                     'only': QUARRY_FUEL_KEY}
        if rec.get('box'):
            slots = self._load_slots(rec['box'])
            box = {'panel': rec['box']['panel'], 'slots': slots}
            if rec['box'].get('size'):
                box['size'] = rec['box']['size']
            self.boxes[net_id] = box
        return True

    def load_world(self):
        path = self.world_save_path
        if not self.world:
            LOG.info('WORLD load: world.py недоступен, сохранения отключены')
            return
        data = None
        for candidate in (path, path.with_name(path.name + '.bak')):
            if not candidate.exists():
                continue
            try:
                data = json.loads(candidate.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                LOG.exception('WORLD save %s повреждён', candidate.name)
                if candidate == path:
                    with contextlib.suppress(OSError):
                        os.replace(path, path.with_name(path.name + '.corrupt'))
                continue
            if candidate != path:
                LOG.warning('WORLD восстановлен из резервной копии %s', candidate.name)
            break
        restored = skipped = 0
        for rec in (data or {}).get('pieces', []):
            try:
                if self._restore_piece(rec):
                    restored += 1
                else:
                    skipped += 1
            except Exception:
                skipped += 1
                LOG.exception('WORLD restore failed: %r', rec)
        for rec in (data or {}).get('recyclers', []):
            with contextlib.suppress(Exception):
                self.spawn_recycler(tuple(rec['pos']), float(rec.get('yaw', 0.0)))
        bags = 0
        for rec in (data or {}).get('backpacks', []):
            try:
                bags += bool(self._restore_backpack(rec))
            except Exception:
                LOG.exception('WORLD restore backpack failed')
        if bags:
            LOG.info('WORLD backpacks restored=%s', bags)
        self._world_loaded = True          # только теперь можно перезаписывать файл
        LOG.info('WORLD loaded pieces=%s skipped=%s file=%s', restored, skipped, path.name)

    # --- Рюкзак с лутом -------------------------------------------------
    def loot_info(self, net_id):
        # Player corpses use the 34-slot playerloot UI, even when their visual prefab is Bale.
        if net_id in self.backpacks and self.boxes.get(net_id, {}).get('panel') == 'playerloot':
            return 'playerloot', 34
        """(panelName, capacity) из LootObject префаба; запасной вариант - по имени префаба."""
        fixed = self.boxes.get(net_id)
        if fixed and fixed.get('fixed'):
            return fixed['panel'], fixed['size']
        prefab = self.piece_info.get(net_id)
        if prefab is None and self.world:
            entity = self.world.entities.get(net_id)
            prefab = entity.prefab if entity else None
        pieces = self.world.pieces if self.world else {}
        pdata = ((pieces.get(prefab) or {}).get('data') or {}) if prefab else {}
        data = pdata.get('LootObject') or pdata.get('Cupboard') or {}
        low = (prefab or '').lower()
        if not data and pdata.get('SmeltingStation'):       # печка: панели в манифесте нет, размер - m_LootContainerSize
            data = {'m_Capacity': 2 + int(pdata['SmeltingStation'].get('m_LootContainerSize') or 0),   # топливо + вход + выход
                    'panelName': FURNACE_PANEL}
        if not data and pdata.get('Recycler'):
            data = {'m_Capacity': RECYCLER_SLOTS, 'panelName': 'recycler'}
        panel = str(data.get('panelName') or '')
        if not panel:
            panel = 'playerloot' if 'backpack' in low else 'bigloot' if ('large' in low or 'bale' in low) else 'loot'
        cap = int(data.get('m_Capacity') or 0) or self.containers.get(panel, (0, 8))[1]
        return panel, cap

    def loot_panel(self):
        extra = [k for k in self.containers if k.lower() not in ('inventory', 'hotbar') and 'equipment' not in k.lower()]
        panel = next((k for k in extra if any(w in k.lower() for w in ('box', 'storage', 'chest', 'loot'))), None) \
            or (extra[0] if extra else None)
        if panel is None:
            return None
        offset, size = self.containers[panel]
        return panel, offset, size

    def backpack_prefab(self, player_corpse=False):
        """Resolve a real client prefab. Never substitute Bale for a player's corpse."""
        if not self.world:
            return None
        pieces = sorted(self.world.pieces)
        if not player_corpse:
            override = self.bag_prefab_override
            if override:
                hit = next((p for p in pieces if p.lower() == override.lower()), None)
                if hit:
                    return hit
        def base(p):
            return p.lower().rsplit('/', 1)[-1].removesuffix('.prefab').replace('.', '_')
        keys = ('backpack', 'player_backpack', 'playerbag', 'player_bag', 'lootbag', 'loot_bag', 'deathbag', 'death_bag')
        candidates = [p for p in pieces if any(k in base(p) for k in keys)
                      and not any(k in base(p) for k in BACKPACK_SKIP)
                      and 'bale' not in base(p)]
        if player_corpse:
            # Prefer the prefab carrying the actual loot component and 34-slot panel.
            def rank(p):
                data = (self.world.pieces[p].get('data') or {})
                loot = data.get('LootObject') or {}
                panel = str(loot.get('panelName') or '').lower()
                return (0 if panel == 'playerloot' else 1 if 'LootObject' in data else 2,
                        0 if 'backpack' in base(p) else 1, len(p))
            found = min(candidates, key=rank) if candidates else None
            if not found:
                LOG.error('CORPSE PREFAB MISSING: no backpack prefab in entity_manifest; Bale deliberately disabled for player corpses')
            return found
        return min(candidates, key=len) if candidates else None

    def spawn_backpack(self, items, position, cap=None, owner_name=None, preserve_slots=False):
        """Возвращает предметы, которые не поместились (или все, если рюкзак создать нельзя)."""
        world, panel, prefab = self.world, self.loot_panel(), self.backpack_prefab(player_corpse=preserve_slots)
        if world is None or panel is None or prefab is None:
            LOG.warning('BACKPACK недоступен (prefab=%s panel=%s): в entity_manifest.json нужен префаб '
                        'backpack, в world_manifest.json - панель контейнера', prefab, panel)
            return list(items.values()) if preserve_slots else list(items)
        name, offset, size = panel
        x, y, z = position
        entity = world.place(prefab, (x, y + 0.15, z), 0.0, ground=False, defer_visibility=True)
        if entity is None:
            return list(items.values()) if preserve_slots else list(items)
        self.piece_info[entity.net_id] = prefab
        if preserve_slots:
            # Player corpse: slots 0..23 inventory, 24..29 hotbar, 30..33 armor.
            name, size = 'playerloot', 34
        elif cap:                                      # мешок фиксированной вместимости (панель loot)
            name, size = ('bigloot' if 'bale' in prefab.lower() and 'bigloot' in self.containers else 'loot' if 'loot' in self.containers else panel[0]), cap
        else:
            name, size = self.loot_info(entity.net_id)
            if 'bale' in prefab.lower() and 'bigloot' in self.containers:
                name = 'bigloot'
                size = self.containers[name][1]
        offset = self.containers.get(name, (0, size))[0]
        if preserve_slots:
            slots = {int(uid): item for uid, item in items.items() if 0 <= int(uid) < size}
        else:
            slots = {offset + i: item for i, item in enumerate(items[:size])}
        self.boxes[entity.net_id] = {'panel': name, 'slots': slots, 'size': size}
        if cap:
            self.boxes[entity.net_id]['fixed'] = True
        self.special_ids.add(entity.net_id)
        self.backpacks[entity.net_id] = {'prefab': prefab, 'pos': [float(c) for c in entity.position], 'born': time.time(), 'owner_name': owner_name or ''}
        world.refresh_near(entity.position)  # metadata and inventory are installed before SpawnMessage
        asyncio.get_running_loop().call_later(BACKPACK_LIFETIME, self.remove_special, entity.net_id)
        LOG.info('BACKPACK netId=%s prefab=%s panel=%s owner=%r items=%s',
                 entity.net_id, prefab, name, owner_name, len(slots))
        return [item for uid, item in items.items() if not 0 <= int(uid) < size] if preserve_slots else list(items[size:])

    def remove_special(self, net_id):
        entity = self.world.entities.get(net_id) if self.world else None
        for session in list(self.sessions.values()):     # явно гасим сущность (звук взрыва)
            if session.spawned:
                session.send(message('Mirror.ObjectDestroyMessage', varuint(net_id)))
                session.visible.discard(net_id)
        if entity is not None:
            self.retire_entity(entity)
        else:
            self.forget_piece(net_id)

    def check_backpack(self, net_id):
        if self.boxes.get(net_id, {}).get('panel') == 'recycler':
            return                      # переработчик - постоянный объект, пустой не удаляем
        if net_id in self.special_ids and not self.boxes.get(net_id, {}).get('slots'):
            self.remove_special(net_id)

    def loot_set_message(self, session, panel, box, offset, size, target):
        """PlayerLoot.TargetSetContainer(string panel, int[] ids, int[] amounts, float[] durabilities,
        int[] ammos, int[] skins, uint targetNetId) - реальная сигнатура из клиента.
        Содержимое слотов едет прямо в этом RPC (массивы по size элементов, индекс i = слот offset+i)."""
        spec = RPCS['Oxide.PlayerLoot$$TargetSetContainer']
        world_items = self.world.items if self.world and getattr(self.world, 'items', None) else {}
        ids, amounts, durs, ammos, skins = [], [], [], [], []
        for i in range(size):
            item = box['slots'].get(offset + i)
            if item is None:
                ids.append(-1)
                amounts.append(0)
                durs.append(-1.0)
                ammos.append(-1)
                skins.append(0)
                continue
            ids.append(int(world_items.get(item.name, {}).get('id', -1)))
            amounts.append(int(item.amount))
            durs.append(float(item.durability))
            ammos.append(int(item.ammo))
            skins.append(int(item.skin))

        def arr(values, enc):
            return varuint(len(values) + 1) + b''.join(enc(v) for v in values)
        payload = (string(panel) + arr(ids, varint) + arr(amounts, varint)
                   + arr(durs, lambda v: struct.pack('<f', v)) + arr(ammos, varint)
                   + arr(skins, varint) + varuint(target))
        component = self.component_index(spec['class'])
        line = f'RPC>> PlayerLoot.TargetSetContainer panel={panel} target={target} size={size} ids={ids}'
        session.trace.append(line)
        LOG.info('[netId=%s] %s', session.net_id, line)
        return message('Mirror.RpcMessage', varuint(session.net_id) + bytes([component])
                       + struct.pack('<H', spec['hash']) + blob(payload))

    def drop_entity(self, item, pos):
        """world.drop + поиск созданной сущности (drop может не возвращать её)."""
        w = self.world
        before = set(w.entities)
        try:
            result = w.drop(item, tuple(pos))
        except Exception:
            LOG.exception('drop_entity failed')
            return None
        if result is not None and hasattr(result, 'net_id'):
            return result
        new = [w.entities[i] for i in set(w.entities) - before]
        return new[0] if new else None

    def explosive_pickup_prefab(self):
        """Единственная модель заряда в манифесте - Explosive Charge_Pickup (ItemPickup)."""
        if not self.world:
            return None
        return next((p for p in sorted(self.world.pieces)
                     if 'explosive' in p.lower() and 'pickup' in p.lower()), None)

    def spawn_charge(self, item_name, pos, yaw=0.0):
        """Заряд в мире ровно в точке pos (world.place/drop прижимают к рельефу)."""
        world = self.world
        _w = _optional_module('world')
        if world is None or _w is None:
            return None
        prefab = self.explosive_pickup_prefab()
        if prefab is None:
            placed = self.explosive_prefab()
            if placed is None:
                return self.drop_entity(Item(item_name), pos)
            entity = _w.Entity(world.next_id, 'piece', placed, tuple(pos), float(yaw), health=1, max_health=1)
        else:
            entity = _w.Entity(world.next_id, 'piece', prefab, tuple(pos), float(yaw), health=1, max_health=1)
        world.add(entity)
        self.special_ids.add(entity.net_id)          # до показа клиентам: не подбирается, не гниёт
        for s in list(self.sessions.values()):
            if s.spawned:
                world.update_visibility(s)
        return entity

    def explosive_prefab(self):
        if not self.world:
            return None
        found = [p for p in sorted(self.world.pieces) if any(k in p.lower() for k in ('explosive', 'c4'))]
        good = [p for p in found if 'pickup' not in p.lower()]
        return good[0] if good else None   # Pickup-префаб - это подбираемый предмет, не заряд

    def explosion_prefab(self):
        if self._fx_prefab is False:
            pieces = sorted(self.world.pieces) if self.world else []
            self._fx_prefab = None
            for key in EXPLOSION_PREFAB_KEYS:
                self._fx_prefab = next((p for p in pieces if key in p.lower().replace('.', '_')
                                        and 'icon' not in p.lower() and 'decal' not in p.lower()), None)
                if self._fx_prefab:
                    break
            if self._fx_prefab is None:
                cands = [p for p in pieces if any(k in p.lower() for k in ('explo', 'fx', 'effect', 'rocket', 'c4', 'boom'))]
                LOG.warning('EXPLOSION FX кандидаты в манифесте: %s', cands[:40])
                LOG.warning('EXPLOSION FX: в entity_manifest.json нет префаба взрыва; задайте '
                            'EXPLOSION_FX_TYPE (RpcHitFx) или добавьте префаб')
        return self._fx_prefab

    def component_index(self, class_name):
        """Индекс сетевого компонента по полному или короткому имени класса."""
        if class_name in COMPONENTS:
            return COMPONENTS[class_name]
        return COMPONENTS.get(class_name.split('.')[-1])

    def refresh_entity(self, entity):
        """Переотправляет деталь клиентам (после смены позиции)."""
        drv0 = self.__dict__.get('vehicle_drivers', {}).get(entity.net_id)
        if drv0 is not None and getattr(drv0, 'vehicle_id', None) == entity.net_id:
            return          # водитель внутри: пересоздание техники у клиента ломает посадку и не даёт выйти
        for s in list(self.sessions.values()):
            if s.spawned and entity.net_id in s.visible:
                s.send(message('Mirror.ObjectDestroyMessage', varuint(entity.net_id)))
                s.visible.discard(entity.net_id)
        if self.world:
            for s in list(self.sessions.values()):
                if s.spawned:
                    self.world.update_visibility(s, force=True)
        # водитель внутри пересозданной техники: клиент потерял authority - отдаём заново
        drv = self.__dict__.get('vehicle_drivers', {}).get(entity.net_id)
        if drv is not None and getattr(drv, 'vehicle_id', None) == entity.net_id:
            loop = asyncio.get_running_loop()
            for delay in (0.2, 0.8, 2.0):
                loop.call_later(delay, drv.set_vehicle_owner, entity.net_id, True)

    def toggle_snow_machine(self, net_id):
        """Снежная машина: SyncVar status (VarInt) компонента SnowMachine, 0 - выкл, 1 - вкл."""
        state = self.__dict__.setdefault('snow_state', {})
        now = time.monotonic()
        if now - self.door_last.get(('snow', net_id), -100.0) < 0.5:
            return True
        self.door_last[('snow', net_id)] = now
        entity = self.world.entities.get(net_id) if self.world else None
        comp = self.real_comp(entity.prefab, 'SnowMachine') if entity else None
        if comp is None:
            return True
        state[net_id] = 0 if state.get(net_id) else 1
        body = struct.pack('<Q', 0) + varuint(1) + varint(state[net_id])
        raw = message('Mirror.EntityStateMessage', varuint(net_id)
                      + blob(varuint(1 << comp) + bytes([len(body) & 255]) + body))
        for s in list(self.sessions.values()):
            if s.spawned and net_id in s.visible:
                s.send(raw)
        LOG.info('SNOW machine netId=%s status=%s comp=%s', net_id, state[net_id], comp)
        return True

    def all_purchased(self):
        return sorted(self.known_items().values())

    def known_items(self):
        names = set(self.items) | set(EXTRA_ITEMS)
        names |= set(getattr(self.world, 'items', {}) or {}) if self.world else set()
        return {n.lower(): n for n in names}

    def canonical_item(self, name):
        """Имя предмета как в клиенте. None - такого предмета нет (клиент от него падает)."""
        known = self.known_items()
        low = name.lower().replace('riffle', 'rifle')
        if low in known:
            return known[low]
        close = difflib.get_close_matches(low, list(known), 1, 0.86)
        return known[close[0]] if close else None

    # --- Приписка игрока (Admin): хранится в PlayerStore (players.json, поля tag/is_admin) ----------
    def load_tag(self, account):
        return self.store.get_admin(account)[1]

    def set_tag(self, account, tag):
        from network_shared_state import set_role
        self.store.set_tag(account, tag)
        role = str(tag or '').strip().lower()
        if role in ('admin','moderator','media') or not role:
            set_role(account, role or 'none', 'in-game-tag')

    def persist_tags(self):
        pass        # PlayerStore сам пишет tag/is_admin вместе с остальным

    def nickname(self, account):
        """Читаемый ник: сохранённый через /name, иначе стабильный 'Bold Wolf' из аккаунта."""
        if account in self.names:
            return self.names[account]
        base = f'Player {account[-4:]}' if account else 'Player'   # пока PlayFab-ник не получен
        taken = {s.name for s in self.sessions.values()}
        name, n = base, 2
        while name in taken:
            name, n = f'{base} {n}', n + 1
        return name

    def _playfab_lookup(self, ticket):
        """Синхронный запрос Client/GetAccountInfo по сессионному билету игрока."""
        import urllib.request
        ticket = ticket or ''
        titles = [PLAYFAB_TITLE_ID] if PLAYFAB_TITLE_ID else []
        # Если TitleId не задан - пробуем короткие hex-сегменты билета (формат билета зависит от тайтла)
        titles += [p for p in ticket.split('-') if 3 <= len(p) <= 6 and all(c in '0123456789abcdefABCDEF' for c in p)]
        LOG.info('NAME lookup: ticket parts=%s candidates=%s', [len(p) for p in ticket.split('-')], titles)
        for title in dict.fromkeys(titles):
            request = urllib.request.Request(
                f'https://{title}.playfabapi.com/Client/GetAccountInfo', data=b'{}',
                headers={'Content-Type': 'application/json', 'X-Authorization': ticket})
            try:
                with urllib.request.urlopen(request, timeout=4) as response:
                    data = json.loads(response.read().decode('utf-8'))
            except Exception as exc:       # нет сети / не тот TitleId / билет не принят
                LOG.info('NAME lookup title=%s failed: %s', title, exc)
                continue
            info = (data.get('data') or {}).get('AccountInfo') or {}
            name = (info.get('TitleInfo') or {}).get('DisplayName') or info.get('Username')
            if name:
                return name
        return None

    def _playfab_report(self, secret, players, presence=()):
        """Admin/SetTitleData: пишет число игроков в Title Data (ключ PLAYFAB_REPORT_KEY)."""
        import urllib.request
        body = json.dumps({'Key': os.environ.get('REVOKED_PRIMARY_REPORT_KEY', 'server_players_' + os.environ.get('REVOKED_SERVER_ID', 'survival_3x')), 'Value': json.dumps(
            {'name': self.server_name, 'players': players, 'max': self.max_players, 'time': int(time.time())})}).encode()
        request = urllib.request.Request(
            f'https://{PLAYFAB_TITLE_ID}.playfabapi.com/Admin/SetTitleData', data=body,
            headers={'Content-Type': 'application/json', 'X-SecretKey': secret})
        with urllib.request.urlopen(request, timeout=6) as response:
            result = json.loads(response.read().decode('utf-8')).get('code')
        # Separate Title Data key read by GetServersList. A zero ping is
        # explicitly marked as unknown; do not present it as measured RTT.
        stats = {
            'name': self.server_name, 'server_id': os.environ.get('REVOKED_SERVER_ID', 'survival_3x'),
            'port': int(os.environ.get('REVOKED_PORT', '7777')),
            'players': int(players), 'capacity': int(self.max_players),
            'ping': -1, 'ping_available': False,
            'updated_at': int(time.time()),
        }
        stats_body = json.dumps({
            'Key': 'server_stats_' + os.environ.get('REVOKED_SERVER_ID', 'survival_3x'), 'Value': json.dumps(stats)
        }).encode()
        stats_request = urllib.request.Request(
            f'https://{PLAYFAB_TITLE_ID}.playfabapi.com/Admin/SetTitleData',
            data=stats_body,
            headers={'Content-Type': 'application/json', 'X-SecretKey': secret})
        with urllib.request.urlopen(stats_request, timeout=6) as response:
            stats_code = json.loads(response.read().decode('utf-8')).get('code')
        if stats_code != 200:
            raise RuntimeError('PlayFab stats update failed: %s' % stats_code)
        # Internal Title Data is never returned to arbitrary clients.
        try:
            self._playfab_admin_call('Server/SetTitleInternalData', {
                'Key':'revoked_presence_'+stats['server_id'],
                'Value':json.dumps({'updated_at':stats['updated_at'], 'accounts':list(presence)},separators=(',',':'))})
        except Exception:
            LOG.warning('PLAYFAB: private friend presence unavailable')
        return result

    server_name = os.environ.get('REVOKED_PRIMARY_NAME', '[GLOBAL] REVOKED SURVIVAL X3')
    max_players = MAX_PLAYERS

    def _playfab_live_fetch(self, secret):
        from playfab_live_catalog import fetch_published
        server_id = os.environ.get('REVOKED_SERVER_ID', os.environ.get('REVOKED_MODE', 'survival_1x'))
        port = int(os.environ.get('REVOKED_PORT', '7778'))
        return fetch_published(PLAYFAB_TITLE_ID, secret, server_id, port)

    def _playfab_secret(self):
        secret = os.environ.get('PLAYFAB_SECRET_KEY', '').strip()
        path = HERE / PLAYFAB_SECRET_FILE
        if not secret and path.exists():
            secret = path.read_text(encoding='utf-8-sig').strip()
        return secret

    async def playfab_live_loop(self, secret=None):
        secret = secret or self._playfab_secret()
        if not secret or not PLAYFAB_TITLE_ID:
            LOG.warning('PLAYFAB: нет секретного ключа (%s) или TitleId - имя и макс. игроков из live-ревизии не читаются',
                        PLAYFAB_SECRET_FILE)
            return
        while True:
            try:
                name, maxp, ver, rev = await self._pf_run(self._playfab_live_fetch, secret)
                LOG.info('PLAYFAB live revision v%s.%s: name=%r max=%s', ver, rev, name, maxp)
                changed = False
                if name and name != self.server_name:
                    self.server_name, changed = name, True
                if maxp and maxp != self.max_players:
                    self.max_players, changed = maxp, True
                if changed:
                    LOG.info('PLAYFAB live revision v%s.%s: name=%r max=%s', ver, rev, self.server_name, self.max_players)
                    self.update_server_info()
                elif not name and not maxp:
                    LOG.warning('PLAYFAB live revision v%s.%s: имя/макс. игроков не найдены (проверьте PLAYFAB_*_PATTERNS)', ver, rev)
            except Exception as exc:
                LOG.warning('PLAYFAB: live-ревизия не прочитана: %s', exc)
            await asyncio.sleep(PLAYFAB_LIVE_INTERVAL)

    async def playfab_report_loop(self):
        secret = self._playfab_secret()
        if not secret or not PLAYFAB_TITLE_ID:
            LOG.info('PLAYFAB: нет секретного ключа (%s или PLAYFAB_SECRET_KEY) - число игроков не отправляется',
                     PLAYFAB_SECRET_FILE)
            return
        last, last_time = None, 0.0
        retry_at = 0.0
        while True:
            players = sum(1 for s in set(self.sessions.values()) if s.spawned and not getattr(s, 'is_test_bot', False))
            from friend_presence import verified_accounts
            presence = verified_accounts(self.sessions.values())
            snapshot = (players, presence)
            # Joining/leaving 40+ players should not create a new API request every 2 s.
            # Publish immediately at boot, then coalesce changes for 15 seconds.
            elapsed = time.monotonic() - last_time
            if time.monotonic() >= retry_at and (last is None or (snapshot != last and elapsed >= 15.0)
                    or elapsed >= PLAYFAB_REPORT_INTERVAL):
                try:
                    code = await self._pf_run(self._playfab_report, secret, players, presence)
                    if snapshot != last:
                        LOG.info('PLAYFAB: игроков %s отправлено (code=%s, ключ %s)', players, code, PLAYFAB_REPORT_KEY)
                    last, last_time = snapshot, time.monotonic()
                except Exception as exc:        # нет сети / неверный ключ: пробуем снова через интервал
                    LOG.warning('PLAYFAB: не удалось отправить число игроков: %s', exc)
                    last_time = time.monotonic()
                    retry_at = last_time + 15.0
            await asyncio.sleep(2.0)

    def schedule_play_history(self, session):
        from play_history import enqueue
        enqueue(self, session)

    async def playfab_admin_display_name(self, account):
        try:
            secret = self._playfab_secret()
            if not secret or not account or not PLAYFAB_TITLE_ID:
                return None
            info = await self._pf_run(self._playfab_admin_call,
                                      'Admin/GetUserAccountInfo', {'PlayFabId': account})
            user = (info.get('data') or {}).get('UserInfo') or {}
            title_info = user.get('TitleInfo') or {}
            name = title_info.get('DisplayName') or user.get('Username') or None
            if name:
                return name
            try:
                prof = await self._pf_run(self._playfab_admin_call,
                                          'Admin/GetProfile', {'PlayFabId': account})
                profile = (prof.get('data') or {}).get('Profile') or {}
                for key in ('DisplayName', 'Username', 'Nickname', 'PlayerName', 'Name'):
                    value = profile.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
            except Exception:
                pass
            LOG.info('NAME admin lookup account=%s: DisplayName пуст', account)
            return None
        except Exception as exc:
            LOG.warning('NAME admin lookup failed account=%s: %s', account, exc)
            return None

    async def playfab_display_name(self, ticket):
        try:
            return await self._pf_run(self._playfab_lookup, ticket)
        except Exception:
            LOG.exception('NAME lookup crashed')
            return None

    def set_nickname(self, account, nick):
        nick = clean_text(nick, 24) or nick[:0] or 'Player'
        self.names[account] = nick
        try:
            self.names_path.write_text(json.dumps(self.names, ensure_ascii=False, indent=1), encoding='utf-8')
        except OSError:
            LOG.warning('names.json не записан')
        return nick

    def players_list_messages(self, viewer, component=None, plain=False):
        """PlayersList.RpcUpdateList(string[] pids, string[] nicks, bool[] prms, int[] lvls) - список игроков
        в меню паузы: id аккаунта, ник (админам с красной припиской), премиум-флаг, уровень."""
        spec = RPCS['Oxide.PlayersList$$RpcUpdateList']      # hash 37914 = сигнатура с 4 массивами
        pids, nicks, prms, lvls = [], [], [], []
        unique = {}
        for s in sorted((s for s in self.sessions.values() if s.spawned and not s.kicked), key=lambda s: s.net_id):
            unique[s.account or str(s.net_id)] = s      # один аккаунт - одна строка (берём самую свежую сессию)
        for s in sorted(unique.values(), key=lambda s: s.net_id):
            pids.append(s.account or str(s.net_id))
            nicks.append(s.name if plain else s.display_name_for(viewer))
            prms.append(False)
            lvls.append(int(s.level))
        if component is None:
            component = self.component_index('PlayersList')
        if component is None:
            component = self.list_comp
        if component is None:
            return []
        if LOG.isEnabledFor(10):
            LOG.debug('PLAYERS LIST comp=%s to=%s pids=%r nicks=%r', component, viewer.net_id, pids, nicks)

        def arr(values, enc):
            return varuint(len(values) + 1) + b''.join(enc(v) for v in values)
        payload = blob(arr(pids, string) + arr(nicks, string) + arr(prms, lambda v: bytes([1 if v else 0]))
                       + arr(lvls, varint))
        return [message('Mirror.RpcMessage', varuint(PLAYERS_LIST_NET_ID) + bytes([component])
                        + struct.pack('<H', spec['hash']) + payload)]

    # Рассылка списка игроков раньше шла при КАЖДОМ входе/выходе/смене ника каждому клиенту (O(N^2)),
    # причём 80% рассылок были точными дублями. Теперь: события сливаются в одну рассылку (debounce),
    # а клиенту шлём только если его список/инфо о сервере реально изменились.
    INFO_DEBOUNCE = 0.25

    def update_server_info(self, force=None):
        """Имя сервера, онлайн и список игроков - всем, кто уже вошёл в игру (с debounce и дедупликацией).
        force=<сессия> - гарантированно переслать этой сессии (клиент мог пересоздать UI)."""
        if force is not None:
            force._info_sig = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_server_info()
            return
        if getattr(self, '_info_handle', None) is None:
            self._info_handle = loop.call_later(self.INFO_DEBOUNCE, self._flush_server_info)

    def _flush_server_info(self):
        self._info_handle = None
        for s in list(self.sessions.values()):
            if not s.initialized:
                continue
            try:
                # сначала список (клиент запоминает playersCount), потом инфо о сервере - она рисует "N/32"
                msgs = self.players_list_messages(s)
                info = s.rpc('Oxide.PlayerManager', 'TargetUpdateServerInfo', self.server_name, self.max_players)
                sig = hash((b''.join(m for m in msgs if m), info))
                if getattr(s, '_info_sig', None) == sig:
                    continue
                s._info_sig = sig
                s.send(*msgs, info)
            except Exception:
                LOG.exception('server info update failed netId=%s', s.net_id)

    def scene_spawn(self):
        return message('Mirror.SpawnMessage', varuint(1000000) + b'\x00\x00'
                       + varuint(14923768562166865302) + varuint(0)
                       + struct.pack('<3f4f3f', 0, 0, 0, 0, 0, 0, 1, 1, 1, 1) + blob(b''))

    def _client_log_candidates(self):
        if PLAYER_LOG_PATH:
            files = [Path(PLAYER_LOG_PATH)]
        else:
            base = Path(os.environ.get('USERPROFILE') or Path.home()) / 'AppData' / 'LocalLow'
            files = list(base.glob('*/*/Player.log')) + list(base.glob('*/*/Player-prev.log'))
        found = []
        for f in files:
            try:
                if f.is_file():
                    found.append((f.stat().st_mtime, f))
            except OSError:
                pass
        return sorted(found, reverse=True)

    async def save_client_log(self, net_id, delay=2.0, force=False):
        """Копия свежего Player.log клиента в client_logs/ + хвост в server.log (для разбора вылетов)."""
        await asyncio.sleep(delay)
        found = await asyncio.to_thread(self._client_log_candidates)
        if not found:
            LOG.info('CLIENT LOG: Player.log не найден (задайте PLAYER_LOG_PATH в server.py)')
            return None
        mtime, src = found[0]
        if not force and mtime <= getattr(self, '_client_log_mtime', 0.0):
            return None                      # этот лог уже сохраняли

        def work():
            data = src.read_bytes()
            out_dir = HERE / 'client_logs'
            out_dir.mkdir(exist_ok=True)
            dst = out_dir / f'{src.stem}_{time.strftime("%Y%m%d_%H%M%S")}_netId{net_id}.log'
            dst.write_bytes(data)
            return dst, data.decode('utf-8', errors='replace').splitlines()[-PLAYER_LOG_TAIL:]
        try:
            dst, tail = await asyncio.to_thread(work)
        except OSError:
            LOG.exception('CLIENT LOG: не удалось прочитать %s', src)
            return None
        self._client_log_mtime = mtime
        LOG.info('CLIENT LOG saved %s (источник %s)', dst.name, src)
        for line in tail:
            LOG.info('CLIENT> %s', line)
        return dst

    def now(self):
        return time.monotonic() - self.started

    # --- Наказания: кик/бан на сервере + PlayFab + по IP + по устройству -------------------------
    def _playfab_admin_call(self, path, body):
        import urllib.request
        secret = self._playfab_secret()
        if not secret or not PLAYFAB_TITLE_ID:
            raise RuntimeError('нет секретного ключа PlayFab')
        request = urllib.request.Request(
            f'https://{PLAYFAB_TITLE_ID}.playfabapi.com/{path}', data=json.dumps(body).encode(),
            headers={'Content-Type': 'application/json', 'X-SecretKey': secret})
        with urllib.request.urlopen(request, timeout=8) as response:
            return json.loads(response.read().decode('utf-8'))

    @staticmethod
    def _public_ip(ip):
        import ipaddress
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return not (a.is_loopback or a.is_private or a.is_link_local or a.is_unspecified)

    def punish_text(self, kind, name, reason, expires=None, by='SERVER'):
        from moderation_v2 import clean_notice
        action = {'kick': 'кикнул', 'ban': 'забанил'}.get(kind, kind)
        text = f'{clean_notice(by)} {action} {clean_notice(name)}. Причина: {clean_notice(reason)}'
        if kind == 'ban':
            text += ' (навсегда)' if expires is None else ' (на ' + self.fmt_span(max(1, expires - time.time())) + ')'
        return '<color=red>SERVER:</color> ' + text

    def punish(self, target, kind, reason, expires=None, by='SERVER', account=None, by_account=None):
        """Kick never bans. Ban applies only to the selected verified PlayFab ID."""
        from moderation_v2 import moderation_audit, clean_notice
        if kind not in ('kick', 'ban'):
            raise ValueError('unsupported punishment')
        account = account or (target.account if target is not None else None)
        if kind == 'ban' and not account:
            raise ValueError('a PlayFab account is required to ban')
        name = target.name if target is not None else (account or '?')
        name = clean_notice(name)
        reason = clean_notice(reason)
        by = clean_notice(by)
        self.announce_punish(self.punish_text(kind, name, reason, expires, by=by))
        LOG.warning('PUNISH kind=%s admin_name=%s admin_id=%s target_name=%s target_id=%s reason=%s expires=%s',
                    kind, by, by_account or 'SYSTEM', name, account, reason, expires)
        moderation_audit(HERE, kind, by, by_account or 'SYSTEM', name, account, reason, expires)
        if kind == 'ban':
            bans = self.load_bans()
            bans[account] = {'reason':reason,'expires':expires,'by':by,
                             'by_account':by_account or 'SYSTEM', 'pf':[], 'name':name}
            self.save_bans()
            asyncio.get_running_loop().create_task(self.playfab_ban(account, reason, expires, ''))
        if target is not None:
            span = '' if kind == 'kick' else (' (бан навсегда)' if expires is None
                                              else f' (бан на {self.fmt_span(max(1, expires-time.time()))})')
            target.send(target.rpc('Oxide.PlayerManager', 'TargetKick', f'<color=red>SERVER:</color> {reason}{span}'))
            asyncio.get_running_loop().call_later(0.4, target.writer.close)

    async def playfab_ban(self, account, reason, expires, ip='', offline=False, extra_accounts=(), extra_ips=()):
        """Admin/BanUsers, strictly one PlayFabId. Never make IP or linked-alts bans."""
        if not account:
            return
        from moderation_v2 import clean_notice
        item = {'PlayFabId': str(account), 'Reason': clean_notice(reason)[:140]}
        if expires is not None:
            item['DurationInHours'] = max(1, math.ceil((expires-time.time()) / 3600))
        try:
            data = await self._pf_run(self._playfab_admin_call, 'Admin/BanUsers', {'Bans':[item]})
            ids = [b.get('BanId') for b in ((data.get('data') or {}).get('BanData') or []) if b.get('BanId')]
            entry = self.load_bans().get(account)
            if entry is None:
                # An unban may have happened while the HTTP ban request was pending.
                await self._pf_run(self._playfab_admin_call, 'Admin/RevokeAllBansForUser', {'PlayFabId':account})
                LOG.warning('PLAYFAB BAN race undone account=%s banids=%s', account, ids)
                return
            if isinstance(entry, dict) and entry.get('reason') == clean_notice(reason) and entry.get('expires') == expires:
                entry['pf'] = ids
                self.save_bans()
            LOG.info('PLAYFAB BAN account=%s BanId=%s', account, ids)
        except Exception as exc:
            LOG.warning('PLAYFAB BAN failed account=%s: %s', account, exc)

    async def playfab_unban(self, account, ban_ids=()):
        try:
            await self._pf_run(self._playfab_admin_call, 'Admin/RevokeAllBansForUser', {'PlayFabId': account})
            if ban_ids:
                await self._pf_run(self._playfab_admin_call, 'Admin/RevokeBans', {'BanIds': list(ban_ids)})
            LOG.info('PLAYFAB UNBAN account=%s', account)
        except Exception as exc:
            LOG.warning('PLAYFAB UNBAN failed account=%s: %s', account, exc)

    # --- Пул потоков PlayFab: сетевые запросы не должны занимать общий executor (сохранение мира/игроков) ---
    def _pf_run(self, fn, *args):
        pool = self.__dict__.get('_pf_pool')
        if pool is None:
            from concurrent.futures import ThreadPoolExecutor
            pool = self._pf_pool = ThreadPoolExecutor(max_workers=PLAYFAB_THREADS, thread_name_prefix='playfab', initializer=__import__('cpu_workers').background_affinity)
        return asyncio.get_running_loop().run_in_executor(pool, fn, *args)

    def _playfab_devices_sync(self, account):
        """Все «железные»/привязанные идентификаторы аккаунта из PlayFab: Android/iOS/CustomId/Steam/Google/..."""
        info = ((self._playfab_admin_call('Admin/GetUserAccountInfo', {'PlayFabId': account}).get('data') or {})
                .get('UserInfo') or {})
        ids = []
        for key, value in info.items():
            if not (key.endswith('Info') and isinstance(value, dict)) or key in ('TitleInfo', 'PrivateInfo'):
                continue
            prefix = key[:-4].lower()
            for sub_key, sub_value in value.items():
                if sub_key.endswith('Id') and sub_key != 'PlayFabId' and isinstance(sub_value, (str, int)) and sub_value != '':
                    ids.append(f'{prefix}:{sub_value}')
        return sorted(set(ids))

    def _playfab_verify_sync(self, ticket):
        """Server/AuthenticateSessionTicket: настоящий PlayFabId владельца билета, None - билет недействителен.
        Сетевые сбои поднимаются исключением (это не то же самое, что «билет плохой»)."""
        import urllib.error
        try:
            data = self._playfab_admin_call('Server/AuthenticateSessionTicket', {'SessionTicket': ticket})
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401, 403):
                return None
            raise
        data = data.get('data') or {}
        if data.get('IsSessionTicketExpired'):
            return None
        return ((data.get('UserInfo') or {}).get('PlayFabId')) or None

    async def login_identity(self, claimed, ticket):
        """Возвращает (account, devices). account берётся из PlayFab по билету, а не со слов клиента:
        иначе любой мог зайти под чужим/новым ID (обход бана, угон админки). Исключение ProtocolError - отказ во входе."""
        if __import__('os').environ.get('REVOKED_LOCAL_AUTH', '0') == '1':
            local_id = (claimed or '').strip()
            if not local_id:
                raise ProtocolError('auth: локальный режим - нет PlayFabId')
            if not self.__dict__.get('_warned_localauth'):
                self._warned_localauth = True
                LOG.warning('AUTH LOCAL MODE: PlayFab недоступен, принимаю AccountId клиента')
            LOG.info('AUTH LOCAL MODE account=%s', local_id)
            return local_id, []

        if not PLAYFAB_VERIFY_TICKET:
            raise ProtocolError('auth: обязательная проверка PlayFab отключена в конфигурации')
        if not self._playfab_secret() or not PLAYFAB_TITLE_ID:
            if not self.__dict__.get('_warned_noverify'):
                self._warned_noverify = True
                LOG.error('AUTH: PlayFab TitleId/Secret отсутствует. Fail-closed: вход запрещён, клиентский account не принимается.')
            # НИКОГДА не доверяем claimed account: его можно подменить и обойти бан.
            raise ProtocolError('auth: сервер не настроен (PlayFab TitleId/Secret отсутствует)')
        if not ticket:
            raise ProtocolError('auth: нет сессионного билета PlayFab')
        try:
            pfid = await self._pf_run(self._playfab_verify_sync, ticket)
        except Exception as exc:
            LOG.warning('AUTH PlayFab недоступен: %s', exc)
            # Fail-closed независимо от PLAYFAB_VERIFY_FAIL_OPEN: никаких входов по client-supplied ID.
            raise ProtocolError('auth: PlayFab недоступен, повторите вход через минуту')
        if not pfid:
            LOG.warning('AUTH недействительный билет (claimed=%s)', claimed)
            raise ProtocolError('auth: недействительный билет PlayFab')
        if claimed and claimed != pfid:
            LOG.warning('AUTH подмена account: клиент назвал %s, билет принадлежит %s', claimed, pfid)
        # The ticket is authoritative. Extra device-lookup API calls are unnecessary
        # for login authorization and used to deny legitimate players on transient errors.
        return pfid, []

    # --- История идентификаторов (аккаунт -> IP, устройства): нужна, чтобы бан цеплял альты ----------------
    def load_idents(self):
        if self.__dict__.get('_idents') is None:
            try:
                self._idents = dict(json.loads((HERE / IDENTITY_FILE).read_text(encoding='utf-8')))
            except (OSError, ValueError, TypeError):
                self._idents = {}
        return self._idents

    def ident_record(self, account, ip, devices):
        idents = self.load_idents()
        rec = idents.setdefault(account, {'ips': [], 'devices': [], 'seen': 0})
        changed = False
        if ip and self._public_ip(ip) and ip not in rec['ips']:
            rec['ips'] = (rec['ips'] + [ip])[-20:]
            changed = True
        for d in devices or ():
            if d not in rec['devices']:
                rec['devices'] = (rec['devices'] + [d])[-40:]
                changed = True
        rec['seen'] = int(time.time())
        if changed:
            self._bg('idents', self._save_idents)

    async def _save_idents(self):
        payload = json.dumps(self.load_idents(), ensure_ascii=False)
        path = HERE / IDENTITY_FILE

        def write():
            tmp = path.with_suffix('.tmp')
            tmp.write_text(payload, encoding='utf-8')
            os.replace(tmp, path)
        with contextlib.suppress(OSError):
            await asyncio.to_thread(write)

    def ban_find(self, account, ip=None, devices=()):
        """Only an explicit matching account record is a ban. IP/device never decide."""
        entry = self.load_bans().get(account) if account else None
        if entry is None or self.ban_reason(account) is None:
            return None
        return account, entry

    def register_evasion(self, account, origin, entry, ip, devices):
        """Legacy API: log potential similarity without banning any account."""
        LOG.info('BAN correlation ignored account=%s origin=%s (never an automatic ban)', account, origin)
        return None

    def _destroy_player_ghost(self, net_id):
        """Destroy a retired player identity for every live connection."""
        raw = message('Mirror.ObjectDestroyMessage', varuint(net_id))
        for observer in tuple(dict.fromkeys(self.sessions.values())):
            if not observer.writer.is_closing():
                observer.send(raw)
                observer.visible.discard(net_id)
        LOG.info('PLAYER GHOST destroy netId=%s', net_id)

    def kick_duplicates(self, keep):
        """Один аккаунт - одна сессия: при повторном входе старое (зависшее) соединение закрываем."""
        for s in list(self.sessions.values()):
            if s is keep or not s.account or s.account != keep.account:
                continue
            LOG.warning('DUPLICATE account=%s: закрываю старую сессию netId=%s (новая netId=%s)',
                        keep.account, s.net_id, keep.net_id)
            with contextlib.suppress(Exception):
                self.store.save(s)
            s.kicked = True
            for key in [k for k, v in self.sessions.items() if v is s]:
                self.sessions.pop(key, None)
            if s.spawned:
                s.spawned = False
                for stale_id in set(s.old_ids) | {s.net_id}:
                    self._destroy_player_ghost(stale_id)
            with contextlib.suppress(Exception):
                s.writer.close()

    async def persist_players(self):
        """Обновляет все изменившиеся записи и выполняет одну атомарную запись вне event loop."""
        if not self.players_path:
            return
        for session in list(self.sessions.values()):
            if session.initialized:
                self.store.save(session, flush=False)
        payload = self.store.snapshot()
        try:
            await asyncio.to_thread(self.store.flush_payload, payload)
        except OSError:
            LOG.exception('PLAYER SAVE failed: %s', self.players_path)

    def _rebuild_movement_grid(self):
        """Индекс наблюдателей по клеткам: не сканируем всех игроков на каждый пакет движения."""
        size = max(float(MOVE_RELAY_RADIUS), 1.0)
        grid = {}
        for target in dict.fromkeys(self.sessions.values()):
            if target.spawned and not target.respawning:
                x, _, z = target.position
                cell = (int(x // size), int(z // size))
                grid.setdefault(cell, []).append(target)
        self._movement_grid = grid
        self._movement_grid_size = size

    def queue_movement(self, sender, raw):
        """Копит последнее движение; ближних ищет через spatial grid, дальних обновляет редко."""
        if getattr(sender, 'invisible', False):
            return
        now = time.monotonic()
        grid = getattr(self, '_movement_grid', None)
        if grid is None:
            self._rebuild_movement_grid()
            grid = self._movement_grid
        size = self._movement_grid_size
        sx, _, sz = sender.position
        cx, cz = int(sx // size), int(sz // size)
        radius2 = MOVE_RELAY_RADIUS ** 2
        nearby_ids = set()
        pos = tuple(sender.position)
        for gx in (cx - 1, cx, cx + 1):
            for gz in (cz - 1, cz, cz + 1):
                for target in grid.get((gx, gz), ()):
                    if target is sender or not target.spawned or target.respawning:
                        continue
                    tx, _, tz = target.position
                    if (sx - tx) ** 2 + (sz - tz) ** 2 <= (OPTI_MOVE_RADIUS ** 2 if target.__dict__.get('opti') else radius2):
                        nearby_ids.add(target.net_id)
                        target._pending_moves[sender.net_id] = (raw, now)
                        target.__dict__.setdefault('_seen_pos', {})[sender.net_id] = (pos, now)

        # Дальняя синхронизация остаётся, но выполняется не чаще заданного интервала
        # одним проходом на отправителя, а не на каждый пакет его движения.
        last_scan = sender.__dict__.get('_far_scan_at', 0.0)
        if now - last_scan >= max(2.0, MOVE_FAR_INTERVAL):
            sender.__dict__['_far_scan_at'] = now
            for target in dict.fromkeys(self.sessions.values()):
                if target is sender or not target.spawned or target.respawning:
                    continue
                if target.net_id in nearby_ids or target.__dict__.get('opti') or sender.net_id not in target.visible:
                    continue            # /opti: далёких игроков не шлём вовсе
                tx, _, tz = target.position
                if (sx - tx) ** 2 + (sz - tz) ** 2 <= radius2:
                    continue
                target._pending_moves[sender.net_id] = (raw, now)
                target.__dict__.setdefault('_seen_pos', {})[sender.net_id] = (pos, now)

    def flush_movement(self):
        self._rebuild_movement_grid()
        for session in dict.fromkeys(self.sessions.values()):
            pending = getattr(session, '_pending_moves', None)
            if not pending:
                continue
            # Movement is replaceable. Do not enqueue stale poses behind a slow
            # client's existing transport backlog; priority/chat/combat are intact.
            transport = getattr(session.writer, 'transport', None)
            socket_backlog = transport.get_write_buffer_size() if transport else 0
            if session.__dict__.get('_outbox_bytes', 0) > 256*1024 or socket_backlog > 128*1024:
                session.__dict__['_congestion_move_drops'] = (
                    session.__dict__.get('_congestion_move_drops', 0) + len(pending))
                pending.clear()
                continue
            now = time.monotonic()
            messages = []
            dropped = 0
            for entry in pending.values():
                # Позиции — replaceable realtime state. Если event loop задержался,
                # отправляем только свежие координаты; урон/чат/инвентарь сюда не попадают.
                if isinstance(entry, tuple) and len(entry) == 2:
                    raw, queued_at = entry
                    if now - queued_at > 0.5:
                        dropped += 1
                        continue
                    messages.append(raw)
                else:  # совместимость с любыми старыми producers очереди
                    messages.append(entry)
            pending.clear()
            if dropped:
                session.__dict__['_stale_move_drops'] = session.__dict__.get('_stale_move_drops', 0) + dropped
            if messages:
                session.send(*messages)

    def broadcast_chat(self, sender_name, shown_text, chat_id='-'):
        """Global chat via each recipient's own guaranteed-spawned PlayerManager.

        Previously all clients received an RPC targeting the *sender's* netId.
        Mirror drops RPCs for unseen/unspawned remote player objects, hence
        distant users sometimes saw no chat even though it was queued.
        Each recipient gets one addressed RPC via the direct chat transport.
        """
        spec = RPCS['Oxide.PlayerManager$$RpcSay']
        component = self.component_index(spec['class'])
        if component is None:
            raise ProtocolError('Missing PlayerManager chat component')
        # Encode the common body once, not separately for each recipient.
        # Avoid per-recipient RPC trace strings containing the full chat text.
        payload = b''.join(encode(field[0], value) for field, value in
                           zip(spec['fields'], (sender_name, shown_text)))
        tail = bytes([component]) + struct.pack('<H', spec['hash']) + blob(payload)
        self.sessions_sanitize()
        seen, delivered, failed = set(), 0, 0
        for other in tuple(self.sessions.values()):
            if id(other) in seen:
                continue
            seen.add(id(other))
            if (not other.authenticated or getattr(other, '_private_gate', False) or
                    other._closing or other.writer.is_closing()):
                continue
            via = 'queue'
            ok = False
            try:
                if getattr(other, 'respawning', False) or not other.spawned:
                    via = 'defer'
                    accepted = other.defer_respawn_chat(sender_name, shown_text)
                else:
                    raw = message('Mirror.RpcMessage', varuint(other.net_id) + tail)
                    accepted = other.send_chat(raw)
                ok = bool(accepted)
                if accepted:
                    delivered += 1
                else:
                    failed += 1
            except (ConnectionError, OSError, RuntimeError, ValueError):
                failed += 1
                LOG.exception('CHAT delivery error target=%s', other.net_id)
            LOG.info('CHAT OUT target=%s ok=%s via=%s', other.net_id, ok, via)
        LOG.info('CHAT OUT id=%s delivered=%s failed=%s', chat_id, delivered, failed)
        return delivered, failed

    def sessions_sanitize(self):
        """Убирает «алиасы»: ключ sessions, не совпадающий с актуальным net_id сессии (остаётся после гонок респавна/кика).
        Из-за них сообщения и рассылки приходили клиенту по несколько раз."""
        for key, sess in list(self.sessions.items()):
            if sess.net_id != key:
                LOG.warning('SESSIONS alias removed key=%s netId=%s account=%s', key, sess.net_id, sess.account)
                self.sessions.pop(key, None)
                self.sessions.setdefault(sess.net_id, sess)

    def broadcast(self, raw, exclude=None):
        # One delivery per live connection, even during reconnect/respawn aliases.
        seen = set()
        for session in tuple(self.sessions.values()):
            ident = id(session)
            if ident in seen:
                continue
            seen.add(ident)
            if session.spawned and session is not exclude and not session._closing and not session.writer.is_closing():
                session.send(raw)

    def broadcast_near(self, raw, origin, exclude=None, source_id=None, radius=None):
        """Рассылка только тем, кто рядом (RELAY_RADIUS) или уже видит отправителя (его net_id в session.visible).
        look/aim/fire-события раньше шли ВСЕМ игрокам: N игроков -> N*(N-1) пакетов, рост квадратичный."""
        r2 = (RELAY_RADIUS if radius is None else radius) ** 2
        ox, _, oz = origin
        seen = set()
        for session in self.sessions.values():           # без await, словарь не меняется
            ident = id(session)
            if ident in seen:
                continue
            seen.add(ident)
            if session is exclude or not session.spawned or session._closing or session.writer.is_closing():
                continue
            px, _, pz = session.position
            if session.__dict__.get('opti'):
                if (px - ox) ** 2 + (pz - oz) ** 2 <= OPTI_RELAY_RADIUS ** 2:
                    session.send(raw)
            elif (px - ox) ** 2 + (pz - oz) ** 2 <= r2 or (source_id is not None and source_id in session.visible):
                session.send(raw)

    async def accept(self, reader, writer):
        # Optional Telegram-managed account allowlist. PlayFab account IDs are
        # checked after authentication, in Session, because they are not known
        # at TCP accept time.
        sock = writer.get_extra_info('socket')
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # Ограничиваем транспортный буфер: backpressure должен срабатывать до
        # того, как Windows накопит большие объёмы данных на каждый клиент.
        transport = getattr(writer, 'transport', None)
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.set_write_buffer_limits(high=256 * 1024, low=64 * 1024)
        session = Session(self, reader, writer, self.next_id)
        self.next_id += 1
        self.sessions[session.net_id] = session
        await session.run()

    def _bg(self, name, factory):
        """Сохранения идут фоном: цикл тиков (движение, снапшоты, pong) не ждёт диск."""
        tasks = self.__dict__.setdefault('_bg_tasks', {})
        task = tasks.get(name)
        if task is not None and not task.done():
            return
        task = asyncio.get_running_loop().create_task(factory(), name=f'background-{name}')
        tasks[name] = task
        def on_done(done):
            try:
                done.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                LOG.exception('BACKGROUND task failed: %s', name)
        task.add_done_callback(on_done)

    async def refresh_visibility_cpu(self):
        """Compute interest sets in up to eight CPU processes when population justifies IPC.

        Workers never modify game state, send packets, or touch shared session
        objects. Every result is validated on the event loop before emission.
        """
        from world import VIEW_RADIUS_IMPORTANT, VIEW_RADIUS_RESOURCES, VIEW_LIMIT
        world = self.world
        if world is None:
            return
        players = list(dict.fromkeys(self.sessions.values()))
        pending = []
        for session in players:
            if not session.spawned or session.respawning or session._closing:
                continue
            x, _, z = session.position
            key = (math.floor(x/25), math.floor(z/25))
            if session.__dict__.get('_visibility_key') == key:
                continue
            # Unified automatic AOI for every player; no /opti-specific view.
            r_imp, r_res, limit = VIEW_RADIUS_IMPORTANT, VIEW_RADIUS_RESOURCES, VIEW_LIMIT
            pending.append((session, key, session.__dict__.get('_visibility_revision', 0),
                            (id(session), x, z, r_imp, r_res, limit)))
        if not pending:
            return
        pool = getattr(self, '_cpu_pool', None)
        # Small loads are faster locally than pickling the world six times.
        if pool is None or len(pending) < 12 or len(world.entities) < 800:
            for n, (session, _, _, _) in enumerate(pending):
                if session.spawned:
                    world.update_visibility(session, force=False)
                if n % 2:
                    await asyncio.sleep(0)
            return
        from cpu_workers import visibility_batch
        from world import VIEW_IMPORTANT_KINDS
        important_kinds = set(VIEW_IMPORTANT_KINDS)
        # Independent player chunks are computed on up to eight workers.
        count = min(max(1, int(getattr(self, '_cpu_workers', 1))), len(pending))
        batches = [[] for _ in range(count)]
        for index, item in enumerate(pending):
            batches[index % count].append(item[3])
        # Use the authoritative spatial grid to copy only nearby entities for
        # each worker. Before this change every one of eight workers serialized
        # ALL thousands of trees, ore, buildings and barrels -> IPC spikes.
        snapshots = []
        for batch_requests in batches:
            cell_keys = set()
            for _sid, x, z, r_imp, r_res, _limit in batch_requests:
                reach = int(math.ceil(max(r_imp, r_res) / 100.0)) + 1
                cx, cz = math.floor(x / 100.0), math.floor(z / 100.0)
                for gx in range(cx-reach, cx+reach+1):
                    for gz in range(cz-reach, cz+reach+1):
                        cell_keys.add((gx, gz))
            ids = set()
            for cell in cell_keys:
                ids.update(world.cells.get(cell, ()))
            snapshot = []
            for nid in ids:
                e = world.entities.get(nid)
                if e is not None and e.health > 0:
                    snapshot.append((e.net_id, e.kind in important_kinds,
                                     float(e.position[0]), float(e.position[2])))
            snapshots.append(tuple(snapshot))
        loop = asyncio.get_running_loop()
        began = time.perf_counter()
        try:
            futures = [loop.run_in_executor(pool, visibility_batch, (snapshot, batch))
                       for snapshot, batch in zip(snapshots, batches) if batch]
            results = await asyncio.wait_for(asyncio.gather(*futures), timeout=4.0)
        except Exception as exc:
            LOG.warning('CPU visibility fallback reason=%s', exc)
            for index, (session, _, _, _) in enumerate(pending):
                if session.spawned:
                    world.update_visibility(session, force=False)
                if index % 2:
                    await asyncio.sleep(0)
            return
        by_id = {id(session): (session, key, revision)
                 for session, key, revision, _ in pending}
        applied = stale = 0
        for batch in results:
            for session_id, rows in batch:
                found = by_id.get(session_id)
                if found is None:
                    continue
                session, key, revision = found
                if world.apply_prepared_visibility(session, rows, key, revision):
                    applied += 1
                else:
                    stale += 1
                # Limit spawn burst time and latency for combat/chat packets.
                if (applied + stale) % 2 == 0:
                    await asyncio.sleep(0)
        duration = (time.perf_counter() - began) * 1000
        if duration > 150:
            LOG.info('CPU visibility players=%s applied=%s stale=%s duration_ms=%.1f',
                     len(pending), applied, stale, duration)

    async def snapshots(self):
        ticks = 0
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        while True:
            next_tick += 0.1                       # без дрейфа: ровно 10 тиков/с
            delay = next_tick - loop.time()
            if delay < -0.25:                      # отстали - не копим долг тиков
                LOG.warning('TICK lag %.0f ms: цикл сервера тормозит (тяжёлая обработка в основном потоке) %s',
                            -delay * 1000, getattr(self, '_last_slow', ''))
                # на это время античит/лагсвитч не наказывает игроков: пакеты придут пачкой по вине сервера
                self.stall_until = time.monotonic() + 2.0
                next_tick = loop.time()
                delay = 0.0
            await asyncio.sleep(max(delay, 0.0))
            _t0 = time.perf_counter()
            self.flush_movement()
            _all = list(dict.fromkeys(self.sessions.values()))  # reconnect aliases must not double tick or send
            # TimeSnapshot только спавненным; кадр кодируется ОДИН раз и раздаётся всем (раньше - N раз)
            _ts_frame = frame(batch([message('Mirror.TimeSnapshotMessage')], self.now()))
            for _s in _all:
                if (_s.spawned and not _s._closing and not _s.world_throttled() and
                        _s.__dict__.get('_outbox_bytes', 0) < getattr(config, 'NETWORK_SNAPSHOT_QUEUE_SKIP', 65536)):
                    _s.send_frame(_ts_frame)
            ticks += 1
            if ticks % 50 == 7:
                self.sessions_sanitize()
            if ticks % 300 == 20:
                # Low-frequency summary instead of writing per-packet logs on hot paths.
                active = list(dict.fromkeys(self.sessions.values()))
                dropped = sum(s.__dict__.pop('_congestion_move_drops', 0) for s in active)
                queued = max((s.__dict__.get('_outbox_bytes', 0) for s in active), default=0)
                if dropped or queued > 128*1024:
                    LOG.info('PERF congestion clients=%s skipped_old_moves=%s max_queue_bytes=%s',
                             len(active), dropped, queued)
            # Do not force a synchronous garbage collection on the network tick.
            _phase0 = time.perf_counter()
            try:
                try:
                    self.turret_tick()
                except Exception:
                    LOG.exception('turret tick failed')
                _phase_turret = time.perf_counter()
                if ticks % TIME_SYNC_TICKS == 0:
                    self.sync_time()
                self.animal_tick(0.1)
                from world_motion import bag_tick
                bag_tick(self, 0.1)
                if ticks % 10 == 6:
                    self.animal_corpse_tick()
                _phase_animals = time.perf_counter()
                _before_spawn = time.perf_counter()
                if ticks % 300 == 155:             # не в один тик с остальной периодикой (она на кратных 10/50/100)
                    self.animal_spawn_tick()
                _after_spawn = time.perf_counter()
                if ticks % 3000 == 1505:
                    self.pumpkin_job_start()       # доспавн тыкв растягивается на несколько тиков (раньше - фриз ~250 мс)
                if self._pumpkin_job is not None:
                    self.pumpkin_job_step()
                _after_pumpkins = time.perf_counter()
                if _after_pumpkins - _phase_animals > 0.15:
                    LOG.warning("TICK JOBS animal_spawn=%.0fms pumpkins=%.0fms",
                                (_after_spawn-_before_spawn)*1000, (_after_pumpkins-_after_spawn)*1000)
            except Exception:
                LOG.exception('time/animal tick failed')
            _t1 = time.perf_counter()
            if _t1 - _phase0 > 0.15:
                LOG.warning('TICK PHASE slow total=%.0fms turret=%.0fms animals=%.0fms jobs=%.0fms',
                            (_t1-_phase0)*1000, (_phase_turret-_phase0)*1000 if '_phase_turret' in locals() else -1,
                            (_phase_animals-_phase_turret)*1000 if '_phase_animals' in locals() else -1,
                            (_t1-_phase_animals)*1000 if '_phase_animals' in locals() else -1)
            if self.world and ticks % 10 == 0:
                self.world.tick(visibility=False)
                self._bg('visibility', self.refresh_visibility_cpu)
            _t2 = time.perf_counter()
            if ticks % 10 == 0:
                self.furnace_tick(1.0)
                self.recycler_tick(1.0)
                self.quarry_tick(1.0)
                try:
                    self.night_poll_tick()
                except Exception:
                    LOG.exception('night poll failed')
                for session in _all:
                    if not session.writer.is_closing():
                        session.regen_tick()
                        session.zone_tick()
            if self.world and ticks % DECAY_INTERVAL_TICKS == 0:
                self._bg('decay', self.decay_tick_parallel)
                self.expire_backpacks()
            if ticks % SAVE_INTERVAL_TICKS == SAVE_INTERVAL_TICKS // 2 + 5:     # раньше в одном тике с decay_tick и секундной периодикой
                self._bg('autosave', self.autosave)
            should_save_players = ticks % 50 == 25
            if ticks % max(1, int(getattr(config, 'CRAFT_TICK_EVERY', 2))) == 0:
                for session in _all:
                    if session.initialized:
                        try:
                            session.crafting.tick()
                        except Exception:
                            LOG.exception('CRAFT tick failed netId=%s', getattr(session, 'net_id', '?'))
            if should_save_players:
                self._bg('players', self.persist_players)
                self.persist_tags()
            _t3 = time.perf_counter()
            if _t3 - _t0 <= 0.08:
                self._last_slow = ''
            if _t3 - _t0 > 0.08:                   # диагностика: какая часть тика съела время
                self._last_slow = '(net+animals/turrets %.0f мс, world.tick %.0f мс, остальное %.0f мс)' % (
                    (_t1 - _t0) * 1000, (_t2 - _t1) * 1000, (_t3 - _t2) * 1000)
                LOG.warning('TICK slow %.0f ms %s', (_t3 - _t0) * 1000, self._last_slow)

    def start_loop_stack_watchdog(self):
        """Sample the main event-loop stack when it stops responding; diagnostic only."""
        import sys, threading, traceback
        loop = asyncio.get_running_loop()
        owner_tid = threading.get_ident()
        self._loop_heartbeat = time.monotonic()
        def probe():
            last_log = 0.0
            while not getattr(self, '_loop_watchdog_stop', False):
                time.sleep(0.15)
                now = time.monotonic()
                if now - self._loop_heartbeat < 0.30 or now - last_log < 5.0:
                    continue
                frame = sys._current_frames().get(owner_tid)
                if frame is not None:
                    stack = ''.join(traceback.format_stack(frame, limit=12))
                    if ('selectors.py' in stack and ('self._selector.poll(' in stack or 'self._selector.select(' in stack)):
                        last_log = now
                        continue
                    LOG.warning('LOOP BLOCK STACK elapsed=%.0fms\n%s',
                                (now-self._loop_heartbeat)*1000, stack)
                    last_log = now
        threading.Thread(target=probe, name='loop-stack-watchdog', daemon=True).start()

    async def _stall_monitor(self):
        """Ловит блокировки event loop: любая синхронная работа дольше ~200 мс видна как задержка sleep."""
        loop = asyncio.get_running_loop()
        while True:
            self._loop_heartbeat = time.monotonic()
            t = loop.time()
            await asyncio.sleep(0.1)
            self._loop_heartbeat = time.monotonic()
            lag = loop.time() - t - 0.1
            if lag > 0.12:
                self.stall_until = time.monotonic() + 2.0
                LOG.warning('LOOP STALL %.0f ms (event loop заблокирован)', lag * 1000)

    def apply_craft_rate(self):
        """Do not monkeypatch the global time clock used by crafting.

        Craft duration must be changed in the real crafting.py implementation.
        """
        if _optional_module('crafting') is None:
            LOG.error('CRAFT DISABLED: missing crafting.py; restore the original module')
        else:
            LOG.info('CRAFT: original timing retained to avoid queue corruption')

    async def serve(self, host, port):
        self.apply_craft_rate()
        self.start_loop_stack_watchdog()
        self.load_world()
        self.populate_crates()
        self.populate_animals()
        self.populate_pumpkins()
        loop, main_task = asyncio.get_running_loop(), asyncio.current_task()
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError, AttributeError):
            loop.add_signal_handler(signal.SIGTERM, main_task.cancel)   # kill/systemd тоже сохраняют мир
        if GC_TUNE:
            gc.collect()
            gc.freeze()                         # мир/префабы после загрузки - в «вечное» поколение, GC их больше не обходит
            gc.set_threshold(150000, 40, 100)   # было (700,10,10): сотни сборок в секунду при большом онлайне = микрофризы
            LOG.info('GC tuned: freeze + threshold 150000/40/100')
        from concurrent.futures import ThreadPoolExecutor
        loop.set_default_executor(ThreadPoolExecutor(max_workers=max(2, min(16, int(getattr(config, 'IO_WORKERS', 8)))), thread_name_prefix='io', initializer=__import__('cpu_workers').background_affinity))
        # Real multi-core CPU pool; only immutable snapshots may be submitted.
        from cpu_workers import create_cpu_pool, free_threaded_python
        from cpu_workers import available_cpu_count
        cpu_count = max(1, min(int(getattr(config, 'CPU_WORKERS', 8)), available_cpu_count(), 8))
        self._cpu_workers = cpu_count
        self._cpu_pool = create_cpu_pool(cpu_count)
        LOG.info("CPU pool mode=%s workers=%s available_cores=%s python=%s",
                 "no-GIL threads" if free_threaded_python() else "spawn processes",
                 cpu_count, available_cpu_count(), __import__("sys").version.split()[0])
        self._animal_despawn_pending = None
        # Warm the pool outside the game loop. Spawned workers must import modules
        # before a CPU-intensive tick can use them; never block accept() on startup.
        async def warm_cpu_workers():
            from cpu_workers import cpu_worker_warmup
            try:
                ids = await asyncio.gather(*(loop.run_in_executor(self._cpu_pool, cpu_worker_warmup, i)
                                             for i in range(cpu_count)))
                LOG.info('CPU warmup completed: worker pids=%s', sorted(set(ids)))
            except Exception:
                LOG.exception('CPU warmup failed; switching to local fallback')
                with contextlib.suppress(Exception):
                    self._cpu_pool.shutdown(wait=False, cancel_futures=True)
                self._cpu_pool = None
        self._cpu_warmup_task = (asyncio.create_task(warm_cpu_workers(), name='cpu8-warmup')
                                  if self._cpu_pool is not None else None)
        LOG.info('CPU pool %s', ('no-GIL thread pool' if free_threaded_python() else 'process pool') if self._cpu_pool is not None else 'local fallback (Android)')
        await self.refresh_chat_state()
        chat_state_task = asyncio.create_task(self.chat_state_loop(), name='chat-moderation-cache')
        listener = await asyncio.start_server(self.accept, host, port, backlog=1024)
        LOG.info('LISTEN %s:%s scene=%s spawns=%s', host, port, MANIFEST['scene'], len(self.spawn_points) or 1)
        LOG.info('PlayFab ticket verification: %s', 'ON' if (PLAYFAB_VERIFY_TICKET and self._playfab_secret()) else 'OFF (нужен секрет)')
        live_task = None
        if PLAYFAB_LIVE_SYNC:
            live_task = asyncio.create_task(self.playfab_live_loop(), name='playfab-live')
            # Fetch runs in the dedicated PlayFab pool; do not stall startup.
        snapshot_task = asyncio.create_task(self.snapshots(), name='snapshots')
        self._stall_monitor_task = asyncio.create_task(self._stall_monitor(), name='stall-monitor')
        playfab_task = asyncio.create_task(self.playfab_report_loop(), name='playfab-report')
        hunter_task = asyncio.create_task(self.hunter_event_loop(), name='hunter-event')
        from paid_access import monitor as private_pass_monitor
        pass_task = asyncio.create_task(private_pass_monitor(self), name='private-pass-monitor')
        # Key activation is independent of Telegram polling; expose it only on
        # the primary instance, and share the grants database with SECOND.
        pass_api = None
        if os.environ.get('REVOKED_SECONDARY','0') != '1':
            try:
                from pass_http import start_pass_api
                pass_api = start_pass_api(self)
            except Exception:
                LOG.exception('REVOKED PASS API failed to start')
        # Cases are disabled. Preserve historical rows but stop recurring grants.
        cases_task = None
        tg_task = None
        from telegram_bridge import worker as _tg_bridge_worker
        tg_bridge_task = asyncio.create_task(_tg_bridge_worker(self, '1x'), name='telegram-bridge-1x')
        tg_web = None
        if (os.environ.get('REVOKED_TELEGRAM_ENABLED','1') != '0' and getattr(self, 'tg_store', None)
                and (os.environ.get('TG_BOT_TOKEN') or os.environ.get('TELEGRAM_BOT_TOKEN'))):
            from telegram_admin import telegram_loop
            tg_task = asyncio.create_task(telegram_loop(self),name='telegram-integration')
            # HTTP requests run in threads; every mutation of the game world is
            # marshalled back onto the authoritative asyncio loop.
            # Mini App removed: all player/admin actions are available in the bot.
        try:
            async with listener:
                await listener.serve_forever()
        finally:
            if pass_api is not None:
                await asyncio.to_thread(pass_api.shutdown)
                pass_api.server_close()
            if tg_web is not None:
                await asyncio.to_thread(tg_web.stop)
            for task in (snapshot_task, playfab_task, live_task, hunter_task, cases_task, tg_task, pass_task, tg_bridge_task, chat_state_task):
                if task:
                    task.cancel()
            for task in (snapshot_task, playfab_task, live_task, hunter_task, cases_task, tg_task, pass_task, tg_bridge_task, chat_state_task):
                if task:
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            flush_now = getattr(self.store, 'flush_now', None)      # отложенное сохранение игроков не должно потеряться
            if flush_now is not None:
                with contextlib.suppress(Exception):
                    flush_now()
            self.save_world(force=True)
            warmup = getattr(self, '_cpu_warmup_task', None)
            if warmup is not None:
                warmup.cancel()
            pending = getattr(self, '_animal_despawn_pending', None)
            if pending is not None:
                pending.cancel()
            for bg_task in self.__dict__.get('_bg_tasks', {}).values():
                if bg_task is not None and not bg_task.done():
                    bg_task.cancel()
            pool = getattr(self, '_cpu_pool', None)
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)

    # --- Тыквы: редкий спавн как у руд; раз в 5 минут доводим до нормы -----------------------------
    _pumpkin_job = None

    def pumpkin_job_start(self):
        """Доспавн тыкв раз в 5 минут: раньше ставился пачкой в одном тике (world.place ~20 мс каждая -> фриз ~250 мс),
        теперь по PUMPKIN_PER_TICK штук за тик."""
        world = self.world
        if world is None or self._pumpkin_job is not None:
            return
        self._pumpkin_job = {'rng': random.Random(PUMPKIN_SEED + int(time.time() // 300)),
                             'trees': [e.position for e in world.entities.values() if e.kind == 'tree'],
                             'added': 0, 'steps': 0}

    def pumpkin_job_step(self):
        job = self._pumpkin_job
        job['steps'] += 1
        try:
            added = self.populate_pumpkins(max_place=PUMPKIN_PER_TICK, job=job)
        except Exception:
            LOG.exception('pumpkin job failed')
            added = 0
        job['added'] += added
        if added < PUMPKIN_PER_TICK or job['steps'] > 2000:
            self._pumpkin_job = None
            if job['added'] and self.world:
                for s in list(self.sessions.values()):
                    if s.spawned:
                        self.world.update_visibility(s)          # один раз в конце, а не после каждой тыквы
                LOG.info('PUMPKINS spawned +%s (всего %s, за %s тиков)', job['added'], len(self.pumpkin_ids), job['steps'])

    def populate_pumpkins(self, max_place=None, job=None):
        world = self.world
        name = self.canonical_item('pumpkin')
        if world is None or name is None:
            return 0
        bad = ('head', 'icon', 'hat', 'candy', 'seed', 'grow', 'halloween', 'bucket', 'trick')
        cands = sorted(p for p in world.pieces if 'pumpkin' in p.lower() and not any(b in p.lower() for b in bad))
        # Use the normal pumpkin plant prefab, never the halloween bucket
        prefab = next((p for p in cands if 'plants/pumpkin' in p.lower()), None) \
            or next((p for p in cands if 'pickup' in p.lower()), None) \
            or (cands[0] if cands else None)
        if not getattr(self, '_pumpkin_logged', False):
            self._pumpkin_logged = True
            LOG.info('PUMPKIN prefab=%s (кандидаты: %s)', prefab, cands)
        alive = {n for n in getattr(self, 'pumpkin_ids', set()) if n in world.entities}
        self.pumpkin_ids = alive
        trees = job['trees'] if job else [e.position for e in world.entities.values() if e.kind == 'tree']
        target = min(PUMPKIN_MAX, max(3, int((len(trees) or 1000) * PUMPKIN_PER_TREE)))
        rng = job['rng'] if job else random.Random(PUMPKIN_SEED + int(time.time() // 300))   # в job общий rng: иначе каждый тик клал бы тыквы в те же точки
        terrain = getattr(world, 'terrain', None)
        added = attempts = 0
        limit = target * 60 if max_place is None else 60 * max_place
        while len(alive) < target and attempts < limit and (max_place is None or added < max_place):
            attempts += 1
            x, z = rng.uniform(-1450, 1450), rng.uniform(-1450, 1450)
            if trees and rng.random() < 0.5:
                tx, _, tz = trees[rng.randrange(len(trees))]
                x, z = tx + rng.uniform(-30, 30), tz + rng.uniform(-30, 30)
            y = 0.0
            if terrain is not None:
                y = terrain.height(x, z)
                if y < 2.0 or y > 200:
                    continue
            try:
                if world.ore_blocked(x, z):
                    continue
            except Exception:
                pass
            if prefab:
                expected = world.next_id
                self.special_ids.add(expected)           # не гниёт, не ломается; подбор - через interact
                ent = world.place(prefab, (x, y, z), rng.uniform(0, 360))
                if ent is None:
                    self.special_ids.discard(expected)
                else:
                    self.special_ids.add(ent.net_id)
            else:
                ent = self.drop_entity(Item(name, 1), (x, y + 0.2, z))
            if ent is not None:
                alive.add(ent.net_id)
                added += 1
        if max_place is None:                  # полный режим (старт сервера); в job это делает pumpkin_job_step
            if added and prefab:
                for s in list(self.sessions.values()):
                    if s.spawned:
                        world.update_visibility(s)
            if added:
                LOG.info('PUMPKINS spawned +%s (всего %s)', added, len(alive))
        return added

    async def hunter_event_loop(self):
        """One target, one winner; announces an approximate 8x8 map sector."""
        import random
        import time
        while True:
            await asyncio.sleep(3600)
            candidates = [s for s in set(self.sessions.values())
                          if s.spawned and not s.dead and not s.respawning and not s.writer.is_closing()]
            if len(candidates) < 2:
                continue
            target = random.choice(candidates)
            self._hunter = {'target': target, 'expires': time.monotonic() + 1800, 'winner': None}
            self._announce('HUNTER: цель — %s! Убейте её за 30 минут и получите 5 ракет.' % target.name)
            for tick in range(15):
                if self._hunter.get('winner') is not None:
                    break
                if target.dead or not target.spawned or target.writer.is_closing():
                    break
                # Grid coordinates are relative to the current player population's occupied area.
                # Configure real world bounds before enabling exact in-game map grid labels.
                bounds = getattr(self, 'hunter_map_bounds', None)
                if bounds and len(bounds) == 4 and bounds[2] > bounds[0] and bounds[3] > bounds[1]:
                    x, z = target.position[0], target.position[2]
                    col = max(0, min(7, int(8 * (x - bounds[0]) / (bounds[2] - bounds[0]))))
                    row = max(0, min(7, int(8 * (z - bounds[1]) / (bounds[3] - bounds[1]))))
                    location = chr(65 + col) + str(row + 1)
                else:
                    location = 'X %.0f Z %.0f (задайте hunter_map_bounds для D7)' % (target.position[0], target.position[2])
                self._announce('HUNTER: %s — %s' % (target.name, location))
                await asyncio.sleep(120)
            if self._hunter.get('winner') is None:
                self._announce('HUNTER завершён без победителя.')
            self._hunter = None

    def hunter_on_death(self, victim, killer):
        event = getattr(self, '_hunter', None)
        if not event or event['target'] is not victim or event['winner'] is not None:
            return
        if not isinstance(killer, int):
            return
        hunter = self.sessions.get(killer)
        if hunter is None or hunter is victim or hunter.dead:
            return
        from config import Item
        event['winner'] = hunter.net_id
        remaining = hunter.give_item(Item('rocket', 5))
        if remaining:
            self.spawn_backpack([Item('rocket', remaining)], hunter.position)
        self._announce('HUNTER: %s победил! Награда: 5 ракет.' % hunter.name)
