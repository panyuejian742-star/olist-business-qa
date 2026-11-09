# 本地模型排队与恢复

仅本机隔离验收适配器。模型权重、NF4 量化、greedy、输入/输出上限、CPU embedding 和分块 prefill 保持原设置。

同一进程最多一个 GPU 推理任务，最多四个等待者，按 FIFO 接纳，排队等待最多 90 秒。饱和或超时返回 HTTP 503 与 Retry-After，不返回假答案。等待是异步的，模型列表/健康检查不依赖 GPU 空闲。该策略不抢占正在运行的推荐问题；用户可能仍需等其结束。

客户端排队时断开或取消，会移出队列。运行时断开通过 stop event 在下一次 prefill 分块或生成 token 后协作停止；只有实际推理线程结束才释放槽位。不可中断的 CUDA 操作没有强制终止保证。同步和流式异常均报错，流式失败不会另发正常 stop/length。写审计失败也作为失败返回，仍释放槽位。

运行目录中 model_runtime.json 记录神经推理配置，admission_policy.json 记录调度策略，loaded_source_sha256.json 记录三份实际加载代码。admission_events.jsonl 只记录请求 ID、状态、等待耗时与队列数量；model_requests.jsonl 保留实际模型输入输出及取消/错误状态，不含 Authorization。

运行 test_inference_gate.py 与 test_model_admission_api.py 检查 FIFO、容量、等待超时、取消、异常与恢复；ASGI 测试使用受控推理替身，不是神经模型结果。Windows 沙箱可能阻止 asyncio 的本机 socketpair，须使用可访问本机套接字的执行环境。Python、权重和依赖沿用 Start-Model.ps1 的显式路径，不安装到其他项目。

启动前确认 18802 属于本任务且已空闲，保留原进程命令和模型日志；Start-Model 拒绝占用端口，不自动杀进程。恢复上一版可从 20261026 旧固定源码包使用 Start-Model 启动，保留数据卷与旧验收目录。本轮没有数据库迁移、账号或 SQLBot 业务代码改动。
