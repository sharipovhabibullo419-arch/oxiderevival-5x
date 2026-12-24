"""Extract recipes, default properties, tools and research from exported client assets."""
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent


def extract():
    database = (ASSETS / 'Resources/custom data/Item Database.asset').read_text(encoding='utf-8')
    items = {}
    for match in re.finditer(r'^      m_ShortName: ([^\n]+)\n(.*?)(?=^    - m_Name: |^  - m_Name: |\Z)', database, re.S | re.M):
        body = match[2]
        def scalar(key, default=0):
            found = re.search(r'^      '+key+r': ([^\n]+)', body, re.M)
            return int(found[1]) if found else default
        props = {}
        for prop in re.finditer(r'^      - m_Name: ([^\n]+)\n(.*?)(?=^      - m_Name:|^      m_IsBuildable:)', body, re.S | re.M):
            props[prop[1]] = prop[2]
        durability = re.search(r'm_Float:\n          m_Current: ([\d.]+)', props.get('Durability', ''))
        recipe = re.search(r'      m_Recipe:\n(.*?)      m_Purchase:', body, re.S)[1]
        requirements = dict((n, int(a)) for n,a in re.findall(r'm_Name: ([^\n]+)\n          m_Amount: (\d+)', recipe))
        category = re.search(r'      m_Category: ([^\n]+)', body)[1]
        items[match[1]] = dict(id=scalar('m_Id'), stack=scalar('m_StackSize',1),
            category=category, craftable=bool(scalar('m_IsCraftable')),
            blueprint=bool(scalar('m_HasBlueprint')), store=bool(scalar('m_StoreItem')),
            duration=int(re.search(r'm_Duration: (\d+)', recipe)[1]), requirements=requirements,
            durability=float(durability[1]) if durability else -1,
            ammo=0 if 'Ammo Type' in props else -1)
    nodes, names = {}, {}
    for path in (ASSETS/'MonoBehaviour').glob('Tech*.asset'):
        text = path.read_text(encoding='utf-8')
        item = re.search(r'^  item: ([^\n]+)', text, re.M)
        if not item:
            continue
        guid = re.search(r'guid: (\w+)', path.with_suffix('.asset.meta').read_text())[1]
        names[guid] = item[1]
        parents = re.findall(r'node: \{fileID: \d+, guid: (\w+)', text.split('_fieldName: input')[-1])
        nodes[item[1]] = dict(cost=int(re.search(r'^  cost: (\d+)',text,re.M)[1]),
                              level=int(re.search(r'^  level: (\d+)',text,re.M)[1]), parents=parents)
    for node in nodes.values():
        node['parents'] = [names[g] for g in node['parents']]
    tools = {}
    player = (ASSETS/'Resources/player.prefab').read_text(encoding='utf-8')
    for block in player.split('--- !u!'):
        name = re.search(r'm_ObjectName: ([^\n]+)', block)
        damage = re.search(r'm_DamagePerHit: ([\d.]+)', block)
        if name and damage:
            efficiency = re.search(r'm_Efficiency: ([\d.]+)', block)
            cooldown = re.search(r'm_TimeBetweenAttacks: ([\d.]+)', block)
            tools[name[1]] = dict(damage=float(damage[1]), efficiency=float(efficiency[1]) if efficiency else 0,
                                  cooldown=float(cooldown[1]) if cooldown else .6)
    data = dict(items=items, research=nodes, tools=tools,
                provenance='Recipes, defaults, tools and research: exported client assets. Harvest amounts: local configurable approximation; original server balance unavailable.')
    (HERE/'gameplay_manifest.json').write_text(json.dumps(data,indent=2),encoding='utf-8')
    print('Items:', len(items), 'craftable:', sum(i['craftable'] for i in items.values()), 'research:',len(nodes), 'tools:',len(tools))


if __name__ == '__main__':
    extract()
