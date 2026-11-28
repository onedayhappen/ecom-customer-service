"""Freeze raw association input independently of optional model rewriting."""
from copy import deepcopy
import json

from app.runtime.outbox import clock
from app.support.store import SupportError
from app.tasks.repository import TaskRepository


def owned_job(service, tx, batch):
    control = service.store._control(tx, batch.session_id, batch.user_id)
    state = service.intake._state(tx, batch.session_id)
    job = tx.one('SELECT * FROM runtime_jobs WHERE job_id=?', (batch.job_id,))
    if (not job or job['user_id'] != batch.user_id or job['session_id'] != batch.session_id
            or job['kind'] != 'association' or job['status'] != 'running'
            or state['active_job_id'] != batch.job_id or state['lease_owner'] != batch.owner
            or job['run_deadline'] <= clock(tx) or control['mode'] != 'bot'):
        raise SupportError('事项理解批次租约已失效')
    payload = json.loads(job['payload'])
    if (payload['control_version'] != control['control_version']
            or payload['sequences'] != [m['sequence'] for m in batch.messages]):
        raise SupportError('事项理解批次已变化')
    return payload


def mode_for(service, batch):
    with service.store.transaction(read_only=True) as tx:
        row = tx.one('SELECT payload FROM runtime_jobs WHERE job_id=? AND user_id=? AND session_id=?',
                     (batch.job_id, batch.user_id, batch.session_id))
    if row is None:
        raise SupportError('事项归属任务不存在', 404)
    mode = json.loads(row['payload']).get('association_mode', 'separate')
    if mode not in {'separate', 'combined'}:
        raise SupportError('不支持的事项归属模式')
    return mode


def freeze(service, batch):
    """Keep text/history stable on recovery; refresh visual observations with provenance."""
    dialogue = service.candidates.dialogue(batch.session_id, [m['sequence'] for m in batch.messages])
    text_identity = [{k: m[k] for k in ('session_id', 'sequence', 'content')} for m in dialogue.current_messages]
    fingerprint = TaskRepository._fingerprint(text_identity)
    with service.store.transaction() as tx:
        payload = owned_job(service, tx, batch)
        saved = payload.get('association_input')
        if saved is None:
            saved = dict(schema_version=1, fingerprint=fingerprint, scope=vars(dialogue.scope),
                         recent_messages=deepcopy(dialogue.recent_messages), gaps=list(dialogue.gaps))
            payload['association_input'] = saved
            tx.execute('UPDATE runtime_jobs SET payload=? WHERE job_id=?',
                       (json.dumps(payload, ensure_ascii=False), batch.job_id))
        if (saved.get('schema_version') != 1 or saved.get('fingerprint') != fingerprint
                or saved.get('scope') != vars(dialogue.scope)):
            raise SupportError('事项理解输入版本、范围或原话不匹配')
        recent = []
        invalidated = False
        from app.media.context import message_images
        for message in deepcopy(saved['recent_messages']):
            if message['session_id'] != batch.session_id or message['sequence'] >= min(payload['sequences']):
                raise SupportError('事项理解历史范围不匹配')
            row = tx.one("SELECT payload FROM support_events WHERE session_id=? AND sequence=? AND kind='message' AND visibility='public'",
                         (batch.session_id, message['sequence']))
            actual = json.loads(row['payload']) if row else {}
            if (actual.get('content') != message['content'] or actual.get('role') != message['role']
                    or not service.candidates._source_allowed(tx, batch.session_id, message['sequence'])):
                invalidated = True
                continue
            visual = message_images(tx, batch.user_id, batch.session_id, message['sequence'])
            message.pop('visual_context', None)
            if visual:
                message['visual_context'] = visual
            recent.append(message)
        dialogue.recent_messages = recent
        dialogue.gaps = list(saved['gaps'])
        if invalidated:
            dialogue.gaps.append('frozen_history_source_invalidated')
    dialogue.association_mode = 'combined'
    return dialogue
