import re
import logging
ARMOR_LOG = logging.getLogger('island.armor')
from boot import *
from boot import _optional_module, _StubCrafting, _StubStore, _HERE_DIR
import zlib
import config
from config import *


class SessPart2:
    def launch_rocket(self, values):
        impact, t = self.simulate_flight(values[1], values[2], ROCKET_SPEED, ROCKET_GRAVITY)
        # REVOKED_STATIC_ROCKET_SEGMENTS_V1
        from scene_rocket_guard import correct_rocket_impact
        impact, t, _static_hit = correct_rocket_impact(self, impact, t)
        hit = self._flight_hit
        LOG.info('ROCKET by=%s start=%s impact=%s flight=%.2fs hit=%s', self.name,
                 tuple(round(c, 1) for c in values[1]), tuple(round(c, 1) for c in impact), t,
                 (hit[0], getattr(hit[1], 'net_id', None), getattr(hit[1], 'prefab', None)
                  or self.server.piece_info.get(getattr(hit[1], 'net_id', None)))
                 if hit else self._flight_end)
        loop = asyncio.get_running_loop()
        if ROCKET_VISUAL:
            self.show_projectile(list(self._flight_path), impact, yaw=values[2][1], duration=t)
        direct = None
        direct_player = None
        if hit is not None:
            if hit[0] == 'piece' and any(b['id'] == hit[1].net_id for b in self.server.built):
                direct = hit[1]
            elif hit[0] == 'player':
                direct_player = hit[1]  # прямое попадание по игроку: гарантируем смерть
        loop.call_later(t, lambda: self.explode(impact, direct=direct, direct_player=direct_player, splash=True))

    def learn_wall_point(self, pos):
        """Точка попадания пули в поверхность = реальная стена клиента. Ракета/C4 потом не пролетают сквозь неё."""
        import json, os
        server = self.server
        pts = getattr(server, 'wall_points', None)
        path = os.path.join(str(_HERE_DIR), 'wall_points.json')
        if pts is None:
            try:
                with open(path, encoding='utf-8') as fh:
                    pts = [tuple(p) for p in json.load(fh)]
            except Exception:
                pts = []
            server.wall_points = pts
            server._wall_keys = {tuple(round(c / WALL_POINT_GRID) for c in p) for p in pts}
            server._wall_dirty = 0
        q = tuple(float(c) for c in pos)
        if not all(math.isfinite(c) and abs(c) < 1e5 for c in q):
            return
        world = server.world
        terrain = getattr(world, 'terrain', None) if world else None
        if terrain is not None and q[1] - terrain.height(q[0], q[2]) < WALL_POINT_MIN_AGL:
            return                                  # земля/трава, не стена
        if any(math.dist((o.position[0], o.position[1] + 1.0, o.position[2]), q) < 2.5
               for o in server.sessions.values() if o.spawned):
            return                                  # кровь/удар по игроку
        key = tuple(round(c / WALL_POINT_GRID) for c in q)
        if key in server._wall_keys or len(pts) >= WALL_POINT_MAX:
            return
        server._wall_keys.add(key)
        pts.append(q)
        server._wall_dirty += 1
        if server._wall_dirty >= 25:
            pending = server.__dict__.get('_wall_write_task')
            if pending is None or pending.done():
                server._wall_dirty = 0
                snapshot = tuple(pts)  # immutable, cannot race with next game hit
                def persist():
                    temp = path + '.tmp'
                    with open(temp, 'w', encoding='utf-8') as fh:
                        json.dump(snapshot, fh)
                    os.replace(temp, path)
                try:
                    loop = asyncio.get_running_loop()
                    task = loop.create_task(asyncio.to_thread(persist), name='wall-points-save')
                    server.__dict__['_wall_write_task'] = task
                    def after_save(future):
                        try:
                            future.result()
                        except Exception:
                            LOG.exception('wall_points.json async write failed')
                    task.add_done_callback(after_save)
                except RuntimeError:
                    # Unit tests/synchronous startup. Network loop never uses this path.
                    persist()

    def show_projectile(self, path, impact, yaw=0.0, duration=0.5, prefab=None, step=ROCKET_VIS_STEP):
        """Видимый снаряд: ставим префаб ракеты и двигаем по рассчитанной траектории."""
        server, world = self.server, self.server.world
        if not world or len(path) < 2:
            return
        if prefab is None:
            prefab = next((p for p in sorted(world.pieces)
                           if any(k in p.lower() for k in ROCKET_VIS_PREFAB_KEYS)
                           and not any(b in p.lower() for b in ('explosion', 'launcher', 'icon', 'pickup', 'ammo'))), None)
        if prefab is None:
            LOG.info('ROCKET visual: в entity_manifest.json нет префаба ракеты')
            return
        loop = asyncio.get_running_loop()
        # Точки пути идут с шагом 0.1 с. Первые точки у самой камеры пропускаем,
        # чтобы ракета не висела под игроком.
        steps = [tuple(p) for p in path[1:]] + [tuple(impact)]
        state = {'i': 0, 'cur': None}

        def spawn_at(pos):
            # Создаём сущность сразу в нужной точке и показываем её ОДИН раз. Раньше world.place
            # спавнил её на земле, а refresh_entity тут же пересоздавал тем же netId - клиент
            # оставлял первую копию, отсюда след из ракет.
            _w = _optional_module('world')
            if _w is None or prefab not in world.pieces:
                return None
            ent = _w.Entity(world.next_id, 'piece', prefab, tuple(pos), float(yaw), health=1, max_health=1)
            world.add(ent)
            server.special_ids.add(ent.net_id)
            world.refresh_near(ent.position)
            return ent

        def tick():
            prev = state['cur']
            if state['i'] >= len(steps):
                if prev is not None:
                    server.remove_special(prev.net_id)
                    state['cur'] = None
                return
            ent = spawn_at(steps[state['i']])
            state['i'] += 1
            state['cur'] = ent
            if prev is not None:                # старую копию убираем сразу: остаётся ОДНА ракета
                server.remove_special(prev.net_id)
            if ent is None:
                return
            loop.call_later(step, tick)
        tick()
        # страховка: к моменту взрыва ракеты на карте быть не должно
        def cleanup():
            cur = state['cur']
            state['i'] = len(steps)
            if cur is not None:
                server.remove_special(cur.net_id)
                state['cur'] = None
        loop.call_later(max(0.05, duration - 0.02), cleanup)

    def launch_arrow(self, item, values):
        """Стрела лука/арбалета: летит по баллистике, бьёт игрока или деталь постройки, не взрывается."""
        impact, t = self.simulate_flight(values[1], values[2], ARROW_SPEED, ARROW_GRAVITY,
                                         piece_radius=ARROW_PIECE_RADIUS,
                                         player_radius=ARROW_PLAYER_RADIUS, max_time=ARROW_MAX_TIME,
                                         player_capsule=True)
        hit = self._flight_hit
        LOG.info('ARROW by=%s weapon=%s start=%s impact=%s flight=%.2fs hit=%s', self.name, item.name,
                 tuple(round(c, 1) for c in values[1]), tuple(round(c, 1) for c in impact), t,
                 hit[0] if hit else None)
        if hit is not None:
            asyncio.get_running_loop().call_later(t, self.arrow_land, item.name, impact, hit)

    def arrow_land(self, weapon, impact, hit):
        kind, target = hit
        stats = self.server.gameplay.get('tools', {}).get(weapon, {})
        base = next((d for k, d in GUN_DAMAGE if k in weapon.lower()), 40)
        damage = stats.get('pvp_damage', stats.get('damage', base)) * GUN_DAMAGE_SCALE
        if kind == 'player':
            if target.dead or not target.spawned or self.dead:
                return
            headshot = impact[1] - target.position[1] >= HEAD_MIN_REL_Y
            self.hit_player(target, headshot=headshot, ranged=True, damage=damage)
        elif kind == 'piece':
            world = self.server.world
            if world is not None and target.net_id in world.entities:
                self.hit_structure(target.net_id, self.gun_struct_damage(), gun=True)

    def throw_explosive(self, item, values, fuse):
        slot = 24 + self.selected
        item.amount -= 1
        if item.amount <= 0:
            self.slots.pop(slot, None)
        self.update_slot(slot)
        self.equip_visual()
        impact, t = self.simulate_flight(values[1], values[2], THROW_SPEED, THROW_GRAVITY,
                                         hit_players=True, piece_radius=1.2, player_radius=THROW_PLAYER_RADIUS,
                                         solids_always=True, sample=THROW_VIS_STEP,
                                         shape_scale=THROW_MAP_SHAPE_SCALE)
        path, end, hit = list(self._flight_path), self._flight_end, self._flight_hit
        if end != 'timeout':
            impact = self._flight_surface         # вплотную к поверхности стены/префаба/игрока/земли
            if end == 'piece' and hit is not None and hit[0] == 'piece':
                impact = self.c4_face_point(hit[1], impact)    # на стороне бросавшего, а не внутри/за стеной
            if end in ('solid', 'piece'):         # вдавливаем вдоль полёта, чтобы заряд касался объекта, а не висел в воздухе
                aim = self.aim_direction(values[2])
                impact = tuple(impact[i] + aim[i] * C4_STICK_INSET for i in range(3))
        attach = None
        if hit is not None and hit[0] == 'player':
            victim = hit[1]                       # цепляется к игроку: запоминаем точку относительно его позиции
            attach = (victim, tuple(impact[i] - victim.position[i] for i in range(3)))
        delay = max(t, fuse)
        terrain = getattr(self.server.world, 'terrain', None)
        if terrain is not None and attach is None:
            impact = (impact[0], max(impact[1], terrain.height(impact[0], impact[2]) + 0.05), impact[2])
        LOG.info('THROW item=%s by=%s impact=%s end=%s fuse=%.1fs', item.name, self.name,
                 tuple(round(c, 1) for c in impact), end, delay)
        # Анимация броска: показываем модель заряда, летящую по траектории
        vis = self.server.explosive_pickup_prefab() or self.server.explosive_prefab()
        if vis is not None and len(path) >= 2:
            self.show_projectile(path, impact, yaw=float(values[2][1]), duration=t, prefab=vis, step=THROW_VIS_STEP)
        stick_yaw = float(values[2][1])
        if end in ('solid', 'piece', 'player'):
            stick_yaw = (stick_yaw + C4_STICK_YAW_OFFSET) % 360.0   # спиной к поверхности, а не вкось
        asyncio.get_running_loop().call_later(t, self.land_explosive, self.server.explosive_prefab(),
                                              item.name, impact, delay - t, stick_yaw, attach)

    def c4_face_point(self, piece, impact):
        """Стена/дверь: точка на грани, обращённой к игроку (нормаль стены = (sin yaw, cos yaw))."""
        low = (getattr(piece, 'prefab', '') or '').lower()
        if not any(k in low for k in ('wall', 'door', 'window')) or 'doorway' in low:
            return impact
        yaw = next((b.get('yaw', 0.0) for b in self.server.built if b['id'] == piece.net_id), None)
        if yaw is None:
            return impact
        nx, nz = math.sin(math.radians(yaw)), math.cos(math.radians(yaw))
        px, pz = piece.position[0], piece.position[2]
        side = 1.0 if (self.position[0] - px) * nx + (self.position[2] - pz) * nz >= 0 else -1.0
        along = (impact[0] - px) * nx + (impact[2] - pz) * nz            # отступ от осевой линии стены
        x = impact[0] - nx * along + nx * side * C4_WALL_FACE
        z = impact[2] - nz * along + nz * side * C4_WALL_FACE
        return (x, impact[1], z)

    def land_explosive(self, prefab, name, impact, remaining, yaw=0.0, attach=None):
        """Брошенный заряд остаётся там, где прилип (стена/пол/земля/игрок), с моделью заряда; подобрать нельзя,
        взрывается по таймеру. Прилипший к игроку заряд ездит вместе с ним."""
        pos = tuple(impact)
        if attach is not None:
            victim, off = attach
            if victim.spawned and not victim.dead:
                pos = tuple(victim.position[i] + off[i] for i in range(3))
        entity = self.server.spawn_charge(name, pos, yaw)
        state = {'ent': entity, 'pos': pos, 'done': False}
        LOG.info('C4 landed netId=%s at=%s fuse=%.1fs prefab=%s stuck_to_player=%s',
                 entity.net_id if entity else None, tuple(round(c, 2) for c in pos), remaining,
                 entity.prefab if entity else None, attach is not None)
        loop = asyncio.get_running_loop()
        if attach is not None and entity is not None:
            self.follow_charge(state, name, yaw, attach[0], attach[1], loop)
        loop.call_later(remaining, self.thrown_boom, state)

    def follow_charge(self, state, name, yaw, victim, off, loop):
        """Заряд, прилипший к игроку, перемещается вместе с ним (пересоздаём сущность в новой точке,
        старую убираем - как у видимой ракеты, чтобы не оставалось копий)."""
        def tick():
            if state['done']:
                return
            ent, world = state['ent'], self.server.world
            if ent is None or world is None or ent.net_id not in world.entities:
                return
            if not victim.spawned or victim.dead:      # игрок погиб/вышел: заряд остаётся на месте
                return
            new = tuple(victim.position[i] + off[i] for i in range(3))
            if math.dist(new, state['pos']) > 0.05:
                fresh = self.server.spawn_charge(name, new, yaw)
                if fresh is not None:
                    self.server.remove_special(ent.net_id)
                    state['ent'], state['pos'] = fresh, new
            loop.call_later(CHARGE_FOLLOW_STEP, tick)
        loop.call_later(CHARGE_FOLLOW_STEP, tick)

    def thrown_boom(self, state):
        state['done'] = True
        world = self.server.world
        ent = state.get('ent')
        if ent is not None:
            if world is None or ent.net_id not in world.entities:
                return                       # заряд подобрали/убрали до взрыва
            self.server.remove_special(ent.net_id)   # убираем сущность у всех (иначе продолжает пищать)
        self.explode(state['pos'], radius=C4_RADIUS, damage=C4_DAMAGE,
                     struct_radius=C4_STRUCT_RADIUS, piece_mult=C4_PIECE_MULT)

    def c4_boom(self, entity):
        world = self.server.world
        if world is None:
            return
        pos = tuple(entity.position)
        self.server.remove_special(entity.net_id)
        self.explode(pos, radius=C4_RADIUS, damage=C4_DAMAGE,
                     struct_radius=C4_STRUCT_RADIUS, piece_mult=C4_PIECE_MULT)

    def send_vitals(self):
        hp = self.health * HP_SCALE
        LOG.debug('VITALS send netId=%s health=%.2f sent_hp=%.4f hunger=%.1f thirst=%.1f scale=%s sync_bit=%s',
                 self.net_id, self.health, hp, self.hunger, self.thirst, HP_SCALE, VITALS_SYNC_BIT)
        # Как в рабочем сервере: при уроне уходит ТОЛЬКО RpcSetHealth.
        # RpcSetStats - лишь когда изменились еда/вода (раньше слался при каждом ударе и мог гасить событие).
        hh = (round(self.hunger, 1), round(self.thirst, 1))
        if getattr(self, '_sent_hh', None) != hh:
            self._sent_hh = hh
            self.send(self.rpc('Oxide.PlayerVitals', 'RpcSetStats', hp, self.hunger, self.thirst))
        else:
            self.send(self.rpc('Oxide.PlayerVitals', 'RpcSetHealth', hp))
        if VITALS_SYNC_BIT is not None:     # полоска HP может читаться из SyncVar, а не из RPC
            data = struct.pack('<Q', 0) + varuint(1 << VITALS_SYNC_BIT) + struct.pack('<f', hp)
            payload = varuint(1 << COMPONENTS['PlayerVitals']) + bytes([len(data)]) + data
            self.send(message('Mirror.EntityStateMessage', varuint(self.net_id) + blob(payload)))

    def cupboard_hud_tick(self):
        """Плашки VitalNote читают SyncVar PlayerManager: buildingAllowed(бит 4), buildingBlocked(5),
        buildingProtected(6, float). Свой шкаф в радиусе: allowed + protected=минуты запаса (0 -> 'здание гниёт');
        чужой шкаф: blocked; вне зоны - всё выключено, плашки скрыты."""
        server = self.server
        if not server.world:
            return
        allowed, blocked, protected = False, False, 0.0
        for cid, accounts in server.cupboards.items():
            ent = server.world.entities.get(cid)
            if not ent or not accounts or math.dist(ent.position, self.position) >= CUPBOARD_RADIUS:
                continue
            if self.account in accounts:
                allowed = True
                protected = max(protected, float(server.__dict__.get('cup_state', {}).get(cid, (0.0, 0))[0]))
            else:
                blocked = True
        if blocked and allowed:
            blocked = False
        state = (allowed, blocked, round(protected))
        if state == getattr(self, '_hud_state', None):
            return
        self._hud_state = state
        data = (struct.pack('<Q', 0) + varuint(0x70) + bytes([allowed, blocked]) + struct.pack('<f', float(state[2])))
        payload = varuint(1 << COMPONENTS['PlayerManager']) + bytes([len(data)]) + data
        self.send(message('Mirror.EntityStateMessage', varuint(self.net_id) + blob(payload)))
        LOG.info('HUD netId=%s allowed=%s blocked=%s protected=%s', self.net_id, *state)

    def cupboard_info(self, target):
        """PlayerInteraction.RpcUpdateCupboardInfo(int authorized): шлётся только при взаимодействии со шкафом
        (E) и после очистки списка - как данные для его окна, а не постоянно."""
        accounts = self.server.cupboards.get(target, set())
        self.send(self.rpc('Oxide.PlayerInteraction', 'RpcUpdateCupboardInfo', len(accounts)))

    def regen_tick(self):
        """Раз в секунду: если давно не били - восстанавливаем HP."""
        if self.dead or self.respawning or not self.initialized or self.health >= 100.0:
            return
        if time.monotonic() - self.last_damage < REGEN_DELAY or self.hunger < 15 or self.thirst < 15:
            return
        self.health = min(100.0, self.health + REGEN_PER_SEC)
        self.send_vitals()

    # --- Авторитет сервера: кто и что может делать -------------------------------
    def can_act(self):
        return self.spawned and not self.dead and not self.respawning

    def box_access(self, target):
        """None, если контейнер можно использовать; иначе причина отказа: dead / gone / far."""
        from interaction_guard import access, locked
        if isinstance(target, int) and target >= QUARRY_FUEL_BASE:
            target -= QUARRY_FUEL_BASE
        reason = access(self, target, LOOT_REACH)
        if reason is None and locked(self, target):
            return 'locked'
        return reason

    # --- Аптечки и еда ----------------------------------------------------
    def consume_item(self, container, index):
        if self.dead:
            return
        slot = self.slot_id(container, index)
        item = self.slots.get(slot)
        if item is None:
            return
        if self.donate_denied(item.name, 'использовать'):
            return
        stats = self.server.items.get(item.name, {})
        low = item.name.lower()

        def pick(keys, table):
            value = next((stats[k] for k in keys if isinstance(stats.get(k), (int, float))), None)
            if value is None:
                value = next((v for k, v in table if k in low), None)
            return value
        heal = pick(('heal', 'health', 'heal_amount', 'consume_health'), HEAL_ITEMS)
        food = pick(('hunger', 'food', 'calories'), HUNGER_ITEMS)
        drink = pick(('thirst', 'water', 'hydration'), THIRST_ITEMS)
        if heal is None and food is None and drink is None:
            LOG.info('CONSUME unknown item=%s (не лечит и не еда)', item.name)
            return
        if heal and 'bandage' not in low and not self.is_admin and item.name not in self.blueprints:
            self.update_slot(slot)
            self.admin_say('Сначала изучите этот предмет')
            return
        now = time.monotonic()
        cooldown_key = ('medkit' if 'medkit' in low else
                        'bandage' if 'bandage' in low else None)
        cooldown_seconds = 15.0 if cooldown_key == 'medkit' else 10.0 if cooldown_key == 'bandage' else 0.0
        cooldowns = getattr(self, '_healing_cooldowns', None)
        if cooldowns is None:
            cooldowns = {}
            self._healing_cooldowns = cooldowns
        if cooldown_key and now < cooldowns.get(cooldown_key, 0.0):
            return
        if now - self._last_consume < CONSUME_COOLDOWN:
            return
        self._last_consume = now
        if cooldown_key:
            cooldowns[cooldown_key] = now + cooldown_seconds
        if heal:
            self.health = min(100.0, self.health + float(heal))
        if food:
            self.hunger = min(100.0, self.hunger + float(food))
        if drink:
            self.thirst = min(100.0, self.thirst + float(drink))
        item.amount -= 1
        if item.amount <= 0:
            self.slots.pop(slot, None)
        self.update_slot(slot)
        self.equip_visual()
        self.send_vitals()
        self.server.broadcast(self.rpc('Oxide.PlayerInventory', 'RpcConsumeSound', item.name))
        LOG.info('CONSUME netId=%s item=%s heal=%s food=%s drink=%s hp=%.0f', self.net_id, item.name,
                 heal, food, drink, self.health)

    # --- HP построек: урон / ремонт / апгрейд / осмотр --------------------
    def struct_target(self, target):
        """Деталь постройки по netId (рюкзаки/эффекты - не постройки)."""
        world = self.server.world
        entity = world.entities.get(target) if world else None
        if entity is None or (entity.kind != 'piece' and not any(k in (entity.prefab or '').lower() for k in ('quarry', 'gate'))):
            return None
        if target in self.server.special_ids and target not in self.server.crate_meta:   # ящики - ломаются
            return None
        return entity

    def piece_title(self, net_id):
        name = self.server.piece_info.get(net_id, '').split('/')[-1].replace('.prefab', '') or 'деталь'
        return name

    def hp_text(self, net_id):
        ent = self.server.piece_hp_entry(net_id)
        return (f'{self.piece_title(net_id)}: прочность {max(0, ent[0]):.0f}/{ent[1]:.0f} '
                f'({PIECE_TIERS[ent[2] - 1][0]}, ур.{ent[2]})')

    def say_deploy_hp(self, net_id):
        """Печка/ящики/наковальня/костёр: клиент не рисует их HP, поэтому пишем прочность в чат."""
        prefab = (self.server.piece_info.get(net_id) or '').lower()
        if not prefab:
            ent = self.server.world.entities.get(net_id) if self.server.world else None
            prefab = (ent.prefab or '').lower() if ent else ''
        return                 # сообщения о HP в чат убраны: HP рисует клиент
        if not any(k in prefab for k in NO_HIDDEN_PIECE_KEYS):
            return
        now = time.monotonic()
        if now - getattr(self, '_last_dep_hp', -100.0) < HP_MSG_COOLDOWN:
            return
        self._last_dep_hp = now
        ent = self.server.piece_hp_entry(net_id)
        self.admin_say(f'{self.piece_title(net_id)}: HP {max(0, ent[0]):.0f}/{ent[1]:.0f}')

    def say_piece_hp(self, net_id, force=False):
        """Показывает HP постройки в чате (не чаще HP_MSG_COOLDOWN)."""
        # Клиент рисует HP только если известен компонент BuildingPiece (PIECE_COMP).
        # Пока он не подобран (/piecescan) - показываем прочность в чате.
        return              # прочность в чат не пишем (рисуется клиентом из SyncVar)
        now = time.monotonic()
        if now - getattr(self, '_last_hp_msg', -100.0) < HP_MSG_COOLDOWN:
            return
        self._last_hp_msg = now
        self.admin_say(self.hp_text(net_id))

    def gun_struct_damage(self, item=None):
        item = item or self.selected_item()
        low = item.name.lower() if item else ''
        return STRUCT_BULLET_DAMAGE * (GUN_STRUCT_MULT if any(k in low for k in GUN_STRUCT_KEYS) else 1.0)

    def hit_structure(self, target, damage, gun=False):
        entity = self.struct_target(target)
        if entity is None or damage <= 0:
            return False
        server = self.server
        if gun:
            eye = (self.position[0], self.position[1]+1.6, self.position[2])
            point = (entity.position[0], entity.position[1]+1.05, entity.position[2])
            if self.combat_wall_blocked(eye, point, ignore=entity.net_id):
                self.combat_reject('shot_obstructed_structure', target)
                return False
        server.piece_last_hit[target] = time.monotonic()
        prefab = (entity.prefab or '').lower()
        if 'sleeping_bag' in prefab and not gun:
            damage = 20.0  # каждый подтверждённый удар ближнего боя
        if 'quarry' in prefab and not gun:
            damage = QUARRY_MELEE_DAMAGE      # любой инструмент ломает карьер по 0.5 HP
        if any(k in prefab for k in VEHICLE_KEYS) and not gun:
            damage = VEHICLE_MELEE_DAMAGE     # любой инструмент ломает технику по 0.8 HP
        # Ящики и печи имеют единый баланс: любое подтверждённое попадание снимает 20 HP,
        # независимо от того, пришло оно от оружия, инструмента или взрыва.
        if any(key in prefab for key in ('storage_box', 'furnace')):
            damage = 20.0
        elif target in server.crate_meta:
            damage *= CRATE_GUN_MULT if gun else CRATE_DAMAGE_MULT
        server.damage_piece(entity, damage)
        if target in server.world.entities:
            self.say_deploy_hp(target)
        return True

    def repair_piece(self, target, repair):
        """Молот: ремонт (если по детали давно не били) и показ прочности."""
        from interaction_guard import access
        if access(self, target, LOOT_REACH) is not None or self.lock_denies(target):
            return
        anvil = self.server.boxes.get(target)
        if anvil and anvil.get('panel') == ANVIL_PANEL:      # наковальня: чиним предмет во входном слоте
            self.say_deploy_hp(target)
            item = anvil['slots'].get(0)
            full = self.server.default_durability(item.name) if item else None
            if item and full:
                item.durability = full
                self.send_box_slot(anvil, 0)
            else:
                self.admin_say('Наковальня: положите инструмент во входной слот')
            return
        entity = self.struct_target(target)
        if entity is None:
            self.interact(target)
            return
        ent = self.server.piece_hp_entry(target)
        recently = time.monotonic() - self.server.piece_last_hit.get(target, -100.0) < REGEN_DELAY
        if ent[0] < ent[1] and not recently:
            if not REPAIR_FREE:
                ok, msg = self.pay_cost(REPAIR_COSTS.get(max(1, ent[2])), 'ремонта')
                if not ok:
                    self.admin_say(msg)
                    return
            ent[0] = min(ent[1], ent[0] + ent[1] * REPAIR_PCT / 100.0)
            self.server.sync_piece_hp(target)
        elif ent[0] < ent[1]:
            self.admin_say('Недавно били: ремонт через несколько секунд')
        self.say_piece_hp(target, force=True)
        self.say_deploy_hp(target)

    def pay_upgrade(self, new_tier):
        """Списывает цену апгрейда. Возвращает (ok, сообщение)."""
        if UPGRADE_FREE:
            return True, ''
        return self.pay_cost(UPGRADE_COSTS.get(new_tier), 'улучшения')

    def build_cost(self, prefab):
        low = prefab.lower().split('/')[-1]
        return next((c for k, c in BUILD_COSTS if k in low), None)

    def pay_cost(self, cost, what='постройки', dry=False):
        """Списывает (предмет, количество) из инвентаря. dry=True - только проверить."""
        if not cost:
            return True, ''
        name, count = cost
        canon = self.server.canonical_item(name)
        if canon is None:
            return True, ''                     # такого ресурса нет в игре - не блокируем апгрейд
        slots = [i for i in range(30) if self.slots.get(i) and self.slots[i].name == canon]
        have = sum(self.slots[i].amount for i in slots)
        if have < count:
            return False, f'Не хватает ресурсов для {what}: нужно {count} x {canon} (у вас {have})'
        if dry:
            return True, ''
        left = count
        for i in slots:
            take = min(left, self.slots[i].amount)
            self.slots[i].amount -= take
            left -= take
            if self.slots[i].amount <= 0:
                del self.slots[i]
            self.update_slot(i)
            if not left:
                break
        return True, f'Списано {count} x {canon}'

    @staticmethod
    def is_stairs(prefab):
        return 'stairs' in (prefab or '').lower()

    def purge_upgraded_stairs(self):
        """Лестницы улучшать нельзя (клиент крашится): убираем все уже улучшенные."""
        server, world = self.server, self.server.world
        if not world:
            return 0
        removed = 0
        for entity in list(world.entities.values()):
            if entity.kind != 'piece' or not self.is_stairs(entity.prefab):
                continue
            if entity.net_id in server.special_ids:
                continue
            ent = server.piece_hp_entry(entity.net_id)
            if ent[2] > 1:
                server.retire_entity(entity)
                removed += 1
                LOG.info('PURGE upgraded stairs netId=%s tier=%s', entity.net_id, ent[2])
        return removed

    def upgrade_target(self, target):
        entity = self.struct_target(target)
        if entity is None:
            return False
        if self.is_stairs(entity.prefab):
            now = time.monotonic()
            key = (self.net_id, target)
            if now - self.server.upgrade_last.get(key, -100.0) >= UPGRADE_COOLDOWN:
                self.admin_say('Лестницы улучшать нельзя')
            self.server.upgrade_last[key] = now
            return True
        now = time.monotonic()
        key = (self.net_id, target)
        if now - self.server.upgrade_last.get(key, -100.0) < UPGRADE_COOLDOWN:
            return True                           # кнопку держат: команды идут пачкой
        server = self.server
        if self.build_blocked_at(entity.position):
            self.admin_say('Улучшение запрещено: рядом чужой шкаф')
            return True
        ent = server.piece_hp_entry(target)
        if ent[2] >= len(PIECE_TIERS):          # металл - максимум, дальше улучшений нет
            server.upgrade_last[key] = now
            return True
        ok, msg = self.pay_upgrade(ent[2] + 1)
        if not ok:
            self.admin_say(msg)
            server.upgrade_last[key] = now
            return True
        server.upgrade_last[key] = now
        server.upgrade_piece(entity)       # материал и прочность меняются на самой детали, без чата
        LOG.info('UPGRADE netId=%s piece=%s by=%s', target, self.piece_title(target), self.name)
        return True

    @staticmethod
    def _norm(text):
        return text.lower().replace('.', '').replace('_', '').replace(' ', '')

    def item_for_prefab(self, prefab):
        base = self._norm(prefab.split('/')[-1].replace('.prefab', ''))
        for key in ('deployed', 'placed', 'deploy'):
            base = base.replace(key, '')
        items = self.server.items
        exact = next((n for n in items if self._norm(n) == base), None)
        if exact:
            return exact
        part = [n for n in items if len(n) >= 4 and self._norm(n) in base]
        if part:
            return max(part, key=len)
        # door_wood <-> wooden.door: сравниваем по словам (с учётом приставок)
        raw = prefab.split('/')[-1].replace('.prefab', '').lower()
        for key in ('deployed', 'placed', 'deploy'):
            raw = raw.replace(key, '')
        ptoks = [t for t in re.split(r'[^a-z0-9]+', raw) if t]
        def covers(a, b):       # слово a совпадает с b по началу
            return a.startswith(b) or b.startswith(a)
        best = None
        for n in items:
            itoks = [t for t in re.split(r'[^a-z0-9]+', n.lower()) if t]
            if not itoks or len(itoks) != len(ptoks):
                continue
            if all(any(covers(i, p) for p in ptoks) for i in itoks) and all(any(covers(p, i) for i in itoks) for p in ptoks):
                best = n
                break
        if best is None and 'cupboard' in raw:
            best = next((n for n in items if 'cupboard' in n.lower()), None)
        return best

    def pickup_target(self, target):
        """Молот: поднять установленный предмет (печь, ящик, шкаф, дверь...) обратно в инвентарь."""
        server = self.server
        entity = self.struct_target(target)
        if entity is None:
            return False
        low = entity.prefab.lower()
        if any(k in low for k in ('foundation', 'wall', 'floor', 'ceiling', 'roof', 'stairs', 'window', 'doorway')):
            self.admin_say('Эту деталь нельзя поднять, только снести/улучшить')
            return False
        reach = 16.0 if 'quarry' in low else 6.0      # карьер большой: его центр далеко от того места, где стоит игрок
        from interaction_guard import access
        if access(self, target, reach) is not None:
            return False
        if math.dist(self.position, entity.position) > reach:
            LOG.info('PICKUP refused netId=%s: далеко (%.1f > %.1f)', target, math.dist(self.position, entity.position), reach)
            self.admin_say('Слишком далеко')
            return False
        lk = server.locks.get(target)
        if lk and lk.get('locked'):          # поднять можно только с открытым замком
            if self.lock_denies(target):
                self.deny_locked(target)
            else:
                self.admin_say('Сначала откройте замок')
            return False
        for cid, accounts in server.cupboards.items():
            cup = server.world.entities.get(cid)
            if (cup and accounts and self.account not in accounts and cid != target
                    and math.dist(cup.position, entity.position) < CUPBOARD_RADIUS):
                LOG.info('PICKUP refused netId=%s: рядом чужой шкаф', target)
                self.admin_say('Рядом чужой шкаф: поднимать нельзя')
                return False
        name = self.item_for_prefab(entity.prefab)
        if name is None:
            self.admin_say('Этот предмет нельзя поднять')
            LOG.info('PICKUP no item for prefab=%s', entity.prefab)
            return False
        box = server.boxes.get(target)
        fbox = server.boxes.get(QUARRY_FUEL_BASE + target)
        if (box and box['slots']) or (fbox and fbox['slots']):
            LOG.info('PICKUP refused netId=%s: контейнер не пуст (выход=%s топливо=%s)', target,
                     len(box['slots']) if box else 0, len(fbox['slots']) if fbox else 0)
            self.admin_say('Сначала опустошите контейнер')
            return False
        lock = server.locks.pop(target, None)
        dur = server.default_durability(name)
        keep = Item(name, skin=server.piece_skins.get(target, -1))
        if dur and any(k in name.lower() for k, _ in DEPLOY_DURABILITY):
            keep = Item(name, durability=max(1.5, round(server.piece_hp_entry(target)[0], 1)))
        if self.give_item(keep) > 0:
            if lock is not None:
                server.locks[target] = lock
            self.admin_say('Нет места в инвентаре')
            return False
        if lock is not None and lock.get('item'):
            self.give_item(Item(lock['item']))
        for s_ in list(server.sessions.values()):
            if s_.open_box == target:
                s_.open_box = None
        server.cupboards.pop(target, None)
        server.retire_entity(entity)
        server.built[:] = [b for b in server.built if b['id'] != target]
        self.admin_say(f'Поднято: {name}')
        LOG.info('PICKUP netId=%s item=%s by=%s', target, name, self.name)
        return True

    def build_blocked_at(self, pos):
        """Строительство запрещено: рядом шкаф, где этот игрок не авторизован."""
        world = self.server.world
        for cid, accounts in self.server.cupboards.items():
            cup = world.entities.get(cid) if world else None
            if cup and accounts and self.account not in accounts and math.dist(cup.position, pos) < CUPBOARD_RADIUS:
                return True
        return False

    def remove_target(self, target):
        """Демонтаж молотом: владелец (или админ) в течение DEMOLISH_WINDOW после установки."""
        entity = self.struct_target(target)
        if entity is None:
            return False
        server = self.server
        if self.build_blocked_at(entity.position):          # чужой шкаф рядом: строительство запрещено - демонтаж тоже
            self.admin_say('Демонтаж запрещён: рядом чужой шкаф')
            return False
        owner = server.owners.get(target)
        placed = server.__dict__.get('placed_at', {}).get(target)
        if not self.is_admin:
            if owner != self.account:
                self.admin_say('Демонтаж: это не ваша деталь')
                return False
            if placed is None or time.time() - placed > DEMOLISH_WINDOW:
                self.admin_say('Демонтаж: время вышло (доступно 10 минут после установки)')
                return False
        title = self.piece_title(target)
        server.spill_container(entity)
        pos = tuple(entity.position)
        self.profiled('remove retire_entity', server.retire_entity, entity)
        self.profiled('remove collapse_unsupported', server.collapse_unsupported, pos)
        self.admin_say(f'Демонтаж: {title} убрана')
        LOG.info('REMOVE netId=%s by=%s', target, self.name)
        return True

    # --- Эффект взрыва ----------------------------------------------------
    def show_explosion(self, pos):
        server, world = self.server, self.server.world
        if EXPLOSION_FX_TYPE is not None:
            try:
                server.broadcast(self.rpc('PlayerWeapon', 'RpcHitFx', EXPLOSION_FX_TYPE, tuple(pos),
                                          (0.0, 0.0, 0.0, 1.0), 0))
            except ProtocolError:
                LOG.exception('EXPLOSION RpcHitFx failed')
        if not world:
            return
        prefab = server.explosion_prefab()
        if prefab is None:
            return
        fx = None
        _w = _optional_module('world')
        if _w is not None and prefab in world.pieces:
            # world.place прижимает деталь к рельефу (взрыв по стене 2 этажа рисовался у фундамента),
            # поэтому создаём сущность сразу в точке попадания - как у видимой ракеты
            fx = _w.Entity(world.next_id, 'piece', prefab, tuple(pos), 0.0, health=1, max_health=1)
            world.add(fx)
            for s_ in list(server.sessions.values()):
                world.update_visibility(s_)
        if fx is None:
            fx = world.place(prefab, tuple(pos), 0.0)
        if fx is None:
            return
        server.special_ids.add(fx.net_id)
        asyncio.get_running_loop().call_later(EXPLOSION_FX_LIFETIME, server.remove_special, fx.net_id)
        LOG.info('EXPLOSION FX prefab=%s netId=%s', prefab, fx.net_id)

    # --- Спальные мешки ---------------------------------------------------
    def show_bags(self):
        if not SEND_SHOW_BAGS:
            return
        if any(owner == self.account for owner, _ in self.server.bags.values()):
            def send():
                if self.dead and not self.writer.is_closing():
                    mine = [(nid, pos) for nid, (owner, pos) in self.server.bags.items() if owner == self.account]
                    spec = RPCS['Oxide.PlayerDeathHandler$$RpcShowSleepingBags']
                    payload = (varuint(len(mine) + 1) + b''.join(varuint(nid) for nid, _ in mine)
                               + varuint(len(mine) + 1)
                               + b''.join(struct.pack('<3f', *pos) for _, pos in mine))
                    self.send(message('Mirror.RpcMessage', varuint(self.net_id)
                                      + bytes([self.server.component_index(spec['class'])])
                                      + struct.pack('<H', spec['hash']) + blob(payload)))
                    LOG.info('SHOW BAGS netId=%s bags=%s', self.net_id, [nid for nid, _ in mine])
            asyncio.get_running_loop().call_later(SHOW_BAGS_DELAY, send)

    # --- Броня: видимость надетых деталей --------------------------------
    # Тип детали и материал определяем по имени: раньше сравнение шло по подстроке ('leather' и т.п.), и предмет
    # с нестандартным именем (например mvk/металл с другим названием) рисовался первой подошедшей - часто кожаной - деталью
    ARMOR_KIND_WORDS = (('helmet', ('helmet', 'hat', 'head', 'cap', 'hood', 'mask')),
                        ('chest', ('chestplate', 'chest', 'vest', 'jacket', 'shirt', 'armor', 'armour', 'suit', 'body')),
                        ('legs', ('leggings', 'legs', 'pants', 'trousers', 'greaves')),
                        ('boots', ('boots', 'boot', 'sandals', 'shoes', 'feet')))
    ARMOR_MATERIAL_ALIASES = {'metal': ('metal', 'mvk', 'iron', 'steel', 'hq', 'armored', 'armoured'),
                              'leather': ('leather',), 'wood': ('wood', 'wooden'), 'bone': ('bone',),
                              'road': ('road', 'roadsign'), 'hazmat': ('hazmat',), 'cloth': ('cloth',)}

    @classmethod
    def armor_kind(cls, name):
        low = (name or '').lower()
        tokens = re.split(r'[^a-z0-9]+', low)
        for kind, words in cls.ARMOR_KIND_WORDS:
            if any(w in tokens for w in words) or any(low.endswith(w) for w in words):
                return kind
        return None

    @classmethod
    def armor_material(cls, name):
        tokens = re.split(r'[^a-z0-9]+', (name or '').lower())
        for mat, words in cls.ARMOR_MATERIAL_ALIASES.items():
            if any(w in tokens for w in words):
                return mat
        return None

    def worn_piece_map(self):
        """Only use exact prefab names from world_manifest; never substitute another armor material.

        A guessed fallback previously displayed leather equipment for unknown item names.
        Each slot is mapped independently, so all four pieces can be visible together.
        """
        available = set(self.server.equipment_pieces)
        slot_names = {30: 'helmet', 31: 'chest', 32: 'legs', 33: 'boots'}
        result = {}
        for slot, expected_kind in slot_names.items():
            item = self.slots.get(slot)
            if item is None:
                continue
            name = str(item.name).strip().lower()
            if name == 'hazmat':
                if 'hazmat' in available:
                    result[slot] = 'hazmat'
                continue
            if name not in available:
                LOG.debug('ARMOR: no visual prefab for item %r in slot %d', name, slot)
                continue
            # On some saved players armor comes back in a permuted armor slot
            # order. This is a visual projection only: do NOT move inventory.
            # EquipmentPiece mapping in the client is by item name.
            kind = self.armor_kind(name)
            if kind not in ('helmet', 'chest', 'legs', 'boots'):
                continue
            if name not in result.values():
                result[slot] = name
        return result

    def piece_visible(self, piece):
        if piece == 'body':
            return True
        if piece == 'default.skirt':
            # Дефолтные штаны не рисуем, когда надета броня на ноги (слот 32): иначе они торчат/проваливаются в модель
            return not any(self.armor_kind(p) == 'legs' for p in self.worn_piece_map().values())
        return piece in self.worn_piece_map().values()

    def worn_skin(self, piece):
        """Скин надетого предмета, которому принадлежит деталь модели (0 - без скина)."""
        for slot, p in self.worn_piece_map().items():
            if p == piece:
                it = self.slots.get(slot)
                return it.skin if it is not None else -1
        return 0

    def piece_skin(self, name):
        """Скин детали брони: видимая показывается со скином надетого предмета (или 0 без скина), скрытая - -1
        (с -1 клиент не рисовал деталь после повторного надевания)."""
        if not self.piece_visible(name):
            return -1
        return self.worn_skin(name) if name not in ('body', 'default.skirt') else -1

    def piece_states(self):
        """[(visible, skin)] по всем деталям модели из одного снимка надетого (слоты 30-33)."""
        pieces = self.server.equipment_pieces
        worn = self.worn_piece_map()
        legs_on = any(self.armor_kind(p) == 'legs' for p in worn.values())
        skins = {}
        for slot, p in worn.items():
            it = self.slots.get(slot)
            skins[p] = it.skin if it is not None else -1
        states = []
        for name in pieces:
            if name == 'body':
                states.append((True, -1))
            elif name == 'default.skirt':
                states.append((not legs_on, -1))
            elif name in skins:
                states.append((True, skins[name]))
            else:
                states.append((False, -1))
        return states

    def look_flags(self):
        return [vis for vis, _skin in self.piece_states()]

    def send_equipment_delta(self):
        """Native Mirror SyncList<EquipPiece> deltas per observer (no player respawn)."""
        if not self.spawned or self.respawning or self.dead or self.invisible:
            return
        states = tuple(self.piece_states())
        self._look_state = [v for v, _ in states]
        cache = self.__dict__.setdefault('_armor_observer_states', {})
        for observer in dict.fromkeys(self.server.sessions.values()):
            # The owning client also needs the SyncList<EquipPiece> delta.
            # Player NetworkIdentity is spawned for all peers regardless of AOI,
            # so distance filtering can leave remote armor permanently stale.
            if (not observer.spawned or observer.respawning or observer.writer.is_closing()
                    or (self._no_look and observer is not self)):
                continue
            key = id(observer)
            previous = cache.get(key)
            indices = [i for i, state in enumerate(states)
                       if previous is None or i >= len(previous) or state != previous[i]]
            if not indices:
                continue
            raw = self._equipment_delta_message(indices, states)
            try:
                observer.send(raw)
                cache[key] = states
                LOG.debug('ARMOR DELTA target=%s observer=%s indices=%s bytes=%s',
                                self.net_id, observer.net_id, indices, len(raw))
            except (ConnectionError, OSError):
                LOG.exception('ARMOR DELTA send failed target=%s observer=%s',
                                    self.net_id, observer.net_id)
        # Detach old session entries; no retaining references to disconnected clients.
        if len(cache) > 128:
            active = {id(x) for x in self.server.sessions.values()}
            for key in tuple(cache):
                if key not in active:
                    del cache[key]
        self._armor_sent_states = states

    def _equipment_delta_message(self, indices, states):
        """Mirror EntityStateMessage; SyncObject bit 0, SyncList OP_SET (1)."""
        # Client NetworkBehaviour.OnSerialize delta starts with 8-byte SyncObject
        # mask, then the SyncList changes. PlayerEquipment has no SyncVars.
        # Mirror SyncList OP_SET = 1, confirmed by dump.cs enum.
        # The old 8 zero bytes shifted the mask and corrupted equipment changes.
        data = (struct.pack('<Q', 1) + struct.pack('<I', len(indices))
                + b''.join(bytes([1]) + struct.pack('<I', i)
                           + bytes([int(states[i][0])]) + varint(int(states[i][1]))
                           for i in indices))
        if len(data) > 255:
            raise ProtocolError('armor delta exceeds component payload length')
        payload = varuint(1 << COMPONENTS['PlayerEquipment']) + bytes([len(data)]) + data
        return message('Mirror.EntityStateMessage', varuint(self.net_id) + blob(payload))

    # Совместимость: старый sess_1.py вызывает эти методы при появлении игрока
    def armor_piece_map(self):
        return self.worn_piece_map()

    def equipment_piece_state(self, piece, _cache=None):
        return bool(self.piece_visible(piece)), self.piece_skin(piece)

    ARMOR_NEAR = 600.0     # м: раньше было 120 - дальше броню не слали, и игрок, вошедший в прорисовку позже, был без брони
    ARMOR_FAR = 700.0

    def equipment_state_message(self):
        # Full delta is useful only for a newly spawned client object. Repeatedly
        # replaying it to existing clients can corrupt SyncList state.
        states = self.piece_states()
        return self._equipment_delta_message(range(len(states)), states)

    def armor_range_tick(self):
        """Catch up observers entering armor range without replaying stale deltas."""
        if not ARMOR_DELTA:
            return
        # SpawnMessage already includes full equipment state for late viewers;
        # changes are broadcast immediately. No quadratic 1-Hz full rescan.
        return

    def _sync_armor_both_ways(self):
        if not self.spawned or self.respawning or self.dead:
            return
        # Peers already have full states from their SpawnMessage. Only this
        # player's state needs to be delivered after equipment/character init.
        self.send_equipment_delta()

    def _resend_armor_all(self):
        self.send_equipment_delta()

    def _send_armor_to(self, observer):
        self.send_equipment_delta()

    def refresh_look(self):
        if not self.spawned or self.respawning or self.dead or self._no_look or self.invisible:
            return
        # The official client OnEquipmentChanged(index, EquipPiece) processes
        # SyncList entries. Never ObjectDestroy/Spawn an existing player.
        self.send_equipment_delta()

    def refresh_look_respawn(self):
        """Legacy entrypoint. Visual armor now uses only SyncList deltas."""
        self.send_equipment_delta()

    # --- Контейнеры: ящики, печи ---------------------------------------
    def open_container(self, target, kind):
        denied = self.box_access(target)
        if denied:
            self.open_box = None
            LOG.info('CONTAINER denied netId=%s target=%s reason=%s', self.net_id, target, denied)
            if denied == 'far':
                self.admin_say('Слишком далеко от контейнера')
            return True          # команда обработана, подбирать объект не нужно
        if not LOOT_UI:
            return self.quick_loot(target)
        if target in self.server.backpacks and self.server.boxes.get(target, {}).get('panel') == 'playerloot':
            box = self.server.boxes[target]
            self.open_box = target
            self.last_container = target
            self.send(self.server.loot_set_message(self, 'playerloot', box, 0, 34, target))
            LOG.info('CORPSE open netId=%s target=%s owner=%r', self.net_id, target,
                     self.server.backpacks[target].get('owner_name'))
            return True
        if self.server.world and any(c.lower() in ('lootobject', 'cupboard', 'smeltingstation', 'recycler', 'guntrap', 'autoturret')
                                     for c in self.server.piece_comp_names(target)):
            server = self.server
            lp, cap = server.loot_info(target)
            box = server.boxes.setdefault(target, {'panel': lp, 'slots': {}, 'size': cap})
            box['panel'], box['size'] = lp, cap
            if 'guntrap' in str(server.piece_info.get(target, '')).lower():
                box['only'] = 'shell'          # в ловушку кладутся только патроны-дробь
            offset = server.containers.get(lp, (0, cap))[0]
            self.open_box = target
            self.last_container = target
            self.send(server.loot_set_message(self, lp, box, offset, cap, target))
            LOG.info('CONTAINER open netId=%s panel=%s cap=%s target=%s', self.net_id, lp, cap, target)
            return True
        sizes = self.server.containers
        wanted = ('furnace',) if kind in ('furnace', 'campfire') else ('box', 'storage', 'chest', 'loot')
        extra = [k for k in sizes if k.lower() not in ('inventory', 'hotbar') and 'equipment' not in k.lower()]
        wanted_found = any(any(w in k.lower() for w in wanted) for k in extra) or LOOT_PANEL_NAME in extra
        if not wanted_found:
            extra = []   # нет настоящей панели ящика: не открываем (панели экипировки роняют клиент)
        panel = (LOOT_PANEL_NAME if LOOT_PANEL_NAME in extra and kind not in ('furnace', 'campfire') else None) \
            or next((k for k in extra if any(w in k.lower() for w in wanted)), None) or (extra[0] if extra else None)
        if panel is None:
            self.admin_say('Контейнер недоступен: в world_manifest.json нет панели. Есть: ' + ', '.join(sizes))
            LOG.info('CONTAINER no panel kind=%s containers=%s', kind, list(sizes))
            return True
        if panel not in sizes:
            LOG.warning('CONTAINER panel %r (target=%s) отсутствует в containers', panel, target)
            return True
        offset, size = sizes[panel]
        box = self.server.boxes.setdefault(target, {'panel': panel, 'slots': {},
                                                    'size': LOOT_SLOTS if panel == LOOT_PANEL_NAME else size})
        size = box.get('size') or size
        self.open_box = target
        self.last_container = target
        self.send(self.server.loot_set_message(self, panel, box, offset, size, target))
        LOG.info('CONTAINER open netId=%s panel=%s target=%s', self.net_id, panel, target)
        return True

    def quick_loot(self, target):
        """Без панели лута (она роняет клиент): всё содержимое переходит в инвентарь игрока."""
        server = self.server
        box = server.boxes.get(target)
        if box is None:
            box = server.boxes.setdefault(target, {'panel': LOOT_PANEL_NAME, 'slots': {}, 'size': LOOT_SLOTS})
        taken, left = 0, {}
        for uid, item in sorted(box['slots'].items()):
            amount = item.amount
            rest = self.give_item(item)
            taken += amount - rest
            if rest:
                item.amount = rest
                left[uid] = item
        box['slots'] = left
        self.open_box = None
        self.last_container = target
        if taken:
            self.admin_say(f'Подобрано предметов: {taken}' + (f' (не влезло: {len(left)} стак.)' if left else ''))
        else:
            self.admin_say('Пусто. Положить: /put [слот] [кол-во], посмотреть: /box' if not left else 'Инвентарь полон')
        LOG.info('QUICK LOOT netId=%s target=%s taken=%s left=%s', self.net_id, target, taken, len(left))
        server.check_backpack(target)
        return True

    # --- Ящик без панели UI: /box, /put, /take ------------------------------
    def current_box(self):
        """(netId, box) последнего открытого (E) ящика/рюкзака/трупа, если он рядом."""
        target = self.last_container
        box = self.server.boxes.get(target) if target is not None else None
        if box is None:
            self.admin_say('Сначала нажмите E на ящик')
            return None, None
        denied = self.box_access(target)
        if denied:
            self.admin_say('Слишком далеко от контейнера' if denied == 'far' else 'Контейнер недоступен')
            return None, None
        return target, box

    def box_command(self, action, args):
        target, box = self.current_box()
        if box is None:
            return
        size = box.get('size') or LOOT_SLOTS
        slots = box['slots']
        if action == 'box':
            rows = [f'{n}. {it.name} x{it.amount}' for n, (_, it) in enumerate(sorted(slots.items()), 1)]
            self.admin_say(f'Ящик {len(slots)}/{size}: ' + (', '.join(rows) or 'пусто'))
        elif action == 'take':
            ordered = sorted(slots.items())
            if args and args[0].isdigit():
                n = int(args[0])
                if not 1 <= n <= len(ordered):
                    return self.admin_say('Нет такой строки, смотрите /box')
                chosen = [ordered[n - 1]]
            else:
                chosen = ordered
            taken = 0
            for uid, item in chosen:
                amount = item.amount
                rest = self.give_item(item)
                taken += amount - rest
                if rest:
                    item.amount = rest
                else:
                    del slots[uid]
            self.admin_say(f'Взято: {taken}' + (f', осталось в ящике: {len(slots)} стак.' if slots else ''))
            self.server.check_backpack(target)
        elif action == 'put':
            slot = int(args[0]) - 1 if args and args[0].isdigit() else 24 + self.selected
            item = self.slots.get(slot)
            if item is None or not 0 <= slot < 30:
                return self.admin_say('В слоте пусто. Использование: /put [слот 1-30] [кол-во] (по умолчанию - предмет в руке)')
            amount = int(args[1]) if len(args) > 1 and args[1].isdigit() else item.amount
            amount = max(1, min(amount, item.amount))
            limit = self.server.items.get(item.name, {}).get('stack', 1)
            left = amount
            for held in slots.values():          # сначала доливаем в существующие стаки
                if left and held.name == item.name and held.skin == item.skin and held.amount < limit:
                    add = min(left, limit - held.amount)
                    held.amount += add
                    left -= add
            while left:
                free = next((i for i in range(size) if i not in slots), None)
                if free is None:
                    break
                add = min(left, limit)
                slots[free] = replace(item, amount=add)
                left -= add
            moved = amount - left
            if not moved:
                return self.admin_say('Ящик полон')
            item.amount -= moved
            if item.amount <= 0:
                del self.slots[slot]
            self.update_slot(slot)
            self.equip_visual()
            self.admin_say(f'Положено: {item.name} x{moved}')
        LOG.info('BOX %s netId=%s target=%s items=%s', action, self.net_id, target, len(slots))

    def send_box_slot(self, box, uid):
        item = box['slots'].get(uid)
        self.send(self.rpc('Oxide.PlayerLoot', 'TargetUpdateItemHolder',
                           item.name if item else 'null', item.amount if item else 0,
                           item.durability if item else -1.0, item.ammo if item else -1,
                           item.skin if item else -1, uid))

    @staticmethod
    def _cn(name):
        """Имя панели без регистра/пробелов/подчёркиваний: 'Player Loot' == 'playerloot'."""
        return (name or '').lower().replace(' ', '').replace('_', '')

    def drop_from_box(self, container, index):
        """Выброс предмета из открытого ящика/рюкзака на землю. True - команда обработана."""
        box = self.server.boxes.get(self.open_box)
        if not box:
            return False
        panel = self._cn(box['panel'])
        subs = {self._cn(s) for s in BOX_SUBPANELS.get(box['panel'].lower(), ())}
        if self._cn(container) != panel and self._cn(container) not in subs:
            return False
        if self.box_access(self.open_box):
            self.open_box = None
            return True
        offset = self.server.containers.get(box['panel'], (0, 0))[0]
        uid = index if index in box['slots'] else offset + index
        item = box['slots'].pop(uid, None)
        self.send_box_slot(box, uid)
        if item and self.server.world:
            angle = math.radians(self.move['yRotation'] if self.move else 0)
            x, y, z = self.position
            self.server.world.drop(item, (x + math.sin(angle) * 1.3, y + .2, z + math.cos(angle) * 1.3))
        LOG.info('BOX DROP netId=%s slot=%s item=%s', self.net_id, uid, item.name if item else None)
        return True

    def drag_box(self, source, index, dest, dest_index):
        box = self.server.boxes.get(self.open_box)
        if not box:
            self.open_box = None
            return False
        panel = self._cn(box['panel'])
        subs = {self._cn(s) for s in BOX_SUBPANELS.get(box['panel'].lower(), ())}
        src_box = self._cn(source) == panel or self._cn(source) in subs
        dst_box = self._cn(dest) == panel or self._cn(dest) in subs
        if not src_box and not dst_box:
            return False
        denied = self.box_access(self.open_box)
        if denied:                       # мёртв / ящик исчез / отошёл: закрываем и глотаем команду
            LOG.info('CONTAINER drag denied netId=%s target=%s reason=%s', self.net_id, self.open_box, denied)
            self.open_box = None
            return True
        known = {self._cn(k) for k in self.server.containers}

        def resolve(name, idx, is_box):
            # панель шкафа ('Cupboard') и части печи в containers отсутствуют: слот = индекс в панели
            if is_box and (self._cn(name) in subs or self._cn(name) not in known):
                if not 0 <= idx < max(box.get('size') or 0, 1):
                    raise ProtocolError('slot index out of range')
                return idx
            return self.slot_id(name, idx)
        a = resolve(source, index, src_box)
        b = resolve(dest, dest_index, dst_box)
        src = box['slots'] if src_box else self.slots
        dst = box['slots'] if dst_box else self.slots
        first, second = src.get(a), dst.get(b)
        if first is None or (src is dst and a == b):
            return True
        if box.get('only') and dst is box['slots'] and src is not dst and box['only'] not in first.name.lower():
            self.admin_say('Сюда можно класть только топливо')
            return True
        if panel == 'cupboard' and dst is box['slots'] and src is not dst and first.name not in UPKEEP_ITEMS:   # panel уже нормализован
            self.admin_say('В шкаф можно класть только: ' + ', '.join(UPKEEP_ITEMS))
            return True
        if second and first.name == second.name and first.skin == second.skin:
            limit = self.server.items.get(first.name, {}).get('stack', 1)
            count = min(first.amount, max(0, limit - second.amount))
            if count:
                second.amount += count
                first.amount -= count
                if first.amount == 0:
                    del src[a]
        else:
            src.pop(a, None)
            dst.pop(b, None)
            dst[b] = first
            if second:
                src[a] = second
        for store, uid in ((src, a), (dst, b)):
            if store is box['slots']:
                self.send_box_slot(box, uid)
            else:
                self.update_slot(uid)
        self.equip_visual()
        if panel == 'cupboard':
            self.server.cupboard_update(self.open_box, False)
        return True

    def drop_loot(self):
        """Рюкзак (backpack) с лутом на месте гибели; без префаба/панели - россыпью."""
        original_slots = dict(self.slots)
        items = [item for _, item in sorted(original_slots.items())]
        old_slots = sorted(self.slots)
        self.slots = {}
        self._no_look = True        # иначе при снятии брони игрок пересоздаётся у всех -> двойник трупа
        try:
            for slot in old_slots:
                self.update_slot(slot)
        finally:
            self._no_look = False
        self.equipped_key = None
        from mode_profile import current as game_mode
        if game_mode()['pvp']:
            LOG.info('PVP DEATH no backpack netId=%s discarded=%s', self.net_id, len(items))
            return
        world = self.server.world
        if not items or not world:
            return
        bag = getattr(world, 'drop_bag', None)
        if bag:
            bag(items, self.position)
            return
        leftover = self.server.spawn_backpack(original_slots, self.position,
                                              owner_name=self.name, preserve_slots=True)
        if not leftover:
            LOG.info('DEATH BACKPACK netId=%s items=%s position=%s', self.net_id, len(items), self.position)
            return
        x, y, z = self.position
        for i, item in enumerate(leftover):
            angle = i * 2.4
            world.drop(item, (x + math.sin(angle) * .6, y + .3, z + math.cos(angle) * .6))
        LOG.info('DEATH BAG (scatter) netId=%s items=%s position=%s', self.net_id, len(leftover), self.position)

    def sanitize_slots(self):
        """Чиним сохранённые предметы с опечатками/регистром (иначе клиент падает при входе)."""
        for slot, item in list(self.slots.items()):
            canon = self.server.canonical_item(item.name)
            if canon is None:
                LOG.warning('UNKNOWN ITEM removed slot=%s name=%r', slot, item.name)
                del self.slots[slot]
            elif canon != item.name:
                LOG.info('ITEM renamed %r -> %r', item.name, canon)
                item.name = canon
            if item.durability == 0:          # инструмент, обнулённый старой ошибкой, - чиним
                start = self.server.default_durability(item.name)
                if start:
                    LOG.info('TOOL repaired %s durability 0 -> %s', item.name, start)
                    item.durability = start

    def wipe_player(self, live=False):
        old = sorted(self.slots)
        self.slots = {}
        self.blueprints = set()
        self.hunger = self.thirst = 100.0
        self.health = 100.0
        self.open_box = None
        _crafting = _optional_module('crafting')
        self.crafting = (_crafting.Crafting if _crafting else _StubCrafting)(self)
        if live:
            self._no_look = True
            try:
                for slot in old:
                    self.update_slot(slot)
            finally:
                self._no_look = False
            self.send(self.rpc('PlayerBlueprints', 'RpcUpdateTechTree', []))
            self.dead = False
            self.respawn(force=True)      # слоты пусты -> стартовый набор + точка спавна
        else:
            self.position = self.server.pick_spawn(self)

    def give_starter_kit(self):
        from mode_profile import current as game_mode, pvp_starter, grant_fun_progress
        if game_mode()['pvp']:
            pvp_starter(self, Item)
        else:
            self.slots = {24 + i: Item(name, durability=dur) for i, (name, dur) in enumerate(STARTER_KIT)}
            self.selected = 0
        grant_fun_progress(self)

    def wear_tool(self, amount=1.0):
        """Снимает прочность с инструмента в руке (ломается на 0)."""
        slot = 24 + self.selected
        item = self.slots.get(slot) if self.selected >= 0 else None
        if item is None or item.durability <= 0:
            return
        item.durability = max(0.0, item.durability - amount)
        if item.durability <= 0:
            self.slots.pop(slot, None)
            self.update_slot(slot)
            self.equip_visual()
            self.admin_say(f'{item.name} сломан')
        else:
            self.update_properties(slot)

    def hit_with_rates(self, target):
        """World.hit applies the current gather rate once, without replacing world.drop."""
        return self.server.world.hit(self, target)

    # --- Античит ------------------------------------------------------------------------------
    def ac_exempt(self):
        return (not AC_ENABLED or (os.environ.get('REVOKED_AC_ALLOW_ADMIN_EXEMPT') == '1' and self.is_admin and not getattr(self, 'ac_self', False)) or self.dead or self.respawning or not self.spawned
                or getattr(self, '_ac_kicked', False))

    def ac_flag(self, kind, detail=''):
        if not AC_ENABLED:
            return False
        if os.environ.get('REVOKED_AC_MODE') in ('movement', 'lite'):
            return False  # Combat/flight strike escalation disabled for movement-only modes.
        """Фиксирует нарушение; при AC_STRIKES[kind] нарушениях за AC_STRIKE_WINDOW - кик."""
        now = time.monotonic()
        strikes = self.__dict__.setdefault('_ac_strikes', {}).setdefault(kind, [])
        # A stream of packets may be flushed during one event-loop turn.
        # Keep evidence bounded and log at most once per second per kind/client.
        last_strike = self.__dict__.setdefault('_ac_last_strike_at', {})
        min_gap = 1.5 if kind == 'wallhack' else 0.35
        if now - last_strike.get(kind, -1e10) >= min_gap:
            strikes[:] = [t for t in strikes if now - t < AC_STRIKE_WINDOW][-15:] + [now]
            last_strike[kind] = now
        last_warning = self.__dict__.setdefault('_ac_last_warning_at', {})
        if now - last_warning.get(kind, -1e10) >= 2.0:
            last_warning[kind] = now
            LOG.warning('ANTICHEAT %s netId=%s name=%s %s (%s/%s)',
                        kind, self.net_id, self.name, detail,
                        len(strikes), AC_STRIKES.get(kind, 3))
        if kind == 'speedhack':
            return False  # Speed is judged by separate sustained one-second windows below.
        if kind in ('wallhack', 'teleport', 'flyhack', 'jumphack', 'undermap'):
            # Always discard impossible client movement. Only repeated confirmed
            # events within the strike window are sufficient for a kick, never a ban.
            self._ac_wall_reject = True
            self._ac_rollback_position = tuple(getattr(self, '_ac_safe_position', self.position))
            # Keep rollback, but count repeated independently sampled violations.
            # A single network stall or client physics correction is not a kick.
            if (kind == 'wallhack' and len(strikes) >= max(5, AC_STRIKES.get(kind, 3))
                    and strikes[-1] - strikes[0] >= 7.0
                    and now >= getattr(self.server, 'stall_until', 0.0)):
                self.ac_kick(kind)
            if (kind in ('flyhack','jumphack','teleport','undermap')
                    and len(strikes) >= max(4, AC_STRIKES.get(kind, 4))
                    and strikes[-1] - strikes[0] >= 1.5
                    and now >= getattr(self.server, 'stall_until', 0.0)):
                self.ac_kick(kind)
            return True
        if kind in ('aimbot', 'aimbot_snap', 'aimbot_head', 'killaura', 'magic_bullet') \
                and not getattr(config, 'AC_LATENCY_ONLY_KICKS', False):
            # Keep raycast + range rejection and logging. Delayed/look packets
            # or consecutive valid headshots are not sufficient to kick someone.
            return False
        if len(strikes) >= AC_STRIKES.get(kind, 3):
            self.ac_kick(kind)
            return True
        return False

    def ac_kick(self, kind):
        if not AC_ENABLED:
            return
        if os.environ.get('REVOKED_AC_MODE') in ('movement', 'lite') and kind not in ('speedhack','wallhack','flyhack','jumphack','undermap'):
            return
        if kind in ('wallhack', 'speedhack', 'teleport', 'flyhack', 'jumphack', 'undermap'):
            self._ac_wall_reject = True
            self._ac_rollback_position = tuple(getattr(self, '_ac_safe_position', self.position))
        if getattr(self, '_ac_kicked', False):
            return
        self._ac_kicked = True
        label = AC_LABELS.get(kind, kind)
        LOG.warning('ANTICHEAT KICK netId=%s name=%s kind=%s', self.net_id, self.name, kind)
        reason = f'использование {label}'
        try:
            import json
            from pathlib import Path
            p = Path(_HERE_DIR) / 'anticheat_spawn_reset.json'
            data = json.loads(p.read_text()) if p.exists() else {}
            if self.account:
                data[str(self.account)] = time.time()
                p.write_text(json.dumps(data))
        except Exception:
            LOG.exception('AC spawn reset marker write failed')
        # Heuristic-only detection is not proof sufficient for a permanent PlayFab ban.
        self.server.punish(self, 'kick', reason, by='ANTICHEAT', by_account='ANTICHEAT')

    def ac_lite_move(self, move, now, server_stalled=False):
        """Movement-only AC for both HVH modes (wall clipping + speed, no aim checks).

        TCP is bursty: evaluate distance across an entire 1.3s real-time window
        instead of declaring a cheater based on a single small inter-packet dt.
        The authorized server teleport, respawn grace and vehicles are excluded.
        Every detected crossing or excessive jump is rolled back immediately.
        """
        if self.ac_exempt() or self.in_vehicle:
            self._lite_last = None
            self._lite_dist = self._lite_elapsed = 0.0
            return
        pos = tuple(move['position'])
        old = tuple(self.position)  # last accepted server position, not client claim
        prev = getattr(self, '_lite_last', None)
        self._lite_last = now
        if prev is None:
            self._ac_safe_position = old
            return
        dt = max(0.0, now - prev)
        self._ac_safe_position = old
        authorized = now < getattr(self, '_ac_authorized_teleport_until', 0.0)
        grace = now < getattr(self, '_ac_grace', 0.0)
        stalled = server_stalled or now < getattr(self.server, 'stall_until', 0.0)
        if authorized or grace or stalled or dt > 0.7:
            self._lite_dist = self._lite_elapsed = 0.0
            self.__dict__.pop('_ac_wall_sides', None)
            # After a genuine TCP stall a short temporary grace is safer than
            # inferring extreme speed from buffered packets.
            self._lite_grace_until = now + (0.75 if stalled or dt > 0.7 else 0.20)
            return
        if now < getattr(self, '_lite_grace_until', 0.0):
            return
        if self.ac_wall_cross(old, pos, now):
            self._ac_wall_reject = True
            self._ac_rollback_position = old
            self._lite_dist = self._lite_elapsed = 0.0
            if self.__dict__.pop('_ac_wall_strike_pending', False):
                from collision_v3 import record_wall_strike
                record_wall_strike(self,now)
            return
        # A client-supplied state=5 is not proof of a ladder, and may not
        # disable movement or flight validation.
        delta = math.hypot(pos[0] - old[0], pos[2] - old[2])
        limit = AC_MOVEMENT_MAX_SPEED  # exactly 25 game units / second
        # Permit a few metres of packet jitter, NOT a 25-metre teleport. This
        # guard also covers a cheat emitting many packets faster than 60 ms.
        step_budget = limit * min(max(dt, 0.08), 0.50) + 2.50
        if delta > step_budget:
            self._ac_wall_reject = True
            self._ac_rollback_position = old
            self._lite_dist = self._lite_elapsed = 0.0
            jumps = self.__dict__.setdefault('_lite_jumps', [])
            jumps[:] = [t for t in jumps if now - t < 40.0]
            if not jumps or now - jumps[-1] >= 1.0:
                jumps.append(now)
                LOG.warning('ANTICHEAT MOVEMENT jump netId=%s distance=%.2f dt=%.3f limit=%.1f evidence=%s/3',
                            self.net_id, delta, dt, limit, len(jumps))
                if len(jumps) >= 3:
                    self.ac_kick('speedhack')
            return
        # Include short intervals in the aggregate: ignoring <60ms packets made
        # 25+ speed bypassable simply by sending more movement updates.
        self._lite_dist = getattr(self, '_lite_dist', 0.0) + delta
        self._lite_elapsed = getattr(self, '_lite_elapsed', 0.0) + dt
        if self._lite_elapsed >= 1.30:
            elapsed = self._lite_elapsed
            traveled = self._lite_dist
            self._lite_dist = self._lite_elapsed = 0.0
            speed = traveled / elapsed
            strikes = self.__dict__.setdefault('_lite_speed_strikes', [])
            strikes[:] = [t for t in strikes if now - t < 40.0]
            # Absolute cap 25 plus 1.0m window error allowance (jitter), rather
            # than replacing the requested limit with an arbitrary multiplier.
            if traveled > limit * elapsed + 1.0:
                self._ac_wall_reject = True
                self._ac_rollback_position = old
                if not strikes or now - strikes[-1] >= 1.0:
                    strikes.append(now)
                    LOG.warning('ANTICHEAT MOVEMENT speedhack netId=%s speed=%.2f max=%.1f evidence=%s/3',
                                self.net_id, speed, limit, len(strikes))
                if len(strikes) >= 3:
                    self.ac_kick('speedhack')
            elif speed < limit * 0.80:
                strikes.clear()
        self.ac_motion_guard(old, pos, now, dt, move.get('state', 0),
                             stalled or authorized or grace or now < getattr(self, '_lite_grace_until', 0.0))


    def ac_move(self, move, now, server_stalled=False):
        if os.environ.get('REVOKED_AC_MODE') in ('movement', 'lite'):
            return self.ac_lite_move(move, now, server_stalled)
        """Спидхак и джамп хак по пакетам движения."""
        testing = getattr(self, 'ac_self', False)      # /devach: на деве проверяются и /speed, /fly, /noclip - чтобы можно было проверить античит
        if self.ac_exempt() or self.in_vehicle or (not testing and (self.fly_mode or self.noclip_mode or getattr(self, '_motion', None))):
            self._ac_prev = None
            return
        pos = tuple(move['position'])
        state = move.get('state', 0)
        from movement_guard import near_ladder
        if state == 5 and near_ladder(self, pos):
            self._ac_ladder_grace_until = now + 1.0
            self._ac_air = None
            self._ac_climb = 0.0
            self._ac_rise = 0.0
            self._ac_win = [0.0, 0.0]
        ladder_grace = now < getattr(self, '_ac_ladder_grace_until', 0.0)
        prev = getattr(self, '_ac_prev', None)
        # Use the last server-accepted position, never a rejected client coordinate.
        old = tuple(self.position)
        if prev is None:
            self._ac_prev = (old, now)
            self._ac_safe_position = old
            return
        dt = max(0.0005, now - prev[1])
        dx, dy, dz = (pos[i] - old[i] for i in range(3))
        horiz = math.hypot(dx, dz)
        authorized = now < getattr(self, '_ac_authorized_teleport_until', 0.0)
        if authorized:
            self.__dict__.pop('_ac_wall_sides', None)
        if not authorized and not ladder_grace and not self.in_vehicle and not server_stalled and dt < 1.0:
            terrain = getattr(getattr(getattr(self, 'server', None), 'world', None), 'terrain', None)
            if terrain is not None:
                try:
                    floor_y = terrain.height(pos[0], pos[2])
                    # Allow shallow terrain/physics mismatch and deliberate
                    # subterranean map structures near construction.
                    if (pos[1] < floor_y - 2.5 and
                            not self.ac_pieces_near(pos, 3.0)):
                        self._ac_safe_position = old
                        self._ac_prev = (old, now)
                        self.ac_flag('undermap', f'below terrain by {floor_y-pos[1]:.1f}m')
                        return
                except (ValueError, TypeError, AttributeError):
                    pass
        # A fixed 60m threshold let scripted 10-50m teleports evade checks.
        # High-ping bursts are rolled back, not instantly punished.
        allowed_gap_distance = max(10.0, AC_MAX_SPEED * min(dt, 1.0) * 2.25)
        if (not authorized and not ladder_grace and not server_stalled and
                0.08 <= dt <= 0.5 and now >= getattr(self, '_ac_grace', 0.0) and
                max(horiz, abs(dy)) > allowed_gap_distance):
            self._ac_safe_position = old
            self._ac_prev = (old, now)
            self._ac_wall_reject = True
            self._ac_rollback_position = old
            self.ac_flag('teleport', f'untrusted distance={max(horiz,abs(dy)):.1f}m')
            return
        # Buffered movement after a genuine network gap cannot prove a wall
        # traversal. Roll back impossible jumps separately; don't kick on RTT.
        if dt > max(0.75, LAG_GAP_SEC) or server_stalled:
            self._ac_grace = max(getattr(self,'_ac_grace',0.0),now+AC_LAG_GRACE)
            # A delayed packet may be legitimate; roll back grossly impossible
            # movement without a strike. The elapsed time scales the allowance.
            gap_limit = max(15.0, AC_MAX_SPEED * min(dt, 10.0) * 2.25 + 5.0)
            if (not authorized and not ladder_grace and
                    max(horiz, abs(dy)) > gap_limit):
                self._ac_safe_position = old
                self._ac_prev = (old, now)
                self._ac_wall_reject = True
                self._ac_rollback_position = old
                self._ac_win, self._ac_rise = [0.0, 0.0], 0.0
                return
        if (not authorized and not server_stalled
                and now >= getattr(self,'_ac_grace',0.0)
                and self.ac_wall_cross(old, pos, now)):
            self._ac_wall_reject = True
            self._ac_rollback_position = old
            self._ac_safe_position = old
            self._ac_prev = (old, now)
            if self.__dict__.pop('_ac_wall_strike_pending', False):
                from collision_v3 import record_wall_strike
                record_wall_strike(self,now)
            return
        self._ac_prev = (pos, now)
        # A late packet must not grant an unlimited teleport. Allow proportionally
        # larger displacements for *long* legitimate network gaps, but rollback
        # impossible movement rather than kicking an honest high-ping player.
        if dt > LAG_GAP_SEC or server_stalled:
            self._ac_grace = now + AC_LAG_GRACE
        # Incoming TCP packets are bursty after a server lag: near-zero wall-clock
        # time between packets is NOT reliable proof of movement speed. Let the
        # rolling window and absolute jump checks decide instead.
        if dt < 0.02 and server_stalled:
            self._ac_grace = max(getattr(self, '_ac_grace', 0.0), now + 0.45)
        if dt > 1.0:
            # A genuine long pause is not strike evidence: reset the window.
            self._ac_win, self._ac_rise = [0.0, 0.0], 0.0
            return
        lag_grace = server_stalled or now < getattr(self, '_ac_grace', 0.0)
        # Detect gross packet-level speed bursts early; tolerate jitter and slopes.
        if not authorized and not ladder_grace and not lag_grace and 0.07 <= dt <= 0.45 and horiz > max(3.0, 12.0 * dt):
            self._ac_win = [0.0, 0.0]
            LOG.debug('AC SPEED SAMPLE netId=%s speed=%.1f', self.net_id, horiz / dt)
        win = self.__dict__.setdefault('_ac_win', [0.0, 0.0])
        if win[1] <= 0.0:
            self._ac_speed_anchor = old
        win[0] += horiz
        win[1] += max(dt, 0.035)  # amortise batched TCP movement instead of false speedhack
        if win[1] >= AC_SPEED_WINDOW:
            speed = win[0] / win[1]
            win[0] = win[1] = 0.0
            # During an event-loop stall, require much stronger evidence of
            # speed abuse; do not disable the check entirely for the whole grace.
            speed_limit = min(AC_MAX_SPEED, 9.0) * (1.7 if lag_grace else 1.0)
            if (speed > speed_limit * 1.35 and not authorized and not ladder_grace
                    and not lag_grace and not self.in_vehicle):
                # Windows are disjoint. Never punish a single burst or packet latency.
                samples = self.__dict__.setdefault('_ac_sustained_speed', [])
                samples[:] = [t for t in samples if now - t < 14.0]
                if not samples or now-samples[-1] >= 0.9:
                    samples.append(now)
                    LOG.warning('ANTICHEAT sustained speed netId=%s speed=%.1f count=%s',
                                self.net_id, speed, len(samples))
                if len(samples) >= (4 if os.environ.get('REVOKED_SECONDARY') == '1' else 5) and samples[-1]-samples[0] >= 3.0:
                    self.ac_kick('speedhack')
            elif speed < speed_limit * 0.80:
                self.__dict__.pop('_ac_sustained_speed', None)
        state = move.get('state', 0)
        self.ac_motion_guard(old, pos, now, dt, state, lag_grace or authorized or ladder_grace)
        if self._ac_wall_reject:
            self._ac_prev = (old, now)
            return
        yaw = float(move.get('yRotation', 0.0))
        pyaw = getattr(self, '_ac_yaw', None)
        self._ac_yaw = yaw
        if pyaw is not None and self._ac_angle_diff(yaw, pyaw) > AC_SNAP_YAW:
            self._ac_snap = now
        if not self._ac_wall_reject:
            self._ac_safe_position = pos

    def correct_ac_move(self, move):
        """Reject one client move and force the actual client controller back.

        Sending RpcFixedMove alone only corrected the server representation on
        some client builds; RpcForcePosition is the authoritative correction.
        """
        anchor = tuple(getattr(self, '_ac_rollback_position', None) or self.position)
        corrected = dict(move, position=anchor, velocity=(0.0, 0.0, 0.0))
        self._ac_safe_position = anchor
        self._ac_prev = (anchor, time.monotonic())
        if not getattr(self, '_ac_kicked', False):
            self.send(self.rpc('Oxide.PlayerManager', 'RpcForcePosition', anchor))
        return corrected

    def ac_walls_near(self, pos, now):
        """8m wall spatial index, with tiny per-session candidate cache.

        Cache only IDs, not door solidity. Fresh door states are checked on
        every move, so normal door interaction cannot trigger stale wall kicks.
        """
        world = getattr(self.server, 'world', None)
        if world is None:
            return []
        cell = world.wall_cell(pos)
        epoch = getattr(world, 'wall_index_epoch', 0)
        cache = getattr(self, '_ac_walls_cache', None)
        if (cache is not None and cache[0] == cell and cache[1] == epoch and
                now - cache[2] < 0.12):
            candidates = cache[3]
        else:
            candidates = []
            x, z = cell
            for gx in range(x - 2, x + 3):
                for gz in range(z - 2, z + 3):
                    candidates.extend(world.wall_cells.get((gx, gz), ()))
            self._ac_walls_cache = (cell, epoch, now, candidates)
        walls = []
        doors = getattr(self.server, 'doors', {})
        door_last = getattr(self.server, 'door_last', {})
        for netid in candidates:
            ent = world.entities.get(netid)
            if ent is None or ent.health <= 0:
                continue
            ex, ey, ez = ent.position
            if abs(ex - pos[0]) > 14 or abs(ez - pos[2]) > 14 or abs(ey - pos[1]) > 8:
                continue
            low = ent.prefab.lower()
            if 'doorway' in low or 'window' in low or 'gate' in low:
                continue
            if 'door' in low:
                if doors.get(ent.net_id, False):
                    continue
                if 0 <= now - door_last.get(ent.net_id, -1e9) < 1.25:
                    self.__dict__.setdefault('_ac_wall_sides', {}).pop(ent.net_id, None)
                    continue
            walls.append((ent, float(ent.yaw)))
        return walls

    def ac_wall_cross(self, a, b, now):
        """Strict noclip evidence: *actual entry* into native APK colliders.

        A remembered side across multiple packets is unsafe: walking around
        a wall, standing on it or using a door can look like crossing a line.
        Verify each real adjacent displacement, keep door-open/grace filtering,
        and never kick on an approximate/non-native collider.
        """
        from construction_guard import verified_intrusion, shape
        self.__dict__.pop('_ac_wall_strike_pending', None)
        self.__dict__.pop('_ac_wall_hard_evidence', None)
        world = getattr(self.server, 'world', None)
        if world is None or not hasattr(world, 'wall_cells'):
            return False
        try:
            distance = math.dist(a, b)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(distance) or not 0.001 < distance <= 60.0:
            return False
        if now < getattr(self, '_ac_authorized_teleport_until', 0.0) or now < getattr(self, '_ac_grace', 0.0):
            self.__dict__.pop('_ac_native_entries', None)
            return False
        pad = 5.0
        x0 = math.floor((min(a[0], b[0]) - pad) / 8)
        x1 = math.floor((max(a[0], b[0]) + pad) / 8)
        z0 = math.floor((min(a[2], b[2]) - pad) / 8)
        z1 = math.floor((max(a[2], b[2]) + pad) / 8)
        cache_key = (x0, x1, z0, z1, getattr(world, 'wall_index_epoch', 0))
        cache = getattr(self, '_ac_wall_corridor_cache', None)
        if cache is not None and cache[0] == cache_key:
            ids = cache[1]
        else:
            ids = set()
            for gx in range(x0, x1 + 1):
                for gz in range(z0, z1 + 1):
                    ids.update(world.wall_cells.get((gx, gz), ()))
            self._ac_wall_corridor_cache = (cache_key, ids)
        doors = getattr(self.server, 'doors', {})
        door_last = getattr(self.server, 'door_last', {})
        entries = self.__dict__.setdefault('_ac_native_entries', {})
        # Stale entry memory must not persist across going around a wall.
        for stale in tuple(entries):
            if stale not in ids:
                entries.pop(stale, None)
        for wid in ids:
            ent = world.entities.get(wid)
            if ent is None or getattr(ent, 'health', 0) <= 0 or getattr(ent, 'kind', None) != 'piece':
                continue
            kind = shape(ent.prefab)
            if kind is None or kind == 'stairs':
                continue
            if (abs(ent.position[0] - b[0]) > distance + 5 or
                    abs(ent.position[2] - b[2]) > distance + 5 or
                    abs(ent.position[1] - b[1]) > distance + 6):
                continue
            if kind in ('door', 'gate') and (
                    doors.get(wid, False) or now - door_last.get(wid, -1e9) < 1.5):
                entries.pop(wid, None)  # open doors never retain penetration history
                continue
            # Tracking is per-player/per-object. It remembers an approach
            # ONLY while the body is actually inside this exact native solid,
            # never across a detour around a wall or an open door.
            entry = entries.setdefault(wid, {})
            result = verified_intrusion(ent, a, b, entry)
            if result:
                self._ac_wall_strike_pending = True
                LOG.warning('ANTICHEAT NATIVE HALF-COLLIDER netId=%s piece=%s prefab=%s evidence=%s move=%.3f',
                            self.net_id, wid, ent.prefab, result[0], distance)
                return True
            # Unknown prefab: cannot prove cheating for a kick. A complete
            # conservative crossing can still be rolled back, without punishment.
            from construction_guard import native_geometry, evidence
            if native_geometry(ent.prefab) is None and evidence(ent, a, b):
                LOG.warning('ANTICHEAT APPROX WALL ROLLBACK netId=%s piece=%s prefab=%s',
                            self.net_id, wid, ent.prefab)
                return True
        return False

    def ac_pieces_near(self, pos, reach):
        world = self.server.world
        if world is None:
            return False
        # 8m piece-only grid: no full scan over ore, trees and loot.
        cx, cz = world.wall_cell(pos)
        n = max(1, min(4, math.ceil(reach / 8.0) + 1))
        for gx in range(cx - n, cx + n + 1):
            for gz in range(cz - n, cz + n + 1):
                for net_id in world.piece_cells.get((gx, gz), ()):
                    e = world.entities.get(net_id)
                    if e is not None and e.health > 0 and (abs(e.position[0] - pos[0]) < reach and
                            abs(e.position[2] - pos[2]) < reach):
                        return True
        return False

    def ac_motion_guard(self, old, pos, now, dt, state, grace=False):
        """Conservative, physically supported flight proof with rollback first.

        Independent evidence events must be separated in time to kick. Packet
        jitter, spawn grace, uncertain geometry and a single jump are not proof.
        This is active on HVH too, without enabling combat aim heuristics.
        """
        if self.ac_exempt() or self.in_vehicle:
            self.__dict__.pop('_mg_air_state',None)
            return False
        from movement_guard import check_flight
        result=check_flight(self,old,pos,now,dt,state,grace)
        if not result:return False
        kind,description=result
        self._ac_wall_reject=True
        self._ac_rollback_position=tuple(old)
        self._ac_safe_position=tuple(old)
        strikes=self.__dict__.setdefault('_mg_strikes',{}).setdefault(kind,[])
        strikes[:]=[t for t in strikes if now-t<18.0]
        if not strikes or now-strikes[-1]>=1.0:
            strikes.append(now)
        LOG.warning('ANTICHEAT MOTION %s netId=%s evidence=%s/2 %s',
                    kind,self.net_id,len(strikes),description)
        if len(strikes)>=2 and strikes[-1]-strikes[0]>=1.0:
            self.ac_kick(kind)
        return True

    def ac_fly(self, pos, a_pos, dt, horiz, state, now):
        """Флай/паук: (1) крутой подъём не по лестнице и не у построек; (2) долго в воздухе высоко над рельефом и движется."""
        from movement_guard import near_ladder
        if (state == 5 and near_ladder(self, pos)) or now < getattr(self, '_ac_ladder_grace_until', 0.0):
            self._ac_climb = 0.0
            self._ac_air = None
            return
        dy = pos[1] - a_pos[1]
        if dy > 0 and dy > horiz * AC_FLY_SLOPE and dy / dt < AC_JUMP_VY:      # быстрый прыжок ловит jumphack отдельно
            # Проверяем: вдруг это гора/склон? Перепад рельефа между старой и новой точкой.
            terrain = getattr(self.server.world, 'terrain', None) if self.server.world else None
            terrain_rise = 0.0
            if terrain is not None:
                try:
                    terrain_rise = max(0.0, terrain.height(pos[0], pos[2]) - terrain.height(a_pos[0], a_pos[2]))
                except Exception:
                    terrain_rise = dy   # если рельеф недоступен - не наказываем
            # Если рост позиции объясняется рельефом - не копим счётчик флая
            if dy <= terrain_rise + 0.3:
                self._ac_climb = 0.0
                return
            self._ac_climb = getattr(self, '_ac_climb', 0.0) + (dy - terrain_rise)
            if self._ac_climb > AC_FLY_RISE:
                self._ac_climb = 0.0
                if not self.ac_pieces_near(pos, AC_FLY_NEAR_PIECE):
                    self.ac_flag('flyhack', f'крутой подъём {AC_FLY_RISE} м вне лестницы')
        elif dy <= 0 or horiz > 0.3:
            self._ac_climb = 0.0
        terrain = getattr(self.server.world, 'terrain', None) if self.server.world else None
        if terrain is None:
            return
        if pos[1] - terrain.height(pos[0], pos[2]) < AC_FLY_AIR_HEIGHT:
            self._ac_air = None
            return
        air = getattr(self, '_ac_air', None)
        if air is None:
            self._ac_air = [now, 0.0]
            return
        air[1] += horiz
        if now - air[0] >= AC_FLY_AIR_SEC:
            travel, self._ac_air = air[1], None
            if travel > AC_FLY_AIR_TRAVEL and not self.ac_pieces_near(pos, AC_FLY_NEAR_PIECE):
                self.ac_flag('flyhack', f'{travel:.0f} м по воздуху на высоте >{AC_FLY_AIR_HEIGHT} м')

    @staticmethod
    def _ac_angle_diff(a, b):
        return abs((a - b + 180.0) % 360.0 - 180.0)

    def combat_record_pose(self, now=None):
        """Keep ONLY server-received movement/view samples for bounded lag compensation."""
        move = self.move
        if not move or self.look_angle is None:
            return
        try:
            pos = tuple(float(x) for x in self.position)
            yaw = float(move.get('yRotation', 0.0))
            pitch = float(self.look_angle)
            if not all(math.isfinite(x) for x in (*pos, yaw, pitch)):
                return
            history = getattr(self, '_combat_pose_history', None)
            if history is not None:
                history.append((time.monotonic() if now is None else now, pos, yaw, pitch))
        except (ValueError, TypeError, OverflowError, KeyError):
            return

    @staticmethod
    def _combat_ray_intersects(origin, direction, target, radius, head):
        vx, vy, vz = target
        ox, oy, oz = origin
        if head:
            hx, hy, hz = vx, vy + 1.63, vz
            t = (hx-ox)*direction[0] + (hy-oy)*direction[1] + (hz-oz)*direction[2]
            if not 0.0 < t <= MAX_PLAYER_SHOT_DISTANCE:
                return False
            return ((ox+direction[0]*t-hx)**2 + (oy+direction[1]*t-hy)**2
                    + (oz+direction[2]*t-hz)**2 <= radius*radius)
        # Closest approach between ray and vertical body capsule. A few sample
        # heights are sufficient, avoiding expensive geometry/physics calls.
        for h in (0.25, 0.95, 1.65):
            t = ((vx-ox)*direction[0] + (vy+h-oy)*direction[1]
                 + (vz-oz)*direction[2])
            if not 0.0 < t <= MAX_PLAYER_SHOT_DISTANCE:
                continue
            x, y, z = (ox+direction[0]*t, oy+direction[1]*t,
                       oz+direction[2]*t)
            cy = min(vy+1.82, max(vy+0.12, y))
            if (x-vx)**2 + (z-vz)**2 + (y-cy)**2 <= radius*radius:
                return True
        return False

    def _combat_server_ray_match(self, victim):
        """Bounded, time-correlated rewind of *server observed* shooter and target.

        In the previous code, past target positions were combined with the
        shooter's newest yaw/pitch: even 40ms packet reordering lost hits.
        This compares positions and aim from the same approximate tick.
        Obstacle checks run only after a ray hits a candidate, not for every
        historical point. A cached result is reused for head/body verification
        of the same shot, so no duplicate expensive wall scans.
        """
        started = time.perf_counter()
        now = time.monotonic()
        victim_history = getattr(victim, '_combat_position_history', ())
        last_victim_sample = victim_history[-1] if victim_history else None
        pose_history = getattr(self, '_combat_pose_history', ())
        last_pose_sample = pose_history[-1] if pose_history else None
        key = (id(victim), tuple(victim.position), tuple(self.position),
               self.look_angle, (self.move or {}).get('yRotation'),
               last_victim_sample, len(victim_history), last_pose_sample)
        cached = getattr(self, '_combat_ray_cache', None)
        if cached and cached[0] == key and now-cached[1] < COMBAT_RAY_CACHE_SEC:
            return cached[2]
        result = None
        if not self.move or self.look_angle is None:
            self._combat_ray_cache = (key, now, None)
            return None
        try:
            history_window = COMBAT_HIT_REWIND
            poses = [(now, tuple(self.position), float(self.move.get('yRotation', 0.0)),
                      float(self.look_angle))]
            for pose in reversed(getattr(self, '_combat_pose_history', ())):
                if now - pose[0] > COMBAT_AIM_REWIND:
                    break
                if math.dist(pose[1], self.position) <= 6.0:
                    poses.append(pose)
                if len(poses) >= COMBAT_POSE_SAMPLE_LIMIT:
                    break
            targets = [(now, tuple(victim.position))]
            for stamp, pos in reversed(getattr(victim, '_combat_position_history', ())):
                if now-stamp > history_window:
                    break
                if math.dist(pos, victim.position) <= 6.0:
                    targets.append((stamp, pos))
                if len(targets) >= COMBAT_POSE_HISTORY_SAMPLES:
                    break
            best = None  # prefer head-quality, otherwise newest verified body hit
            for ts, sp, yaw, pitch_raw in poses:
                pitch = (pitch_raw+180.0) % 360.0 - 180.0
                if not AIM_PITCH_UP_POSITIVE:
                    pitch = -pitch
                yawr, pitchr = math.radians(yaw), math.radians(pitch)
                c = math.cos(pitchr)
                direction = (math.sin(yawr)*c, math.sin(pitchr), math.cos(yawr)*c)
                eye = (sp[0], sp[1]+1.6, sp[2])
                # Closest-in-time target snapshot; never mix old aim with
                # arbitrary player positions elsewhere in the rewind window.
                skew = COMBAT_POSE_MATCH_SKEW
                if now < getattr(self.server, 'stall_until', 0.0):
                    skew += 0.12  # server-side loop lag is not a client's fault
                matching = sorted((sample for sample in targets
                                   if abs(sample[0] - ts) <= skew),
                                  key=lambda sample: abs(sample[0] - ts))[:3]
                for _target_time, tp in matching:
                    if not self._combat_ray_intersects(eye, direction, tp, COMBAT_RAY_BODY_RADIUS, False):
                        continue
                    head = self._combat_ray_intersects(eye, direction, tp, COMBAT_RAY_HEAD_RADIUS, True)
                    # One LOS check per geometrically matching candidate only.
                    if self.combat_wall_blocked(eye, (tp[0], tp[1]+1.3, tp[2])):
                        continue
                    candidate = (head, eye, tp, ts)
                    if best is None or (head and not best[0]):
                        best = candidate
                    if head:
                        break
                if best is not None and best[0]:
                    break  # head already verified by geometry and wall test
            result = best
        except (TypeError, ValueError, KeyError, OverflowError, ArithmeticError):
            result = None
        self._combat_ray_cache = (key, now, result)
        ms = (time.perf_counter() - started) * 1000.0
        if ms >= 8.0 and now - getattr(self, '_combat_ray_slow_at', 0.0) > 3.0:
            self._combat_ray_slow_at = now
            LOG.warning('PVP RAY SLOW shooter=%s target=%s ms=%.2f poses=%s victims=%s',
                        self.net_id, getattr(victim, 'net_id', '?'), ms,
                        len(poses) if 'poses' in locals() else 0,
                        len(targets) if 'targets' in locals() else 0)
        return result

    def ac_ray_hits_victim(self, victim, headshot=False):
        match = self._combat_server_ray_match(victim)
        return bool(match and (not headshot or match[0]))

    def ac_hit(self, victim, headshot, ranged):
        if os.environ.get('REVOKED_AC_MODE') in ('movement', 'lite'):
            return True  # Maintain legacy HVH combat behavior; AC only restricts movement.
        """Проверка попадания по игроку. True - попадание допустимо, False - игрок кикнут/урон не засчитывать."""
        if self.ac_exempt():
            return True
        if not self.move:
            return not ranged
        if ranged and not self.ac_ray_hits_victim(victim, headshot=False):
            self.combat_reject('server_ray', getattr(victim, 'net_id', '?'))
            # A packet-order mismatch is NOT sufficient for an aimbot kick.
            # The requested target id is still rejected; no remote damage.
            # Do NOT kick solely because a lag-compensated camera packet was late.
            # Count an attempt only when target is WELL beyond the maximum range,
            # which cannot be explained by 100ms interpolation or a doorway.
            now = time.monotonic()
            if (math.dist(self.position, victim.position) > MAX_PLAYER_SHOT_DISTANCE + 30.0
                    and now >= getattr(self.server, 'stall_until', 0.0)):
                self._ac_combat_violation('magic_bullet', getattr(victim, 'net_id', '?'))
            return False
        dx, dz = victim.position[0] - self.position[0], victim.position[2] - self.position[2]
        dist = math.hypot(dx, dz)
        if getattr(self, '_ac_kicked', False):
            return False
        now = time.monotonic()
        if now - getattr(self, '_ac_last_ranged', -99.0) > AC_STREAK_RESET:
            self._ac_streak = self._ac_heads = 0       # давно не попадал: серии начинаем заново
        if ranged:
            self._ac_last_ranged = now
        if dist > AC_SNAP_MIN_DIST and now - getattr(self, '_ac_snap', -9.0) < AC_SNAP_WINDOW:
            if ranged:
                # A fast legitimate flick should not cancel a verified server-ray
                # hit. Keep the signal for diagnostics, not automatic kicks.
                LOG.debug('AC rapid-turn observed after verified ray shooter=%s dist=%.0f',
                          self.net_id, dist)
            else:
                # Fast camera flick on a valid close-range swing is diagnostic,
                # never proof of cheating by itself.
                LOG.debug('AC melee rapid-turn (no kick) shooter=%s dist=%.1f', self.net_id, dist)
        if not ranged:
            last = getattr(self, '_ac_last_hit', None)
            self._ac_last_hit = (victim.net_id, now)
            if last and last[0] != victim.net_id and now - last[1] < AC_MULTI_HIT_WINDOW:
                # The authoritative cooldown and per-target reach/LOS are
                # enforced elsewhere. Do not auto-ban on overlapping clients.
                LOG.debug('AC multi-target melee observation player=%s', self.net_id)
        elif dist > AC_HIT_STREAK_DIST:
            self._ac_streak = getattr(self, '_ac_streak', 0) + 1
            if self._ac_streak >= AC_HIT_STREAK:
                self._ac_streak = 0
                # A streak alone is not proof of cheating: do not discard a valid hit.
                LOG.debug('AC hit streak shooter=%s dist=%.1f', self.net_id, dist)
        if not ranged and math.dist(self.position, victim.position) > COMBAT_MELEE_PLAYER_REACH:
            dist_bad = math.dist(self.position, victim.position)
            self.ac_flag('killaura', f'удар с дистанции {dist_bad:.1f} м')
            if (dist_bad > COMBAT_MELEE_PLAYER_REACH + 5.0
                    and time.monotonic() >= getattr(self.server, 'stall_until', 0.0)):
                self._ac_combat_violation('killaura', getattr(victim, 'net_id', '?'))
            return False
        if not ranged and self.combat_wall_blocked(
                (self.position[0], self.position[1]+1.6, self.position[2]),
                (victim.position[0], victim.position[1]+1.2, victim.position[2])):
            return False
        if dist > 1.5:
            bearing = math.degrees(math.atan2(dx, dz))
            err = self._ac_angle_diff(float(self.move.get('yRotation', 0.0)), bearing)
            # Ranged aim already intersects the server-owned capsule above.
            # Checking *latest* yaw/pitch again conflicts with lag-compensated
            # aim and caused false kicks/zero-damage PvP on normal jitter.
            if not ranged and err > AC_MELEE_YAW_ERR:
                # Yaw is asynchronous; allow melee only after server distance + LOS
                # validation, but do not kick for a delayed camera frame.
                LOG.debug('AC melee yaw mismatch (no kick) player=%s err=%.1f dist=%.1f',
                          self.net_id, err, dist)
        if ranged:
            if headshot and dist > AC_HEAD_MIN_DIST:
                self._ac_heads = getattr(self, '_ac_heads', 0) + 1
                if self._ac_heads >= AC_HEAD_STREAK:
                    self._ac_heads = 0
                    # A streak is not proof of cheating. All headshots still
                    # require the server-side head ray/capsule intersection.
                    LOG.debug('AC valid headshot streak shooter=%s dist=%.0f', self.net_id, dist)
            elif not headshot:
                self._ac_heads = 0
            # Wall protection is part of _combat_server_ray_match() and
            # executes only for a matching ray, not once per history sample.
        return not getattr(self, '_ac_kicked', False)

    def troll_victim(self):
        """Ближайший живой игрок (кроме себя) для /troll, независимо от дистанции и преград."""
        if not (getattr(self, 'troll', False) and self.is_admin):
            return None
        others = [o for o in self.server.sessions.values()
                  if o is not self and o.spawned and not o.dead and not o.respawning and not o.writer.is_closing()
                  and not getattr(o, 'invisible', False)]
        return min(others, key=lambda o: math.dist(self.position, o.position), default=None)

    # --- Проверки урона, выполняемые только сервером --------------------
    def _ac_combat_violation(self, kind, target):
        if os.environ.get('REVOKED_AC_MODE') in ('movement', 'lite'):
            return  # HVH allows combat cheats; only movement+solid walls punished.
        """Escalate repeat impossible hits, not ordinary weapon cooldown rejects.

        Count distinct attempts, skip periods of server congestion, and never
        treat one missing historical aim snapshot as proof of cheating.
        """
        if self.ac_exempt():
            return
        now = time.monotonic()
        key = '_ac_combat_' + kind
        last = self.__dict__.get(key + '_last', -100.0)
        if now - last < 0.35:
            return
        self.__dict__[key + '_last'] = now
        recent = [t for t in self.__dict__.get(key, ()) if now - t < 45.0]
        recent.append(now)
        self.__dict__[key] = recent
        LOG.warning('ANTICHEAT COMBAT %s netId=%s target=%s evidence=%s/3',
                    kind, self.net_id, target, len(recent))
        if len(recent) >= 3:
            if (getattr(config, 'AC_CONFIRMED_COMBAT_KICKS', True)
                    and now >= getattr(self.server, 'stall_until', 0.0)):
                self.ac_kick(kind)
            self.__dict__[key] = []

    def combat_reject(self, reason, target=None):
        """Сводим логи: поток из тысяч пакетов не должен забить диск/цикл."""
        now = time.monotonic()
        key = str(reason)
        last = self._combat_last_reject_log.get(key, -100.0)
        if now - last >= 3.0:
            self._combat_last_reject_log[key] = now
            LOG.warning('COMBAT REJECT netId=%s reason=%s target=%s', self.net_id, key, target)
        return False

    def combat_flood_ok(self, kind):
        """O(1) rate cap; limit is intentionally much above legitimate fire rates."""
        now = time.monotonic()
        if now - self._combat_flood_window >= 1.0:
            self._combat_flood_window = now
            self._combat_flood_count = 0
        self._combat_flood_count += 1
        if self._combat_flood_count > (120 if os.environ.get('REVOKED_AC_MODE') == 'movement' else COMBAT_MAX_COMMANDS_PER_SECOND):
            return self.combat_reject('flood_' + kind)
        return True

    def combat_melee_cooldown(self):
        item = self.selected_item()
        stats = self.server.gameplay.get('tools', {}).get(item.name, {}) if item else {}
        try:
            value = float(stats.get('cooldown', 0.65))
        except (ValueError, TypeError):
            value = 0.65
        if not math.isfinite(value):
            value = 0.65
        return max(COMBAT_MELEE_MIN_COOLDOWN, min(3.0, value * COMBAT_MELEE_COOLDOWN_FACTOR))

    def combat_melee_target_ok(self, target):
        """All melee target kinds must have a server-resolved position."""
        victim = self.server.resolve_player(target)
        if victim is not None:
            if victim is self or victim.dead or not victim.spawned or victim.respawning:
                return self.combat_reject('inactive_player', target)
            pos, reach = victim.position, COMBAT_MELEE_PLAYER_REACH
        else:
            animal = self.server.animals.get(target)
            if animal is not None:
                pos, reach = animal['pos'], COMBAT_MELEE_WORLD_REACH
            else:
                world = self.server.world
                ent = world.entities.get(target) if world else None
                if ent is None or getattr(ent, 'health', 1) <= 0:
                    return self.combat_reject('unknown_melee_target', target)
                pos, reach = ent.position, COMBAT_MELEE_WORLD_REACH
        try:
            distance = math.dist(self.position, pos)
        except (ValueError, TypeError):
            return self.combat_reject('bad_melee_position', target)
        if not math.isfinite(distance) or distance > reach:
            return self.combat_reject('melee_range', target)
        return True

    def combat_accept_melee(self, target):
        if self.dead or self.respawning or not self.spawned:
            return False
        tool = self.selected_item()
        if tool is not None:
            low = tool.name.lower()
            allowed = ('hatchet', 'pickaxe', 'axe', 'knife', 'club', 'hammer',
                       'spear', 'torch', 'machete', 'sword', 'sickle', 'pick',
                       'salvaged.')
            if self.mag_size(tool.name) or not any(key in low for key in allowed):
                return self.combat_reject('not_melee_weapon', tool.name)
            if tool.durability == 0:
                return self.combat_reject('broken_tool', tool.name)
        if not self.combat_flood_ok('melee'):
            return False
        if not self.combat_melee_target_ok(target):
            return False
        now = time.monotonic()
        if now - self._combat_last_melee < self.combat_melee_cooldown():
            return self.combat_reject('melee_cooldown', target)
        self._combat_last_melee = now
        return True

    def combat_accept_fire(self, method, item):
        if self.dead or self.respawning or not self.spawned or not self.combat_flood_ok('fire'):
            return False
        if item is None:
            return self.combat_reject('no_weapon')
        low = item.name.lower()
        now = time.monotonic()
        if method == 'CmdVerifyShot':
            if not self.mag_size(item.name) or any(key in low for key in ('bow', 'crossbow', 'launcher')):
                return self.combat_reject('not_firearm', item.name)
            if item.ammo <= 0:
                # Resend authoritative ammo; reject all hit/damage claims.
                self.update_properties(24 + self.selected)
                return self.combat_reject('empty_magazine', item.name)
            interval = next((v for key, v in COMBAT_GUN_INTERVALS if key in low),
                            COMBAT_GUN_MIN_INTERVAL)
            if now - self._combat_last_gun < interval and os.environ.get('REVOKED_AC_MODE') != 'movement':
                return self.combat_reject('gun_cooldown', item.name)
            self._combat_last_gun = now
        elif method == 'CmdTryLaunch':
            # Throwables are stackable; bows/launchers consume a magazine round.
            valid = (any(k in low for k in ('spear', 'bow', 'crossbow', 'launcher', 'rocket'))
                     or any(k in low for k, _ in THROWN_ITEMS))
            if not valid:
                return self.combat_reject('not_projectile', item.name)
            uses_magazine = bool(self.mag_size(item.name) and not any(k in low for k, _ in THROWN_ITEMS)
                                 and 'spear' not in low)
            if item.amount <= 0 or (uses_magazine and item.ammo <= 0):
                return self.combat_reject('empty_projectile', item.name)
            if now - self._combat_last_launch < COMBAT_LAUNCH_INTERVAL:
                return self.combat_reject('launch_cooldown', item.name)
            self._combat_last_launch = now
        return True

    def combat_wall_blocked(self, src, dst, ignore=None):
        """Authoritative sight line: terrain, native building meshes and map props.

        Applies in normal and HVH modes. Only *aimbot heuristics* are disabled
        on HVH; damage can never pass through solid geometry in any mode.
        """
        from combat_visibility import blocked
        return blocked(self.server, src, dst, ignore=ignore)

    def combat_ranged_target_ok(self, target):
        """A client-supplied target id is never a proof of a hit."""
        victim = self.server.resolve_player(target)
        if victim is not None:
            return math.dist(self.position, victim.position) <= MAX_PLAYER_SHOT_DISTANCE
        animal = self.server.animals.get(target)
        if animal is not None:
            pos = animal['pos']
        else:
            world = self.server.world
            ent = world.entities.get(target) if world else None
            if ent is None:
                return False
            pos = ent.position
        try:
            dist = math.dist(self.position, pos)
            if not math.isfinite(dist) or dist > MAX_PLAYER_SHOT_DISTANCE:
                return False
            # Geometry check for object hits: aim must be broadly in target direction.
            if self.move:
                dx, dz = pos[0] - self.position[0], pos[2] - self.position[2]
                horizontal = math.hypot(dx, dz)
                if horizontal > 6.0:
                    want = math.degrees(math.atan2(dx, dz))
                    tolerance = min(16.0, math.degrees(math.atan2(5.0, horizontal)) + 2.0)
                    if self._ac_angle_diff(float(self.move.get('yRotation', 0.0)), want) > tolerance:
                        return False
                    if self.look_angle is not None:
                        real_pitch = (float(self.look_angle)+180.0)%360.0-180.0
                        real_pitch = real_pitch if AIM_PITCH_UP_POSITIVE else -real_pitch
                        wanted_pitch = math.degrees(math.atan2(
                            pos[1]+0.8-(self.position[1]+1.6), horizontal))
                        pitch_tolerance = min(32.0, math.degrees(math.atan2(5.0, horizontal))+4.0)
                        if abs(real_pitch - wanted_pitch) > pitch_tolerance:
                            return False
            if dist > 0.0:
                eye = (self.position[0], self.position[1]+1.6, self.position[2])
                if self.combat_wall_blocked(eye, (pos[0], pos[1]+0.8, pos[2]), ignore=target):
                    return False
            return True
        except (TypeError, ValueError, OverflowError):
            return False

    def melee_target(self, target, hitbox=-1):
        """Удар инструментом/оружием: по игроку или по ресурсу мира."""
        victim = self.troll_victim()
        if victim is not None:
            if getattr(self, 'ac_self', False) and not self.ac_hit(victim, True, False):    # /devach: античит проверяет и /troll
                return False
            return self.hit_player(victim, headshot=True, force=True)
        if getattr(self, 'god_axe', False) and self.is_admin:
            # /godaxe: любой удар уничтожает цель с одного раза
            victim = self.server.resolve_player(target)
            if victim is not None and victim is not self:
                victim.take_damage(1e9, self.name, killer=self.name, exclude=self, weapon='admin', distance=0.0)
                return True
            if target in self.server.animals:
                return self.hit_animal(target, damage=1e9)
            entity = self.struct_target(target)
            if entity is not None:
                return bool(self.server.damage_piece(entity, 1e9))
        if not self.combat_accept_melee(target):
            return False
        victim = self.server.resolve_player(target)
        if victim is not None and victim is not self:
            headshot = hitbox in HEAD_HITBOXES and self.ac_ray_hits_victim(victim, headshot=True)
            LOG.debug('MELEE hit player=%s hitbox=%s headshot=%s', victim.net_id, hitbox, headshot)
            if not self.ac_hit(victim, headshot, False):
                return False
            return self.hit_player(victim, headshot=headshot)
        if target in self.server.animals:
            return self.hit_animal(target)
        if target in getattr(self.server, 'animal_corpses', {}):
            return self.server.harvest_animal_corpse(target, self)
        if self.struct_target(target) is not None:
            tool = self.selected_item()
            low = tool.name.lower() if tool else ''
            if any(k in low for k in STRUCT_NO_DAMAGE):
                return False                      # молот/план: чинят и улучшают, а не ломают
            damage = next((d for k, d in STRUCT_MELEE if k in low), STRUCT_MELEE_DEFAULT)
            done = self.hit_structure(target, damage)
            if done:
                self.wear_tool()
            return done
        if self.server.world:
            tool = self.selected_item()
            tlow = tool.name.lower() if tool else ''
            ent = self.server.world.entities.get(target)
            ekind = str(getattr(ent, 'kind', '')).lower()
            is_pick = 'pickaxe' in tlow
            is_axe = not is_pick and ('hatchet' in tlow or tlow.endswith('axe'))
            stone_axe = 'stone.hatchet' in tlow or 'stone_hatchet' in tlow     # каменный топор ломает и руду
            if (is_pick and ekind == 'tree') or (is_axe and not stone_axe and ekind in ('rock', 'node', 'ore')):
                self.admin_say('Кирка - только руда, топор - только дерево')
                return False
            before = tool.durability if tool else None
            done = self.hit_with_rates(target)
            LOG.debug('RESOURCE HIT tool=%s target=%s result=%s', tool.name if tool else None, target, done)
            # если world.py сам не снял прочность - снимаем здесь
            if done and tool is not None and tool.durability == before:
                self.wear_tool()
            return done
        LOG.info('HIT IGNORED player=%s target=%s (world disabled)', self.net_id, target)
        return False

    def give_hq_ore(self, pos):
        """Когда металлическая жила выбита - бонус: HQ_ORE_ON_DEPLETE шт. руды высшего качества."""
        server = self.server
        name = server.hq_ore_name()
        if name is None:
            LOG.info('HQ ORE: в списке предметов клиента нет руды высшего качества (hq.metal.ore)')
            return
        left = self.give_item(Item(name, amount=HQ_ORE_ON_DEPLETE))
        if left and server.world:
            server.world.drop(Item(name, amount=left), (pos[0], pos[1] + 0.5, pos[2]))
        self.admin_say(f'Бонус: {HQ_ORE_ON_DEPLETE} шт. руды высшего качества')
        LOG.info('HQ ORE netId=%s item=%s amount=%s', self.net_id, name, HQ_ORE_ON_DEPLETE)

    def hit_animal(self, target, ranged=False, damage=None):
        """Удар/выстрел по животному: урон как по игроку (без брони), отдача - животное начинает охоту на нас."""
        server = self.server
        st = server.animals.get(target)
        if st is None or self.dead or self.in_safe:
            return False
        tool = self.selected_item()
        low = tool.name.lower() if tool else ''
        if any(k in low for k in STRUCT_NO_DAMAGE):
            return False
        if damage is None:
            stats = server.gameplay.get('tools', {}).get(tool.name, {}) if tool else {}
            now = time.monotonic()
            if now - self.last_player_hit < stats.get('cooldown', .6) * .9:
                return False
            self.last_player_hit = now
            damage = stats.get('pvp_damage', stats.get('damage'))
            if damage is None:
                damage = next((d for k, d in MELEE_DAMAGE if k in low), 6)
        if not ranged and math.dist(self.position, st['pos']) > 6.0:
            return False
        if ranged:
            eye = (self.position[0], self.position[1]+1.6, self.position[2])
            point = (st['pos'][0], st['pos'][1]+1.2, st['pos'][2])
            if self.combat_wall_blocked(eye, point):
                self.combat_reject('shot_obstructed_animal', target)
                return False
        self.send(self.rpc('Oxide.PlayerManager', 'RpcOnHit', False))
        LOG.debug('ANIMAL HIT player=%s animal=%s kind=%s damage=%.1f hp=%.1f', self.net_id, target, st['kind'],
                 damage, st['hp'])
        server.damage_animal(target, damage, self)
        if tool is not None and not ranged:
            self.wear_tool()
        return True

    def equipment_defense(self):
        """Суммарная защита (%) от надетой брони: слоты 30 голова, 31 торс, 32 ноги, 33 ботинки."""
        total = 0.0
        for slot, base in ((30, 10.0), (31, 18.0), (32, 14.0), (33, 8.0)):
            item = self.slots.get(slot)
            if not item:
                continue
            stats = self.server.items.get(item.name, {})
            value = next((stats[k] for k in ('defense', 'protection', 'armor')
                          if isinstance(stats.get(k), (int, float))), None)
            if value is None:
                low = item.name.lower()
                value = base * next((m for k, m in ARMOR_MATERIAL if k in low), 1.0)
            total += value
        return min(85.0, total)

    def radiation_protection(self):
        total = 0.0
        for slot in (30, 31, 32, 33):
            item = self.slots.get(slot)
            if item:
                low = item.name.lower()
                total += sum(v for k, v in RAD_PROTECTION_ITEMS if k in low) / 4.0 if low != 'hazmat' else 100.0
        return min(100.0, total)

    def current_zones(self):
        world = self.server.world
        if not world:
            return ()
        x, _, z = self.position
        return tuple(zn for zn in world.zones
                     if math.hypot(x - zn['center'][0], z - zn['center'][1]) < zn['radius'])

    def zone_tick(self):
        """Раз в секунду: сейфзона (флаг inSafeZone в PlayerManager) и радиация радтауна."""
        if self.dead or self.respawning or not self.initialized or not self.spawned:
            return
        self._look_tick = getattr(self, '_look_tick', 0) + 1
        self.armor_range_tick()
        zones = self.current_zones()
        safe = any(z['kind'] == 'safe' for z in zones)
        if safe != self.in_safe:
            self.in_safe = safe
            # SyncVar-бит 9 = inSafeZone (порядок как в spawn_message: allowed=4, blocked=5, protected=6,
            # inVehicle=7, onSeat=8, inSafeZone=9)
            data = struct.pack('<Q', 0) + varuint(1 << 9) + bytes([1 if safe else 0])
            payload = varuint(1 << COMPONENTS['PlayerManager']) + bytes([len(data)]) + data
            self.send(message('Mirror.EntityStateMessage', varuint(self.net_id) + blob(payload)))
            LOG.info('SAFEZONE netId=%s state=%s', self.net_id, safe)
        level = RADTOWN_RAD_LEVEL if any(z['kind'] == 'radtown' for z in zones) else 0.0
        if self.god_mode:
            level = 0.0
        effective = level * (1.0 - self.radiation_protection() / 100.0)
        if effective > 0:
            self.rad_poison = min(RAD_POISON_MAX, self.rad_poison + effective * RAD_POISON_RATE)
        else:
            self.rad_poison = max(0.0, self.rad_poison - RAD_POISON_DECAY)
        key = (round(level, 1), round(self.rad_poison))
        if key != self.rad_level_sent:
            self.rad_level_sent = key
            self.send(self.rpc('Oxide.PlayerVitals', 'RpcSetMetabolism', 20.0, level, self.rad_poison))
        if self.rad_poison > 0:
            self.take_damage(self.rad_poison * RAD_DAMAGE_PER_SEC, 'radiation', weapon='radiation')

    @staticmethod
    def armor_violations(slots):
        """Хазмат: один, только слот торса (31), без другой брони. Возвращает число нарушений."""
        worn = {sl: slots[sl] for sl in (30, 31, 32, 33) if slots.get(sl)}
        hazmat = [sl for sl, item in worn.items() if 'hazmat' in item.name.lower()]
        if not hazmat:
            return 0
        others = len(worn) - len(hazmat)
        return max(0, len(hazmat) - 1) + others + len([sl for sl in hazmat if sl != 31])

    def send_protection(self):
        self.send(self.rpc('Oxide.PlayerEquipment', 'RpcUpdateProtection',
                           int(round(self.equipment_defense())), self.radiation_protection(), 0.0))

    def take_damage(self, amount, source, killer=None, weapon='', distance=0.0, exclude=None):
        if self.god_mode and not self.dead and amount > 0:
            LOG.info('DAMAGE ignored netId=%s amount=%.1f (годмод включён: /god)', self.net_id, amount)
        if self.dead or self.god_mode or amount <= 0:
            return False
        self.health = max(0.0, self.health - amount)
        self.last_damage = time.monotonic()
        self.send_vitals()
        if weapon != 'fall':      # RpcHitFx - звук/эффект удара топором: при падении не нужен
            self.hurt_feedback(exclude)
        if self.health <= 0:
            self.die(killer or source, weapon or source, distance)
        return True

    def hurt_feedback(self, exclude=None):
        """Эффект/звук получения урона (если известен type для RpcHitFx). exclude - нападающий: у него эффект
        уже сыграл клиент (CmdHitFx), второй раз с сервера не шлём."""
        # Тип 2 / индекс 3 - именно их клиент сам шлёт при попадании по игроку (см. лог CmdHitFx)
        fx_type = 2 if HURT_FX_TYPE is None else HURT_FX_TYPE
        try:
            x, y, z = self.position
            self.server.broadcast(self.rpc('PlayerWeapon', 'RpcHitFx', fx_type, (x, y + 1.2, z),
                                           (0.0, 0.0, 0.0, 1.0), 3), exclude=exclude)
        except ProtocolError:
            LOG.exception('HURT RpcHitFx failed')

    def die(self, killer, weapon, distance=0.0):
        if self.dead:
            return
        if self.dev_immortal:           # DEV нельзя убить ничем
            self.health = 100.0
            self.send_vitals()
            return
        self.health = 0.0
        self.dead = True
        self.rad_poison = 0.0
        self.rad_level_sent = None
        self.in_safe = False
        self.open_box = None
        self.send_vitals()
        self.drop_loot()
        self.server.hunter_on_death(self, killer)
        self.server.broadcast(self.death_state_message(True))
        self.server.broadcast(self.rpc('Oxide.PlayerDeathHandler', 'RpcOnDeath', 0.0, killer,
                                       weapon, distance, 0, self.position, self.position))
        self.show_bags()
        LOG.info('DEATH netId=%s killer=%s weapon=%s', self.net_id, killer, weapon)

    def hit_player(self, victim, headshot=False, ranged=False, damage=None, force=False):
        if getattr(self, "_ac_kicked", False) or self._closing:
            return False
        if victim is self or victim.dead or not victim.spawned or victim.respawning or self.dead or victim.god_mode:
            return False
        # Reject stale/detached entities before resolving damage. A netId must
        # still refer to this exact live session, not a previously spawned clone.
        live = getattr(self.server, 'sessions', {})
        if (self not in live.values() or victim not in live.values()
                or self.net_id == victim.net_id
                or getattr(self, 'invisible', False) and not force
                or getattr(victim, 'invisible', False) and not force):
            return False
        if not force and (not all(math.isfinite(float(v)) for v in (*self.position, *victim.position))):
            return False
        # Always enforce physical visibility of ranged damage, even on HVH
        # and for privileged commands. Never trust a client-provided target ID.
        if ranged:
            eye = (self.position[0], self.position[1] + 1.6, self.position[2])
            target_point = (victim.position[0], victim.position[1] + (1.6 if headshot else 1.1), victim.position[2])
            if self.combat_wall_blocked(eye, target_point):
                self.combat_reject('shot_obstructed_player', getattr(victim, 'net_id', '?'))
                return False
        if force:       # /troll: no distance/cooldown exemption from physical LOS
            tool = self.selected_item()
            dist = math.dist(self.position, victim.position)
            if damage is None:
                low = tool.name.lower() if tool else ''
                damage = next((d for k, d in MELEE_DAMAGE if k in low), 6)
            if headshot:
                damage *= HEADSHOT_MULT
            final = damage * (1.0 - victim.equipment_defense() / 100.0)
            self.send(self.rpc('Oxide.PlayerManager', 'RpcOnHit', headshot))
            LOG.info('TROLL HIT attacker=%s victim=%s dist=%.0f final=%.1f', self.net_id, victim.net_id, dist, final)
            victim.take_damage(final, self.name, killer=self.name, exclude=self, weapon=tool.name if tool else 'fists',
                               distance=dist)
            return True
        # A short network jitter does not suppress hits. A fully stale attacker
        # still cannot attack using outdated server-side position forever.
        last_mv = getattr(self, '_mv_t', None)
        now_m = time.monotonic()
        stale_limit = max(LAG_STALE_SEC, 1.5)
        if now_m < getattr(self.server, 'stall_until', 0.0):
            # Tick overrun is the server's fault, not a client lag switch.
            stale_limit += 2.0
        if last_mv is not None and now_m - last_mv > stale_limit:
            return False
        if self.in_safe or victim.in_safe:
            LOG.info('PVP BLOCKED safezone attacker=%s victim=%s', self.net_id, victim.net_id)
            return False
        tool = self.selected_item()
        stats = self.server.gameplay.get('tools', {}).get(tool.name, {}) if tool else {}
        dist = math.dist(self.position, victim.position)
        now = time.monotonic()
        if not ranged:
            if dist > COMBAT_MELEE_PLAYER_REACH:
                LOG.debug('HIT REJECT distance player=%s victim=%s', self.net_id, victim.net_id)
                return False
            if now - self.last_player_hit < stats.get('cooldown', .6) * .9:
                return False
            self.last_player_hit = now
            if damage is None:
                damage = stats.get('pvp_damage', stats.get('damage'))
                if damage is None:
                    low = tool.name.lower() if tool else ''
                    damage = next((d for k, d in MELEE_DAMAGE if k in low), 6)
        else:
            if dist > MAX_PLAYER_SHOT_DISTANCE:
                LOG.debug('HIT REJECT range attacker=%s victim=%s dist=%.0f', self.net_id, victim.net_id, dist)
                return False
            # Ghost/stale snapshots cannot deal damage: ac_hit() already
            # requires a correlated server-owned ray and the real target id.
            # Comparing against a delayed _seen_pos is redundant and drops
            # legitimate distant hits under movement congestion.
            damage *= max(0.5, 1.0 - max(0.0, dist - 50.0) / 200.0)   # спад урона с дистанции
        if headshot:
            damage *= HEADSHOT_MULT
        defense = victim.equipment_defense()
        final = damage * (1.0 - defense / 100.0)
        self.send(self.rpc('Oxide.PlayerManager', 'RpcOnHit', headshot))
        LOG.debug('PVP HIT attacker=%s victim=%s base=%.1f headshot=%s armor=%.0f%% final=%.1f',
                 self.net_id, victim.net_id, damage, headshot, defense, final)
        victim.take_damage(final, self.name, killer=self.name, exclude=self, weapon=tool.name if tool else 'fists',
                           distance=dist)
        return True

    async def command(self, spec, values):
        method = spec['method']
        if method == 'CmdSay' and (self.respawning or self.dead):
            self._mv_t = None
        elif self.respawning:
            self._mv_t = None
            return
        elif self.dead and method not in DEAD_ALLOWED:
            self._mv_t = None
        if method == 'CmdSay':
            pass
        elif self.dead and method not in DEAD_ALLOWED:
            LOG.debug('DEAD ignore %s netId=%s', method, self.net_id)
            return
        if method not in ('CmdFixedMove', 'CmdSetLookAngle', 'CmdSay'):
            logged_values = ('[redacted]',) if method == 'CmdEnterLockCode' else values
            LOG.debug('CMD netId=%s %s args=%r', self.net_id, spec['class'] + '.' + method, logged_values)
            self.trace.append(f'CMD<< {spec["class"]}.{method} args={logged_values!r}')
        if method == 'CmdPlayerReady':
            if self._late_ready:        # клиент дозрел после таймерной инициализации - шлём всё заново
                self._late_ready = False
                self.initialized = False
            self.initialize()
        elif method == 'CmdBlueprintsRequest':
            self.send(self.rpc('PlayerBlueprints', 'RpcUpdateTechTree', sorted(self.blueprints)),
                      self.rpc('PlayerBlueprints', 'RpcSetPurchasedItems', self.server.all_purchased()))
        elif method == 'CmdCraftItem':
            low = str(values[0] or '').lower()
            if self.donate_denied(low, 'крафт'):
                return
            # Скинованные предметы из дампа крафтятся без проверки донатерского entitlement.
            if len(values) >= 3 and isinstance(values[2], int) and values[2] >= 0 and not self.can_use_skins:
                values = list(values)
                values[2] = -1               # скины крафтят только те, кому выдан /skins
                self.admin_say('Скины недоступны: крафт без скина')
            self.note_craft_skin(values)     # скин заказа -> результат крафта (даже если выдаёт crafting.py)
            if self.is_admin and self.instant_craft(values):
                return
            if self.fast_craft(values):         # CRAFT_SPEED: быстрые предметы выдаются сразу
                return
            self.crafting.enqueue(*values)
        elif method == 'CmdCancelCraftingItem':
            self.crafting.cancel(*values)
        elif method == 'CmdResearch':
            self.crafting.research(*values)
        elif method == 'CmdFixedMove':
            if getattr(self, '_ac_kicked', False):
                return
            move, = values
            # Oxide.MoveState : byte, verified against exported client enum.
            if move['state'] not in range(8):
                raise ProtocolError('invalid movement state')
            floats = (*move['position'], *move['direction'], *move['velocity'], move['yRotation'])
            if not all(math.isfinite(v) and abs(v) < 1e6 for v in floats):
                raise ProtocolError('invalid movement coordinates')

            if getattr(self,'in_vehicle',False):
                world=getattr(self.server,'world',None)
                vehicle=world.entities.get(getattr(self,'vehicle_id',None)) if world else None
                if vehicle is not None:
                    move=dict(move,position=tuple(vehicle.position),velocity=(0.,0.,0.))
            now = time.monotonic()              # анти-clumsy: любая пауза пакетов движения = лаг, урон блокируется
            self._mv_t = now
            server_stalled = now < getattr(self.server, 'stall_until', 0.0)
            self._ac_wall_reject = False
            self._ac_rollback_position = None
            from collision_v3 import player_ground_guard, player_static_guard
            if not (player_ground_guard(self, move, now, server_stalled) or
                    player_static_guard(self, move, now, server_stalled)):
                self.ac_move(move, now, server_stalled)
            if self._ac_wall_reject:
                if getattr(self, '_ac_kicked', False):
                    return
                move = self.correct_ac_move(move)
                if not getattr(self, '_ac_kicked', False) and now - getattr(self, '_ac_last_rollback_log', 0) > 2:
                    self._ac_last_rollback_log = now
                    LOG.warning('MOVE ROLLBACK wall/speed netId=%s', self.net_id)
                self.send(self.rpc('Oxide.CCDrivenController', 'RpcFixedMove', move))
            if not self._ac_wall_reject and not getattr(self, 'ac_self', False):
                move = self.admin_motion(move)  # /speed, /fly, /noclip
            else:
                self._motion = None

            self.position, self.move = move['position'], move
            self._combat_position_history.append((now, tuple(self.position)))
            self.combat_record_pose(now)
            if time.monotonic() - self.last_move_log > 2:
                if LOG.isEnabledFor(10):
                    LOG.debug('MOVE netId=%s state=%s position=%s', self.net_id, move['state'], tuple(round(v, 2) for v in self.position))
                self.last_move_log = time.monotonic()
            if now - getattr(self, '_hud_t', 0.0) >= 0.5:      # перебор всех шкафов - раз в 0.5 с, а не на каждый пакет движения
                self._hud_t = now
                self.cupboard_hud_tick()
            self.server.queue_movement(self, self.rpc('Oxide.CCDrivenController', 'RpcFixedMove', move))
        elif method == 'CmdSetLookAngle':
            angle = float(values[0])
            if not math.isfinite(angle):
                raise ProtocolError('invalid look angle')
            self.look_angle = round(angle, 1)
            self.combat_record_pose()
            now_look = time.monotonic()
            if now_look - getattr(self, '_last_relay_look', -100.0) >= 0.05:
                self._last_relay_look = now_look
                self.relay(self.rpc('Oxide.PlayerManager', 'RpcSetLookAngle', *values))
        elif method == 'CmdEquipItem':
            slot, = values
            if -1 <= slot < 6:
                self.equip(slot, echo=False)      # эхо клиенту вызывало бесконечное переключение слотов
        elif method == 'CmdDragItem':
            source, index, dest, dest_index = values
            if self.open_box is not None and self.drag_box(source, index, dest, dest_index):
                return
            a, b = self.slot_id(source, index), self.slot_id(dest, dest_index)
            if a == b or a not in self.slots:
                return
            first, second = self.slots.get(a), self.slots.get(b)
            if (30 <= a <= 33 or 30 <= b <= 33) and not (second and first.name == second.name):
                after = dict(self.slots)
                after.pop(a, None)
                after.pop(b, None)
                after[b] = first
                if second:
                    after[a] = second
                before_bad, after_bad = self.armor_violations(self.slots), self.armor_violations(after)
                if after_bad and after_bad >= before_bad:
                    self.update_slot(a)         # откатываем интерфейс клиента
                    self.update_slot(b)
                    self.admin_say('Хазмат - цельный костюм: надевается только один, в слот торса, '
                                   'и не сочетается с другой бронёй')
                    LOG.info('EQUIP REJECT netId=%s slots=%s->%s (хазмат/броня)', self.net_id, a, b)
                    return
            if second and first.name == second.name and first.skin == second.skin:
                limit = self.server.items.get(first.name, {}).get('stack', 1)
                count = min(first.amount, max(0, limit-second.amount))
                if count == 0:
                    return
                second.amount += count
                first.amount -= count
                if first.amount == 0:
                    del self.slots[a]
                self.update_slot(a)
                self.update_slot(b)
                return
            first, second = self.slots.pop(a, None), self.slots.pop(b, None)
            if first:
                self.slots[b] = first
            if second:
                self.slots[a] = second
            self.update_slot(a)
            self.update_slot(b)
            self.equip_visual()
        elif method == 'CmdDropItem':
            if self.open_box is not None and self.drop_from_box(*values):
                return
            slot = self.slot_id(*values)
            item = self.slots.pop(slot, None)
            if item and self.server.world:
                angle = math.radians(self.move['yRotation'] if self.move else 0)
                x,y,z = self.position
                self.server.world.drop(item, (x+math.sin(angle)*1.3, y+.2, z+math.cos(angle)*1.3))
            self.update_slot(slot)
            self.equip_visual()
            LOG.info('DROP netId=%s slot=%s', self.net_id, slot)
        elif method == 'CmdSplitItem':
            container, index, amount = values
            slot = self.slot_id(container, index)
            item = self.slots.get(slot)
            free = next((i for i in range(24) if i not in self.slots), None)
            if item and free is not None and 0 < amount < item.amount:
                item.amount -= amount
                self.slots[free] = replace(item, amount=amount)
                self.update_slot(slot)
                self.update_slot(free)
        elif method == 'CmdSay':
            text = (values[0] or '').strip()
            if not text.startswith('/'):
                # Keep ordinary punctuation and repeated messages. Unity rich
                # text delimiters become visible literals, not active markup.
                if not (text.isascii() and text.isprintable() and '<' not in text and '>' not in text):
                    text = clean_text(text.replace('<', '‹').replace('>', '›'))
                else:
                    text = text[:CHAT_MAX_CHARS]
                text = text.encode('utf-8')[:8000].decode('utf-8', errors='ignore')
            if text.startswith('/'):
                parts = text[1:].split()
                # Player commands must be dispatched before checking admin permissions.
                # A /tp request from a regular player is treated as /tpa.
                player_commands = {'kit', 'kits', 'tpa', 'tpaccept', 'opti', 'tgcode', 'claim'}
                cmd_name = parts[0].lower() if parts else ''
                if cmd_name in player_commands or (cmd_name == 'tp' and not self.is_admin):
                    LOG.info('PLAYER CMD chat netId=%s cmd=%s', self.net_id, cmd_name)
                    self.player_command(parts)
                elif (self.is_admin or (self.is_dev and cmd_name in {'acnormal', 'spawnbot', 'removebot'})
                      or (self.is_moderator and cmd_name in MODERATOR_COMMANDS)):
                    self.handle_chat_command(text[1:].split())
                else:
                    self.send(self.rpc('Oxide.PlayerManager', 'RpcSay', 'Server', 'Нет прав на команды'))
            else:
                if not text.strip():
                    LOG.info('CHAT DROP reason=%s netId=%s account=%s', 'empty', self.net_id, self.account)
                    return
                chat_started = time.perf_counter()
                # Moderation is a background snapshot; ordinary chat never
                # waits on SQLite, thread-pool jobs or a network request.
                muted, role = self.server.chat_state_cached(self.account)
                if muted is not None:
                    why, left = muted
                    LOG.info('CHAT DROP reason=%s netId=%s account=%s', 'muted', self.net_id, self.account)
                    self.send_chat(self.rpc('Oxide.PlayerManager', 'RpcSay', 'Server',
                        'Вы в муте ' + ('навсегда' if left is None else f'ещё {self.server.fmt_span(left)}') + f'. Причина: {why}'))
                    return
                if self._closing or self.writer.is_closing():
                    LOG.info('CHAT DROP reason=%s netId=%s account=%s', 'closing', self.net_id, self.account)
                    return
                if text in ('+', '-'):
                    try:
                        self.server.night_poll_vote(self, text)
                    except Exception:
                        pass
                dev = self.is_dev
                hidden = getattr(self, 'hide_dev', False)
                admin = (not getattr(self, 'ac_normal', False) and
                         (self.account in MEDIA_ADMIN_ACCOUNTS or role in ('admin', 'media') if role is not None else
                          (bool(self.admin) or 'admin' in str(self.tag or '').lower())))
                prefix = f'<color={DEV_COLOR}>[DEV]</color> ' if dev and not hidden else ''
                if role == 'media' and not admin:
                    prefix += f'<color={MEDIA_COLOR}>[{MEDIA_LABEL}]</color> '
                elif role == 'moderator':
                    prefix += f'<color={MODERATOR_COLOR}>[{MODERATOR_LABEL}]</color> '
                team = self.team
                if team:
                    prefix += f'<color={TEAM_COLOR}>[{team["name"]}]</color> '
                suffix = f' <color={ADMIN_COLOR}>[{self.tag_label}]</color>' if admin and not dev and not hidden else ''
                sender = f'{prefix}{self.name}{suffix}'
                colored_name = f'{prefix}<color={NICK_COLOR}>{self.name}</color>{suffix}'
                shown = f'{colored_name}: <color=#FFFFFF>{text}</color>' if CHAT_PREFIX else f'<color=#FFFFFF>{text}</color>'
                if globals().get('CHAT_PLAIN_TEXT'):
                    shown = f'{self.name}: {text}'
                import uuid as _uuid
                _cid = _uuid.uuid4().hex[:8]
                LOG.info('CHAT IN id=%s netId=%s len=%s hash=%s', _cid, self.net_id, len(text or ''),
                         zlib.crc32(text.encode('utf-8')))
                delivered, failed = self.server.broadcast_chat(sender, shown, _cid)
                elapsed_ms = (time.perf_counter() - chat_started) * 1000.0
                now_chat = time.monotonic()
                LOG.info('CHAT FLOW netId=%s accepted=%s failed=%s handler_ms=%.1f text_len=%s',
                         self.net_id, delivered, failed, elapsed_ms, len(text))
                if failed:
                    LOG.warning('CHAT sender=%s recipients=%s enqueue_errors=%s', self.net_id, delivered, failed)
        elif method == 'CmdSendCommand':
            command = str(values[0] or '').strip()
            # Some clients send slash commands through CmdSendCommand rather than CmdSay.
            # This channel must not silently discard legitimate player commands.
            player_parts = command.lstrip('/').split()
            if player_parts:
                c = player_parts[0].lower()
                if c in {'kit','kits','tpa','tpaccept','opti','tgcode','claim'} or (c == 'tp' and not self.is_admin):
                    LOG.info('PLAYER CMD console netId=%s cmd=%s', self.net_id, c)
                    self.player_command(player_parts)
                    return
            if command != 'respawn' and not self.is_admin:
                return
            if command == 'respawn':
                self.respawn(force=self.is_admin and not self.dead)
            elif command == 'starter':
                self.slots[24], self.slots[25] = Item('stone.hatchet', durability=128.0), Item('torch', durability=300.0)
                self.update_slot(24)
                self.update_slot(25)
            elif command == 'pos':
                self.send(self.rpc('Oxide.PlayerManager', 'RpcSendReply', str(self.position)))
            elif command in ('road', 'tree') and self.server.world:
                kind = 'barrel' if command == 'road' else 'tree'
                entities = [e for e in self.server.world.entities.values() if e.kind == kind and e.health > 0]
                if entities:
                    entity = min(entities, key=lambda e:math.dist(e.position, self.position))
                    x,y,z = entity.position
                    self.position = (x, self.server.world.terrain.height(x,z-2.3)+.4, z-2.3)
                    self.server.world.update_visibility(self)
                    self.send(self.rpc('Oxide.PlayerManager', 'RpcForcePosition', self.position))
            else:
                self.send(self.rpc('Oxide.PlayerManager', 'RpcSendReply', 'Commands: pos, starter, respawn, road, tree'))
        elif method == 'CmdSuicide':
            if not self.dead:
                if self.dev_immortal:
                    self.admin_say('DEV нельзя убить')
                    return
                self.die(self.name, 'suicide')
            else:
                # Кнопка "суицид" уже мёртвого игрока = возрождение
                self.respawn()
        elif method == 'CmdRespawn':
            self.respawn()
        elif method == 'CmdRespawnAt':
            bag = self.server.bags.get(values[0])
            if bag and bag[0] == self.account:
                self.respawn(at=bag[1])
            else:
                LOG.info('RESPAWN bag %s не найден или чужой, спавн по умолчанию', values[0])
                self.respawn()
        elif method in ('CmdExitVehicle', 'ExitVehicle', 'CmdDismountSeat', 'DismountSeat'):
            self.exit_vehicle()
        elif method == 'CmdSetAim':
            now_aim = time.monotonic()
            if now_aim - getattr(self, '_last_relay_aim', -100.0) >= 0.05:
                self._last_relay_aim = now_aim
                self.relay(self.rpc('PlayerWeapon', 'RpcSetAim', *values))
        elif method in ('CmdFireAnim', 'CmdVerifyHit'):
            now_anim = time.monotonic()
            if now_anim - getattr(self, '_combat_last_anim', -100.0) >= 0.085:
                self._combat_last_anim = now_anim
                self.relay(self.rpc('PlayerWeapon', 'RpcFireAnim'))
            held_item = self.selected_item()
            if held_item is not None and self.is_lock_item(held_item.name):
                LOG.info('LOCK swing method=%s args=%s', method, values)
                if method == 'CmdVerifyHit' and values[1]:
                    self.attach_lock_from_hand(values[2])
            elif method == 'CmdVerifyHit' and values[1]:
                self.melee_target(values[2], values[3])
        elif method == 'CmdCreateTeam':
            self.team_create(values[0])
        elif method == 'CmdInvitePlayer':
            self.team_invite(values[0])
        elif method == 'CmdInvitationAction':
            self.team_invitation(bool(values[0]))
        elif method == 'CmdKickTeamPlayer':
            self.team_kick(values[0])
        elif method == 'CmdLeaveTeam':
            self.server.team_leave(self.account)
        elif method == 'CmdTryReload':
            self.reload_weapon()
        elif method in ('CmdVerifyShot', 'CmdTryLaunch'):
            self.fire_weapon(method, values)
        elif method == 'CmdToolHit':
            self.melee_target(values[0])
        elif method == 'CmdHitFx':
            # The server owns replicated visual effects. In particular the HVH
            # instance never relays arbitrary client-controlled particle IDs.
            if os.environ.get('REVOKED_BLOCK_CLIENT_FX', '1') == '1':
                return
            if not self.combat_flood_ok('hitfx'):
                return
            fx_type, pos, rot, index = values
            if not all(math.isfinite(float(v)) for v in pos):
                return
            tool_fx = self.selected_item()
            max_fx_distance = MAX_PLAYER_SHOT_DISTANCE + 10.0 if tool_fx and self.mag_size(tool_fx.name) else 15.0
            if math.dist(self.position, pos) > max_fx_distance:
                self.combat_reject('hitfx_distance')
                return
            try:
                self.learn_wall_point(pos)      # пуля попала в стену/объект: запоминаем точку для ракет и C4
            except Exception:
                LOG.exception('WALL learn failed')
            # клиент-автор уже проиграл эффект сам; раньше его получал и обратно (звуки двоились) - шлём остальным
            self.relay(self.rpc('PlayerWeapon', 'RpcHitFx', fx_type, pos, rot, index))
        elif method == 'CmdInteract':
            if not self.interact(values[0]) and self.server.world:
                if not self.safe_world_pickup(values[0]):
                    entity = self.server.world.entities.get(values[0])
                    LOG.info('INTERACT unhandled target=%s kind=%s prefab=%s', values[0],
                             getattr(entity, 'kind', None), getattr(entity, 'prefab', None))
        elif method == 'CmdInteractComponent':
            self.interact(values[0], values[1])
        elif method in ('CmdTryRepair', 'CmdHammerHit'):
            self.repair_piece(values[0], method == 'CmdTryRepair')
        elif method in ('CmdKeylock', 'CmdEnterLockCode'):
            self.lock_command(method, values)
        elif method in ('CmdSwitchFire', 'CmdSwitchRecycler'):
            # A client must not operate a remote/blocked container by netId.
            if not values or self.box_access(values[0]) is not None or self.lock_denies(values[0]):
                return
            if method == 'CmdSwitchFire' and len(values) > 1:
                self.server.furnace_switch(values[0], bool(values[1]))
            elif method == 'CmdSwitchRecycler' and len(values) > 1:
                self.server.recycler_switch(values[0], bool(values[1]))
            self.interact(values[0])
        elif method == 'CmdStopLooting':
            closed, self.open_box = self.open_box, None
            if closed is not None:
                self.server.check_backpack(closed)
                self.cupboard_hud_tick()
        elif method == 'CmdOnLanded':
            speed = abs(float(values[0]))
            LOG.debug('LANDED netId=%s speed=%.2f safe=%.1f', self.net_id, speed, FALL_SAFE_SPEED)
            if speed > FALL_SAFE_SPEED and not (self.fly_mode or self.noclip_mode or self.god_mode
                                                or self.speed_multiplier != 1.0):
                self.take_damage((speed - FALL_SAFE_SPEED) * FALL_DAMAGE_MULT, 'fall', weapon='fall')
        elif method == 'CmdTryClearCupboard':
            target = values[0]
            accounts = self.server.cupboards.get(target)
            if (accounts is not None and self.box_access(target) is None
                    and (self.account in accounts or self.server.owners.get(target) == self.account)):
                self.server.cupboards[target] = set()
                self.cupboard_info(target)
                self.server.cupboard_update(target, False)
                self.cupboard_hud_tick()
        elif method == 'CmdConsumeItem':
            self.consume_item(*values)
        elif method == 'CmdBuyItem':
            # Клиент присылает (предмет, цена). Цена - за ПАЧКУ (например, 500 дерева), а не за штуку:
            # раньше выдавалась 1 штука. Размер пачки: 3-й аргумент команды (если клиент его шлёт),
            # иначе таблица SHOP_PACKS из config.py.
            item_name, price = str(values[0]), int(values[1])
            if price <= 0 or price > self.coins:          # цена 0 раньше проходила: предмет выдавался бесплатно
                self.admin_say('Недостаточно монет')
                self.send(self.rpc('Oxide.PlayerPurchases', 'TargetUpdateBalance', self.coins))
                return
            canon = self.server.canonical_item(item_name)
            if canon is None:
                self.admin_say('Предмет не найден')
                return
            if self.donate_denied(canon, 'купить'):
                self.send(self.rpc('Oxide.PlayerPurchases', 'TargetUpdateBalance', self.coins))
                return
            amount = 1
            if len(values) > 2 and isinstance(values[2], int) and not isinstance(values[2], bool) and values[2] > 0:
                amount = values[2]
            else:
                def _norm(n):
                    n = str(n).lower().replace('_', '.').replace(' ', '.')
                    return n[:-1] if n.endswith('s') else n
                alias = {'log': 'wood', 'wood': 'wood'}
                packs = {_norm(k): v for k, v in SHOP_PACKS.items()}
                packs.update({_norm(alias[k]): v for k, v in SHOP_PACKS.items() if k in alias})
                amount = int(packs.get(_norm(canon), packs.get(_norm(item_name), 1)))
            amount = max(1, min(amount, 1_000_000))
            probe = Item(canon, amount=amount)
            stack = self.server.items.get(canon, {}).get('stack', 1) or 1
            free = sum(stack - h.amount for h in (self.slots.get(i) for i in range(30))
                       if h and h.name == canon and h.skin == probe.skin and h.amount < stack)
            free += sum(stack for i in range(30) if i not in self.slots)
            if free < amount:           # всё или ничего: частичная выдача за полную цену - обман игрока
                self.admin_say('Нет места в инвентаре')
                self.send(self.rpc('Oxide.PlayerPurchases', 'TargetUpdateBalance', self.coins))
                return
            left = self.give_item(Item(canon, amount=amount))
            if left:
                self.server.world.drop(Item(canon, amount=left), (self.position[0], self.position[1] + 0.5, self.position[2]))
            self.coins -= price
            LOG.info('SHOP netId=%s item=%s amount=%s price=%s coins=%s', self.net_id, canon, amount, price, self.coins)
            self.send(self.rpc('Oxide.PlayerPurchases', 'TargetUpdateBalance', self.coins))
        elif method == 'CmdSendInfo':
            LOG.info('SENDINFO netId=%s category=%s info=%r', self.net_id, values[0], values[1])
        else:
            LOG.info('UNIMPLEMENTED %s args=%r', spec['class'] + '.' + method, values)

    # ------------------------------------------------------------------
    # Постройки: PlayerBuilder (CmdBuildObject и др.)
    # ------------------------------------------------------------------
