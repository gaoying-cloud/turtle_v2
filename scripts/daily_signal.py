#!/usr/bin/env python
"""
海龟 V6.2 每日信号生成器。
每天 16:30 后运行（Tushare 日线数据约 16:00-17:00 更新），
输出次日操作清单。

用法:
    py scripts/daily_signal.py                     # T日16:30 出信号
    py scripts/daily_signal.py --settle ...         # 记录成交价（入场/全平）
    py scripts/daily_signal.py --settle-half ...    # 记录利润保护减半成交价
    py scripts/daily_signal.py --settle-add ...     # 记录加仓成交价
    py scripts/daily_signal.py --status             # 查看持仓

节奏:
    T日 16:30  py scripts/daily_signal.py                  → 看明天要做什么
    T+1日 9:30 按表手动下单，记下实际成交价
    T+1日 16:30 py scripts/daily_signal.py --settle ...    → 结算+出后天表
    (减半日)   py scripts/daily_signal.py --settle-half ...→ 减半结算（不关闭持仓）
    (加仓日)   py scripts/daily_signal.py --settle-add ... → 加仓结算

注意 ── 可选过滤未实现（与回测的差异）:
    以下回测中的可选过滤在 daily_signal.py 中未实现，当前配置均为关闭状态，
    不影响现有行为。若未来在 config 中开启，需同步实现：
      - use_55_filter       （55日过滤）
      - regime_filter       （MarketRegime 碎步市过滤）
      - use_hurst_filter    （Hurst 指数过滤）
      - use_rsi_filter      （RSI/布林带过滤）
      - use_trend_duration_filter  （趋势持续时间过滤）
      - min_confirmations   （投票式信号确认：成交量/K线/近期胜率）
      - entry_mode="dual"   （MA10金叉入场模式 → 对应 MA20 退出模式）
      - shortable_symbols   （空头信号）
    ✅ atr_pct_filter      （ATR百分位入口过滤 — 已实现，从配置读取）
"""

from __future__ import annotations
import sys, json, logging, warnings
from pathlib import Path
from datetime import date, datetime, timedelta
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config_loader import load_config, get_trading_symbols
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
logging.disable(logging.CRITICAL)

from src.turtle_core import TurtleSignals, calc_position_size

# ── 常量 ──
STATE_PATH = ROOT / "data" / "daily_state.json"
DATA_DIR = ROOT / "data" / "etf_daily"
MIN_UNIT = 100

CONFIG = load_config()
INITIAL_CASH = CONFIG["initial_cash"]
TURTLE = CONFIG["turtle"]
MAX_UNITS = TURTLE["max_units"]
RISK_PER_UNIT = TURTLE["risk_per_unit"]
STOP_MULT = float(TURTLE.get("stop_atr_multiple", 2.0))  # V5.16: 从配置读取，对齐策略核心
PYRAMID_STEP = float(TURTLE.get("pyramid_step", 2.0))    # V6.2: 加仓步长(N倍数)，对齐策略默认2.0
COMMISSION = CONFIG["commission_pct"]
SLIPPAGE = CONFIG["slippage_pct"]
ETFS = get_trading_symbols(CONFIG)

# V6.2: 风控阈值，与 config.risk 对齐
RISK = CONFIG.get("risk", {})
SINGLE_MAX_RISK = float(RISK.get("single_max_risk", 0.04))       # 单品种风险上限 4%
MAX_PORTFOLIO_RISK = float(RISK.get("max_portfolio_risk", 0.20)) # 全账户风险上限 20%
MAX_CONSECUTIVE_LOSSES = int(RISK.get("max_consecutive_losses", 8))  # 连续亏损暂停阈值
PAUSE_DAYS = int(RISK.get("pause_days", 5))                          # 暂停天数
MAX_5DAY_DRAWDOWN = float(RISK.get("max_5day_drawdown_pct", 0.10))   # 5日回撤暂停阈值
GLOBAL_PAUSE_DAYS = 5          # S51: 5日回撤全局暂停持续天数（对齐回测硬编码 5）

# S14: 品种权重倍率，与 config.weighting.weight_multipliers 对齐
WEIGHT_MULTIPLIERS = CONFIG.get("weighting", {}).get("weight_multipliers", {})


# ════════════════════════════════════════════════════════════
#  状态管理
# ════════════════════════════════════════════════════════════

def _default_state() -> dict:
    return {
        "schema": "C1",                  # 方案丙: 双价字段拆分 + was_win 锚口径语义
        "equity": INITIAL_CASH,
        "cash": INITIAL_CASH,
        "positions": [],
        "trade_history": [],
        "add_events": [],                # 方案丙: 加仓事件审计（逐笔成交明细）
        "signal_filter": {},
        "consecutive_losses": {},
        "buy_today": {},
        "last_signal_date": "",          # V5.16: 用于跨日清空 buy_today
        "half_exit_events": [],
        "paused_until": {},              # S45: 按品种暂停 {symbol: "YYYY-MM-DD"}
        "equity_5day": [],               # S45: 最近5日权益快照 [{date, equity}]
        "pending_entries": [],           # 拍板1: run() 持久化的待入场决策，供 T+1 settle 消费
    }


def load_state() -> dict:
    if STATE_PATH.exists():
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            s = json.load(f)
        # V5.16: 向后兼容旧 state（无 last_signal_date / shares_per_unit / half_exit_events）
        s.setdefault("last_signal_date", "")
        s.setdefault("half_exit_events", [])
        s.setdefault("paused_until", {})     # S45: 按品种暂停
        s.setdefault("equity_5day", [])      # S45: 5日权益快照
        s.setdefault("schema", "C1")         # 方案丙: 旧 state 无 schema，按 C1 迁移
        s.setdefault("add_events", [])       # 方案丙: 加仓审计
        s.setdefault("pending_entries", [])  # 拍板1: 待入场决策
        for pos in s.get("positions", []):
            if "shares_per_unit" not in pos:
                pos["shares_per_unit"] = pos.get("shares", 0)
            # 方案丙: 旧 state 无 fill_price/avg_cost，回填为 entry_price（历史按锚价成交的近似）
            if "fill_price" not in pos:
                pos["fill_price"] = pos.get("entry_price", 0)
            if "avg_cost" not in pos:
                pos["avg_cost"] = pos.get("fill_price", pos.get("entry_price", 0))
        return s
    s = _default_state()
    save_state(s)
    return s


def save_state(state: dict):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ════════════════════════════════════════════════════════════
#  数据与信号
# ════════════════════════════════════════════════════════════

def get_data_for(symbol: str) -> pd.DataFrame | None:
    """读取本地 parquet 数据."""
    path = DATA_DIR / f"{symbol}.parquet"
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values("date").reset_index(drop=True)


def check_data_freshness() -> date | None:
    """检查 ETF 缓存最新日期，打印新鲜度警告。返回最早的最新日期，或 None 表示无数据。"""
    today = date.today()
    latest_dates = []
    missing_any = False
    for sym in ETFS:
        path = DATA_DIR / f"{sym}.parquet"
        if not path.exists():
            print(f"  [WARN] {sym}: 缓存文件不存在，请先运行 py scripts/pull_data.py")
            missing_any = True
            continue
        try:
            df = pd.read_parquet(path)
            df["date"] = pd.to_datetime(df["date"])
            latest = df["date"].max().date()
            latest_dates.append(latest)
            if latest < today:
                pass
        except Exception as e:
            print(f"  [ERROR] {sym}: 数据文件读取失败 ({e})")
            missing_any = True

    if not latest_dates:
        return None

    common_latest = min(latest_dates)
    weekday = today.weekday()

    if common_latest == today:
        print(f"  [OK] 数据最新: {today}")
    elif common_latest < today and weekday < 5:
        print(f"  [WARN] 缓存最新日期={common_latest}，今日数据尚未更新")
        print(f"         信号基于 {common_latest} 数据生成，数据通常 16:30 后可用")
    else:
        print(f"  [OK] 使用最近交易日数据: {common_latest} (今日{'非交易日' if weekday >= 5 else '数据未更新'})")

    if missing_any:
        print("  [HINT] 运行 py scripts/pull_data.py 补拉缺失数据")
        return None

    return min(latest_dates)


def compute_signals(df: pd.DataFrame) -> dict:
    """用 TurtleSignals 计算信号序列，返回最新一行指标."""
    calcs = TurtleSignals(TURTLE)
    si = calcs.precompute_all(df["high"], df["low"], df["close"])
    last = {}
    for k, s in si.items():
        if isinstance(s, pd.Series):
            v = s.iloc[-1]
            last[k] = None if pd.isna(v) else float(v)
        else:
            last[k] = s

    # ── S17：ATR 百分位（取最新 n 值在近 252 日的分位数）──
    # S51: 窗口 253 根（idx-252 .. idx），对齐回测 _check_entry（turtle_trading.py:630
    # n_series.iloc[max(0, idx-252):idx+1]）；此前 252 根在边界案例与回测差 1 根，
    # 导致 ATR 过滤分叉 → SignalFilter 计数漂移。
    n_series = si.get("n_series")
    if n_series is not None and len(n_series) >= 253:
        n_window = n_series.iloc[-253:].values
        n_min, n_max = np.nanmin(n_window), np.nanmax(n_window)
        if n_max > n_min:
            n_current = last.get("n")
            if n_current is not None:
                # S51: 不 round（回测用全精度比较，round 会在阈值边界引入分叉）
                last["atr_pct_252"] = float((n_current - n_min) / (n_max - n_min))
            else:
                last["atr_pct_252"] = None
        else:
            last["atr_pct_252"] = None
    else:
        last["atr_pct_252"] = None

    return last


# ════════════════════════════════════════════════════════════
#  核心判断
# ════════════════════════════════════════════════════════════

def should_enter(symbol: str, close: float, signals: dict, state: dict) -> bool:
    """入场条件：close > 20日高点，且通过 SignalFilter（对齐 turtle_core.SignalFilter）。

    SignalFilter 规则：
        规则1: 该品种首个信号 → 无条件接受
        规则2: 同品种已持仓 → 拒绝（主流程已处理）
        规则3: 上次同品种交易亏损 → 跳过下一次入场
        规则4: 连续拒绝 ≥ 3 次 → 强制放行
    """
    entry_high = signals.get("entry_high_20")
    if entry_high is None or close <= entry_high:
        return False

    # T+1 约束：当日已买入同品种，不可再入场
    if state.get("buy_today", {}).get(symbol, False):
        return False

    # ── S17：ATR 百分位过滤（高波动期不进场，对齐 strategy._check_entry） ──
    atr_pct = signals.get("atr_pct_252")
    threshold = TURTLE.get("atr_pct_threshold", 0.75)
    if TURTLE.get("atr_pct_filter", True) and atr_pct is not None and atr_pct > threshold:
        logging.getLogger("signal").debug(
            "[入场] %s ATR百分位=%.3f > %.2f，高波动跳过", symbol, atr_pct, threshold)
        return False

    # ── SignalFilter ──
    sf = _get_sf(state, symbol)
    last_was_win = sf.get("last_was_win")

    if last_was_win is None:
        # 规则1：首个信号，无条件接受
        return True

    if last_was_win:
        # 规则3：上次盈利出场 → 接受
        return True

    # 上次亏损出场 → 连续拒绝计数（S51: 先比较后递增，对齐 turtle_core.SignalFilter.check_entry）
    if sf.get("rejections", 0) >= 3:
        # 规则4：连续拒绝 ≥ 3 → 强制放行（不归零计数器）
        # 归零在 record_trade_result 中做（真正成交时）。
        # 若入场因外部原因（现金不足/风险约束）未成交，计数器保持 ≥3，
        # 后续每个信号都强制放行，直到真正成交。
        return True

    sf["rejections"] = sf.get("rejections", 0) + 1
    # 规则3：拒绝本次入场
    return False


def check_exit(symbol: str, low: float, close: float, signals: dict, state: dict, pos: dict) -> str:
    """退出检查：返回 'full'（清仓）/ 'half'（减半）/ 'none'（不退出）。"""
    if state.get("buy_today", {}).get(symbol, False):
        return "none"

    half_closed = pos.get("half_closed", False)
    # 退出线始终用 10 日低点
    stop_period = "stop_low_10"
    stop_low = signals.get(stop_period)
    n_at_entry = pos.get("n_at_entry")
    entry_price = pos.get("entry_price", 0)
    high_since_entry = pos.get("high_since_entry", entry_price or 0)

    # ── 最终清仓：low < 10日低点 ──
    if stop_low is not None and low < stop_low:
        return "full"

    # ── 利润保护减半仓 ──
    if not half_closed and n_at_entry and n_at_entry > 0:

        # ★★★ 修复 Bug 2：增加永久标记，用 high 判断，改门槛为 19N ★★★
        if not pos.get("protection_activated", False):
            peak_profit_n = (high_since_entry - entry_price) / n_at_entry
            if peak_profit_n >= 19.0:  # 这里的 19.0 对应你的神级回测参数.不用20N，因为20N保护利润门槛，会有有好几笔交易都是，激活和减半发生在同一根K线。 会造成比较大的滑点。
                pos["protection_activated"] = True
                print(f"  [信号] {symbol} 利润保护激活 (最高={high_since_entry:.3f}, 浮盈={peak_profit_n:.1f}N)")

        # 一旦激活，永久检查 2N 回撤
        if pos.get("protection_activated", False):
            trigger = max(entry_price, high_since_entry - 2 * n_at_entry)
            if low <= trigger:
                return "half"

    return "none"



def should_add(symbol: str, price: float, pos: dict) -> bool:
    """加仓条件：price >= entry_price + units * PYRAMID_STEP * n_at_entry（对齐策略核心）。

    使用当日最高价(high)判断加仓，与 Backtrader 回测对齐——盘中冲高触及加仓价即触发。
    """
    if pos["units"] >= MAX_UNITS:
        return False
    threshold = pos["entry_price"] + pos["units"] * PYRAMID_STEP * pos["n_at_entry"]
    return price >= threshold


# ════════════════════════════════════════════════════════════
#  仓位计算
# ════════════════════════════════════════════════════════════

def market_equity(state: dict, data_cache: dict | None = None) -> float:
    """账户总权益 = 现金 + 持仓市值。

    data_cache 为 None 时退化为"按持仓成本估值"（settle 早期阶段，
    数据尚未加载）。有 data_cache 时按最新收盘价估值（run() 主流程）。

    方案丙: 成本价是 avg_cost（真实成交的加权平均），而非 entry_price（决策锚）。
    旧 state 无 avg_cost/fill_price 时逐级回退到 entry_price 兼容。
    """
    pos_value = 0.0
    for p in state["positions"]:
        if data_cache and p["code"] in data_cache:
            px = float(data_cache[p["code"]]["close"].iloc[-1])
        else:
            px = float(p.get("avg_cost", p.get("fill_price", p.get("entry_price", 0))))
        pos_value += p["shares"] * px
    return state["cash"] + pos_value


def calc_fade(state: dict) -> float:
    """集中度衰减系数，与 turtle_trading.py 的 fade_table 对齐。"""
    n_pos = len([p for p in state.get("positions", [])])
    n_total = len(ETFS)
    if n_total >= 7:
        tbl = {0: 1.0, 1: 1.0, 2: 1.0, 3: 1.0, 4: 0.8, 5: 0.6, 6: 0.5}
    elif n_total >= 6:
        tbl = {0: 1.0, 1: 1.0, 2: 1.0, 3: 0.85, 4: 0.7, 5: 0.6, 6: 0.5}
    else:
        tbl = {0: 1.0, 1: 1.0, 2: 1.0, 3: 0.8, 4: 0.6}
    return tbl.get(n_pos, 0.5)


def calc_shares(equity: float, n: float, price: float,
                fade: float = 1.0, weight_mult: float = 1.0) -> int:
    """按 equity 计算 1% 风险预算股数（与回测 calc_position_size 同口径，无现金兜底）。

    equity : 账户总权益（sizing 基数，多笔入场共享同一基数）。
    n      : 当前 ATR(N)。
    price  : 入场价（仅用于参数校验，不参与 sizing 公式）。
    fade   : 集中度衰减系数，默认 1.0（无衰减）。
    weight_mult : 品种权重倍率，默认 1.0（无偏置）。从 config.weighting.weight_multipliers 读取。

    S51: 现金约束移除（对齐回测：信号日全量下单，T+1 由 broker 按真实现金执行）；
    整手语义与回测 calc_position_size 一致（raw<1 手时返回 0，不再抬升到 1 手）。
    """
    if n is None or n <= 0 or price is None or price <= 0:
        return 0
    raw = calc_position_size(
        equity=equity,
        n_value=n,
        price=price,
        risk_pct=RISK_PER_UNIT * fade * weight_mult,  # V6.2: 集中度衰减; S14: 权重倍率
        stop_mult=STOP_MULT,
    )
    return max(0, int(raw // MIN_UNIT) * MIN_UNIT)


def _check_risk_limits(
    shares: int, n: float, price: float, equity: float,
    state: dict, sym: str,
) -> int:
    """校验单品种 + 全账户风险上限，超限时缩仓。

    对齐 turtle_trading.py 的 P0 校验（single_max_risk / max_portfolio_risk）。
    返回缩仓后的股数，0 表示完全拒绝。
    """
    if shares <= 0 or n is None or n <= 0:
        return 0
    per_share_risk = STOP_MULT * n
    requested_risk = shares * per_share_risk

    # 已有该品种的风险敞口
    existing_sym_risk = 0.0
    for p in state.get("positions", []):
        if p["code"] == sym:
            existing_sym_risk += p["shares"] * STOP_MULT * p["n_at_entry"]

    # 全账户已有风险敞口
    total_existing_risk = sum(
        p["shares"] * STOP_MULT * p["n_at_entry"]
        for p in state.get("positions", [])
    )

    # ① 单品种风险 ≤ SINGLE_MAX_RISK
    new_sym_risk_pct = (existing_sym_risk + requested_risk) / equity if equity > 0 else 0
    if new_sym_risk_pct > SINGLE_MAX_RISK:
        max_new = equity * SINGLE_MAX_RISK - existing_sym_risk
        adjusted = int(max_new / per_share_risk / MIN_UNIT) * MIN_UNIT
        if adjusted <= 0:
            return 0
        shares = adjusted
        requested_risk = shares * per_share_risk

    # ② 全账户风险 ≤ MAX_PORTFOLIO_RISK
    new_total_risk_pct = (total_existing_risk + requested_risk) / equity if equity > 0 else 0
    if new_total_risk_pct > MAX_PORTFOLIO_RISK:
        max_new = equity * MAX_PORTFOLIO_RISK - total_existing_risk
        adjusted = int(max_new / per_share_risk / MIN_UNIT) * MIN_UNIT
        if adjusted <= 0:
            return 0
        shares = adjusted

    return shares


# ════════════════════════════════════════════════════════════
#  信号过滤
# ════════════════════════════════════════════════════════════

def _get_sf(state: dict, sym: str) -> dict:
    if sym not in state["signal_filter"]:
        state["signal_filter"][sym] = {"rejections": 0, "last_was_win": None}
    return state["signal_filter"][sym]


def record_trade_result(state: dict, sym: str, was_win: bool):
    """记录一笔交易结果，更新 SignalFilter 状态（对齐 turtle_core.SignalFilter.record_result）。

    重置连续拒绝计数；last_was_win 下次入场时用于规则3判断。
    """
    sf = _get_sf(state, sym)
    sf["last_was_win"] = was_win
    sf["rejections"] = 0


# ════════════════════════════════════════════════════════════
#  S45: 暂停逻辑（对齐 turtle_trading.py 的风控机制）
# ════════════════════════════════════════════════════════════

def _is_symbol_paused(state: dict, sym: str, today: date) -> bool:
    """检查品种是否在暂停期内。

    S51: 边界对齐回测 next() 的解除判定（today >= until → 解除），
    即暂停区间为 [today, until) 共 pause_days 天（此前 <= 多暂停 1 天）。
    """
    paused_until = state.get("paused_until", {}).get(sym, "")
    if not paused_until:
        return False
    return today < date.fromisoformat(paused_until)


def _check_5day_drawdown_pause(state: dict, today_equity: float, today: date) -> bool:
    """检查5日滚动回撤是否触发全局暂停。返回 True 表示触发暂停。

    S51: 对齐回测 _check_5day_drawdown（turtle_trading.py:975-993）——触发时对
    全部品种写入 5 个自然日的 paused_until 持续暂停（回测硬编码 5 天），
    而不只是当天暂停；paused_until 由 entry 检查（_is_symbol_paused）消费。
    """
    snapshots = state.get("equity_5day", [])
    if len(snapshots) >= 5:
        # S51: peak 用全部快照（最多 6 条），对齐回测 _equity_history 的 peak 窗口
        peak_5d = max(s["equity"] for s in snapshots)
        if peak_5d > 0:
            dd = (peak_5d - today_equity) / peak_5d
            if dd >= MAX_5DAY_DRAWDOWN:
                from datetime import timedelta
                paused_date = today + timedelta(days=GLOBAL_PAUSE_DAYS)
                state.setdefault("paused_until", {})
                for sym in ETFS:
                    state["paused_until"][sym] = paused_date.isoformat()
                return True
    return False


def _update_equity_snapshot(state: dict, today_str: str, equity: float):
    """更新5日权益快照。

    S51: 保留最多 6 条（对齐回测 _equity_history 的 `len > 6 → pop(0)`），
    peak 窗口与回测一致（此前 5 条导致 5 日回撤触发日差 1 天）。
    """
    snapshots = state.get("equity_5day", [])
    snapshots.append({"date": today_str, "equity": equity})
    if len(snapshots) > 6:
        snapshots = snapshots[-6:]
    state["equity_5day"] = snapshots


def _enter_pause_for_symbol(state: dict, sym: str, today: date):
    """品种触发连续亏损暂停。"""
    from datetime import timedelta
    paused_date = today + timedelta(days=PAUSE_DAYS)
    state.setdefault("paused_until", {})[sym] = paused_date.isoformat()
    print(f"  [风控] {sym} 连续亏损达{MAX_CONSECUTIVE_LOSSES}次，暂停至 {paused_date.isoformat()}")


# ════════════════════════════════════════════════════════════
#  主流程
# ════════════════════════════════════════════════════════════

def _load_data_and_signals(today: date) -> tuple[dict, dict]:
    """加载截至 today 的数据并对齐到公共日期，计算信号。返回 (data_cache, sig_cache)。

    B10修复: 只 ffill 不 bfill（对齐回测 align_to_common_dates，避免未来数据回填到上市前）。
    """
    data_cache = {}
    sig_cache = {}
    raw_dfs = {}
    for sym in ETFS:
        df = get_data_for(sym)
        if df is None or len(df) < 100:
            continue
        df = df[df["date"] <= pd.Timestamp(today)].reset_index(drop=True)
        if len(df) < 100:
            continue
        raw_dfs[sym] = df

    if raw_dfs:
        all_dates = sorted(set.union(*(set(df["date"].dropna()) for df in raw_dfs.values())))
        all_dates = pd.DatetimeIndex(all_dates)
        for sym in ETFS:
            if sym not in raw_dfs:
                continue
            df = raw_dfs[sym].set_index("date").reindex(all_dates)
            df = df.ffill()
            df = df.reset_index().rename(columns={"index": "date"})
            data_cache[sym] = df
            sig_cache[sym] = compute_signals(df)
    return data_cache, sig_cache


def decide(state: dict, data_cache: dict, sig_cache: dict, today: date) -> dict:
    """当日决策核心（纯逻辑：不打印/不读写文件/不取系统时钟）。

    供 run()（实时）与 verify_daily_vs_backtest（逐日重放）复用。
    原地更新 state（持仓 high_since_entry/protection_activated、equity、equity_5day、
    buy_today/last_signal_date、pending_entries、signal_filter rejections）。
    返回 {exit_signals, add_actions, entry_actions, global_paused}。
    """
    today_str = today.isoformat()

    # 跨日清空 buy_today（对齐策略核心 _is_new_day + _buy_today.clear）
    if state.get("last_signal_date", "") != today_str:
        state["buy_today"] = {}
        state["last_signal_date"] = today_str

    sizing_equity = market_equity(state, data_cache)

    # ── 退出检查（仅记录信号，不自动执行）──
    exit_signals = []
    for pos in state["positions"]:
        sym = pos["code"]
        if sym not in data_cache:
            continue
        df = data_cache[sym]
        sig = sig_cache[sym]
        low = df["low"].iloc[-1]
        close = df["close"].iloc[-1]
        # 更新持仓期最高价（利润保护用）
        high_today = df["high"].iloc[-1]
        if high_today > pos.get("high_since_entry", 0):
            pos["high_since_entry"] = high_today
        exit_type = check_exit(sym, low, close, sig, state, pos)
        if exit_type == "full":
            exit_signals.append({
                "code": sym, "type": "full", "shares": pos["shares"],
                "entry_price": pos["entry_price"], "exit_price": float(close),
            })
        elif exit_type == "half":
            exit_signals.append({
                "code": sym, "type": "half", "shares": pos["shares"] // 2,
                "entry_price": pos["entry_price"], "exit_price": float(close),
            })

    # ── 加仓检查（仅记录信号，不修改持仓；S51: 无现金预检，对齐回测信号日全量下单）──
    add_actions = []
    exiting_symbols = {e["code"] for e in exit_signals}
    for pos in state["positions"]:
        sym = pos["code"]
        if sym in exiting_symbols or sym not in data_cache:
            continue
        df = data_cache[sym]
        sig = sig_cache[sym]
        n = sig.get("n")
        if n is None or n <= 0:
            continue
        high = df["high"].iloc[-1]
        close = df["close"].iloc[-1]
        if should_add(sym, high, pos):
            shares = pos.get("shares_per_unit", pos["shares"])
            if shares <= 0:
                continue
            add_actions.append({"symbol": sym, "shares": shares,
                                "units": pos["units"] + 1, "price": close})

    # ── 5日回撤全局暂停检查 ──
    state["equity"] = market_equity(state, data_cache)
    _update_equity_snapshot(state, today_str, state["equity"])
    global_paused = _check_5day_drawdown_pause(state, state["equity"], today)

    # ── 入场检查（暂停期不产生新入场）──
    entry_actions = []
    if not global_paused:
        for sym in ETFS:
            if sym not in data_cache:
                continue
            if any(p["code"] == sym for p in state["positions"]):
                continue
            if _is_symbol_paused(state, sym, today):
                continue
            df = data_cache[sym]
            sig = sig_cache[sym]
            close = df["close"].iloc[-1]
            if should_enter(sym, close, sig, state):
                n = sig.get("n")
                if n is None or n <= 0:
                    continue
                _fade = calc_fade(state)
                _weight_mult = WEIGHT_MULTIPLIERS.get(sym, 1.0)
                shares = calc_shares(sizing_equity, n, close, fade=_fade, weight_mult=_weight_mult)
                if shares <= 0:
                    continue
                shares = _check_risk_limits(shares, n, close, sizing_equity, state, sym)
                if shares <= 0:
                    continue
                pos = {
                    "code": sym, "direction": "long", "entry_date": today_str,
                    "entry_price": float(close),   # 方案丙: 决策锚=信号日 close
                    "fill_price": None, "avg_cost": None,
                    "shares": shares, "shares_per_unit": shares, "units": 1,
                    "n_at_entry": float(n), "trail_high": float(close),
                    "high_since_entry": float(close), "half_closed": False,
                    "protection_activated": False,
                }
                entry_actions.append(pos)

    # ── 拍板1: 持久化待入场决策（供 T+1 settle 消费）──
    state["pending_entries"] = [
        {"code": e["code"], "signal_date": today_str,
         "anchor": e["entry_price"], "n_at_entry": e["n_at_entry"], "shares": e["shares"]}
        for e in entry_actions
    ]

    return {
        "exit_signals": exit_signals,
        "add_actions": add_actions,
        "entry_actions": entry_actions,
        "global_paused": global_paused,
    }


def run():
    today = date.today()
    today_str = today.isoformat()
    state = load_state()

    # ── V5.16: 跨日清空 buy_today（对齐策略核心 _is_new_day + _buy_today.clear） ──
    if state.get("last_signal_date", "") != today_str:
        state["buy_today"] = {}
        state["last_signal_date"] = today_str

    # 拉取最新数据
    print(f"\n{'=' * 58}")
    print(f"  海龟 V6.2 每日信号   {today_str} ({today.strftime('%A')})")
    print(f"{'=' * 58}")

    # 数据新鲜度检查
    print()
    fresh_date = check_data_freshness()
    if fresh_date is None:
        print("  [ERROR] 无可用数据，请先运行 py scripts/pull_data.py")
        return

    data_cache, sig_cache = _load_data_and_signals(today)
    if not data_cache:
        print("\n  [ERROR] 无可用数据，请先运行 py scripts/pull_data.py 拉取数据")
        return

    # ── 当日决策（exit/add/entry/global_paused），逻辑见 decide() ──
    result = decide(state, data_cache, sig_cache, today)
    exit_signals = result["exit_signals"]
    add_actions = result["add_actions"]
    entry_actions = result["entry_actions"]
    global_paused = result["global_paused"]
    if global_paused:
        print(f"  [风控] 5日回撤超{MAX_5DAY_DRAWDOWN*100:.0f}%，全局暂停交易")
        save_state(state)
        return

    # ══════════════════════════════════════════════════════
    # 打印输出
    # ══════════════════════════════════════════════════════
    print()
    line_fmt = "  {:<12} {:>8} {:<8} {:<6} {:>6} {:>8} {:>8} {}"
    print(line_fmt.format("品种", "持仓", "操作", "方向", "数量", "入场价", "止损", "备注"))
    print("  " + "-" * 66)

    showing_any = False
    for sym in ETFS:
        sig = sig_cache.get(sym)
        pos = next((p for p in state["positions"] if p["code"] == sym), None)
        pos_str = f"{pos['shares']}股" if pos else "空仓"
        holding_days = 0
        if pos:
            try:
                holding_days = (today - datetime.strptime(pos["entry_date"], "%Y-%m-%d").date()).days
            except (ValueError, TypeError):
                holding_days = 0

        if pos:
            # 检查是否触发了退出信号
            exit_info = next((e for e in exit_signals if e["code"] == sym), None)
            if exit_info:
                showing_any = True
                pnl_est = (exit_info["exit_price"] - exit_info["entry_price"]) * exit_info["shares"]
                if exit_info["type"] == "half":
                    note = f"利润保护回撤2N PnL≈{pnl_est:+.0f}"
                else:
                    note = f"10日低点突破 PnL≈{pnl_est:+.0f}"
                print(line_fmt.format(sym, pos_str, "平仓", "卖出",
                       f"{exit_info['shares']}股",
                       f"{exit_info['entry_price']:.3f}",
                       f"{exit_info['exit_price']:.3f}",
                       note))
                continue

            # 加仓了？
            add_info = next((a for a in add_actions if a["symbol"] == sym), None)
            if add_info:
                showing_any = True
                print(line_fmt.format(sym, f"{pos['shares']}股", "加仓", "买入",
                       f"{add_info['shares']}股",
                       f"{add_info['price']:.3f}", "—", f"单位{add_info['units']}/{MAX_UNITS}"))
                # S51: 预算软告警（不缩股；T+1 按实际资金执行，settle 记录现实）
                if state["cash"] < add_info["shares"] * add_info["price"]:
                    print(f"  [告警] {sym} 加仓预算不足 (需 {add_info['shares'] * add_info['price']:,.0f}，"
                          f"可用 {state['cash']:,.0f})，T+1 按实际资金执行")
                continue

            # 持有中
            if pos.get("half_closed"):
                notes = "已减半仓"
            elif holding_days > 12:
                notes = "别动"
            else:
                notes = ""
            stop_val = sig.get("stop_low_10")
            showing_any = True
            print(line_fmt.format(sym, pos_str, "持有", "—", "—",
                   f"{pos['entry_price']:.3f}",
                   f"{stop_val:.2f}" if stop_val else "—",
                   notes))

        else:
            # 空仓—入场信号
            en = next((e for e in entry_actions if e["code"] == sym), None)
            if en:
                showing_any = True
                stop_low = sig.get("stop_low_10", 0)
                print(line_fmt.format(sym, "空仓", "买入", "做多",
                       f"{en['shares']}股",
                       f"{en['entry_price']:.3f}",
                       f"{stop_low:.2f}" if stop_low else "—", ""))
                # S51: 预算软告警（不缩股；T+1 按实际资金执行，settle 记录现实）
                if state["cash"] < en["shares"] * en["entry_price"]:
                    print(f"  [告警] {sym} 入场预算不足 (需 {en['shares'] * en['entry_price']:,.0f}，"
                          f"可用 {state['cash']:,.0f})，T+1 按实际资金执行")
            else:
                reason = "无信号"
                if sig:
                    entry_high = sig.get("entry_high_20")
                    close = data_cache[sym]["close"].iloc[-1] if sym in data_cache else 0
                    if entry_high and close <= entry_high:
                        reason = f"未突破({close:.2f}<{entry_high:.2f})"
                    else:
                        # 突破已满足 → 检查 ATR 百分位过滤与 SignalFilter
                        atr_pct = sig.get("atr_pct_252")
                        thr = TURTLE.get("atr_pct_threshold", 0.75)
                        if TURTLE.get("atr_pct_filter", False) and atr_pct is not None and atr_pct > thr:
                            reason = f"ATR过滤(百分位{atr_pct:.2f}>{thr})"
                        else:
                            sf = _get_sf(state, sym)
                            if sf.get("rejections", 0) > 0 and sf.get("last_was_win") is False:
                                reason = f"SignalFilter拒绝({sf['rejections']}/3)"
                if not state["positions"] and not entry_actions:
                    showing_any = True
                    print(line_fmt.format(sym, "空仓", "—", "—", "—", "—", "—", reason))

    if not showing_any:
        print(f"  {'(无信号)':^66}")
    print("  " + "-" * 66)

    # ── 利润保护减半事件摘要 ──
    today_halves = [ev for ev in state.get("half_exit_events", []) if ev.get("exit_date") == today_str]
    if today_halves:
        print()
        print("  利润保护减半事件:")
        print("  {:<12} {:>8} {:>8} {:>10} {:>8}".format(
            "品种", "入场价", "减半价", "PnL", "剩余股数"))
        print("  " + "-" * 54)
        for ev in today_halves:
            print("  {:<12} {:>8.3f} {:>8.3f} {:>+10.0f} {:>8}".format(
                ev["symbol"], ev["entry_price"], ev["exit_price"],
                ev["pnl"], ev["shares_remaining"]))
        print("  " + "-" * 54)

    # 权益摘要
    n_pos = len(state["positions"])
    risk = n_pos * RISK_PER_UNIT * 100
    warn = ""
    if n_pos >= 3:
        warn += " ⚠️仓位集中"
    for sym in ETFS:
        cl = state["consecutive_losses"].get(sym, 0)
        if cl >= 5:
            warn += f" ⚠️{sym}连亏{cl}次"
    print(f"\n  权益: {state['equity']:,.0f} | 持仓: {n_pos}/{len(ETFS)} | 风险: {risk:.1f}%{warn}")
    print(f"  下次操作: 明日 9:30 按上表执行")
    print()

    # V5.16: 保存 state（SignalFilter 连续拒绝计数需跨 run() 持久化）
    # 注: pending_entries 已在 decide() 内持久化。
    save_state(state)


# ════════════════════════════════════════════════════════════
#  方案丙: 结算解析 + 决策锚价派生
#  （决策锚价 = 信号日 close，驱动 should_add/check_exit/was_win；
#    成交价 fill = 真实成交，驱动 cash/equity。二者显式分离。）
# ════════════════════════════════════════════════════════════

def _parse_settle_part(part: str) -> tuple[str, float, int | None]:
    """解析 'symbol=fill[:shares]' → (symbol, fill_price, shares_or_None)。

    方案丙: 用户只传真实成交价(fill)；决策锚价由 _anchor_close 从数据派生。
    可选 :shares 显式指定成交股数，用于消除 settle 重算导致的预览/结算漂移(#4)。
    """
    sym, sep, rest = part.strip().partition("=")
    if not sep:
        raise ValueError(f"格式错误: {part!r}，应为 symbol=price[:shares]")
    sym = sym.strip().upper()
    if not sym.endswith((".SH", ".SZ")):
        matched = [c for c in ETFS if c.startswith(sym + ".")]
        sym = matched[0] if matched else sym + ".SH"
    price_str, _, shares_str = rest.partition(":")
    try:
        price = float(price_str.strip())
    except ValueError:
        raise ValueError(f"价格格式错误: {price_str!r}")
    shares: int | None = None
    if shares_str.strip():
        try:
            shares = int(shares_str.strip())
        except ValueError:
            raise ValueError(f"股数格式错误: {shares_str!r}")
    return sym, price, shares


def _anchor_close(symbol: str, fill_date) -> float | None:
    """决策锚价 = fill_date 之前最近一个交易日的收盘价。

    回测: 信号在 bar T 生成（决策锚=T close），订单 T+1 open 成交。
    daily_signal 在 T+1 日 settle → 锚价 = T close = fill_date 前最后一根 bar 的 close。
    数据未更新到 T+1 时同样得到 T close，结果稳健。
    """
    df = get_data_for(symbol)
    if df is None:
        return None
    sub = df[df["date"] < pd.Timestamp(fill_date)]
    if sub.empty:
        return None
    return float(sub["close"].iloc[-1])


def _take_pending(state: dict, sym: str, today: date) -> dict | None:
    """取出 sym 最新一条未过期的待入场决策；过期(>2交易日)丢弃+告警；无记录返回 None。

    拍板1: settle 消费顺序 = pending 记录 → 现算派生(告警)。
    返回 {code, signal_date, anchor, n_at_entry, shares} 或 None。

    S51: 交易日判定改用该品种 parquet 交易日历（np.busday_count 不含 A 股节假日，
    长假期会误判过期——2019-02-01 信号 02-11 成交经春节被误丢，n_at_entry 现算漂移）。
    """
    pendings = [p for p in state.get("pending_entries", []) if p["code"] == sym]
    if not pendings:
        return None
    p = pendings[-1]
    df = get_data_for(sym)
    if df is not None:
        # 信号日 < d <= 成交日 的交易日数（标准节奏 T→T+1 为 1）
        sub = df[(df["date"] > pd.Timestamp(p["signal_date"])) & (df["date"] <= pd.Timestamp(today))]
        age = len(sub)
    else:
        age = int(np.busday_count(str(p["signal_date"]), today.isoformat()))
    if age > 2:
        state["pending_entries"] = [q for q in state.get("pending_entries", []) if q is not p]
        print(f"  [告警] {sym} 入场信号已过期({age}交易日>2)，丢弃 pending，按现算处理")
        return None
    return p


def cmd_settle(state: dict, settle_str: str):
    """记录实际成交价，确认入场。未持仓的符号会自动创建持仓。

    方案丙: 用户只传真实成交价(fill)，可选 :shares 显式指定股数；
    决策锚价(entry_price)由脚本从数据派生（_anchor_close）。
    """
    today_str = date.today().isoformat()
    # V5.17: sizing 基数 = equity（账户总权益），多笔入场共享同一基数，
    #        与 run() 预览一致。settle 早期无 data_cache，按持仓成本估值。
    sizing_equity = market_equity(state)
    for part in settle_str.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            sym, price, user_shares = _parse_settle_part(part)
        except ValueError as e:
            print(f"  ⚠ {e}")
            continue

        pos = next((p for p in state["positions"] if p["code"] == sym), None)
        if pos:
            # ── 已有持仓 → 平仓（方案丙三口径 PnL）──
            # 拍板1: 有持仓且有 pending 入场信号 → 意图存疑，告警并按平仓处理
            if any(p["code"] == sym for p in state.get("pending_entries", [])):
                print(f"  [告警] {sym} 存在 pending 入场信号但已有持仓，按平仓处理（忽略 pending）")
            exit_fill = price
            exit_anchor = _anchor_close(sym, date.today())
            if exit_anchor is None:
                exit_anchor = exit_fill  # 无历史数据兜底
            entry_anchor = pos["entry_price"]
            entry_fill = pos.get("fill_price", pos["entry_price"])
            avg_cost = pos.get("avg_cost", entry_fill)
            shares = pos["shares"]
            # ① 决策口径（锚-锚 gross）→ 驱动 was_win / SignalFilter / 连亏暂停
            pnl_anchor = (exit_anchor - entry_anchor) * shares
            # ② 真实盈亏（fill-fill gross，基于加权平均成本）
            pnl_money = (exit_fill - avg_cost) * shares
            # ③ 现金流水：退出侧费用（入场费用已在入场时扣）
            fee = shares * exit_fill * (COMMISSION + SLIPPAGE)
            net_money = pnl_money - fee
            was_win = pnl_anchor > 0   # 对齐回测(锚-锚 gross > 0)
            record_trade_result(state, sym, was_win)
            cl = state["consecutive_losses"].get(sym, 0)
            if was_win:
                state["consecutive_losses"][sym] = 0
            else:
                state["consecutive_losses"][sym] = cl + 1
                # S45: 连续亏损暂停（对齐 turtle_trading._enter_pause）
                if cl + 1 >= MAX_CONSECUTIVE_LOSSES:
                    _enter_pause_for_symbol(state, sym, date.today())
            state["cash"] += shares * exit_fill * (1 - COMMISSION - SLIPPAGE)
            state["trade_history"].append({
                "symbol": sym, "direction": "long",
                "entry_date": pos["entry_date"], "exit_date": today_str,
                "entry_price": entry_anchor,       # 决策锚
                "entry_fill": entry_fill,           # 真实成交
                "exit_price": exit_anchor,          # 决策锚
                "exit_fill": exit_fill,             # 真实成交
                "shares": shares,
                "pnl_anchor": round(pnl_anchor, 2),
                "pnl_money": round(net_money, 2),
                "pnl": round(net_money, 2),         # 兼容旧字段(净额)
                "was_win": was_win,
            })
            state["positions"].remove(pos)
            state["equity"] = market_equity(state)
            print(f"  [OK] {sym} 平仓: {shares}股 @ 成交{exit_fill:.3f} "
                  f"锚PnL={pnl_anchor:+,.0f} 实PnL={net_money:+,.0f}")
        else:
            # ── 新开仓（拍板1: pending 优先 → 现算派生告警）──
            pending = _take_pending(state, sym, date.today())
            if pending is None:
                print(f"  [告警] {sym} 无未过期入场信号(off-signal)，按现算派生记录")

            # 决策锚：pending 优先（信号日 close），否则现算派生
            anchor = pending["anchor"] if pending else _anchor_close(sym, date.today())
            if anchor is None:
                print(f"  [WARN] {sym} 无法派生决策锚价（无历史数据），无法入场")
                continue

            # 加载数据（用于入场日高点种子）
            df = get_data_for(sym)
            if pending is not None:
                # 拍板1: 有 pending 时锚/N 均来自信号日决策，数据仅用于入场日高点种子；
                # S51: 数据不足（历史早期/新股）不拒单，fill_high 用成交价兜底
                # （交易已发生，记录现实；seed_high = max(锚, 成交, 当日高点)）
                if df is None or df.empty:
                    fill_high = float(price)
                else:
                    sub = df[df["date"] <= pd.Timestamp(date.today())]
                    fill_high = float(sub["high"].iloc[-1]) if len(sub) else float(price)
            else:
                # 现算派生（无 pending 的 off-signal settle）：ATR 需要完整窗口
                if df is None or len(df) < 100:
                    print(f"  [WARN] {sym} 无足够数据，无法入场")
                    continue
                df = df[df["date"] <= pd.Timestamp(date.today())].reset_index(drop=True)
                if len(df) < 100:
                    print(f"  [WARN] {sym} 截断后数据不足，无法入场")
                    continue
                # 入场日高点（settle 于 T+1 晚间，末行即 T+1；数据未更新时退化为锚价）
                fill_high = float(df["high"].iloc[-1])

            # N：pending 优先（信号日 N，根治 #4/未决项#2 重算漂移），否则现算
            if pending is not None:
                n = pending["n_at_entry"]
            else:
                sig = compute_signals(df)
                n = sig.get("n")
                if n is None or n <= 0:
                    print(f"  [WARN] {sym} ATR 计算异常，无法入场")
                    continue

            _weight_mult = WEIGHT_MULTIPLIERS.get(sym, 1.0)
            # 股数：显式 :shares > pending 预览 > 现算重算
            if user_shares is not None and user_shares > 0:
                # 交易已发生，记录现实：不拒单、不缩股，仅告警与建议的偏差
                shares = user_shares
                if pending is not None:
                    _suggested = pending["shares"]
                else:
                    _suggested = calc_shares(sizing_equity, n, anchor,
                                             fade=calc_fade(state), weight_mult=_weight_mult)
                    _suggested = _check_risk_limits(_suggested, n, anchor, sizing_equity, state, sym)
                if shares > _suggested:
                    print(f"  [告警] {sym} 显式股数 {shares} 超过建议 {_suggested}，已按实际成交记录")
            elif pending is not None:
                shares = pending["shares"]
            else:
                shares = calc_shares(sizing_equity, n, anchor,
                                     fade=calc_fade(state), weight_mult=_weight_mult)
                if shares <= 0:
                    print(f"  [WARN] {sym} 可买股数为 0，无法入场")
                    continue
                # V6.2: 单品种 + 全账户风控校验
                shares = _check_risk_limits(shares, n, anchor, sizing_equity, state, sym)
                if shares <= 0:
                    print(f"  [WARN] {sym} 风控校验未通过，无法入场")
                    continue
                # S51: 预算软告警（不缩股不拒单；交易已发生，记录现实）
                if state["cash"] < shares * anchor:
                    print(f"  [告警] {sym} 入场预算不足 (需 {shares * anchor:,.0f}，可用 {state['cash']:,.0f})，已按实际成交记录")

            # 未决项#3: 种子含入场日高点，避免漏计 T+1 大涨 → 利润保护系统性低估
            seed_high = max(float(anchor), float(price), fill_high)
            pos = {
                "code": sym,
                "direction": "long",
                "entry_date": today_str,
                "entry_price": float(anchor),   # 决策锚（信号日 close）
                "fill_price": float(price),     # 真实成交价（现金流）
                "avg_cost": float(price),       # 平均成本（首笔=成交价）
                "shares": shares,
                "shares_per_unit": shares,      # V5.16: 初始单位股数
                "units": 1,
                "n_at_entry": float(n),
                "trail_high": seed_high,
                "high_since_entry": seed_high,   # 利润保护用（含入场日高点）
                "half_closed": False,
                "protection_activated": False,
            }
            state["positions"].append(pos)
            state["cash"] -= shares * price * (1 + COMMISSION + SLIPPAGE)
            state["equity"] = market_equity(state)
            state["buy_today"][sym] = True
            _get_sf(state, sym)["rejections"] = 0
            # 拍板1: 消费掉已落地的 pending，避免次日误判为"有持仓且有 pending"
            if pending is not None:
                state["pending_entries"] = [q for q in state.get("pending_entries", []) if q is not pending]
            print(f"  [OK] {sym} 确认入场: {shares}股 @ 成交{price:.3f} (锚{anchor:.3f} N={n:.4f})")

    save_state(state)


def cmd_status(state: dict):
    """查看当前持仓状态."""
    print(f"\n{'=' * 55}")
    print(f"  持仓状态  ({date.today().isoformat()})")
    print(f"{'=' * 55}")
    if not state["positions"]:
        print("  空仓")
    for pos in state["positions"]:
        print(f"  {pos['code']}: {pos['shares']}股 @ {pos['entry_price']:.3f} ({pos['units']}/{MAX_UNITS}单位)")
    print(f"  权益: {state["equity"]:,.0f} | 持仓: {len(state["positions"])}/{len(ETFS)}")
    if state["trade_history"]:
        last = state["trade_history"][-1]
        print(f"  最近交易: {last['symbol']} {'赚' if last['was_win'] else '亏'} PnL={last['pnl']:+,.0f}")


def cmd_settle_half(state: dict, settle_str: str):
    """记录利润保护减半成交价（平掉一半仓位，不关闭持仓）。

    方案丙: 减半事件同样记录三口径 PnL；was_win 用锚口径(对齐回测 _execute_half_exit)。
    """
    today_str = date.today().isoformat()
    for part in settle_str.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            sym, price, _shares = _parse_settle_part(part)
        except ValueError as e:
            print(f"  ⚠ {e}")
            continue

        pos = next((p for p in state["positions"] if p["code"] == sym), None)
        if pos is None:
            print(f"  [WARN] {sym} 无持仓，无法减半")
            continue
        if pos.get("half_closed", False):
            print(f"  [WARN] {sym} 已减半过，不能再次减半")
            continue

        half_shares = pos["shares"] // 2
        if half_shares <= 0:
            print(f"  [WARN] {sym} 持仓不足，无法减半")
            continue

        exit_fill = price
        exit_anchor = _anchor_close(sym, date.today())
        if exit_anchor is None:
            exit_anchor = exit_fill
        entry_anchor = pos["entry_price"]
        avg_cost = pos.get("avg_cost", pos.get("fill_price", pos["entry_price"]))
        # ① 决策口径（锚-锚 gross）
        pnl_anchor = (exit_anchor - entry_anchor) * half_shares
        # ② 真实盈亏（fill-fill gross，基于加权平均成本）
        pnl_money = (exit_fill - avg_cost) * half_shares
        # ③ 现金流水：退出侧费用（入场费用已在入场时扣）
        fee = half_shares * exit_fill * (COMMISSION + SLIPPAGE)
        net_money = pnl_money - fee
        was_win = pnl_anchor > 0   # 对齐回测(锚-锚 gross > 0)

        state["cash"] += half_shares * exit_fill * (1 - COMMISSION - SLIPPAGE)
        pos["shares"] -= half_shares
        pos["half_closed"] = True
        # B6修复: 缩减单位股数，对齐回测 reduce_shares（turtle_core.py:847，
        # max(1, int(spu*0.5)) 无整手 floor；S51 修正此前整手 floor 导致后续加仓量偏差）
        pos["shares_per_unit"] = max(1, pos["shares_per_unit"] // 2)

        state.setdefault("half_exit_events", []).append({
            "symbol": sym, "direction": "long",
            "entry_date": pos["entry_date"], "exit_date": today_str,
            "entry_price": entry_anchor,       # 决策锚
            "entry_fill": pos.get("fill_price", entry_anchor),
            "exit_price": exit_anchor,          # 决策锚
            "exit_fill": exit_fill,             # 真实成交
            "shares_exited": half_shares, "shares_remaining": pos["shares"],
            "pnl_anchor": round(pnl_anchor, 2),
            "pnl_money": round(net_money, 2),
            "pnl": round(net_money, 2),         # 兼容旧字段(净额)
            "was_win": was_win,
            "holding_days": (date.today() - datetime.strptime(pos["entry_date"], "%Y-%m-%d").date()).days,
        })

        state["equity"] = market_equity(state)
        print(f"  [OK] {sym} 减半: {half_shares}股 @ 成交{exit_fill:.3f} "
              f"锚PnL={pnl_anchor:+,.0f} 实PnL={net_money:+,.0f} 剩余{pos['shares']}股")

    save_state(state)


def cmd_settle_add(state: dict, settle_str: str):
    """记录加仓成交价（追加一个单位，不改变入场价/决策锚）。

    方案丙: 加仓只影响真实成本 —— 更新 avg_cost(加权平均成本)，
    不改 entry_price(决策锚) / n_at_entry(加仓步长基准)。
    """
    today_str = date.today().isoformat()
    for part in settle_str.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            sym, price, user_shares = _parse_settle_part(part)
        except ValueError as e:
            print(f"  ⚠ {e}")
            continue

        pos = next((p for p in state["positions"] if p["code"] == sym), None)
        if pos is None:
            print(f"  [WARN] {sym} 无持仓，无法加仓")
            continue
        if pos["units"] >= MAX_UNITS:
            print(f"  [WARN] {sym} 已达最大单位数 {MAX_UNITS}，无法加仓")
            continue

        add_shares = user_shares if user_shares is not None else pos.get("shares_per_unit", pos["shares"])
        if add_shares <= 0:
            print(f"  [WARN] {sym} 单位股数异常，无法加仓")
            continue

        # B5修复: 现金不足整单拒绝（对齐回测 broker 行为），此前现金可为负。
        # S51/拍板1: 显式 :shares 表示交易已发生 → 不拒单不缩股，仅告警；
        # 未显式指定（现算单位股数）保留整单拒绝（真实结算时无成交现实兜底）
        cost = add_shares * price
        if state["cash"] < cost:
            if user_shares is not None:
                print(f"  [告警] {sym} 加仓预算不足 (需 {cost:,.0f}，可用 {state['cash']:,.0f})，已按实际成交记录")
            else:
                print(f"  [WARN] {sym} 现金不足 (需 {cost:,.0f}，可用 {state['cash']:,.0f})，无法加仓")
                continue

        old_shares = pos["shares"]
        pos["shares"] += add_shares
        pos["units"] += 1
        # 方案丙: 更新加权平均成本（真实成本口径），决策锚 entry_price 不变
        old_avg = pos.get("avg_cost", pos.get("fill_price", pos["entry_price"]))
        pos["avg_cost"] = (old_avg * old_shares + price * add_shares) / pos["shares"]
        state["cash"] -= cost * (1 + COMMISSION + SLIPPAGE)
        state["buy_today"][sym] = True

        # 未决项#4: 加仓事件审计（逐笔成交明细，供真实账户对账）
        state.setdefault("add_events", []).append({
            "symbol": sym, "date": today_str,
            "fill": float(price), "add_shares": add_shares,
            "units_after": pos["units"], "avg_cost_after": round(pos["avg_cost"], 4),
        })

        state["equity"] = market_equity(state)
        print(f"  [OK] {sym} 加仓: +{add_shares}股 @ {price:.3f} (单位{pos['units']}/{MAX_UNITS})")

    save_state(state)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="海龟 V6.2 每日信号")
    parser.add_argument("--settle", type=str, default=None,
                        help="记录成交价: symbol=price[:shares][,symbol=...]")
    parser.add_argument("--settle-half", type=str, default=None,
                        help="记录利润保护减半成交价: symbol=price[:shares][,symbol=...]")
    parser.add_argument("--settle-add", type=str, default=None,
                        help="记录加仓成交价: symbol=price[:shares][,symbol=...]")
    parser.add_argument("--status", action="store_true", help="查看持仓状态")
    args = parser.parse_args()

    if args.settle:
        state = load_state()
        cmd_settle(state, args.settle)
    elif args.settle_half:
        state = load_state()
        cmd_settle_half(state, args.settle_half)
    elif args.settle_add:
        state = load_state()
        cmd_settle_add(state, args.settle_add)
    elif args.status:
        state = load_state()
        cmd_status(state)
    else:
        run()
