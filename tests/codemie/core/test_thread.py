# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
import threading

import pytest
import queue
from unittest.mock import patch

from codemie.core.thread import ThreadedGenerator, finalize_thoughts


@pytest.fixture
def generator():
    return ThreadedGenerator(request_uuid='request_uuid', user_id='user_id', conversation_id='conversation_id')


def test_finalize_thoughts_forces_top_level_in_progress_false():
    thoughts = [{'id': 't1', 'in_progress': True, 'children': []}]
    assert finalize_thoughts(thoughts)[0]['in_progress'] is False


def test_finalize_thoughts_forces_nested_children_in_progress_false():
    thoughts = [{'id': 't1', 'in_progress': False, 'children': [{'id': 'c1', 'in_progress': True, 'children': []}]}]
    finalize_thoughts(thoughts)
    assert thoughts[0]['children'][0]['in_progress'] is False


def test_finalize_thoughts_handles_missing_children_key():
    thoughts = [{'id': 't1', 'in_progress': True}]
    finalize_thoughts(thoughts)
    assert thoughts[0]['in_progress'] is False


def test_finalize_thoughts_leaves_other_fields_untouched():
    thoughts = [{'id': 't1', 'in_progress': True, 'error': True, 'aborted': True, 'interrupted': False}]
    finalize_thoughts(thoughts)
    assert thoughts[0] == {'id': 't1', 'in_progress': False, 'error': True, 'aborted': True, 'interrupted': False}


def test_process_thought_leaves_orphaned_thought_in_progress_true_when_closing_event_never_arrives(generator):
    # Mirrors a real streaming turn: one thought's start+end events both arrive normally;
    # a second thought (e.g. a "CodeMie Thoughts" generic LLM entry) only ever gets its
    # start event — its closing event is lost, the same LangChain callback-lifecycle
    # unreliability documented in EPMCDME-14850. This reads generator.thoughts directly,
    # pre-finalize-helper, to prove the raw accumulator itself holds the stale value.
    generator.send(json.dumps({'thought': {'id': 'resolved', 'in_progress': True, 'message': 'start'}}))
    generator.send(json.dumps({'thought': {'id': 'resolved', 'in_progress': False, 'message': ' end'}}))
    generator.send(json.dumps({'thought': {'id': 'orphaned', 'in_progress': True, 'message': 'start'}}))
    # no closing event ever sent for 'orphaned'

    resolved = next(t for t in generator.thoughts if t['id'] == 'resolved')
    orphaned = next(t for t in generator.thoughts if t['id'] == 'orphaned')
    assert resolved['in_progress'] is False
    assert orphaned['in_progress'] is True


def _send(generator, **thought):
    generator.send(json.dumps({'thought': thought}))


def _tree_ids(thoughts):
    return {t['id']: _tree_ids(t['children']) for t in thoughts}


def test_thought_nests_under_parent_at_depth_one(generator):
    _send(generator, id='a', message='A')
    _send(generator, id='b', parent_id='a', message='B')
    assert _tree_ids(generator.thoughts) == {'a': {'b': {}}}


def test_thought_nests_under_grandchild_at_depth_three(generator):
    _send(generator, id='a', message='A')
    _send(generator, id='b', parent_id='a')
    _send(generator, id='c', parent_id='b')
    _send(generator, id='d', parent_id='c', message='waiting', interrupted=True)
    assert _tree_ids(generator.thoughts) == {'a': {'b': {'c': {'d': {}}}}}
    assert generator.thoughts[0]['children'][0]['children'][0]['children'][0]['interrupted'] is True


@pytest.mark.parametrize(
    ("seeded", "replace_ids", "chunks", "messages"),
    [
        (
            [{'id': 'w', 'message': 'old', 'children': [], 'in_progress': True}],
            {'w'},
            [('w', 'tool '), ('w', 'result')],
            ['tool result'],
        ),
        (
            [{'id': 'c', 'message': 'keep ', 'children': []}, {'id': 'w', 'message': 'old', 'children': []}],
            {'w'},
            [('c', 'more'), ('w', 'new')],
            ['keep more', 'new'],
        ),
        ([], {'other'}, [('x', 'a'), ('x', 'b')], ['ab']),
    ],
    ids=['replaced-by-the-first-chunk', 'outside-replace-ids-appends', 'unseeded-appends'],
)
def test_a_seeded_step_is_replaced_by_its_first_chunk_and_every_other_step_appends(
    generator, seeded, replace_ids, chunks, messages
):
    generator.seed(seeded, replace_ids)
    for step_id, message in chunks:
        _send(generator, id=step_id, message=message)
    assert [t['message'] for t in generator.thoughts] == messages


def test_seed_sets_replace_and_allowed_ids_and_drops_run_state(generator):
    generator.seed([], ['a', 'b'])
    assert generator.seeded_ids == {'a', 'b'}
    assert generator.allowed_ids == {'a', 'b'}
    assert not hasattr(generator, 'run_id') and not hasattr(generator, 'paused')


def test_thoughts_after_returns_merged_copy_and_leaves_thoughts_untouched(generator):
    generator.seed([{'id': 'w', 'message': 'old', 'children': [{'id': 'k', 'message': 'k'}]}], {'w'})
    chunk = {'id': 'w', 'message': 'new', 'in_progress': True}
    result = generator.thoughts_after([chunk, {'id': 'n', 'message': 'x'}])
    assert [t['message'] for t in result] == ['new', 'x']
    assert generator.thoughts == [{'id': 'w', 'message': 'old', 'children': [{'id': 'k', 'message': 'k'}]}]
    assert generator.seeded_ids == {'w'}


def test_finalize_thoughts_takes_only_thoughts():
    import inspect

    assert list(inspect.signature(finalize_thoughts).parameters) == ['thoughts']


def test_thought_model_has_no_decision_field():
    from codemie.chains.base import Thought

    assert 'decision' not in Thought.model_fields


def test_non_interrupted_child_still_appends_message(generator):
    _send(generator, id='a')
    _send(generator, id='c', parent_id='a', message='x')
    _send(generator, id='c', parent_id='a', message='y')
    assert generator.thoughts[0]['children'][0]['message'] == 'xy'


def test_a_thought_whose_parent_is_unknown_is_dropped_as_on_main(generator):
    _send(generator, id='o', parent_id='missing', message='orphan')
    _send(generator, id='o', parent_id='missing', message='update')
    assert generator.thoughts == []


def test_a_thought_whose_parent_is_nested_at_any_depth_is_attached_under_it(generator):
    _send(generator, id='a')
    _send(generator, id='b', parent_id='a')
    _send(generator, id='c', parent_id='b')
    _send(generator, id='d', parent_id='c', message='deep')
    deepest = generator.thoughts[0]['children'][0]['children'][0]['children']
    assert [(t['id'], t['message']) for t in deepest] == [('d', 'deep')]
    assert [t['id'] for t in generator.thoughts] == ['a']


def test_parent_lookup_uses_latest_match(generator):
    generator.thoughts.append({'id': 'p', 'children': [], 'message': ''})
    generator.thoughts.append({'id': 'p', 'children': [], 'message': ''})
    _send(generator, id='k', parent_id='p')
    assert generator.thoughts[0]['children'] == []
    assert [c['id'] for c in generator.thoughts[1]['children']] == ['k']


def test_init(generator):
    assert generator.request_uuid == 'request_uuid'
    assert generator.user_id == 'user_id'
    assert generator.conversation_id == 'conversation_id'
    assert not generator.closed
    assert isinstance(generator.queue, queue.Queue)


def test_iter(generator):
    generator = ThreadedGenerator()
    assert iter(generator) == generator


def test_next(generator):
    with patch.object(generator, 'queue') as mock_queue:
        mock_queue.get.return_value = 'item'
        assert next(generator) == 'item'

        mock_queue.get.return_value = StopIteration
        with pytest.raises(StopIteration):
            next(generator)


def test_send(generator):
    with patch.object(generator, 'queue') as mock_queue:
        generator.send('data')
        mock_queue.put.assert_called_once_with('data')


def test_send_after_close_is_noop(generator):
    generator.close()
    with patch.object(generator, 'queue') as mock_queue:
        generator.send('{"thought": {"id": "t1", "message": "x"}}')
        mock_queue.put.assert_not_called()


def test_send_after_close_is_noop_for_non_json_payload(generator):
    generator.close()
    with patch.object(generator, 'queue') as mock_queue:
        generator.send('not-json')
        mock_queue.put.assert_not_called()


def test_send_after_close_does_not_process_thought(generator):
    generator.close()
    with patch.object(generator, '_process_thought') as mock_process:
        generator.send('{"thought": {"id": "t1", "message": "x"}}')
        mock_process.assert_not_called()


def test_is_closed(generator):
    assert not generator.is_closed()

    generator.closed = True
    assert generator.is_closed()


def test_close(generator):
    with patch.object(generator, 'queue'):
        generator.close()
        assert generator.closed


def test_send_and_close_are_synchronized_against_a_late_put_after_stop_iteration(generator):
    """Round-2 CR-009: send()'s is_closed() check and its queue.put() must be atomic
    with close()'s own closed=True + put(StopIteration) -- otherwise a send() that
    observes is_closed()==False right before a concurrent close() call can still
    enqueue its data AFTER the StopIteration sentinel, where no consumer will ever
    read it (the consumer loop already stopped at StopIteration)."""
    checked_closed = threading.Event()
    release_sender = threading.Event()

    original_is_closed = generator.is_closed

    def paused_is_closed():
        result = original_is_closed()
        checked_closed.set()
        release_sender.wait(timeout=2)
        return result

    generator.is_closed = paused_is_closed

    payload = '{"foo": "late-item"}'
    sender = threading.Thread(target=lambda: generator.send(payload), daemon=True)
    sender.start()
    assert checked_closed.wait(timeout=2), "sender never reached its is_closed() check"

    closer = threading.Thread(target=generator.close, daemon=True)
    closer.start()

    release_sender.set()
    sender.join(timeout=2)
    closer.join(timeout=2)

    drained = []
    try:
        while True:
            drained.append(generator.queue.get_nowait())
    except queue.Empty:
        pass

    assert drained.index(payload) < drained.index(StopIteration), (
        "the late item was enqueued after StopIteration, where a real consumer "
        "(which stops reading at StopIteration) would never see it"
    )


def test_subscribe_replays_history_and_receives_live_chunks(generator):
    generator.send('chunk_1')
    generator.send('chunk_2')

    history, sub_q, is_closed = generator.subscribe()
    assert history == ['chunk_1', 'chunk_2']
    assert not is_closed

    generator.send('chunk_3')
    assert sub_q.get_nowait() == 'chunk_3'

    generator.close()
    assert sub_q.get_nowait() is StopIteration


def test_subscribe_on_closed_generator(generator):
    generator.send('chunk_1')
    generator.close()

    history, sub_q, is_closed = generator.subscribe()
    assert history == ['chunk_1']
    assert is_closed is True


def test_unsubscribe(generator):
    history, sub_q, is_closed = generator.subscribe()
    assert sub_q in generator._subscribers

    generator.unsubscribe(sub_q)
    assert sub_q not in generator._subscribers

    generator.send('chunk_after_unsub')
    assert sub_q.empty()


def test_send_after_close_does_not_reach_subscribers(generator):
    history, sub_q, is_closed = generator.subscribe()
    generator.close()
    assert sub_q.get_nowait() is StopIteration

    generator.send('chunk_after_close')
    assert sub_q.empty()
    assert generator._history_chunks == []


def test_stamper_stamps_main_queue_history_and_subscriber_with_the_chunk_index(generator):
    calls = []

    def stamper(data, index):
        calls.append((data, index))
        return f'{index}|{data}'

    generator.stamper = stamper
    _, sub_q, _ = generator.subscribe()

    generator.send('a')
    generator.send('b')

    assert calls == [('a', 0), ('b', 1)]
    assert generator._history_chunks == ['0|a', '1|b']
    assert [generator.queue.get_nowait(), generator.queue.get_nowait()] == ['0|a', '1|b']
    assert [sub_q.get_nowait(), sub_q.get_nowait()] == ['0|a', '1|b']


def test_send_without_stamper_is_unchanged(generator):
    _, sub_q, _ = generator.subscribe()

    generator.send('raw')

    assert generator.stamper is None
    assert generator.history_key is None
    assert generator.hide_tool_output is None
    assert generator._history_chunks == ['raw']
    assert generator.queue.get_nowait() == 'raw'
    assert sub_q.get_nowait() == 'raw'


def test_stamper_runs_before_the_thought_is_parsed(generator):
    generator.stamper = lambda data, index: json.dumps({**json.loads(data), 'frame_id': f'f:{index}'})

    generator.send(json.dumps({'thought': {'id': 't1', 'message': 'm'}}))

    assert json.loads(generator.queue.get_nowait())['frame_id'] == 'f:0'
    assert generator.thoughts[0]['id'] == 't1'


def test_subscribe_notifier_is_called_once_per_chunk_and_once_on_close(generator):
    notified = []
    _, sub_q, _ = generator.subscribe(lambda: notified.append(sub_q.qsize()))

    generator.send('a')
    generator.send('b')
    assert notified == [1, 2]

    generator.close()
    assert notified == [1, 2, 3]
    assert sub_q.get_nowait() == 'a'
    assert sub_q.get_nowait() == 'b'
    assert sub_q.get_nowait() is StopIteration


def test_notifier_runs_outside_the_sub_lock_so_it_may_resubscribe(generator):
    done = threading.Event()

    def notify():
        generator.subscribe()
        done.set()

    generator.subscribe(notify)
    worker = threading.Thread(target=generator.send, args=('a',), daemon=True)
    worker.start()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert done.is_set()


def test_a_raising_notifier_does_not_break_send_or_other_notifiers(generator):
    other = []

    def boom():
        raise RuntimeError('secret chunk text')

    _, bad_q, _ = generator.subscribe(boom)
    _, good_q, _ = generator.subscribe(lambda: other.append(1))

    generator.send('chunk')

    assert generator.queue.get_nowait() == 'chunk'
    assert bad_q.get_nowait() == 'chunk'
    assert good_q.get_nowait() == 'chunk'
    assert other == [1]


def test_unsubscribe_drops_the_notifier(generator):
    notified = []
    _, sub_q, _ = generator.subscribe(lambda: notified.append(1))
    generator.unsubscribe(sub_q)

    generator.send('a')
    generator.close()

    assert notified == []


def test_close_with_error_puts_error_then_stop_iteration_and_notifies_once(generator):
    notified = []
    _, sub_q, _ = generator.subscribe(lambda: notified.append(1))
    error = ValueError('boom')

    generator.close(error)

    assert sub_q.get_nowait() is error
    assert sub_q.get_nowait() is StopIteration
    assert notified == [1]


def test_a_close_hook_runs_once_with_the_reason_and_outside_the_close_lock(generator):
    seen = []

    def hook(reason):
        assert generator._close_lock.acquire(
            blocking=False
        )  # a hook that closes or reads the generator cannot deadlock
        generator._close_lock.release()
        seen.append(reason)

    generator.close_hook = hook

    generator.close(reason="aborted_by_user")
    generator.close(reason="again")

    assert seen == ["aborted_by_user"]


def test_a_failing_close_hook_does_not_stop_the_close(generator):
    def hook(reason):
        raise RuntimeError("boom")

    generator.close_hook = hook

    generator.close()

    assert generator.is_closed()
    assert generator.queue.get_nowait() is StopIteration
