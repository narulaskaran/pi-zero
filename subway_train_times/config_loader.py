"""Shared YAML configuration loader with fallback path resolution and mtime caching."""

import logging
import threading
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

_cache = {}
_lock = threading.Lock()


def resolve_config_path(*candidates):
    """Return the first existing Path from candidates, or None."""
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if path.exists():
            return path
    return None


def load_yaml_config(*candidates):
    """Load the first existing YAML config from candidates, cached by (mtime_ns, size).

    Returns {} if no candidate exists or the file cannot be read/parsed.
    """
    path = resolve_config_path(*candidates)
    if path is None:
        return {}

    key = str(path.resolve())
    with _lock:
        try:
            stat = path.stat()
        except OSError:
            _cache.pop(key, None)
            return {}

        cached = _cache.get(key)
        if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return cached[2]

        try:
            with open(path, "r") as f:
                data = yaml.safe_load(f) or {}
        except (OSError, yaml.YAMLError) as exc:
            logger.warning("Failed to parse config %s: %s", path, exc)
            return {}

        if not isinstance(data, dict):
            logger.warning("Ignoring non-mapping config %s", path)
            return {}

        _cache[key] = (stat.st_mtime_ns, stat.st_size, data)
        return data


def clear_config_cache():
    """Clear the in-memory config cache (useful in tests)."""
    with _lock:
        _cache.clear()
