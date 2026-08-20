# 交接文档：daily_signal 与回测一致性验证

> 更新日期：2026-08-20 会话结束
> 目标读者：明天继续的 agent（或人工复核者）
> 关联文档：`docs/verification/execution_semantics.md`（执行口径规范）

---

## 1. 一句话状态

**幽灵持仓 bug 已修复并提交（S50），新基线 CAGR 9.07% / MDD 15.21% / 夏普 0.70（旧 17.68% 作废）。** Phase 2 harness 复跑已无幽灵持仓类错误，剩余差异为 **sizing 口径差**（回测与 daily_signal 的股数计算未统一）。**明天的第一优先级：sizing 对齐，目标 harness 0 缺失 0 多出。**

已提交：
- `0d90c7b` S49 — daily_signal×回测一致性验证基础设施（方案丙/拍板1/decide()/golden/harness）
- `30cb6be` S50 — 修复回测幽灵持仓（记账迁移 notify_order + checksubmit 连坐修复 + 新基线）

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

## 3. 明天第一优先级：sizing 口径对齐 🔴

### 3.1 现象（Phase 2 harness 复跑结果，已跑）

| 区间 | golden Completed | 缺失 | 多出 |
|---|---|---|---|
| 2019-01-01 ~ 2022-06-30（`golden_fills_fixed.csv`） | 114 | 32 | 30 |
| 2014-01-01 ~ 2026-06-10（`golden_fills.csv`） | 314 | 131 | 109 |

**配对分析结论**：30 组是同一笔交易的**股数口径差**（回测略大），2 组是 add 真缺失（B5），0 组幽灵持仓类错误。

### 3.2 差异分类与怀疑点

**A. entry 微差（~24 组，回测比 daily 多 50~300 股）**
例：88600 vs 88400、118700 vs 118400、5050 vs 5000（add，继承 entry 的 shares_per_unit）。
回测侧 `_check_entry` sizing 路径（`strategies/turtle_trading.py:641-777`）：risk_pct（fade/alpha 调整）→ shares 计算 → P0 敞口调整（`int(max_new / per_share_risk / 100) * 100`）→ min_unit。
daily 侧（`scripts/daily_signal.py:627-631`）：`calc_shares(sizing_equity, n, close, max_cash=sim_cash, fade, weight_mult)` → `_check_risk_limits(...)`。
**排查点**：两边 equity 定义（daily `market_equity()` vs 回测 `_equity()`/`broker.getvalue()`）、N 值来源（daily sig_cache 末值 vs 回测 `si["n"].iloc[idx]`）、取整顺序（回测 `int()` 与 P0 调整的先后）。**已确认两边敞口时序同拍**（回测 `_positions` 修复后不含当日新入场；daily `_check_risk_limits` 读 `state["positions"]`，entry_actions 未入账，同样不含）——敞口时序不是怀疑点，重点在公式细节。

**B. entry/exit 大差异（~6 组，现金约束连锁）**
例：entry 41000 vs 14800、exit 121800 vs 81200、exit 120000 vs 80000。
daily 侧 `decide()` 循环内 `sim_cash -= shares * close`（:599/:634）**同日累减**，且 `calc_shares(max_cash=sim_cash)` 会现金缩股 → 同日多品种入场时后续品种被缩或跳过。回测侧信号日不限现金（全量下单），次日开盘 broker 按 open 价逐单执行（可能 Margin 拒或成交）。**这是 B5 的镜像：不止 add，entry 也有现金预检差异**。exit 差异是加仓/入场累计差的连锁，修好 A/B 后应自动收敛。

**C. add 真缺失（2 组：2020-04-28 513100、2021-12-20 159985）**
B5 正面场景：回测下单成交（现金够）而 daily `sim_cash < shares * close` 跳过（:597-598）。处理选项（handoff 原 §5.3）：(i) daily 也下单不跳过（去掉 :597 现金预检，交给 settle 侧拒单），(ii) 接受软差异并在 harness 里把该场景降级为软报告。

### 3.3 建议排查步骤

1. 选一个最小案例逐行对账：`2021-02-08 513100.SH entry`（回测 84600 vs daily 84400）——单品种日，无现金/敞口干扰，纯公式差异。
2. 把两边 shares 公式拆成中间变量打印对比（equity、risk_pct、n、raw shares、取整、P0 调整）。
3. 修 entry 公式 → 复跑 2019 区间 harness 看微差是否收敛；再查现金约束（B）与 B5（C）。
4. 每修一处跑一次 harness + 单元测试（改动 sizing 会牵连 TestEntry/TestFillSync 的股数断言）。

---

## 4. 后续（sizing 对齐完成后，按序）

1. **Phase 3**：run()→settle 闭环断言（preview_shares == settle_shares，连续模拟 30 天 cash>=0）。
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
5. **`np.busday_count` 过期判定**：不含 A 股节假日，长假期会提前判过期（生产建议改用 parquet 交易日历）。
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
| `scripts/daily_signal.py` | S49 | 方案丙字段拆分 + 拍板1 pending + decide() 重构 + 未决项#2/#3/#4/#10 |
| `scripts/run_backtest.py` | S49 | `--export-golden` CLI |
| `scripts/verify_daily_vs_backtest.py` | S49 | Phase 2 逐日重放 harness |
| `tests/test_daily_signal.py` | S49 | +7 条方案丙/拍板1 用例 |
| `docs/verification/execution_semantics.md` | S49 | 执行口径规范（双价、三口径PnL、pending、golden schema） |
| `strategies/turtle_trading.py` | S50 | 记账迁移 `_apply_fill` + `_checksubmit=False` + intent 扩展 |
| `tests/test_turtle_strategy.py` | S50 | settle() 辅助 + 4 用例适配 + TestFillSync 5 条 |
| `CLAUDE.md` | S50 | 绩效行更新（CAGR 9.07%） |
| `docs/verification/handoff.md` | S50 | 本文档 |
| `results/verification/golden_fills*.csv` | S50 | 全量 + 2019 区间 golden 参照 |

---

## 8. 明天开工的第一件事

> 按 §3.3：取 `2021-02-08 513100.SH entry`（回测 84600 vs daily 84400）逐行对账两边 sizing 公式——重点查 `strategies/turtle_trading.py:641-777`（`_check_entry` 的 shares 计算 + P0 敞口调整 + 取整）与 `scripts/daily_signal.py:627-631`（`calc_shares` + `_check_risk_limits`）的 equity 定义、N 值、取整顺序差异。修一处，复跑一次 `PYTHONIOENCODING=utf-8 py scripts/verify_daily_vs_backtest.py --golden results/verification/golden_fills_fixed.csv --start 2019-01-01 --end 2022-06-30` 看微差收敛，再处理现金约束差异（§3.2-B）与 B5 add 缺失（§3.2-C）。
