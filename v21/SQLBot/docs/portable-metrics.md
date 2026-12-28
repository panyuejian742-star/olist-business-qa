# 智能问数的跨业务接入与验收

同一套会话服务可以绑定电商订单、生产班次、按小时汇总的运营数据或按分钟采集的电表读数，也支持按计划起飞日期统计的航班、按创建时间统计的公共服务工单、按检查日期汇总的场所检查记录、站点逐小时环境观测和成衣班组生产日报。绑定粒度为工作空间和数据源。旧版 Olist 仍然使用原来的订单、支付记录和商品明细口径。新目录适用于一种确定的事实粒度，接入前需要数据负责人确认它代表什么。

## 配置一个数据源

1. 在目标库中建立只读视图，指定一列表示业务日期的 DATE 字段。所有行使用同一时区和粒度。金额、计数等可加指标必须先消除关联重复。单独授权查询角色读取该视图，业务数据源的连接账户不要使用库所有者。
2. 在 `backend/business_profiles/<id>.json` 配置 `metric_catalog`。参考 [班次](../backend/business_profiles/factory-v1.json)、[租车](../backend/business_profiles/mobility-v1.json) 和 [能耗](../backend/business_profiles/energy-v1.json)。目录由部署者维护，不接受用户上传。每个目录给出 schema、table、date、coverage、dimensions、metrics 和可选的 unavailable、entity。覆盖区间左闭右开。维度可指定一组枚举词或有界非负整数。标识符使用小写字母、数字和下划线。名称和同义词应能唯一指向一个字段。
3. 启动前为服务设置环境变量。下例的工作空间号和数据源号仅供示意，须换成实际编号。确保原有绑定仍包含在映射中。

```sh
export SQLBOT_METRIC_BINDINGS='{"9:7":"factory-v1","9:8":"mobility-v1","9:9":"olist-v1","9:10":"energy-v1","9:11":"flights-v1","9:12":"service-v1","9:13":"inspections-v1","9:14":"air-v1","9:15":"garment-v1","9:16":"road-v1","9:17":"seismic-v1","9:18":"steel-v1"}'
```

4. 源码构建时 backend 目录随应用复制。已有镜像使用文件挂载时需要同时挂载 `apps/db/metric_query.py`、`apps/db/fact_metrics.py`、`apps/db/spoken_scope.py`、`apps/db/db.py` 和所选目录 JSON，使用同一版会话代码。旧 Olist 挂载仍从 `tools/business_profiles/olist.json` 到应用根目录的 `business_profiles/olist.json`。现有 `tools/local_deploy/deploy.py` 是电商演示入口，不能直接用它配置新行业。
5. 先在独立环境核对订单或事件的去重键、计量单位、空值、时间覆盖和权限，再开放服务。绑定不存在时服务走原有普通问数流程。绑定出错应修复配置，不能以移除绑定替代访问控制。数据库权限、行级安全和连接池大小需要独立配置。

### 示例的数据契约

生产示例是一条产线在一个业务日一个班次的一行汇总。字段为 work_date、work_month、line_code、shift_no、units、good_units。表名 `production.shift_facts`。合格率按总合格件数除以总产量计算。班次样例仅用于受控实验。

共享单车采用 [Hadi Fanaee-T, Bike Sharing, UCI, DOI 10.24432/C5W894](https://archive.ics.uci.edu/dataset/275/bike+sharing+dataset)。数据源为 Capital Bikeshare 的小时记录，许可 CC BY 4.0。未收录行程、个人身份、收入或站点。可由数据管理员在隔离库执行下列导入，查询角色只需读最终视图。用 psql 在解压出的 hour.csv 所在目录执行，源表列顺序需与 UCI 文件一致。

```sql
BEGIN;
CREATE SCHEMA mobility;
CREATE TABLE mobility.source_hour (
    instant integer, dteday date, season int, yr int, mnth int,
    hr integer CHECK (hr BETWEEN 0 AND 23), holiday text, weekday int,
    workingday text, weathersit int, temp numeric, atemp numeric, hum numeric,
    windspeed numeric, casual integer NOT NULL, registered integer NOT NULL,
    cnt integer NOT NULL CHECK (cnt = casual + registered),
    PRIMARY KEY (dteday, hr)
);
\copy mobility.source_hour FROM 'hour.csv' WITH (FORMAT csv, HEADER true)
CREATE VIEW mobility.hourly_usage AS
SELECT dteday AS service_day, to_char(dteday,'YYYY-MM') AS service_month,
       hr, workingday, holiday, weathersit, casual, registered, cnt
FROM mobility.source_hour;
SELECT count(*), count(DISTINCT service_day), sum(cnt), sum(registered), sum(casual)
FROM mobility.hourly_usage;
COMMIT;
```

该版本文件应得到 17,379 行、731 个日期、3,292,679 次租车，其中注册 2,672,662 次、临时 620,017 次。建议逐日核对 day.csv 的三个计数。数据库会话应在导入完成后使用单独的应用只读账号。分组中的天气等级沿用源编码 1 至 4，工作日编码 1 表示非周末且非假日，0 表示其他日期。日均值的分母为筛选后有观测的不同日期数，小时均值只计算有记录的小时。缺失小时不填零。会员占比为注册租车次数占比，单位为百分数。

### 用电数据如何接入

[UCI Individual Household Electric Power Consumption](https://archive.ics.uci.edu/dataset/235/individual+household+electric+power+consumption) 收录法国一户住宅从 2006 年 12 月 16 日到 2010 年 11 月 26 日的分钟级采集记录。作者为 Georges Hébrail 和 Alice Bérard，数据采用 CC BY 4.0 许可。在新建的隔离 PostgreSQL 库中，用 psql 从解压后的文本文件所在目录运行 [导入脚本](../tools/business_profiles/energy_minutes.sql)。脚本会创建 energy 模式和正式表，遇到重名、重复时间戳或部分字段缺失会停止。没有自动删除、覆盖或应用授权步骤。

- 共 2,075,259 个采样时刻，其中 2,049,280 个有读数，25,979 个缺测。原始时间按文件给出的本地日历解释。首尾日期采集不满一天，回答的是已覆盖时段。完整月份最早从 2007 年 1 月起，最晚到 2010 年 10 月。
- 一、二、三号分表分别覆盖厨房、洗衣房、热水器和空调，单位为 Wh。总和是三个分表记录的用电量。平均有功功率单位 kW，电压单位 V。厨房占比的分母是三个分表的电量之和。
- 保留缺测时刻。数据完整率的分母是文件中出现的采样时刻数，分子是有读数的时刻数。缺测分钟不填零。有效分钟数按非空读数计算。全空分组的电压或电量为 NULL。
- 先对照原始文本复算同一时段的有效点数、瓦时和最低电压，再检查分组、数值精度和总量。数据只代表这户住宅的历史观测。

### 航班运行数据如何接入

[nycflights13 航班字典](https://nycflights13.tidyverse.org/reference/flights.html) 覆盖 2013 年从纽约地区 JFK、LGA、EWR 出发的航班。原数据来自美国运输统计局。下载 [Rdatasets 转换的 CSV](https://vincentarelbundock.github.io/Rdatasets/csv/nycflights13/flights.csv)，包含 rownames 列。使用独立 PostgreSQL 库，从 CSV 所在目录用 psql 执行 [航班导入脚本](../tools/business_profiles/flights.sql)，再将查询角色绑定到 [flights-v1](../backend/business_profiles/flights-v1.json)。原始文件没有随代码分发。

- 时间按原文件起飞日期和计划起飞小时解释。目的机场与出发机场是不同维度。航班总数使用计划记录行，飞行距离单位为英里，延误与飞行时长单位为分钟。到达和起飞延误均保留负数，均值跳过缺测。
- 本目录把到达延误至少 15 分钟定义为延误，延误率分母为到达时差有值的记录。全年应有 336,776 条计划记录、327,346 条可观测到达时差，80,100 条满足延误条件。不能从缺失的时间推断是取消或备降。
- 模型计划中的字段可使用准确 ID 或与指定角色唯一对应的标准显示名。同义词只供用户问题识别。计划中不接受模糊名称、底层列名、相互冲突的标识、跨角色映射或规范化后的重复字段。完整的指标和分组仍须与用户口径一致。

### 公共服务工单如何接入

- 使用 [NYC Open Data 311](https://data.cityofnewyork.us/d/erm2-nwe9) 的历史快照，限定 agency 为 DOT，纽约当地创建日期从 2023-12-01 至 2024-03-31。导出 CSV 为 requests.csv，依次选择 unique_key、created_date、closed_date、agency、borough、status、open_data_channel_type、complaint_type。不要包含地址和联系人。开放数据会更新，复算需保留原快照及其摘要。
- 管理员在 CSV 所在目录用 psql 对独立空库执行 [导入脚本](../tools/business_profiles/service.sql)，查询角色仅授予 civic 的 USAGE 和 civic.requests 的 SELECT。配置 [service-v1](../backend/business_profiles/service-v1.json) 后先确认数据覆盖时间、唯一键、状态和渠道枚举。不要把示例的日期范围沿用到其他批次。
- 一行是一张工单，所有分组时间和时段筛选按创建时间。办结率为快照中 Closed 占全部筛选记录的百分比。平均办结时长以分钟为单位，只计已关闭、时间齐全且关闭不早于创建的记录。时间为当地墙上时钟，不校正夏令时。日均工单量仅以有工单的日期为分母。渠道 UNKNOWN 和区域 Unspecified 不删除。不支持查询过去某个时刻的状态或计算承诺时限。

### 经营场所检查数据如何接入

- [Chicago Food Inspections](https://data.cityofchicago.org/Health-Human-Services/Food-Inspections/4ijn-s7e5) 仅使用 2022 至 2024 年检查日期范围内的 inspection_id、inspection_date、facility_type、risk、inspection_type、results 六列，按此顺序导出带表头的 inspections.csv。在 CSV 目录中用 psql 对独立空库执行 [导入脚本](../tools/business_profiles/inspections.sql)，查询角色只读 oversight.inspections。目录见 [inspections-v1](../backend/business_profiles/inspections-v1.json)。
- 一行代表一条检查编号记录。编号唯一无法证明同一现场行为未被多次登记。计数包含未能入场和停业等结果，不能解释成去重的商户数或已完成的检查次数。结果为 Pass、Pass w/ Conditions、Fail 的行构成可判定数。合格数只计 Pass，附条件合格单列。失败率的分子为 Fail，分母为可判定数。零分母返回 NULL。日均指标分母为筛选后有记录的日期数。
- 缺失的场所类型和风险分别保留为 [missing]，风险为 All 的记录仍使用原值。枚举词只映射可单独筛选的部分原始标签，分组包含原始全集，检查结果枚举有新值时应先复核导入约束与分母。快照不提供小时和身份明细。

### 逐小时环境观测

- [UCI Beijing Multi-Site Air Quality，数据集 501](https://archive.ics.uci.edu/dataset/501/beijing+multi+site+air+quality+data) 以 CC BY 4.0 发布。选用 PRSA2017_Data_20130301-20170228.zip 内 12 个站点的原始 CSV。保留观测日、小时、站名、风向、PM2.5、PM10 和气温。读取原始列 year、month、day 合并为 YYYY-MM-DD，后接 hour、station、wd、PM2.5、PM10、TEMP。按此顺序生成带表头的 observations.csv，原值 NA 原样保留。用 psql -X 在该文件目录对独立空库执行 [导入事务](../tools/business_profiles/air.sql)，再配置 [air-v1](../backend/business_profiles/air-v1.json)。
- 每个站点、日期和小时只能有一行。12 站在 2013 年 3 月 1 日至 2017 年 2 月 28 日共 420,768 个站时，首尾两年均不完整。小时按源文件时标读取。观测记录数含缺测行。有效读数只计 PM2.5 非空的 412,029 行，完整率以实际记录数为分母，不对缺行补零。PM2.5 和 PM10 单位为微克每立方米，气温单位为摄氏度。各指标独立忽略缺测值，风向缺失单列为 [missing]。

### 成衣工厂的班组日报

- 采用 UCI [Productivity Prediction of Garment Employees](https://doi.org/10.24432/C51S6D)，2020，数据集 597，许可为 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。解压官方原始 CSV 后，在其所在目录使用 psql -X 对独立空库执行 [导入脚本](../tools/business_profiles/garment.sql)，按工作空间和数据源绑定 [garment-v1](../backend/business_profiles/garment-v1.json)。
- 一条记录表示一个日期、部门和班组。部门去除两端空白并将原始标签 sweing 统一为 sewing。保留真实日期和原始读数，不对没有记录的日期补行。同一班组编号出现在不同部门时，单独按班组分组会合并同号记录，需要分开时同时按部门和班组查询。
- 1,197 条记录分布在 2015 年 1 月 1 日至 3 月 11 日的 59 个日期。3 月不完整。实际生产率与目标生产率按记录等权平均，使用原值，37 条超过 1 的记录未被截断。达标率用实际值不低于目标值的记录数除以全部所选记录数，再乘 100。加班按原始班组分钟汇总。后整理的 506 条记录均缺少在制品数量，均值返回 NULL，填报数为零。
- 这是班组运营统计，不能据此推算个人绩效、成衣产量或订单金额。原始 quarter 表示月内分段，未作为自然季度使用。公开数据仅用于离线示例，导入操作不会改变服务的已有数据库。

### 公路单站小时流量

- 采用 John Hogue 的 [Metro Interstate Traffic Volume](https://doi.org/10.24432/C5X60B)，UCI 492，2019 年，许可为 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。将 ZIP 内的 GZIP 解压为 `traffic.csv`。在 CSV 所在目录用 psql -X 对独立空库运行[导入脚本](../tools/business_profiles/road.sql)，绑定 [road-v1](../backend/business_profiles/road-v1.json)。导入脚本新建独立模式，已有同名模式时会停止。
- 记录代表 I-94 西向 301 号观测站的本地整点。相同时间戳的流量必须相等，冲突则中止导入。多个主天气标签合为 Mixed。48,204 条天气记录归并为 40,575 个小时，涵盖 1,860 个日期。缺失小时不补零。星期一至五仅按日历分类，未扣除法定假期。
- 总车流量按已记录小时求和，平均小时车流量按这些小时求均值。小时数和天数分别按记录行和不同日期计数。同一日可出现在多个天气组，天数不能跨组简单相加。数据不含车牌和去重车辆数，覆盖首尾年份都不完整。

### 地震目录事件统计

- 使用 [USGS FDSN 地震目录](https://earthquake.usgs.gov/fdsnws/event/1/) 的[限定范围 CSV](https://earthquake.usgs.gov/fdsnws/event/1/query?format=csv&starttime=2018-01-01&endtime=2022-12-31T23:59:59.999&minmagnitude=5.5&eventtype=earthquake&orderby=time-asc)，保存为 `earthquakes.csv`，在该目录使用 psql -X 对独立空库执行[导入脚本](../tools/business_profiles/seismic.sql)，绑定 [seismic-v1](../backend/business_profiles/seismic-v1.json)。原始目录可能事后修订。复算时使用封存的 CSV。
- 仅覆盖 2018 至 2022 年 UTC 的地震事件，目录震级至少 5.5。按事件 ID 计数，日期使用发震时间而非更新时间。地震次数按事件计，有震天数按 UTC 日期去重。只统计快照内的事件，不代表全部小震或某地风险。
- 深度按本分析口径分为浅源（小于 70 千米）、中源（70 至不足 300 千米）、深源（至少 300 千米）。纬度等于零单列为赤道。震级沿用原目录各事件公布的数值，不同测定类型没有重新换算。平均值仅用作查询验证。

### 钢厂电表的分时采样

- 原始资料为 Sathishkumar V E、Changsun Shin、Yongyun Cho 的 [Steel Industry Energy Consumption](https://doi.org/10.24432/C52G8C)，UCI 851，许可为 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。解压保留 `Steel_industry_data.csv` 原名，在 CSV 目录用 psql -X 对独立空库执行[导入脚本](../tools/business_profiles/steel.sql)，按工作空间和数据源绑定 [steel-v1](../backend/business_profiles/steel-v1.json)。
- 每行是一个 15 分钟采样点。2018 年共 35,040 条，时间戳各不相同。零点按原始日期统计，不按行号调整日期或时区。按小时分组时同一钟点的四条记录会分别参与聚合，工作日采用源文件 WeekStatus 列的 Weekday 标记，未扣除法定假期。
- 电量按千瓦时统计，无功电量按千乏时统计。平均功率因数是原始百分数的算术平均，不再乘 100。单次最大用电量取原始采样的最大值，不代表最大需量或峰值功率。轻、中、最大负荷取自原标签。电费、车间产量及单位产品能耗没有可靠依据，不能据此推算。

### 按月上报的口岸入境人次

- 数据来自美国交通统计局的 [Border Crossing Entry Data](https://catalog.data.gov/dataset/border-crossing-entry-data)。在新建的独立空库里，用 psql -X 从含完整导出文件 `BTS.csv` 的目录运行[导入脚本](../tools/business_profiles/crossings.sql)，选择 [crossings-v1](../backend/business_profiles/crossings-v1.json)。本次使用 2021 至 2024 年的 48 个月。官方会修订历史数据，重新导出需核对表头、口岸映射和控制总数。
- [统计口径](https://www.bts.gov/browse-statistical-products-and-data/statistical-products/border-crossingdata-entry-coverage)限入境旅客相关人次。取私家车、大巴、铁路和步行四类，一行对应一个口岸、月份、通行方式。行数不能替代人次，车辆数不参与加总。口岸按代码和名称组合标识，同名口岸需要代码。代码保留前导零。
- 该快照有 112 个口岸、10,838 行和 774,684,871 个已上报入境人次。6 行空值、1 行明确为零。总量、均值、峰值忽略空值，无有效数值时返回空值。记录数包含空值行。缺失记录数只统计已有行的空值，不推算未上报的行。平均和峰值按单条月报记录计算。不能由人次推断独立人数或出境量。
- 目录可选 `date_grain`，默认 `day`。月报标为 `month` 时，覆盖区间和查询区间两端都必须是月初，结束月不计入。日期仅用作月份键。回退前先关闭新增的数据源绑定，再还原解析器和目录，示例库独立管理。

### 环卫分区月报

- 参考纽约市政府的 [DSNY Monthly Tonnage Data](https://data.cityofnewyork.us/City-Government/DSNY-Monthly-Tonnage-Data/ebb7-mvp5)。将原始 CSV 保留为 `DSNY.csv`，核对表头顺序后在文件所在目录用 psql -X 对独立空库执行[导入脚本](../tools/business_profiles/recovery.sql)，按数据源选择 [recovery-v1](../backend/business_profiles/recovery-v1.json)。只导入 2021 至 2024 年。上游会修订历史值，更新快照需复核行数、日期和分区编码。
- 原始月报每行对应一个行政区内的一个分区。分区编号由行政区 ID 和本地两位编号组成，例如 5-01。不同区的 01 分区不能合并。5 个行政区、59 个分区、48 个月共 2,832 行。每行将 8 个源类别拆成 8 项，保留数值为空的项。单项指分区、月份和物料类别的组合。报表项数不代表源表行数，有记录分区数也包含有报表但吨数为空的分区。
- 清运量沿用原报表的 tons 单位，不自行换算。该快照有 11,056 项有效数值（含 1 项为零），11,600 项空白。总量只加已报的数，均值的分母只计有效值，全空分组返回 NULL。普通垃圾、纸类、混合容器（MGP，包括可回收金属、玻璃、塑料及饮料盒）和各类有机物沿用报表分类。不同年份可能改变归集方法，不能依据空白推断没有清运，也不能将总和解释为全市垃圾产生量。
- 只读查询角色无需原始表的写权限。回滚前停用新增的目录绑定，再还原代码和清单。业务示例库需单独管理。

### 实体分馆月度流通

- 使用芝加哥市 [2023 年](https://data.cityofchicago.org/d/6v4c-vqh3)和 [2024 年](https://data.cityofchicago.org/d/utjc-493b)的按地点流通量。将两份完整导出命名为 `Chicago2023.csv` 和 `Chicago2024.csv`，检查列序均为分馆、地址、城市、邮编、1 至 12 月、YTD、位置。在两份 CSV 所在目录用 psql -X 对独立空库执行[导入脚本](../tools/business_profiles/library.sql)，按数据源选择 [library-v1](../backend/business_profiles/library-v1.json)。
- 每行代表一个有地址和邮编的分馆在一个月内的流通量。两年各保留 81 家分馆，不包含没有实体地点的自动续借、下载等五条单独的全市序列。总量不能解释为全系统流通量、图书册数或读者人数。逐馆按年与 YTD 对账，YTD 不计入求和。
- 邮编按文本处理。流通状态按当月数值为零或大于零划分，零值无法证明闭馆。单馆月均流通量以保留的馆月记录为分母，含零值。没有匹配记录时计数为 0，SUM 为空。分馆名沿用源表，可使用目录里登记的别名。数据修订后要重新核对行数、邮编、分馆名和时间覆盖。

### 出租车行程样本

- 从 [seaborn-data 的 taxis.csv](https://github.com/mwaskom/seaborn-data/blob/master/taxis.csv) 保留原始 14 列，在 CSV 所在目录用 psql -X 对独立空库执行[导入脚本](../tools/business_profiles/rides.sql)，选择 [rides-v1](../backend/business_profiles/rides-v1.json)。上车时间用源文件的本地日期，仅取 2019 年 3 月。6,433 条样本中有 6,432 条在范围内。样本量不代表全市行程量。
- 支付方式和上车区缺失单列为 unknown。账单总额使用 total 原值，与车费 fare 单独统计。记录的 tip 无法反映乘客实际交付的所有现金小费。乘客人次按源表上报值相加，零值保留。按天汇总使用上车日，无司机收入、下车时间或到达区口径。

### 条件操作的作用范围

- 操作先绑定到上轮已确认的字段和单值，再共同作用于同一份状态。先匹配完整目录名称，剩余文字才可以解释为连接词。列出的条件数量需要与实际字段数相符，不自动猜测省略的条件。
- “日期和渠道都不动，按行政区看”保留指定条件。“仅保留渠道和行政区这两项筛选”会舍弃未列出的业务筛选。同一字段的保留、移除或替换指令发生冲突时，停止生成查询。撤销一轮后，其余指令在恢复的状态上执行。即使紧随一个完整的新日期，也只更新这次点名的字段。仅当历史范围为单个自然月时，才允许按“月份”锁定当前时间范围。
- 数据集引导语必须有相邻的全时段表达才能绑定到快照。只有排序依据明确、方向和极值指标一致且给出名次数量时，才把前置极值修饰语用于有界排名。该逻辑不改变目录指定的聚合方式。

### 修饰语和条件修改

- 指标的可选 `units` 列明同一原生单位的不同写法。单位只能跟在明确的指标及数量问法之后，不能替代指标，也不做换算。话题引导语只在完整分句边界识别，无法确认的限定依旧需要澄清。
- “保留”“不变”要求上轮已存在相应条件。“只保留”缩小继承的业务筛选集合，仍保留原时间。去掉某维度的筛选会清除它，把某个值剔除则做集合差。剔除最后一个已选值时先要求澄清。撤销会恢复修改前的筛选集合。
- “向前移一个月”以最近有效的单个自然月为基准。星期词之后紧跟上午、下午等词时，仍单独识别小时段。按某维度选取最高或最低的若干组时，排序指标和输出指标顺序分别处理，分组目标必须一致。

### 完整时间范围和多轮修改

- 全称词需要和明确的覆盖范围一起使用。“全部可用数据”“整个数据覆盖期”“自有记录以来”“从第一条记录到最后一条记录”均表示查询完整快照。“全部部门”仅指业务维度，“有效读数”是指标。不能由这类词自动取消日期筛选。
- 事实表目录使用已声明的左闭右开区间。区间可能跨越两个不完整的自然年，不能扩大到年初或当前日期。旧版电商目录继续使用自身的全部历史语义。完整区间和单个明确年月、相对月份同时出现时应澄清。
- 在同一话题中提出“取消日期限制”或“改成整个覆盖期”只修改时间条件。要保留已有筛选也可显式说明“其余条件不变”。切换新话题清空继承条件。撤销时按同一语法重建历史状态。没有明确结束日期的任意起始区间及任意自然语言表达仍可能需要澄清。
- 接入时一起更新 metric_query.py 和 spoken_scope.py，沿用原目录格式。回退前停用新增数据源绑定并同时还原这两个模块。新建的示例库需单独管理。

- 数据载体和完整时段同时出现时，可使用“这套报表从头到尾”等说法。孤立的“从头到尾”不自动扩大查询范围。只希望去掉某项限制时，应写出该条件和移除动作，例如“将日期筛选清掉，其他条件不变”。未说明修改对象时应先确认。

### 对象名称和多轮筛选

- 对已登记的筛选值，解析器会一起比较值别名和本维度限定词，优先匹配完整词组。限定词不能借用其他维度。同一完整名称命中多个不同取值时会要求澄清。目录登记的地点和快照前缀重叠时保留业务筛选。
- 识别清除指令时先保留目标字段的位置，字段名内部的短词不作为新取值。例如“把工作日类型这个条件去掉”只清除该字段。同时在指令外指定相同字段取值则仍按冲突处理。只在条件和清除动作均明确时接受停顿、语气词或前置目标。

- 可选的 entity 用于声明一行代表的业务对象。names 是行对象名，count 必须指向按非空列计数的指标，表中须有单列或组合键保证一行只表示一个对象。actions 仅填写与本数据时间依据相同的动作。需要识别来源表达时用 via 指定一个枚举维度。例见 [工单目录](../backend/business_profiles/service-v1.json)。业务负责人要确认对象、时间、计数键语义。程序只能检查配置类型和标识存在性。
- 口语数量问法映射到对象计数。已有明确指标时，独立的对象名只补充语境。通过某渠道的动作必须命中声明的渠道值、动作和对象。只在同一维度已明确排除一个或一组枚举值时，“其余某维度”才表示补集。同一维度的显式值替换要与上轮等值条件相符，不能跨字段替换。无法解析的历史轮次会中断自动继承。未确认的条件不能被自动忽略。
- 单个全局排名支持指标后接最高、最低等方向、数量及目录分组名。数值先排序再按要求舍入，并列按分组键稳定截取。组内排名、缺少排序依据及相互冲突的方向应先澄清。完整数据期使用目录中配置的日期边界，不能和另一个明确时间范围叠加。
- 接入同一版 fact_metrics.py、spoken_scope.py 和目录文件。旧解析器不认识 entity，回退时同步还原旧目录，停用新增绑定。独立示例库不会因回退源码而删除。

### 多轮修改和排名的歧义处理

- 在单一事实目录中，“只改日期”要求已有历史条件，且不接受同时替换指标或筛选。单独说“改成 6 月”须有已确认的完整单月，沿用该月的年份。并列的两个完整连续年份按合并期间处理，不填补年份间隙。季度、半年及跨月区间不能作为相对月份的依据。
- “日期和渠道保留”要求二者原本存在且没有被改写。“只保留渠道筛选”只在已绑定的业务筛选中保留该字段，继续沿用原时段。使用值指代时只接受唯一的等值条件。保留与删除同一字段、相互矛盾的修改和未指明的条件需要澄清。撤销使用独立的旧状态。
- 同一维度的多个取值可以按该字段并排列出，或请求明确的可加总指标合计。没有表明计算关系的并列取值仍可能要求澄清。“对比”只支持同维度多个具名取值的分组汇总，不计算差额、涨幅或同比。
- 问句可以把数量放在指标前，也可先说指标再给出分组和名次。要求明确排名依据、数量和一致的分组对象。字段名内的短别名不能引入新的筛选，独立写出的值仍按条件处理。
- 同时多选与漏选时，纠错提示分别指出错误 ID，再按目录标准名说明整组输出顺序。模型仍须重交计划并通过字段集合及只读校验，不能直接用提示中的内容查询。

### 组合条件与显式恢复

- “只看甲和乙”要求两个已登记值属于同一维度，使用 IN。“排除甲和乙”使用 NOT IN，保留未枚举的非空原值，SQL NULL 不会自然落入补集。需要统计缺失值时先按业务规则在视图中映射。“甲和乙之外的丙”要求丙独立于排除项。不同维度采用合取，跨维度或、冲突的限定或未识别的值都应澄清。
- 以年为两端的连续年度区间包括首尾全年，SQL 的结束边界为末年次年元旦。不得把倒序、缺少完整数据或多个孤立年度当成连续年度。行对象支持数量前置及后置问法，按明确维度“拆开看”表示分组。
- 用“恢复上次有效条件”显式回到同主题最近能解析的状态。“撤销上轮修改”回到修改前，随后可再改指标或筛选。仅从至多 32 轮用户文本重新解析，新话题截断历史。恢复依据是可解析的口径，无法据此确认过去执行成功、取回历史数据或撤回数据库操作。状态不足时要求澄清，不自动退回无筛选查询。

### 电商数据源的索引检查

原有订单、客户、付款和商品表仍来自独立业务数据源。用裸 CSV 建表时不会自动获得键和索引。对“按某种付款方式筛选订单，再统计整单金额”的查询，应先核对订单和客户 ID 的唯一性、连接字段类型、统计信息以及执行计划。复验环境对 orders.order_id 和 customers.customer_id 设置主键，给 order_payments(order_id, payment_type) 和 order_items(order_id) 建立索引后重放原查询。这里没有修改生产库、设置永久超时或自动建索引。正式迁移需要数据库负责人核对既有索引、写入开销和在线建索引窗口。

## 口径约束和故障行为

- 只有一个声明为 0 至 23 且单位含点或时的小时维度时，才统一处理汉字整点和上午、下午等时段。“下午两点到五点”表示 14 至 17 两端都包含的小时桶，等价于 14:00 至 18:00 前。分钟、跨午夜、冲突条件应先澄清。相邻两日需单独查询。多个时间口径应拆分或先指定唯一依据。
- 取消某个维度的限制仅清除该维度，其他条件继续生效。排除某个枚举值会增加不等条件。复合否定、未登记过滤值、服务目录之外的指标不能按无条件汇总。口语数量问法从受信目录的名称生成，不能替代完整的自然语言理解。

- 解析绝对日期、自然月、季度、半年、年度和明确的闭区间。中文日期的结束日包含在内。下一月、上一月、次月、去年同月等相对日期必须有单个完整月份作基准。跨年自动进位。只凭当前机器日期、半个月或季度不能猜出要查的单月。生产部署应由数据维护者更新覆盖时间。
- 事实目录最多回看最近 32 轮同一主题的问题。新话题清空条件。新指标、明确清除某维度、替换筛选和仅修改时间分别处理。未定义的筛选、混合时间、冲突条件、缺少明确关系的多个同字段取值或缺少指标时可能要求澄清。中文表达仍受已声明的词汇和语法约束。
- 模型接收目录中的标准中文名称、指标和维度 ID、解析器识别出的输出词和分组词、本轮问题和已识别条件。可确认口径时，历史问题通过已解析的条件继承，旧问题文本不再重复传给模型。模型不接收数据行或预期结果。事实目录要求模型选出的指标集合和分组集合与解析器一致。列顺序和排名按用户明确要求校正。计划错误最多再请求一次。字段不一致时提示删去多选项、补齐缺项和目标列数。如果前后没有共有项，明确要求整体替换该字段数组。纠错结果仍通过相同的字段与范围校验。编译器仅使用已验证的元数据和类型受限的谓词。SQL 仍经过字段、只读和可靠性校验。
- 支持 sum、count、distinct、avg、max、min、ratio、percent、per_day。count 按指定非空列计数，零分母为 NULL，空集的 SUM 为 NULL。百分比使用汇总后的分子和分母。分组键为并列时的次序依据，按原始值排序，最后才舍入。一次最多三个指标、两个分组和一个全局排名。分组内排名、自由 JOIN、外推缺失值和任意自然语言条件不在契约内。
- PostgreSQL 上通过 `exec_sql` 执行的已绑定 CoreDatasource 使用事务级只读、15 秒语句超时、2 秒锁等待上限，保留更严格的会话设置。结果超过 1,000 行时给出明确失败，避免把部分结果显示为完整汇总。该限制无法替代数据库级资源控制。异常结束回滚，不自动重试 SQL。生产池要单独评估断线检测和连接回收。
- 在 SQLBot 目录运行测试，先将 backend 加入 PYTHONPATH，再执行 `python -m pytest -q tests/test_metric_portability.py tests/test_catalog_selection.py tests/test_metric_labels.py tests/test_spoken_scope.py tests/test_fact_language.py tests/test_fact_scopes.py tests/test_full_period.py tests/test_spoken_modifiers.py tests/test_composed_requests.py tests/test_modifier_binding.py tests/test_monthly_facts.py tests/test_scope_edits.py tests/test_recovery_schema.py`。切换数据集时先固定程序和目录，再单独准备新问题和独立结果，逐项核对行、列、顺序、数值和空值。分别披露拒答、误拒、错误返回、重试及真实模型调用次数。线上仍需验证数据漂移、权限策略、长事务、跨时区和连续负载。
- 回退前停用对应数据源的入口，恢复先前绑定、源码和镜像后再开放。这里只引入可选目录，不修改已有表结构。示例导入是可选的独立库操作，回退程序不会删除该库。
