"""Frozen round-three ablation; official metadata only, no gold in prompts."""
import argparse
import csv
import hashlib
import importlib.util
import io
import json
import sys
import time
import urllib.request
from pathlib import Path

REPO=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(REPO/'backend'))
from apps.db import sql_grounding as ground
from apps.db import sql_semantics as semantics


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);sys.modules[name]=module;spec.loader.exec_module(module)
    return module


base=load('semantic_base',REPO/'tools/benchmark_public_sql.py')


def definitions(out,db):
    result=[]
    for path in sorted((out/'metadata'/db).glob('*.csv')):
        raw=path.read_bytes()
        try:text=raw.decode('utf-8-sig')
        except UnicodeDecodeError:text=raw.decode('cp1252')
        for row in csv.DictReader(io.StringIO(text)):
            result.append({'table':path.stem,'column':row.get('original_column_name',''),
                           'description':row.get('column_description','') or row.get('column_name',''),
                           'values':row.get('value_description','')})
    return result


def predict(item,ddl,arm,key,policy,old_ground,metadata):
    context={'database_type':'sqlite','database_engine':'SQLite','schema':ddl,'sample_data':'',
             'business_rules':item.get('evidence',''),'terminologies':'','curated_examples':'','custom_prompt':'',
             'language':'English','row_limit':None}
    if arm!='previous':context['schema_semantics']=semantics.schema_semantics(ddl,item['question'],'sqlite',metadata)
    if arm=='semantic_contract':context['question_contract']=semantics.question_contract(item['question'],item.get('evidence',''))
    task={'question':item['question'],'business_rules':item.get('evidence',''),'generate_title':False}
    messages=[{'role':'system','content':policy.SQL_GENERATION_SYSTEM},
              {'role':'user','content':json.dumps(context,ensure_ascii=False)},
              {'role':'user','content':json.dumps(task,ensure_ascii=False)+'\n'+policy.SQL_GROUNDING_GUIDANCE}]
    result={'calls':[],'sql':None,'accepted':False,'guard_rejections':[]}
    binder=ground if arm=='semantic_contract' else old_ground
    for attempt in range(2):
        try:
            raw=base.ask(messages,key,result['calls']);answer=json.loads(policy.normalize_sql_answer(raw))
            if not isinstance(answer,dict) or answer.get('success') is False or not isinstance(answer.get('sql'),str):raise ValueError('No SQL answer')
            sql=answer['sql']
            try:
                policy.validate_sql_reliability(sql,'sqlite');binder.validate_sql_grounding(sql,ddl,'sqlite')
                if arm=='semantic_contract':semantics.validate_sql_contract(sql,ddl,item['question'],'sqlite',item.get('evidence',''))
            except (policy.SQLReliabilityError,binder.SQLGroundingError,semantics.SQLContractError) as error:
                proposal=semantics.propose_dimension_join(sql,ddl,'sqlite') if arm=='semantic_contract' and str(error).startswith('字段/CTE') else None
                result['guard_rejections'].append({'attempt':attempt,'sql':sql,'error':str(error),'kind':type(error).__name__,'join_draft':proposal})
                if attempt:raise
                repair={'schema':ddl,'question':item['question'],'business_rules':item.get('evidence',''),
                        'original_answer':raw,'validation_feedback':policy.repair_feedback(error)}
                relevant=semantics.needs_semantic_repair_context(str(error))
                if arm!='previous' and relevant:repair['schema_semantics']=context['schema_semantics']
                if arm=='semantic_contract' and relevant:repair['question_contract']=context['question_contract']
                if proposal:repair['declared_key_join_draft']=proposal
                # Reproduce the frozen previous component repair representation exactly.
                content=('Database schema:\n'+ddl+'\nQuestion: '+item['question']+'\nExternal knowledge: '+item.get('evidence','')+'\nOriginal answer:\n'+raw+'\n'+policy.repair_feedback(error)) if arm=='previous' else json.dumps(repair,ensure_ascii=False)
                messages=[{'role':'system','content':policy.SQL_REPAIR_SYSTEM},{'role':'user','content':content}]
                continue
            result.update(sql=sql,accepted=True)
        except Exception as error:result['error']=type(error).__name__+': '+str(error)
        break
    return result


def main(out,development,run,development_arm):
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
    manifest=json.loads((out/'public_manifest.json').read_text(encoding='utf-8'));data=Path(manifest['data_directory'])
    protocol=json.loads((out/'protocol.json').read_text(encoding='utf-8'))
    assert development or development_arm is None
    assert hashlib.sha256((out/'public_manifest.json').read_bytes()).hexdigest()==protocol['manifest_sha256']
    expected={**{str(data/p):h for p,h in manifest['sha256'].items()},**{str(out/p):h for p,h in json.loads((out/'metadata_sha256.json').read_text()).items()}}
    for path,digest in expected.items():
        hashed=hashlib.sha256()
        with Path(path).open('rb') as source:
            while block:=source.read(8*1024*1024):hashed.update(block)
        assert hashed.hexdigest()==digest,'Input changed: '+path
    policy=load('semantic_previous_policy',out/'before/backend/apps/db/sql_reliability.py')
    old_ground=load('semantic_previous_ground',out/'before/backend/apps/db/sql_grounding.py')
    before=json.loads((out/'before_sha256.json').read_text())
    for relative in ['backend/apps/db/sql_reliability.py','backend/apps/db/sql_grounding.py']:
        assert hashlib.sha256((out/'before'/relative).read_bytes()).hexdigest()==before[relative]
    paths=[Path(__file__),REPO/'tools/benchmark_public_sql.py',REPO/'backend/apps/db/sql_semantics.py',REPO/'backend/apps/db/sql_grounding.py',REPO/'backend/apps/db/sql_reliability.py']
    if not development:
        frozen={str(p.relative_to(REPO)):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
        frozen['protocol_sha256']=hashlib.sha256((out/'protocol.json').read_bytes()).hexdigest()
        target=out/'holdout_code_freeze.json'
        if target.exists():assert json.loads(target.read_text())==frozen,'Candidate changed after first new generation'
        else:target.write_text(json.dumps(frozen,indent=2),encoding='utf-8')
    raw=(data/'questions.jsonl').read_text(encoding='utf-8')
    try:items=json.loads(raw)
    except ValueError:items=[json.loads(line) for line in raw.splitlines() if line.strip()]
    indices=manifest['selected_indices'] if not development else list(dict.fromkeys([2,63]+[i for i,x in enumerate(items) if x['question_id'] in [1498,1505,1507,1493]]))
    assert not development or not set(indices)&set(manifest['selected_indices']+manifest['system_selected_indices'])
    key=dict(line.split('=',1) for line in (REPO.parent/'validation.env').read_text().splitlines() if '=' in line)['MODEL_API_KEY']
    folder=out/(run if development else 'public_results');folder.mkdir(exist_ok=True)
    for position,index in enumerate(indices):
        item=items[index];dbpath=data/'databases'/(item['db_id']+'.sqlite');ddl=base.schema(dbpath)
        arms=protocol['arms'][position%3:]+protocol['arms'][:position%3]
        if development_arm:arms=[arm for arm in arms if arm==development_arm]
        for arm in arms:
            target=folder/f'{index:04d}_{arm}.json'
            if target.exists():continue
            start=time.monotonic();prediction=predict(item,ddl,arm,key,policy,old_ground,definitions(out,item['db_id']))
            row={'index':index,'question_id':item['question_id'],'db_id':item['db_id'],'arm':arm,'question':item['question'],
                 'prediction':prediction,'score':base.score(dbpath,item,prediction),'elapsed_s':time.monotonic()-start}
            target.write_text(json.dumps(row,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps({'position':position+1,'total':len(indices),'arm':arm,'index':index,'correct':row['score']['correct'],'seconds':round(row['elapsed_s'],2)}),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--out',type=Path,required=True);parser.add_argument('--development',action='store_true')
    parser.add_argument('--run',default='development_component_v1')
    parser.add_argument('--development-arm',choices=['previous','metadata_only','semantic_contract'])
    args=parser.parse_args();main(args.out,args.development,args.run,args.development_arm)
