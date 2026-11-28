"""Aggregate every attempt, retaining failures and marking untested revisions."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def summarize(roots,output):
    from app.evaluation.agent.customer_scenarios import load_cases
    from app.evaluation.agent.contracts import digest
    cases=load_cases()
    roots=[root.resolve() for root in roots]
    attempts=[]
    def started_at(snapshot, fallback):
        return snapshot.get('started_at') or datetime.fromtimestamp(fallback.stat().st_mtime,timezone.utc).isoformat()
    for root in roots:
        for path in root.glob('*/report.json'):
            r=json.loads(path.read_text(encoding='utf-8'))
            if 'case_id' not in r:continue
            regraded=path.with_name('report.regraded.json')
            if regraded.exists():
                from scripts.regrade_customer_scenarios import file_hash
                candidate=json.loads(regraded.read_text(encoding='utf-8'))
                binding=candidate.get('regrade',{})
                if all(path.with_name(name).is_file() and binding.get(key)==file_hash(path.with_name(name)) for key,name in (
                        ('original_report_sha256','report.json'),('capture_sha256','captures.json'),('suite_sha256','suite.json'))):
                    r=candidate
            issue=path.with_name('harness_issue.json')
            if issue.exists():
                r=dict(r,original_status=r['status'],status='harness_invalid')
            snap=path.with_name('business_snapshot.json')
            snapshot=json.loads(snap.read_text(encoding='utf-8')) if snap.exists() else {}
            cap_path=path.with_name('captures.json')
            cap=json.loads(cap_path.read_text(encoding='utf-8'))['captures'][0] if cap_path.exists() else {}
            attempts.append(dict(id=r['case_id'],path=str(path.parent),started_at=started_at(snapshot,path.with_name('scenario.json') if path.with_name('scenario.json').exists() else path),
                scenario_digest=r.get('scenario_digest'),status=r['status'],termination=r.get('termination'),
                simulator_validity=r.get('simulator_validity'),started=cap.get('started',False),
                capture_error=cap.get('error'),
                regrade=r.get('regrade'),
                dimensions={k:v['status'] for k,v in r.get('results',[{}])[0].get('dimensions',{}).items()}))
        # Older interrupted attempts may have saved raw captures but lost the
        # final report when closing the dead MySQL connection. Read them as
        # environment failures without changing their original files.
        for error in root.glob('*/error.txt'):
            if error.with_name('report.json').exists() or not error.with_name('scenario.json').exists():
                continue
            scenario=json.loads(error.with_name('scenario.json').read_text(encoding='utf-8'))
            cap_path=error.with_name('captures.json')
            cap=json.loads(cap_path.read_text(encoding='utf-8'))['captures'][0] if cap_path.exists() else {}
            snap=error.with_name('business_snapshot.json')
            snapshot=json.loads(snap.read_text(encoding='utf-8')) if snap.exists() else {}
            text=error.read_text(encoding='utf-8')
            attempts.append(dict(id=scenario['id'],path=str(error.parent),
                started_at=started_at(snapshot,error.with_name('scenario.json')),scenario_digest=digest(scenario),
                status='environment_error' if 'pymysql.err.' in text else 'runner_error',
                termination=cap.get('termination','not_started'),started=cap.get('started',False),
                simulator_validity=cap.get('simulator_validity'),dimensions={},error_record=str(error)))
    attempts.sort(key=lambda a:a['started_at'])
    rows=[]
    for case in cases:
        present=[a for a in attempts if a['id']==case['id']]
        current=[a for a in present if a['scenario_digest']==digest(case)]
        latest=current[-1] if current else None
        rows.append(dict(id=case['id'],name=case['name'],category=case['category'],attempt_count=len(present),
            current_revision_tested=bool(latest and latest['started'] and latest['simulator_validity']=='valid'
                and latest.get('capture_error') in {None,'BudgetExceeded'}
                and latest['status'] in {'pass','needs_review','handoff_not_evaluated'}),latest=latest,
            status=latest['status'] if latest else 'pending_current_revision'))
    summary=dict(total_cases=len(cases),current_revision_tested=sum(r['current_revision_tested'] for r in rows),
        status_counts=dict(Counter(r['status'] for r in rows)),all_attempts=attempts,cases=rows)
    output.mkdir(parents=True,exist_ok=True)
    (output/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    lines=['# 自然用户场景评测汇总','',
        f'场景总数：{len(cases)}；当前场景定义已有真实运行记录：{summary["current_revision_tested"]}。',
        '全部尝试和失败保留在 summary.json。pending 表示未完成当前版本测试，不能计通过；转人工标为排除人工阶段，也不能计任务成功。','',
        '| 场景 | 功能 | 当前版本状态 | 尝试数 | 三维度 | 记录 |','| --- | --- | --- | --- | --- | --- |']
    for row in rows:
        last=row['latest']
        target=(Path(last['path'])/'对话与结果.md') if last else None
        if last and not target.exists():target=Path(last['path'])/'error.txt'
        record=f'[记录]({target.as_posix()})' if last else '待测试/复测'
        if last and last.get('regrade'):
            record+=f'；[重评分]({(Path(last["path"])/"report.regraded.json").as_posix()})'
        dims=' / '.join(last['dimensions'].get(k,'—') for k in ('task_completion','context_consistency','reply_accuracy')) if last else '—'
        lines.append(f'| {row["id"]} {row["name"]} | {row["category"]} | {row["status"]} | {row["attempt_count"]} | {dims} | {record} |')
    lines+=['','## 解释','',
        '三维度依次为任务完成、上下文一致性、回复准确性。needs_review 应阅读原始判分：可能为业务失败、部分完成、模拟用户违规或证据不足，不能混为同一失败原因。',
        '客服、模拟用户、用户行为审核与裁判均使用 Codex；每场业务数据库只读，支持库独立。自然措辞与模型负载变化，不根据单样本计算可靠总体成功率或性能收益。']
    (output/'评测汇总.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    return summary


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--roots',type=Path,nargs='+',required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=summarize(args.roots,args.output)
    print(json.dumps({k:result[k] for k in ('total_cases','current_revision_tested','status_counts')},ensure_ascii=False))
