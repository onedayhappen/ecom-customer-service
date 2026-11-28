# 文件说明：独立进程运行动态开发/共享 holdout，保存用户、Agent、裁判和事实评分。
import argparse
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from app.rsi.run_support import TrackedClient, fingerprint, isolated_configuration, write_json
from app.rsi import dynamic

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--dataset',type=Path,default=ROOT/'rsi/datasets/benchmark/dynamic-v2.json')
    p.add_argument('--split',choices=['dev','holdout'],default='dev')
    p.add_argument('--profiles',default='A')
    p.add_argument('--model');p.add_argument('--user-model');p.add_argument('--judge-model')
    p.add_argument('--out',type=Path,required=True);p.add_argument('--package-root',type=Path)
    p.add_argument('--repetitions',type=int,default=3);p.add_argument('--limit',type=int)
    p.add_argument('--case-ids',default='');p.add_argument('--max-model-calls',type=int,default=600)
    p.add_argument('--deadline-seconds',type=float,default=1800);p.add_argument('--token-limit',type=int)
    p.add_argument('--resume',action='store_true');p.add_argument('--dry-run',action='store_true')
    p.add_argument('--health',action='store_true');p.add_argument('--open-holdout',action='store_true')
    a=p.parse_args(argv)
    profiles=tuple(a.profiles.split(','))
    if not profiles or set(profiles)-{'S','A','B'} or len(set(profiles))!=len(profiles):p.error('profiles must be unique S/A/B')
    if a.repetitions<1 or a.max_model_calls<1 or a.deadline_seconds<=0:p.error('budgets must be positive')
    if a.split=='holdout' and not a.open_holdout and not a.dry_run:p.error('holdout requires explicit --open-holdout after final-package freeze')
    requested=str(a.package_root.resolve()) if a.package_root else None
    active=os.environ.get('RSI_PACKAGE_ROOT')
    if active and (not requested or str(Path(active).resolve())!=requested):p.error('package environment mismatch')
    if requested and not active:
        if not a.package_root.is_dir():p.error('package directory missing')
        return subprocess.call([sys.executable,str(Path(__file__).resolve()),*(argv or sys.argv[1:])],env={**os.environ,'RSI_PACKAGE_ROOT':requested})
    cases=[c for c in json.loads(a.dataset.read_text(encoding='utf-8'))['scenarios'] if c['split']==a.split]
    if a.case_ids:
        ids=set(a.case_ids.split(','));cases=[c for c in cases if c['id'] in ids]
        if ids!={c['id'] for c in cases}:p.error('unknown case ids')
    if a.limit:cases=cases[:a.limit]
    from app.config.settings import settings
    model=a.model or settings.model_name;user=a.user_model or model;judge=a.judge_model or model
    manifest=fingerprint(cases,model=model,transport='api',package_root=a.package_root,repetitions=a.repetitions,user_model=user,judge_model=judge)
    manifest.update(profiles=profiles,profile_digest=__import__('app.evaluation.agent.contracts',fromlist=['digest']).digest(dynamic.PROFILES),
                    max_model_calls=a.max_model_calls,token_limit=a.token_limit,deadline_seconds=a.deadline_seconds)
    # Serialize tuples consistently before strict resume comparison.
    manifest=json.loads(json.dumps(manifest))
    if a.dry_run:print(json.dumps(manifest,ensure_ascii=False,indent=2));return 0
    from app.model_transport import build
    a.out.mkdir(parents=True,exist_ok=True)
    mp=a.out/'manifest.json'
    if mp.exists() and (not a.resume or json.loads(mp.read_text(encoding='utf-8'))!=manifest):p.error('output exists or resume_config_mismatch')
    write_json(mp,manifest)
    previous=json.loads((a.out/'model-calls.json').read_text(encoding='utf-8')) if (a.out/'model-calls.json').exists() else []
    tracked=TrackedClient(build('api',a.out/'requests'),limit=max(0,a.max_model_calls-len(previous)),
                           deadline=min(time.time()+a.deadline_seconds,float(os.environ.get('RSI_EXPERIMENT_DEADLINE','inf'))),token_limit=a.token_limit)
    tracked.tokens=sum((r.get('usage') or {}).get('total_tokens',0) for r in previous)
    results=[]
    if a.resume and (a.out/'report.json').exists():results=json.loads((a.out/'report.json').read_text(encoding='utf-8'))['results']
    keys=[(r['id'],r['user_profile'],r['repetition']) for r in results]
    if len(set(keys))!=len(keys):p.error('duplicate persisted result')
    with tempfile.TemporaryDirectory(prefix='rsi-dynamic-batch-') as tmp,isolated_configuration(tmp):
        if a.health:
            if a.resume and (a.out/'health.json').exists() and json.loads((a.out/'health.json').read_text(encoding='utf-8'))['passed']:
                print('user health reused with matching fingerprint');return 0
            report=dynamic.health(tracked,user)
            write_json(a.out/'health.json',report);write_json(a.out/'model-calls.json',previous+tracked.records)
            print('user health:',report['passed']);return 0 if report['passed'] else 2
        for rep in range(1,a.repetitions+1):
            for case in cases:
                for profile in profiles:
                    key=(case['id'],profile,rep)
                    old=next((r for r in results if (r['id'],r['user_profile'],r['repetition'])==key),None)
                    if old and old['complete']:continue
                    if old and (old.get('attempts',1)>=2 or old['run_validity']!='infrastructure_invalid'):return 2
                    target=a.out/f"{case['id']}-{profile}-{rep}"
                    target.mkdir(parents=True,exist_ok=True)
                    before=len(tracked.records)
                    cap,result=dynamic.run_case(case,client=tracked,user_client=tracked,model=model,user_model=user,
                         judge_client=tracked,judge_model=judge,profile=profile,repetition=rep,
                         persist=lambda cs:write_json(target/'partial.json',[c.model_dump(mode='json') for c in cs]))
                    if any(not r['success'] for r in tracked.records[before:]):
                        result.update(complete=False,run_validity='infrastructure_invalid',passed=False)
                    if tracked.exhausted:result.update(complete=False,run_validity='budget_exhausted',passed=False)
                    result['attempts']=(old or {}).get('attempts',0)+1
                    write_json(target/'capture.json',cap.model_dump(mode='json'))
                    write_json(target/f"attempt-{result['attempts']:02d}.json",dict(capture=cap.model_dump(mode='json'),result=result))
                    results=[r for r in results if (r['id'],r['user_profile'],r['repetition'])!=key]+[result]
                    report=dynamic.summarize(cases,results,profiles,a.repetitions)
                    after=fingerprint(cases,model=model,transport='api',package_root=a.package_root,repetitions=a.repetitions,user_model=user,judge_model=judge)
                    changed=any(after[f]!=manifest[f] for f in ('source_digest','entrypoint_digest','effective_assets_digest','package_digest'))
                    report['source_or_package_changed_during_run']=changed
                    if changed:report['complete']=False
                    report['manifest']=manifest
                    write_json(a.out/'report.json',report);write_json(a.out/'model-calls.json',previous+tracked.records)
                    print(f"{case['id']} {profile} rep={rep} {result['run_validity']} pass={result['passed']}",flush=True)
                    if result['run_validity']!='valid' or changed:return 2
    return 0

if __name__=='__main__':raise SystemExit(main())
