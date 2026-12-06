# 社区模型工坊 · 夹具取还后台

本地 Python HTTP 后端（无第三方依赖，标准库实现），管理一天至多 **6 组、12 只
带编号夹具、2 个发放台** 的取还交接。核心能力是：在受理工单、发出取还票、
确认工序之前，保证**所有已受理组在任何未决票的现场结果下都能做完工序并退齐
夹具**，从制度上杜绝“两组各借一只、谁也凑不齐手头工序”的互相等待。

## 组件

| 文件 | 职责 |
|---|---|
| `planner.py` | 确定世界下的可行性规划器（记忆化 DFS），输出完整动作序列或等待关系 |
| `station.py` | 模拟发放台，独立持久化、整笔决定、离线可查回、票据幂等 |
| `backend.py` | 后台台账：全未决票组合准入、幂等写、查回/补投递、持久化 |
| `trace.py` | 可追溯展品交付域：夹具使用期、接触入账、追溯通知、复检覆盖、交付门禁与视图 |
| `demo.py` | 可复跑端到端示例（自动起停三个进程，含题目要求的四个原场景） |
| `demo_trace.py` | 可复跑追溯示例（真实进程）：同一夹具两个使用期的交付区分、复检覆盖不了晚到接触 |
| `test_planner.py` | 规划器属性测试（400 随机实例对拍无剪枝参考 BFS）+ 规则测试 |
| `test_backend.py` | 后台集成测试（假台端编排 success/void/offline/drop） |
| `test_trace.py` | 追溯交付规则测试（使用期/接触/通知/复检/交付/升级迁移/重启/并发） |

## 运行

需要 Python 3.10+，只用标准库。建议用 `-I` 隔离模式运行。

```bash
# 一键演示（自动选空闲端口、用临时目录、结束自动清理）
python3 -I demo.py
python3 -I demo_trace.py   # 可追溯展品交付：两使用期区分 + 晚到接触复检

# 测试
python3 -I test_planner.py
python3 -I test_backend.py
python3 -I test_trace.py

# 手动起服务
python3 -I station.py --id A --port 9001 --data ./data
python3 -I station.py --id B --port 9002 --data ./data
python3 -I backend.py --port 8080 --data ./data
```

## 核心设计：为什么不是“余量计数”

只借到少量夹具、柜上余量不足，本身都不能决定能否办票——夹具会随着工序推进
被释放、可在两台间流转，是否可完成是一个**带夹持释放约束的调度问题**。

每次写操作落账前，后台把全部未决票（含拟出的新票）各自独立视为 `success`
或 `void`，展开成 2^N 种现场结果组合；对每种组合把结果落到夹具去向上，
构造一个确定世界，交给 `planner.solve`：

- **全部组合都有解** → 允许受理/出票/确认；
- **任一组合无解** → 409 拒绝，返回失败的组合 `failing_outcomes` 与等待关系
  `wait_analysis`（哪个组缺哪类、该类夹具分别夹在谁手上、是否到拆卸步）。

规划器生成四类与业务一一对应的动作：`confirm`（确认下一道工序，枚举做法、
实际用的编号和夹持分配）、`take`（从夹具实际所在台借入，停用件除外）、
`return`（到拆卸步后还回发放台，两台都收；故障件进隔离区）、`swap`（为持有
仍在夹持的故障件的组换入同类可用替换件，旧件隔离、替换件接续旧件拆卸步）。
剪枝不丢解的论证写在 `planner.py` 模块头。

## 报障、换夹与检修放行

夹具一旦报障，**故障立即生效**（不做可行性准入，即使会让工单暂时做不完也
照登），并开一张维修单；同一只夹具至多一张未结维修单。

- **报障不改变实物去向**：仍在柜的故障件就地隔离（后台通知持有台端把它从
  可用柜存取走）；仍在组手里的保持持有，等待换夹或到拆卸步后退还隔离。
- **停用**：故障件既不能再借给任何组，也不能作为工序确认所用的夹具；因此
  规划器在所有未决结果组合里都把它当作不可用，**可行路径绝不依赖“尚未核实
  的检修”**。
- **报障前已签发的票**仍按台端实际结果结清；整笔未办则保持原去向。结清本身
  不解除故障。
- **纯退还故障件**：已到拆卸步的故障件可退到任一台隔离区；只退还故障件的票
  不因“当前无法完工”被拒（准入判定对该票豁免）。
- **换夹**：故障件仍被夹持时，发放员可为持有组签发换夹票，指定故障件、发放
  台和该台一只同类且可用的替换件。台端整笔确认接替成功或整笔未办；成功后旧
  件在该台隔离、替换件由原组持有并**接续旧件的拆卸工序**，组进度不变。两件
  及持有组在票未决期间遵守取还票的独占约束。替换件在换夹票未决期间也可能被
  报障：台端后来证实换夹完成时，替换件仍接续拆卸约束但保持停用，可继续按同
  样规则替换。
- **检修合格**由故障件实际已隔离的发放台按维修单确认；夹具涉及未决票时先结
  清交接。台端确认须持久化，后台核实本单的合格结果后才恢复该件借用资格。掉
  线或回包丢失后按**原换夹票或原维修单**查回台端结果；重送与迟到结果只作用于
  原票或原维修单。同一夹具检修放行后再次报障须开新单。

## 关键业务规则的落点

- **整笔交接**：台端对一张票只给 `success` 或 `void`，不拆开执行；`void`
  时台账完全不动（包括换夹票：旧件仍归原组并保持故障）。
- **夹持与拆卸**：取走时每只夹具登记最早可拆工序；工序确认时做法里的夹持
  规则必须被满足，同一夹具获更晚拆卸步时取较晚值；未到拆卸步的夹具出票
  退还会被 409 拒绝；最后一步结束后仍须实际交还，组才会置为 `done`。
- **未决票隔离**：同组旧票未结清前不能再领票或确认工序；未决票涉及的夹具
  不能再次出票；其他组照常办理（由全组合判定保证）。换夹票同样占用旧件、
  替换件与持有组。
- **离线与丢包**：台端决定落盘后即可离线；后台守护线程每秒、以及重启时，
  对每张未决票先 `GET /tickets/<id>` 查回，对每张未决维修单先
  `GET /repairs/<id>` 查回；台端无记录（当初离线没收到）则持**原号原内容**重新
  POST 投递。同一票/维修单不可能改成另一个最终结果，矛盾回执返回 409，晚到
  的旧回执不影响已被后续使用的夹具。
- **并发与幂等**：所有写请求在同一把锁内串行，按到达顺序解释；带
  `request_id` 的写请求重放返回首次结果，同 id 不同报文返回 409。
- **持久化**：后台与两台各自落盘（临时文件 + `os.replace` 原子替换），
  台端与后台互不共享存储。

## HTTP 接口（后台，默认 8080）

| 方法 路径 | 说明 |
|---|---|
| `POST /setup` | 登记两台与 1–12 只夹具（编号、类别、登记台），并向台端同步初始柜存；同时为每只夹具建立第 1 个使用期 `TN-n` |
| `POST /groups` | 受理一组顺序工序单（1–4 步，每步若干等效做法），准入判定后落账；新组即一件展品，可带 `exhibit_id/exhibit_name` 或 `exhibit:{id,name}`（缺省展品号=组号） |
| `POST /tickets` | 出取还票：`gid/station/take_ids/return_ids/take_release`，含全组合准入；success 结清时为每个 take 编号登记取用接触 |
| `POST /swaps` | 出换夹票：`gid/station/old_fixture/new_fixture`，含全组合准入；success 时为新替换件登记换夹接触 |
| `POST /faults` | 凭 `fixture` 报障开维修单；立即生效，不做可行性准入 |
| `POST /repairs/confirm` | 检修合格：`repair_id/station`（须为实际隔离台）；落 pending 后核实；**核实 success 与使用期更替同一落账** |
| `POST /repairs/receipt` | 台端维修单回执晚到/重送入口；矛盾回执 409 |
| `POST /confirm` | 确认工序：`gid/method_index/use_fids/clamp_extend`；落工序记录 `OP-n` 并按实际使用编号各登记一条工序接触；响应含 `confirm_id/contact_ids` |
| `POST /receipt` | 台端回执晚到/重送入口；矛盾回执 409 |
| `POST /reconcile` | 立即触发一次未决票/维修单查回与补投递（守护线程也会自动做） |
| `POST /plan` | 给定未决票结果假设，返回 `feasible` 与可照做的动作序列 |
| `POST /notices`（别名 `/trace/notices`） | 质检员针对 `tenure_id` 发布追溯通知（可带 `title/inspector/note`）；返回通知与实时展品行 |
| `POST /reinspections`（别名 `/trace/reinspections`、`/rechecks`） | 登记复检合格：`notice_id/gid`（或 `exhibit_id`）/`contact_ids`（也接受 `contacts`）/`inspector/note`；只解除所列接触在该通知下的原因 |
| `POST /deliveries`（别名 `/deliver`、`POST /groups/<gid>/deliver`、`POST /exhibits/<exhibit_id>/deliver`） | 库管登记一次实际交付：`gid` 或 `exhibit_id` + `receiver`（必填）/`receiver_org/note`；过四道门禁后落 `DL-n` |
| `GET /tenures?fixture=F&current=1` | 使用期列表（旧期保留）；`GET /tenures/<TN-id>` 含该期全部接触 |
| `GET /trace/contacts`（别名 `/contacts`） | 接触查询，过滤 `tenure_id/fixture/gid/notice_id`；每条含所属期与票/工序依据 |
| `GET /notices`（别名 `/trace/notices`） | 通知列表与计数；`GET /notices/<NT-id>` 返回逐展品行（分类、接触依据、待核实票、原交付） |
| `GET /reinspections?notice_id=&gid=` | 复检记录列表（别名 `/rechecks`） |
| `GET /deliveries`、`GET /deliveries/<DL-id>` | 交付记录与接收方 |
| `GET /trace/exhibits` | 全部展品（组）列表：交付状态、开放原因、是否在追溯范围；`GET /trace/exhibits/<gid>` 为单件完整追溯档案 |
| `GET /state` | 既有台账 + 新增 `trace_schema/trace_seq/tenures/contacts/confirms/notices/reinspections/deliveries/exhibits` |
| `GET /idempotency/<request_id>` | 查回某次写请求的首次响应 |

`GET /state` 的 `fixtures[fid]` 含 `location`（台账去向，仍在票面结果约束下）、
`verified_location`（已核实去向，隔离件显示为 `["isolation", 台]`）、`faulty`、
`usable`、`isolation`、`repair_id`，以及 `group_disassembly`（该组当前适用的
拆卸工序，换夹后替换件接续旧件的 `release_step`）。顶层另有 `faults`、
`repairs`、`isolation`、`pending_repairs`。

工序单做法格式：

```json
{"name": "assemble",
 "need": {"X": 1, "Y": 1},
 "clamp": [{"category": "X", "qty": 1, "until_step": 3}]}
```

`need` 是该步同时需要的类别与数量；`clamp` 声明其中多少只必须一直夹到
`until_step`（本组尚未完成的一步）完成。

台端接口（`station.py`）：`POST /tickets` 整笔受理（`kind=swap` 的换夹票亦
走此入口）、`GET /tickets/<id>` 查回执、`POST /repairs` 检修合格（幂等）、
`GET /repairs/<id>` 查维修结果、`POST /isolate` 就地隔离（幂等）、
`GET /isolations/<id>` 查隔离结果、`POST /mode` 切换 `normal/offline/drop_reply`
（仅演示用）、`GET /state` 看台端柜存/隔离区/票据/维修单、`POST /sync` 初始化柜存。

## 可追溯展品交付（使用期 · 接触 · 通知 · 复检 · 交付）

背景：夹具检修后已重新借出，工坊才发现它可能在上一使用期压歪了展品。
库管要拦住未交展方的展品、查清已交给谁并组织追回；质检员要按夹具使用期
发追溯通知、按接触依据登记复检。这部分逻辑在 `trace.py`，由 `backend.py`
在既有结清/确认/核实的同一把锁、同一次状态变更里挂接，**不改变原有取还、
换夹、报障、检修、准入与幂等语义**。

### 领域模型与不变量

- **组 = 一件展品**：`POST /groups` 新受理的每组对应一件展品，可带
  `exhibit_id`（缺省=组号）与 `exhibit_name`。每件展品至多一条实际交付。
- **使用期 `TN-n`**：夹具在 `POST /setup` 登记时即有第 1 期
  （`started_by=registration`）；此后**每次后台核实维修单合格**
  （`settle_repair` 的 success 一次性落账）把当前期封口（`ended_by`
  指向维修单）并开新期（ordinal+1，`started_by=repair_verified:<R>`）。
  旧期永久保留、可 `GET /tenures` 查询、可被通知引用。重复回执在状态
  守卫处返回，不会再次更替使用期。
- **接触 `CT-n`**（每条都带 `tenure_id` 与依据 `ref_type/ref_id`）：
  - 取还票 **success 结清**：每个 `take_ids` 编号一条 `kind=take`；
  - 换夹票 **success 结清**：仅新替换件一条 `kind=swap_install`
    （旧件是被换下，其历史接触保留）；
  - `POST /confirm` 成功：落工序记录 `OP-n`，并按 `use_fids` 实际编号
    各一条 `kind=process`（带 `step/method_index`）。
  - 接触与票结清 / 工序确认**一同生效**；带 `dedup` 键，同一业务动作
    重送（含 request_id 重放、同票重复回执）只记一次。归还、换下、
    检修放行都不删除既有接触。
- **通知 `NT-n`** 针对一个使用期发布，是**持续覆盖**而非快照：展品行由
  当前 `tenure_id` 匹配的全部接触，加上“可能在该期装上该夹具”的未决
  取用票（`F ∈ take_ids`）或换夹票（`F = new_fixture`）实时算出。
  同一件展品在一张通知里只列一行，列出全部接触依据与待核实票。
  未决票结清 success → 当次补实接触；整笔 void → 待核实原因撤去；
  其他已证实接触不受影响。通知只写通知台账，**不改夹具借用/故障/检修状态**。
- **复检 `RI-n`**：`{notice_id, gid|exhibit_id, contact_ids[]}` 登记
  本次检查覆盖的已证实接触；清除是“**通知 × 接触**”粒度——只解除这些
  接触在该通知下的原因。该展品在本通知下若还有未决票待核实原因，
  `409 pending_reasons_must_settle_first`；复检之后新增/补实的接触
  （如更后一步的工序确认、晚结清的票）仍是开放原因，须再复检。
- **交付 `DL-n`**：`POST /deliveries` 记录接收方。门禁按顺序校验：
  组存在且在追溯范围 → 未交付过（单件一次，重复 `409 already_delivered`）
  → 工序全部完成 → 夹具实际退齐（无 `location==["group",gid]`）
  → 该组无未决票 → 跨所有通知无开放原因（否则
  `409 trace_reasons_open` 并附 `reasons`）。交付后才发布的通知命中时，
  通知行与 `/trace/exhibits/<gid>` 都带原交付与接收方。

### 通知里的四种展品分类

| `classification` | 含义 | 库管动作 |
|---|---|---|
| `withhold` | 未交付且有未被本通知复检覆盖的已证实接触 | **尚未交付·须扣留**（交付接口也会 409） |
| `recall` | 已交付且有开放接触原因 | **已交付·须追回**（行内带 `delivery.receiver`） |
| `awaiting_ticket` | 没有开放接触，只剩未决取用/换夹票原因 | 等票据结果；票 success 补实、void 撤因 |
| `no_action` | 有接触记录但所有原因已被复检覆盖（或原因已撤） | 目前无需处置（已交付者仍可查交付记录） |

### 升级与并发

- 旧版 `backend.json`（无 `trace_schema`）在后台启动时自动迁移：新增
  追溯集合与一条夹具基线使用期；**升级前已受理的组标记
  `traceable=false`**，沿用原办理方式，`GET /trace/exhibits` 与
  `/trace/exhibits/<gid>` 标明不在追溯范围，且不为其新动作之外的历史
  补造任何接触；对旧组调用 `/deliveries` 返回
  `409 legacy_group_out_of_trace_scope`。
- 所有写请求与后台查回线程都在同一把可重入锁内串行，按到达顺序解释；
  接触入账与结清/确认同变更、检修核实与使用期更替同变更，因此并发的
  交付/通知/复检/接触入账总能对应一个一致受理顺序（见
  `test_trace.py::test_concurrent_trace_writes_keep_consistent_order`）。
- 追溯记录用独立序号 `trace_seq`（`TN/CT/OP/NT/RI/DL` 共用），
  既有 `T/R` 编号约定不变；全部新集合随 `backend.json` 原子落盘，
  重启后可继续查询与办理。

### HTTP 用法：两个使用期区分（curl 走查）

手动起三个进程（数据目录共用 `./data`，与上文相同）：

```bash
python3 -I station.py --id A --port 9001 --data ./data
python3 -I station.py --id B --port 9002 --data ./data
python3 -I backend.py  --port 8080 --data ./data
B=http://127.0.0.1:8080
```

在**全新 `./data`** 上按下面顺序调用，编号与 `demo_trace.py` 场景一一致
（`TN-1` 为 F 的登记期）：

```bash
# 1) 登记两台与唯一夹具 F（A 台，类别 X）-> 自动建 TN-1
curl -s $B/setup -H 'Content-Type: application/json' -d '{
  "stations": {"A": {"port": 9001}, "B": {"port": 9002}},
  "fixtures": [{"id": "F", "category": "X", "home": "A"}]}'

# 2) 新组=展品 E-001，一道工序需 1 只 X
curl -s $B/groups -H 'Content-Type: application/json' -d '{
  "gid": "G1", "exhibit_id": "E-2026-001", "exhibit_name": "铜樽（甲）",
  "steps": [[{"name": "assemble", "need": {"X": 1}, "clamp": []}]]}'

# 3) TN-1 内取用 F（T-1）-> 自动接触 CT-2；确认工序（OP-3）-> 接触 CT-4；归还（T-2）
curl -s $B/tickets -H 'Content-Type: application/json' -d '{
  "gid": "G1", "station": "A", "take_ids": ["F"], "take_release": {"F": 1}}'
curl -s $B/confirm -H 'Content-Type: application/json' -d '{
  "gid": "G1", "method_index": 0, "use_fids": ["F"]}'
curl -s $B/tickets -H 'Content-Type: application/json' -d '{
  "gid": "G1", "station": "A", "return_ids": ["F"]}'

# 4) 工序全完成、F 退齐、无未决票 -> 登记交付 DL-5 与接收方
curl -s $B/deliveries -H 'Content-Type: application/json' -d '{
  "gid": "G1", "receiver": "市博物馆展陈部 · 林展", "receiver_org": "市博物馆"}'

# 5) F 报障（R-3）并由实际隔离台 A 确认检修合格 -> TN-1 封口、TN-6 开启
curl -s $B/faults -H 'Content-Type: application/json' -d '{"fixture": "F"}'
curl -s $B/repairs/confirm -H 'Content-Type: application/json' \
  -d '{"repair_id": "R-3", "station": "A"}'
curl -s "$B/tenures?fixture=F"

# 6) TN-6 内 F 装到 E-002（G2），办完并交付给青少年宫（DL-10）
curl -s $B/groups -H 'Content-Type: application/json' -d '{
  "gid": "G2", "exhibit_id": "E-2026-002", "exhibit_name": "玉璧（乙）",
  "steps": [[{"name": "assemble", "need": {"X": 1}, "clamp": []}]]}'
curl -s $B/tickets -H 'Content-Type: application/json' -d '{
  "gid": "G2", "station": "A", "take_ids": ["F"], "take_release": {"F": 1}}'
curl -s $B/confirm -H 'Content-Type: application/json' -d '{
  "gid": "G2", "method_index": 0, "use_fids": ["F"]}'
curl -s $B/tickets -H 'Content-Type: application/json' -d '{
  "gid": "G2", "station": "A", "return_ids": ["F"]}'
curl -s $B/deliveries -H 'Content-Type: application/json' -d '{
  "exhibit_id": "E-2026-002", "receiver": "江滨青少年宫 · 陈老师"}'

# 7) 事后只针对旧期 TN-1 发通知 NT-11：只列 G1/E-001，recall，
#    带 DL-5 与“市博物馆…”接收方、CT-2(take/T-1)+CT-4(process/OP-3) 依据
curl -s $B/notices -H 'Content-Type: application/json' \
  -d '{"tenure_id": "TN-1", "inspector": "质检科 · 周岚"}'
curl -s $B/notices/NT-11 | python3 -m json.tool

# 8) 针对新期 TN-6 的通知 NT-12 只命中 G2/E-002（同样 recall + DL-10）
curl -s $B/notices -H 'Content-Type: application/json' -d '{"tenure_id": "TN-6"}'
curl -s $B/notices/NT-12 | python3 -m json.tool

# 接触可按使用期/展品/通知反查，每条都带票或工序依据
curl -s "$B/trace/contacts?tenure_id=TN-1" | python3 -m json.tool
curl -s "$B/trace/exhibits/G1" | python3 -m json.tool
```

### HTTP 用法：复检覆盖不了晚到接触（关键调用）

完整带台端离线/查回的脚本化流程由 `python3 -I demo_trace.py` 自动演示
（场景二，含断言）。手工调用的核心顺序如下（ID 以响应为准）：

```bash
# 通知发布时若存在未决取用票 T-pending，行内出现 awaiting/待核实原因；
# 未结清前复检被拒：
curl -s $B/reinspections -H 'Content-Type: application/json' -d '{
  "notice_id": "NT-1", "gid": "G3", "contact_ids": ["CT-2", "CT-4"]}'
# -> 409 pending_reasons_must_settle_first, pending_ticket_ids=["T-3"]

# 台端恢复后触发查回/补投递，T-3 success：取用接触补实，待核实原因撤除
curl -s $B/reconcile -X POST
curl -s $B/notices/NT-1 | python3 -m json.tool

# 质检员对当时全部已证实接触登记复检 RI-1（只解除这些接触在 NT-1 下的原因）
curl -s $B/reinspections -H 'Content-Type: application/json' -d '{
  "notice_id": "NT-1", "gid": "G3",
  "contact_ids": ["CT-2", "CT-4", "CT-6"], "inspector": "周岚"}'

# 之后第 2 步确认产生晚到接触 CT-9（RI-1 未覆盖），归还后交付被拦：
curl -s $B/confirm -H 'Content-Type: application/json' -d '{
  "gid": "G3", "method_index": 0, "use_fids": ["F"]}'
curl -s $B/deliveries -H 'Content-Type: application/json' \
  -d '{"gid": "G3", "receiver": "省博物院 · 赵馆长"}'
# -> 409 trace_reasons_open, reasons[0].contact_id == "CT-9"

# 对晚到接触补复检 RI-2 后交付成功；交付后再发同期间通知 NT-2 会命中并
# 判 recall，行内仍能查到刚登记的交付与接收方
curl -s $B/reinspections -H 'Content-Type: application/json' -d '{
  "notice_id": "NT-1", "gid": "G3", "contact_ids": ["CT-9"]}'
curl -s $B/deliveries -H 'Content-Type: application/json' \
  -d '{"gid": "G3", "receiver": "省博物院 · 赵馆长"}'
curl -s $B/notices -H 'Content-Type: application/json' -d '{"tenure_id": "TN-1"}'
```

可复跑示例与测试：

```bash
python3 -I demo_trace.py     # 真实起停 3 个进程，两个规定场景全程打印+断言
python3 -I test_trace.py     # 11 组规则/并发/迁移/重启测试（假台端，秒级）
```

## 演示场景（`python3 -I demo.py`）

1. **单票无冲突却造成两组互相等夹具**：G1 持 X、G2 持 Y 且都夹着，G1 再借
   柜上最后一只 X 的票票面完全合法，但 `success` 结果下规划无解 → 409 拒绝，
   响应中给出失败组合与等待链；随后演示 `void` 组合下的可行办完路径。
2. **另一台未决票回包丢失**：`drop_reply` 下台端执行落盘但丢回包，后台挂
   pending 并自动查回；重启后查回；完全离线期的票在恢复后原票补投递；
   同票重放幂等、矛盾回执不改判；`request_id` 写幂等。
3. **夹具未到拆卸步时完成换夹**：持有组的两只夹具都夹到第 2 步，第 1 步完成
   后其中一只报障（仍夹持）。发放员签换夹票把故障旧件换成同台同类替换件；
   台端整笔成功 → 旧件在该台隔离、替换件接续第 2 步的拆卸约束，组进度不变。
   随后第 2 步照常完成、归还可用件，隔离旧件经该台按维修单确认放行。
4. **换夹回包未到时替换件也被报障**：换夹票因 `drop_reply` 挂 pending，替换
   件随后被报障。后台自动查回证实换夹完成后，替换件仍接续拆卸约束但保持停用
   （不能用于工序确认）；再按同样规则把它换成另一只可用件，两件隔离件分别按
   各自维修单放行。整个过程演示“停用件可用换夹与退还隔离绕开，绝不依赖尚未
   核实的检修”。

`python3 -I demo_trace.py` 另跑两个追溯专项场景：**同一夹具两个使用期的
展品交付区分**（旧期通知只追回已交付的 E-001 并带出接收方，新期 E-002
不受影响）与**复检覆盖不了晚到接触**（待核实票守卫、复检按接触解除、
晚到工序接触重新阻断交付、交付后新通知仍可查接收方）。

## 持久化与清理

各进程把 JSON 状态写到 `--data` 指定目录。手动运行时删除该目录即可复位；
`demo.py` 与测试套件使用临时目录并自动清理。
