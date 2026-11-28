"""One-shot Codex CLI model transport for an isolated evaluation, no API fallback."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

SCHEMA = {'type':'object','additionalProperties':False,'required':['content','tool_calls'],
 'properties':{'content':{'type':['string','null']},'tool_calls':{'type':'array','items':{
  'type':'object','additionalProperties':False,'required':['name','arguments'],
  'properties':{'name':{'type':'string'},'arguments':{'type':'string'}}}}}}

class CodexClient:
    def __init__(self, output, role='model'):
        self.output=Path(output).resolve();self.output.mkdir(parents=True,exist_ok=True)
        self.role=role;self.lock=threading.Lock();self.count=0
        self.chat=SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **request):
        from openai.types.chat import ChatCompletion
        with self.lock:
            self.count+=1;number=self.count
        dest=self.output/f'{self.role}-{number:03d}';dest.mkdir()
        (dest/'request.json').write_text(json.dumps(request,ensure_ascii=False,default=str,indent=2),encoding='utf-8')
        schema=dest/'schema.json';schema.write_text(json.dumps(SCHEMA),encoding='utf-8')
        result=dest/'response.json'
        env={k:v for k,v in os.environ.items() if not any(s in k.upper() for s in ('DEEPSEEK','API_KEY','BASE_URL'))}
        env['PYTHONIOENCODING']='utf-8'
        # Match this machine's enabled Windows proxy; do not change global settings.
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,r'Software\Microsoft\Windows\CurrentVersion\Internet Settings') as key:
            if winreg.QueryValueEx(key,'ProxyEnable')[0]:
                proxy=winreg.QueryValueEx(key,'ProxyServer')[0]
                if ';' not in proxy and '=' not in proxy:
                    env['HTTPS_PROXY']=env['HTTP_PROXY']='http://'+proxy
        prompt=('Act only as the assistant for the following Chat Completions request. '
          'Follow its system/developer messages and conversation. Do not inspect files, run commands, '
          'search, use native tools, or perform the business task outside the supplied conversation. '
          'If a request tool is needed, return its name and JSON-encoded arguments in tool_calls; '
          'the caller executes it later. Otherwise put the assistant text in content and tool_calls=[]. '
          'When response_format requests JSON, content must itself be the requested JSON string. '
          'Do not add explanations outside the envelope. No knowledge of other requests is available.\n'
          +json.dumps(request,ensure_ascii=False,default=str))
        start=time.monotonic()
        # Reply composition explicitly disables its deadline; preserve that
        # contract instead of silently imposing the CLI adapter's usual limit.
        call_timeout=None if 'timeout' in request and request['timeout'] is None else 120
        # Codex descendants/Windows indexers may briefly retain the empty
        # working directory after a successful exit. Cleanup must not turn a
        # saved, valid model response into an execution failure.
        with tempfile.TemporaryDirectory(prefix='codex-model-input-',ignore_cleanup_errors=True) as cwd:
            cmd=[shutil.which('codex'),'--no-daemon','-a','never','exec','--ignore-user-config',
                 '--ephemeral','--skip-git-repo-check','--json','--color','never','-m','gpt-6.1-sol','-s','read-only','-C',cwd,
                 '--disable','shell_tool','--disable','unified_exec','--disable','apps',
                 '--disable','multi_agent','-c','web_search="disabled"',
                 '-c','model_reasoning_effort="low"','--output-schema',str(schema),'-o',str(result),'-']
            # Startup cost is part of this Codex smoke run, not an API latency benchmark.
            with (dest/'events.jsonl').open('w',encoding='utf-8') as out,(dest/'stderr.txt').open('w',encoding='utf-8') as err:
                process=subprocess.run(cmd,input=prompt,text=True,encoding='utf-8',stdout=out,stderr=err,
                    env=env,cwd=cwd,timeout=call_timeout,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if process.returncode or not result.exists():
            raise RuntimeError(f'Codex CLI failed; see {dest.name}')
        events=[json.loads(x) for x in (dest/'events.jsonl').read_text(encoding='utf-8').splitlines() if x.strip()]
        for e in events:
            item=e.get('item',{})
            if item.get('type') not in (None,'agent_message','reasoning'):
                raise RuntimeError('Unexpected native Codex tool activity')
        data=json.loads(result.read_text(encoding='utf-8'))
        calls=[{'id':'call_'+uuid4().hex,'type':'function','function':t} for t in data['tool_calls']]
        if calls and not request.get('tools'):raise ValueError('Unrequested tool calls')
        usage=next((e['usage'] for e in reversed(events) if e.get('type')=='turn.completed'),{})
        meta=dict(transport='codex exec',auth='ChatGPT',seconds=time.monotonic()-start,
                  workspace_cleanup_pending=os.path.exists(cwd),
                  requested_model=request.get('model'),usage=usage,temperature_applied=False,
                  max_tokens_applied=False,per_call_timeout_seconds=call_timeout,api_fallback=False)
        (dest/'transport.json').write_text(json.dumps(meta,indent=2),encoding='utf-8')
        print(json.dumps({'role':self.role,'call':number,'seconds':round(meta['seconds'],2)},ensure_ascii=False),flush=True)
        return ChatCompletion.model_validate({'id':'codex_'+uuid4().hex,'object':'chat.completion',
            'created':int(time.time()),'model':'codex-cli-default','choices':[{'index':0,
            'finish_reason':'tool_calls' if calls else 'stop','message':{'role':'assistant',
            'content':data['content'],'tool_calls':calls or None}}],
            'usage':{'prompt_tokens':usage.get('input_tokens',0),'completion_tokens':usage.get('output_tokens',0),
                     'total_tokens':usage.get('input_tokens',0)+usage.get('output_tokens',0)}})

if __name__=='__main__':
    import sys
    response=CodexClient(sys.argv[1],'smoke').create(model='codex-cli-default',
        messages=[{'role':'user','content':'Reply with exactly OK.'}])
    print(response.choices[0].message.content)
