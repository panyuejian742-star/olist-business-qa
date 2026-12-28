# 智能问数 · 多轮筛选与经营指标核验

运营人员先查「2017 年 10 月 MG 州整单支付超过 160 BRL 的已送达订单数」，再问「那商品成交额呢？」。第一次查询得到 **156 单**。第二次查询若漏掉整单支付门槛，会得到 **80,710.11 BRL**。保留门槛后，结果为 **56,776.63 BRL**。两条 SQL 都能执行，差别在统计范围。

这个项目基于 [SQLBot v1.10.2](NOTICE.md)。我的改动集中在订单、商品明细和支付记录的统计粒度，追问中的条件继承与撤销，以及执行前的查询计划校验。界面、用户管理和模型接入沿用上游框架。

```text
中文问题 + 当前会话分支  →  明确要保留、替换、取消的条件
                              ↓
指标目录 + 模型选出的计划 →  校验统计粒度、时间范围和过滤条件
                              ↓
SQLGlot 编译和核验       →  PostgreSQL 只读执行  →  结果表、SQL 与导出
```

**先复现上面的差异**　按[离线验证步骤](evaluation/offline/README.md)准备六张公开表。固定指标计划，使用 PGlite 内存 PostgreSQL 执行视图与编译后的查询，核对 38 个历史用例和 2 个双轮对照。40 项均通过，覆盖的是条件解析、编译与执行，模型调用次数为零。

**再看跨业务迁移**　[数据契约与接入说明](v21/SQLBot/docs/portable-metrics.md)给出钢厂能耗、交通、工单等场景的时间粒度和字段约束。[指标计算](v21/SQLBot/backend/apps/db/fact_metrics.py)和[口语条件解析](v21/SQLBot/backend/apps/db/spoken_scope.py)共用同一套接口。新数据源仍需映射字段、定义指标、授权和验证参考值。

## 支付记录与订单不能混算

在 2018 年 3 月 MG 州已送达订单中，使用代金券的订单有 37 单，对应 49 笔代金券支付记录。若在统计笔数时按订单去重，就会少算 12 笔。详见[业务定义与追问规则](v21/SQLBot/docs/olist-business-scope.md)。

## 重新生成与继续追问

先查 MG 州 2017 年 12 月已送达订单，再问「那下个月的商品成交额呢？」。如果中间另查 SP 州 2018 年 3 月，回头对原追问连续重新生成，仍应查 MG 州 2018 年 1 月。Olist 原表合计为 113,543.88 BRL。只有另发一条「下个月」才应推进到 2 月。

指标问数沿同一会话的父记录回到原问题位置，保留选中的最新问法，排除中间放弃的分支。父记录缺失、跨会话或指向自身时，请补充完整条件。历史来自用户问题，不沿用之前生成的 SQL。可在 `v21/SQLBot` 下运行 `python -m pytest -q tests/test_sql_reliability.py tests/test_metric_query.py` 检查历史选择与月份推导。这里的金额用固定指标计划验证，未评估模型自由选指标的正确率。

## 早期版本验证记录

| 历史验证 | v21 原版结果 |
| --- | --- |
| 26 道固定 Olist 题复跑 | 22/22 道数值正确，4/4 道边界澄清 |
| 冻结版本后的 12 条新题 | 9/9 条数值正确，3/3 条边界澄清 |
| 本机空数据卷部署 | 导入六张原始表共 451,464 行，核对 81 项公式、15 条问答、只读权限、Excel 和重启恢复 |
| 源码包本地检查 | 529 项通过 |

相同题目的历史原版结果是 18/22 道数值正确。原版与 v21 的运行时点及调用路径不同，以上结果适用于固定的 Olist 业务题。

## 五分钟演示

1. 查询“2018年2月RS州，已送达订单数、商品成交额和支付总额分别是多少？按这个顺序返回。”结果为 **363 单、46,360.01 BRL、54,677.46 BRL**。
2. 另开会话，查询“2018年4月BA州，有至少一笔非信用卡支付记录的已送达订单数。”结果为 **45 单**。同一会话接着问“那支付记录金额合计呢？”，结果为 **5,770.54 BRL**。
3. 查询“2018年6月RJ州已取消订单的订单取消率是多少？”，查看系统为何先提示确认分母。

历史部署示例和源码位置见 [端到端示例](docs/olist-walkthrough.md)。逐题证据见 [历史对照](evaluation/historical-comparison.json)、[新题结果](evaluation/heldout-results.json) 和 [部署复验](evaluation/verification.json)。

## 本地运行

**版本边界**　更新了条件解析、业务配置、后端挂载与校验清单。当前默认数据源仍是 Olist。部署脚本会检查已有实例绑定的清单摘要，并只读挂载部分后端源码。已有实例继续用与原清单一致的目录管理，勿用修订目录覆盖，也不要改写状态文件来跳过校验。复验查询逻辑优先使用上面的离线入口。重新部署须另用独立项目和状态目录。固定镜像中的前端仍是原版本，执行错误详情的 Vue 修订只验证了源码渲染，尚未打包进镜像。

准备运行 Linux 容器的 Docker、Python 3.11、[固定 Docker 镜像](v21/SQLBot/tools/local_deploy/deploy.py#L17)和本地模型接口。部署脚本会核验 `http://127.0.0.1:18802/v1/models` 中的 `Qwen2.5-7B-Instruct-local-nf4` 模型 ID。仓库提供 [模型适配器](v21/model_runtime/serve_model.py)和 [启动脚本](v21/Start-Model.ps1)，所需模型权重与依赖由运行者在本地准备。

在仓库外准备一个 `model.env`，其中 `MODEL_API_KEY` 与自己的本地模型接口一致。在仓库根目录运行 PowerShell 命令。`-FetchData` 按固定来源清单下载并核对公开 CSV。已有完整 CSV 时可指定该目录并省略该选项。

```powershell
$python = (Get-Command python).Source
$local = Join-Path $env:LOCALAPPDATA 'olist-business-qa'
.\v21\Start-Clean.ps1 -PythonPath $python `
  -StateDirectory (Join-Path $local 'state') `
  -DataDirectory (Join-Path $local 'olist-csv') `
  -ModelEnvFile (Join-Path $local 'model.env') `
  -Project 'sqlbot-clean-olist-qa' -Port 18822 -McpPort 18823 -FetchData
```

部署成功后打开 [本地入口](http://127.0.0.1:18822/)。管理员初始配置由脚本写入上面指定的私有状态目录。登录后进入 **Olist经营分析**，选择 **Olist经营分析（业务口径）**。具体前提与复验命令见 [部署说明](v21/SQLBot/tools/local_deploy/README.md)。

本机验收使用固定镜像。若自行构建 SQLBot 渲染镜像，请先在 `v21/SQLBot/g2-ssr/` 放入你有权使用的 TTF 字体。发布副本排除了原包中的受限字体文件。

## 源码与许可

- [业务视图](v21/SQLBot/tools/business_profiles/olist_views.sql)按订单、商品明细和支付记录区分统计粒度。
- [指标计划与 SQL 编译](v21/SQLBot/backend/apps/db/metric_query.py)负责范围继承、口径约束与执行计划生成。
- [交互接入](v21/SQLBot/backend/apps/chat/task/llm.py)保留模型、编译与执行的审计记录。

本项目保留 SQLBot 原版的界面、账号、数据源和模型接口。本仓库整理了电商指标视图、受控编译、多轮筛选、评测和部署改动。上游版本及改动说明见 [NOTICE](NOTICE.md)，原版许可及 GPLv3 正文见 [LICENSE](LICENSE) 与 [COPYING](COPYING)。Olist 数据来源和许可见 [数据来源清单](v21/acceptance/source_manifest.json)与 [数据许可](v21/acceptance/data-source/LICENSE)。
