# -*- coding: utf-8 -*-
"""Removes the coal item from saved data after coal was deleted from the game."""
from __future__ import annotations

import json
import logging
import os

LOG = logging.getLogger(__name__)

COAL_NAMES = {"coal"}


def _strip(node):
    removed = 0
    if isinstance(node, dict):
        for key in list(node.keys()):
            val = node[key]
            if isinstance(val, dict) and str(val.get("name", "")).strip().lower() in COAL_NAMES:
                del node[key]
                removed += 1
            else:
                removed += _strip(val)
    elif isinstance(node, list):
        keep = []
        for val in node:
            if isinstance(val, dict) and str(val.get("name", "")).strip().lower() in COAL_NAMES:
                removed += 1
                continue
            removed += _strip(val)
            keep.append(val)
        if len(keep) != len(node):
            node[:] = keep
    return removed


def purge_file(path):
    path = str(path)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return 0
    except Exception:
        LOG.exception("COAL purge: %s could not be read", path)
        return 0
    n = _strip(data)
    if n:
        tmp = path + ".coal.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
        except Exception:
            LOG.exception("COAL purge: %s could not be written", path)
            return 0
        LOG.info("COAL purge: %s - %s stacks removed", path, n)
    return n


def purge_all(base_dir):
    total = 0
    for name in ("players.json", "world_save.json", "backpacks.json", "boxes.json"):
        total += purge_file(os.path.join(str(base_dir), name))
    LOG.info("COAL purge: total %s stacks removed", total)
    return total
