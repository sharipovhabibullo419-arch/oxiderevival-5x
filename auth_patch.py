import pathlib, py_compile
p = pathlib.Path('01_SURVIVAL_1X_7778/srv_3.py')
s = p.read_text(encoding='utf-8')
if 'REVOKED_LOCAL_AUTH' in s:
    print('уже пропатчено'); raise SystemExit
i = s.index('async def login_identity')
j = s.index('"""', s.index('"""', i) + 3) + 3
inject = """
        if __import__('os').environ.get('REVOKED_LOCAL_AUTH', '0') == '1':
            local_id = (claimed or '').strip()
            if not local_id:
                raise ProtocolError('auth: локальный режим - нет PlayFabId')
            if not self.__dict__.get('_warned_localauth'):
                self._warned_localauth = True
                LOG.warning('AUTH LOCAL MODE: PlayFab недоступен, принимаю AccountId клиента')
            LOG.info('AUTH LOCAL MODE account=%s', local_id)
            return local_id, []
"""
p.write_text(s[:j] + inject + s[j:], encoding='utf-8')
py_compile.compile(str(p), doraise=True)
print('srv_3.py propsатчен, компиляция OK')
