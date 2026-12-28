"""Frozen extended acceptance and paired measurement; gold never enters requests."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

ROOT=Path(__file__).resolve().parent
OUT=Path(os.environ.get('SQLBOT_DELIVERY_OUT',str(Path.home() / '.olist-business-qa' / 'eval')))
VARIANT=os.environ.get('SQLBOT_DELIVERY_VARIANT','candidate1')
RUN=OUT/VARIANT
RUNTIME_PATHS=['backend/apps/chat/task/llm.py','backend/apps/db/db.py','backend/apps/datasource/crud/datasource.py',
 'backend/apps/db/sql_reliability.py','backend/apps/db/sql_grounding.py','backend/apps/db/sql_semantics.py',
 'backend/templates/template.yaml','backend/templates/sql_examples/PostgreSQL.yaml','backend/main.py',
 'backend/apps/chat/models/chat_model.py','backend/apps/chat/curd/chat.py','backend/apps/datasource/crud/permission.py',
 'backend/apps/db/constant.py','backend/common/core/config.py','backend/apps/db/metric_query.py']
os.environ['SQLBOT_METRIC_EVAL_OUT']=str(OUT)
import evaluate_olist_metrics as base
from apps.db.metric_query import parse_plan,compile_plan
config=base.config;validation=base.validation
if os.environ.get('SQLBOT_STATE_FILE'):config.STATE=Path(os.environ['SQLBOT_STATE_FILE'])
load=base.load;digest=base.digest

def runtime_proof(folder):
    prior=OUT.parent/'SQLBot原版改版对照_20261024/modified_source';names=RUNTIME_PATHS
    if prior.exists():
        for path in prior.rglob('*'):
            if path.is_file() and path.relative_to(prior).as_posix() not in ['backend/apps/chat/task/llm.py','backend/apps/datasource/crud/datasource.py']:
                assert digest(path)==digest(ROOT/'SQLBot'/path.relative_to(prior)),'Unrelated source changed'
    expected={name:hashlib.sha256((ROOT/'SQLBot'/name).read_bytes().replace(b'\r\n',b'\n')).hexdigest() for name in names}
    expected['backend/business_profiles/olist.json']=hashlib.sha256(config.PROFILE.read_bytes().replace(b'\r\n',b'\n')).hexdigest()
    script="""import json,sys,os,hashlib
from pathlib import Path
names=json.load(sys.stdin)
print(json.dumps({'binding':json.loads(os.getenv('SQLBOT_METRIC_BINDINGS','{}')),'paths':{n:hashlib.sha256((Path('/opt/sqlbot/app')/n.removeprefix('backend/')).read_bytes().replace(b'\\r\\n',b'\\n')).hexdigest() for n in names}}))"""
    p=subprocess.run(['docker','exec','-i','sqlbot-review-20261023','/opt/sqlbot/app/.venv/bin/python','-c',script],input=json.dumps(list(expected)).encode(),capture_output=True,check=True)
    actual=json.loads(p.stdout);assert actual['paths']==expected and actual['binding']==base.BINDINGS
    actual['image']=subprocess.run(['docker','inspect','sqlbot-review-20261023','--format','{{.Image}}'],capture_output=True,text=True,check=True).stdout.strip()
    (folder/'runtime_source_proof.json').write_text(json.dumps(actual,indent=2),encoding='utf-8')

def score(case,folder):
    result=base.score(case,folder)
    if case.get('outcome')=='clarify':
        explanation=base.trusted_refusal(load(folder/(case['key']+'_execution_log.json')))
        result['correct']=bool(explanation and explanation in (result['error'] or '') and
            any(word in explanation for word in case['reason']) and re.search(r'请|无法|无效|未定义|尚未|仅支持|最多|未提供',explanation) and
            not result['rows'] and not result['sql'] and result['operations']['EXECUTE_SQL']==0)
        result['refusal']=explanation
    return result

def plan_for(case):
    kind=case['metric']
    mapping={'cancel':['cancel_rate'],'ontime':['on_time_rate'],'compare':['gmv','payments'],'monthly':['delivered_orders','gmv'],
      'category':['items','gmv'],'payment_type':['payments'],'multipay':['multipay_orders'],'missing_pay':['missing_pay_orders']}
    metrics=case['metrics'] if kind=='advanced' else ['delivered_orders' if case.get('status')=='delivered' else 'orders'] if kind=='count' else mapping.get(kind,[kind])
    dims=case['dimensions'] if kind=='advanced' else [case['group']] if case.get('group') else ['category'] if kind=='category' else ['payment_type'] if kind=='payment_type' else []
    scope={'period':[case['start'],case['end']] if case.get('day') else [case['start'][:7],case['end'][:7]],
      'state':case.get('state'),'date_basis':'delivery' if case.get('delivery') or case.get('time_field') else 'purchase',
      'rank_limit':case.get('top'),'grouping_override':dims}
    raw=json.dumps({'metrics':metrics,'dimensions':dims,'top':case.get('top'),'sort_by':metrics[-1] if case.get('top') else None})
    return parse_plan(raw,load(config.PROFILE)['metric_catalog'],scope),scope

def components():
    bank=load(OUT/'acceptance_bank.json');cases=[c for c in bank['development']+bank['holdout'] if c['metric']!='unsupported'];queries=[]
    for c in cases:
        plan,scope=plan_for(c);queries.append({'key':c['key'],'sql':compile_plan(plan,scope,load(config.PROFILE)['metric_catalog'])['sql']})
    script="""import json,sys,psycopg2
from decimal import Decimal
c=psycopg2.connect(host='127.0.0.1',dbname='olist_business_validation',user='review_reader',password='review_fixture_only');result={}
with c.cursor() as x:
 x.execute('SHOW default_transaction_read_only');assert x.fetchone()[0]=='on'
 for q in json.load(sys.stdin):
  x.execute(q['sql']);result[q['key']]=x.fetchall()
c.close();print(json.dumps(result,default=lambda v:float(v) if isinstance(v,Decimal) else str(v)))"""
    raw=subprocess.run(['docker','exec','-i','sqlbot-review-20261023','/opt/sqlbot/app/.venv/bin/python','-c',script],input=json.dumps(queries).encode(),capture_output=True,check=True)
    rows=json.loads(raw.stdout);checks=[{'case':c['key'],'match':base.native.equivalent(c['reference_rows'],rows[c['key']],c)} for c in cases]
    (OUT/'component_crosscheck.json').write_text(json.dumps(checks,indent=2),encoding='utf-8')
    assert len(checks)==81 and all(c['match'] for c in checks),[c for c in checks if not c['match']]
    print(json.dumps({'real_formula_checks':len(checks),'all_correct':True}),flush=True)

def freeze():
    assert digest(OUT/'acceptance_bank.json')==(OUT/'acceptance_bank_sha256.txt').read_text().strip()
    for name in ['reference_crosscheck.json','component_crosscheck.json']:
        checks=load(OUT/name);assert len(checks)==81 and all(c['match'] for c in checks)
    names=['delivery_eval.py','prepare_delivery_acceptance.py','acceptance_members.py','verify_delivery_access.py',
           'Start-Model.ps1','Start-Stack.ps1','validate_client.py','validate_olist_business.py','score_olist_scope.py',
           'evaluate_olist_metrics.py','configure_olist_scope.py','model_runtime/serve_model.py','model_runtime/cpu_embedding.py',
           'SQLBot/backend/apps/chat/task/llm.py','SQLBot/backend/apps/db/metric_query.py',
           'SQLBot/backend/apps/datasource/crud/datasource.py','SQLBot/tests/test_metric_query.py',
           'compose.validation.yaml','compose.reliability.yaml','compose.grounding.yaml','compose.semantic.yaml','compose.metric.yaml']
    paths=[ROOT/n for n in names]+[config.PROFILE]
    paths += [OUT/n for n in ['acceptance_bank.json','reference_results.json','reference_crosscheck.json','component_crosscheck.json','model/model_runtime.json','model/loaded_source_sha256.json']]
    for name,value in load(OUT/'model/loaded_source_sha256.json').items():assert digest(ROOT/'model_runtime'/name)==value
    hashes={str(p):digest(p) for p in paths};RUN.mkdir(exist_ok=True);target=RUN/'freeze.json'
    if target.exists():assert load(target)==hashes,'Frozen candidate changed'
    else:
        target.write_text(json.dumps(hashes,indent=2),encoding='utf-8');snapshot=RUN/'source_snapshot';snapshot.mkdir()
        for i,p in enumerate(paths):(snapshot/(str(i)+'_'+p.name)).write_bytes(p.read_bytes())

def run(mode,name=None):
    bank=load(OUT/'acceptance_bank.json');cases=bank['holdout'] if mode=='holdout' else bank['development']
    if mode=='holdout':assert load(RUN/'development_gate.json')['all_correct'],'New cases stay unopened until all development cases pass'
    if mode=='benchmark':cases=[next(c for c in bank['development'] if c['key']==key) for key in ['H08','H02','H11','H12','H14','H16']]
    elif mode=='development':
        roots=[c for c in cases if not c.get('parent')];priority=['A01','A02','A03','A04','A05','A06','N07','N08']
        roots.sort(key=lambda c:priority.index(c['key']) if c['key'] in priority else len(priority))
        cases=[c for root in roots for c in [root]+[child for child in cases if child.get('parent')==root['key']]]
    folder=RUN/(name or mode);folder.mkdir(parents=True,exist_ok=True);validation.wait_for_model(folder)
    freeze();runtime_proof(folder);config.OUT=OUT;config.initialize();validation.score=score
    try:
        config.switch(config.client.state['olist_workspace_id'])
        for case in cases:
            freeze();validation.query(case,folder)
            result=score(case,folder);print(json.dumps({'scored':case['key'],'correct':result['correct']},ensure_ascii=False),flush=True)
    finally:config.switch(config.client.state['origin_workspace_id'])
    summary=validation.summarize(cases,folder)
    if mode=='development':(RUN/'development_gate.json').write_text(json.dumps({'all_correct':all(c['correct'] for c in summary['cases']),'cases':len(cases),'freeze_sha256':digest(RUN/'freeze.json')},indent=2),encoding='utf-8')

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('mode',choices=['components','development','holdout','benchmark']);parser.add_argument('--name');args=parser.parse_args()
    if args.mode=='components':components()
    else:run(args.mode,args.name)
