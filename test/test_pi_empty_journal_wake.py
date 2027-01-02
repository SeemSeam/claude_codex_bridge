"""A resumed Pi journal without messages grows only by its repeated startup metadata; the shared wake accepts exactly that."""
import json
from threading import RLock
from time import monotonic
from types import SimpleNamespace as NS

import pytest

from ccbd.services.dispatcher_runtime.residency_runtime.interactive import Blocked, InteractiveSlot, WakeOpening
from provider_backends.pi.interactive_residency import InteractivePi
from provider_backends.residency.native_pane import NativePane
from storage.atomic import atomic_write_json
from terminal_runtime.retained_frame import read_record

SID = '0195acde-0000-7000-8000-000000000001'
HEADER = dict(type='session', version=3, id=SID, timestamp='2026-01-01T00:00:00.000Z')
STARTUP = [dict(type='model_change', id='e1', parentId=None, timestamp='t', provider='p', modelId='m'),
           dict(type='thinking_level_change', id='e2', parentId='e1', timestamp='t', thinkingLevel='off')]
# What Pi appends when it resumes a journal that has no message.
REPEATED = [dict(type='model_change', id='e3', parentId='e2', timestamp='t', provider='p', modelId='m'),
            dict(type='thinking_level_change', id='e4', parentId='e3', timestamp='t', thinkingLevel='off')]
QUESTION = dict(type='message', id='e5', parentId='e4', timestamp='t', message=dict(role='user', content='hi'))
INFO = dict(type='session_info', id='e5', parentId='e4', timestamp='t')
# Growth the proof refuses: a message, any other metadata, a journal shorter than the saved prefix.
REFUSED = [(*STARTUP, *REPEATED, QUESTION), (*STARTUP, *REPEATED, INFO), STARTUP[:1]]
REFUSED_IDS = ['message', 'other-metadata', 'shorter-than-prefix']
REFUSED_LEAVES = ['e5', 'e5', 'e1']


@pytest.fixture
def journal(tmp_path):
    """A materialized Pi journal without messages, and the real adapter over it."""
    work, sessions = tmp_path / 'work', tmp_path / 'sessions'
    work.mkdir()
    sessions.mkdir()
    path = sessions / f'{SID}.jsonl'
    adapter = InteractivePi.__new__(InteractivePi)
    adapter.cwd, adapter.sessions = work, sessions

    def write(*rows):
        path.write_text(''.join(json.dumps(row) + '\n' for row in (dict(HEADER, cwd=str(work)), *rows)))

    def probe(leaf):
        return dict(session_id=SID, session_path=str(path), leaf_id=leaf)

    write(*STARTUP)
    return NS(adapter=adapter, path=path, write=write, probe=probe, before=adapter.checkpoint(probe('e2')))


def test_an_empty_journal_is_checkpointed_with_its_byte_size(journal):
    assert journal.before == dict(session_id=SID, session_path=str(journal.path), leaf_id='e2',
                                  revision=journal.before['revision'],
                                  empty_journal_bytes=journal.path.stat().st_size)


def test_only_the_repeated_startup_metadata_after_the_exact_prefix_matches(journal):
    before, adapter = journal.before, journal.adapter
    journal.write(*STARTUP, *REPEATED)
    after = adapter.checkpoint(journal.probe('e4'))
    assert after['revision'] != before['revision']  # the exact match the shared wake demands of others fails here
    assert after['empty_journal_bytes'] == journal.path.stat().st_size
    assert adapter.matches_wake_checkpoint(before, journal.probe('e4'))
    journal.write(*STARTUP)  # a resume that repeated nothing
    assert adapter.matches_wake_checkpoint(before, journal.probe('e2'))


@pytest.mark.parametrize('rows,leaf', list(zip(REFUSED, REFUSED_LEAVES)), ids=REFUSED_IDS)
def test_anything_but_the_repeated_metadata_is_refused(journal, rows, leaf):
    journal.write(*rows)
    assert not journal.adapter.matches_wake_checkpoint(journal.before, journal.probe(leaf))


def test_an_altered_prefix_is_refused(journal):
    journal.write(dict(STARTUP[0], modelId='q'), STARTUP[1], *REPEATED)  # another model, the same byte length
    assert not journal.adapter.matches_wake_checkpoint(journal.before, journal.probe('e4'))


def test_a_journal_with_messages_keeps_the_exact_match(journal):
    journal.write(*STARTUP, *REPEATED, QUESTION)
    before = journal.adapter.checkpoint(journal.probe('e5'))
    assert 'empty_journal_bytes' not in before
    assert journal.adapter.matches_wake_checkpoint(before, journal.probe('e5'))
    journal.write(*STARTUP, *REPEATED, QUESTION,
                  dict(type='model_change', id='e6', parentId='e5', timestamp='t', provider='p', modelId='m'))
    assert not journal.adapter.matches_wake_checkpoint(before, journal.probe('e6'))


def test_every_other_pane_keeps_the_leaf_tolerant_exact_match():
    before = dict(session_id='s', revision='r', leaf_id='old')
    same = dict(session_id='s', revision='r', leaf_id='new')
    drifted = dict(session_id='s', revision='changed', leaf_id='new')
    assert NativePane.matches_wake_checkpoint(NS(checkpoint=lambda probe: same), before, None)
    assert not NativePane.matches_wake_checkpoint(NS(checkpoint=lambda probe: drifted), before, None)


class PiPane:
    """An ordinary Pi terminal waking from sleep: the real adapter reads the journal, the probe echoes its leaf."""

    runtime = NS(provider='pi', pane_id='%3')
    uses_pane_terminal = False

    def __init__(self, journal):
        self.adapter, self.path = journal.adapter, journal.path

    def native(self, _):
        leaf = json.loads(self.path.read_text().splitlines()[-1])['id']
        return dict(state='idle', reason='', pid=4242, runtime_instance_id='new', session_id=SID,
                    session_path=str(self.path), leaf_id=leaf, branch_generation=leaf, activity_epoch=1,
                    ingress_ready=True), []

    def checkpoint(self, probe):
        return self.adapter.checkpoint(probe)

    def matches_wake_checkpoint(self, before, probe):
        return self.adapter.matches_wake_checkpoint(before, probe)

    def pane(self):
        return 4242, False, None, None


class ExactPane:
    """Another provider's waking pane: whatever its adapter claims, the shared exact match alone decides."""

    runtime = NS(provider='codex', pane_id='%3')
    uses_pane_terminal = False

    def __init__(self, after):
        self.after = after

    def native(self, _):
        return dict(self.after, pid=4242, runtime_instance_id='new', reason='', ingress_ready=True), []

    def checkpoint(self, _):
        return dict(self.after)

    def matches_wake_checkpoint(self, before, probe):
        return True

    def pane(self):
        return 4242, False, None, None


@pytest.fixture
def waking(tmp_path, journal):
    """An unrecorded Pi wake: the record is ``waking`` with the sleep-time checkpoint of the empty journal."""
    saved = dict(phase='waking', runtime_instance_id='old', checkpoint=journal.before, binding={'agent': 'one'})
    slot = InteractiveSlot.__new__(InteractiveSlot)
    slot.path = tmp_path / 'record.json'
    atomic_write_json(slot.path, saved)
    slot.name, slot.sample, slot.summary = 'one', None, {}
    slot.now, slot.next_probe, slot._fast_probe_until = monotonic, 0.0, 0.0
    slot.wake, over = WakeOpening(), []
    slot.owner = NS(_opening_over=lambda name, generation: over.append(generation))
    slot._identity, slot._guard = lambda _: saved['binding'], lambda: None
    slot.d = NS(_layout=NS(agent_dir=lambda name: slot.path.parent), _runtime_transition_lock=None,
                _chain_transition_lock=RLock(),
                _runtime_service=NS(refresh_provider_binding=lambda *a, **kw: NS(pane_state='alive', pane_id='%3')))
    return NS(slot=slot, saved=saved, journal=journal, pane=PiPane(journal), over=over)


def test_the_exact_match_alone_refuses_the_repeated_metadata(waking):
    slot, saved, journal, pane = waking.slot, waking.saved, waking.journal, waking.pane
    journal.write(*STARTUP, *REPEATED)
    pane.matches_wake_checkpoint = lambda before, probe: False  # the shared wake without the adapter's proof
    with pytest.raises(Blocked, match='resume_mismatch'):
        slot._confirm_wake(pane, saved)
    assert read_record(slot.path) == saved


def test_the_shared_wake_publishes_a_resumed_empty_journal_through_the_adapter(waking):
    slot, saved, journal, pane = waking.slot, waking.saved, waking.journal, waking.pane
    journal.write(*STARTUP, *REPEATED)  # the resumed Pi repeated its startup entries
    slot._observe_saved(pane, saved)  # the periodic probe of a waking record
    assert not slot.path.exists()
    assert slot.summary == {'residency_state': 'resident', 'residency_reason': None}
    assert waking.over == [0, 1]  # the adopted opening published under its own generation


@pytest.mark.parametrize('rows,leaf', list(zip(REFUSED, REFUSED_LEAVES)), ids=REFUSED_IDS)
def test_the_shared_wake_refuses_any_growth_but_the_repeated_metadata(waking, rows, leaf):
    slot, saved, journal, pane = waking.slot, waking.saved, waking.journal, waking.pane
    journal.write(*rows)
    with pytest.raises(Blocked, match='resume_mismatch'):
        slot._confirm_wake(pane, saved)
    assert read_record(slot.path) == saved  # the claim fence stays; nothing is published


def test_an_altered_prefix_keeps_the_shared_wake_fenced(waking):
    slot, saved, journal, pane = waking.slot, waking.saved, waking.journal, waking.pane
    journal.write(dict(STARTUP[0], modelId='q'), STARTUP[1], *REPEATED)
    with pytest.raises(Blocked, match='resume_mismatch'):
        slot._confirm_wake(pane, saved)
    assert read_record(slot.path) == saved


def test_another_provider_is_published_only_on_the_exact_checkpoint(waking):
    slot, saved, before = waking.slot, waking.saved, waking.saved['checkpoint']
    for after in (dict(before, revision='changed'), dict(before, empty_journal_bytes=0)):
        with pytest.raises(Blocked, match='resume_mismatch'):
            slot._confirm_wake(ExactPane(after), saved)
        assert read_record(slot.path) == saved
    slot._confirm_wake(ExactPane(dict(before, leaf_id='new')), saved)  # the leaf tolerance every provider keeps
    assert not slot.path.exists() and slot.summary == {'residency_state': 'resident', 'residency_reason': None}
