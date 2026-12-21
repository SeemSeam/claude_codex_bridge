from __future__ import annotations

import io
import sys

import pytest

from cli.models import (
    ParsedAckCommand,
    ParsedAskCommand,
    ParsedCancelCommand,
    ParsedClearCommand,
    ParsedCompactCommand,
    ParsedCleanupCommand,
    ParsedConfigUiCommand,
    ParsedConfigValidateCommand,
    ParsedDoctorCommand,
    ParsedFaultArmCommand,
    ParsedFaultClearCommand,
    ParsedFaultListCommand,
    ParsedInboxCommand,
    ParsedKillCommand,
    ParsedLogsCommand,
    ParsedMobileCommand,
    ParsedPendCommand,
    ParsedPsCommand,
    ParsedQueueCommand,
    ParsedResubmitCommand,
    ParsedRetryCommand,
    ParsedStartCommand,
    ParsedTraceCommand,
    ParsedWaitCommand,
)
from cli.parser import CliParser, CliUsageError


@pytest.fixture()
def parser() -> CliParser:
    return CliParser()


def test_parse_start_defaults(parser: CliParser) -> None:
    parsed = parser.parse([])
    assert parsed == ParsedStartCommand(project=None, agent_names=(), restore=True, auto_permission=True)


def test_parse_start_with_project_and_flags(parser: CliParser) -> None:
    parsed = parser.parse(['--project', '/tmp/demo', '-s'])
    assert parsed == ParsedStartCommand(
        project='/tmp/demo',
        agent_names=(),
        restore=True,
        auto_permission=False,
    )


def test_parse_start_rejects_removed_restore_flag(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='no longer supported'):
        parser.parse(['-r'])


def test_parse_start_rejects_removed_auto_flag(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='no longer supported'):
        parser.parse(['-a'])


def test_parse_start_with_safe_flag(parser: CliParser) -> None:
    parsed = parser.parse(['-s'])
    assert parsed == ParsedStartCommand(
        project=None,
        agent_names=(),
        restore=True,
        auto_permission=False,
    )


def test_parse_start_with_new_context_flag(parser: CliParser) -> None:
    parsed = parser.parse(['-n'])
    assert parsed == ParsedStartCommand(
        project=None,
        agent_names=(),
        restore=False,
        auto_permission=True,
        reset_context=True,
    )


def test_parse_start_with_new_context_and_safe_flag(parser: CliParser) -> None:
    parsed = parser.parse(['-n', '-s'])
    assert parsed == ParsedStartCommand(
        project=None,
        agent_names=(),
        restore=False,
        auto_permission=False,
        reset_context=True,
    )


def test_parse_start_rejects_unknown_start_flag(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='invalid start command'):
        parser.parse(['--bogus'])


def test_parse_start_rejects_manual_agent_selection(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='configure startup agents in `.ccb/ccb.config`'):
        parser.parse(['agent1'])


def test_parse_ask_simple(parser: CliParser) -> None:
    parsed = parser.parse(['ask', 'agent1', 'continue', 'schema'])
    assert parsed == ParsedAskCommand(
        project=None,
        target='agent1',
        sender=None,
        message='continue schema',
    )


def test_parse_ask_explicit_sender(parser: CliParser) -> None:
    parsed = parser.parse(['ask', 'agent1', 'from', 'agent2', 'continue', 'schema'])
    assert parsed == ParsedAskCommand(
        project=None,
        target='agent1',
        sender='agent2',
        message='continue schema',
    )


def test_parse_ask_reads_message_from_stdin(parser: CliParser, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, 'stdin', io.StringIO('continue schema\n'))
    parsed = parser.parse(['ask', 'agent1'])
    assert parsed == ParsedAskCommand(
        project=None,
        target='agent1',
        sender=None,
        message='continue schema',
    )


def test_parse_ask_extended_form(parser: CliParser) -> None:
    parsed = parser.parse(
        [
            '--project',
            '/tmp/demo',
            'ask',
            '--task-id',
            'task-1',
            '--reply-to',
            'job-9',
            '--mode',
            'notify',
            'all',
            'from',
            'system',
            '--',
            'prepare',
            'regression',
        ]
    )
    assert parsed == ParsedAskCommand(
        project='/tmp/demo',
        target='all',
        sender='system',
        message='prepare regression',
        task_id='task-1',
        reply_to='job-9',
        mode='notify',
    )


def test_parse_ask_with_silence_flag(parser: CliParser) -> None:
    parsed = parser.parse(['ask', '--silence', 'agent1', 'from', 'agent2', 'ship', 'it'])
    assert parsed == ParsedAskCommand(
        project=None,
        target='agent1',
        sender='agent2',
        message='ship it',
        silence=True,
    )


def test_parse_ask_with_compact_flag(parser: CliParser) -> None:
    parsed = parser.parse(['ask', '--compact', 'agent1', 'from', 'agent2', 'review', 'it'])
    assert parsed == ParsedAskCommand(
        project=None,
        target='agent1',
        sender='agent2',
        message='review it',
        compact=True,
    )


def test_parse_ask_with_chain_flag(parser: CliParser) -> None:
    parsed = parser.parse(['ask', '--chain', 'agent1', 'from', 'agent2', 'collect', 'evidence'])
    assert parsed == ParsedAskCommand(
        project=None,
        target='agent1',
        sender='agent2',
        message='collect evidence',
        callback=True,
    )


def test_parse_ask_rejects_legacy_chain_flag(parser: CliParser) -> None:
    legacy_chain_flag = '--' + 'call' + 'back'
    with pytest.raises(CliUsageError) as excinfo:
        parser.parse(['ask', legacy_chain_flag, 'agent1', 'from', 'agent2', 'collect', 'evidence'])
    assert f'unknown ask option: {legacy_chain_flag}' in str(excinfo.value)


def test_parse_ask_with_artifact_flags(parser: CliParser) -> None:
    parsed = parser.parse(
        [
            'ask',
            '--chain',
            '--artifact-request',
            '--artifact-reply',
            'agent1',
            'from',
            'agent2',
            'collect',
            'evidence',
        ]
    )
    assert parsed == ParsedAskCommand(
        project=None,
        target='agent1',
        sender='agent2',
        message='collect evidence',
        callback=True,
        artifact_request=True,
        artifact_reply=True,
    )


def test_parse_ask_artifact_io_enables_request_and_reply(parser: CliParser) -> None:
    parsed = parser.parse(['ask', '--artifact-io', 'agent1', 'from', 'agent2', 'collect', 'evidence'])
    assert parsed == ParsedAskCommand(
        project=None,
        target='agent1',
        sender='agent2',
        message='collect evidence',
        artifact_request=True,
        artifact_reply=True,
    )


def test_parse_ask_inline_request_disables_automatic_spill(parser: CliParser) -> None:
    parsed = parser.parse(['ask', '--inline-request', 'agent1', 'frontdesk intake'])

    assert parsed == ParsedAskCommand(
        project=None,
        target='agent1',
        sender=None,
        message='frontdesk intake',
        inline_request=True,
    )


@pytest.mark.parametrize(
    ('argv', 'message'),
    [
        (['ask', '--sync', 'agent1', 'ship', 'it'], '--sync is no longer supported'),
        (['ask', '--async', 'agent1', 'ship', 'it'], '--async is no longer supported'),
    ],
)
def test_parse_ask_rejects_removed_alias_flags(parser: CliParser, argv: list[str], message: str) -> None:
    with pytest.raises(CliUsageError, match=message):
        parser.parse(argv)


def test_parse_ask_get_and_cancel_subcommands(parser: CliParser) -> None:
    assert parser.parse(['ask', 'get', 'job_123']) == ParsedPendCommand(project=None, target='job_123', count=None)
    assert parser.parse(['ask', 'cancel', 'job_123']) == ParsedCancelCommand(project=None, job_id='job_123')


@pytest.mark.parametrize(
    'argv',
    [
        ['ask', 'agent1', 'from'],
        ['ask', 'agent1', 'from', 'agent2'],
        ['ask', '--unknown', 'agent1', 'from', 'user', 'x'],
    ],
)
def test_parse_ask_invalid(parser: CliParser, argv: list[str]) -> None:
    with pytest.raises(CliUsageError):
        parser.parse(argv)


def test_parse_kill(parser: CliParser) -> None:
    assert parser.parse(['kill']) == ParsedKillCommand(project=None, force=False)
    assert parser.parse(['kill', '-f']) == ParsedKillCommand(project=None, force=True)


def test_parse_clear_command(parser: CliParser) -> None:
    assert parser.parse(['clear']) == ParsedClearCommand(project=None, agent_names=())
    assert parser.parse(['clear', 'all']) == ParsedClearCommand(project=None, agent_names=())
    assert parser.parse(['clear', 'agent1', 'agent2']) == ParsedClearCommand(
        project=None,
        agent_names=('agent1', 'agent2'),
    )


def test_parse_clear_rejects_all_with_agent_names(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='cannot be combined'):
        parser.parse(['clear', 'all', 'agent1'])


def test_parse_compact_command(parser: CliParser) -> None:
    assert parser.parse(['compact']) == ParsedCompactCommand(project=None, agent_names=())
    assert parser.parse(['compact', 'all']) == ParsedCompactCommand(project=None, agent_names=())
    assert parser.parse(['compact', 'agent1', 'agent2']) == ParsedCompactCommand(
        project=None,
        agent_names=('agent1', 'agent2'),
    )


def test_parse_compact_rejects_all_with_agent_names(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='cannot be combined'):
        parser.parse(['compact', 'all', 'agent1'])


def test_parse_cleanup(parser: CliParser) -> None:
    assert parser.parse(['cleanup']) == ParsedCleanupCommand(project=None)
    assert parser.parse(['cleanup', '--legacy-provider-caches']) == ParsedCleanupCommand(
        project=None,
        legacy_provider_caches=True,
    )
    for flags in (['--dry-run', '--json'], ['--json', '--dry-run']):
        assert parser.parse(['cleanup', *flags]) == ParsedCleanupCommand(project=None, dry_run=True, json_output=True)
    for flags in (['--json'], ['--dry'], ['--dry-run', '--legacy-provider-caches'],
                  ['--dry-run', '--dry-run'], ['--global'], ['--dry-run', '--project', 'other']):
        with pytest.raises(CliUsageError):
            parser.parse(['cleanup', *flags])


def test_parse_cleanup_selection(parser: CliParser) -> None:
    digest = 'a' * 64
    assert parser.parse(['cleanup', '--select', 'pane_crash_log', '--dry-run']) == ParsedCleanupCommand(
        project=None,
        dry_run=True,
        selected_categories=('pane_crash_log',),
    )
    assert parser.parse([
        'cleanup', '--json', '--select', 'pane_crash_log', '--select', 'claude_tool_cache', '--dry-run',
    ]) == ParsedCleanupCommand(
        project=None,
        dry_run=True,
        json_output=True,
        selected_categories=('pane_crash_log', 'claude_tool_cache'),
    )
    assert parser.parse([
        'cleanup', '--select', 'pane_crash_log', '--confirm', digest,
    ]) == ParsedCleanupCommand(
        project=None,
        selected_categories=('pane_crash_log',),
        confirm_digest=digest,
    )
    assert parser.parse([
        'cleanup', '--confirm', digest, '--select', 'pane_crash_log', '--select', 'gemini_tool_cache', '--json',
    ]) == ParsedCleanupCommand(
        project=None,
        json_output=True,
        selected_categories=('pane_crash_log', 'gemini_tool_cache'),
        confirm_digest=digest,
    )

    invalid_cases = (
        ['--select', 'pane_crash_log'],
        ['--select'],
        ['--select', ''],
        ['--select', '   '],
        ['--select', '--dry-run'],
        ['--select', 'pane_crash_log', '--select', 'pane_crash_log', '--dry-run'],
        ['--select', 'omp_tool_cache', '--dry-run'],
        ['--select', '../agents', '--confirm', digest],
        ['--select', '*', '--dry-run'],
        ['--select', 'pane_crash_log', '--confirm', digest + '\n'],
        ['--select', 'pane_crash_log', '--confirm', 'a' * 63],
        ['--confirm', digest],
        ['--select', 'pane_crash_log', '--confirm'],
        ['--select', 'pane_crash_log', '--confirm', ''],
        ['--select', 'pane_crash_log', '--confirm', '--json'],
        ['--select', 'pane_crash_log', '--dry-run', '--confirm', digest],
        ['--select', 'pane_crash_log', '--legacy-provider-caches', '--dry-run'],
        ['--select', 'pane_crash_log', '--legacy-provider-caches', '--confirm', digest],
        ['--select', 'pane_crash_log', '--dry-run', '--dry-run'],
        ['--select', 'pane_crash_log', '--confirm', digest, '--confirm', 'b' * 64],
        ['--select', 'pane_crash_log', '--dry-run', '--json', '--json'],
        ['--sel', 'pane_crash_log', '--dry-run'],
        ['--select', 'pane_crash_log', '--conf', digest],
        ['--select=pane_crash_log', '--dry-run'],
    )
    for flags in invalid_cases:
        with pytest.raises(CliUsageError):
            parser.parse(['cleanup', *flags])
    with pytest.raises(CliUsageError):
        parser.parse(['--project', 'A', '--project', 'B', 'cleanup', '--select', 'pane_crash_log', '--dry-run'])


def test_multiple_projects_only_for_read_only_reports(parser: CliParser) -> None:
    prefix = ['--project', 'A', '--project', 'B']
    for suffix in ([], ['cleanup'], ['cleanup', '--dry-run'], ['kill'], ['doctor', 'storage'], ['doctor']):
        with pytest.raises(CliUsageError):
            parser.parse(prefix + suffix)
    with pytest.raises(CliUsageError):
        parser.parse(['--project', '--project', 'B', 'cleanup'])
    with pytest.raises(CliUsageError):
        parser.parse(['--project', 'A'] * 65 + ['doctor', 'resources'])


def test_parse_removed_attach_command_is_not_active(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='start does not accept'):
        parser.parse(['open'])


def test_parse_ps_and_pend(parser: CliParser) -> None:
    assert parser.parse(['ps']) == ParsedPsCommand(project=None)
    assert parser.parse(['doctor', 'ps']) == ParsedPsCommand(project=None)
    assert parser.parse(['doctor', '--runtime']) == ParsedPsCommand(project=None)
    assert parser.parse(['pend', 'job_123', '5']) == ParsedPendCommand(project=None, target='job_123', count=5)
    assert parser.parse(['queue', 'all']) == ParsedQueueCommand(project=None, target='all', detail=False)


def test_parse_pend_observer_modes(parser: CliParser) -> None:
    assert parser.parse(['pend', '--watch', 'job_123']) == ParsedPendCommand(
        project=None,
        target='job_123',
        count=None,
        observer_mode='watch',
        detail=False,
    )
    assert parser.parse(['pend', '--inbox', '--detail', 'agent1']) == ParsedPendCommand(
        project=None,
        target='agent1',
        count=None,
        observer_mode='inbox',
        detail=True,
    )
    assert parser.parse(['pend', '--queue', '--detail', 'all']) == ParsedPendCommand(
        project=None,
        target='all',
        count=None,
        observer_mode='queue',
        detail=True,
    )


def test_parse_trace(parser: CliParser) -> None:
    assert parser.parse(['trace', 'job_123']) == ParsedTraceCommand(project=None, target='job_123')
    assert parser.parse(['resubmit', 'msg_123']) == ParsedResubmitCommand(project=None, message_id='msg_123')
    assert parser.parse(['repair', 'resubmit', 'msg_123']) == ParsedResubmitCommand(project=None, message_id='msg_123')
    assert parser.parse(['retry', 'att_123']) == ParsedRetryCommand(project=None, target='att_123')
    assert parser.parse(['repair', 'retry', 'att_123']) == ParsedRetryCommand(project=None, target='att_123')
    assert parser.parse(['wait-any', 'msg_123']) == ParsedWaitCommand(
        project=None,
        mode='any',
        target='msg_123',
        quorum=None,
        timeout_s=None,
    )
    assert parser.parse(['wait-all', '--timeout', '5', 'sub_123']) == ParsedWaitCommand(
        project=None,
        mode='all',
        target='sub_123',
        quorum=None,
        timeout_s=5.0,
    )
    assert parser.parse(['wait-quorum', '2', 'sub_123']) == ParsedWaitCommand(
        project=None,
        mode='quorum',
        target='sub_123',
        quorum=2,
        timeout_s=None,
    )
    assert parser.parse(['inbox', 'agent1']) == ParsedInboxCommand(project=None, agent_name='agent1', detail=False)
    assert parser.parse(['ack', 'agent1']) == ParsedAckCommand(project=None, agent_name='agent1')
    assert parser.parse(['repair', 'ack', 'agent1']) == ParsedAckCommand(project=None, agent_name='agent1')
    assert parser.parse(['ack', 'agent1', 'iev_123']) == ParsedAckCommand(
        project=None,
        agent_name='agent1',
        inbound_event_id='iev_123',
    )
    assert parser.parse(['repair', 'ack', 'agent1', 'iev_123']) == ParsedAckCommand(
        project=None,
        agent_name='agent1',
        inbound_event_id='iev_123',
    )


def test_parse_queue_and_inbox_detail_flags(parser: CliParser) -> None:
    assert parser.parse(['queue', '--detail', 'claude']) == ParsedQueueCommand(
        project=None,
        target='claude',
        detail=True,
    )
    assert parser.parse(['inbox', '--detail', 'agent1']) == ParsedInboxCommand(
        project=None,
        agent_name='agent1',
        detail=True,
    )


def test_parse_logs(parser: CliParser) -> None:
    assert parser.parse(['logs', 'agent1']) == ParsedLogsCommand(project=None, agent_name='agent1')
    assert parser.parse(['doctor', 'logs', 'agent1']) == ParsedLogsCommand(project=None, agent_name='agent1')
    assert parser.parse(['doctor', '--logs', 'agent1']) == ParsedLogsCommand(project=None, agent_name='agent1')


def test_parse_mobile_serve(parser: CliParser) -> None:
    assert parser.parse(['mobile', 'serve']) == ParsedMobileCommand(
        project=None,
        action='serve',
        listen='127.0.0.1:8787',
    )
    assert parser.parse(['mobile', 'devices']) == ParsedMobileCommand(
        project=None,
        action='devices',
    )
    assert parser.parse(['mobile', 'revoke', 'dev_1234']) == ParsedMobileCommand(
        project=None,
        action='revoke',
        device_id='dev_1234',
    )
    assert parser.parse(
        [
            '--project',
            '/tmp/demo',
            'mobile',
            'serve',
            '--listen',
            '127.0.0.1:0',
            '--public-url',
            'https://mobile.example.com',
            '--route-provider',
            'cloudflare_tunnel',
        ]
    ) == (
        ParsedMobileCommand(
            project='/tmp/demo',
            action='serve',
            listen='127.0.0.1:0',
            public_url='https://mobile.example.com',
            route_provider='cloudflare_tunnel',
        )
    )
    assert parser.parse(['mobile', 'serve', '--route-provider', 'tailnet']) == ParsedMobileCommand(
        project=None,
        action='serve',
        listen='127.0.0.1:8787',
        route_provider='tailnet',
    )


def test_parse_mobile_rejects_invalid_forms(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='mobile requires one of'):
        parser.parse(['mobile'])
    with pytest.raises(CliUsageError, match='mobile only supports'):
        parser.parse(['mobile', 'pair'])
    with pytest.raises(CliUsageError, match='invalid mobile revoke command'):
        parser.parse(['mobile', 'revoke'])
    with pytest.raises(CliUsageError, match='mobile devices does not accept extra arguments'):
        parser.parse(['mobile', 'devices', '--extra'])
    with pytest.raises(CliUsageError, match='invalid mobile serve command'):
        parser.parse(['mobile', 'serve', '--extra'])
    with pytest.raises(CliUsageError, match='invalid mobile serve command'):
        parser.parse(['mobile', 'serve', '--route-provider', 'unknown'])


def test_parse_doctor_bundle(parser: CliParser) -> None:
    assert parser.parse(['doctor']) == ParsedDoctorCommand(project=None, bundle=False, output_path=None)
    assert parser.parse(['doctor', 'storage']) == ParsedDoctorCommand(
        project=None,
        storage=True,
        json_output=False,
    )
    assert parser.parse(['doctor', 'storage', '--json']) == ParsedDoctorCommand(
        project=None,
        storage=True,
        json_output=True,
    )
    assert parser.parse(['doctor', '--output']) == ParsedDoctorCommand(project=None, bundle=True, output_path=None)
    assert parser.parse(['doctor', '--output', '/tmp/support.tar.gz']) == ParsedDoctorCommand(
        project=None,
        bundle=True,
        output_path='/tmp/support.tar.gz',
    )
    with pytest.raises(CliUsageError, match='doctor --bundle'):
        parser.parse(['doctor', '--bundle'])


def test_parse_doctor_storage_allocated_and_boundaries(parser: CliParser) -> None:
    assert parser.parse(['doctor', 'storage', '--allocated']) == ParsedDoctorCommand(
        project=None,
        storage=True,
        json_output=False,
        allocated=True,
    )
    assert parser.parse(['doctor', 'storage', '--allocated', '--json']) == ParsedDoctorCommand(
        project=None,
        storage=True,
        json_output=True,
        allocated=True,
    )
    assert parser.parse(['doctor', 'storage', '--json', '--allocated']) == ParsedDoctorCommand(
        project=None,
        storage=True,
        json_output=True,
        allocated=True,
    )
    assert parser.parse(['--project', '/tmp/demo', 'doctor', 'storage', '--allocated', '--json']) == ParsedDoctorCommand(
        project='/tmp/demo',
        storage=True,
        json_output=True,
        allocated=True,
    )
    with pytest.raises(CliUsageError) as exc_post_project:
        parser.parse(['doctor', 'storage', '--allocated', '--project', '/tmp/secret-proj'])
    assert '/tmp/secret-proj' not in str(exc_post_project.value)
    with pytest.raises(CliUsageError):
        parser.parse(['doctor', 'storage', '--project', '/tmp/secret-proj'])
    assert parser.parse(['doctor', 'storage', '--allocated', '--global']).include_global
    with pytest.raises(CliUsageError):
        parser.parse(['doctor', 'storage', '--global'])
    with pytest.raises(CliUsageError):
        parser.parse(['doctor', 'storage', '--global', '--global', '--allocated'])
    with pytest.raises(CliUsageError):
        parser.parse(['doctor', '--allocated'])
    with pytest.raises(CliUsageError):
        parser.parse(['doctor', 'storage', '--alloc'])
    with pytest.raises(CliUsageError):
        parser.parse(['doctor', 'storage', '--allocated', 'extra'])


def test_parse_repair_rejects_invalid_forms(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='repair requires one of'):
        parser.parse(['repair'])
    with pytest.raises(CliUsageError, match='repair only supports'):
        parser.parse(['repair', 'unknown'])


def test_parse_config_validate(parser: CliParser) -> None:
    assert parser.parse(['config', 'validate']) == ParsedConfigValidateCommand(project=None)
    assert parser.parse(['config', 'approve-commands']) == ParsedConfigValidateCommand(
        project=None,
        action='approve-commands',
    )


def test_parse_config_ui(parser: CliParser) -> None:
    assert parser.parse(['config', 'ui']) == ParsedConfigUiCommand(project=None)
    assert parser.parse(
        ['--project', '/tmp/demo', 'config', 'ui', '--no-open', '--port', '43123']
    ) == ParsedConfigUiCommand(project='/tmp/demo', no_open=True, port=43123)


def test_parse_config_ui_rejects_invalid_port(parser: CliParser) -> None:
    with pytest.raises(CliUsageError, match='between 0 and 65535'):
        parser.parse(['config', 'ui', '--port', '70000'])


def test_parse_config_validate_rejects_extra_args(parser: CliParser) -> None:
    with pytest.raises(CliUsageError):
        parser.parse(['config', 'validate', 'extra'])


def test_parse_fault_commands(parser: CliParser) -> None:
    assert parser.parse(['fault', 'list']) == ParsedFaultListCommand(project=None)
    assert parser.parse(
        ['fault', 'arm', 'agent2', '--task-id', 'drill-1', '--reason', 'transport_error', '--count', '3', '--error', 'drill']
    ) == ParsedFaultArmCommand(
        project=None,
        agent_name='agent2',
        task_id='drill-1',
        reason='transport_error',
        count=3,
        error_message='drill',
    )
    assert parser.parse(['fault', 'clear', 'all']) == ParsedFaultClearCommand(project=None, target='all')


def test_parse_fault_rejects_invalid_forms(parser: CliParser) -> None:
    with pytest.raises(CliUsageError):
        parser.parse(['fault'])
    with pytest.raises(CliUsageError):
        parser.parse(['fault', 'arm', 'agent2'])
    with pytest.raises(CliUsageError):
        parser.parse(['fault', 'clear'])
