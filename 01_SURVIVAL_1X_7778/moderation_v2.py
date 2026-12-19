"""Moderation audit and safe Unity chat text. Never trust rich text in player names/reasons."""
import json
import logging
import os
import re
import time

LOG = logging.getLogger('island.moderation')
TAGS = re.compile(r'<[^>]*>')

def clean_notice(value, max_chars=160):
    text = TAGS.sub('', str(value or ''))
    return ''.join(c for c in text if c.isprintable() and c not in '<>')[:max_chars].strip() or '?'

def moderation_audit(root, kind, actor_name, actor_id, target_name, target_id, reason, expires=None):
    event = {'utc':time.time(), 'kind':kind, 'actor_name':clean_notice(actor_name),
             'actor_id':str(actor_id), 'target_name':clean_notice(target_name),
             'target_id':str(target_id), 'reason':clean_notice(reason), 'expires':expires}
    path = root/'moderation_audit.jsonl'
    try:
        fd = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_APPEND, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(json.dumps(event, ensure_ascii=False) + '\n')
    except OSError:
        LOG.exception('Moderation audit write failed')
    return event
