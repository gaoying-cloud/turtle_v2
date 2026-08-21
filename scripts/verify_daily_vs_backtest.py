#!/usr/bin/env python
"""
Phase 2: 逐日重放 daily_signal，与回测 golden 成交事件 diff。

用法:
    # 1) 先生成 golden（建议带足 warm-up，start 早于分析区间约 1 年）:
    py scripts/run_backtest.py --start 2019-01-01 --end 2022-06-30 \
        --export-golden results/verification/golden_fills.csv
    # 2) 再逐日重放并 diff:
    py scripts/verify_daily_vs_backtest.py \
        --golden results/verification/golden_fills.csv \
        --start 2019-01-01 --end 2022-06-30

原理:
    - 回测: bar T 生成信号(锚=T close) → 订单 T+1 open 成交。
    - daily_signal: T 日 decide() 出信号 → T+1 日按 golden 的 fill_price/shares settle。
    - 本脚本逐交易日调用 ds.decide() 出信号，T+1 日用 golden 真实成交价调用
      ds.cmd_settle* 落地，断言「落地成交 == golden Completed 成交」。

性能: 数据对齐与信号序列只算一次（对齐回测 __init__ 的预计算），逐日仅切片取值。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date as _real_date
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import scripts.daily_signal as ds
from src.data_utils import load_data
from src.turtle_core import TurtleSignals


class _FakeDate(_real_date):
    _today = _real_date(2020, 1, 1)

    @classmethod
    def today(cls):
        return cls._today


def _rolling_atr_pct(n_series: pd.Series, window: int = 252) -> pd.Series:
    """ATR 百分位(min-max 归一化)滚动序列，对齐 compute_signals 的 atr_pct_252。

    S51: 窗口 253 根（idx-window .. idx），对齐回测 _check_entry 的
    n_series.iloc[max(0, idx-252):idx+1]；此前 252 根在边界案例与回测差 1 根。
    """
    out = pd.Series(np.nan, index=n_series.index, dtype=float)
    vals = n_series.values
    for i in range(window, len(vals)):
        w = vals[i - window: i + 1]
        n_min, n_max = np.nanmin(w), np.nanmax(w)
        if n_max > n_min and not np.isnan(vals[i]):
            out.iloc[i] = (vals[i] - n_min) / (n_max - n_min)
    return out


def _flatten_signals(result: dict, signal_date) -> list[dict]:
    out = []
    for e in result["exit_signals"]:
        action = "exit" if e["type"] == "full" else "half_exit"
        out.append({"symbol": e["code"], "action": action,
                    "shares": int(e["shares"]), "signal_date": signal_date})
    for a in result["add_actions"]:
        out.append({"symbol": a["symbol"], "action": "add",
                    "shares": int(a["shares"]), "signal_date": signal_date})
    for e in result["entry_actions"]:
        out.append({"symbol": e["code"], "action": "entry",
                    "shares": int(e["shares"]), "signal_date": signal_date})
    return out


def _apply_fill(state: dict, sig: dict, golden_row, fill_date) -> str:
    if golden_row is None or golden_row["order_status"] != "Completed":
        return "rejected"

    fill_price = float(golden_row["fill_price"])
    shares = int(abs(float(golden_row["shares_executed"])))
    sym = sig["symbol"]

    _FakeDate._today = fill_date
    if sig["action"] == "entry":
        ds.cmd_settle(state, f"{sym}={fill_price}:{shares}")
    elif sig["action"] == "exit":
        ds.cmd_settle(state, f"{sym}={fill_price}")
    elif sig["action"] == "half_exit":
        ds.cmd_settle_half(state, f"{sym}={fill_price}")
    elif sig["action"] == "add":
        ds.cmd_settle_add(state, f"{sym}={fill_price}:{shares}")
    return "applied"


def main():
    parser = argparse.ArgumentParser(description="逐日重放 daily_signal vs 回测 golden")
    parser.add_argument("--golden", required=True)
    parser.add_argument("--start", default="2014-01-01")
    parser.add_argument("--end", default="2026-06-10")
    args = parser.parse_args()

    # ── 1. golden ──
    golden = pd.read_csv(args.golden)
    golden["signal_date"] = pd.to_datetime(golden["signal_date"]).dt.date
    golden["fill_date"] = pd.to_datetime(golden["fill_date"]).dt.date
    golden_idx = {}
    for _, row in golden.iterrows():
        golden_idx.setdefault((row["signal_date"], row["symbol"], row["action"]), []).append(row)

    # ── 2. 加载 + 对齐 + 预计算信号（一次性，对齐回测 __init__）──
    data_dir = ROOT / "data" / "etf_daily"
    raw = {}
    for sym in ds.ETFS:
        df = load_data(sym, args.start, args.end, data_dir=data_dir)
        if df is not None and len(df) >= 100:
            df["date"] = pd.to_datetime(df["date"])
            raw[sym] = df.sort_values("date").reset_index(drop=True)

    all_dates = pd.DatetimeIndex(sorted(set.union(*(set(df["date"]) for df in raw.values()))))
    trading_days = [d.date() for d in all_dates
                    if pd.Timestamp(args.start) <= d <= pd.Timestamp(args.end)]

    data_full = {}   # sym -> 全区间 ffill 对齐后的 df
    sig_series = {}  # sym -> 信号序列 dict
    for sym, df in raw.items():
        a = df.set_index("date").reindex(all_dates)
        a = a.ffill().reset_index().rename(columns={"index": "date"})
        data_full[sym] = a
        calcs = TurtleSignals(ds.TURTLE)
        si = calcs.precompute_all(a["high"], a["low"], a["close"])
        si["atr_pct_252"] = _rolling_atr_pct(si["n_series"])
        sig_series[sym] = si

    ds.save_state = lambda s: None
    ds.date = _FakeDate

    # ── 3. 逐日重放 ──
    state = ds._default_state()
    state["last_signal_date"] = ""
    signals_by_day: dict = {}
    applied_fills: list = []
    rejected_fills: list = []

    for i, T in enumerate(trading_days):
        # 3a. 落地上一日信号（成交日 = T）
        if i > 0:
            T_prev = trading_days[i - 1]
            for sig in signals_by_day.get(T_prev, []):
                rows = golden_idx.get((T_prev, sig["symbol"], sig["action"]), [])
                row = rows[0] if rows else None
                status = _apply_fill(state, sig, row, T)
                if status == "applied":
                    applied_fills.append({
                        "signal_date": T_prev, "fill_date": T,
                        "symbol": sig["symbol"], "action": sig["action"],
                        "shares": sig["shares"],
                    })
                else:
                    rejected_fills.append({
                        "signal_date": T_prev, "symbol": sig["symbol"],
                        "action": sig["action"], "shares": sig["shares"],
                    })

        # 3b. 当日决策（切片取值，不重算）
        idx = i
        data_cache = {sym: data_full[sym].iloc[:idx + 1] for sym in data_full}
        sig_cache = {}
        for sym, si in sig_series.items():
            last = {}
            for k, s in si.items():
                if isinstance(s, pd.Series):
                    v = s.iloc[idx]
                    last[k] = None if pd.isna(v) else float(v)
                else:
                    last[k] = s
            sig_cache[sym] = last

        result = ds.decide(state, data_cache, sig_cache, T)
        signals_by_day[T] = _flatten_signals(result, T)

    # ── 4. diff ──
    golden_completed = golden[golden["order_status"] == "Completed"]
    golden_rejected = golden[golden["order_status"] != "Completed"]

    app_key = {(f["signal_date"], f["symbol"], f["action"], f["shares"]) for f in applied_fills}
    gld_key = {(r["signal_date"], r["symbol"], r["action"],
                int(abs(float(r["shares_executed"])))) for _, r in golden_completed.iterrows()}

    missing_in_daily = gld_key - app_key
    extra_in_daily = app_key - gld_key

    print(f"\n{'=' * 70}")
    print(f"逐日重放 diff 结果  ({args.start} ~ {args.end})")
    print(f"{'=' * 70}")
    print(f"golden Completed 成交: {len(golden_completed)} 笔")
    print(f"golden 非 Completed(被拒/取消): {len(golden_rejected)} 笔")
    print(f"daily_signal 落地成交: {len(applied_fills)} 笔")
    print(f"daily_signal 被拒/跳过: {len(rejected_fills)} 笔")
    print()

    if not missing_in_daily and not extra_in_daily:
        print("✅ Completed 成交：daily_signal 与回测逐笔一致")
    else:
        print(f"❌ Completed 成交不一致: 缺失 {len(missing_in_daily)} 笔, 多出 {len(extra_in_daily)} 笔")
        for x in sorted(missing_in_daily)[:40]:
            print(f"   缺失(回测有成交,daily未落地): {x}")
        for x in sorted(extra_in_daily)[:40]:
            print(f"   多出(daily落地,回测无): {x}")

    print()
    print("── 非 Completed 对账（软报告）──")
    print(f"  golden 被拒 {len(golden_rejected)} 笔 vs daily 被拒/跳过 {len(rejected_fills)} 笔")
    for _, r in golden_rejected.iterrows():
        sd = r["signal_date"]
        sig_matched = any(
            f["signal_date"] == sd and f["symbol"] == r["symbol"] and f["action"] == r["action"]
            for f in rejected_fills
        )
        if not sig_matched:
            print(f"  ⚠ golden 被拒但 daily 无对应信号: {sd} {r['symbol']} {r['action']}")
    print(f"{'=' * 70}")

    if missing_in_daily or extra_in_daily:
        sys.exit(1)


if __name__ == "__main__":
    main()
