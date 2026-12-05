"""Layered configuration: defaults < TOML file < local TOML file < environment variables.

Three concerns, loaded independently so a broken section for one node can
never crash another:

- ``TransportConfig`` — the ``[transport]`` section: how to reach the zenoh
  network, plus the deployment namespace.
- per-node config — a node declares its own ``NodeConfig`` subclass; only
  the ``[node.<name>]`` section is validated for it.
- deployment-wide facts that belong to no single node (chassis geometry,
  frame ids, calibration) — :func:`load_section` reads any other section with
  the same precedence rules, so nodes that must agree on a value read it from
  one place.

Environment overrides use ``ZENODE_TRANSPORT__<FIELD>`` and
``ZENODE_<NODE>__<FIELD>`` (``__`` descends into nested models). Values are
parsed as JSON when possible, else taken as strings; comma-separated strings
are accepted for list fields.

The config file is found via (in order): an explicit path, ``$ZENODE_CONFIG``,
or ``./zenode.toml``. A sibling ``<stem>.local<suffix>`` file (for example
``zenode.local.toml``) in the same directory, if present, is deep-merged over
the main file before environment overrides are applied so per-machine settings
can stay out of version control. A missing file is not an error — defaults
apply.
"""

from __future__ import annotations

import json
import logging
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, TypeVar

import zenoh
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .errors import ConfigError, ContractError
from .topic import validate_namespace

logger = logging.getLogger(__name__)

ENV_CONFIG_PATH = "ZENODE_CONFIG"
DEFAULT_CONFIG_FILE = "zenode.toml"


class NodeConfig(BaseModel):
    """Base class for per-node settings models.

    TOML keys may be written in kebab-case (``max-speed``) or snake_case
    (``max_speed``); the loader normalizes them. Unknown keys are rejected so
    typos fail loudly.
    """

    model_config = ConfigDict(extra="forbid")


C = TypeVar("C", bound=NodeConfig)
M = TypeVar("M", bound=BaseModel)


class TransportConfig(NodeConfig):
    """How a node reaches the zenoh network, and where the contract lives."""

    mode: Literal["peer", "client"] = "peer"
    connect: list[str] = Field(default_factory=list)
    listen: list[str] = Field(default_factory=list)
    namespace: str = ""
    host: str = ""
    """The machine this node runs on, reported on ``NodeHealth.host``.

    A deployment label, not an identity — nothing is addressed by it, and no
    key contains it. Empty means ``socket.gethostname()``, which is the right
    answer on a robot and the wrong one in a container, where the hostname is a
    random hex id and the useful name is ``jetson-perception``. Same stance
    ``namespace`` takes: the deployment supplies it."""
    multicast_scouting: bool = True
    shared_memory: bool = False
    """Enable zenoh's shared-memory transport. Needed at **both** ends before a
    ``Topic(shm=True)`` actually avoids a copy; without it such a topic still
    publishes correctly, just through the normal path."""
    timestamping: bool = True
    """Deprecated, and ignored: timestamping is always on.

    zenode reads a message's publish time (``Envelope.ts_ns``) from zenoh's
    HLC sample timestamp, and latched topics need it for zenoh-ext's cache, so
    turning it off would silently disable ``max_age`` and the age statistics.
    ``false`` logs a warning; the field is removed in 0.4 (#30), after which a
    config that still sets it fails to load."""

    @field_validator("timestamping")
    @classmethod
    def _timestamping_is_always_on(cls, value: bool) -> bool:
        if not value:
            logger.warning(
                "[transport] timestamping = false is deprecated and ignored: zenode always "
                "enables HLC timestamping, because publish time and max_age depend on it. "
                "Remove the setting; it stops being accepted in 0.4"
            )
        return True

    @field_validator("namespace")
    @classmethod
    def _namespace_is_routable(cls, value: str) -> str:
        # The contract layer owns the rule; pydantic only reports it. ValueError
        # is what pydantic turns into a ValidationError naming the field.
        try:
            validate_namespace(value, what="[transport]")
        except ContractError as e:
            raise ValueError(str(e)) from None
        return value

    overrides: dict[str, Any] = Field(default_factory=dict)
    """Escape hatch: raw zenoh config entries, inserted as JSON5 by path
    (e.g. ``{"transport/link/tx/queue/congestion_control/wait_before_drop": 1000}``).

    ``timestamping/enabled`` is refused: it is the one entry zenode itself
    depends on (see :attr:`timestamping`)."""

    @field_validator("overrides")
    @classmethod
    def _overrides_keep_timestamping(cls, value: dict[str, Any]) -> dict[str, Any]:
        for path in value:
            if path.strip("/") in ("timestamping", "timestamping/enabled"):
                raise ValueError(
                    f"override {path!r} is not allowed: zenode needs HLC timestamping on, "
                    "because publish time and max_age are read from it"
                )
        return value

    def to_zenoh_config(self) -> zenoh.Config:
        cfg = zenoh.Config()
        cfg.insert_json5("mode", json.dumps(self.mode))
        if self.connect:
            cfg.insert_json5("connect/endpoints", json.dumps(self.connect))
        if self.listen:
            cfg.insert_json5("listen/endpoints", json.dumps(self.listen))
        cfg.insert_json5("scouting/multicast/enabled", json.dumps(self.multicast_scouting))
        cfg.insert_json5("timestamping/enabled", "true")
        cfg.insert_json5("transport/shared_memory/enabled", json.dumps(self.shared_memory))
        for path, value in self.overrides.items():
            cfg.insert_json5(path, json.dumps(value))
        return cfg


def find_config_file(
    path: str | Path | None = None, env: Mapping[str, str] | None = None
) -> Path | None:
    """Resolve the config file path; ``None`` if none exists."""
    environ = os.environ if env is None else env
    if path is not None:
        p = Path(path)
        if not p.is_file():
            raise ConfigError(f"config file not found: {p}")
        return p
    env_path = environ.get(ENV_CONFIG_PATH)
    if env_path:
        p = Path(env_path)
        if not p.is_file():
            raise ConfigError(f"${ENV_CONFIG_PATH} points to a missing file: {p}")
        return p
    default = Path(DEFAULT_CONFIG_FILE)
    return default if default.is_file() else None


def _sibling_local_path(config_path: Path) -> Path | None:
    """Return the sibling ``<stem>.local<suffix>`` file if it exists on disk.

    A path that is already a ``.local`` override (e.g. an explicit
    ``--config zenode.local.toml``) does not chain into ``.local.local``.
    """
    if config_path.stem.endswith(".local") or config_path.suffix == ".local":
        return None
    candidate = config_path.with_name(f"{config_path.stem}.local{config_path.suffix}")
    return candidate if candidate.is_file() else None


def find_local_config_file(
    path: str | Path | None = None, env: Mapping[str, str] | None = None
) -> Path | None:
    """Resolve the sibling local override file (e.g. ``zenode.local.toml``), if present.

    Looks next to the resolved main config file for ``<stem>.local<suffix>``.
    When no explicit ``path`` or ``$ZENODE_CONFIG`` is given and
    ``./zenode.toml`` does not exist, still checks for ``./zenode.local.toml``
    so per-machine overrides work over model defaults alone.
    """
    base = find_config_file(path, env)
    return _sibling_local_path(base if base is not None else Path(DEFAULT_CONFIG_FILE))


def _normalize_keys(data: Any) -> Any:
    """Recursively turn kebab-case dict keys into snake_case."""
    if isinstance(data, dict):
        return {
            (k.replace("-", "_") if isinstance(k, str) else k): _normalize_keys(v)
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [_normalize_keys(v) for v in data]
    return data


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"invalid TOML in {path}: {e}") from e


def _parse_env_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        if "," in raw:
            return [part.strip() for part in raw.split(",") if part.strip()]
        return raw


def _env_prefix(section: str) -> str:
    return f"ZENODE_{section.upper().replace('-', '_')}__"


def _env_overrides(section: str, environ: Mapping[str, str]) -> dict[str, Any]:
    prefix = _env_prefix(section)
    result: dict[str, Any] = {}
    for key, raw in environ.items():
        if not key.startswith(prefix):
            continue
        path = [part.lower() for part in key.removeprefix(prefix).split("__") if part]
        if not path:
            continue
        target = result
        for part in path[:-1]:
            target = target.setdefault(part, {})
            if not isinstance(target, dict):
                raise ConfigError(f"conflicting environment overrides at {key}")
        target[path[-1]] = _parse_env_value(raw)
    return result


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _validate_section(
    model: type[M],
    base_section: dict[str, Any],
    local_section: dict[str, Any],
    env_section: str,
    environ: Mapping[str, str],
    *,
    what: str,
) -> M:
    # Normalize each file's section before merging so kebab-case and snake_case
    # spellings of the same key (including nested tables) collide and merge
    # rather than shadowing each other.
    merged_files = _deep_merge(_normalize_keys(base_section), _normalize_keys(local_section))
    data = _deep_merge(merged_files, _env_overrides(env_section, environ))
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"invalid {what} configuration: {e}") from e


def _section_data(file: Path | None, section: str) -> dict[str, Any]:
    """The raw table at a dotted ``section`` path; ``{}`` if absent."""
    parts = section.split(".")
    if not section or any(not part for part in parts):
        raise ConfigError(f"section {section!r} must be a non-empty dotted path")
    if file is None:
        return {}
    data: Any = _read_toml(file)
    for depth, part in enumerate(parts):
        data = data.get(part, {})
        if isinstance(data, dict):
            continue
        where = ".".join(parts[: depth + 1])
        if depth < len(parts) - 1:
            raise ConfigError(f"[{where}] must be a table of tables ({file})")
        raise ConfigError(f"[{where}] must be a table ({file})")
    return data


def load_section(
    model: type[M],
    section: str,
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    *,
    env_section: str | None = None,
) -> M:
    """Load any config section — dotted paths descend into subtables.

    The general form behind :func:`load_transport_config` and
    :func:`load_node_config`, for values that belong to the deployment rather
    than to one node::

        [geometry]
        wheel-radius = 0.05

        geometry = load_section(Geometry, "geometry")

    If a sibling local override file (``<stem>.local<suffix>``, e.g.
    ``zenode.local.toml``) exists, its matching section is deep-merged over
    the main file before environment overrides are applied. Environment
    overrides use the last path segment (``ZENODE_GEOMETRY__WHEEL_RADIUS``)
    unless ``env_section`` says otherwise. A missing section is not an error —
    the model's defaults apply.
    """
    environ = os.environ if env is None else env
    file = find_config_file(path, environ)
    local_file = _sibling_local_path(file if file is not None else Path(DEFAULT_CONFIG_FILE))
    base_raw = _section_data(file, section)
    local_raw = _section_data(local_file, section)
    name = section.rsplit(".", 1)[-1] if env_section is None else env_section
    return _validate_section(model, base_raw, local_raw, name, environ, what=f"[{section}]")


def load_transport_config(
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> TransportConfig:
    """Load ``[transport]`` + ``ZENODE_TRANSPORT__*`` overrides."""
    return load_section(TransportConfig, "transport", path, env)


def load_node_config(
    model: type[C],
    node_name: str,
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> C:
    """Load ``[node.<name>]`` + ``ZENODE_<NAME>__*`` overrides.

    Only this node's section is validated — other sections of the file may be
    arbitrarily broken without affecting this node.
    """
    return load_section(model, f"node.{node_name}", path, env, env_section=node_name)
