from __future__ import annotations

from .ack import build_ack_handler
from .attach import build_attach_handler
from .cancel import build_cancel_handler
from .comms_recover import build_comms_recover_handler
from .get import build_get_handler
from .followup import build_followup_handler
from .inbox import build_inbox_handler
from .mailbox_head import build_mailbox_head_handler
from .ping import build_ping_handler
from .project_focus import (
    build_project_focus_agent_handler,
    build_project_focus_window_handler,
    build_project_sidebar_click_handler,
)
from .project_clear import build_project_clear_context_handler
from .project_compact import build_project_compact_context_handler
from .project_reload import build_project_reload_config_handler
from .project_residency import build_project_foreground_open_handler, build_project_residency_handler
from .project_restart import build_project_restart_agent_handler, build_project_restart_panes_handler
from .project_view import build_project_view_dismiss_comms_handler, build_project_view_handler
from .queue import build_queue_handler
from .resubmit import build_resubmit_handler
from .restore import build_restore_handler
from .retry import build_retry_handler
from .shutdown import build_shutdown_handler
from .start import build_start_handler
from .stop_all import build_stop_all_handler
from .submit import build_submit_handler
from .trace import build_trace_handler
from .watch import build_watch_handler

__all__ = [
    'build_ack_handler',
    'build_attach_handler',
    'build_cancel_handler',
    'build_comms_recover_handler',
    'build_get_handler',
    'build_followup_handler',
    'build_inbox_handler',
    'build_mailbox_head_handler',
    'build_ping_handler',
    'build_project_focus_agent_handler',
    'build_project_focus_window_handler',
    'build_project_sidebar_click_handler',
    'build_project_clear_context_handler',
    'build_project_compact_context_handler',
    'build_project_reload_config_handler',
    'build_project_foreground_open_handler',
    'build_project_residency_handler',
    'build_project_restart_agent_handler',
    'build_project_restart_panes_handler',
    'build_project_view_dismiss_comms_handler',
    'build_project_view_handler',
    'build_queue_handler',
    'build_resubmit_handler',
    'build_restore_handler',
    'build_retry_handler',
    'build_shutdown_handler',
    'build_start_handler',
    'build_stop_all_handler',
    'build_submit_handler',
    'build_trace_handler',
    'build_watch_handler',
]
