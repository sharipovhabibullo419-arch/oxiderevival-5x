"""Use a *real* networked death handler for construction pieces before removal.

No made-up RPC name or particle ID. The client prefab must contain
EntityDeathHandler for this to do anything. The handler's actual visual output
is controlled by the client's APK, not this module.
"""
from __future__ import annotations


def notify(server, entity):
    prefab = (getattr(entity, 'prefab', '') or '').lower()
    if '/construction/' not in prefab or not getattr(server, 'world', None):
        return False
    try:
        from wire import stable_hash
        signature = 'System.Void Oxide.EntityDeathHandler::RpcOnDeath()'
        raw = server.piece_rpc(entity.net_id, 'EntityDeathHandler', stable_hash(signature) & 0xffff)
        if raw is None:
            return False
        for session in list(server.sessions.values()):
            if session.spawned and not session.writer.is_closing() and entity.net_id in session.visible:
                session.send(raw)
        return True
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return False
