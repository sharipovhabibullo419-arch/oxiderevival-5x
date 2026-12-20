import pathlib, py_compile
p = pathlib.Path('01_SURVIVAL_1X_7778/srv_3.py')
s = p.read_text(encoding='utf-8')
if '_PFRequest' in s:
    print('уже пропатчено'); raise SystemExit
inject = '''import re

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
'''
p.write_text(s.replace('import re', inject, 1), encoding='utf-8')
py_compile.compile(str(p), doraise=True)
print('srv_3.py: UA patch OK')
