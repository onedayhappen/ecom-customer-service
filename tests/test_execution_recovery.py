"""Real task execution: valid reads survive interruption and exact reuse."""
import json
import pytest

from app.services.commerce.common import ref
from app.tasks.execution_models import TaskExecutionInput,ExecutionBudget
from app.tasks.execution_store import TaskRuns
from app.tasks.replies import ReplyCoordinator
from tests.test_task_execution import Client,response,request,engine,local_budgets
from tests.test_task_candidates import task
from tests.test_message_association import store
from tests.test_task_storage import empty_store,message
from tests.test_natural_reply import Model
from app.agents.reply_composition import compose


ARGS={'order_ref':ref('order','shop','ORD-A')}
READY=json.dumps(dict(status='ready',missing_information=None,candidate_refs=[]))
ORDER=dict(success=True,data=dict(order_id='ORD-A',platform_code='shop',status='shipped',currency='CNY'))


def client():
    return Client(response(calls=[('get_order',ARGS)]),response(READY))


def test_empty_ready_gets_one_bounded_protocol_correction_before_read(store):
    record,source=task(store,'s',goal='查询订单物流')
    model=Client(response(READY),response(calls=[('get_order',ARGS)]),response(READY))
    calls=[]
    result=engine(model).execute_task(store,'alice',request(record,source),tools=lambda *args:calls.append(args) or ORDER)
    assert result['state']=='ready' and result['evidence_ids']
    assert result['model_calls']==3 and len(calls)==1
    assert '交接无效' in str(model.requests[1]['messages'])
    assert ExecutionBudget().call_seconds is None
    assert model.requests[0]['timeout']>15


def test_repeated_empty_ready_stops_without_inventing_evidence(store):
    record,source=task(store,'s',goal='查询订单物流')
    model=Client(response(READY),response(READY))
    result=engine(model).execute_task(store,'alice',request(record,source))
    assert result['state']=='deferred' and result['reason']=='ready_without_evidence'
    assert result['model_calls']==2 and result['evidence_ids']==[]


def test_completed_read_survives_later_protocol_failure_and_is_publishable(store):
    record,source=task(store,'s',goal='查询订单物流')
    model=Client(response(calls=[('get_order',ARGS)]),response('{"status":"invalid"}'))
    result=engine(model).execute_task(store,'alice',request(record,source),tools=lambda *args:ORDER)
    assert result['state']=='deferred' and result['reason']=='execution_unavailable'
    assert result['error_type']=='ValidationError' and len(result['evidence_ids'])==1
    reply_model=Model('订单记录显示已发货。')
    reply=ReplyCoordinator(store,'alice',composer=lambda ctx:compose(reply_model,'test',ctx)).publish('s')
    assert reply['content']=='订单记录显示已发货。'
    assert reply['evidence_ids']==result['evidence_ids']


def test_read_timeout_retains_earlier_receipt_and_specific_reason(store):
    record,source=task(store,'s',goal='查询订单物流')
    model=Client(response(calls=[('get_order',ARGS)]),response(calls=[('get_logistics',{'target_ref':ARGS['order_ref']})]))
    def tools(name,args):
        if name=='get_logistics':raise TimeoutError('fixture')
        return ORDER
    result=engine(model).execute_task(store,'alice',request(record,source),tools=tools)
    assert result['reason']=='tool_timeout' and len(result['evidence_ids'])==1


def test_exact_fresh_read_is_reused_but_expired_and_refresh_requests_requery(store):
    from app.tasks.repository import TaskRepository
    record,source=task(store,'s',goal='查询订单物流')
    calls=[]
    tools=lambda *args:calls.append(args) or ORDER
    first=engine(client()).execute_task(store,'alice',request(record,source),tools=tools)
    second=engine(client()).execute_task(store,'alice',request(record,source),tools=tools)
    assert len(calls)==1 and first['evidence_ids']==second['evidence_ids']
    assert not TaskRuns(store,'bob').evidence(record)
    fresh_source=message(store,'s','alice','请刷新订单物流')
    current=TaskRepository(store,'alice').update(record.task_id,'s',expected_version=record.version,
        change_id='refresh',source=fresh_source,patch={'goal':'请刷新订单物流'})
    engine(client()).execute_task(store,'alice',request(current,fresh_source),tools=tools)
    assert len(calls)==2
    # Move the saved evidence outside its live TTL, without changing its content.
    with store.transaction() as tx:
        rows=tx.all("SELECT sequence,payload FROM support_events WHERE kind='task_tool_result'")
        for row in rows:
            p=json.loads(row['payload']);p['observed_epoch']=0
            tx.execute('UPDATE support_events SET payload=? WHERE session_id=? AND sequence=?',
                       (json.dumps(p),'s',row['sequence']))
    assert not TaskRuns(store,'alice').evidence(current)


def test_near_expiry_read_is_refreshed_without_another_model_call(store,monkeypatch):
    import app.tasks.execution as execution
    actual_clock=execution.clock
    monkeypatch.setattr(execution,'clock',lambda tx:actual_clock(tx)+40)
    record,source=task(store,'s',goal='查询订单物流')
    model=client();calls=[]
    def tools(*args):
        calls.append(args)
        r=json.loads(json.dumps(ORDER))
        r['data']['status']='paid' if len(calls)==1 else 'shipped'
        return r
    result=engine(model).execute_task(store,'alice',request(record,source),tools=tools)
    assert len(model.requests)==2 and len(calls)==2
    assert len(result['evidence_ids'])==1
    current=TaskRuns(store,'alice').evidence(record)
    assert len(current)==1 and current[0]['result']['data']['status']=='shipped'


def test_later_failed_read_cannot_reuse_earlier_success(store):
    record,source=task(store,'s',goal='查询订单物流')
    # A second explicit read in a separate execution bypasses local ReAct cache.
    engine(client()).execute_task(store,'alice',request(record,source),tools=lambda *args:ORDER)
    fresh_source=message(store,'s','alice','请刷新订单物流')
    from app.tasks.repository import TaskRepository
    record=TaskRepository(store,'alice').update(record.task_id,'s',expected_version=record.version,
        change_id='failure-refresh',source=fresh_source,patch={'goal':'请刷新订单物流'})
    engine(client()).execute_task(store,'alice',request(record,fresh_source),
        tools=lambda *args:dict(success=False,error_code='not_found'))
    assert not TaskRuns(store,'alice').evidence(record)
    assert TaskRuns(store,'alice').order_lookup_history(record)


@pytest.mark.parametrize('text,accepted',[
    ('本次订单查询未取得可用结果，当前状态还需核实。',True),
    ('订单已发货。',False),
    ('订单实付88元。',False),
])
def test_failed_read_can_explain_failure_but_not_authorize_business_facts(store,text,accepted):
    from app.tasks.natural_reply import UNAVAILABLE_REPLY
    record,source=task(store,'s',goal='查询订单物流')
    result=engine(client()).execute_task(store,'alice',request(record,source),
        tools=lambda *args:dict(success=False,error_code='business_rejection',error={'code':'not_found'},
                               data={'order_id':'ORD-A','status':'shipped','paid_amount':'88'}))
    model=Model(text)
    reply=ReplyCoordinator(store,'alice',composer=lambda ctx:compose(model,'test',ctx)).publish('s')
    assert (reply['content']==text) is accepted
    if not accepted:assert reply['content']==UNAVAILABLE_REPLY
    assert len(model.requests)==1


def test_newer_execution_supersedes_an_unpublished_older_result(store):
    record,source=task(store,'s',goal='查询现在的订单物流')
    calls=[]
    def tools(*args):
        calls.append(args);r=json.loads(json.dumps(ORDER))
        r['data']['status']='paid' if len(calls)==1 else 'shipped'
        return r
    first_req=request(record,source)
    engine(client()).execute_task(store,'alice',first_req,tools=tools)
    second_req=request(record,source)
    second=engine(client()).execute_task(store,'alice',second_req,tools=tools)
    assert len(calls)==2
    model=Model('订单记录显示已发货。')
    reply=ReplyCoordinator(store,'alice',composer=lambda ctx:compose(model,'test',ctx)).publish('s')
    assert reply['content']=='订单记录显示已发货。'
    assert reply['result_ids']==['job:'+second_req['job_id']]
    assert reply['evidence_ids']==second['evidence_ids']
