# Flowbot Paper Engine（美股异常期权流 × Dealer GEX 热力图 模拟盘决策与归因引擎）

按 [Rouen007/flowbot-paper-engine](https://github.com/Rouen007/flowbot-paper-engine) 的 5 层漏斗架构重新制作的一版，
**可以在没有任何外部服务的情况下离线端到端跑通**：告警、期权盘口、GEX 热力图、日线四个数据源全部做成可插拔，
默认使用本地 JSON 文件源，Futu OpenD / GEX API / discord-cli 作为可选后端。零第三方依赖，Python 3.10+ 标准库即可。

> ⚠️ **Paper Trading Only**：本仓库只做模拟盘撮合与事后归因，代码中不存在任何券商下单、改单、撤单接口。
> 行情适配器全部只读。

---

## 核心架构：5 层确定性漏斗

散户跟单异常期权流的痛点是「告警均价能赚钱，但看到告警去追 Ask 时 Edge 已经被滑点与宽价差吃光」。
引擎把每条告警拆成 5 层确定性闸门，所有通过 / 被拒决策完整落盘到 `decisions.jsonl`，附带 ANCHOR 归因列。

```mermaid
flowchart LR
    A["Unusual Flow Alert<br/>(Ticker / Strike / Expiry / Notional / AVG)"] --> B["1. Hard Filter<br/>(DTE / Notional / Price / Age / Blacklist)"]
    B --> C["2. Dealer GEX Heatmap<br/>(Springboard / Cliff / Wall / Path Density)"]
    C --> D["3. Execution Reality Gate<br/>(Live Bid-Ask Spread <= 10% & Chase <= 10%)"]
    D --> E["4. ANCHOR Tagging<br/>(Trend / Execution / Room to GEX Wall)"]
    E --> F["5. Paper Ledger & Exit Engine<br/>(-20% 2-Tick Hard Stop / +50%->20pp Trailing / EOD Flat)"]
```

### 1. 告警硬筛选（`flowbot/strategy.py::hard_filter`）
| 规则 | 默认 |
|---|---|
| 合约均价 | `>= $2.00` |
| 到期日窗口 | `2 <= DTE <= 120` |
| 单笔权利金 | `>= $200,000` |
| 时段 | `09:31 – 15:59 ET` |
| 时效守卫 | 告警超过 `300 秒` 直接放弃，绝不事后追单 |
| 黑名单 | `SPX SPXW NDX VIX XSP` |

### 2. Dealer GEX 热力图三维结构（`flowbot/heatmap.py` / `flowbot/hm_labels.py`）
对合约到期日及更近到期日的净 Dealer GEX 按行权价聚合，提取三个几何特征：
* **结构**：`跳板`（最强正 GEX 节点在现价下方 2.5% 内、上方为负节点）/ `悬崖`（镜像）/ `无序`。
* **主导墙**：现价 ±25% 窗口内 `|GEX|` 最大节点，标注 `+/-` 与 `上/下`。
* **路径厚薄**：现价到主导墙之间累计 `|GEX|` 占窗口总量比例，`>= 40%` 为 `路径厚`。

得分 `score ∈ [-1, 2]`：路径薄 +1、前方主导墙为负 +1、方向逆结构（Call 遇悬崖 / Put 遇跳板）-1。
`heatmap.gate = off` 只记录打分；`soft` 时 `score < min_score` 或快照延迟超过 `max_lag_min` 分钟拒绝开仓。

### 3. 执行现实性闸门（`flowbot/strategy.py::execution_gate`）
* **严格按实时 `ask` 模拟建仓**，禁止以告警 AVG 自欺。
* `(ask - bid) / mid > 10%` 拒绝（价差太宽）。
* 实时 `ask` 高于告警 `avg_price` 超过 `+10%` 拒绝（已追高）。

### 4. ANCHOR 正交归因 & F1 影子账本（`flowbot/anchor.py` / `flowbot/f1_shadow.py`）
每条决策记录三列正交状态：
`trend_state`（日线 SMA20 偏离 + 5 日动量，只用昨日及以前收盘价）、
`exec_state`（`CONFIRMED / WAIT / INVALIDATED`）、
`permission`（前方最近正 GEX 墙是否留有 `>= 1%` 空间：`可执行 / 等待回踩 / 剩余空间不足`）。

通过全部信号与执行闸门、**仅因容量限制**（持仓满 8 / 当日满 5 / 同标的同方向已有仓）被拒的告警，
自动进入 `f1_shadow/` 影子账本开 1 张模拟单，用同一套出场规则盯市，做样本外因子检验。
F1 标签 = 实时 ask 低于告警 AVG。

### 5. 出场与风控（`flowbot/strategy.py` / `flowbot/market_days.py`）
* 全部按实时 **bid** 判定出场。
* **-20% 防插针硬止损**：需连续 2 次独立报价破线才平仓。
* **+50% / 20pp 回吐追踪止盈**：浮盈达 +50% 激活，从峰值收益率回吐 20 个百分点平仓，至少锁定 +30%。
* **持有上限 14 天、`<= 1 DTE` 强制离场、`15:50 ET` 日内强平**，半天市（13:00 收盘）自动提前到 `12:50 ET`。
* 内置 2025–2027 NYSE 休市与提前收盘日历。

---

## 快速开始

```bash
# 1. 单元测试（53 个，纯标准库）
python3 -m unittest discover -s tests -v

# 2. 离线端到端演示：8 条告警 -> 5 层漏斗 -> 2 笔开仓 -> 硬止损 + 追踪止盈 -> 报表 / ANCHOR / F1
bash examples/demo.sh

# 3. 打开 Web 面板查看演示结果（http://127.0.0.1:8787）
FLOWBOT_STATE=$PWD/examples/state python3 -m flowbot web
```

演示输出节选：

```
2026-10-15T10:50:00-04:00  RTH=True  NewAlerts=8  Open=2  Cash=$22,500  Equity=$24,940
  OPEN  MU|C|935|2026-10-19 1x @ 12.6  (alert AVG 12.45, $1700K) | GEX 跳板结构 | 主导墙+下 | 路径薄 | Bearish/CONFIRMED/可执行
  OPEN  NVDA|C|180|2026-11-20 2x @ 6.2  (alert AVG 6.1, $650K)   | GEX 无序结构 | 主导墙+下 | 路径薄 | Bullish/CONFIRMED/可执行
  skip  TSLA|P|400|2026-10-31  [execution] 价差20%>10%
  skip  AMD|C|240|2026-11-20   [execution] 已追高+14%   | GEX 悬崖结构 | 主导墙+上 | 路径厚
  skip  MU|C|950|2026-10-19    [portfolio] 同标的同方向已有仓      -> F1 影子账本
  Filtered out: 单价<2.0×1, 黑名单×1, 权利金<200K×1
...
  CLOSE MU|C|935|2026-10-19 @ 9.4  -25.4%  $-320  hard_stop
  CLOSE NVDA|C|180|2026-11-20 @ 8.0  +29.0%  $+360  trailing_stop
```

### Web 面板（`flowbot/web.py` + `flowbot/static/index.html`）

```bash
python3 -m flowbot web --host 127.0.0.1 --port 8787
```

零依赖的本地单页面板，直接读取状态目录，每 30 秒自动刷新，支持深浅色：

* **账户概览**：净值、总收益、现金、已平仓数、胜率、盈亏比、F1 影子账本规模；
* **已实现净值曲线**（悬停查看每笔平仓）与 **5 层漏斗**（各闸门通过数、拒绝原因、GEX 结构分布）；
* **当前持仓**（成本 / 最新 bid / 峰值 / 浮动收益 / 止损确认计数）、**已平仓交易**；
* **决策记录**：每条告警在哪一层通过或被拒，附盘口、热力图标签、ANCHOR 三列与 F1 标签，可按阶段过滤、全文搜索；
* **ANCHOR 交叉表**、**F1 影子账本对照**、**当前生效参数**；
* 「运行一轮」按钮触发一次 `run-once`（非交易时段自动带 `--force`），并显示本轮输出。

JSON API：`GET /api/state`、`GET /api/decisions?stage=&q=&limit=`、`POST /api/run-once?force=1`、`GET /api/health`。
默认只监听本机回环地址；若要局域网访问请自行加反向代理与鉴权，面板本身没有登录。

### CLI

```bash
python3 -m flowbot run-once [--force] [--now 2026-10-15T10:50:00]   # 单轮：拉告警 -> 决策 -> 盯市出场
python3 -m flowbot loop --interval 90                                 # 日内循环
python3 -m flowbot report                                             # 净值 / 持仓 / 胜率 / 盈亏比 / 各闸门拒绝分布
python3 -m flowbot anchor --since 2026-10-01                          # ANCHOR 三列交叉表
python3 -m flowbot replay examples/state/inbox/2026-10-15.json        # 离线回放消息 JSON，看硬筛选漏斗通过率
python3 -m flowbot.f1_shadow --since 2026-10-01                       # F1 影子账本 vs 主账本
python3 -m flowbot quote MU C 650 2026-12-18                          # 用当前配置的数据源拉一张合约的实时盘口
python3 -m flowbot spot MU                                            # 标的现价
python3 -m flowbot web --port 8787                                    # 本地 Web 面板
python3 -m flowbot gex MU --expiry 2026-12-18                        # 构建 / 查看某标的的 Dealer GEX 热力图
```

`--now` 用于确定性回放（无时区偏移时按 ET 解释）；`--force` 允许在非交易时段评估。

---

## 数据源配置（环境变量）

| 变量 | 取值 | 默认 | 说明 |
|---|---|---|---|
| `FLOWBOT_STATE` | 路径 | `~/.local/state/flowbot` | 状态目录（账本、决策日志、缓存、`config.json`） |
| `FLOWBOT_FEED` | `file` / `discord-cli` | `file` | `file`：读 `STATE/inbox/*.json`（Discord 导出格式的消息或消息列表） |
| `FLOWBOT_QUOTES` | `file` / `ibkr` / `futu` | `file` | `file`：读 `STATE/quotes.json`；`ibkr`：IBKR Client Portal Gateway 实时盘口（见下节）；`futu`：本地 Futu OpenD（需 `FUTU_PY` 指向装了 futu-api 的解释器） |
| `FLOWBOT_HEATMAP` | `file` / `ibkr` / `yhs` | `file` | `file`：读 `STATE/heatmap/<TICKER>.json`；`ibkr`：用 IBKR 期权链自算 Dealer GEX（见下节）；`yhs`：`GEX_CLIENT_DIR` 中的 `yhs_client` |
| `FLOWBOT_SPOT` | `file` / `ibkr` / `futu` | 同 `FLOWBOT_QUOTES` | 标的现价：`file` 读 `STATE/spots.json`；`ibkr` 股票快照 `last`（缺失取 bid/ask 中值）。热力图快照里的 spot 只作回退 |
| `FLOWBOT_BARS` | `file` / `ibkr` / `yhs` | `file` | `file`：读 `STATE/daily_bars/<TICKER>.json`；`ibkr`：IBKR 日线历史（按天缓存） |
| `IBKR_BASE_URL` | URL | `https://localhost:5000/v1/api` | Client Portal Gateway 的 REST 根路径 |
| `IBKR_VERIFY_SSL` | `0` / `1` | `0` | 网关用自签名证书，默认不校验 |

文件格式见 `examples/`：

```jsonc
// spots.json —— 标的现价（file 模式）
{"MU": 931.0, "AMD": {"last": 236.0, "bid": 235.9, "ask": 236.1}}

// quotes.json —— 键可用 Futu 代码或 OCC 代码
{"US.MU261019C935000": {"bid": 12.4, "ask": 12.6}, "NVDA261120C00180000": {"bid": 6.0, "ask": 6.2}}

// heatmap/MU.json —— 内部格式；原始 API 格式（spot_usd / strike_usd / net_dealer_gex_usd）会自动归一化
{"ticker": "MU", "spot": 931.0, "generated_at": "2026-10-15T14:45:00Z",
 "cells": [{"strike": 920, "expiration": "2026-10-19", "gex": 5e7}, ...]}

// daily_bars/MU.json
[{"date": "2026-10-14", "c": 910.0}, ...]
```

### 接 IBKR 实时行情（`flowbot/ibkr.py`）

适配器走 Interactive Brokers 官方的 **Client Portal Gateway REST API**，纯标准库 `urllib`，只用到
`/iserver/secdef/*`（合约解析）、`/iserver/marketdata/snapshot`（bid / ask / last）、`/iserver/marketdata/history`（日线）
与 `/iserver/auth/status`，**没有任何下单端点**。

1. 下载并启动 Client Portal Gateway（[IBKR 文档](https://www.interactivebrokers.com/campus/ibkr-api-page/cpapi-v1/)）：

   ```bash
   cd clientportal.gw && bin/run.sh root/conf.yaml
   ```

2. 浏览器打开 `https://localhost:5000` 用 IBKR 账号登录（每日需重新登录一次；模拟盘账号也可以）。
3. 验证连通性，再切换数据源：

   ```bash
   export FLOWBOT_QUOTES=ibkr FLOWBOT_HEATMAP=ibkr FLOWBOT_BARS=ibkr   # FLOWBOT_SPOT 默认跟随 FLOWBOT_QUOTES
   python3 -m flowbot spot MU
   python3 -m flowbot quote MU C 650 2026-12-18
   python3 -m flowbot gex MU --expiry 2026-12-18
   python3 -m flowbot run-once
   ```

#### 用 IBKR 期权链自算 Dealer GEX 热力图（`FLOWBOT_HEATMAP=ibkr`）

原作者的 GEX API 未开源，这里改为直接从 IBKR 期权链计算：

1. 标的快照取现价 `spot`（`last`，缺失时取 bid/ask 中值）；
2. `/secdef/strikes` 列出每个到期月的行权价，保留 `spot ±25%` 内最近的 24 档；
3. `/secdef/info` 按「月 + 行权价」拿到该月所有到期日、两个方向的合约 conid（结果写入 `ibkr_conids.json`，第二次起不再请求）；
4. 批量快照取每张合约的 **gamma（7309）与持仓量（7638）**；
5. 每个格子 `GEX = gamma × OI × 100 × spot² × 1%`，Call 为正、Put 为负（做市商持有多头 Call / 空头 Put 的常规假设），按 `(strike, expiration)` 落成引擎原有的 `cells` 格式。

覆盖范围默认「今天起 45 天内最近 6 个到期日」，遇到到期更晚的告警会自动延伸到该到期日；参数在 `heatmap.ibkr` 下可调。
快照按 10 分钟帧缓存，与其它来源一致。

```bash
export FLOWBOT_HEATMAP=ibkr
python3 -m flowbot gex MU --expiry 2026-12-18 --strike 650      # 打印结构标签、得分与前 12 个 GEX 节点
```

输出示例（mock 网关）：

```
MU  spot 645.52  generated 2026-11-28T06:10:11+00:00  source=ibkr-chain  cells 16  expirations 2026-12-18, 2026-12-24
  C @ 650 (expiries <= 2026-12-18): GEX 无序结构 | 主导墙+上 | 路径厚  score 0  path_ratio 0.5
  strike        net dealer GEX ($/1%)   side
       620        +4,978,086  下  ████████████████████████
       640        +4,978,086  下  ████████████████████████
       ...
```

> 字段码：`7309` = Gamma，`7638` = Open Interest，`7089` = 期权成交量（Client Portal API 字段表，已核对）。
> 冷缓存首次构建一个标的约需 `到期月数 × 24` 次 `/secdef/info` 请求（通常 1–2 分钟），之后只打快照端点。

实现细节：
* 告警合约 `MU 650 C 2026-12-18` → `/secdef/search` 找到标的 conid → `/secdef/info?month=DEC26&strike=650&right=C` 按 `maturityDate` 精确匹配期权 conid；
  结果缓存在 `STATE/ibkr_conids.json`，循环运行时只打快照端点。
* IBKR 快照首次请求只建立订阅、可能没有价格，适配器会自动重试补齐；价格字符串前缀（`C` 收盘价、`H` 停牌）会被剥离。
* 解析不到的合约会被跳过并在 `decisions.jsonl` 中记为 `无报价`，不会拖垮整批。
* 返回的 `availability` 字段标注行情等级（`R` 实时 / `D` 延迟 / `Z` 冻结）；盘后与半天市收盘后 IBKR 返回 FROZEN 盘口，引擎本身只在交易时段评估。
* 实时期权行情需要账户有 OPRA 等相应的市场数据订阅，否则为延迟行情。

策略参数全部在 `flowbot/config.py::DEFAULTS`，可用 `STATE/config.json` 或 `--config` 按层级覆盖，例如：

```json
{"heatmap": {"gate": "soft", "min_score": 1}, "portfolio": {"entry_end": "12:00"}, "exit": {"flat_by": null}}
```

---

## 落盘文件

| 文件 | 内容 |
|---|---|
| `alerts.jsonl` | 解析后的每条告警 |
| `decisions.jsonl` | 每条告警在哪一层通过 / 被拒、报价、标的现价及来源、热力图特征、日线风格、ANCHOR 三列 |
| `ledger.json` / `events.jsonl` | 模拟账户快照（原子写入）与 OPEN / CLOSE 生命周期事件 |
| `f1_shadow/` | 容量被拒告警的影子账本（同上结构） |
| `feed_watermark.json` | 告警增量水位线与去重 ID |

## 目录结构

```text
flowbot/
├── __main__.py      # CLI (run-once / loop / report / anchor / replay / quote / web)
├── web.py           # 本地 Web 面板：状态聚合 + JSON API + 单页前端 (static/index.html)
├── config.py        # 5 层漏斗默认参数、数据源选择、环境变量
├── engine.py        # 单轮流水线 evaluate() 与盯市出场 mark()
├── strategy.py      # 纯函数：硬筛选、执行闸门、仓位、止盈止损、防插针确认
├── heatmap.py       # GEX 快照获取（file / ibkr 自算 / yhs）、帧对齐缓存、特征打分
├── hm_labels.py     # 跳板 / 悬崖 / 主导墙 / 路径厚薄 几何分类器
├── anchor.py        # ANCHOR 正交状态（趋势 / 执行 / GEX 空间许可）
├── f1_shadow.py     # 容量被拒样本外影子账本
├── ta.py            # 日线风格打分（严格只用昨日及以前收盘价）
├── paper.py         # 模拟账本（ledger.json & events.jsonl）
├── feed.py          # 告警解析、inbox / discord-cli 读取器、水位线去重
├── quotes.py        # 只读盘口与标的现价适配器（file / IBKR / Futu OpenD）、OCC 编码
├── ibkr.py          # IBKR Client Portal Gateway REST 适配器（合约解析缓存、快照、日线、期权链自算 GEX）
└── market_days.py   # NYSE 交易日历、半天市强平截断
examples/
├── demo.sh          # 离线端到端演示
├── quotes_t0/1/2.json
└── state/           # inbox / heatmap / daily_bars / config.json 示例
tests/
├── test_flowbot.py  # 策略 / 引擎 / 离线端到端
├── test_ibkr.py     # IBKR 适配器（本地 mock 网关）
└── test_web.py      # Web 面板状态聚合与 HTTP API
```

## License

MIT。架构与策略规则来源于 [Rouen007/flowbot-paper-engine](https://github.com/Rouen007/flowbot-paper-engine)（MIT）。
