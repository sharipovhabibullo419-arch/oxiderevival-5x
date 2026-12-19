"""Wire encoding recovered from the supplied IL2CPP client (not stock Mirror)."""
import math
import struct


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
    return struct.pack('<H', len(data) + 1) + data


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
    return struct.pack('<H', message_id(name)) + payload


def batch(messages, timestamp):
    return struct.pack('<d', timestamp) + b''.join(varuint(len(m)) + m for m in messages)


def frame(data):
    return struct.pack('>I', len(data)) + data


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
        return struct.unpack('<' + fmt, self.take(struct.calcsize('<' + fmt)))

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
        return b'\x00' if value is None else varuint(len(value) + 1) + b''.join(string(v) for v in value)
    if kind in ('VarUInt', 'VarULong'):
        return varuint(value)
    if kind in ('VarInt', 'VarLong'):
        return varint(value)
    if kind == 'String':
        return string(value)
    if kind in ('ArraySegmentAndSize', 'BytesAndSize'):
        return blob(value)
    if kind == 'Move':
        return struct.pack('<B10f', value['state'], *value['position'], *value['direction'], *value['velocity'], value['yRotation'])
    if kind not in FORMATS:
        raise ProtocolError('unsupported encoding: ' + kind)
    args = value if isinstance(value, (list, tuple)) else (value,)
    return struct.pack('<' + FORMATS[kind], *args)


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
    if any(isinstance(v, float) and not math.isfinite(v) for v in values):
        raise ProtocolError('non-finite numeric field')
    return values[0] if len(values) == 1 else values