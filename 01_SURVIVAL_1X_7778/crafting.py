"""Recipe-driven crafting and the client's native SyncList<QueueItem> wire format."""
import math
import logging

CRAFT_LOG = logging.getLogger("crafting")
import struct
import time
from dataclasses import dataclass

from wire import ProtocolError, blob, message, string, varint, varuint


@dataclass
class Job:
    name: str
    amount: int
    skin: int
    duration: int
    remaining: int
    deadline: float = 0

    def wire(self):
        return string(self.name)+varint(self.amount)+varint(self.skin)+varint(self.remaining)


class Crafting:
    def __init__(self, player):
        self.player = player
        self.queue = []

    def initial(self):
        return (struct.pack('<I',len(self.queue))+b''.join(j.wire() for j in self.queue)
                + struct.pack('<If',0,0.0))

    def change(self, operation, index=0, job=None):
        # Native 0x173dddc: ADD=0, SET=1, INSERT=2, REMOVEAT=3, CLEAR=4.
        delta = struct.pack('<I',1)+bytes([operation])
        if operation in (1,2,3):
            delta += struct.pack('<I',index)
        if operation in (0,1,2):
            delta += job.wire()
        component = struct.pack('<Q',1)+delta+varuint(0)
        payload = varuint(1 << 7)+bytes([len(component) & 255])+component
        self.player.send(message('Mirror.EntityStateMessage',varuint(self.player.net_id)+blob(payload)))

    def consume(self, costs):
        slots = self.player.slots
        if any(sum(item.amount for i,item in slots.items() if i < 30 and item.name == name) < amount
               for name,amount in costs.items()):
            raise ProtocolError('not enough materials')
        changed = set()
        for name,amount in costs.items():
            for slot,item in list(sorted(slots.items())):
                if slot >= 30 or item.name != name:
                    continue
                take = min(amount,item.amount)
                item.amount -= take
                amount -= take
                changed.add(slot)
                if item.amount == 0:
                    del slots[slot]
                if not amount:
                    break
        for slot in sorted(changed):
            self.player.update_slot(slot)
        if any(slot >= 24 for slot in changed):
            self.player.equip_visual()

    def deliver(self, name, amount, skin=-1):
        from server import Item
        data = self.player.server.items[name]
        item = Item(name,amount,data['durability'],data['ammo'],skin)
        remaining = self.player.give_item(item)
        if remaining:
            item.amount = remaining
            world = self.player.server.world
            if world:
                world.drop(item,self.player.position)
            else:
                raise ProtocolError('inventory full without a drop world')

    def enqueue(self, name, amount, skin):
        recipe = self.player.server.items.get(name)
        if not recipe or not recipe['craftable']:
            raise ProtocolError('unknown or uncraftable item')
        if (len(self.queue) >= 5 and __import__('os').environ.get('REVOKED_MODE') not in ('fun_clean', 'fun_hvh')) or not 1 <= amount <= 1000 or not -1 <= skin < 1000000:
            raise ProtocolError('invalid craft count, skin or full queue')   # любой скин разрешён
        if recipe['blueprint'] and name not in self.player.blueprints:
            raise ProtocolError('blueprint not learned')
        # все скины и магазинные предметы открыты: проверка store entitlement убрана
        costs = {n:a*amount for n,a in recipe['requirements'].items()}
        if not costs:
            raise ProtocolError('recipe has no materials')
        self.consume(costs)
        # Fun modes: pay the complete recipe once, then deliver the entire
        # requested stack right now, never create a timed queue entry.
        import os
        if os.environ.get('REVOKED_MODE') in ('fun_clean', 'fun_hvh'):
            self.deliver(name, int(amount), -1 if skin == 0 else skin)
            CRAFT_LOG.info('CRAFT instant fun player=%s item=%s count=%s',
                           getattr(self.player, 'net_id', '?'), name, amount)
            return
        # RATE_X speeds up each item in the queue; do not alter the global clock.
        from rate_control import current_rate
        rate = max(0.01, float(current_rate()))
        duration = max(1, math.ceil(float(recipe['duration']) / min(rate, 1.0)))
        job = Job(name,amount,-1 if skin == 0 else skin,duration,duration)
        if not self.queue:
            job.deadline = time.monotonic()+duration
        self.queue.append(job)
        CRAFT_LOG.info('CRAFT enqueued player=%s item=%s count=%s duration=%s', getattr(self.player,'net_id','?'), name, amount, duration)
        self.change(0,job=job)

    def cancel(self, index):
        if not 0 <= index < len(self.queue):
            raise ProtocolError('invalid queue index')
        job = self.queue.pop(index)
        self.change(3,index)
        for name,amount in self.player.server.items[job.name]['requirements'].items():
            self.deliver(name,amount*job.amount)
        if index == 0 and self.queue:
            self.queue[0].deadline = time.monotonic()+self.queue[0].duration

    def tick(self, now=None):
        if not self.queue:
            return
        now = time.monotonic() if now is None else now
        job = self.queue[0]
        if not math.isfinite(job.deadline) or job.deadline <= 0:
            CRAFT_LOG.warning('CRAFT deadline recovered player=%s item=%s', getattr(self.player, 'net_id', '?'), job.name)
            job.deadline = now + max(1, job.duration)
        remaining = max(0,math.ceil(job.deadline-now))
        if remaining == 0:
            try:
                # A 10x server produces up to 10 units per second, not one unit/sec.
                from rate_control import current_rate
                batch_amount = min(job.amount, max(1, int(float(current_rate()))))
                self.deliver(job.name,batch_amount,job.skin)
            except Exception:
                CRAFT_LOG.exception('CRAFT delivery failed player=%s item=%s; retry next tick', getattr(self.player, 'net_id', '?'), job.name)
                job.deadline = now + 2
                job.remaining = 2
                try:
                    self.change(1,0,job)
                except Exception:
                    CRAFT_LOG.exception('CRAFT retry sync failed')
                return
            CRAFT_LOG.info('CRAFT delivered player=%s item=%s',getattr(self.player,'net_id','?'),job.name)
            job.amount -= batch_amount
            if not job.amount:
                self.queue.pop(0)
                self.change(3,0)
                if self.queue:
                    self.queue[0].deadline = now+self.queue[0].duration
            else:
                job.deadline = now+job.duration
                job.remaining = job.duration
                self.change(1,0,job)
        elif remaining != job.remaining:
            job.remaining = remaining
            self.change(1,0,job)

    def research(self, name):
        node = self.player.server.gameplay.get('research',{}).get(name)
        if not node or name in self.player.blueprints:
            raise ProtocolError('unknown or already learned blueprint')
        # Дерево исследований - граф соседей (у металлической брони родители замкнуты в кольцо),
        # поэтому достаточно изучить ЛЮБОГО соседа, а не всех сразу.
        try:
            from config import RESEARCH_IGNORE_LEVEL
        except Exception:
            RESEARCH_IGNORE_LEVEL = True
        if not RESEARCH_IGNORE_LEVEL and getattr(self.player, 'level', 1) < node.get('level', 1):
            raise ProtocolError('level too low')
        parents = node['parents']
        if parents and not any(parent in self.player.blueprints for parent in parents):
            raise ProtocolError('learn a neighbouring blueprint first: ' + ', '.join(parents))
        self.consume({'scrap':node['cost']})
        self.player.blueprints.add(name)
        self.player.send(self.player.rpc('PlayerBlueprints','RpcUpdateTechTree',sorted(self.player.blueprints)))
