"""``cacheconfig.json`` — per-directory vary rules and the variant map.

Layout::

    {
      "vary": {"query": ["page"], "headers": ["Accept-Language"]},
      "variants": {"a91f3c": {"query": {"page": ["2"]}, "headers": {"accept-language": "en"}}}
    }

The file is optional. Absent, malformed, or partially deleted files degrade to
"no vary rules / unknown variant", which is a cache miss rather than an error.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .key import VaryRules

CACHECONFIG_NAME = "cacheconfig.json"


def _as_names(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(str(name) for name in value)
    return ()


def write_atomically(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via a temp file so readers never see a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(handle, "wb") as tmp:
            tmp.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


@dataclass
class CacheConfig:
    """Parsed ``cacheconfig.json`` for a single directory."""

    vary: VaryRules = field(default_factory=VaryRules)
    variants: dict[str, dict[str, object]] = field(default_factory=dict)

    @classmethod
    def load(cls, directory: Path) -> "CacheConfig":
        """Read the config from ``directory``; return an empty config if absent or invalid."""
        try:
            raw = json.loads((Path(directory) / CACHECONFIG_NAME).read_text("utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        vary = raw.get("vary")
        vary = vary if isinstance(vary, dict) else {}
        variants = raw.get("variants")
        return cls(
            vary=VaryRules(
                query=_as_names(vary.get("query")), headers=_as_names(vary.get("headers"))
            ),
            variants=variants if isinstance(variants, dict) else {},
        )

    def save(self, directory: Path) -> None:
        """Write the config atomically, creating ``directory`` if needed."""
        payload = {
            "vary": {"query": list(self.vary.query), "headers": list(self.vary.headers)},
            "variants": self.variants,
        }
        write_atomically(
            Path(directory) / CACHECONFIG_NAME,
            json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n",
        )

    def record_variant(self, variant: str, values: dict[str, object]) -> None:
        """Remember what a variant hash stands for (for human inspection and clearing)."""
        if variant:
            self.variants[variant] = values
