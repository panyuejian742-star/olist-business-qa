# 电商经营指标问数系统

面向电商运营的中文问数应用。支持历史订单、商品成交额、支付、履约指标和多轮筛选。系统解析用户明确的条件，由本地 Qwen 选择指标计划，再用 SQLGlot 编译和核验 SQL。PostgreSQL 只读执行，界面展示真实查询表格、SQL 和 Excel 导出。

| 验证 | v21 结果 |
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

演示脚本、代码定位和技术答辩见 [面试项目答辩手册](docs/面试项目答辩手册.md)。逐题证据见 [历史对照](evaluation/historical-comparison.json)、[新题结果](evaluation/heldout-results.json) 和 [部署复验](evaluation/verification.json)。

## 本地运行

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
