"""Read only the published PlayFab revision, not draft CloudScript."""
import json
import re
import urllib.request

# Static records in the project's GetServersList defaults array. Fail closed
# on ambiguity or unsupported expressions; never borrow another server's name.
_FIELD = re.compile(r'''(?:^|,)\s*([A-Za-z_][A-Za-z_0-9]*)\s*:\s*(?:('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")|([0-9]+))\s*(?=,|$)''')

def record_from_source(source, server_id, port):
    matches = []
    for block in re.findall(r"\b(?:var|let|const)\s+defaults\s*=\s*\[([\s\S]*?)\]\s*;", source):
        # The names themselves may contain [GLOBAL], so terminate on ]; only.
        for obj in re.findall(r"\{([^{}]*)\}", block):
            fields = {}
            for key, quoted, number in _FIELD.findall(obj):
                if quoted:
                    # Static literal only; no evaluating arbitrary JS code.
                    fields[key] = quoted[1:-1].replace(r"\'", "'").replace(r'\"', '"')
                else:
                    fields[key] = int(number)
            if fields.get('id') == server_id and fields.get('port') == port:
                name = fields.get('name')
                cap = fields.get('capacity', fields.get('maxPlayers'))
                if isinstance(name, str) and 0 < len(name.strip()) <= 128 and not any(ord(c)<32 for c in name):
                    matches.append((name.strip(), cap if isinstance(cap,int) and 1<=cap<=10000 else None))
    return matches[0] if len(matches)==1 else (None,None)

def fetch_published(title, secret, server_id, port):
    def call(method, body):
        request = urllib.request.Request(
            f'https://{title}.playfabapi.com/Admin/{method}',
            data=json.dumps(body).encode(),
            headers={'Content-Type':'application/json','X-SecretKey':secret})
        with urllib.request.urlopen(request, timeout=8) as response:
            reply=json.loads(response.read())
        if reply.get('code')!=200:
            raise RuntimeError('PlayFab '+method+' failed')
        return reply.get('data') or {}
    versions = call('GetCloudScriptVersions',{}).get('Versions',[])
    published = [(v['Version'],v['PublishedRevision']) for v in versions if v.get('PublishedRevision',0)>0]
    if not published:
        raise RuntimeError('no published CloudScript revision')
    version, revision=max(published)
    data=call('GetCloudScriptRevision',{'Version':version,'Revision':revision})
    if not data.get('IsPublished') or data.get('Version')!=version or data.get('Revision')!=revision:
        raise RuntimeError('CloudScript publication changed; retry next poll')
    source='\n'.join(f.get('FileContents') or '' for f in data.get('Files',[]))
    return (*record_from_source(source,server_id,port),version,revision)
