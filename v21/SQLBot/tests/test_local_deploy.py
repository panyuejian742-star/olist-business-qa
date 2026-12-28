"""Deployment must refuse foreign state and bind only its own resources."""
import importlib.util
import json
from pathlib import Path
import subprocess
import ast
import re
import pytest

path=Path(__file__).resolve().parents[1]/'tools/local_deploy/deploy.py'
spec=importlib.util.spec_from_file_location('local_deploy',path)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


@pytest.mark.parametrize('name',['sqlbot-review','sqlbot-clean-../x','sqlbot-clean-X','sqlbot-clean-a;pwd','edgeguard','sqlbot-clean-'])
def test_unowned_or_invalid_project_names_are_rejected(name):
    with pytest.raises(ValueError):module.validate_project(name)

def test_generated_admin_password_matches_native_schema_rule():
    schema=path.parents[2]/'backend/apps/system/schemas/system_schema.py'
    tree=ast.parse(schema.read_text(encoding='utf-8'))
    assignment=next(n for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='PWD_REGEX' for t in n.targets))
    rule=re.compile(ast.literal_eval(assignment.value.args[0]))
    assert all(rule.fullmatch(module.new_admin_password()) for _ in range(128))


def deployment(tmp_path):
    d=module.Deployment(tmp_path/'private')
    d.state={'format':1,'project':'sqlbot-clean-test','volumes':['sqlbot-clean-test-'+n for n in ['pg','data','images','logs']],
             'source_root':str(tmp_path/'source with spaces'),'port':18810,'mcp_port':18811,'workspace_id':'987654321012345678','datasource_id':7}
    return d


def owned(d):
    return {'Config':{'Labels':{'com.docker.compose.project':d.state['project']}},'Mounts':[{'Type':'volume','Name':n} for n in d.state['volumes']]}


def test_existing_foreign_container_is_never_adopted(tmp_path,monkeypatch):
    d=deployment(tmp_path);c=owned(d);c['Config']['Labels']['com.docker.compose.project']='other'
    monkeypatch.setattr(d,'inspect',lambda kind,name:c)
    with pytest.raises(ValueError,match='another project'):d.assert_owned()


def test_existing_foreign_volume_is_never_adopted(tmp_path,monkeypatch):
    d=deployment(tmp_path)
    monkeypatch.setattr(d,'inspect',lambda kind,name:owned(d) if kind=='container' else {'Labels':{'com.docker.compose.project':'other'}})
    with pytest.raises(ValueError,match='Volume belongs'):d.assert_owned()


def test_owned_container_with_extra_volume_is_rejected(tmp_path,monkeypatch):
    d=deployment(tmp_path);c=owned(d);c['Mounts'].append({'Type':'volume','Name':'sqlbot-review-pg'})
    monkeypatch.setattr(d,'inspect',lambda kind,name:c if kind=='container' else {'Labels':{'com.docker.compose.project':d.state['project']}})
    with pytest.raises(ValueError,match='Unexpected persistent'):d.assert_owned()


def test_owned_exact_resources_are_reusable_without_replacement(tmp_path,monkeypatch):
    d=deployment(tmp_path);c=owned(d)
    monkeypatch.setattr(d,'inspect',lambda kind,name:c if kind=='container' else {'Labels':{'com.docker.compose.project':d.state['project']}})
    assert d.assert_owned() is c


def test_docker_access_failure_is_not_treated_as_absent_resource(tmp_path,monkeypatch):
    d=deployment(tmp_path)
    monkeypatch.setattr(d,'run',lambda *a,**k:subprocess.CompletedProcess([],1,b'',b'permission denied'))
    with pytest.raises(RuntimeError,match='inspection unavailable'):d.inspect('container',d.state['project'])


def test_compose_uses_dynamic_ids_local_ports_and_only_private_placeholders(tmp_path):
    d=deployment(tmp_path);d.compose();value=module.load(d.root/'compose.json');service=value['services']['sqlbot']
    assert json.loads(service['environment']['SQLBOT_METRIC_BINDINGS'])=={'987654321012345678:7':'olist-v1'}
    assert service['ports']==['127.0.0.1:18810:8000','127.0.0.1:18811:8001']
    assert service['environment']['POSTGRES_PASSWORD']=='${POSTGRES_PASSWORD}'
    assert service['environment']['HF_HUB_OFFLINE']=='1'
    assert all(v['name'].startswith('sqlbot-clean-test-') for v in value['volumes'].values())
    # The named log volume must remain writable; only host source mounts are
    # code and must be read-only. Check every bind and its expected count.
    binds=[m for m in service['volumes'] if not m.startswith(('pg:','data:','images:','logs:'))]
    expected = {
        "apps/db/db.py", "apps/db/sql_reliability.py", "apps/chat/task/llm.py",
        "apps/db/metric_query.py", "apps/db/sql_grounding.py", "apps/db/fact_metrics.py",
        "apps/db/spoken_scope.py", "templates/template.yaml", "templates/sql_examples/PostgreSQL.yaml",
        "apps/db/sql_semantics.py", "apps/datasource/crud/datasource.py", "business_profiles/olist.json",
    }
    expected.update(f"business_profiles/{key}-v1.json" for key in (
        "air crossings energy factory flights garment inspections library mobility recovery "
        "rides road seismic service steel").split())
    assert len(binds) == len(expected) == 27
    assert all(m.endswith(':ro') for m in binds)
    assert {m.split(":/opt/sqlbot/app/")[1][:-3] for m in binds} == expected
    assert 'sqlbot-review' not in json.dumps(value)


def test_public_data_hash_mismatch_is_not_silently_replaced(tmp_path):
    source=tmp_path/'source';data=tmp_path/'data';(source/'acceptance').mkdir(parents=True);data.mkdir()
    module.write(source/'release-manifest.json',{'files':{}})
    module.write(source/'acceptance/source_manifest.json',{'revision':module.REVISION,'files':{'orders.csv':{'sha256':'0'*64}}})
    target=data/'orders.csv';target.write_bytes(b'unexpected source')
    with pytest.raises(ValueError,match='Public data bytes differ'):module.checked_files(source,data)
    assert target.read_bytes()==b'unexpected source'


def test_fixed_source_paths_cannot_escape_release_root(tmp_path):
    source=tmp_path/'source';source.mkdir();outside=tmp_path/'outside.txt';outside.write_text('x')
    module.write(source/'release-manifest.json',{'files':{'../outside.txt':module.sha(outside)}})
    with pytest.raises(ValueError,match='Fixed source mismatch'):module.checked_files(source,tmp_path/'data')


def test_cached_official_data_never_requires_network(tmp_path,monkeypatch):
    source=tmp_path/'source';data=tmp_path/'data';(source/'acceptance').mkdir(parents=True);data.mkdir()
    target=data/'orders.csv';target.write_bytes(b'public fixture')
    module.write(source/'acceptance/source_manifest.json',{'revision':module.REVISION,'files':{'orders.csv':{'sha256':module.sha(target),'url':'not-needed-for-cached-data'}}})
    module.write(source/'release-manifest.json',{'files':{'acceptance/source_manifest.json':module.sha(source/'acceptance/source_manifest.json')}})
    def unexpected_network(*a,**k):raise AssertionError('Cached verified data must not be downloaded')
    monkeypatch.setattr(module.urllib.request,'urlopen',unexpected_network)
    module.fetch_data(source,data)
    assert target.read_bytes()==b'public fixture'


def test_corrupt_cached_data_is_preserved_without_network(tmp_path,monkeypatch):
    source=tmp_path/'source';data=tmp_path/'data';(source/'acceptance').mkdir(parents=True);data.mkdir()
    target=data/'orders.csv';target.write_bytes(b'corrupt')
    module.write(source/'acceptance/source_manifest.json',{'revision':module.REVISION,'files':{'orders.csv':{'sha256':'0'*64,'url':'not-used'}}})
    module.write(source/'release-manifest.json',{'files':{'acceptance/source_manifest.json':module.sha(source/'acceptance/source_manifest.json')}})
    def unexpected_network(*a,**k):raise AssertionError('Do not overwrite mismatched cached data')
    monkeypatch.setattr(module.urllib.request,'urlopen',unexpected_network)
    with pytest.raises(ValueError,match='Existing data hash mismatch'):module.fetch_data(source,data)
    assert target.read_bytes()==b'corrupt'
