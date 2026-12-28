"""Offline-capable bootstrap of a separately owned, empty SQLBot deployment."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

HERE=Path(__file__).resolve().parent
IMAGE='dataease/sqlbot@sha256:1a573b42481b4cf95ac225ed9e93fbc6821d56f1ced859f779c0e014df24acb4'
REVISION='d9e49802f3e92d09ee94ab9ccc5e457f207a8959'
DATABASE='olist_business_validation'
MOUNTS=['apps/db/db.py','apps/db/sql_reliability.py','apps/chat/task/llm.py','apps/db/metric_query.py',
        'apps/db/sql_grounding.py','apps/db/fact_metrics.py','apps/db/spoken_scope.py',
        'templates/template.yaml','templates/sql_examples/PostgreSQL.yaml',
        'apps/db/sql_semantics.py','apps/datasource/crud/datasource.py']
# Explicitly include only versioned profiles, never arbitrary local files.
MOUNTS += ['business_profiles/air-v1.json', 'business_profiles/crossings-v1.json', 'business_profiles/energy-v1.json', 'business_profiles/factory-v1.json', 'business_profiles/flights-v1.json', 'business_profiles/garment-v1.json', 'business_profiles/inspections-v1.json', 'business_profiles/library-v1.json', 'business_profiles/mobility-v1.json', 'business_profiles/recovery-v1.json', 'business_profiles/rides-v1.json', 'business_profiles/road-v1.json', 'business_profiles/seismic-v1.json', 'business_profiles/service-v1.json', 'business_profiles/steel-v1.json']
sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
load=lambda p:json.loads(p.read_text(encoding='utf-8-sig'))

def write(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.pending')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
    os.replace(temporary,path)

def validate_project(value):
    if not re.fullmatch(r'sqlbot-clean-[a-z0-9][a-z0-9-]{0,35}',value):raise ValueError('Use a dedicated sqlbot-clean-... project name')
    return value

def new_admin_password():
    # Native SQLBot requires 8..20 characters, with all four character classes.
    return 'Cl2_'+secrets.token_urlsafe(10)

def checked_files(source,data):
    manifest=load(source/'release-manifest.json')
    for relative,digest in manifest['files'].items():
        path=(source/relative).resolve()
        if not path.is_relative_to(source.resolve()) or sha(path)!=digest:raise ValueError('Fixed source mismatch: '+relative)
    official=load(source/'acceptance/source_manifest.json')
    if official['revision']!=REVISION:raise ValueError('Unrecognized public data revision')
    for name,entry in official['files'].items():
        if Path(name).name!=name or sha(data/name)!=entry['sha256']:raise ValueError('Public data bytes differ: '+name)
    return official

def fetch_data(source,data):
    source=Path(source).resolve();data=Path(data).resolve()
    manifest=load(source/'release-manifest.json')
    if sha(source/'acceptance/source_manifest.json')!=manifest['files']['acceptance/source_manifest.json']:raise ValueError('Public source manifest changed')
    official=load(source/'acceptance/source_manifest.json')
    if official['revision']!=REVISION:raise ValueError('Unrecognized public data revision')
    data.mkdir(parents=True,exist_ok=True)
    downloaded=0
    for name,entry in official['files'].items():
        if Path(name).name!=name:raise ValueError('Invalid public filename')
        target=data/name
        if target.exists():
            if sha(target)!=entry['sha256']:raise ValueError('Existing data hash mismatch; preserve and inspect '+name)
            continue
        prefix='https://raw.githubusercontent.com/olist/work-at-olist-data/'+REVISION+'/'
        if not entry['url'].startswith(prefix):raise ValueError('Untrusted public data URL')
        with urllib.request.urlopen(entry['url'],timeout=120) as response:raw=response.read()
        if hashlib.sha256(raw).hexdigest()!=entry['sha256']:raise ValueError('Downloaded public bytes differ')
        temp=target.with_name(target.name+'.pending');temp.write_bytes(raw);os.replace(temp,target);downloaded+=1
    print(json.dumps({'verified_public_files':len(official['files']),'downloaded_files':downloaded}),flush=True)


class Deployment:
    def __init__(self,state_dir):
        self.root=Path(state_dir).resolve();self.path=self.root/'deployment.json'
        self.state=load(self.path) if self.path.exists() else None
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def save(self):write(self.path,self.state)

    def run(self,args,stdin=None,allow_failure=False):
        result=subprocess.run(args,input=stdin,capture_output=True)
        if result.returncode and not allow_failure:
            self.root.mkdir(parents=True,exist_ok=True)
            with (self.root/'private-diagnostics.log').open('ab') as f:
                f.write(('exit='+str(result.returncode)+'\n').encode()+result.stdout+b'\n'+result.stderr+b'\n')
            raise RuntimeError('Local operation failed; inspect private-diagnostics.log (credentials are never printed)')
        return result

    def inspect(self,kind,name):
        p=self.run(['docker',kind,'inspect',name],allow_failure=True)
        if not p.returncode:return json.loads(p.stdout)[0]
        # A daemon/permission failure must not be mistaken for an absent object.
        if not any(v in p.stderr.decode(errors='replace').lower() for v in ['no such','not found']):raise RuntimeError('Docker inspection unavailable')
        return None

    def assert_owned(self):
        if not self.state or self.state.get('format')!=1:raise ValueError('Missing deployment ownership state')
        project=validate_project(self.state['project'])
        container=self.inspect('container',project)
        if container and container['Config']['Labels'].get('com.docker.compose.project')!=project:raise ValueError('Container belongs to another project')
        for name in self.state['volumes']:
            volume=self.inspect('volume',name)
            if volume and (volume.get('Labels') or {}).get('com.docker.compose.project')!=project:raise ValueError('Volume belongs to another project')
        if container:
            actual={m['Name'] for m in container['Mounts'] if m['Type']=='volume'}
            if actual!=set(self.state['volumes']):raise ValueError('Unexpected persistent volumes; do not adopt them')
        return container

    def initialize(self,args):
        project=validate_project(args.project);source=Path(args.source_root).resolve();data=Path(args.data_dir).resolve()
        if self.root.is_relative_to(HERE.parents[1]):raise ValueError('Private state must stay outside the source repository')
        if self.path.exists():
            if not (self.state['project']==project and self.state['source_root']==str(source) and self.state['data_dir']==str(data) and self.state['port']==args.port and self.state['mcp_port']==args.mcp_port):raise ValueError('Existing deployment parameters differ; do not overwrite')
            self.assert_owned();checked_files(source,data);return
        if self.root.exists() and any(self.root.iterdir()):raise ValueError('New private state directory must be empty')
        checked_files(source,data)
        if args.port==args.mcp_port or not all(1024<=p<=65535 for p in [args.port,args.mcp_port]):raise ValueError('Distinct unprivileged ports required')
        self.root.mkdir(parents=True,exist_ok=True)
        if not self.inspect('image',IMAGE):raise ValueError('Pinned image is not cached; install the exact image separately')
        names=[project+'-'+suffix for suffix in ['pg','data','images','logs']]
        if self.inspect('container',project) or any(self.inspect('volume',n) for n in names):raise ValueError('Clean deployment requires unused container and volume names')
        for port in [args.port,args.mcp_port]:
            with socket.socket() as s:s.bind(('127.0.0.1',port))
        model_env=dict(line.split('=',1) for line in Path(args.model_env).read_text(encoding='utf-8').splitlines() if '=' in line)
        request=urllib.request.Request('http://127.0.0.1:18802/v1/models',headers={'Authorization':'Bearer '+model_env['MODEL_API_KEY']})
        with self.opener.open(request,timeout=5) as response:models=json.load(response)
        if not any(m.get('id')=='Qwen2.5-7B-Instruct-local-nf4' for m in models.get('data',[])):raise ValueError('Expected local model is not ready')
        config={'SECRET_KEY':secrets.token_urlsafe(48),'POSTGRES_PASSWORD':secrets.token_urlsafe(32),
                'DEFAULT_PWD':new_admin_password(),'READER_PASSWORD':secrets.token_urlsafe(24),
                'MODEL_API_KEY':model_env['MODEL_API_KEY']}
        (self.root/'private.env').write_text(''.join(k+'='+v+'\n' for k,v in config.items()),encoding='utf-8')
        self.state={'format':1,'project':project,'port':args.port,'mcp_port':args.mcp_port,'source_root':str(source),'data_dir':str(data),
                    'volumes':names,'source_manifest_sha256':sha(source/'release-manifest.json'),'model_url':'http://host.docker.internal:18802/v1',
                    'model_name':'Qwen2.5-7B-Instruct-local-nf4','clean_names_absent_verified':True,'terms':{},'examples':{}}
        self.save();self.compose()
        print(json.dumps({'initialized':project,'fresh_secret_file_created':True,'port':args.port}),flush=True)

    @property
    def env(self):return dict(line.split('=',1) for line in (self.root/'private.env').read_text().splitlines() if '=' in line)

    def compose(self):
        source=Path(self.state['source_root']);project=self.state['project']
        bindings={str(self.state['workspace_id'])+':'+str(self.state['datasource_id']):'olist-v1'} if 'datasource_id' in self.state else {}
        mounts=[str(source/'SQLBot/backend'/name)+':/opt/sqlbot/app/'+name+':ro' for name in MOUNTS]
        mounts.append(str(source/'SQLBot/tools/business_profiles/olist.json')+':/opt/sqlbot/app/business_profiles/olist.json:ro')
        targets=['/var/lib/postgresql/data','/opt/sqlbot/data','/opt/sqlbot/images','/opt/sqlbot/app/logs']
        volumes={key:{'name':name} for key,name in zip(['pg','data','images','logs'],self.state['volumes'])}
        env={'POSTGRES_SERVER':'localhost','POSTGRES_PORT':'5432','POSTGRES_DB':'sqlbot','POSTGRES_USER':'root',
             'POSTGRES_PASSWORD':'${POSTGRES_PASSWORD}','SECRET_KEY':'${SECRET_KEY}','DEFAULT_PWD':'${DEFAULT_PWD}',
             'SERVER_IMAGE_HOST':f"http://127.0.0.1:{self.state['mcp_port']}/images/",'FRONTEND_HOST':f"http://127.0.0.1:{self.state['port']}",
             'BACKEND_CORS_ORIGINS':f"http://127.0.0.1:{self.state['port']}",'LOG_LEVEL':'INFO',
             'HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1','SQLBOT_METRIC_BINDINGS':json.dumps(bindings)}
        value={'services':{'sqlbot':{'image':IMAGE,'container_name':project,'restart':'no','mem_limit':'4g','cpus':2.0,
               'ports':[f"127.0.0.1:{self.state['port']}:8000",f"127.0.0.1:{self.state['mcp_port']}:8001"],
               'environment':env,'volumes':[key+':'+target for key,target in zip(volumes,targets)]+mounts}},'volumes':volumes}
        write(self.root/'compose.json',value)

    def compose_command(self,*args):
        return ['docker','compose','-p',self.state['project'],'--env-file',str(self.root/'private.env'),'-f',str(self.root/'compose.json'),*args]

    def start(self):
        self.assert_owned();source=Path(self.state['source_root'])
        if sha(source/'release-manifest.json')!=self.state['source_manifest_sha256']:raise ValueError('Source release changed')
        checked_files(source,Path(self.state['data_dir']));self.compose()
        self.run(self.compose_command('up','-d','--no-build','--pull','never'))
        deadline=time.monotonic()+240
        while time.monotonic()<deadline:
            c=self.assert_owned()
            if c and c['State'].get('Health',{}).get('Status')=='healthy':return
            time.sleep(2)
        raise TimeoutError('New container did not become healthy; preserve logs and volumes')

    def script(self,code,payload=None):
        self.assert_owned()
        raw=json.dumps(payload or {},ensure_ascii=False).encode()
        p=self.run(['docker','exec','-i',self.state['project'],'/opt/sqlbot/app/.venv/bin/python','-c',code],raw)
        return json.loads(p.stdout.decode().strip().splitlines()[-1])

    def encrypt(self,values,datasource=False):
        if datasource:code='import sys,json;from apps.datasource.utils.utils import aes_encrypt;print(json.dumps(aes_encrypt(json.dumps(json.load(sys.stdin))).decode()))'
        else:code='import json,sys,asyncio;from common.utils.crypto import sqlbot_encrypt\nasync def f():return [await sqlbot_encrypt(v) for v in json.load(sys.stdin)]\nprint(json.dumps(asyncio.run(f())))'
        return self.script(code,values)

    def api(self,path,body=None,method=None,auth=True):
        headers={'Accept-Language':'zh-CN'}
        if auth:headers['X-SQLBOT-TOKEN']='Bearer '+self.state['token']
        if isinstance(body,bytes):headers['Content-Type']='application/x-www-form-urlencoded';raw=body
        elif body is not None:headers['Content-Type']='application/json';raw=json.dumps(body,ensure_ascii=False).encode()
        else:raw=None
        req=urllib.request.Request(f"http://127.0.0.1:{self.state['port']}/api/v1"+path,raw,headers,method=method)
        try:
            with self.opener.open(req,timeout=180) as response:value=json.load(response)
        except urllib.error.HTTPError as error:
            # Response bodies may contain encrypted configuration. Keep them
            # private and expose only status/path in the caller's console.
            (self.root/'private-api-error.json').write_bytes(error.read())
            raise RuntimeError(f'New deployment API {path}: HTTP {error.code}') from None
        if isinstance(value,dict) and 'code' in value and 'data' in value:
            if value['code']!=0:
                write(self.root/'private-api-error.json',value);raise RuntimeError('New deployment API rejected '+path)
            return value['data']
        return value

    def login(self):
        for password in [self.env['DEFAULT_PWD'],'SQLBot@123456']:
            values=self.encrypt(['admin',password])
            try:
                result=self.api('/login/access-token',urllib.parse.urlencode({'username':values[0],'password':values[1]}).encode(),auth=False)
            except RuntimeError:
                if password=='SQLBot@123456':raise
                continue
            self.state['token']=result['access_token'];self.save()
            if password=='SQLBot@123456':
                values=self.encrypt(['admin',password,self.env['DEFAULT_PWD']])
                self.api('/login/change-pwd',{'account':values[0],'pwd':values[1],'new_pwd':values[2]})
            self.state['password_initialized']=True;self.save();return self.api('/user/info')

    def seed(self,interrupt=False):
        self.assert_owned();checked_files(Path(self.state['source_root']),Path(self.state['data_dir']))
        result=self.script('''import json,sys,os,psycopg2
from psycopg2 import sql
p=json.load(sys.stdin);c=psycopg2.connect(host='127.0.0.1',dbname='postgres',user='root',password=os.environ['POSTGRES_PASSWORD'])
with c.cursor() as x:
 x.execute("SELECT shobj_description(oid,'pg_authid') FROM pg_roles WHERE rolname='review_reader'");r=x.fetchone()
 if r:assert r[0]==p['marker'],'Unrelated reader role'
 else:
  x.execute('CREATE ROLE review_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD %s',(p['password'],))
  x.execute('COMMENT ON ROLE review_reader IS %s',(p['marker'],))
 x.execute('ALTER ROLE review_reader SET default_transaction_read_only=on')
 x.execute("ALTER ROLE review_reader SET statement_timeout='30s'")
c.commit();c.close();print(json.dumps({'reader_initialized':True}))''',{'marker':'owned '+self.state['project'],'password':self.env['READER_PASSWORD']})
        self.run(['docker','exec',self.state['project'],'mkdir','-p','/tmp/olist-scope/data'])
        source=Path(self.state['source_root']);data=Path(self.state['data_dir'])
        files=[(source/'acceptance/source_manifest.json','/tmp/olist-scope/source_manifest.json'),(HERE/'seed_database.py','/tmp/olist-scope/seed_database.py')]
        files += [(data/name,'/tmp/olist-scope/data/'+name) for name in load(source/'acceptance/source_manifest.json')['files']]
        for src,target in files:self.run(['docker','cp',str(src),self.state['project']+':'+target])
        code="import os,sys,json;from pathlib import Path;p=json.load(sys.stdin);os.environ['SQLBOT_SEED_ROOT']='/tmp/olist-scope';os.environ['SQLBOT_READER_PASSWORD']=p['password'];os.environ['SQLBOT_SEED_FAIL_AFTER_TABLE']='orders' if p['interrupt'] else '';exec(compile(Path('/tmp/olist-scope/seed_database.py').read_text(),'/tmp/olist-scope/seed_database.py','exec'))"
        self.script(code,{'password':self.env['READER_PASSWORD'],'interrupt':interrupt})
        result=self.script("import json;from pathlib import Path;print(json.dumps(json.loads(Path('/tmp/olist-scope/seed_result.json').read_text())))")
        write(self.root/'seed_result.json',result)
        print(json.dumps({'seeded_rows':sum(v['rows'] for v in result['tables'].values()),'source_revision':REVISION}),flush=True)

    def views(self):
        path=Path(self.state['source_root'])/'SQLBot/tools/business_profiles/olist_views.sql'
        result=self.script('''import json,sys,os,psycopg2
p=json.load(sys.stdin);c=psycopg2.connect(host='127.0.0.1',dbname='olist_business_validation',user='root',password=os.environ['POSTGRES_PASSWORD'])
with c.cursor() as x:
 x.execute("SELECT shobj_description(oid,'pg_database') FROM pg_database WHERE datname=current_database()")
 assert x.fetchone()[0]=='SQLBot isolated Olist business source='+p['revision']
 x.execute(p['sql'])
 x.execute('REVOKE CREATE ON SCHEMA public FROM PUBLIC')
 x.execute('REVOKE TEMP ON DATABASE olist_business_validation FROM PUBLIC')
 x.execute('SELECT COUNT(*),COUNT(DISTINCT order_id) FROM business.order_metrics');orders=x.fetchone();assert orders==(99441,99441)
 x.execute('SELECT COUNT(*) FROM business.delivered_items');items=x.fetchone()[0];assert items==110197
 x.execute('SELECT COUNT(*) FROM business.delivered_payments');payments=x.fetchone()[0];assert payments==100756
c.commit();c.close();print(json.dumps({'order_rows':orders[0],'item_rows':items,'payment_rows':payments}))''',{'sql':path.read_text(encoding='utf-8'),'revision':REVISION})
        write(self.root/'view_result.json',result)

    def configure(self):
        info=self.login()
        if 'origin_workspace' not in self.state:self.state['origin_workspace']=info['oid'];self.save()
        models=self.api('/system/aimodel');named=[m for m in models if m['name']=='Olist本地模型']
        if len(named)>1 or len(models)>1:raise ValueError('Unexpected model configuration in clean deployment')
        if not named:
            values=self.encrypt([self.env['MODEL_API_KEY'],self.state['model_url']])
            model=self.api('/system/aimodel',{'name':'Olist本地模型','model_type':0,'base_model':self.state['model_name'],'supplier':15,'protocol':1,'default_model':True,'api_key':values[0],'api_domain':values[1],'config_list':[]})
        else:model=named[0]
        self.state['model_id']=model['id'];self.save()
        workspaces=self.api('/user/ws');named=[w for w in workspaces if w['name']=='Olist经营分析']
        if len(named)>1:raise ValueError('Duplicate owned workspaces')
        workspace=named[0] if named else self.api('/system/workspace',{'name':'Olist经营分析'})
        self.state['workspace_id']=workspace['id'];self.save()
        self.api('/user/ws/'+str(workspace['id']),method='PUT')
        self.api('/system/aimodel/'+str(model['id'])+'/ws_mapping',[str(workspace['id'])],method='PUT')
        datasets=self.api('/datasource/list');named=[d for d in datasets if d['name']=='Olist经营分析（业务口径）']
        if len(named)>1 or len(datasets)>1:raise ValueError('Unexpected datasource in clean workspace')
        if not named:
            conf={'host':'127.0.0.1','port':5432,'username':'review_reader','password':self.env['READER_PASSWORD'],'database':DATABASE,'dbSchema':'business','timeout':20}
            ds={'name':'Olist经营分析（业务口径）','description':'固定公开Olist历史数据；BRL；无实时、成本、退款、库存、汇率。','type':'pg','oid':workspace['id'],'configuration':self.encrypt(conf,True),'tables':[]}
            tables=self.api('/datasource/getTablesByConf',{**ds,'id':0,'create_by':info['id'],'status':'','num':'','create_time':None})
            assert {t['tableName'] for t in tables}=={'order_metrics','delivered_items','delivered_payments'}
            ds['tables']=[{'table_name':t['tableName'],'table_comment':t.get('tableComment') or '', 'custom_comment':t.get('tableComment') or '', 'checked':True} for t in tables]
            datasource=self.api('/datasource/add',ds)
        else:datasource=named[0]
        self.state['datasource_id']=datasource['id'];self.save()
        self.metadata();self.native_profile()
        self.api('/user/ws/'+str(self.state['origin_workspace']),method='PUT')
        self.compose()
        print(json.dumps({'workspace':str(workspace['id']),'datasource':str(datasource['id']),'dynamic_binding_written':True}),flush=True)

    def metadata(self):
        hidden={'order_metrics':{'gmv_brl','payment_brl','buyer_id','ordering_user_id'},'delivered_items':{'gmv_brl'},'delivered_payments':{'payment_brl'}}
        ds=str(self.state['datasource_id']);tables=self.api('/datasource/tableList/'+ds,{})
        assert {t['table_name'] for t in tables}==set(hidden)
        for t in tables:
            for f in self.api('/datasource/fieldList/'+ds+'/'+str(t['id']),{'fieldName':''}):
                self.api('/datasource/editField',{**f,'checked':f['field_name'] not in hidden[t['table_name']],'custom_comment':f.get('field_comment') or f.get('custom_comment') or ''})

    def native_profile(self):
        profile=load(Path(self.state['source_root'])/'SQLBot/tools/business_profiles/olist.json');ds=int(self.state['datasource_id'])
        # Query before each resumed create: committed-but-unrecorded API calls
        # are recovered by unique native identity instead of blindly repeated.
        terms=self.api('/system/terminology/page/1/1000')['data']
        by_word={t['word']:t for t in terms}
        for t in profile['terms']:
            payload={**t,'enabled':True,'specific_ds':True,'datasource_ids':[ds]}
            old=by_word.get(t['word'])
            if old and old['description']==t['description'] and sorted(old.get('other_words') or [])==sorted(t['other_words']) and old['enabled'] and old['specific_ds'] and list(map(int,old['datasource_ids']))==[ds]:
                self.state['terms'][t['word']]=old['id'];self.save();continue
            if old:payload['id']=int(old['id'])
            ident=self.api('/system/terminology',payload,method='PUT');self.state['terms'][t['word']]=ident;self.save()
        examples=self.api('/system/data-training/page/1/1000')['data']
        by_question={t['question']:t for t in examples}
        for t in profile['examples']:
            payload={**t,'enabled':True,'datasource':ds}
            old=by_question.get(t['question'])
            if old and old['description']==t['description'] and old['enabled'] and int(old['datasource'])==ds:
                self.state['examples'][t['question']]=old['id'];self.save();continue
            if old:payload['id']=int(old['id'])
            ident=self.api('/system/data-training',payload,method='PUT');self.state['examples'][t['question']]=ident;self.save()

    def restart(self):
        self.assert_owned();self.run(self.compose_command('restart'));self.start()

    def up(self,args):
        self.initialize(args);self.start();self.seed();self.views();self.configure();self.start()


def main():
    parser=argparse.ArgumentParser();parser.add_argument('mode',choices=['init','up','fetch-data','start','seed','interrupt-seed','views','configure','restart'])
    parser.add_argument('--state-dir',required=True);parser.add_argument('--project');parser.add_argument('--source-root');parser.add_argument('--data-dir');parser.add_argument('--model-env');parser.add_argument('--port',type=int,default=18810);parser.add_argument('--mcp-port',type=int,default=18811)
    args=parser.parse_args();d=Deployment(args.state_dir)
    if args.mode in ['init','up']:
        if not all([args.project,args.source_root,args.data_dir,args.model_env]):parser.error('init needs project, source-root, data-dir and model-env')
        d.up(args) if args.mode=='up' else d.initialize(args)
    elif args.mode=='fetch-data':
        if not args.source_root or not args.data_dir:parser.error('fetch-data needs source-root and data-dir')
        fetch_data(args.source_root,args.data_dir)
    elif args.mode=='start':d.start()
    elif args.mode in ['seed','interrupt-seed']:d.seed(args.mode=='interrupt-seed')
    elif args.mode=='views':d.views()
    elif args.mode=='configure':d.configure()
    elif args.mode=='restart':d.restart()

if __name__=='__main__':main()
