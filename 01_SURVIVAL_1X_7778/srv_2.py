from boot import *
from boot import _optional_module, _StubCrafting, _StubStore, _HERE_DIR
import config
from config import *


class SrvPart2:
    def lock_delta_raw(self, net_id, lock):
        """Пакет SyncVar Lock (lockType, locked) без RPC; None - если компонента Lock нет."""
        entity = self.world.entities.get(net_id) if self.world else None
        comp = self.real_comp(entity.prefab, 'Lock') if entity else None
        data = self.lock_initial_bytes(net_id, lock, None) if comp is not None else None
        if data is None:
            return None
        body = struct.pack('<Q', 0) + varuint(3) + data
        return message('Mirror.EntityStateMessage', varuint(net_id)
                       + blob(varuint(1 << comp) + bytes([len(body) & 255]) + body))

    def send_lock_visual(self, net_id, lock, session=None, mount_first=False, quiet=False):
        """Замок на двери/ящике. LOCK_DELTA: точечное обновление SyncVar Lock (lockType, locked) без пересоздания
        двери (пересоздание оставляло копии). Выкл (/lockdelta off): destroy, через 0.3 с - новый спавн."""
        entity = self.world.entities.get(net_id) if self.world else None
        if entity is None:
            return 0
        if LOCK_MODE == 'off':
            return 0
        targets = [session] if session is not None else \
            [s for s in list(self.sessions.values()) if s.spawned and net_id in s.visible]
        if LOCK_DELTA:
            comp = self.real_comp(entity.prefab, 'Lock')
            if comp is None:
                return 0
            data = lock_delta = self.lock_initial_bytes(net_id, lock, None)
            if data is None:
                return 0
            # маска изменённых полей (оба) + поля как в начальном состоянии
            body = struct.pack('<Q', 0) + varuint(3) + data
            raw = message('Mirror.EntityStateMessage', varuint(net_id)
                          + blob(varuint(1 << comp) + bytes([len(body) & 255]) + body))
            item = str(lock.get('item', 'keylock')).lower()
            mount_name = next((v for k, v in LOCK_VISUAL_NAMES.items() if k in item), item)
            mounts = [self.piece_rpc(net_id, 'Lock', h, string(mount_name)) for h in LOCK_MOUNT_RPC_HASHES] \
                if LOCK_USE_RPC else []
            toggles = [self.piece_rpc(net_id, 'Lock', h, b'\x01' if lock.get('locked') else b'\x00')
                       for h in LOCK_KEYLOCK_RPC_HASHES] if LOCK_USE_RPC else []
            mount, toggle = bool(mounts), bool(toggles)
            for s in targets:
                s.send(raw)
                done = self.lock_mounted.setdefault(s, set())      # по объекту сессии: после перезахода монтируем заново
                if mounts and (mount_first or net_id not in done):
                    for m in mounts:
                        if m is not None:
                            s.send(m)                   # модель замка (OnStartClient монтирует только при спавне)
                    done.add(net_id)
                for t in toggles:
                    if t is not None and not quiet:
                        s.send(t)                       # анимация/звук закрыт-открыт
            LOG.debug('LOCK delta netId=%s comp=%s bytes=%s to=%s rpc=%s', net_id, comp, body.hex(), len(targets),
                     bool(mount or toggle))
            if mount_first and LOCK_MOUNT_RESPAWN:
                # модель замка клиент монтирует только при появлении объекта (OnStartClient): один раз пересоздаём
                self.respawn_entity(net_id, targets)
            return len(targets)
        for s in targets:
            s.send(message('Mirror.ObjectDestroyMessage', varuint(net_id)))

            def later(s=s):
                if s.spawned and net_id in self.world.entities:
                    self._spawn_account = s.account
                    s.send(self.world.spawn_message(entity))
                    self._spawn_account = None
                    self.send_piece_hp(s, net_id)
            asyncio.get_running_loop().call_later(0.3, later)
        LOG.info('LOCK respawn netId=%s mode=%s to=%s', net_id, LOCK_MODE, len(targets))
        return len(targets)

    def send_door_state(self, net_id, opened, session=None):
        """Door.RpcInteract(bool opened) всем, кто видит дверь."""
        if LOCK_DOOR_RESPAWN and LOCK_MODE != 'off' and (net_id in self.locks or LOCK_DOOR_MODE == 'snap') \
                and self.world and net_id in self.world.entities:
            # у двери с замком RPC клиент игнорирует: пересоздаём деталь с состоянием Door.opened + Lock
            self.doors[net_id] = bool(opened)
            entity = self.world.entities[net_id]
            targets = [session] if session is not None else \
                [s for s in list(self.sessions.values()) if s.spawned and net_id in s.visible]
            raw = self.piece_rpc(net_id, 'Door', DOOR_RPC_HASH, b'\x01' if opened else b'\x00')

            def snap(state=bool(opened)):       # если клиент RPC проигнорировал - принудительно ставим состояние
                if self.doors.get(net_id) != state or net_id not in self.world.entities:
                    return
                for s in targets:
                    if s.spawned and net_id in s.visible:
                        # сначала убираем старый объект, иначе клиент получает вторую копию двери
                        s.send(message('Mirror.ObjectDestroyMessage', varuint(net_id)))

                        def respawn(s=s):
                            if s.spawned and net_id in self.world.entities and net_id in s.visible:
                                self._spawn_account = s.account
                                s.send(self.world.spawn_message(self.world.entities[net_id]))
                                self._spawn_account = None
                                self.send_piece_hp(s, net_id)
                        asyncio.get_running_loop().call_later(LOCK_RESPAWN_DELAY, respawn)
            lock = self.locks.get(net_id) or {}
            trick = LOCK_DOOR_MODE == 'unlock' and lock.get('locked')
            if trick:
                # клиент не анимирует дверь, пока видит замок запертым: на миг показываем его открытым
                open_raw = self.lock_delta_raw(net_id, dict(lock, locked=False))
                if open_raw is None:
                    trick = False
            for s in targets:
                if trick:
                    s.send(open_raw)
                if raw is not None:
                    s.send(raw)                  # анимация
            if trick:
                def relock(group=list(targets)):
                    current = self.locks.get(net_id)
                    back = self.lock_delta_raw(net_id, current) if current else None
                    if back is not None:
                        for s in group:
                            if s.spawned and net_id in s.visible:
                                s.send(back)
                asyncio.get_running_loop().call_later(LOCK_DOOR_UNLOCK_HOLD, relock)
            if LOCK_DOOR_SNAP:
                asyncio.get_running_loop().call_later(LOCK_DOOR_SNAP_DELAY, snap)
            return len(targets)
        raw = self.piece_rpc(net_id, 'Door', DOOR_RPC_HASH, b'\x01' if opened else b'\x00')
        if raw is None:
            LOG.warning('DOOR netId=%s: в манифесте у префаба нет компонента Door (есть: %s)', net_id,
                        self.piece_comp_names(net_id))
            return 0
        if session is not None:
            session.send(raw)
            return 1
        count = 0
        for s in list(self.sessions.values()):
            if s.spawned and net_id in s.visible:
                s.send(raw)
                count += 1
        return count

    def send_piece_grade(self, net_id, tier, session=None, sound=False, grade_id=None):
        """BuildingPiece.RpcUpdateGrade(gradeId): клиент меняет материал детали (дерево/камень/металл)."""
        gid = GRADE_ID_BY_TIER.get(tier, 0) if grade_id is None else grade_id
        raw = self.piece_rpc(net_id, 'BuildingPiece', GRADE_RPC_HASH, varint(gid))
        if raw is None:
            return
        extra = self.piece_rpc(net_id, 'BuildingPiece', BUILD_SOUND_RPC_HASH) if sound else None
        targets = [session] if session is not None else \
            [s for s in list(self.sessions.values()) if s.spawned and net_id in s.visible]
        for s in targets:
            s.send(raw)
            if extra is not None:
                s.send(extra)

    def resolve_player(self, net_id):
        """Only current, live network identities may receive player damage.

        Never map a retired respawn netId to the new player: that made
        shooting a client-side ghost damage the real, respawned player.
        """
        target = self.sessions.get(net_id)
        if (target is None or target.net_id != net_id or not target.spawned
                or target.respawning or target.dead or target.kicked
                or target.writer.is_closing()):
            return None
        return target

    def retire_entity(self, entity, _revoked_finish=False):
        net_id = entity.net_id
        # REVOKED_PIECE_DEATH_RPC_V1
        if not _revoked_finish and getattr(entity, 'kind', None) == 'piece':
            _pending = self.__dict__.setdefault('_revoked_piece_death_pending', {})
            if _pending.get(net_id) is entity:
                return
            if ('/construction/' in (getattr(entity, 'prefab', '') or '').lower()):
                from piece_death_fx import notify as _death_notify
                if _death_notify(self, entity):
                    try:
                        loop = asyncio.get_running_loop()
                        _pending[net_id] = entity
                        entity.health = 0
                        loop.call_later(0.16, self.retire_entity, entity, True)
                        return
                    except RuntimeError:
                        _pending.pop(net_id, None)
        elif _revoked_finish:
            self.__dict__.get('_revoked_piece_death_pending', {}).pop(net_id, None)
        try:
            self.world.retire(entity)
        except Exception:
            LOG.exception('retire failed netId=%s', net_id)
        self.forget_piece(net_id)
        # Фантомы: world.retire гасит объект только у тех, у кого он числится в visible. Если список
        # рассинхронизирован (респавн, смена зоны видимости, перезаход замка/двери), объект с коллизией
        # оставался у клиента. Шлём Destroy ВСЕМ и повторяем чуть позже (гонка с отложенным respawn_entity).
        self._destroy_everywhere(net_id)
        try:
            loop = asyncio.get_running_loop()
            loop.call_later(0.6, self._destroy_everywhere, net_id)
            loop.call_later(2.5, self._destroy_everywhere, net_id)
        except RuntimeError:
            pass

    def _destroy_everywhere(self, net_id):
        world = self.world
        if world is not None and net_id in world.entities:
            return              # id уже занят заново (новая деталь) - не трогаем
        pend = self.__dict__.get('_resp_pending')
        if pend:
            for key in [k for k in pend if k[1] == net_id]:
                pend.discard(key)
        for s in list(self.sessions.values()):
            if s.spawned and not s.respawning and not s.writer.is_closing():
                s.send(message('Mirror.ObjectDestroyMessage', varuint(net_id)))
            s.visible.discard(net_id)

    COLLAPSE_LINK = 3.6          # м: детали ближе этого расстояния считаются соседями (опорой друг для друга)
    COLLAPSE_RADIUS = 20.0       # м: обрушаются только беспорные детали не дальше этого от точки сноса

    def queue_collapse(self, pos):
        """Проверка опоры после сноса: все снесённые за ~0.1 с детали обрабатываются ОДНИМ проходом
        (раньше - полный обход построек после каждой детали: при взрыве по базе сервер вставал на секунды)."""
        pts = self.__dict__.setdefault('_collapse_pts', [])
        pts.append(tuple(pos))
        if len(pts) > 1:
            return
        def run():
            batch, self._collapse_pts = self._collapse_pts, []
            try:
                self.collapse_unsupported(batch)
            except Exception:
                LOG.exception('collapse batch failed')
        try:
            asyncio.get_running_loop().call_later(0.1, run)
        except RuntimeError:
            run()

    def collapse_unsupported(self, near):
        """Детали, не связанные цепочкой соседей с фундаментом, рядом с точкой near разрушаются (без летающих стен).
        Поиск соседей через пространственную сетку (раньше - перебор каждый с каждым + list.remove, секунды на снос)."""
        world = self.world
        if not world:
            return
        entities = world.entities
        special = self.special_ids
        nodes = {}                                   # net_id -> entity (порядок как в self.built, без дублей)
        for b in self.built:
            nid = b['id']
            if nid in nodes or nid not in entities or '/construction/' not in b['prefab'] or nid in special:
                continue
            nodes[nid] = entities[nid]
        link = self.COLLAPSE_LINK
        inv = 1.0 / link
        grid = {}
        seen = set()
        queue = []
        for e in nodes.values():
            p = e.position
            grid.setdefault((int(p[0] // link), int(p[1] // link), int(p[2] // link)), []).append(e)
            if 'foundation' in e.prefab.lower():
                seen.add(e.net_id)
                queue.append(e)
        dist = math.dist
        while queue:
            cur = queue.pop()
            cp = cur.position
            cx, cy, cz = int(cp[0] // link), int(cp[1] // link), int(cp[2] // link)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        cell = grid.get((cx + dx, cy + dy, cz + dz))
                        if not cell:
                            continue
                        for e in cell:
                            if e.net_id not in seen and dist(e.position, cp) < link:
                                seen.add(e.net_id)
                                queue.append(e)
        radius = self.COLLAPSE_RADIUS
        pts = list(near) if near and isinstance(near[0], (tuple, list)) else [near]
        for nid, e in nodes.items():
            if nid not in seen and any(dist(e.position, p) < radius for p in pts):
                LOG.info('COLLAPSE netId=%s prefab=%s (нет опоры)', e.net_id, e.prefab)
                self.retire_entity(e)

    def damage_piece(self, entity, amount, explosive=False):
        prefab = (entity.prefab or '').lower()
        # REVOKED_PIECE_DYING_DAMAGE_GUARD_V1
        if self.__dict__.get('_revoked_piece_death_pending', {}).get(entity.net_id) is entity:
            return True
        if 'turret' in prefab:
            if TURRET_INDESTRUCTIBLE:
                return False              # турель не ломается ничем
            amount = 1e9 if explosive else TURRET_HIT_DAMAGE   # ракета и C4 сносят турель сразу, остальное - по TURRET_HIT_DAMAGE
        if 'guntrap' in prefab:
            if GUNTRAP_INDESTRUCTIBLE:
                return False
            amount = 1e9 if explosive else GUNTRAP_HIT_DAMAGE
        # Урон по ящикам/печам: масштабируем инструментальный урон (не взрыв), но не обрезаем до фиксированных 20 HP.
        # Раньше amount = 20.0 прибивало любой урон, из-за чего взрывы тоже снимали только 20 HP.
        if not explosive and any(key in prefab for key in ('storage_box', 'furnace')):
            amount = min(amount, BOX_MAX_TOOL_DAMAGE) if 'BOX_MAX_TOOL_DAMAGE' in globals() else amount
        ent = self.piece_hp_entry(entity.net_id)
        ent[0] -= amount
        self.piece_last_hit[entity.net_id] = time.monotonic()
        self.sync_piece_hp(entity.net_id)
        if ent[0] <= 0:
            self.spill_container(entity)                 # содержимое ящика/печи/шкафа выпадает мешками
            pos = tuple(entity.position)
            self.retire_entity(entity)
            self.queue_collapse(pos)
            return True
        return False

    def cupboard_update(self, cid, consume):
        """Шкаф защищает постройки в радиусе, пока в нём есть ресурсы (UPKEEP_ITEMS): consume=True списывает
        плату за интервал гниения. Шлёт клиентам SyncVar Cupboard (protectedTime в минутах, costItem*)."""
        world = self.world
        cupboard = world.entities.get(cid) if world else None
        if cupboard is None or not self.cupboards.get(cid):
            return False
        # цена содержания по материалу каждой детали: дерево - log, камень - stone, металл - metal.fragment
        rates = {k: 0.0 for k in UPKEEP_ITEMS}
        # Пространственный индекс мира вместо полного прохода по всем сущностям.
        # World.candidates охватывает квадрат 700x700 м, заведомо больше радиуса шкафа.
        radius2 = CUPBOARD_RADIUS * CUPBOARD_RADIUS
        cx, _, cz = cupboard.position
        for e in world.candidates(cupboard.position):
            if e.kind != 'piece' or e.net_id in self.special_ids:
                continue
            dx = e.position[0] - cx
            dz = e.position[2] - cz
            if dx * dx + dz * dz >= radius2:
                continue
            low = (e.prefab or '').lower()
            if any(k in low for k in ('door.armored', 'door.metal', 'door_armored', 'door_metal')):
                key = UPKEEP_ITEMS[2]
            elif ('door' in low and 'doorway' not in low) or 'gate' in low:
                key = UPKEEP_ITEMS[0]
            else:
                key = UPKEEP_ITEMS[max(0, min(len(UPKEEP_ITEMS), self.piece_hp_entry(e.net_id)[2]) - 1)]
            rates[key] += CUPBOARD_UPKEEP
        count = sum(1 for v in rates.values() if v > 0)
        box = self.boxes.get(cid)
        slots = box['slots'] if box else {}
        if consume:
            acc_map = self.__dict__.setdefault('upkeep_acc', {})
            accs = acc_map.setdefault(cid, {})
            for name, rate in rates.items():
                if rate <= 0:
                    continue
                acc = accs.get(name, 0.0) + rate * (DECAY_INTERVAL_TICKS * 0.1 / 60.0)
                take = int(acc)
                accs[name] = acc - take
                for uid in sorted(slots):
                    if take <= 0:
                        break
                    item = slots[uid]
                    if item.name == name:
                        used = min(take, item.amount)
                        item.amount -= used
                        take -= used
                        if item.amount <= 0:
                            del slots[uid]
                        for sess in list(self.sessions.values()):
                            if sess.open_box == cid:
                                sess.send_box_slot(box, uid)
        stock = {n: sum(it.amount for it in slots.values() if it.name == n) for n in rates}
        mins = [stock[n] / r for n, r in rates.items() if r > 0]
        minutes = float(int(min(mins))) if mins else 0.0
        cost = tuple(int(math.ceil(round(rates[n] * 1440, 6))) for n in UPKEEP_ITEMS)
        state = (minutes, cost)
        states = self.__dict__.setdefault('cup_state', {})
        if states.get(cid) != state:
            states[cid] = state
            comp = self.real_comp(cupboard.prefab, 'Cupboard')
            if comp is not None:
                body = struct.pack('<Q', 0) + varuint(15) + struct.pack('<f', minutes) + b''.join(varint(c) for c in cost)
                raw = message('Mirror.EntityStateMessage', varuint(cid)
                              + blob(varuint(1 << comp) + bytes([len(body) & 255]) + body))
                for sess in list(self.sessions.values()):
                    if sess.spawned and cid in sess.visible:
                        sess.send(raw)
        return minutes > 0

    def find_item(self, *keys, exclude=()):
        """Имя предмета из списка клиента: сначала точное совпадение, затем самое короткое имя с ключом.
        None - такого предмета нет (неизвестные предметы клиент не переживает, поэтому не выдумываем)."""
        known = self.known_items()
        for key in keys:
            if key in known:
                return known[key]
        for key in keys:
            for low, name in sorted(known.items(), key=lambda kv: (len(kv[0]), kv[0])):
                if key in low and not any(x in low for x in exclude):
                    return name
        return None

    def hq_ore_name(self):
        """Имя руды высшего качества в списке предметов клиента (None - такой руды нет)."""
        name = self.find_item('hq.metal.ore', 'hqmetal.ore', 'hq.metal_ore')
        if name is None:
            name = next((n for low, n in self.known_items().items() if 'hq' in low and 'ore' in low), None)
        return name

    def charcoal_item(self):
        return self.find_item(*CHARCOAL_KEYS, exclude=('ore', 'charge'))

    @staticmethod
    def is_ore(name):
        low = name.lower()
        return low.endswith('.ore') or 'ore' in low.split('.')

    def furnace_put(self, slots, name, amount, touched):
        """Кладёт amount предметов в выходные слоты печи. Возвращает, сколько поместилось."""
        limit = self.items.get(name, {}).get('stack', 1)
        left = amount
        for uid in FURNACE_OUT_SLOTS:
            if left and uid in slots and slots[uid].name == name and slots[uid].amount < limit:
                n = min(left, limit - slots[uid].amount)
                slots[uid].amount += n
                left -= n
                touched.add(uid)
        for uid in FURNACE_OUT_SLOTS:
            if left and uid not in slots:
                n = min(left, limit)
                slots[uid] = Item(name, n)
                left -= n
                touched.add(uid)
        return amount - left

    def furnace_anim(self, cid, on, session=None):
        """Анимация/звук горения печки: SyncVar-флаг SmeltingStation для всех, кто её видит (шлём только при смене)."""
        st = self.furnaces.get(cid)
        if st is None or not FURNACE_ANIM_SYNC or (session is None and st.get('anim', False) == on):
            return
        if session is None:
            st['anim'] = on
        entity = self.world.entities.get(cid) if self.world else None
        comp = self.real_comp(entity.prefab, 'SmeltingStation') if entity is not None else None
        if comp is None:
            LOG.info('FURNACE anim: у netId=%s нет компонента SmeltingStation', cid)
            return
        if config.FURNACE_ONFLAG_BIT == 0:       # SmeltingStation: burning(Bool, бит 0) + progress(Float, бит 1) - шлём оба, анимация может зависеть от progress
            body = struct.pack('<Q', 0) + varuint(3) + bytes([1 if on else 0]) + struct.pack('<f', 0.5 if on else 0.0)
        else:
            body = struct.pack('<Q', 0) + varuint(1 << config.FURNACE_ONFLAG_BIT) + bytes([1 if on else 0])
        raw = message('Mirror.EntityStateMessage', varuint(cid) + blob(varuint(1 << comp) + bytes([len(body) & 255]) + body))
        targets = [session] if session is not None else \
            [s for s in list(self.sessions.values()) if s.spawned and cid in s.visible]
        rpcs = []
        for rpc_comp in sorted({comp, comp + 1}):         # индекс компонента мог сместиться на скрытый BuildingPiece: шлём в оба
            for rpc_hash in config.furnace_burn_hashes():     # RpcBurn(bool): именно он включает огонь, свет и звук на модели
                rpcs.append(message('Mirror.RpcMessage', varuint(cid) + bytes([rpc_comp]) + struct.pack('<H', rpc_hash)
                                    + blob(b'\x01' if on else b'\x00')))
        for sess in targets:
            sess.send(raw, *rpcs)
        LOG.info('FURNACE anim netId=%s on=%s comp=%s bit=%s rpcs=%s', cid, on, comp, config.FURNACE_ONFLAG_BIT, len(rpcs))

    def smelt_result(self, name):
        low = name.lower()
        if 'hq' in low and 'ore' in low:                     # руда высшего качества -> металл высшего качества
            return self.find_item('hq.metal', 'hqmetal', exclude=('ore', 'door', 'wall', 'gate'))
        if name.lower() in SMELT_TO_CHARCOAL:
            return self.charcoal_item()
        if name in SMELT_RECIPES and SMELT_RECIPES[name] in self.items:
            return SMELT_RECIPES[name]
        if name.startswith('raw.') and 'cooked.' + name[4:] in self.items:
            return 'cooked.' + name[4:]
        return None

    def furnace_switch(self, cid, on):
        box = self.boxes.get(cid)
        if not box or box.get('panel', '').lower() != FURNACE_PANEL:
            return
        st = self.furnaces.setdefault(cid, {'on': False, 'burn': 0.0, 'prog': 0.0})
        st['on'] = on
        LOG.info('FURNACE netId=%s on=%s', cid, on)
        self.furnace_anim(cid, on)

    def furnace_tick(self, dt=1.0):
        from rate_control import current_rate
        current_rate()  # picks up changes on both X3 and HVH without restart
        world = self.world
        for cid, st in list(self.furnaces.items()):
            box = self.boxes.get(cid)
            if box is None or (world and cid not in world.entities):
                self.furnaces.pop(cid, None)
                continue
            if not st['on']:
                continue
            slots, touched = box['slots'], set()
            inp = slots.get(FURNACE_INPUT_SLOT)
            result = self.smelt_result(inp.name) if inp else None
            if result is None:
                st['on'], st['prog'] = False, 0.0
                LOG.info('FURNACE netId=%s off: нечего плавить', cid)
                continue
            if st['burn'] <= 0:
                fuel = slots.get(FURNACE_FUEL_SLOT)
                if fuel is None or fuel.name not in FURNACE_FUEL:
                    st['on'] = False
                    LOG.info('FURNACE netId=%s off: нет топлива', cid)
                    continue
                st['burn'] = FURNACE_FUEL[fuel.name]
                fuel.amount -= 1
                if fuel.amount <= 0:
                    del slots[FURNACE_FUEL_SLOT]
                touched.add(FURNACE_FUEL_SLOT)
            st['burn'] -= dt
            st['prog'] += dt * max(0.25, float(config.RATE_GATHER))
            # Process the full rate: a furnace must smelt more than one item per tick at x10.
            while st['prog'] >= SMELT_TIME and inp is not None and inp.amount > 0:
                if self.furnace_put(slots, result, 1, touched) < 1:
                    st['on'], st['prog'] = False, 0.0       # выход забит
                    LOG.info('FURNACE netId=%s off: выход полон', cid)
                else:
                    st['prog'] -= SMELT_TIME
                    coal = self.charcoal_item() if self.is_ore(inp.name) else None
                    if coal:
                        self.furnace_put(slots, coal, ORE_CHARCOAL_BONUS, touched)   # уголь за руду
                    inp.amount -= 1
                    if inp.amount <= 0:
                        del slots[FURNACE_INPUT_SLOT]
                    touched.add(FURNACE_INPUT_SLOT)
            for uid in touched:
                for sess in list(self.sessions.values()):
                    if sess.open_box == cid:
                        sess.send_box_slot(box, uid)
        for cid, st in list(self.furnaces.items()):         # анимация следует за итоговым состоянием
            self.furnace_anim(cid, bool(st['on']))

    # --- Животные как руды: статичные, не нападают ----------------------------------------------
    def populate_animals(self):
        world = self.world
        if world is None:
            return 0
        rng = random.Random(ANIMAL_SEED)
        terrain = getattr(world, 'terrain', None)
        trees = [e.position for e in world.entities.values() if e.kind == 'tree']
        n_trees = len(trees) or 1000
        total = {}
        self._animal_spawn_grid = {}
        try:
            return self._populate_animals_with_grid(world, rng, terrain, trees, n_trees, total)
        finally:
            self.__dict__.pop('_animal_spawn_grid', None)

    def _populate_animals_with_grid(self, world, rng, terrain, trees, n_trees, total):
        for kind, ratio in ANIMAL_PER_TREE.items():
            if self.animal_prefab(kind) not in world.pieces or kind not in ANIMAL_STATS:
                continue
            target = max(1, int(n_trees * ratio))
            count = attempts = 0
            while count < target and attempts < target * 60:
                attempts += 1
                if trees and rng.random() < ANIMAL_NEAR_TREES:
                    tx, _, tz = trees[rng.randrange(len(trees))]
                    ang, dist = rng.uniform(0, 2 * math.pi), rng.uniform(10.0, ANIMAL_TREE_RADIUS)
                    x, z = tx + math.cos(ang) * dist, tz + math.sin(ang) * dist
                else:
                    x, z = rng.uniform(-1450, 1450), rng.uniform(-1450, 1450)
                if terrain is not None:
                    y = terrain.height(x, z)
                    if y < ANIMAL_MIN_HEIGHT + 0.5 or y > 240:
                        continue
                    if max(abs(terrain.height(x + 2, z) - y), abs(terrain.height(x, z + 2) - y)) / 2 > 1.0:
                        continue
                if world.ore_blocked(x, z):          # города, радтауны, заправки, сейфзоны и дороги
                    continue
                if self.spawn_animal(kind, (x, z)):
                    count += 1
            total[kind] = count
        LOG.info('ANIMALS placed: %s (trees=%s)', total, n_trees)
        return sum(total.values())

    # --- Мешки при разрушении контейнеров --------------------------------------------------------
    def spill_container(self, entity):
        """Содержимое разрушенной печи/шкафа/ящика выпадает мешками по BAG_CAPACITY слотов (как у обычного ящика)."""
        nid = entity.net_id
        box = self.boxes.get(nid)
        if not box or not box['slots'] or nid in self.backpacks:
            return
        low = (self.piece_info.get(nid) or entity.prefab or '').lower()
        if nid not in self.crate_meta and not any(k in low for k in BAG_DROP_KEYS):
            return
        items = [i for _, i in sorted(box['slots'].items())]
        pos = entity.position
        for n in range(0, len(items), BAG_CAPACITY):
            ang = (n // BAG_CAPACITY) * 2.4
            off = 0.8 if n else 0.0
            at = (pos[0] + math.sin(ang) * off, pos[1], pos[2] + math.cos(ang) * off)
            left = self.spawn_backpack(items[n:n + BAG_CAPACITY], at, cap=BAG_CAPACITY)
            if left:
                LOG.warning('BAG: не создан мешок, предметов потеряно: %s', len(left))
        LOG.info('BAGS spilled netId=%s items=%s', nid, len(items))

    # --- Переработчики ---------------------------------------------------------------------------
    def craft_ingredients(self, name):
        """Ингредиенты крафта предмета {имя: кол-во} из манифеста/крафтера; пусто - рецепта нет."""
        def norm(obj):
            out = {}
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        out[str(k)] = int(v)
                    elif isinstance(v, dict) and 'amount' in v:
                        out[str(k)] = int(v['amount'])
            elif isinstance(obj, (list, tuple)):
                for e in obj:
                    if isinstance(e, dict):
                        n = e.get('item') or e.get('name') or e.get('id')
                        a = e.get('amount', e.get('count', e.get('qty', 1)))
                        if n is not None and isinstance(a, (int, float)):
                            out[str(n)] = int(a)
                    elif isinstance(e, (list, tuple)) and len(e) == 2 and isinstance(e[1], (int, float)):
                        out[str(e[0])] = int(e[1])
            return out
        keys = ('ingredients', 'recipe', 'craft', 'cost', 'requires', 'requirements')
        stats = self.items.get(name, {})
        for k in keys:
            r = norm(stats.get(k))
            if r:
                return r
        for tbl in ('recipes', 'crafting', 'craft_recipes'):
            data = self.gameplay.get(tbl)
            if isinstance(data, dict) and name in data:
                entry = data[name]
                r = norm(entry) if not isinstance(entry, dict) or not any(k in entry for k in keys) else \
                    next((norm(entry[k]) for k in keys if k in entry and norm(entry[k])), {})
                if r:
                    return r
        mod = _optional_module('crafting')
        for attr in ('RECIPES', 'recipes', 'CRAFT_RECIPES'):
            data = getattr(mod, attr, None) if mod else None
            if isinstance(data, dict) and name in data:
                entry = data[name]
                r = norm(entry.get('ingredients') or entry.get('items') or entry) if isinstance(entry, dict) else norm(entry)
                if r:
                    return r
        return {}

    def recycle_yield(self, name):
        """Что даёт 1 единица name: RECYCLE_RATIO (80%) от её крафта; нет рецепта - запасная таблица."""
        low = name.lower()
        if any(k in low for k in RECYCLE_RAW):
            return []                      # сырьё не перерабатывается
        result = []
        for ing, amount in self.craft_ingredients(name).items():
            canon = self.canonical_item(ing)
            n = int(amount * RECYCLE_RATIO)          # округляем вниз: никогда не больше 80% и не больше вложенного
            if canon and n > 0 and canon.lower() != low:
                result.append((canon, n))
        if result:
            return result
        pair = next(((i, a) for k, i, a in RECYCLE_YIELDS if k in low), RECYCLE_DEFAULT)
        if not pair:
            return []
        canon = self.canonical_item(pair[0])
        return [(canon, pair[1])] if canon and canon.lower() != low else []

    def recycler_anim(self, cid, on):
        """Анимация/звук работы переработчика: SyncVar-флаг компонента Recycler (шлём только при смене)."""
        st = self.recyclers.get(cid)
        if st is None or st.get('anim', False) == on or not RECYCLER_ANIM_SYNC:
            return
        st['anim'] = on
        entity = self.world.entities.get(cid) if self.world else None
        comp = self.real_comp(entity.prefab, 'Recycler') if entity is not None else None
        if comp is None:
            LOG.info('RECYCLER anim: у netId=%s нет компонента Recycler', cid)
            return
        body = struct.pack('<Q', 0) + varuint(1 << config.RECYCLER_ONFLAG_BIT) + bytes([1 if on else 0])
        raw = message('Mirror.EntityStateMessage', varuint(cid) + blob(varuint(1 << comp) + bytes([len(body) & 255]) + body))
        for sess in list(self.sessions.values()):
            if sess.spawned and cid in sess.visible:
                sess.send(raw)
        LOG.info('RECYCLER anim netId=%s on=%s comp=%s bit=%s', cid, on, comp, config.RECYCLER_ONFLAG_BIT)

    def recycler_switch(self, cid, on):
        box = self.boxes.get(cid)
        if not box or box.get('panel') != 'recycler':
            return
        st = self.recyclers.setdefault(cid, {'on': False, 'prog': 0.0})
        st['on'] = on
        if not on:
            st['prog'] = 0.0
        LOG.info('RECYCLER netId=%s on=%s', cid, on)
        self.recycler_anim(cid, on)

    def spawn_recycler(self, pos, yaw=0.0):
        """Ставит переработчик в точку pos=(x, y, z) (y=None - по рельефу). Постоянный: пустой не удаляется."""
        world = self.world
        if world is None or RECYCLER_PREFAB not in world.pieces:
            return None
        expected = world.next_id
        self.special_ids.add(expected)
        try:
            entity = world.place(RECYCLER_PREFAB, (pos[0], 0.0 if pos[1] is None else pos[1], pos[2]), yaw,
                                 **({} if pos[1] is None else {'ground': False}))
        except TypeError:
            entity = world.place(RECYCLER_PREFAB, (pos[0], 0.0, pos[2]), yaw)
        if entity is None:
            self.special_ids.discard(expected)
            return None
        nid = entity.net_id
        self.special_ids.add(nid)
        self.piece_info[nid] = RECYCLER_PREFAB
        self.boxes[nid] = {'panel': 'recycler', 'slots': {}, 'size': RECYCLER_SLOTS}
        self.recyclers.setdefault(nid, {'on': False, 'prog': 0.0})
        self.__dict__.setdefault('recycler_meta', {})[nid] = float(yaw)
        return entity

    @staticmethod
    def _recycler_fit(out_slots, name, amount, limit):
        """Раскладывает amount предметов name по слотам выхода {uid: [name, amount]}; возвращает остаток."""
        for u in RECYCLER_OUT:
            cur = out_slots.get(u)
            if amount and cur and cur[0] == name and cur[1] < limit:
                n = min(amount, limit - cur[1])
                cur[1] += n
                amount -= n
        for u in RECYCLER_OUT:
            if amount and u not in out_slots:
                n = min(amount, limit)
                out_slots[u] = [name, n]
                amount -= n
        return amount

    def quarry_toggle(self, cid):
        st = self.__dict__.setdefault('quarries', {}).setdefault(cid, {'on': True, 'prog': 0.0, 'burn': 0.0})
        st['on'] = not st['on']
        self.boxes.setdefault(cid, {'panel': 'loot', 'slots': {}, 'size': 8})
        return not st['on']

    def quarry_take_fuel(self, cid):
        """Забирает 1 единицу топлива из бака карьера. True - топливо было."""
        key = QUARRY_FUEL_BASE + cid
        fbox = self.boxes.get(key)
        if not fbox:
            return False
        uid = next((u for u, it in sorted(fbox['slots'].items())
                    if QUARRY_FUEL_KEY in it.name.lower() and it.amount > 0), None)
        if uid is None:
            return False
        fbox['slots'][uid].amount -= 1
        if fbox['slots'][uid].amount <= 0:
            del fbox['slots'][uid]
        for sess in self.sessions.values():
            if sess.open_box == key:
                sess.send_box_slot(fbox, uid)
        return True

    def quarry_tick(self, dt=1.0):
        from rate_control import current_rate
        current_rate()
        qs = self.__dict__.setdefault('quarries', {})
        if self.world:
            for cid, e in self.world.entities.items():
                if 'quarry' in (getattr(e, 'prefab', '') or '').lower():
                    qs.setdefault(cid, {'on': True, 'prog': 0.0, 'burn': 0.0})
        for cid, st in list(qs.items()):
            if self.world and cid not in self.world.entities:
                qs.pop(cid, None)
                self.boxes.pop(QUARRY_FUEL_BASE + cid, None)
                continue
            st.setdefault('burn', 0.0)
            if st['burn'] <= 0:                  # работает только на топливе: 1 единица = QUARRY_FUEL_SECONDS
                if not self.quarry_take_fuel(cid):
                    self.quarry_anim(cid, False)
                    continue
                st['burn'] = QUARRY_FUEL_SECONDS
            self.quarry_anim(cid, True)
            st['burn'] -= dt
            st['prog'] += dt
            if st['prog'] < 5.0:
                continue
            st['prog'] = 0.0
            box = self.boxes.setdefault(cid, {'panel': 'loot', 'slots': {}, 'size': 8})
            hq = self.hq_ore_name() if random.random() < QUARRY_HQ_CHANCE else None
            name = hq or self.canonical_item(random.choice(('stone', 'metal.ore', 'sulfur.ore', 'metal.fragment')))
            if not name:
                continue
            slots = box['slots']
            limit = self.items.get(name, {}).get('stack', 1000)
            uid = next((u for u, it in slots.items() if it.name == name and it.amount < limit), None)
            if uid is None:
                uid = next((i for i in range(box['size']) if i not in slots), None)
                if uid is None:
                    continue
                slots[uid] = Item(name, 0)
            base_yield = random.randint(1, 2) if hq else random.randint(5, 15)
            amount = max(1, round(base_yield * max(0.25, float(config.RATE_GATHER))))
            slots[uid].amount += min(amount, max(0, limit - slots[uid].amount))
            for sess in self.sessions.values():
                if sess.open_box == cid:
                    sess.send_box_slot(box, uid)

    def quarry_anim(self, cid, on):
        """Лампа/звук работы карьера для всех, кто его видит (шлём только при смене состояния)."""
        st = self.__dict__.setdefault('quarries', {}).get(cid)
        if st is None or st.get('anim', False) == on or not QUARRY_ANIM_SYNC:
            return
        st['anim'] = on
        self.send_quarry_anim(cid, on)

    def send_quarry_anim(self, cid, on, session=None):
        entity = self.world.entities.get(cid) if self.world else None
        comp = None
        if entity is not None:
            comp = self.real_comp(entity.prefab, 'Quarry')
            if comp is None:
                comp = self.real_comp(entity.prefab, 'Mining')
        if comp is None:
            if not getattr(self, '_quarry_comp_warned', False):
                self._quarry_comp_warned = True
                LOG.info('QUARRY anim: у карьера нет компонента Quarry/Mining, компоненты: %s',
                         self.piece_comp_names(cid))
            return
        body = struct.pack('<Q', 0) + varuint(1 << config.QUARRY_ONFLAG_BIT) + bytes([1 if on else 0])
        raw = message('Mirror.EntityStateMessage', varuint(cid) + blob(varuint(1 << comp) + bytes([len(body) & 255]) + body))
        targets = [session] if session is not None else \
            [s for s in list(self.sessions.values()) if s.spawned and cid in s.visible]
        for sess in targets:
            sess.send(raw)
        LOG.info('QUARRY anim netId=%s on=%s comp=%s bit=%s', cid, on, comp, config.QUARRY_ONFLAG_BIT)

    def turret_fx(self, nid, turret, victim):
        """Поворот ствола на цель (RpcAimDirection), звук и вспышка выстрела (RpcShotEffects), попадание (RpcShotFx)."""
        comps = [str(c).split('.')[-1] for c in (self.world.pieces.get(turret.prefab) or {}).get('components', [])]
        if 'AutoTurret' not in comps:
            return
        raw = comps.index('AutoTurret')
        indexes = {raw, raw + 1}            # со скрытым BuildingPiece индекс сдвинут на +1: шлём в оба, чужой компонент RPC с таким хешем игнорирует
        src = (turret.position[0], turret.position[1] + TURRET_MUZZLE_HEIGHT, turret.position[2])
        dst = (victim.position[0], victim.position[1] + TURRET_TARGET_HEIGHT, victim.position[2])
        dx, dy, dz = dst[0] - src[0], dst[1] - src[1], dst[2] - src[2]
        length = math.sqrt(dx * dx + dy * dy + dz * dz) or 1.0
        aim = struct.pack('<3f', dx / length, dy / length, dz / length)
        shot = struct.pack('<3f', *dst) + struct.pack('<4f', 0.0, 0.0, 0.0, 1.0) + varint(0)
        msgs = []
        for comp in sorted(indexes):
            for rpc_hash, payload in ((TURRET_AIM_HASH, aim), (TURRET_SHOT_EFFECTS_HASH, b''), (TURRET_SHOT_FX_HASH, shot)):
                msgs.append(message('Mirror.RpcMessage', varuint(nid) + bytes([comp]) + struct.pack('<H', rpc_hash) + blob(payload)))
        for sess in list(self.sessions.values()):
            if sess.spawned and nid in sess.visible:
                sess.send(*msgs)

    # --- Автотурель -------------------------------------------------------------------------------
    def turret_cfg(self):
        """Настройки турелей: значения по умолчанию из config.py + переопределения из turret_settings.json (/turret)."""
        cfg = getattr(self, '_turret_cfg', None)
        if cfg is None:
            cfg = {'range': TURRET_RANGE, 'rate': TURRET_FIRE_INTERVAL, 'damage': TURRET_DAMAGE,
                   'ammo': list(TURRET_ALLOWED_AMMO), 'ammo_damage': dict(TURRET_AMMO_DAMAGE), 'los': TURRET_REQUIRE_LOS}
            try:
                data = json.loads((HERE / 'turret_settings.json').read_text(encoding='utf-8'))
                if isinstance(data, dict):
                    cfg.update({k: v for k, v in data.items() if k in cfg})
            except (OSError, ValueError):
                pass
            self._turret_cfg = cfg
        return cfg

    def save_turret_cfg(self):
        with contextlib.suppress(OSError):
            (HERE / 'turret_settings.json').write_text(json.dumps(self.turret_cfg(), ensure_ascii=False, indent=1), encoding='utf-8')

    def world_los_blocked(self, src, dst):
        """Рельеф или твёрдый объект карты (дерево, камень, бочка, здание города) на отрезке src-dst?"""
        world = self.world
        terrain = getattr(world, 'terrain', None)
        dist = math.dist(src, dst)
        steps = max(2, int(dist / 0.5))
        solids = []
        mid = [(src[i] + dst[i]) / 2 for i in range(3)]
        reach = dist / 2 + 16.0
        # Линия огня турели короткая (радиус турели ~15 м): берём кандидатов
        # из пространственной сетки мира, а не сканируем всю карту для каждой пары.
        for e in world.candidates(mid):
            if e.net_id in self.special_ids or e.net_id in self.piece_info:
                continue
            if abs(e.position[0] - mid[0]) > reach or abs(e.position[2] - mid[2]) > reach:
                continue
            kind = str(e.kind).lower()
            if kind == 'tree':
                solids.append((e.position, 0.9, 14.0))
            elif kind == 'barrel':
                solids.append((e.position, 0.8, 1.3))
            elif kind in ('rock', 'node', 'ore', 'prop', 'monument', 'building', 'wall') or kind == 'piece':
                if kind != 'piece' and any(k in kind for k in SOLID_SKIP_KINDS):
                    continue
                pf = str(getattr(e, 'prefab', '') or '').lower()
                if 'turret' in pf:
                    continue
                r_, h_ = MAP_PIECE_DEFAULT if kind == 'piece' else (1.8, 3.0)
                for key, kr, kh in MAP_PIECE_SHAPES:
                    if key in pf:
                        r_, h_ = kr, kh
                        break
                solids.append((e.position, r_, h_))
        for n in range(1, steps):
            t = n / steps
            if t * dist < 0.5 or (1 - t) * dist < 0.5:
                continue
            q = [src[i] + (dst[i] - src[i]) * t for i in range(3)]
            if terrain is not None and terrain.height(q[0], q[2]) >= q[1]:
                return True
            for c, r, h in solids:
                if math.hypot(c[0] - q[0], c[2] - q[2]) < r and -0.3 <= q[1] - c[1] <= h:
                    return True
        return False

    def turret_sees(self, e, victim):
        """Турель видит игрока: на линии огня нет стен/полов/дверей построек, рельефа и объектов карты."""
        src = (e.position[0], e.position[1] + TURRET_MUZZLE_HEIGHT, e.position[2])
        for dy in (TURRET_TARGET_HEIGHT, 1.6):            # корпус или голова: достаточно одной открытой точки
            dst = (victim.position[0], victim.position[1] + dy, victim.position[2])
            if not victim.blast_blocked(src, dst) and not self.world_los_blocked(src, dst):
                return True
        return False

    # --- Периодическая очистка мусора ---------------------------------------
    def _cleanup_ids(self):
        bp = getattr(self, 'backpacks', None)
        return list(bp) if bp else []

    def _cleanup_say(self, text):
        for s in list(self.sessions.values()):
            if s.spawned and not s.writer.is_closing():
                try:
                    s.send(s.rpc('Oxide.PlayerManager', 'RpcSay', 'Server', text))
                except Exception:
                    LOG.exception('cleanup say failed')

    def cleanup_tick(self):
        """Раз в CLEANUP_INTERVAL удаляет трупы и мешки с лутом старше CLEANUP_MIN_AGE; заранее предупреждает в чат.
        Возраст считается с момента, когда сервер впервые увидел объект (проверка раз в секунду)."""
        world = self.world
        now = time.monotonic()
        if not world or now - self.__dict__.get('_cl_scan', 0.0) < 1.0:
            return
        self._cl_scan = now
        seen = self.__dict__.setdefault('_cl_seen', {})
        ids = [i for i in self._cleanup_ids() if i in world.entities]
        for i in ids:
            seen.setdefault(i, now)
        for i in [i for i in seen if i not in ids]:
            seen.pop(i, None)
        nxt = self.__dict__.get('_cl_next')
        if nxt is None:
            self._cl_next = nxt = now + CLEANUP_INTERVAL
            self._cl_warned = set()
        left = nxt - now
        warned = self.__dict__.setdefault('_cl_warned', set())
        for w in CLEANUP_WARNINGS:
            if left <= w and w not in warned:
                warned.add(w)
                n = sum(1 for i in ids if now + left - seen[i] >= CLEANUP_MIN_AGE)
                when = f'{int(w // 60)} мин.' if w >= 60 else f'{int(w)} сек.'
                self._cleanup_say(f'[Очистка] Через {when} будет очистка: пропадут трупы и мешки с вещами'
                                  + (f' ({n} шт.)' if n else '') + '. Заберите свой лут!')
                break
        if left > 0:
            return
        removed = 0
        for i in ids:
            if now - seen.get(i, now) < CLEANUP_MIN_AGE:
                continue                                  # свежий труп/мешок оставляем до следующей очистки
            entity = world.entities.get(i)
            if entity is None:
                continue
            for s in list(self.sessions.values()):
                if getattr(s, 'open_box', None) == i:
                    s.open_box = None
            try:
                self.backpacks.pop(i, None) if isinstance(self.backpacks, dict) else self.backpacks.discard(i)
            except Exception:
                LOG.exception('cleanup: backpacks pop netId=%s', i)
            self.boxes.pop(i, None)
            self.special_ids.discard(i)
            self.retire_entity(entity)
            seen.pop(i, None)
            removed += 1
        LOG.info('CLEANUP removed=%s kept=%s', removed, len(ids) - removed)
        self._cl_next = now + CLEANUP_INTERVAL
        self._cl_warned = set()

    def guntrap_tick(self, now):
        """Ловушка: игрок ближе GUNTRAP_RANGE и в ней есть патрон - выстрел дробью (звук/вспышка у клиентов)."""
        world = self.world
        if now - self.__dict__.get('_gt_scan', 0.0) >= 1.0:
            self._gt_scan = now
            self._gt_list = [nid for nid, e in world.entities.items() if 'guntrap' in (e.prefab or '').lower()]
        traps = self.__dict__.get('_gt_list') or []
        if not traps:
            return
        last = self.__dict__.setdefault('guntrap_last', {})
        allowed = [a.lower() for a in GUNTRAP_ALLOWED_AMMO]
        for nid in traps:
            e = world.entities.get(nid)
            box = self.boxes.get(nid)
            dbg = GUNTRAP_DEBUG and now - self.__dict__.setdefault('_gt_dbg', {}).get(nid, 0.0) >= 3.0
            if e is None or not box or not box['slots'] or now - last.get(nid, 0) < GUNTRAP_FIRE_INTERVAL:
                if dbg and any(math.dist(s.position, e.position) <= GUNTRAP_RANGE for s in self.sessions.values() if s.spawned) if e else False:
                    self._gt_dbg[nid] = now
                    LOG.info('GUNTRAP netId=%s: игрок рядом, но нет патронов в ловушке (box=%s slots=%s)', nid, bool(box), list(box['slots']) if box else None)
                continue
            uid = next((u for u, it in sorted(box['slots'].items())
                        if is_ammo_name(it.name) and (not allowed or any(a in it.name.lower() for a in allowed))), None)
            if uid is None:
                if dbg:
                    self._gt_dbg[nid] = now
                    LOG.info('GUNTRAP netId=%s: в слотах нет подходящих патронов: %s (разрешено %s)', nid,
                             [it.name for it in box['slots'].values()], GUNTRAP_ALLOWED_AMMO)
                continue
            owner = self.owners.get(nid)
            friends = ({owner} if owner and not GUNTRAP_HIT_OWNER else set())
            for cid, accs in self.cupboards.items():
                cup = world.entities.get(cid)
                if cup and math.dist(cup.position, e.position) < CUPBOARD_RADIUS and not GUNTRAP_HIT_OWNER:
                    friends |= set(accs)
            for s in self.sessions.values():
                if not s.spawned or math.dist(s.position, e.position) > GUNTRAP_RANGE:
                    continue
                if dbg:
                    self._gt_dbg[nid] = now
                    LOG.info('GUNTRAP netId=%s: рядом %s dead=%s safe=%s god=%s friend=%s', nid, s.net_id, s.dead,
                             s.in_safe, s.god_mode, s.account in friends)
                if s.dead or s.in_safe or s.god_mode or getattr(s, 'in_vehicle', False) or s.account in friends:
                    continue
                if GUNTRAP_REQUIRE_LOS:
                    src = (e.position[0], e.position[1] + 0.8, e.position[2])
                    dst = (s.position[0], s.position[1] + 1.0, s.position[2])
                    if s.blast_blocked(src, dst):
                        continue
                item = box['slots'][uid]
                low = item.name.lower()
                per = next((float(d) for k, d in GUNTRAP_AMMO_DAMAGE.items() if k.lower() in low), float(GUNTRAP_DAMAGE))
                last[nid] = now
                item.amount -= 1
                if item.amount <= 0:
                    del box['slots'][uid]
                for sess in self.sessions.values():
                    if sess.open_box == nid:
                        sess.send_box_slot(box, uid)
                s.take_damage(per * GUNTRAP_PELLETS * (1 - s.equipment_defense() / 100.0), 'guntrap', killer='guntrap', weapon='shotgun')
                LOG.info('GUNTRAP FIRE netId=%s target=%s', nid, s.net_id)
                self.guntrap_fx(nid, e, s)
                break

    def guntrap_fx(self, nid, trap, victim=None):
        """Звук/вспышка (RpcShotEffects) и попадания дробин (RpcShotFx на каждую, index = номер дробины)."""
        comps = [str(c).split('.')[-1] for c in (self.world.pieces.get(trap.prefab) or {}).get('components', [])]
        if 'GunTrap' not in comps:
            LOG.info('GUNTRAP FX: компонент GunTrap не найден в префабе %s, компоненты: %s', trap.prefab, comps)
            return
        # real_comp учитывает скрытый BuildingPiece (HIDDEN_PIECE_SHIFT) — без этого индекс смещён и FX не воспроизводится
        raw = self.real_comp(trap.prefab, 'GunTrap')
        if raw is None:
            return
        if victim is not None:
            tx, ty, tz = victim.position[0], victim.position[1] + 1.0, victim.position[2]
        else:
            tx, ty, tz = trap.position[0], trap.position[1] + GUNTRAP_MUZZLE_HEIGHT, trap.position[2]
        msgs = []
        # real_comp вернул точный индекс с учётом HIDDEN_PIECE_SHIFT — двойная отсылка больше не нужна
        msgs.append(message('Mirror.RpcMessage', varuint(nid) + bytes([raw]) + struct.pack('<H', GUNTRAP_SHOT_EFFECTS_HASH) + blob(b'')))
        for i in range(GUNTRAP_PELLETS):
            jitter = ((i % 3) - 1) * 0.15, ((i // 3) - 0.5) * 0.2, (((i * 7) % 3) - 1) * 0.15
            shot = struct.pack('<3f', tx + jitter[0], ty + jitter[1], tz + jitter[2]) + struct.pack('<4f', 0.0, 0.0, 0.0, 1.0) + varint(i)
            msgs.append(message('Mirror.RpcMessage', varuint(nid) + bytes([raw]) + struct.pack('<H', GUNTRAP_SHOT_FX_HASH) + blob(shot)))
        for sess in list(self.sessions.values()):
            if sess.spawned and nid in sess.visible:
                sess.send(*msgs)

    def turret_los_cached(self, e, victim, now):
        """turret_sees дорогой (обходит все постройки): результат на 0.5 с кэшируем на пару турель-игрок."""
        cache = self.__dict__.setdefault('_tur_los', {})
        key = (e.net_id, victim.net_id)
        hit = cache.get(key)
        if hit and now - hit[0] < 0.5:
            return hit[1]
        res = self.turret_sees(e, victim)
        cache[key] = (now, res)
        if len(cache) > 2000:
            for k in [k for k, v in cache.items() if now - v[0] > 5.0]:
                cache.pop(k, None)
        return res

    def turret_tick(self):
        """10 Hz authoritative turret firing; nearby-player grid prevents N*M scans.

        Only the event loop mutates ammo, HP, locks, and player state.
        """
        world = self.world
        if not world:
            return
        now = time.monotonic()
        self.cleanup_tick()
        self.guntrap_tick(now)
        if now - self.__dict__.get('_turret_scan', 0.0) >= 1.0:
            self._turret_scan = now
            self._turret_list = [nid for nid, e in world.entities.items()
                                 if e.kind == 'piece' and 'turret' in (e.prefab or '').lower()]
        turrets = self.__dict__.get('_turret_list') or []
        if not turrets:
            return
        cfg = self.turret_cfg()
        last = self.__dict__.setdefault('turret_last', {})
        allowed = tuple(a.lower() for a in cfg['ammo'])
        radius = float(cfg['range'])
        radius_sq = radius * radius
        players = [s for s in dict.fromkeys(self.sessions.values())
                   if s.spawned and not s.dead and not s.in_safe and not s.god_mode]
        # Avoid all-to-all distance calculations when dozens of turrets are built.
        cell_size = max(8.0, radius)
        grid = {}
        for p in players:
            px, py, pz = p.position
            cell = (math.floor(px / cell_size), math.floor(pz / cell_size))
            grid.setdefault(cell, []).append(p)
        friend_cache = self.__dict__.setdefault('_turret_friends_cache', {})
        for nid in turrets:
            e = world.entities.get(nid)
            box = self.boxes.get(nid)
            if e is None or not box or not box['slots'] or now - last.get(nid, 0) < cfg['rate']:
                continue
            uid = next((u for u, it in sorted(box['slots'].items())
                        if is_ammo_name(it.name) and (not allowed or any(a in it.name.lower() for a in allowed))), None)
            if uid is None:
                continue
            owner = self.owners.get(nid)
            cache = friend_cache.get(nid)
            if cache is not None and cache[0] > now and cache[1] == owner:
                friends = cache[2]
            else:
                friends = {owner} if owner else set()
                # Refresh authorization every 200ms to reduce stale cupboard permissions.
                for cid, accs in self.cupboards.items():
                    cup = world.entities.get(cid)
                    if cup is not None:
                        cp = cup.position
                        ex, ey, ez = e.position
                        if ((cp[0]-ex)**2 + (cp[1]-ey)**2 + (cp[2]-ez)**2 < CUPBOARD_RADIUS**2):
                            friends.update(accs)
                if owner:
                    for team in getattr(self, 'teams', {}).values() if isinstance(getattr(self, 'teams', None), dict) else ():
                        if not isinstance(team, dict):
                            continue
                        members = set(team.get('members', ()))
                        if owner in members or team.get('leader') == owner:
                            friends.update(members)
                            friends.add(team.get('leader'))
                friend_cache[nid] = (now + 0.2, owner, friends)
            ex, ey, ez = e.position
            cx, cz = math.floor(ex / cell_size), math.floor(ez / cell_size)
            acquired = False
            for gx in range(cx-1, cx+2):
                if acquired:
                    break
                for gz in range(cz-1, cz+2):
                    if acquired:
                        break
                    for target in grid.get((gx, gz), ()):
                        tx, ty, tz = target.position
                        if (tx-ex)**2 + (ty-ey)**2 + (tz-ez)**2 > radius_sq:
                            continue
                        if target.account in friends or target.dead or target.in_safe or target.god_mode:
                            continue
                        if cfg['los'] and not self.turret_los_cached(e, target, now):
                            continue
                        item = box['slots'][uid]
                        low = item.name.lower()
                        dmg = next((float(d) for k, d in cfg['ammo_damage'].items()
                                    if k.lower() in low), float(cfg['damage']))
                        last[nid] = now
                        item.amount -= 1
                        if item.amount <= 0:
                            del box['slots'][uid]
                        for viewer in dict.fromkeys(self.sessions.values()):
                            if viewer.open_box == nid:
                                viewer.send_box_slot(box, uid)
                        target.take_damage(dmg * (1 - target.equipment_defense()/100.0),
                                           'turret', killer='turret', weapon='turret')
                        self.turret_fx(nid, e, target)
                        acquired = True
                        break
        # Bounded caches: avoid growth under long sessions and building churn.
        if len(friend_cache) > 256:
            self.__dict__['_turret_friends_cache'] = {
                nid: entry for nid, entry in friend_cache.items() if nid in world.entities
            }

    def recycler_tick(self, dt=1.0):
        world = self.world
        for cid, st in list(self.recyclers.items()):
            box = self.boxes.get(cid)
            if box is None or (world and cid not in world.entities):
                self.recyclers.pop(cid, None)
                continue
            if not st['on']:
                continue
            slots = box['slots']
            src = next((u for u in RECYCLER_IN if u in slots), None)
            outputs = self.recycle_yield(slots[src].name) if src is not None else []
            if src is None or not outputs:
                st['on'], st['prog'] = False, 0.0
                self.recycler_anim(cid, False)
                continue
            # место на выходе под ВСЁ, что даст одна единица предмета
            plan = {u: [slots[u].name, slots[u].amount] for u in RECYCLER_OUT if u in slots}
            if any(self._recycler_fit(plan, n, a, self.items.get(n, {}).get('stack', 1)) for n, a in outputs):
                st['on'], st['prog'] = False, 0.0       # выход забит
                self.recycler_anim(cid, False)
                continue
            st['prog'] = st.get('prog', 0.0) + dt
            if st['prog'] < RECYCLE_TIME:
                continue
            st['prog'] = 0.0
            touched = {src}
            for out_name, out_amt in outputs:
                limit = self.items.get(out_name, {}).get('stack', 1)
                left = out_amt
                for u in RECYCLER_OUT:
                    if left and u in slots and slots[u].name == out_name and slots[u].amount < limit:
                        n = min(left, limit - slots[u].amount)
                        slots[u].amount += n
                        left -= n
                        touched.add(u)
                for u in RECYCLER_OUT:
                    if left and u not in slots:
                        n = min(left, limit)
                        slots[u] = Item(out_name, n)
                        left -= n
                        touched.add(u)
            item = slots[src]
            item.amount -= 1
            if item.amount <= 0:
                del slots[src]
            for uid in touched:
                for sess in list(self.sessions.values()):
                    if sess.open_box == cid:
                        sess.send_box_slot(box, uid)

    # --- Время суток ---------------------------------------------------------------
    @staticmethod
    def _phase_of(hour):
        day_len = DAY_END_HOUR - DAY_START_HOUR
        h = hour % 24
        if DAY_START_HOUR <= h < DAY_END_HOUR:
            return (h - DAY_START_HOUR) / day_len * DAY_REAL_SEC
        return DAY_REAL_SEC + ((h - DAY_END_HOUR) % 24) / (24 - day_len) * NIGHT_REAL_SEC

    def abs_game_hours(self):
        """Монотонные игровые часы с запуска сервера (не сбрасываются в полночь)."""
        day_len = DAY_END_HOUR - DAY_START_HOUR
        cyc = DAY_REAL_SEC + NIGHT_REAL_SEC
        total = self.clock_phase + time.monotonic() - self.clock_t0
        p = total % cyc
        h = p / DAY_REAL_SEC * day_len if p < DAY_REAL_SEC else day_len + (p - DAY_REAL_SEC) / NIGHT_REAL_SEC * (24 - day_len)
        return total // cyc * 24 + h

    def game_hour(self):
        day_len = DAY_END_HOUR - DAY_START_HOUR
        p = (self.clock_phase + time.monotonic() - self.clock_t0) % (DAY_REAL_SEC + NIGHT_REAL_SEC)
        if p < DAY_REAL_SEC:
            return DAY_START_HOUR + p / DAY_REAL_SEC * day_len
        return (DAY_END_HOUR + (p - DAY_REAL_SEC) / NIGHT_REAL_SEC * (24 - day_len)) % 24

    def sync_time(self):
        hour = self.game_hour()
        for s in list(self.sessions.values()):
            if s.initialized and s.spawned:
                s.send(s.rpc('Oxide.PlayerManager', 'TargetSyncTime', 2026, 10, 17, hour, 0))

    # --- Опрос "сделать день?" ---------------------------------------------------------
    def _announce(self, text):
        for s in list(self.sessions.values()):
            if s.spawned and s.initialized:
                s.tell(text)

    def night_poll_tick(self):
        """Раз в секунду: ночью один раз за ночь запускает опрос, по таймеру подводит итог."""
        if not NIGHT_POLL:
            return
        st = self.__dict__.setdefault('_npoll', {'votes': None, 'end': 0.0, 'done': False})
        hour = self.game_hour()
        if DAY_START_HOUR <= hour < DAY_END_HOUR:          # наступил день (в т.ч. по /day) - сброс
            st['votes'], st['done'] = None, False
            return
        now = time.monotonic()
        if st['votes'] is None:
            if st['done'] or not any(s.spawned and s.initialized for s in self.sessions.values()):
                return
            st['votes'], st['end'] = {}, now + NIGHT_POLL_SECONDS
            self._announce(f'<color=#FFD54A>Ночь. Делаем день?</color> Пишите в чат: <color=#7CFC7C>+</color> - да, '
                           f'<color=#FF6B6B>-</color> - нет. Голосование {NIGHT_POLL_SECONDS:.0f} с')
            return
        if now < st['end']:
            return
        votes, st['votes'], st['done'] = st['votes'], None, True
        plus = sum(1 for v in votes.values() if v > 0)
        minus = len(votes) - plus
        if plus > minus:
            self._announce(f'Итог: + {plus} / - {minus}. Делаем день!')
            self.set_hour(NIGHT_POLL_DAY_HOUR)
        else:
            self._announce(f'Итог: + {plus} / - {minus}. Остаётся ночь.')
        LOG.info('NIGHT POLL plus=%s minus=%s', plus, minus)

    def night_poll_vote(self, session, text):
        """Сообщение '+' или '-' в чате = голос (один голос на игрока, последний считается)."""
        st = self.__dict__.get('_npoll')
        if not st or st['votes'] is None or text not in ('+', '-'):
            return
        st['votes'][session.account] = 1 if text == '+' else -1
        plus = sum(1 for v in st['votes'].values() if v > 0)
        LOG.info('NIGHT POLL vote %s %s (+%s / -%s)', session.name, text, plus, len(st['votes']) - plus)

    def set_hour(self, hour):
        self.clock_phase = self._phase_of(hour)
        self.clock_t0 = time.monotonic()
        self.sync_time()

    # --- Животные -------------------------------------------------------------------
    @staticmethod
    def animal_prefab(kind):
        return f'Resources/objects/animals/{kind}_ai.prefab'

    def spawn_animal(self, kind, pos):
        world = self.world
        prefab = self.animal_prefab(kind)
        if world is None or prefab not in world.pieces:
            return None
        # Avoid duplicates from seeded, respawned and dynamic animals.
        spacing = float(getattr(config, 'ANIMAL_MIN_SPAWN_SPACING', 12.0))
        px, pz = float(pos[0]), float(pos[1])
        # Spatial hash during initial population avoids O(N²) checks and
        # the observed 312ms event-loop stall. Runtime spawning keeps fallback.
        grid = getattr(self, '_animal_spawn_grid', None)
        if grid is None:
            candidates = self.animals.values()
        else:
            cx, cz = int(px // spacing), int(pz // spacing)
            candidates = (st for dx in (-1,0,1) for dz in (-1,0,1)
                          for st in grid.get((cx+dx, cz+dz), ()))
        if any((float(st['pos'][0]) - px) ** 2 + (float(st['pos'][2]) - pz) ** 2 < spacing ** 2
               for st in candidates):
            return None
        expected = world.next_id
        self.special_ids.add(expected)            # не сохраняется в мир, не ломается как постройка
        entity = world.place(prefab, (pos[0], 0.0, pos[1]), random.uniform(0, 360), defer_visibility=True)
        if entity is None:
            self.special_ids.discard(expected)
            return None
        self.special_ids.add(entity.net_id)
        self.piece_info[entity.net_id] = prefab
        self.animals[entity.net_id] = {'kind': kind, 'hp': ANIMAL_STATS[kind]['hp'], 'pos': tuple(entity.position),
                                       'target': None, 'last_atk': 0.0}
        grid = getattr(self, '_animal_spawn_grid', None)
        if grid is not None:
            cell = (int(px // spacing), int(pz // spacing))
            grid.setdefault(cell, []).append(self.animals[entity.net_id])
        world.refresh_near(entity.position)
        LOG.info('ANIMAL spawn netId=%s kind=%s pos=%s', entity.net_id, kind, tuple(round(c, 1) for c in entity.position))
        return entity

    def remove_animal(self, net_id):
        self.animals.pop(net_id, None)
        self.__dict__.get('animal_corpses', {}).pop(net_id, None)
        self.remove_special(net_id)

    def damage_animal(self, net_id, amount, attacker=None):
        st = self.animals.get(net_id)
        if st is None:
            return
        st['hp'] -= amount
        if attacker is not None:
            st['target'] = attacker
        if st['hp'] <= 0:
            self.kill_animal(net_id, attacker)

    def _animal_rpc(self, net_id, component, signature, payload=b''):
        """Mirror ClientRpc targeted at the original NetworkIdentity."""
        if self.world is None or net_id not in self.world.entities:
            return None
        entity = self.world.entities[net_id]
        # Animal prefab components come directly from entity_manifest.json.
        # real_comp() applies a hidden BuildingPiece shift to construction
        # prefabs, which is WRONG for animals: use their literal component index.
        manifest = (self.world.pieces.get(entity.prefab) or
                    self.world.prefabs.get(entity.prefab) or {})
        components = [str(c).split('.')[-1] for c in manifest.get('components', ())]
        if component not in components:
            return None
        index = components.index(component)
        from world import remote
        return remote(net_id, index, signature, payload)

    def animal_anim(self, net_id, moving, *, recipients=None):
        """Use the AIBrain animation RPC; never recreate a client animal."""
        name = str(getattr(config, 'ANIMAL_MOVE_ANIM_BOOL', 'Run'))
        if not name:
            return
        from wire import string
        signature = 'System.Void Oxide.AI.AIBrain::RpcAnimToggleBool(System.String,System.Boolean)'
        raw = self._animal_rpc(net_id, 'AIBrain', signature, string(name) + bytes((int(bool(moving)),)))
        if raw is None:
            return
        if recipients is None:
            recipients = dict.fromkeys(self.sessions.values())
        for session in recipients:
            if session.spawned and not session.respawning and net_id in session.visible:
                session.send(raw)

    def kill_animal(self, net_id, killer=None):
        """Leave the dead model as a harvestable corpse under the original netId."""
        st = self.animals.pop(net_id, None)
        if st is None or not self.world or net_id not in self.world.entities:
            return
        from wire import string
        rng = random.Random()
        loot = ANIMAL_LOOT.get(st['kind'], ANIMAL_LOOT['boar'])
        rate = max(1, int(round(float(getattr(config, 'RATE_ANIMAL_LOOT', 1)))))
        names = {
            'meat': self.find_item('raw.' + st['kind'], 'raw.meat', 'meat.raw', 'raw.pork', 'raw.chicken', 'meat',
                                   exclude=('cooked', 'burnt', 'spoiled', 'can', 'fish')),
            'fat': self.find_item('animal.fat', 'fat', exclude=('fatigue',)),
            'bone': self.find_item('animal.bone', 'bone', 'bones', exclude=('club', 'knife', 'armor', 'spear', 'helmet', 'mask', 'fragment')),
            'leather': self.find_item('leather', exclude=('armor', 'boots', 'chestplate', 'helmet', 'leggings', 'hat',
                                                       'gloves', 'bag', 'coat', 'vest', 'jacket')),
            'cloth': self.find_item('cloth', exclude=('armor', 'hat', 'shirt', 'pants', 'jacket', 'boots', 'vest',
                                                   'coat', 'gloves', 'bag', 'hood', 'mask')),
        }
        items = [Item(names[key], rng.randint(lo, hi) * rate) for key, (lo, hi) in loot.items()
                 if names.get(key)]
        pos = tuple(st['pos'])
        corpse = {'kind': st['kind'], 'pos': pos, 'items': items,
                  'hits_remaining': max(1, int(getattr(config, 'ANIMAL_HARVEST_HITS', 5))),
                  'expires_at': time.monotonic() + min(240.0, max(15.0, float(getattr(config, 'ANIMAL_CORPSE_TTL', 180.0))))}
        self.__dict__.setdefault('animal_corpses', {})[net_id] = corpse
        entity = self.world.entities[net_id]
        # Keep entity.health > 0 so AOI continues to show its lying model.
        entity.health = 1.0
        st['target'] = None
        # Stop running before triggering native death animation.
        self.animal_anim(net_id, False)
        raw = self._animal_rpc(net_id, 'EntityDeathHandler',
                               'System.Void Oxide.EntityDeathHandler::RpcOnDeath()')
        if raw is not None:
            for viewer in dict.fromkeys(self.sessions.values()):
                if viewer.spawned and net_id in viewer.visible:
                    viewer.send(raw)
        try:
            asyncio.get_running_loop().call_later(ANIMAL_RESPAWN,
                                                   self.spawn_animal, st['kind'], (pos[0], pos[2]))
        except RuntimeError:
            pass
        LOG.info('ANIMAL CORPSE netId=%s kind=%s items=%s', net_id, st['kind'],
                 [(i.name, i.amount) for i in items])

    def harvest_animal_corpse(self, net_id, session):
        """Give loot gradually with legitimate tool hits; retire carcass when empty."""
        corpse = self.__dict__.get('animal_corpses', {}).get(net_id)
        if corpse is None or session.dead or session.respawning:
            return False
        if not self.world or net_id not in self.world.entities or net_id not in session.visible:
            return False
        if math.dist(session.position, corpse['pos']) > 5.5:
            return False
        tool = session.selected_item()
        if tool is None or tool.durability == 0:
            return False
        low = tool.name.lower()
        if ('building.' in low or not any(word in low for word in
                ('hatchet', 'axe', 'pickaxe', 'knife', 'club', 'machete', 'spear', 'sickle', 'pick'))):
            return False
        hits_left = corpse['hits_remaining']
        for item in corpse['items']:
            if item.amount <= 0:
                continue
            count = max(1, (item.amount + hits_left - 1) // hits_left)
            count = min(count, item.amount)
            left = session.give_item(Item(item.name, count, skin=item.skin))
            # If inventory is full, leave the gathered part as an ordinary pickup.
            if left:
                pos = corpse['pos']
                self.world.drop(Item(item.name, int(left), skin=item.skin), pos)
            item.amount -= count
        corpse['hits_remaining'] -= 1
        session.wear_tool()
        if corpse['hits_remaining'] <= 0 or all(item.amount <= 0 for item in corpse['items']):
            self.remove_animal(net_id)
        return True

    def animal_corpse_tick(self):
        now = time.monotonic()
        for nid, corpse in tuple(self.__dict__.get('animal_corpses', {}).items()):
            if now >= corpse['expires_at'] or not self.world or nid not in self.world.entities:
                self.remove_animal(nid)

    def animal_tick(self, dt=0.1):
        """Compatibility mode: keep authoritative animals stationary until a
        verified position update exists. Never respawn living replicas to move."""
        for nid, state in self.animals.items():
            if state.pop('_moving', False):
                self.animal_anim(nid, False)
            state['_speed'] = 0.0
