# 交接文档：daily_signal 与回测一致性验证（Phase 2 之后）

> 更新日期：2026-08-20（幽灵持仓修复完成，新基线已生成）
> 目标读者：明天继续的 agent（或人工复核者）
> 关联文档：`docs/verification/execution_semantics.md`（执行口径规范）

---

## 1. 一句话状态

**幽灵持仓 bug 已修复（S48），新基线已生成：CAGR 9.07% / MDD 15.21% / 夏普 0.70（旧 17.68% 作废）。** 修复方案为「记账迁移至 notify_order 成交确认」+「`_checksubmit=False` 消除 backtrader 提交时跨订单现金连坐」。待办：Phase 2 harness 复跑验证 + Phase 3-5。

---

## 1.1 幽灵持仓修复记录（2026-08-20）

- **根因**（§4 已述）：`next()` 内联记账与 broker 成交不同步；被 Margin 拒单仍记入 `_positions`。
- **修复**：记账与决策链更新（SignalFilter/连亏/暂停/`_my_trades`/`_half_exit_events`/`_enter_count`）全部迁移至新增的 `_apply_fill`，仅由 `notify_order` 收到 **Completed** 时调用；决策锚从扩展后的 `_order_intents`（+system/n_at_entry/stop_loss/entry_mode）回填。**采用 notify_order 而非 handoff 原建议的 notify_trade**：notify_order 有 intent.action 标签，notify_trade 无法区分 add（trade 保持 Open）与 half_exit（部分平仓不 Closed）。
- **第二 bug（修复过程中发现）**：backtrader `check_submitted` 用跨订单累减的局部 cash 做伪执行检查，同日提交的 add buy 被扣负后连坐后续 half_exit sell（平仓本不需要现金）→ half_exit 永远 Margin。修复：四处下单点加 `_checksubmit=False`，订单开盘按真实现金逐单独立执行。
- **`_buy_today` 保留信号日标记**（不迁移到成交日）：`_is_new_day` 在 fill 日 next() 开头清空，迁移会被立即清空而失效；现状与 harness 语义同拍。
- **行为变化**：(i) SignalFilter/连亏/暂停更新推迟到成交日（与 harness「T 日循环开头 settle T-1 信号 → decide」同拍）；(ii) 同 bar 平仓→再入场不再可能；(iii) `high_since_entry` 种子 = max(锚, 成交价)，不含信号日 high（daily 未决项#3 同口径）。
- **测试**：71 passed（4 个用例适配 settle 辅助 + 新增 TestFillSync 5 条，含核心回归「3 次被拒加仓不膨胀 → 减半 14600 而非 58400」）。
- **新基线**（2014-01-01 ~ 2026-06-10 全量）：最终净值 294479.68、总收益 194.48%、CAGR 9.07%、夏普 0.70、MDD 15.21%、136 笔、胜率 42.65%、盈亏比 3.33。golden：`results/verification/golden_fills.csv`（1625 条：Completed 314 / Margin 1311；全表每品种累计卖出 ≤ 累计买入，无违规）。
- **已知残留**：add 被拒后每日重复提交（信号未成交→状态不变→次日再触发，语义正确）；B5 决策级差异仍在（daily 现金预检查跳过 add vs 回测下单后拒单）。

---

## 2. 核心目标（不变）

让 `scripts/daily_signal.py`（逐日信号）与 `strategies/turtle_trading.py`（一次性回测）**决策级一致**，且无未来信息泄露，结果与「正确的回测结果」一致。

---

## 3. 已完成工作

### 3.1 方案丙（双价字段拆分）—— `scripts/daily_signal.py`

- 持仓字段拆分：`entry_price`（决策锚=信号日 close）/ `fill_price`（首笔成交）/ `avg_cost`（加权平均成本，含加仓）。
- `market_equity` fallback 用 `avg_cost → fill_price → entry_price`（丙-1）。
- `load_state` 回填 `fill_price/avg_cost/schema/add_events/pending_entries`。
- 退出三口径 PnL：`pnl_anchor`（锚-锚 gross → 驱动 was_win/SignalFilter/连亏暂停）、`pnl_money`（fill-fill 净额 → 报表）、现金流水。
- `schema: "C1"` 语义版本字段。
- 新增 `add_events`（加仓审计）、`_parse_settle_part`（`symbol=fill[:shares]`）、`_anchor_close`（决策锚派生）。
- 未决项#3 已修：settle 入场 `high_since_entry = max(锚close, fill_price, T+1 high)`。

### 3.2 拍板1（pending 持久化）—— `scripts/daily_signal.py`

- `run()` 结尾把 `entry_actions` 落进 `state["pending_entries"]`（含 signal_date/anchor/n_at_entry/shares）。
- `cmd_settle` 消费顺序：`pending → 现算派生(告警)`；`_take_pending` 判过期(>2 交易日，用 `np.busday_count`)。
- 有持仓且有 pending → 告警按平仓处理（消除平仓/入场意图歧义）。
- 未决项#2 已修：settle 有 pending 时直接用 `pending["n_at_entry"]`，不再 `compute_signals` 重算 N。

### 3.3 未决项#4 + #10

- #4：`add_events` 逐笔记录加仓明细；`:shares` 显式时不拒单只告警。
- #10：`_load_data_and_signals` 里 `ffill().bfill()` 改为 `ffill()`（对齐回测 `align_to_common_dates`，消除未来数据回填）。

### 3.4 run() 重构为 decide() —— `scripts/daily_signal.py`

- `_load_data_and_signals(today)`：数据加载 + 对齐(ffill) + 信号计算，返回 `(data_cache, sig_cache)`。
- `decide(state, data_cache, sig_cache, today)`：纯决策（exit/add/entry/global_paused + pending 持久化），不打印/不读写文件/不取系统时钟。供 run() 与 harness 复用。
- `run()` 变薄壳（加载 → decide → 打印 → 保存）。

### 3.5 Phase 0 golden 导出 —— `strategies/turtle_trading.py` + `scripts/run_backtest.py`

- `TurtleStrategy` 新增 `notify_order` + `_order_intents` + `_fill_log`，四处下单点（`_check_entry`/`_execute_exit`/`_check_pyramid`/`_execute_half_exit`）记录信号意图。
- `stop()` 导出 CSV（三组列：signal_date/signal_close 决策锚；fill_date/fill_price/shares_executed 真实成交；symbol/action/order_status 意图状态）。
- `run_backtest.py` 新增 `--export-golden PATH`。
- 坑1 已审计：回测未 `set_slippage`，`order.executed.price`=open 裸价；commission+slippage=0.00115 现金层。
- 坑2：golden 已含 `order_status`（Margin/Rejected 可见）。

### 3.6 Phase 2 重放 harness —— `scripts/verify_daily_vs_backtest.py`（新增）

- 逐交易日重放：`decide()` 出信号 → T+1 用 golden 真实成交价 `cmd_settle*` 落地 → 断言落地==golden Completed。
- 数据/信号只算一次，逐日切片，快。
- 已处理：date 对象统一、golden 按 (signal_date,symbol,action) 索引、`shares_executed` 卖出为负取 abs。

### 3.7 测试

- `tests/test_daily_signal.py` 新增 `TestSchemeCFieldSplit`（7 条：锚/成交分离+种子、三口径PnL+零损益边界、旧state回填、丙-1 fallback、pending消费、过期、run持久化pending）。
- 当前 `test_daily_signal.py` + `test_turtle_strategy.py` = **66 passed**。

---

## 4. 关键发现：回测「幽灵持仓」bug 🔴（明天第一优先级）

### 证据（2019 区间 golden CSV）

```
159915.SZ,entry,   2019-02-12, 29200, Completed
159915.SZ,add,     2019-02-18, 29200, Margin (exec=0)   ← broker 拒单
159915.SZ,add,     2019-02-21, 29200, Margin (exec=0)
159915.SZ,add,     2019-02-25, 29200, Margin (exec=0)
159915.SZ,half_exit,2019-03-12, 58400, Completed        ← 减半却卖 58400（幻影）
```

### 根因

回测 `TurtleStrategy` 在 `next()` 里**内联且无条件**改记账，与 broker 成交（T+1 才发生、可能被拒）**不同步**：

| 方法 | 内联记账调用 | 问题 |
|---|---|---|
| `_check_entry` | `self._positions.open(...)` | 即使 `self.buy()` 被拒也开仓 |
| `_check_pyramid` | `self._positions.add_unit(...)` | 即使 `self.buy()` 被 Margin 拒也 `units+=1` |
| `_execute_exit` | `self._positions.close(...)` | 即使 `close()` 返回 None（无持仓）也关 |
| `_execute_half_exit` | `self._positions.reduce_shares(...)` | 同上 |

结果：`pos.total_shares = units × shares_per_unit` 膨胀（4×29200=116800），减半按 58400 卖空不存在的股票；`_my_trades` 用幽灵股数算 PnL → **CAGR 17.68% 建立在虚增持仓上，不可信**。

### 修复方向

把记账从 `next()` 内联，改为在 **`notify_trade`**（broker 确认成交后）里执行：

1. `_check_entry`/`_check_pyramid` 只下订单 + 记录意图（`_record_order_intent` 已有），**不调 `_positions.open/add_unit`**。
2. `notify_trade(trade)` 里，当 `trade.isclosed==False`（开仓成交）时按 `trade.size`/`trade.price` 回填 `_positions.open/add_unit`；当 `trade.isclosed==True`（平仓成交）时 `_positions.close/reduce_shares`。
3. 或者更简单：保留 `_positions` 仅作「决策用」（fade/风险敞口），另建「broker 实际持仓」视图用于 PnL——但推荐方案 2（让记账=broker）。
4. **注意**：`_positions.open` 需要 `entry_price`（决策锚=close T）与 `n_at_entry`，这些在 notify_trade 里拿不到（只有 broker 成交价）。需把「决策锚」挂在订单意图里（`_order_intents` 已存 signal_close），notify_trade 时从意图取回。

### 修复后的连锁影响

- 回测结果会变 → **CAGR 17.68% 作废，需重新生成新基线**（这是 GLM5.3 之前预判的"作废旧基线"场景，触发原因是本 bug）。
- 新基线生成后，重跑 Phase 2 才应逐笔一致。

---

## 5. 下一步（按顺序，2026-08-20 更新）

1. ~~修回测记账同步~~ **已完成**：记账移入 `notify_order` 的 `_apply_fill`（含 `_checksubmit=False` 连坐修复，见 §1.1）。测试 71 passed（含「现金不足加仓被拒 → total_shares 不膨胀」核心回归）。
2. ~~生成新基线~~ **已完成**：CAGR 9.07% / MDD 15.21% / 夏普 0.70（旧 17.68% 作废）。golden：`results/verification/golden_fills.csv`（全量 1625 条）+ `golden_fills_fixed.csv`（2019 区间 575 条）。
3. ~~复跑 Phase 2~~ **已跑，结果记录如下**（下一步是 sizing 口径对齐）：
   - 2019 区间：Completed 114 笔，**缺失 32 / 多出 30**——配对分析：30 组为同一笔交易的**股数口径差**（回测 5050 vs daily 5000、88600 vs 88400 等；部分为加仓/退出累计差异：exit 121800 vs 81200），2 组为 add 真缺失（B5）。**无幽灵持仓类错误**。
   - 全量区间：Completed 314 笔，缺失 131 / 多出 109（性质同上，更长区间累计更多）。
   - **根因方向**：`strategies/turtle_trading.py` 与 `scripts/daily_signal.py` 的 sizing 实现（risk_pct 基数、min_unit 取整、P0 敞口调整顺序、现金约束缩股）未统一；加仓股数回测用 `pos.shares_per_unit`（entry 原始股数）、daily 重新计算。下一步：**抽共享 sizing 函数**（或逐处对齐公式），目标 0 缺失 0 多出。
   - 软报告（非 Completed 对账）：大量「golden 被拒但 daily 无对应信号」（B5：daily 现金预检查跳过 add/entry vs 回测下单后被 Margin 拒），属预期，不阻塞。
4. **Phase 3**：run()→settle 闭环断言（preview_shares == settle_shares，连续模拟 30 天 cash>=0）。
5. **Phase 4**：无未来函数（截断不变性测试）+ OOS/IS 审计（确认 OOS 区间未参与网格搜索）。
6. **Phase 5**：补 targeted 用例（pnl_anchor/pnl_money 互不污染、was_win 锚口径 vs cash fill 口径、幽灵持仓回归——幽灵持仓回归已在本次修复中完成）。

> 期货冒烟未能执行：`data/futures_daily/M.DCE.parquet` 缺失（数据未拉取），与本次修复无关。

---

## 6. 常用命令

```bash
# 回测 + golden 导出（Phase 0）
py scripts/run_backtest.py --start 2019-01-01 --end 2022-06-30 --export-golden results/verification/golden_fills.csv

# 逐日重放 diff（Phase 2）
py scripts/verify_daily_vs_backtest.py --golden results/verification/golden_fills.csv --start 2019-01-01 --end 2022-06-30

# 测试（daily_signal + 回测策略，环境问题用 no:cacheprovider）
py -m pytest tests/test_daily_signal.py tests/test_turtle_strategy.py -q -p no:cacheprovider

# 日线信号（实时）
py scripts/daily_signal.py
```

---

## 7. 注意事项 / 坑

1. **`data/daily_state.json` 是运行时文件（untracked）**：本轮我误用 sanity 脚本覆盖过它，已删除。git 最后入库版（`d8595fc`）含 2 个持仓、无胜负记录。生产机真实 state 需用户自己核验。
2. **全量测试有 4 failed + 65 errors**：均为 `test_gen_report`/`test_grid_search`/`test_stress_test`/`test_data_pipeline`/`test_verify_adjustment` 的 **PermissionError**（sandbox 对 data/ 与临时目录的写限制），与本轮改动无关。跑测试加 `-p no:cacheprovider` 可消除 `.pytest_cache` 的 WinError 183 噪音。
3. **`np.busday_count` 过期判定**：只算周一~五，不含 A 股节假日，长假期会提前判过期。生产建议改用 parquet 交易日历。
4. **`shares_executed` 卖出为负**（backtrader 约定），harness 用 `abs()`。
5. **回测 `close()` 在 broker 无持仓时返回 None**（已加守卫），这正是幽灵持仓 bug 的暴露点之一。
6. **`decide()` 会原地改 state**（持仓 high_since_entry、equity、equity_5day、buy_today、pending_entries、signal_filter），重放时这是预期行为。
7. **`_record_order_intent`/`notify_order` 用 `self.__dict__` 访问**，兼容测试里 `__new__` 绕过 `__init__`。

---

## 8. 改动文件清单

| 文件 | 状态 | 内容 |
|---|---|---|
| `scripts/daily_signal.py` | M | 方案丙字段拆分 + 拍板1 pending + decide() 重构 + 未决项#2/#3/#4/#10 |
| `strategies/turtle_trading.py` | M | notify_order + golden 导出 + 4 处下单意图记录（**待修：记账同步 bug**） |
| `scripts/run_backtest.py` | M | `--export-golden` CLI |
| `scripts/verify_daily_vs_backtest.py` | 新增 | Phase 2 逐日重放 harness |
| `tests/test_daily_signal.py` | M | +7 条方案丙/拍板1 用例 |
| `docs/verification/execution_semantics.md` | 新增 | 执行口径规范（双价、三口径PnL、pending、golden schema） |
| `docs/verification/handoff.md` | 新增 | 本文档 |

---

## 9. 明天开工的第一件事

> 打开 `strategies/turtle_trading.py`，把 `_check_entry` / `_check_pyramid` / `_execute_exit` / `_execute_half_exit` 里的 `self._positions.open/add_unit/close/reduce_shares` 内联调用，改为在 `notify_trade` 里按实际成交执行；决策锚从 `_order_intents` 回填。修完先加一条「现金不足加仓被拒 → total_shares 不膨胀」的回归测试，再跑全量回测生成新基线。
