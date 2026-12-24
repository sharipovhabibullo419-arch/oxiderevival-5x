"""Extract this client's network prefab layouts and construction data, with IDA evidence."""
import json
import re
from pathlib import Path
from build_world import blocks

HERE=Path(__file__).resolve().parent
ASSETS=HERE.parent

def run():
    names,parents={},{}
    for path in (ASSETS/'Scripts').rglob('*.cs'):
        meta=path.with_suffix('.cs.meta')
        if meta.exists():
            names[re.search(r'guid: (\w+)',meta.read_text())[1]]=path.stem
        text=path.read_text(encoding='utf-8-sig')
        m=re.search(r'public (?:abstract |sealed )?class (\w+)\s*:\s*([\w.]+)',text)
        if m: parents[m[1]]=m[2].split('.')[-1]
    def network(name):
        seen=set()
        while name and name not in seen:
            if name=='NetworkBehaviour': return True
            seen.add(name); name=parents.get(name)
        return False
    layouts={}
    for path in (HERE/'research').glob('*.c'):
        text=path.read_text(encoding='utf-8')
        name=text.splitlines()[0].removeprefix('// ')
        if not name.endswith('$$SerializeSyncVars'): continue
        name=name.split('$$')[0].split('.')[-1]
        initial=text.split('if ( forceAll )')[-1].split('return;')[0]
        fields=re.findall(r'Mirror_NetworkWriterExtensions__Write(\w+)\(writer, this->fields\.(\w+),',initial)
        if fields: layouts[name]=fields
    def data_block(text):
        result={}
        for key,val in re.findall(r'^  (\w+): ([^\n]+)',text,re.M):
            try: result[key]=float(val) if '.' in val else int(val)
            except ValueError: result[key]=val
        return result
    def catalogue(text):
        parts=blocks(text)
        root=next(iter(parts.values()))
        components=[]; data={}
        for fid in re.findall(r'component: \{fileID: (\d+)\}',root):
            block=parts[fid]
            m=re.search(r'm_Script: .*guid: (\w+)',block)
            name=names.get(m[1],'') if m else ''
            if network(name):
                components.append(name); data[name]=data_block(block)
        return parts,components,data
    prefabs={}
    for path in (ASSETS/'Resources').rglob('*.prefab'):
        if path.name=='player.prefab': continue
        text=path.read_text(encoding='utf-8')
        asset=re.search(r'_assetId: (\d+)',text)
        if not asset: continue
        parts,components,data=catalogue(text)
        entry=dict(asset_id=int(asset[1]),components=components,data=data)
        if 'BuildingPiece' in data:
            block=next(b for b in parts.values() if re.search(r'^  m_PieceName:',b,re.M))
            entry['name']=data['BuildingPiece']['m_PieceName']
            entry['piece_index']=data['BuildingPiece']['m_PieceIndex']
            entry['cost']=dict((n,int(v)) for n,v in re.findall(r'm_Name: ([^\n]+)\n    m_Amount: (\d+)',block))
            entry['deployable']=bool(data['BuildingPiece'].get('m_Deployable'))
            entry['pickup']=data['BuildingPiece'].get('m_PickupItem','')
            entry['grades']=[]
            grades=re.search(r'  m_Grades:\n(.*?)  m_Grade:',block,re.S)
            if grades:
                for fid in re.findall(r'fileID: (\d+)',grades[1]):
                    grade=parts[fid]
                    entry['grades'].append(dict(data_block(grade),cost=dict((n,int(v)) for n,v in re.findall(r'm_Name: ([^\n]+)\n    m_Amount: (\d+)',grade))))
            bounds=re.search(r'm_Bounds:\n    m_Center: \{x: ([^,]+), y: ([^,]+), z: ([^}]+)\}\n    m_Extent: \{x: ([^,]+), y: ([^,]+), z: ([^}]+)\}',block)
            if bounds: entry['bounds']=[float(v) for v in bounds.groups()]
        prefabs[path.relative_to(ASSETS).as_posix()]=entry
    text=(ASSETS/'Scenes/Island_Scene.unity').read_text(encoding='utf-8')
    parts=blocks(text)
    root=parts['249']; scene=[]
    for fid in re.findall(r'component: \{fileID: (\d+)\}',root):
        match=re.search(r'm_Script: .*guid: (\w+)',parts[fid])
        name=names.get(match[1],'') if match else ''
        if network(name): scene.append(name)
    output=dict(prefabs=prefabs,layouts=layouts,scene_components=scene)
    (HERE/'entity_manifest.json').write_text(json.dumps(output,indent=2),encoding='utf-8')
    print('Network prefabs:',len(prefabs),'layouts:',len(layouts),'scene:',scene)
    print('Building prefabs:',[(p['name'],p['piece_index']) for p in prefabs.values() if 'name' in p])

if __name__=='__main__': run()
