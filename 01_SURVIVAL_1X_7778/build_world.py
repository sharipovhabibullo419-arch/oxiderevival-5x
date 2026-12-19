"""Build deterministic resource populations from exported terrain paint and prefabs."""
import json
import math
import random
import re
import struct
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent


def blocks(text):
    return {m[2]: m[3] for m in re.finditer(r'--- !u!(\d+) &(\d+)\n(.*?)(?=--- !u!|\Z)', text, re.S)}


# --- Руды и зоны ------------------------------------------------------------------------------
ORE_STEP = 15              # шаг сетки руд, м (раньше 22: руд было ~2.5 раза меньше)
ORE_BOOST = 1.2            # общий множитель вероятностей
ORE_CELL = 10              # минимум один узел на ячейку такого размера, м
ORE_ZONE_MARGIN = 30.0     # м: руды не ближе этого к краю города/радтауна/заправки
ORE_ROAD_RING = 8.0        # м: руды не ставятся, если на таком расстоянии вокруг есть дорога/бетон
ZONE_STEP = 6              # шаг сетки поиска бетона, м
ZONE_CONCRETE_MIN = 100    # вес слоя Concrete (индекс 6), с которого точка считается застройкой
ZONE_MIN_AREA = 300.0      # м2: меньше - мусор, не зона
ZONE_TOWN_AREA = 15000.0   # м2: от этой площади зона считается городом, меньше - заправкой/мелким объектом


def find_zones(paint, height, lo=-1450, hi=1450, step=ZONE_STEP, threshold=ZONE_CONCRETE_MIN,
               min_area=ZONE_MIN_AREA, town_area=ZONE_TOWN_AREA, rng=None):
    """Города/заправки: связные пятна слоя Concrete. Возвращает список зон
    {name, kind, center:[x,z], radius, area, points:[[x,z]...]}, крупные первыми.
    Радтаун автоматически от города не отличить (оба на бетоне): его размечают командой /zone radtown."""
    rng = rng or random.Random(4242)
    cells = {}
    n = int((hi - lo) / step)
    for iz in range(n):
        z = lo + iz * step
        for ix in range(n):
            x = lo + ix * step
            if paint(x, z)[6] >= threshold and height(x, z) >= 1.0:
                cells[(ix, iz)] = (x, z)
    parent = {c: c for c in cells}

    def find(c):
        root = c
        while parent[root] != root:
            root = parent[root]
        while parent[c] != root:
            parent[c], c = root, parent[c]
        return root

    gap = 2                                       # дыры до 2 ячеек (12 м) не разрывают зону
    for (ix, iz) in cells:
        for dx in range(0, gap + 1):
            for dz in range(-gap, gap + 1):
                if dx == 0 and dz <= 0:
                    continue
                other = (ix + dx, iz + dz)
                if other in cells:
                    a, b = find((ix, iz)), find(other)
                    if a != b:
                        parent[a] = b
    groups = {}
    for c, pos in cells.items():
        groups.setdefault(find(c), []).append(pos)
    zones = []
    for pts in groups.values():
        area = len(pts) * step * step
        if area < min_area:
            continue
        cx = sum(p[0] for p in pts) / len(pts)
        cz = sum(p[1] for p in pts) / len(pts)
        radius = max(math.hypot(p[0] - cx, p[1] - cz) for p in pts) + step
        sample = pts if len(pts) <= 300 else rng.sample(pts, 300)
        zones.append({'kind': 'town' if area >= town_area else 'gas',
                      'center': [round(cx, 1), round(cz, 1)], 'radius': round(radius, 1),
                      'area': round(area, 1), 'points': [[round(p[0], 1), round(p[1], 1)] for p in sample]})
    zones.sort(key=lambda z: -z['area'])
    for i, z in enumerate(zones, 1):
        z['name'] = f'zone{i}'
    return zones


def main():
    guid_names, parents = {}, {}
    for path in (ASSETS / 'Scripts').rglob('*.cs'):
        text = path.read_text(encoding='utf-8-sig')
        meta = path.with_suffix('.cs.meta')
        if meta.exists():
            guid_names[re.search(r'guid: (\w+)', meta.read_text())[1]] = path.stem
        match = re.search(r'public (?:sealed |abstract )?class (\w+)\s*:\s*([\w.]+)', text)
        if match:
            parents[match[1]] = match[2].split('.')[-1]

    def network(name):
        seen = set()
        while name not in seen:
            if name == 'NetworkBehaviour':
                return True
            seen.add(name)
            name = parents.get(name, '')
        return False

    catalogue, guid_assets = {}, {}
    paths = list((ASSETS / 'Resources/objects').rglob('*.prefab')) + list((ASSETS / 'Resources/pickups').glob('*.prefab'))
    for path in paths:
        text = path.read_text(encoding='utf-8')
        match = re.search(r'_assetId: (\d+)', text)
        if not match:
            continue
        parts = blocks(text)
        root = next(iter(parts.values()))
        components = []
        for fid in re.findall(r'component: \{fileID: (\d+)\}', root):
            b = parts[fid]
            match_script = re.search(r'm_Script: .*guid: (\w+)', b)
            if match_script:
                name = guid_names.get(match_script[1], '')
                if network(name):
                    components.append(name)
        key = path.relative_to(ASSETS).as_posix()
        catalogue[key] = {'asset_id': int(match[1]), 'components': components}
        health = re.search(r'm_(?:Current|Max)Health: ([\d.]+)', text)
        if health:
            catalogue[key]['health'] = float(health[1])
        meta = path.with_suffix('.prefab.meta')
        guid_assets[re.search(r'guid: (\w+)', meta.read_text())[1]] = int(match[1])

    database = (ASSETS / 'Resources/custom data/Item Database.asset').read_text(encoding='utf-8')
    items = {}
    for match in re.finditer(r'      m_ShortName: ([^\n]+)\n(.*?)(?=    - m_Name: |  - m_Name: |\Z)', database, re.S):
        body = match[2]
        ident = re.search(r'      m_Id: (-?\d+)', body)
        stack = re.search(r'      m_StackSize: (\d+)', body)
        prefab = re.search(r'm_WorldObject: .*guid: (\w+)', body)
        if ident and stack:
            items[match[1]] = {'id': int(ident[1]), 'stack': int(stack[1]),
                               'asset_id': guid_assets.get(prefab[1], 0) if prefab else 0}

    terrain_text = (ASSETS / 'TerrainData/NewIslandTerrain.asset').read_text(encoding='utf-8')
    heights = bytes.fromhex(re.search(r'm_Heights: ([0-9a-f]+)', terrain_text)[1])
    res = int(re.search(r'm_Resolution: (\d+)', terrain_text)[1])
    textures = []
    for match in re.finditer(r'--- !u!28 &\d+\n(.*?)(?=--- !u!|\Z)', terrain_text, re.S):
        textures.append(bytes.fromhex(re.search(r'_typelessdata: ([0-9a-f]+)', match[1])[1]))
    assert len(textures) == 2 and len(heights) == res * res * 2

    def height(x, z):
        u = min(res - 1.001, max(0, (x + 1536) / 1.5))
        v = min(res - 1.001, max(0, (z + 1536) / 1.5))
        ix, iz = int(u), int(v)
        fx, fz = u - ix, v - iz
        def at(xx, zz):
            return struct.unpack_from('<H', heights, (zz * res + xx) * 2)[0] / 32767 * 1000 - 500
        return ((1-fx) * at(ix, iz) + fx * at(ix+1, iz)) * (1-fz) + ((1-fx) * at(ix, iz+1) + fx * at(ix+1, iz+1)) * fz

    def paint(x, z):
        ix = min(2047, max(0, int((x + 1536) / 3072 * 2048)))
        iz = min(2047, max(0, int((z + 1536) / 3072 * 2048)))
        offset = (iz * 2048 + ix) * 4
        return tuple(textures[0][offset:offset+4]) + tuple(textures[1][offset:offset+3])

    rng = random.Random(369744028)
    populations = []
    groups = {
        'arctic': [k for k in catalogue if '/arctic_forest/' in k],
        'temperate': [k for k in catalogue if '/temp_forest' in k],
        'arid': [k for k in catalogue if '/arid_forest/' in k],
    }
    for x0 in range(-1450, 1450, 26):
        for z0 in range(-1450, 1450, 26):
            x, z = x0 + rng.uniform(-9, 9), z0 + rng.uniform(-9, 9)
            y = height(x, z)
            sand, snow, grass, forest, rock, road, concrete = paint(x, z)
            slope = max(abs(height(x+2, z)-y), abs(height(x, z+2)-y)) / 2
            if y < 1.0 or y > 230 or slope > .7 or road + concrete > 50 or rock > 140:
                continue
            probability = .85 if forest > 40 else .28 if grass > 80 or snow > 80 else .10
            if rng.random() > probability:
                continue
            biome = 'arctic' if snow > max(grass, sand, forest) else 'arid' if sand > max(grass, forest) else 'temperate'
            key = rng.choice(groups[biome])
            populations.append({'kind': 'tree', 'prefab': key, 'biome': biome,
                                'position': [round(x, 3), round(y, 3), round(z, 3)],
                                'yaw': round(rng.uniform(0, 360), 2), 'scale': round(rng.uniform(.85, 1.15), 3)})

    # Road paint is the client's actual Road terrain layer, index 5.
    road_points = []
    occupied = set()
    for z0 in range(-1450, 1450, 4):
        for x0 in range(-1450, 1450, 4):
            weights = paint(x0, z0)
            if weights[5] < 80 or weights[6] > 100:
                continue
            cell = (x0 // 30, z0 // 30)
            if cell in occupied:
                continue
            y = height(x0, z0)
            if y < 1:
                continue
            occupied.add(cell)
            road_points.append([x0, y + .08, z0])
    for point in road_points:
        populations.append({'kind': 'barrel', 'prefab': 'Resources/objects/barrels/Barrel.prefab',
                            'position': point, 'yaw': rng.uniform(0, 360), 'scale': 1.0, 'biome': 'road'})

    # Зоны застройки (город/заправки/радтаун): по слою Concrete. В них, на дорогах и рядом руд не будет.
    zones = find_zones(paint, height, rng=rng)

    def in_zone(x, z):
        return any(math.hypot(x - zn['center'][0], z - zn['center'][1]) < zn['radius'] + ORE_ZONE_MARGIN
                   for zn in zones)

    def near_road(x, z):
        r = ORE_ROAD_RING
        for dx, dz in ((0, 0), (r, 0), (-r, 0), (0, r), (0, -r), (r, r), (r, -r), (-r, r), (-r, -r)):
            w = paint(x + dx, z + dz)
            if w[5] > 40 or w[6] > 40:
                return True
        return False

    # Руды: камень/металл/сера. Больше всего на скалах (слой Rock = индекс 4) и крутых склонах.
    ore_prefabs = {'stone': 'Resources/objects/ores/stone_ore.prefab',
                   'metal': 'Resources/objects/ores/metal_ore.prefab',
                   'sulfur': 'Resources/objects/ores/sulphur_ore.prefab'}
    ore_taken = set()
    for x0 in range(-1450, 1450, ORE_STEP):
        for z0 in range(-1450, 1450, ORE_STEP):
            x, z = x0 + rng.uniform(-6, 6), z0 + rng.uniform(-6, 6)
            y = height(x, z)
            if y < 1.5 or y > 240:
                continue
            weights = paint(x, z)
            rock, road, concrete = weights[4], weights[5], weights[6]
            slope = max(abs(height(x+2, z)-y), abs(height(x, z+2)-y)) / 2
            if slope > 1.1 or road + concrete > 50:
                continue
            rocky = rock > 140 or slope > .28 or y > 45
            roll = rng.random() / ORE_BOOST
            if rocky and roll < .09:
                kind = 'metal'
            elif rocky and roll < .16:
                kind = 'sulfur'
            elif roll < (.16 if rocky else .03):
                kind = 'stone'
            else:
                continue
            if in_zone(x, z) or near_road(x, z):
                continue
            cell = (int(x // ORE_CELL), int(z // ORE_CELL))
            if cell in ore_taken:
                continue
            ore_taken.add(cell)
            populations.append({'kind': 'ore', 'prefab': ore_prefabs[kind], 'biome': kind,
                                'position': [round(x, 3), round(y - .1, 3), round(z, 3)],
                                'yaw': round(rng.uniform(0, 360), 2), 'scale': round(rng.uniform(.9, 1.2), 3)})

    # Keep a nearby biome-correct tree accessible for the first login.
    spawn = json.loads((HERE / 'world_manifest.json').read_text(encoding='utf-8'))['default_spawn']
    x, z = spawn[0] + 4, spawn[2] + 3
    weights = paint(x, z)
    biome = 'arctic' if weights[1] > max(weights[0], weights[2], weights[3]) else 'arid' if weights[0] > max(weights[2], weights[3]) else 'temperate'
    populations.append({'kind': 'tree', 'prefab': groups[biome][0], 'biome': biome,
                        'position': [x, height(x, z), z], 'yaw': 0, 'scale': 1.0})
    output = {'seed': 369744028, 'placement': 'terrain layers: snow/sand/grass/forest; road layer index 5',
              'prefabs': catalogue, 'items': items, 'zones': zones, 'entities': populations}
    (HERE / 'resource_world.json').write_text(json.dumps(output, indent=2), encoding='utf-8')
    with zipfile.ZipFile(HERE / 'terrain_cache.zip', 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('heights.bin', heights)
        archive.writestr('metadata.json', json.dumps({'resolution': res, 'origin': [-1536, -500, -1536], 'step': 1.5}))
    print('Prefabs:', len(catalogue), 'items:', len(items), 'trees:', sum(e['kind']=='tree' for e in populations), 'road barrels:', len(road_points), 'ores:', sum(e['kind']=='ore' for e in populations))
    print('Zones:', len(zones), '(town:', sum(z['kind'] == 'town' for z in zones),
          'gas/small:', sum(z['kind'] == 'gas' for z in zones), ')')
    for z in zones[:25]:
        print('  ', z['name'], z['kind'], 'center', z['center'], 'radius', z['radius'], 'area', z['area'])
    print('Радтаун и точные границы уточняются в игре: встаньте в центр и /zone radtown [радиус]')
    print('Nearby tree:', populations[-1])
    if road_points:
        print('Nearest road barrel:', min(road_points, key=lambda p:(p[0]-spawn[0])**2+(p[2]-spawn[2])**2))


if __name__ == '__main__':
    main()
