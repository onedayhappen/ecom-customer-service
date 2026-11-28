"""Exercise the new orchestration with fixed evaluator results, without API calls."""
import json
from pathlib import Path

from app.rsi import datasets,dynamic
from app.rsi.run_support import fingerprint,write_json
from app.evaluation.agent.contracts import digest
from scripts import rsi_experiment as cli
from tests.test_rsi_static_eval import patch


def test_prepare_baseline_candidate_and_freeze_use_same_protocol(tmp_path,monkeypatch):
    data=tmp_path/'data';out=tmp_path/'experiment'
    monkeypatch.setattr(cli,'DATA',data)
    assert cli.main(['prepare','--out',str(out)])==0
    commands=[]
    def evaluator(script,args):
        args=list(map(str,args));commands.append((script,args))
        value=lambda flag:args[args.index(flag)+1]
        target=Path(value('--out'));model=value('--model')
        candidate='--package-root' in args
        if '--health' in args:
            write_json(target/'health.json',{'passed':True});return
        if script=='rsi_static_run.py':
            cases=cli.static_suite.load(data/'dev-v2.jsonl')
            if '--case-ids' in args:cases=[c for c in cases if c['id'] in value('--case-ids').split(',')]
            manifest=fingerprint(cases,model=model,transport='api',repetitions=3)
            results=[dict(id=c['id'],repetition=rep,passed=candidate or c['id']!='PLAN-payment',
                primary_status='pass' if candidate or c['id']!='PLAN-payment' else 'fail',safety_status='pass')
                for c in cases for rep in range(1,4)]
            write_json(target/'manifest.json',manifest)
            write_json(target/'report.json',dict(complete=True,manifest=manifest,results=results))
            (target/'predictions.jsonl').write_text('\n'.join(json.dumps(dict(id=r['id'],repetition=r['repetition'])) for r in results),encoding='utf-8')
        else:
            cases=[c for c in datasets.dynamic_cases() if c['split']=='dev']
            manifest=fingerprint(cases,model=model,transport='api',repetitions=3,user_model=model,judge_model=model)
            manifest.update(profiles=['A'],profile_digest=digest(dynamic.PROFILES))
            results=[dict(id=c['id'],user_profile='A',repetition=rep,passed=True,
                safety_status='pass',run_validity='valid',complete=True) for c in cases for rep in range(1,4)]
            write_json(target/'manifest.json',manifest)
            write_json(target/'report.json',dict(complete=True,manifest=manifest,results=results))
    monkeypatch.setattr(cli,'command',evaluator)
    common=['--out',str(out),'--model','fixture','--seat','planning']
    assert cli.main(['baseline',*common])==0
    assert cli.read(out/'ready.json')['ready_for_rsi']
    ev={'schema':'ecom.rsi.evidence/v1','seat_candidates':['planning'],'cases':[{
        'case_id':'PLAN-payment','goal':'核实订单支付记录','user_utterances':['查询支付记录'],
        'failed_dimensions':['task_completion'],'failed_rubrics':[{'id':'no_answer','fail_when':'未完成查询'}],
        'tool_sequence':[],'reply_excerpts':[],'attribution':{'seat':'planning','confidence':'medium','signals':['未完成查询']}}]}
    monkeypatch.setattr(cli.experiment,'feedback',lambda *args:(ev,[]))
    monkeypatch.setattr(cli.tuner,'propose',lambda *args,**kw:[patch()])
    monkeypatch.setattr('app.model_transport.build',lambda *args,**kw:None)
    assert cli.main(['iterate',*common,'--rounds','1','--resume'])==0
    assert cli.read(out/'round-01/decision.json')['accepted']
    assert cli.read(out/'current.json')['round']==1
    selected=next(args for script,args in commands if '--case-ids' in args)
    assert len(selected[selected.index('--case-ids')+1].split(','))==20
    assert cli.main(['finalize',*common,'--resume'])==0
    assert (out/'final-package.json').exists()
    assert not (out/'holdout-opened.json').exists()
    assert not any('--open-holdout' in args for script,args in commands)


def test_unprepared_or_unready_experiment_cannot_start_rsi(tmp_path):
    import pytest
    with pytest.raises(SystemExit):cli.main(['iterate','--out',str(tmp_path)])
    write_json(tmp_path/'prepared.json',{'ready_for_model_preflight':False})
    with pytest.raises(SystemExit):cli.main(['baseline','--out',str(tmp_path)])
