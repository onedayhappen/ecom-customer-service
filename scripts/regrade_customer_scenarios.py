"""Rejudge frozen scenario evidence without rerunning customer or business tools.

Original reports and captures stay intact. A sidecar binds the replacement
grading to SHA256 hashes so the aggregator cannot apply it to changed evidence.
"""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def regrade(path):
    from app.evaluation.agent.contracts import Captures, Suite
    from app.evaluation.agent.customer_scenarios import judge_projection
    from app.evaluation.agent.codex_client import CodexClient
    from app.evaluation.agent.grading import evaluate, lookup
    from app.evaluation.agent.judge import SemanticJudge
    path = path.resolve()
    if (path/'harness_issue.json').exists():
        raise ValueError('Cannot regrade invalid harness evidence')
    original = json.loads((path/'report.json').read_text(encoding='utf-8'))
    suite = Suite.model_validate_json((path/'suite.json').read_text(encoding='utf-8'))
    captures = Captures.model_validate_json((path/'captures.json').read_text(encoding='utf-8'))
    if len(captures.captures) != 1:
        raise ValueError('One capture required')
    cap = captures.captures[0]
    if not cap.started or cap.simulator_validity != 'valid' or cap.metadata.get('stop_reason') == 'handoff_not_evaluated':
        raise ValueError('Only valid completed simulations may be rejudged')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')
    judge = SemanticJudge(CodexClient(path/('calls-regrade-'+stamp), 'judge'), 'gpt-6.1-sol',max_context_chars=400000)
    projected = judge_projection(cap)
    report = evaluate(suite, [projected], 1, judge=judge)
    for record in judge.records:
        for verdict in record.get('results', []):
            for cite in verdict['citations']:
                if cite['index'] is not None:
                    locator = [cite['index'], *cite['path']]
                    if lookup(cap.observations[cite['source']], locator) != lookup(projected.observations[cite['source']], locator):
                        raise ValueError('Citation differs from original evidence')
    for key in ('case_id','scenario_digest','simulator_validity','model','transport','deepseek_calls',
                'direct_api_attempts','association_mode','business_writes','backend_adapter_revision','limitations'):
        if key in original:
            report[key] = original[key]
    report.update(status='pass' if report['results'][0]['passed'] else 'needs_review',
                  termination=cap.termination, regrade=dict(
                      reason='judge_evidence_delivery_v2', max_context_chars=400000,
                      created_at=datetime.now(timezone.utc).isoformat(),
                      original_report_sha256=file_hash(path/'report.json'),
                      capture_sha256=file_hash(path/'captures.json'), suite_sha256=file_hash(path/'suite.json')))
    (path/('judge.regraded-'+stamp+'.json')).write_text(json.dumps(judge.records,ensure_ascii=False,indent=2),encoding='utf-8')
    (path/'report.regraded.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    return dict(path=str(path), status=report['status'], dimensions={k:v['status'] for k,v in report['results'][0]['dimensions'].items()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paths', type=Path, nargs='+')
    for path in parser.parse_args().paths:
        print(json.dumps(regrade(path), ensure_ascii=False), flush=True)
