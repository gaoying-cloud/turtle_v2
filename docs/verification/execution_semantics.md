# 执行口径规范（方案丙 · 双价字段拆分）

> 状态：**原型评审稿**（待 GLM5.3 交叉检查）
> 适用：`scripts/daily_signal.py` 与 `strategies/turtle_trading.py` 的一致性验证（Phase 0/1）

## 1. 问题与目标

回测 `coc=False`（`run_backtest.py` 中 ETF 不启用 `cheat_on_close`）意味着：
订单在 bar T 生成信号、在 bar T+1 **open** 成交；但策略记账用的 `entry_price` 却是
bar T 的 **close**（`turtle_trading.py::_check_entry` `price = data.close[0]`）。

于是回测天然是**双轨**的：

| 价格 | 回测中的用途 |
|---|---|
| T close（决策锚） | entry_price、加仓 base_price、利润保护 peak_profit_n / half_trigger、trade.pnl → was_win → SignalFilter 规则3 → 连续亏损暂停 |
| T+1 open（真实成交） | broker 现金流水、broker.getvalue() → 权益曲线 → CAGR 17.68% |

方案丙不改回测，而是让 `daily_signal.py` **显式复刻这层双轨结构**：
`entry_price`（锚）/ `fill_price`（真实成交）分离。这是把回测隐式的双轨结构显式化，
不是 hack；方案甲（两边统一为 open）反而要改已验证系统的决策内核，另立 V7 立项。

## 2. 字段规范

### 2.0 顶层 state 字段

- `schema`: 语义版本号。当前 `"C1"` = 双价字段拆分 + `was_win` 锚口径。旧 state（无 `schema`）在 `load_state` 时迁移为 `"C1"`。
- `add_events`: 加仓审计（逐笔成交明细，见 §2.4），与 `half_exit_events` 并列，不影响 `trade_history` 语义。
- `pending_entries`: 拍板1 持久化的待入场决策 `{code, signal_date, anchor, n_at_entry, shares}`，由 `run()` 生成、`cmd_settle` 消费；过期(>2交易日)丢弃。

### 2.1 持仓（`state["positions"][]`）

| 字段 | 语义 | 驱动什么 |
|---|---|---|
| `entry_price` | **决策锚** = 信号日(T) close | `should_add` 加仓触发价、`check_exit` 利润保护、`was_win` |
| `fill_price` | **首笔成交价** = T+1 open（用户真实成交） | 入场现金流、首笔成本 |
| `avg_cost` | **加权平均成本**（含加仓，`(Σ fill×shares)/Σshares`） | `market_equity` fallback、`pnl_money` |
| `n_at_entry` | 入场时 N（决策锚同日） | 加仓步长、风控敞口 |
| `high_since_entry` | 持仓期最高价（真实价格，与锚/成交无关） | 利润保护激活/回撤判定 |
| `shares` / `shares_per_unit` / `units` | 股数 / 单位 | 仓位 |

### 2.2 交易记录（`state["trade_history"][]`，全平）

| 字段 | 语义 |
|---|---|
| `entry_price` / `exit_price` | **决策锚**（信号日 close） |
| `entry_fill` / `exit_fill` | **真实成交价** |
| `pnl_anchor` | `(exit_price - entry_price) × shares`（锚-锚 gross，**驱动 was_win/SignalFilter/连亏暂停**） |
| `pnl_money` | `(exit_fill - avg_cost) × shares - 退出费`（真实净盈亏，**仅报表**） |
| `pnl` | 兼容旧字段 = `pnl_money`（净额） |
| `was_win` | `pnl_anchor > 0` |

> 边界：`pnl_anchor == 0` 时 `was_win = (0 > 0) = False`，计为亏损——与回测 `pnl > 0` 严格一致（Phase 5 边界用例）。

### 2.3 减半事件（`state["half_exit_events"][]`）

同 2.2 的双价列 + `pnl_anchor` / `pnl_money` / `was_win = pnl_anchor > 0`。
**注意（交叉检查4）**：减半事件不回写 SignalFilter/连亏（对齐回测 `_execute_half_exit` 注释，属共享缺陷 #14，两侧同步修，本 PR 未解决）。

### 2.4 加仓事件（`state["add_events"][]`）

`{symbol, date, fill, add_shares, units_after, avg_cost_after}`。审计用，逐笔保留加仓成交明细（未决项#4）。

## 3. 三口径 PnL 规则（丙-2）

任何退出/减半事件必须同时记录三个数，**禁止杂糅**：

1. `pnl_anchor = (exit_anchor − entry_anchor) × shares` —— 决策链唯一来源（was_win）。
2. `cash_flow`（现金）—— 基于实际 `fill` 双向计算：入场 `-shares×fill×(1+fee)`、退出 `+shares×fill×(1−fee)`。
3. `pnl_money = (exit_fill − avg_cost) × shares − 退出费` —— 报表用真实盈亏。

> 反例（必须避免）：用 `exit_fill − entry_anchor` 算 was_win，就是"两个基底各取一半的杂糅值"。

## 4. 决策锚价派生与待入场决策（丙-3 + 拍板1）

- 用户接口不变：`--settle symbol=实际成交价[:股数]`、`--settle-half`、`--settle-add` 同理。
- **锚价/N/股数唯一来源（拍板1）**：`run()` 结束时把 `entry_actions` 落进 `state["pending_entries"]`
  （含 `signal_date`、`anchor`=信号日 close、`n_at_entry`、预览 `shares`）。`cmd_settle` 入场优先消费
  pending，**不再重算**——根治 #4 预览/结算漂移与未决项#1/#2（`n_at_entry` 是加仓/利润保护终身参数）。
- **消费顺序**：`pending 记录 → 现算派生（告警）`。无 pending 或过期(>2交易日)时打印 off-signal 告警，
  仍按现算派生记录现实（保留"settle 无信号品种"的能力，但明确提示）。
  - **S51**：过期判定（>2交易日）改用该品种 parquet 交易日历计数（信号日 < d ≤ 成交日）；
    旧 `np.busday_count` 不含 A 股节假日，春节长假期会误判过期导致 n_at_entry 现算漂移。
  - **S51**：有 pending 时 settle 不再要求 ≥100 根数据（N/锚均来自 pending，数据仅用于
    `fill_high` 种子，不足时用成交价兜底）；无 pending 的现算派生保留 100 根守卫（ATR 窗口）。
- 现算派生锚价用 `_anchor_close()` 取「fill_date 之前最近一个交易日的 close」；标准节奏下恒等于 T close。
- `:shares` 可选：显式指定时**禁用重算、不拒单、不缩股**（交易已发生，记录现实）；仅当显式股数超过建议（pending 预览或风控建议）时告警（交叉检查1）。未指定时优先 pending 预览，否则重算。
  - **S51**：此规则扩展至加仓——`cmd_settle_add` 显式 `:shares` 同样不拒单不缩股仅告警；
    未显式指定（现算单位股数）保留现金整单拒绝（对齐回测 broker 对现算订单的 Margin 拒单）。
- **S51 sizing 口径（decide 与回测完全一致）**：
  - `decide()` **无现金预检/缩股**：输出全量公式股数（`calc_shares` 已移除 `max_cash` 兜底与
    `max(MIN_UNIT,…)` 抬升，raw<1 手返回 0），现金约束交由 T+1 settle 现实（用户实际成交多少记多少）。
  - `run()` 打印层保留"预算不足"软告警（不缩股），提醒用户 T+1 按实际资金执行。
  - 减半后 `shares_per_unit = max(1, spu//2)`（对齐回测 reduce_shares，无整手 floor）。
  - SignalFilter 规则4 先比较后递增（第 4 个信号强制放行，对齐 turtle_core.SignalFilter）。
  - 5 日回撤全局暂停触发时对全部品种写入 5 个自然日的 `paused_until`（对齐回测 `_check_5day_drawdown`）。

## 5. 长期代价（必须继承并显式声明的回测怪癖）

1. **锚 pnl ≠ 真实盈亏**：`trade_history.pnl_anchor`（决策）与 `pnl_money`（真实）天然不同。
   绩效分析一律用 `pnl_money`；否则会出现"信号级回测赚钱、实盘亏钱"的假分歧。
2. **丙是单行道**：state 一旦落双价真实成交，未来迁方案甲（全统一 open）无法从锚-成交差额
   反推"假想甲世界轨迹"，等价于重放全部历史。丙定位为 **V6.x 一致性口径**；V7 语义清理时
   方案甲另立版本、带新基线，不做原地切换。

## 6. 维护约定（丙-4）

> **任何新代码引用持仓价格前，先回答：这是「决策用途」还是「记账用途」？**
> - 决策（加仓/退出/止损/SignalFilter）→ 用 `entry_price`（锚）。
> - 记账（现金/权益/真实盈亏）→ 用 `fill_price` / `avg_cost`。

Code review 必须核对这一条，防止未来维护者拿锚价去算钱（或拿成交价去判信号）。

## 7. 已知未决项

1. **锚价派生 vs 持久化（未决项#1）**：**已修（拍板1，本 PR）**——`run()` 持久化 `pending_entries`，settle 只读 + 过期(>2交易日)/off-signal 校验。现算派生保留为 fallback（无 pending 时）。
2. **`n_at_entry` 重算（未决项#2）**：**已修（随拍板1）**——settle 有 pending 时直接用 `pending["n_at_entry"]`，不再 `compute_signals` 取末行 N。
3. **加仓成本轨迹（未决项#4）**：`avg_cost` 只保留加权平均；逐笔明细已用 `add_events` 记录（本 PR）。逐笔对账仍可进一步细化。
4. **`high_since_entry` 种子（未决项#3）**：**已修（本 PR）**——settle 创建持仓时 `high_since_entry = max(锚close, fill_price, T+1 high)`，避免漏计入场日大阳线导致利润保护系统性低估。
5. **滑点层级（坑1）**：**已审计（Phase 0，本 PR）**——回测未调用 `set_slippage`，`order.executed.price` = T+1 **open 裸价**（无价格层滑点）；`commission+slippage=0.00115` 全部作为现金层百分比扣减。golden `fill_price` 导出裸 open，与 daily 侧 `*(1+0.00115)` 对齐，无双重滑点。

## 8. schema 版本与语义切换断点（拍板2）

- `schema: "C1"` 标记本次语义变更：`was_win` 从「fill-fill 净额 > 0」切换为「锚-锚 gross > 0」（对齐回测）。
- 该变更会传导到 `consecutive_losses → S45 品种暂停`，同属一个语义断点。
- **不回填**：旧 `trade_history` 的 `pnl` 是 fill 口径，无法重算为锚口径；分歧仅出现在 `|pnl| < 价差+滑点` 的边缘交易，影响有界。
- 迁移规则：`load_state` 对无 `schema` 的旧 state 置 `"C1"`（因 fill_price/avg_cost 已回填为 entry_price，语义上即 C1）。未来 C2/方案甲 必须 `bump schema` + 写迁移，禁止原地改语义。
- **核验结论**：git 中最后一份已入库的 `data/daily_state.json`（commit `d8595fc`）`signal_filter` 全为 `last_was_win: null`、`consecutive_losses` 为空 → 无历史胜负记录，语义切换无历史断点成本。但该文件自 `613f5fe` 起已被 `.gitignore` 且 untracked，**生产机上的当前 state 需用户自行核验**（见交付说明）。

## 9. 黄金参照导出（Phase 0）

命令：`py scripts/run_backtest.py --export-golden results/verification/golden_fills.csv`

`TurtleStrategy.notify_order` 匹配「信号意图 → 成交事件」，导出每笔订单一行，三组列：

| 组 | 列 | 说明 |
|---|---|---|
| 决策锚 | `signal_date`, `signal_close` | 信号日(bar T) 与 T close（决策锚） |
| 真实成交 | `fill_date`, `fill_price`, `shares_executed` | T+1 成交日、open 裸价、实际成交股数 |
| 状态/意图 | `symbol`, `action`(`entry/exit/add/half_exit`), `direction`, `shares_requested`, `order_status` | 意图与订单状态 |

要点（坑1-3 结论）：
1. **坑1**：`fill_price` = open 裸价；`commission+slippage=0.00115` 现金层单独扣（daily 侧 `*(1+0.00115)` 对齐）。
2. **坑2**：`order_status` 暴露 `Margin/Rejected`（如现金不足跳过的加仓/入场），`shares_executed=0` 且 `fill_price` 为空；harness 重放时被拒订单作为事件参与、不产生持仓。
   - **S51 补注**：daily 侧现金约束已移除（decide 全量输出信号），信号集合与回测订单集合完全一致——
     harness 的 rejected 计数与 golden 非 Completed 计数相等（全量 1311 = 1311），
     "golden 被拒但 daily 无对应信号"软报告已清零。回测 broker 的 Margin 拒单由
     T+1 settle 现实镜像（用户买不起就不 settle；显式 :shares 时记录现实）。
3. **坑3**：每行同时含 `signal_date` 与 `fill_date`，CSV 已按 `fill_date, symbol, action` 排序，Phase 2 harness 按 `fill_date` 重放。
4. `shares_executed` 卖出为负（backtrader 符号约定），harness 用 `abs()` 或按 `action` 判断方向。
5. 末根 bar 的信号无 T+1 成交 → 对应订单 `Canceled`，golden 中可见；与 daily_signal 末日信号不可执行一致。
