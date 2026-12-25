# 持续批量生产（当前入口）

唯一阶段控制器：`core.production.run_job`。固定费用域为 `configs/production_workspace.json` 指定的 `runtime/production.sqlite`。**不要另建批次账本绕过已有消费、未知请求或前账约束。**

## 登记新订单

示例用于说明输入结构。实际订单沿用已登记的工作区和业务资料。

```json
{
  "group_id": "new-orders",
  "atomic": false,
  "policy": {
    "workers": 2,
    "job_timeout_seconds": 1800,
    "max_attempts": 2
  },
  "jobs": [{
    "category": "bathroom_cabinet",
    "seed_asin": "B000000001",
    "seller_id": "EXAMPLE_SELLER",
    "brand": "EXAMPLE_BRAND",
    "sku_prefix": "EXAMPLE",
    "config_path": "D:/Amazon_pics/amazon_listing_factory/config.local.env",
    "purpose": "family_production"
  }]
}
```

- 图片测试使用 `image_test`。提供品类和来源 ASIN，可选 `child_ids` 和品牌。省略子体名单时只测试来源 ASIN。默认执行 `fetch,download,classify,brief,generate`，成图即时放到该测试目录的 `Fianl_pics`。
- 指定子体生产使用 `selected_production`。填写 `child_ids`，按所列子体制作正式上架包。来源 ASIN 用于发现家族。
- 全家族生产使用 `family_production`。从来源 ASIN 发现并冻结已核实的家族名单，逐子体推进。家族成员总数由来源证据确定。
- 正式生产默认采用 `progressive`。已有素材与结果先复用，独立资产继续推进，模板需要的业务字段到相应阶段再处理。`strict` 用于明确要求即时交付前检的任务。
- `stages` 用于限定维护范围。指定的阶段顺序沿用统一阶段控制器，成功记为 `completed`。正式上架包通过校验后才记为 `delivered`。
- 续跑使用原单号。需要从 ASIN 重新开始时，在正式订单详情选择「重新生产」，或在新任务的清单项写入 `reproduce_from`，值为当前正式订单号。登记会保留旧订单及回执，给新任务分配新订单号和工作目录。重复提交同一次登记仍指向该次新任务。只有旧图片测试记录时，直接登记指定子体或全家族生产即可。
- 草稿留空字段进入模板审计。工作簿写出并核验后，订单显示「草稿就绪」。正式提交所需证据补齐后，可在同一新任务继续。
- 默认逐项登记，返回 accepted / reused / rejected / initialization_incomplete。`atomic:true` 只保证账本登记全有或全无；文件初始化仍按各原预留路径幂等收口，不假称跨文件系统事务。
- 注册表全量巡检仍报告坏配置；运行只选合法、启用、具有所需能力的候选，不让坏备用否决好主路由。

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 scripts/factory.py batch create --state runtime/production.sqlite --input new-orders.json
& .\.venv\Scripts\python.exe -B -X utf8 scripts/factory.py batch run --state runtime/production.sqlite
# 一次排空可执行工作后退出：追加 --drain；没有 --watch-seconds 参数。
& .\.venv\Scripts\python.exe -B -X utf8 scripts/factory.py batch serve --state runtime/production.sqlite --port 8766
```

新任务沿用固定工作区、原订单租约和请求回执。账本记录每次准入，实扣以供应商账单为准。

`workspace-init --fresh` 仅用于真正的新安装配置；已有工作区继续使用原配置。`batch create` 可初始化缺失的当前账本并保持暂停，`batch resume` 开启已授权任务派工。已存在的账本不会重新创建，已有请求记录继续保存在同一账本中。

### 暂停期间切换工作区

普通 `batch rebind-source` 仅更新代码绑定。需要把现有订单全部留在历史区时，可在该命令中显式指定 `--isolate-existing`。账本必须处于暂停状态且无运行订单。代码绑定和历史分组一次提交，后续新单自动进入当前范围。同一决策重放不会将新单划入历史。

在 `batch status` 中，`counts` 只统计当前订单，`isolated_count` 统计历史组，逐笔记录保留原始状态及 `isolated` 标志。历史组不参与常规派工、自动接续、回执轮询、发布维护和通知。已交付文件、请求历史、费用及商品归属继续保留。登记相同原单显示 `isolated` 时不会恢复执行。

已明确授权恢复的原单，可在暂停状态下使用 `batch rebind-source --restore-isolated <原单号>`，并照常提供 `--expected-revision`、`--decision-id`、`--reason`。仅从历史组移出指定原单，保留原状态及请求凭证。切换、恢复分组和重新绑定均不启动派工，也不授权重发计费未知的请求。

## 控制台操作

### 新订单的异常接续

控制台新单默认勾选单图规划换线。批量登记可在单条订单写 `"retry_initial_planning": false` 关闭，单笔命令用 `new-job --no-retry-initial-planning`。按订单写入 `job.json`，历史订单缺字段不获得新额度。暂停、隔离和已有成功结果的处理不变。

- 每个子体仍只提交一张主体原图。原请求确已发出，遇到网关错误或未收到正文就中断时，先查已保存响应和可用的供应商回查。仍未取得结果才允许沿用原输入换不同线路补一次，可能重复计费。只在实际提交时消耗额度。原结果已到则就地恢复。没有备线时保留原请求。
- 生图沿用 `image_generation_retries`，可设 1 至 3 次，默认 3 次，含首发最多 4 次。已提交且无回图的超时会在原回执记录本次换线资格，重启沿用剩余额度。已保存图片或完整响应先本地恢复，有残包、已返回上游任务号或一般性的结果未知时不套用超时重发。原单的计费未决状态继续保留。
- 安装、控制台与回归默认使用项目 `.venv`。不再从全局环境或本地配置选择解释器。命令行在项目根目录运行，临时目录使用项目下的 `tmp`。

访问 `http://127.0.0.1:8766`。普通操作由程序携带当前 ID/SHA，不需要手抄：

- 业务资料按实际 seller/brand/site/category 档案匹配；显式 GTIN=false 优先。非豁免子体支持逐 SKU 的 product_id/type，禁止共用标识默认值。
- 发布校验成图、原回执和同子体合同的绑定。附加图位异常保留在清单中，必需图位齐备即可交付正式上架包。
- 来源下载失败可只重查所选来源。重观察使用原子体和来源凭据。
- 原回执的一次 copy 重试许可由原 service owner 消费；不用再开隐藏 retry 开关。未知 POST 不自动重发。
- 初始化和控制台结算中断可在原身份/决定下继续。浏览器保留未结算决定 ID，网络中断不自动另造授权。重新生产的图片和工作簿在新工作目录的 `Fianl_pics` 和 `Final_templates` 中交付。

`pause` 阻止新准入与派工，已发请求仍需收口；`resume` 恢复派工许可，但不会替代常驻 dispatcher。Ctrl+C 只终止本批次拥有的 worker 树，保留回执与预占。

## 连续运行与完成度

已知目标名单中 B 抓取失败时，A 可继续，B 仍在 RunScope 和 release 分母中。目标身份本身不明确仍不能声称完整交付。局部执行只检查实际消费范围的当前性，结构损坏与共享权限不明仍保持保护。

有效文案、成图和核验记录按当前子体与内容指纹复用。新源码由新派工进程接管，账本中的授权恢复状态继续生效。

- **资产进度**：已具备哪些来源、计划、候选和证据。
- **listing-ready**：完整目标家族的必需角色、模板实际选图、URL 和业务字段满足。
- **order-complete**：现有冻结 ImageTask 全集也完成。可选未上传的合格图可作为本地额外资产；未获资格的图不能借归档成为合格交付。

全家族正式生产先形成、生成并发布必需图，完成文案后立即写正式 XLSM 和 ZIP。首包写入后若进程中断，恢复时按子体、图位和输入指纹领取尚未发送的附加图。已有 POST 的图位等待原结果，收到原成图后本地恢复，收到明确失败证据后才切换线路。一份损坏的回执会单独告警，其余图位继续。补图的存储 GET 失败时保留原上传回执和已有归档，可针对同一对象续验。

控制台同时显示全单、必需和附加图位各自的完成数及总数，单列待查原回执、可执行图位和账本当前可领取图位。归档行显示归档时间、当前模板规则状态和过期 URL 凭据数。派工器心跳、暂停状态与工作区代码版本可在同页查看。工作簿和图片路径指向实际交付目录，可从同一归档下载 ZIP 和 XLSM。

发送准备、提交调用和结果返回已有独立记录：只有绑定原请求的准备阶段证明或真实连接 trace，才能记为未发送；普通超时、500、零 tokens 仍不能解除 unknown，也不自动退还预占。

## 交付与费用边界

图片目录保持 `Fianl_pics/<parent>/<child>/<role>.<ext>`，模板保持 `Final_templates/<parent>/<file>`。同订单已管理的输出可按已批准版本 CAS 更新，保留旧 SHA/备份；未知外部内容不被覆盖。已保存 URL 不因导出冲突重新 PUT。

包在 `delivery/<revision>/listing-package.zip`。二进制通过 ZIP64 分块写入和校验，逐成员比对清单与 SHA-256，结构化证据逐文件有界解析。复验只读取归档实际采用的图片 URL，每个成功的 GET 独立保存。模板规则升级时，核对原图、原回执和子体绑定，再以原生模板流程写出新修订，旧 ZIP 保留。原始私有 HTTP 留在原处，分发包保存核验摘要。控制台分别显示可下载归档与当前上架资格。

工作区备用线路通过当前代码和工作区注册表生效。冻结订单的自定义注册表和主线路仍按原配置核对。生图明确失败时优先选择另一网关主机。线路诊断使用单独的合成输入和回执，带图规划需返回指定结构，多参考图生图诊断需保存并读回有效原始图像。

控制台记录请求准入和可计算的费用估算。实际扣费按供应商账单核对，超时回执继续保留。

默认准入：`.\.venv\Scripts\python.exe -B -X utf8 scripts/run_production_tests.py`，最多 100 例 / 60 秒。配置脱敏，默认阻断外部 DNS/socket；允许 loopback 与 NUL。合成测试不代表四类真图质量、真实整包交付或持续无人值守验收。
