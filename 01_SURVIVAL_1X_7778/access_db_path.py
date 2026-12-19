"""Resolve the shared DB without creating a second subscription database."""
import os
from pathlib import Path

def resolve_access_db(here):
    here=Path(here).resolve()
    root=here.parent
    candidates=[root/'telegram_grants.sqlite3',root/'00_SHARED_ACCESS'/'telegram_grants.sqlite3']
    existing={p.resolve() for p in candidates if p.is_file()}
    if len(existing)>1:raise RuntimeError('Conflicting shared pass databases; stop and reconcile them')
    configured=os.environ.get('REVOKED_SHARED_TG_DB')
    if configured:
        p=Path(configured).resolve(strict=True)
        if existing and p not in existing:raise RuntimeError('Configured pass DB differs from shared DB')
    elif existing:p=next(iter(existing))
    else:raise FileNotFoundError('Shared pass DB missing; restore it before starting')
    if not p.is_file() or p.stat().st_size==0:raise RuntimeError('Invalid shared pass DB: '+str(p))
    return p
