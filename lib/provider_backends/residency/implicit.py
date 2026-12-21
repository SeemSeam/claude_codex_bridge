"""Whether an Agent may be given ``CCB_RESIDENCY=auto`` implicitly.

A default must never turn a launch into one the worker launch refuses or
silently changes. ``can_default`` repeats, from the Agent spec alone, the
launch-flag checks ``launcher`` and the OMP launcher apply to a worker, so an
Agent that carries an interactive override keeps whatever it asked for. It
reads no ``CCB_RESIDENCY`` value and decides no policy: the caller qualifies
the Agent first and uses this only to drop a default it was about to add.
"""
from __future__ import annotations

import os

from provider_command_defaults import _PROVIDER_START_ENV_VARS, provider_start_parts

from . import policy

# Startup options the OMP launcher refuses for its M5 worker.
_OMP_STARTUP_OVERRIDES = ('--session-dir', '--no-session', '--mode', '--print', '-p', '--')
_OMP_PLAIN = ['omp']


def can_default(spec) -> bool:
    """True when an implicit ``auto`` would start the worker this Agent's launch flags allow."""
    if str(getattr(spec, 'provider_command_template', None) or '').strip():
        return False
    provider = str(getattr(spec, 'provider', '') or '').strip().lower()
    args = [str(arg) for arg in (getattr(spec, 'startup_args', None) or ())]
    if provider == policy.LEGACY_OMP_PROVIDER:
        # Same test as the M5 launcher: the plain executable, without session overrides.
        return provider_start_parts(provider) == _OMP_PLAIN and not any(
            arg.split('=', 1)[0] in _OMP_STARTUP_OVERRIDES for arg in args)
    # Any *_START_CMD override has no checked meaning for a worker.
    if str(os.environ.get(_PROVIDER_START_ENV_VARS.get(provider, ''), '') or '').strip():
        return False
    if not policy.supported(provider):
        return False
    try:
        policy.driver(provider).validate([*provider_start_parts(provider), *args])
    except ValueError:
        return False
    return True


__all__ = ['can_default']
