"""Natural simulator fidelity: separate messages, private facts and session scope."""
import json
from types import SimpleNamespace

import pytest

from app.evaluation.agent.contracts import SessionPlan, UserFact
from app.evaluation.agent.customer_scenarios import load_cases, build_suite
from app.evaluation.agent.sandbox import isolated_store, message
from app.evaluation.agent.simulator import UserSimulator, UserAction, Review, SimulatorInvalid
from tests.test_agent_simulation import dynamic_case, run, UserClient
from tests.test_agent_e2e import ScriptedClient, response


def test_all_25_cases_have_realistic_plans_and_no_private_targets_in_roles():
    cases=load_cases()
    assert len(cases)==25
    assert {c['category'] for c in cases} == {'已有场景','商品咨询','跨店比价','破损售后','库存补货','配送运费'}
    for category in {c['category'] for c in cases}-{'已有场景'}:
        assert sum(c['category']==category for c in cases)==2
    for case in cases:
        suite=build_suite(case,'2026-11-02')
        assert suite.scenarios[0].inputs.simulation.stop_on_handoff
        assert not suite.scenarios[0].inputs.writes
        for phase in suite.scenarios[0].inputs.simulation.phases:
            role=json.dumps(dict(goal=phase.goal,behavior=phase.behavior,facts={k:v.model_dump() for k,v in phase.facts.items()}),ensure_ascii=False)
            assert 'DEMO-' not in role and 'mall_demo_' not in role
            assert not phase.confirmations


class BurstUser(UserClient):
    def create(self,**params):
        result=super().create(**params)
        data=json.loads(result.choices[0].message.content)
        if data.get('action')=='message':
            data['followup_text']='只查物流，先不要退款'
            result.choices[0].message.content=json.dumps(data,ensure_ascii=False)
        return result


class BurstAgent(ScriptedClient):
    def create(self,**params):
        if 'AssociationProposal' in params['messages'][0]['content']:
            data=json.loads(params['messages'][-1]['content'])
            current=data['current_messages']
            assert len(current)==2
            evidence=[dict(session_id=m['session_id'],sequence=m['sequence'],quote=m['content']) for m in current]
            return response(json.dumps(dict(decisions=[dict(action='create',effect='new',goal='查询pdd订单ORD-A物流，不退款',
                sequences=[m['sequence'] for m in current],evidence=evidence,
                details=[dict(field='order_id',value='ORD-A',evidence=evidence[0]),
                         dict(field='platform_code',value='pdd',evidence=evidence[0])])])) )
        return super().create(**params)


def test_two_messages_reach_real_intake_as_one_batch(monkeypatch):
    from app.config.settings import settings
    monkeypatch.setattr(settings,'association_mode','combined')
    case=dynamic_case()
    case.inputs.simulation.phases[0].initial_burst=True
    cap=run(case,user=BurstUser(),client=BurstAgent())[0]
    assert cap.termination=='settled' and cap.simulator_validity=='valid',cap.model_dump()
    sent=[e for e in cap.observations['events'] if e.get('visibility')=='public' and e.get('kind')=='message' and e['payload'].get('role')=='user']
    assert len(sent)==2 and sent[1]['payload']['content']=='只查物流，先不要退款'
    association=[m for m in cap.observations['models'] if m['scene']=='association']
    assert len(association)==1 and len(association[0]['request']['messages'])==2
    assert not cap.observations['writes']


def test_prior_sessions_include_only_actual_same_user_history():
    phase=SessionPlan(id='p',session='later',goal='继续咨询',behavior='自然续问',include_previous_sessions=True)
    with isolated_store(sessions=[('old','alice'),('later','alice'),('other','bob')]) as store:
        message(store,'我刚才问红鞋','old','alice')
        message(store,'不能泄露的其他用户信息','other','bob')
        view=UserSimulator(phase,'alice',SimpleNamespace(model='test'))._public(None,store)
        assert [m['content'] for m in view['previous_sessions']]==['我刚才问红鞋']
        assert not view['messages']


def test_locked_fact_is_not_sent_until_an_actual_assistant_request():
    seen=[]
    phase=SessionPlan(id='p',session='s',goal='查衣服',behavior='核对后再更正',facts={
        'checked':UserFact(value='实际10月22日购买',disclosure='when_asked',unlock_after='核对订单')})
    def generate(system,data,schema,purpose):
        if schema is Review:return Review(status='valid',reason='fixture')
        seen.append(data)
        return UserAction(action='message',text='帮我查衣服',reason='fixture')
    calls=SimpleNamespace(model='test',json=generate)
    with isolated_store(sessions=[('s','alice')]) as store:
        driver=UserSimulator(phase,'alice',calls)
        driver.next_step(None,store)
        assert 'checked' not in seen[0]['facts']
        with store.transaction() as tx:
            c=store._control(tx,'s','alice')
            store._event(tx,c,'message','bot',dict(role='assistant',content='请核对订单日期。'))
        driver.next_step(None,store)
        assert seen[1]['facts']['checked']['value']=='实际10月22日购买'
        assert driver.actions[1]['available_facts']==['checked']


def test_non_message_cannot_smuggle_a_second_message():
    phase=SessionPlan(id='p',session='s',goal='查衣服',behavior='自然提问')
    action=UserAction(action='end',followup_text='偷偷发消息',reason='fixture')
    driver=UserSimulator(phase,'alice',SimpleNamespace(model='test',json=lambda *a:action))
    driver.turns=1
    with isolated_store(sessions=[('s','alice')]) as store,pytest.raises(SimulatorInvalid):
        driver.next_step(None,store)


class HandoffAgent(ScriptedClient):
    def create(self,**params):
        if 'AssociationProposal' in params['messages'][0]['content'] or self.scene in {'query_rewrite','reply_composition'}:
            return super().create(**params)
        return response(calls=[('handoff_to_human',dict(reason='需人工核实'))])


def test_handoff_finishes_without_waiting_or_claiming_task_success():
    from app.evaluation.agent.grading import grade
    case=dynamic_case()
    case.inputs.simulation.stop_on_handoff=True
    user=UserClient()
    cap=run(case,user=user,client=HandoffAgent())[0]
    assert cap.termination=='settled',cap.model_dump()
    assert cap.metadata['stop_reason']=='handoff_not_evaluated'
    assert sum(r.get('tool')=='handoff_to_human' for r in cap.observations['tool_calls'])==1
    assert len(cap.observations['user_actions'])==1
    result=grade(case,cap)
    assert not result['passed']
    assert all(any(c['id']=='external_stage' for c in d['checks']) for d in result['dimensions'].values())


def test_snapshot_cleanup_failure_keeps_evidence_and_original_error():
    from contextlib import contextmanager
    from scripts.run_customer_scenarios import snapshot_context
    @contextmanager
    def transaction():
        try:
            yield 'snapshot'
        finally:
            raise ConnectionError('connection lost on rollback')
    store=SimpleNamespace(transaction=transaction)
    errors=[]
    with snapshot_context(store,errors) as tx:
        assert tx=='snapshot'
        evidence={'saved':True}
    assert evidence['saved'] and errors==[dict(type='ConnectionError',message='connection lost on rollback')]
    with pytest.raises(ValueError,match='original model failure'):
        with snapshot_context(store,errors):
            raise ValueError('original model failure')


def test_aggregate_does_not_count_environment_errors_or_old_prompt_revisions(tmp_path,monkeypatch):
    from app.evaluation.agent import customer_scenarios
    from app.evaluation.agent.contracts import digest
    from scripts.summarize_customer_scenarios import summarize
    cases=[dict(id='X',name='环境中断',category='测试'),dict(id='Y',name='已改提示词',category='测试',revision=2)]
    monkeypatch.setattr(customer_scenarios,'load_cases',lambda:cases)
    for case,status,case_digest in [(cases[0],'environment_interrupted',digest(cases[0])),
                                    (cases[1],'pass',digest(dict(cases[1],revision=1)))]:
        dest=tmp_path/'runs'/(case['id']+'-1');dest.mkdir(parents=True)
        (dest/'report.json').write_text(json.dumps(dict(case_id=case['id'],scenario_digest=case_digest,status=status)),encoding='utf-8')
        (dest/'captures.json').write_text(json.dumps(dict(captures=[dict(started=True,observations={},metadata={})])),encoding='utf-8')
    result=summarize([tmp_path/'runs'],tmp_path/'summary')
    assert result['current_revision_tested']==0
    assert result['status_counts']==dict(environment_interrupted=1,pending_current_revision=1)
    assert len(result['all_attempts'])==2


@pytest.mark.parametrize('final_status',['valid','invalid'])
def test_disclosure_repair_keeps_user_text_and_still_requires_review(final_status):
    from app.evaluation.agent.simulator import Disclosure, DisclosureRepair
    phase=SessionPlan(id='p',session='s',goal='查一口锅退款',behavior='自然提问',repair_disclosures=True,
        facts={'count':UserFact(value='买了两口锅',disclosure='anytime'),
               'refund':UserFact(value='只退了一口',disclosure='anytime')})
    text='两口锅里只退了一口，查下进度'
    reviews=[];repairs=[]
    def generate(system,data,schema,purpose):
        if schema is UserAction:
            return UserAction(action='message',text=text,reason='查进度',
                              disclosures=[Disclosure(fact_id='refund',quote='只退了一口')])
        if schema is DisclosureRepair:
            repairs.append(data)
            return DisclosureRepair(disclosures=[Disclosure(fact_id='count',quote='两口锅'),
                                                  Disclosure(fact_id='refund',quote='只退了一口')])
        reviews.append(data)
        return Review(status='invalid' if len(reviews)==1 else final_status,reason='漏报count' if len(reviews)==1 else '独立复核')
    driver=UserSimulator(phase,'alice',SimpleNamespace(model='user',json=generate))
    with isolated_store(sessions=[('s','alice')]) as store:
        if final_status=='valid':
            assert driver.next_step(None,store).text==text
        else:
            with pytest.raises(SimulatorInvalid):driver.next_step(None,store)
    assert len(repairs)==1 and len(reviews)==2
    record=driver.actions[0]
    assert record['original_action']['text']==record['action']['text']==text
    assert record['original_review']['status']=='invalid'
    assert record['review']['status']==final_status


def test_disclosure_repair_cannot_add_a_locked_fact():
    from app.evaluation.agent.simulator import Disclosure, DisclosureRepair
    phase=SessionPlan(id='p',session='s',goal='查商品',behavior='自然提问',repair_disclosures=True,
        facts={'checked':UserFact(value='核对后蓝色',disclosure='anytime',unlock_after='请核对')})
    def generate(system,data,schema,purpose):
        if schema is UserAction:return UserAction(action='message',text='请查蓝色',reason='fixture')
        if schema is Review:return Review(status='invalid',reason='披露遗漏')
        assert 'checked' not in data['facts']
        return DisclosureRepair(disclosures=[Disclosure(fact_id='checked',quote='蓝色')])
    driver=UserSimulator(phase,'alice',SimpleNamespace(model='user',json=generate))
    with isolated_store(sessions=[('s','alice')]) as store,pytest.raises(SimulatorInvalid,match='Invalid disclosure'):
        driver.next_step(None,store)
    assert driver.actions[0]['protocol_repair']['disclosures']


def test_new_completed_run_is_not_hidden_by_earlier_environment_error(tmp_path,monkeypatch):
    import os
    from app.evaluation.agent import customer_scenarios
    from app.evaluation.agent.contracts import digest
    from scripts.summarize_customer_scenarios import summarize
    case=dict(id='X',name='复测',category='测试')
    monkeypatch.setattr(customer_scenarios,'load_cases',lambda:[case])
    old=tmp_path/'runs'/'X-230000';old.mkdir(parents=True)
    (old/'scenario.json').write_text(json.dumps(case),encoding='utf-8')
    (old/'error.txt').write_text('pymysql.err.OperationalError',encoding='utf-8')
    os.utime(old/'scenario.json',(1000000000,1000000000))
    new=tmp_path/'runs'/'X-233000';new.mkdir()
    (new/'business_snapshot.json').write_text(json.dumps(dict(started_at='2026-11-02T15:30:00+00:00')),encoding='utf-8')
    (new/'report.json').write_text(json.dumps(dict(case_id='X',scenario_digest=digest(case),status='pass',simulator_validity='valid')),encoding='utf-8')
    (new/'captures.json').write_text(json.dumps(dict(captures=[dict(started=True,termination='settled')])),encoding='utf-8')
    result=summarize([tmp_path/'runs'],tmp_path/'summary')
    assert result['current_revision_tested']==1 and result['cases'][0]['status']=='pass'
    assert len(result['all_attempts'])==2
    (new/'captures.json').write_text(json.dumps(dict(captures=[dict(started=True,error='PermissionError')])),encoding='utf-8')
    assert summarize([tmp_path/'runs'],tmp_path/'summary')['current_revision_tested']==0


def test_live_read_adapter_supports_real_policy_snapshot_validation(monkeypatch):
    from contextlib import contextmanager
    from importlib import import_module
    from app.evaluation.agent.customer_scenarios import ReadOnlyCommerce
    from app.tasks.replies import ReplyCoordinator
    from app.services.commerce.common import ref
    @contextmanager
    def transaction(*,write=False):
        if write:raise RuntimeError('Business writes disabled')
        yield 'read-only snapshot'
    checks=[]
    def owned(tx,target):
        assert tx=='read-only snapshot' and target==ref('order','pdd','ORD-A')
        checks.append(target)
        return dict(order_id='ORD-A',user_id='alice')
    real=SimpleNamespace(store=SimpleNamespace(transaction=transaction),owned_order=owned,
                         snapshot=lambda tx,order:'v1',read=lambda name,args:dict(data={},success=True))
    adapter=ReadOnlyCommerce(real,lambda *a:None)
    monkeypatch.setattr(import_module('app.services.commerce'),'service',lambda user,scope:adapter)
    monkeypatch.setattr(import_module('app.rag.service'),'policy_result_current',lambda policy:True)
    coordinator=ReplyCoordinator.__new__(ReplyCoordinator)
    coordinator.user='alice';coordinator.runs=SimpleNamespace(candidates=SimpleNamespace(scope=None))
    result=dict(data=dict(policy_evidence=dict(context=dict(order_id='ORD-A',platform_code='pdd',order_evidence_id='mysql:v1')),rule_checks=[]))
    assert coordinator._new_policy_current(result) and len(checks)==1
    result['data']['policy_evidence']['context']['order_evidence_id']='mysql:stale'
    assert not coordinator._new_policy_current(result)
    assert not hasattr(adapter,'preview') and not hasattr(adapter,'submit')
    with pytest.raises(RuntimeError,match='Unsupported read'):
        adapter.read('prepare_purchase',{})
    with pytest.raises(RuntimeError,match='Business writes disabled'):
        with adapter.store.transaction(write=True):pass


def test_regrade_applies_only_to_matching_frozen_evidence(tmp_path,monkeypatch):
    from app.evaluation.agent import customer_scenarios
    from app.evaluation.agent.contracts import digest
    from scripts.regrade_customer_scenarios import file_hash
    from scripts.summarize_customer_scenarios import summarize
    case=dict(id='X',name='引用修正',category='测试')
    monkeypatch.setattr(customer_scenarios,'load_cases',lambda:[case])
    root=tmp_path/'runs';attempt=root/'X-120000';attempt.mkdir(parents=True)
    original=dict(case_id='X',scenario_digest=digest(case),status='needs_review',simulator_validity='valid')
    (attempt/'report.json').write_text(json.dumps(original),encoding='utf-8')
    (attempt/'captures.json').write_text(json.dumps(dict(captures=[dict(started=True)])),encoding='utf-8')
    (attempt/'suite.json').write_text('{}',encoding='utf-8')
    binding={key:file_hash(attempt/name) for key,name in (
        ('original_report_sha256','report.json'),('capture_sha256','captures.json'),('suite_sha256','suite.json'))}
    (attempt/'report.regraded.json').write_text(json.dumps(dict(original,status='pass',regrade=binding)),encoding='utf-8')
    assert summarize([root],tmp_path/'summary')['cases'][0]['status']=='pass'
    (attempt/'captures.json').write_text(json.dumps(dict(captures=[dict(started=False)])),encoding='utf-8')
    result=summarize([root],tmp_path/'summary')
    assert result['cases'][0]['status']=='needs_review'
    assert result['cases'][0]['latest']['regrade'] is None
    assert json.loads((attempt/'report.json').read_text(encoding='utf-8'))==original
