"""Standalone asyncio Telepathy server for client version 369744028."""
import argparse
import asyncio
from collections import deque
import contextlib
import difflib
import importlib
import importlib.util
import json
import logging
import math
import os
import random
import re
import signal
import socket
import struct
import sys
import time
from dataclasses import asdict, dataclass, replace
from dataclasses import fields as dc_fields
from pathlib import Path

# ---------------------------------------------------------------------------
# Bootstrap: гарантия, что модули проекта (wire, world, crafting, player_store)
# импортируются независимо от способа запуска (python3, pyodide, exec).
# ---------------------------------------------------------------------------
try:
    _HERE_DIR = os.path.dirname(os.path.abspath(__file__))
except NameError:                       # запуски через exec/eval без __file__
    _HERE_DIR = os.getcwd()


def _find_project_dir():
    """Ищем папку проекта по опознавательным файлам (Pyodide часто стартует
    из другого cwd, чем папка со скриптом)."""
    candidates = [_HERE_DIR, os.getcwd()]
    for base in list(candidates):
        current = os.path.abspath(base)
        for _ in range(4):                 # вверх по дереву
            candidates.append(current)
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        candidates.append(os.path.join(base, 'PythonServer'))
    for path in candidates:
        try:
            if os.path.isfile(os.path.join(path, 'protocol_manifest.json')) \
                    or os.path.isfile(os.path.join(path, 'wire.py')):
                return path
        except OSError:
            continue
    return _HERE_DIR


_HERE_DIR = _find_project_dir()
if _HERE_DIR not in sys.path:
    sys.path.insert(0, _HERE_DIR)


def _load_local(name):
    """Загрузка модуля из папки проекта (pyodide/exec без sys.path)."""
    path = os.path.join(_HERE_DIR, name + '.py')
    if not os.path.isfile(path):
        raise ModuleNotFoundError(name)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _inline_wire():
    """Встроенная копия wire.py — работает даже если файла нет в файловой системе
    (например при запуске server.py как одного текста в Pyodide)."""
    import struct as _struct

    class ProtocolError(ValueError):
        pass

    def varuint(value):
        if not 0 <= value < 1 << 64:
            raise ProtocolError('uint64 out of range')
        if value <= 240:
            return bytes([value])
        if value <= 2287:
            return bytes([241 + ((value - 240) >> 8), (value - 240) & 255])
        if value <= 67823:
            return bytes([249]) + (value - 2288).to_bytes(2, 'big')
        count = max(3, (value.bit_length() + 7) // 8)
        return bytes([247 + count]) + value.to_bytes(count, 'little')

    def varint(value):
        if not -(1 << 63) <= value < 1 << 63:
            raise ProtocolError('int64 out of range')
        return varuint((value << 1) ^ (value >> 63))

    def string(value):
        if value is None:
            return b'\0\0'
        data = value.encode('utf-8')
        if len(data) > 65534:
            raise ProtocolError('string too long')
        return _struct.pack('<H', len(data) + 1) + data

    def blob(data):
        return b'\0' if data is None else varuint(len(data) + 1) + data

    def stable_hash(text):
        value = 2166136261
        for char in text:
            value = ((value ^ (ord(char) & 255)) * 16777619) & 0xffffffff
        return value

    def message_id(name):
        value = stable_hash(name)
        return (value ^ (value >> 16)) & 65535

    def message(name, payload=b''):
        return _struct.pack('<H', message_id(name)) + payload

    def batch(messages, timestamp):
        return _struct.pack('<d', timestamp) + b''.join(varuint(len(m)) + m for m in messages)

    def frame(data):
        return _struct.pack('>I', len(data)) + data

    class Reader:
        def __init__(self, data):
            self.data = memoryview(data)
            self.pos = 0

        @property
        def remaining(self):
            return len(self.data) - self.pos

        def take(self, count):
            if count < 0:
                raise ProtocolError(f'invalid take count {count}')
            if count > self.remaining:
                raise ProtocolError(f'truncated input: need {count} bytes, have {self.remaining}')
            data = self.data[self.pos:self.pos + count].tobytes()
            self.pos += count
            return data

        def unpack(self, fmt):
            return _struct.unpack('<' + fmt, self.take(_struct.calcsize('<' + fmt)))

        def uint(self):
            if self.remaining <= 0:
                raise ProtocolError('truncated varuint')
            first = self.take(1)[0]
            if first <= 240:
                return first
            if first <= 248:
                return 240 + 256 * (first - 241) + self.take(1)[0]
            if first == 249:
                return 2288 + int.from_bytes(self.take(2), 'big')
            return int.from_bytes(self.take(first - 247), 'little')

        def integer(self):
            value = self.uint()
            return (value >> 1) ^ -(value & 1)

        def string(self):
            if self.remaining < 2:
                raise ProtocolError('truncated string length')
            length, = self.unpack('H')
            if length == 0:
                return None
            return self.take(length - 1).decode('utf-8', errors='ignore')

        def blob(self):
            if self.remaining <= 0:
                raise ProtocolError('truncated blob length')
            length = self.uint()
            return None if length == 0 else self.take(length - 1)

        def done(self):
            if self.remaining:
                raise ProtocolError(f'unexpected trailing data: {self.remaining} bytes')

    def unbatch(data):
        reader = Reader(data)
        timestamp, = reader.unpack('d')
        if not math.isfinite(timestamp):
            raise ProtocolError('invalid batch timestamp')
        result = []
        while reader.remaining:
            length = reader.uint()
            if length < 2:
                raise ProtocolError('message shorter than id')
            result.append(reader.take(length))
        return timestamp, result

    FORMATS = {'Byte': 'B', 'SByte': 'b', 'Bool': '?', 'UShort': 'H', 'Short': 'h',
               'UInt': 'I', 'Int': 'i', 'ULong': 'Q', 'Long': 'q', 'Float': 'f',
               'Double': 'd', 'Vector2': '2f', 'Vector3': '3f', 'Vector4': '4f', 'Quaternion': '4f'}

    def encode(kind, value):
        if kind == 'StringArray':
            return (b'\x00' if value is None
                    else varuint(len(value) + 1) + b''.join(string(v) for v in value))
        if kind in ('VarUInt', 'VarULong'):
            return varuint(value)
        if kind in ('VarInt', 'VarLong'):
            return varint(value)
        if kind == 'String':
            return string(value)
        if kind in ('ArraySegmentAndSize', 'BytesAndSize'):
            return blob(value)
        if kind == 'Move':
            return _struct.pack('<B10f', value['state'], *value['position'], *value['direction'],
                                *value['velocity'], value['yRotation'])
        if kind not in FORMATS:
            raise ProtocolError('unsupported encoding: ' + kind)
        args = value if isinstance(value, (list, tuple)) else (value,)
        return _struct.pack('<' + FORMATS[kind], *args)

    def decode(reader, kind):
        if kind == 'StringArray':
            length = reader.uint()
            if length > 16384:
                raise ProtocolError('array too large')
            return None if length == 0 else [reader.string() for _ in range(length - 1)]
        if kind in ('VarUInt', 'VarULong'):
            return reader.uint()
        if kind in ('VarInt', 'VarLong'):
            return reader.integer()
        if kind == 'String':
            return reader.string()
        if kind in ('ArraySegmentAndSize', 'BytesAndSize'):
            return reader.blob()
        if kind == 'Move':
            values = reader.unpack('B10f')
            return {'state': values[0], 'position': values[1:4], 'direction': values[4:7],
                    'velocity': values[7:10], 'yRotation': values[10]}
        if kind not in FORMATS:
            raise ProtocolError('unsupported decoding: ' + kind)
        values = reader.unpack(FORMATS[kind])
        return values[0] if len(values) == 1 else values

    namespace = dict(ProtocolError=ProtocolError, varuint=varuint, varint=varint, string=string,
                     blob=blob, stable_hash=stable_hash, message_id=message_id, message=message,
                     batch=batch, frame=frame, Reader=Reader, unbatch=unbatch, encode=encode,
                     decode=decode)
    module = type(sys)('wire')
    module.__dict__.update(namespace)
    sys.modules['wire'] = module
    return module


try:
    from wire import (ProtocolError, Reader, batch, blob, decode, encode, frame,
                      message, message_id, string, unbatch, varint, varuint)
except ModuleNotFoundError:
    try:                              # 1) файл wire.py лежит рядом с server.py
        _wire = _load_local('wire')
    except (ModuleNotFoundError, FileNotFoundError, OSError):
        _wire = _inline_wire()        # 2) файловой системы нет (Pyodide exec)
    ProtocolError = _wire.ProtocolError
    Reader = _wire.Reader
    batch, blob, decode, encode = _wire.batch, _wire.blob, _wire.decode, _wire.encode
    frame, message, message_id = _wire.frame, _wire.message, _wire.message_id
    string, unbatch = _wire.string, _wire.unbatch
    varint, varuint = _wire.varint, _wire.varuint

try:
    HERE = Path(__file__).resolve().parent
except NameError:
    HERE = Path(_HERE_DIR)

def _optional_module(name):
    """Модуль проекта или None, если файла нет (режим Pyodide/exec)."""
    if name in sys.modules:
        return sys.modules[name]
    try:
        return importlib.import_module(name)
    except (ModuleNotFoundError, ImportError):
        try:
            return _load_local(name)
        except (ModuleNotFoundError, FileNotFoundError, OSError):
            return None


class _StubCrafting:
    """Заглушка крафта, когда crafting.py недоступен."""

    def __init__(self, player):
        self.player = player

    def initial(self):
        return struct.pack('<I', 0) + struct.pack('<If', 0, 0.0)

    def tick(self):
        pass

    def enqueue(self, *args):
        self.player.admin_say('Крафт недоступен: нет crafting.py рядом с server.py')

    def cancel(self, *args):
        pass

    def research(self, *args):
        pass


class _StubStore:
    """Заглушка сохранения игроков, когда player_store.py недоступен."""

    def __init__(self, *args, **kwargs):
        pass

    def restore(self, session):
        pass

    def save(self, session):
        pass

    def get_admin(self, account):
        return False, ''

    def set_tag(self, account, tag):
        pass
_EMBEDDED_MANIFEST = (
    'eyJjbGllbnRfdmVyc2lvbiI6MzY5NzQ0MDI4LCJzY2VuZSI6IkFzc2V0cy9TY2VuZXMvSXNsYW5kX1NjZW5lLnVuaXR5IiwicGxheWVyX2Fzc2V0X2lkIjozNjQyMTg5Njk0LCJjb21wb25lbnRzIjpbeyJpbmRleCI6MCwiY2xhc3MiOiJQbGF5ZXJFdmVudEhhbmRsZXIifSx7ImluZGV4IjoxLCJjbGFzcyI6IlBsYXllckRlYXRoSGFuZGxlciJ9LHsiaW5kZXgiOjIsImNsYXNzIjoiQ0NEcml2ZW5Db250cm9sbGVyIn0seyJpbmRleCI6MywiY2xhc3MiOiJGb290c3RlcFBsYXllciJ9LHsiaW5kZXgiOjQsImNsYXNzIjoiUGxheWVyTWFuYWdlciJ9LHsiaW5kZXgiOjUsImNsYXNzIjoiUGxheWVyVml0YWxzIn0seyJpbmRleCI6NiwiY2xhc3MiOiJQbGF5ZXJJbnZlbnRvcnkifSx7ImluZGV4Ijo3LCJjbGFzcyI6IlBsYXllckNyYWZ0ZXIifSx7ImluZGV4Ijo4LCJjbGFzcyI6IlBsYXllckxvb3QifSx7ImluZGV4Ijo5LCJjbGFzcyI6IlBsYXllckludGVyYWN0aW9uIn0seyJpbmRleCI6MTAsImNsYXNzIjoiUGxheWVyQnVpbGRlciJ9LHsiaW5kZXgiOjExLCJjbGFzcyI6IlBsYXllckVxdWlwbWVudCJ9LHsiaW5kZXgiOjEyLCJjbGFzcyI6IlBsYXllcldlYXBvbiJ9LHsiaW5kZXgiOjEzLCJjbGFzcyI6IlBsYXllckJsdWVwcmludHMifSx7ImluZGV4IjoxNCwiY2xhc3MiOiJNaXJyb3JJZ25vcmFuY2VQbGF5ZXIifSx7ImluZGV4IjoxNSwiY2xhc3MiOiJQbGF5ZXJQdXJjaGFzZXMifSx7ImluZGV4IjoxNiwiY2xhc3MiOiJQbGF5ZXJNaXNzaW9ucyJ9LHsiaW5kZXgiOjE3LCJjbGFzcyI6IlBsYXllclRlYW0ifV0sInJlbW90ZV9jYWxscyI6eyJPeGlkZS5QbGF5ZXJWaXRhbHMkJFJwY1NldEhlYWx0aCI6eyJjbGFzcyI6Ik94aWRlLlBsYXllclZpdGFscyIsIm1ldGhvZCI6IlJwY1NldEhlYWx0aCIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjoxMDAwOCwiZmllbGRzIjpbWyJGbG9hdCIsIm5ld0hlYWx0aCJdXX0sIk94aWRlLlBsYXllclZpdGFscyQkUnBjU2V0SHVuZ2VyIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyVml0YWxzIiwibWV0aG9kIjoiUnBjU2V0SHVuZ2VyIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjI5NzMxLCJmaWVsZHMiOltbIkZsb2F0IiwibmV3SHVuZ2VyIl1dfSwiT3hpZGUuUGxheWVyVml0YWxzJCRScGNTZXRUaGlyc3QiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJWaXRhbHMiLCJtZXRob2QiOiJScGNTZXRUaGlyc3QiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MTAwMjIsImZpZWxkcyI6W1siRmxvYXQiLCJuZXdIdW5nZXIiXV19LCJPeGlkZS5QbGF5ZXJWaXRhbHMkJFJwY1NldFN0YXRzIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyVml0YWxzIiwibWV0aG9kIjoiUnBjU2V0U3RhdHMiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6NjQ5NzksImZpZWxkcyI6W1siRmxvYXQiLCJoZWFsdGgiXSxbIkZsb2F0IiwiaHVuZ2VyIl0sWyJGbG9hdCIsInRoaXJzdCJdXX0sIk94aWRlLlBsYXllclZpdGFscyQkUnBjU2V0TWV0YWJvbGlzbSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllclZpdGFscyIsIm1ldGhvZCI6IlJwY1NldE1ldGFib2xpc20iLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MzY2NSwiZmllbGRzIjpbWyJGbG9hdCIsInRlbXAiXSxbIkZsb2F0IiwicmFkbHZsIl0sWyJGbG9hdCIsInJhZHBzbiJdXX0sIk94aWRlLlBsYXllclZpdGFscyQkUnBjU2V0TGV2ZWxEYXRhIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyVml0YWxzIiwibWV0aG9kIjoiUnBjU2V0TGV2ZWxEYXRhIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjM4NDk1LCJmaWVsZHMiOltbIlZhckludCIsImx2bCJdLFsiRmxvYXQiLCJleHAiXSxbIlZhckludCIsIm5ld0x2bCJdLFsiVmFySW50IiwibmV3RXhwIl1dfSwiT3hpZGUuUGxheWVyVml0YWxzJCRDbWRPbkxhbmRlZCI6eyJjbGFzcyI6Ik94aWRlLlBsYXllclZpdGFscyIsIm1ldGhvZCI6IkNtZE9uTGFuZGVkIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjo1OTA4NCwiZmllbGRzIjpbWyJGbG9hdCIsImxhbmRTcGVlZCJdXX0sIk94aWRlLk1pbmVhYmxlT2JqZWN0JCRScGNEZXN0cm95T2JqZWN0Ijp7ImNsYXNzIjoiT3hpZGUuTWluZWFibGVPYmplY3QiLCJtZXRob2QiOiJScGNEZXN0cm95T2JqZWN0Iiwia2luZCI6IlJQQyIsImhhc2giOjYxODUwLCJmaWVsZHMiOltdfSwiT3hpZGUuTWluZWFibGVUcmVlJCRScGNEZXN0cm95VHJlZSI6eyJjbGFzcyI6Ik94aWRlLk1pbmVhYmxlVHJlZSIsIm1ldGhvZCI6IlJwY0Rlc3Ryb3lUcmVlIiwia2luZCI6IlJQQyIsImhhc2giOjE1MzExLCJmaWVsZHMiOltbIlZlY3RvcjMiLCJ2MTUiXV19LCJPeGlkZS5DQ0RyaXZlbkNvbnRyb2xsZXIkJENtZEZpeGVkTW92ZSI6eyJjbGFzcyI6Ik94aWRlLkNDRHJpdmVuQ29udHJvbGxlciIsIm1ldGhvZCI6IkNtZEZpeGVkTW92ZSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NDYxNTMsImZpZWxkcyI6W1siTW92ZSIsIm1vdmUiXV19LCJPeGlkZS5QbGF5ZXJEZWF0aEhhbmRsZXIkJFJwY09uRGVhdGgiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJEZWF0aEhhbmRsZXIiLCJtZXRob2QiOiJScGNPbkRlYXRoIiwia2luZCI6IlJQQyIsImhhc2giOjU5ODQ0LCJmaWVsZHMiOltbIkZsb2F0IiwiYWxpdmVUaW1lIl0sWyJTdHJpbmciLCJraWxsZXIiXSxbIlN0cmluZyIsIndlYXBvbiJdLFsiRmxvYXQiLCJkaXN0YW5jZSJdLFsiVmFySW50IiwiaGl0Ym94SWQiXSxbIlZlY3RvcjMiLCJ2MjgiXSxbIlZlY3RvcjMiLCJ2MjkiXV19LCJPeGlkZS5QbGF5ZXJEZWF0aEhhbmRsZXIkJFJwY1Nob3dTbGVlcGluZ0JhZ3MiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJEZWF0aEhhbmRsZXIiLCJtZXRob2QiOiJScGNTaG93U2xlZXBpbmdCYWdzIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjI4MjE4LCJmaWVsZHMiOltdfSwiT3hpZGUuR2FtZUNvbnRyb2xsZXIkJFJwY0dsb2JhbE1lc3NhZ2UiOnsiY2xhc3MiOiJPeGlkZS5HYW1lQ29udHJvbGxlciIsIm1ldGhvZCI6IlJwY0dsb2JhbE1lc3NhZ2UiLCJraW5kIjoiUlBDIiwiaGFzaCI6Mjg0NywiZmllbGRzIjpbWyJTdHJpbmciLCJtZXNzYWdlIl1dfSwiT3hpZGUuR2FtZUNvbnRyb2xsZXIkJFJwY1NheSI6eyJjbGFzcyI6Ik94aWRlLkdhbWVDb250cm9sbGVyIiwibWV0aG9kIjoiUnBjU2F5Iiwia2luZCI6IlJQQyIsImhhc2giOjU0OTI4LCJmaWVsZHMiOltbIlN0cmluZyIsInNlbmRlciJdLFsiU3RyaW5nIiwibWVzc2FnZSJdXX0sIk94aWRlLkdhbWVDb250cm9sbGVyJCRScGNTeW5jVGltZSI6eyJjbGFzcyI6Ik94aWRlLkdhbWVDb250cm9sbGVyIiwibWV0aG9kIjoiUnBjU3luY1RpbWUiLCJraW5kIjoiUlBDIiwiaGFzaCI6NDM3OTgsImZpZWxkcyI6W1siVmFySW50IiwieWVhciJdLFsiVmFySW50IiwibW9udGgiXSxbIlZhckludCIsImRheSJdLFsiRmxvYXQiLCJ0aW1lIl0sWyJWYXJJbnQiLCJ3ZWF0aGVyIl1dfSwiT3hpZGUuR2FtZUNvbnRyb2xsZXIkJFJwY1N5bmNWZW5kaW5nTWFya2VycyI6eyJjbGFzcyI6Ik94aWRlLkdhbWVDb250cm9sbGVyIiwibWV0aG9kIjoiUnBjU3luY1ZlbmRpbmdNYXJrZXJzIiwia2luZCI6IlJQQyIsImhhc2giOjQ1NDQwLCJmaWVsZHMiOltdfSwiT3hpZGUuUGxheWVyQ3JhZnRlciQkQ21kQ3JhZnRJdGVtIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyQ3JhZnRlciIsIm1ldGhvZCI6IkNtZENyYWZ0SXRlbSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MjMyMjEsImZpZWxkcyI6W1siU3RyaW5nIiwiaXRlbSJdLFsiVmFySW50IiwiYW1vdW50Il0sWyJWYXJJbnQiLCJza2luIl1dfSwiT3hpZGUuUGxheWVyQ3JhZnRlciQkQ21kQ2FuY2VsQ3JhZnRpbmdJdGVtIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyQ3JhZnRlciIsIm1ldGhvZCI6IkNtZENhbmNlbENyYWZ0aW5nSXRlbSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NTI1MTAsImZpZWxkcyI6W1siVmFySW50IiwiaW5kZXgiXV19LCJPeGlkZS5QbGF5ZXJFcXVpcG1lbnQkJFJwY1VwZGF0ZVByb3RlY3Rpb24iOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJFcXVpcG1lbnQiLCJtZXRob2QiOiJScGNVcGRhdGVQcm90ZWN0aW9uIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjU3MzA3LCJmaWVsZHMiOltbIlZhckludCIsImRlZiJdLFsiRmxvYXQiLCJyYWQiXSxbIkZsb2F0IiwiY29sZCJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRDbWRJbnRlcmFjdCI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludGVyYWN0aW9uIiwibWV0aG9kIjoiQ21kSW50ZXJhY3QiLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjQxOTY5LCJmaWVsZHMiOltbIlZhclVJbnQiLCJ0YXJnZXROZXRJZCJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRDbWRJbnRlcmFjdENvbXBvbmVudCI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludGVyYWN0aW9uIiwibWV0aG9kIjoiQ21kSW50ZXJhY3RDb21wb25lbnQiLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjIxNzM1LCJmaWVsZHMiOltbIlZhclVJbnQiLCJ0YXJnZXROZXRJZCJdLFsiVmFySW50IiwiY29tcG9uZW50Il1dfSwiT3hpZGUuUGxheWVySW50ZXJhY3Rpb24kJENtZEtleWxvY2siOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiIsIm1ldGhvZCI6IkNtZEtleWxvY2siLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjI2NjA3LCJmaWVsZHMiOltbIlZhclVJbnQiLCJ0YXJnZXROZXRJZCJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRDbWRTd2l0Y2hGaXJlIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVySW50ZXJhY3Rpb24iLCJtZXRob2QiOiJDbWRTd2l0Y2hGaXJlIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjo2MzM5NCwiZmllbGRzIjpbWyJWYXJVSW50IiwidGFyZ2V0TmV0SWQiXSxbIkJvb2wiLCJlbmFibGUiXV19LCJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiQkQ21kU3dpdGNoUmVjeWNsZXIiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiIsIm1ldGhvZCI6IkNtZFN3aXRjaFJlY3ljbGVyIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjo5MzA3LCJmaWVsZHMiOltbIlZhclVJbnQiLCJ0YXJnZXROZXRJZCJdLFsiQm9vbCIsImVuYWJsZSJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRScGNVcGRhdGVWZW5kaW5nSW5mbyI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludGVyYWN0aW9uIiwibWV0aG9kIjoiUnBjVXBkYXRlVmVuZGluZ0luZm8iLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6NTE1ODAsImZpZWxkcyI6W1siQm9vbCIsIm93bmVyIl0sWyJCb29sIiwiaGFzT3JkZXJzIl0sWyJTdHJpbmciLCJpdGVtcyJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRDbWRCdXlTaG9wSXRlbSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludGVyYWN0aW9uIiwibWV0aG9kIjoiQ21kQnV5U2hvcEl0ZW0iLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjQ0NTgwLCJmaWVsZHMiOltbIlZhclVJbnQiLCJ0YXJnZXROZXRJZCJdLFsiVmFySW50Iiwib3JkZXJJZCJdLFsiVmFySW50IiwiaXRlbUFtb3VudCJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRDbWRBZGRTaG9wT3JkZXIiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiIsIm1ldGhvZCI6IkNtZEFkZFNob3BPcmRlciIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NDI4NDIsImZpZWxkcyI6W1siVmFyVUludCIsInRhcmdldE5ldElkIl0sWyJTdHJpbmciLCJpdGVtSWQiXSxbIlZhckludCIsIml0ZW1BbW91bnQiXSxbIlN0cmluZyIsImNvc3RJZCJdLFsiVmFySW50IiwiY29zdFBlckl0ZW0iXV19LCJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiQkQ21kUmVtb3ZlU2hvcE9yZGVyIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVySW50ZXJhY3Rpb24iLCJtZXRob2QiOiJDbWRSZW1vdmVTaG9wT3JkZXIiLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjE5NDA2LCJmaWVsZHMiOltbIlZhclVJbnQiLCJ0YXJnZXROZXRJZCJdLFsiVmFySW50Iiwib3JkZXJJZCJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRDbWRUcnlSZXBhaXIiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiIsIm1ldGhvZCI6IkNtZFRyeVJlcGFpciIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6ODY0NywiZmllbGRzIjpbWyJWYXJVSW50IiwidGFyZ2V0TmV0SWQiXV19LCJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiQkQ21kVHJ5Q2xlYXJDdXBib2FyZCI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludGVyYWN0aW9uIiwibWV0aG9kIjoiQ21kVHJ5Q2xlYXJDdXBib2FyZCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NDI4NDUsImZpZWxkcyI6W1siVmFyVUludCIsInRhcmdldE5ldElkIl1dfSwiT3hpZGUuUGxheWVySW50ZXJhY3Rpb24kJENtZFRvb2xIaXQiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiIsIm1ldGhvZCI6IkNtZFRvb2xIaXQiLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjQyNDQyLCJmaWVsZHMiOltbIlZhclVJbnQiLCJ0YXJnZXROZXRJZCJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRDbWRIYW1tZXJIaXQiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiIsIm1ldGhvZCI6IkNtZEhhbW1lckhpdCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NTE5OCwiZmllbGRzIjpbWyJWYXJVSW50IiwidGFyZ2V0TmV0SWQiXV19LCJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiQkUnBjVXBkYXRlQW52aWxJbmZvIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVySW50ZXJhY3Rpb24iLCJtZXRob2QiOiJScGNVcGRhdGVBbnZpbEluZm8iLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MjAyOTYsImZpZWxkcyI6W1siU3RyaW5nQXJyYXkiLCJpdGVtcyJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRScGNVcGRhdGVDdXBib2FyZEluZm8iOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiIsIm1ldGhvZCI6IlJwY1VwZGF0ZUN1cGJvYXJkSW5mbyIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjo5NDE2LCJmaWVsZHMiOltbIlZhckludCIsImF1dGhvcml6ZWQiXV19LCJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiQkUnBjU2hvd0tleXBhZFVJIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVySW50ZXJhY3Rpb24iLCJtZXRob2QiOiJScGNTaG93S2V5cGFkVUkiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MjU1NzUsImZpZWxkcyI6W119LCJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiQkUnBjSGlkZUtleXBhZFVJIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVySW50ZXJhY3Rpb24iLCJtZXRob2QiOiJScGNIaWRlS2V5cGFkVUkiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6NTM3MjYsImZpZWxkcyI6W119LCJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiQkQ21kRW50ZXJMb2NrQ29kZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludGVyYWN0aW9uIiwibWV0aG9kIjoiQ21kRW50ZXJMb2NrQ29kZSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NDU4MTEsImZpZWxkcyI6W1siU3RyaW5nIiwiY29kZVN0cmluZyJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRScGNTaG93VGVjaFRyZWVVSSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludGVyYWN0aW9uIiwibWV0aG9kIjoiUnBjU2hvd1RlY2hUcmVlVUkiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MjY2NTEsImZpZWxkcyI6W119LCJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiQkUnBjU2hvd1F1ZXN0VUkiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiIsIm1ldGhvZCI6IlJwY1Nob3dRdWVzdFVJIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjIxMjgyLCJmaWVsZHMiOltbIkJvb2wiLCJjYW5TdGFydCJdLFsiU3RyaW5nIiwibWlzc2lvbiJdLFsiVmFySW50IiwicmV3YXJkIl0sWyJWYXJJbnQiLCJtaW51dGVzIl1dfSwiT3hpZGUuUGxheWVySW50ZXJhY3Rpb24kJFJwY0VudGVyVmVoaWNsZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludGVyYWN0aW9uIiwibWV0aG9kIjoiUnBjRW50ZXJWZWhpY2xlIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjExNjcyLCJmaWVsZHMiOltbIlZhclVJbnQiLCJ2ZWhJZCJdXX0sIk94aWRlLlBsYXllckludGVyYWN0aW9uJCRScGNNb3VudFNlYXQiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnRlcmFjdGlvbiIsIm1ldGhvZCI6IlJwY01vdW50U2VhdCIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjo0MTE0NCwiZmllbGRzIjpbWyJWYXJVSW50IiwidmVoSWQiXV19LCJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkkJFRhcmdldFBpY2t1cE5vdGljZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludmVudG9yeSIsIm1ldGhvZCI6IlRhcmdldFBpY2t1cE5vdGljZSIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjoyODU0MiwiZmllbGRzIjpbWyJWYXJJbnQiLCJpdGVtSWQiXSxbIlZhckludCIsImFtb3VudCJdXX0sIk94aWRlLlBsYXllckludmVudG9yeSQkVGFyZ2V0RHJvcHBlZE5vdGljZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludmVudG9yeSIsIm1ldGhvZCI6IlRhcmdldERyb3BwZWROb3RpY2UiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6NDQ5MjYsImZpZWxkcyI6W1siVmFySW50IiwiaXRlbUlkIl0sWyJWYXJJbnQiLCJhbW91bnQiXV19LCJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkkJENtZERyYWdJdGVtIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVySW52ZW50b3J5IiwibWV0aG9kIjoiQ21kRHJhZ0l0ZW0iLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjQ2OTQsImZpZWxkcyI6W1siU3RyaW5nIiwiZnJvbUNvbnRhaW5lciJdLFsiVmFySW50IiwiZnJvbUluZGV4Il0sWyJTdHJpbmciLCJ0b0NvbnRhaW5lciJdLFsiVmFySW50IiwidG9JbmRleCJdXX0sIk94aWRlLlBsYXllckludmVudG9yeSQkQ21kRHJvcEl0ZW0iOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkiLCJtZXRob2QiOiJDbWREcm9wSXRlbSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NjA2NjgsImZpZWxkcyI6W1siU3RyaW5nIiwiY29udGFpbmVyIl0sWyJWYXJJbnQiLCJpIl1dfSwiT3hpZGUuUGxheWVySW52ZW50b3J5JCRUYXJnZXRVcGRhdGVJdGVtSG9sZGVyIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVySW52ZW50b3J5IiwibWV0aG9kIjoiVGFyZ2V0VXBkYXRlSXRlbUhvbGRlciIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjoxNjIyOSwiZmllbGRzIjpbWyJTdHJpbmciLCJpdGVtIl0sWyJWYXJJbnQiLCJhbW91bnQiXSxbIkZsb2F0IiwiZHVyYWJpbGl0eSJdLFsiVmFySW50IiwiYW1tbyJdLFsiVmFySW50Iiwic2tpbiJdLFsiVmFySW50Iiwic2xvdElkIl1dfSwiT3hpZGUuUGxheWVySW52ZW50b3J5JCRScGNVcGRhdGVTZWxlY3RlZEl0ZW0iOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkiLCJtZXRob2QiOiJScGNVcGRhdGVTZWxlY3RlZEl0ZW0iLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6Mzk2MTYsImZpZWxkcyI6W1siVmFySW50Iiwic2xvdElkIl0sWyJGbG9hdCIsImR1cmFiaWxpdHkiXSxbIlZhckludCIsImFtbW8iXV19LCJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkkJFJwY1VwZGF0ZUl0ZW1Qcm9wZXJ0aWVzIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVySW52ZW50b3J5IiwibWV0aG9kIjoiUnBjVXBkYXRlSXRlbVByb3BlcnRpZXMiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6NTM3NTYsImZpZWxkcyI6W1siVmFySW50Iiwic2xvdElkIl0sWyJGbG9hdCIsImR1cmFiaWxpdHkiXSxbIlZhckludCIsImFtbW8iXV19LCJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkkJENtZEVxdWlwSXRlbSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludmVudG9yeSIsIm1ldGhvZCI6IkNtZEVxdWlwSXRlbSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NjI3NTMsImZpZWxkcyI6W1siVmFySW50IiwiaSJdXX0sIk94aWRlLlBsYXllckludmVudG9yeSQkUnBjRXF1aXBJdGVtIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVySW52ZW50b3J5IiwibWV0aG9kIjoiUnBjRXF1aXBJdGVtIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjU3NTU2LCJmaWVsZHMiOltbIlZhckludCIsImkiXV19LCJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkkJFJwY0Rlc3Ryb3lFcXVpcHBlZEl0ZW0iOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkiLCJtZXRob2QiOiJScGNEZXN0cm95RXF1aXBwZWRJdGVtIiwia2luZCI6IlJQQyIsImhhc2giOjM5NTIzLCJmaWVsZHMiOltbIkJvb2wiLCJ0aHJvd2luZyJdXX0sIk94aWRlLlBsYXllckludmVudG9yeSQkQ21kQ29uc3VtZUl0ZW0iOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkiLCJtZXRob2QiOiJDbWRDb25zdW1lSXRlbSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NDgxNTUsImZpZWxkcyI6W1siU3RyaW5nIiwiY29udGFpbmVyIl0sWyJWYXJJbnQiLCJpIl1dfSwiT3hpZGUuUGxheWVySW52ZW50b3J5JCRScGNDb25zdW1lU291bmQiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkiLCJtZXRob2QiOiJScGNDb25zdW1lU291bmQiLCJraW5kIjoiUlBDIiwiaGFzaCI6NDc2NzMsImZpZWxkcyI6W1siU3RyaW5nIiwiaXRlbU5hbWUiXV19LCJPeGlkZS5QbGF5ZXJJbnZlbnRvcnkkJENtZFNwbGl0SXRlbSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckludmVudG9yeSIsIm1ldGhvZCI6IkNtZFNwbGl0SXRlbSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MTM5MjgsImZpZWxkcyI6W1siU3RyaW5nIiwiY29udGFpbmVyIl0sWyJWYXJJbnQiLCJpIl0sWyJWYXJJbnQiLCJhbW91bnQiXV19LCJPeGlkZS5QbGF5ZXJMb290JCRDbWRTdG9wTG9vdGluZyI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckxvb3QiLCJtZXRob2QiOiJDbWRTdG9wTG9vdGluZyIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NzM0MywiZmllbGRzIjpbXX0sIk94aWRlLlBsYXllckxvb3QkJFRhcmdldFNldENvbnRhaW5lciI6eyJjbGFzcyI6Ik94aWRlLlBsYXllckxvb3QiLCJtZXRob2QiOiJUYXJnZXRTZXRDb250YWluZXIiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MTQzMDQsImZpZWxkcyI6W1siU3RyaW5nIiwicGFuZWwiXSxbIkludEFycmF5IiwiaWRzIl0sWyJJbnRBcnJheSIsImFtb3VudHMiXSxbIkZsb2F0QXJyYXkiLCJkdXJhYmlsaXRpZXMiXSxbIkludEFycmF5IiwiYW1tb3MiXSxbIkludEFycmF5Iiwic2tpbnMiXSxbIlZhclVJbnQiLCJ0YXJnZXROZXRJZCJdXX0sIk94aWRlLlBsYXllckxvb3QkJFRhcmdldFVwZGF0ZUl0ZW1Ib2xkZXIiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJMb290IiwibWV0aG9kIjoiVGFyZ2V0VXBkYXRlSXRlbUhvbGRlciIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjo1NTY2NywiZmllbGRzIjpbWyJTdHJpbmciLCJpdGVtIl0sWyJWYXJJbnQiLCJhbW91bnQiXSxbIkZsb2F0IiwiZHVyYWJpbGl0eSJdLFsiVmFySW50IiwiYW1tbyJdLFsiVmFySW50Iiwic2tpbiJdLFsiVmFySW50Iiwic2xvdElkIl1dfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkQ21kU2V0TG9va0FuZ2xlIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IkNtZFNldExvb2tBbmdsZSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MTAyMSwiZmllbGRzIjpbWyJGbG9hdCIsImxvb2siXV19LCJPeGlkZS5QbGF5ZXJNYW5hZ2VyJCRSZXNwYXduIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IlJlc3Bhd24iLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjE4NTQ0LCJmaWVsZHMiOltdfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkQ21kUmVzcGF3biI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJDbWRSZXNwYXduIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjoxODU0NCwiZmllbGRzIjpbXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJFJlc3Bhd25fMTM0MjMzMjgiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJNYW5hZ2VyIiwibWV0aG9kIjoiUmVzcGF3bl8xMzQyMzMyOCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MjA4OTcsImZpZWxkcyI6W1siVmFyVUludCIsInNsZWVwaW5nYmFnIl1dfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkQ21kUmVzcGF3bkF0Ijp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IkNtZFJlc3Bhd25BdCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MjA4OTcsImZpZWxkcyI6W1siVmFyVUludCIsInNsZWVwaW5nYmFnIl1dfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkU3VpY2lkZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJTdWljaWRlIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjozMDcyLCJmaWVsZHMiOltdfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkQ21kU3VpY2lkZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJDbWRTdWljaWRlIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjozMDcyLCJmaWVsZHMiOltdfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkQ21kUGxheWVyUmVhZHkiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJNYW5hZ2VyIiwibWV0aG9kIjoiQ21kUGxheWVyUmVhZHkiLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjIyMDAwLCJmaWVsZHMiOltdfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkVGFyZ2V0U3luY1RpbWUiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJNYW5hZ2VyIiwibWV0aG9kIjoiVGFyZ2V0U3luY1RpbWUiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MjkzODYsImZpZWxkcyI6W1siVmFySW50IiwieWVhciJdLFsiVmFySW50IiwibW9udGgiXSxbIlZhckludCIsImRheSJdLFsiRmxvYXQiLCJ0aW1lIl0sWyJWYXJJbnQiLCJ3ZWF0aGVyIl1dfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkVGFyZ2V0VXBkYXRlU2VydmVySW5mbyI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJUYXJnZXRVcGRhdGVTZXJ2ZXJJbmZvIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjE3OTAsImZpZWxkcyI6W1siU3RyaW5nIiwic2VydmVyTmFtZSJdLFsiVmFySW50IiwibWF4UGxheWVycyJdXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJFJwY1NldExvb2tBbmdsZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJScGNTZXRMb29rQW5nbGUiLCJraW5kIjoiUlBDIiwiaGFzaCI6MzU4MDAsImZpZWxkcyI6W1siRmxvYXQiLCJsb29rIl1dfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkVGFyZ2V0TWVzc2FnZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJUYXJnZXRNZXNzYWdlIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjQ2NjcyLCJmaWVsZHMiOltbIlN0cmluZyIsIm1zZyJdXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJFJwY1NldExhc3RBbmdsZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJScGNTZXRMYXN0QW5nbGUiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6OTM0MCwiZmllbGRzIjpbWyJGbG9hdCIsIngiXSxbIkZsb2F0IiwieSJdXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJFJwY09uSGl0Ijp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IlJwY09uSGl0Iiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjE1ODc0LCJmaWVsZHMiOltbIkJvb2wiLCJpc0hlYWRzaG90Il1dfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkQ21kU2F5Ijp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IkNtZFNheSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MzM3NjcsImZpZWxkcyI6W1siU3RyaW5nIiwibWVzc2FnZSJdXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJFJwY1NheSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJScGNTYXkiLCJraW5kIjoiUlBDIiwiaGFzaCI6ODQxMiwiZmllbGRzIjpbWyJTdHJpbmciLCJzZW5kZXIiXSxbIlN0cmluZyIsIm1lc3NhZ2UiXV19LCJPeGlkZS5QbGF5ZXJNYW5hZ2VyJCRDbWRTZW5kQ29tbWFuZCI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJDbWRTZW5kQ29tbWFuZCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MTczNDcsImZpZWxkcyI6W1siU3RyaW5nIiwiY29tbWFuZCJdXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJFJwY1NlbmRSZXBseSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJScGNTZW5kUmVwbHkiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MjY2MDMsImZpZWxkcyI6W1siU3RyaW5nIiwicmVwbHkiXV19LCJPeGlkZS5QbGF5ZXJNYW5hZ2VyJCRUYXJnZXRScGNTZW5kQ2xpZW50Q29tbWFuZCI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJUYXJnZXRScGNTZW5kQ2xpZW50Q29tbWFuZCIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjoyMzI4MiwiZmllbGRzIjpbWyJTdHJpbmciLCJzdHJDb21tYW5kIl1dfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkUnBjRm9yY2VQb3NpdGlvbiI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJScGNGb3JjZVBvc2l0aW9uIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjc5ODYsImZpZWxkcyI6W1siVmVjdG9yMyIsInYxNSJdXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJEV4aXRWZWhpY2xlIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IkV4aXRWZWhpY2xlIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjoxOTI1NiwiZmllbGRzIjpbXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJENtZEV4aXRWZWhpY2xlIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IkNtZEV4aXRWZWhpY2xlIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjoxOTI1NiwiZmllbGRzIjpbXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJFJwY0V4aXRWZWhpY2xlIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IlJwY0V4aXRWZWhpY2xlIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjU3MjU3LCJmaWVsZHMiOltbIlZlY3RvcjMiLCJ2MTkiXSxbIlZlY3RvcjMiLCJ2MjAiXV19LCJPeGlkZS5QbGF5ZXJNYW5hZ2VyJCREaXNtb3VudFNlYXQiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJNYW5hZ2VyIiwibWV0aG9kIjoiRGlzbW91bnRTZWF0Iiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjo1Njk2MiwiZmllbGRzIjpbXX0sIk94aWRlLlBsYXllck1hbmFnZXIkJENtZERpc21vdW50U2VhdCI6eyJjbGFzcyI6Ik94aWRlLlBsYXllck1hbmFnZXIiLCJtZXRob2QiOiJDbWREaXNtb3VudFNlYXQiLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjU2OTYyLCJmaWVsZHMiOltdfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkUnBjRGlzbW91bnRTZWF0Ijp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IlJwY0Rpc21vdW50U2VhdCIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjo3MjczLCJmaWVsZHMiOltbIlZlY3RvcjMiLCJ2MTkiXSxbIlZlY3RvcjMiLCJ2MjAiXV19LCJPeGlkZS5QbGF5ZXJNYW5hZ2VyJCRUYXJnZXRLaWNrIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyTWFuYWdlciIsIm1ldGhvZCI6IlRhcmdldEtpY2siLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MTkxMzEsImZpZWxkcyI6W1siU3RyaW5nIiwicmVhc29uIl1dfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkVGFyZ2V0Q29uc29sZU1lc3NhZ2UiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJNYW5hZ2VyIiwibWV0aG9kIjoiVGFyZ2V0Q29uc29sZU1lc3NhZ2UiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MTM2NDksImZpZWxkcyI6W1siU3RyaW5nIiwibXNnIl1dfSwiT3hpZGUuUGxheWVyTWFuYWdlciQkQ21kU2VuZEluZm8iOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJNYW5hZ2VyIiwibWV0aG9kIjoiQ21kU2VuZEluZm8iLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjQyNjA5LCJmaWVsZHMiOltbIlZhckludCIsImNhdGVnb3J5Il0sWyJTdHJpbmciLCJpbmZvIl1dfSwiT3hpZGUuUGxheWVyUHVyY2hhc2VzJCRDbWRCdXlJdGVtIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyUHVyY2hhc2VzIiwibWV0aG9kIjoiQ21kQnV5SXRlbSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6Mzg3MjUsImZpZWxkcyI6W1siU3RyaW5nIiwiaXRlbSJdLFsiVmFySW50IiwicHJpY2UiXV19LCJPeGlkZS5QbGF5ZXJQdXJjaGFzZXMkJFRhcmdldFVwZGF0ZUJhbGFuY2UiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJQdXJjaGFzZXMiLCJtZXRob2QiOiJUYXJnZXRVcGRhdGVCYWxhbmNlIiwia2luZCI6IlRhcmdldFJQQyIsImhhc2giOjQ4MTI2LCJmaWVsZHMiOltbIlZhckludCIsImJhbGFuY2UiXV19LCJPeGlkZS5QbGF5ZXJzTGlzdCQkUnBjVXBkYXRlTGlzdCI6eyJjbGFzcyI6Ik94aWRlLlBsYXllcnNMaXN0IiwibWV0aG9kIjoiUnBjVXBkYXRlTGlzdCIsImtpbmQiOiJSUEMiLCJoYXNoIjozNzkxNCwiZmllbGRzIjpbWyJTdHJpbmdBcnJheSIsIml0ZW1zIl1dfSwiT3hpZGUuUGxheWVyVGVhbSQkQ21kQ3JlYXRlVGVhbSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllclRlYW0iLCJtZXRob2QiOiJDbWRDcmVhdGVUZWFtIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjozMTAxLCJmaWVsZHMiOltbIlN0cmluZyIsInRlYW1OYW1lIl1dfSwiT3hpZGUuUGxheWVyVGVhbSQkUnBjVXBkYXRlVGVhbURhdGEiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJUZWFtIiwibWV0aG9kIjoiUnBjVXBkYXRlVGVhbURhdGEiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6Mzg0MjUsImZpZWxkcyI6W1siU3RyaW5nQXJyYXkiLCJpdGVtcyJdXX0sIk94aWRlLlBsYXllclRlYW0kJFJwY0NyZWF0ZVRlYW1SZXNwb25zZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllclRlYW0iLCJtZXRob2QiOiJScGNDcmVhdGVUZWFtUmVzcG9uc2UiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6MTA0MjQsImZpZWxkcyI6W1siQm9vbCIsImRvbmUiXSxbIlN0cmluZyIsInJlc3BvbnNlIl1dfSwiT3hpZGUuUGxheWVyVGVhbSQkQ21kSW52aXRlUGxheWVyIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyVGVhbSIsIm1ldGhvZCI6IkNtZEludml0ZVBsYXllciIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MjczMzgsImZpZWxkcyI6W1siU3RyaW5nIiwiaWQiXV19LCJPeGlkZS5QbGF5ZXJUZWFtJCRScGNTZW5kVGVhbUludml0ZSI6eyJjbGFzcyI6Ik94aWRlLlBsYXllclRlYW0iLCJtZXRob2QiOiJScGNTZW5kVGVhbUludml0ZSIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjozNTM2MSwiZmllbGRzIjpbWyJTdHJpbmciLCJ0ZWFtTmFtZSJdXX0sIk94aWRlLlBsYXllclRlYW0kJENtZEludml0YXRpb25BY3Rpb24iOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJUZWFtIiwibWV0aG9kIjoiQ21kSW52aXRhdGlvbkFjdGlvbiIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NzMyNCwiZmllbGRzIjpbWyJCb29sIiwic3RhdHVzIl1dfSwiT3hpZGUuUGxheWVyVGVhbSQkQ21kS2lja1RlYW1QbGF5ZXIiOnsiY2xhc3MiOiJPeGlkZS5QbGF5ZXJUZWFtIiwibWV0aG9kIjoiQ21kS2lja1RlYW1QbGF5ZXIiLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjM1MjMyLCJmaWVsZHMiOltbIlN0cmluZyIsImlkIl1dfSwiT3hpZGUuUGxheWVyVGVhbSQkQ21kTGVhdmVUZWFtIjp7ImNsYXNzIjoiT3hpZGUuUGxheWVyVGVhbSIsIm1ldGhvZCI6IkNtZExlYXZlVGVhbSIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MzMwMDQsImZpZWxkcyI6W119LCJQbGF5ZXJCbHVlcHJpbnRzJCRDbWRCbHVlcHJpbnRzUmVxdWVzdCI6eyJjbGFzcyI6IlBsYXllckJsdWVwcmludHMiLCJtZXRob2QiOiJDbWRCbHVlcHJpbnRzUmVxdWVzdCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MjU4MTUsImZpZWxkcyI6W119LCJQbGF5ZXJCbHVlcHJpbnRzJCRScGNVcGRhdGVUZWNoVHJlZSI6eyJjbGFzcyI6IlBsYXllckJsdWVwcmludHMiLCJtZXRob2QiOiJScGNVcGRhdGVUZWNoVHJlZSIsImtpbmQiOiJUYXJnZXRSUEMiLCJoYXNoIjo2MzgyNCwiZmllbGRzIjpbWyJTdHJpbmdBcnJheSIsIml0ZW1zIl1dfSwiUGxheWVyQmx1ZXByaW50cyQkUnBjU2V0UHVyY2hhc2VkSXRlbXMiOnsiY2xhc3MiOiJQbGF5ZXJCbHVlcHJpbnRzIiwibWV0aG9kIjoiUnBjU2V0UHVyY2hhc2VkSXRlbXMiLCJraW5kIjoiVGFyZ2V0UlBDIiwiaGFzaCI6NjIyNjIsImZpZWxkcyI6W1siU3RyaW5nQXJyYXkiLCJpdGVtcyJdXX0sIlBsYXllckJsdWVwcmludHMkJENtZFJlc2VhcmNoIjp7ImNsYXNzIjoiUGxheWVyQmx1ZXByaW50cyIsIm1ldGhvZCI6IkNtZFJlc2VhcmNoIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjo2MDksImZpZWxkcyI6W1siU3RyaW5nIiwiaXRlbSJdXX0sIlBsYXllcldlYXBvbiQkUnBjQ2hhbmdlU2FtZVdlYXBvbiI6eyJjbGFzcyI6IlBsYXllcldlYXBvbiIsIm1ldGhvZCI6IlJwY0NoYW5nZVNhbWVXZWFwb24iLCJraW5kIjoiUlBDIiwiaGFzaCI6NDgyNjUsImZpZWxkcyI6W119LCJQbGF5ZXJXZWFwb24kJENtZEZpcmVBbmltIjp7ImNsYXNzIjoiUGxheWVyV2VhcG9uIiwibWV0aG9kIjoiQ21kRmlyZUFuaW0iLCJraW5kIjoiQ29tbWFuZCIsImhhc2giOjE3MzI1LCJmaWVsZHMiOltdfSwiUGxheWVyV2VhcG9uJCRScGNGaXJlQW5pbSI6eyJjbGFzcyI6IlBsYXllcldlYXBvbiIsIm1ldGhvZCI6IlJwY0ZpcmVBbmltIiwia2luZCI6IlJQQyIsImhhc2giOjI1NDIsImZpZWxkcyI6W119LCJQbGF5ZXJXZWFwb24kJFJwY1JlbG9hZCI6eyJjbGFzcyI6IlBsYXllcldlYXBvbiIsIm1ldGhvZCI6IlJwY1JlbG9hZCIsImtpbmQiOiJSUEMiLCJoYXNoIjozNzM4LCJmaWVsZHMiOltdfSwiUGxheWVyV2VhcG9uJCRDbWRIaXRGeCI6eyJjbGFzcyI6IlBsYXllcldlYXBvbiIsIm1ldGhvZCI6IkNtZEhpdEZ4Iiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjo0ODU2NSwiZmllbGRzIjpbWyJWYXJJbnQiLCJ2MjMiXSxbIlZlY3RvcjMiLCJ2MzUiXSxbIlF1YXRlcm5pb24iLCJ2MzciXSxbIlZhckludCIsInYyMiJdXX0sIlBsYXllcldlYXBvbiQkUnBjSGl0RngiOnsiY2xhc3MiOiJQbGF5ZXJXZWFwb24iLCJtZXRob2QiOiJScGNIaXRGeCIsImtpbmQiOiJSUEMiLCJoYXNoIjoyMzQ2MCwiZmllbGRzIjpbWyJWYXJJbnQiLCJ0eXBlIl0sWyJWZWN0b3IzIiwidjIzIl0sWyJRdWF0ZXJuaW9uIiwidjI0Il0sWyJWYXJJbnQiLCJpbmRleCJdXX0sIlBsYXllcldlYXBvbiQkQ21kU2V0QWltIjp7ImNsYXNzIjoiUGxheWVyV2VhcG9uIiwibWV0aG9kIjoiQ21kU2V0QWltIiwia2luZCI6IkNvbW1hbmQiLCJoYXNoIjo0ODI2OCwiZmllbGRzIjpbWyJCb29sIiwidjQiXV19LCJQbGF5ZXJXZWFwb24kJFJwY1NldEFpbSI6eyJjbGFzcyI6IlBsYXllcldlYXBvbiIsIm1ldGhvZCI6IlJwY1NldEFpbSIsImtpbmQiOiJSUEMiLCJoYXNoIjoyNjkzMSwiZmllbGRzIjpbWyJCb29sIiwiZW5hYmxlIl1dfSwiUGxheWVyV2VhcG9uJCRDbWRWZXJpZnlTaG90Ijp7ImNsYXNzIjoiUGxheWVyV2VhcG9uIiwibWV0aG9kIjoiQ21kVmVyaWZ5U2hvdCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NjE1MDksImZpZWxkcyI6W1siVmFySW50Iiwid2VhcG9uSWQiXSxbIkJvb2wiLCJoaXQiXSxbIlZhclVJbnQiLCJ0YXJnZXRJZCJdLFsiVmFySW50IiwiaGl0Ym94SWQiXSxbIlZlY3RvcjMiLCJ2MjgiXSxbIlZlY3RvcjMiLCJ2MjkiXSxbIlZhckludCIsImZyYW1lQ291bnQiXV19LCJQbGF5ZXJXZWFwb24kJENtZFZlcmlmeUhpdCI6eyJjbGFzcyI6IlBsYXllcldlYXBvbiIsIm1ldGhvZCI6IkNtZFZlcmlmeUhpdCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NDU4MjYsImZpZWxkcyI6W1siVmFySW50Iiwid2VhcG9uSWQiXSxbIkJvb2wiLCJoaXQiXSxbIlZhclVJbnQiLCJ0YXJnZXRJZCJdLFsiVmFySW50IiwiaGl0Ym94SWQiXSxbIlZhckludCIsImZyYW1lQ291bnQiXV19LCJQbGF5ZXJXZWFwb24kJENtZFRyeUxhdW5jaCI6eyJjbGFzcyI6IlBsYXllcldlYXBvbiIsIm1ldGhvZCI6IkNtZFRyeUxhdW5jaCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6MjY2ODgsImZpZWxkcyI6W1siVmFySW50Iiwid2VhcG9uSWQiXSxbIlZlY3RvcjMiLCJ2MjIiXSxbIlZlY3RvcjMiLCJ2MjMiXSxbIlZhckludCIsImZyYW1lQ291bnQiXV19LCJQbGF5ZXJXZWFwb24kJENtZFRyeVJlbG9hZCI6eyJjbGFzcyI6IlBsYXllcldlYXBvbiIsIm1ldGhvZCI6IkNtZFRyeVJlbG9hZCIsImtpbmQiOiJDb21tYW5kIiwiaGFzaCI6NDE1MzAsImZpZWxkcyI6W1siVmFySW50Iiwid2VhcG9uSWQiXSxbIkJvb2wiLCJzZW5kIl1dfSwiT3hpZGUuQ0NEcml2ZW5Db250cm9sbGVyJCRScGNGaXhlZE1vdmUiOnsiY2xhc3MiOiJPeGlkZS5DQ0RyaXZlbkNvbnRyb2xsZXIiLCJtZXRob2QiOiJScGNGaXhlZE1vdmUiLCJraW5kIjoiUlBDIiwiaGFzaCI6NTIxNiwiZmllbGRzIjpbWyJNb3ZlIiwibW92ZSJdXX19fQ=='
)


def _load_manifest():
    """Манифест протокола: сначала файл проекта, затем встроенная копия.
    Нужно для запуска в Pyodide, где файлы проекта недоступны."""
    path = HERE / 'protocol_manifest.json'
    if path.exists():
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass  # битый/обрезанный файл - берём встроенную копию
    import base64 as _base64
    return json.loads(_base64.b64decode(_EMBEDDED_MANIFEST).decode('utf-8'))


MANIFEST = _load_manifest()
COMPONENTS = {v['class']: v['index'] for v in MANIFEST['components']}
RPCS = MANIFEST['remote_calls']

COMMANDS = {}
for _name, _spec in RPCS.items():
    if _spec['kind'] == 'Command' and _spec['class'].split('.')[-1] in COMPONENTS:
        COMMANDS[(COMPONENTS[_spec['class'].split('.')[-1]], _spec['hash'])] = _spec

MESSAGE_NAMES = ['LoginMsg', 'LoginSuccessMsg', 'ErrorMsg', 'CharacterSelectMsg',
                 'CharacterDeleteMsg', 'CharactersAvailableMsg'] + [
    'Mirror.' + n for n in ('ReadyMessage', 'NotReadyMessage', 'AddPlayerMessage',
    'SceneMessage', 'CommandMessage', 'RpcMessage', 'SpawnMessage', 'EntityStateMessage',
    'ObjectSpawnStartedMessage', 'ObjectSpawnFinishedMessage', 'ObjectDestroyMessage',
    'ObjectHideMessage', 'ChangeOwnerMessage', 'NetworkPingMessage', 'NetworkPongMessage',
    'TimeSnapshotMessage')]
MESSAGES = {message_id(n): n for n in MESSAGE_NAMES}
LOG = logging.getLogger('island')
