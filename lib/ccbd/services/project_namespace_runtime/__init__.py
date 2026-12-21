from __future__ import annotations

from .additive_patch import (
    NamespacePatchApplyResult,
    apply_reload_patch,
    assert_preserved_agent_panes,
    snapshot_preserved_agent_panes,
)
from .controller import ProjectNamespaceController
from .layout_signature import (
    advance_namespace_layout_signature,
    restore_namespace_layout_signature,
)
from .move_patch_recovery import MovePaneJournal, move_pane_journal
from .models import ProjectNamespace, ProjectNamespaceDestroySummary
from .topology_plan import NamespaceTopologyPlan, NamespaceWindowPlan, SidebarPanePlan, build_namespace_topology_plan

__all__ = [
    'MovePaneJournal',
    'NamespacePatchApplyResult',
    'NamespaceTopologyPlan',
    'NamespaceWindowPlan',
    'ProjectNamespace',
    'ProjectNamespaceController',
    'ProjectNamespaceDestroySummary',
    'SidebarPanePlan',
    'advance_namespace_layout_signature',
    'apply_reload_patch',
    'assert_preserved_agent_panes',
    'build_namespace_topology_plan',
    'move_pane_journal',
    'restore_namespace_layout_signature',
    'snapshot_preserved_agent_panes',
]
