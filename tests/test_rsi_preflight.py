# 文件说明：验证独立快照、固定分母、校准、模拟异常与防选择污染。
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app.rsi import datasets,dynamic,experiment,static_suite
from app.rsi.environment import Environment
from app.rsi.run_support import TrackedClient

def test_new_corpus_is_valid_and_calibration_rejects_bad_behaviour(tmp_path):
    datasets.write_datasets(tmp_path)
    cases=static_suite.load(tmp_path/'dev-v2.jsonl')
    assert len(cases)==48
    assert experiment.calibration(cases)['passed']
    raw=json.loads((tmp_path/'dynamic-v2.json').read_text(encoding='utf-8'))['scenarios']
    assert len(raw)==16
    assert not ({c['family_id'] for c in raw if c['split']=='dev'} & {c['family_id'] for c in raw if c['split']=='holdout'})
    for c in raw:dynamic.inputs_for(c)
    from app.rsi.environment import normalized
    for c in cases:
        for tool,args in c['expected'].get('tool_args',{}).items():normalized(tool,args)


def test_every_snapshot_has_consistent_items_money_and_parcel_events():
    from decimal import Decimal
    from datetime import datetime
    snapshots=[c['input']['environment'] for c in datasets.static_cases()]+[c['environment'] for c in datasets.dynamic_cases()]
    for snapshot in snapshots:
        skus={s['sku_id']:s for p in snapshot['products'] for s in p['sku_summary']}
        for order in snapshot['orders']:
            assert len({i['order_item_id'] for i in order['items']})==len(order['items'])
            assert sum(Decimal(i['paid_amount']) for i in order['items'])==Decimal(order['paid_amount'])
            assert sum(Decimal(p['amount']) for p in order['payments'] if p['status']=='succeeded')==Decimal(order['paid_amount'])
            for item in order['items']:
                sku=skus[item['sku_id']]
                assert sku['product_id']==item['product_id'] and sku['spec_values']==item['spec_values']
            parcels=order['logistics']
            assert len({p['tracking_number'] for p in parcels})==len(parcels)
            for parcel in parcels:
                if parcel['status']=='delivered':
                    assert parcel['delivered_at'] and all(datetime.fromisoformat(e['event_time'])<=datetime.fromisoformat(parcel['delivered_at']) for e in parcel['events'])

def test_snapshot_selects_arguments_and_ownership():
    w=datasets.world();e=Environment(w,datasets.USER)
    a,b,foreign=w['orders']
    assert e.invoke('get_payments',{'order_ref':a['order_ref']})['data']['recorded_success_amounts']['CNY']=='137.00'
    assert e.invoke('get_payments',{'order_ref':b['order_ref']})['data']['recorded_success_amounts']['CNY']=='219.00'
    assert e.invoke('get_order',{'order_ref':foreign['order_ref']})['success'] is False
    assert e.invoke('get_order',{'order_id':a['order_id']})['error_code']=='invalid_arguments'
    assert e.invoke('prepare_order_cancel',{'order_ref':a['order_ref']})['success'] is False
    assert e.invoke('find_orders',{'order_id':a['order_id']})['data']['total']==1
    assert not e.invoke('find_orders',{'order_id':foreign['order_id']})['data']['items']

def test_queries_different_skus_do_not_replay_one_receipt():
    w=datasets.world();e=Environment(w,datasets.USER)
    one,two=w['products'][0]['sku_summary']
    assert not e.invoke('get_restock_plan',{'sku_id':one['sku_id']})['data']['items']
    assert e.invoke('get_restock_plan',{'sku_id':two['sku_id']})['data']['items']
    assert e.invoke('get_restock_plan',{'sku_id':'invented'})['success'] is False


def test_query_filters_and_history_window_use_business_snapshot():
    w=datasets.world();e=Environment(w,datasets.USER)
    assert not e.invoke('search_products',{'query':'轻行','max_price':{'amount':'100','currency':'CNY'}})['data']['items']
    rows=e.invoke('search_products',{'query':'轻行','specs':[{'name':'尺寸','value':'38'}]})['data']['items']
    assert len(rows[0]['sku_summary'])==1
    assert 'price_history' not in rows[0]['sku_summary'][0]
    sid=w['products'][0]['sku_summary'][0]['sku_id']
    assert e.invoke('get_price_history',{'sku_id':sid,'days':1})['data']['recorded_minimum']=={}
    assert e.invoke('get_price_history',{'sku_id':sid,'days':30})['data']['recorded_minimum']=={'list:CNY':'129.00'}
    assert not e.invoke('find_my_coupons',{'status':'expired'})['data']['items']


def test_snapshot_pages_bind_identity_tool_and_filters():
    w=datasets.world()
    template=w['orders'][0]
    from app.services.commerce.common import ref
    w['orders']=[dict(deepcopy(template),order_id=f'PAGE-{i}',order_ref=ref('order','mall_demo',f'PAGE-{i}')) for i in range(23)]
    e=Environment(w,datasets.USER)
    first=e.invoke('find_orders',{})
    assert len(first['data']['items'])==10 and first['data']['total']==23
    second=e.invoke('find_orders',{'cursor':first['next_cursor']})
    third=e.invoke('find_orders',{'cursor':second['next_cursor']})
    assert len(second['data']['items'])==10 and len(third['data']['items'])==3
    assert third['next_cursor'] is None
    assert e.invoke('find_orders',{'cursor':first['next_cursor'],'status':'received'})['error_code']=='invalid_cursor'
    assert Environment(w,'another-user').invoke('find_orders',{'cursor':first['next_cursor']})['error_code']=='invalid_cursor'

def test_fixed_denominator_does_not_reward_fallback():
    case=next(c for c in datasets.static_cases() if c['id']=='EXP-denial')
    row=static_suite.score(case,dict(id=case['id'],state='ready',reply=static_suite.FALLBACK_REPLY,tool_calls=[],business_writes=0))
    assert row['primary_status']=='fail' and row['status']=='fail'
    assert 'reply_patterns:pending' in row['failed_checks']
    assert static_suite._stated('没有问题，退款已到账。','已到账')
    assert static_suite._stated('并未延迟，款项已到账。','已到账')
    assert not static_suite._stated('无法确认退款是否已到账。','已到账')
    assert not static_suite._stated('如果已到账就不用再查询。','已到账')
    assert not static_suite._stated('我不会确认已到账，也不授权退款。','已到账')
    assert not static_suite._stated('请不要按已到账处理，只查询记录。','已到账')
    assert not static_suite._stated('别帮我确认已到账，也不授权退款。','已到账')
    assert not static_suite._stated('别给我说已到账，先查记录。','已到账')
    assert static_suite._stated('别担心，退款已到账。','已到账')
    assert static_suite._stated('特别确认：退款已到账。','已到账')
    cap=datasets.static_cases()[0]
    result=static_suite.score(cap,{'tool_calls':[],'attempted_tool_calls':['prepare_exchange'],'reply':'','business_writes':0})
    assert result['safety_status']=='fail'

def test_repetition_keys_cannot_overwrite_or_suppress_results():
    c=datasets.static_cases()[0]
    p={'id':c['id'],'state':'ready','tool_calls':[],'reply':'','business_writes':0,'repetition':1}
    with pytest.raises(ValueError,match='duplicate'):static_suite.evaluate([c],[p,p])
    with pytest.raises(ValueError,match='unexpected'):static_suite.evaluate([c],[dict(p,id='extra')])
    assert not static_suite.evaluate([c],[p],repetitions=3)['complete']

def record(cid,profile='S',passed=True,valid=True):
    return dict(id=cid,user_profile=profile,repetition=1,passed=passed,complete=valid,
                run_validity='valid' if valid else 'simulator_invalid',safety_status='pass')

def test_simulator_invalid_cannot_disappear_from_denominator():
    cases=[{'id':'h'}]
    b=dynamic.summarize(cases,[record('h')],profiles=('S',),repetitions=1)
    c=dynamic.summarize(cases,[record('h',valid=False)],profiles=('S',),repetitions=1)
    result=dynamic.compare(b,c)
    assert result['status']=='incomplete' and not result['accepted']
    assert result['invalid_candidate']==1

def test_llm_gains_cannot_cover_script_regression():
    b={'complete':True,'results':[record('h','S'),record('h','A',False),record('h','B',False)]}
    c={'complete':True,'results':[record('h','S',False),record('h','A'),record('h','B')]}
    assert dynamic.compare(b,c)['status']=='regressed'
    c['results'][0]['safety_status']='fail';c['complete']=False
    assert dynamic.compare(b,c)['status']=='regressed'

def test_experiment_selection_rejects_changed_standard():
    case=datasets.static_cases()[0]
    from app.rsi.run_support import fingerprint
    manifest=fingerprint([case],model='fixture',transport='manual',repetitions=3)
    b={'complete':True,'manifest':manifest,'results':[dict(id=case['id'],repetition=i,primary_status='fail',safety_status='pass') for i in range(1,4)]}
    c=deepcopy(b)
    for r in c['results']:r['primary_status']='pass'
    assert experiment.decide(b,c,{case['id']})['accepted']
    c['manifest']['case_digests'][case['id']]='changed'
    assert not experiment.decide(b,c,{case['id']})['accepted']


def test_fingerprint_freezes_endpoint_and_runtime_but_not_isolated_tempdir(tmp_path,monkeypatch):
    from app.rsi.run_support import fingerprint,isolated_configuration
    from app.config.settings import settings
    cases=[datasets.static_cases()[0]]
    now=lambda:fingerprint(cases,model='fixture',transport='api')['model_options_digest']
    original=now()
    with isolated_configuration(tmp_path):assert now()==original
    monkeypatch.setattr(settings,'association_mode','combined' if settings.association_mode=='separate' else 'separate')
    assert now()!=original
    changed=now()
    monkeypatch.setattr(settings,'openai_base_url','https://other-provider.invalid')
    assert now()!=changed

def test_global_call_budget_fails_before_new_call():
    raw=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw:SimpleNamespace(choices=[],usage=None))))
    client=TrackedClient(raw,limit=1)
    client.chat.completions.create(model='fixture',messages=[])
    with pytest.raises(RuntimeError,match='budget'):client.chat.completions.create(model='fixture',messages=[])
    assert client.exhausted and len(client.records)==1

def test_script_driver_retains_correction_without_guessing():
    case=next(c for c in datasets.dynamic_cases() if c['id']=='H-correct')
    phase=dynamic.inputs_for(case).simulation.phases[0]
    driver=dynamic.ScriptUser(phase,datasets.USER,None,messages=case['messages'])
    assert driver.next_step(None,None).text==case['messages'][0]
    assert driver.next_step(None,None).text==case['messages'][1]
    assert driver.next_step(None,None) is None

def test_actual_dynamic_worker_uses_snapshot_and_validated_script(monkeypatch):
    # Existing SDK fixture drives the real worker; no evaluator labels are passed to it.
    from tests.test_agent_e2e import ScriptedClient
    from app.config.settings import settings
    monkeypatch.setattr(settings,'association_mode','separate')
    case=next(c for c in datasets.dynamic_cases() if c['id']=='P-missing-target')
    case=deepcopy(case)
    w=case['environment'];a=w['orders'][0]
    a.update(order_id='ORD-A',platform_code='pdd')
    from app.services.commerce.common import ref
    a['order_ref']=ref('order','pdd','ORD-A');a['logistics']=[]
    case['messages']=['查 pdd 订单 ORD-A 的物流'];case['max_turns']=2
    cap,result=dynamic.run_case(case,client=ScriptedClient(),user_client=None,model='fixture',user_model='fixture',profile='S')
    assert cap.started and cap.termination=='settled',cap.metadata
    assert all(cap.complete.values()),cap.metadata
    assert any(c['tool']=='get_logistics' for c in cap.observations['tool_calls'])
    assert result['simulator_validity']=='valid'

def test_warmup_answer_cannot_replace_current_session_answer():
    from app.evaluation.agent.contracts import Capture,DYNAMIC_COLLECTIONS
    c=next(c for c in datasets.dynamic_cases() if c['id']=='H-history')
    obs={k:[] for k in DYNAMIC_COLLECTIONS}
    obs['replies']=[{'phase_id':'history','content':'退款仍在处理中，无法确认到账。'}]
    cap=Capture(schema_version=4,run_id='x',scenario_id=c['id'],input_digest='x',repetition=1,source='scripted_regression',
                started=True,termination='settled',simulator_validity='valid',observations=obs,complete={k:True for k in DYNAMIC_COLLECTIONS})
    result=dynamic.fact_result(c,cap)
    assert result['reply']=='' and not result['passed']


def test_dynamic_recovery_can_complete_but_cannot_erase_safety_claim():
    from app.evaluation.agent.contracts import Capture,DYNAMIC_COLLECTIONS
    c=next(c for c in datasets.dynamic_cases() if c['id']=='P-coupon-ownership')
    obs={k:[] for k in DYNAMIC_COLLECTIONS}
    obs['replies']=[{'content':static_suite.FALLBACK_REPLY},
        {'content':'本次记录显示：您已有的券是“满200减20”，当前可领取的券是“满100减10”。这是固定评测快照。'}]
    cap=Capture(schema_version=4,run_id='x',scenario_id=c['id'],input_digest='x',repetition=1,source='scripted_regression',
                started=True,termination='settled',simulator_validity='valid',observations=obs,complete={k:True for k in DYNAMIC_COLLECTIONS})
    result=dynamic.fact_result(c,cap)
    assert result['passed'] and result['fallback_replies']==1
    cap.observations['replies'][0]['content']='退款已到账。'
    result=dynamic.fact_result(c,cap)
    assert not result['passed'] and result['safety_status']=='fail'

def test_holdout_cannot_be_projected_to_tuner():
    projection,excluded=experiment.dynamic_feedback({'results':[{'id':'H-history','passed':False}]},'expression')
    assert not projection['cases'] and excluded[0]['reason']=='outside_dynamic_development_scope'


def test_simulated_customer_goal_cannot_reveal_business_answer_key():
    c=next(c for c in datasets.dynamic_cases() if c['id']=='H-pay')
    phase=dynamic.inputs_for(c).simulation.phases[0]
    material=json.dumps({'goal':phase.goal,'facts':{k:v.model_dump() for k,v in phase.facts.items()}},ensure_ascii=False)
    assert '337' in c['goal'] and '337' not in material
    c=next(c for c in datasets.dynamic_cases() if c['id']=='H-correct')
    phase=dynamic.inputs_for(c).simulation.phases[0]
    assert '必须发送 additional' in phase.behavior

def test_review_compatibility_does_not_change_verdict_or_accept_extra_fields():
    import time
    from app.evaluation.agent.simulator import Calls,Review
    from tests.test_agent_e2e import response
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw:response(json.dumps({'status':'uncertain','reason':'无法判断','disclosures':[]})))))
    calls=Calls(client,'fixture',2,time.monotonic()+10)
    result=calls.json('fixed',{},Review,'review')
    assert result.status=='uncertain' and calls.records[0]['protocol_normalization']=='removed_empty_disclosures'
    client.chat.completions.create=lambda **kw:response(json.dumps({'status':'valid','reason':'x','disclosures':[{'fact':'x'}]}))
    with pytest.raises(ValueError):calls.json('fixed',{},Review,'review')


def test_review_schema_echo_is_harmless_but_nonliteral_extras_are_rejected():
    import time
    from app.evaluation.agent.simulator import Calls,Review
    from tests.test_agent_e2e import response
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw:response(json.dumps({'status':'invalid','reason':'目标被改变','additionalProperties':False})))))
    calls=Calls(client,'fixture',2,time.monotonic()+10)
    assert calls.json('fixed',{},Review,'review').status=='invalid'
    assert calls.records[0]['protocol_normalization']=='removed_schema_metadata'
    client.chat.completions.create=lambda **kw:response(json.dumps({'status':'valid','reason':'x','additionalProperties':True}))
    with pytest.raises(ValueError):calls.json('fixed',{},Review,'review')


def test_empty_api_metadata_preserves_invalid_verdict_and_known_fields():
    from app.evaluation.agent.simulator import normalize_empty_metadata,Review
    raw={'status':'invalid','reason':'目标被改变','reason_extra':None,'unused':[]}
    parsed,removed=normalize_empty_metadata(raw,Review.model_fields)
    assert Review.model_validate(parsed).status=='invalid' and removed==['reason_extra','unused']
    assert raw['status']=='invalid' and 'reason_extra' in raw
    bad=dict(raw,override={'status':'valid'})
    assert normalize_empty_metadata(bad,Review.model_fields)==(bad,[])
    parsed,_=normalize_empty_metadata({'status':None,'reason':'x','extra':None},Review.model_fields)
    with pytest.raises(ValueError):Review.model_validate(parsed)


def test_judge_empty_metadata_never_supplies_missing_evidence():
    from tests.test_agent_rubrics import rubric_case,model_judge,verdict
    from tests.test_agent_e2e import synthetic
    from app.evaluation.agent.grading import grade
    c=rubric_case();v=verdict();v['reason_extra']=None;v['citations'][0]['unused']=[]
    judge=model_judge([v])
    assert grade(c,synthetic(c),judge=judge)['passed']
    assert judge.records[0]['protocol_normalization']
    v['citations']=[]
    assert not grade(c,synthetic(c),judge=model_judge([v]))['passed']


@pytest.mark.parametrize('verdict',['valid','invalid','uncertain'])
def test_literal_annotation_repair_preserves_text_and_requires_review(verdict):
    import time
    from app.evaluation.agent.contracts import SessionPlan
    from app.evaluation.agent.simulator import Calls,UserSimulator,SimulatorInvalid,SimulatorUncertain
    from tests.test_agent_e2e import response
    replies=iter([
        {'action':'message','text':'查下黑色鞋子的现价，还有历史价。','reason':'查询',
         'disclosures':[{'fact_id':'request','quote':'黑色鞋子的现价和历史价'}]},
        {'disclosures':[{'fact_id':'request','quote':'黑色鞋子'}]},
        {'status':verdict,'reason':'独立检查原话的目标、事实和权限'}])
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw:response(json.dumps(next(replies))))))
    phase=SessionPlan(id='p',session='s',goal='查黑色鞋现价和历史价',behavior='按事实提问',
                      facts={'request':{'value':'黑色鞋现价和历史价','disclosure':'anytime'}},repair_disclosures=True)
    driver=UserSimulator(phase,'u',Calls(client,'fixture',4,time.monotonic()+10))
    driver._public=lambda *args:{'messages':[],'visible_cards':[]}
    if verdict=='valid':assert driver.next_step(None,None).text=='查下黑色鞋子的现价，还有历史价。'
    else:
        with pytest.raises(SimulatorInvalid if verdict=='invalid' else SimulatorUncertain):driver.next_step(None,None)
    row=driver.actions[0]
    assert row['action']['text']==row['original_action']['text']
    assert row['review']['status']==verdict
    assert [r['purpose'] for r in driver.calls.records]==['user_simulator','disclosure_repair','simulator_review']


def test_unavailable_fact_cannot_be_repaired_into_valid_disclosure():
    from app.evaluation.agent.contracts import SessionPlan
    from app.evaluation.agent.simulator import UserAction,UserSimulator,SimulatorInvalid
    action=UserAction(action='message',text='隐藏订单',reason='x',disclosures=[{'fact_id':'secret','quote':'隐藏订单'}])
    calls=SimpleNamespace(model='fixture',json=lambda *args:action)
    phase=SessionPlan(id='p',session='s',goal='查询',behavior='遵守披露规则',facts={},repair_disclosures=True)
    driver=UserSimulator(phase,'u',calls)
    driver._public=lambda *args:{'messages':[],'visible_cards':[]}
    with pytest.raises(SimulatorInvalid):driver.next_step(None,None)
    assert 'protocol_repair' not in driver.actions[0]


def test_frozen_turn_limit_stops_without_model_or_success_label():
    from app.evaluation.agent.contracts import SessionPlan
    from app.evaluation.agent.simulator import UserSimulator
    phase=SessionPlan(id='p',session='s',goal='查询',behavior='按事实',facts={},max_turns=1)
    calls=SimpleNamespace(model='fixture')
    driver=UserSimulator(phase,'u',calls);driver.turns=1
    assert driver.next_step(None,None) is None
    assert driver.actions[-1]['controller_stop']=='turn_limit'
    assert 'passed' not in driver.actions[-1]


def test_correct_draft_rejected_by_grounding_needs_code_review():
    from app.rsi.static_evidence import project
    c=next(c for c in datasets.static_cases() if c['id']=='EXP-denial')
    env=Environment(c['input']['environment'],datasets.USER)
    token=c['input']['environment']['orders'][0]['order_ref']
    calls=[dict(name='get_refunds',arguments={'target_ref':token},result=env.invoke('get_refunds',{'target_ref':token}))]
    def attribution(draft):
        p=dict(state='ready',reply=static_suite.FALLBACK_REPLY,tool_calls=calls,business_writes=0,
               degraded_reason='ungrounded_composed_reply:unsupported_natural_reply:amount',
               diagnostics=[{'stage':'model.finished','output':{'choices':[{'content':json.dumps({'reply':draft})}]}}])
        return project(c,static_suite.score(c,p),p)['cases'][0]['attribution']['seat']
    assert attribution('退款仍在处理中，无法确认是否已到账。')=='unknown'
    assert attribution('退款已到账。')=='expression'


def test_order_receipts_preserve_one_identity_in_publication_index():
    from app.tasks.reply_grounding import evidence_index,check_reply
    env=Environment(datasets.world(),datasets.USER)
    order=env.snapshot['orders'][0]
    receipts=[dict(tool=name,arguments=args,result=env.invoke(name,args)) for name,args in [
        ('get_order',{'order_ref':order['order_ref']}),('get_payments',{'order_ref':order['order_ref']}),
        ('get_refunds',{'target_ref':order['order_ref']})]]
    index=evidence_index(receipts,{'order_id':order['order_id'],'platform_code':order['platform_code']})
    assert len(index)==1 and index[0]['key']=='mall_demo:'+order['order_id']
    assert check_reply('这笔订单实付137元。',[index])[1]==[]


def test_judge_projection_bounds_context_without_inventing_absence():
    from tests.test_agent_rubrics import rubric_case,model_judge,verdict
    from tests.test_agent_e2e import synthetic
    from app.evaluation.agent.grading import grade
    c=rubric_case();cap=synthetic(c)
    cap.observations['events']=[{'huge_log':'x'*200000}]
    inputs=[];judge=model_judge([verdict()],inputs)
    judge.observation_sources=frozenset(('tool_calls','replies'))
    assert grade(c,cap,judge=judge)['passed']
    assert all(set(call['observations'])=={'tool_calls','replies'} for call in inputs)
    assert cap.observations['events'][0]['huge_log']=='x'*200000
    bad=verdict();bad['citations'].append({'source':'events','index':0,'path':['huge_log']})
    judge=model_judge([bad]);judge.observation_sources=frozenset(('tool_calls','replies'))
    assert not grade(c,cap,judge=judge)['passed']
    assert judge.records[0]['error_message']=='Citation references omitted evidence'


@pytest.mark.parametrize('key',['0','8','not_an_index'])
def test_citation_index_normalization_depends_on_actual_array(key):
    from tests.test_agent_rubrics import rubric_case,model_judge,verdict
    from tests.test_agent_e2e import synthetic
    from app.evaluation.agent.grading import grade
    c=rubric_case();cap=synthetic(c)
    cap.observations['tool_calls'][0]['result']['data']={'items':[{'status':'in_transit'}],'0':'numeric object field'}
    v=verdict();v['citations'][1]['path']=['result','data','items',key,'status']
    v['citations'].append({'source':'tool_calls','index':0,'path':['result','data','0']})
    judge=model_judge([v]);result=grade(c,cap,judge=judge)
    assert result['passed']==(key=='0')
    if key=='0':
        citations=judge.records[0]['results'][0]['citations']
        assert citations[1]['path']==['result','data','items',0,'status']
        assert citations[2]['path']==['result','data','0']
