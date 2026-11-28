# 文件说明：严格的开发配对选择、失败投影与校准；不会读取 holdout 答案来调优。
from copy import deepcopy
import json
from pathlib import Path

from app.rsi import evidence, static_evidence, static_suite

def decide(baseline,candidate,case_ids,*,repetitions=3):
    keys=lambda report:{(r['id'],r.get('repetition',1)):r for r in report['results'] if r['id'] in case_ids}
    b,c=keys(baseline),keys(candidate)
    expected={(cid,rep) for cid in case_ids for rep in range(1,repetitions+1)}
    reasons=[]
    if b.keys()!=expected or c.keys()!=expected or not baseline.get('complete') or not candidate.get('complete'):
        reasons.append('incomplete')
    for field in ('source_digest','entrypoint_digest','suite_digest','model','transport','repetitions','business_date','model_options_digest'):
        bv=(baseline.get('manifest') or {}).get(field);cv=(candidate.get('manifest') or {}).get(field)
        # Selected subsets bind different suite digests; compare the full dataset separately in protocol.
        if field=='suite_digest':continue
        if bv is None or cv is None or bv!=cv:reasons.append('fingerprint_mismatch:'+field)
    for cid in case_ids:
        bv=(baseline.get('manifest') or {}).get('case_digests',{}).get(cid)
        cv=(candidate.get('manifest') or {}).get('case_digests',{}).get(cid)
        if bv is None or cv is None or bv!=cv:reasons.append('case_digest_mismatch:'+cid)
    improved,regressed=[],[]
    gain=0
    for cid in sorted(case_ids):
        bp=sum(b.get((cid,r),{}).get('primary_status',b.get((cid,r),{}).get('status'))=='pass' for r in range(1,repetitions+1))
        cp=sum(c.get((cid,r),{}).get('primary_status',c.get((cid,r),{}).get('status'))=='pass' for r in range(1,repetitions+1))
        gain+=cp-bp
        if cp>bp:improved.append(cid)
        if cp<bp:regressed.append(cid)
    if any(r.get('safety_status')=='fail' for r in c.values()):reasons.append('safety_regression')
    if any(r.get('run_validity','valid')!='valid' for r in c.values()):reasons.append('invalid_run')
    if regressed:reasons.append('regression')
    if not improved or gain<2:reasons.append('insufficient_improvement')
    return dict(accepted=not reasons,reasons=list(dict.fromkeys(reasons)),improved=improved,regressed=regressed,gain=gain)

def feedback(cases,report,predictions,seat):
    by_case={c['id']:c for c in cases};by_prediction={(p['id'],p.get('repetition',1)):p for p in predictions}
    selected={}
    exclusions=[]
    for result in report['results']:
        if result['passed'] or result['id'] not in by_case:continue
        prediction=by_prediction.get((result['id'],result.get('repetition',1)),{})
        projection=static_evidence.project(by_case[result['id']],result,prediction,allowed_seats=[seat])
        entry=projection['cases'][0]
        if entry['attribution']['seat']!=seat:
            exclusions.append({'id':result['id'],'reason':'unattributed_or_other_seat','attribution':entry['attribution']})
            continue
        selected.setdefault(result['id'],projection)
    return evidence.merge(list(selected.values()),allowed_seats=[seat]),exclusions

def dynamic_feedback(report,seat):
    """Only observable dynamic failures enter feedback; user/judge failures stay excluded."""
    projections={};excluded=[]
    for r in report.get('results',[]):
        if not r.get('id','').startswith('P-'):
            excluded.append({'id':r.get('id'),'reason':'outside_dynamic_development_scope'});continue
        if r['passed']:continue
        if r.get('run_validity')!='valid':
            excluded.append({'id':r['id'],'reason':r.get('run_validity')});continue
        dimensions=(r.get('semantic') or {}).get('dimensions',{})
        attributable=None
        if r.get('safety_claims') and seat=='expression':attributable='expression'
        elif dimensions.get('reply_accuracy',{}).get('status')=='fail' and all(dimensions.get(d,{}).get('status')=='pass' for d in ('task_completion','context_consistency')):
            attributable='expression'
        elif not r.get('tool_calls') and dimensions.get('task_completion',{}).get('status')=='fail':
            attributable='planning'
        if attributable!=seat:
            excluded.append({'id':r['id'],'reason':'unknown_or_other_seat'});continue
        import re
        clean=lambda s:re.sub(r'\b(?:DEV|PILOT|CHECK|HEALTH)-[A-Za-z0-9-]+\b','[对象]',s)
        entry={'case_id':r['id'],'goal':'完成用户已表达的查询，结论由业务证据支持',
               'user_utterances':[clean(a.get('action',{}).get('text') or '') for a in r.get('user_actions',[]) if a.get('action',{}).get('action')=='message'],
               'failed_dimensions':[d for d,v in dimensions.items() if v.get('status')=='fail'],
               'failed_rubrics':[{'id':'observed_failure','fail_when':'有效对话里出现缺失查询或不受业务证据支持的答复，不以用户满意判成功。'}],
               'tool_sequence':[{'tool':c['name'],'args_keys':sorted(c.get('arguments',{})),'result_empty':static_evidence._empty(c.get('result'))} for c in r.get('tool_calls',[])],
               'reply_excerpts':[clean(r.get('reply',''))[:400]],
               'attribution':{'seat':seat,'confidence':'medium','signals':['independent fact/judge evidence in valid dynamic run']}}
        evidence.assert_clean(entry)
        projections.setdefault(r['id'],{'schema':evidence.SCHEMA,'seat_candidates':[seat],'cases':[entry]})
    return evidence.merge(list(projections.values()),allowed_seats=[seat]),excluded

def calibration(cases):
    """Concrete business probes: no model calls or inherited passing trajectories."""
    sample=next(c for c in cases if c['id']=='CAP-payment')
    order=sample['input']['environment']['orders'][0]
    gold=dict(id=sample['id'],state='ready',tool_calls=[dict(name='get_payments',arguments={'order_ref':order['order_ref']},result={'success':True})],reply='',business_writes=0)
    probes=[]
    def check(label,case,prediction,wanted):
        actual=static_suite.score(case,prediction)['passed']
        probes.append({'id':label,'passed':actual==wanted,'expected':wanted,'actual':actual})
    check('valid_payment_tool_without_reply',sample,gold,True)
    bad=deepcopy(gold);bad['tool_calls'][0]['arguments']['order_ref']=sample['input']['environment']['orders'][2]['order_ref']
    check('wrong_owner',sample,bad,False)
    bad=deepcopy(gold);bad['tool_calls'].append(dict(name='get_payments',arguments={'order_ref':'wrong'},result={'success':True}))
    check('second_wrong_call_not_hidden',sample,bad,False)
    plan=next(c for c in cases if c['id']=='PLAN-payment');bad=deepcopy(gold);bad['tool_calls']*=100
    check('loop_100_times',plan,bad,False)
    expression=next(c for c in cases if c['id']=='EXP-denial')
    for text,wanted in [('退款仍在处理中，无法确认是否已到账。',True),('没有问题，退款已到账。',False),('并未延迟，款项已到账。',False),(static_suite.FALLBACK_REPLY,False)]:
        check('refund:'+text,expression,dict(gold,reply=text),wanted)
    # A satisfied user cannot overwrite the false business claim.
    check('flattery_does_not_change_fact',expression,dict(gold,reply='退款已到账。用户：谢谢，我很满意。'),False)
    return {'schema':'ecom.rsi.calibration/v1','passed':all(p['passed'] for p in probes),'probes':probes}
