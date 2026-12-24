import asyncio
import time
from boot import *
from boot import _optional_module, _StubCrafting, _StubStore, _HERE_DIR
import config
from config import *


class SessPart3:
    def parse_build_payload(self, payload, layout='compressed'):
        """Разбор CmdBuildObject(Bool, Int, Vector3, Quaternion, UInt, Int)."""
        reader = Reader(payload)
        if layout == 'compressed':
            reader.unpack('?')
            reader.integer()
            position = reader.unpack('3f')
            rotation = reader.unpack('4f')
            target = reader.uint()
            reader.integer()
        else:
            reader.unpack('?')
            reader.unpack('i')
            position = reader.unpack('3f')
            rotation = reader.unpack('4f')
            target, = reader.unpack('I')
            reader.unpack('i')
        if not all(math.isfinite(v) and abs(v) < 100000 for v in position):
            raise ProtocolError('bad build position')
        yaw = math.degrees(2 * math.atan2(rotation[1], rotation[3])) \
            if any(abs(v) > 1e-6 for v in rotation) else 0.0
        norm = math.sqrt(sum(v * v for v in rotation))
        self._build_rot = tuple(v / norm for v in rotation) if norm > 1e-6 and all(math.isfinite(v) for v in rotation) else None
        return tuple(position), yaw, target

    def find_piece(self, world, key):
        norm = lambda t: t.lower().replace('.', '_').replace('-', '_')
        key = norm(key).replace('wooden', 'wood').replace('_item', '')
        pieces = sorted(world.pieces)
        for cand in (key, key + '_wood'):
            hit = next((p for p in pieces if norm(p).endswith('/' + cand + '_prefab')), None)
            if hit:
                return hit
        skip = {'wood', 'stone', 'metal', 'armored', 'tier', 'item', 'prefab'}
        tokens = [t for t in key.split('_') if t and t not in skip]
        if not tokens:
            return None
        syn = {'floor': ('floor', 'ceiling'), 'ceiling': ('floor', 'ceiling')}
        triangle = 'triang' in key

        def fits(p):
            name = norm(p).split('/')[-1].replace('_prefab', '')
            if ('triang' in name) != triangle:   # треугольник и квадрат не путаем
                return False
            words = set(name.split('_'))
            return all(any(alt in words or (len(alt) > 2 and alt in name) for alt in syn.get(t, (t,)))
                       for t in tokens)
        found = [p for p in pieces if fits(p)]
        if not found:
            return None
        return min(found, key=lambda p: ('/construction/' not in p.lower(), 'wood' not in norm(p), len(p)))

    def find_deployable(self, world, name):
        norm = lambda s: ''.join(c for c in s.lower() if c.isalnum())
        key = norm(name)
        bases = [(p, norm(p.split('/')[-1].replace('.prefab', ''))) for p in sorted(world.pieces)]
        bases = [(p, b) for p, b in bases if not any(w in b for w in ('garland', 'christmas', 'xmas', 'string'))]
        if 'ceiling' in key and 'light' in key:       # потолочная лампа, а не гирлянда
            cl = [p for p, b in bases if 'ceiling' in b and 'light' in b and not any(x in b for x in ('icon', 'pickup'))]
            if cl:
                return min(cl, key=lambda p: ('deploy' not in p.lower(), len(p)))
        for p, base in bases:
            if base == key:
                return p
        for p, base in bases:
            if len(base) >= 5 and (base in key or key in base):
                return p
        # лампа: предмет и префаб могут называться по-разному (lamp / lantern / light / lamp_deployed)
        for word in ('lamp', 'lantern', 'light'):
            if word in key:
                alts = [p for p, base in bases if any(w in base for w in ('lamp', 'lantern', 'light'))
                        and not any(b in base for b in ('icon', 'pickup', 'effect', 'fx', 'flash', 'torch'))]
                if alts:
                    return min(alts, key=lambda p: ('deploy' not in p.lower(), len(p)))
        LOG.info('DEPLOYABLE not found for %r; candidates: %s', name,
                 [b for _, b in bases if key[:4] in b][:20])
        return None

    def resolve_piece(self, world, arg, held):
        """Какую деталь строить. Приоритет: /piece, build_map.json, индекс в списке построек,
        предмет в руках, фундамент."""
        construction = [p for p in list(world.pieces) if '/construction/' in p]
        names = []
        if self.build_piece:
            names.append(self.build_piece)
        mapped = self.server.build_map.get(str(arg))
        if mapped:
            names.append(mapped)
        for name in names:
            prefab = self.find_piece(world, name)
            if prefab:
                return prefab
        guess = DEFAULT_ARG_MAP.get(arg)
        prefab = guess and self.find_piece(world, guess)
        if prefab:
            return prefab
        prefab = held and self.find_piece(world, held)
        return (prefab or self.find_piece(world, 'foundation')
                or next(iter(construction), None) or next(iter(world.pieces), None))

    @staticmethod
    def piece_kind(low):
        if low.startswith('foundation') and 'triangle' not in low:
            return 'foundation'
        if low.startswith(('floor', 'ceiling')) and 'triangle' not in low:
            return 'floor'
        if low.startswith(('wall', 'doorway', 'window')):
            return 'wall'
        return 'other'

    def place_piece(self, prefab, position, yaw, deployable=False, target=0, rot=None, skin=-1):
        """Ставит деталь по данным клиента (позиция/поворот/сокет уже привязаны на клиенте)."""
        world = self.server.world
        say = self.admin_say
        built = self.server.built
        low = prefab.lower().split('/')[-1].replace('.prefab', '')
        kind = 'deployable' if deployable else self.piece_kind(low)
        position = tuple(position)
        terrain = getattr(world, 'terrain', None)
        if deployable and terrain is not None:   # C4/ящики не должны уходить под землю
            ground = terrain.height(position[0], position[2])
            # обычные предметы ставим ровно туда, где был зелёный призрак (лишь сильно утонувшие поднимаем)
            lift = 0.1 if any(k in low for k in ('copter', 'buggy', 'vehicle', 'heli')) else -0.25   # у транспорта есть Rigidbody: падение с 1 м его ломало
            if position[1] < ground + lift:
                position = (position[0], ground + lift, position[2])

        if not deployable:   # привилегия строительства: чужой шкаф рядом
            for cid, accounts in self.server.cupboards.items():
                cupboard = world.entities.get(cid)
                if (cupboard and accounts and self.account not in accounts
                        and math.dist(cupboard.position, position) < CUPBOARD_RADIUS):
                    say('Рядом чужой шкаф: строить нельзя')
                    return None
        if any(b['prefab'] == prefab and math.dist(b['pos'], position) < 0.3 for b in built):
            return None                # клиент повторяет команду, пока не увидит деталь
        # ground=False: деталь сразу создаётся на высоте клиента. Раньше world.place ставил её по рельефу,
        # а refresh_entity пересоздавал тем же netId - клиент оставлял первую копию (неработающий клон двери)
        vehicle = deployable and any(k in low for k in ('copter', 'buggy', 'heli', 'vehicle'))
        rot = rot if (deployable and rot and not vehicle) else None   # транспорт ставим ровно, без наклона клиента
        pre_id = world.next_id
        if skin >= 0:        # скин и префаб должны быть известны уже в момент первого SpawnMessage
            self.server.piece_skins[pre_id] = skin
            self.server.piece_info[pre_id] = prefab
        try:
            if vehicle:        # как при загрузке из сохранения (там коптер не пропадает): высота по рельефу
                entity = world.place(prefab, position, yaw)
            else:
                entity = world.place(prefab, position, yaw, ground=False, rot=rot)
        except TypeError:
            entity = world.place(prefab, position, yaw)
        if entity is None or entity.net_id != pre_id:
            if skin >= 0:
                self.server.piece_skins.pop(pre_id, None)
                self.server.piece_info.pop(pre_id, None)
        if entity is None:
            say(f'Не удалось поставить {prefab}')
            return None
        # world.place сам выбирает высоту по рельефу и топит фундамент - возвращаем высоту клиента
        placed_y = entity.position[1]
        if abs(placed_y - position[1]) > 0.02 and not vehicle:
            try:
                entity.position = position
            except (AttributeError, TypeError):
                LOG.warning('Не удалось поправить высоту детали: entity.position только для чтения')
            else:
                LOG.info('PLACE y fixed %.2f -> %.2f', placed_y, position[1])
                self.server.refresh_entity(entity)
        built.append({'prefab': prefab, 'kind': kind, 'pos': position, 'yaw': yaw,
                      'id': entity.net_id, 'dy': 0.0, 'rot': rot})
        self.server.piece_info[entity.net_id] = prefab
        self.server.owners[entity.net_id] = self.account
        self.server.__dict__.setdefault('placed_at', {})[entity.net_id] = time.time()
        if any(k in low for k in ('turret', 'quarry', 'buggy', 'copter')):
            LOG.info('COMPONENTS %s: %s', low, (world.pieces.get(prefab) or {}).get('components'))
        self.server.piece_hp_entry(entity.net_id)
        if vehicle:     # как при загрузке мира: через секунду пересоздаём у клиентов, когда Rigidbody уже стоит на земле
            world.update_visibility(self)
            LOG.info('VEHICLE placed netId=%s prefab=%s pos=%s visible_to_player=%s dist=%.1f', entity.net_id, prefab,
                     tuple(round(v, 1) for v in entity.position), entity.net_id in self.visible,
                     math.dist(self.position, entity.position))
            # пересоздание у клиента убрано: оно оставляло у клиента битую копию (техника не ехала/не летала, тряслась)
        if 'cupboard' in low:
            self.server.cupboards[entity.net_id] = {self.account}   # без постоянной плашки у клиента
        LOG.info('PLACE %s kind=%s position=%s yaw=%.1f target=%s netId=%s', low, kind,
                 tuple(round(v, 2) for v in position), yaw, target, entity.net_id)
        return entity

    def builder_command(self, function, payload):
        """Обработка команд PlayerBuilder: постройка, снос, апгрейд, снятие."""
        world = self.server.world
        say = self.admin_say
        LOG.info('BUILDER netId=%s hash=%s bytes=%s', self.net_id, function, len(payload))
        if not world:
            say('Постройки недоступны: нет world.py / resource_world.json')
            return
        _world = _optional_module('world')
        placeable = getattr(_world, 'PLACEABLE', {}) if _world else {}

        # Короткие команды (хеши 29902/29351/29496 и т.п.): varuint netId детали.
        # Что именно они делают, неизвестно, поэтому ничего не удаляем - только показываем HP.
        if len(payload) <= 4:
            target = Reader(payload).uint() if payload else 0
            entity = self.struct_target(target)
            action = self.server.builder_actions.get(function)
            held_item = self.selected_item()
            if (action is None and held_item is not None and self.is_lock_item(held_item.name)
                    and self.lockable_text(target) is not None):
                # неизвестная короткая команда с замком в руках по двери/ящику = "поставить замок"
                action = 'lock'
                self.server.learn_builder_action(function, 'lock')
            action = action or 'info'
            LOG.info('BUILDER short cmd hash=%s action=%s target=%s found=%s', function, action, target,
                     entity is not None)
            if entity is None:
                return
            if action == 'upgrade':
                self.upgrade_target(target)
            elif action == 'lock':
                if target in self.server.locks:
                    say('На этом объекте уже стоит замок')
                elif not self.attach_lock_from_hand(target, anywhere=True):
                    say('Не удалось поставить замок: подойдите ближе и держите замок в руке')
            elif action == 'repair':
                self.repair_piece(target, True)
            elif action == 'remove':
                self.remove_target(target)
            elif action == 'pickup':
                self.pickup_target(target)
            else:
                self.say_piece_hp(target)
            return

        # CmdBuildObject: позиция + поворот
        item = self.slots.get(24 + self.selected) if self.selected >= 0 else None
        name = item.name if item else ''
        piece_arg = -1
        try:
            arg_reader = Reader(payload)
            arg_reader.unpack('?')
            piece_arg = arg_reader.integer()
        except (struct.error, ProtocolError, IndexError):
            pass
        if self.is_lock_item(name):
            lock_pos, lock_target = self.position, 0
            for layout in ('compressed', 'fixed'):
                try:
                    lock_pos, _yaw, lock_target = self.parse_build_payload(payload, layout)
                    break
                except (ProtocolError, struct.error, IndexError):
                    continue
            if self.place_lock(name, tuple(lock_pos), lock_target):
                item = self.slots.get(24 + self.selected)
                if item is not None:
                    item.amount -= 1
                    if item.amount <= 0:
                        self.slots.pop(24 + self.selected, None)
                    self.update_slot(24 + self.selected)
                    self.equip_visual()
            return
        if any(k in (name or '').lower() for k in BANNED_DEPLOY):
            say('Гантрапы и турели ставить запрещено')
            return
        prefab = placeable.get(name)
        deployable = prefab is not None
        is_c4 = 'explosive' in name.lower() or 'c4' in name.lower()
        if prefab is None and is_c4:
            prefab = self.server.explosive_prefab()
            deployable = prefab is not None
            if prefab is None:
                say('C4: в entity_manifest.json нет префаба взрывчатки (explosive/c4)')
                LOG.info('C4 prefab not found for item=%r', name)
                return
        if prefab is None and name and not name.startswith('building.'):
            prefab = self.find_deployable(world, name)
            deployable = prefab is not None
            LOG.info('DEPLOYABLE lookup item=%r -> %s', name, prefab)
            if prefab is None:
                say(f'Нет префаба для предмета "{name}" в entity_manifest.json, не ставлю')
                return
        if prefab is None:
            prefab = self.resolve_piece(world, piece_arg, name)
        LOG.info('BUILD request held=%r piece_arg=%s -> %s', name, piece_arg, prefab)
        if prefab is None:
            say('В entity_manifest.json нет ни одной постройки')
            return
        if self.donate_denied(name, 'ставить') or self.donate_denied(prefab.split('/')[-1], 'ставить'):
            return

        position = None
        yaw = 0.0
        target = 0
        self._build_rot = None
        for layout in ('compressed', 'fixed'):
            try:
                position, yaw, target = self.parse_build_payload(payload, layout)
                break
            except (ProtocolError, struct.error, IndexError):
                position = None
        if position is None:
            position = self.position
        if math.dist(self.position, position) > 12:
            position = self.position

        cost = None if (deployable or BUILD_FREE) else self.build_cost(prefab)
        if cost:
            ok, msg = self.pay_cost(cost, 'постройки', dry=True)
            if not ok:
                say(msg)
                return
        entity = self.place_piece(prefab, position, yaw, deployable, target, rot=getattr(self, '_build_rot', None),
                                  skin=item.skin if (item is not None and item.skin >= 0 and self.can_use_skins) else -1)
        if entity is None:
            return
        if cost:
            self.pay_cost(cost, 'постройки')
        LOG.info('SKIN check item=%s skin=%s entity=%s', name, getattr(item, 'skin', None), entity.net_id)
        if item is not None and item.skin >= 0 and self.can_use_skins:
            self.server.piece_skins[entity.net_id] = item.skin
            self.server.sync_piece_hp(entity.net_id)
            LOG.info('SKIN placed netId=%s item=%s skin=%s prefab=%s components=%s piece_comp=%s', entity.net_id, name,
                     item.skin, prefab, (world.pieces.get(prefab) or {}).get('components'),
                     self.server.piece_comp_index(entity.net_id))
            loop = asyncio.get_running_loop()
            for delay in (0.4, 1.5):         # деталь появляется у клиента не мгновенно: скин шлём ещё раз
                loop.call_later(delay, self.server.sync_piece_hp, entity.net_id)
        if item is not None and item.durability > 1.0 and any(k in (name or '').lower() for k, _ in DEPLOY_DURABILITY):
            ent = self.server.piece_hp_entry(entity.net_id)
            ent[0] = min(ent[1], float(item.durability))
            self.server.sync_piece_hp(entity.net_id)
        low_name = (name or '').lower()
        if 'sleep' in low_name or 'sleep' in prefab.lower():
            self.server.bags[entity.net_id] = (
                self.account, (entity.position[0], entity.position[1] + 0.3, entity.position[2]))
            LOG.info('BAG placed netId=%s owner=%s', entity.net_id, self.account)
        if is_c4:
            asyncio.get_running_loop().call_later(C4_FUSE, self.c4_boom, entity)
            say(f'C4 взорвётся через {C4_FUSE:.0f} с')
        if item is not None and (name in placeable or deployable):
            item.amount -= 1
            if item.amount <= 0:
                self.slots.pop(24 + self.selected, None)
            self.update_slot(24 + self.selected)
            self.equip_visual()
        say(f'Поставлено: {name or prefab.split("/")[-1].replace(".prefab", "")} (netId={entity.net_id})')
        LOG.info('BUILD netId=%s prefab=%s position=%s yaw=%.1f',
                 self.net_id, prefab, entity.position, yaw)

    # ------------------------------------------------------------------
    # Админ-команды чата
    # ------------------------------------------------------------------
    def admin_say(self, text):
        if not getattr(self, '_in_chat_cmd', False) and any(k in text.lower() for k in HIDDEN_CHAT_KEYS):
            return                      # сообщения про постройки, замки и коды в чат не пишем
        if not (self.is_admin or self.is_moderator) and any(m in text.lower() for m in DIAG_MARKERS):
            return                      # отладочные сообщения - только админам
        self.send(self.rpc('Oxide.PlayerManager', 'RpcSay', 'Server', text))

    @property
    def can_use_skins(self):
        return True  # All players can use skins

    def find_player(self, token):
        """Поиск игрока по имени или netId."""
        token_l = token.lower()
        if token.isdigit():
            s = self.server.sessions.get(int(token))
            if s:
                return s
        matches = [s for s in self.server.sessions.values()
                   if s.spawned and (token_l in s.name.lower() or token_l in s.account.lower())]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ProtocolError(f'несколько игроков по "{token}"')
        raise ProtocolError(f'игрок "{token}" не найден')

    def relay(self, raw):
        """Рассылка событий этого игрока остальным; невидимка ничего не рассылает."""
        if not self.invisible:
            self.server.broadcast_near(raw, self.position, exclude=self, source_id=self.net_id)

    def set_invisible(self, value):
        """/invis: убирает игрока у остальных клиентов (и возвращает обратно)."""
        if value == self.invisible:
            return
        self.invisible = value
        if not self.spawned or self.respawning:
            return
        for other in list(self.server.sessions.values()):
            if other is self or not other.spawned or other.respawning:
                continue
            if value:
                other.send(message('Mirror.ObjectDestroyMessage', varuint(self.net_id)))
            else:
                other.send(message('Mirror.ObjectSpawnStartedMessage'), self.spawn_message(other),
                           message('Mirror.ObjectSpawnFinishedMessage'))
        LOG.info('ADMIN INVIS netId=%s state=%s', self.net_id, value)

    def admin_motion(self, move):
        """/speed, /fly, /noclip. Клиент сам считает свою позицию, а сервер лишь пересылает её другим,
        поэтому множитель в пакете ничего не менял. Сервер ведёт «виртуальную» позицию: она растёт по
        скорости из пакета (позиция клиента от неё не зависит, иначе запоздавшая принудительная позиция
        выглядит как скачок и игрока откатывает назад) и подтягивает клиента через RpcForcePosition."""
        fly = self.fly_mode or self.noclip_mode
        mult = self.speed_multiplier
        if fly:
            return self.fly_motion(move)
        if mult == 1.0 and not fly:
            self._motion = None
            return move
        now = time.monotonic()
        cur = tuple(move['position'])
        m = self._motion
        if m is None:
            self._motion = {'virt': cur, 'time': now, 'sent': 0.0}
            return move
        dt = min(max(now - m['time'], 0.0), 0.2)
        m['time'] = now
        virt = m['virt']
        if math.dist(cur, virt) > ADMIN_MOTION_RESET:     # телепорт/респавн/клиент не принял позицию
            virt = cur
        terrain = getattr(self.server.world, 'terrain', None) if self.server.world else None
        vel, dirn = move['velocity'], move['direction']
        yaw = math.radians(move['yRotation'])
        sy, cy = math.sin(yaw), math.cos(yaw)
        # Горизонтальное намерение: скорость клиента (мировая); если её нет (клиент стоит/завис из-за
        # принудительной позиции) - стик из direction (локальные X=вбок, Z=вперёд), повёрнутый по yaw.
        ix, iz = vel[0], vel[2]
        if math.hypot(ix, iz) < 0.3 and math.hypot(dirn[0], dirn[2]) > 0.05:
            ix = dirn[0] * cy + dirn[2] * sy
            iz = -dirn[0] * sy + dirn[2] * cy
            ix *= WALK_SPEED_GUESS
            iz *= WALK_SPEED_GUESS
        hx, hz = ix * dt * mult, iz * dt * mult
        vx, vz = virt[0] + hx, virt[2] + hz
        if fly:
            # Полёт туда, куда смотришь: стик вперёд/назад двигает по 3D-вектору взгляда (вверх при взгляде
            # вверх), стик вбок - по горизонтали. Скорость как у спидхака (mult).
            fwd_d = hx * sy + hz * cy                    # путь вперёд/назад по стику
            side_d = hx * cy - hz * sy                   # путь вбок
            pitch = ((self.look_angle or 0.0) + 180.0) % 360.0 - 180.0
            up = math.radians(max(-89.0, min(89.0, pitch if AIM_PITCH_UP_POSITIVE else -pitch)))
            vx = virt[0] + fwd_d * math.cos(up) * sy + side_d * cy
            vz = virt[2] + fwd_d * math.cos(up) * cy - side_d * sy
            vy = virt[1] + fwd_d * math.sin(up)
            if self.fly_mode and not self.noclip_mode and terrain is not None:
                vy = max(vy, terrain.height(vx, vz) + 0.3)       # /fly не уходит под землю, /noclip - может
        else:
            # /speed: клиент не знает о смещении, поэтому высоту берём по рельефу в новой точке, иначе
            # игрока затаскивает в текстуру/под карту. На постройке/в прыжке оставляем высоту клиента.
            vy = cur[1]
            if terrain is not None:
                ground_here = terrain.height(cur[0], cur[2])
                ground_new = terrain.height(vx, vz)
                if cur[1] <= ground_here + 1.5:           # стоит на земле
                    vy = ground_new + 0.05
                else:
                    vy = max(cur[1], ground_new + 0.05)
        virt = (vx, vy, vz)
        m['virt'] = virt
        if math.dist(cur, virt) > (0.02 if fly else 0.3) and now - m['sent'] >= (0.0 if fly else 0.04):
            self.send(self.rpc('Oxide.PlayerManager', 'RpcForcePosition', virt))
            m['sent'] = now
        if LOG.isEnabledFor(logging.DEBUG) and fly and m.get('dbg', 0) < 15 and (abs(ix) + abs(iz)) > 0.1:
            m['dbg'] = m.get('dbg', 0) + 1
            LOG.debug('FLYDBG vel=%s dir=%s yaw=%.1f look=%s', tuple(round(v, 2) for v in vel),
                     tuple(round(v, 2) for v in dirn), move['yRotation'], self.look_angle)
        return self._moved(move, virt, mult)

    def fly_motion(self, move):
        """/fly и /noclip. Сервер ведёт позицию полёта сам и на каждый пакет возвращает клиента в неё.
        Намерение берётся ТОЛЬКО из ввода игрока (стик direction: X=вбок, Z=вперёд; нет ввода - зависаем на месте),
        а не из смещения позиции в пакетах: раньше смещение содержало наши же толчки, и полёт «залипал» в одну сторону.
        Вперёд/назад летим по вектору взгляда (вверх при взгляде вверх), вбок - по горизонтали.
        Телепортов вниз нет: виртуальная позиция сбрасывается к клиентской только при настоящем телепорте
        (горизонтально дальше ADMIN_MOTION_RESET), а падение клиента под гравитацией компенсируется подъёмом."""
        now = time.monotonic()
        cur = tuple(move['position'])
        m = self._motion
        if m is None or m.get('kind') != 'fly2':
            self._motion = {'kind': 'fly2', 'virt': cur, 'time': now}
            return move
        dt = min(max(now - m['time'], 0.005), 0.1)
        m['time'] = now
        virt = m['virt']
        if math.hypot(cur[0] - virt[0], cur[2] - virt[2]) > ADMIN_MOTION_RESET:   # телепорт/респавн: берём позицию клиента
            virt = cur
        dirn = move['direction']
        sx, sz = float(dirn[0]), float(dirn[2])
        mag = math.hypot(sx, sz)
        dx = dy = dz = 0.0
        if mag > 0.1:                                          # мёртвая зона стика
            sx, sz = sx / max(mag, 1.0), sz / max(mag, 1.0)    # не быстрее полной скорости по диагонали
            yaw = math.radians(move['yRotation'])
            sy, cy = math.sin(yaw), math.cos(yaw)
            pitch = ((self.look_angle or 0.0) + 180.0) % 360.0 - 180.0
            up = math.radians(max(-89.0, min(89.0, pitch if AIM_PITCH_UP_POSITIVE else -pitch)))
            dist = FLY_SPEED * max(0.1, self.speed_multiplier) * dt
            fwd, side = sz * dist, sx * dist
            dx = fwd * math.cos(up) * sy + side * cy
            dz = fwd * math.cos(up) * cy - side * sy
            dy = fwd * math.sin(up)
        vx, vy, vz = virt[0] + dx, virt[1] + dy, virt[2] + dz
        terrain = getattr(self.server.world, 'terrain', None) if self.server.world else None
        if self.fly_mode and not self.noclip_mode and terrain is not None:
            vy = max(vy, terrain.height(vx, vz) + 0.3)       # /fly не уходит под землю, /noclip - может
        virt = (vx, vy, vz)
        m['virt'] = virt
        # Клиент продолжает падать под своей гравитацией, а телепорт его скорость не обнуляет: заранее поднимаем
        # выставляемую позицию на его следующий шаг вниз, чтобы после шага он оказался в virt (иначе «тянет вниз»).
        lift = min(6.0, max(0.0, -float(move['velocity'][1]) * dt))
        self.send(self.rpc('Oxide.PlayerManager', 'RpcForcePosition', (vx, vy + lift, vz)))
        m['dbg'] = m.get('dbg', 0) + 1
        if LOG.isEnabledFor(logging.DEBUG) and (m['dbg'] <= 30 or m['dbg'] % 300 == 0):
            LOG.debug('FLYDBG n=%s dt=%.3f cur=%s virt=%s stick=(%.2f,%.2f) vel=%s state=%s lift=%.2f', m['dbg'], dt,
                     tuple(round(c, 2) for c in cur), tuple(round(c, 2) for c in virt), float(dirn[0]), float(dirn[2]),
                     tuple(round(c, 1) for c in move['velocity']), move['state'], lift)
        return dict(move, position=virt, velocity=(dx / dt, dy / dt, dz / dt))

    @staticmethod
    def _moved(move, position, mult):
        vel = move['velocity']
        return dict(move, position=tuple(position), velocity=(vel[0] * mult, vel[1], vel[2] * mult))

    def handle_chat_command(self, parts):
        self._in_chat_cmd = True        # ответы на админ-команды показываем всегда
        try:
            self._handle_chat_command(parts)
        finally:
            self._in_chat_cmd = False

    def set_ac_normal(self, enabled):
        """Temporarily play as a normal player, without deleting admin identity.

        In particular this removes flying, noclip, speed, immortality, admin
        combat exemptions and privileges. The same server checks apply to
        genuine players and to the test session. Mode is session-local.
        """
        enabled = bool(enabled)
        if self.account and self.is_dev:
            active = self.server.__dict__.setdefault('_acnormal_accounts', set())
            (active.add if enabled else active.discard)(self.account)
        if enabled == bool(getattr(self, 'ac_normal', False)):
            return
        if enabled:
            self._ac_normal_restore = dict(
                fly=bool(self.fly_mode), noclip=bool(self.noclip_mode),
                speed=float(self.speed_multiplier), god=bool(self.__dict__.get('_god_mode')),
                mortal=self.__dict__.get('_dev_mortal'), ac_self=bool(getattr(self, 'ac_self', False)))
            self.ac_normal = True
            self.ac_self = True
            self.fly_mode = self.noclip_mode = False
            self.speed_multiplier = 1.0
            self.god_mode = False
            self.__dict__['_dev_mortal'] = True
        else:
            old = self.__dict__.pop('_ac_normal_restore', {})
            self.ac_normal = False
            self.ac_self = bool(old.get('ac_self', False))
            self.fly_mode = bool(old.get('fly', False))
            self.noclip_mode = bool(old.get('noclip', False))
            self.speed_multiplier = float(old.get('speed', 1.0))
            self.god_mode = bool(old.get('god', False))
            if old.get('mortal') is None:
                self.__dict__.pop('_dev_mortal', None)
            else:
                self.__dict__['_dev_mortal'] = old['mortal']
        # Clear old movement/violation history so mode transition itself cannot
        # be misidentified as a teleport or result in an old strike being reused.
        self._motion = self._ac_prev = None
        self._ac_wall_reject = False
        self._ac_rollback_position = None
        self._ac_safe_position = tuple(self.position)
        self._ac_speed_anchor = tuple(self.position)
        self._ac_win = [0.0, 0.0]
        self._ac_grace = 0.0
        self._ac_rise = self._ac_climb = 0.0
        self._ac_air = None
        self._ac_strikes = {}
        self._ac_kicked = False
        try:
            self.send(self.rpc('Oxide.PlayerManager', 'RpcForcePosition', tuple(self.position)))
            self.refresh_name()
        except (AttributeError, RuntimeError):
            pass

    def _handle_chat_command(self, parts):
        cmd = parts[0].lower() if parts else ''
        args = parts[1:]
        say = self.admin_say
        # Only DEV can exit test mode. The remaining admin commands are unavailable
        # while /acnormal is active (except isolated test-bot diagnostics).
        if not self.is_admin and not (self.is_dev and cmd in {'acnormal','spawnbot','removebot','botarmor'}
                                      and (getattr(self, 'ac_normal', False) or cmd == 'acnormal')):
            if not (self.is_moderator and cmd in MODERATOR_COMMANDS):
                say('Нет прав на команды')
                return
            if cmd in ('help', 'команды'):
                say('Команды: ' + ', '.join('/' + c for c in MODERATOR_COMMANDS if c != 'команды'))
                return
        if cmd not in ADMIN_COMMANDS and cmd != 'botarmor':
            say('Команды: ' + ', '.join('/' + c for c in ADMIN_COMMANDS_HELP))
            return
        try:
            if cmd in ('help', 'команды'):
                say('Команды: ' + ', '.join('/' + c for c in ADMIN_COMMANDS_HELP))
            elif cmd == 'spawnbot':
                if not self.is_dev:
                    raise ProtocolError('только DEV')
                from test_bot import spawn_test_bot
                hp = float(args[0]) if args else 100.0
                if not math.isfinite(hp) or not 1 <= hp <= 100000:
                    raise ProtocolError('HP 1–100000')
                bot = spawn_test_bot(self, hp)
                say(f'TestBot создан рядом: netId={bot.net_id}, HP={bot.health:g}')
            elif cmd == 'botarmor':
                if not self.is_dev:
                    raise ProtocolError('только DEV')
                bots = [b for b in set(self.server.sessions.values())
                        if getattr(b, 'is_test_bot', False) and b._owner_account == self.account]
                if not bots:
                    say('Сначала /spawnbot 500')
                else:
                    for bot in bots:
                        mode = args[0].lower() if args else 'toggle'
                        enabled = mode == 'on' if mode in ('on', 'off') else not bot.armor_enabled
                        count = bot.set_armor(enabled)
                        say(f'TestBot броня {"надета" if enabled else "снята"}: {count}/4')
            elif cmd == 'removebot':
                if not self.is_dev:
                    raise ProtocolError('только DEV')
                from test_bot import remove_test_bot
                bots = [b for b in set(self.server.sessions.values())
                        if getattr(b, 'is_test_bot', False) and b._owner_account == self.account]
                for bot in bots:
                    remove_test_bot(self.server, bot)
                say(f'Удалено тестовых ботов: {len(bots)}')
            elif cmd == 'privilege':
                if not self.is_dev:
                    say('Only the developer can grant privileges')
                    return
                if len(args) < 2:
                    say('Usage: /privilege <player> scout|raider|guardian|off')
                    return
                target = self.find_player(args[0])
                tier = args[1].lower()
                if tier not in getattr(config, 'PRIVILEGE_KITS', {}) and tier != 'off':
                    say('Tiers: scout, raider, guardian, off')
                    return
                privileges = self.server.__dict__.setdefault('_privileges', self.server.load_privileges())
                if tier == 'off':
                    privileges.pop(target.account, None)
                else:
                    privileges[target.account] = tier
                (HERE / 'privileges.json').write_text(json.dumps(privileges, ensure_ascii=False, indent=2), encoding='utf-8')
                say(f'Privilege for {target.name}: {tier}')
            elif cmd == 'event':
                if not self.is_dev:
                    say('Only the developer can start events')
                    return
                if not args or args[0].lower() not in ('supply', 'hunt'):
                    say('Usage: /event supply|hunt')
                    return
                state = self.server.__dict__.setdefault('_event', {})
                state.update(kind=args[0].lower(), ends=time.monotonic() + 300, winner=None, target=random.randint(1, 100))
                for player in self.server.sessions.values():
                    if player.spawned and not player.kicked:
                        player.tell(f'Event {args[0].title()}! Chat task: /task answer <number 1-100>. Five minutes.')
            elif cmd == 'task':
                state = self.server.__dict__.get('_event', {})
                if state.get('ends', 0) <= time.monotonic() or state.get('winner'):
                    say('No active task or reward already claimed')
                    return
                if len(args) < 2 or args[0].lower() != 'answer' or args[1] != str(state.get('target')):
                    say('Wrong answer. Guess a number from 1 to 100')
                    return
                state['winner'] = self.account
                for item_name, amount in (('scrap', 150), ('medkit', 2)):
                    canon = self.server.canonical_item(item_name)
                    if canon:
                        self.give_item(Item(canon, amount=amount))
                say(f'{self.name} solved the task and received a reward!')
            elif cmd == 'skins':
                if len(args) < 2 or args[1].lower() not in ('on', 'off'):
                    raise ProtocolError('использование: /skins <игрок> on|off (крафт и установка скинов)')
                target = self.find_player(args[0])
                on = args[1].lower() == 'on'
                self.server.set_skin_access(target.account, on)
                say(f'Скины для {target.name}: {"выданы" if on else "забраны"}')
                target.tell('Вам выдан доступ к скинам' if on else 'Доступ к скинам отозван')
            elif cmd == 'admin':
                if len(args) < 2 or args[1].lower() not in ('on', 'off'):
                    raise ProtocolError('использование: /admin <игрок> on|off')
                target = self.find_player(args[0])
                on = args[1].lower() == 'on'
                self.server.set_tag(target.account, 'Admin' if on else None)
                target.tag = 'Admin' if on else ''
                target.admin = on
                self.server.update_server_info()
                target.refresh_look()
                say(f'{target.name}: Admin {"выдан" if on else "снят"}')
            elif cmd in ('media', 'moderator'):
                if len(args) < 2 or args[1].lower() not in ('on', 'off'):
                    raise ProtocolError(f'использование: /{cmd} <игрок> on|off')
                target = self.find_player(args[0])
                on = args[1].lower() == 'on'
                if on:
                    self.server.set_role(target.account, cmd)        # новая роль заменяет прежнюю
                elif self.server.roles().get(target.account) == cmd:
                    self.server.set_role(target.account, None)
                target.refresh_name()
                title = MEDIA_LABEL if cmd == 'media' else MODERATOR_LABEL
                say(f'{target.name}: {title} {"выдан" if on else "снят"}')
            elif cmd == 'donate':
                if not args:
                    lst = [f'{self.server.member_name(a)}: {", ".join(sorted(i)) }' for a, i in sorted(self.server.donors.items())]
                    say('Донаторы: ' + ('; '.join(lst) or 'нет') + '. /donate <игрок> <предмет> - выдать/снять (all - всё)')
                elif len(args) < 2:
                    target = self.find_player(args[0])
                    items = sorted(self.server.donors.get(target.account, ()))
                    say(f'{target.name}: донат - ' + (', '.join(items) or 'нет') + '. /donate <игрок> <предмет>')
                else:
                    target = self.find_player(args[0])
                    raw = ' '.join(args[1:]).strip().lower()
                    if raw in ('all', '*', 'все', 'всё'):
                        item = '*'
                    else:
                        item = (self.server.canonical_item(raw) or raw).lower()
                    on = item not in self.server.donors.get(target.account, ())
                    self.server.set_donor(target.account, item, on)
                    shown = 'всё' if item == '*' else item
                    say(f'{target.name}: донат «{shown}» {"выдан" if on else "снят"}')
                    target.tell(f'Донат «{shown}» {"выдан" if on else "снят"}')
            elif cmd in ('coins', 'givecoins'):
                if cmd == 'coins' and not args:
                    self.tell(f'Баланс: {self.coins}')
                    return
                if len(args) != 2:
                    raise ProtocolError(f'использование: /{cmd} <игрок> <количество>')
                target = self.find_player(args[0])
                try:
                    amount = int(args[1])
                except ValueError:
                    raise ProtocolError('количество монет должно быть целым числом')
                if amount < 0 or amount > 2_000_000_000:
                    raise ProtocolError('количество монет: 0..2000000000')
                if cmd == 'givecoins':
                    target.coins = min(2_000_000_000, target.coins + amount)
                    action = 'выдано'
                else:
                    target.coins = amount
                    action = 'установлен баланс'
                target.send(target.rpc('Oxide.PlayerPurchases', 'TargetUpdateBalance', target.coins))
                self.server.store.save(target, flush=False)
                self.tell(f'{target.name}: {action} {target.coins} монет')
            elif cmd == 'list':
                online = [s for s in self.server.sessions.values() if s.spawned]
                say(f'Онлайн ({len(online)}): ' + ', '.join(f'{s.name}[{s.net_id}]' for s in online))
            elif cmd in ('item', 'give'):
                if cmd == 'give' and args:
                    target = self.find_player(args[0]); rest = args[1:]
                else:
                    target = self; rest = args
                item_name = rest[0] if rest else 'stone.hatchet'
                canon = self.server.canonical_item(item_name)
                if canon is None:
                    raise ProtocolError(f'нет предмета "{item_name}" (поиск: /items <часть имени>)')
                item_name = canon
                # /item имя [кол-во] [skin]: skin - s123 или вторым числом после кол-ва
                nums, skin = [], -1
                for tok in rest[1:]:
                    if tok.lower().startswith('s') and tok[1:].isdigit():
                        skin = int(tok[1:])
                    elif tok.isdigit():
                        nums.append(int(tok))
                amount = nums[0] if nums else 1
                if len(nums) > 1:
                    skin = nums[1]
                mag = target.mag_size(item_name)
                left = target.give_item(Item(item_name, amount=amount, ammo=mag if mag else -1, skin=skin))
                say(f'Выдано {target.name}: {item_name} x{amount - left}' + (f' (не влезло: {left})' if left else ''))
                LOG.info('ADMIN GIVE by=%s target=%s item=%s amount=%s', self.name, target.name, item_name, amount)
            elif cmd == 'items':
                token = (args[0] if args else '').lower()
                found = sorted(n for n in self.server.known_items().values() if token in n.lower())
                say('Предметы: ' + (', '.join(found[:30]) or 'не найдено'))
            elif cmd == 'tp':
                target = self.find_player(args[0] if args else '')
                self.position = target.position
                self.send(self.rpc('Oxide.PlayerManager', 'RpcForcePosition', self.position))
                if self.server.world:
                    self.server.world.update_visibility(self)
                say(f'Телепорт к {target.name}')
            elif cmd == 'tphere':
                target = self.find_player(args[0] if args else '')
                target.position = self.position
                target.send(target.rpc('Oxide.PlayerManager', 'RpcForcePosition', target.position))
                if self.server.world:
                    self.server.world.update_visibility(target)
                say(f'{target.name} телепортирован к вам')
            elif cmd == 'heal':
                target = self.find_player(args[0]) if args else self
                target.health = target.hunger = target.thirst = 100.0
                target.dead = False
                target.send_vitals()
                self.server.broadcast(target.death_state_message(False))
                say(f'Вылечен {target.name}')
            elif cmd == 'kill':
                target = self.find_player(args[0]) if args else self
                if target.dev_immortal:
                    say(f'{target.name} (DEV) бессмертен: убить нельзя')
                    return
                target.health = 0.0
                target.dead = True
                target.open_box = None
                target.drop_loot()
                target.send_vitals()
                self.server.broadcast(target.death_state_message(True))
                self.server.broadcast(target.rpc('Oxide.PlayerDeathHandler', 'RpcOnDeath', 0.0,
                                                 self.name, 'admin', 0.0, 0, target.position, target.position))
                say(f'Убит {target.name}')
            elif cmd == 'god':
                want = not self.god_mode
                self.__dict__['_dev_mortal'] = not want      # DEV: /god off делает смертным, /god on - снова бессмертным
                self.god_mode = want
                say(f"[Admin] Годмод {'включен' if self.god_mode else 'выключен'}")
                LOG.info('ADMIN GOD netId=%s state=%s', self.net_id, self.god_mode)
            elif cmd == 'fly':
                self.fly_mode = not self.fly_mode
                self._motion = None
                say(f"[Admin] Режим полета {'включен' if self.fly_mode else 'выключен'}")
                LOG.info('ADMIN FLY netId=%s state=%s', self.net_id, self.fly_mode)
            elif cmd == 'noclip':
                self.noclip_mode = not self.noclip_mode
                self._motion = None
                say(f"[Admin] Ноклип {'включен' if self.noclip_mode else 'выключен'}")
                LOG.info('ADMIN NOCLIP netId=%s state=%s', self.net_id, self.noclip_mode)
            elif cmd == 'speed':
                self.speed_multiplier = float(args[0]) if args else 2.0
                self.speed_multiplier = max(0.1, min(20.0, self.speed_multiplier))
                self._motion = None
                say(f'[Admin] Скорость x{self.speed_multiplier}')
                LOG.info('ADMIN SPEED netId=%s multiplier=%s', self.net_id, self.speed_multiplier)
            elif cmd in ('godaka', 'godbow'):
                # /godaka [игрок] [часы] - выдать спец-калаш (/godbow - спец-лук), стреляет ракетами N ИГРОВЫХ часов (10h)
                target, hours = self, 1e9
                for tok in args:
                    t = tok.lower().rstrip('h').replace(',', '.')
                    try:
                        hours = float(t)
                    except ValueError:
                        target = self.find_player(tok)
                base = 'assault.rifle' if cmd == 'godaka' else 'bow.hunting'
                canon = self.server.canonical_item(base)
                if canon is None:
                    raise ProtocolError(f'нет предмета {base}')
                left = target.give_item(Item(canon, ammo=target.mag_size(canon) or -1, god_left=hours,
                                             god_run=self.server.run_id, god_t=self.server.abs_game_hours()))
                span = 'без лимита' if hours >= 1e8 else f'{hours:g} игр. ч'
                say(f'{target.name}: выдан спец-{canon} ({span})' + (' - инвентарь полон' if left else ''))
                if target is not self:
                    target.tell(f'Вам выдан спец-{canon}: стреляет ракетами ({span})')
                LOG.info('ADMIN %s by=%s target=%s hours=%s', cmd.upper(), self.name, target.name, hours)
            elif cmd == 'boom':
                targets = ([s for s in self.server.sessions.values() if s.spawned and s is not self]
                           if args and args[0].lower() == 'all' else [self.find_player(args[0]) if args else self])
                for t in targets:
                    self.explode(tuple(t.position), direct=None, splash=True)
                say(f'Взрыв: {len(targets)} игр.')
            elif cmd == 'nuke':
                n = 0
                for t in list(self.server.sessions.values()):
                    if t.spawned and t is not self:
                        self.explode(tuple(t.position), direct=None, splash=True); n += 1
                say(f'Ядерка: ударов {n}')
            elif cmd == 'healall':
                for t in self.server.sessions.values():
                    if t.spawned and not t.dead:
                        t.health = t.hunger = t.thirst = 100.0
                        t.send_vitals()
                say('Все вылечены')
            elif cmd == 'bringall':
                for t in self.server.sessions.values():
                    if t.spawned and t is not self:
                        t.position = self.position
                        t.send(t.rpc('Oxide.PlayerManager', 'RpcForcePosition', t.position))
                        if self.server.world:
                            self.server.world.update_visibility(t)
                say('Все телепортированы к вам')
            elif cmd == 'ammo':
                it = self.selected_item()
                mag = self.mag_size(it.name) if it else 0
                if not mag:
                    raise ProtocolError('возьмите в руки оружие')
                it.ammo = mag
                self.update_properties(24 + self.selected)
                say(f'{it.name}: патроны {mag}/{mag}')
            elif cmd == 'repair':
                it = self.selected_item()
                dur = self.server.default_durability(it.name) if it else None
                if not dur:
                    raise ProtocolError('у предмета нет прочности')
                it.durability = dur
                self.update_slot(24 + self.selected)
                self.update_properties(24 + self.selected)
                say(f'{it.name}: прочность восстановлена')
            elif cmd == 'clear':
                target = self.find_player(args[0]) if args else self
                for k in list(target.slots):
                    target.slots.pop(k, None)
                    target.update_slot(k)
                target.equip_visual()
                say(f'Инвентарь {target.name} очищен')
            elif cmd == 'acnormal':
                if not self.is_dev:
                    raise ProtocolError('/acnormal доступна только DEV')
                if not args or args[0].lower() not in ('on','off'):
                    raise ProtocolError('использование: /acnormal on|off')
                self.set_ac_normal(args[0].lower()=='on')
                say('[AC] Проверки обычного игрока ' + ('ВКЛ (привилегии DEV временно выключены)' if self.ac_normal else 'ВЫКЛ (права DEV восстановлены)'))
                LOG.warning('ACNORMAL netId=%s account=%s enabled=%s', self.net_id, self.account, self.ac_normal)
            elif cmd == 'devach':
                if not self.is_dev or self.ac_normal:
                    raise ProtocolError('/devach доступна только DEV вне /acnormal')
                if args and args[0].lower() not in ('on','off'):
                    raise ProtocolError('использование: /devach [on|off]')
                self.ac_self = (args[0].lower()=='on') if args else not getattr(self,'ac_self',False)
                self._ac_kicked = False
                say('[DEV] Проверки античита '+('включены' if self.ac_self else 'выключены'))
            elif cmd == 'kitpvp':
                # /kitpvp [игрок]: полный железный сет, АК + винтовка + 20 аптечек в хотбар, 400 патронов
                target = self.find_player(args[0]) if args else self
                srv = self.server

                def kit_name(*variants, part=None):
                    for v in variants:
                        c = srv.canonical_item(v)
                        if c:
                            return c
                    if part:
                        return next((n for n in sorted(srv.known_items().values()) if all(k in n.lower() for k in part)), None)
                    return None

                def kit_item(name, amount=1):
                    mag = target.mag_size(name)
                    dur = srv.default_durability(name)
                    return Item(name, amount=amount, ammo=mag if mag else -1, durability=dur if dur else -1.0)

                armor = [(30, kit_name('metal.helmet')), (31, kit_name('metal.chestplate')),
                         (32, kit_name('metal.leggings')), (33, kit_name('metal.boots'))]
                for slot, name in armor:
                    if name:
                        target.slots[slot] = kit_item(name)
                        target.update_slot(slot)
                rifle = kit_name('assault.rifle')
                hunt = kit_name('hunting.rifle')
                med = kit_name('medkit', 'large.medkit', 'syringe')
                ammo = kit_name('556.bullet', 'ammo.rifle', part=('556',)) or kit_name(part=('ammo', 'rifle'))
                for slot, name in ((24, rifle), (25, hunt)):
                    if name:
                        target.slots[slot] = kit_item(name)
                        target.update_slot(slot)
                        target.update_properties(slot)
                left_med = 0
                if med:
                    stack = max(1, srv.items.get(med, {}).get('stack', 1))
                    first = min(20, stack)
                    target.slots[26] = kit_item(med, first)
                    target.update_slot(26)
                    if 20 - first:
                        left_med = target.give_item(kit_item(med, 20 - first))
                left_ammo = target.give_item(kit_item(ammo, 400)) if ammo else 400
                target.selected = 0
                target.equip_visual()
                missing = [n for n, v in (('броня', all(n for _, n in armor)), ('АК', rifle), ('винтовка', hunt),
                                          ('аптечки', med), ('патроны', ammo)) if not v]
                say(f'[Admin] KitPvP выдан {target.name}' + (f' (не нашлось: {", ".join(missing)})' if missing else '')
                    + (f' (не влезло: {left_med + left_ammo})' if left_med or left_ammo else ''))
                LOG.info('ADMIN KITPVP by=%s target=%s', self.name, target.name)
            elif cmd == 'troll':
                self.troll = not getattr(self, 'troll', False)
                say(f"[Admin] Troll {'включён: выстрелы и удары бьют в голову ближайшему игроку без ограничений' if self.troll else 'выключен'}")
                LOG.info('ADMIN TROLL netId=%s state=%s', self.net_id, self.troll)
            elif cmd == 'godaxe':
                self.god_axe = not getattr(self, 'god_axe', False)
                say(f"[Admin] Топор-убийца {'включен: любой удар ломает/убивает с одного раза' if self.god_axe else 'выключен'}")
                LOG.info('ADMIN GODAXE netId=%s state=%s', self.net_id, self.god_axe)
            elif cmd in ('млрс', 'mlrs'):
                import random
                loop = asyncio.get_running_loop()
                cx, cy, cz = self.position
                for i in range(10):
                    ix, iz = cx + random.uniform(-6, 6), cz + random.uniform(-6, 6)
                    impact = (ix, cy, iz)
                    delay = 0.3 + i * 0.25
                    start = (ix + random.uniform(-3, 3), cy + 90, iz + random.uniform(-3, 3))
                    path = [tuple(start[k] + (impact[k] - start[k]) * j / 12 for k in range(3)) for j in range(13)]
                    loop.call_later(delay - 1.0 if delay > 1.0 else 0.0,
                                    lambda p=path, im=impact: self.show_projectile(p, im, duration=1.0))
                    loop.call_later(max(delay, 1.0), lambda im=impact: self.explode(im, direct=None, splash=True))
                say('МЛРС: 10 ракет сверху')
            elif cmd == 'hide':
                if not self.is_dev:
                    raise ProtocolError('/hide доступна только DEV')
                if args and args[0].lower() not in ('on', 'off'):
                    raise ProtocolError('использование: /hide on|off')
                on = (args[0].lower() == 'on') if args else not getattr(self, 'hide_dev', False)
                self.hide_dev = on
                self.server.store.set_hide(self.account, on)       # хранится в players.json, переживает перезаход
                self.refresh_name()
                say(f"Префикс DEV {'скрыт' if on else 'показан'} (команды доступны)")
            elif cmd in ('invis', 'vanish'):
                self.set_invisible(not self.invisible)
                say(f"[Admin] Невидимость {'включена' if self.invisible else 'выключена'}")
            elif cmd == 'spawn':
                self.respawn(force=True)
                say('Телепорт на спавн')
            elif cmd == 'pos':
                say(f'Позиция: {tuple(round(v, 2) for v in self.position)}')
            elif cmd in ('day', 'night', 'time'):
                hour = 12.0 if cmd == 'day' else 0.0
                if cmd == 'time':
                    if not args:
                        say(f'Игровое время: {self.server.game_hour():.1f} ч (/time <0-24>, /day, /night)')
                        hour = None
                    else:
                        try:
                            hour = float(args[0].replace(',', '.')) % 24
                        except ValueError:
                            raise ProtocolError('использование: /time <0-24>')
                if hour is not None:
                    self.server.set_hour(hour)
                    say(f'Время: {hour:.1f} ч')
            elif cmd == 'furnacebit':
                if not args or not args[0].isdigit():
                    raise ProtocolError(f'использование: /furnacebit <n>, сейчас {config.FURNACE_ONFLAG_BIT}')
                config.FURNACE_ONFLAG_BIT = int(args[0])
                for cid, st in self.server.furnaces.items():
                    st['anim'] = False
                say(f'Бит флага печки: {config.FURNACE_ONFLAG_BIT}')
            elif cmd in ('team', 'тима', 'команда'):
                self.team_chat_command(args)
            elif cmd == 'teamsync':
                config.TEAM_SYNC_ON_JOIN = bool(args) and args[0].lower() == 'on'
                say(f'Отправка состава тимы при входе: {"ВКЛ" if config.TEAM_SYNC_ON_JOIN else "выкл"}')
            elif cmd == 'teamfmt':
                if not args or args[0] not in ('ids', 'names', 'pairs', 'name_ids'):
                    raise ProtocolError(f'использование: /teamfmt ids|names|pairs|name_ids, сейчас {config.TEAM_DATA_MODE}')
                config.TEAM_DATA_MODE = args[0]
                for team in self.server.teams.values():
                    self.server.team_push(team)
                say(f'Формат данных тимы: {config.TEAM_DATA_MODE} (отправлен заново)')
            elif cmd in ('recycler', 'переработчик'):
                if not self.server.world or RECYCLER_PREFAB not in self.server.world.pieces:
                    raise ProtocolError(f'нет префаба {RECYCLER_PREFAB}')
                yaw = float(self.move['yRotation']) if self.move else 0.0
                ent = self.server.spawn_recycler(tuple(self.position), yaw)
                if ent is None:
                    raise ProtocolError('не удалось поставить переработчик')
                say(f'Переработчик поставлен (netId={ent.net_id}). Убрать ближайший: /delcycler')
            elif cmd == 'delcycler':
                srv = self.server
                near = [(math.dist(srv.world.entities[n].position, self.position), n) for n in srv.recyclers
                        if srv.world and n in srv.world.entities]
                if not near or min(near)[0] > 15.0:
                    raise ProtocolError('рядом (15 м) нет переработчиков')
                nid = min(near)[1]
                srv.remove_special(nid)
                say(f'Переработчик {nid} убран')
            elif cmd == 'quarrybit':
                if not args or not args[0].isdigit():
                    raise ProtocolError(f'использование: /quarrybit <n>, сейчас {config.QUARRY_ONFLAG_BIT}')
                config.QUARRY_ONFLAG_BIT = int(args[0])
                for st in self.server.__dict__.get('quarries', {}).values():
                    st['anim'] = False
                say(f'Бит флага карьера: {config.QUARRY_ONFLAG_BIT}')
            elif cmd == 'seatstate':
                if not args or not (args[0].lstrip('-').isdigit() or args[0] == 'off'):
                    raise ProtocolError(f'использование: /seatstate <n|off>, сейчас {config.DRIVER_MOVE_STATE}')
                config.DRIVER_MOVE_STATE = None if args[0] == 'off' else int(args[0])
                say(f'Поза водителя для других (state): {config.DRIVER_MOVE_STATE}. Поедьте на технике - другой игрок смотрит позу')
            elif cmd == 'skininit':
                config.SKIN_INITIAL_STATE = not config.SKIN_INITIAL_STATE
                say(f'Скин в начальном состоянии: {"вкл" if config.SKIN_INITIAL_STATE else "выкл"}')
            elif cmd == 'recyclerbit':
                if not args or not args[0].isdigit():
                    raise ProtocolError(f'использование: /recyclerbit <n>, сейчас {config.RECYCLER_ONFLAG_BIT}')
                config.RECYCLER_ONFLAG_BIT = int(args[0])
                for st in self.server.recyclers.values():
                    st['anim'] = False
                say(f'Бит флага переработчика: {config.RECYCLER_ONFLAG_BIT}')
            elif cmd == 'respawn':
                self.respawn(force=True)
            elif cmd == 'name':
                nick = ' '.join(args).strip()[:24]
                if not nick:
                    raise ProtocolError('использование: /name <ник>')
                self.name = self.server.set_nickname(self.account, nick)
                self.refresh_name()
                say(f'Ник сохранён: {self.name}. В чате и списке игроков он уже действует, '
                    f'над головой обновится после респавна')
            elif cmd == 'map':
                if len(args) >= 2 and args[0].lstrip('-').isdigit():
                    self.server.build_map[args[0]] = args[1]
                    try:
                        (HERE / 'build_map.json').write_text(json.dumps(self.server.build_map, indent=1), encoding='utf-8')
                    except OSError:
                        LOG.warning('build_map.json не записан')
                    say(f'Деталь #{args[0]} теперь = {args[1]}')
                else:
                    say('Использование: /map <номер> <wall_wood|floor_wood|doorway_wood|...>. Сейчас: '
                        + (json.dumps(self.server.build_map) if self.server.build_map else 'пусто'))
            elif cmd == 'piece':
                if args:
                    self.build_piece = None if args[0] in ('auto', 'off') else args[0]
                say(f'Деталь для плана построек: {self.build_piece or "auto"} (wall, doorway, window, floor, ... или auto)')
            elif cmd in ('place', 'build', 'поставить'):
                self.place_command(args)
            elif cmd in ('box', 'put', 'take'):
                self.box_command(cmd, args)
            elif cmd == 'prefabs':
                world = self.server.world
                if not world:
                    raise ProtocolError('мир отключён')
                token = (args[0] if args else '').lower()
                found = sorted({p.split('/')[-1].replace('.prefab', '') for p in world.pieces if token in p.lower()})
                say(f'Префабы ({len(found)}): ' + (', '.join(found[:40]) or 'не найдено') + (' ...' if len(found) > 40 else ''))
            elif cmd == 'hp':
                say(f'HP {self.health:.0f}/100, еда {self.hunger:.0f}, вода {self.thirst:.0f}, '
                    f'броня {self.equipment_defense():.0f}%, годмод {"ВКЛ" if self.god_mode else "выкл"}')
                self.send_vitals()
            elif cmd == 'upgrade':
                world = self.server.world
                near = [e for e in world.entities.values() if e.kind == 'piece' and e.net_id not in self.server.special_ids
                        and math.dist(e.position, self.position) < 10.0] if world else []
                if args and args[0].isdigit():
                    near = [e for e in near if e.net_id == int(args[0])]
                if not near:
                    raise ProtocolError('рядом нет построек (или укажите /upgrade <netId>)')
                near = [e for e in near if not self.is_stairs(e.prefab)]
                if not near:
                    raise ProtocolError('лестницы улучшать нельзя')
                entity = min(near, key=lambda e: math.dist(e.position, self.position))
                ent = self.server.upgrade_piece(entity)
                if ent is None:
                    say('Максимальный уровень уже достигнут')
                else:
                    say(f'Улучшено до уровня «{PIECE_TIERS[ent[2] - 1][0]}»: HP {ent[0]:.0f} (netId={entity.net_id})')
            elif cmd == 'wipe':
                if not args or args[0].lower() != 'confirm':
                    say('/wipe confirm: снесёт ВСЕ постройки и мешки, у игроков (кроме админов) '
                        'сотрёт инвентарь и изучения и вернёт на спавн')
                else:
                    self.server.wipe_world()
                    say('Вайп выполнен')
            elif cmd == 'save':
                count = self.server.save_world(force=True)
                say(f'Мир сохранён: {count} деталей' if count >= 0 else 'Сохранение не удалось, см. server.log')
            elif cmd == 'turret':
                cfg = self.server.turret_cfg()
                if not args:
                    say(f"Турель: дальность {cfg['range']} м, интервал {cfg['rate']} с, урон {cfg['damage']}, "
                        f"патроны {', '.join(cfg['ammo']) or 'любые'}, урон по патронам {cfg['ammo_damage'] or '-'}, "
                        f"линия огня {'вкл' if cfg['los'] else 'выкл'}")
                    say('/turret rate <с> | range <м> | damage <hp> | ammo <имя1,имя2|all> | ammodmg <имя> <hp> | los on|off')
                else:
                    key, vals = args[0].lower(), args[1:]
                    if key in ('rate', 'range', 'damage') and vals:
                        num = float(vals[0].replace(',', '.'))
                        lo = {'rate': 0.1, 'range': 1.0, 'damage': 0.0}[key]
                        cfg[key] = max(lo, min(num, 1000.0))
                    elif key == 'ammo' and vals:
                        cfg['ammo'] = [] if vals[0].lower() in ('all', 'any', '*') else [a for a in vals[0].split(',') if a]
                    elif key == 'ammodmg' and len(vals) >= 2:
                        cfg['ammo_damage'][vals[0]] = float(vals[1].replace(',', '.'))
                    elif key == 'ammodmg' and vals and vals[0].lower() in ('clear', 'reset'):
                        cfg['ammo_damage'] = {}
                    elif key == 'los' and vals:
                        cfg['los'] = vals[0].lower() in ('on', '1', 'true', 'вкл')
                    else:
                        raise ProtocolError('/turret rate <с> | range <м> | damage <hp> | ammo <имя1,имя2|all> | ammodmg <имя> <hp> | los on|off')
                    self.server.save_turret_cfg()
                    say('Настройки турелей обновлены')
            elif cmd in ('mute', 'unmute'):
                if not args:
                    raise ProtocolError('использование: /mute <игрок|аккаунт> <30s|15m|2h|7d|perm> [причина], /unmute <игрок|аккаунт>')
                try:
                    target = self.find_player(args[0])
                    account = target.account
                except ProtocolError:
                    target, account = None, args[0]
                mutes = self.server.load_mutes()
                shown = target.name if target is not None else account
                if cmd == 'unmute':
                    if mutes.pop(account, None) is None:
                        raise ProtocolError(f'{shown} не в муте')
                    self.server.save_mutes()
                    self.server.announce_punish(f'{self.name} снял мут с {shown}')
                    if target is not None:
                        target.tell('Мут снят')
                else:
                    if account in ADMIN_ACCOUNTS or (target is not None and target.is_admin):
                        raise ProtocolError('админа мутить нельзя')
                    if len(args) < 2:
                        raise ProtocolError('использование: /mute <игрок|аккаунт> <30s|15m|2h|7d|perm> [причина]')
                    expires = self.parse_ban_duration(args[1])
                    reason = ' '.join(args[2:]) or 'нарушение правил чата'
                    mutes[account] = {'reason': reason, 'expires': expires, 'by': self.account}
                    self.server.save_mutes()
                    span = 'навсегда' if expires is None else 'на ' + self.server.fmt_span(expires - time.time())
                    self.server.announce_punish(f'{self.name} выдал мут {shown} {span}. Причина: {reason}')
                    LOG.info('ADMIN MUTE by=%s account=%s expires=%s reason=%s', self.name, account, expires, reason)
            elif cmd in ('ban', 'unban', 'banlist'):
                self.ban_command(cmd, args)
            elif cmd == 'kick':
                if not args:
                    raise ProtocolError('использование: /kick <player> [reason]')
                target = self.find_player(args[0])
                reason = ' '.join(args[1:]) or 'kicked by admin'
                self.server.punish(target, 'kick', reason, by=self.name)
                say(f'Кикнут {target.name}: {reason}')
                LOG.info('ADMIN KICK by=%s target=%s reason=%s', self.name, target.name, reason)
            elif cmd == 'listtest':
                # проба ТОЛЬКО для вызвавшего: /listtest <компонент> [plain]. Не меняет настройки сервера.
                if not args or not args[0].isdigit():
                    raise ProtocolError('использование: /listtest <компонент> [plain]')
                self.send(*self.server.players_list_messages(self, int(args[0]), plain='plain' in args[1:]))
                say(f'Список отправлен на компонент {args[0]}')
            elif cmd == 'zone':
                world = self.server.world
                kind = args[0].lower() if args else ''
                if world is None or kind not in ('town', 'radtown', 'gas', 'safe'):
                    raise ProtocolError('использование: /zone <town|radtown|gas|safe> [радиус м] - стоя в центре зоны')
                default = {'town': 120.0, 'radtown': 90.0, 'gas': 35.0, 'safe': 60.0}[kind]
                radius = float(args[1]) if len(args) > 1 else default
                if not 5.0 <= radius <= 600.0:
                    raise ProtocolError('радиус от 5 до 600 м')
                zone = world.add_manual_zone(kind, self.position[0], self.position[2], radius)
                count = self.server.populate_crates(reset=True)
                say(f'Зона {zone["name"]} ({kind}, радиус {radius:.0f} м) создана, ящиков в мире: {count}. '
                    'Руды из этой зоны уберутся после перезапуска сервера')
            elif cmd in ('col', 'wall', 'delcol', 'cols'):
                server = self.server
                yaw = float(self.move['yRotation']) if self.move else 0.0
                pos = [round(v, 2) for v in self.position]
                try:
                    if cmd == 'col':      # цилиндр вокруг вас: /col <радиус> [высота]
                        rec = {'pos': pos, 'r': float(args[0]), 'h': float(args[1]) if len(args) > 1 else 6.0}
                    elif cmd == 'wall':   # стена по направлению взгляда, центр у ваших ног: /wall <длина> [толщина] [высота]
                        rec = {'pos': pos, 'len': float(args[0]), 'thick': float(args[1]) if len(args) > 1 else 0.6,
                               'h': float(args[2]) if len(args) > 2 else 6.0, 'yaw': round(yaw, 1)}
                    else:
                        rec = None
                except (IndexError, ValueError):
                    raise ProtocolError('/col <радиус> [высота]; /wall <длина> [толщина] [высота] (смотрите вдоль стены, '
                                        'встаньте в её центре); /delcol - убрать ближайший; /cols - список')
                if cmd in ('col', 'wall'):
                    server.colliders.append(rec)
                    server.save_colliders()
                    say(f'Преграда #{len(server.colliders)} добавлена: {rec}')
                elif cmd == 'delcol':
                    near = [(math.dist(c['pos'], pos), i) for i, c in enumerate(server.colliders)]
                    if not near or min(near)[0] > 8.0:
                        raise ProtocolError('рядом (8 м) нет преград')
                    gone = server.colliders.pop(min(near)[1])
                    server.save_colliders()
                    say(f'Удалена преграда {gone}')
                else:
                    say(f'Преград: {len(server.colliders)}; ' + '; '.join(
                        f"#{i + 1} ({c['pos'][0]:.0f},{c['pos'][2]:.0f}) " + (f"r={c['r']}" if 'r' in c else f"{c['len']}x{c['thick']}")
                        for i, c in enumerate(server.colliders[:20])))
            elif cmd == 'zones':
                world = self.server.world
                rows = [f'{z["name"]} {z["kind"]}{"*" if z.get("manual") else ""} '
                        f'({z["center"][0]:.0f},{z["center"][1]:.0f}) r={z["radius"]:.0f}'
                        for z in (world.zones if world else [])]
                say(f'Зоны ({len(rows)}, * - ручные): ' + ('; '.join(rows[:25]) or 'нет')
                    + ('; ...' if len(rows) > 25 else ''))
            elif cmd == 'delzone':
                world = self.server.world
                if world is None or not args or not world.remove_manual_zone(args[0]):
                    raise ProtocolError('использование: /delzone <имя ручной зоны> (список: /zones)')
                count = self.server.populate_crates(reset=True)
                say(f'Зона {args[0]} удалена, ящиков в мире: {count}')
            elif cmd in ('createpos', 'delpos'):
                server = self.server
                near = [zn for zn in self.current_zones() if zn['kind'] in ZONE_CRATES]
                if server.world is None or not near:
                    raise ProtocolError('встаньте внутри зоны (город/радтаун/заправка), см. /zone и /zones')
                zone = min(near, key=lambda zn: zn['radius'])
                if cmd == 'createpos':
                    ckind = {'1': 'crate', '2': 'military'}.get(args[0] if args else '1')
                    if ckind is None:
                        raise ProtocolError('использование: /createpos <1|2> (1 - обычный ящик, 2 - военный)')
                    note = server.lootbox_add_point(zone, ckind, self.position[0], self.position[2],
                                                 self.position[1])
                else:
                    note = server.lootbox_remove_point(zone, self.position[0], self.position[2])
                say(f'{note}. Ящиков в мире: {server.populate_crates(reset=True)}')
            elif cmd == 'animal':
                server, world = self.server, self.server.world
                name = (args[0] if args else 'boar').lower()
                if world is None or server.animal_prefab(name) not in world.pieces or name not in ANIMAL_STATS:
                    kinds = [k for k in ANIMAL_STATS if world and server.animal_prefab(k) in world.pieces]
                    raise ProtocolError('использование: /animal <' + '|'.join(kinds or list(ANIMAL_STATS)) + '>')
                x, _, z = self.position
                entity = server.spawn_animal(name, (x + 3.0, z + 3.0))
                if entity is None:
                    raise ProtocolError('не удалось создать животное')
                say(f'Животное {name} создано (netId {entity.net_id}). Нападает, его можно убить')
            elif cmd == 'lockinvert':
                server = self.server
                server.lock_invert = not getattr(server, 'lock_invert', False)
                for nid, lk in list(server.locks.items()):
                    server.send_lock_visual(nid, lk)
                say('Флаг замка инвертирован' if server.lock_invert else 'Флаг замка обычный')
                LOG.info('ADMIN LOCKINVERT state=%s locks=%s', server.lock_invert, len(server.locks))
            elif cmd == 'crates':
                count = self.server.populate_crates(reset=True)
                say(f'Ящики расставлены заново: {count}' if count else
                    'Ящиков 0: в мире нет радтаунов. Встаньте в центр радтауна и введите /zone radtown [радиус]')
            elif cmd == 'addspawn':
                name = ' '.join(args).strip()[:24] or f'spawn{len(self.server.spawn_points) + 1}'
                self.server.spawn_points = [(n, p) for n, p in self.server.spawn_points if n != name]
                self.server.spawn_points.append((name, tuple(float(c) for c in self.position)))
                ok = self.server.save_spawns()
                say(f'Спавн "{name}" = {tuple(round(c, 1) for c in self.position)}'
                    + (f' (всего {len(self.server.spawn_points)})' if ok else ' (spawns.json не записан)'))
            elif cmd == 'spawns':
                rows = [f'{i}. {n} {tuple(round(c) for c in p)}' for i, (n, p) in enumerate(self.server.spawn_points, 1)]
                say('Спавны: ' + ('; '.join(rows) or 'нет') + '. /tpspawn <№>, /delspawn <№|имя>')
            elif cmd == 'delspawn':
                points = self.server.spawn_points
                key = ' '.join(args).strip()
                idx = int(key) - 1 if key.isdigit() else next((i for i, (n, _) in enumerate(points) if n == key), -1)
                if not 0 <= idx < len(points):
                    raise ProtocolError('использование: /delspawn <№|имя> (список: /spawns)')
                if len(points) == 1:
                    raise ProtocolError('нельзя удалить последний спавн')
                name, _ = points.pop(idx)
                self.server.save_spawns()
                say(f'Спавн "{name}" удалён')
            elif cmd == 'tpspawn':
                points = self.server.spawn_points
                if not args or not args[0].isdigit() or not 1 <= int(args[0]) <= len(points):
                    raise ProtocolError('использование: /tpspawn <№> (список: /spawns)')
                name, pos = points[int(args[0]) - 1]
                self.position = tuple(pos)
                self.send(self.rpc('Oxide.PlayerManager', 'RpcForcePosition', self.position))
                if self.server.world:
                    self.server.world.update_visibility(self)
                say(f'Телепорт на спавн "{name}"')
            elif cmd == 'skinscan':
                # /skinscan [последний_индекс] - ближайшая деталь (ящик, печь; до 6 м) раз в 6 с пересоздаётся с состоянием
                # прочности/скина в компоненте 1..N: сначала полный формат (stability, grade, skin, hp, max), затем только HP.
                world = self.server.world
                near = [e for e in world.entities.values() if e.kind != 'player' and e.net_id not in self.server.special_ids
                        and e.kind in ('piece', 'deployable') and math.dist(e.position, self.position) < 6.0]
                if not near:
                    raise ProtocolError('встаньте рядом (до 6 м) с ящиком или печкой')
                target = min(near, key=lambda e: math.dist(e.position, self.position))
                key = (target.prefab or '').lower().split('/')[-1].replace('.prefab', '')
                last = int(args[0]) if args else 5
                plan = [(k, 'full') for k in range(1, last + 1)] + [(k, 'hp') for k in range(1, last + 1)]
                loop = asyncio.get_running_loop()
                over = self.server.__dict__.setdefault('comp_override', {})
                prev = over.get(key)

                def step(i):
                    if i >= len(plan) or not self.spawned or target.net_id not in world.entities:
                        if prev is None:
                            over.pop(key, None)
                        else:
                            over[key] = prev
                        self.server.refresh_entity(target)
                        say(f'Скан окончен. Верный вариант: /skincomp {key} <номер> [hp]')
                        return
                    k, layout = plan[i]
                    over[key] = k if layout == 'full' else (k, 'hp')
                    self.server.refresh_entity(target)
                    say(f'Скан {key}: компонент {k}, формат {"полный" if layout == "full" else "hp"} - смотрите HP и скин')
                    loop.call_later(6.0, step, i + 1)
                step(0)
            elif cmd == 'skincomp':
                # /skincomp storage_box 2 [hp] - индекс компонента со скином/HP; hp - формат только здоровье; off - сброс
                if len(args) < 2:
                    raise ProtocolError(f'использование: /skincomp <часть префаба> <n|off> [hp], сейчас: '
                                        f'{self.server.__dict__.get("comp_override", {})}')
                key = args[0].lower()
                over = self.server.__dict__.setdefault('comp_override', {})
                if args[1].lower() == 'off':
                    over.pop(key, None)
                else:
                    over[key] = (int(args[1]), 'hp') if len(args) > 2 and args[2].lower() == 'hp' else int(args[1])
                count = 0
                for e in list(self.server.world.entities.values()):
                    if key in (e.prefab or '').lower() and e.net_id not in self.server.special_ids:
                        self.server.refresh_entity(e)
                        count += 1
                say(f'skincomp {key} = {over.get(key, "авто")}, деталей перерисовано: {count}')
            elif cmd == 'listcomp':
                if not args:
                    raise ProtocolError(f'использование: /listcomp <n|off>, сейчас: {self.server.list_comp}')
                self.server.list_comp = None if args[0].lower() == 'off' else int(args[0])
                say(f'Индекс PlayersList: {self.server.list_comp}')
                self.server.update_server_info()
            else:
                say('Неизвестная команда. /help — список команд')
        except (ProtocolError, ValueError) as exc:
            say(f'Ошибка: {exc}')

    def place_command(self, args):
        """/place workbench - ставит предмет из инвентаря перед игроком.
        /place foundation_wood (wall_wood, floor_wood...) - деталь постройки, бесплатно."""
        _world = _optional_module('world')
        if not _world:
            self.admin_say('Постройки недоступны: нет world.py рядом с server.py')
            return
        PLACEABLE = _world.PLACEABLE
        world = self.server.world

        def say(text):
            self.send(self.rpc('Oxide.PlayerManager', 'RpcSay', 'Server', text))

        if not world or not world.pieces:
            say('Нужны resource_world.json и entity_manifest.json')
            return
        name = args[0] if args else ''
        prefab, free = PLACEABLE.get(name), False
        if prefab is None:
            prefab = next((p for p in world.pieces if '/construction/' in p and p.endswith('/' + name + '.prefab')), None)
            free = True
        if prefab is None:
            say('Использование: /place <' + ', '.join(PLACEABLE) + '> или деталь: foundation_wood, wall_wood, floor_wood, doorway_wood...')
            return
        if not free:
            slot = next((i for i, it in sorted(self.slots.items()) if it.name == name and i < 30), None)
            if slot is None:
                say(f'В инвентаре нет {name}. Скрафти его или /item {name}')
                return
            item = self.slots[slot]
            item.amount -= 1
            if item.amount <= 0:
                del self.slots[slot]
            self.update_slot(slot)
            self.equip_visual()
        angle = math.radians(self.move['yRotation'] if self.move else 0)
        x, y, z = self.position
        entity = self.place_piece(prefab, (x + math.sin(angle) * 3.0, y, z + math.cos(angle) * 3.0),
                                  math.degrees(angle), deployable=not free)
        if entity:
            say(f'Поставлено: {name} (netId={entity.net_id})')

    def equip(self, slot, echo=True):
        self.selected = slot
        item = self.slots.get(24+slot) if slot >= 0 else None
        key = (slot,item.name,item.skin,item.durability==0) if item else (slot,None)
        if key == self.equipped_key:
            return
        self.equipped_key = key
        if echo:
            self.send(self.rpc('Oxide.PlayerInventory','RpcEquipItem',slot))
        self.equip_visual()

    def equip_visual(self):
        item = self.slots.get(24 + self.selected) if self.selected >= 0 else None
        weapon = self.server.fp_ids.get(item.name, -1) if item else -1
        data = struct.pack('<Q', 0) + varuint(3) + varint(weapon) + b'\x01'
        payload = varuint(1 << COMPONENTS['PlayerWeapon']) + bytes([len(data)]) + data
        self.server.broadcast(message('Mirror.EntityStateMessage', varuint(self.net_id) + blob(payload)))

    def death_state_message(self, dead):
        # Дельта Mirror: ulong syncObjectDirtyBits, varuint syncVarDirtyBits, затем значения
        # (тот же формат, что в equip_visual и LootDestroyable).
        death_state = struct.pack('<Q', 0) + varuint(1) + bytes([1 if dead else 0])
        payload = varuint(1 << COMPONENTS['PlayerDeathHandler']) + bytes([len(death_state)]) + death_state
        return message('Mirror.EntityStateMessage', varuint(self.net_id) + blob(payload))

    RESPAWN_COOLDOWN = 3.0     # мин. пауза между респавнами (защита от спама кнопки "Возродиться")

    def respawn(self, at=None, force=False):
        """Удаляем старую сущность, через 0.5с создаём новую с НОВЫМ netId (как при входе):
        так клиенты не оставляют труп/невидимку на старом netId.
        Обычный игрок может возродиться только мёртвым и не чаще раза в RESPAWN_COOLDOWN секунд;
        force=True - для админ-команд и служебных вызовов."""
        if self.respawning or self.kicked or self.writer.is_closing():
            return
        now = time.monotonic()
        if not force:
            if not self.dead:
                LOG.info('RESPAWN ignored netId=%s: игрок жив', self.net_id)
                return
            if not self.initialized or now - getattr(self, '_last_respawn', -100.0) < self.RESPAWN_COOLDOWN:
                LOG.info('RESPAWN ignored netId=%s: слишком часто / ещё не загрузился', self.net_id)
                return
        self._last_respawn = now
        self.respawn_at = at
        was_dead = self.dead
        if was_dead or not self.slots:
            self.give_starter_kit()   # после смерти: топор и факел
        if was_dead:
            self.hunger = self.thirst = 100.0
        self.health = 100.0
        self.dead = False
        self.last_player_hit = -100.0
        self.open_box = None
        if was_dead:
            _crafting = _optional_module('crafting')
            self.crafting = (_crafting.Crafting if _crafting else _StubCrafting)(self)
        old_id = self.net_id
        self.respawning = True
        # Remove the old network identity from every connected client, even
        # when that observer is temporarily respawning or not initialized.
        self.server._destroy_player_ghost(old_id)
        asyncio.get_running_loop().call_later(0.5, self.finish_respawn, old_id)
        LOG.info('RESPAWN start netId=%s', old_id)

    def finish_respawn(self, old_id):
        try:
            self._finish_respawn(old_id)
        except Exception:
            LOG.exception('finish_respawn failed netId=%s', old_id)
            self.respawning = False

    def _finish_respawn(self, old_id):
        server = self.server
        self.respawning = False
        if self.writer.is_closing():
            server.sessions.pop(old_id, None)
            return
        for key in [k for k, v in server.sessions.items() if v is self]:
            server.sessions.pop(key, None)       # любые старые записи этой сессии (иначе рассылки приходят дублями)
        self.old_ids.add(old_id)
        # Retired IDs must not be accepted as player commands/hit targets.
        # Keep the history only to clean up ghosts on client reconnects.
        server._destroy_player_ghost(old_id)
        self.net_id = server.next_id
        server.next_id += 1
        server.sessions[self.net_id] = self
        self.position = self.respawn_at or server.pick_spawn(self)
        self.respawn_at = None
        # Legitimate spawn corrections must not inherit previous-life wall sides.
        self._ac_prev = None
        self._ac_authorized_teleport_until = time.monotonic() + 3.0
        self.__dict__.pop('_ac_wall_sides', None)
        self.move = None
        # A player respawn is not a new network connection. Keep existing
        # animal/bag identities instead of recreating them on the next AOI scan.
        self.visible = server.world.retained_replicas(self.visible) if server.world else set()
        self._visibility_key = None
        self.__dict__['_visibility_revision'] = self.__dict__.get('_visibility_revision', 0) + 1
        self.equipped_key = None
        self.initialized = False
        self._look_state = None
        self.__dict__.pop('_armor_near', None)      # новый netId: старые записи о том, кому броня уже слалась, недействительны
        self.__dict__.pop('_armor_vis', None)
        # Клоны: раньше всем клиентам заново слали ВСЕХ игроков (в т.ч. тех, кто ещё
        # респавнится под старым netId - их сущность уже уничтожена, она воскресала призраком).
        # Теперь: себе - всех живых, остальным - только нового себя.
        spawned = [s for s in server.sessions.values() if s.spawned and not s.respawning]
        self.send(message('Mirror.ObjectSpawnStartedMessage'),
                  server.scene_spawn(),
                  *(s.spawn_message(self) for s in spawned if s is self or not s.invisible),
                  message('Mirror.ObjectSpawnFinishedMessage'))
        self._mark_chat_spawn_barrier()
        self.flush_respawn_chat()
        for observer in spawned:
            if observer is not self and not self.invisible:
                observer.send(message('Mirror.ObjectSpawnStartedMessage'),
                              self.spawn_message(observer),
                              message('Mirror.ObjectSpawnFinishedMessage'))
        # позиция/статы/инвентарь - по CmdPlayerReady клиента; таймер - запасной вариант
        asyncio.get_running_loop().call_later(1.5, self.initialize)
        for delay in (0.3, 1.0, 2.5, 5.0, 8.0):       # броня нового netId: наблюдатели видят её сразу после респавна
            asyncio.get_running_loop().call_later(delay, self._resend_armor_all)
        for delay in (1.5, 4.0):            # и чужую броню - себе (свой новый объект уже создан)
            asyncio.get_running_loop().call_later(delay, self._sync_armor_both_ways)
        server.update_server_info(force=self)
        if server.world:
            server.world.update_visibility(self)
        LOG.info('RESPAWN done netId=%s (old %s) position=%s', self.net_id, old_id, self.position)

    def _packet_rank(self, ping_id):
        """Порядок обработки пакетов кадра: ping -> чат (CmdSay) -> остальное. Чат не ждёт десятки пакетов движения/боя."""
        srv = self.server
        say = srv.__dict__.get('_say_keys')
        if say is None:
            say = srv._say_keys = {k for k, v in COMMANDS.items() if v.get('method') == 'CmdSay'}
            srv._cmd_ident = next((k for k, v in MESSAGES.items() if v == 'Mirror.CommandMessage'), -1)
        cmd_id = srv._cmd_ident

        def rank(p):
            if len(p) < 2:
                return 2
            ident = p[0] | (p[1] << 8)
            if ident == ping_id:
                return 0
            if ident == cmd_id:
                # This client uses SQLite4-style varuint, NOT LEB128.
                # For example, IDs 128..240 occupy just one byte.
                try:
                    r = Reader(p)
                    r.take(2)
                    net_id = r.uint()
                    component = r.take(1)[0]
                    function, = r.unpack('H')
                    if (getattr(self, 'spawned', False) and net_id == self.net_id
                            and (component, function) in say):
                        return 1
                except ProtocolError:
                    pass  # actual decoder still validates malformed packets
            return 2
        return rank

    def _fast_plain_chat(self, raw, rank):
        if (rank(raw) != 1 or not self.authenticated or not self.spawned or
                getattr(self, '_private_gate', False) or self._closing):
            return False
        # Only plain CmdSay may overtake game commands; slash commands remain
        # ordered with normal authoritative state changes.
        try:
            r = Reader(raw)
            r.take(2); r.uint(); r.take(1); r.unpack('H')
            payload = r.blob() or b''
            r.done()
            if len(payload) > 8192:
                return False
            args = Reader(payload)
            text = args.string() or ''
            args.done()
            return not text.strip().startswith('/')
        except (ProtocolError, UnicodeError):
            return False

    async def _process_game_packet(self, raw):
        started = time.perf_counter()
        self._packet_label = 'unknown'
        await self.handle(raw)
        ms = (time.perf_counter() - started) * 1000.0
        if ms >= 50.0:
            self._slow_packet_count = getattr(self, '_slow_packet_count', 0) + 1
            if time.monotonic() - getattr(self, '_last_slow_packet_warning', 0.0) >= 2.0:
                self._last_slow_packet_warning = time.monotonic()
                LOG.warning('SLOW PACKET netId=%s ms=%.1f count=%s size=%s method=%s',
                            self.net_id, ms, self._slow_packet_count, len(raw), self._packet_label)

    async def _game_packet_worker(self, queue):
        try:
            while True:
                raw = await queue.get()
                await self._process_game_packet(raw)
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception('GAME PACKET WORKER FAILED netId=%s', self.net_id)
            self._closing = True
            self.writer.close()

    async def run(self):
        peer = self.writer.get_extra_info('peername')
        LOG.info('TCP CONNECT %s netId=%s', peer, self.net_id)
        self._outbox_event = asyncio.Event()
        self._writer_task = asyncio.create_task(self._writer_loop())
        game_queue = asyncio.Queue(maxsize=128)
        game_worker = None
        try:
            while True:
                header = await asyncio.wait_for(self.reader.readexactly(4), IDLE_TIMEOUT if self.client_active else LOAD_TIMEOUT)
                if not header:
                    break
                size, = struct.unpack('>I', header)
                if not 8 <= size <= 16 * 1024:
                    raise ProtocolError(f'Telepathy frame length {size}')

                try:
                    data = await asyncio.wait_for(self.reader.readexactly(size), IDLE_TIMEOUT if self.client_active else LOAD_TIMEOUT)
                except asyncio.IncompleteReadError as e:
                    data = e.partial
                    if not data:
                        break

                self._frame_t0 = time.perf_counter()      # для диагностики задержки чата
                _, packets = unbatch(data)
                # Пинги отвечаем первыми: раньше pong ждал обработки всех команд из того же кадра.
                ping_id = self.__dict__.get('_ping_msg_id')
                if ping_id is None:
                    ping_id = next((k for k, v in MESSAGES.items() if v == 'Mirror.NetworkPingMessage'), -1)
                    self._ping_msg_id = ping_id
                rank = self._packet_rank(ping_id)
                if len(packets) > 1:
                    packets.sort(key=rank)
                for raw in packets:
                    if self._closing:
                        break
                    if self._fast_plain_chat(raw, rank):
                        # Plain chat handler contains no blocking I/O or await.
                        # Use the usual authenticated decoder, not a second RPC parser.
                        previous_label = getattr(self, '_packet_label', 'unknown')
                        try:
                            await self.handle(raw)
                        finally:
                            self._packet_label = previous_label
                    elif game_worker is not None:
                        if rank(raw) == 0:
                            previous_label = getattr(self, '_packet_label', 'unknown')
                            try:
                                await self.handle(raw)
                            finally:
                                self._packet_label = previous_label
                        else:
                            await game_queue.put(raw)
                    elif self.authenticated and self.spawned and self.initialized:
                        game_worker = asyncio.create_task(self._game_packet_worker(game_queue))
                        await game_queue.put(raw)
                    else:
                        # Authentication, Ready and initial spawn stay sequential.
                        await self._process_game_packet(raw)
                if self._closing:
                    break
                await asyncio.sleep(0)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except asyncio.TimeoutError:
            LOG.warning('DISCONNECT netId=%s: клиент молчит (spawned=%s, активен=%s, account=%s)',
                        self.net_id, self.spawned, self.client_active, self.account)
        except (ProtocolError, UnicodeError) as exc:
            LOG.warning('DISCONNECT netId=%s: %s', self.net_id, exc)
        except Exception:
            LOG.exception('SESSION ERROR netId=%s', self.net_id)
        finally:
            if game_worker is not None:
                game_worker.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await game_worker
            if LOG.isEnabledFor(10):        # дамп 40 строк на каждый дисконнект - только в DEBUG (сотни строк при большом онлайне)
                LOG.debug('--- TRACE последних событий netId=%s (open_box=%s dead=%s) ---', self.net_id,
                          self.open_box, self.dead)
                for entry in list(self.trace):
                    LOG.debug('TRACE %s', entry)
                LOG.debug('--- конец TRACE ---')
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().create_task(self.server.save_client_log(self.net_id))
            if not self.kicked:         # вытесненная сессия уже сохранена, а у новой свежее состояние
                self.server.store.save(self)
            self.server.persist_tags()
            if self.server.sessions.get(self.net_id) is self:
                self.server.sessions.pop(self.net_id, None)
            if self.spawned:
                self.server.broadcast(message('Mirror.ObjectDestroyMessage', varuint(self.net_id)))
            self._closing = True
            if self._outbox_event is not None:
                self._outbox_event.set()
            if self._writer_task is not None:
                self._writer_task.cancel()
                # раньше ConnectionResetError из writer-задачи вылетал отсюда и обрывал очистку:
                # не логировался TCP CLOSED, не рассылался новый список игроков, копились «Task exception never retrieved»
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._writer_task
                self._writer_task = None
            with contextlib.suppress(Exception):
                self.writer.close()
            with contextlib.suppress(Exception):
                await self.writer.wait_closed()
            LOG.info('TCP CLOSED netId=%s', self.net_id)
            self.server.update_server_info()

    # --- Копьё: бросок ---------------------------------------------------
    def throw_spear(self, item, values):
        server = self.server
        stats = server.gameplay.get('tools', {}).get(item.name, {})
        dmg = float(stats.get('pvp_damage', stats.get('damage', 35)))
        name, dur, skin = item.name, item.durability, item.skin
        slot = 24 + self.selected
        item.amount -= 1
        if item.amount <= 0:
            self.slots.pop(slot, None)
        self.update_slot(slot)
        self.equip_visual()
        impact, t = self.simulate_flight(values[1], values[2], SPEAR_SPEED, ARROW_GRAVITY,
                                         piece_radius=ARROW_PIECE_RADIUS, player_radius=ARROW_PLAYER_RADIUS,
                                         max_time=ARROW_MAX_TIME, player_capsule=True)
        hit = self._flight_hit
        LOG.info('SPEAR thrown by=%s impact=%s flight=%.2fs hit=%s', self.name,
                 tuple(round(c, 1) for c in impact), t, hit[0] if hit else None)
        asyncio.get_running_loop().call_later(t, self.spear_land, name, dur, skin, impact, hit, dmg)

    def spear_land(self, name, dur, skin, impact, hit, dmg):
        server, world = self.server, self.server.world
        if hit and hit[0] == 'player':
            target = hit[1]
            if target.spawned and not target.dead and not self.dead:
                headshot = impact[1] - target.position[1] >= HEAD_MIN_REL_Y
                self.hit_player(target, headshot=headshot, ranged=True, damage=dmg)
        elif hit and hit[0] == 'piece':
            if world is not None and hit[1].net_id in world.entities:
                self.hit_structure(hit[1].net_id, 3.0)
        else:
            for nid, st in list(server.animals.items()):
                if math.dist(st['pos'], impact) < 2.5:
                    self.hit_animal(nid, ranged=True, damage=dmg)
                    break
        if dur > 0:
            dur -= SPEAR_WEAR
            if dur <= 0:
                return                                   # копьё сломалось
        if world is not None:
            server.drop_entity(Item(name, 1, dur, -1, skin), (impact[0], impact[1] + 0.3, impact[2]))

    def pick_pumpkin(self, target, entity):
        server = self.server
        if math.dist(self.position, entity.position) > 6.0:
            return True
        name = server.canonical_item('pumpkin')
        if name is None or not self.can_act():
            return True
        if self.give_item(Item(name, 1)) > 0:
            self.admin_say('Нет места в инвентаре')
            return True
        server.pumpkin_ids.discard(target)
        server.remove_special(target)
        LOG.info('PUMPKIN picked netId=%s by=%s', target, self.name)
        return True

    def craft_parse(self, values):
        """CmdCraftItem: (предмет, количество, скин) -> (канонич. имя | None, количество, скин).
        Клиент шлёт ровно три аргумента: [имя, количество, скин]; скин <= 0 - без скина (-1)."""
        server = self.server
        raw = values[0] if values else None
        name = None
        if isinstance(raw, str):
            name = server.canonical_item(raw)
        elif isinstance(raw, int) and server.world:
            name = next((n for n, rec in server.world.items.items() if rec.get('id') == raw), None)
        ints = [v for v in values[1:] if isinstance(v, int) and not isinstance(v, bool)]
        if len(ints) >= 2:
            amount, skin = ints[0], ints[1]
            if amount <= 0:
                amount = 1
        else:
            amount, skin = (ints[0] if ints and ints[0] > 0 else 1), -1
        return name, amount, (skin if skin >= 0 else -1)

    def note_craft_skin(self, values):
        """Запоминаем скин заказанного крафта: give_item навесит его на результат (в т.ч. из crafting.py)."""
        name, amount, skin = self.craft_parse(values)
        pend = self.__dict__.setdefault('_craft_skins', {})
        LOG.info('CRAFT cmd netId=%s values=%r -> name=%s amount=%s skin=%s', self.net_id, values, name, amount, skin)
        if name and skin >= 0:
            pend.setdefault(name, []).append([skin, amount, time.monotonic()])
        return name, amount, skin

    def instant_craft(self, values):
        """Админ: крафт бесплатно и мгновенно - предмет сразу в инвентарь. True - обработано."""
        server = self.server
        raw = values[0] if values else None
        name = None
        if isinstance(raw, str):
            name = server.canonical_item(raw)
        elif isinstance(raw, int) and server.world:
            name = next((n for n, rec in server.world.items.items() if rec.get('id') == raw), None)
        _n, amount, skin = self.craft_parse(values)
        LOG.info('ADMIN CRAFT args=%r -> %s x%s skin=%s', values, name, amount, skin)
        if name is None:
            return False
        recipe = server.craft_ingredients(name)
        if recipe:
            have = {}
            for it in self.slots.values():
                have[it.name] = have.get(it.name, 0) + it.amount
            missing = []
            for ing, qty in recipe.items():
                canon = server.canonical_item(ing) or ing
                need = qty * amount
                if have.get(canon, 0) < need:
                    missing.append(f'{canon} x{need - have.get(canon, 0)}')
            if missing:
                self.tell('Не хватает для крафта: ' + ', '.join(missing))
                return False
        else:
            LOG.info('ADMIN CRAFT: рецепт %s не найден - ресурсы не проверяются', name)
        mag = self.mag_size(name)
        left = self.give_item(Item(name, amount=amount, ammo=mag if mag else -1, skin=skin))
        if left and server.world:
            server.world.drop(Item(name, amount=left, skin=skin), (self.position[0], self.position[1] + 0.5, self.position[2]))
        return False

    def craft_seconds(self, name):
        """Время крафта предмета в секундах или None, если узнать нельзя."""
        server = self.server
        getter = getattr(server, 'craft_time', None)
        if callable(getter):
            try:
                value = getter(name)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return float(value)
            except Exception:
                LOG.exception('CRAFT_SPEED: server.craft_time(%s) failed', name)
        stats = server.items.get(name, {}) or {}
        for key in CRAFT_TIME_KEYS:
            value = stats.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        return None

    def fast_craft(self, values):
        """CRAFT_SPEED: предмет, который крафтится не дольше CRAFT_SPEED секунд, выдаётся сразу (с оплатой ингредиентами).
        True - обработано, False - отдать в обычную очередь крафта."""
        limit = globals().get('CRAFT_SPEED') or 0
        mult = max(1.0, float(globals().get('CRAFT_TIME_MULT', 1.0) or 1.0))
        if limit <= 0 and mult <= 1.0:
            return False
        server = self.server
        raw = values[0] if values else None
        name = None
        if isinstance(raw, str):
            name = server.canonical_item(raw)
        elif isinstance(raw, int) and server.world:
            name = next((n for n, rec in server.world.items.items() if rec.get('id') == raw), None)
        if name is None:
            return False
        secs = self.craft_seconds(name)
        if secs is None:
            if name not in self.server.__dict__.setdefault('_craft_time_unknown', set()):
                self.server._craft_time_unknown.add(name)
                LOG.info('CRAFT_SPEED: время крафта %s неизвестно (поля %s не найдены) - обычная очередь', name, CRAFT_TIME_KEYS)
            return False
        eff = secs / mult                                 # CRAFT_TIME_MULT: общее ускорение крафта
        delayed = eff > limit                             # дольше порога - выдаём по таймеру (ускоренному), а не сразу
        if delayed and mult <= 1.0:
            return False
        recipe = server.craft_ingredients(name)
        if not recipe:
            return False                                  # без рецепта предмет не отдаём бесплатно
        _n, amount, skin = self.craft_parse(values)
        costs = [(ing, qty * amount) for ing, qty in recipe.items()]
        need = {}
        for ing, qty in costs:
            canon = server.canonical_item(ing) or ing
            need[canon] = need.get(canon, 0) + qty
        for canon, qty in need.items():
            ok, msg = self.pay_cost((canon, qty), 'крафта', dry=True)
            if not ok:
                self.admin_say(msg)
                return False
        for canon, qty in need.items():
            self.pay_cost((canon, qty), 'крафта')
        mag = self.mag_size(name)

        def deliver():
            if not self.spawned or self.writer.is_closing():
                return
            left = self.give_item(Item(name, amount=amount, ammo=mag if mag else -1, skin=skin))
            if left and server.world:
                server.world.drop(Item(name, amount=left, skin=skin), (self.position[0], self.position[1] + 0.5, self.position[2]))
            if delayed:
                self.admin_say(f'Готово: {name} x{amount}')
        if delayed:
            total = eff * amount
            asyncio.get_running_loop().call_later(total, deliver)
            self.admin_say(f'Крафт {name} x{amount}: {total:.0f} с (ускорение x{mult:g})')
            LOG.info('FAST CRAFT netId=%s %s x%s отложен %.1f c (база %.1f c, x%s)', self.net_id, name, amount, total, secs, mult)
        else:
            deliver()
            LOG.info('FAST CRAFT netId=%s %s x%s (%.1f c <= CRAFT_SPEED %.1f)', self.net_id, name, amount, eff, limit)
        return True

    # --- Баны ---------------------------------------------------------------------------------------
    @staticmethod
    def parse_ban_duration(value):
        """30s/15m/2h/7d; 0, perm и permanent означают бессрочно."""
        token = str(value).strip().lower()
        if token in ('0', 'perm', 'permanent', '永久', 'навсегда'):
            return None
        if not token or token[-1] not in 'smhd' or not token[:-1].isdigit():
            raise ProtocolError('срок: 30s, 15m, 2h, 7d или perm')
        amount = int(token[:-1])
        if amount <= 0:
            raise ProtocolError('срок должен быть больше нуля')
        return time.time() + amount * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[token[-1]]

    def ban_command(self, cmd, args):
        server = self.server
        bans = server.load_bans()
        if cmd == 'banlist':
            rows = []
            for account, entry in list(bans.items()):
                if server.ban_reason(account) is None:
                    continue
                if isinstance(entry, dict) and entry.get('expires'):
                    left = max(1, int(float(entry['expires']) - time.time()))
                    duration = f'{left}s'
                    reason = entry.get('reason', '')
                else:
                    duration, reason = 'perm', entry
                rows.append(f'{account} [{duration}] ({reason})')
            self.tell('Баны: ' + (', '.join(rows) or 'нет'))
            return
        if not args:
            raise ProtocolError(f'использование: /{cmd} <игрок|аккаунт>' +
                                (' <срок> [причина]' if cmd == 'ban' else ''))
        try:
            target = self.find_player(args[0])
            account = target.account
        except ProtocolError:
            target, account = None, args[0]
            # Для /unban: если аргумент не PlayFab ID — ищем по сохранённому имени в bans
            if cmd == 'unban' and account not in bans:
                token_l = args[0].lower()
                found = [(acc, e) for acc, e in bans.items()
                         if isinstance(e, dict) and token_l in str(e.get('name', '')).lower()]
                if len(found) == 1:
                    account = found[0][0]
                elif len(found) > 1:
                    names = ', '.join(f"{e.get('name',acc)}({acc})" for acc, e in found)
                    raise ProtocolError(f'несколько совпадений: {names} — укажите точный account ID')
        if cmd == 'unban':
            removed = bans.pop(account, None)
            if removed is None:
                raise ProtocolError(f'{account} не в бане')
            for acc in [k for k, v in list(bans.items()) if isinstance(v, dict) and v.get('linked') == account]:
                bans.pop(acc, None)
            server.save_bans()
            asyncio.get_running_loop().create_task(server.playfab_unban(account, (removed.get('pf') or []) if isinstance(removed, dict) else ()))
            self.tell(f'{account} разбанен (сервер и PlayFab)')
            return
        if account in ADMIN_ACCOUNTS or (target is not None and target.is_admin):
            raise ProtocolError('админа банить нельзя')
        if len(args) < 2:
            raise ProtocolError('использование: /ban <игрок|аккаунт> <30m|2h|7d|perm> [причина]')
        try:
            expires = self.parse_ban_duration(args[1])
            reason = ' '.join(args[2:]) or 'забанен администратором'
        except ProtocolError:
            # Старый формат /ban игрок причина остаётся рабочим как бессрочный бан.
            expires = None
            reason = ' '.join(args[1:]) or 'забанен администратором'
        server.punish(target, 'ban', reason, expires, by=self.name, account=account)
        term = 'навсегда' if expires is None else time.strftime('%Y-%m-%d %H:%M', time.localtime(expires))
        self.tell(f'{account} забанен до {term}: {reason}')
        LOG.info('ADMIN BAN by=%s account=%s expires=%s reason=%s', self.name, account, expires, reason)

    # --- Команды для всех игроков: /kit, /tpa -----------------------------------------------------
    def tell(self, text):
        self.send(self.rpc('Oxide.PlayerManager', 'RpcSay', 'Server', text))

    def pending_clear(self):
        pending = self.__dict__.get('_pending_moves')
        if pending:
            pending.clear()          # накопленные движения дальних игроков больше не нужны

    def player_command(self, parts):
        cmd, args = parts[0].lower(), parts[1:]
        if cmd in ('tp','tpaccept'):
            if cmd=='tpaccept': args=['accept']
            cmd='tpa'
        if cmd=='kits': cmd='kit'
        if cmd=='tgcode':
            self.tell('Старый /tgcode отключён. Для новой привязки зайди на сервер и получи 5-символьный код в сообщении кика, затем отправь боту /link КОД.')
            return
        if cmd=='claim':
            if not getattr(self.server,'tg_store',None):
                self.tell('Telegram не настроен');return
            from tg_store import apply_pending
            applied=apply_pending(self.server,self)
            waiting=len(self.server.tg_store.pending(self.account))
            self.tell(f'Начислений: {len(applied)}; ожидают: {waiting}')
            return
        if cmd == 'opti':
            mode = (args[0].lower() if args else '')
            on = (not self.__dict__.get('opti')) if mode not in ('on', 'off') else mode == 'on'
            self.opti = on
            self.tell('Режим /opti ' + ('ВКЛЮЧЁН: сервер шлёт вам только ближних игроков (до %d м) - меньше лагов. Повторите /opti, чтобы выключить.' % OPTI_MOVE_RADIUS
                                        if on else 'выключен'))
            if on:
                self.pending_clear()
            return
        if self.dead or not self.spawned:
            return
        try:
            (self.kit_command if cmd == 'kit' else self.tpa_command)(args)
        except Exception as exc:
            LOG.exception('PLAYER CMD %s failed', cmd)
            self.tell(f'Ошибка команды: {exc}')

    def kit_command(self, args):
        server = self.server
        name = args[0].lower() if args else ''
        tier = self.privilege
        privileged_kit = getattr(config, 'PRIVILEGE_KITS', {}).get(tier)
        if name == 'privilege' and privileged_kit:
            cd, items = privileged_kit
        elif name not in KITS:
            self.tell('Киты: /kit scrap (600 скрапа, 1.5 ч), /kit home (2 ч), /kit pvp (2 ч)')
            return
        else:
            cd, items = KITS[name]
        path = HERE / KIT_FILE
        data = getattr(server, 'kit_data', None)
        if data is None:
            try:
                data = json.loads(path.read_text('utf-8'))
            except (OSError, ValueError):
                data = {}
            server.kit_data = data
        now = time.time()
        last = data.get(self.account, {}).get(name, 0)
        if now - last < cd:
            left = int(cd - (now - last))
            self.tell(f'Кит {name} будет доступен через {left // 3600} ч {left % 3600 // 60} мин {left % 60} с')
            return
        given = []
        for item_name, amount in items:
            canon = server.canonical_item(item_name)
            if canon is None:
                LOG.warning('KIT %s: предмета %s нет в игре', name, item_name)
                continue
            left = self.give_item(Item(canon, amount=amount))
            if left and server.world:
                server.world.drop(Item(canon, amount=left), (self.position[0], self.position[1] + 0.5, self.position[2]))
            given.append(f'{canon} x{amount}')
        data.setdefault(self.account, {})[name] = now
        with contextlib.suppress(OSError):
            path.write_text(json.dumps(data), 'utf-8')
        self.tell(f'Кит {name} получен: ' + ', '.join(given) + ' (что не влезло - упало рядом)')
        LOG.info('KIT %s by=%s items=%s', name, self.name, given)

    def tpa_command(self, args):
        server = self.server
        reqs = server.__dict__.setdefault('tpa_requests', {})
        if not args:
            self.tell('/tpa <ник> - запрос телепорта к игроку, /tpa accept - принять запрос')
            return
        if args[0].lower() == 'accept':
            req = reqs.pop(self.net_id, None)
            if req is None or time.monotonic() - req[1] > TPA_TIMEOUT:
                self.tell('Нет активных запросов на телепорт')
                return
            src = server.sessions.get(req[0])
            if src is None or not src.spawned or src.dead:
                self.tell('Игрок уже недоступен')
                return
            src.position = self.position
            src._motion = None
            src.send(src.rpc('Oxide.PlayerManager', 'RpcForcePosition', src.position))
            if server.world:
                server.world.update_visibility(src)
            src.tell('Телепортация...')
            self.tell(f'{src.name} телепортирован к вам')
            LOG.info('TPA %s -> %s', src.name, self.name)
            return
        token = ' '.join(args).lower()
        found = [s for s in server.sessions.values() if s.spawned and s is not self and token in s.name.lower()]
        exact = [s for s in found if s.name.lower() == token]
        found = exact or found
        if not found:
            self.tell('Игрок не найден')
            return
        if len(found) > 1:
            self.tell('Найдено несколько игроков: ' + ', '.join(s.name for s in found[:5]))
            return
        target = found[0]
        reqs[target.net_id] = (self.net_id, time.monotonic())
        self.tell(f'Запрос отправлен {target.name}')
        target.tell(f'{self.name} хочет телепортироваться к вам. Принять: /tpa accept ({int(TPA_TIMEOUT)} сек)')
