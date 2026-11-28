"""Reuse only already-fenced, unexpired exact read receipts inside a task."""
import json
import re


EXCLUDED={'search_knowledge','search_policies','recall_user_memory','read_task_context','save_task_progress'}
REFRESH=re.compile(r'刷新|重新(?:查|核实|核对)|再(?:查|核实|核对)|重查|最新|实时|现在|刚刚|刚才.*(?:变|改)')


def reusable_read(name,arguments,receipts,dialogue,source=None):
    # This helper does not establish validity itself. Call only with the output
    # of TaskRuns.evidence, not an arbitrary persisted event or model argument.
    if name in EXCLUDED:
        return None
    users=[m for m in dialogue if m.get('role')=='user']
    if source and (not users or users[-1].get('session_id')!=source.get('session_id')
                   or users[-1].get('sequence')!=source.get('sequence')):
        return None
    if users and REFRESH.search(str(users[-1].get('content',''))):
        return None
    wanted=json.dumps(arguments,sort_keys=True,ensure_ascii=False)
    for receipt in reversed(receipts):
        if (receipt.get('tool')==name and not receipt.get('late')
                and receipt.get('result',{}).get('success') is True
                and json.dumps(receipt.get('arguments'),sort_keys=True,ensure_ascii=False)==wanted):
            return receipt
    return None
