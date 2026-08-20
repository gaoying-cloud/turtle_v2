"""
跨市场ETF海龟组合策略 · Backtrader 策略层 (S3)

依赖：
    - backtrader>=1.9.78.123
    - s2 turtle_core (纯 pandas，无 Backtrader 依赖)

架构：
    TurtleStrategy (bt.Strategy)
    ├── __init__(): 通过 S2 TurtleSignals 预计算所有信号序列
    ├── next(): 逐日迭代
    │   ├── _check_entry()    — 突破入场 + 55日过滤 + SignalFilter
    │   ├── _should_exit()    — 10 日反向突破退出
    │   ├── _check_pyramid()  — 加仓
    │   └── [[国债切换已移除 v5.3]]
    └── stop(): 输出统计
"""

from __future__ import annotations

import logging
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import backtrader as bt
import numpy as np
import pandas as pd

# ── S2 海龟核心 ──
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.turtle_core import (
    TurtleSignals,
    TurtlePositions,
    SignalFilter,
    calc_position_size,
    pyramid_add,
    Position,
    volume_confirmation,
    breakout_quality,
    recent_batting_avg,
    calc_fixed_stop,
)
from src.risk_parity import compute_alpha_weights
from src.market_regime import MarketRegime

logger = logging.getLogger(__name__)


# ════════════════════════════════════════════════════════════
#  TurtleStrategy
# ════════════════════════════════════════════════════════════

class TurtleStrategy(bt.Strategy):
    """海龟交易策略 — Backtrader 实现。

    Parameters
    ----------
    turtle_params : dict
        海龟参数（从 config['turtle'] 读取）。
    symbols : list[str]
        ETF 品种代码列表（与 self.datas 顺序一致）。
    use_55_filter : bool
        是否启用 55 日过滤（模式 B）。
    risk_per_unit : float
        每单位风险比例，默认 0.01。
    concentration_trigger : int
        仓位集中度熔断阈值，默认 4。
    max_consecutive_losses : int
        连续亏损暂停阈值，默认 8。
    max_cumulative_loss_pct : float
        累计亏损暂停阈值，默认 0.15。
    pause_days : int
        暂停交易天数，默认 5。
    """

    params = (
        ("turtle_params", None),
        ("symbols", None),
        ("use_55_filter", False),
        ("risk_per_unit", 0.01),
        ("concentration_trigger", 4),
        ("max_consecutive_losses", 8),
        ("max_cumulative_loss_pct", 0.15),  # 已废弃：旧P2已删除，保留以兼容外部传参
        ("pause_days", 5),
        ("max_5day_drawdown_pct", 0.10),   # 5日最大回撤阈值，超阈值暂停交易
        ("max_portfolio_risk", 0.20),      # 全账户风险敞口上限
        ("single_max_risk", 0.04),         # 单品种风险敞口上限
        ("t_plus_one_symbols", set()),     # T+1 品种集合（从配置传入）
        ("shortable_symbols", set()),      # 可做空品种集合（从配置传入）
        ("alpha", 0.05),                  # α 风险平价偏移系数
        ("cov_lookback_days", 252),       # 协方差矩阵估计窗口
        ("rebalance_quarterly", True),    # 每季度再平衡
        ("atr_change_threshold", 0.30),   # ATR 变动 30% 强制再平衡
        ("futures_mode", False),          # 期货模式特殊处理
        ("multipliers", {}),              # 品种→合约乘数（期货用）
        ("weight_multipliers", {}),       # {symbol_code: float} 品种级权重倍率，用于超配/低配
        ("min_unit", 100),                # 最小交易单位（ETF=100，期货=1）
        ("min_confirmations", 0),          # 确认规则投票：至少 N 个通过 (0=关闭)
        ("vol_threshold", 1.5),            # 成交量放量倍数阈值
        ("kline_min_body", 0.4),           # K线实体占比下限
        ("p2_mode", "none"),               # "none" | "batting_avg"
        ("p2_loss_ratio", 0.75),           # batting 模式：允许最大亏损占比
        ("p2_batting_window", 4),          # batting 模式：观察窗口
        ("use_signal_filter", True),       # 是否启用 SignalFilter 盈利过滤器
        ("use_sma_entry", False),           # 使用20日均线替代20日高点作为入场信号
        ("entry_mode", "breakout"),         # "breakout" | "dual"（突破+MA5金叉双模式）
        ("stop_buffer_n", 1.0),             # MA20入场模式下止损缓冲 N 值倍数
        ("degradation_config", None),       # 品种退化自动检测参数配置
        ("pyramid_step", 2.0),              # 加仓间隔(N倍数): 0.5=原版, 1.0=优化, 2.0=最佳
        ("pyramid_ratios", None),           # None=等额加仓 (2.0N默认), [1.0,0.75,0.5,0.25]=递减
        # ── 市场状态前置过滤（降回撤） ──
        ("use_regime_filter", False),       # 开启 MarketRegime 碎步市过滤
        ("choppy_threshold", 0.35),         # choppy 状态判定阈值
        ("use_trend_duration_filter", False), # 开启趋势持续时间过滤
        ("trend_duration_min_days", 5),     # 趋势持续中位数最低天数
        ("use_hurst_filter", False),        # 开启 Hurst 指数过滤
        ("hurst_min", 0.50),                # H < 此值拒绝入场（均值回归）
        ("use_rsi_filter", False),          # 开启 RSI/布林带过度延伸过滤
        ("rsi_overbought", 70),             # RSI 超买阈值（>此值且触及布林带上轨→过滤）
	        ("max_units", 4),                   # 最多加仓单位数（期货小资金建议2）
	        # ── S13 实验参数 ──
		        ("use_adaptive_exit", False),       # 未启用（S13实验已归档）
		        ("use_atr_pct_filter", True),       # [S17] 开启 ATR 百分位入口过滤（默认启用）
	        ("atr_pct_threshold", 0.75),        # [S17] ATR 百分位 > 此值不入场
	        ("golden_output", None),            # [Phase0] 黄金参照导出路径(CSV)；None=不导出
	    )

    def __init__(self):
        # ── 初始化 S2 组件 ──
        self._signals: Dict[str, dict] = {}
        self._positions = TurtlePositions(max_units=self.p.max_units)
        self._filter = SignalFilter(max_rejections=3)

        # ── 预计算所有品种的信号序列 ──
        self._close_series: Dict[str, pd.Series] = {}
        signal_calc = TurtleSignals(self.params.turtle_params)

        for i, code in enumerate(self.params.symbols):
            data = self.datas[i]
            # 将 Backtrader lines 转为 pandas Series
            n_bars = len(data.close.array)
            idx = pd.RangeIndex(n_bars)
            high = pd.Series(data.high.array, index=idx)
            low = pd.Series(data.low.array, index=idx)
            close = pd.Series(data.close.array, index=idx)
            self._signals[code] = signal_calc.precompute_all(high, low, close)
            self._close_series[code] = close

        # ── S4 风险平价权重状态 ──
        self._alpha_risk_pcts: Optional[np.ndarray] = None
        self._last_rebalance_day: Optional[date] = None
        self._last_n_values: Dict[str, float] = {}

        # ── MarketRegime 实例（按品种） ──
        self._regimes: Dict[str, MarketRegime] = {}
        if self.params.use_regime_filter:
            for code in self.params.symbols:
                self._regimes[code] = MarketRegime(
                    choppy_threshold=self.params.choppy_threshold,
                )

        # ── 状态字段 ──
        self._risk_events: dict = {}
        self._current_day = None          # 当前交易日（用于 T+1 标记重置）
        self._buy_today: Dict[str, bool] = {}  # T+1 品种当日是否已买入
        self._consecutive_losses: Dict[str, int] = {}  # 多品种连续亏损计数
        self._paused_until: Dict[str, Optional[date]] = {}  # 按品种暂停截止日期
        self._equity_history: List[Tuple[date, float]] = []  # 5日回撤监控用
        self._last_equity: float = self.broker.getvalue()
        self._trade_count: int = 0
        self._my_trades: List[dict] = []
        self._half_exit_events: List[dict] = []  # 利润保护减半事件（与完整交易分离）

        # ── Phase 0: 黄金参照导出（notify_order 匹配信号意图 → 成交价/成交日/状态）──
        self._fill_log: List[dict] = []
        self._order_intents: Dict[int, dict] = {}   # order.ref → 信号意图元数据

        # ── 调试计数器（排查信号不足用） ──
        self._signal_count: Dict[str, int] = {}          # 突破信号次数
        self._filter_reject_count: Dict[str, int] = {}   # SignalFilter 拒绝次数
        self._pause_reject_count: Dict[str, int] = {}    # 风控暂停拒绝次数
        self._loss_lockout_count: Dict[str, int] = {}    # 累计亏损封禁次数
        self._risk_reject_count: Dict[str, int] = {}     # 敞口校验拒绝次数
        self._degraded_symbols: Dict[str, str] = {}  # 已退化品种及原因
        self._enter_count: Dict[str, int] = {}           # 实际入场次数

    def _next_idx(self, code: str) -> int:
        """获取当前 bar 在预计算信号数组中的索引。

        所有品种已通过 common_dates 对齐到相同长度，无需 clamp。
        保留负值保护（__init__ 中调用时 len(self) 可能为 0）。
        """
        return max(0, len(self) - 1)

    def _is_new_day(self) -> bool:
        """检测是否进入新的交易日（用于重置 T+1 标记）。"""
        dt = self.datas[0].datetime.date(0)
        if dt != self._current_day:
            self._current_day = dt
            return True
        return False

    def _equity(self) -> float:
        """当前账户总净值（现金 + 持仓市值）。"""
        return self.broker.getvalue()

    # ════════════════════════════════════════════════════════
    #  S4 风险平价权重
    # ════════════════════════════════════════════════════════

    def _should_rebalance_weights(self, today: date) -> bool:
        """判断是否需要重新计算风险平价权重。

        触发条件（任一满足）：
        1. 首次运行（_alpha_risk_pcts 为空）
        2. 每季度末（rebalance_quarterly=True）
        3. 任一品种 ATR 变动超过阈值
        """
        if self._alpha_risk_pcts is None:
            return True

        # 检查 ATR 变动
        if self.params.atr_change_threshold > 0:
            for code in self.params.symbols:
                old_n = self._last_n_values.get(code)
                if old_n is None or old_n <= 0:
                    continue
                idx = self._next_idx(code)
                current_n = self._signals[code]["n"].iloc[idx]
                if pd.isna(current_n) or current_n <= 0:
                    continue
                change_pct = abs(current_n - old_n) / old_n
                if change_pct >= self.params.atr_change_threshold:
                    logger.info("[风险平价] %s ATR 变动 %.1f%% ≥ %.0f%%，触发再平衡",
                                code, change_pct * 100,
                                self.params.atr_change_threshold * 100)
                    return True

        # 检查季度末
        if self.params.rebalance_quarterly and self._last_rebalance_day is not None:
            # 季度：月份为 3, 6, 9, 12
            month = today.month
            if month in (3, 6, 9, 12):
                # 确保同季度只触发一次
                last_q = (self._last_rebalance_day.month - 1) // 3
                this_q = (month - 1) // 3
                if this_q != last_q:
                    logger.info("[风险平价] 季度切换 (%d→%d)，触发再平衡", last_q + 1, this_q + 1)
                    return True

        return False

    def _build_returns_matrix(self) -> np.ndarray:
        """从协方差窗口内构建日收益率矩阵。

        将所有品种在 [idx - cov_lookback, idx] 窗口内的 close 价格
        对齐到公共日期后计算对数收益率。

        Returns
        -------
        np.ndarray, shape (T, N)
            日收益率矩阵。T = 有效交易日数，N = 品种数（6）。
        """
        # 最近 cov_lookback_days + 1 个交易日
        idx = self._next_idx(self.params.symbols[0])
        lookback = self.params.cov_lookback_days
        start = max(0, idx - lookback)

        prices = {}
        for code in self.params.symbols:
            # 从 _close_series 缓存取 close 价格
            series = self._close_series[code].iloc[start:idx + 1].copy()
            series.name = code
            prices[code] = series

        # 对齐到 DataFrame
        df = pd.DataFrame(prices)
        # 计算对数收益率
        returns = np.log(df).diff().dropna()
        return returns.values

    def _recalc_alpha_weights(self):
        """重新计算 α 融合风险平价权重并缓存。"""
        returns = self._build_returns_matrix()
        T, N = returns.shape
        if T < 10 or N < 2:
            # 数据不足时回退到 base_risk_per_unit
            logger.debug("[风险平价] 数据不足 (T=%d, N=%d)，回退到纯 ATR", T, N)
            self._alpha_risk_pcts = None
            return

        # 构建品种级权重倍率（symbol→index 映射）
        wm: dict[int, float] = {}
        if self.params.weight_multipliers:
            for i, sym in enumerate(self.params.symbols):
                mult = self.params.weight_multipliers.get(sym, 1.0)
                if mult != 1.0:
                    wm[i] = mult

        result = compute_alpha_weights(
            returns=returns,
            alpha=self.params.alpha,
            base_risk_pct=self.params.risk_per_unit,
            weight_multipliers=wm if wm else None,
        )
        self._alpha_risk_pcts = result["risk_pcts"]

        # 缓存当前 N 值
        for code in self.params.symbols:
            idx = self._next_idx(code)
            n_val = self._signals[code]["n"].iloc[idx]
            if not pd.isna(n_val) and n_val > 0:
                self._last_n_values[code] = n_val

        if result["converged"]:
            rp_str = ", ".join(
                f"{self.params.symbols[i]}: {w:.4f}"
                for i, w in enumerate(result["rp_weights"])
            )
            logger.info("[风险平价] 重新计算完成 (α=%.2f) rp_weights=[%s]",
                        self.params.alpha, rp_str)

    # ════════════════════════════════════════════════════════
    #  品种退化自动检测（三规则）
    # ════════════════════════════════════════════════════════

    def _check_degradation(self):
        """检测每个品种是否满足退化条件（仅报警，不自动暂停交易）。

        触发时序：规则②拦截型（最早）→ 规则③磨损型 → 规则①沉默型（最晚）
        规则②—拦截型: 信号 ≥ min_signals 且 入场/信号 ≤ conv_min
        规则③—磨损型: 交易 ≥ 短窗口 且 (近short笔全亏 或 近long笔胜率<win_max) 且亏损>阈值
        规则①—沉默型: 年均信号 < annual_min（新品种上市不满2年跳过）
        """
        dc = self.params.degradation_config
        if not dc:
            return

        annual_min = dc.get("silent_annual_signals", 2)
        conv_min = dc.get("entry_conv_min", 0.30)
        min_signals = dc.get("entry_conv_min_signals", 10)
        short_win = dc.get("wear_window_short", 3)
        long_win = dc.get("wear_window_long", 6)
        win_max = dc.get("wear_win_rate_max", 0.25)
        loss_pct_min = dc.get("wear_min_loss_pct", 0.05)

        for code in self.params.symbols:
            reasons = []

            # ── 规则②：拦截型（最先触发）──
            sig = self._signal_count.get(code, 0)
            ent = self._enter_count.get(code, 0)
            conv = ent / sig if sig > 0 else 0
            if sig >= min_signals and conv <= conv_min:
                reasons.append(f"拦截②({sig}信{ent}入转化率{conv:.0%}≤{conv_min:.0%})")

            # ── 规则③：磨损型（第二触发）──
            code_trades = [t for t in self._my_trades if t["symbol"] == code]
            n_trades = len(code_trades)
            if n_trades >= short_win:
                # 近 short_win 笔全亏
                recent_short = code_trades[-short_win:]
                recent_short_all_loss = all(not t["was_win"] for t in recent_short)
                # 近 long_win 笔胜率 < win_max
                recent_long = code_trades[-long_win:] if n_trades >= long_win else code_trades
                recent_long_win_rate = sum(1 for t in recent_long if t["was_win"]) / len(recent_long) if recent_long else 1.0
                # 亏损总额超过阈值
                if recent_short_all_loss:
                    loss_total = abs(sum(t["pnl"] for t in recent_short if not t["was_win"]))
                elif recent_long_win_rate < win_max:
                    loss_total = abs(sum(t["pnl"] for t in recent_long if not t["was_win"]))
                else:
                    loss_total = 0
                equity = self._equity() if hasattr(self, '_equity') else self.broker.getvalue()
                loss_pct = loss_total / equity if equity > 0 else 0

                if (recent_short_all_loss or recent_long_win_rate < win_max) and loss_pct > loss_pct_min:
                    detail = "全亏" if recent_short_all_loss else f"近{long_win}笔胜率{recent_long_win_rate:.0%}"
                    reasons.append(f"磨损③({n_trades}笔{detail}亏{loss_pct:.1%}本金)")

            # ── 规则①：沉默型（最后触发）──
            n_bars = len(self)  # 当前已处理 bar 数，非完整预计算序列长度
            years = n_bars / 252
            annual_sig = sig / years if years > 0 else 0
            if years >= 2 and annual_sig < annual_min:
                reasons.append(f"沉默①(年均{annual_sig:.1f}<{annual_min})")

            # ── 更新退化状态 ──
            old_reason = self._degraded_symbols.get(code, "")
            new_status = "; ".join(reasons) if reasons else ""
            if new_status != old_reason:
                self._degraded_symbols[code] = new_status
                if new_status:
                    logger.warning("[退化] %s → %s", code, new_status)
                elif old_reason:
                    logger.info("[退化] %s → 已恢复（无退化信号）", code)

    # ════════════════════════════════════════════════════════
    #  next() — 逐日迭代
    # ════════════════════════════════════════════════════════

    def next(self):
        # ── 确保有足够的数据（runonce 模式下第 0 个 bar 可能数据不全）──
        if len(self) < 2:
            return

        # ── 检查暂停期（按品种） ──
        today = self.datas[0].datetime.date(0)
        for code in list(self._paused_until.keys()):
            until = self._paused_until[code]
            if until is not None and today >= until:
                self._paused_until[code] = None
                logger.info("[风控] %s 暂停期结束，恢复交易", code)

        # ── 回撤预警（5日滚动） ──
        self._check_5day_drawdown()

        # ── 重置 T+1 标记（新交易日） ──
        if self._is_new_day():
            self._buy_today.clear()

        # ── Step 0: 检查是否需要重新计算风险平价权重 ──
        if self._should_rebalance_weights(today):
            self._recalc_alpha_weights()
            self._last_rebalance_day = today

        # ── Step 1: 更新持仓天数 ──
        for pos in self._positions.all_positions():
            pos.holding_days += 1

        # ── Step 2: 逐个品种处理 ──
        n_symbols = len(self.params.symbols)
        for i in range(n_symbols):
            code = self.params.symbols[i]
            data = self.datas[i]

            # ── 更新 MarketRegime（choppy/trending 判断） ──
            if self.params.use_regime_filter:
                regime = self._regimes.get(code)
                if regime is not None:
                    regime.update(today, data.close[0], data.high[0], data.low[0])

            if not self._positions.has_position(code):
                # 检查入场
                self._check_entry(code, data)
            else:
                pos = self._positions.get(code)
                # 每日更新持仓期最高价（利润保护用）
                pos.high_since_entry = max(pos.high_since_entry, data.high[0])

                exit_type = self._should_exit(code, data, pos)
                if exit_type == "full":
                    self._execute_exit(code, data, pos)
                elif exit_type == "half":
                    self._execute_half_exit(code, data, pos)
                else:
                    # 检查加仓
                    self._check_pyramid(code, data, pos)

        # ── Step 3: [[空仓→国债切换已移除（V5.3）]] ──

        # ── Step 4: 品种退化自动检测 ──
        if len(self) % 5 == 0:
            self._check_degradation()

        # ── 每周健康日志 ──
        # 退化判定三规则（配置项位于 config.yaml risk.degradation，触发时序②→③→①）：
        #   规则②—拦截型: 信号 ≥ entry_conv_min_signals 且 入场/信号 ≤ entry_conv_min
        #   规则③—磨损型: 交易 ≥ wear_window_short 且 (近short笔全亏 或 近long笔胜率<wear_win_rate_max) 且亏损> wear_min_loss_pct
        #   规则①—沉默型: 年均信号 < silent_annual_signals（新品种上市不满2年跳过）
        if len(self) % 5 == 0 and len(self) > 2:  # 每周打印一次，避免刷屏
            has_data = any(
                self._signal_count.get(code, 0) > 0 or
                len([t for t in self._my_trades if t["symbol"] == code]) > 0
                for code in self.params.symbols
            )
            if has_data:
                logger.info("[健康] %12s %5s %5s %5s %8s %5s  %s",
                            "品种", "信号", "入场", "转化率", "近4笔胜率", "连亏", "退化")
                for code in sorted(self.params.symbols):
                    sig = self._signal_count.get(code, 0)
                    ent = self._enter_count.get(code, 0)
                    conv = f"{ent/sig*100:.0f}%" if sig > 0 else "-"
                    code_trades = [t for t in self._my_trades if t["symbol"] == code]
                    recent = code_trades[-4:]
                    wins = sum(1 for t in recent if t["was_win"])
                    recent_wr = f"{wins}/{len(recent)}={wins/len(recent)*100:.0f}%" if recent else "-"
                    cl = self._consecutive_losses.get(code, 0)
                    degraded = self._degraded_symbols.get(code, "")
                    logger.info("[健康] %12s %5d %5d %5s %8s %5d  %s",
                                code, sig, ent, conv, recent_wr, cl, degraded)

    # ════════════════════════════════════════════════════════
    #  入场
    # ════════════════════════════════════════════════════════

    def _should_enter_short(self, code: str, si: dict, idx: int, close: float, n: float) -> bool:
        """检查是否触发空头入场信号。仅对 shortable_symbols 返回 True。

        附加条件：SMA20 < SMA60（中期趋势向下）才允许做空。
        （注意：此函数当前未被调用，short 检测在 _check_entry 中内联实现）
        """
        if code not in self.params.shortable_symbols:
            return False
        dc_low = si.get("entry_low_20")
        if dc_low is None:
            return False
        entry_low = dc_low.iloc[idx]
        if not (pd.notna(entry_low) and close < entry_low):
            return False
        # SMA20 < SMA60 趋势方向过滤
        sma20 = si.get("sma_20")
        sma60 = si.get("sma_60")
        if sma20 is not None and sma60 is not None:
            s20 = sma20.iloc[idx]
            s60 = sma60.iloc[idx]
            if pd.notna(s20) and pd.notna(s60) and s20 > s60:
                return False  # 中期趋势向上，不做空
        return True

    def _check_entry(self, code: str, data: bt.feeds.PandasData):
        """检查并执行入场信号。"""
        # ── 按品种暂停检查 ──
        paused = self._paused_until.get(code)
        if paused is not None:
            self._pause_reject_count[code] = self._pause_reject_count.get(code, 0) + 1
            return

        idx = self._next_idx(code)
        si = self._signals[code]
        close = data.close[0]
        n = si["n"].iloc[idx]

        if pd.isna(n) or n <= 0:
            return

        # ── 判断方向（多头） ──
        entry_source = None  # "breakout" | "ma5_golden"

        if self.params.entry_mode == "dual":
            # 双模式：A) 20日高点突破  OR  B) MA10>MA20 且 close>MA10
            entry_high = si["entry_high_20"].iloc[idx]
            is_long_a = pd.notna(entry_high) and close > entry_high

            ma10 = si.get("ma10")
            ma20 = si.get("sma_20")
            is_long_b = False
            if ma10 is not None and ma20 is not None and idx >= 20:
                m10 = ma10.iloc[idx]
                m20 = ma20.iloc[idx]
                if not pd.isna(m10) and not pd.isna(m20):
                    is_long_b = m10 > m20 and close > m10

            if is_long_a:
                entry_source = "breakout"
                is_long = True
            elif is_long_b:
                entry_source = "ma10_golden"
                is_long = True
            else:
                is_long = False
        else:
            # 标准模式：20日高点突破
            entry_high = si["entry_high_20"].iloc[idx]
            is_long = pd.notna(entry_high) and close > entry_high
            if is_long:
                entry_source = "breakout"
        entry_low_20 = si.get("entry_low_20")
        is_short = False
        if entry_low_20 is not None and code in self.params.shortable_symbols:
            el = entry_low_20.iloc[idx]
            if pd.notna(el) and close < el:
                is_short = True
        if not is_long and not is_short:
            return

        # ── 突破信号计数 ──
        self._signal_count[code] = self._signal_count.get(code, 0) + 1

        # ── 55日过滤（模式 B，多头+空头对称） ──
        if self.params.use_55_filter:
            if is_long:
                filter_high = si["entry_high_55"].iloc[idx]
                if pd.isna(filter_high) or close <= filter_high:
                    return
            elif is_short:
                filter_low = si["entry_low_55"].iloc[idx]
                if pd.isna(filter_low) or close >= filter_low:
                    return

        # ── 市场状态门控：choppy 市不开新仓 ──
        if self.params.use_regime_filter:
            regime = self._regimes.get(code)
            if regime is not None and regime.state == "choppy":
                logger.debug("[入场] %s choppy 状态 (score=%.3f)，跳过入场", code, regime.score)
                return

        # ── 趋势持续时间门控：趋势太短不进场 ──
        if self.params.use_trend_duration_filter:
            td = si["trend_duration_median"].iloc[idx]
            if not pd.isna(td) and td < self.params.trend_duration_min_days:
                logger.debug("[入场] %s 趋势中位数 %.1fd < %dd，跳过入场",
                             code, td, self.params.trend_duration_min_days)
                return

        # ── Hurst 门控：H < 阈值 → 均值回归，不开仓 ──
        if self.params.use_hurst_filter:
            hurst_val = si["hurst_252"].iloc[idx]
            if not pd.isna(hurst_val) and hurst_val < self.params.hurst_min:
                logger.debug("[入场] %s Hurst=%.3f < %.2f，均值回归跳过入场",
                             code, hurst_val, self.params.hurst_min)
                return

        # ── RSI/布林带过滤：RSI超买且触及布林带上轨→跳过做多 ──
        if self.params.use_rsi_filter and is_long:
            rsi_val = si["rsi_14"].iloc[idx]
            bb_upper = si["bb_upper_20"].iloc[idx]
            if pd.notna(rsi_val) and pd.notna(bb_upper):
                if rsi_val > self.params.rsi_overbought and close > bb_upper:
                    logger.debug("[入场] %s RSI=%.0f>%d 且触及布林带上轨=%.2f，跳过过度延伸突破",
                                 code, rsi_val, self.params.rsi_overbought, bb_upper)
                    return

        # ── S13：ATR 百分位过滤（高波动期不进场） ──
        if self.params.use_atr_pct_filter:
            n_series = si.get("n_series")
            if n_series is not None and idx >= 252:
                n_window = n_series.iloc[max(0, idx-252):idx+1].values
                n_min, n_max = np.nanmin(n_window), np.nanmax(n_window)
                if n_max > n_min:
                    n_pct = (n - n_min) / (n_max - n_min)
                    if n_pct > self.params.atr_pct_threshold:
                        logger.debug("[入场] %s ATR百分位=%.3f > %.2f，高波动跳过",
                                     code, n_pct, self.params.atr_pct_threshold)
                        return

        # ── 盈利过滤器（期货模式禁用） ──
        if self.params.use_signal_filter and not self.params.futures_mode:
            ok, reason = self._filter.check_entry(code, self._positions.has_position(code))
            if not ok:
                self._filter_reject_count[code] = self._filter_reject_count.get(code, 0) + 1
                logger.debug("[入场] %s 被过滤器拒绝: %s", code, reason)
                return

        # ── 投票式信号确认（成交量 / K线 / 近期胜率） ──
        if self.params.min_confirmations > 0 and not self.params.futures_mode:
            confirmations = []

            # ⑤ 成交量确认
            if self.params.vol_threshold > 0:
                # 取近 21 个 bar 的 volume 序列（用 idx 定位当前 bar，避免 array[-N:] 偷看未来）
                vol_count = min(21, idx + 1)
                vol_series = pd.Series(data.volume.array[idx - vol_count + 1 : idx + 1])
                vol_pass = volume_confirmation(
                    data.volume[0], vol_series,
                    threshold=self.params.vol_threshold,
                )
                if vol_pass:
                    confirmations.append("vol")
                else:
                    logger.debug("[确认] %s 成交量未达标 (%.1f/%.1f)",
                                 code,
                                 data.volume[0] / vol_series.iloc[:-1].mean()
                                 if len(vol_series) > 1 else 0,
                                 self.params.vol_threshold)

            # ④ K 线形态确认
            if self.params.kline_min_body > 0:
                kline_pass = breakout_quality(
                    data.open[0], data.high[0], data.low[0], data.close[0],
                    is_long=is_long,
                    min_body_ratio=self.params.kline_min_body,
                )
                if kline_pass:
                    confirmations.append("kline")
                else:
                    body = abs(data.close[0] - data.open[0])
                    cr = data.high[0] - data.low[0]
                    body_pct = body / cr * 100 if cr > 0 else 0
                    logger.debug("[确认] %s K线未达标 (实体%.0f%% %s)",
                                 code, body_pct,
                                 "十字星" if body_pct < self.params.kline_min_body * 100 else "位置不对")

            # ③ 近期胜率（替代原 P2 累计亏损金额）
            if self.params.p2_mode == "batting_avg":
                code_trades = [t for t in self._my_trades if t["symbol"] == code]
                win_size = self.params.p2_batting_window
                batting_pass = recent_batting_avg(
                    code_trades,
                    window=win_size,
                    max_loss_ratio=self.params.p2_loss_ratio,
                )
                if batting_pass:
                    confirmations.append("batting")
                else:
                    self._loss_lockout_count[code] = self._loss_lockout_count.get(code, 0) + 1
                    logger.warning("[确认] %s 近%d笔亏损占比 ≥ %.0f%%，暂停新开仓",
                                   code, win_size, self.params.p2_loss_ratio * 100)

            # 汇总投票
            if len(confirmations) < self.params.min_confirmations:
                logger.debug("[入场] %s 信号确认不足 (%d/%d): %s",
                             code, len(confirmations),
                             self.params.min_confirmations, confirmations)
                return

        # ── S4: α 融合风险权重 ──
        if self._alpha_risk_pcts is not None:
            i = self.params.symbols.index(code)
            base_risk = float(self._alpha_risk_pcts[i])
        else:
            base_risk = self.params.risk_per_unit

        # ── P1: 渐进式集中度熔断 ──
        n_total = len(self.params.symbols)
        pos_count = self._positions.count
        if n_total >= 7:
            fade_table = {0: 1.0, 1: 1.0, 2: 1.0, 3: 1.0, 4: 0.8, 5: 0.6, 6: 0.5}
        elif n_total >= 6:
            fade_table = {0: 1.0, 1: 1.0, 2: 1.0, 3: 0.85, 4: 0.7, 5: 0.6, 6: 0.5}
        else:
            fade_table = {0: 1.0, 1: 1.0, 2: 1.0, 3: 0.8, 4: 0.6}
        fade = fade_table.get(pos_count, 0.5)
        risk = base_risk * fade
        if fade < 1.0:
            logger.debug("[入场] %s 仓位集中%d，风险降为 %.2f%% (原 %.2f%%)",
                         code, pos_count, risk * 100, base_risk * 100)

        equity = self._equity()
        price = data.close[0]
        if not np.isfinite(risk) or risk <= 0:
            risk = self.params.risk_per_unit
        mu = self.params.min_unit if hasattr(self.params, 'min_unit') else 100
        ml = self.params.multipliers.get(code, 1)
        # B1修复: sizing 分母必须用配置的止损倍数（1.5N），此前漏传导致
        # 回测每单位真实风险仅 0.75%，与 daily_signal.py 的 1% 口径差 33%。
        stop_mult = float(self.params.turtle_params.get("stop_atr_multiple", 2.0))
        shares = calc_position_size(equity, n, price, risk, stop_mult=stop_mult,
                                    min_unit=mu, multiplier=ml)
        if shares == 0:
            return
        # P0: 校验单品种风险敞口 ≤ single_max_risk
        per_share_risk = stop_mult * n
        requested_risk = shares * per_share_risk
        # 已有该品种的敞口
        existing_risk = 0.0
        pos = self._positions.get(code)
        if pos is not None:
            existing_risk = pos.total_shares * stop_mult * pos.n_at_entry
        total_symbol_risk_pct = (existing_risk + requested_risk) / equity if equity > 0 else 0
        if total_symbol_risk_pct > self.params.single_max_risk:
            max_new = equity * self.params.single_max_risk - existing_risk
            adjusted = int(max_new / per_share_risk / 100) * 100
            if adjusted <= 0:
                logger.debug("[入场] %s 单品种风险敞口已达 %.0f%% (%.2f%%)",
                             code, self.params.single_max_risk * 100, total_symbol_risk_pct * 100)
                return
            shares = adjusted
        # P0: 校验全账户风险敞口 ≤ 15% (max_total_risk=0.15)
        total_existing_risk = 0.0
        for existing_pos in self._positions.all_positions():
            total_existing_risk += existing_pos.total_shares * stop_mult * existing_pos.n_at_entry
        total_new_risk_pct = (total_existing_risk + shares * per_share_risk) / equity if equity > 0 else 0
        if total_new_risk_pct > self.params.max_portfolio_risk:
            max_new = equity * self.params.max_portfolio_risk - total_existing_risk
            adjusted = int(max_new / per_share_risk / 100) * 100
            if adjusted <= 0:
                logger.debug("[入场] %s 全账户风险敞口已达 %.0f%% (%.2f%%)",
                             code, self.params.max_portfolio_risk * 100, total_new_risk_pct * 100)
                return
            shares = adjusted

        # ── T+1 约束：当日已买入的同品种不可再买 ──
        if code in self.params.t_plus_one_symbols and self._buy_today.get(code, False):
            return

        # ── 执行入场（多头或空头） ──
        dt = data.datetime.date(0)
        direction = "long" if is_long else "short"
        # _checksubmit=False：跳过提交时的跨订单伪现金检查（该检查会把同 bar
        # 先前订单扣负的 cash 连坐到后续卖单），开盘按真实现金逐单独立执行
        if is_long:
            order = self.buy(data=data, size=shares, _checksubmit=False)
            action = "买入"
        else:
            order = self.sell(data=data, size=shares, _checksubmit=False)
            action = "卖出"
        # 记账不再内联：持仓在 notify_order 收到 Completed 后由 _apply_fill 创建
        # （修复幽灵持仓 bug：被 broker 拒单的订单不再产生持仓）
        self._record_order_intent(
            order, code, "entry", direction, dt, price, shares,
            system="filtered" if self.params.use_55_filter else "primary",
            n_at_entry=n,
            stop_loss=calc_fixed_stop(price, n, 2.0, direction) if direction == "short" else 0.0,
            entry_mode=entry_source or "breakout",
        )
        if code in self.params.t_plus_one_symbols:
            self._buy_today[code] = True

        logger.info("[入场] %s → %s %d 股 @ %.4f (N=%.4f %s)",
                    code, action, shares, price, n, direction)

    # ════════════════════════════════════════════════════════════
    #  退出（10 日反向突破，唯一退出规则）
    # ════════════════════════════════════════════════════════════

    def _should_exit(self, code: str, data: bt.feeds.PandasData, pos: Position) -> str:
        """判断退出类型：'full'（清仓）/ 'half'（减半）/ 'none'（不退出）。

        full — 10日低点突破（low < stop_low_10）或 MA20 止损；
        half — 利润保护：浮盈≥1N 且价格从持仓期最高点回撤2N。
        """
        idx = self._next_idx(code)
        si = self._signals[code]
        high = data.high[0]
        low = data.low[0]
        n = si["n"].iloc[idx]

        if pd.isna(n) or n <= 0:
            return "none"

        # ── T+1 约束 ──
        if code in self.params.t_plus_one_symbols and self._buy_today.get(code, False):
            return "none"

        if pos.direction == "short":
            # 10日向上突破退出（唯一退出规则）
            stop_high = si["stop_high_10"].iloc[idx]
            if not pd.isna(stop_high) and high >= stop_high:
                return "full"
            return "none"
        else:
            ep = getattr(pos, "entry_mode", "breakout")
            if ep == "ma10_golden":
                # B 入场：仅 MA20 止损，不走 10 日低点
                ma20 = si.get("sma_20")
                if ma20 is not None and not pd.isna(ma20.iloc[idx]):
                    c = data.close[0]
                    if pos.direction == "long":
                        if c < ma20.iloc[idx]:
                            return "full"
                    else:
                        if c > ma20.iloc[idx]:
                            return "full"
                return "none"
            else:
                # A 入场 (breakout)：利润保护

                # ── 固定退出：10日低点突破 ──
                stop_low = si["stop_low_10"].iloc[idx]

                # ── 最终清仓：low < 10日低点（严格小于） ──
                if not pd.isna(stop_low) and low < stop_low:
                    return "full"

                # ── 利润保护：浮盈≥19N 且 回撤2N（状态机：一旦激活永久保持） 不用20N原因：全部 10 次利润保护中，激活和减半发生在同一根K线──
                if not pos.half_closed:
                    # 首次激活检查（用持仓期最高价判断，不用 close）
                    if not pos.protection_activated:
                        peak_profit_n = (pos.high_since_entry - pos.entry_price) / pos.n_at_entry
                        if peak_profit_n >= 19.0:
                            pos.protection_activated = True
                            logger.info("[利润保护] %s 激活 (最高=%.4f 入场=%.4f N0=%.4f 浮盈=%.1fN)",
                                        code, pos.high_since_entry, pos.entry_price,
                                        pos.n_at_entry, peak_profit_n)

                    # 已激活 → 永久检查 2N 回撤
                    if pos.protection_activated:
                        half_trigger = max(
                            pos.entry_price,
                            pos.high_since_entry - 2.0 * pos.n_at_entry
                        )
                        if low <= half_trigger:
                            return "half"

                return "none"

    # ════════════════════════════════════════════════════════
    #  退出（执行）
    # ════════════════════════════════════════════════════════

    def _execute_exit(self, code: str, data: bt.feeds.PandasData, pos: Position):
        """执行平仓：只下单 + 记录意图；记账（关仓/SignalFilter/连亏/交易记录）
        在 notify_order 收到 Completed 后由 _apply_fill 执行（修复幽灵持仓 bug）。"""
        dt = data.datetime.date(0)
        price = data.close[0]

        order = self.close(data=data, _checksubmit=False)
        # close() 在 broker 无持仓(如入场被拒)时返回 None，跳过成交记录
        if order is not None:
            self._record_order_intent(order, code, "exit", pos.direction, dt, price, pos.total_shares)

    # ════════════════════════════════════════════════════════
    #  退出（半仓 — 利润保护）
    # ════════════════════════════════════════════════════════

    def _execute_half_exit(self, code: str, data: bt.feeds.PandasData, pos: Position):
        """利润保护：平掉一半仓位，锁定半数利润（不关闭持仓）。
        只下单 + 记录意图；减半记账与事件在 notify_order 收到 Completed 后由 _apply_fill 执行。"""
        half_shares = pos.total_shares // 2
        if half_shares <= 0:
            return

        dt = data.datetime.date(0)
        price = data.close[0]
        order = self.sell(data=data, size=half_shares, _checksubmit=False)
        self._record_order_intent(order, code, "half_exit", pos.direction, dt, price, half_shares)

        logger.info("[利润保护] %s → 减半 %d 股 @ %.4f",
                    code, half_shares, price)

    # ════════════════════════════════════════════════════════
    #  加仓
    # ════════════════════════════════════════════════════════

    def _check_pyramid(self, code: str, data: bt.feeds.PandasData, pos: Position):
        """检查并执行加仓。"""
        if pos.units >= self._positions._max_units:
            return

        idx = self._next_idx(code)
        si = self._signals[code]
        high = data.high[0]
        low = data.low[0]
        n = si["n"].iloc[idx]

        if pd.isna(n) or n <= 0:
            return

        can_add, trigger = pyramid_add(
            pos.units, self._positions._max_units, pos.base_price, pos.n_at_entry,
            step=self.params.pyramid_step, direction=pos.direction,
        )
        if not can_add:
            return

        # 空头：价格下跌触发加仓；多头：价格上涨触发加仓
        if pos.direction == "short":
            if low > trigger:
                return
        else:
            if high < trigger:
                return

        # T+1 约束：标记当日已买（不影响 T+0 品种）
        if code in self.params.t_plus_one_symbols:
            self._buy_today[code] = True

        # 金字塔递减：后续单位按比例缩小
        shares = pos.shares_per_unit
        if self.params.pyramid_ratios is not None and pos.units < len(self.params.pyramid_ratios):
            shares = int(pos.shares_per_unit * self.params.pyramid_ratios[pos.units])
        # 确保最小交易单位
        if shares < self.params.min_unit:
            shares = self.params.min_unit
        if pos.direction == "short":
            order = self.sell(data=data, size=shares, _checksubmit=False)
        else:
            order = self.buy(data=data, size=shares, _checksubmit=False)
        self._record_order_intent(order, code, "add", pos.direction,
                                  data.datetime.date(0), data.close[0], shares)

        # 加仓记账不在内联执行：units 在 notify_order 收到 Completed 后由 _apply_fill 更新
        # （修复幽灵持仓 bug：被 Margin 拒单的加仓不再膨胀 total_shares）
        direction_label = "做空加仓" if pos.direction == "short" else "加仓"
        logger.info("[%s] %s → +%d 股 @ %.4f now %d units SL=%.4f",
                    direction_label, code, shares, trigger, pos.units + 1, pos.stop_loss)

    # ════════════════════════════════════════════════════════
    #  风控暂停
    # ════════════════════════════════════════════════════════

    def _check_5day_drawdown(self):
        """5日滚动最大回撤监控，超阈值暂停所有品种交易。"""
        today = self.datas[0].datetime.date(0)
        equity = self._equity()
        self._equity_history.append((today, equity))
        if len(self._equity_history) > 6:
            self._equity_history.pop(0)
        if len(self._equity_history) < 5:
            return
        peak = max(e for _, e in self._equity_history)
        if peak <= 0:
            return
        drawdown = (peak - equity) / peak
        if drawdown >= self.params.max_5day_drawdown_pct:
            pause_days = 5  # 全局熔断暂停 5 天
            for code in self.params.symbols:
                self._paused_until[code] = today + timedelta(days=pause_days)
            logger.debug("[风控] 5日回撤 %.1f%% ≥ %.0f%%，全部品种暂停 %d 天",
                           drawdown * 100, self.params.max_5day_drawdown_pct * 100, pause_days)

    def _enter_pause(self, code: str, reason: str):
        """按品种进入交易暂停状态。"""
        pause_days = self.params.pause_days
        current = self.datas[0].datetime.date(0)
        self._paused_until[code] = current + timedelta(days=pause_days)
        self._consecutive_losses[code] = 0
        logger.debug("[风控] %s 暂停交易 %d 天（至 %s）: %s",
                       code, pause_days, self._paused_until[code], reason)

    # ════════════════════════════════════════════════════════
    #  Phase 0: 黄金参照导出（notify_order）
    # ════════════════════════════════════════════════════════

    def _record_order_intent(self, order, code: str, action: str, direction: str,
                             signal_date, signal_close: float, requested_shares: int,
                             *, system=None, n_at_entry=None, stop_loss=None,
                             entry_mode=None):
        """记录订单的信号意图，供 notify_order 匹配成交价/成交日/状态。

        action ∈ {"entry", "exit", "add", "half_exit"}；
        signal_close = 信号日(bar T) close，即决策锚。
        entry 专属字段（system/n_at_entry/stop_loss/entry_mode）供 _apply_fill
        在成交确认时回填 _positions.open——决策锚信息 broker 成交事件里拿不到。
        """
        if order is None:
            return
        # 用 __dict__ 直接访问，兼容测试中 __new__ 绕过 __init__ 的场景
        intents = self.__dict__.get("_order_intents")
        if intents is None:
            intents = {}
            self.__dict__["_order_intents"] = intents
        intents[order.ref] = {
            "symbol": code,
            "action": action,
            "direction": direction,
            "signal_date": signal_date,        # date 对象（bar T）
            "signal_close": signal_close,       # 决策锚（bar T close）
            "requested_shares": requested_shares,
            "system": system,
            "n_at_entry": n_at_entry,
            "stop_loss": stop_loss,
            "entry_mode": entry_mode,
        }

    def notify_order(self, order):
        """Phase 0: 记录每笔订单的成交价/成交日/状态，导出 golden 参照。

        关键口径（坑1）：回测无价格层滑点（未 set_slippage），order.executed.price
        = T+1 open 裸成交价；commission+slippage 作为现金层百分比(0.00115)单独扣。
        """
        if order.status in [order.Submitted, order.Accepted]:
            return
        intent = self.__dict__.get("_order_intents", {}).get(order.ref)
        if intent is None:
            return
        exec_data = order.executed
        exec_dt = ""
        if exec_data.dt:
            dt_val = exec_data.dt
            exec_dt = (bt.num2date(dt_val).date().isoformat()
                       if isinstance(dt_val, float)
                       else dt_val.date().isoformat())
        exec_price = float(exec_data.price) if exec_data.price else None
        exec_size = int(exec_data.size) if exec_data.size else 0
        fill_log = self.__dict__.get("_fill_log")
        if fill_log is None:
            fill_log = []
            self.__dict__["_fill_log"] = fill_log
        fill_log.append({
            "symbol": intent["symbol"],
            "action": intent["action"],
            "direction": intent["direction"],
            "signal_date": intent["signal_date"].isoformat(),
            "fill_date": exec_dt,
            "signal_close": round(float(intent["signal_close"]), 4),
            "fill_price": round(exec_price, 4) if exec_price is not None else None,
            "shares_requested": int(intent["requested_shares"]),
            "shares_executed": exec_size,
            "order_status": order.getstatusname(),
        })

        # ── 修复幽灵持仓：仅在 broker 确认成交(Completed)后记账 ──
        # Margin/Rejected/Canceled 不产生持仓（此前 next() 内联记账导致虚增）
        if order.status == order.Completed:
            if exec_price is None:
                exec_price = intent["signal_close"]  # 防御（Completed 订单不应发生）
            self._apply_fill(intent, exec_price, exec_size)

    def _apply_fill(self, intent: dict, exec_price: float, exec_size: int):
        """broker 确认成交后按意图记账（决策链与持仓的唯一更新入口）。

        价格双轨（execution_semantics.md §3）：entry_price/exit_price 一律用决策锚
        （intent["signal_close"]，信号日 T close）；exec_price 仅用于 high_since_entry
        种子，绝不进入 PnL/决策计算。was_win = 锚-锚 gross > 0（C1 规范）。
        """
        code = intent["symbol"]
        action = intent["action"]
        shares = abs(exec_size)                 # 卖出单 exec size 为负
        if shares <= 0:
            return

        if action == "entry":
            if self._positions.has_position(code):
                logger.warning("[记账] %s 已有持仓，忽略重复 entry 成交", code)
                return
            pos = self._positions.open(
                code,
                system=intent.get("system") or "primary",
                direction=intent["direction"],
                entry_date=intent["signal_date"],   # 决策锚日（bar T）
                entry_price=intent["signal_close"], # 决策锚价（bar T close），非成交价
                shares=shares,                      # 真实成交股数
                n_at_entry=intent.get("n_at_entry") or 0.0,
                stop_loss=intent.get("stop_loss") or 0.0,
                entry_mode=intent.get("entry_mode") or "breakout",
            )
            # 未决项#3 对齐 daily：种子 = max(锚, 成交价)；fill 日 next() 的
            # high_since_entry 更新会再取 max 当日 high → 两侧一致
            pos.high_since_entry = max(intent["signal_close"], exec_price)
            self._enter_count[code] = self._enter_count.get(code, 0) + 1

        elif action == "add":
            pos = self._positions.get(code)
            if pos is None:
                logger.warning("[记账] %s 无持仓，忽略 add 成交", code)
                return
            # 加仓后止损线不变（退出由10日高低点决定）
            self._positions.add_unit(code, pos.stop_loss)

        elif action == "exit":
            pos = self._positions.get(code)
            if pos is None:
                logger.warning("[记账] %s 无持仓，忽略 exit 成交", code)
                return
            exit_anchor = intent["signal_close"]
            if pos.direction == "short":
                pnl = (pos.entry_price - exit_anchor) * pos.total_shares
            else:
                pnl = (exit_anchor - pos.entry_price) * pos.total_shares
            was_win = pnl > 0
            self._positions.close(code)

            # 更新过滤器
            self._filter.record_result(code, was_win)

            # 更新风控状态（按品种）
            self._trade_count += 1
            cl = self._consecutive_losses.get(code, 0)
            if not was_win:
                cl += 1
                self._consecutive_losses[code] = cl
                # 连续亏损暂停（仅该品种）
                if cl >= self.params.max_consecutive_losses:
                    self._enter_pause(code, f"{code} 连续亏损 {cl} 次")
            else:
                self._consecutive_losses[code] = 0

            # 记录交易
            self._my_trades.append({
                "symbol": code,
                "direction": pos.direction,
                "entry_date": pos.entry_date.isoformat() if pos.entry_date else "",
                "exit_date": intent["signal_date"].isoformat(),
                "entry_price": pos.entry_price,
                "exit_price": exit_anchor,
                "units": pos.units,
                "shares": pos.total_shares,
                "pnl": round(pnl, 2),
                "was_win": was_win,
                "holding_days": pos.holding_days,
                "account_cash": round(self.broker.getcash(), 2),
            })
            logger.info("[退出] %s → 卖出 %d 股 @ %.4f PnL=%.2f %s",
                        code, pos.total_shares, exit_anchor, pnl,
                        "盈利" if was_win else "亏损")

        elif action == "half_exit":
            pos = self._positions.get(code)
            if pos is None:
                logger.warning("[记账] %s 无持仓，忽略 half_exit 成交", code)
                return
            exit_anchor = intent["signal_close"]
            pnl = (exit_anchor - pos.entry_price) * shares   # 仅多头触发
            self._positions.reduce_shares(code, shares)

            # 记录半仓事件（不更新 SignalFilter，不算完整交易）
            half_exit_events = self.__dict__.get("_half_exit_events")
            if half_exit_events is None:
                half_exit_events = []
                self.__dict__["_half_exit_events"] = half_exit_events
            half_exit_events.append({
                "symbol": code,
                "direction": pos.direction,
                "entry_date": pos.entry_date.isoformat() if pos.entry_date else "",
                "exit_date": intent["signal_date"].isoformat(),
                "exit_type": "half_profit_protection",
                "entry_price": pos.entry_price,
                "exit_price": exit_anchor,
                "shares_exited": shares,
                "shares_remaining": pos.total_shares,   # reduce_shares 之后读
                "pnl": round(pnl, 2),
                "was_win": pnl > 0,
                "holding_days": pos.holding_days,
                "account_cash": round(self.broker.getcash(), 2),
            })
            logger.info("[利润保护] %s → 减半 %d 股 @ %.4f PnL=%.2f",
                        code, shares, exit_anchor, pnl)

    # ════════════════════════════════════════════════════════
    #  stop() — 回测结束输出
    # ════════════════════════════════════════════════════════

    def stop(self):
        """回测结束输出交易统计及品种级明细。"""
        total_trades = len(self._my_trades)
        wins = sum(1 for t in self._my_trades if t["was_win"])
        losses = total_trades - wins
        win_rate = wins / total_trades if total_trades > 0 else 0
        total_pnl = sum(t["pnl"] for t in self._my_trades)

        logger.info("=" * 50)
        logger.info("回测结束 — 交易统计")
        logger.info("总交易次数: %d", total_trades)
        logger.info("盈利次数: %d / 亏损次数: %d", wins, losses)
        logger.info("胜率: %.2f%%", win_rate * 100)
        logger.info("总盈亏: %.2f", total_pnl)
        logger.info("最终净值: %.2f", self._equity())
        logger.info("=" * 50)

        # ── 品种级 × 多空分项明细 ──
        logger.info("")
        logger.info("品种级盈亏明细")
        logger.info("%16s %6s %5s %10s %10s %10s %6s",
                     "品种", "方向", "次数", "盈利", "亏损", "净盈亏", "胜率")
        logger.info("-" * 70)
        for code in sorted(set(t["symbol"] for t in self._my_trades)):
            for direction in ("long", "short"):
                trades = [t for t in self._my_trades if t["symbol"] == code and t["direction"] == direction]
                if not trades:
                    continue
                cnt = len(trades)
                total = sum(t["pnl"] for t in trades)
                profit = sum(t["pnl"] for t in trades if t["pnl"] > 0)
                loss = sum(t["pnl"] for t in trades if t["pnl"] < 0)
                dir_wins = sum(1 for t in trades if t["was_win"])
                dir_win_rate = dir_wins / cnt * 100 if cnt > 0 else 0.0
                dir_label = "多头" if direction == "long" else "空头"
                logger.info("%16s %6s %5d %10.0f %10.0f %10.0f %5.1f%%",
                            code, dir_label, cnt, profit, loss, total, dir_win_rate)
        logger.info("-" * 70)

        # ── 利润保护半仓事件汇总 ──
        if self._half_exit_events:
            logger.info("")
            logger.info("利润保护减半事件 (%d 次)", len(self._half_exit_events))
            logger.info("%16s %12s %12s %10s %10s",
                         "品种", "入场价", "减半价", "已实现PnL", "剩余股数")
            logger.info("-" * 70)
            half_total_pnl = 0.0
            for ev in self._half_exit_events:
                logger.info("%16s %12.4f %12.4f %10.0f %10d",
                            ev["symbol"], ev["entry_price"], ev["exit_price"],
                            ev["pnl"], ev.get("shares_remaining", 0))
                half_total_pnl += ev["pnl"]
            logger.info("%16s %12s %12s %10.0f", "", "", "合计", half_total_pnl)
            logger.info("-" * 70)

        # ── 调试计数器输出 ──
        logger.info("")
        logger.info("=" * 50)
        logger.info("入场拦截统计（按品种）")
        logger.info("%16s %7s %7s %7s %7s %7s",
                     "品种", "突破信号", "Filter拒", "暂停拒",
                     "爆仓封禁", "实际入场")
        logger.info("-" * 60)
        for code in sorted(self.params.symbols):
            sig = self._signal_count.get(code, 0)
            fil = self._filter_reject_count.get(code, 0)
            pau = self._pause_reject_count.get(code, 0)
            loc = self._loss_lockout_count.get(code, 0)
            ent = self._enter_count.get(code, 0)
            logger.info("%16s %7d %7d %7d %7d %7d",
                        code, sig, fil, pau, loc, ent)
        logger.info("-" * 60)
        sig_t = sum(self._signal_count.values())
        fil_t = sum(self._filter_reject_count.values())
        pau_t = sum(self._pause_reject_count.values())
        loc_t = sum(self._loss_lockout_count.values())
        ent_t = sum(self._enter_count.values())
        logger.info("%16s %7d %7d %7d %7d %7d",
                    "合计", sig_t, fil_t, pau_t, loc_t, ent_t)
        logger.info("=" * 50)

        # ── Phase 0: 导出黄金参照（notify_order 成交事件，按成交日排序） ──
        if self.params.golden_output and self._fill_log:
            out_path = Path(self.params.golden_output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            df_fill = pd.DataFrame(self._fill_log).sort_values(
                ["fill_date", "symbol", "action"], kind="stable")
            df_fill.to_csv(out_path, index=False)
            logger.info("[Golden] 导出 %d 条成交事件 → %s", len(df_fill), out_path)

        # 存入实例属性供外部分析器获取
        self._trade_summary = {
            "total_trades": total_trades,
            "wins": wins,
            "losses": losses,
            "win_rate": win_rate,
            "total_pnl": total_pnl,
            "final_value": self._equity(),
            "trades": pd.DataFrame(self._my_trades) if self._my_trades else pd.DataFrame(),
            "half_exits": self._half_exit_events,
            "fills": self._fill_log,   # Phase 0: 成交事件
        }
