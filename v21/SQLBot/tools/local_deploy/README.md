# 从公开 CSV 初始化独立 SQLBot

主机部署与验收只需 Python 3.11 标准库和 Docker CLI；无需使用其他项目的虚拟环境。固定镜像中已有 PostgreSQL、SQLBot、向量模型和 SQL 编译依赖。本轮使用缓存镜像、已下载的官方 CSV 和已运行的本地 Qwen 模型；没有验证全新电脑的 Docker 安装、镜像联网下载或 GPU 驱动安装。

固定镜像为 `dataease/sqlbot@sha256:1a573b42481b4cf95ac225ed9e93fbc6821d56f1ced859f779c0e014df24acb4`。模型须在本机 18802 就绪，名称为 Qwen2.5-7B-Instruct-local-nf4，模型凭证保存在外部文件（仅 `MODEL_API_KEY=...` 即可）。也可按包内 Start-Model.ps1 启动已有权重和依赖；不要把密钥写到命令行或源码中。

在固定源码包根目录运行：

```powershell
.\Start-Clean.ps1 -PythonPath 'D:\conda_envs\zhiyan\python.exe' -StateDirectory 'D:\AIProjects\work\system_validation\deploy-private\my-clean' -DataDirectory 'D:\AIProjects\outputs\SQLBot电商业务配置_20261025\data' -ModelEnvFile 'D:\AIProjects\work\system_validation\validation.env' -Project 'sqlbot-clean-local'
```

StateDirectory 必须在 SQLBot 源码目录之外，初次使用为空目录。里面包含新生成的数据库、只读账号、管理员密码、令牌和资源归属状态；不要复制、提交或分享此目录。脚本不会读取旧客户端状态，不克隆旧数据库。只复用外部模型接口密钥。新项目容器与四个数据卷均单独命名，默认本机端口 18810/18811，可用 Port/McpPort 参数更改。原 18800/18801 与旧数据卷不受影响。

DataDirectory 包含固定 revision `d9e49802f3e92d09ee94ab9ccc5e457f207a8959` 的六个 CSV、README.md、LICENSE。全部按包内清单核对原始字节，校验失败会保留文件并停止。若没有缓存，增加 `-FetchData` 从该固定官方 GitHub revision 下载；下载前核对固定来源清单，下载后核对 SHA256，不覆盖已存在但不匹配的文件。本轮实际验证了缓存校验路径，未重新下载八个文件。

顺序为：资源与端口预检、生成独立私有配置、全新卷启动、事务导入及逐行类型化哈希、建立业务视图、原生 API 配置、按实际 workspace/datasource ID 生成绑定，再启动载入。旧固定 ID 不会复制到新实例。原生术语 17 个父词和 59 个别名、SQL 示例 15 条均生成实际向量。设置了 Hugging Face 离线模式，使用镜像内向量模型。

重复运行同一命令可恢复：原始表已完整存在时只校验，不追加或重建；半次导入事务回滚后可重试；模型、空间、数据源按原生身份恢复，术语和示例内容一致时跳过写入。外来容器、卷、改变的源码或部署参数会被拒绝。不自动删除数据，不自动接管来源不明的资源。一次 API 已提交但本机状态未保存时，下次先按唯一名称核对已创建资源，避免盲目重复。

验收不需要安装主机第三方依赖，示例：

```powershell
& 'D:\conda_envs\zhiyan\python.exe' -S .\SQLBot\tools\local_deploy\acceptance.py --state-dir 'D:\AIProjects\work\system_validation\deploy-private\my-clean' --output-dir 'D:\AIProjects\outputs\SQLBot-clean-check-1'
```

执行 81 条业务公式核对、15 条已公开问答（13 数值＋2 澄清）、Excel 实际单元格比较、向量与源码绑定、只读账号权限验证。严格评分器复用固定源码并在隔离容器执行；参考数据不进入模型请求。输出使用新目录，保存 SQL、模型审计、事件和原始结果；若已有 started 而没有完整结果，停止并要求先核对实际会话。复放不是新的未见集成绩。

分步诊断使用 `deploy.py init/start/seed/views/configure/restart --state-dir ...`；init 还需与 Start-Clean 相同的 project/source-root/data-dir/model-env 参数。`interrupt-seed` 仅供本次全新、专用隔离库的受控恢复验收，会在 orders 表导入后抛错并回滚，不能用于已有真实数据。失败诊断保存在私有状态目录，可能含配置与加密值，勿分享。正常终端不打印凭证。

停止或回收前核对 deployment.json、Compose project 标签和完整数据卷清单。可用私有 compose.json 与 private.env 停止这一项目以保留卷；本工具没有自动删除数据卷的命令。新实例仍是有限电商指标系统，不是生产安装器；生产账号策略、外部数据库、跨机 GPU 环境及负载需另验收。

冷启动修正：导入事务中对六张原始表显式执行 ANALYZE，确保业务视图查询开始前已有规划统计；不依赖后台自动分析的时机。专用只读角色设置 30 秒 statement_timeout，避免错误执行计划无界占用资源。初始化重复运行仍校验全部行哈希并刷新统计，不修改业务行。首版冷库验收曾因缺少统计导致月度汇总长时间写临时文件，该失败和执行计划保留；修订版需在全新卷上重新验收。
