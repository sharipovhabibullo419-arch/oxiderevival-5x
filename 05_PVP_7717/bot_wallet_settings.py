"""Fixed-price bot currency and deterministic non-random donate offer."""
from __future__ import annotations
import json
import os
import re
import tempfile
import threading
from pathlib import Path

PATH=Path(__file__).resolve().parent/'bot_wallet_settings.json'
_LOCK=threading.RLock()
DEFAULT={'packages':{'100':50,'250':110}, 'donate_key':'quarry','donate_title':'Доступ к карьеру','donate_price':100, 'free_case_keys':[]}

def get_settings():
    with _LOCK:
        try:
            d=json.loads(PATH.read_text('utf-8'))
            if isinstance(d,dict):
                update_settings(d,save=False)
                return {'packages':{str(k):int(v) for k,v in d.get('packages',DEFAULT['packages']).items()},
                        'donate_key':d.get('donate_key',DEFAULT['donate_key']),
                        'donate_title':d.get('donate_title',DEFAULT['donate_title']),
                        'donate_price':int(d.get('donate_price',100)),
                        'free_case_keys':list(d.get('free_case_keys') or [])}
        except (ValueError,TypeError,KeyError,OSError,AttributeError):pass
    return dict(DEFAULT)

def update_settings(data,save=True):
    if not isinstance(data,dict):raise ValueError('Неверные настройки кошелька')
    pk=data.get('packages')
    if not isinstance(pk,dict) or not 1<=len(pk)<=6:
        raise ValueError('Нужно 1–6 пакетов пополнения')
    cleaned={}
    for qty,stars in pk.items():
        qty=int(qty);stars=int(stars)
        if not 1<=qty<=100000 or not 1<=stars<=100000:raise ValueError('Некорректная цена пополнения')
        cleaned[str(qty)]=stars
    key=str(data.get('donate_key','')).lower()
    if not re.fullmatch(r'[a-z0-9.*_-]{1,64}',key):raise ValueError('Неверный ключ доната')
    title=str(data.get('donate_title','')).strip()
    if not 2<=len(title)<=70:raise ValueError('Название: 2–70 символов')
    price=int(data.get('donate_price',100))
    if not 1<=price<=100000:raise ValueError('Стоимость: 1–100000 монет')
    from config import DONOR_CRAFT_KEYS
    selected = data.get('free_case_keys', [])
    if not isinstance(selected, list) or len(selected)>len(DONOR_CRAFT_KEYS):
        raise ValueError('Некорректный список наград бесплатного кейса')
    selected = list(dict.fromkeys(str(x).strip() for x in selected))
    if any(x not in DONOR_CRAFT_KEYS for x in selected):
        raise ValueError('Награда отсутствует в серверном списке доната')
    obj={'packages':cleaned,'donate_key':key,'donate_title':title,'donate_price':price,
         'free_case_keys':selected}
    if save:
        with _LOCK:
            fd,tmp=tempfile.mkstemp(prefix='.wallet-settings-',dir=str(PATH.parent))
            try:
                with os.fdopen(fd,'w',encoding='utf8') as f:
                    os.fchmod(f.fileno(),0o600)
                    json.dump(obj,f,ensure_ascii=False,indent=2)
                    f.flush();os.fsync(f.fileno())
                os.replace(tmp,PATH)
            finally:
                if os.path.exists(tmp):os.unlink(tmp)
    return obj
