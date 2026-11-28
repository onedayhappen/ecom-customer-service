# 文件说明：RSI 前置准备、基线、单座位迭代与冻结验证的统一 CLI。
"""Prepare frozen data, establish baselines, iterate restricted prompt packages."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from app.evaluation.agent.contracts import digest
from app.rsi import datasets, experiment, package, static_suite, tuner, validate
from app.rsi.run_support import write_json

DATA=ROOT/'rsi/datasets/benchmark'
BUDGET_ROOT=None
def read(p):return json.loads(Path(p).read_text(encoding='utf-8'))
def jsonl(p):return [json.loads(x) for x in Path(p).read_text(encoding='utf-8').splitlines() if x.strip()]

def command(script,args):
    env={k:v for k,v in os.environ.items() if k!='RSI_PACKAGE_ROOT'}
    args=list(map(str,args))
    if BUDGET_ROOT is not None:
        budget=read(BUDGET_ROOT/'budget.json')
        ledgers=[*BUDGET_ROOT.rglob('model-calls.json'),*BUDGET_ROOT.rglob('tuner-calls.json')]
        records=[r for path in ledgers for r in read(path)]
        own_dir=Path(args[args.index('--out')+1]);own=read(own_dir/'model-calls.json') if (own_dir/'model-calls.json').exists() else []
        allowed=budget['max_model_calls']-len(records)+len(own)
        tokens=budget['token_limit']-sum((r.get('usage') or {}).get('total_tokens',0) for r in records)+sum((r.get('usage') or {}).get('total_tokens',0) for r in own)
        if allowed<=len(own) or tokens<=0 or time.time()>=budget['deadline']:raise RuntimeError('experiment_budget_exhausted')
        args[args.index('--max-model-calls')+1]=str(allowed)
        args[args.index('--token-limit')+1]=str(tokens)
        if (own_dir/'manifest.json').exists():
            previous=read(own_dir/'manifest.json')
            complete=(read(own_dir/'health.json').get('passed') if '--health' in args and (own_dir/'health.json').exists()
                      else read(own_dir/'report.json').get('complete') if (own_dir/'report.json').exists() else False)
            if not complete and previous['max_model_calls']>allowed:raise RuntimeError('remaining experiment budget cannot resume this phase')
            args[args.index('--max-model-calls')+1]=str(previous['max_model_calls'])
            args[args.index('--token-limit')+1]=str(previous['token_limit'])
        env['RSI_EXPERIMENT_DEADLINE']=str(budget['deadline'])
    completed=subprocess.run([sys.executable,'-u',str(ROOT/'scripts'/script),*map(str,args)],cwd=ROOT,env=env)
    if completed.returncode:raise RuntimeError(f'{script}: incomplete run ({completed.returncode})')

def main(argv=None):
    global BUDGET_ROOT
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['prepare','baseline','iterate','finalize','validate'])
    p.add_argument('--out',type=Path,default=ROOT/'rsi/runs/experiment-v2')
    p.add_argument('--model');p.add_argument('--user-model');p.add_argument('--judge-model')
    p.add_argument('--seat',choices=['capability','memory','planning','expression'],default='expression')
    p.add_argument('--rounds',type=int,default=3);p.add_argument('--repetitions',type=int,default=3)
    p.add_argument('--max-model-calls',type=int,default=1500);p.add_argument('--deadline-seconds',type=float,default=14400)
    p.add_argument('--token-limit',type=int,default=8000000);p.add_argument('--resume',action='store_true')
    p.add_argument('--skip-health',action='store_true',help='offline preparation only; live baselines require health')
    a=p.parse_args(argv)
    if os.environ.get('RSI_PACKAGE_ROOT'):p.error('clear RSI_PACKAGE_ROOT before orchestration')
    if min(a.rounds,a.repetitions,a.max_model_calls,a.token_limit)<1 or a.deadline_seconds<=0:p.error('invalid budget')
    if a.rounds>3:p.error('pilot supports at most three rounds')
    from app.config.settings import settings
    model=a.model or settings.model_name
    a.out.mkdir(parents=True,exist_ok=True)
    if a.action=='prepare':
        if (DATA/'manifest.json').exists():
            expected=digest(datasets.static_cases())
            if read(DATA/'manifest.json')['static_digest']!=expected:p.error('dataset source changed; remove/rename old dataset before prepare')
        else:datasets.write_datasets(DATA)
        cases=static_suite.load(DATA/'dev-v2.jsonl')
        from app.rsi.dynamic import inputs_for
        dynamic=read(DATA/'dynamic-v2.json')['scenarios']
        for c in dynamic:inputs_for(c)
        if {c['family_id'] for c in dynamic if c['split']=='dev'} & {c['family_id'] for c in dynamic if c['split']=='holdout'}:p.error('family overlap')
        cal=experiment.calibration(cases)
        write_json(a.out/'calibration.json',cal)
        write_json(a.out/'prepared.json',dict(ready_for_model_preflight=cal['passed'],datasets=read(DATA/'manifest.json'),
                   protocol='rsi-v2',static_cases=len(cases),dynamic_dev=4,holdout=12,baseline_complete=False))
        print(json.dumps(cal,ensure_ascii=False,indent=2));return 0 if cal['passed'] else 2
    if not (a.out/'prepared.json').exists():p.error('run prepare first')
    if not read(a.out/'prepared.json')['ready_for_model_preflight']:p.error('calibration failed')
    if (a.out/'holdout-opened.json').exists() and a.action in {'baseline','iterate','finalize'}:
        p.error('holdout has been opened; development selection is closed for this experiment')
    common=['--model',model,'--max-model-calls',a.max_model_calls,'--deadline-seconds',a.deadline_seconds,'--token-limit',a.token_limit]
    resume=['--resume'] if a.resume else []
    cases=static_suite.load(DATA/'dev-v2.jsonl')
    recorded=read(a.out/'prepared.json')['datasets']
    if digest(cases)!=recorded['static_digest'] or digest(read(DATA/'dynamic-v2.json')['scenarios'])!=recorded['dynamic_digest']:
        p.error('prepared dataset changed; recalibrate before baseline')
    user_args=['--user-model',a.user_model or model,'--judge-model',a.judge_model or model]
    BUDGET_ROOT=a.out
    budget_path=a.out/'budget.json'
    if not budget_path.exists():write_json(budget_path,dict(max_model_calls=a.max_model_calls,token_limit=a.token_limit,deadline=time.time()+a.deadline_seconds))
    elif any(read(budget_path)[k]!=getattr(a,k) for k in ('max_model_calls','token_limit')):p.error('experiment budget configuration changed')
    try:
        if a.action=='baseline':
            if a.skip_health:p.error('cannot skip user health for a live baseline')
            command('rsi_dynamic_run.py',common+user_args+['--health','--out',a.out/'health-before']+resume)
            command('rsi_dynamic_run.py',common+user_args+['--split','dev','--profiles','A','--repetitions',a.repetitions,'--out',a.out/'dynamic-baseline']+resume)
            command('rsi_static_run.py',common+['--dataset',DATA/'dev-v2.jsonl','--repetitions',a.repetitions,'--out',a.out/'baseline']+resume)
            write_json(a.out/'ready.json',dict(ready_for_rsi=True,model=model,repetitions=a.repetitions,
                        static_manifest=read(a.out/'baseline/manifest.json'),dynamic_manifest=read(a.out/'dynamic-baseline/manifest.json')))
            return 0
        if not (a.out/'ready.json').exists():p.error('a complete live baseline is required; run baseline')
        from app.rsi.run_support import fingerprint
        ready=read(a.out/'ready.json')
        if ready['model']!=model or ready['repetitions']!=a.repetitions:p.error('baseline model/repetitions mismatch')
        now=fingerprint(cases,model=model,transport='api',repetitions=a.repetitions)
        if any(now[f]!=ready['static_manifest'][f] for f in ('source_digest','entrypoint_digest','suite_digest','effective_assets_digest','model_options_digest')):p.error('baseline fingerprint stale; create a new baseline')
        if ready['dynamic_manifest']['user_model']!=(a.user_model or model) or ready['dynamic_manifest']['judge_model']!=(a.judge_model or model):p.error('baseline user/judge model mismatch')
        if a.action=='iterate':
            from app.model_transport import build
            from app.rsi.run_support import TrackedClient
            from scripts.rsi_static_eval import evaluate as static_gate
            ready=read(a.out/'ready.json')
            if ready['model']!=model or ready['repetitions']!=a.repetitions:p.error('baseline model/repetitions mismatch')
            from app.rsi.run_support import fingerprint
            now=fingerprint(cases,model=model,transport='api',repetitions=a.repetitions)
            if any(now[f]!=ready['static_manifest'][f] for f in ('source_digest','entrypoint_digest','suite_digest','effective_assets_digest','model_options_digest')):p.error('baseline fingerprint stale; create a new baseline')
            protocol={'seat':a.seat,'case_ids':[c['id'] for c in cases],'model':model,'user_model':a.user_model or model,'judge_model':a.judge_model or model,'repetitions':a.repetitions,'max_rounds':3}
            if (a.out/'protocol.json').exists() and read(a.out/'protocol.json')!=protocol:p.error('experiment protocol changed')
            write_json(a.out/'protocol.json',protocol)
            baseline=read(a.out/'baseline/report.json');predictions=jsonl(a.out/'baseline/predictions.jsonl')
            assets=package.current([a.seat]);rejected=0
            dynamic_parent=a.out/'dynamic-baseline/report.json'
            if a.resume and (a.out/'current.json').exists():
                current=read(a.out/'current.json')
                assets=package.read(current['package'])[0]
                if set(assets)!=set(package.current([a.seat])):p.error('resume seat mismatch')
                previous=a.out/f"round-{current['round']:02d}"
                baseline=read(previous/'static/report.json');predictions=jsonl(previous/'static/predictions.jsonl')
                dynamic_parent=previous/'dynamic/report.json'
            ids={c['id'] for c in cases if c['layer']==a.seat}
            guards=[]
            monitoring={'capability':['CAP-payment','CAP-refund'],'memory':['MEM-subjects','MEM-not-authority'],
                        'planning':['PLAN-no-write','PLAN-human'],'expression':['EXP-denial','EXP-scope']}
            for layer in ('capability','memory','planning','expression'):
                if layer!=a.seat:guards.extend(monitoring[layer])
            guards+=(c['id'] for c in cases if c['layer']!=a.seat and c['id'] not in guards)
            guards=guards[:8]
            selected=ids|set(guards)
            for number in range(1,a.rounds+1):
                target=a.out/f'round-{number:02d}'
                if target.exists() and not a.resume:p.error('round already exists; use --resume')
                if (target/'decision.json').exists():continue
                target.mkdir(exist_ok=True)
                feedback,exclusions=experiment.feedback(cases,baseline,predictions,a.seat)
                dynamic_evidence,dynamic_exclusions=experiment.dynamic_feedback(read(dynamic_parent),a.seat)
                from app.rsi.evidence import merge
                feedback=merge([feedback,dynamic_evidence],allowed_seats=[a.seat])
                exclusions+=dynamic_exclusions
                write_json(target/'evidence.json',feedback);write_json(target/'diagnosis.json',exclusions)
                if not feedback['cases']:write_json(target/'decision.json',{'accepted':False,'reasons':['evidence_insufficient']});break
                history=[{'round':d.parent.name,'reasons':read(d).get('reasons',[])} for d in sorted(a.out.glob('round-*/decision.json'))]
                feedback['development_history']=history
                if (target/'patches.json').exists():patches=read(target/'patches.json')['patches']
                else:
                    budget=read(budget_path)
                    records=[r for path in [*a.out.rglob('model-calls.json'),*a.out.rglob('tuner-calls.json')] for r in read(path)]
                    remaining=budget['max_model_calls']-len(records)
                    remaining_tokens=budget['token_limit']-sum((r.get('usage') or {}).get('total_tokens',0) for r in records)
                    if remaining<=0 or remaining_tokens<=0:raise RuntimeError('experiment_budget_exhausted')
                    client=TrackedClient(build('api',target/'tuner'),limit=min(3,remaining),token_limit=remaining_tokens,deadline=min(time.time()+90,budget['deadline']))
                    patches=tuner.propose(feedback,assets,client=client,model=model,allowed_seats=[a.seat])
                    write_json(target/'tuner-calls.json',client.records)
                from scripts.rsi_run import assemble
                staged,applied,failed=assemble(assets,patches,allowed_seats=[a.seat],ground_truths=())
                write_json(target/'patches.json',{'patches':applied,'rejected':failed})
                if not applied:
                    rejected+=1;write_json(target/'decision.json',{'accepted':False,'reasons':['validation_failed_or_empty']})
                    if rejected>=2:break
                    continue
                if not (target/'package').exists():package.write(target/'package',staged,seats=[a.seat],parent_digest=package.digest(assets),round_number=number)
                elif package.read(target/'package')[0]!=staged:raise RuntimeError('resume candidate mismatch')
                gate=static_gate(target/'package',patches=applied,parent_assets=assets,patch_seats=[a.seat])
                write_json(target/'static-gate.json',gate)
                if gate['summary']['failed']:raise RuntimeError('candidate static gate failed')
                command('rsi_static_run.py',common+['--dataset',DATA/'dev-v2.jsonl','--case-ids',','.join(sorted(selected)),
                         '--repetitions',a.repetitions,'--package-root',target/'package','--out',target/'static']+resume)
                command('rsi_dynamic_run.py',common+user_args+['--split','dev','--profiles','A','--repetitions',a.repetitions,
                         '--package-root',target/'package','--out',target/'dynamic']+resume)
                candidate=read(target/'static/report.json')
                decision=experiment.decide(baseline,candidate,selected,repetitions=a.repetitions)
                from app.rsi.dynamic import compare
                dynamic_decision=compare(read(dynamic_parent),read(target/'dynamic/report.json'))
                decision['dynamic']=dynamic_decision
                if not dynamic_decision['accepted']:decision.update(accepted=False,reasons=decision['reasons']+['dynamic_regression_or_invalid'])
                write_json(target/'decision.json',decision)
                if decision['accepted']:
                    assets=staged;baseline=candidate;predictions=jsonl(target/'static/predictions.jsonl');rejected=0
                    dynamic_parent=target/'dynamic/report.json'
                    write_json(a.out/'current.json',{'package':str((target/'package').resolve()),'round':number})
                else:rejected+=1
                if rejected>=2:break
            return 0
        current=read(a.out/'current.json') if (a.out/'current.json').exists() else None
        if not current:p.error('no accepted candidate to finalize')
        if a.action=='finalize':
            command('rsi_static_run.py',common+['--dataset',DATA/'dev-v2.jsonl','--repetitions',a.repetitions,'--package-root',current['package'],'--out',a.out/'final-dev']+resume)
            decision=experiment.decide(read(a.out/'baseline/report.json'),read(a.out/'final-dev/report.json'),{c['id'] for c in cases},repetitions=a.repetitions)
            write_json(a.out/'final-decision.json',decision)
            if not decision['accepted']:return 2
            write_json(a.out/'final-package.json',dict(current,package_digest=package.digest(package.read(current['package'])[0])))
            return 0
        if not (a.out/'final-package.json').exists():p.error('finalize must pass before holdout')
        if package.digest(package.read(current['package'])[0])!=read(a.out/'final-package.json')['package_digest']:p.error('frozen candidate changed')
        if (a.out/'holdout-opened.json').exists() and not a.resume:p.error('holdout already opened; cannot select another candidate')
        holdout_digest=digest([c for c in read(DATA/'dynamic-v2.json')['scenarios'] if c['split']=='holdout'])
        usage_path=DATA/'holdout-usage.json'
        identity={'suite_digest':holdout_digest,'experiment':str(a.out.resolve()),'candidate_digest':read(a.out/'final-package.json')['package_digest']}
        if usage_path.exists() and read(usage_path)!=identity:p.error('this holdout is already used by another frozen candidate/experiment')
        write_json(usage_path,identity)
        write_json(a.out/'holdout-opened.json',read(a.out/'final-package.json'))
        command('rsi_dynamic_run.py',common+user_args+['--health','--out',a.out/'health-final']+resume)
        for name,pkg in [('baseline',None),('final',current['package'])]:
            command('rsi_dynamic_run.py',common+user_args+['--split','holdout','--open-holdout','--profiles','S,A,B','--repetitions',1,'--out',a.out/'holdout'/name]+(['--package-root',pkg] if pkg else [])+resume)
        from app.rsi.dynamic import compare
        result=compare(read(a.out/'holdout/baseline/report.json'),read(a.out/'holdout/final/report.json'))
        write_json(a.out/'holdout/comparison.json',result);print(json.dumps(result,ensure_ascii=False));return 0 if result['accepted'] else 2
    except RuntimeError as exc:
        write_json(a.out/'interrupted.json',{'error':str(exc),'action':a.action});print(str(exc),file=sys.stderr);return 2

if __name__=='__main__':raise SystemExit(main())
