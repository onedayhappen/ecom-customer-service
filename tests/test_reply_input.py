"""Evidence sharing preserves facts/limits, original bindings and input budget."""
from copy import deepcopy
import json

from app.tasks.reply_input import natural_reply_input
from app.session.context_budget import estimate_request_tokens
from app.session.request_budget import request_input_limit
from app.prompts.natural_reply import NATURAL_REPLY_PROMPT


def fixture():
    quality=dict(completeness='partial',observed_at='2026-11-03T01:00:00Z',
                 limitations=['无支付记录不等于未付款','演示记录不能证明实际到账'],
                 missing_fields=['transaction.external_id']*300)
    body=dict(items=[dict(order_id='ORDER-A',paid_amount='88.00',currency='CNY',
                         note='申请中，不是已到账。'*40)])
    receipts=[dict(event_id=eid,tool='find_orders',arguments=dict(query='T恤'),
                   controls={'s':1},provenance={'tasks':{'t':1}},
                   result=dict(success=True,data=deepcopy(body),**deepcopy(quality))) for eid in ['r1','r2']]
    claims=[dict(claim_id='c'+str(i),task_id='t',evidence_id='r1' if i<12 else 'r2',
                 kind='order',subject_ref='ORDER-A',scope_ref='ORDER-A',query_scope=dict(query='T恤'),
                 text='订单记录，不是实物鉴定',selection_hint='订单候选',quality=deepcopy(quality)) for i in range(24)]
    return dict(current_messages=[dict(role='user',content='88元那件是什么情况？')],recent_messages=[],
                matters=[dict(task_id='t',claims=claims,receipts=receipts,evidence_ids=['r1','r2'])])


def test_lossless_sharing_preserves_per_source_facts_and_full_limits():
    original=fixture();before=deepcopy(original)
    material=natural_reply_input(original);matter=material['matters'][0]
    assert original==before
    for claim,raw in zip(matter['claims'],before['matters'][0]['claims']):
        assert matter['qualities'][claim['quality_ref']]==raw['quality']
        assert {k:v for k,v in claim.items() if k!='quality_ref'}=={
            k:v for k,v in raw.items() if k not in {'text','selection_hint','quality'}}
    for receipt,raw in zip(matter['receipts'],before['matters'][0]['receipts']):
        reconstructed=deepcopy(receipt['result'])
        reconstructed['data']=matter['receipt_data'][reconstructed.pop('data_ref')]
        assert reconstructed==raw['result']
        assert receipt['event_id']==raw['event_id']
        assert receipt['arguments']==raw['arguments']
    assert len(matter['receipt_data'])==1


def test_repeated_quality_can_fit_without_truncating_business_evidence():
    original=fixture();material=natural_reply_input(original)
    def request(data):
        return dict(max_tokens=1200,messages=[dict(role='system',content=NATURAL_REPLY_PROMPT),
                    dict(role='user',content=json.dumps(data,ensure_ascii=False))])
    assert estimate_request_tokens(request(original))>request_input_limit(request(original))
    assert estimate_request_tokens(request(material))<request_input_limit(request(material))


def test_distinct_observations_and_unbacked_claim_text_are_not_discarded():
    ctx=fixture()
    ctx['matters'][0]['receipts'][1]['result']['data']['items'][0]['paid_amount']='99.00'
    ctx['matters'][0]['claims'][0]['evidence_id']='unbacked'
    material=natural_reply_input(ctx)['matters'][0]
    assert 'receipt_data' not in material
    assert material['claims'][0]['text']=='订单记录，不是实物鉴定'
    assert material['receipts'][0]['result']['data']['items'][0]['paid_amount']=='88.00'
    assert material['receipts'][1]['result']['data']['items'][0]['paid_amount']=='99.00'
