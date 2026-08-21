# 交接文档：daily_signal 与回测一致性验证

> 更新日期：2026-08-21（S51 收尾 + 并入 master）
> 目标读者：明天继续的 agent（或人工复核者）
> 关联文档：`docs/verification/execution_semantics.md`（执行口径规范）

---

## 1. 一句话状态

**S51 sizing 口径对齐已完成——两区间 harness 均 0 缺失 0 多出、信号集合完全一致（rejected 计数与 golden 非 Completed 相等）。** 幽灵持仓（S50）与 sizing 对齐（S51）均已提交并吸收进 master。**下一步：Phase 3（run()→settle 闭环断言）。**

已提交（均已并入 master 并推送 origin）：
- `0d90c7b` S49 — daily_signal×回测一致性验证基础设施（方案丙/拍板1/decide()/golden/harness）
- `30cb6be` S50 — 修复回测幽灵持仓（记账迁移 notify_order + checksubmit 连坐修复 + 新基线）
- `c0b51cc` S51 — sizing 口径对齐（2026-08-21 fast-forward 并入 master，见 §3）

S51 最终验证结果（`PYTHONIOENCODING=utf-8 py scripts/verify_daily_vs_backtest.py ...`）：

| 区间 | golden Completed | daily 落地 | 缺失/多出 | rejected 对账 |
|---|---|---|---|---|
| 2019-01-01~2022-06-30（`golden_fills_fixed.csv`） | 114 | 114 | **0 / 0** | 461 = 461 |
| 2014-01-01~2026-06-10（`golden_fills.csv`） | 314 | 314 | **0 / 0** | 1311 = 1311 |

测试：302 passed（全量）。基线不变：重导 golden 与现有字节一致（CAGR 9.07% / MDD 15.21% / 夏普 0.70 未动，回测侧零改动）。

---

## 2. 幽灵持仓修复回顾（已完成，仅作背景）

- **根因**：`next()` 内联无条件记账与 broker 成交（T+1、可能 Margin 拒单）不同步；被拒订单仍记入 `_positions` → `total_shares` 膨胀 → 减半卖出幻影股数 → backtrader 默认卖空使 broker 变净空头 → CAGR 虚高。
- **修复**：记账与决策链（SignalFilter/连亏/暂停/`_my_trades`/`_half_exit_events`/`_enter_count`）全部迁入 `_apply_fill`，仅由 `notify_order` 收到 Completed 时调用；决策锚从扩展的 `_order_intents`（+system/n_at_entry/stop_loss/entry_mode）回填。选 notify_order 而非 notify_trade（有 intent.action 标签）。
- **第二 bug**：backtrader `check_submitted` 跨订单累减局部 cash，同日 add buy 被拒把 cash 扣负 → 连坐后续 half_exit sell。修复：四处下单点 `_checksubmit=False`，开盘按真实现金逐单独立执行。
- **保留**：`_buy_today` 信号日标记（迁移到成交日会被 `_is_new_day` 立即清空而失效）。
- **行为变化**：(i) SignalFilter/连亏/暂停更新推迟到成交日（与 harness 同拍）；(ii) 同 bar 平仓→再入场不再可能；(iii) `high_since_entry` 种子 = max(锚, 成交价)。
- **测试**：71 passed（`tests/test_turtle_strategy.py` 含 TestFillSync 5 条核心回归 + `settle()` 辅助；`tests/test_daily_signal.py` 含 TestSchemeCFieldSplit 7 条）。
- **新基线**（2014-01-01 ~ 2026-06-10）：最终净值 294479.68、总收益 194.48%、CAGR 9.07%、夏普 0.70、MDD 15.21%、136 笔、胜率 42.65%、盈亏比 3.33。

---

## 3. S51 sizing 口径对齐（已完成）——根因与修复清单

### 3.1 修复前现象

| 区间 | golden Completed | 缺失 | 多出 |
|---|---|---|---|
| 2019-01-01 ~ 2022-06-30 | 114 | 32 | 30 |
| 2014-01-01 ~ 2026-06-10 | 314 | 131 | 109 |

### 3.2 根因清单（8 处，全部修复）

1. **现金兜底（`calc_shares` max_cash 参数）**：按信号日 close 价 floor 整手，与回测"信号日不限现金、T+1 open 由 broker 按真实现金逐单执行"矛盾。→ **删除 max_cash 参数与兜底**；`max(MIN_UNIT, …)` 抬升改为 `max(0, …)`（对齐回测 calc_position_size：raw<1 手返回 0 不入场）。
2. **decide() 同日现金累减 + add 预检整单跳过**（B 类大差异与 2 组 add 缺失的直接原因）。→ **删除 sim_cash 全部逻辑**，add/entry 输出全量公式股数；`run()` 打印层补"预算不足"软告警（不缩股）。
3. **cmd_settle_add 显式 `:shares` 仍现金拒单**（违反拍板1，harness add settle 会失败产生缺失）。→ 显式 `:shares` 不拒单不缩股仅告警；隐式（无 :shares）保留 B5 整单拒绝。
4. **cmd_settle_half 减半后 `shares_per_unit` 整手 floor**（`max(MIN_UNIT, (spu//2)//100*100)` vs 回测 `max(1, spu//2)`，4 组 add 错配 5050/5000 等）。→ 对齐 `max(1, spu//2)`。
5. **SignalFilter 规则4 判定顺序**：回测先比较后递增（第 4 个信号强制放行），daily 先递增后比较（第 3 个放行）→ 79 组 entry orphan。→ should_enter 改为先比较后递增。
6. **5 日回撤全局暂停无持续期**：回测触发后暂停全部品种 5 个自然日（写入 _paused_until），daily 只暂停当天 → 4 组 entry orphan。→ `_check_5day_drawdown_pause` 触发时写全部品种 `paused_until`（+5 自然日）。
7. **`_take_pending` 过期判定用 np.busday_count**（不含 A 股节假日）：春节长假期（2019-02-01 信号→02-11 成交）被误判过期 → settle 现算用错日期 N（n_at_entry 漂移 0.0001）→ add trigger 边界差。→ 改用该品种 parquet 交易日历计数（信号日 < d ≤ 成交日）。
8. **cmd_settle 100 根数据守卫**（2014 年初重放时仅 26 根 bar 被拒 settle → 级联全量早期差异）。→ 有 pending 时不再要求 100 根（N 来自 pending，数据仅用于 fill_high 种子，不足时用成交价兜底）；无 pending 的现算路径保留守卫。

### 3.3 实证最小案例（诊断方法可复用）

`2021-02-08 513100.SH entry`（84600 vs 84400）：诊断脚本打印 daily 侧 raw/cap/P0 全相等（84400），与 golden 差 1-2 手——不是兜底直接触发，而是**级联 equity 漂移**（早前 add 错配/跳过改变 cash 路径 → 两边持仓结构永久分叉 → 后续 sizing 逐笔漂移 100-400 元 equity）。修 1-8 后持仓结构完全一致，漂移自然消失。

**诊断方法**：临时脚本仿 harness 重放 + monkeypatch `calc_shares`/`_check_risk_limits` 打印中间变量；回测侧 subclass `TurtleStrategy` 覆写 `_check_entry`/`_check_pyramid` 打印（先例：`scripts/_tmp_cash_analysis.py` 的 Analyzer 挂法）。用后即删（`_tmp_` 前缀）。

---

## 4. 后续（按序）

1. **Phase 3（下一优先级）**：run()→settle 闭环断言（preview_shares == settle_shares，连续模拟 30 天 cash>=0）。
2. **Phase 4**：无未来函数（截断不变性测试）+ OOS/IS 审计（确认 OOS 区间未参与网格搜索）。
3. **Phase 5**：补 targeted 用例（pnl_anchor/pnl_money 互不污染、was_win 锚口径 vs cash fill 口径；幽灵持仓回归已在 S50 完成）。

---

## 5. 常用命令

```bash
# 回测 + golden 导出（区间与 golden 必须匹配！harness 不按区间过滤 golden）
py scripts/run_backtest.py --start 2019-01-01 --end 2022-06-30 --export-golden results/verification/golden_fills_fixed.csv
py scripts/run_backtest.py --start 2014-01-01 --end 2026-06-10 --export-golden results/verification/golden_fills.csv

# 逐日重放 diff（Phase 2）——必须加 PYTHONIOENCODING=utf-8（GBK 控制台会崩 emoji 打印）
PYTHONIOENCODING=utf-8 py scripts/verify_daily_vs_backtest.py --golden results/verification/golden_fills_fixed.csv --start 2019-01-01 --end 2022-06-30

# 测试（环境问题用 -p no:cacheprovider）
py -m pytest tests/test_turtle_strategy.py tests/test_daily_signal.py -q -p no:cacheprovider

# 日线信号（实时）
py scripts/daily_signal.py
```

---

## 6. 注意事项 / 坑

1. **`data/daily_state.json` 是运行时文件（untracked）**：生产机真实 state 需用户自己核验（git 最后入库版 `d8595fc` 含 2 个持仓、无胜负记录）。
2. **全量测试的 PermissionError**（`test_gen_report`/`test_grid_search` 等写 data/ 受限）属环境问题，与本改动无关；`-p no:cacheprovider` 消除 `.pytest_cache` 的 WinError 183。
3. **Windows GBK 控制台**：harness/回测输出含 emoji/中文，管道或重定向前加 `PYTHONIOENCODING=utf-8`。
4. **harness 不按 `--start/--end` 过滤 golden**：golden 文件必须与重放区间一致，否则全量 Completed 全算 missing。
5. **`np.busday_count` 过期判定**：~~不含 A 股节假日，长假期会提前判过期~~ **已修（S51）**——`_take_pending` 改用 parquet 交易日历计数；无数据时 fallback busday_count。
6. **`shares_executed` 卖出为负**（backtrader 约定），harness 用 `abs()`。
7. **回测 `close()` 在 broker 无持仓时返回 None**（已加守卫）。
8. **`decide()` 会原地改 state**（重放时是预期行为）。
9. **`_record_order_intent`/`notify_order`/`_apply_fill` 用 `self.__dict__` 访问**，兼容测试 `__new__` 绕过 `__init__`；新测试要触发成交用 `settle()` 辅助或 `FakeOrder`。
10. **期货冒烟未执行**：`data/futures_daily/M.DCE.parquet` 缺失（数据未拉取），与本修复无关；期货数据拉齐后需补跑一次确认 `_checksubmit=False` 在 coc=True 下无回归。
11. **`_checksubmit=False` 依赖 backtrader 内部参数**（Strategy.buy/sell/close 经 **kwargs 下传）：升级 backtrader 版本前需回归 TestFillSync。

---

## 7. 改动文件清单（均已提交）

| 文件 | 提交 | 内容 |
|---|---|---|
| `scripts/daily_signal.py` | S49/S51 | 方案丙字段拆分 + 拍板1 pending + decide() 重构 + 未决项#2/#3/#4/#10；S51 sizing 对齐（去现金预检/减半取整/SignalFilter 顺序/5 日暂停/pending 交易日历/数据守卫） |
| `scripts/run_backtest.py` | S49 | `--export-golden` CLI |
| `scripts/verify_daily_vs_backtest.py` | S49/S51 | Phase 2 逐日重放 harness；S51 atr_pct 253 根窗口对齐 |
| `scripts/dry_run_walkforward.py` | S51 | 同步移除 `calc_shares` 的 `max_cash` 调用 |
| `tests/test_daily_signal.py` | S49/S51 | +7 条方案丙/拍板1 用例；S51 +无现金约束/显式shares/减半取整/预算告警等新用例 |
| `docs/verification/execution_semantics.md` | S49/S51 | 执行口径规范（双价、三口径PnL、pending、golden schema）；S51 §4 拍板1 sizing 扩展 + §9 坑2 补注 |
| `strategies/turtle_trading.py` | S50 | 记账迁移 `_apply_fill` + `_checksubmit=False` + intent 扩展 |
| `tests/test_turtle_strategy.py` | S50 | settle() 辅助 + 4 用例适配 + TestFillSync 5 条 |
| `CLAUDE.md` | S50 | 绩效行更新（CAGR 9.07%） |
| `docs/verification/handoff.md` | S50/S51 | 本文档 |
| `results/verification/golden_fills*.csv` | S50 | 全量 + 2019 区间 golden 参照 |

---

## 8. 明天开工的第一件事

> **工作区**：S49-S51 已全部在 master（顶点 `c0b51cc`）并推送 origin，明天直接在 master checkout 上开工（或从 master 新建 worktree）；`worktree-s51-sizing-alignment` 分支已废弃，可 `git worktree remove .claude/worktrees/s51-sizing-alignment` 清理。

> Phase 3：run()→settle 闭环断言。S51 已把 decide() 的信号口径与回测对齐（两区间 harness 0/0），但真实生产 run() 的预览股数与 settle 落地仍可能有偏差（settle 无 pending/过期时现算派生路径、用户显式 :shares 的偏差告警已就位）。Phase 3 断言 preview_shares == settle_shares（有 pending 时恒等），并连续模拟 30 天 cash>=0。相关：`scripts/daily_signal.py` 的 `cmd_settle` 消费 pending 路径与 `run()` 的 pending_entries 落盘（:646-651）。
