"""
拉取 924 分析所需的指数日频估值数据
目标：创业板指 + 沪深300 + 中证500 + 上证50
时间范围：2024-01-01 至 2025-06-30
"""
import tushare as ts
import pandas as pd
from pathlib import Path

OUTPUT_DIR = Path("C:/py_学习/turtle_v2/data/index_valuation")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

pro = ts.pro_api()

# 目标指数
TARGETS = {
    "399006.SZ": "创业板指",
    "000300.SH": "沪深300",
    "000905.SH": "中证500",
    "000016.SH": "上证50",
}

START = "20240101"
END = "20250630"


def pull_index_dailybasic(ts_code: str):
    """拉取指数每日估值数据 (PE_TTM, PB_LF, etc.)"""
    df = pro.index_dailybasic(
        ts_code=ts_code,
        start_date=START,
        end_date=END,
        fields="ts_code,trade_date,pe,pe_ttm,pb",
    )
    return df if df is not None and not df.empty else pd.DataFrame()


def pull_index_daily(ts_code: str):
    """拉取指数每日行情 (成交额/涨跌幅)"""
    df = pro.index_daily(
        ts_code=ts_code,
        start_date=START,
        end_date=END,
        fields="ts_code,trade_date,close,vol,amount,pct_chg",
    )
    return df if df is not None and not df.empty else pd.DataFrame()


def main():
    all_basic = []
    all_daily = []

    for code, name in TARGETS.items():
        print(f"拉取 {name} ({code}) ...")

        basic = pull_index_dailybasic(code)
        if not basic.empty:
            basic["name"] = name
            all_basic.append(basic)
            print(f"  估值数据: {len(basic)} 条")
        else:
            print(f"  估值数据: 空!")

        daily = pull_index_daily(code)
        if not daily.empty:
            daily["name"] = name
            all_daily.append(daily)
            print(f"  行情数据: {len(daily)} 条")
        else:
            print(f"  行情数据: 空!")

    # 合并保存
    df_basic = pd.concat(all_basic, ignore_index=True)
    df_basic["trade_date"] = pd.to_datetime(df_basic["trade_date"], format="%Y%m%d")
    df_basic = df_basic.sort_values(["ts_code", "trade_date"])

    df_daily = pd.concat(all_daily, ignore_index=True)
    df_daily["trade_date"] = pd.to_datetime(df_daily["trade_date"], format="%Y%m%d")
    df_daily = df_daily.sort_values(["ts_code", "trade_date"])

    # 合并估值和行情
    df_merged = df_daily.merge(
        df_basic[["ts_code", "trade_date", "pe", "pe_ttm", "pb"]],
        on=["ts_code", "trade_date"],
        how="left",
    )

    out_basic = OUTPUT_DIR / "index_dailybasic.parquet"
    out_daily = OUTPUT_DIR / "index_daily.parquet"
    out_merged = OUTPUT_DIR / "index_merged.parquet"

    df_basic.to_parquet(out_basic, index=False)
    df_daily.to_parquet(out_daily, index=False)
    df_merged.to_parquet(out_merged, index=False)

    print(f"\n=== 保存完毕 ===")
    print(f"估值数据: {len(df_basic)} 条 -> {out_basic}")
    print(f"行情数据: {len(df_daily)} 条 -> {out_daily}")
    print(f"合并数据: {len(df_merged)} 条 -> {out_merged}")

    # 打印关键摘要
    print("\n=== 创业板指 关键日期 PE/PB ===")
    cyb = df_merged[df_merged["ts_code"] == "399006.SZ"].copy()
    key_dates = ["2024-02-05", "2024-09-19", "2024-09-24", "2024-09-27",
                 "2024-10-10", "2024-10-14", "2024-10-30", "2024-11-11",
                 "2024-12-31", "2025-01-10"]
    for d in key_dates:
        row = cyb[cyb["trade_date"] == d]
        if not row.empty:
            r = row.iloc[0]
            print(f"  {d}: PE_TTM={r['pe_ttm']:.2f}, PB={r['pb']:.2f}, "
                  f"close={r['close']:.1f}, pct_chg={r['pct_chg']:.2f}%, "
                  f"amount={r['amount']:.0f}万")
        else:
            nearby = cyb[cyb["trade_date"] <= d]
            if not nearby.empty:
                r = nearby.iloc[-1]
                print(f"  {d}: (无数据, 最近 {r['trade_date'].strftime('%Y-%m-%d')}) "
                      f"PE_TTM={r['pe_ttm']:.2f}, PB={r['pb']:.2f}")

    # 计算日频 PE 分位
    print("\n=== PE_TTM 统计 (2024-01 ~ 2025-06) ===")
    for code, name in TARGETS.items():
        sub = df_basic[df_basic["ts_code"] == code]
        if not sub.empty:
            pe_min = sub["pe_ttm"].min()
            pe_max = sub["pe_ttm"].max()
            pe_median = sub["pe_ttm"].median()
            pe_now = sub.iloc[-1]["pe_ttm"]
            rank = (sub["pe_ttm"] < pe_now).mean() * 100
            print(f"  {name}: PE_TTM min={pe_min:.1f} max={pe_max:.1f} "
                  f"median={pe_median:.1f} latest={pe_now:.1f} (rank={rank:.0f}%)")

    # 成交额放量计算
    print("\n=== 创业板指 924 前后成交额 ===")
    cyb_daily = df_daily[df_daily["ts_code"] == "399006.SZ"].sort_values("trade_date")
    cyb_daily = cyb_daily.set_index("trade_date")
    for lookback in [5, 20]:
        try:
            pos = cyb_daily.index.get_loc("2024-09-24")
            if isinstance(pos, slice):
                pos = pos.start
            prev = cyb_daily.iloc[max(0, pos - lookback):pos]
            if not prev.empty:
                avg_vol = prev["amount"].mean()
                vol_924 = cyb_daily.loc["2024-09-24", "amount"]
                print(f"  924 前{lookback}日均成交额: {avg_vol:.0f}万")
                print(f"  924 当日成交额: {vol_924:.0f}万")
                print(f"  放量倍数: {vol_924 / avg_vol:.2f}x")
        except Exception as e:
            print(f"  前{lookback}日: 计算失败 ({e})")


if __name__ == "__main__":
    main()
