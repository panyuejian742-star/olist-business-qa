import importlib.util
from decimal import InvalidOperation
from pathlib import Path

import pytest

spec=importlib.util.spec_from_file_location('api_adapter',Path(__file__).resolve().parents[1]/'tools/benchmark_sqlbot_api.py')
api=importlib.util.module_from_spec(spec);spec.loader.exec_module(api)


def test_declared_numeric_strings_are_sql_numbers():
    data={'fields':['count','ratio'],'fields_info':[{'name':'count','is_numeric':True},{'name':'ratio','is_numeric':True}],
          'data':[{'count':'10000000000000001','ratio':'0.125'}]}
    assert api.result_rows(data)==[(10000000000000001,0.125)]


def test_text_numbers_and_null_are_not_coerced():
    data={'fields':['code','number'],'fields_info':[{'name':'code','is_numeric':False},{'name':'number','is_numeric':True}],
          'data':[{'code':'001','number':None}]}
    assert api.result_rows(data)==[('001',None)]


def test_missing_type_metadata_does_not_guess():
    assert api.result_rows({'fields':['x'],'data':[{'x':'1.25'}]})==[('1.25',)]


def test_invalid_numeric_metadata_is_not_silently_accepted():
    with pytest.raises(InvalidOperation):
        api.result_rows({'fields':['x'],'fields_info':[{'name':'x','is_numeric':True}],'data':[{'x':'bad'}]})
