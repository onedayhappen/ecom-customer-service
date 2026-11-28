"""Run real MySQL/local-RAG customer simulations against a selectable model channel.

Run in a dedicated process. Business writes are never enabled. Each case keeps
its actual messages, requests, reads, failure records and independent judge.

The channel is chosen with ``--transport``: ``api`` (a standard OpenAI-compatible
endpoint from settings), ``manual`` (requests recorded to disk, answers supplied
out of band), or ``codex`` (the legacy CLI subprocess). Nothing here requires one
specific executable to be installed.
"""
import argparse
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import sys
from threading import RLock
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]

#: Recorded in every report so a stored run always names its own model channel.
TRANSPORT_LABELS = {
    'api': 'OpenAI-compatible API',
    'manual': 'file-mediated answers',
    'codex': 'Codex CLI / ChatGPT login',
}
sys.path.insert(0,str(ROOT))


@contextmanager
def snapshot_context(store, cleanup_errors):
    connection=store.transaction()
    snapshot_tx=connection.__enter__()
    try:
        yield snapshot_tx
    except BaseException:
        info=sys.exc_info()
        try:
            connection.__exit__(*info)
        except Exception:
            pass
        raise
    else:
        try:
            connection.__exit__(None,None,None)
        except Exception as exc:
            cleanup_errors.append(dict(type=type(exc).__name__,message=str(exc)))


def package_digest():
    """Fingerprint the active RSI package assets; empty object when unset."""
    from app.prompts.loader import package_root
    from app.evaluation.agent.contracts import digest
    root = package_root()
    if root is None:
        return digest({})
    return digest({p.name: digest(p.read_text(encoding='utf-8')) for p in sorted(root.glob('*.txt'))})


@contextmanager
def model_network_guard(api_client, blocked):
    """Only the explicitly configured runner client may send model requests."""
    import httpx

    allowed = getattr(api_client, '_client', None)
    original_send = httpx.Client.send

    def deny(*args, **kwargs):
        blocked.append(True)
        raise RuntimeError('Unconfigured model API access disabled by the eval runner')

    def send(client, *args, **kwargs):
        if client is allowed:
            return original_send(client, *args, **kwargs)
        return deny()

    with ExitStack() as stack:
        for target, replacement in (
            ('openai.OpenAI', deny), ('openai.AsyncOpenAI', deny),
            ('httpx.Client.send', send), ('httpx.AsyncClient.send', deny),
        ):
            stack.enter_context(patch(target, replacement))
        yield


def configure_isolated_environment(transport):
    blanked = ['EMBEDDING_API_KEY','VISION_API_KEY',
        'ORDER_DB_DSN','MEMORY_POSTGRES_DSN','API_SESSION_POSTGRES_DSN','MEMORY_REDIS_URL','API_CONCURRENCY_REDIS_URL']
    if transport != 'api':
        # No hosted endpoint may be reachable on the non-api channels. The api
        # channel must keep DEEPSEEK_API_KEY: ``settings.openai_api_key`` aliases
        # it, so blanking it here would make the api channel unable to start.
        blanked += ['DEEPSEEK_API_KEY','OPENAI_API_KEY']
    os.environ.update({k:'' for k in blanked})
    os.environ.update(ASSOCIATION_MODE='combined',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',
                      OBSERVABILITY_ENABLED='false',AUDIT_ENABLED='false',MCP_ENABLED='false')


def run_one(case, destination, transport='api', *, business_date=None):
    package_before = package_digest()
    from dotenv import dotenv_values
    dsn = dotenv_values(ROOT/'.env').get('ORDER_DB_DSN')
    if not dsn:
        raise ValueError('ORDER_DB_DSN is required for the read-only snapshot')
    configure_isolated_environment(transport)
    from app.config.settings import settings
    from app.data.business_store import BusinessStore
    from app.services.commerce.service import CommerceService
    from app.services.commerce.common import BusinessError, dumps
    from app.evaluation.agent.business import Business
    from app.model_transport import build as build_client
    from app.evaluation.agent.contracts import Captures, digest
    from app.evaluation.agent.customer_scenarios import build_suite, public_view, judge_projection, ReadOnlyCommerce
    from app.evaluation.agent.grading import evaluate, lookup
    from app.evaluation.agent.judge import SemanticJudge
    from app.evaluation.agent.runtime import save_capture
    from app.evaluation.agent.simulation import run_simulation
    from app.evaluation.agent.simulator import UserSimulator
    destination.mkdir(parents=True)
    started = datetime.now(timezone.utc)
    suite = build_suite(case,business_date or started.astimezone().date().isoformat())
    (destination/'suite.json').write_text(suite.model_dump_json(indent=2),encoding='utf-8')
    (destination/'scenario.json').write_text(json.dumps(case,ensure_ascii=False,indent=2),encoding='utf-8')
    # The api and manual channels name the model from settings; only the CLI
    # adapter is pinned to one model.
    model=settings.model_name if transport!='codex' else 'gpt-6.1-sol'
    settings.association_mode='combined'
    settings.embedding_api_key=''
    if transport != 'api':
        settings.openai_api_key=settings.deepseek_api_key=''
        settings.openai_base_url=settings.deepseek_base_url='http://127.0.0.1:9/disabled'
    settings.embedding_provider='local'
    settings.deepseek_model_name=model
    if transport=='api':
        # One client serves agent, simulator and judge: the role only names the
        # call directory, which the api channel does not use.
        agent=build_client('api',destination/'calls','agent')
        user=judge_client=agent
    else:
        agent,user,judge_client=[build_client(transport,destination/'calls',role) for role in ('agent','user','judge')]
    import app.runtime.model_client as shared
    shared._openai_client=agent
    from app.evaluation.agent.run import provenance
    source_before = provenance()['source_digest']
    lock,reads,blocked=RLock(),[],[]
    cleanup_errors=[]
    class FrozenStore:
        @contextmanager
        def transaction(self, *, write=False):
            if write: raise RuntimeError('Business writes disabled')
            with lock: yield tx
    def backend(owner, user=None, scope=None):
        from app.tools.request_context import get_current_user_id
        uid=user or get_current_user_id()
        if uid != case['user_id']: raise BusinessError('not_found','对象不存在')
        real=CommerceService(FrozenStore(),uid,scope=scope,secret=settings.api_jwt_secret)
        def observed(action, arguments, result):
            item=dict(tool=action,user_id=uid,arguments=deepcopy(arguments),result=deepcopy(result))
            with lock:
                reads.append(item)
                (destination/'business_reads.json').write_text(json.dumps(reads,ensure_ascii=False,indent=2),encoding='utf-8')
            owner.journal.add('events',dict(kind='business_read',**item))
        return ReadOnlyCommerce(real,observed)
    original_public=UserSimulator._public
    def visible(sim,journal,store): return public_view(original_public(sim,journal,store))
    with snapshot_context(BusinessStore(dsn),cleanup_errors) as tx:
        orders=[]
        for oid in case.get('order_ids',[]):
            row=tx.one('SELECT user_id,order_id,platform_code,status,created_at,paid_amount FROM orders WHERE order_id=%s',(oid,))
            if not row or row['user_id']!=case['user_id']: raise ValueError('Scenario order ownership mismatch: '+oid)
            orders.append(row)
        products=[]
        for pid in case.get('product_ids',[]):
            row=tx.one('SELECT product_id,name,merchant_id,price,specs FROM products WHERE product_id=%s',(pid,))
            if not row: raise ValueError('Scenario product missing: '+pid)
            products.append(row)
        snapshot=dict(started_at=started.isoformat(),isolation='REPEATABLE READ / READ ONLY',
            orders=orders,products=products,scenario_digest=digest(case),business_time='actual run time; no virtual advancement')
        (destination/'business_snapshot.json').write_text(json.dumps(snapshot,ensure_ascii=False,default=str,indent=2),encoding='utf-8')
        with patch.object(Business,'service',backend),patch.object(UserSimulator,'_public',visible), \
             model_network_guard(agent if transport == 'api' else None, blocked):
            captures=run_simulation(suite.scenarios[0].inputs,client=agent,user_client=user,
                model=model,user_model=model,reviewer_model=model,run_id=uuid4().hex,
                scenario_id=case['id'],source='live_model',
                persist=lambda cs:save_capture(destination/'captures.json',Captures(schema_version=4,captures=cs)))
            cap=captures[0]
            save_capture(destination/'captures.json',Captures(schema_version=4,captures=captures))
            handoff=cap.metadata.get('stop_reason')=='handoff_not_evaluated'
            # Codex handles full multi-session traces; retain all evidence
            # rather than silently truncating a complex customer's history.
            judge=SemanticJudge(judge_client,model,max_context_chars=400000)
            if handoff:
                report=dict(status='handoff_not_evaluated',passed=None,reason='真实人工服务未接入，保留此前证据并继续下一场，不计任务通过。')
            else:
                projected=judge_projection(cap)
                save_capture(destination/'judge_evidence.json',Captures(schema_version=4,captures=[projected]))
                report=evaluate(suite,[projected],1,judge=judge)
                for record in judge.records:
                    for verdict in record.get('results',[]):
                        for cite in verdict['citations']:
                            if cite['index'] is not None:
                                path=[cite['index'],*cite['path']]
                                if lookup(cap.observations[cite['source']],path)!=lookup(projected.observations[cite['source']],path):
                                    raise ValueError('Projected citation differs from raw capture')
                report['status']='pass' if report['results'][0]['passed'] else 'needs_review'
            (destination/'judge.json').write_text(json.dumps(judge.records,ensure_ascii=False,indent=2),encoding='utf-8')
    # A manual run that ran out of answers before the model could speak has no
    # verdict to record. Marking it ``needs_review`` would let it be scored as a
    # policy failure, so the awaiting state is named explicitly.
    if any('AwaitingResponse' in str(item.get('error') or '') for item in report.get('results') or []):
        report['status']='awaiting_answers'
    report.update(case_id=case['id'],termination=cap.termination,simulator_validity=cap.simulator_validity,
        model=model,transport=TRANSPORT_LABELS[transport],deepseek_calls=0,direct_api_attempts=len(blocked),
        association_mode='combined',business_writes=0,scenario_digest=digest(case),
        package_digest=package_before,package_changed_during_run=package_before != package_digest(),
        source_digest=source_before,source_changed_during_run=source_before != provenance()['source_digest'],
        business_date=business_date or started.astimezone().date().isoformat(),
        backend_adapter_revision='read_only_policy_validation_v2',
        capture_writer_revision='serialized_atomic_v2',
        simulator_protocol_repairs=sum('protocol_repair' in a for a in cap.observations['user_actions']),
        limitations=['单次自然交互不代表总体通过率或严格速度对照。','本地现有BGE向量模型与真实政策检索；目录与物流包含明确标记的演示数据。',
                     '只读业务咨询；未评测真实付款、退款到账或人工解决。'])
    if cleanup_errors:
        report.update(status='environment_interrupted',environment_errors=cleanup_errors)
    (destination/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    from collections import Counter
    metrics=dict(models=dict(Counter(r['scene'] for r in cap.observations['models'])),
        tools=dict(Counter(r['tool'] for r in cap.observations['tool_calls'])),
        failed_models=[{k:r.get(k) for k in ('scene','error','seconds')} for r in cap.observations['models'] if r.get('success') is False],
        latency=cap.metadata.get('latency'),sessions=cap.observations['sessions'])
    (destination/'metrics.json').write_text(json.dumps(metrics,ensure_ascii=False,indent=2),encoding='utf-8')
    lines=['# '+case['id']+' '+case['name'],'',f'状态：{report["status"]}；终止：{cap.termination}；模拟有效性：{cap.simulator_validity}。','']
    for e in cap.observations['events']:
        p=e.get('payload',{})
        if e.get('visibility')=='public' and e.get('kind')=='message' and p.get('role') in {'user','assistant'}:
            lines.extend([f'**{e["session_id"]} · {p["role"]}**','',p.get('content',''),''])
    lines.extend(['## 调用统计','','```json',json.dumps(metrics,ensure_ascii=False,indent=2),'```'])
    (destination/'对话与结果.md').write_text('\n'.join(lines),encoding='utf-8')
    return dict(id=case['id'],name=case['name'],status=report['status'],termination=cap.termination,
                simulator_validity=cap.simulator_validity,path=str(destination),models=metrics['models'],tools=metrics['tools'])


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ids',nargs='*')
    parser.add_argument('--output',type=Path)
    parser.add_argument('--list',action='store_true')
    parser.add_argument('--business-date',type=date.fromisoformat,help='Freeze the scenario reference date')
    parser.add_argument('--resume',action='store_true',help='Skip completed attempts of the current scenario definition')
    parser.add_argument('--package-root',type=Path,
        help='RSI 候选包目录；注入 RSI_PACKAGE_ROOT，供本次跑批覆盖提示词与工具描述')
    parser.add_argument('--transport',choices=('api','manual','codex'),default='api',
        help='模型通道；api 走设置里的 OpenAI 兼容端点，manual 落盘待答，codex 为历史 CLI 通道')
    args=parser.parse_args(argv)
    # Must run before any module builds TOOL_DEFINITIONS at import time. Passing
    # the flag overrides an inherited value; omitting it keeps the inherited one.
    if args.package_root is not None:
        package=args.package_root.resolve()
        if not package.is_dir():parser.error('--package-root 必须是已存在的目录：'+str(package))
        os.environ['RSI_PACKAGE_ROOT']=str(package)
    from app.evaluation.agent.customer_scenarios import load_cases
    cases=load_cases()
    if args.ids:
        unknown=set(args.ids)-{c['id'] for c in cases}
        if unknown:parser.error('Unknown cases: '+','.join(sorted(unknown)))
        if len(set(args.ids))!=len(args.ids):parser.error('Duplicate case IDs')
        by_id={c['id']:c for c in cases}
        cases=[by_id[cid] for cid in args.ids]
    if args.list:
        print('\n'.join(c['id']+' '+c['name'] for c in cases));return
    root=(args.output or ROOT/'output'/('customer-scenarios-'+datetime.now().strftime('%Y%m%d-%H%M%S'))).resolve()
    root.mkdir(parents=True,exist_ok=True)
    print('OUTPUT '+str(root),flush=True)
    if os.environ.get('RSI_PACKAGE_ROOT'):
        print('PACKAGE '+os.environ['RSI_PACKAGE_ROOT'],flush=True)
    summary_path=root/'summary.json'
    try:
        results=json.loads(summary_path.read_text(encoding='utf-8')) if args.resume and summary_path.exists() else []
    except (OSError, ValueError):
        results=[]
    configure_isolated_environment(args.transport)
    from app.evaluation.agent.contracts import Captures, digest
    from app.evaluation.agent.run import provenance
    from app.rsi.selection import evaluation_errors, is_invalid
    expected_package=package_digest()
    expected_source=provenance()['source_digest']
    business_date=(args.business_date or date.today()).isoformat()
    if args.transport == 'codex':
        expected_model='gpt-6.1-sol'
    else:
        from app.config.settings import settings
        expected_model=settings.model_name
    environment_failures=0
    for planned in cases:
        # Pick up a reviewed prompt fix before the next case starts; already
        # running attempts retain their own saved scenario definition.
        case=next(c for c in load_cases() if c['id']==planned['id'])
        if args.resume:
            completed=[]
            for path in root.glob(case['id']+'-*/report.json'):
                try:
                    old=json.loads(path.read_text(encoding='utf-8'))
                    if (path.with_name('harness_issue.json').exists() or is_invalid(old) or evaluation_errors(old)
                            or old.get('scenario_digest')!=digest(case)
                            or old.get('package_digest')!=expected_package
                            or old.get('source_digest')!=expected_source
                            or old.get('business_date')!=business_date
                            or old.get('transport')!=TRANSPORT_LABELS[args.transport]
                            or old.get('model')!=expected_model
                            or old.get('status') not in {'pass','needs_review'}):
                        continue
                    captures=Captures.model_validate_json(path.with_name('captures.json').read_text(encoding='utf-8'))
                    if captures.captures and captures.captures[0].run_id == old['results'][0].get('run_id'):
                        completed.append(path)
                except (AttributeError, OSError, ValueError):
                    continue
            if completed:
                print(json.dumps(dict(event='case_already_recorded',id=case['id'])),flush=True)
                continue
        destination=root/(case['id']+'-'+datetime.now().strftime('%H%M%S%f'))
        print(json.dumps(dict(event='case_start',id=case['id']),ensure_ascii=False),flush=True)
        try:
            result=run_one(case,destination,args.transport,business_date=business_date)
        except Exception as exc:
            import traceback
            destination.mkdir(parents=True,exist_ok=True)
            (destination/'error.txt').write_text(traceback.format_exc(),encoding='utf-8')
            result=dict(id=case['id'],status='runner_error',error=type(exc).__name__,path=str(destination))
            from app.evaluation.agent.contracts import digest
            from app.model_transport import AwaitingResponse
            # An unanswered request is not a policy failure: nothing ran, so it
            # must never be counted as a failed attempt.
            if isinstance(exc,AwaitingResponse):
                result['status']='awaiting_answers'
                result['awaiting']=str(exc.response_path)
            elif type(exc).__name__ in {'AuthenticationError','PermissionDeniedError'}:
                # A rejected credential is an environment fault, not a verdict.
                # Naming it keeps the operator from reading a 401 as "the agent
                # did badly" and stops the batch instead of failing every case.
                result['status']='api_auth_failed'
                result['error']='model credential rejected by the endpoint'
            elif type(exc).__name__ in {'OperationalError','InterfaceError','ConnectionError'}:
                result['status']='environment_error'
            captured={}
            try:
                captured=json.loads((destination/'captures.json').read_text(encoding='utf-8'))['captures'][0]
            except (OSError, ValueError, KeyError, IndexError):
                pass
            (destination/'report.json').write_text(json.dumps(dict(result,case_id=case['id'],
                scenario_digest=digest(case),termination=captured.get('termination','not_started'),
                started=captured.get('started',False),simulator_validity=captured.get('simulator_validity')),
                ensure_ascii=False,indent=2),encoding='utf-8')
        results.append(result)
        (root/'summary.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(dict(event='case_finished',**result),ensure_ascii=False),flush=True)
        environment_failures=environment_failures+1 if result['status'] in {'environment_error','environment_interrupted','api_auth_failed'} else 0
        if environment_failures>=2:
            print(json.dumps(dict(event='environment_unavailable',remaining='pending; restore service and use --resume')),flush=True)
            break


if __name__=='__main__':main()
