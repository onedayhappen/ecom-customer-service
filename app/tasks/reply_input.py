"""Lossless sharing of repeated reply evidence; publication keeps raw inputs."""
from collections import Counter
from copy import deepcopy
import json


def _key(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def natural_reply_input(context):
    """Share identical bodies/quality, without truncating business conditions.

    References are model-input metadata only. Claims, validation, ownership and
    the publication fingerprint always use the original immutable context.
    """
    data=deepcopy(context)
    for matter in data['matters']:
        receipts=matter.get('receipts',[])
        receipt_ids={r['event_id'] for r in receipts}
        qualities=[]
        for claim in matter.get('claims',[]):
            if claim['evidence_id'] in receipt_ids:
                claim.pop('text',None)
                claim.pop('selection_hint',None)
            if 'quality' in claim:
                quality=claim.pop('quality')
                if quality not in qualities:
                    qualities.append(quality)
                claim['quality_ref']=qualities.index(quality)
        if qualities:
            matter['qualities']=qualities
        bodies=[r['result']['data'] for r in receipts
                if isinstance(r.get('result'),dict) and 'data' in r['result']]
        counts=Counter(_key(body) for body in bodies)
        shared={}
        for receipt in receipts:
            # These are execution fences, retained on the server. They are not
            # business facts and cannot authorize assertions in a model reply.
            for field in ('controls','provenance','object','observed_epoch'):
                receipt.pop(field,None)
            result=receipt.get('result',{})
            if not isinstance(result,dict) or 'data' not in result or 'data_ref' in result:
                continue
            key=_key(result['data'])
            if counts[key]>1 and len(key)>256:
                if key not in shared:
                    shared[key]='data'+str(len(shared))
                    matter.setdefault('receipt_data',{})[shared[key]]=result['data']
                result['data_ref']=shared[key]
                result.pop('data')
    return data
