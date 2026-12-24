"""Extract container labels, starter definitions and weapon IDs without Unity."""
import json
import re
import struct
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent


def blocks(text):
    return {m[2]: m[3] for m in re.finditer(r'--- !u!(\d+) &(\d+)\n(.*?)(?=--- !u!|\Z)', text, re.S)}


def main():
    scene = blocks((ASSETS / 'Scenes/Island_Scene.unity').read_text(encoding='utf-8'))
    prefab = blocks((ASSETS / 'Resources/player.prefab').read_text(encoding='utf-8'))
    containers = {'Inventory': [0, 24], 'Hotbar': [24, 6]}
    gui_guid = re.search(r'guid: (\w+)', (ASSETS / 'Scripts/Assembly-CSharp/Oxide/GUISystem/GUIController.cs.meta').read_text())[1]
    gui = next(b for b in scene.values() if gui_guid in b)
    refs = re.search(r'EquipmentContainers:(.*?)(?=\n  \w|\Z)', gui, re.S)
    if refs:
        for index, fid in enumerate(re.findall(r'fileID: (\d+)', refs[1])):
            label = re.search(r'  _Name: (.+)', scene[fid])[1]
            containers[label] = [30 + index, 1]

    fp = {}
    for block in prefab.values():
        name = re.search(r'  m_ObjectName: (.+)', block)
        ident = re.search(r'  m_ObjectID: (-?\d+)', block)
        if name and ident:
            fp[name[1]] = int(ident[1])
    equipment = next(b for b in prefab.values() if 'm_EquipmentPieces:' in b)
    equipment_names = re.findall(r'  - m_ItemName: (.+)', equipment)
    terrain = (ASSETS / 'TerrainData/NewIslandTerrain.asset').read_text(encoding='utf-8')
    heights = bytes.fromhex(re.search(r'm_Heights: ([0-9a-f]+)', terrain)[1])
    resolution = int(re.search(r'm_Resolution: (\d+)', terrain)[1])
    # This Unity heightmap stores signed positive 16-bit heights (0..32767).
    x, z = -205.2, 743.0
    gx, gz = (x + 1536) / 1.5, (z + 1536) / 1.5
    ix, iz = int(gx), int(gz)
    fx, fz = gx - ix, gz - iz
    def height(xx, zz):
        return struct.unpack_from('<H', heights, (zz * resolution + xx) * 2)[0] / 32767 * 1000 - 500
    south = height(ix, iz) * (1 - fx) + height(ix + 1, iz) * fx
    north = height(ix, iz + 1) * (1 - fx) + height(ix + 1, iz + 1) * fx
    ground = south * (1 - fz) + north * fz
    data = {'containers': containers, 'fp_object_ids': fp, 'default_spawn': [x, ground + 0.5, z],
            'spawn_ground_height': ground,
            'equipment_pieces': equipment_names,
            'game_controller_scene_id': 14923768562166865302}
    (HERE / 'world_manifest.json').write_text(json.dumps(data, indent=2), encoding='utf-8')
    print('Extracted world manifest; spawn:', data['default_spawn'])


if __name__ == '__main__':
    main()
