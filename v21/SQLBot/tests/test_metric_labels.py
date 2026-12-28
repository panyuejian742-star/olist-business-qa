"""Canonical display names are allowed only with a unique, type-correct mapping."""
import json

import pytest

from test_metric_portability import factory


def test_unique_typed_display_names_and_ids_share_the_same_plan():
    api,cat=factory()
    scope=api.resolve_scope('2024年按产线统计合格率、总产量，按合格率降序取前两名。',[],cat)
    def parse(metrics,dims,sort):
        return api.parse_plan(json.dumps(dict(metrics=metrics,dimensions=dims,sort_by=sort,top=2)),cat,scope)
    by_name=parse(['合格率','产量'],['生产线'],'合格率')
    by_code=parse(['pass_rate','output_qty'],['line'],'pass_rate')
    assert by_name==by_code
    assert api.compile_plan(by_name,scope,cat)['sql']==api.compile_plan(by_code,scope,cat)['sql']


@pytest.mark.parametrize('measures,axes',[
    (['产量','output_qty'],['生产线']),(['产线'],['生产线']),
    (['生产线'],['产量']),(['良品率'],['生产线']),(['总产量'],['生产线']),
    (['合格率'],['生产线']),([{'label':'产量'}],['生产线']),(['units'],['生产线']),
    (['产量'],['一线']),(['产 量'],['生产线']),(['产量'],['生产线','line'])
])
def test_labels_cannot_change_the_expected_projection(measures,axes):
    api,cat=factory()
    scope=api.resolve_scope('2024年按生产线统计产量。',[],cat)
    with pytest.raises(api.MetricPlanError):
        api.parse_plan(json.dumps(dict(metrics=measures,dimensions=axes)),cat,scope)


def test_case_of_display_name_equal_to_another_identifier_is_ambiguous():
    api,cat=factory()
    sc=api.resolve_scope('2024年产量',[],cat)
    cat['metrics']['good_qty']['label']='output_qty'
    with pytest.raises(api.MetricPlanError):
        api.parse_plan('{"metrics":["output_qty"],"dimensions":[]}',cat,sc)
