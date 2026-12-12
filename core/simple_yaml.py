from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml


@lru_cache(maxsize=64)
def _parse_document(contents: bytes):
    return yaml.load(contents, Loader=yaml.CSafeLoader) or {}


def load_yaml(path: str | Path) -> Any:
    """Use the required PyYAML safe loader; no separate subset parser authority."""
    return deepcopy(_parse_document(Path(path).read_bytes()))
