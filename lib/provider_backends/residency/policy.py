"""Residency policy for dedicated, non-interactive mailbox workers.

``agents.<name>.env.CCB_RESIDENCY`` selects how a mounted Agent keeps its
Provider running:

``always``    an ordinary resident pane; the default when the key is absent
``auto``      a worker owns the native session from launch on and may hibernate when idle
``ondemand``  a worker opens the native session when the first task arrives

OMP is never launched from here, but it follows the same policy: CCB_RESIDENCY
selects its M5 worker, and without it the legacy ``CCB_OMP_WORKER=1`` counts as
``auto``. Either way the Agent must be one that may run a worker. Every function
reads the Agent spec or a provider name and nothing else.
"""
from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path
import sys

from . import availability

ALWAYS = 'always'
AUTO = 'auto'
ONDEMAND = 'ondemand'
MODES = (ALWAYS, AUTO, ONDEMAND)
WORKER_MODES = (AUTO, ONDEMAND)
ENV_NAME = 'CCB_RESIDENCY'
LEGACY_OMP_ENV_NAME = 'CCB_OMP_WORKER'
LEGACY_OMP_PROVIDER = 'omp'

FRONTDESK_NAME = 'frontdesk'
# The installed Frontdesk role pack; its Agent is the user's interactive entry.
FRONTDESK_ROLE = 'ccb_frontdesk'
PANE_BACKED_RUNTIME_MODE = 'pane-backed'
UNVERIFIED_PROVIDER = 'provider_unverified'

# The only Providers with a verified worker driver in this package. A name is
# added here once its driver is proven and never inferred from a module that
# happens to sit beside the supervisor; OMP keeps the M5 worker instead.
VERIFIED_DRIVERS = ('pi', 'claude', 'codex', 'opencode')

_PACKAGE_DIR = Path(__file__).resolve().parent


def requested(spec) -> str | None:
    """The normalized policy the Agent asks for, or None when it does not.

    An empty value counts as absent. Any other value outside MODES is a
    configuration error and raises ValueError instead of being ignored.
    """
    raw = dict(getattr(spec, 'env', None) or {}).get(ENV_NAME)
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text:
        return None
    if text not in MODES:
        raise ValueError(
            f'{ENV_NAME} must be one of {", ".join(MODES)}, not {str(raw).strip()!r}'
        )
    return text


def mode(spec) -> str:
    """The effective residency mode of an Agent.

    A worker mode is reported only for an Agent that may run one: on Linux, not
    a protected Agent and, outside OMP, a Provider with a verified driver.
    Anything else is ``always``. Only an invalid CCB_RESIDENCY value raises
    ValueError.
    """
    provider = _provider_of(spec)
    if getattr(spec, 'native_residency', False):
        from .native_pane import PROVIDERS
        if provider in PROVIDERS:
            return ALWAYS
    want = _requested_worker(spec, provider)
    if (want in WORKER_MODES and sys.platform == 'linux' and not _protected(spec)
            and (provider == LEGACY_OMP_PROVIDER or supported(provider))):
        return want
    return ALWAYS


def _requested_worker(spec, provider: str) -> str | None:
    """The worker mode asked for: CCB_RESIDENCY, or CCB_OMP_WORKER=1 as legacy auto for OMP."""
    want = requested(spec)
    if want is None and provider == LEGACY_OMP_PROVIDER:
        want = AUTO if dict(getattr(spec, 'env', None) or {}).get(LEGACY_OMP_ENV_NAME) == '1' else None
    return want


def reason(spec) -> str:
    """Why an Agent stays an ordinary pane; '' when a worker mode applies.

    ``not_requested`` and ``always`` need no action. ``frontdesk_protected``,
    ``external_runtime`` and ``interactive_agent`` are never made workers, and
    ``platform_unsupported`` names a host without Linux tmux workers, and a
    Provider without a verified driver reports its ``availability.BLOCKERS``
    code, or ``provider_unverified`` when none is declared.
    """
    if mode(spec) != ALWAYS:
        return ''
    provider = _provider_of(spec)
    want = _requested_worker(spec, provider)
    if want is None:
        return 'not_requested'
    if want == ALWAYS:
        return ALWAYS
    return (_protected(spec) or ('' if sys.platform == 'linux' else 'platform_unsupported')
            or blocker(provider))


def supported(provider: str) -> bool:
    """True when this package holds the verified worker driver of the Provider."""
    return blocker(provider) == ''


def blocker(provider: str) -> str:
    """The short reason a Provider has no worker driver here, or '' when it has one."""
    provider = _provider_name(provider)
    if provider == LEGACY_OMP_PROVIDER:
        return 'omp_m5_worker_only'
    code = str(availability.BLOCKERS.get(provider) or '').strip()
    if code:
        return code
    return '' if provider in VERIFIED_DRIVERS else UNVERIFIED_PROVIDER


def signature(spec) -> str:
    """Digest of the whole Agent record; any configuration change alters it.

    Identical to the M5 OMP worker signature, so one sidecar key has the same
    meaning for every Provider.
    """
    record = json.dumps(spec.to_record(), sort_keys=True)
    return hashlib.sha256(record.encode()).hexdigest()


def driver(provider: str):
    """The verified driver module (``Driver``, ``validate``) of a Provider.

    Raises ValueError for a Provider without one, or whose module does not
    live beside the supervisor and expose both callables.
    """
    provider = _provider_name(provider)
    if not supported(provider):
        raise ValueError(f'no residency driver for {provider}: {blocker(provider)}')
    module = importlib.import_module(f'{__package__}.{provider}')
    if (Path(module.__file__).resolve().parent != _PACKAGE_DIR
            or not callable(getattr(module, 'Driver', None))
            or not callable(getattr(module, 'validate', None))):
        raise ValueError(f'residency driver for {provider} does not expose Driver and validate')
    return module


def _provider_of(spec) -> str:
    return _provider_name(getattr(spec, 'provider', ''))


def _provider_name(provider: object) -> str:
    return str(provider or '').strip().lower()


def _protected(spec) -> str:
    """The first reason an Agent must stay an ordinary pane, or ''."""
    name = str(getattr(spec, 'name', '') or '').strip().lower()
    role = str(getattr(spec, 'role', '') or '').strip().lower()
    if _is_frontdesk(name, role):
        return 'frontdesk_protected'
    runtime_mode = getattr(spec, 'runtime_mode', None)
    if str(getattr(runtime_mode, 'value', runtime_mode) or '').strip().lower() != PANE_BACKED_RUNTIME_MODE:
        return 'external_runtime'
    if getattr(spec, 'dispatch_disabled', False):
        return 'interactive_agent'
    return ''


def _is_frontdesk(name: str, role: str) -> bool:
    """Frontdesk by Agent name, or by the installed role under any publisher."""
    return name == FRONTDESK_NAME or role.rsplit('.', 1)[-1] in {FRONTDESK_NAME, FRONTDESK_ROLE}


__all__ = [
    'ALWAYS',
    'AUTO',
    'ENV_NAME',
    'FRONTDESK_ROLE',
    'LEGACY_OMP_ENV_NAME',
    'LEGACY_OMP_PROVIDER',
    'MODES',
    'ONDEMAND',
    'UNVERIFIED_PROVIDER',
    'VERIFIED_DRIVERS',
    'WORKER_MODES',
    'blocker',
    'driver',
    'mode',
    'reason',
    'requested',
    'signature',
    'supported',
]
