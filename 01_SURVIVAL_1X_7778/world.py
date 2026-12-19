"""Resource entities, visibility, authoritative harvesting and pickup drops."""
import heapq
import asyncio
import json
import logging
import math
import random
import struct
import sys
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

from wire import blob, message, stable_hash, string, varint, varuint

HERE = Path(__file__).resolve().parent
LOG = logging.getLogger('island.world')


def component_payload(components):
    result = varuint(sum(1 << index for index in components))
    for index, data in sorted(components.items()):
        result += bytes([len(data) & 255]) + data
    return result


def remote(net_id, component, signature, payload=b''):
    return message('Mirror.RpcMessage', varuint(net_id) + bytes([component])
                   + struct.pack('<H', stable_hash(signature) & 65535) + blob(payload))


class Terrain:
    def __init__(self):
        from terrain_shared import load_heights
        self.heights, self.resolution = load_heights(HERE)
        # height() вызывается тысячи раз в секунду (античит, спавн, физика): memoryview быстрее struct.unpack_from в разы
        self._h = memoryview(self.heights).cast('H') if sys.byteorder == 'little' and len(self.heights) % 2 == 0 else None
        self._k = 1000.0 / 32767

    def height(self, x, z):
        res = self.resolution
        gx = min(res-1.001, max(0, (x+1536)/1.5))
        gz = min(res-1.001, max(0, (z+1536)/1.5))
        ix, iz = int(gx), int(gz)
        fx, fz = gx-ix, gz-iz
        h = self._h
        if h is not None:
            i = iz*res+ix
            top = h[i]*(1-fx) + h[i+1]*fx
            bottom = h[i+res]*(1-fx) + h[i+res+1]*fx
            return (top*(1-fz) + bottom*fz)*self._k - 500
        def at(xx, zz):
            return struct.unpack_from('<H', self.heights, (zz*res+xx)*2)[0]/32767*1000-500
        return ((1-fx)*at(ix,iz)+fx*at(ix+1,iz))*(1-fz) + ((1-fx)*at(ix,iz+1)+fx*at(ix+1,iz+1))*fz


# --- Руды: Resources/objects/ores/*.prefab (компонент MineableStone), kind='ore' ---------------------------
ORE_DESTROY_HASH = 61850          # Oxide.MineableObject.RpcDestroyObject() из protocol_manifest
ORE_RESPAWN = 900                 # секунд до возрождения узла
ORE_REACH = 5.5                   # дальность удара по руде (камни крупнее деревьев)
ORE_TYPES = {
    # per_damage: ресурса за единицу урона (с киркой), bonus: добавка за последний удар,
    # tool: 'any' - любой добывающий инструмент (с хэтчетом вдвое меньше), 'pick' - только кирка
    'stone':  {'prefab': 'Resources/objects/ores/stone_ore.prefab',  'items': ('stone',),
               'per_damage': 0.6, 'bonus': 10, 'tool': 'any'},
    'metal':  {'prefab': 'Resources/objects/ores/metal_ore.prefab',  'items': ('metal.ore',),
               'per_damage': 0.3, 'bonus': 5, 'tool': 'any'},
    'sulfur': {'prefab': 'Resources/objects/ores/sulphur_ore.prefab',
               'items': ('sulfur.ore', 'sulphur.ore', 'sulfur', 'sulphur'),
               'per_damage': 0.25, 'bonus': 4, 'tool': 'any'},
}
ORE_SEED = 77123
VIEW_LIMIT = 220                 # fewer decorative/resource entities visible to reduce client FPS drops
VIEW_RADIUS_IMPORTANT = 140.0     # м: постройки и лут
VIEW_RADIUS_RESOURCES = 90.0     # м: деревья/руды/бочки (дальше они на экране - сотни мелких точек, которые клиент всё равно рисует)
VIEW_KEEP_MARGIN = 15.0           # м: гистерезис - объект скрывается только когда ушёл дальше радиуса+запас (нет мигания на границе)
VIEW_SPAWN_BUDGET = 48            # budget spawn bursts to keep frame time predictable on phones
VIEW_IMPORTANT_KINDS = ('piece', 'pickup')
# Единые автоматические настройки AOI для всех игроков.
ORE_GRID = 30                     # шаг сетки генерации, м
ORE_MIN_GAP = 10.0                # минимальное расстояние между узлами
# Число узлов = число деревьев * коэффициент (камней больше всего, как и должно быть)
ORE_PER_TREE = {'stone': 0.40, 'metal': 0.15, 'sulfur': 0.12}   # было 0.16/0.06/0.05: руд стало ~2.5 раза больше
ORE_NEAR_TREES = 0.6              # доля узлов, что ставится рядом с деревьями (остальные - по всему острову)
ORE_TREE_RADIUS = 70.0            # м от дерева
ORE_ZONE_MARGIN = 30.0            # м: руды не ближе этого к краю города/радтауна/заправки
ORE_ROAD_CLEAR = 20.0             # м: руды не ближе этого к дорожным бочкам (дорога)
ZONES_OVERRIDE = 'zones_override.json'   # ручные зоны (/zone town|radtown|gas), перебивают найденные автоматически
ZONE_KINDS = ('town', 'radtown', 'gas', 'safe')


def ore_kind(prefab):
    low = prefab.lower()
    return 'metal' if 'metal' in low else 'sulfur' if ('sulph' in low or 'sulf' in low) else 'stone'


# предмет из инвентаря -> префаб, который он ставит
PLACEABLE = {
    'workbench': 'Resources/deployable/workbench.prefab',
    'furnace': 'Resources/deployable/furnace.prefab',
    'campfire': 'Resources/deployable/campfire.prefab',
    'storage.box': 'Resources/deployable/storage_box.prefab',
    'storage.box.large': 'Resources/deployable/storage_box_large.prefab',
    'sleeping.bag': 'Resources/deployable/sleeping_bag.prefab',
    'cupboard.tool': 'Resources/deployable/cupboard.prefab',
    'high.wooden.wall': 'Resources/deployable/high_wooden_wall.prefab',
    'wooden.door': 'Resources/construction/door_wood.prefab',
    'door.metal': 'Resources/construction/door_metal.prefab',
    'door.armored': 'Resources/construction/door_armored.prefab',
    'window.wood': 'Resources/construction/window_wood.prefab',
}

# масштаб моделей, которые в клиенте слишком большие (подстрока префаба -> scale)
PIECE_SCALE = (('sleeping_bag', 0.65),)


@dataclass(slots=True)
class Entity:
    net_id: int
    kind: str
    prefab: str
    position: tuple
    yaw: float = 0
    scale: float = 1
    biome: str = ''
    health: float = 100
    max_health: float = 100
    respawn_at: float = 0
    item: object = None
    expires_at: float = 0
    harvest_fraction: float = 0
    rot: tuple = None      # полный кватернион (x, y, z, w) от клиента: наклон на склоне как у зелёного призрака


class World:
    def __init__(self, server):
        self.server = server
        self.rng = random.Random(369744028)
        data = json.loads((HERE / 'resource_world.json').read_text(encoding='utf-8'))
        self.prefabs, self.items = data['prefabs'], data['items']
        self.balance = json.loads((HERE/'gameplay_config.json').read_text(encoding='utf-8'))
        self.terrain = Terrain()
        # Префабы построек/деплоябелов (верстак, печка, стены...) лежат в entity_manifest.json
        self.pieces = {}
        manifest = HERE / 'entity_manifest.json'
        if manifest.exists():
            self.pieces = json.loads(manifest.read_text(encoding='utf-8')).get('prefabs', {})
        self.entities = {}
        # Min-heap of actual expiry/respawn times: no full-world scan every second.
        self._timed_events = []
        self._timed_seq = 0
        self._refresh_pending = set()
        self._refresh_scheduled = False
        self.next_id = 10000
        self.cells = {}
        self.wall_cells = {}  # 8m spatial hash: only construction walls/doors/floors
        self.wall_index_epoch = 0
        self.piece_cells = {}  # all placed objects: fast anti-fly nearby-piece query
        self.load_zones(data)
        self.road_index = {}           # дорожные бочки (biome='road') = где проходит дорога
        for value in data['entities']:
            if value['kind'] == 'barrel' and value.get('biome') == 'road':
                px, _, pz = value['position']
                self.road_index.setdefault((int(px // ORE_ROAD_CLEAR), int(pz // ORE_ROAD_CLEAR)), []).append((px, pz))
        skipped_ores = 0
        for value in data['entities']:
            if value['kind'] == 'ore' and self.ore_blocked(value['position'][0], value['position'][2]):
                skipped_ores += 1      # руды из старого resource_world.json внутри зон/на дорогах не создаём
                continue
            health = self.prefabs[value['prefab']].get('health', 100)
            entity = Entity(self.next_id, value['kind'], value['prefab'], tuple(value['position']),
                            value.get('yaw', 0), value.get('scale', 1), value.get('biome', ''), health, health)
            self.add(entity)
        if not any(e.kind == 'ore' for e in self.entities.values()):
            self.generate_ores()
        if skipped_ores:
            LOG.info('ORES skipped in zones/roads: %s', skipped_ores)
        LOG.info('WORLD zones=%s %s', len(self.zones), [(z['name'], z['kind']) for z in self.zones[:12]])
        LOG.info('WORLD trees=%s barrels=%s ores=%s', sum(e.kind=='tree' for e in self.entities.values()),
                 sum(e.kind=='barrel' for e in self.entities.values()), sum(e.kind=='ore' for e in self.entities.values()))

    # --- Зоны: города, радтаун, заправки --------------------------------------------
    def load_zones(self, data):
        """Автозоны из resource_world.json ('zones', их строит build_world.py) + ручные из zones_override.json."""
        self.auto_zones = [z for z in data.get('zones', []) if z.get('center') and z.get('radius')]
        self.manual_zones = []
        path = HERE / ZONES_OVERRIDE
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(raw, list):
                    raise ValueError('ожидается список зон [...]')
            except (OSError, ValueError) as exc:
                raw = []
                LOG.error('ZONES: %s не прочитан (%s), ручные зоны не загружены', ZONES_OVERRIDE, exc)
            for rec in raw:               # одна плохая запись не должна ронять остальные зоны
                try:
                    if rec.get('kind') not in ZONE_KINDS:
                        LOG.warning('ZONES: запись %r пропущена (тип должен быть из %s)', rec, ZONE_KINDS)
                        continue
                    if len(rec.get('center', ())) != 2 or float(rec.get('radius', 0)) <= 0:
                        raise ValueError('нужны center [x, z] и radius > 0')
                    self.manual_zones.append({'name': str(rec.get('name') or f'm{len(self.manual_zones) + 1}'),
                                              'kind': rec['kind'],
                                              'center': [float(rec['center'][0]), float(rec['center'][1])],
                                              'radius': float(rec['radius'])})
                except (AttributeError, ValueError, TypeError) as exc:
                    LOG.warning('ZONES: запись %r пропущена (%s)', rec, exc)
        self.rebuild_zones()

    def rebuild_zones(self):
        zones = []
        for z in self.auto_zones:          # автозона, чей центр попал в ручную, заменяется ручной
            cx, cz = z['center']
            if any(math.hypot(cx - m['center'][0], cz - m['center'][1]) < m['radius'] for m in self.manual_zones):
                continue
            zones.append(z)
        for m in self.manual_zones:
            zones.append(dict(m, area=math.pi * m['radius'] ** 2, manual=True))
        self.zones = zones

    def save_manual_zones(self):
        try:
            (HERE / ZONES_OVERRIDE).write_text(json.dumps(self.manual_zones, ensure_ascii=False, indent=1),
                                               encoding='utf-8')
            return True
        except OSError:
            LOG.exception('ZONES: не удалось записать %s', ZONES_OVERRIDE)
            return False

    def add_manual_zone(self, kind, x, z, radius):
        number = 1
        names = {m['name'] for m in self.manual_zones}
        while f'm{number}' in names:
            number += 1
        zone = {'name': f'm{number}', 'kind': kind, 'center': [round(x, 1), round(z, 1)], 'radius': round(radius, 1)}
        self.manual_zones.append(zone)
        self.rebuild_zones()
        self.save_manual_zones()
        return zone

    def remove_manual_zone(self, name):
        before = len(self.manual_zones)
        self.manual_zones = [m for m in self.manual_zones if m['name'] != name]
        if len(self.manual_zones) == before:
            return False
        self.rebuild_zones()
        self.save_manual_zones()
        return True

    def in_zone(self, x, z, margin=0.0):
        return any(math.hypot(x - zn['center'][0], z - zn['center'][1]) < zn['radius'] + margin for zn in self.zones)

    def near_road(self, x, z):
        cx, cz = int(x // ORE_ROAD_CLEAR), int(z // ORE_ROAD_CLEAR)
        r2 = ORE_ROAD_CLEAR ** 2
        for i in range(cx - 1, cx + 2):
            for j in range(cz - 1, cz + 2):
                for px, pz in self.road_index.get((i, j), ()):
                    if (px - x) ** 2 + (pz - z) ** 2 < r2:
                        return True
        return False

    def ore_blocked(self, x, z):
        """Руду нельзя ставить: внутри/рядом с городом, радтауном, заправкой или на дороге."""
        return self.in_zone(x, z, ORE_ZONE_MARGIN) or self.near_road(x, z)

    def ore_health(self, prefab):
        data = ((self.prefabs.get(prefab) or self.pieces.get(prefab) or {}).get('data') or {}).get('MineableStone') or {}
        value = data.get('m_CurrentHealth') or (self.prefabs.get(prefab) or {}).get('health') or 100
        return float(value)

    def generate_ores(self):
        """Детерминированная случайная расстановка руд, пропорциональная числу деревьев: узлы ставятся в
        случайных точках (часть - рядом с деревьями, часть - по всей суше), а не по сетке."""
        for cfg in ORE_TYPES.values():
            if cfg['prefab'] not in self.prefabs and cfg['prefab'] not in self.pieces:
                LOG.warning('ORES: нет префаба %s в resource_world/entity_manifest, руды не созданы', cfg['prefab'])
                return
        rng = random.Random(ORE_SEED)
        h = self.terrain.height
        trees = [e.position for e in self.entities.values() if e.kind == 'tree']
        n_trees = len(trees) or 1000
        gap2 = ORE_MIN_GAP ** 2
        buckets = {}                       # пространственный хеш для проверки минимального расстояния
        placed = []

        def free(x, z):
            cx, cz = int(x // ORE_MIN_GAP), int(z // ORE_MIN_GAP)
            for i in range(cx - 1, cx + 2):
                for j in range(cz - 1, cz + 2):
                    for ox, oz in buckets.get((i, j), ()):
                        if (ox - x) ** 2 + (oz - z) ** 2 < gap2:
                            return False
            return True

        for kind, ratio in ORE_PER_TREE.items():
            target = max(1, int(n_trees * ratio))
            count = attempts = 0
            while count < target and attempts < target * 80:
                attempts += 1
                if trees and rng.random() < ORE_NEAR_TREES:        # рядом со случайным деревом
                    tx, _, tz = trees[rng.randrange(len(trees))]
                    ang, dist = rng.uniform(0, 2 * math.pi), rng.uniform(ORE_MIN_GAP, ORE_TREE_RADIUS)
                    x, z = tx + math.cos(ang) * dist, tz + math.sin(ang) * dist
                else:                                              # равномерно по острову
                    x, z = rng.uniform(-1450, 1450), rng.uniform(-1450, 1450)
                y = h(x, z)
                if y < 1.5 or y > 240:
                    continue
                slope = max(abs(h(x + 2, z) - y), abs(h(x, z + 2) - y)) / 2
                if slope > 1.3:
                    continue
                rocky = slope > .2 or y > 35
                if kind != 'stone' and not rocky and rng.random() > .25:   # металл/сера - в основном на скалах
                    continue
                if self.ore_blocked(x, z) or not free(x, z):
                    continue
                buckets.setdefault((int(x // ORE_MIN_GAP), int(z // ORE_MIN_GAP)), []).append((x, z))
                placed.append((kind, x, y, z))
                count += 1
        spawn = getattr(self.server, 'spawn', None)
        if spawn:        # по одному узлу каждого типа рядом со стартом
            for i, kind in enumerate(('stone', 'metal', 'sulfur')):
                x, z = spawn[0] + 9 + i * 4, spawn[2] - 8 + i * 3
                placed.append((kind, x, h(x, z), z))
        for kind, x, y, z in placed:
            prefab = ORE_TYPES[kind]['prefab']
            hp = self.ore_health(prefab)
            self.add(Entity(self.next_id, 'ore', prefab, (x, y - 0.1, z), rng.uniform(0, 360),
                            rng.uniform(.9, 1.2), '', hp, hp))
        LOG.info('ORES generated stone=%s metal=%s sulfur=%s (trees=%s)',
                 *(sum(1 for p in placed if p[0] == k) for k in ('stone', 'metal', 'sulfur')), n_trees)

    def _schedule_entity_timer(self, entity, kind, due):
        if due:
            self._timed_seq += 1
            heapq.heappush(self._timed_events, (due, self._timed_seq, kind, entity))

    @staticmethod
    def wall_cell(position):
        return (math.floor(position[0] / 8.0), math.floor(position[2] / 8.0))

    @staticmethod
    def is_wall_candidate(entity):
        if entity.kind != 'piece':
            return False
        name = entity.prefab.lower()
        return ('/construction/' in name and 'deployable' not in name and
                any(token in name for token in
                    ('wall', 'door_', '/door.', 'doorway_', 'window_', 'gate', 'foundation', '/floor_', '/ceiling_', '/roof_', 'stairs_'))
                or any(x in name for x in ('high_wooden_wall','high_wooden_gates')))

    def add(self, entity):
        self.entities[entity.net_id] = entity
        self.cells.setdefault(self.cell(entity.position), set()).add(entity.net_id)
        if entity.kind == 'piece':
            self.piece_cells.setdefault(self.wall_cell(entity.position), set()).add(entity.net_id)
        if self.is_wall_candidate(entity):
            self.wall_cells.setdefault(self.wall_cell(entity.position), set()).add(entity.net_id)
            self.wall_index_epoch += 1
        self.next_id = max(self.next_id, entity.net_id+1)
        self._schedule_entity_timer(entity, 'respawn', entity.respawn_at)
        self._schedule_entity_timer(entity, 'expire', entity.expires_at)

    @staticmethod
    def cell(position):
        return (math.floor(position[0]/100), math.floor(position[2]/100))

    def candidates(self, position):
        cx, cz = self.cell(position)
        for x in range(cx-3, cx+4):
            for z in range(cz-3, cz+4):
                for ident in tuple(self.cells.get((x,z), ())):
                    entity = self.entities.get(ident)
                    if entity and entity.health > 0:
                        yield entity

    def relocate_entity(self, entity, position):
        """Move an entity while maintaining spatial AOI indexes.

        Called only by the authoritative event loop. Returns True if the
        entity crossed an index cell, so visibility can be refreshed sparingly.
        """
        if self.entities.get(entity.net_id) is not entity:
            return False
        old_position = entity.position
        old = self.cell(old_position)
        new = self.cell(position)
        entity.position = tuple(position)
        if old == new:
            # 100m AOI grid may stay unchanged when the smaller wall grid changes.
            if getattr(self, 'is_wall_candidate', lambda _e: False)(entity):
                old_wall = self.wall_cell(old_position)
                new_wall = self.wall_cell(tuple(position))
                if old_wall != new_wall:
                    self.wall_cells.get(old_wall, set()).discard(entity.net_id)
                    self.wall_cells.setdefault(new_wall, set()).add(entity.net_id)
                    self.wall_index_epoch = getattr(self, 'wall_index_epoch', 0) + 1
            if getattr(entity, 'kind', None) == 'piece':
                old_small, new_small = self.wall_cell(old_position), self.wall_cell(position)
                if old_small != new_small:
                    self.piece_cells.get(old_small, set()).discard(entity.net_id)
                    self.piece_cells.setdefault(new_small, set()).add(entity.net_id)
            return False
        if getattr(self, 'is_wall_candidate', lambda _e: False)(entity):
            old_wall = self.wall_cell(old_position)
            new_wall = self.wall_cell(tuple(position))
            if old_wall != new_wall:
                self.wall_cells.get(old_wall, set()).discard(entity.net_id)
                self.wall_cells.setdefault(new_wall, set()).add(entity.net_id)
                self.wall_index_epoch = getattr(self, 'wall_index_epoch', 0) + 1
        if getattr(entity, 'kind', None) == 'piece':
            old_small, new_small = self.wall_cell(old_position), self.wall_cell(position)
            if old_small != new_small:
                self.piece_cells.get(old_small, set()).discard(entity.net_id)
                self.piece_cells.setdefault(new_small, set()).add(entity.net_id)
        bucket = self.cells.get(old)
        if bucket is not None:
            bucket.discard(entity.net_id)
            if not bucket:
                self.cells.pop(old, None)
        self.cells.setdefault(new, set()).add(entity.net_id)
        return True

    def spawn_message(self, entity):
        prefab = self.prefabs.get(entity.prefab) or self.pieces[entity.prefab]
        components = prefab['components']
        initial = {}
        bag = getattr(self.server, 'backpacks', {}).get(entity.net_id)
        if bag is not None and 'NetworkName' in components:
            from world_motion import name_payload
            initial[components.index('NetworkName')] = name_payload(bag.get('owner_name') or 'Backpack')
        if entity.net_id in getattr(self.server, 'animal_corpses', {}):
            if 'EntityDeathHandler' in components:
                # EntityDeathHandler.death SyncVar is true for late observers.
                initial[components.index('EntityDeathHandler')] = b'\x01'
        if entity.kind == 'barrel':
            initial[components.index('EntityDeathHandler')] = b'\x00'
            initial[components.index('LootDestroyable')] = struct.pack('<2f', entity.health, entity.max_health)
        elif entity.kind == 'pickup':
            item = entity.item
            initial[components.index('ItemPickup')] = string(item.name) + varint(item.amount) + varint(item.skin)
        elif entity.kind == 'piece' and self.server.doors.get(entity.net_id):
            # открытая дверь: Door.opened = true в начальном состоянии (для вошедших позже и после рестарта)
            door = self.server.real_comp(entity.prefab, 'Door')
            if door is not None:
                initial[door] = b'\x01'
        if entity.kind == 'piece':
            hook = getattr(self.server, 'piece_initial', None)
            if hook:
                initial.update(hook(entity))
        payload = component_payload(initial) if initial else b''
        angle = math.radians(entity.yaw)/2
        quat = tuple(entity.rot) if entity.rot else (0, math.sin(angle), 0, math.cos(angle))
        return message('Mirror.SpawnMessage', varuint(entity.net_id) + b'\x00\x00' + varuint(0)
                       + varuint(prefab['asset_id']) + struct.pack('<3f4f3f', *entity.position,
                       *quat, entity.scale, entity.scale, entity.scale) + blob(payload))

    def refresh_near(self, position, radius=200.0):
        """Coalesce simultaneous building/loot changes into one refresh per observer.

        Each place/drop used to run a full visibility scan immediately, potentially
        dozens of times for the same player during building/looting bursts.
        """
        r2 = radius * radius
        px, _, pz = position
        near = []
        for session in dict.fromkeys(self.server.sessions.values()):
            if not session.spawned:
                continue
            sx, _, sz = session.position
            if (sx-px)**2 + (sz-pz)**2 <= r2:
                near.append(session)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Unit tests and synchronous administration preserve immediate behavior.
            for session in near:
                self.update_visibility(session)
            return
        self._refresh_pending.update(near)
        if self._refresh_pending and not self._refresh_scheduled:
            self._refresh_scheduled = True
            loop.call_soon(self._flush_refresh_near)

    def _flush_refresh_near(self):
        # Limit one event-loop turn to a handful of viewers so combat/ping do not stall.
        count = 0
        while self._refresh_pending and count < 4:
            session = self._refresh_pending.pop()
            if session.spawned:
                self.update_visibility(session)
            count += 1
        if self._refresh_pending:
            asyncio.get_running_loop().call_soon(self._flush_refresh_near)
        else:
            self._refresh_scheduled = False

    def update_visibility(self, session, force=True):
        if not session.spawned:
            return
        # Обновляем интерес при заметном перемещении (25 м), а не на каждом мировом тике.
        px, _, pz = session.position
        key = (math.floor(px / 25), math.floor(pz / 25))
        if not force and getattr(session, '_visibility_key', None) == key:
            return
        session._visibility_key = key
        r_imp, r_res, limit, budget = VIEW_RADIUS_IMPORTANT, VIEW_RADIUS_RESOURCES, VIEW_LIMIT, VIEW_SPAWN_BUDGET
        # Adapt streaming to the actual player's backlog, not a fixed low spawn cap.
        queued_bytes = getattr(session, '_outbox_bytes', 0) + getattr(session, '_priority_outbox_bytes', 0)
        if queued_bytes > 256 * 1024:
            budget = 8
        elif queued_bytes > 96 * 1024:
            budget = 20
        r_imp2, r_res2 = r_imp * r_imp, r_res * r_res
        reach = max(r_imp, r_res)
        xmin, xmax = math.floor((px-reach)/100), math.floor((px+reach)/100)
        zmin, zmax = math.floor((pz-reach)/100), math.floor((pz+reach)/100)
        entities, cells = self.entities, self.cells
        important, rest = [], []
        for gx in range(xmin, xmax + 1):
            for gz in range(zmin, zmax + 1):
                for ident in tuple(cells.get((gx, gz), ())):
                    e = entities.get(ident)
                    if e is None or e.health <= 0:
                        continue
                    ex, _, ez = e.position
                    d2 = (ex - px) ** 2 + (ez - pz) ** 2
                    if e.kind in VIEW_IMPORTANT_KINDS:
                        if d2 < r_imp2:
                            important.append((d2, e))
                    elif d2 < r_res2:
                        rest.append((d2, e))
        if len(rest) > limit:
            rest = heapq.nsmallest(limit, rest, key=lambda t: t[0])
        nearby = important + rest
        self._commit_visibility(session, nearby, r_imp, r_res, budget)

    def is_stable_replica(self, ident):
        return (ident in getattr(self.server, 'animals', {}) or
                ident in getattr(self.server, 'animal_corpses', {}) or
                ident in getattr(self.server, 'backpacks', {}))

    def retained_replicas(self, visible):
        return {nid for nid in visible if nid in self.entities
                and self.entities[nid].health > 0 and self.is_stable_replica(nid)}

    def _commit_visibility(self, session, nearby, r_imp, r_res, budget):
        """Only main event loop mutates visibility or emits network messages."""
        entities = self.entities
        px, _, pz = session.position
        # Deduplicate worker results and ignore entities retired since selection.
        nearby = list({e.net_id: (dist, e) for dist, e in nearby
                       if entities.get(e.net_id) is e and e.health > 0}.values())
        wanted = {e.net_id for _, e in nearby}
        visible = session.visible
        # Dynamic replicas are retained until real retirement, not AOI churn.
        # These are bounded by live animal counts and bag lifetimes.
        for ident in visible - wanted:
            e = entities.get(ident)
            if e is not None and e.health > 0 and self.is_stable_replica(ident):
                wanted.add(ident)
        # гистерезис: уже показанный объект остаётся, пока не отошёл дальше радиуса + запас
        keep_imp, keep_res = (r_imp + VIEW_KEEP_MARGIN) ** 2, (r_res + VIEW_KEEP_MARGIN) ** 2
        for ident in visible - wanted:
            e = entities.get(ident)
            if e is None or e.health <= 0:
                continue
            ex, _, ez = e.position
            if (ex - px) ** 2 + (ez - pz) ** 2 < (keep_imp if e.kind in VIEW_IMPORTANT_KINDS else keep_res):
                wanted.add(ident)
        new_entities = sorted(((d2, e) for d2, e in nearby if e.net_id not in visible), key=lambda t: t[0])
        if len(new_entities) > budget:
            # не спавним тысячи за раз (клиент зависает): ближайшие сейчас, остальное - на следующих пересчётах
            for _, e in new_entities[budget:]:
                wanted.discard(e.net_id)
            new_entities = new_entities[:budget]
            session._visibility_key = None
        new_entities = [e for _, e in new_entities]
        self.server._spawn_account = getattr(session, 'account', None)
        try:
            added = [self.spawn_message(e) for e in new_entities]
        finally:
            self.server._spawn_account = None
        # Wildlife replicas must be destroyed when leaving AOI as well. A
        # later re-entry must not reveal a pooled/stale model at the old pose.
        wildlife = getattr(self.server, 'animals', {})
        corpses = getattr(self.server, 'animal_corpses', {})
        sent = session.__dict__.setdefault('_animal_motion_sent', {})
        bags = getattr(self.server, 'backpacks', {})
        bag_sent = session.__dict__.setdefault('_bag_motion_sent', {})
        removed = []
        for ident in visible - wanted:
            e = entities.get(ident)
            is_animal = (ident in wildlife or ident in corpses or ident in sent or
                         (e is not None and '/animals/' in e.prefab.lower()))
            is_bag = (ident in bags or ident in bag_sent or
                      (e is not None and e.prefab.lower().endswith('/backpack.prefab')))
            removed.append(message('Mirror.ObjectDestroyMessage' if is_animal or is_bag else
                                   'Mirror.ObjectHideMessage', varuint(ident)))
            sent.pop(ident, None)
            bag_sent.pop(ident, None)
        now = time.monotonic()
        for e in new_entities:
            if e.net_id in wildlife:
                sent[e.net_id] = (now, tuple(e.position), e.yaw)
            if e.net_id in bags and e.prefab.lower().endswith('/backpack.prefab'):
                bag_sent[e.net_id] = (now, tuple(e.position))
        session.visible = wanted
        session.__dict__['_visibility_revision'] = session.__dict__.get('_visibility_revision', 0) + 1
        if added or removed:
            session.send(*removed, *added)
        # Reconstruct animation for a newly visible living animal or corpse.
        if new_entities:
            anim = getattr(self.server, 'animal_anim', None)
            if anim:
                for e in new_entities:
                    state = getattr(self.server, 'animals', {}).get(e.net_id)
                    if state and state.get('_moving'):
                        anim(e.net_id, True, recipients=(session,))
                    elif e.net_id in getattr(self.server, 'animal_corpses', {}):
                        raw = getattr(self.server, '_animal_rpc', lambda *a: None)(
                            e.net_id, 'EntityDeathHandler',
                            'System.Void Oxide.EntityDeathHandler::RpcOnDeath()')
                        if raw:
                            session.send(raw)
        # Прочность построек: клиент рисует её из SyncVar health/maxHealth BuildingPiece
        send_hp = getattr(self.server, 'send_piece_hp', None)
        if send_hp:
            for e in new_entities:
                if e.kind == 'piece':
                    send_hp(session, e.net_id)

    def apply_prepared_visibility(self, session, rows, expected_key, expected_revision):
        """Apply advisory CPU results only while session position/visibility are unchanged."""
        if not session.spawned or session.__dict__.get('_visibility_revision', 0) != expected_revision:
            return False
        px, _, pz = session.position
        key = (math.floor(px / 25), math.floor(pz / 25))
        if tuple(expected_key[:2]) != key:
            return False
        r_imp, r_res, limit, budget = VIEW_RADIUS_IMPORTANT, VIEW_RADIUS_RESOURCES, VIEW_LIMIT, VIEW_SPAWN_BUDGET
        # Adapt streaming to the actual player's backlog, not a fixed low spawn cap.
        queued_bytes = getattr(session, '_outbox_bytes', 0) + getattr(session, '_priority_outbox_bytes', 0)
        if queued_bytes > 256 * 1024:
            budget = 8
        elif queued_bytes > 96 * 1024:
            budget = 20
        important, rest = [], []
        for _distance, ident in rows:
            e = self.entities.get(ident)
            if e is None or e.health <= 0:
                continue
            ex, _, ez = e.position
            d2 = (ex-px)**2 + (ez-pz)**2
            if e.kind in VIEW_IMPORTANT_KINDS:
                if d2 < r_imp*r_imp:
                    important.append((d2, e))
            elif d2 < r_res*r_res:
                rest.append((d2, e))
        if len(rest) > limit:
            rest = heapq.nsmallest(limit, rest, key=lambda t: t[0])
        session._visibility_key = key
        self._commit_visibility(session, important + rest, r_imp, r_res, budget)
        return True

    def broadcast(self, entity, raw):
        for session in dict.fromkeys(self.server.sessions.values()):
            if entity.net_id in session.visible:
                session.send(raw)

    def retire(self, entity, respawn_seconds=0):
        entity.health = 0
        entity.respawn_at = time.monotonic()+respawn_seconds if respawn_seconds else 0
        self._schedule_entity_timer(entity, 'respawn', entity.respawn_at)
        self.broadcast(entity, message('Mirror.ObjectDestroyMessage', varuint(entity.net_id)))
        for session in dict.fromkeys(self.server.sessions.values()):
            session.visible.discard(entity.net_id)
            session.__dict__.get('_bag_motion_sent', {}).pop(entity.net_id, None)
            session.__dict__.get('_animal_motion_sent', {}).pop(entity.net_id, None)
        if not respawn_seconds:
            self.entities.pop(entity.net_id, None)
            self.cells.get(self.cell(entity.position), set()).discard(entity.net_id)
            if entity.kind == 'piece':
                self.piece_cells.get(self.wall_cell(entity.position), set()).discard(entity.net_id)
            if self.is_wall_candidate(entity):
                self.wall_cells.get(self.wall_cell(entity.position), set()).discard(entity.net_id)
                self.wall_index_epoch += 1

    # Предмет -> собственный префаб подбора из entity_manifest.json (Resources/pickups/<имя>_Pickup.prefab).
    # Порядок важен (pickaxe раньше axe). Всё, чего нет в таблице или в манифесте, остаётся мешочком _Bag_Pickup.
    # Копья/стрелы/заряд не включены: у них компонент ShaftedProjectile (летящий/воткнутый снаряд).
    PICKUP_PREFABS = (
        ('assault', 'Assault Rifle'), ('hunting', 'Hunting Rifle'), ('shotgun', 'Shotgun'),
        ('revolver', 'Revolver'), ('rocket.launcher', 'Rocket Launcher'),
        ('pickaxe', 'Pickaxe'), ('hatchet', 'Stone Hatchet'), ('axe', 'Axe'),
        ('bone.club', 'Bone Club'), ('hammer', 'Hammer'), ('torch', 'Torch'), ('wooden.bow', 'Wooden Bow'),
    )

    def pickup_prefab_for(self, item):
        name = str(getattr(item, 'name', '')).lower()
        for key, model in globals().get('PICKUP_PREFABS', self.PICKUP_PREFABS):
            if key in name:
                prefab = 'Resources/pickups/%s_Pickup.prefab' % model
                if prefab in self.prefabs or prefab in self.pieces:
                    return prefab
                break
        return 'Resources/pickups/_Bag_Pickup.prefab'

    def drop(self, item, position):
        x,y,z = position
        entity = Entity(self.next_id, 'pickup', self.pickup_prefab_for(item),
                        (x, max(y, self.terrain.height(x,z)+.15), z), health=1, max_health=1,
                        item=item, expires_at=time.monotonic()+600)
        self.add(entity)
        self.refresh_near(entity.position)
        LOG.debug('DROP WORLD netId=%s item=%s amount=%s position=%s', entity.net_id, item.name, item.amount, entity.position)
        return entity

    def place(self, prefab, position, yaw=0.0, ground=True, rot=None, defer_visibility=False):
        """Ставит деплоябл/деталь постройки в мир и показывает её всем игрокам рядом."""
        if prefab not in self.pieces:
            return None
        x, y, z = position
        entity = Entity(self.next_id, 'piece', prefab, (x, self.terrain.height(x, z) if ground else y, z), yaw,
                        scale=next((v for k, v in PIECE_SCALE if k in prefab.lower()), 1), health=100, max_health=100,
                        rot=tuple(rot) if rot else None)
        self.add(entity)
        if not defer_visibility:
            self.refresh_near(entity.position)
        LOG.info('PLACE netId=%s prefab=%s position=%s', entity.net_id, prefab, entity.position)
        return entity

    def pickup(self, session, target):
        entity = self.entities.get(target)
        if entity is None or entity.kind != 'pickup':
            return False
        if math.dist(session.position, entity.position) > 6:
            LOG.info('PICKUP REJECT distance player=%s target=%s dist=%.1f', session.net_id, target,
                     math.dist(session.position, entity.position))
            return False
        full = entity.item.amount
        remaining = session.give_item(entity.item)
        if remaining >= full:
            # ничего не влезло: объект не трогаем. Раньше его заново "спавнили" под тем же netId при каждой
            # попытке - клиент плодил копии (дюп)
            LOG.info('PICKUP nothing fits player=%s item=%s x%s', session.net_id, entity.item.name, full)
            return True
        if remaining:
            LOG.info('PICKUP partial player=%s item=%s left=%s (инвентарь полон?)', session.net_id,
                     entity.item.name, remaining)
        if remaining == 0:
            self.retire(entity)
            LOG.info('PICKUP player=%s item=%s amount=%s', session.net_id, entity.item.name, entity.item.amount)
        else:
            entity.item.amount = remaining
            # Пересоздаём мешок с остатком: Destroy (а не Hide), иначе у клиента остаётся старая копия
            self.broadcast(entity, message('Mirror.ObjectDestroyMessage', varuint(entity.net_id)))
            self.broadcast(entity, self.spawn_message(entity))
        return True

    def hit(self, session, target):
        entity = self.entities.get(target)
        if not entity or entity.health <= 0 or entity.kind not in ('tree', 'barrel', 'ore'):
            LOG.debug('HIT REJECT unknown target player=%s target=%s', session.net_id, target)
            return False
        reach = ORE_REACH if entity.kind == 'ore' else 4.25
        if target not in session.visible or math.dist(session.position, entity.position) > reach:
            LOG.debug('HIT REJECT distance player=%s target=%s', session.net_id, target)
            return False
        tool = session.slots.get(24+session.selected)
        harvest_keys = ('hatchet', 'axe', 'pickaxe', 'pick', 'club', 'hammer', 'sickle', 'machete')
        # любой инструмент-добытчик (stone/metal/iron hatchet, pickaxe и т.д.), а не только 4 точных имени
        if (not tool or tool.durability == 0
                or not (tool.name in ('stone.hatchet', 'axe', 'pickaxe', 'bone.club')
                        or any(k in tool.name.lower() for k in harvest_keys))
                or tool.name.lower().startswith('building.')):
            LOG.info('HIT REJECT tool player=%s tool=%s', session.net_id,
                     (tool.name, tool.durability) if tool else None)
            return False
        if entity.kind == 'ore' and ORE_TYPES[ore_kind(entity.prefab)]['tool'] == 'pick' \
                and 'pick' not in tool.name.lower():
            now_msg = time.monotonic()
            if now_msg - getattr(session, '_ore_hint', 0) > 3:
                session._ore_hint = now_msg
                session.admin_say('Для этой руды нужна кирка')
            LOG.info('HIT REJECT need pickaxe player=%s tool=%s', session.net_id, tool.name)
            return False
        now = time.monotonic()
        stats = self.server.gameplay.get('tools', {}).get(tool.name, {})
        if now-session.last_resource_hit < stats.get('cooldown',.6)*.9:
            LOG.debug('HIT REJECT cooldown player=%s', session.net_id)
            return False
        session.last_resource_hit = now
        damage = min(entity.health, stats.get('damage',10))
        entity.health = max(0, entity.health-damage)
        if tool.durability < 0:       # -1 = прочность не задана: берём стартовую, а не обнуляем инструмент
            start = self.server.default_durability(tool.name)
            if start:
                tool.durability = start
        if tool.durability >= 0:
            tool.durability = max(0, tool.durability-self.balance.get('tool_wear_per_hit', 1))
        session.update_properties(24+session.selected)
        if entity.kind == 'tree':
            from server import Item
            entity.harvest_fraction += damage*stats.get('efficiency',0)*self.balance.get('tree_base_yield_per_damage', 0.1)
            amount = math.floor(entity.harvest_fraction+1e-6)
            entity.harvest_fraction -= amount
            if entity.health <= 0:
                amount += self.balance.get('tree_finish_bonus', 0)
            from rate_control import get_rates
            amount = max(0, int(round(amount * get_rates()['gather'])))
            remaining = session.give_item(Item('log', amount)) if amount else 0
            if remaining:
                self.drop(Item('log', remaining), session.position)
            if entity.health <= 0:
                self.broadcast(entity, remote(entity.net_id, 0,
                    'System.Void Oxide.MineableTree::RpcDestroyTree(UnityEngine.Vector3)', struct.pack('<3f', *session.position)))
                self.retire(entity, 900)
        elif entity.kind == 'ore':
            from server import Item
            sub = ore_kind(entity.prefab)
            cfg = ORE_TYPES[sub]
            mult = 1.0 if 'pick' in tool.name.lower() else .5
            entity.harvest_fraction += damage * cfg['per_damage'] * mult
            amount = math.floor(entity.harvest_fraction + 1e-6)
            entity.harvest_fraction -= amount
            if entity.health <= 0:
                amount += cfg['bonus']
            from rate_control import get_rates
            amount = max(0, int(round(amount * get_rates()['gather'])))
            name = next((n for n in cfg['items'] if n in self.server.items), None)
            if amount and name:
                remaining = session.give_item(Item(name, amount))
                if remaining:
                    self.drop(Item(name, remaining), session.position)
            elif amount:
                LOG.warning('ORE: предмета %s нет в базе предметов', cfg['items'])
            if entity.health <= 0 and sub == 'metal':
                bonus = getattr(session, 'give_hq_ore', None)      # жила выбита до конца: руда высшего качества
                if bonus:
                    bonus(entity.position)
            if entity.health <= 0:
                prefab = self.prefabs.get(entity.prefab) or self.pieces[entity.prefab]
                comp = prefab['components'].index('MineableStone')
                self.broadcast(entity, message('Mirror.RpcMessage', varuint(entity.net_id) + bytes([comp])
                                               + struct.pack('<H', ORE_DESTROY_HASH) + blob(b'')))
                self.retire(entity, ORE_RESPAWN)
        else:
            index = self.prefabs[entity.prefab]['components'].index('LootDestroyable')
            state = component_payload({index:struct.pack('<Q',0)+varuint(3)+struct.pack('<2f',entity.health,entity.max_health)})
            self.broadcast(entity, message('Mirror.EntityStateMessage', varuint(entity.net_id)+blob(state)))
            if entity.health <= 0:
                from server import Item
                components = self.prefabs[entity.prefab]['components']
                self.broadcast(entity, remote(entity.net_id, components.index('EntityDeathHandler'),
                    'System.Void Oxide.EntityDeathHandler::RpcOnDeath()'))
                self.retire(entity, 600)
                x,y,z = entity.position
                from rate_control import get_rates
                base_scrap = self.rng.randint(3, 7)
                self.drop(Item('scrap', max(1, round(base_scrap * get_rates()['gather']))), (x+.65,y+.2,z))
        LOG.debug('HARVEST player=%s kind=%s target=%s health=%s', session.net_id, entity.kind, target, entity.health)
        return True

    def tick(self, visibility=True):
        """Only process due events. Visibility may run asynchronously in CPU workers."""
        now = time.monotonic()
        timers = self._timed_events
        while timers and timers[0][0] <= now:
            due, _, kind, entity = heapq.heappop(timers)
            # An ID may have been removed; never operate on a recycled entity.
            if self.entities.get(entity.net_id) is not entity:
                continue
            current_due = entity.respawn_at if kind == 'respawn' else entity.expires_at
            if current_due != due:
                continue
            if kind == 'respawn':
                entity.health = entity.max_health
                entity.harvest_fraction = 0
                entity.respawn_at = 0
            else:
                self.retire(entity)
        if visibility:
            for session in dict.fromkeys(self.server.sessions.values()):
                self.update_visibility(session, force=False)
