# 文件说明：模型调用计量、运行指纹与隔离配置，供 RSI 所有评测入口共用。
import json
import time
from contextlib import contextmanager, ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from threading import RLock
from uuid import uuid4

from app.evaluation.agent.contracts import digest

ROOT = Path(__file__).resolve().parents[2]
WRITE_LOCK=RLock()

def write_json(path, document):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with WRITE_LOCK:
        temporary = path.with_name(path.name+'.'+uuid4().hex+'.tmp')
        temporary.write_text(json.dumps(document, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        for attempt in range(8):
            try:temporary.replace(path);break
            except PermissionError:
                if attempt==7:raise
                time.sleep(.01*2**attempt)

def fingerprint(cases, *, model, transport, package_root=None, repetitions=3, user_model=None, judge_model=None):
    from app.evaluation.agent.run import provenance
    from app.rsi.registry import SEAT_ASSETS
    from app.rsi.package import current
    from app.config.settings import settings
    source = provenance(package_root)
    assets = current(tuple(s for s in SEAT_ASSETS if s != 'action'))
    from app.prompts.loader import resolve
    effective = {k: resolve(*k.split('.', 1), v) for k,v in assets.items()}
    return dict(schema='ecom.rsi.run/v2', source_digest=source['source_digest'],
                entrypoint_digest=digest({p.name:p.read_text(encoding='utf-8') for p in sorted((ROOT/'scripts').glob('rsi*.py'))}),
                suite_digest=digest(cases), effective_assets_digest=digest(effective),
                case_digests={c['id']:digest(c) for c in cases},
                package_digest=source.get('package_digest'), model=model, transport=transport,
                user_model=user_model, judge_model=judge_model, repetitions=repetitions,
                business_date=cases[0].get('business_date', '2026-11-23'),
                model_options_digest=digest({'provider_options':settings.chat_completion_options,
                    'runtime_settings':{k:v for k,v in settings.model_dump().items()
                        if k not in isolated_values('.') and not k.endswith('_api_key')}}))

class TrackedClient:
    def __init__(self, client, *, limit=1000, deadline=None, token_limit=None):
        self.client, self.limit, self.deadline, self.token_limit = client, limit, deadline, token_limit
        self.records, self.tokens = [], 0
        self.exhausted = False
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        if len(self.records) >= self.limit or (self.deadline is not None and time.time() >= self.deadline) or (self.token_limit and self.tokens >= self.token_limit):
            self.exhausted = True
            raise RuntimeError('rsi_model_budget_exhausted')
        row = {'model': kwargs.get('model'), 'request_digest': digest({k:v for k,v in kwargs.items() if k not in {'api_key','extra_headers'}}), 'success': False}
        self.records.append(row)
        start = time.monotonic()
        try:
            response = self.client.chat.completions.create(**kwargs)
            row.update(success=True, response_model=getattr(response, 'model', None))
            from app.evaluation.agent.runtime import plain
            row['response'] = plain(response)
            usage = getattr(response, 'usage', None)
            usage = usage.model_dump() if hasattr(usage, 'model_dump') else vars(usage) if usage else {}
            row['usage'] = usage
            self.tokens += usage.get('total_tokens', 0)
            return response
        except Exception as exc:
            row['error'] = type(exc).__name__
            raise
        finally:
            row['seconds'] = round(time.monotonic() - start, 4)

def isolated_values(root):
    return dict(order_db_dsn='', order_cache_redis_url='', memory_postgres_dsn='',
                  memory_redis_url='', api_concurrency_redis_url='', api_session_postgres_dsn='',
                  retrieval_service_url='', commerce_provider_config='{}', mcp_enabled=False,
                  observability_enabled=False, audit_enabled=False, memory_storage_backend='json',
                  memory_dir=str(Path(root)/'memory'), short_term_memory_enabled=False)

@contextmanager
def isolated_configuration(root, business_date='2026-11-23'):
    from app.config.settings import settings
    values=isolated_values(root)
    with ExitStack() as stack:
        for k,v in values.items():
            stack.enter_context(patch.object(settings, k, v))
        from datetime import datetime,timezone,timedelta
        class BusinessDateTime(datetime):
            @classmethod
            def now(cls,tz=None):
                fixed=datetime.fromisoformat(business_date+'T12:00:00+08:00')
                return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)
        stack.enter_context(patch('app.tasks.reply_composition.datetime',BusinessDateTime))
        yield
