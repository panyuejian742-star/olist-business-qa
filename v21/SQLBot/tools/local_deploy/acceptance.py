"""Verify a fresh instance with dynamically created IDs and frozen public gold."""
import argparse
import importlib.util
import ast
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request
import zipfile
import io
import xml.etree.ElementTree as ET
from deploy import Deployment,write,load,sha,MOUNTS,checked_files

KEYS=['H08','H02','H11','H12','H14','H16','V02','V04','V08','V09','V14','V15','V16','Z01','Z08']

def trusted_refusal(audit):
    for step in reversed(audit['steps']):
        if step['operate']!='GENERATE_SQL':continue
        for message in reversed(step.get('message') or []):
            if message.get('type')!='system' or message.get('sqlbot_system') is not True:continue
            try:entry=json.loads(message['content'])
            except (ValueError,TypeError):continue
            if not isinstance(entry,dict):continue
            answer=entry.get('semantic_metric_result') or {}
            if entry.get('producer')=='deterministic_metric_compiler' and entry.get('profile')=='olist-v1' and answer.get('success') is False:return answer['message']


def snapshot(d):
    return d.script('''import json,os,psycopg2
c=psycopg2.connect(host='127.0.0.1',dbname='sqlbot',user='root',password=os.environ['POSTGRES_PASSWORD']);c.set_session(readonly=True)
r={}
with c.cursor() as x:
 for table in ['ai_model','sys_workspace','core_datasource','core_table','core_field','terminology','data_training']:
  x.execute('SELECT id FROM '+table+' ORDER BY id');r[table]=[str(v[0]) for v in x.fetchall()]
c.close();print(json.dumps(r))''')


def verify(d,out):
    out=Path(out).resolve();out.mkdir(parents=True,exist_ok=True)
    source=Path(d.state['source_root'])
    checked_files(source,Path(d.state['data_dir']))
    # The host needs Python's standard library only. Reuse the exact frozen
    # scorer inside the owned container, where sqlglot is already installed.
    files=['score_olist_scope.py','SQLBot/tools/benchmark_public_sql.py','SQLBot/tools/benchmark_sqlbot_api.py','SQLBot/backend/apps/db/sql_reliability.py']
    for name in files:
        target=Path('/tmp/bootstrap-verifier')/name
        d.run(['docker','exec',d.state['project'],'mkdir','-p',str(target.parent).replace('\\','/')])
        d.run(['docker','cp',str(source/name),d.state['project']+':'+str(target).replace('\\','/')])
    spec=importlib.util.spec_from_file_location('bootstrap_transport',source/'SQLBot/tools/benchmark_sqlbot_api.py')
    transport=importlib.util.module_from_spec(spec);spec.loader.exec_module(transport)
    tree=ast.parse((source/'delivery_eval.py').read_text(encoding='utf-8'))
    builder=ast.unparse(next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='plan_for'))
    bank=load(source/'acceptance/acceptance_bank.json');all_cases=bank['development']+bank['holdout']
    cases=[next(c for c in all_cases if c['key']==k) for k in KEYS]
    frozen={'harness':sha(Path(__file__)),'deployment_source':sha(Path(__file__).with_name('deploy.py')),
            'source_manifest':sha(source/'release-manifest.json'),'acceptance_sha256':sha(source/'acceptance/acceptance_bank.json'),
            'keys':KEYS,'scope':'Published-case replay in a new empty application/database; not unseen accuracy'}
    target=out/'freeze.json'
    if target.exists():assert load(target)==frozen,'Verification inputs changed; use a fresh output directory'
    else:write(target,frozen)
    expected_binding={str(d.state['workspace_id'])+':'+str(d.state['datasource_id']):'olist-v1'}
    runtime=d.script('''import json,sys,os,hashlib
from pathlib import Path
p=json.load(sys.stdin)
print(json.dumps({'binding':json.loads(os.getenv('SQLBOT_METRIC_BINDINGS','{}')),'sha256':{n:hashlib.sha256((Path('/opt/sqlbot/app')/n).read_bytes()).hexdigest() for n in p['paths']}}))''',{'paths':MOUNTS+['business_profiles/olist.json']})
    assert runtime['binding']==expected_binding and '7520001512282525696:4' not in expected_binding
    for n,value in runtime['sha256'].items():
        path=source/'SQLBot/backend'/n if n!='business_profiles/olist.json' else source/'SQLBot/tools/business_profiles/olist.json'
        assert sha(path)==value
    write(out/'runtime_source.json',runtime)
    numeric=[c for c in all_cases if c['metric']!='unsupported']
    checked=d.script('''import json,sys,psycopg2
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,'/tmp/bootstrap-verifier')
from score_olist_scope import equivalent
from apps.db.metric_query import parse_plan,compile_plan
p=json.load(sys.stdin)
config=SimpleNamespace(PROFILE=Path('/opt/sqlbot/app/business_profiles/olist.json'))
load=lambda path:json.loads(path.read_text())
exec(p['builder'])
c=psycopg2.connect(host='127.0.0.1',dbname='olist_business_validation',user='review_reader',password=p['password']);r=[]
with c.cursor() as x:
 x.execute('SHOW default_transaction_read_only');assert x.fetchone()[0]=='on'
 for case in p['cases']:
  plan,scope=plan_for(case);compiled=compile_plan(plan,scope,load(config.PROFILE)['metric_catalog'])
  x.execute(compiled['sql']);rows=x.fetchall()
  r.append({'key':case['key'],'match':equivalent(case['reference_rows'],rows,case)})
c.close();print(json.dumps(r))''',{'password':d.env['READER_PASSWORD'],'cases':numeric,'builder':builder})
    assert len(checked)==81 and all(c['match'] for c in checked)
    write(out/'formula_crosscheck.json',checked)
    role=d.script('''import json,sys,psycopg2
p=json.load(sys.stdin);c=psycopg2.connect(host='127.0.0.1',dbname='olist_business_validation',user='review_reader',password=p['password']);c.autocommit=True
with c.cursor() as x:
 x.execute('SHOW default_transaction_read_only');setting=x.fetchone()[0];assert setting=='on'
 x.execute('SHOW statement_timeout');timeout=x.fetchone()[0];assert timeout=='30s'
 x.execute('SET default_transaction_read_only=off')
 try:x.execute('UPDATE public.orders SET order_status=order_status WHERE false')
 except psycopg2.errors.InsufficientPrivilege:denied=True
 else:denied=False
 assert denied,'Reader has write privileges'
c.close();print(json.dumps({'default_readonly':setting,'statement_timeout':timeout,'write_denied_even_when_session_readonly_off':denied}))''',{'password':d.env['READER_PASSWORD']})
    write(out/'reader_privileges.json',role)
    native=d.script('''import json,sys,os,psycopg2
p=json.load(sys.stdin);c=psycopg2.connect(host='127.0.0.1',dbname='sqlbot',user='root',password=os.environ['POSTGRES_PASSWORD']);c.set_session(readonly=True)
with c.cursor() as x:
 x.execute('SELECT COUNT(*),COUNT(embedding),COUNT(*) FILTER(WHERE enabled) FROM terminology WHERE oid=%s',(p['workspace'],));terms=x.fetchone()
 x.execute('SELECT COUNT(*),COUNT(embedding),COUNT(*) FILTER(WHERE enabled) FROM data_training WHERE datasource=%s',(p['datasource'],));examples=x.fetchone()
c.close();print(json.dumps({'terms':terms,'examples':examples}))''',{'workspace':int(d.state['workspace_id']),'datasource':int(d.state['datasource_id'])})
    assert native['terms']==[76,76,76] and native['examples']==[15,15,15]
    write(out/'native_materialization.json',native)
    d.login();results=[]
    try:
        d.api('/user/ws/'+str(d.state['workspace_id']),method='PUT')
        for case in cases:
            key=case['key'];saved=out/(key+'_result.json');started=out/(key+'_started.json')
            if saved.exists():doc=load(saved)
            else:
                assert not started.exists(),'Inspect in-flight evidence before replay: '+key
                if case.get('parent'):chat_id=load(out/(case['parent']+'_result.json'))['chat']['id']
                else:chat_id=d.api('/chat/start',{'datasource':d.state['datasource_id'],'question':case['question']})['id']
                write(started,{'chat_id':chat_id,'unix':time.time()})
                req=urllib.request.Request(f"http://127.0.0.1:{d.state['port']}/api/v1/chat/question",json.dumps({'chat_id':chat_id,'question':case['question']},ensure_ascii=False).encode(),headers={'Content-Type':'application/json','X-SQLBOT-TOKEN':'Bearer '+d.state['token'],'Accept-Language':'zh-CN'})
                t=time.monotonic()
                with d.opener.open(req,timeout=300) as response:
                    status=response.status;events=response.read()
                (out/(key+'_events.txt')).write_bytes(events)
                chat=d.api('/chat/'+str(chat_id)+'/with_data');record=chat['records'][-1]
                audit=d.api('/chat/record/'+str(record['id'])+'/log')
                doc={'chat':chat,'audit':audit,'status':status,'elapsed_s':time.monotonic()-t,'question':case['question']};write(saved,doc)
            record=doc['chat']['records'][-1];data=record.get('data') or {}
            if isinstance(data,str):data=json.loads(data)
            rows=transport.result_rows(data) if data.get('data') else []
            if case['metric']=='unsupported':
                reason=trusted_refusal(doc['audit'])
                correct=bool(reason and reason in (record.get('error') or '') and any(w in reason for w in case['reason']) and not record.get('sql') and not rows and not any(s['operate']=='EXECUTE_SQL' for s in doc['audit']['steps']))
            else:
                same=d.script("import json,sys;sys.path.insert(0,'/tmp/bootstrap-verifier');from score_olist_scope import equivalent;p=json.load(sys.stdin);print(json.dumps(equivalent(p['case']['reference_rows'],p['rows'],p['case'])))",{'case':case,'rows':rows})
                correct=not record.get('error') and bool(record.get('chart')) and same
            result={'key':key,'correct':correct,'elapsed_s':doc['elapsed_s'],'record_id':record['id'],'chart_present':bool(record.get('chart')),'error':record.get('error')}
            results.append(result);print(json.dumps(result,ensure_ascii=False),flush=True)
        # Native Excel bytes must contain the same scalar count, not merely
        # report HTTP success or a plausible filename.
        doc=load(out/'H02_result.json');record=doc['chat']['records'][-1]
        req=urllib.request.Request(f"http://127.0.0.1:{d.state['port']}/api/v1/chat/record/{record['id']}/excel/export/{doc['chat']['id']}",headers={'X-SQLBOT-TOKEN':'Bearer '+d.state['token']})
        with d.opener.open(req,timeout=30) as response:raw=response.read()
        (out/'H02_export.xlsx').write_bytes(raw)
        ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            strings=[''.join(e.itertext()) for e in ET.fromstring(z.read('xl/sharedStrings.xml')).findall('m:si',ns)] if 'xl/sharedStrings.xml' in z.namelist() else []
            sheet=ET.fromstring(z.read('xl/worksheets/sheet1.xml'));rows=[]
            for row in sheet.findall('.//m:row',ns):
                cells=[]
                for cell in row.findall('m:c',ns):
                    v=cell.find('m:v',ns);text='' if v is None else v.text
                    cells.append(strings[int(text)] if cell.get('t')=='s' else text)
                rows.append(cells)
        expected=next(c for c in cases if c['key']=='H02')['reference_rows'][0][0]
        assert len(rows)==2 and len(rows[1])==1 and rows[1][0].replace('\u200b','')==str(expected)
        write(out/'export_check.json',{'numeric_reference_equal':True,'rows':len(rows),'bytes':len(raw)})
    finally:d.api('/user/ws/'+str(d.state['origin_workspace']),method='PUT')
    write(out/'configuration_ids.json',snapshot(d))
    summary={'numeric_correct':sum(r['correct'] for r,c in zip(results,cases) if c['metric']!='unsupported'),
             'numeric_selected':sum(c['metric']!='unsupported' for c in cases),'clarification_correct':sum(r['correct'] for r,c in zip(results,cases) if c['metric']=='unsupported'),
             'clarification_selected':sum(c['metric']=='unsupported' for c in cases),'formula_checks':len(checked),'excel_reference_equal':True,'cases':results}
    write(out/'summary.json',summary);assert all(r['correct'] for r in results),'Retain failures; do not relabel this as a new unseen set'
    print(json.dumps({k:v for k,v in summary.items() if k!='cases'},ensure_ascii=False),flush=True)
    return summary


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--state-dir',required=True);parser.add_argument('--output-dir',required=True);args=parser.parse_args()
    verify(Deployment(args.state_dir),args.output_dir)
