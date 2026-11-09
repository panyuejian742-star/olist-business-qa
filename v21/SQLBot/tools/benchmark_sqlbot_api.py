"""Restore declared numeric SQL values from SQLBot's JSON transport format."""
from decimal import Decimal


def result_rows(data):
    numeric={field['name'] for field in data.get('fields_info',[]) if field.get('is_numeric') is True}
    def value(field,raw):
        if field not in numeric or not isinstance(raw,str):return raw
        number=Decimal(raw)
        if not number.is_finite():raise ValueError('Non-finite numeric API result')
        return int(number) if number==number.to_integral_value() else float(number)
    return [tuple(value(field,row.get(field)) for field in data.get('fields',[])) for row in data.get('data',[])]
