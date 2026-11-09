"""Fresh holdout: frozen previous bundle vs schema-aware short-prompt bundle."""
import argparse
import hashlib
import importlib.util
import json
import sys
import time
import urllib.request
from pathlib import Path

REPO=Path(__file__).resolve().parents[1]


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);sys.modules[name]=module;spec.loader.exec_module(module)
    return module


base=load('grounded_base_evaluator',REPO/'tools/benchmark_public_sql.py')
ground=load('grounded_binding',REPO/'backend/apps/db/sql_grounding.py')
current=base.guard


def predict(item,ddl,arm,key,previous):
    old=arm=='previous_broad';plain=arm=='plain';policy=previous if old else current
    user='Database schema:\n'+ddl+'\nQuestion: '+item['question']+'\nExternal knowledge: '+item.get('evidence','')
    guidance='' if plain else policy.SQL_RELIABILITY_GUIDANCE if old else policy.SQL_GROUNDING_GUIDANCE
    if arm=='schema_guard':
        context={'database_type':'sqlite','database_engine':'SQLite','schema':ddl,'sample_data':'',
                 'business_rules':item.get('evidence',''),'terminologies':'','curated_examples':'','custom_prompt':'',
                 'language':'English','row_limit':None}
        task={'question':item['question'],'business_rules':item.get('evidence',''),'generate_title':False}
        messages=[{'role':'system','content':current.SQL_GENERATION_SYSTEM},
                  {'role':'user','content':json.dumps(context,ensure_ascii=False)},
                  {'role':'user','content':json.dumps(task,ensure_ascii=False)+'\n'+guidance}]
    else:messages=[{'role':'system','content':base.SYSTEM},{'role':'user','content':user+guidance}]
    result={'calls':[],'sql':None,'accepted':False,'guard_rejections':[]}
    for attempt in range(1 if plain else 2):
        try:
            raw=base.ask(messages,key,result['calls']);answer=json.loads(raw if plain else policy.normalize_sql_answer(raw))
            if not isinstance(answer,dict) or answer.get('success') is False or not isinstance(answer.get('sql'),str):
                raise ValueError('No SQL answer')
            sql=answer['sql']
            try:
                if not plain:
                    policy.validate_sql_reliability(sql,'sqlite')
                    if not old:ground.validate_sql_grounding(sql,ddl,'sqlite')
            except (policy.SQLReliabilityError,ground.SQLGroundingError) as error:
                result['guard_rejections'].append({'attempt':attempt,'sql':sql,'error':str(error),'kind':type(error).__name__})
                if attempt:raise
                messages=[{'role':'system','content':policy.SQL_REPAIR_SYSTEM},
                          {'role':'user','content':user+'\nOriginal answer:\n'+raw+'\n'+policy.repair_feedback(error)}]
                continue
            result.update(sql=sql,accepted=True)
        except Exception as error:result['error']=type(error).__name__+': '+str(error)
        break
    return result


def main(out):
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
    manifest=json.loads((out/'public_manifest.json').read_text(encoding='utf-8'));data=Path(manifest['data_directory'])
    protocol=json.loads((out/'holdout_protocol.json').read_text(encoding='utf-8'))
    assert protocol['manifest_sha256']==hashlib.sha256((out/'public_manifest.json').read_bytes()).hexdigest()
    for relative,expected in manifest['sha256'].items():
        digest=hashlib.sha256()
        with (data/relative).open('rb') as source:
            while block:=source.read(8*1024*1024):digest.update(block)
        assert digest.hexdigest()==expected, 'Dataset changed: '+relative
    previous_path=out/'before/backend/apps/db/sql_reliability.py'
    previous=load('previous_frozen_reliability',previous_path)
    assert hashlib.sha256(previous_path.read_bytes()).hexdigest()==json.loads((out/'before_sha256.json').read_text())['backend/apps/db/sql_reliability.py']
    paths=[Path(__file__),REPO/'tools/benchmark_public_sql.py',REPO/'backend/apps/db/sql_reliability.py',REPO/'backend/apps/db/sql_grounding.py']
    freeze={str(p.relative_to(REPO)):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    freeze['protocol_sha256']=hashlib.sha256((out/'holdout_protocol.json').read_bytes()).hexdigest()
    target=out/'holdout_code_freeze.json'
    if target.exists():assert json.loads(target.read_text())==freeze, 'Code changed after first holdout generation'
    else:target.write_text(json.dumps(freeze,indent=2),encoding='utf-8')
    raw=(data/'questions.jsonl').read_text(encoding='utf-8')
    try:items=json.loads(raw)
    except ValueError:items=[json.loads(line) for line in raw.splitlines() if line.strip()]
    key=dict(line.split('=',1) for line in (REPO.parent/'validation.env').read_text().splitlines() if '=' in line)['MODEL_API_KEY']
    folder=out/'public_results';folder.mkdir(exist_ok=True)
    for position,index in enumerate(manifest['selected_indices']):
        item=items[index];path=data/'databases'/(item['db_id']+'.sqlite');ddl=base.schema(path)
        arms=protocol['arms'][position%3:]+protocol['arms'][:position%3]
        for arm in arms:
            target=folder/f'{index:04d}_{arm}.json'
            if target.exists():continue
            started=time.monotonic()
            prediction=predict({'question':item['question'],'evidence':item.get('evidence','')},ddl,arm,key,previous)
            result={'index':index,'question_id':item['question_id'],'db_id':item['db_id'],'arm':arm,
                    'question':item['question'],'difficulty':item.get('difficulty','unknown'),
                    'prediction':prediction,'score':base.score(path,item,prediction),'elapsed_s':time.monotonic()-started}
            target.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps({'position':position+1,'total':len(manifest['selected_indices']),'arm':arm,'index':index,
                              'correct':result['score']['correct'],'seconds':round(result['elapsed_s'],2)}),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--out',type=Path,required=True)
    main(parser.parse_args().out)
