"""Inside the owned validation container: new DB only, verified public CSVs.

No overwrite of another database, account creation, row deletion or imputation.
All table loads/constraints/grants are one transaction; a failed first load can
be resumed only when the provenance marker matches and the database is empty.
"""
import csv
import datetime
import hashlib
import io
import json
import os
from decimal import Decimal
from pathlib import Path

import psycopg2
from psycopg2 import sql

ROOT=Path(os.environ['SQLBOT_SEED_ROOT'])
DB='olist_business_validation'
manifest=json.loads((ROOT/'source_manifest.json').read_text(encoding='utf-8'))
SCHEMA={
 'customers': [('customer_id','TEXT'),('customer_unique_id','TEXT'),('customer_zip_code_prefix','TEXT'),('customer_city','TEXT'),('customer_state','TEXT')],
 'orders': [('order_id','TEXT'),('customer_id','TEXT'),('order_status','TEXT'),('order_purchase_timestamp','TIMESTAMP'),('order_approved_at','TIMESTAMP'),('order_delivered_carrier_date','TIMESTAMP'),('order_delivered_customer_date','TIMESTAMP'),('order_estimated_delivery_date','TIMESTAMP')],
 'order_items': [('order_id','TEXT'),('order_item_id','INTEGER'),('product_id','TEXT'),('seller_id','TEXT'),('shipping_limit_date','TIMESTAMP'),('price','NUMERIC(14,2)'),('freight_value','NUMERIC(14,2)')],
 'order_payments': [('order_id','TEXT'),('payment_sequential','INTEGER'),('payment_type','TEXT'),('payment_installments','INTEGER'),('payment_value','NUMERIC(14,2)')],
 'products': [('product_id','TEXT'),('product_category_name','TEXT'),('product_name_lenght','INTEGER'),('product_description_lenght','INTEGER'),('product_photos_qty','INTEGER'),('product_weight_g','INTEGER'),('product_length_cm','INTEGER'),('product_height_cm','INTEGER'),('product_width_cm','INTEGER')],
 'sellers': [('seller_id','TEXT'),('seller_zip_code_prefix','TEXT'),('seller_city','TEXT'),('seller_state','TEXT')],
}
KEYS={'customers':['customer_id'],'orders':['order_id'],'order_items':['order_id','order_item_id'],
      'order_payments':['order_id','payment_sequential'],'products':['product_id'],'sellers':['seller_id']}
LINKS=[('orders','customer_id','customers','customer_id'),('order_items','order_id','orders','order_id'),
       ('order_items','product_id','products','product_id'),('order_items','seller_id','sellers','seller_id'),('order_payments','order_id','orders','order_id')]
COMMENTS={
 'customers':'Olist公开电商客户记录：customer_id按订单分配；跨订单识别真实匿名用户用customer_unique_id。customer_state为巴西客户州缩写。',
 'orders':'Olist公开原始订单；一行一单。order_status含delivered已送达、canceled取消及其他状态；日期为来源本地时间，不含时区。',
 'order_items':'Olist订单商品行；一单可多行，每行一件商品，价格price和运费freight_value单位BRL；不含退款或成本。',
 'order_payments':'Olist订单支付记录；一单可能多笔，payment_sequential为记录序号；payment_installments为该笔分期数，不能当支付记录数。金额单位BRL，不代表会计确认收入。',
 'products':'Olist商品目录，product_category_name可能缺失；保留原始葡萄牙语品类，不填造未知品类。',
 'sellers':'Olist卖家记录；seller_state为卖家州，不同于客户收货州。',
}


def canonical(row,columns):
    values=[]
    for value,(_,kind) in zip(row,columns):
        if value is None or value=='':values.append(None)
        elif kind=='INTEGER':values.append(str(int(value)))
        elif kind.startswith('NUMERIC'):values.append(format(Decimal(str(value)).normalize(),'f'))
        elif kind=='TIMESTAMP':values.append((value if isinstance(value,datetime.datetime) else datetime.datetime.fromisoformat(value)).isoformat(sep=' '))
        else:values.append(str(value))
    return hashlib.sha256(json.dumps(values,ensure_ascii=False,separators=(',',':')).encode()).digest()


root=dict(host='127.0.0.1',user='root',password=os.environ['POSTGRES_PASSWORD'])
marker='SQLBot isolated Olist business source='+manifest['revision']
admin=psycopg2.connect(dbname='postgres',**root);admin.autocommit=True
with admin.cursor() as cur:
    cur.execute("SELECT shobj_description(oid,'pg_database') FROM pg_database WHERE datname=%s",(DB,))
    existing=cur.fetchone()
    if existing:assert existing[0]==marker,'Database exists with unrelated provenance'
    else:
        cur.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(DB)))
        cur.execute(sql.SQL('COMMENT ON DATABASE {} IS %s').format(sql.Identifier(DB)),(marker,))
admin.close()
connection=psycopg2.connect(dbname=DB,**root)
result={'database':DB,'source_revision':manifest['revision'],'tables':{},'quality':{}}
try:
    with connection.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
        existing={r[0] for r in cur.fetchall()}
        assert not existing or existing==set(SCHEMA),'Unexpected/partial schema, do not overwrite'
        for table,columns in SCHEMA.items():
            filename='olist_'+table+'_dataset.csv';path=ROOT/'data'/filename
            assert hashlib.sha256(path.read_bytes()).hexdigest()==manifest['files'][filename]['sha256']
            source_hashes=[];count=0;nulls={name:0 for name,_ in columns}
            with path.open(encoding='utf-8-sig',newline='') as handle:
                reader=csv.reader(handle);assert next(reader)==[c[0] for c in columns]
                buffer=io.StringIO()
                for row in reader:
                    assert len(row)==len(columns)
                    source_hashes.append(canonical(row,columns));count+=1
                    for value,(name,_) in zip(row,columns):nulls[name]+=value==''
                    buffer.write('\t'.join('\\N' if value=='' else value.replace('\\','\\\\').replace('\t','\\t').replace('\n','\\n').replace('\r','\\r') for value in row)+'\n')
            assert count==manifest['files'][filename]['rows']
            if not existing:
                definitions=[sql.SQL('{} {}').format(sql.Identifier(name),sql.SQL(kind)) for name,kind in columns]
                definitions.append(sql.SQL('PRIMARY KEY ({})').format(sql.SQL(',').join(map(sql.Identifier,KEYS[table]))))
                cur.execute(sql.SQL('CREATE TABLE {} ({})').format(sql.Identifier(table),sql.SQL(',').join(definitions)))
                buffer.seek(0);cur.copy_expert(sql.SQL('COPY {} FROM STDIN').format(sql.Identifier(table)).as_string(connection),buffer)
                cur.execute(sql.SQL('COMMENT ON TABLE {} IS %s').format(sql.Identifier(table)),(COMMENTS[table],))
            cur.execute(sql.SQL('SELECT * FROM {}').format(sql.Identifier(table)))
            target_hashes=[]
            while rows:=cur.fetchmany(10000):target_hashes.extend(canonical(row,columns) for row in rows)
            source_digest=hashlib.sha256(b''.join(sorted(source_hashes))).hexdigest()
            target_digest=hashlib.sha256(b''.join(sorted(target_hashes))).hexdigest()
            assert len(target_hashes)==count and source_digest==target_digest,'Imported rows differ: '+table
            result['tables'][table]={'rows':count,'source_typed_multiset_sha256':source_digest,'postgres_typed_multiset_sha256':target_digest,'null_counts':nulls}
            if os.environ.get('SQLBOT_SEED_FAIL_AFTER_TABLE')==table:
                raise RuntimeError('Isolated seed interruption requested; transaction must roll back')
        if not existing:
            for table,column,target,key in LINKS:
                cur.execute(sql.SQL('ALTER TABLE {} ADD FOREIGN KEY ({}) REFERENCES {} ({})').format(*map(sql.Identifier,[table,column,target,key])))
            cur.execute('CREATE INDEX orders_purchase_time_idx ON orders(order_purchase_timestamp)')
            cur.execute('CREATE INDEX orders_customer_idx ON orders(customer_id)')
            cur.execute('CREATE INDEX items_product_idx ON order_items(product_id)')
            cur.execute(sql.SQL('GRANT CONNECT ON DATABASE {} TO review_reader').format(sql.Identifier(DB)))
            cur.execute('GRANT USAGE ON SCHEMA public TO review_reader')
            cur.execute('GRANT SELECT ON ALL TABLES IN SCHEMA public TO review_reader')
        # Cold clusters need explicit statistics before view joins are queried.
        for table in SCHEMA:
            cur.execute(sql.SQL('ANALYZE public.{}').format(sql.Identifier(table)))
        result['statistics_initialized']=list(SCHEMA)
        queries={
         'order_status_counts':'SELECT order_status,COUNT(*) FROM orders GROUP BY order_status ORDER BY order_status',
         'date_range':'SELECT MIN(order_purchase_timestamp)::text,MAX(order_purchase_timestamp)::text FROM orders',
         'customer_grains':'SELECT COUNT(*),COUNT(DISTINCT customer_unique_id) FROM customers',
         'missing_payment_orders':'SELECT COUNT(*) FROM orders o WHERE NOT EXISTS(SELECT 1 FROM order_payments p WHERE p.order_id=o.order_id)',
         'delivered_missing_delivery_date':"SELECT COUNT(*) FROM orders WHERE order_status='delivered' AND order_delivered_customer_date IS NULL",
         'negative_delivery_duration':'SELECT COUNT(*) FROM orders WHERE order_delivered_customer_date<order_purchase_timestamp',
         'multiple_payment_orders':'SELECT COUNT(*) FROM (SELECT order_id FROM order_payments GROUP BY order_id HAVING COUNT(*)>1) t',
         'negative_money':'SELECT (SELECT COUNT(*) FROM order_items WHERE price<0 OR freight_value<0)+(SELECT COUNT(*) FROM order_payments WHERE payment_value<0)',
         'item_payment_fanout':'SELECT COUNT(*) FROM (SELECT i.order_id FROM order_items i JOIN order_payments p ON i.order_id=p.order_id GROUP BY i.order_id HAVING COUNT(*)>COUNT(DISTINCT i.order_item_id) AND COUNT(*)>COUNT(DISTINCT p.payment_sequential)) t',
        }
        for name,query in queries.items():cur.execute(query);result['quality'][name]=cur.fetchall()
    connection.commit()
except BaseException:
    connection.rollback();raise
finally:connection.close()
reader=psycopg2.connect(dbname=DB,host='127.0.0.1',user='review_reader',password=os.environ['SQLBOT_READER_PASSWORD'])
try:
    with reader.cursor() as cur:cur.execute('SHOW default_transaction_read_only');result['reader_readonly']=cur.fetchone()[0]
    assert result['reader_readonly']=='on'
finally:reader.close()
(ROOT/'seed_result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({'database':DB,'rows':sum(t['rows'] for t in result['tables'].values()),'quality':result['quality'],'readonly':result['reader_readonly']},ensure_ascii=False))
