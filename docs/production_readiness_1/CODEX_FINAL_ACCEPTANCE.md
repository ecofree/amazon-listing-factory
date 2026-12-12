# 当前实施与运维交接（2026-11-17）

当前资格仍为 **ENGINEERING_INCOMPLETE**。本轮已经修复模板入口过宽、子流程原因/耗时丢失、旧错误混入本次结算，以及素材识别授权被内部次数上限挡住的问题。真实原订单已经继续生成、审核和上传；模板适用性与四类完整包尚未闭合。

最新记录见 [原订单恢复整改与真实验收](RESUME_REPAIR_20261117.md) 和 [执行清单](../remediation_20261116/execution_checklist.json)。当前冻结源码指纹为 `5c9aaff178aedbffed4e8b0d50049f3a30457683742a33222f4f4e3d6028d6b8`；默认生产套件 100 项、45.453 秒通过。本轮真实执行已收口：36 张候选、34 张审核通过并发布、68 份导出哈希匹配，完整上架包 0/4；两张硬事实失败与一个 SAM 分区阻塞保留。验收快照在 `test_runs/acceptance/20261117-resume-logic/live-results.json`，仍须区分候选图、QA、上传与完整包。

原账本已是 schema 4，本轮开始前 435 条消费准入记录哈希一致。下文较早的 schema 3 迁移说明、旧候选及部署描述仅保留为历史交接依据，不能替代当前状态。代码未提交、未推送。

基线 504cc7c2368b149a45b50a4901a01ab4bc2d60ec；目标分支 codex/model-native-image-refactor。本轮用户明确要求仅保留工作区修改，所有 implementation_commit 均为 null。冻结与结果见 [执行报告](../remediation_20261116/EXECUTION_REPORT.md)、[执行清单](../remediation_20261116/execution_checklist.json) 和 test_runs/acceptance/20261116-remediation/。

这是当前交接入口。旧 CI 和 2026-11-13 恢复文档仅为其各自 SHA 的历史证据；不得替代本轮验收。架构、状态与恢复约定分别见同目录 PRODUCTION_ARCHITECTURE.md、STATE_TRANSITION_SPEC.md、FAILURE_RECOVERY_MATRIX.md。

## 1. 运行模型与已选默认值

- 运行目录：D:/Amazon_pics/amazon_listing_factory；解释器：D:/anaconda/python.exe。
- 唯一生产入口：scripts/factory.py batch serve --dispatch；唯一原账本：runtime/production.sqlite。
- 控制台仅监听 127.0.0.1:8766。当前用户交互登录是 Windows 桌面通知的前提。
- scripts/Install-ProductionConsole.ps1 默认只预览；指定 -Install 才建立任务。已有同名任务不覆盖。任务在用户登录时启动，失败重启最多 3 次、间隔 1 分钟。
- scripts/Start-ProductionConsole.ps1 启动现有控制台/dispatcher；日志按独立文件保存于 runtime/service_logs。它不创建账本、升级 schema、增加预算或解除暂停。
- 控制台读取现有 config.env/config.local.env 中的 FACTORY_ALERT_CHANNEL 和 FACTORY_ALERT_WEBHOOK_URL；默认 Windows desktop，也可配置 HTTPS webhook。不得把 webhook 密钥放进报告。
- /healthz 检查实际 dispatcher 和通知循环，而非只验证网页。服务循环退出会令宿主退出，供操作系统监督器重启。

本轮没有安装真实计划任务，没有启用生产服务或发送真实通知。已完成隔离工作区内的实际控制台进程重启/暂停保持及只读采样短窗口验证。

## 2. 原账本维护顺序

此流程是已实现的维护入口，不是本轮已执行的生产操作。原账本仍为 schema 3；直接运行新 worker 会明确拒绝，不隐式迁移。

1. 固定原库及明确授权的已登记订单范围；停止旧服务并确认原 running worker 已收口。不得扫描或迁移未登记的历史 jobs。
2. batch maintenance-pause --decision-id <唯一编号> --reason <维护原因>：兼容原 schema 3 的显式维护入口，只在无 running worker 时记录决定并暂停。
3. batch backup --destination <新快照目录> --decision-id <唯一编号> --reason <原因>：维护锁、原 job 锁、SQLite backup、工件 SHA 校验，最后提交 commit.json；目的地不得覆盖或嵌入任何原订单。
4. batch verify-backup --snapshot <快照目录>：验证所有成员和 SQLite integrity_check。
5. batch restore-rehearsal --snapshot <快照目录> --destination <全新隔离目录>：保留 workspace/order/admission/decision/unknown 和字节身份；只改隔离副本中的登记路径。结果明确为 isolated_inactive，不能取得生产准入；绝不替换原库。
6. batch migrate-ledger --snapshot <快照目录> --decision-id <唯一编号> --reason <原因>：原表必须仍与已核对快照一致；显式 3→4；既有费用不清零。不能恢复绑定的 admission 继续阻止重复消费。
7. 按原授权核对 source revision，用 batch rebind-source --expected-revision <原值> --decision-id <编号> --reason <原因> 对原工作区协调。语义变化的原订单分别按 revise-order 协调，不能换订单。
8. 真正具备资料、预算和验收条件后才部署/恢复。预算变化仅用现有 authorize-budget，并保留原政策版本。

若 service sidecar 丢失但原 admission 快照和原 body 都在，batch restore-receipt --admission-id <原准入> --reason <证据> 只恢复原元数据，再调用原 receipt owner 的本地恢复；不发送新请求。其他收据种类仍使用自身权威，不泛化成自动重购。

快照会排除未提交原子写入临时文件和锁文件；迟到原始结果在维护结束后落盘。恢复证明覆盖进程/文件/数据库边界，不冒充 Windows 物理断电或另一机器恢复验证。

## 3. 原订单异常处理

Gemini 偶发 503、超时和 402 按短暂冷却及原额度内有限恢复处理。完整 `402 / insufficient_balance` 拒绝保留原响应和准入，等待 180 秒后由原阶段继续；来源识别/QA 的同一 owner 累计三次明确拒绝后升级处理。计划调用继续使用原 planning journal 上限。已成功的响应只本地复用。未确认结果的已发送请求仍保留 unknown，不能仅因冷却结束就重新付费。当前针对证据在 `test_runs/acceptance/20261116-transient-recovery/`；它不代表真实图片质量或供应商持续可用性验收。

先打开原订单证据。确定性文件/身份错误必须修复其来源。QA 事实不确定或硬失败，使用来源绑定的核实/拒绝；确认需要改图时提交明确修改目标和风险确认，原 journal 固定一次 revision，由原 worker 执行。重复点击、进程退出和旧候选失效不能获得额外生图。收到原结果则本地恢复，unknown 留在原费用域。

通知确认仅表示看见事件；不会批准候选或消费。通知失败按同一事件重试，投递失败/耗尽在控制台和健康检查可见。收到渠道响应不等于人已阅读。取消保留全部成功成果、拒绝和消费，不算完成订单。

## 4. 只读持续观察

scripts/Observe-ProductionConsole.ps1 -OutputDirectory <全新验收目录> -Hours 72 -IntervalSeconds 60

脚本只读原控制台 health/status，记录服务资源、订单、告警和费用投影；不派工、不重试、不改变状态。代码身份变化会结束本窗口，采样失败留为 unavailable。输出 observation.json 和 samples.jsonl 只是观察证据，必须与预先冻结的真实到达计划及逐单结果结合。短窗口测试不算 72 小时验收。

## 5. 保留的边界

四类卖家业务事实、可验证金额上界/原消费对账、真实通知、四家族完整包与 Excel 打开、真实图像标注和实际目标负载仍须分别验证。图片目录保持 Fianl_pics/<family>/<child>/<role>，模板保持 Final_templates/<family>/；成功原图、冻结范围和历史输出不被整改重建覆盖。
