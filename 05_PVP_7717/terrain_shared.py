"""Read-only shared terrain; retain local ZIP as an authoritative fallback."""
import json
import mmap
import zlib
import zipfile
from pathlib import Path


def cache_name(info):
    return f"terrain-{info.CRC:08x}-{info.file_size}.bin"


def load_heights(here):
    here = Path(here)
    local = here / 'terrain_cache.zip'
    archive_path = local if local.is_file() else here.parent / '00_SHARED_STATIC' / 'terrain_cache.zip'
    with zipfile.ZipFile(archive_path) as archive:
        info = archive.getinfo('heights.bin')
        resolution = int(json.loads(archive.read('metadata.json'))['resolution'])
        if resolution < 2 or info.file_size != resolution * resolution * 2:
            raise ValueError('Invalid terrain resolution or height array length')
        shared = here.parent / '00_SHARED_STATIC' / cache_name(info)
        mapped = None
        try:
            with shared.open('rb') as f:
                if f.seek(0, 2) == info.file_size:
                    mapped = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            if mapped is not None:
                if zlib.crc32(mapped) == info.CRC:
                    return mapped, resolution
                mapped.close()
        except (OSError, ValueError):
            if mapped is not None:
                mapped.close()
        return archive.read(info), resolution
