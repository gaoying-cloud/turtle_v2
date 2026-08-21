"""
单元测试：scripts/daily_signal.py（海龟每日信号生成器）

覆盖范围：
    - 入场判断 should_enter（20日突破 / ATR百分位过滤 / SignalFilter 规则）
    - 退出判断 check_exit（10日低点 / 利润保护 19N 状态机 / 减半互斥）
    - 加仓判断 should_add（触发价 / 最大单位数）
    - 仓位计算 calc_shares（sizing / 现金兜底 / 权重倍率）
    - 风控校验 _check_risk_limits（单品种 / 全账户）
    - 集中度衰减 calc_fade
    - 状态管理 _get_sf / record_trade_result / market_equity
    - 暂停与回撤 _is_symbol_paused / _check_5day_drawdown_pause / _update_equity_snapshot
    - Bug 回归（S48）：
        ① 加仓循环 close 残留值（run() 端到端）
        ② SignalFilter 拒绝原因 KeyError（sf[chr(39)] → sf['rejections']）

配置依赖（config/turtle_config.yaml）：
    stop_atr_multiple=1.5, pyramid_step=2.0, max_units=4,
    atr_pct_threshold=0.75, single_max_risk=0.04, max_portfolio_risk=0.2
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import scripts.daily_signal as ds


# ════════════════════════════════════════════════════════════
#  Fixtures / 辅助
# ════════════════════════════════════════════════════════════

@pytest.fixture
def empty_state() -> dict:
    """全新初始状态（与 data/daily_state.json 初始态一致）。"""
    return ds._default_state()


class _FakeDate(date):
    """可 patch 的 date 替身：冻结 today() 到固定日期（datetime.date 不可 monkeypatch）。"""
    @classmethod
    def today(cls):
        return cls(2024, 3, 1)


def _make_ohlc_df(
    n: int = 100,
    close: float = 10.0,
    high: float | None = None,
    low: float | None = None,
    last_close: float | None = None,
    last_high: float | None = None,
    last_low: float | None = None,
) -> pd.DataFrame:
    """构造 n 根稳定 OHLC 数据，最后一天可单独指定（用于制造突破/加仓）。"""
    dates = pd.date_range("2023-01-02", periods=n, freq="B")
    c = np.full(n, close, dtype=float)
    h = np.full(n, high if high is not None else close + 0.3, dtype=float)
    l = np.full(n, low if low is not None else close - 0.3, dtype=float)
    if last_close is not None:
        c[-1] = last_close
    if last_high is not None:
        h[-1] = last_high
    if last_low is not None:
        l[-1] = last_low
    return pd.DataFrame({
        "date": dates,
        "open": c.copy(),
        "high": h,
        "low": l,
        "close": c,
        "volume": 1e6,
    })


# ════════════════════════════════════════════════════════════
#  should_enter — 入场判断
# ════════════════════════════════════════════════════════════

class TestShouldEnter:
    def test_reject_below_breakout(self, empty_state):
        """close 未突破 20 日高点 → 拒绝。"""
        signals = {"entry_high_20": 10.5}
        assert ds.should_enter("510500.SH", 10.0, signals, empty_state) is False

    def test_accept_first_signal(self, empty_state):
        """首个信号无条件接受（last_was_win=None）。"""
        signals = {"entry_high_20": 10.5, "atr_pct_252": 0.5}
        assert ds.should_enter("510500.SH", 10.6, signals, empty_state) is True

    def test_reject_buy_today(self, empty_state):
        """T+1：当日已买入同品种 → 拒绝。"""
        empty_state["buy_today"]["510500.SH"] = True
        signals = {"entry_high_20": 10.5}
        assert ds.should_enter("510500.SH", 10.6, signals, empty_state) is False

    def test_reject_high_atr_pct(self, empty_state):
        """ATR 百分位 > 0.75 → 高波动过滤。"""
        signals = {"entry_high_20": 10.5, "atr_pct_252": 0.9}
        assert ds.should_enter("510500.SH", 10.6, signals, empty_state) is False

    def test_accept_after_win(self, empty_state):
        """上次盈利出场 → 接受下一次入场。"""
        ds.record_trade_result(empty_state, "510500.SH", was_win=True)
        signals = {"entry_high_20": 10.5, "atr_pct_252": 0.5}
        assert ds.should_enter("510500.SH", 10.6, signals, empty_state) is True

    def test_reject_after_loss(self, empty_state):
        """上次亏损出场 → 拒绝，且 rejections 递增。"""
        ds.record_trade_result(empty_state, "510500.SH", was_win=False)
        signals = {"entry_high_20": 10.5, "atr_pct_252": 0.5}
        assert ds.should_enter("510500.SH", 10.6, signals, empty_state) is False
        assert empty_state["signal_filter"]["510500.SH"]["rejections"] == 1

    def test_force_release_after_3_rejections(self, empty_state):
        """连续拒绝 ≥ 3 次 → 强制放行（S51: 先比较后递增，对齐 turtle_core.SignalFilter）。"""
        ds.record_trade_result(empty_state, "510500.SH", was_win=False)
        empty_state["signal_filter"]["510500.SH"]["rejections"] = 3
        signals = {"entry_high_20": 10.5, "atr_pct_252": 0.5}
        # 第 4 个信号：rejections=3 已达标 → 放行（不归零计数器）
        assert ds.should_enter("510500.SH", 10.6, signals, empty_state) is True
        assert empty_state["signal_filter"]["510500.SH"]["rejections"] == 3

    def test_third_signal_still_rejected(self, empty_state):
        """S51: rejections=2 时第 3 个信号仍拒绝（回测同拍），拒绝后递增到 3。"""
        ds.record_trade_result(empty_state, "510500.SH", was_win=False)
        empty_state["signal_filter"]["510500.SH"]["rejections"] = 2
        signals = {"entry_high_20": 10.5, "atr_pct_252": 0.5}
        assert ds.should_enter("510500.SH", 10.6, signals, empty_state) is False
        assert empty_state["signal_filter"]["510500.SH"]["rejections"] == 3


# ════════════════════════════════════════════════════════════
#  check_exit — 退出判断
# ════════════════════════════════════════════════════════════

class TestCheckExit:
    @staticmethod
    def _pos(**kw) -> dict:
        p = {
            "entry_price": 10.0,
            "n_at_entry": 0.5,
            "high_since_entry": 10.0,
            "half_closed": False,
            "protection_activated": False,
        }
        p.update(kw)
        return p

    def test_buy_today_blocks_exit(self, empty_state):
        empty_state["buy_today"]["510500.SH"] = True
        sig = {"stop_low_10": 9.0}
        assert ds.check_exit("510500.SH", 8.5, 8.6, sig, empty_state, self._pos()) == "none"

    def test_full_on_10day_low_break(self, empty_state):
        """low < 10日低点 → 清仓。"""
        sig = {"stop_low_10": 9.0}
        assert ds.check_exit("510500.SH", 8.9, 8.95, sig, empty_state, self._pos()) == "full"

    def test_half_on_profit_protection(self, empty_state):
        """浮盈≥19N 激活后，回撤 2N → 减半。"""
        pos = self._pos(high_since_entry=30.0)  # (30-10)/0.5 = 40N ≥ 19N
        sig = {"stop_low_10": 9.0}
        # trigger = max(10, 30 - 2*0.5) = 29；low=28.9 ≤ 29 → half
        assert ds.check_exit("510500.SH", 28.9, 29.0, sig, empty_state, pos) == "half"
        assert pos["protection_activated"] is True

    def test_no_half_below_19n(self, empty_state):
        """浮盈 < 19N → 不激活利润保护。"""
        pos = self._pos(high_since_entry=15.0)  # (15-10)/0.5 = 10N < 19N
        sig = {"stop_low_10": 9.0}
        assert ds.check_exit("510500.SH", 14.0, 14.5, sig, empty_state, pos) == "none"
        assert pos["protection_activated"] is False

    def test_no_half_after_half_closed(self, empty_state):
        """已减半过 → 不再触发减半。"""
        pos = self._pos(high_since_entry=30.0, half_closed=True, protection_activated=True)
        sig = {"stop_low_10": 9.0}
        assert ds.check_exit("510500.SH", 28.9, 29.0, sig, empty_state, pos) == "none"


# ════════════════════════════════════════════════════════════
#  should_add — 加仓判断
# ════════════════════════════════════════════════════════════

class TestShouldAdd:
    @staticmethod
    def _pos(units=1, entry=10.0, n_at_entry=0.5) -> dict:
        return {"units": units, "entry_price": entry, "n_at_entry": n_at_entry}

    def test_trigger_reached(self):
        """触发价 = entry + units × step × n_at_entry。"""
        pos = self._pos(units=1, entry=10.0, n_at_entry=0.5)
        # 10 + 1*2.0*0.5 = 11.0
        assert ds.should_add("510500.SH", 11.0, pos) is True

    def test_trigger_not_reached(self):
        pos = self._pos(units=1, entry=10.0, n_at_entry=0.5)
        assert ds.should_add("510500.SH", 10.99, pos) is False

    def test_max_units(self):
        """已达最大单位数 → 不加仓。"""
        pos = self._pos(units=ds.MAX_UNITS)
        assert ds.should_add("510500.SH", 999.0, pos) is False


# ════════════════════════════════════════════════════════════
#  calc_fade — 集中度衰减
# ════════════════════════════════════════════════════════════

class TestCalcFade:
    @staticmethod
    def _state(n_pos: int) -> dict:
        return {"positions": [{"code": f"S{i}"} for i in range(n_pos)]}

    def test_zero_positions(self):
        assert ds.calc_fade(self._state(0)) == 1.0

    def test_three_positions(self):
        """6 品种表：3 持仓 → 0.85。"""
        assert ds.calc_fade(self._state(3)) == 0.85

    def test_beyond_table(self):
        """超过表范围 → 默认 0.5。"""
        assert ds.calc_fade(self._state(7)) == 0.5


# ════════════════════════════════════════════════════════════
#  calc_shares — 仓位计算
# ════════════════════════════════════════════════════════════

class TestCalcShares:
    def test_basic(self):
        """raw = 100000*0.01/(1.5*0.5) = 1333.33 → 1300。"""
        assert ds.calc_shares(100000, 0.5, 10.0) == 1300

    def test_zero_n(self):
        assert ds.calc_shares(100000, 0, 10.0) == 0

    def test_raw_below_min_unit_returns_zero(self):
        """S51: raw < 1 手时返回 0（对齐回测 calc_position_size），不再抬升到 1 手。"""
        # raw = 1000*0.01/(1.5*0.5) = 13.33 < 100
        assert ds.calc_shares(1000, 0.5, 10.0) == 0

    def test_weight_multiplier(self):
        """权重倍率 0.5 → risk_pct=0.005 → 600 股。"""
        assert ds.calc_shares(100000, 0.5, 10.0, weight_mult=0.5) == 600


# ════════════════════════════════════════════════════════════
#  _check_risk_limits — 风控校验
# ════════════════════════════════════════════════════════════

class TestCheckRiskLimits:
    def test_within_limits(self, empty_state):
        assert ds._check_risk_limits(1300, 0.5, 10.0, 100000, empty_state, "510500.SH") == 1300

    def test_symbol_limit_shrinks(self, empty_state):
        """单品种风险超限 → 缩仓。"""
        # 1300*1.5*0.5=975；975/10000=9.75% > 4%
        # max_new = 10000*0.04=400；int(400/0.75/100)*100 = 500
        assert ds._check_risk_limits(1300, 0.5, 10.0, 10000, empty_state, "510500.SH") == 500

    def test_portfolio_limit_rejects(self, empty_state):
        """全账户风险已占满 → 拒绝。"""
        empty_state["positions"] = [
            {"code": "518880.SH", "shares": 10000, "n_at_entry": 1.0},  # 风险 15000
        ]
        # 已有风险 15000/20000=75% > 20% → 新入场被拒
        assert ds._check_risk_limits(1300, 0.5, 10.0, 20000, empty_state, "510500.SH") == 0


# ════════════════════════════════════════════════════════════
#  状态管理
# ════════════════════════════════════════════════════════════

class TestSignalFilterState:
    def test_get_sf_initializes(self, empty_state):
        sf = ds._get_sf(empty_state, "510500.SH")
        assert sf == {"rejections": 0, "last_was_win": None}

    def test_record_result_resets_rejections(self, empty_state):
        sf = ds._get_sf(empty_state, "510500.SH")
        sf["rejections"] = 5
        ds.record_trade_result(empty_state, "510500.SH", was_win=True)
        assert sf["last_was_win"] is True
        assert sf["rejections"] == 0


class TestMarketEquity:
    def test_no_positions(self, empty_state):
        empty_state["cash"] = 50000
        assert ds.market_equity(empty_state) == 50000

    def test_positions_at_entry_price(self, empty_state):
        empty_state["cash"] = 50000
        empty_state["positions"] = [{"code": "510500.SH", "entry_price": 5.0, "shares": 1000}]
        assert ds.market_equity(empty_state) == 55000

    def test_positions_at_market_price(self, empty_state):
        empty_state["cash"] = 50000
        empty_state["positions"] = [{"code": "510500.SH", "entry_price": 5.0, "shares": 1000}]
        data_cache = {"510500.SH": pd.DataFrame({"close": [5.0, 5.5]})}
        assert ds.market_equity(empty_state, data_cache) == 55500


# ════════════════════════════════════════════════════════════
#  暂停与回撤
# ════════════════════════════════════════════════════════════

class TestPauseAndDrawdown:
    def test_is_symbol_paused(self, empty_state):
        assert ds._is_symbol_paused(empty_state, "510500.SH", date(2024, 1, 1)) is False
        empty_state["paused_until"]["510500.SH"] = "2024-01-10"
        assert ds._is_symbol_paused(empty_state, "510500.SH", date(2024, 1, 5)) is True
        assert ds._is_symbol_paused(empty_state, "510500.SH", date(2024, 1, 15)) is False

    def test_5day_drawdown_triggered(self):
        state = {"equity_5day": [{"date": str(i), "equity": 100.0} for i in range(5)]}
        # peak=100, today=88 → dd=12% ≥ 10%
        assert ds._check_5day_drawdown_pause(state, 88.0, date(2024, 1, 15)) is True
        # S51: 触发时写入全部品种 5 个自然日持续暂停（对齐回测 _check_5day_drawdown）
        assert state["paused_until"]["510500.SH"] == "2024-01-20"
        assert state["paused_until"]["513100.SH"] == "2024-01-20"

    def test_5day_drawdown_not_triggered(self):
        state = {"equity_5day": [{"date": str(i), "equity": 100.0} for i in range(5)]}
        assert ds._check_5day_drawdown_pause(state, 92.0, date(2024, 1, 15)) is False
        assert state.get("paused_until", {}) == {}

    def test_5day_drawdown_insufficient(self):
        state = {"equity_5day": [{"date": "0", "equity": 100.0}]}
        assert ds._check_5day_drawdown_pause(state, 50.0, date(2024, 1, 15)) is False

    def test_update_equity_snapshot_trims(self):
        state = {"equity_5day": [{"date": str(i), "equity": float(i)} for i in range(6)]}
        ds._update_equity_snapshot(state, "6", 6.0)
        # S51: 保留最多 6 条（对齐回测 _equity_history）
        assert len(state["equity_5day"]) == 6
        assert state["equity_5day"][-1] == {"date": "6", "equity": 6.0}


# ════════════════════════════════════════════════════════════
#  Bug 回归（S48）— run() 端到端
# ════════════════════════════════════════════════════════════

class TestBugRegressions:
    def test_run_signal_filter_reject_reason_no_keyerror(self, monkeypatch, capsys):
        """Bug 2：SignalFilter 拒绝原因不应抛 KeyError（sf[chr(39)]）。"""
        monkeypatch.setattr(ds, "date", _FakeDate)
        monkeypatch.setattr(ds, "ETFS", ["510500.SH"])
        monkeypatch.setattr(ds, "check_data_freshness", lambda: date(2024, 3, 1))

        state = ds._default_state()
        state["last_signal_date"] = "2024-03-01"
        state["signal_filter"]["510500.SH"] = {"rejections": 1, "last_was_win": False}
        monkeypatch.setattr(ds, "load_state", lambda: state)
        monkeypatch.setattr(ds, "save_state", lambda s: None)

        # 最后一天 close=15 突破 20 日高点，但 SignalFilter 拒绝（亏损后）
        df = _make_ohlc_df(n=100, close=10.0, last_close=15.0, last_high=15.5, last_low=14.8)
        monkeypatch.setattr(ds, "get_data_for", lambda sym: df.copy())

        ds.run()  # 修复前 KeyError；修复后正常完成
        out = capsys.readouterr().out
        assert "SignalFilter拒绝" in out

    def test_run_add_uses_current_symbol_close(self, monkeypatch, capsys):
        """Bug 1：加仓价应使用当前品种收盘价，而非上一个品种的残留 close。"""
        monkeypatch.setattr(ds, "date", _FakeDate)
        monkeypatch.setattr(ds, "ETFS", ["510500.SH", "513100.SH"])
        monkeypatch.setattr(ds, "check_data_freshness", lambda: date(2024, 3, 1))

        state = ds._default_state()
        state["last_signal_date"] = "2024-03-01"
        state["cash"] = 100000
        state["positions"] = [
            {"code": "510500.SH", "direction": "long", "entry_date": "2024-02-01",
             "entry_price": 5.0, "shares": 1000, "shares_per_unit": 1000, "units": 1,
             "n_at_entry": 0.5, "trail_high": 5.0, "high_since_entry": 5.0,
             "half_closed": False, "protection_activated": False},
            {"code": "513100.SH", "direction": "long", "entry_date": "2024-02-01",
             "entry_price": 88.8, "shares": 200, "shares_per_unit": 200, "units": 1,
             "n_at_entry": 2.0, "trail_high": 88.8, "high_since_entry": 88.8,
             "half_closed": False, "protection_activated": False},
        ]
        monkeypatch.setattr(ds, "load_state", lambda: state)
        monkeypatch.setattr(ds, "save_state", lambda s: None)

        def fake_get_data(sym):
            if sym == "510500.SH":
                # 阈值 = 5 + 1*2.0*0.5 = 6.0；last_high=6.0 触发加仓，close=5.0
                return _make_ohlc_df(n=100, close=5.0, high=5.3, low=4.7,
                                     last_close=5.0, last_high=6.0, last_low=4.8)
            # 513100：阈值 = 88.8 + 1*2.0*2.0 = 92.8；last_high=90 不触发加仓
            return _make_ohlc_df(n=100, close=88.8, high=90.0, low=88.0,
                                 last_close=88.8, last_high=90.0, last_low=88.0)

        monkeypatch.setattr(ds, "get_data_for", fake_get_data)

        ds.run()
        out = capsys.readouterr().out
        add_lines = [l for l in out.splitlines() if "510500.SH" in l and "加仓" in l]
        assert add_lines, f"应输出 510500.SH 加仓行，实际输出:\n{out}"
        assert "5.000" in add_lines[0], f"加仓价应为当前品种收盘价 5.000，实际行: {add_lines[0]}"


# ════════════════════════════════════════════════════════════
#  方案丙: 双价字段拆分 (S49)
# ════════════════════════════════════════════════════════════

class TestSchemeCFieldSplit:
    @staticmethod
    def _df_ending_at(end="2024-03-01", n=130, close=10.0,
                       last_close=None, last_high=None) -> pd.DataFrame:
        dates = pd.date_range(end=end, periods=n, freq="B")
        c = np.full(n, close, dtype=float)
        h = np.full(n, close + 0.3, dtype=float)
        l = np.full(n, close - 0.3, dtype=float)
        if last_close is not None:
            c[-1] = last_close
        if last_high is not None:
            h[-1] = last_high
        return pd.DataFrame({
            "date": dates, "open": c.copy(), "high": h, "low": l,
            "close": c, "volume": 1e6,
        })

    def test_entry_splits_anchor_fill_and_seeds_high(self, monkeypatch):
        """丙: entry_price=锚(信号日close)、fill_price=成交；high_since_entry 含入场日高点(未决项#3)。"""
        monkeypatch.setattr(ds, "date", _FakeDate)  # today=2024-03-01
        monkeypatch.setattr(ds, "save_state", lambda s: None)
        # 末行(T+1=2024-03-01) close=10.4 high=12.0；倒数第二行(T=2024-02-29) close=10.0 → 锚=10.0
        df = self._df_ending_at(n=130, close=10.0, last_close=10.4, last_high=12.0)
        monkeypatch.setattr(ds, "get_data_for", lambda sym: df.copy())

        state = ds._default_state()
        ds.cmd_settle(state, "510500.SH=10.2:1000")

        p = state["positions"][0]
        assert p["entry_price"] == 10.0          # 锚 = 信号日 close
        assert p["fill_price"] == 10.2            # 成交价
        assert p["avg_cost"] == 10.2
        assert p["high_since_entry"] == 12.0      # 未决项#3: 含入场日高点

    def test_settle_exit_three_pnl_and_zero_boundary(self, monkeypatch):
        """丙: 全平三口径分列；pnl_anchor=0 → was_win=False（对齐回测 0>0 为亏）。"""
        monkeypatch.setattr(ds, "date", _FakeDate)
        monkeypatch.setattr(ds, "save_state", lambda s: None)
        df = self._df_ending_at(n=130, close=10.0)  # 全部 close=10.0 → 锚=10.0
        monkeypatch.setattr(ds, "get_data_for", lambda sym: df.copy())

        state = ds._default_state()
        ds.cmd_settle(state, "510500.SH=10.2:1000")   # 入场 锚=10.0 成交=10.2
        ds.cmd_settle(state, "510500.SH=9.5")         # 平仓 成交=9.5 锚=10.0

        t = state["trade_history"][-1]
        assert t["pnl_anchor"] == 0.0            # (10.0-10.0)*1000
        assert t["was_win"] is False              # 0 > 0 → 亏，对齐回测
        assert t["pnl_money"] < 0                 # fill口径: (9.5-10.2)*1000 - fee < 0
        assert "entry_fill" in t and "exit_fill" in t
        # was_win=False 传导到连亏计数
        assert state["consecutive_losses"]["510500.SH"] == 1

    def test_load_state_backfills_scheme_c(self, monkeypatch):
        """丙: 旧 state 缺 fill_price/avg_cost/schema/add_events → load 回填。"""
        import json as _json
        old = {
            "equity": 100000, "cash": 100000,
            "positions": [{"code": "510500.SH", "entry_price": 5.0, "shares": 1000, "shares_per_unit": 1000}],
            "trade_history": [], "signal_filter": {}, "consecutive_losses": {},
            "buy_today": {}, "last_signal_date": "", "half_exit_events": [],
            "paused_until": {}, "equity_5day": [],
        }
        p = ROOT / "_tmp_test_state.json"
        p.write_text(_json.dumps(old), encoding="utf-8")
        monkeypatch.setattr(ds, "STATE_PATH", p)
        try:
            s = ds.load_state()
        finally:
            p.unlink(missing_ok=True)
        assert s["positions"][0]["fill_price"] == 5.0
        assert s["positions"][0]["avg_cost"] == 5.0
        assert s["schema"] == "C1"
        assert "add_events" in s

    def test_market_equity_fallback_uses_avg_cost(self, empty_state):
        """丙-1: 无 data_cache 时 fallback 用 avg_cost 而非 entry_price。"""
        empty_state["cash"] = 50000
        empty_state["positions"] = [{
            "code": "X", "entry_price": 5.0, "fill_price": 5.2,
            "avg_cost": 5.4, "shares": 1000,
        }]
        assert ds.market_equity(empty_state) == 55400  # 50000 + 1000*5.4

    def test_settle_consumes_pending(self, monkeypatch):
        """拍板1: settle 优先用 pending 的锚/N/股数（不重算），消费后清空。"""
        monkeypatch.setattr(ds, "date", _FakeDate)  # today=2024-03-01
        monkeypatch.setattr(ds, "save_state", lambda s: None)
        df = self._df_ending_at(n=130, close=10.0, last_close=10.4, last_high=12.0)
        monkeypatch.setattr(ds, "get_data_for", lambda sym: df.copy())

        state = ds._default_state()
        # 模拟 run() 在 2024-02-29 生成的 pending（锚=10.0, N=0.5, 预览股数=1000）
        state["pending_entries"] = [{
            "code": "510500.SH", "signal_date": "2024-02-29",
            "anchor": 10.0, "n_at_entry": 0.5, "shares": 1000,
        }]
        ds.cmd_settle(state, "510500.SH=10.2")   # 不带 :shares

        p = state["positions"][0]
        assert p["entry_price"] == 10.0       # 用 pending 锚，非现算
        assert p["n_at_entry"] == 0.5         # 用 pending N（未重算）
        assert p["shares"] == 1000            # 用 pending 预览股数
        assert state["pending_entries"] == [] # 已消费

    def test_take_pending_expiry(self):
        """拍板1: 过期(>2交易日)的 pending 被丢弃并返回 None。"""
        state = ds._default_state()
        state["pending_entries"] = [{
            "code": "510500.SH", "signal_date": "2024-02-20",
            "anchor": 10.0, "n_at_entry": 0.5, "shares": 1000,
        }]
        assert ds._take_pending(state, "510500.SH", date(2024, 3, 1)) is None
        assert state["pending_entries"] == []  # 被丢弃

    def test_run_persists_pending_entries(self, monkeypatch):
        """拍板1: run() 生成入场信号后，把 pending_entries 落进 state。"""
        monkeypatch.setattr(ds, "date", _FakeDate)
        monkeypatch.setattr(ds, "ETFS", ["510500.SH"])
        monkeypatch.setattr(ds, "check_data_freshness", lambda: date(2024, 3, 1))

        state = ds._default_state()
        state["last_signal_date"] = "2024-03-01"
        monkeypatch.setattr(ds, "load_state", lambda: state)
        monkeypatch.setattr(ds, "save_state", lambda s: None)

        # 最后一天 close=15 突破 20 日高点（entry_high_20≈10.3）
        df = _make_ohlc_df(n=100, close=10.0, last_close=15.0, last_high=15.5, last_low=14.8)
        monkeypatch.setattr(ds, "get_data_for", lambda sym: df.copy())

        ds.run()
        assert state["pending_entries"], "run() 应持久化 pending_entries"
        pe = state["pending_entries"][0]
        assert pe["code"] == "510500.SH"
        assert pe["signal_date"] == "2024-03-01"
        assert pe["anchor"] == 15.0           # = 信号日 close
        assert pe["n_at_entry"] > 0
        assert pe["shares"] > 0


# ════════════════════════════════════════════════════════════
#  S51: sizing 口径对齐（现金约束移除 / 减半取整 / 显式股数不拒单）
# ════════════════════════════════════════════════════════════

class TestDecideNoCashConstraints:
    """decide() 不再做现金预检/缩股（对齐回测：信号日全量下单，T+1 由 broker 按真实现金执行）。"""

    @staticmethod
    def _sig(**kw) -> dict:
        s = {"n": 0.5, "stop_low_10": 9.0, "entry_high_20": 9.5, "atr_pct_252": 0.5}
        s.update(kw)
        return s

    @staticmethod
    def _df(close: float = 10.0, high: float | None = None, low: float | None = None) -> pd.DataFrame:
        return pd.DataFrame({
            "high": [high if high is not None else close + 0.2],
            "low": [low if low is not None else close - 0.2],
            "close": [close],
        })

    @staticmethod
    def _pos(code="518880.SH", shares=10000, price=10.0, n=0.5) -> dict:
        return {
            "code": code, "direction": "long", "entry_date": "2024-02-01",
            "entry_price": price, "fill_price": price, "avg_cost": price,
            "shares": shares, "shares_per_unit": shares, "units": 1,
            "n_at_entry": n, "trail_high": price, "high_since_entry": price,
            "half_closed": False, "protection_activated": False,
        }

    def test_entry_full_shares_despite_low_cash(self):
        """cash 极低时仍按公式输出股数（修复前被 max_cash 兜底压到 0）。"""
        state = ds._default_state()
        state["cash"] = 1000.0
        state["positions"] = [self._pos()]
        data_cache = {
            "518880.SH": self._df(10.0),
            "513100.SH": self._df(10.3, high=10.4),   # 突破 entry_high_20=9.5
        }
        sig_cache = {"518880.SH": self._sig(), "513100.SH": self._sig()}
        result = ds.decide(state, data_cache, sig_cache, date(2024, 3, 1))
        entries = {e["code"]: e for e in result["entry_actions"]}
        assert "513100.SH" in entries
        # equity = 1000 + 10000*10 = 101000 → raw = 101000*0.01/(1.5*0.5) = 1346.67 → 1300
        assert entries["513100.SH"]["shares"] == 1300

    def test_two_entries_same_day_both_full_shares(self):
        """同日两品种突破、现金只够一笔：两笔都按公式全量输出（修复前第二笔被累减现金缩股）。"""
        state = ds._default_state()
        state["cash"] = 20000.0
        state["positions"] = [self._pos(shares=8000)]
        data_cache = {
            "518880.SH": self._df(10.0),
            "510500.SH": self._df(10.3, high=10.4),
            "513100.SH": self._df(10.3, high=10.4),
        }
        sig_cache = {sym: self._sig() for sym in data_cache}
        result = ds.decide(state, data_cache, sig_cache, date(2024, 3, 1))
        entries = {e["code"]: e["shares"] for e in result["entry_actions"]}
        # equity = 20000 + 8000*10 = 100000 → raw = 100000*0.01/0.75 = 1333.33 → 1300 × 2
        assert entries == {"510500.SH": 1300, "513100.SH": 1300}

    def test_add_signal_despite_low_cash(self):
        """加仓触发且现金不足：仍输出 add 信号（修复前 :597 整单跳过）。"""
        state = ds._default_state()
        state["cash"] = 1000.0
        state["positions"] = [self._pos(code="510500.SH", shares=1000, price=5.0)]
        data_cache = {"510500.SH": self._df(5.0, high=6.1, low=4.8)}
        sig_cache = {"510500.SH": self._sig(n=0.5, stop_low_10=4.0)}
        result = ds.decide(state, data_cache, sig_cache, date(2024, 3, 1))
        adds = {a["symbol"]: a for a in result["add_actions"]}
        # threshold = 5 + 1*2.0*0.5 = 6.0；high=6.1 触发；1000 股*5.0 > cash 1000 → 修复前跳过
        assert adds["510500.SH"]["shares"] == 1000


class TestCmdSettleAddExplicitShares:
    """S51/拍板1: 显式 :shares 表示交易已发生 → 不拒单不缩股；隐式保留 B5 整单拒绝。"""

    @staticmethod
    def _pos() -> dict:
        return {
            "code": "510500.SH", "direction": "long", "entry_date": "2024-02-01",
            "entry_price": 5.0, "fill_price": 5.1, "avg_cost": 5.1,
            "shares": 1000, "shares_per_unit": 1000, "units": 1,
            "n_at_entry": 0.5, "trail_high": 5.0, "high_since_entry": 5.0,
            "half_closed": False, "protection_activated": False,
        }

    def test_explicit_shares_records_reality_despite_low_cash(self, monkeypatch, capsys):
        monkeypatch.setattr(ds, "date", _FakeDate)
        monkeypatch.setattr(ds, "save_state", lambda s: None)
        state = ds._default_state()
        state["cash"] = 100.0
        state["positions"] = [self._pos()]
        ds.cmd_settle_add(state, "510500.SH=6.0:1000")
        pos = state["positions"][0]
        assert pos["shares"] == 2000
        assert pos["units"] == 2
        assert state["cash"] < 0          # 交易已发生，记录现实
        assert "预算不足" in capsys.readouterr().out

    def test_implicit_shares_still_rejected(self, monkeypatch, capsys):
        monkeypatch.setattr(ds, "date", _FakeDate)
        monkeypatch.setattr(ds, "save_state", lambda s: None)
        state = ds._default_state()
        state["cash"] = 100.0
        state["positions"] = [self._pos()]
        ds.cmd_settle_add(state, "510500.SH=6.0")   # 无 :shares → 现算单位股数
        pos = state["positions"][0]
        assert pos["shares"] == 1000
        assert pos["units"] == 1
        assert state["cash"] == 100.0
        assert "现金不足" in capsys.readouterr().out


class TestCmdSettleHalfSpuRounding:
    """S51: 减半后 shares_per_unit 无整手 floor（对齐回测 reduce_shares turtle_core.py:847）。"""

    def test_half_keeps_spu_without_lot_floor(self, monkeypatch):
        monkeypatch.setattr(ds, "date", _FakeDate)
        monkeypatch.setattr(ds, "save_state", lambda s: None)
        state = ds._default_state()
        state["positions"] = [{
            "code": "510500.SH", "direction": "long", "entry_date": "2024-02-01",
            "entry_price": 5.0, "fill_price": 5.1, "avg_cost": 5.1,
            "shares": 20200, "shares_per_unit": 10100, "units": 3,
            "n_at_entry": 0.5, "trail_high": 8.0, "high_since_entry": 8.0,
            "half_closed": False, "protection_activated": True,
        }]
        ds.cmd_settle_half(state, "510500.SH=6.0")
        pos = state["positions"][0]
        assert pos["shares"] == 10100
        # 修复前 max(MIN_UNIT, (10100//2)//100*100) = 5000；回测 max(1, 10100*0.5) = 5050
        assert pos["shares_per_unit"] == 5050
        assert pos["half_closed"] is True


class TestRunBudgetWarning:
    """S51: run() 输出预算不足软告警（不缩股）。"""

    def test_budget_warning_printed_for_entry(self, monkeypatch, capsys):
        monkeypatch.setattr(ds, "date", _FakeDate)
        monkeypatch.setattr(ds, "ETFS", ["510500.SH", "518880.SH"])
        monkeypatch.setattr(ds, "check_data_freshness", lambda: date(2024, 3, 1))

        state = ds._default_state()
        state["last_signal_date"] = "2024-03-01"
        state["cash"] = 1000.0
        state["positions"] = [{
            "code": "518880.SH", "direction": "long", "entry_date": "2024-02-01",
            "entry_price": 10.0, "fill_price": 10.0, "avg_cost": 10.0,
            "shares": 10000, "shares_per_unit": 10000, "units": 1,
            "n_at_entry": 0.5, "trail_high": 10.0, "high_since_entry": 10.0,
            "half_closed": False, "protection_activated": False,
        }]
        monkeypatch.setattr(ds, "load_state", lambda: state)
        monkeypatch.setattr(ds, "save_state", lambda s: None)

        def fake_get_data(sym):
            if sym == "510500.SH":
                # 前 99 根 close=10 → entry_high_20=10；末根 close=10.5 突破
                return _make_ohlc_df(n=100, close=10.0, last_close=10.5,
                                     last_high=10.6, last_low=10.2)
            return _make_ohlc_df(n=100, close=10.0)
        monkeypatch.setattr(ds, "get_data_for", fake_get_data)

        ds.run()
        out = capsys.readouterr().out
        # equity = 1000 + 10000*10 = 101000 → 1300 股*10 = 13000 > cash 1000 → 告警
        assert "预算不足" in out
