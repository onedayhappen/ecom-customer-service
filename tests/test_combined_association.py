"""Single-call association, frozen input, retrieval and recovery on real stores."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from app.config.settings import settings
from app.agents.association import propose
from app.harness.bounded_call import BoundedCalls, CallCapacityExceeded
from app.support.store import SupportError
from app.tasks.association import AssociationService, AssociationRejected
from app.tasks.association_input import freeze
from app.tasks.candidates import BusinessScope, CandidateService
from app.tasks.conversation_worker import ConversationWorker
from app.tasks.intake import MessageIntake
from app.tasks.repository import TaskRepository
from tests.test_message_association import store, batch_for, new, update, quote, proposal
from tests.test_task_storage import empty_store, message
from tests.test_task_candidates import task, ask


@pytest.fixture(autouse=True)
def combined(monkeypatch):
    monkeypatch.setattr(settings, 'association_mode', 'combined')


def engine(associate):
    return SimpleNamespace(associate=associate, rewrite=lambda _: pytest.fail('independent rewrite called'))


def payload(store, batch):
    with store.transaction(read_only=True) as tx:
        return json.loads(tx.one('SELECT payload FROM runtime_jobs WHERE job_id=?', (batch.job_id,))['payload'])


def test_one_call_atomic_multi_intent_and_idempotent_replay(store):
    batch = batch_for(store, '耳机退款，鞋子查物流')
    calls = []
    def associate(context):
        calls.append(context)
        assert context.association_mode == 'combined' and not context.rewritten_query
        return proposal(new(batch, '耳机退款', text='耳机退款'), new(batch, '鞋子查物流', text='鞋子查物流'))
    svc = AssociationService(store, 'alice')
    result = svc.process(batch, engine(associate))
    assert len(result['decisions']) == 2 and len(calls) == 1
    assert svc.process(batch, engine(lambda _: pytest.fail('committed job replayed model'))) == result
    assert payload(store, batch)['association_input']['schema_version'] == 1
    assert 'query_rewrite' not in payload(store, batch)
    assert MessageIntake(store).progress('s', 'alice')['associated_sequence'] == batch.messages[-1]['sequence']


def test_mode_is_pinned_across_config_change_and_recovery(store, monkeypatch):
    batch = batch_for(store, '查询耳机物流')
    svc = AssociationService(store, 'alice')
    original = freeze(svc, batch)
    MessageIntake(store).receive('s', 'alice', request_id='next', content='另外查鞋子')
    monkeypatch.setattr(settings, 'association_mode', 'separate')
    with store.transaction() as tx:
        tx.execute('UPDATE runtime_jobs SET run_deadline=0 WHERE job_id=?', (batch.job_id,))
    recovered = MessageIntake(store).claim('s', 'alice')
    assert recovered.owner != batch.owner and recovered.messages == batch.messages
    def associate(context):
        assert context.association_mode == 'combined'
        assert context.recent_messages == original.recent_messages
        assert all(m['content'] != '另外查鞋子' for m in context.current_messages + context.recent_messages)
        return proposal(new(recovered))
    svc.process(recovered, engine(associate))
    with pytest.raises(SupportError):
        freeze(svc, batch)
    next_batch = MessageIntake(store).claim('s', 'alice')
    assert payload(store, next_batch)['association_mode'] == 'separate'


def test_preupgrade_job_stays_separate(store):
    batch = batch_for(store, '耳机退款')
    with store.transaction() as tx:
        value = payload(store, batch)
        value.pop('association_mode')
        tx.execute('UPDATE runtime_jobs SET payload=?,run_deadline=0 WHERE job_id=?', (json.dumps(value), batch.job_id))
    recovered = MessageIntake(store).claim('s', 'alice')
    called = []
    AssociationService(store, 'alice').process(recovered, SimpleNamespace(
        rewrite=lambda _: called.append('rewrite') or '耳机退款',
        associate=lambda _: called.append('associate') or proposal(new(recovered))))
    assert called == ['rewrite', 'associate'] and payload(store, recovered)['association_mode'] == 'separate'


def test_frozen_history_is_restored_without_new_history_or_revoked_text(store, monkeypatch):
    old = message(store, 's', 'alice', '之前说红色')
    batch = batch_for(store, '更正为蓝色')
    svc = AssociationService(store, 'alice')
    first = freeze(svc, batch)
    assert first.recent_messages[0]['content'] == '之前说红色'
    message(store, 's', 'alice', '另一个新的话题')
    assert freeze(svc, batch).recent_messages == first.recent_messages
    original = svc.candidates._source_allowed
    monkeypatch.setattr(svc.candidates, '_source_allowed',
                        lambda tx, sid, seq: False if seq == old['sequence'] else original(tx, sid, seq))
    refreshed = freeze(svc, batch)
    assert refreshed.recent_messages == [] and 'frozen_history_source_invalidated' in refreshed.gaps


def test_version_change_retries_with_frozen_input_not_rewrite(store):
    record, source = task(store, 's', goal='查询耳机物流')
    batch = batch_for(store, '继续查一下')
    calls = []
    def associate(context):
        target = next(c for c in context.candidates if c['task_id'] == record.task_id)
        calls.append(target['version'])
        if len(calls) == 1:
            TaskRepository(store, 'alice').update(record.task_id, 's', expected_version=record.version,
                change_id='other-session', source=source, patch={'goal': '查询耳机物流进展'})
        decision = update(batch, record)
        decision['task_version'] = target['version']
        return proposal(decision)
    result = AssociationService(store, 'alice').process(batch, engine(associate))
    assert calls == [1, 2] and result['decisions'][0]['task_id'] == record.task_id


def test_bad_field_does_not_commit_any_of_multi_decision_batch(store):
    batch = batch_for(store, '耳机退款，鞋子查物流')
    bad = new(batch, '鞋子查物流', details={'quantity': 99}, text='鞋子查物流')
    result = AssociationService(store, 'alice').process(batch, engine(
        lambda _: proposal(new(batch, '耳机退款', text='耳机退款'), bad)))
    assert result['clarification'] and TaskRepository(store, 'alice').list() == []


def test_production_model_request_is_one_json_call_without_15s_deadline(store):
    batch = batch_for(store, '好像二百块买的鞋，查下物流')
    seen = []
    def create(**params):
        seen.append(params)
        assert params['timeout'] is None and 'tools' not in params
        assert '一次理解与归属' in params['messages'][0]['content']
        assert 'rewritten_query是本批消息的辅助整理' not in params['messages'][0]['content']
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=proposal(new(batch, '查询鞋子物流，实付金额不确定')).model_dump_json()))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    AssociationService(store, 'alice').process(batch, engine(lambda context: propose(client, 'test', context)))
    assert len(seen) == 1


def test_valid_question_is_required_even_outside_recent_task_scan(store):
    waiting, source = task(store, 's', goal='查红鞋物流', details={'item_name': '红鞋'})
    waiting = ask(store, waiting, source)
    for i in range(4):
        task(store, 's', goal='其他事项'+str(i), details={'item_name': '其他'})
    batch = batch_for(store, '二百左右')
    svc = AssociationService(store, 'alice')
    svc.candidates = CandidateService(store, 'alice', max_candidates=1, scan_limit=2)
    context = svc.snapshot(batch, dialogue=freeze(svc, batch)).context
    assert context.candidates[0]['task_id'] == waiting.task_id
    assert context.candidates[0]['required'] and context.candidates[0]['question']['valid']


def test_context_source_recalls_old_task_without_becoming_explicit_selection(store):
    target, _ = task(store, 'old', goal='天蓝羽绒服换货', details={'item_name': '天蓝羽绒服'})
    message(store, 's', 'alice', '天蓝羽绒服换货继续处理')
    batch = batch_for(store, '换大一码吧')
    svc = AssociationService(store, 'alice')
    context = svc.snapshot(batch, dialogue=freeze(svc, batch)).context
    item = next(c for c in context.candidates if c['task_id'] == target.task_id)
    assert 'context_source' in item['reasons'] and not item['required']
    assert context.retrieval_sources and context.current_messages[0]['content'] == '换大一码吧'


def test_recall_never_crosses_user_or_store_scope(store):
    task(store, 'other', user='bob', goal='红鞋物流', details={'item_name': '红鞋'})
    task(store, 'old', goal='红鞋物流', details={'item_name': '红鞋', 'store_id': 'b'})
    batch = batch_for(store, '红鞋物流')
    svc = AssociationService(store, 'alice', scope=BusinessScope(store_id='a'))
    context = svc.snapshot(batch, dialogue=freeze(svc, batch)).context
    assert context.candidates == []


def test_question_published_after_answer_cannot_consume_short_reply(store):
    target, source = task(store, 's')
    batch = batch_for(store, '是的')
    target = ask(store, target, source)  # Publication follows this batch's user message.
    svc = AssociationService(store, 'alice')
    context = svc.snapshot(batch, dialogue=freeze(svc, batch)).context
    assert not context.candidates[0]['question']['valid']
    result = svc.process(batch, engine(lambda _: proposal(update(batch, target, effect='answer',
        question_id=target.waiting_for['question_id']))))
    assert result['clarification'] and TaskRepository(store, 'alice').get(target.task_id).status == 'waiting_user'


def test_required_candidate_overflow_rejects_guessed_mutation(store):
    for i in range(2):
        target, source = task(store, 's', goal='事项'+str(i))
        ask(store, target, source)
    batch = batch_for(store, '查一下物流')
    svc = AssociationService(store, 'alice')
    svc.candidates = CandidateService(store, 'alice', max_candidates=1, scan_limit=10)
    snapshot = svc.snapshot(batch, dialogue=freeze(svc, batch))
    assert 'required_candidates_exceed_limit' in snapshot.context.gaps
    with pytest.raises(AssociationRejected, match='required_context_incomplete'):
        svc.commit(batch, snapshot, proposal(new(batch)))


def test_combined_worker_does_not_start_prefetch_and_ignores_legacy_batch_limit(store):
    worker = ConversationWorker(store, engine(lambda _: None))
    try:
        assert worker.rewrite_ahead is None
        intake = MessageIntake(store)
        first = intake.receive('s', 'alice', request_id='one', content='查耳机')
        intake.receive('s', 'alice', request_id='two', content='以及鞋子')
        batch = intake.claim('s', 'alice', through_sequence=first['sequence'])
        assert len(batch.messages) == 2
    finally:
        worker.close()


def test_slow_combined_request_renews_lease_and_is_not_cut_at_15_seconds(store, monkeypatch):
    # One real >15s wait on SQLite suffices; PG exercises renewal in the fast variant below.
    if store.dsn.startswith('postgres'):
        pytest.skip('wall-clock >15s smoke is covered once on SQLite')
    batch = batch_for(store, '查询耳机物流')
    renew = MessageIntake.renew
    ticks = []
    def heartbeat(intake, batch, seconds=60):
        ticks.append(time.monotonic())
        return renew(intake, batch, seconds)
    monkeypatch.setattr(MessageIntake, 'renew', heartbeat)
    worker = ConversationWorker(store, engine(lambda context: (time.sleep(15.2), proposal(new(batch)))[1]))
    try:
        # Exercise the production worker wrapper as well as the service guard.
        result = worker._associate(batch)
        assert result['decisions'] and len(ticks) >= 5
    finally:
        worker.close()


def test_heartbeat_failure_ignores_late_model_and_keeps_capacity_until_return():
    calls = BoundedCalls(1)
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    def blocked():
        entered.set()
        try:
            release.wait(3)
            return 'late'
        finally:
            returned.set()
    try:
        with pytest.raises(SupportError, match='lost'):
            calls.run(blocked, None, heartbeat=lambda: (_ for _ in ()).throw(SupportError('lost')),
                      heartbeat_seconds=.02)
        assert entered.is_set()
        with pytest.raises(CallCapacityExceeded):
            calls.run(lambda: 'must not run', .1)
    finally:
        release.set()
    assert returned.wait(2)
    # Wait for the worker's finally clause to release the slot, not just the model return.
    deadline = time.monotonic()+2
    while True:
        try:
            assert calls.run(lambda: 'next', 1) == 'next'
            break
        except CallCapacityExceeded:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.005)


def test_heartbeat_does_not_swallow_provider_timeout():
    calls = BoundedCalls(1)
    def failed():
        raise TimeoutError('provider failed')
    with pytest.raises(TimeoutError, match='provider failed'):
        calls.run(failed, None, heartbeat=lambda: None, heartbeat_seconds=.01)


def test_stopped_worker_cannot_call_model_or_commit(store):
    batch = batch_for(store, '查物流')
    stopped = threading.Event(); stopped.set()
    with pytest.raises(SupportError, match='停止'):
        AssociationService(store, 'alice').process(batch, engine(lambda _: pytest.fail('model called')),
                                                 stop_event=stopped)
    assert TaskRepository(store, 'alice').list() == []


def test_renewal_spans_expiring_leases(store, monkeypatch):
    batch = batch_for(store, '查耳机物流')
    svc = AssociationService(store, 'alice')
    from app.harness.bounded_call import bounded_calls
    original_run, original_renew = bounded_calls.run, svc.intake.renew
    renewals = []
    def renew(batch, seconds=60):
        renewals.append(time.monotonic())
        original_renew(batch, 1)
    monkeypatch.setattr(svc.intake, 'renew', renew)
    monkeypatch.setattr(bounded_calls, 'run', lambda fn, timeout, **kw: original_run(
        fn, timeout, **dict(kw, heartbeat_seconds=.1)))
    result = svc.process(batch, engine(lambda _: (time.sleep(1.3), proposal(new(batch)))[1]))
    assert result['decisions'] and len(renewals) >= 10


@pytest.mark.parametrize('loss', ['handoff', 'new_owner', 'stop'])
def test_control_lost_during_model_never_commits_late_proposal(store, loss):
    batch = batch_for(store, '查耳机物流')
    stopped = threading.Event()
    replacement = []
    def associate(context):
        if loss == 'handoff':
            MessageIntake(store).receive('s', 'alice', request_id='human', content='转人工')
        elif loss == 'new_owner':
            with store.transaction() as tx:
                tx.execute('UPDATE runtime_jobs SET run_deadline=0 WHERE job_id=?', (batch.job_id,))
            replacement.append(MessageIntake(store).claim('s', 'alice'))
        else:
            stopped.set()
        return proposal(new(batch))
    svc = AssociationService(store, 'alice')
    with pytest.raises(SupportError):
        svc.process(batch, engine(associate), stop_event=stopped)
    assert svc.result(batch.job_id) is None and TaskRepository(store, 'alice').list() == []
    assert MessageIntake(store).progress('s', 'alice')['associated_sequence'] == 0
    if replacement:
        recovered = replacement[0]
        assert recovered.owner != batch.owner
        assert svc.process(recovered, engine(lambda _: proposal(new(recovered))))['decisions']


def test_residual_legacy_prefetch_cannot_enter_combined_batch(store, monkeypatch):
    from app.tasks.rewrite_ahead import RewriteAhead, PreparedRewrite
    from concurrent.futures import Future
    batch = batch_for(store, '查耳机物流')
    monkeypatch.setattr(settings, 'association_mode', 'separate')
    ahead = RewriteAhead(store, engine(lambda _: None), capacity=1, batch_size=10)
    try:
        context = CandidateService(store, 'alice').dialogue('s', [m['sequence'] for m in batch.messages])
        future = Future(); future.set_result('不能使用的旧改写')
        ahead.pending['s'] = PreparedRewrite(context, future)
        assert ahead.take(batch) is None and not ahead.pending
        ahead.tick()
        assert not ahead.pending
    finally:
        ahead.close()


def test_history_revoked_during_model_requires_fresh_interpretation(store):
    from app.tasks.provenance import event_ref
    source = message(store, 's', 'alice', '先前说的是红鞋')
    batch = batch_for(store, '查询物流')
    calls = []
    def associate(context):
        calls.append(context)
        if len(calls) == 1:
            assert any(m['sequence'] == source['sequence'] for m in context.recent_messages)
            with store.transaction() as tx:
                tx.execute('INSERT INTO task_invalid_sources VALUES (?,?,?,?)',
                           ('alice', 'event', event_ref('s', source['sequence']), 'correction'))
            return proposal(new(batch, '查询红鞋物流'))
        assert context.retry_feedback == ['context_source_changed']
        assert all(m['sequence'] != source['sequence'] for m in context.recent_messages)
        return proposal(dict(action='clarify', effect='none', sequences=[m['sequence'] for m in batch.messages],
                             clarification='您想查询哪件商品的物流？', evidence=[quote(batch)]))
    result = AssociationService(store, 'alice').process(batch, engine(associate))
    assert len(calls) == 2 and result['rejections'] == ['context_source_changed']
    assert result['clarification'] and TaskRepository(store, 'alice').list() == []
