"""Workspace shell behavior: layout landing, the one-canvas editor, residency routing and save affordance.

The scenarios reuse the Node runner from the draft-flow suite: the inline page script runs
against a DOM stub that parses the real page markup, so workspace navigation, canvas pane
selection, the inline inspector and the draft-state affordances are exercised through the
real handlers.
"""
from __future__ import annotations

from test_config_ui_draft_flow import (
    _CONFIG_TEXT,
    _DIGEST,
    _EDIT,
    _RENDERED_TEXT,
    _config,
    _editor,
    _preview,
    _run,
    _steps,
    _validation,
)


def _layout_editor() -> dict[str, object]:
    editor = _editor()
    editor['document'] = {
        'version': 2,
        'entry_window': 'main',
        'windows': {'main': 'coder:codex', 'side': 'reviewer:claude'},
        'agents': {'coder': {'role': 'agentroles.coder'}, 'reviewer': {}},
    }
    editor['windows'] = [
        {
            'name': 'main', 'layout': 'coder:codex',
            'tree': {
                'kind': 'horizontal', 'percent': 60,
                'left': {'kind': 'leaf', 'name': 'coder', 'provider': 'codex', 'workspace_mode': 'inplace', 'percent': None},
                'right': {'kind': 'leaf', 'name': 'builder', 'provider': 'codex', 'workspace_mode': 'inplace', 'percent': None},
            },
        },
        {
            'name': 'side', 'layout': 'reviewer:claude',
            'tree': {'kind': 'leaf', 'name': 'reviewer', 'provider': 'claude', 'workspace_mode': 'worktree', 'percent': None},
        },
    ]
    return editor


def _layout_config() -> dict[str, object]:
    config = _config()
    config['editor'] = _layout_editor()
    return config


def _residency_status() -> dict[str, object]:
    return {
        'status': 'ok',
        'agents': [
            {'name': 'coder', 'provider': 'codex', 'mode': 'auto', 'state': 'hibernated'},
            {'name': 'ghost', 'provider': 'pi', 'mode': 'ondemand', 'state': 'cold'},
            {'name': 'reviewer', 'provider': 'claude', 'mode': 'auto', 'state': 'resident'},
        ],
    }


def test_panel_opens_on_the_layout_task_and_separates_the_other_workspaces() -> None:
    result = _run(
        [
            {"do": "call", "name": "menu_open", "code": 'document.getElementById("preferencesMenu").open = true'},
            {"do": "click", "id": "moreProjectBtn", "name": "options_via_menu"},
            {"do": "click", "id": "optionsBackBtn", "name": "back_from_options"},
            {"do": "call", "name": "settings", "code": 'setWorkspacePage("settings")'},
            {"do": "call", "name": "storage", "code": 'setWorkspacePage("storage")'},
            {"do": "click", "id": "moreTomlBtn", "name": "advanced_via_menu"},
            {"do": "call", "name": "unknown_page_falls_back", "code": 'setWorkspacePage("overview")'},
        ],
    )
    initial, steps = result["initial"], _steps(result)

    # The panel opens straight on the default task: Agents & layout, clean draft, no actions shown.
    assert initial["page"] == "layout"
    assert initial["pages"] == {"layout": True, "settings": False, "storage": False, "options": False, "advanced": False}
    assert initial["workspace"] == "layout"
    assert initial["state"] == "clean" and initial["reviewDisabled"] is True
    assert initial["draftActionsHidden"] is True
    assert initial["actions"] == {"retryHidden": True, "recheckHidden": True, "discardHidden": True, "reviewHidden": True}
    # A normal clean load stays silent: no success banner, no nagging.
    assert initial["notice"]["hidden"] is True and initial["notice"]["text"] == ""
    assert initial["affordance"]["badge"] == "Configuration saved"

    opened = steps["menu_open"]
    assert opened["menuOpen"] is True

    options = steps["options_via_menu"]
    assert options["page"] == "options" and options["pages"]["options"] is True
    # Navigating from the More menu closes the menu itself.
    assert options["menuOpen"] is False

    assert steps["back_from_options"]["page"] == "layout" and steps["back_from_options"]["pages"]["layout"] is True

    settings = steps["settings"]
    assert settings["page"] == "settings" and settings["pages"]["settings"] is True
    assert settings["pages"]["layout"] is False

    storage = steps["storage"]
    assert storage["page"] == "storage" and storage["pages"]["storage"] is True

    advanced = steps["advanced_via_menu"]
    assert advanced["page"] == "advanced" and advanced["pages"]["advanced"] is True
    assert advanced["menuOpen"] is False

    fallback = steps["unknown_page_falls_back"]
    # A retired or unknown workspace key lands on the layout task instead of a blank shell.
    assert fallback["page"] == "layout"
    assert sum(fallback["pages"].values()) == 1 and fallback["pages"]["layout"] is True


def test_layout_lands_on_one_canvas_and_selection_survives_navigation() -> None:
    editor = _layout_editor()
    result = _run(
        [
            {"do": "click_window", "name": "side_window", "index": 1},
            {"do": "call", "name": "storage_page", "code": 'setWorkspacePage("storage")'},
            {"do": "call", "name": "back_to_layout", "code": 'setWorkspacePage("layout")'},
        ],
        config=_layout_config(), render_editor=editor,
    )
    initial, steps = result["initial"], _steps(result)

    # One canvas at every width: the layout lands with the first Agent selected and its editor inline.
    assert initial["page"] == "layout"
    assert initial["selection"] == {"window": 0, "pane": '["left"]'}
    assert initial["editor"]["panes"] == [{"path": "left", "pressed": "true"}, {"path": "right", "pressed": "false"}]
    assert "coder" in initial["editor"]["inspector"]

    side = steps["side_window"]
    # Switching windows swaps the canvas and the inline editor together.
    assert side["selection"] == {"window": 1, "pane": "[]"}
    assert side["editor"]["panes"] == [{"path": "", "pressed": "true"}]
    assert "reviewer" in side["editor"]["inspector"]

    storage = steps["storage_page"]
    assert storage["page"] == "storage" and storage["pages"]["storage"] is True
    assert storage["selection"] == {"window": 1, "pane": "[]"}

    back = steps["back_to_layout"]
    assert back["page"] == "layout" and back["selection"] == {"window": 1, "pane": "[]"}


def test_pane_clicks_drive_the_inline_editor_and_back_restores_pane_focus() -> None:
    editor = _layout_editor()
    result = _run(
        [
            {"do": "click_pane", "name": "pick_builder", "path": "right"},
            {"do": "click_pane", "name": "pick_coder", "path": "left"},
            {"do": "click_back", "name": "back_to_layout"},
        ],
        config=_layout_config(), render_editor=editor,
    )
    initial, steps = result["initial"], _steps(result)

    assert initial["selection"] == {"window": 0, "pane": '["left"]'}
    assert "coder" in initial["editor"]["inspector"]

    builder = steps["pick_builder"]
    # A pane click selects that Agent and populates the inline editor, at every width.
    assert builder["selection"] == {"window": 0, "pane": '["right"]'}
    assert "builder" in builder["editor"]["inspector"]
    assert builder["editor"]["panes"] == [{"path": "left", "pressed": "false"}, {"path": "right", "pressed": "true"}]
    # The activated pane keeps keyboard focus across the editor re-render.
    assert builder["editor"]["focus"]["panePath"] == "right"

    coder = steps["pick_coder"]
    assert coder["selection"] == {"window": 0, "pane": '["left"]'}
    assert "coder" in coder["editor"]["inspector"]

    back = steps["back_to_layout"]
    # Dismissing the editor returns focus to the selected pane without losing the selection.
    assert back["editor"]["focus"]["panePath"] == "left"
    assert back["selection"] == {"window": 0, "pane": '["left"]'}


def test_residency_edit_routes_to_the_layout_inspector_and_reports_missing_agents() -> None:
    editor = _layout_editor()
    result = _run(
        [
            {"do": "call", "name": "leave_layout", "code": 'setWorkspacePage("storage")'},
            {"do": "call", "name": "status", "code": "refreshResidency()"},
            {"do": "click_residency_edit", "name": "edit_ghost", "agent": "ghost"},
            {"do": "click_residency_edit", "name": "edit_coder", "agent": "coder"},
            {"do": "click_residency_edit", "name": "edit_reviewer", "agent": "reviewer"},
        ],
        {"/api/residency": [{"payload": _residency_status()}]},
        config=_layout_config(), render_editor=editor,
    )
    initial, steps = result["initial"], _steps(result)

    assert initial["residency"]["tableHidden"] is True and initial["residency"]["editNoticeHidden"] is True
    assert steps["leave_layout"]["page"] == "storage"

    status = steps["status"]
    assert status["posts"]["/api/residency"] == {"action": "status"}
    assert status["residency"]["tableHidden"] is False and status["residency"]["refreshDisabled"] is False
    assert status["page"] == "storage"

    ghost = steps["edit_ghost"]
    # A runtime Agent outside the draft is reported in place: no navigation, no other selection.
    assert ghost["residency"]["editNoticeHidden"] is False
    assert "ghost" in ghost["residency"]["editNotice"] and "not in the configuration draft" in ghost["residency"]["editNotice"]
    assert ghost["page"] == "storage"
    assert ghost["selection"] == {"window": 0, "pane": '["left"]'}

    coder = steps["edit_coder"]
    # Selecting a real Agent jumps to the layout and populates the inline editor with it.
    assert coder["page"] == "layout"
    assert coder["selection"] == {"window": 0, "pane": '["left"]'}
    assert "coder" in coder["editor"]["inspector"]
    assert coder["residency"]["editNoticeHidden"] is True

    reviewer = steps["edit_reviewer"]
    assert reviewer["selection"] == {"window": 1, "pane": "[]"}
    assert "reviewer" in reviewer["editor"]["inspector"] and reviewer["page"] == "layout"


def test_residency_edit_without_a_visual_draft_never_selects_or_navigates() -> None:
    config = _config()
    config['editor'] = _editor()
    config['editor']['visual_supported'] = False
    result = _run(
        [
            {"do": "call", "name": "status", "code": "refreshResidency()"},
            {"do": "click_residency_edit", "name": "edit_coder", "agent": "coder"},
        ],
        {"/api/residency": [{"payload": _residency_status()}]},
        config=config,
    )
    steps = _steps(result)

    assert steps["edit_coder"]["residency"]["editNoticeHidden"] is True
    assert steps["edit_coder"]["residencyEditDisabled"] is True
    assert steps["edit_coder"]["page"] == "layout"
    assert steps["edit_coder"]["selection"] == {"window": 0, "pane": "[]"}
    # Without a visual draft nothing is selected and no editor markup is rendered.
    assert steps["edit_coder"]["editor"]["inspector"] == ""
    assert steps["edit_coder"]["editor"]["panes"] == []


def test_draft_and_selection_survive_a_language_switch() -> None:
    editor = _layout_editor()
    result = _run(
        [
            {"do": "edit", "name": "edit", "code": _EDIT},
            {"do": "await_render", "name": "rendered"},
            {"do": "click_window", "name": "pick_reviewer", "index": 1},
            {"do": "change", "id": "languageSelect", "value": "zh", "name": "chinese"},
            {"do": "change", "id": "languageSelect", "value": "en", "name": "english"},
        ],
        config=_layout_config(), render_editor=editor,
    )
    initial, steps = result["initial"], _steps(result)

    assert initial["state"] == "clean"

    rendered = steps["rendered"]
    assert rendered["state"] == "dirty" and rendered["draftText"] == _RENDERED_TEXT

    picked = steps["pick_reviewer"]
    assert picked["selection"] == {"window": 1, "pane": "[]"} and "reviewer" in picked["editor"]["inspector"]

    chinese = steps["chinese"]
    # Re-localization re-renders the editor but never touches the draft, its state or the selection.
    assert chinese["state"] == "dirty" and chinese["draftText"] == _RENDERED_TEXT
    assert chinese["reviewDisabled"] is False and chinese["selection"] == {"window": 1, "pane": "[]"}
    assert "reviewer" in chinese["editor"]["inspector"]

    english = steps["english"]
    assert english["state"] == "dirty" and english["draftText"] == _RENDERED_TEXT
    assert english["affordance"]["badge"] == "Unsaved changes"


def _model_residency_preview() -> dict[str, object]:
    preview = _preview()
    validation = _validation({'coder': {'role': 'agentroles.coder', 'model': 'gpt-x'}})
    editor = validation['editor']
    assert isinstance(editor, dict)
    document = editor['document']
    assert isinstance(document, dict)
    document['agents'] = {'coder': {'role': 'agentroles.coder', 'model': 'gpt-x'}}
    document['residency'] = {'default_mode': 'auto', 'idle_s': 300, 'probe_interval_s': 30}
    preview['validation'] = validation
    return preview


def test_review_summary_lists_changed_fields_and_restart_required_sleep_settings() -> None:
    editor = _layout_editor()
    config = _layout_config()
    result = _run(
        [
            {"do": "edit", "name": "edit", "code": 'mutateVisual(() => setOverlayField("coder", "model", "gpt-x"))'},
            {"do": "await_render", "name": "rendered"},
            {"do": "call", "name": "review", "code": "openReview()"},
        ],
        {"/api/preview": [{"payload": _model_residency_preview()}]},
        config=config, render_editor=editor,
    )
    steps = _steps(result)

    rendered = steps["rendered"]
    assert rendered["state"] == "dirty" and rendered["reviewDisabled"] is False

    review = steps["review"]
    # A changed Agent record must not crash the summary; it names the Agent and the field.
    assert review["reviewOpen"] is True and review["badges"]["diff"] == "ready"
    assert "coder: model changed" in review["reviewSummary"]
    # Changed sleep settings are summarized with their before/after policy and the restart note.
    assert "Sleep settings: Auto · 30 min → Auto · 5 min" in review["reviewSummary"]
    assert "the project must restart" in review["reviewSummary"]
    assert review["saveOnlyDisabled"] is False


def test_failure_and_uncertain_states_surface_their_header_actions() -> None:
    failed = _run(
        [],
        {"/api/config": [{"network": True}]},
    )
    initial = failed["initial"]
    # A failed load is a real state with a real way out: retry, no review of nothing.
    assert initial["state"] == "loadFailed"
    assert initial["draftActionsHidden"] is False
    assert initial["actions"] == {"retryHidden": False, "recheckHidden": True, "discardHidden": True, "reviewHidden": True}
    assert initial["affordance"]["badgeTone"] == "danger"

    recovered = _run(
        [{"do": "click", "id": "retryLoadBtn", "name": "retried"}],
        {"/api/config": [{"network": True}, {"payload": _config()}]},
    )
    steps = _steps(recovered)
    retried = steps["retried"]
    assert retried["state"] == "clean" and retried["draftActionsHidden"] is True
    assert retried["draftText"] == _CONFIG_TEXT and retried["reviewDisabled"] is True

    uncertain = _run(
        [
            {"do": "edit", "name": "edit", "code": _EDIT},
            {"do": "await_render", "name": "rendered"},
            {"do": "call", "name": "review", "code": "openReview()"},
            {"do": "call", "name": "applied", "code": "saveDraft()"},
        ],
        {
            "/api/preview": [{"payload": _preview()}, {"payload": _preview()}],
            "/api/apply": [{"network": True}],
        },
    )
    applied = _steps(uncertain)["applied"]
    # An unknown write outcome keeps the draft and offers re-reading the saved file, not review.
    assert applied["state"] == "uncertain"
    assert applied["draftActionsHidden"] is False
    assert applied["actions"] == {"retryHidden": True, "recheckHidden": False, "discardHidden": False, "reviewHidden": True}
    assert applied["draftText"] == _RENDERED_TEXT
    assert applied["affordance"]["badgeTone"] == "warn"


def test_draft_actions_appear_only_for_states_that_have_something_to_do() -> None:
    result = _run(
        [
            {"do": "edit", "name": "edit", "code": _EDIT},
            {"do": "await_render", "name": "rendered"},
            {"do": "click", "id": "reviewChangesBtn", "name": "open_review"},
            {"do": "click", "id": "reviewCancelBtn", "name": "close_review"},
            {"do": "call", "name": "storage_page", "code": 'setWorkspacePage("storage")'},
            {"do": "call", "name": "back_to_layout", "code": 'setWorkspacePage("layout")'},
            {"do": "click", "id": "discardDraftBtn", "name": "discard"},
        ],
        {"/api/preview": [{"payload": _preview()}]},
    )
    initial, steps = result["initial"], _steps(result)

    # Clean and saved stay silent: the header chip reports, no action buttons, no banner.
    assert initial["state"] == "clean" and initial["reviewDisabled"] is True
    assert initial["draftActionsHidden"] is True and initial["notice"]["hidden"] is True

    rendered = steps["rendered"]
    assert rendered["state"] == "dirty" and rendered["draftText"] == _RENDERED_TEXT
    assert rendered["draftActionsHidden"] is False
    assert rendered["actions"] == {"retryHidden": True, "recheckHidden": True, "discardHidden": False, "reviewHidden": False}
    assert rendered["reviewDisabled"] is False and rendered["affordance"]["discardDisabled"] is False
    assert rendered["affordance"]["badge"] == "Unsaved changes"
    assert rendered["affordance"]["badgeTone"] == "warn"
    assert rendered["notice"]["hidden"] is True and not rendered["notice"]["text"]
    assert rendered["affordance"]["badgeTitle"] == "Review the changes before writing the project configuration."

    opened = steps["open_review"]
    assert opened["reviewOpen"] is True
    assert opened["posts"]["/api/preview"] == {"text": _RENDERED_TEXT, "expected_digest": _DIGEST}

    closed = steps["close_review"]
    assert closed["reviewOpen"] is False and closed["state"] == "dirty"
    assert closed["draftActionsHidden"] is False

    storage = steps["storage_page"]
    assert storage["page"] == "storage" and storage["pages"]["storage"] is True
    # The draft actions live in the header: they travel with the dirty draft to every task.
    assert storage["draftActionsHidden"] is False
    assert storage["draftText"] == _RENDERED_TEXT and storage["state"] == "dirty"
    assert storage["reviewDisabled"] is False

    back = steps["back_to_layout"]
    assert back["page"] == "layout" and back["draftText"] == _RENDERED_TEXT and back["state"] == "dirty"

    discarded = steps["discard"]
    assert discarded["state"] == "clean" and discarded["draftText"] == _CONFIG_TEXT
    assert discarded["editorValue"] == _CONFIG_TEXT
    assert discarded["reviewDisabled"] is True and discarded["affordance"]["discardDisabled"] is True
    assert discarded["affordance"]["badge"] == "Configuration saved"
    assert discarded["draftActionsHidden"] is True
    # The one-shot confirmation is truthful about what happened, then nothing stays pending.
    assert discarded["notice"]["hidden"] is False
    assert discarded["notice"]["text"] == "Draft restored from the saved configuration."
    assert discarded["notice"]["warn"] is False
    assert discarded["reviewOpen"] is False
    # Discard restores the baseline locally: no second preview was ever posted.
    assert discarded["requests"].count("/api/preview") == 1
