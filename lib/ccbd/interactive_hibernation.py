"""Lifecycle fence shared by ordinary pane residency and recovery."""
from __future__ import annotations

import sys


def record_path(layout, name):
    return layout.agent_dir(name) / 'interactive-hibernation.json'


def retained(layout, name):
    if sys.platform != 'linux' or not callable(getattr(layout, 'agent_dir', None)):
        return False
    try:
        record_path(layout, name).lstat()
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        # Recovery must not race a transition whose record cannot be read.
        return True
    return True
