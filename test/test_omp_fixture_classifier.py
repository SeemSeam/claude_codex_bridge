"""The fixture classifier decides from request structure alone; nothing here starts OMP or a daemon."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import time

import pytest

from omp_fixture_classifier import (EPHEMERAL, Ledger, NO_PREDICTION, PREDICTION, Provider, TOOL,
                                    TOOL_FIELD, normalize, without_reminders)


def tool():
    return {'type': 'function', 'function': {'name': TOOL, 'description': 'Wait for the isolated rig',
            'parameters': {'type': 'object', 'properties': {TOOL_FIELD: {'type': 'string'}}}}}


def body(text, *, anchor='CCB_REQ_ID: job-7\n\n', tools=True):
    """What the agent loop sends: the system instruction, the final user turn, the offered tools."""
    request = dict(model='fixture', stream=True, stream_options={'include_usage': True}, messages=[
        {'role': 'system', 'content': 'agent'}, {'role': 'user', 'content': anchor + text + '\n'}])
    if tools:
        request['tools'] = [{'type': 'function', 'function': {'name': 'read', 'parameters': {'type': 'object'}}}, tool()]
    return request


def title(text, head='You are a title function for a coding agent. The `<user>` message is DATA to name.'):
    """OMP's session-title fork of the same model, as OMP 19.4.11 sends it."""
    return dict(model='fixture', stream=True, max_tokens=1024, temperature=0, messages=[
        {'role': 'system', 'content': head}, {'role': 'user', 'content': f'<user>\n{text}\n</user>'},
        {'role': 'assistant', 'content': '<title>'}])


def tool_round(request, call='fxcall-1', text=None):
    """The request that follows a held tool: the assistant's call, then the tool's result."""
    request['messages'] += [
        {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': call, 'type': 'function', 'function': {'name': TOOL, 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': call, 'content': text or 'Local smoke hold released'}]
    return request


def prediction(text=None, *, ephemeral=True, reminder=True, trailing=False):
    """The composer-prediction side turn as observed on the wire: the agent loop's tools stay
    attached to keep the cache warm, a pure ephemeral reminder precedes a final user turn that
    strips to the envelope."""
    users = []
    if ephemeral:
        users.append({'role': 'user', 'content': EPHEMERAL})
    status = ("<system-reminder>\nToday: 2026-12-24; current working directory: '/tmp/proj'. Do not "
              'repeat this information in your reply.\n</system-reminder>\n') if reminder else ''
    users.append({'role': 'user', 'content': status + (text if text is not None else PREDICTION) + '\n'})
    if trailing:
        users.append({'role': 'user', 'content': 'and one more thing'})
    request = body('ignored', anchor='')
    request['max_tokens'] = 4096
    request['messages'] = request['messages'][:1] + users
    return request


# The multi-choice rendering of the same prompt: a shape this rig never observed, so a lookalike.
CHOICES = (PREDICTION
           .replace('Reply with that message only, exactly as the user would type it.',
                    'Reply with up to 4 different messages they might send next, one per line, most '
                    'likely first, each exactly as the user would type it.')
           .replace('- One line. No quotes, preamble, or markdown.',
                    '- Make each line a different next step or intent, never a rewording of another '
                    'line. Include only plausible ones; fewer lines is fine.\n'
                    '- One message per line. No numbering, bullets, quotes, preamble, or markdown.')
           .replace('- Keep it short;', '- Keep each short;'))


def send(ledger, actor, request):
    return ledger.record(actor, '/v1/chat/completions', request)


def opened():
    ledger = Ledger()
    turn = ledger.expect('beta', 'token-a', tool='hold-1')
    primary = send(ledger, 'beta', body('token-a'))
    ledger.issued(turn, 'fxcall-1', TOOL)
    return ledger, turn, primary


def test_task_is_identified_by_anchor_token_and_fixture_tool_together():
    ledger = Ledger()
    ledger.expect('beta', 'token-a')
    item = send(ledger, 'beta', body('token-a'))
    assert item.kind == 'task' and item.turn.number == 1 and item.turn.state == 'open'
    # Nothing registered remains for a second copy of the request: it is a failure to explain, not "already seen".
    again = send(ledger, 'beta', body('token-a'))
    assert again.kind == 'unknown' and 'no task is registered' in again.evidence['refused']


@pytest.mark.parametrize('payload, refused', [
    (body('token-a', anchor=''), 'no registered draft'),  # the token without the anchor line is no task
    (body('other-token'), 'no task is registered'),  # the anchor of a task the rig never registered
    (body('token-a', tools=False), 'tools are absent'),  # no agent loop: not the primary inference
    (dict(body('earlier turn'), messages=[{'role': 'user', 'content': 'token-a'},
                                          {'role': 'user', 'content': 'CCB_REQ_ID: job-9\n\nlater\n'}]), 'no task is registered'),
])
def test_anchor_or_token_alone_is_not_a_task(payload, refused):
    ledger = Ledger()
    ledger.expect('beta', 'token-a')
    item = send(ledger, 'beta', payload)
    assert item.kind == 'unknown' and refused in item.evidence['refused'] and ledger.turns[0].state == 'pending'


@pytest.mark.parametrize('change, kind', [
    ('none', 'metadata'), ('card', 'metadata'), ('tools', 'unknown'), ('instruction', 'unknown'),
    ('unwrapped', 'unknown'), ('two turns', 'unknown'),
])
def test_session_title_fork_is_metadata_only_by_its_own_shape(change, kind):
    ledger = Ledger()
    ledger.expect('beta', 'token-a')
    request = title('CCB_REQ_ID: job-7\n\ntoken-a\n')  # it quotes the anchor and the token of the task
    if change == 'card':
        request['messages'][0]['content'] = 'You head coding-agent session titles with a small card. Pick the card.'
    elif change == 'tools':
        request['tools'] = [tool()]
    elif change == 'instruction':
        request['messages'][0]['content'] = 'You are a helpful assistant.'
    elif change == 'unwrapped':
        request['messages'][1]['content'] = 'CCB_REQ_ID: job-7\n\ntoken-a\n'
    elif change == 'two turns':
        request['messages'].insert(1, {'role': 'user', 'content': '<user>\nearlier\n</user>'})
    item = send(ledger, 'beta', request)
    assert item.kind == kind and item.turn is None and ledger.turns[0].state == 'pending'


@pytest.mark.parametrize('bound, kind', [(1, 'metadata'), (32, 'unknown'), (None, 'unknown')])
def test_key_probe_is_metadata_only_in_its_exact_shape(bound, kind):
    request = dict(model='fixture', stream=False, messages=[{'role': 'user', 'content': 'ping'}])
    if bound:
        request['max_tokens'] = bound
    item = send(Ledger(), 'alpha', request)
    assert item.kind == kind
    assert send(Ledger(), 'alpha', dict(request, tools=[tool()])).kind == 'unknown'


def test_human_text_quoting_an_anchor_is_a_draft_and_never_a_task():
    ledger = Ledger()
    draft = ledger.expect('beta', 'about CCB_REQ_ID: job-1 below', kind='direct')
    item = send(ledger, 'beta', body('about CCB_REQ_ID: job-1 below', anchor=''))
    assert item.kind == 'direct' and item.turn is draft
    # A first line that is exactly an anchor is the shape of a dispatched task: no draft may claim it.
    item = send(ledger, 'beta', body('the rest', anchor='CCB_REQ_ID: job-1\n\n'))
    assert item.kind == 'unknown' and item.turn is None and 'no task is registered' in item.evidence['refused']
    assert draft.state == 'open'  # the draft's own request above opened it; the anchor-shaped one claimed nothing


REMINDER = '<system-reminder>\nBefore substantive work, create a phased todo.\n</system-reminder>'


def test_an_injected_reminder_never_hides_the_turn_or_breaks_a_continuation():
    ledger = Ledger()
    turn = ledger.expect('beta', 'repeat me', kind='direct', tool='first')
    nudged = body('repeat me', anchor='')
    nudged['messages'].append({'role': 'user', 'content': REMINDER})  # OMP's own nudge after the prompt
    item = send(ledger, 'beta', nudged)
    assert item.kind == 'direct' and item.turn is turn and item.evidence['reminders'] == 1
    ledger.issued(turn, 'fxcall-1', TOOL)
    follow = tool_round(nudged)
    follow['messages'].insert(-1, {'role': 'developer', 'content': REMINDER})  # and again before the tool result
    item = send(ledger, 'beta', follow)
    assert item.kind == 'continuation' and item.turn is turn and item.evidence['reminders'] == 2
    assert without_reminders('repeat me\n\n' + REMINDER) == 'repeat me'
    assert without_reminders('<system-reminder>not yours</system-reminder>') == ''


def test_a_reminder_mixed_with_the_prompt_keeps_the_task_and_its_continuation():
    """The anchor and token survive a reminder that shares their message: prompt selection, task
    matching and the continuation comparison all keep it; a duplicate still opens nothing."""
    ledger = Ledger()
    turn = ledger.expect('beta', 'token-a', tool='hold-1')
    mixed = body('token-a')
    mixed['messages'][1]['content'] = REMINDER + '\nCCB_REQ_ID: job-7\n\ntoken-a\n'
    item = send(ledger, 'beta', mixed)
    assert item.kind == 'task' and item.turn is turn and 'reminders' not in item.evidence
    ledger.issued(turn, 'fxcall-1', TOOL)
    follow = send(ledger, 'beta', tool_round(dict(mixed, messages=list(mixed['messages']))))
    assert follow.kind == 'continuation' and follow.turn is turn
    ledger.dispose(follow, 'answered', 'stop')
    ledger.settle()
    duplicate = send(ledger, 'beta', mixed)
    assert duplicate.kind == 'unknown' and turn.requests == [item, follow]
    with pytest.raises(AssertionError, match='no task is registered'):
        ledger.check()


def test_a_reminder_mixed_with_a_typed_draft_still_opens_its_turn():
    ledger = Ledger()
    turn = ledger.expect('beta', 'repeat me', kind='direct')
    mixed = body('repeat me', anchor='')
    mixed['messages'][1]['content'] = REMINDER + '\nrepeat me\n'
    item = send(ledger, 'beta', mixed)
    assert item.kind == 'direct' and item.turn is turn and 'reminders' not in item.evidence


def test_a_composer_prediction_side_turn_is_metadata_only_in_its_exact_wire_shape():
    ledger = Ledger()
    drawer = ledger.expect('beta', 'Predict', kind='direct')  # words that ride in the envelope open nothing
    item = send(ledger, 'beta', prediction())
    assert item.kind == 'metadata' and item.evidence['side'] == 'prediction' and item.turn is None
    assert item.evidence['reminders'] == 1 and drawer.state == 'pending'


@pytest.mark.parametrize('change', ['no ephemeral', 'bare envelope', 'mixed precursor',
                                    'edited instruction', 'choices variant', 'trailing turn'])
def test_a_composer_prediction_lookalike_is_never_metadata(change):
    ledger = Ledger()
    drawer = ledger.expect('beta', 'my own draft', kind='direct')
    if change == 'no ephemeral':
        request = prediction(ephemeral=False)
    elif change == 'bare envelope':
        request = prediction(ephemeral=False, reminder=False)  # someone pastes the envelope themselves
    elif change == 'mixed precursor':
        request = prediction()
        request['messages'][-2]['content'] += 'sign here\n'  # the reminder carries a person's text too
    elif change == 'edited instruction':
        request = prediction(text=PREDICTION.replace('under 20 words', 'under 30 words'))
    elif change == 'choices variant':
        request = prediction(text=CHOICES)
    else:
        request = prediction(trailing=True)
    item = send(ledger, 'beta', request)
    assert item.kind == 'unknown' and item.turn is None and drawer.state == 'pending'


def test_repeated_identical_drafts_are_separate_turns_with_their_own_sequences():
    ledger = Ledger()
    first, second = ledger.expect('beta', 'repeat me', kind='direct'), ledger.expect('beta', 'repeat me', kind='direct')
    first_request, again, spare = [send(ledger, 'beta', body('repeat me', anchor='')) for _ in range(3)]
    assert (first_request.kind, again.kind, spare.kind) == ('direct', 'direct', 'unknown')
    assert (first_request.turn, again.turn) == (first, second)
    assert first_request.seq != again.seq and first.token != second.token
    assert first.reply != second.reply


def test_continuation_is_bound_to_its_turn_by_the_issued_call_and_the_unchanged_context():
    ledger, turn, primary = opened()
    follow = send(ledger, 'beta', tool_round(body('token-a')))
    assert (follow.kind, follow.turn, turn.requests) == ('continuation', turn, [primary, follow])
    ledger.dispose(follow, 'answered', 'stop')
    assert turn.state == 'done'
    ledger.settle()


@pytest.mark.parametrize('change', ['foreign call', 'renamed call', 'edited turn', 'actor', 'trailing user'])
def test_a_continuation_nobody_issued_or_with_a_changed_context_is_unknown(change):
    ledger, turn, _ = opened()
    request = body('token-a')
    actor = 'beta'
    if change == 'foreign call':
        request = tool_round(request, call='fxcall-9')
    elif change == 'renamed call':
        request = tool_round(request)
        request['messages'][-2]['tool_calls'][0]['function']['name'] = 'read'
    elif change == 'edited turn':
        request = tool_round(dict(request, messages=[request['messages'][0], {'role': 'user', 'content': 'token-a, edited\n'}]))
    elif change == 'actor':
        actor, request = 'alpha', tool_round(request)
    else:
        request = tool_round(request)
        request['messages'].append({'role': 'user', 'content': 'and one more thing'})
    item = send(ledger, actor, request)
    assert item.kind == 'unknown' and item.turn is None and turn.requests == [turn.primary]


def test_caller_turn_needs_another_actors_registered_reply_and_the_agent_loop():
    ledger = Ledger()
    turn = ledger.expect('beta', 'token-a')
    send(ledger, 'beta', body('token-a'))
    request = body('ignored', anchor='')
    request['messages'] = [{'role': 'system', 'content': 'agent'}, {'role': 'developer', 'content': turn.reply}]
    assert send(ledger, 'alpha', request).kind == 'caller'
    assert send(ledger, 'beta', request).kind == 'unknown'  # its own reply in its own history is no caller turn
    assert send(ledger, 'alpha', dict(request, tools=[tool()['function']['name']])).kind == 'unknown'


def test_normalize_reads_parts_calls_and_results_and_tells_the_fixture_tool_by_its_schema():
    request = tool_round(dict(body('token-a'), messages=[
        {'role': 'system', 'content': [{'type': 'text', 'text': 'agent'}, {'type': 'image', 'source': 'x'}]},
        {'role': 'user', 'content': [{'type': 'text', 'text': 'token-a\n'}]}]))
    request['tools'].append({'type': 'function', 'function': {'name': TOOL, 'parameters': {'properties': {}}}})
    shape = normalize(request)
    assert [message.role for message in shape.messages] == ['system', 'user', 'assistant', 'tool']
    assert [message.text for message in shape.messages] == ['agent', 'token-a\n', '', 'Local smoke hold released']
    assert shape.messages[2].calls[0].id == 'fxcall-1' and shape.messages[3].call_id == 'fxcall-1'
    assert shape.tools == ('read', TOOL, TOOL) and shape.fixture and shape.usage and shape.raw.endswith('released')
    assert not normalize('not a request').fixture


def test_every_request_is_recorded_under_the_lock_with_its_own_sequence():
    ledger = Ledger()
    for number in range(64):
        ledger.expect('beta', f'token-{number}')
    with ThreadPoolExecutor(16) as pool:
        items = list(pool.map(lambda number: send(ledger, 'beta', body(f'token-{number}')), range(64)))
    assert sorted(item.seq for item in items) == list(range(1, 65))
    assert [item.seq for item in ledger.history()] == list(range(1, 65))
    assert len({item.turn for item in items}) == 64 and ledger.counts('beta') == {'task': 64}


def test_settle_names_what_was_never_sent_or_never_finished():
    ledger = Ledger()
    ledger.expect('beta', 'token-a'), ledger.expect('beta', 'token-b')
    unsent = ledger.expect('beta', 'token-c')
    sent, unfinished = send(ledger, 'beta', body('token-a')), send(ledger, 'beta', body('token-b'))
    ledger.dispose(sent, 'answered', 'stop')
    with pytest.raises(AssertionError, match='(?s)token-c.*never reached the model.*turn 2 of beta never finished'):
        ledger.settle()
    ledger.dispose(unfinished, 'answered', 'stop')
    with pytest.raises(AssertionError, match='never reached the model'):
        ledger.settle()
    ledger.abandon(unsent, 'refused checkpoint: the queue head was never claimed')
    ledger.settle()
    assert ledger.counts('beta') == {'task': 2} and unsent.reason.startswith('refused')


def test_a_tool_turn_that_never_continued_fails_settle():
    ledger, turn, _ = opened()
    ledger.dispose(turn.primary, 'answered', 'tool_calls')
    with pytest.raises(AssertionError, match='never finished'):
        ledger.settle()


def test_check_fails_on_an_unknown_request_with_its_structure():
    ledger = Ledger()
    item = send(ledger, 'beta', body('nobody registered this'))
    with pytest.raises(AssertionError) as failed:
        ledger.check()
    text = str(failed.value)
    assert '#1 beta /v1/chat/completions unknown' in text and 'anchor=True' in text and 'fixture_tool=True' in text
    assert 'roles=[\'system\', \'user\']' in text and f"tools=['read', '{TOOL}']" in text and item.disposition == 'open'


# -- the provider itself, on one loopback port ---------------------------------------------------------------


def post(port, request, actor='beta', route='/v1/chat/completions'):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request('POST', f'/{actor}{route}', json.dumps(request), {'Content-Type': 'application/json'})
        response = connection.getresponse()
        return response, response.read()
    finally:
        connection.close()


def chunks(data):
    """The JSON of every SSE frame but the terminator."""
    return [json.loads(line[6:]) for line in data.decode().splitlines()
            if line.startswith('data: ') and line != 'data: [DONE]']


def eventually(test, seconds=3):
    deadline = time.monotonic() + seconds
    while not test():
        assert time.monotonic() < deadline, 'the provider did not make progress'
        time.sleep(.005)


@pytest.fixture
def server():
    provider = Provider(Ledger()).start()
    try:
        yield provider
    finally:
        provider.close()


def test_provider_holds_each_task_for_its_own_release_and_streams_the_registered_reply(server):
    ledger = server.ledger
    held, free = ledger.expect('beta', 'token-a'), ledger.expect('beta', 'token-b')
    free.release.set()
    with ThreadPoolExecutor(2) as pool:
        waiting = pool.submit(post, server.server_port, body('token-a'))
        eventually(lambda: ledger.history('beta') and ledger.history('beta')[0].disposition == 'held')
        assert not waiting.done() and held.state == 'open'
        response, data = pool.submit(post, server.server_port, body('token-b')).result()
        assert response.status == 200 and free.reply in data.decode()
        held.release.set()
        response, data = waiting.result()
    assert response.status == 200 and held.reply in data.decode() and free.reply not in data.decode()
    frames = chunks(data)
    assert frames[0]['choices'][0]['delta'] == {'role': 'assistant'}
    assert frames[1]['choices'][0]['delta']['content'] == held.reply
    assert frames[-2]['choices'][0]['finish_reason'] == 'stop' and frames[-1]['usage']['total_tokens'] == 4
    assert data.decode().rstrip().endswith('data: [DONE]')
    ledger.settle()


def test_provider_streams_the_tool_call_then_answers_its_continuation_with_the_reply(server):
    ledger = server.ledger
    turn = ledger.expect('beta', 'token-a', tool='hold-7')
    turn.release.set()
    _, data = post(server.server_port, body('token-a'))
    call = [frame for frame in chunks(data) if frame['choices'] and frame['choices'][0]['delta'].get('tool_calls')]
    assert call[0]['choices'][0]['delta']['tool_calls'] == [
        dict(index=0, id=f'fxcall-{turn.number}', type='function', function=dict(name=TOOL, arguments=json.dumps({TOOL_FIELD: 'hold-7'})))]
    assert chunks(data)[-2]['choices'][0]['finish_reason'] == 'tool_calls' and turn.state == 'open'
    _, data = post(server.server_port, tool_round(body('token-a'), call=f'fxcall-{turn.number}'))
    assert turn.reply in data.decode() and [item.kind for item in ledger.history()] == ['task', 'continuation']
    ledger.settle()


def test_provider_answers_a_side_request_and_fails_closed_on_an_unknown_one(server):
    ledger = server.ledger
    response, data = post(server.server_port, title('anything'))
    assert response.status == 200 and '<title>Fixture task</title>' in data.decode()
    response, data = post(server.server_port, prediction())
    assert response.status == 200 and NO_PREDICTION in data.decode()  # the controller reads no suggestion here
    response, data = post(server.server_port, dict(model='fixture', stream=False, messages=[{'role': 'user', 'content': 'hello'}]))
    assert response.status == 200 and json.loads(data)['choices'][0]['message']['content'] == 'unclassified fixture request'
    assert ledger.counts() == {'metadata': 2, 'unknown': 1}
    with pytest.raises(AssertionError, match='unclassified model request'):
        ledger.check()


def test_provider_sees_a_cancelled_task_only_once_its_client_closes(server):
    ledger = server.ledger
    ledger.cancelling = True
    turn = ledger.expect('beta', 'token-a')
    connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
    connection.request('POST', '/beta/v1/chat/completions', json.dumps(body('token-a')), {'Content-Type': 'application/json'})
    eventually(lambda: ledger.history('beta') and ledger.history('beta')[0].disposition == 'held')
    assert not ledger.disconnected.is_set() and turn.state == 'open'
    connection.sock.close()  # what a cancelled OMP does: it closes the stream and never reads an answer
    eventually(ledger.disconnected.is_set)
    assert ledger.history('beta')[0].disposition == 'aborted' and turn.state == 'aborted'
    connection.close()


def test_provider_refuses_a_route_that_is_not_the_model_and_records_it(server):
    ledger = server.ledger
    response, _ = post(server.server_port, dict(model='fixture'), route='/v1/embeddings')
    assert response.status == 404 and ledger.records == [] and len(ledger.failures) == 1
    with pytest.raises(AssertionError, match='unknown route /v1/embeddings'):
        ledger.check()
