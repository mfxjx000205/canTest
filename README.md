# CANtest

CAN / CAN FD 总线测试控制面。底层用 [python-can](https://python-can.readthedocs.io/) 驱动硬件，
对外暴露一套 HTTP + WebSocket 接口，供自动化测试平台直接调用——平台侧不需要装任何 CAN 驱动，
也不用管 socketCAN、PCAN、Kvaser 之间参数怎么不一样。

```
┌──────────────────┐   HTTP / WebSocket    ┌──────────────┐   驱动     ┌─────────┐
│  自动测试平台     │ ────────────────────▶ │   CANtest    │ ─────────▶ │ CAN 硬件 │
│ (pytest / 脚本)  │ ◀──────────────────── │  FastAPI 服务 │ ◀───────── │  / 总线  │
└──────────────────┘   {"ok": true, ...}   └──────────────┘   收发      └─────────┘
```

## 环境与硬件

| 项目 | 实际配置 |
| --- | --- |
| 操作系统 | Windows 10/11（Linux 亦可，走 socketCAN） |
| 分析仪 | PEAK **PCAN-USB Pro FD**（双通道 `PCAN_USBBUS1/2`） |
| 驱动 | PCAN-Basic 4.9.0.942，`PCANBasic.dll` 已在 System32 |
| 总线 | 1 Mbps 经典 CAN，控制器时钟 80 MHz，采样点 80% |
| python | 3.9+（实测 3.13） |

Linux 上把 `interface` 换成 `socketcan`、`channel` 换成 `can0` 即可，其余接口完全一致。

## 安装与启动

```bash
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"      # Linux: .venv/bin/pip

.venv\Scripts\python -m cantest probe      # 自检：驱动 DLL / 后端 / 通道
.venv\Scripts\python -m cantest serve      # 起服务，默认 127.0.0.1:8700
```

Windows 上不想敲命令，双击仓库根目录的 `start-cantest.bat` 就行：它自己建 `.venv`、
装依赖、探一遍后端、挑空闲端口并打开控制台。参数与上面的命令一一对应：

```
start-cantest.bat          # 自动挑端口并打开浏览器
start-cantest.bat 8710     # 固定端口
start-cantest.bat probe    # 只做硬件自检，不起服务
start-cantest.bat reset    # 删掉 .venv 重来（依赖装坏了时用）
```

`probe` 的输出就是你排障的第一现场：

```
平台        : Windows  (Python 3.13.14)
python-can  : 4.6.1
默认后端    : pcan
驱动 DLL    :
  [OK]   PCANBasic.dll
  [MISS] canlib32.dll
通道        :
  pcan/PCAN_USBBUS1
  pcan/PCAN_USBBUS2
```

接口文档：服务起来后访问 <http://127.0.0.1:8700/docs>。
可视化控制台：<http://127.0.0.1:8700/ui>（不用写 curl，见 [可视化界面](#可视化界面)）。

## 五分钟上手

先不接硬件，用 `virtual` 后端跑一遍——**能跑通说明装对了**，再换真机。

```bash
python -m cantest serve --port 8700
```

```bash
# 1) 开一个虚拟通道
curl -s -X POST http://127.0.0.1:8700/api/v1/buses \
  -H "Content-Type: application/json" \
  -d '{"interface":"virtual","channel":"demo"}'
# → {"ok":true,"data":{"id":"virtual-demo-1", ...}}

# 2) 发一帧（ID 写 0x 字符串即可）
curl -s -X POST http://127.0.0.1:8700/api/v1/buses/virtual-demo-1/send \
  -H "Content-Type: application/json" \
  -d '{"id":"0x181","data":"1102"}'

# 3) 读回来（消费式；虚拟总线会广播回自己）
curl -s -X POST http://127.0.0.1:8700/api/v1/buses/virtual-demo-1/receive \
  -H "Content-Type: application/json" -d '{"count":10,"timeout_ms":1000}'

# 4) 统计
curl -s http://127.0.0.1:8700/api/v1/buses/virtual-demo-1/stats
```

换成真机只改第 1 步的 `interface` / `channel`：

```bash
curl -s -X POST http://127.0.0.1:8700/api/v1/buses \
  -H "Content-Type: application/json" \
  -d '{"interface":"pcan","channel":"PCAN_USBBUS1","bitrate":1000000,
       "f_clock_mhz":80,"sample_point":0.8,"listen_only":true}'
# → {"ok":true,"data":{"id":"pcan-usbbus1-1", ...}}
```

`listen_only=true` 表示**不发 ACK、不发错误帧**，对在役总线只读。
后续用返回的 `data.id` 替换 URL 里的 `virtual-demo-1`。

真机上「发一帧等响应」用 `transact`，一次调用拿到往返时延：

```bash
curl -s -X POST http://127.0.0.1:8700/api/v1/buses/pcan-usbbus1-1/transact \
  -H "Content-Type: application/json" \
  -d '{"frame":{"id":"0x601","data":"3E00"},
       "expect":{"can_id":"0x581","timeout_ms":200}}'
```

这需要总线上**真有 ECU 应答** `0x581`（UDS TesterPresent 的典型问答）；没有对端就会
`408 timeout`，那是断言在正常工作，不是接口坏了。

完整的测试路径（含双通道自环验证发送）见 [怎么测：三条递进路径](#怎么测三条递进路径)。

## 可视化界面

不想写 curl 的时候，服务自带一个单页控制台，**零依赖、无外网也能用**。

```bash
python -m cantest serve --port 8700
# 浏览器打开 http://127.0.0.1:8700/ui
```

页面分四块：

| 区域 | 作用 |
| --- | --- |
| 左侧栏 | 开通道（接口 / 通道 / 波特率 / 采样点 / `listen_only`）、会话列表与状态 |
| 顶部 | 安全横幅 + 实时统计（帧率、总线负载、RX/TX、错误数） |
| 中间 | 帧表，实时滚动（RX 蓝 / TX 橙），点任意一行可把它回填到发送区 |
| 底部标签 | 发送（单帧 / 周期 / 事务）· 过滤（ID 掩码 + 按位）· 录波（录制 + 回放）· 日志 |

几件上手才会知道的事：

**1. `listen_only` 默认勾选。** 取消勾选并且后端是 `pcan` / `socketcan` / `kvaser` / `vector` 时，
顶部会立刻出现**红色横幅**——因为从这一刻起页面上任何一个发送动作都会真的打到总线上。
这不是提示音式的装饰，是安全闸门：看到红色横幅就先确认手边这条线不是在役总线，或者已接好双通道自环。

**2. 刷新页面会自动接上已存在的会话。** 后端会话活在服务进程里，前端只是视图；
把标签页关掉再打开，会话和录制任务都还在。只有在本地从未选过会话时才会自动挂第一个（避免你刚切走又被拽回去）。

**3. 事务超时不是故障。** 面板里 `transact` 报「超时未收到期望帧」，
多半是对端没应答或期望 ID 写错了，等价于命令行看到 `408`。把期望 ID 留空可以收任意帧。

**4. 500 fps 下帧表不炸。** 前端固定每 100 ms 批量渲染一次、表格最多保留 600 行，
所以总线满载时统计数字在涨、表格只在滚，浏览器不会卡死。觉得丢了帧就看统计——它才是权威计数。

**5. 过滤器只对**新**帧生效。** 设完过滤条件，缓冲里已有的旧帧不会消失（这是后端语义，不是前端 bug）；
想从干净状态开始看，点一下 `flush` 清掉历史缓冲。

**6. 「按位筛选」填三个数即可。** 在「过滤」标签下半部分是**按位**筛选：选字段（数据域 / 仲裁 ID）、
起始位、终止位、筛选内容。起始位可以与终止位**相等**（只看一个位）；筛选内容是**十六进制，不用写 `0x`**
（写了也认）。位段取值按「bit 0 = 最低位」：

- 数据域：bit `i` 就是第 `i/8` 个字节的第 `i%8` 位 → `0~7` 是第一字节原值，`0~3` 是它的低 4 位
- 仲裁 ID：bit 0 就是 ID 的最低位

它是**显示层**的裁剪（实时流、轮询到的帧），不动会话的硬件过滤器；要服务端筛历史，用
`GET /frames?bit_start=&bit_end=&bit_value=&bit_target=`。位段宽度上限：前端 53 位（JS 双精度），
接口 64 位（数据域）/ 32 位（ID）。

**筛掉 ≠ 丢掉。** 前端另外保留一个**原始帧窗口**（最近 2400 条，不受筛选影响）：改条件时
按它整表重建，所以「应用」对窗口里已有帧**立即生效**，「清除」也**立刻恢复**——
第一版把筛掉的帧直接丢在渲染环节，清除后只有新到达的帧回来，看着就是「帧没了」。

**7. 回放在独立窗口里跑。** 点「在新窗口回放」会打开 `/ui/replay?path=<文件>&bus=<会话>`：
那个窗口直接把这个录制文件的帧列出来（可再按位筛选、可「加载更多」翻页），
回放的速率 / 固定间隔 / 次数 / 循环也在那里改，进度按「已发 / 文件总帧数」显示。
主界面不再重复发起回放，否则同一份文件会被发两遍。

前端就是两个页面（`cantest/ui/index.html` 与 `cantest/ui/replay.html`），随包分发、`FileResponse` 直出，
没有构建步骤也没有 CDN 依赖。想改样式直接编辑它们，刷新浏览器即可。

## 接口一览

所有业务接口挂在 `/api/v1` 下，响应统一包装：

```json
{"ok": true,  "data": {...}}
{"ok": false, "error": {"code": "timeout", "message": "...", "detail": {...}}, "path": "..."}
```

| 分类 | 方法 | 路径 | 说明 |
| --- | --- | --- | --- |
| 系统 | GET | `/health` | 存活 + 版本 + WS 订阅数 |
| | GET | `/info` | 平台、python-can 版本、默认后端 |
| | GET | `/interfaces` | 各后端能力矩阵与可导入性 |
| | GET | `/channels?interface=pcan` | 枚举通道 |
| | GET | `/probe` | 硬件自检（等价 `cantest probe`） |
| | GET | `/stats` | 全局统计（会话数、总帧数） |
| | GET | `/recordings` | 列出录制目录里的文件（给「选一个文件回放」用，只读不递归） |
| | GET | `/recordings/frames` | 把录制文件解析成帧列表（回放窗口用，支持按位筛选与 offset/limit 分页） |
| 总线 | POST | `/buses` | 打开通道 |
| | GET | `/buses` / `/buses/{id}` | 列表 / 详情 |
| | DELETE | `/buses/{id}` | 关闭 |
| | GET | `/buses/{id}/stats` | 帧数、字节数、错误、帧率、总线负载（`0~1` 比例） |
| | GET | `/buses/{id}/capabilities` | 该会话后端支持哪些能力 |
| | POST | `/buses/{id}/reset` | Bus-Off / Error-Passive 复位 |
| | POST | `/buses/{id}/flush` | 清本地历史缓冲 |
| 过滤 | GET/PUT/DELETE | `/buses/{id}/filters` | 硬件 + 软件双重过滤（ID + 掩码） |
| | GET/PUT/DELETE | `/buses/{id}/frame-filter` | 分类过滤：滤掉扩展帧 / 标准帧 / 错误帧 |
| | GET | `/buses/{id}/buffer` | 帧缓冲状态（内存热区 / 落盘段 / 折叠 / 折叠丢了多少） |
| 收发 | POST | `/buses/{id}/send` | 发单帧 |
| | POST | `/buses/{id}/send/batch` | 批量发，可带帧间隔 |
| | POST | `/buses/{id}/receive` | **消费式**读帧 |
| | POST | `/buses/{id}/expect` | 等帧断言，**不消费**游标 |
| | POST | `/buses/{id}/transact` | 发送 + 等响应 + 往返时延 |
| | GET | `/buses/{id}/frames` | 历史帧（RX+TX 合并，可按 ID / 时间 / 位段 / `only_extended` / `only_valid` 过滤；用 `before` 游标向前分页翻全部历史） |
| 周期 | POST | `/buses/{id}/cyclic` | 起周期发送（多帧序列、有限次数） |
| | GET | `/buses/{id}/cyclic` | 列表（含实测周期与抖动） |
| | DELETE | `/buses/{id}/cyclic[/{task_id}]` | 停止，响应里带回最终统计 |
| 录制 | POST | `/buses/{id}/record/start` `/stop` | 录制到 jsonl / csv / asc / blf |
| | GET | `/buses/{id}/record` | 录制状态 |
| 回放 | POST | `/buses/{id}/replay` | 按原始时间戳或固定间隔回放 |
| | GET | `/buses/{id}/replay` | 任务列表 |
| | DELETE | `/buses/{id}/replay[/{job_id}]` | 停止 |
| 实时 | WS | `/ws/buses/{id}` | 帧流推送，可在 URL 上带过滤条件（含 `only_extended=1` / `only_valid=1`） |

## 「无穷大」帧缓冲与分类过滤

### 缓冲：会话开着就一直存（不丢帧、不爆内存、可换出）

会话一旦打开，RX 与 TX 的每一帧都进 `FrameBuffer`，**不再有「缓冲满了就挤掉最老的」**。
它解决的是三条约束：

| 约束 | 做法 |
| --- | --- |
| 内存不能溢出 | 内存只留最近 `spill_window_s`（默认 10 s）的帧；其余按段落盘并关掉映射。落盘预算 = 物理内存 × `spill_pressure`（默认 0.5，夹在 0.25~0.75）。预算超了就从**最老的一格**逐级折叠，不丢时间范围 |
| 存储格式优化 | 一帧压成 16 字节定长头 + ≤8 字节载荷（`cantest/store.py`）：整数皮秒时间戳（相对段基准）、29 位 ID、1 字节 flags、通道下标。8 字节扩展帧 JSON 一行 311 字节，紧凑编码 24 字节（约 13 倍）；`id_hex`/`data`/`dlc` 都在解码时现算 |
| 换入换出 | 一段攒满（30 s / 20 万帧 / 8 MiB，先到为准）就封口写成一个 `*.ctch` 文件，之后用 `mmap` 只读映射回来：查历史按文件偏移直接解码、由操作系统按页换入，进程里只留几 KB 的对象。这就是「超过某个时间的帧先存硬盘」 |

**逐级折叠**（`buffer._LADDER`）：硬盘预算用完时，窗口外最老的格按
逐帧 → 1 ms → 100 ms → 1 s → 1 min → 只留时间范围（`span`） 的顺序降级。
`span` 格保留 `start_ts`/`end_ts` 与通道名，所以**最老的历史仍然能看出「这段时间有帧」**，
而不是被整段抹掉。极端配置（最近窗口本身就比预算大）下才会走 `shed`（连时间范围一起删），
它计数在 `/buffer` 的 `shed_frames` 里，不会悄悄变少。

**配置**（`POST /buses` 可带，都有默认值）：

```json
{
  "interface": "pcan", "channel": "PCAN_USBBUS1", "buffer_size": 50000,
  "history": true,
  "spill_dir": null,
  "spill_pressure": 0.5,
  "spill_window_s": 10.0
}
```

- `buffer_size` 语义变了：它不再是缓冲上限，只决定 `history()` 默认返回最近多少条、
  以及 `receive`/`expect` 热窗口的长度（不进硬盘，保证断言速度）。
- `history=false` 时不落盘、只留热窗口（旧行为）。
- 段目录默认在 `<系统临时目录>/cantest-spool/<会话>`，会话关闭即删。
- 实测（本机，3 分钟 1 Mbps 满速 ≈ 126 万帧）：Python 侧内存约 0.3 MiB、峰值 0.66 MiB，
  落盘 28.7 MiB，历史可查；20 MiB 预算下 300 s / 210 万帧的折叠压力测试
  `shed_frames=0`。

**清屏**（`POST /buses/{id}/flush`）是唯一会丢弃历史的操作：缓冲重来、时间轴进新纪元、
段文件一并删除。同一秒内的多次清屏会合并成一个纪元（不会把时间轴切碎）。

### 换入换出对用户透明吗？——停止后滚动能翻到全部帧

**透明**：内存热区 / 落盘段 / mmap 换入 / 逐级折叠都发生在 `FrameBuffer` 内部，
`history()`、`GET /frames`、Web 界面拿到的都是同一份数据，不需要调用方知道帧在内存还是硬盘上。
唯一例外是硬盘预算真的耗尽时的「折叠」——那时最老的帧会从逐帧退化成代表帧，
`/buffer` 的 `folded` 会如实计数（1000 秒 / 10 万帧这种量级远没到预算，不会触发）。

Web 界面要看到全部历史，点工具栏的**「停止」**（原来是「暂停」）：
停止实时刷新 → 进入历史浏览 → 从最新一页（2000 帧）开始，**向上滚动**自动按
`before=<上一页最老帧的 timestamp>` 加载更早的一页，直到 `has_more=false`。
表格是虚拟滚动（DOM 里只有视口附近几十行），所以 10 万、100 万帧都不会卡；
页脚显示「历史浏览 已加载 X 帧 / 共 Y 帧（向上滚动加载更早）」。点「继续」回到实时流。

对应的 HTTP 分页接口（`GET /frames`）：

1. `GET /buses/{id}/frames?limit=2000` → 最新一页（升序），记下 `oldest_ts`；
2. `GET /buses/{id}/frames?limit=2000&before=<oldest_ts>` → 再早一页；
3. 重复到 `has_more=false`。

- `has_more` 是精确值（内部多取一条判断），不是「这次没满就到底了」的猜测；
- 筛选条件（ID / 掩码 / 扩展 / 错误 / 位段）与分页取「与」，且**先筛后分页**，不会出现空页；
- 分页从最新往老扫，段自带时间边界，整段落在 `before` 之后直接跳过、不解码；
- `before` 是排他上界（`timestamp < before`），会话内时间戳严格递增，用 `oldest_ts` 当游标不漏不重；
- 实测（无头 Chrome）：虚拟总线 10 万帧，点停止后循环滚到顶，页面加载完 100000 帧、
  DOM 行数稳定在 48 行，最顶行是最早那帧 `0x00000100 / 00`。

### 分类过滤：仅扩展帧、仅正确帧

两个独立开关，作用在**收帧入口**（被挡掉的帧不进缓冲、不进统计、所有客户端都看不到），
只在软件层做——硬件拿不到「错误帧开关」，扩展/标准又会让硬件过滤退化成通配：

```json
PUT /buses/{id}/frame-filter  {"frame_filter": {"is_extended_id": false}}          // 仅扩展帧（滤掉标准帧）
PUT /buses/{id}/frame-filter  {"frame_filter": {"is_error_frame": true}}           // 仅正确帧（滤掉错误帧）
PUT /buses/{id}/frame-filter  {"frame_filter": {"is_extended_id": false, "is_error_frame": true}}  // 两者都要
DELETE /buses/{id}/frame-filter                                                      // 清除
```

注意 `is_extended_id` 的方向：字段语义是「**滤掉**这一类」，`is_extended_id=true`
表示滤掉扩展帧（只看标准帧），`is_extended_id=false` 才是「只看扩展帧」。

**显示层过滤**（不动会话）：WS 订阅参数 `?only_extended=1&only_valid=1` 在推流时裁掉，
`GET /frames?only_extended=true&only_valid=true` 在查询时裁掉；两者都只影响这一次订阅/查询，
清除后历史仍在缓冲里。Web 界面「过滤」标签里两类开关各有一组按钮：
「作用到会话（收帧入口）」和「只过滤显示」。

## 必须知道的几个语义

这几条是踩过坑之后定下来的，用错会得到「看起来对、其实错」的测试结论。

**1. `receive` 消费游标，`expect` 不消费。**
`receive` 每读一次就前进，同一帧不会被读第二次；`expect` 只是旁路观察，不影响后续 `receive`。
断言场景用 `expect`，取数据场景用 `receive`，两者可以混用。

**2. 「先发后等」优先用 `transact`。**
分成 `/send` + `/expect` 两次 HTTP 调用，中间有时间窗口，响应帧可能在 `expect` 注册等待器之前就落地了。
`transact` 在同一个调用里先记水位再发帧，没有这个窗口。

跨调用确实要拆开时，用 `seq` 兜底：`/send` 的响应信封顶层带 `seq`（发送前的 RX 水位），
把它原样传给 `/expect` 的 `since_seq`，就只认这个水位之后到达的帧。

```json
// POST /send 的响应
{"ok": true, "data": {"id": 387, ...}, "seq": 1024}

// POST /expect 的请求
{"can_id": 387, "timeout_ms": 500, "since_seq": 1024}
```

**2.1 `expect` 默认只认「调用之后到达」的帧，这是故意的。**

`include_buffer` 默认 `false`。所以下面这种写法**一定超时**——不是接口坏了：

```bash
# 先发（帧立刻落到 B 的缓冲）
curl -s -X POST .../buses/A/send -d '{"id":"0x18FF50E5","data":"0102"}'
# 再等（等待器注册时，帧早就到了，默认语义认为「这是过去的事」）
curl -s -X POST .../buses/B/expect -d '{"can_id":"0x18FF50E5","timeout_ms":1000}'
# → 408 timeout，received 0/1
```

默认值**不能**改成「顺手查历史」：那样上一轮用例的残留帧会让这一轮断言假通过，而
「假通过」比「假失败」危险得多——测试平台的结论会直接错。要一次性验证，显式加一个：

| 写法 | 语义 | 该用在哪 |
| --- | --- | --- |
| 默认 | 只认调用之后到达的帧 | 自动化用例（防假通过） |
| `"include_buffer": true` | 在已有历史帧里找 | 手工验证、手工排查 |
| `"since_seq": <send 返回的 seq>` | 只认该水位之后 | 拆成两次调用的自动化用例 |
| 用 `transact` | 同一次调用内先记水位再发 | **首选** |

**3. 单位统一。** 接口里的 `timeout_ms`、`period_ms`、`gap_ms` 都是**毫秒**；
库内部的 `BusSession.expect(timeout_s=...)` 是**秒**。HTTP 层不做隐式换算猜测。

**4. 数据写法宽松。** `"0102"`、`"01 02"`、`"0x01,0x02"`、`[1,2]`、`b"\x01\x02"` 都等价；
返回体里同时给 `data`（连续 hex）和 `data_bytes`（整数数组），hex 便于人看，数组便于程序比对。

**5. 停止即摘除。** `DELETE /cyclic/{id}`、`DELETE /replay/{id}` 会把任务从表里移除，
最终统计在**停止接口的响应体**里返回（`finished` 字段）。`GET` 只列还活着的，不会挂着一条
「已停止」的任务误导你。

**6. 时间戳统一是墙钟（epoch 秒），且严格递增。** 这条踩得很疼：PCAN 驱动给的接收
时间戳是**开机相对时间**（实测 `7667.5`，不是 epoch），而发送侧是 `time.time()`（`1.79e9`）。
两个时钟域混在一起，症状全是「看起来对、其实错」——`history()` 合并收发后
「先发后收」被读成「先收后发」、`/frames?since=<epoch>` 把接收帧全过滤掉、
录制回放的帧间隔失真。所以：

- 接收帧按**首帧标定恒定偏移**归一到墙钟，保留驱动侧亚毫秒的相对精度；
  偏移失配超过 5 秒（驱动重启、系统改时间）自动重新标定。
- 发送帧（含周期发送、**回放**）的时间戳一律是**实际发出时刻**。
  回放要还原的是帧间隔（来自文件里的原始时间戳），不是绝对时刻——
  沿用旧时间戳会让刚回放的帧在 `?since=` 里查不到。
- **收发两侧的时间戳都过一遍严格递增钳位**（同刻则顺延 1 µs）。1 µs 远小于
  CAN 最小帧间隔（1 Mbps 下约 47 µs），不影响任何真实间隔，但能保证
  `history()` 的排序是全序——否则同一时刻的多帧在稳定排序下 RX 会压住 TX，
  「先发后收」又被读成「先收后发」。驱动给重复时间戳、时钟回拨时同理兜住。
- `bus_load` 是 `0~1` 的**比例**（`0.076` = 7.6%），不是百分数。

**7. 过滤不追溯历史。** `PUT /filters` 和 `PUT /frame-filter` 都只影响**之后到达**的帧，
缓冲区里已有的帧照旧在，`receive` 会先把它们吐出来。想验证「过滤真的生效」，设完过滤先
`POST /flush` 再收，否则会把设过滤之前的帧当成漏网的帧。硬件过滤与软件过滤是两层，
硬件不支持时软件兜底；分类过滤一律在软件层做（错误帧在 PCAN 上关不掉硬件上报）。

**8. ID 写 `0x` 字符串最省事。** `"0x18FF50E5"`、`"18FF50E5"`、`419385573` 三种写法等价，
`id` / `can_id` / `id_mask` 都吃。规则按 Python 字面量习惯，避免「181 是几进制」的猜测：

| 写法 | 解释成 | 结果 |
| --- | --- | --- |
| `"0x181"` | 带前缀 → 十六进制 | 385 |
| `"181"` | 纯数字串 → 十进制 | 181 |
| `"18FF50E5"` | 含字母，只能是十六进制 | 0x18FF50E5 |
| `419385573` | 整数，原样用 | 0x18FF50E5 |

要写十六进制就带 `0x`——这条规则是为了让 `"181"` 不被误读成 385。

**9. 按位筛选的位序：bit 0 是最低位，起止位可以相等。**
`BitFilterSpec` / `BitField` 里的 `start` / `end` / `value` 都不需要 `0x`：

| 目标 | 位序 | 例 |
| --- | --- | --- |
| `target="data"` | bit `i` = 第 `i/8` 字节的第 `i%8` 位 | `0~7` → 第一字节原值；`0~3` → 低 4 位 |
| `target="id"` | bit 0 = 仲裁 ID 的最低位 | `0~10` → 标准帧 ID 全宽 |

取值是把这段位**按位号升序**拼成整数（起始位是最低位）。两个边界条件要留意：

- 帧比要读的位段**短**（如经典帧 2 字节却要读 bit 16~23）：判为**不匹配**，不是「等于 0」
- `value` 超出位段宽度（3 位却写 `0x1FF`）：直接 400，避免「筛了个寂寞还以为筛到了」

## 怎么测：三条递进路径

按风险从低到高，每步都能独立验证。**不要一上手就往在役总线上发帧。**

### 路径 A：不接硬件，先确认装对了（零风险，2 分钟）

`virtual` 后端在进程内模拟总线，两个会话挂同一个 `channel` 就能互通。

```bash
python -m pytest tests -q          # 期望 244 passed, 14 skipped
python -m cantest serve --port 8700
```

```bash
# 开两个会话，挂同一个虚拟通道
curl -s -X POST http://127.0.0.1:8700/api/v1/buses \
  -H "Content-Type: application/json" -d '{"interface":"virtual","channel":"demo"}'
# → data.id = "virtual-demo-1"
curl -s -X POST http://127.0.0.1:8700/api/v1/buses \
  -H "Content-Type: application/json" -d '{"interface":"virtual","channel":"demo"}'
# → data.id = "virtual-demo-2"

# 一号发，二号断言收到
curl -s -X POST http://127.0.0.1:8700/api/v1/buses/virtual-demo-1/send \
  -H "Content-Type: application/json" \
  -d '{"id":"0x18FF50E5","data":"0102030405060708","is_extended_id":true}'

# include_buffer 必须带上：帧在等待器注册前就到了（详见语义 2.1）
curl -s -X POST http://127.0.0.1:8700/api/v1/buses/virtual-demo-2/expect \
  -H "Content-Type: application/json" \
  -d '{"can_id":"0x18FF50E5","timeout_ms":1000,"include_buffer":true}'
# → {"ok":true,"data":{"matched":true,"count":1,...}}
```

实测输出：

```
[1] A 发一帧（ID 用 0x 字符串）
    200 {"ok":true,"data":{"id":419385573,"id_hex":"0x18FF50E5","data":"0102030405060708",
         "is_extended_id":true,"is_rx":false,"timestamp":1794539158.909701},"seq":0}

[2] B 断言收到（include_buffer=true）
    200 {"ok":true,"data":{"matched":true,"count":1,
         "frames":[{"id_hex":"0x18FF50E5","is_rx":true,"channel":"demo",...}]}}

[2'] 同一个请求去掉 include_buffer
    408 {"ok":false,"error":{"code":"timeout",
         "message":"期望帧未在 1000 ms 内到齐（0/1）"}}      ← 预期行为，不是 bug
```

**注意**：`virtual` 后端会把帧**广播回发送者自己**，所以你会看到 `tx_frames` 和
`rx_frames` 一起涨（实测发 8 帧后两边都是 8）。真实硬件不会这样，除非显式开
`receive_own_messages=true`。

### 路径 B：接真机，只监听（不产生 ACK，不干扰总线）

```bash
python -m cantest probe                        # 先自检：DLL / 通道 / 驱动
```

确认能看到 `PCAN_USBBUS1` / `PCAN_USBBUS2` 后再开通道：

```bash
curl -s -X POST http://127.0.0.1:8700/api/v1/buses \
  -H "Content-Type: application/json" \
  -d '{"interface":"pcan","channel":"PCAN_USBBUS1","bitrate":1000000,
       "f_clock_mhz":80,"sample_point":0.8,"listen_only":true}'
```

`listen_only=true` 意味着**不发 ACK、不发错误帧**，对在役总线是只读的。然后：

```bash
# 帧率 / 总线负载 / 错误计数
curl -s http://127.0.0.1:8700/api/v1/buses/pcan-usbbus1-1/stats

# 读 10 帧
curl -s -X POST http://127.0.0.1:8700/api/v1/buses/pcan-usbbus1-1/receive \
  -H "Content-Type: application/json" -d '{"count":10,"timeout_ms":1000}'
```

**这一档能验证的**：位定时算得对不对（`timing` 字段）、能不能收到帧、帧率是否合理、
有没有错误帧、过滤器是否生效。
**验证不了的**：发送路径。只监听模式下发帧是空操作。

### 路径 C：双通道自环，验证发送（唯一安全的发帧方式）

用一根双绞线把 `PCAN_USBBUS1` 和 `PCAN_USBBUS2` 直连（`CAN_H`↔`CAN_H`、
`CAN_L`↔`CAN_L`，两端 120 Ω 终端），一个口发、另一个口收——**完全绕开在役总线**。

```bash
# 发送口
curl -s -X POST http://127.0.0.1:8700/api/v1/buses \
  -H "Content-Type: application/json" \
  -d '{"interface":"pcan","channel":"PCAN_USBBUS1","bitrate":1000000,"f_clock_mhz":80}'
# → pcan-usbbus1-1

# 接收口
curl -s -X POST http://127.0.0.1:8700/api/v1/buses \
  -H "Content-Type: application/json" \
  -d '{"interface":"pcan","channel":"PCAN_USBBUS2","bitrate":1000000,"f_clock_mhz":80}'
# → pcan-usbbus2-1

# 1 号口发
curl -s -X POST http://127.0.0.1:8700/api/v1/buses/pcan-usbbus1-1/send \
  -H "Content-Type: application/json" -d '{"id":"0x181","data":"0102"}'

# 2 号口收——收到就说明位定时、发送、接收整条链路都对
curl -s -X POST http://127.0.0.1:8700/api/v1/buses/pcan-usbbus2-1/expect \
  -H "Content-Type: application/json" -d '{"can_id":"0x181","timeout_ms":1000}'
```

如果 2 号口收不到，按这个顺序查：终端电阻（两端各 120 Ω，不是一端）→ 两个口的
`bitrate` 是否一致 → `timing` 里的 `brp/tseg1/tseg2` 是否相同 → 线序是否反了。

跑通之后再开自动化测试（发送口必须指到自环的另一端）：

```bash
# cmd.exe
set CANTEST_HW=1 && set CANTEST_HW_TX=1 && set CANTEST_HW_TX_CHANNEL=PCAN_USBBUS2 && .venv\Scripts\python -m pytest tests/test_hw_pcan.py -v

# PowerShell
$env:CANTEST_HW=1; $env:CANTEST_HW_TX=1; $env:CANTEST_HW_TX_CHANNEL="PCAN_USBBUS2"; .venv\Scripts\python -m pytest tests/test_hw_pcan.py -v

# bash
CANTEST_HW=1 CANTEST_HW_TX=1 CANTEST_HW_TX_CHANNEL=PCAN_USBBUS2 .venv/Scripts/python -m pytest tests/test_hw_pcan.py -v
```

### 平台接入

测试平台把 CANtest 当外挂设备挂进来只需要两件事：

```python
from cantest.api.app import create_app
app = create_app()          # 或 app.mount("/cantest", create_app())
```

- 基址 `/api/v1`，健康检查 `GET /api/v1/health`（返回 `{"ok":true,"data":{"status":"ok"}}`）
- 所有响应统一 `{"ok":true,"data":...}` / `{"ok":false,"error":{"code":...}}`，
  平台侧按 `ok` 判成败、按 `error.code` 分类，不用去猜 HTTP 状态码

## WebSocket 帧流

```
ws://127.0.0.1:8700/api/v1/ws/buses/{bus_id}?can_id=0x181&id_mask=0x7FF&data=1122
```

连接建立先收到 `hello`，之后每帧一条消息。三种 `type`：

```jsonc
// 1) 帧（字段收在 frame 里，和信封字段分开，靠 type 一个字段就能分发）
{"ok":true,"data":{"type":"frame","bus_id":"pcan-usbbus1-1",
  "frame":{"id":387,"id_hex":"0x181","data":"0102","data_bytes":[1,2],
           "dlc":2,"length":2,"is_extended_id":false,"is_fd":false,
           "is_rx":true,"timestamp":1763000000.123,"channel":"PCAN_USBBUS1"}}}

// 2) 保活：客户端发 "ping" → 回 pong
{"ok":true,"data":{"type":"pong","ts":1763000000.5}}

// 3) 会话被关闭
{"ok":true,"data":{"type":"bus_closed"}}
```

URL 上的过滤条件在**服务端**生效，无关帧根本不进网络，适合高频总线上只看关心的几个 ID。
会话不存在时先回一条 `{"ok":false,...}` 再以 `4404` 关闭。

## 位定时

CAN 控制器的位时间由时间份额组成：

```
一个位 = SYNC_SEG(1 TQ) + TSEG1 + TSEG2
TQ      = BRP / f_clock
bitrate = f_clock / (BRP × (1 + TSEG1 + TSEG2))
采样点  = (1 + TSEG1) / (1 + TSEG1 + TSEG2)
```

`f_clock=80 MHz` 下解出的常用组合（`cantest.timing.PRESETS_80MHZ`，开箱即用）：

| 仲裁段 | BRP | TSEG1 | TSEG2 | TQ 总数 | 采样点 |
| --- | --- | --- | --- | --- | --- |
| 1000 kbit/s | 1 | 63 | 16 | 80 | 80.0% |
| 800 kbit/s | 1 | 79 | 20 | 100 | 80.0% |
| 500 kbit/s | 1 | 127 | 32 | 160 | 80.0% |
| 250 kbit/s | 2 | 139 | 20 | 160 | 87.5% |
| 125 kbit/s | 4 | 139 | 20 | 160 | 87.5% |
| 100 kbit/s | 5 | 139 | 20 | 160 | 87.5% |
| 50 kbit/s | 10 | 139 | 20 | 160 | 87.5% |

| FD 数据段 | BRP | TSEG1 | TSEG2 | TQ 总数 | 采样点 |
| --- | --- | --- | --- | --- | --- |
| 5000 kbit/s | 1 | 11 | 4 | 16 | 75.0% |
| 4000 kbit/s | 1 | 14 | 5 | 20 | 75.0% |
| 2000 kbit/s | 1 | 31 | 8 | 40 | 80.0% |
| 1000 kbit/s | 2 | 31 | 8 | 40 | 80.0% |

`1 Mbps` 这组正好是 80 TQ、采样点 80%，符合 CiA 推荐值。求解器并非只查表：
任意波特率都会反解，且**要求整除**（不能整除就报错，而不是悄悄给一个偏了 2% 的波特率）。

**关于经典帧的实话**：PEAK 的经典 CAN 走驱动内置 BTR 表，由 `bitrate` 一步初始化，
我们算出的 `TSEG1=63` 只是**校验用**的参考值（响应里 `timing.source = "driver_table"` 标明了这点）；
只有 FD 模式才把我们算出的 `nom_* / data_*` 参数真正下发给驱动。不写清楚这点，
后面看到「配置说 80 TQ、驱动实际不是」会很难查。

## 后端能力矩阵

| 后端 | FD | 硬件过滤 | 只监听 | 错误帧 | 位定时 | 平台 |
| --- | --- | --- | --- | --- | --- | --- |
| `pcan` | ✓ | ✓ | ✓ | ✓ | ✓ | Windows / Linux |
| `socketcan` | ✓ | ✓ | 需 `ip link` 预设 | ✓ | ✓ | Linux |
| `kvaser` | ✓ | ✓ | ✓ | ✓ | ✗ | Windows / Linux |
| `vector` | ✓ | ✓ | ✓ | ✓ | ✗ | Windows |
| `virtual` | ✓ | ✗ | ✗ | ✗ | ✗ | 全平台（无硬件） |

`interface: "auto"` 时按平台和已装 DLL 推断：Windows 优先 PCAN → Kvaser → Vector → 虚拟；
Linux 走 socketCAN。平台侧可以先查 `/buses/{id}/capabilities` 再决定用例能不能跑。

## 错误码

| HTTP | code | 触发场景 |
| --- | --- | --- |
| 400 | `bad_request` | 参数本身不合法（如 `data_mask` 不配 `data`、停止不存在的任务） |
| 404 | `bus_not_found` | 会话不存在或已关闭 |
| 408 | `timeout` | `expect` / `transact` 等不到帧（`detail` 里带已收到的帧） |
| 409 | `channel_in_use` | 同一物理通道被两个会话占用 |
| 422 | `validation_failed` | 结构校验失败（如 9 字节经典帧、`data_bitrate` 没开 FD） |
| 501 | `unsupported_feature` | 当前后端没这个能力（如虚拟总线不支持 `reset`） |
| 502 | `send_failed` | 驱动拒绝发送 |
| 503 | `bus_off` / `hardware_unavailable` | 总线 Bus-Off 且自动复位失败 / 打不开硬件 |

## 测试

```bash
# 无硬件，208 例通过（真实硬件用例 14 例 skip），约 26 秒
.venv\Scripts\python -m pytest tests -q
```

真机测试**必须**先设环境变量，否则 14 例全部 skip。三种 shell 写法不同，写错了不会报错，
只会静默全跳过（`14 skipped`，exit code 仍是 0）——这是最容易踩的一个坑：

```bash
# cmd.exe
set CANTEST_HW=1 && .venv\Scripts\python -m pytest tests/test_hw_pcan.py -v

# PowerShell（5.1 不支持 &&，必须用分号）
$env:CANTEST_HW=1; .venv\Scripts\python -m pytest tests/test_hw_pcan.py -v

# bash / git bash
CANTEST_HW=1 .venv/Scripts/python -m pytest tests/test_hw_pcan.py -v
```

上面是**只监听**档（12 passed, 2 skipped）——不发 ACK、不注入帧，对在役总线是只读的。

要额外验发送路径，需要三道开关，且 `CANTEST_HW_TX_CHANNEL` **必须显式指定**接在自环
另一端的那个口（它故意没有默认值，防止"以为在测自环、实际打到了在役总线"）：

```bash
# bash 示例；cmd / PowerShell 见上面三种写法
CANTEST_HW=1 CANTEST_HW_TX=1 CANTEST_HW_TX_CHANNEL=PCAN_USBBUS2 \
  .venv/Scripts/python -m pytest tests/test_hw_pcan.py -v
```

Linux 把 `.venv\Scripts\python` 换成 `.venv/bin/python` 即可。

- `tests/test_timing.py`：位定时求解的不变式（`brp × tq_total` 必须等于一个位的时钟数）
- `tests/test_frame.py` / `test_models.py`：数据编解码、帧匹配、请求模型边界
- `tests/test_bus_virtual.py`：virtual 后端端到端（收发、expect、transact、周期、录制回放）
- `tests/test_clock.py`：高精度墙钟的精度/单调性/重校准（含「拿 `time.time()` 顶替会变红」的反证）
- `tests/test_api.py`：走真实 ASGI，把依赖注入、422 校验、异常→状态码映射一起验掉
- `tests/test_hw_pcan.py`：真实硬件，默认 skip

### 实测结果（PCAN-USB Pro FD / 1 Mbps / 80 MHz）

```
$ python -m pytest tests -q                          → 244 passed, 14 skipped in 25.53s
$ CANTEST_HW=1 python -m pytest tests/test_hw_pcan.py -v
                                                     → 12 passed, 2 skipped in 4.34s
```

### 帧时间戳精度（本机 Python 3.10.8 / Windows 实测）

Python ≤3.10 在 Windows 上 `time.time()` 走 `GetSystemTimeAsFileTime()`，粒度 **15.6 ms**；
3.11+ 才换成 `GetSystemTimePreciseAsFileTime()`（~100 ns）。但 `perf_counter` 在 3.10 上
就已经是 `QueryPerformanceCounter`（100 ns），所以精度**不必靠升级解释器**：

```
5000 次连续取值的不同值个数 / 最小步进
  time.time()      →    1 个 /  0 ns
  perf_counter()   → 3326 个 / 100 ns
```

`cantest.clock` 的做法是采样 `perf_counter`（精确、单调）、锚定到 `time.time()`（epoch 语义），
10 秒重锚定一次 → 既有 epoch 语义又有 100 ns 分辨率。**帧间隔测量直接受益**。
`/info` 的 `clock` 字段和 `python -m cantest probe` 都会如实报出这条：
`帧时间戳 : 100 ns (perf_counter)` / `系统墙钟 : 15 ms —— 偏粗`。

精度只是第一层。**排序正确性另有一道钳位**:收发两侧的时间戳都会在锁内被推进到
「严格大于上一帧」（同刻则顺延 1 µs），因此即使底层时钟真的粗到 15.6 ms、或驱动
给了重复/回退的时间戳，`history()` 的排序依然成立。这道钳位有专门的用例
（`test_coarse_clock_still_orders_frames`，把时钟 monkeypatch 成 15.625 ms 才真正触发），
并且做过反证——把钳位换成空实现后该用例立刻变红。前 3 个时间戳用例在本机**抓不到**
这个 bug（真实时钟已经足够细），这一点也是反证时发现的。

监听链路上的真实数据：3 秒收到 **1489 帧**（496 fps），11 个唯一 ID，全部扩展帧、DLC 8，
错误帧 0、bus-off 0、`last_error` 空，状态 `ACTIVE`。**位定时算错是不可能收到这些帧的**，
所以「80 MHz / 1 Mbps 配置有效」这条由实测流量背书，而不是由配置回显背书。

`TestFiltering::test_hardware_filter_selects_one_id` 曾经约 2/7 概率偶发失败：它拿
`history[0]`（窗口里最老的一帧）的 ID 当过滤目标，而这条线上报文集合会变——实测
`0x180d0a1a` 在一秒内就换成了 `0x180d0a1e`。撞上一个刚好已停发的 ID，过滤后一条都
收不到，报 `assert []`，看着像过滤器坏了。现已改为取窗口内**出现次数最多**的 ID，
连跑 5 次稳定；且做过反证（去掉 `set_filters` 调用后用例立刻变红），不是空断言。

## 安全提醒

现场那条总线上跑的是**活的 J1939 报文**（`0x18xx0Axx` 一族，源地址 0x19/0x1A/0x1E…）。
在役总线上随便发帧可能触发执行器动作或让 ECU 记故障码，因此：

- 首次接触一律 `listen_only: true`（不产生 ACK，纯旁听）；
- 发送类用例用 `CANTEST_HW_TX=1` 显式开启，默认跑不了；且必须再用
  `CANTEST_HW_TX_CHANNEL` 指明自环发送口——没有默认值，不指明就一直 skip；
- 需要真发帧做联调时，优先用独立的测试总线或双通道自环，不要在车上试。

## 代码结构

```
cantest/
├── timing.py      位定时求解（含 80 MHz 预置表）
├── frame.py       数据编解码、Message↔dict、帧匹配器（含按位 BitField）、位长估算
├── models.py      pydantic 请求/响应模型（帧、过滤、配置、统计）
├── errors.py      统一错误类型 → HTTP 状态码
├── backends.py    后端探测、通道枚举、参数装配、打开总线
├── clock.py       高精度墙钟（perf_counter 采样 + 墙钟锚定，100 ns）
├── bus.py         BusSession：RX 线程 + 帧缓冲 + 统计 + 断言等待
├── buffer.py      FrameBuffer：内存热区 + 落盘段 + 逐级折叠（「无穷大」缓冲）
├── store.py       紧凑帧编码、段文件、mmap 换入换出
├── cyclic.py      周期发送（粗睡 + 自旋，亚毫秒抖动）
├── recorder.py    录制 / 回放（jsonl、csv、asc、blf）
├── manager.py     多会话管理、通道占用检测
├── hub.py         WebSocket 帧广播（线程 → 事件循环）
├── api/           FastAPI 路由：system / bus / frame / async / ws
├── ui/
│   ├── index.html 单页控制台（原生 JS，零依赖，无构建步骤）
│   └── replay.html 回放窗口（独立页，展示文件内容 + 发起回放）
└── __main__.py    CLI：serve / probe

start-cantest.bat    Windows 一键启动（自建 .venv、装依赖、挑端口、开浏览器）
scripts/ui_smoke.py  前端的接口契约冒烟（8 步走完连接→收发→录波→回放→过滤）
```

关键设计只有两条：**RX 线程独占阻塞 `recv()`**（绝不进事件循环），
以及**断言用序号而不是时间戳**（序号是会话内绝对单调的整数，不受系统改时间影响；
时间戳虽然经 `clock.py` 提到 100 ns、且强制严格递增，但仍是浮点数，跨会话比对没有意义）。
