"""Paired public SQL-component evaluation, without gold answers in model input.

Not SQLBot end-to-end accuracy and not the official BIRD leaderboard metric.
SQLite databases are opened read-only; no model-generated statements can write.
"""
import argparse
import hashlib
import importlib.util
import json
import math
import sqlite3
import sys
import time
import urllib.request
from contextlib import closing
from collections import Counter
from pathlib import Path

import sqlglot

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('sql_reliability', REPO/'backend/apps/db/sql_reliability.py')
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
SYSTEM = '''You generate read-only SQLite SQL from a database schema, a user question and optional external knowledge.
Use only the supplied schema. Preserve the question's filters, requested columns, ordering and limits.
Return exactly one JSON object {"sql":"complete SELECT or WITH query"}. Do not output explanations or Markdown.
If impossible, return {"success":false,"message":"reason"}.'''


def connection(path):
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro&immutable=1', uri=True)
    db.execute('PRAGMA query_only=ON')
    return closing(db)


def schema(path):
    with connection(path) as db:
        return '\n'.join(row[0]+';' for row in db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name") if row[0])


def execute(path, sql, seconds=15, max_rows=10000):
    # Same read-only and resource limits apply to reference and prediction.
    with connection(path) as db:
        started = time.monotonic()
        allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
        def authorizer(action, arg1, arg2, *_):
            if action not in allowed:
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_FUNCTION and (arg2 or '').lower() in {'load_extension','writefile','readfile'}:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        db.set_authorizer(authorizer)
        db.set_progress_handler(lambda: int(time.monotonic()-started>seconds), 10000)
        cursor = db.execute(sql)
        if cursor.description is None:
            raise ValueError('Not a result-producing query')
        rows = cursor.fetchmany(max_rows+1)
        if len(rows)>max_rows:
            raise ValueError('Result row limit exceeded')
        return rows


def cell_equal(a, b):
    if isinstance(a,int) and isinstance(b,int):
        return a==b
    if isinstance(a,(int,float)) and isinstance(b,(int,float)):
        return math.isclose(a,b,rel_tol=1e-6,abs_tol=1e-6)
    return type(a) is type(b) and a==b


def row_equal(a,b):
    return len(a)==len(b) and all(cell_equal(x,y) for x,y in zip(a,b))


def equivalent(gold, pred, ordered):
    if len(gold)!=len(pred):
        return False
    if ordered:
        return all(row_equal(a,b) for a,b in zip(gold,pred))
    if Counter(gold)==Counter(pred):
        return True
    # Tolerance can create overlapping candidates. A greedy match is incorrect;
    # use augmenting paths for a full multiset bijection, preserving duplicates.
    adjacency=[[j for j,p in enumerate(pred) if row_equal(row,p)] for row in gold]
    matched_gold={};matched_pred={}
    for root in range(len(gold)):
        stack=[root];seen_gold={root};parents={};free=None
        while stack and free is None:
            current=stack.pop()
            for candidate in adjacency[current]:
                if candidate in parents:continue
                parents[candidate]=current
                if candidate not in matched_pred:
                    free=candidate
                    break
                previous=matched_pred[candidate]
                if previous not in seen_gold:
                    seen_gold.add(previous);stack.append(previous)
        if free is None:return False
        while True:
            current=parents[free]
            previous=matched_gold.get(current)
            matched_gold[current]=free;matched_pred[free]=current
            if previous is None:break
            free=previous
    return True


def ask(messages, key, call_log):
    body = {'model':'Qwen2.5-7B-Instruct-local-nf4','messages':messages,
            'stream':False,'temperature':0,'max_tokens':768}
    request = urllib.request.Request('http://127.0.0.1:18802/v1/chat/completions',
        data=json.dumps(body).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
    start = time.monotonic()
    with urllib.request.urlopen(request,timeout=600) as response:
        result = json.load(response)
    call_log.append({'messages':messages,'response':result,'elapsed_s':time.monotonic()-start})
    return result['choices'][0]['message']['content']


def predict(item, ddl, improved, key):
    user = 'Database schema:\n'+ddl+'\nQuestion: '+item['question']+'\nExternal knowledge: '+item.get('evidence','')
    messages = [{'role':'system','content':SYSTEM},{'role':'user','content':user+(guard.SQL_RELIABILITY_GUIDANCE if improved else '')}]
    result = {'calls':[], 'sql':None, 'accepted':False, 'guard_rejections':[]}
    for attempt in range(2 if improved else 1):
        try:
            raw = ask(messages,key,result['calls'])
            normalized = guard.normalize_sql_answer(raw) if improved else raw
            answer = json.loads(normalized)
            if not isinstance(answer,dict) or answer.get('success') is False or not isinstance(answer.get('sql'),str):
                raise ValueError('No SQL answer')
            sql = answer['sql']
            if improved:
                try:
                    guard.validate_sql_reliability(sql,'sqlite')
                except guard.SQLReliabilityError as error:
                    result['guard_rejections'].append({'attempt':attempt,'sql':sql,'error':str(error)})
                    if attempt:
                        raise
                    messages = [{'role':'system','content':guard.SQL_REPAIR_SYSTEM},
                                {'role':'user','content':user+'\nOriginal answer:\n'+raw+'\n'+guard.repair_feedback(error)}]
                    continue
            result.update(sql=sql,accepted=True)
        except Exception as error:
            result['error'] = type(error).__name__+': '+str(error)
        break
    return result


def score(path, item, prediction):
    score = {'correct':False,'executable':False}
    try:
        gold = execute(path,item['SQL'])
        score.update(gold_rows=len(gold),gold_empty=not gold)
    except Exception as error:
        score.update(invalid_gold=True,gold_error=str(error))
        return score
    if not prediction['accepted']:
        return score
    try:
        pred = execute(path,prediction['sql'])
        ordered = bool(sqlglot.parse_one(item['SQL'],read='sqlite').args.get('order'))
        score.update(executable=True,pred_rows=len(pred),ordered=ordered,
                     correct=equivalent(gold,pred,ordered))
        # Actual rows stay in local evidence (public data); not model feedback.
        score.update(reference_rows=gold,predicted_rows=pred)
    except Exception as error:
        score['execution_error']=str(error)
    return score


def main(out):
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))
    manifest = json.loads((out/'public_manifest.json').read_text(encoding='utf-8'))
    data = out/'bird_data'
    # Integrity checks happen before any model request, including a resumed run.
    checked = {}
    for relative, expected in manifest['sha256'].items():
        digest = hashlib.sha256()
        with (data/relative).open('rb') as source:
            while block := source.read(8*1024*1024):
                digest.update(block)
        checked[relative] = digest.hexdigest()
        assert checked[relative]==expected, f'Dataset changed: {relative}'
    (out/'public_data_integrity.json').write_text(json.dumps(checked,indent=2),encoding='utf-8')
    raw = (data/'questions.jsonl').read_text(encoding='utf-8')
    try:
        items = json.loads(raw)
    except ValueError:
        items = [json.loads(line) for line in raw.splitlines() if line.strip()]
    env = dict(l.split('=',1) for l in (REPO.parent/'validation.env').read_text().splitlines() if '=' in l)
    hashes = {str(p.relative_to(REPO)):hashlib.sha256(p.read_bytes()).hexdigest() for p in
              [Path(__file__),REPO/'backend/apps/db/sql_reliability.py']}
    frozen_path = out/'public_code_freeze.json'
    if frozen_path.exists():
        assert json.loads(frozen_path.read_text())==hashes, 'Evaluation code changed after freeze'
    else:
        frozen_path.write_text(json.dumps(hashes,indent=2),encoding='utf-8')
    results_dir = out/'public_results'
    results_dir.mkdir(exist_ok=True)
    for position,index in enumerate(manifest['selected_indices']):
        item = items[index]
        path = data/'databases'/(item['db_id']+'.sqlite')
        ddl = schema(path)
        # Balance order to reduce timing bias; no caching or batching enabled.
        for arm in (['plain','guarded'] if position%2==0 else ['guarded','plain']):
            target = results_dir/f'{index:04d}_{arm}.json'
            if target.exists():
                continue # resume only; never regenerate an answered item
            start = time.monotonic()
            pred = predict({'question':item['question'],'evidence':item.get('evidence','')},ddl,arm=='guarded',env['MODEL_API_KEY'])
            result = {'index':index,'question_id':item.get('question_id',index),'db_id':item['db_id'],
                      'difficulty':item.get('difficulty','unknown'),'arm':arm,'question':item['question'],
                      'prediction':pred,'score':score(path,item,pred),'elapsed_s':time.monotonic()-start}
            target.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
            print(json.dumps({'position':position+1,'total':manifest['selected_count'],'index':index,'db':item['db_id'],
                              'arm':arm,'correct':result['score']['correct'],'elapsed_s':round(result['elapsed_s'],2)}),flush=True)


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--out',type=Path,required=True)
    main(parser.parse_args().out)
