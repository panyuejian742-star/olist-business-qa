-- Domain semantic layer over unchanged official Olist source tables.
-- Apply only to the provenance-marked isolated olist_business_validation DB.
-- Money remains BRL. NULL amounts are not replaced with invented receipts.
CREATE SCHEMA IF NOT EXISTS business;
COMMENT ON SCHEMA business IS 'SQLBot Olist business v2; source d9e49802f3e92d09ee94ab9ccc5e457f207a8959';

CREATE OR REPLACE VIEW business.order_metrics AS
WITH item_totals AS (
  SELECT order_id, SUM(price) AS goods_brl, COUNT(*) AS item_count
  FROM public.order_items GROUP BY order_id
), payment_totals AS (
  SELECT order_id, SUM(payment_value) AS paid_brl, COUNT(*) AS payment_records
  FROM public.order_payments GROUP BY order_id
)
SELECT o.order_id,
       c.customer_unique_id AS ordering_user_id,
       CASE WHEN o.order_status='delivered' THEN c.customer_unique_id END AS buyer_id,
       c.customer_state,
       o.order_status,
       TO_CHAR(o.order_purchase_timestamp,'YYYY-MM') AS order_month,
       EXTRACT(YEAR FROM o.order_purchase_timestamp)::integer AS order_year,
       EXTRACT(QUARTER FROM o.order_purchase_timestamp)::integer AS order_quarter,
       TO_CHAR(o.order_delivered_customer_date,'YYYY-MM') AS delivery_month,
       o.order_purchase_timestamp,
       o.order_delivered_customer_date,
       CASE WHEN o.order_status='delivered' THEN 1 ELSE 0 END AS delivered_flag,
       CASE WHEN o.order_status='delivered' THEN i.goods_brl END AS gmv_brl,
       CASE WHEN o.order_status='delivered' THEN p.paid_brl END AS payment_brl,
       COALESCE(p.payment_records,0) AS payment_records,
       CASE WHEN o.order_status='delivered' THEN i.item_count END AS delivered_item_count,
       CASE WHEN o.order_status='canceled' THEN 1 ELSE 0 END AS cancelled_flag,
       CASE WHEN o.order_status='delivered' AND o.order_delivered_customer_date IS NOT NULL
                 AND o.order_estimated_delivery_date IS NOT NULL
            THEN CASE WHEN o.order_delivered_customer_date::date<=o.order_estimated_delivery_date::date
                      THEN 1 ELSE 0 END END AS on_time_flag,
       CASE WHEN o.order_status='delivered' AND p.payment_records>=2 THEN 1 ELSE 0 END AS multi_payment_delivered_flag,
       CASE WHEN p.order_id IS NULL THEN 1 ELSE 0 END AS missing_payment_flag,
       CASE WHEN o.order_status='delivered' THEN i.goods_brl END AS order_goods_total_brl,
       CASE WHEN o.order_status='delivered' THEN p.paid_brl END AS order_payment_total_brl,
       CASE WHEN o.order_status='delivered' THEN c.customer_unique_id END AS delivered_buyer_unique_id,
       c.customer_unique_id AS all_status_user_unique_id
FROM public.orders o
JOIN public.customers c ON c.customer_id=o.customer_id
LEFT JOIN item_totals i ON i.order_id=o.order_id
LEFT JOIN payment_totals p ON p.order_id=o.order_id;

COMMENT ON VIEW business.order_metrics IS '订单经营事实：一行一单，包含所有状态；订单商品总额、订单支付总额、支付客单价、成交买家、取消率与履约率的汇总入口。支付和商品已分别汇总到订单粒度。历史样本2016-09至2018-10，非实时。金额BRL；无退款、成本、库存、汇率。';
COMMENT ON COLUMN business.order_metrics.order_id IS '订单唯一键，一行一单；订单量COUNT(*)。';
COMMENT ON COLUMN business.order_metrics.ordering_user_id IS '跨订单真实匿名用户ID，含所有状态，适用于下单客户数。';
COMMENT ON COLUMN business.order_metrics.buyer_id IS '成交买家真实ID：仅已送达订单有值，其余NULL；成交人数COUNT(DISTINCT buyer_id)。';
COMMENT ON COLUMN business.order_metrics.customer_state IS '巴西客户州缩写，如SP、RJ、MG；不是卖家州。';
COMMENT ON COLUMN business.order_metrics.order_month IS '下单月份，固定六位年与月加横线YYYY-MM，如2017-02。按月筛选直接用等号，日期完整性由视图生成。';
COMMENT ON COLUMN business.order_metrics.order_year IS '下单年份整数；和order_quarter组合表示季度。';
COMMENT ON COLUMN business.order_metrics.order_quarter IS '下单季度整数1到4；须同时限定order_year。';
COMMENT ON COLUMN business.order_metrics.delivery_month IS '实际送达月份YYYY-MM，明确要求按送达日期统计时使用，非默认下单月份。';
COMMENT ON COLUMN business.order_metrics.delivered_flag IS '已送达为1，其他状态0；已送达订单量SUM(delivered_flag)。';
COMMENT ON COLUMN business.order_metrics.gmv_brl IS '该已送达订单的商品价格之和，不含运费；其他状态NULL。商品成交额SUM(gmv_brl)。';
COMMENT ON COLUMN business.order_metrics.payment_brl IS '该已送达订单的全部支付金额，含原始支付中运费等；其他状态或缺支付记录NULL。支付总额SUM(payment_brl)，支付客单价AVG(payment_brl)，不是单笔支付平均。';
COMMENT ON COLUMN business.order_metrics.payment_records IS '该订单实际支付记录数量，未匹配为0；不是分期数。';
COMMENT ON COLUMN business.order_metrics.delivered_item_count IS '该已送达订单商品行数，每行一件；其他状态或缺商品行NULL。每单平均商品件数AVG(delivered_item_count)。';
COMMENT ON COLUMN business.order_metrics.cancelled_flag IS '取消为1、其他所有状态0；取消率100.0*AVG(cancelled_flag)，不能先WHERE cancelled_flag=1。';
COMMENT ON COLUMN business.order_metrics.on_time_flag IS '有效已送达订单按承诺日期全天判断：准时1、延迟0，缺日期或非已送达NULL。准时率100.0*AVG(on_time_flag)，不能先WHERE on_time_flag=1。';
COMMENT ON COLUMN business.order_metrics.multi_payment_delivered_flag IS '已送达且有两笔或更多支付记录为1，其余0；多笔支付已送达订单数SUM此列。';
COMMENT ON COLUMN business.order_metrics.missing_payment_flag IS '没有任何支付记录为1，有记录为0，含所有订单状态；未记录支付订单数SUM此列。';

CREATE OR REPLACE VIEW business.delivered_items AS
SELECT o.order_id,i.order_item_id,c.customer_state,
       TO_CHAR(o.order_purchase_timestamp,'YYYY-MM') AS order_month,
       EXTRACT(YEAR FROM o.order_purchase_timestamp)::integer AS order_year,
       EXTRACT(QUARTER FROM o.order_purchase_timestamp)::integer AS order_quarter,
       TO_CHAR(o.order_delivered_customer_date,'YYYY-MM') AS delivery_month,
       o.order_purchase_timestamp,o.order_delivered_customer_date,
       p.product_category_name,i.price AS gmv_brl,i.price AS item_price_brl
FROM public.orders o
JOIN public.customers c ON c.customer_id=o.customer_id
JOIN public.order_items i ON i.order_id=o.order_id
JOIN public.products p ON p.product_id=i.product_id
WHERE o.order_status='delivered';
COMMENT ON VIEW business.delivered_items IS '成交商品明细：仅已送达，一行一件，商品件数COUNT(*)。不能用于订单量或支付金额。历史样本，金额BRL，不含运费。';
COMMENT ON COLUMN business.delivered_items.product_category_name IS '原始葡萄牙语商品品类，缺失保留NULL；按品类成交额SUM(gmv_brl)，件数COUNT(*)。';
COMMENT ON COLUMN business.delivered_items.gmv_brl IS '该件商品价格，BRL；SUM为成交额。没有quantity列，不额外乘序号。';
COMMENT ON COLUMN business.delivered_items.order_month IS '下单月份YYYY-MM，按月份等号筛选。';
COMMENT ON COLUMN business.delivered_items.delivery_month IS '实际送达月份YYYY-MM，仅明确送达日期归属时使用。';

CREATE OR REPLACE VIEW business.delivered_payments AS
SELECT o.order_id,p.payment_sequential,p.payment_type,p.payment_value AS payment_brl,
       c.customer_state,TO_CHAR(o.order_purchase_timestamp,'YYYY-MM') AS order_month,
       EXTRACT(YEAR FROM o.order_purchase_timestamp)::integer AS order_year,
       EXTRACT(QUARTER FROM o.order_purchase_timestamp)::integer AS order_quarter,
       p.payment_value AS payment_record_value_brl
FROM public.orders o
JOIN public.customers c ON c.customer_id=o.customer_id
JOIN public.order_payments p ON p.order_id=o.order_id
WHERE o.order_status='delivered';
COMMENT ON VIEW business.delivered_payments IS '支付方式明细：仅已送达，一行一笔支付记录；按payment_type分布用SUM(payment_record_value_brl)。历史样本，金额BRL。';
COMMENT ON COLUMN business.delivered_payments.payment_brl IS '原始支付记录金额，BRL；按支付方式汇总，不等于商品金额或利润。';
COMMENT ON COLUMN business.delivered_payments.order_month IS '订单下单月份YYYY-MM。';

GRANT USAGE ON SCHEMA business TO review_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA business TO review_reader;

-- Canonical names carry their grain; old columns remain for saved SQL compatibility.
COMMENT ON COLUMN business.order_metrics.order_goods_total_brl IS '订单商品总额：仅已送达订单的商品价格之和，其余NULL，BRL、不含运费；商品成交额SUM(order_goods_total_brl)。';
COMMENT ON COLUMN business.order_metrics.order_payment_total_brl IS '订单支付总额：一个已送达订单的所有支付记录先求和，其余状态或缺记录NULL；支付总额SUM此列，支付客单价AVG(order_payment_total_brl)。';
COMMENT ON COLUMN business.order_metrics.delivered_buyer_unique_id IS '成交买家唯一ID：仅已送达有值，其余NULL；不同购买用户/成交客户数COUNT(DISTINCT delivered_buyer_unique_id)。';
COMMENT ON COLUMN business.order_metrics.all_status_user_unique_id IS '全部状态下单用户唯一ID：仅明确问下单用户时去重。';
COMMENT ON COLUMN business.delivered_items.item_price_brl IS '一件成交商品的价格BRL；品类/州成交额SUM(item_price_brl)，件数COUNT(*)。';
COMMENT ON COLUMN business.delivered_payments.payment_record_value_brl IS '一笔支付记录金额BRL；支付方式金额SUM(payment_record_value_brl)按payment_type分组。';
