"""A waking Codex shows a question in place of its composer: the keyboard opens before the screen is understood."""
from types import SimpleNamespace as NS
from threading import RLock
from time import monotonic
import os
import subprocess
import sys

import pytest

from ccbd.services.dispatcher_runtime.residency_runtime.coordinator import ResidencyCoordinator
from ccbd.services.dispatcher_runtime.residency_runtime.interactive import InteractiveSlot, NativeBusy, Blocked, WakeOpening
from ccbd.services.dispatcher_runtime.residency_runtime.managed import OPEN_LIMIT_S
from provider_backends.residency import wake_receipt as receipt
from provider_backends.residency.native_pane import NativeConflict
from storage.atomic import atomic_write_json
from terminal_runtime.retained_frame import read_record

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Linux wake receipt')

CHECKPOINT = dict(session_id='original', session_path='/state/rollout.jsonl', leaf_id='original', revision='original')
# What the composer probe answers for the recognized live question, for a screen it cannot vouch for
# (a shifted, clipped or untranslated question), for the ordinary composer and for a recognized draft.
QUESTION = dict(reason='awaiting_user', ingress_ready=False)
UNKNOWN = NativeConflict('editor_unavailable')
COMPOSER = dict(reason='', ingress_ready=True)
DRAFT = dict(reason='editor_draft', ingress_ready=False)
SCREENS = [(QUESTION, 'awaiting_user'), (UNKNOWN, 'wake_in_progress')]
SCREEN_IDS = ['recognized-question', 'unrecognized-screen']
# Why no keyboard opens: the proof the handoff needs and the refusal it meets.
PROOF_CASES = {
    'history_changed': (dict(revision='changed'), None, 'resume_mismatch'),
    'leaf_changed': (dict(leaf='other'), None, 'resume_mismatch'),  # exact: a handoff has no leaf tolerance
    'record_replaced': ({}, 'frame', 'resume_mismatch'),
    'different_generation': (dict(instance='old'), None, 'unexpected_instance'),
    'dead_pane': (dict(dead=True), None, 'pane_conflict'),
    'wrong_child': ({}, 'child', 'wake_child_unknown'),
    'relay_replaced': ({}, 'relay', 'receipt_conflict'),
}


class Binding:
    """A gated Codex pane whose keyboard handoff and composer probe are answered apart."""

    def __init__(self, relay, child, events, screen, **state):
        self.runtime = NS(provider='codex', pane_id='%2')
        self.uses_pane_terminal, self.app_server = True, False
        self.relay, self.child, self.events, self.screen = relay, child, events, screen
        self.state = dict(revision='original', leaf='original', supported=True, active=False, admitted=False,
                          instance='new', dead=False, answer=True)
        self.state.update(state)
        self.admissions = []

    def handoff(self):
        self.events.append('handoff')
        s = self.state
        return dict(pid=self.child.pid, runtime_instance_id=s['instance'], session_id='original',
                    session_path='/state/rollout.jsonl', leaf_id='original', branch_generation='original',
                    activity_epoch=1, terminal_input_epoch=4, terminal_input_quiet=True, active=s['active'],
                    human_input_supported=s['supported'], human_input_admitted=s['admitted']), []

    def native(self, _):
        self.events.append('probe')
        if isinstance(self.screen, NativeConflict):
            raise self.screen
        return dict(self.screen, pid=self.child.pid, runtime_instance_id=self.state['instance'],
                    session_id='original'), []

    def pane(self):
        return self.relay, self.state['dead'], None, None

    def terminal_status(self):
        return {'phase': 'waking'}

    def checkpoint(self, _):
        return dict(CHECKPOINT, revision=self.state['revision'], leaf_id=self.state['leaf'])

    def admit_human_input(self, probe):
        self.admissions.append(probe)
        if self.state['admitted']:  # idempotent, like the binding's already-admitted shortcut
            return True
        if not self.state['answer']:
            return False
        self.events.append('keys')
        self.state['admitted'] = True
        return True

    def publish_wake(self, probe):
        self.events.append('publish')
        return True


@pytest.fixture
def waking(tmp_path):
    """A gated wake whose receipt names this process as the relay and a live child it owns."""
    with subprocess.Popen(['cat'], stdin=subprocess.PIPE, start_new_session=True) as child:
        relay = os.getpid()
        proof = receipt.intent(receipt.new_token(), receipt.relay_identity(relay), receipt.boot_id())
        proof['child'] = receipt.child_identity(child.pid)
        saved = dict(phase='waking', terminal_pid=relay, sleep_pane_pid=relay, runtime_instance_id='old',
                     checkpoint=dict(CHECKPOINT), binding={'agent': 'one'}, wake_receipt=proof)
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
                    _runtime_service=NS(refresh_provider_binding=lambda *a, **kw: NS(pane_state='alive', pane_id='%2')))
        yield NS(slot=slot, saved=saved, relay=relay, child=child, over=over)


@pytest.mark.parametrize('screen,reason', SCREENS, ids=SCREEN_IDS)
@pytest.mark.parametrize('editor', [COMPOSER, DRAFT], ids=['composer', 'draft'])
def test_keyboard_opens_before_the_composer_is_understood_and_publication_waits(waking, screen, reason, editor):
    events = []
    binding = Binding(waking.relay, waking.child, events, screen)
    slot, saved = waking.slot, waking.saved
    slot._observe_saved(binding, saved)  # periodic observation records the wait instead of raising
    assert events == ['handoff', 'keys', 'probe']  # admission precedes composer recognition
    assert binding.admissions[0]['pid'] == waking.child.pid and binding.admissions[0]['terminal_input_epoch'] == 4
    assert read_record(slot.path) == saved  # no publication, claim or receipt removal
    # An unrecognized screen is an opening still in progress; only the verified question awaits the user.
    assert slot.summary == {'residency_state': 'awaiting_user' if reason == 'awaiting_user' else 'waking',
                            'residency_reason': None}
    slot._binding = lambda: binding
    with pytest.raises(NativeBusy, match=reason):  # the manual wake: already admitted, nothing opens twice
        slot.activate(None)
    assert events == ['handoff', 'keys', 'probe', 'handoff', 'probe'] and read_record(slot.path) == saved
    binding.screen = editor  # the human answered: the editor is recognized again
    slot.activate(None)
    assert events == ['handoff', 'keys', 'probe', 'handoff', 'probe', 'handoff', 'probe', 'publish']
    assert not slot.path.exists()
    assert slot.summary == {'residency_state': 'resident', 'residency_reason': None}
    assert waking.over == [0, 1]  # the adopted opening replaced generation 0; its publication reported its own


@pytest.mark.parametrize('case', PROOF_CASES)
def test_no_keyboard_without_the_exact_live_proof(waking, case):
    state, changed, reason = PROOF_CASES[case]
    saved, on_disk = waking.saved, waking.saved
    if changed == 'frame':
        on_disk = {**saved, 'frame': None}  # another writer moved the record on since the daemon loaded it
    elif changed == 'child':
        child = saved['wake_receipt']['child']
        saved = on_disk = {**saved, 'wake_receipt': {**saved['wake_receipt'], 'child': [child[0], child[1] + 1, child[2]]}}
    elif changed == 'relay':
        other = waking.child.pid
        saved = on_disk = {**saved, 'terminal_pid': other, 'sleep_pane_pid': other,
                           'wake_receipt': {**saved['wake_receipt'], 'relay': [other, 1]}}
    if on_disk is not waking.saved:
        atomic_write_json(waking.slot.path, on_disk)
    events = []
    binding = Binding(waking.relay, waking.child, events, UNKNOWN, **state)
    with pytest.raises((Blocked, NativeConflict), match=reason):
        waking.slot._confirm_wake(binding, saved)
    assert events == ['handoff'] and binding.admissions == [] and read_record(waking.slot.path) == on_disk


@pytest.mark.parametrize('state', [dict(active=True), dict(answer=False)], ids=['active-turn', 'input-moved'])
def test_an_active_turn_or_a_refused_admission_is_probed_again_without_a_handoff(waking, state):
    events = []
    binding = Binding(waking.relay, waking.child, events, UNKNOWN, **state)
    with pytest.raises(NativeBusy, match='wake_in_progress'):
        waking.slot._confirm_wake(binding, waking.saved)
    assert events == ['handoff'] and not binding.state['admitted'] and read_record(waking.slot.path) == waking.saved
    binding.state.update(active=False, answer=True)  # the next probe finds the turn settled and the keyboard quiet
    with pytest.raises(NativeBusy, match='wake_in_progress'):
        waking.slot._confirm_wake(binding, waking.saved)
    assert events == ['handoff', 'handoff', 'keys', 'probe']


@pytest.mark.parametrize('screen,outcome', [(UNKNOWN, 'wake_in_progress'), (QUESTION, 'keyboard_handoff_unsupported'),
                                            (COMPOSER, 'published')],
                         ids=['unrecognized-screen', 'recognized-question', 'ordinary-composer'])
def test_a_relay_without_the_capability_gets_no_handoff_and_the_composer_decides(waking, screen, outcome):
    events = []
    binding = Binding(waking.relay, waking.child, events, screen, supported=False)
    if outcome == 'published':  # the ordinary publication opens the keyboard itself
        waking.slot._confirm_wake(binding, waking.saved)
        assert events == ['handoff', 'probe', 'publish'] and not waking.slot.path.exists()
    else:
        # Nobody could answer a question whose keyboard the relay cannot admit.
        with pytest.raises(Blocked, match=outcome):
            waking.slot._confirm_wake(binding, waking.saved)
        assert events == ['handoff', 'probe'] and binding.admissions == []
        assert read_record(waking.slot.path) == waking.saved


@pytest.mark.parametrize('screen,outcome', [(UNKNOWN, 'wake_in_progress'), (QUESTION, 'wake_receipt_missing'),
                                            (COMPOSER, 'published')],
                         ids=['unrecognized-screen', 'recognized-question', 'ordinary-composer'])
def test_an_unrecorded_wake_has_no_handoff_and_the_composer_decides(waking, screen, outcome):
    saved = {key: value for key, value in waking.saved.items() if key != receipt.RECEIPT_KEY}
    atomic_write_json(waking.slot.path, saved)
    events = []
    binding = Binding(waking.relay, waking.child, events, screen)
    if outcome == 'published':
        waking.slot._confirm_wake(binding, saved)
        assert events == ['probe', 'publish'] and not waking.slot.path.exists()
    else:
        with pytest.raises(Blocked, match=outcome):
            waking.slot._confirm_wake(binding, saved)
        assert events == ['probe'] and read_record(waking.slot.path) == saved


def test_verified_question_outlives_startup_timeout_but_stalled_start_does_not():
    worker = InteractiveSlot.__new__(InteractiveSlot)
    worker.wake, worker.summary, worker.name = WakeOpening(generation=1, started_at=0.0), {}, 'one'
    worker._fast_probe_until = 0.0
    clock = [OPEN_LIMIT_S + 1]
    worker.now = lambda: clock[0]
    slot = NS(manual_since=0, manual_waits=4, manual_running=True)
    scheduled = []
    coordinator = NS(_workers={'one': worker}, _lock=RLock(), _slots={'one': slot},
                     _current_locked=lambda _: True, _monotonic=lambda: clock[0],
                     _backoff=NS(delay=lambda n: n),
                     _executor=NS(submit=lambda name, **kw: scheduled.append(name)))
    wait = ResidencyCoordinator._wait_for_opening
    worker._wake_pending('awaiting_user')  # the slot's probe: a verified question starts the deadline over
    assert worker.summary == {'residency_state': 'awaiting_user', 'residency_reason': None}
    assert wait(coordinator, 'one', 1, 'wake', NativeBusy('awaiting_user'))
    assert scheduled == ['one'] and not slot.manual_running
    clock[0] += OPEN_LIMIT_S + 1  # the question is gone and nothing opened: the next reprobe is past the deadline
    worker._wake_pending('wake_in_progress')
    assert worker.summary == {'residency_state': 'wake_timeout', 'residency_reason': 'wake_timeout'}
    assert not wait(coordinator, 'one', 1, 'wake', NativeBusy('wake_in_progress'))
    assert scheduled == ['one']  # the manual wake ends as wake_timeout; nothing more is scheduled for it


def test_an_unrecognized_screen_past_the_deadline_is_a_timeout_only_a_question_or_a_new_opening_lifts(waking):
    slot, events = waking.slot, []
    binding = Binding(waking.relay, waking.child, events, UNKNOWN)
    slot._observe_saved(binding, waking.saved)
    assert slot.summary == {'residency_state': 'waking', 'residency_reason': None}  # within the deadline
    slot.now = lambda: monotonic() + OPEN_LIMIT_S
    slot._observe_saved(binding, waking.saved)
    assert slot.summary == {'residency_state': 'wake_timeout', 'residency_reason': 'wake_timeout'}
    slot._observe_saved(binding, waking.saved)  # an ordinary reprobe never puts the display back to waking
    assert slot.summary['residency_state'] == 'wake_timeout' and read_record(slot.path) == waking.saved
    binding.screen = QUESTION
    slot._observe_saved(binding, waking.saved)  # fresh evidence of the question withdraws the timeout
    assert slot.summary == {'residency_state': 'awaiting_user', 'residency_reason': None}
    binding.screen = UNKNOWN
    slot.now = lambda: monotonic() + 2 * OPEN_LIMIT_S  # the question lapsed, and nothing opened since
    slot._observe_saved(binding, waking.saved)
    assert slot.summary['residency_state'] == 'wake_timeout'
