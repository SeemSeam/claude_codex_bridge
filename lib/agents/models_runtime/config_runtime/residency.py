from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from provider_backends.residency import implicit, policy

from ..names import AgentValidationError
from .spec import AgentSpec

ALWAYS = policy.ALWAYS
AUTO = policy.AUTO
ONDEMAND = policy.ONDEMAND
RESIDENCY_MODES = tuple(policy.MODES)
# The modes that hand an Agent to a worker; ``always`` is an ordinary pane.
RESIDENCY_WORKER_MODES = tuple(policy.WORKER_MODES)
RESIDENCY_ENV_NAME = policy.ENV_NAME
LEGACY_OMP_WORKER_ENV_NAME = policy.LEGACY_OMP_ENV_NAME

# What a project gets when its config names no mode: a worker that may hibernate when idle.
DEFAULT_RESIDENCY_MODE = AUTO
DEFAULT_RESIDENCY_IDLE_S = 1800
DEFAULT_RESIDENCY_MIN_RESIDENT_S = 600
DEFAULT_RESIDENCY_PROBE_INTERVAL_S = 30
# Inclusive bounds, in whole seconds, of each time threshold.
RESIDENCY_SECONDS_BOUNDS = {
    'idle_s': (1, 86400),
    'min_resident_s': (0, 86400),
    'probe_interval_s': (1, 3600),
}
_RESIDENCY_DEFAULTS = {
    'default_mode': DEFAULT_RESIDENCY_MODE,
    'idle_s': DEFAULT_RESIDENCY_IDLE_S,
    'min_resident_s': DEFAULT_RESIDENCY_MIN_RESIDENT_S,
    'probe_interval_s': DEFAULT_RESIDENCY_PROBE_INTERVAL_S,
}


@dataclass(frozen=True)
class ResidencyConfig:
    """The project ``[residency]`` table: how long mounted Agents keep their Provider running.

    ``default_mode`` is the mode of every eligible Agent whose own env does not
    name one; ``always`` leaves all of them as ordinary panes. The thresholds
    are policy constants read by the residency runtime: ``idle_s`` of confirmed
    inactivity before a worker may hibernate, ``min_resident_s`` to stay
    resident after a wake, and ``probe_interval_s`` between checks.

    ``explicit_keys`` are the keys the config text wrote. A table that names no
    ``default_mode`` takes the implicit default, and ``to_config_dict`` keeps
    it implicit so that a canonical render never pins it.
    """

    default_mode: str = DEFAULT_RESIDENCY_MODE
    idle_s: int = DEFAULT_RESIDENCY_IDLE_S
    min_resident_s: int = DEFAULT_RESIDENCY_MIN_RESIDENT_S
    probe_interval_s: int = DEFAULT_RESIDENCY_PROBE_INTERVAL_S
    # A hand-built table chooses every value; the parser names only the keys it read.
    explicit_keys: tuple[str, ...] = field(default=tuple(_RESIDENCY_DEFAULTS), compare=False)

    def __post_init__(self) -> None:
        mode = self.default_mode.strip().lower() if isinstance(self.default_mode, str) else ''
        if mode not in RESIDENCY_MODES:
            raise AgentValidationError(f'residency.default_mode must be one of: {", ".join(RESIDENCY_MODES)}')
        object.__setattr__(self, 'default_mode', mode)
        for key, (low, high) in RESIDENCY_SECONDS_BOUNDS.items():
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise AgentValidationError(f'residency.{key} must be an integer from {low} to {high}')
            object.__setattr__(self, key, int(value))
        object.__setattr__(self, 'explicit_keys', tuple(str(item) for item in self.explicit_keys))

    @property
    def default_mode_explicit(self) -> bool:
        """The table chose its mode; otherwise the Agent inherits the implicit default."""
        return 'default_mode' in self.explicit_keys or self.default_mode != DEFAULT_RESIDENCY_MODE

    def to_record(self) -> dict[str, Any]:
        return {
            'default_mode': self.default_mode,
            'idle_s': self.idle_s,
            'min_resident_s': self.min_resident_s,
            'probe_interval_s': self.probe_interval_s,
        }

    def to_config_dict(self) -> dict[str, Any]:
        """The keys the config text wrote, plus any value that no longer is the default."""
        return {
            key: value
            for key, value in self.to_record().items()
            if key in self.explicit_keys or value != _RESIDENCY_DEFAULTS[key]
        }


# The table a validated project inherits when its file holds no ``[residency]`` table at all.
IMPLICIT_RESIDENCY = ResidencyConfig(explicit_keys=())


def resolve_agent_residency(spec: AgentSpec, *, residency: ResidencyConfig | None) -> AgentSpec:
    """The Agent's effective spec under a project ``[residency]`` table.

    The result depends only on the configured env and that table: keys inherited
    by an earlier resolution are dropped first, so rebuilding a ProjectConfig
    with another table never keeps a stale mode. A spec already resolved under
    the same table is returned as it is.

    An Agent whose own env names ``CCB_RESIDENCY``, or the legacy OMP
    ``CCB_OMP_WORKER``, keeps that value whatever it is. One started from an
    interactive command template is left alone too: a worker launch would
    refuse it. Otherwise the project mode becomes ``CCB_RESIDENCY`` for an
    Agent that may run a worker (``policy.mode``); every other Agent keeps an
    ordinary pane. The implicit default also stays away from a launch the worker
    would refuse or alter (``implicit.can_default``).
    """
    implicit_default = residency is not None and residency.default_mode == AUTO and not residency.default_mode_explicit
    if (
        residency is not None
        and spec.inherited_env_keys == (RESIDENCY_ENV_NAME,)
        and spec.env.get(RESIDENCY_ENV_NAME) == residency.default_mode
        and spec.implicit_residency is implicit_default
    ):
        return spec
    if spec.inherited_env_keys:
        spec = replace(spec, env=spec.explicit_env(), inherited_env_keys=(), implicit_residency=False)
    if residency is None or residency.default_mode not in RESIDENCY_WORKER_MODES:
        return spec
    env = spec.env
    if (
        RESIDENCY_ENV_NAME in env
        or LEGACY_OMP_WORKER_ENV_NAME in env
        or spec.provider_command_template is not None
    ):
        return spec
    inherited = replace(
        spec,
        env={**env, RESIDENCY_ENV_NAME: residency.default_mode},
        inherited_env_keys=(RESIDENCY_ENV_NAME,),
        implicit_residency=implicit_default,
    )
    if policy.mode(inherited) != residency.default_mode:
        return spec
    if implicit_default and not implicit.can_default(spec):
        return spec
    return inherited


__all__ = [
    'ALWAYS',
    'AUTO',
    'DEFAULT_RESIDENCY_IDLE_S',
    'DEFAULT_RESIDENCY_MIN_RESIDENT_S',
    'DEFAULT_RESIDENCY_MODE',
    'DEFAULT_RESIDENCY_PROBE_INTERVAL_S',
    'IMPLICIT_RESIDENCY',
    'LEGACY_OMP_WORKER_ENV_NAME',
    'ONDEMAND',
    'RESIDENCY_ENV_NAME',
    'RESIDENCY_MODES',
    'RESIDENCY_SECONDS_BOUNDS',
    'RESIDENCY_WORKER_MODES',
    'ResidencyConfig',
    'resolve_agent_residency',
]
