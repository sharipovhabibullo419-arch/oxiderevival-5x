"""Server-side proximity voice routing core.

Integration boundary: call route(sender_session, encoded_frame, sessions) only
AFTER the existing game transport authenticates the sender and decodes a
Dissonance voice frame. This module does not implement Mirror/Telepathy framing.
"""
import math
import time

VOICE_RADIUS = 30.0
MAX_FRAME_BYTES = 4096
MAX_FRAMES_PER_SECOND = 60

class ProximityVoiceRouter:
    def __init__(self, radius=VOICE_RADIUS):
        self.radius = float(radius)
        self._rate = {}

    def forget(self, session):
        self._rate.pop(id(session), None)

    def route(self, sender, frame, sessions):
        """Return nearby sessions eligible for forwarding the encoded frame.

        The caller must transmit the original frame using its authenticated
        game's voice transport. Never trust a sender ID embedded in a frame.
        """
        if not isinstance(frame, (bytes, bytearray, memoryview)):
            return []
        if not 0 < len(frame) <= MAX_FRAME_BYTES:
            return []
        if not getattr(sender, 'spawned', False) or not getattr(sender, 'initialized', False):
            return []
        now = time.monotonic()
        key = id(sender)
        window, count = self._rate.get(key, (now, 0))
        if now - window >= 1.0:
            window, count = now, 0
        if count >= MAX_FRAMES_PER_SECOND:
            return []
        self._rate[key] = (window, count + 1)
        pos = getattr(sender, 'position', None)
        if pos is None or len(pos) != 3:
            return []
        try:
            if not all(math.isfinite(float(v)) for v in pos):
                return []
        except (TypeError, ValueError):
            return []
        out = []
        r2 = self.radius * self.radius
        for target in tuple(sessions):
            if target is sender or not getattr(target, 'spawned', False) or not getattr(target, 'initialized', False):
                continue
            dst = getattr(target, 'position', None)
            try:
                if dst is not None and len(dst) == 3 and all(math.isfinite(float(v)) for v in dst):
                    if sum((float(a)-float(b))**2 for a,b in zip(pos,dst)) <= r2:
                        out.append(target)
            except (TypeError, ValueError):
                continue
        return out
