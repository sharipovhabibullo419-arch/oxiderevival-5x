"""Async, dependency-injected chat challenges and map events.

Wire send_system, grant_reward and spawn_event to the game's existing APIs.
No network or game-world assumptions are made here.
"""
import asyncio
import random
import time
from dataclasses import dataclass


def server_message(message):
    return '<color=red>SERVER:</color> ' + str(message)


@dataclass
class Challenge:
    prompt: str
    answer: str
    expires_at: float
    winner: str = ''


class MiniEventManager:
    def __init__(self, send_system, grant_reward, spawn_event=None, *, reward=100,
                 challenge_seconds=45, interval_seconds=300, rng=None):
        self.send_system = send_system
        self.grant_reward = grant_reward
        self.spawn_event = spawn_event
        self.reward = reward
        self.challenge_seconds = challenge_seconds
        self.interval_seconds = interval_seconds
        self.rng = rng or random.Random()
        self.active = None
        self._lock = asyncio.Lock()

    async def start_challenge(self):
        async with self._lock:
            if self.active and not self.active.winner and time.monotonic() < self.active.expires_at:
                return False
            if self.rng.randrange(2):
                a, b = self.rng.randint(2, 30), self.rng.randint(2, 30)
                prompt, answer = f'{a} + {b} = ?', str(a + b)
            else:
                answer = self.rng.choice(('oxide', 'airdrop', 'survival', 'server'))
                prompt = f'Напишите слово: {answer}'
            self.active = Challenge(prompt, answer, time.monotonic() + self.challenge_seconds)
            await self.send_system(server_message(f'Задачка: {prompt}'))
            return True

    async def submit_answer(self, player_id, answer):
        async with self._lock:
            c = self.active
            if not c or c.winner or time.monotonic() >= c.expires_at:
                return False
            if str(answer).strip().casefold() != c.answer.casefold():
                return False
            # Grant first; mark winner only on success, preventing lost rewards.
            await self.grant_reward(player_id, self.reward)
            c.winner = str(player_id)
            await self.send_system(server_message(f'Победитель: {player_id}! Награда: {self.reward}'))
            return True

    async def start_map_event(self, bounds):
        if self.spawn_event is None:
            return False
        min_x, min_z, max_x, max_z = bounds
        if not (min_x < max_x and min_z < max_z):
            raise ValueError('invalid map bounds')
        kind = self.rng.choice(('airdrop', 'resources', 'event_zone'))
        x, z = self.rng.uniform(min_x, max_x), self.rng.uniform(min_z, max_z)
        await self.spawn_event(kind, x, z)
        await self.send_system(server_message(f'Запустился ивент {kind} в локации ({x:.0f}, {z:.0f})!'))
        return True

    async def run(self):
        while True:
            await asyncio.sleep(self.interval_seconds)
            await self.start_challenge()
