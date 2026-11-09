"""Strict business comparisons, reusable by reference check and API scorer."""
import importlib.util
from decimal import Decimal
from pathlib import Path

ROOT=Path(__file__).resolve().parent
def load_module(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module
base=load_module('olist_base_scorer',ROOT/'SQLBot/tools/benchmark_public_sql.py')
api=load_module('olist_api_transport',ROOT/'SQLBot/tools/benchmark_sqlbot_api.py')


def normalize(rows,kinds):
    result=[]
    for row in rows:
        if len(row)!=len(kinds):return None
        values=[]
        for value,kind in zip(row,kinds):
            if value is None:values.append(None);continue
            if kind=='text':
                if not isinstance(value,str):return None
                values.append(value);continue
            if isinstance(value,bool) or not isinstance(value,(int,float,Decimal)):return None
            number=Decimal(str(value))
            if not number.is_finite():return None
            if kind=='count':
                if number!=number.to_integral_value():return None
                values.append(int(number))
            elif kind=='money':
                cents=number*100
                if abs(cents-cents.to_integral_value())>Decimal('0.0001'):return None
                values.append(int(cents.to_integral_value()))
            elif kind=='ratio':values.append(float(number))
            else:raise ValueError(kind)
        result.append(tuple(values))
    return result


def equivalent(expected,actual,case):
    a=normalize(expected,case['kinds']);b=normalize(actual,case['kinds'])
    return a is not None and b is not None and base.equivalent(a,b,bool(case.get('ordered') or case.get('top')))
