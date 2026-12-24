"""Rebuild the protocol catalogue from this client's exported assets and IDA output."""
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent

def extract():
    sources = {}
    guids = {}
    for path in (ASSETS / 'Scripts').rglob('*.cs'):
        text = path.read_text(encoding='utf-8-sig')
        match = re.search(r'public (?:sealed |abstract )?class (\w+)\s*:\s*([\w.]+)', text)
        if match:
            sources[match[1]] = (match[2].split('.')[-1], path)
        meta = path.with_suffix('.cs.meta')
        if meta.exists():
            match = re.search(r'guid: (\w+)', meta.read_text())
            if match:
                guids[match[1]] = path.stem

    def network(name, seen=None):
        if name == 'NetworkBehaviour':
            return True
        seen = set() if seen is None else seen
        if name in seen or name not in sources:
            return False
        seen.add(name)
        return network(sources[name][0], seen)

    prefab = (ASSETS / 'Resources/player.prefab').read_text()
    blocks = {m[2]: m[3] for m in re.finditer(r'--- !u!(\d+) &(\d+)\n(.*?)(?=--- !u!|\Z)', prefab, re.S)}
    root = next(iter(blocks.values()))
    components = []
    for fid in re.findall(r'component: \{fileID: (\d+)\}', root):
        block = blocks[fid]
        match = re.search(r'm_Script: .*guid: (\w+)', block)
        if match:
            name = guids.get(match[1], '')
            if network(name):
                components.append({'index': len(components), 'class': name, 'file_id': fid})

    rpcs = {}
    messages = {}
    for path in (HERE / 'research').glob('*.c'):
        text = path.read_text(encoding='utf-8')
        name = text.splitlines()[0].removeprefix('// ')
        call = re.search(r'Mirror_NetworkBehaviour__Send(Command|TargetRPC|RPC)Internal\(.*?StringLiteral_\d+,\s*(-?\d+),', text, re.S)
        if call and '$$' in name:
            owner, method = name.split('$$', 1)
            writes = re.findall(r'Mirror_NetworkWriterExtensions__Write(\w+)\([^,]+,\s*(\w+)\s*[,)]', text[:call.start()])
            if 'Write_Oxide_Move(' in text[:call.start()]:
                writes = [('Move', 'move')]
            if 'Write_System_String__(' in text[:call.start()]:
                writes = [('StringArray', 'items')]
            if owner == 'PlayerBlueprints' and method == 'OnStartAuthority':
                method = 'CmdBlueprintsRequest'
                name = owner + '$$' + method
            rpcs[name] = {'class': owner, 'method': method, 'kind': call[1],
                          'hash': int(call[2]) & 65535, 'hash32': int(call[2]),
                          'fields': writes, 'evidence': 'research/' + path.name}
        match = re.fullmatch(r'Mirror.GeneratedNetworkCode\$\$_Write_([\w.]+)', name)
        if match:
            fields = re.findall(r'Mirror_NetworkWriterExtensions__Write(\w+)\(writer, value->fields\.(\w+)', text)
            messages[match[1]] = {'fields': fields, 'evidence': 'research/' + path.name}

    # IDA currently folds the RpcFixedMove wrapper into another function. Its
    # exact signature exists in the exported C#; the hash algorithm is verified
    # against CmdFixedMove and CmdPlayerReady constants in the native binary.
    from wire import stable_hash
    signature = 'System.Void Oxide.CCDrivenController::RpcFixedMove(Oxide.Move)'
    rpcs['Oxide.CCDrivenController$$RpcFixedMove'] = {
        'class': 'Oxide.CCDrivenController', 'method': 'RpcFixedMove', 'kind': 'RPC',
        'hash': stable_hash(signature) & 65535, 'hash32': stable_hash(signature),
        'fields': [['Move', 'move']], 'evidence': '../Scripts/Assembly-CSharp/Oxide/CCDrivenController.cs',
        'derived_from_signature': True}
    manifest = {'client_version': 369744028, 'scene': 'Assets/Scenes/Island_Scene.unity',
                'player_asset_id': int(re.search(r'_assetId: (\d+)', prefab)[1]),
                'components': components, 'remote_calls': rpcs, 'serializers': messages}
    (HERE / 'protocol_manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'{len(components)} network components, {len(rpcs)} remote calls, {len(messages)} serializers')
    print([(c['index'], c['class']) for c in components])

if __name__ == '__main__':
    extract()
