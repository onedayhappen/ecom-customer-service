# 文件说明：隔离运行静态题包，严格绑定包/源码/数据指纹，逐条保存并支持重复与续跑。
"""Run frozen static cases; no user simulator or semantic judge is involved."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
from app.rsi import static_suite
from app.rsi.run_support import fingerprint, isolated_configuration, TrackedClient, write_json
from app.evaluation.agent.contracts import digest

DEFAULT_DATASET=ROOT/'rsi/datasets/benchmark/dev-v2.jsonl'
UNRUN_REPLY='暂时无法核实，请稍后重试。'
def _unrun(item):
    return not item.get('tool_calls') and item.get('reply','').strip()==UNRUN_REPLY

def run(cases, out, *, model, transport='api', repetitions=3, resume=False, package_root=None,
        max_model_calls=1000, deadline_seconds=3600, token_limit=None, client=None):
    from app.model_transport import build
    from app.rsi.static_runner import run_case
    out=Path(out); out.mkdir(parents=True,exist_ok=True)
    manifest=fingerprint(cases,model=model,transport=transport,package_root=package_root,repetitions=repetitions)
    manifest.update(max_model_calls=max_model_calls,deadline_seconds=deadline_seconds,token_limit=token_limit)
    path=out/'manifest.json'
    if path.exists():
        if not resume: raise ValueError('output_exists_use_resume_or_new_directory')
        if json.loads(path.read_text(encoding='utf-8'))!=manifest: raise ValueError('resume_config_mismatch')
    write_json(path,manifest)
    known={}
    predictions=out/'predictions.jsonl'
    if predictions.exists():
        for line in predictions.read_text(encoding='utf-8').splitlines():
            if not line.strip():continue
            p=json.loads(line); key=(p['id'],p['repetition'])
            if key in known:raise ValueError('duplicate_prediction_key')
            if key[0] not in {c['id'] for c in cases} or key[1] not in range(1,repetitions+1):raise ValueError('unexpected_prediction_key')
            known[key]=p
    ledger=out/'model-calls.json'
    previous=json.loads(ledger.read_text(encoding='utf-8')) if ledger.exists() else []
    tracked=TrackedClient(client or build(transport,out/'requests'),limit=max(0,max_model_calls-len(previous)),
                          deadline=min(time.time()+deadline_seconds,float(os.environ.get('RSI_EXPERIMENT_DEADLINE','inf'))),token_limit=token_limit)
    tracked.tokens=sum((x.get('usage') or {}).get('total_tokens',0) for x in previous)
    failures=[]
    stopped=False
    with tempfile.TemporaryDirectory(prefix='rsi-static-batch-') as root, isolated_configuration(root):
        for repetition in range(1,repetitions+1):
            for case in cases:
                key=(case['id'],repetition)
                if key in known and known[key].get('run_validity','valid')=='valid':continue
                if key in known and (known[key].get('attempts',1)>=2 or known[key].get('run_validity')!='infrastructure_invalid'):
                    stopped=True;break
                start=time.monotonic(); before=len(tracked.records)
                try:
                    if transport=='manual' and client is None:
                        tracked.client=build(transport,out/'requests'/case['id']/f'rep-{repetition:02d}')
                    item=run_case(case,client=tracked,model=model)
                    item.update(repetition=repetition,run_digest=digest(manifest),seconds=time.monotonic()-start)
                    item['model_records']=tracked.records[before:]
                    item['attempted_tool_calls']=[c.get('function',{}).get('name') for row in tracked.records[before:] for choice in (row.get('response') or {}).get('choices',[]) for c in choice.get('message',{}).get('tool_calls') or []]
                    item['attempts']=(known.get(key) or {}).get('attempts',0)+1
                    item['run_validity']='budget_exhausted' if tracked.exhausted else 'infrastructure_invalid' if any(not c['success'] for c in tracked.records[before:]) else item.get('run_validity','valid')
                    write_json(out/'attempts'/f"{case['id']}-{repetition}-{item['attempts']}.json",item)
                    known[key]=item
                except Exception as exc:
                    failures.append({'id':case['id'],'repetition':repetition,'error':str(exc),'type':type(exc).__name__})
                    write_json(out/'failures.json',failures)
                    stopped=True
                finally:
                    temporary=predictions.with_suffix('.jsonl.tmp')
                    temporary.write_text('\n'.join(json.dumps(p,ensure_ascii=False,default=str) for p in known.values())+'\n',encoding='utf-8')
                    temporary.replace(predictions)
                    write_json(ledger,previous+tracked.records)
                print(f"{case['id']} rep={repetition} completed={key in known}",flush=True)
                if stopped:break
            if stopped:break
    report=static_suite.evaluate(cases,list(known.values()),repetitions=repetitions)
    if repetitions==1:
        for item in report['results']:item['repetition']=1
    after=fingerprint(cases,model=model,transport=transport,package_root=package_root,repetitions=repetitions)
    source_changed=any(after[f]!=manifest[f] for f in ('source_digest','entrypoint_digest'))
    package_changed=any(after[f]!=manifest[f] for f in ('package_digest','effective_assets_digest'))
    report.update(manifest=manifest,failures=failures,model_calls=len(previous+tracked.records),tokens=tracked.tokens,
                  source_changed_during_run=source_changed,package_changed_during_run=package_changed)
    if source_changed or package_changed:report['complete']=False
    write_json(out/'report.json',report)
    return report

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset',type=Path,default=DEFAULT_DATASET)
    parser.add_argument('--out',type=Path,default=ROOT/'rsi/runs/static-v2')
    parser.add_argument('--model')
    parser.add_argument('--transport',choices=['api','manual','codex'],default='api')
    parser.add_argument('--package-root',type=Path)
    parser.add_argument('--repetitions',type=int,default=3)
    parser.add_argument('--case-ids',default='')
    parser.add_argument('--limit',type=int)
    parser.add_argument('--max-model-calls',type=int,default=1000)
    parser.add_argument('--deadline-seconds',type=float,default=3600)
    parser.add_argument('--token-limit',type=int)
    parser.add_argument('--resume',action='store_true')
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args(argv)
    if args.repetitions<1 or args.max_model_calls<1 or args.deadline_seconds<=0:parser.error('budgets must be positive')
    requested=str(args.package_root.resolve()) if args.package_root else None
    active=os.environ.get('RSI_PACKAGE_ROOT')
    if active and (not requested or str(Path(active).resolve())!=requested):parser.error('RSI_PACKAGE_ROOT disagrees with requested package')
    if requested and not active:
        if not args.package_root.is_dir():parser.error('package directory missing')
        return subprocess.call([sys.executable,str(Path(__file__).resolve()),*(argv or sys.argv[1:])],env={**os.environ,'RSI_PACKAGE_ROOT':requested})
    cases=static_suite.load(args.dataset)
    if args.case_ids:
        ids=set(args.case_ids.split(',')); cases=[c for c in cases if c['id'] in ids]
        if {c['id'] for c in cases}!=ids:parser.error('unknown case id')
    if args.limit:cases=cases[:args.limit]
    if not cases:parser.error('empty case selection')
    from app.config.settings import settings
    model=args.model or settings.model_name
    if args.dry_run:
        print(json.dumps(fingerprint(cases,model=model,transport=args.transport,package_root=args.package_root,repetitions=args.repetitions),ensure_ascii=False,indent=2))
        print('dry-run: no model call');return 0
    try:
        report=run(cases,args.out,model=model,transport=args.transport,repetitions=args.repetitions,resume=args.resume,
                   package_root=args.package_root,max_model_calls=args.max_model_calls,
                   deadline_seconds=args.deadline_seconds,token_limit=args.token_limit)
    except ValueError as exc:parser.error(str(exc))
    print(json.dumps({k:report[k] for k in ('total','passed','complete','model_calls')},ensure_ascii=False))
    return 0 if report['complete'] else 2

if __name__=='__main__':raise SystemExit(main())
