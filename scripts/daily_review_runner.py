#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股游资×量化融合全自动每日复盘引擎 (V3 云端 GitHub Actions 专版)
运行时间：每个交易日 18:30 (北京时间 / UTC 10:30)
核心输出：
  - data/daily_data.json           (手机端 index.html 每次打开自动拉取)
  - data/archive/YYYY-MM-DD.json   (历史复盘快照)
  - data/archive/index.json        (历史日期下拉索引)

用法：
  python scripts/daily_review_runner.py                 # 实盘抓取当日数据（自动跳过非交易日）
  python scripts/daily_review_runner.py --date 20261218 --force
  python scripts/daily_review_runner.py --demo          # 生成示范数据集并验证全部打分/截断逻辑
"""

import argparse
import csv
import datetime
import json
import logging
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("daily_review_v3")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
ARCHIVE_DIR = os.path.join(DATA_DIR, "archive")

MAX_POOL_SIZE = 8
MAX_PER_SECTOR = 3
ARCHIVE_KEEP_DAYS = 90

SOE_BONUS_MAP: Dict[str, float] = {
    "北京央企": 2.0,
    "京属央企": 1.5,
    "非京央企": 1.0,
    "地方国企": 0.5,
    "民企/无实控人": 0.0,
}


# =========================================================
# 工具函数：北京时间、重试、配置加载
# =========================================================
def beijing_now() -> datetime.datetime:
    return datetime.datetime.utcnow() + datetime.timedelta(hours=8)


def retry_call(fn: Callable, *args, retries: int = 3, base_delay: float = 1.2, default=None, **kwargs):
    for i in range(retries):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            wait = base_delay * (i + 1) + random.uniform(0.1, 0.5)
            if i == retries - 1:
                logger.warning("调用 %s 最终失败: %s", getattr(fn, "__name__", str(fn)), exc)
                return default
            time.sleep(wait)
    return default


def safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or (isinstance(val, float) and np.isnan(val)):
            return default
        s = str(val).replace(",", "").replace("%", "").strip()
        if s in ("", "-", "--", "nan", "None"):
            return default
        return float(s)
    except Exception:
        return default


def load_soe_registry() -> Dict[str, dict]:
    path = os.path.join(DATA_DIR, "soe_registry.csv")
    mapping: Dict[str, dict] = {}
    if not os.path.exists(path):
        return mapping
    with open(path, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            code = str(row.get("code", "")).strip().zfill(6)
            if code:
                mapping[code] = {
                    "soe_tier": row.get("soe_tier", "民企/无实控人").strip() or "民企/无实控人",
                    "controller": row.get("controller", "").strip(),
                    "province": row.get("province", "").strip(),
                }
    return mapping


def load_json_file(filename: str, default: dict) -> dict:
    path = os.path.join(DATA_DIR, filename)
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        logger.warning("读取 %s 失败: %s", filename, exc)
        return default


# =========================================================
# 龙虎榜席位 T1–T4 真伪穿透引擎
# =========================================================
def evaluate_lhb_seats(
    seats: List[dict],
    total_amount_wan: float,
    youzi_cfg: dict,
) -> Tuple[float, str, str, bool, List[str]]:
    """
    返回: (score, tier_code, summary_tag, is_fatal_t4, seat_highlights)
    tier_code: "T1" | "T2" | "T3" | "T4" | "NONE"
    """
    if not seats:
        return 0.0, "NONE", "未登榜(以盘口封成比验伪)", False, []

    famous_list = youzi_cfg.get("famous_youzi", [])
    quant_keywords = youzi_cfg.get("quant_and_retail_warning", [])

    inst_net = 0.0
    north_net = 0.0
    youzi_net = 0.0
    lasa_buy = 0.0
    youzi_hits: List[str] = []
    do_t_hits: List[str] = []
    highlights: List[str] = []

    for s in seats:
        name = str(s.get("seat_name", ""))
        buy = safe_float(s.get("buy_amount", 0.0))
        sell = safe_float(s.get("sell_amount", 0.0))
        net = buy - sell
        max_side = max(buy, sell)
        min_side = min(buy, sell)
        symmetry = (min_side / max_side) if max_side > 0 else 0.0
        is_do_t = (symmetry >= 0.70 and (buy + sell) >= 2000.0)

        if "机构专用" in name:
            inst_net += net
        elif "沪股通" in name or "深股通" in name:
            north_net += net
        else:
            matched_alias = None
            for item in famous_list:
                if any(k in name for k in item.get("keywords", [])):
                    matched_alias = item.get("alias", name[:8])
                    break
            if matched_alias:
                youzi_net += net
                if abs(net) >= 800:
                    youzi_hits.append(f"{matched_alias}({net:+.0f}万)")

        if "拉萨" in name:
            lasa_buy += buy
        elif is_do_t or any(k in name for k in quant_keywords):
            if is_do_t:
                do_t_hits.append(f"{name[:10]}(对称度{symmetry*100:.0f}%)")

    if abs(inst_net) >= 500:
        highlights.append(f"机构{inst_net:+.0f}万")
    if abs(north_net) >= 500:
        highlights.append(f"北向{north_net:+.0f}万")
    highlights.extend(youzi_hits[:2])
    if do_t_hits:
        highlights.append(f"疑似倒T:{len(do_t_hits)}席")

    # T4: 机构+北向联合大额派发 -> 直接一票否决晋级
    if (inst_net + north_net) <= -5000.0:
        return (
            -2.0,
            "T4",
            f"T4主力集体派发(机构+北向净流出{inst_net + north_net:.0f}万)",
            True,
            highlights,
        )

    # T3: 量化倒T主导或纯拉萨散户接盘
    if len(do_t_hits) >= 2 or (
        total_amount_wan > 0
        and lasa_buy >= total_amount_wan * 0.08
        and youzi_net <= 0
        and inst_net <= 0
    ):
        return (
            -1.0,
            "T3",
            f"T3量化倒T/散户接盘预警({', '.join(do_t_hits[:2]) or '拉萨系主导'})",
            False,
            highlights,
        )

    # T1: 一线游资 + (机构或北向) 真合力锁仓共振
    if (youzi_net >= 1000.0 and (inst_net >= 1000.0 or north_net >= 1000.0)) or (
        inst_net >= 3000.0 and north_net >= 1000.0
    ):
        return (
            2.0,
            "T1",
            f"T1真合力锁仓({' + '.join(highlights[:3])})",
            False,
            highlights,
        )

    # T2: 单边强引导（知名游资锁仓或机构/北向单边大买）
    if youzi_net >= 1500.0:
        return (
            1.5,
            "T2",
            f"T2一线游资单边引导({', '.join(youzi_hits[:2])})",
            False,
            highlights,
        )
    if inst_net >= 2000.0 or north_net >= 1500.0:
        return (
            1.2,
            "T2",
            f"T2机构/北向净买背书({' / '.join(highlights[:2])})",
            False,
            highlights,
        )

    return 0.3, "T2", f"常规席位接力({' / '.join(highlights[:2]) or '无明显倒T'})", False, highlights


# =========================================================
# 技术均线与相对缩量芝麻点计算
# =========================================================
def calc_tech_metrics(hist_df: Optional[pd.DataFrame]) -> Optional[dict]:
    if hist_df is None or hist_df.empty or len(hist_df) < 35:
        return None
    df = hist_df.copy()
    close_col = "收盘" if "收盘" in df.columns else "close"
    vol_col = "成交量" if "成交量" in df.columns else "volume"
    high_col = "最高" if "最高" in df.columns else "high"
    open_col = "开盘" if "开盘" in df.columns else "open"

    closes = pd.to_numeric(df[close_col], errors="coerce").dropna().values
    vols = pd.to_numeric(df[vol_col], errors="coerce").dropna().values
    highs = pd.to_numeric(df[high_col], errors="coerce").dropna().values
    opens = pd.to_numeric(df[open_col], errors="coerce").dropna().values

    if len(closes) < 35:
        return None

    c = float(closes[-1])
    ma5 = float(np.mean(closes[-5:]))
    ma20 = float(np.mean(closes[-20:]))
    ma30 = float(np.mean(closes[-30:]))
    ma60 = float(np.mean(closes[-60:])) if len(closes) >= 60 else float(np.mean(closes))
    ma120 = float(np.mean(closes[-120:])) if len(closes) >= 120 else ma60
    ma250 = float(np.mean(closes[-250:])) if len(closes) >= 250 else ma120

    # 近3日均量 / 近20日单日峰值成交量（反量化“相对缩量芝麻点”核心指标）
    recent3_vol = float(np.mean(vols[-3:]))
    peak20_vol = float(np.max(vols[-20:])) if len(vols) >= 20 else float(np.max(vols))
    vol_ratio = round(recent3_vol / peak20_vol, 3) if peak20_vol > 0 else 1.0

    # 近60日涨幅与250日区间位置（防止历史顶部透支老龙）
    base60 = float(closes[-60]) if len(closes) >= 60 else float(closes[0])
    gain_60d = round((c - base60) / base60 * 100.0, 2) if base60 > 0 else 0.0
    max_250 = float(np.max(highs[-250:])) if len(highs) >= 250 else float(np.max(highs))
    min_250 = float(np.min(closes[-250:])) if len(closes) >= 250 else float(np.min(closes))
    pos_250 = (c - min_250) / (max_250 - min_250) if max_250 > min_250 else 0.5
    is_hist_top = (gain_60d >= 90.0 and pos_250 >= 0.92)

    # 《五步法》三不再计数（不再新高、不再高开、不再量价同增）
    no_new_high = bool(highs[-1] <= highs[-2])
    no_high_open = bool(opens[-1] <= closes[-2])
    no_vol_price = not (closes[-1] > closes[-2] and vols[-1] > vols[-2])
    three_no_count = int(no_new_high) + int(no_high_open) + int(no_vol_price)

    return {
        "close": round(c, 2),
        "ma5": round(ma5, 2),
        "ma20": round(ma20, 2),
        "ma30": round(ma30, 2),
        "ma60": round(ma60, 2),
        "ma120": round(ma120, 2),
        "ma250": round(ma250, 2),
        "vol_ratio_to_20d_peak": vol_ratio,
        "gain_60d": gain_60d,
        "is_historical_top": is_hist_top,
        "three_no_count": three_no_count,
    }


def select_top_with_sector_cap(items: List[dict], max_total: int = 8, max_per_sector: int = 3) -> List[dict]:
    items_sorted = sorted(items, key=lambda x: x["total_score"], reverse=True)
    selected: List[dict] = []
    sector_count: Dict[str, int] = {}
    for item in items_sorted:
        if len(selected) >= max_total:
            break
        sec = item.get("sector") or "综合"
        if sector_count.get(sec, 0) >= max_per_sector:
            continue
        selected.append(item)
        sector_count[sec] = sector_count.get(sec, 0) + 1
    for i, item in enumerate(selected, 1):
        item["rank"] = i
    return selected


def compute_market_temperature(
    total_amount_yi: float,
    up_count: int,
    down_count: int,
    zt_count: int,
    dt_count: int,
    seal_rate: float,
    max_boards: int,
) -> Tuple[int, str, str]:
    """计算 0-100°C 大盘情绪温度 + 环境定性 + 仓位红线"""
    total_stocks = max(1, up_count + down_count)
    up_ratio = up_count / total_stocks

    score = 0.0
    score += min(30.0, up_ratio * 45.0)
    score += min(25.0, (seal_rate / 100.0) * 28.0)
    score += min(20.0, (zt_count / 80.0) * 20.0)
    score -= min(15.0, (dt_count / 35.0) * 15.0)
    score += min(15.0, (max_boards / 6.0) * 15.0)
    if total_amount_yi >= 16000:
        score += 10.0
    elif total_amount_yi >= 12000:
        score += 5.0

    temp = int(max(5, min(98, round(score))))
    if total_amount_yi >= 16000 and seal_rate >= 70 and temp >= 65:
        return temp, "增量主升期", "5—7成（主线前排接力 + 趋势核心加仓）"
    if total_amount_yi >= 11500 and temp >= 35:
        return temp, "存量缩量博弈期", "严控 2—3 成试错，只买分歧承接、不追高开一致"
    return temp, "缩量退潮/冰点期", "≤ 1 成防守或空仓观望，严防高位核按钮"


# =========================================================
# 实盘 AkShare 抓取与双池构建主流程
# =========================================================
def is_trading_day(ak, trade_date_yyyymmdd: str) -> bool:
    df = retry_call(ak.tool_trade_date_hist_sina, retries=3, default=None)
    if df is None or df.empty:
        # 兜底：至少跳过周末
        dt = datetime.datetime.strptime(trade_date_yyyymmdd, "%Y%m%d")
        return dt.weekday() < 5
    dates = {pd.to_datetime(d).strftime("%Y%m%d") for d in df["trade_date"].tolist()}
    return trade_date_yyyymmdd in dates


def fetch_indices_ak(ak) -> List[dict]:
    targets = [
        ("000001", "上证指数", "sh000001"),
        ("399001", "深证成指", "sz399001"),
        ("399006", "创业板指", "sz399006"),
        ("000688", "科创50", "sh000688"),
    ]
    results = []
    df_em = retry_call(ak.stock_zh_index_spot_em, retries=2, default=None)
    if df_em is not None and not df_em.empty:
        code_map = {str(r["代码"]).strip(): r for _, r in df_em.iterrows()}
        for code, name, _ in targets:
            r = code_map.get(code)
            if r is not None:
                results.append({
                    "name": name,
                    "code": code,
                    "close": round(safe_float(r.get("最新价")), 2),
                    "pct_chg": round(safe_float(r.get("涨跌幅")), 2),
                })
    if len(results) == 4:
        return results

    # 兜底接口：新浪日线最近一日
    results = []
    for code, name, sina_sym in targets:
        df_h = retry_call(ak.stock_zh_index_daily_em, symbol=sina_sym, retries=2, default=None)
        if df_h is not None and len(df_h) >= 2:
            c1 = safe_float(df_h.iloc[-1]["close"])
            c0 = safe_float(df_h.iloc[-2]["close"])
            pct = round((c1 - c0) / c0 * 100.0, 2) if c0 > 0 else 0.0
            results.append({"name": name, "code": code, "close": round(c1, 2), "pct_chg": pct})
        else:
            results.append({"name": name, "code": code, "close": 0.0, "pct_chg": 0.0})
    return results


def fetch_single_kline(ak, code: str, end_date: str) -> Tuple[str, Optional[dict]]:
    start_date = (datetime.datetime.strptime(end_date, "%Y%m%d") - datetime.timedelta(days=430)).strftime("%Y%m%d")
    time.sleep(random.uniform(0.08, 0.25))
    df = retry_call(
        ak.stock_zh_a_hist,
        symbol=code,
        period="daily",
        start_date=start_date,
        end_date=end_date,
        adjust="qfq",
        retries=2,
        base_delay=1.0,
        default=None,
    )
    return code, calc_tech_metrics(df)


def fetch_lhb_seats_for_code(ak, code: str, trade_date: str) -> List[dict]:
    seats: Dict[str, dict] = {}
    for flag in ("买入", "卖出"):
        time.sleep(random.uniform(0.08, 0.2))
        df = retry_call(
            ak.stock_lhb_stock_detail_em,
            symbol=code,
            date=trade_date,
            flag=flag,
            retries=2,
            default=None,
        )
        if df is None or df.empty:
            continue
        for _, r in df.iterrows():
            sname = str(r.get("交易营业部名称", "")).strip()
            if not sname:
                continue
            buy_wan = safe_float(r.get("买入金额", 0.0)) / 1e4
            sell_wan = safe_float(r.get("卖出金额", 0.0)) / 1e4
            if sname not in seats:
                seats[sname] = {"seat_name": sname, "buy_amount": 0.0, "sell_amount": 0.0}
            seats[sname]["buy_amount"] = max(seats[sname]["buy_amount"], round(buy_wan, 1))
            seats[sname]["sell_amount"] = max(seats[sname]["sell_amount"], round(sell_wan, 1))
    return list(seats.values())


def run_live_pipeline(trade_date_yyyymmdd: str, force: bool = False) -> Optional[dict]:
    import akshare as ak

    if not force and not is_trading_day(ak, trade_date_yyyymmdd):
        logger.info("%s 为非交易日，跳过本次跑盘（可用 --force 强制运行）。", trade_date_yyyymmdd)
        return None

    date_iso = f"{trade_date_yyyymmdd[:4]}-{trade_date_yyyymmdd[4:6]}-{trade_date_yyyymmdd[6:]}"
    logger.info("开始执行 V3 每日复盘流水线: %s", date_iso)

    soe_map = load_soe_registry()
    youzi_cfg = load_json_file("youzi_seats.json", {})
    overrides = load_json_file("manual_overrides.json", {})

    manual_bl_map = {
        str(x["code"]).zfill(6): x["reason"]
        for x in overrides.get("manual_blacklist", [])
    }
    catalyst_map = overrides.get("catalyst_bonus", {})
    cancel_codes = set(overrides.get("cancel_buyback_codes", []))
    a50_codes = set(overrides.get("a50_or_long_cap_codes", []))
    focus_lurk_codes = set(overrides.get("focus_lurk_codes", []))

    # 1. 大盘指数与全市场快照
    indices = fetch_indices_ak(ak)
    spot_df = retry_call(ak.stock_zh_a_spot_em, retries=3, default=None)
    if spot_df is None or spot_df.empty:
        raise RuntimeError("全市场现货快照 ak.stock_zh_a_spot_em 抓取失败，终止本次更新以保护历史数据。")

    spot_df["code"] = spot_df["代码"].astype(str).str.strip().str.zfill(6)
    spot_df["name"] = spot_df["名称"].astype(str).str.strip()
    spot_df["close"] = pd.to_numeric(spot_df["最新价"], errors="coerce")
    spot_df["pct_chg"] = pd.to_numeric(spot_df["涨跌幅"], errors="coerce")
    spot_df["amount"] = pd.to_numeric(spot_df["成交额"], errors="coerce").fillna(0.0)
    spot_df["turnover"] = pd.to_numeric(spot_df["换手率"], errors="coerce").fillna(0.0)
    spot_df["float_mv"] = pd.to_numeric(spot_df["流通市值"], errors="coerce").fillna(0.0)
    spot_df["pe_ttm"] = pd.to_numeric(spot_df["市盈率-动态"], errors="coerce").fillna(0.0)
    if "60日涨跌幅" in spot_df.columns:
        spot_df["gain_60d_spot"] = pd.to_numeric(spot_df["60日涨跌幅"], errors="coerce").fillna(0.0)
    else:
        spot_df["gain_60d_spot"] = 0.0

    valid_spot = spot_df[spot_df["close"].notna() & (spot_df["close"] > 0)].copy()
    total_amount_yi = round(float(valid_spot["amount"].sum()) / 1e8, 0)
    up_count = int((valid_spot["pct_chg"] > 0).sum())
    down_count = int((valid_spot["pct_chg"] < 0).sum())
    dt_count = int((valid_spot["pct_chg"] <= -9.8).sum())

    spot_lookup = {r["code"]: r for _, r in valid_spot.iterrows()}

    # 2. 涨停池与炸板池
    zt_df = retry_call(ak.stock_zt_pool_em, date=trade_date_yyyymmdd, retries=3, default=pd.DataFrame())
    zb_df = retry_call(ak.stock_zt_pool_zbgc_em, date=trade_date_yyyymmdd, retries=2, default=pd.DataFrame())

    zt_count = len(zt_df) if zt_df is not None else 0
    broken_count = len(zb_df) if zb_df is not None else 0
    seal_rate = round(zt_count / (zt_count + broken_count) * 100.0, 1) if (zt_count + broken_count) > 0 else 0.0
    max_boards = int(pd.to_numeric(zt_df["连板数"], errors="coerce").max()) if (zt_df is not None and not zt_df.empty and "连板数" in zt_df.columns) else 1

    # 3. 龙虎榜总表（找出今日上榜股票集合）
    lhb_df = retry_call(
        ak.stock_lhb_detail_em,
        start_date=trade_date_yyyymmdd,
        end_date=trade_date_yyyymmdd,
        retries=2,
        default=pd.DataFrame(),
    )
    lhb_codes = set()
    if lhb_df is not None and not lhb_df.empty and "代码" in lhb_df.columns:
        lhb_codes = {str(c).strip().zfill(6) for c in lhb_df["代码"].tolist()}
    logger.info("涨停 %d 只 | 炸板 %d 只 | 封板率 %.1f%% | 龙虎榜 %d 只", zt_count, broken_count, seal_rate, len(lhb_codes))

    # 4. 自动构建排雷黑名单 (Global Veto)
    blacklist: List[dict] = []
    bl_seen = set()
    for code, reason in manual_bl_map.items():
        r = spot_lookup.get(code)
        blacklist.append({
            "code": code,
            "name": r["name"] if r is not None else code,
            "tag": "人工终审/辟谣",
            "reason": reason,
        })
        bl_seen.add(code)

    # 1元面值退市红线扫描
    penny_df = valid_spot[(valid_spot["close"] <= 1.05) & (~valid_spot["name"].str.contains("ST", case=False))].head(4)
    for _, r in penny_df.iterrows():
        if r["code"] not in bl_seen:
            blacklist.append({
                "code": r["code"],
                "name": r["name"],
                "tag": "面值退市红线",
                "reason": f"收盘 {r['close']:.2f} 元逼近/跌破1元面值线，严格一票否决",
            })
            bl_seen.add(r["code"])

    # 高位死亡换手滞涨扫描 (换手>=32%, 60日涨>=60%, 当日转跌)
    death_turn_df = valid_spot[
        (valid_spot["turnover"] >= 32.0)
        & (valid_spot["gain_60d_spot"] >= 50.0)
        & (valid_spot["pct_chg"] <= -2.0)
        & (~valid_spot["name"].str.contains("ST", case=False))
    ].sort_values("turnover", ascending=False).head(5)
    for _, r in death_turn_df.iterrows():
        if r["code"] not in bl_seen:
            blacklist.append({
                "code": r["code"],
                "name": r["name"],
                "tag": "高位死亡换手",
                "reason": f"换手率高达 {r['turnover']:.1f}% 且收跌 {r['pct_chg']:.2f}%，筹码松动防踩踏",
            })
            bl_seen.add(r["code"])

    # 5. 一进二打板池初筛 (首板 + 非ST + 非14:30尾盘偷袭 + 换手<=25%)
    pool_a_pre: List[dict] = []
    sector_zt_counts: Dict[str, int] = {}
    if zt_df is not None and not zt_df.empty:
        if "所属行业" in zt_df.columns:
            sector_zt_counts = zt_df["所属行业"].astype(str).value_counts().to_dict()
        for _, r in zt_df.iterrows():
            code = str(r.get("代码", "")).strip().zfill(6)
            name = str(r.get("名称", "")).strip()
            boards = int(safe_float(r.get("连板数", 1), 1))
            broken_times = int(safe_float(r.get("炸板次数", 0), 0))
            first_time = str(r.get("首次封板时间", "100000")).strip().zfill(6)
            turnover = safe_float(r.get("换手率", 0.0))
            close_px = safe_float(r.get("最新价", 0.0))

            if "ST" in name.upper() or code in manual_bl_map or close_px <= 1.10:
                continue
            if boards != 1:
                continue
            if first_time >= "143000":  # 剔除黑铁级尾盘偷袭板
                continue
            if turnover > 25.0 or broken_times >= 4:
                continue

            pool_a_pre.append({
                "code": code,
                "name": name,
                "sector": str(r.get("所属行业", "综合")).strip() or "综合",
                "close": round(close_px, 2),
                "pct_chg": round(safe_float(r.get("涨跌幅", 10.0)), 2),
                "amount_wan": round(safe_float(r.get("成交额", 0.0)) / 1e4, 1),
                "float_mv_wan": round(safe_float(r.get("流通市值", 0.0)) / 1e4, 1),
                "seal_wan": round(safe_float(r.get("封板资金", 0.0)) / 1e4, 1),
                "turnover": round(turnover, 2),
                "first_seal_time": f"{first_time[:2]}:{first_time[2:4]}:{first_time[4:6]}",
                "broken_times": broken_times,
                "board_type": "双创20cm" if code.startswith(("30", "68")) else "主板10%",
            })

    # 6. 趋势潜伏池初筛（高速向量化海选 Top 110，避免 5000 次 K 线请求超时）
    lurk_mask = (
        (~valid_spot["name"].str.contains("ST|退", case=False))
        & (valid_spot["close"] > 2.0)
        & (valid_spot["pct_chg"] >= -6.0)
        & (valid_spot["pct_chg"] <= 5.5)
        & (valid_spot["amount"] >= 1.2e8)
        & (valid_spot["turnover"] >= 0.6)
        & (valid_spot["turnover"] <= 12.0)
        & (valid_spot["pe_ttm"] > 0)
        & (valid_spot["pe_ttm"] <= 120.0)
        & (valid_spot["gain_60d_spot"] >= -12.0)
        & (valid_spot["gain_60d_spot"] <= 55.0)
    )
    lurk_df = valid_spot[lurk_mask].copy()
    lurk_df["soe_bonus_tmp"] = lurk_df["code"].map(lambda c: SOE_BONUS_MAP.get(soe_map.get(c, {}).get("soe_tier", "民企/无实控人"), 0.0))
    lurk_df["focus_flag"] = lurk_df["code"].isin(focus_lurk_codes | cancel_codes | a50_codes).astype(int)
    lurk_df["rank_key"] = lurk_df["focus_flag"] * 10 + lurk_df["soe_bonus_tmp"] * 3 + np.log1p(lurk_df["amount"] / 1e8)
    lurk_shortlist_codes = lurk_df.sort_values("rank_key", ascending=False)["code"].head(100).tolist()
    # 确保人工关注池里的非黑名单票都进入 K 线体检
    for fc in focus_lurk_codes:
        if fc in spot_lookup and fc not in lurk_shortlist_codes and fc not in manual_bl_map:
            lurk_shortlist_codes.append(fc)

    # 7. 并发抓取候选池 K 线（池A + 池B，总计约 120~160 只，约 35~60 秒跑完）
    all_kline_codes = list({x["code"] for x in pool_a_pre} | set(lurk_shortlist_codes))
    logger.info("准备并发拉取 %d 只候选标的的 260 日均线与缩量特征...", len(all_kline_codes))
    tech_map: Dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(fetch_single_kline, ak, c, trade_date_yyyymmdd): c for c in all_kline_codes}
        for fut in as_completed(futures):
            code, metrics = fut.result()
            if metrics is not None:
                tech_map[code] = metrics
    logger.info("成功计算 %d 只候选标的的技术均线与相对缩量指标", len(tech_map))

    # 8. 为池A上榜标的抓龙虎榜席位，并组装【龙虎榜雷达】
    lhb_radar_bull: List[dict] = []
    lhb_radar_warn: List[dict] = []
    pool_a_scored: List[dict] = []

    for item in pool_a_pre:
        code = item["code"]
        soe_info = soe_map.get(code, {"soe_tier": "民企/无实控人", "controller": "民营/市场化"})
        soe_tier = soe_info["soe_tier"]
        soe_bonus = SOE_BONUS_MAP.get(soe_tier, 0.0)
        tech = tech_map.get(code)

        # 龙虎榜席位穿透
        seats = fetch_lhb_seats_for_code(ak, code, trade_date_yyyymmdd) if code in lhb_codes else []
        lhb_score, lhb_tier, lhb_tag, is_fatal_t4, seat_highlights = evaluate_lhb_seats(
            seats, item["amount_wan"], youzi_cfg
        )

        if is_fatal_t4:
            lhb_radar_warn.append({"code": code, "name": item["name"], "tag": lhb_tag})
            if code not in bl_seen:
                blacklist.append({"code": code, "name": item["name"], "tag": "T4机构北向派发", "reason": lhb_tag})
                bl_seen.add(code)
            continue
        if lhb_tier == "T3":
            lhb_radar_warn.append({"code": code, "name": item["name"], "tag": lhb_tag})
        elif lhb_tier in ("T1", "T2") and lhb_score >= 1.2:
            lhb_radar_bull.append({"code": code, "name": item["name"], "tag": lhb_tag, "tier": lhb_tier})

        seal_to_amount = round(item["seal_wan"] / item["amount_wan"] * 100.0, 1) if item["amount_wan"] > 0 else 0.0
        seal_to_float = round(item["seal_wan"] / item["float_mv_wan"] * 100.0, 2) if item["float_mv_wan"] > 0 else 0.0
        sec_zt = sector_zt_counts.get(item["sector"], 1)

        # 战法基础分 (10.0分)
        cat_info = catalyst_map.get(code, {})
        score_cat = min(2.0, safe_float(cat_info.get("score", 1.3), 1.3))
        gain60 = tech["gain_60d"] if tech else 15.0
        is_top = tech["is_historical_top"] if tech else False
        score_pos = 2.0 if (not is_top and gain60 < 45) else 1.0

        score_seal = 0.0
        if seal_to_amount >= 30.0 or seal_to_float >= 4.0:
            score_seal += 1.2
        elif seal_to_amount >= 15.0 or seal_to_float >= 2.0:
            score_seal += 0.7
        else:
            score_seal += 0.3
        if 3.0 <= item["turnover"] <= 18.0:
            score_seal += 0.8
        elif item["turnover"] <= 22.0:
            score_seal += 0.4

        score_sec = 1.2 if sec_zt >= 4 else (0.8 if sec_zt >= 2 else 0.4)
        if item["board_type"] == "双创20cm" and item["float_mv_wan"] <= 600000:
            score_sec = min(2.0, score_sec + 0.8)
        else:
            score_sec = min(2.0, score_sec + 0.5)

        if tech:
            score_trend = 2.0 if (tech["close"] >= tech["ma250"] and tech["close"] >= tech["ma60"]) else (1.3 if tech["close"] >= tech["ma20"] else 0.7)
            ma5_px = tech["ma5"]
        else:
            score_trend = 1.2
            ma5_px = round(item["close"] * 0.94, 2)

        strategy_score = round(score_cat + score_pos + score_seal + score_sec + score_trend, 2)
        total_score = round(strategy_score + soe_bonus + lhb_score, 2)

        pool_a_scored.append({
            "code": code,
            "name": item["name"],
            "sector": item["sector"],
            "board_type": item["board_type"],
            "close": item["close"],
            "pct_chg": item["pct_chg"],
            "turnover": item["turnover"],
            "first_seal_time": item["first_seal_time"],
            "seal_amount_wan": item["seal_wan"],
            "seal_to_amount": seal_to_amount,
            "seal_to_float": seal_to_float,
            "sector_zt_count": sec_zt,
            "soe_tier": soe_tier,
            "controller": soe_info.get("controller", ""),
            "soe_bonus": soe_bonus,
            "lhb_tier": lhb_tier,
            "lhb_score": lhb_score,
            "lhb_tag": lhb_tag,
            "seat_highlights": seat_highlights,
            "strategy_score": strategy_score,
            "total_score": total_score,
            "ma5": ma5_px,
            "catalyst": cat_info.get("note", f"{item['sector']}首板活口(板块涨停{sec_zt}只)，首封{item['first_seal_time']}"),
            "plan": (
                f"封成比{seal_to_amount}% / 封流比{seal_to_float}%。次日9:20-9:25盯平开~+3.5%良性承接"
                f"（高开>=5%缩量一致防量化砸盘不追）；分歧回踩分时均价线转强试错，破5日线({ma5_px})或30分钟三死叉止损。"
            ),
            "status": "待观察",
        })

    pool_1to2 = select_top_with_sector_cap(pool_a_scored, MAX_POOL_SIZE, MAX_PER_SECTOR)

    # 9. 构建【趋势潜伏选股池】(严格 <= 8 支)
    zt_code_set = {x["code"] for x in pool_a_pre}
    pool_b_scored: List[dict] = []
    for code in lurk_shortlist_codes:
        if code in zt_code_set or code in manual_bl_map:
            continue
        r = spot_lookup.get(code)
        tech = tech_map.get(code)
        if r is None or tech is None:
            continue
        if tech["is_historical_top"]:
            continue
        # 剔除跌入 2-3 空头区间 (60下方且60<120)
        if tech["close"] < tech["ma60"] and tech["ma60"] < tech["ma120"]:
            continue
        # 必须大周期站稳250日年线附近且在60日线暖空气带
        if not (tech["close"] >= tech["ma250"] * 0.97 and tech["close"] >= tech["ma60"] * 0.97):
            continue
        # 回踩 20/30 日均线窗口
        d20 = (tech["close"] - tech["ma20"]) / tech["ma20"] if tech["ma20"] > 0 else 9.0
        d30 = (tech["close"] - tech["ma30"]) / tech["ma30"] if tech["ma30"] > 0 else 9.0
        if not ((-0.03 <= d20 <= 0.05) or (-0.03 <= d30 <= 0.05)):
            continue

        soe_info = soe_map.get(code, {"soe_tier": "民企/无实控人", "controller": "民营/市场化"})
        soe_tier = soe_info["soe_tier"]
        soe_bonus = SOE_BONUS_MAP.get(soe_tier, 0.0)
        has_cancel = code in cancel_codes
        has_a50 = code in a50_codes
        extra_bonus = (1.0 if has_cancel else 0.0) + (0.5 if has_a50 else 0.0)

        cat_info = catalyst_map.get(code, {})
        score_cat = min(2.0, safe_float(cat_info.get("score", 1.4), 1.4))
        score_cycle = 2.0 if (tech["close"] >= tech["ma250"] and tech["ma60"] >= tech["ma120"]) else 1.4
        vr = tech["vol_ratio_to_20d_peak"]
        score_vol = 2.0 if vr <= 0.30 else (1.4 if vr <= 0.45 else 0.8)
        score_odds = 2.0 if (-0.015 <= d20 <= 0.025 or -0.015 <= d30 <= 0.025) else 1.3
        pe = safe_float(r.get("pe_ttm", 30.0))
        score_fund = 1.8 if (0 < pe <= 35) else (1.3 if (0 < pe <= 70) else 0.8)

        strategy_score = round(score_cat + score_cycle + score_vol + score_odds + score_fund, 2)
        total_score = round(strategy_score + soe_bonus + extra_bonus, 2)

        tags = []
        if has_cancel:
            tags.append("100%真注销回购")
        if has_a50:
            tags.append("A50/长线托底")
        if vr <= 0.30:
            tags.append("相对缩量芝麻点")
        if not tags:
            tags.append("2+3年线多头回踩")

        support_px = round(min(tech["ma20"], tech["ma30"]), 2)
        sector_guess = "央企/政策趋势" if soe_bonus >= 1.0 else "产业硬逻辑趋势"
        if code in ("688072", "300604", "688535"):
            sector_guess = "自主半导体设备/材料"
        elif code in ("300962", "600100", "003816"):
            sector_guess = "核技术/核电央企"
        elif code in ("600025", "600396"):
            sector_guess = "防御电力/水电"
        elif code in ("600309", "300470"):
            sector_guess = "真注销回购中军"

        pool_b_scored.append({
            "code": code,
            "name": r["name"],
            "sector": sector_guess,
            "board_type": "双创20cm" if code.startswith(("30", "68")) else "主板10%",
            "close": tech["close"],
            "pct_chg": round(safe_float(r.get("pct_chg", 0.0)), 2),
            "pe_ttm": round(pe, 1),
            "vol_ratio_pct": round(vr * 100.0, 1),
            "ma20": tech["ma20"],
            "ma30": tech["ma30"],
            "ma250": tech["ma250"],
            "three_no_count": tech["three_no_count"],
            "soe_tier": soe_tier,
            "controller": soe_info.get("controller", ""),
            "soe_bonus": soe_bonus,
            "extra_bonus": extra_bonus,
            "has_cancel_buyback": has_cancel,
            "in_a50": has_a50,
            "safety_tags": tags,
            "strategy_score": strategy_score,
            "total_score": total_score,
            "catalyst": cat_info.get("note", f"站稳250日年线({tech['ma250']})及2+3暖空气带，近3日均量降至20日峰值{vr*100:.0f}%"),
            "plan": (
                f"回踩20/30日线({tech['ma20']}/{tech['ma30']})缩量企稳分批潜伏，不追早盘第一波脉冲；"
                f"波段硬防守看{support_px}与年线({tech['ma250']})，主升段严守'三不再'分批止盈。"
            ),
            "status": "待观察",
        })

    pool_lurk = select_top_with_sector_cap(pool_b_scored, MAX_POOL_SIZE, MAX_PER_SECTOR)

    # 10. 汇总大盘温度与央国企风口统计
    temp, regime, pos_advice = compute_market_temperature(
        total_amount_yi, up_count, down_count, zt_count, dt_count, seal_rate, max_boards
    )

    soe_stats = {
        "pool_1to2_soe_count": sum(1 for x in pool_1to2 if x["soe_bonus"] > 0),
        "pool_1to2_bj_central": sum(1 for x in pool_1to2 if x["soe_tier"] in ("北京央企", "京属央企")),
        "pool_lurk_soe_count": sum(1 for x in pool_lurk if x["soe_bonus"] > 0),
        "pool_lurk_bj_central": sum(1 for x in pool_lurk if x["soe_tier"] in ("北京央企", "京属央企")),
    }

    payload = {
        "version": "V3-AUTO",
        "trade_date": date_iso,
        "generated_at": beijing_now().strftime("%Y-%m-%d %H:%M:%S CST"),
        "source": "GitHub Actions · AkShare 自动跑盘",
        "market": {
            "indices": indices,
            "total_amount_yi": total_amount_yi,
            "up_count": up_count,
            "down_count": down_count,
            "zt_count": zt_count,
            "dt_count": dt_count,
            "broken_count": broken_count,
            "seal_rate": seal_rate,
            "max_boards": max_boards,
            "temperature": temp,
            "regime": regime,
            "position_cap": pos_advice,
            "macro_notes": overrides.get("macro_calendar_notes", []),
        },
        "soe_stats": soe_stats,
        "lhb_radar": {
            "bull_lock": lhb_radar_bull[:6],
            "warn_trap": lhb_radar_warn[:6],
        },
        "pool_1to2": pool_1to2,
        "pool_lurk": pool_lurk,
        "blacklist": blacklist[:12],
    }
    return payload


# =========================================================
# 示范模式（本地无网或初始化仓库时生成高保真 V3 示范数据）
# =========================================================
def build_demo_payload(date_iso: str = "2026-12-18") -> dict:
    pool_1to2 = [
        {
            "rank": 1, "code": "300086", "name": "康芝药业", "sector": "海南自贸港", "board_type": "双创20cm",
            "close": 4.62, "pct_chg": 20.0, "turnover": 20.36, "first_seal_time": "09:56:12",
            "seal_amount_wan": 9850, "seal_to_amount": 28.4, "seal_to_float": 4.73, "sector_zt_count": 9,
            "soe_tier": "民企/无实控人", "controller": "民营/20cm小盘弹性先锋", "soe_bonus": 0.0,
            "lhb_tier": "T1", "lhb_score": 2.0,
            "lhb_tag": "T1真合力锁仓(机构+5845万 & 章盟主+2457万)",
            "seat_highlights": ["机构+5845万", "章盟主+2457万"],
            "strategy_score": 9.3, "total_score": 11.3, "ma5": 4.15,
            "catalyst": "海南封关一周年+新增20国免签；20.8亿极小盘，唯一获机构+一线游资双锁仓的20cm先锋。",
            "plan": "9:20-9:25盯平开~+4%良性承接，看海马汽车稳住板块情绪；盘中急杀回踩分时均价线转强试错，跌破5日线(4.15)无条件止损。",
            "status": "重点盯"
        },
        {
            "rank": 2, "code": "002017", "name": "东信和平", "sector": "电科系/AI网安", "board_type": "主板10%",
            "close": 18.46, "pct_chg": 10.01, "turnover": 15.58, "first_seal_time": "10:18:05",
            "seal_amount_wan": 14200, "seal_to_amount": 9.1, "seal_to_float": 1.33, "sector_zt_count": 5,
            "soe_tier": "京属央企", "controller": "国务院国资委/中国电科", "soe_bonus": 1.5,
            "lhb_tier": "NONE", "lhb_score": 0.0,
            "lhb_tag": "未登榜(以盘口量价良性验伪)",
            "seat_highlights": ["电科系高低切活口"],
            "strategy_score": 8.6, "total_score": 10.1, "ma5": 16.92,
            "catalyst": "周末美股Anthropic破2万亿+网安普涨超5%预期差；避开高位电科网安与高PE电科芯片，无异动监管压制。",
            "plan": "盯电科系高低切节奏；平开~+3.5%放量承接优，忌缩量硬顶遭量化砸盘，防守5日线(16.92)。",
            "status": "待观察"
        },
        {
            "rank": 3, "code": "603360", "name": "百傲化学", "sector": "自主半导体材料", "board_type": "主板10%",
            "close": 24.85, "pct_chg": 10.0, "turnover": 3.89, "first_seal_time": "10:09:40",
            "seal_amount_wan": 11500, "seal_to_amount": 36.1, "seal_to_float": 3.12, "sector_zt_count": 8,
            "soe_tier": "民企/无实控人", "controller": "民营/高度锁仓筹码", "soe_bonus": 0.0,
            "lhb_tier": "T1", "lhb_score": 1.8,
            "lhb_tag": "T1真合力锁仓(北向沪股通+1144万 & 游资锁仓)",
            "seat_highlights": ["北向+1144万", "换手仅3.89%"],
            "strategy_score": 8.2, "total_score": 10.0, "ma5": 22.80,
            "catalyst": "科技大票普跌日逆势低换手封板，不在A50剔除名单且非纯存储，享受自主设备材料修复预期差。",
            "plan": "若早盘受存储链拖累出现分歧低开/平开，放量站稳分时均价线具备穿越潜力，防守5日线(22.80)。",
            "status": "重点盯"
        },
        {
            "rank": 4, "code": "000888", "name": "峨眉山A", "sector": "跨年文旅", "board_type": "主板10%",
            "close": 14.28, "pct_chg": 10.02, "turnover": 9.42, "first_seal_time": "09:48:33",
            "seal_amount_wan": 23500, "seal_to_amount": 41.2, "seal_to_float": 3.15, "sector_zt_count": 5,
            "soe_tier": "地方国企", "controller": "乐山市国资委", "soe_bonus": 0.5,
            "lhb_tier": "T2", "lhb_score": 0.8,
            "lhb_tag": "T2强封单引导(收盘封单2.35亿全市场前三)",
            "seat_highlights": ["封单2.35亿", "封成比41.2%"],
            "strategy_score": 8.5, "total_score": 9.8, "ma5": 13.10,
            "catalyst": "2027元旦火车票开售+跨年烟花搜索大增376%，筹码远比换手31%的西安饮食干净，最顺手承接海南溢出消费量能。",
            "plan": "看弱转强+1%~+3.5%换手晋级2板，同步看凯撒旅业/海汽集团梯队联动，破5日线(13.10)撤退。",
            "status": "待观察"
        },
        {
            "rank": 5, "code": "002642", "name": "荣联科技", "sector": "AI应用/算力服务", "board_type": "主板10%",
            "close": 9.68, "pct_chg": 10.0, "turnover": 14.20, "first_seal_time": "10:32:18",
            "seal_amount_wan": 8600, "seal_to_amount": 18.7, "seal_to_float": 1.65, "sector_zt_count": 5,
            "soe_tier": "地方国企", "controller": "济宁高新区国资", "soe_bonus": 0.5,
            "lhb_tier": "T2", "lhb_score": 1.4,
            "lhb_tag": "T2机构真金白银净买背书(机构+5743万)",
            "seat_highlights": ["机构+5743万"],
            "strategy_score": 7.8, "total_score": 9.7, "ma5": 8.85,
            "catalyst": "AI智能体/企业级算力服务映射，龙虎榜获机构大额净买入5743万，筹码质量优于纯游资偷袭板。",
            "plan": "盯早盘高开分歧回踩分时均线承接，不追超过+5%缩量一致，防守5日线(8.85)。",
            "status": "待观察"
        },
        {
            "rank": 6, "code": "600396", "name": "华电辽能", "sector": "寒潮电力防御", "board_type": "主板10%",
            "close": 3.85, "pct_chg": 10.0, "turnover": 7.85, "first_seal_time": "10:41:20",
            "seal_amount_wan": 9200, "seal_to_amount": 26.5, "seal_to_float": 1.62, "sector_zt_count": 4,
            "soe_tier": "京属央企", "controller": "国务院国资委/中国华电集团", "soe_bonus": 1.5,
            "lhb_tier": "NONE", "lhb_score": 0.0,
            "lhb_tag": "未登榜(低位首板封成比26.5%)",
            "seat_highlights": ["京属华电系", "低位补涨"],
            "strategy_score": 7.8, "total_score": 9.3, "ma5": 3.52,
            "catalyst": "气象台大风/冰冻/低温/暴雪四预警+冬季用电负荷创14.64亿千瓦新高，位置远低于高热区的大连热电。",
            "plan": "属大盘科技分化时的防御跷跷板，平开~+3%回踩承接可试错，防守5日线(3.52)。",
            "status": "待观察"
        },
        {
            "rank": 7, "code": "002255", "name": "海陆重工", "sector": "核电设备/核聚变", "board_type": "主板10%",
            "close": 7.92, "pct_chg": 10.0, "turnover": 11.40, "first_seal_time": "11:05:10",
            "seal_amount_wan": 8400, "seal_to_amount": 21.0, "seal_to_float": 1.55, "sector_zt_count": 4,
            "soe_tier": "民企/无实控人", "controller": "核聚变核心设备商", "soe_bonus": 0.0,
            "lhb_tier": "NONE", "lhb_score": 0.0,
            "lhb_tag": "未登榜(无异动监管包袱)",
            "seat_highlights": ["低位首板", "无异动压制"],
            "strategy_score": 8.4, "total_score": 8.4, "ma5": 7.25,
            "catalyst": "十三部门核技术政策+1月合肥核聚变大会预期；位置显著低于已发异动的中广核技，承接核电外溢资金。",
            "plan": "观察中广核技分歧时能否接棒成为主板低位活口，不追高开一致，防守5日线(7.25)。",
            "status": "待观察"
        },
        {
            "rank": 8, "code": "002163", "name": "海南发展", "sector": "海南自贸港", "board_type": "主板10%",
            "close": 11.18, "pct_chg": 10.04, "turnover": 12.60, "first_seal_time": "10:12:45",
            "seal_amount_wan": 10800, "seal_to_amount": 22.4, "seal_to_float": 1.25, "sector_zt_count": 9,
            "soe_tier": "地方国企", "controller": "海南省国资委", "soe_bonus": 0.5,
            "lhb_tier": "NONE", "lhb_score": 0.0,
            "lhb_tag": "未登榜(海南省国资核心平台)",
            "seat_highlights": ["海南国资", "首封10:12"],
            "strategy_score": 7.8, "total_score": 8.3, "ma5": 10.22,
            "catalyst": "海南国资委直属免税/自贸平台，封关一周年免签政策落地直接受益，盘中封单较稳。",
            "plan": "看海马汽车与康芝药业情绪反馈，只在板块分歧回踩均价线企稳时考虑低吸，破5日线(10.22)撤退。",
            "status": "待观察"
        }
    ]

    pool_lurk = [
        {
            "rank": 1, "code": "300962", "name": "中金辐照", "sector": "核技术/核电央企", "board_type": "双创20cm",
            "close": 13.17, "pct_chg": 2.41, "pe_ttm": 19.5, "vol_ratio_pct": 28.0,
            "ma20": 12.90, "ma30": 12.75, "ma250": 11.80, "three_no_count": 0,
            "soe_tier": "北京央企", "controller": "国务院国资委/中国黄金集团", "soe_bonus": 2.0, "extra_bonus": 0.0,
            "has_cancel_buyback": False, "in_a50": False, "safety_tags": ["北京央企+2.0", "净利+66.18%", "相对缩量芝麻点"],
            "strategy_score": 9.3, "total_score": 11.3,
            "catalyst": "33.5亿小盘北京央企，前三季净利+66.18%，8亿定增过审；十三部门核技术政策获官媒点名，盘轻无套牢。",
            "plan": "9:20-9:25盯平开或+3%以内承接低吸；若被量化缩量顶一字则放弃不追，防守20日线(12.90)与年线(11.80)。",
            "status": "重点盯"
        },
        {
            "rank": 2, "code": "600100", "name": "同方股份", "sector": "核技术/核电央企", "board_type": "主板10%",
            "close": 8.42, "pct_chg": 1.08, "pe_ttm": 32.0, "vol_ratio_pct": 26.5,
            "ma20": 8.30, "ma30": 8.18, "ma250": 7.60, "three_no_count": 0,
            "soe_tier": "北京央企", "controller": "国务院国资委/中核集团", "soe_bonus": 2.0, "extra_bonus": 0.0,
            "has_cancel_buyback": False, "in_a50": False, "safety_tags": ["北京央企+2.0", "核技术+AI双映射", "相对缩量芝麻点"],
            "strategy_score": 9.1, "total_score": 11.1,
            "catalyst": "中核集团旗下北京央企，同时卡位核技术应用与AI应用双主线，2+3结构健康且无连板异动压制。",
            "plan": "回踩20/30日线(8.30/8.18)或分时均价线低吸潜伏，不追直线脉冲阳线，防守年线(7.60)。",
            "status": "重点盯"
        },
        {
            "rank": 3, "code": "600309", "name": "万华化学", "sector": "真注销回购中军", "board_type": "主板10%",
            "close": 76.50, "pct_chg": 0.65, "pe_ttm": 15.8, "vol_ratio_pct": 29.0,
            "ma20": 75.80, "ma30": 74.90, "ma250": 72.10, "three_no_count": 0,
            "soe_tier": "地方国企", "controller": "烟台市国资委", "soe_bonus": 0.5, "extra_bonus": 1.5,
            "has_cancel_buyback": True, "in_a50": True, "safety_tags": ["100%真注销回购", "A50新纳入托底", "相对缩量芝麻点"],
            "strategy_score": 8.8, "total_score": 10.8,
            "catalyst": "推出3-5亿元100%注销减资式回购，叠加富时A50新纳入被动配置托底，属替代应付式回购的硬核底仓。",
            "plan": "防纳入生效后惯性冲高回落，等缩量回踩20/30日线(75.80/74.90)分批潜伏，年线(72.10)波段防守。",
            "status": "待观察"
        },
        {
            "rank": 4, "code": "600025", "name": "华能水电", "sector": "防御电力/水电", "board_type": "主板10%",
            "close": 10.26, "pct_chg": 0.98, "pe_ttm": 21.4, "vol_ratio_pct": 27.2,
            "ma20": 10.12, "ma30": 10.02, "ma250": 9.45, "three_no_count": 0,
            "soe_tier": "京属央企", "controller": "国务院国资委/中国华能集团", "soe_bonus": 1.5, "extra_bonus": 0.5,
            "has_cancel_buyback": False, "in_a50": True, "safety_tags": ["京属央企+1.5", "A50新纳入托底", "相对缩量芝麻点"],
            "strategy_score": 8.6, "total_score": 10.6,
            "catalyst": "富时A50新纳入+冬季用电负荷新高+全球紧缩下高股息现金流压舱石，站稳250日年线多头结构。",
            "plan": "走波段低吸路线，回踩20/30日线(10.12/10.02)缩量承接分批配置，不追脉冲阳线。",
            "status": "待观察"
        },
        {
            "rank": 5, "code": "003816", "name": "中国广核", "sector": "核技术/核电央企", "board_type": "主板10%",
            "close": 4.18, "pct_chg": 1.21, "pe_ttm": 18.6, "vol_ratio_pct": 28.8,
            "ma20": 4.10, "ma30": 4.05, "ma250": 3.85, "three_no_count": 0,
            "soe_tier": "非京央企", "controller": "国务院国资委/中广核集团", "soe_bonus": 1.0, "extra_bonus": 0.5,
            "has_cancel_buyback": False, "in_a50": True, "safety_tags": ["非京央企+1.0", "A50新纳入托底", "核电中军"],
            "strategy_score": 8.6, "total_score": 10.1,
            "catalyst": "A50新纳入+十三部门核技术政策+核电核准提速三重共振，弱势盘防御与政策兼具的央企中军。",
            "plan": "回踩20/30日线(4.10/4.05)企稳低吸，防守年线(3.85)，主升段按'三不再'锁盈。",
            "status": "待观察"
        },
        {
            "rank": 6, "code": "300470", "name": "中密控股", "sector": "真注销回购中军", "board_type": "双创20cm",
            "close": 38.90, "pct_chg": 0.44, "pe_ttm": 20.5, "vol_ratio_pct": 24.5,
            "ma20": 38.40, "ma30": 37.90, "ma250": 35.60, "three_no_count": 0,
            "soe_tier": "地方国企", "controller": "四川省国资委", "soe_bonus": 0.5, "extra_bonus": 1.0,
            "has_cancel_buyback": True, "in_a50": False, "safety_tags": ["100%真注销回购", "回购占市值3.5%-5%", "相对缩量芝麻点"],
            "strategy_score": 8.5, "total_score": 10.0,
            "catalyst": "2-3亿元100%注销式回购诚意拉满，叠加核电密封件国产替代与Q3业绩现金流双转正。",
            "plan": "缩量至20日峰值24.5%，回踩20/30日线(38.40/37.90)分批潜伏，防守年线(35.60)。",
            "status": "待观察"
        },
        {
            "rank": 7, "code": "688072", "name": "拓荆科技", "sector": "自主半导体设备/材料", "board_type": "双创20cm",
            "close": 168.40, "pct_chg": -1.35, "pe_ttm": 46.2, "vol_ratio_pct": 27.4,
            "ma20": 166.20, "ma30": 163.50, "ma250": 148.00, "three_no_count": 1,
            "soe_tier": "民企/无实控人", "controller": "国产薄膜沉积与混合键合龙头", "soe_bonus": 0.0, "extra_bonus": 0.0,
            "has_cancel_buyback": False, "in_a50": False, "safety_tags": ["非A50剔除", "非纯存储", "相对缩量芝麻点"],
            "strategy_score": 9.1, "total_score": 9.1,
            "catalyst": "晶圆扩产设备前置+HBM混合键合刚需，避开A50剔除与纯存储原厂，借外盘误杀砸出回踩口。",
            "plan": "不接9:30头五分钟第一刀，等恐慌宣泄后回踩20/30日线(166.2/163.5)缩量止跌分批潜伏，年线(148.0)防守。",
            "status": "重点盯"
        },
        {
            "rank": 8, "code": "300604", "name": "长川科技", "sector": "自主半导体设备/材料", "board_type": "双创20cm",
            "close": 42.15, "pct_chg": -1.12, "pe_ttm": 38.5, "vol_ratio_pct": 29.2,
            "ma20": 41.60, "ma30": 40.80, "ma250": 36.20, "three_no_count": 1,
            "soe_tier": "民企/无实控人", "controller": "国产半导体测试机龙头", "soe_bonus": 0.0, "extra_bonus": 0.0,
            "has_cancel_buyback": False, "in_a50": False, "safety_tags": ["非A50剔除", "订单前置", "相对缩量芝麻点"],
            "strategy_score": 8.9, "total_score": 8.9,
            "catalyst": "HBM与先进封装测试机国产替代核心，大周期250日年线上方多头运行，缩量回踩均线支撑。",
            "plan": "严禁追脉冲大阳，等早盘错杀回踩20/30日线(41.60/40.80)企稳低吸，跌破年线(36.20)清仓。",
            "status": "待观察"
        }
    ]

    return {
        "version": "V3-AUTO",
        "trade_date": date_iso,
        "generated_at": f"{date_iso} 18:32:00 CST",
        "source": "GitHub Actions · AkShare 自动跑盘 (示范快照)",
        "market": {
            "indices": [
                {"name": "上证指数", "code": "000001", "close": 3619.74, "pct_chg": 0.10},
                {"name": "深证成指", "code": "399001", "close": 10722.55, "pct_chg": -0.84},
                {"name": "创业板指", "code": "399006", "close": 2338.39, "pct_chg": -1.19},
                {"name": "科创50", "code": "000688", "close": 1353.94, "pct_chg": 0.28},
            ],
            "total_amount_yi": 13500,
            "up_count": 1631,
            "down_count": 3725,
            "zt_count": 50,
            "dt_count": 22,
            "broken_count": 20,
            "seal_rate": 71.4,
            "max_boards": 3,
            "temperature": 42,
            "regime": "存量缩量博弈期",
            "position_cap": "严控 2—3 成试错，只买分歧承接、不追高开一致",
            "macro_notes": [
                "两市成交 1.35 万亿存量博弈，缩量高开诱多易被量化兑现，严禁追高一致",
                "富时中国 A50 调仓生效：新纳入高股息央国企（中国广核/华能水电/万华化学），剔除8只前期科技权重",
                "十三部门印发《核技术应用产业发展指导意见》+ 气象台寒潮四预警 + 海南封关一周年免签实锤"
            ],
        },
        "soe_stats": {
            "pool_1to2_soe_count": 5,
            "pool_1to2_bj_central": 2,
            "pool_lurk_soe_count": 6,
            "pool_lurk_bj_central": 3,
        },
        "lhb_radar": {
            "bull_lock": [
                {"code": "300086", "name": "康芝药业", "tier": "T1", "tag": "机构+5845万 & 章盟主+2457万 真合力锁仓"},
                {"code": "603360", "name": "百傲化学", "tier": "T1", "tag": "北向沪股通+1144万 & 游资低换手锁仓"},
                {"code": "002642", "name": "荣联科技", "tier": "T2", "tag": "机构单边净买+5743万背书"}
            ],
            "warn_trap": [
                {"code": "002268", "name": "电科网安", "tag": "T4机构+北向合计净卖出2.47亿（放量长上影派发）"},
                {"code": "002086", "name": "东方海洋", "tag": "T3国信浙江互联网等额倒T + 39.8%高位死亡换手破位"},
                {"code": "002583", "name": "海能达", "tag": "3日榜机构净卖2333万，借连板情绪兑现"}
            ]
        },
        "pool_1to2": pool_1to2,
        "pool_lurk": pool_lurk,
        "blacklist": [
            {"code": "002086", "name": "东方海洋", "tag": "高位死亡换手+倒T", "reason": "连续~40%死亡换手破位大跌(-8.28%)，量化席位等额倒T，三不再全中(3/3)"},
            {"code": "002268", "name": "电科网安", "tag": "T4机构北向派发", "reason": "高位放量摸板不封留长上影，机构+北向净卖出近2.47亿元"},
            {"code": "600877", "name": "电科芯片", "tag": "高PE亏损警示", "reason": "滚动市盈率高达1200倍且前三季亏损，虽属央企系仍触发一票否决"},
            {"code": "000586", "name": "汇源通信", "tag": "公告辟谣伪题材", "reason": "已明确公告无空芯光纤及相关制造产能，三板高危击鼓传花"},
            {"code": "600606", "name": "绿地控股", "tag": "面值退市红线", "reason": "股价跌破1元面值退市警戒线，地产债压与筹码踩踏未止"},
            {"code": "603986", "name": "兆易创新", "tag": "历史顶部+A50剔除", "reason": "处于历史高位且遭富时A50剔除，严禁长线幻想接左侧飞刀"}
        ]
    }


def save_outputs(payload: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(ARCHIVE_DIR, exist_ok=True)

    trade_date = payload["trade_date"]
    daily_path = os.path.join(DATA_DIR, "daily_data.json")
    archive_path = os.path.join(ARCHIVE_DIR, f"{trade_date}.json")
    index_path = os.path.join(ARCHIVE_DIR, "index.json")

    with open(daily_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    with open(archive_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    # 更新历史日期索引（倒序，最多保留 ARCHIVE_KEEP_DAYS 天）
    dates = sorted(
        [fn[:-5] for fn in os.listdir(ARCHIVE_DIR) if fn.endswith(".json") and fn != "index.json"],
        reverse=True,
    )
    if len(dates) > ARCHIVE_KEEP_DAYS:
        for old_d in dates[ARCHIVE_KEEP_DAYS:]:
            try:
                os.remove(os.path.join(ARCHIVE_DIR, f"{old_d}.json"))
            except OSError:
                pass
        dates = dates[:ARCHIVE_KEEP_DAYS]

    with open(index_path, "w", encoding="utf-8") as f:
        json.dump({"updated_at": payload["generated_at"], "dates": dates}, f, ensure_ascii=False, indent=2)

    logger.info(
        "输出完成: daily_data.json | 一进二池 %d/8 支 | 趋势潜伏池 %d/8 支 | 黑名单 %d 支 | 历史存档 %d 天",
        len(payload["pool_1to2"]),
        len(payload["pool_lurk"]),
        len(payload["blacklist"]),
        len(dates),
    )


def main():
    parser = argparse.ArgumentParser(description="V3 游资×量化全自动每日复盘引擎")
    parser.add_argument("--date", type=str, default="", help="交易日期 YYYYMMDD（默认北京时间今天）")
    parser.add_argument("--force", action="store_true", help="忽略交易日历校验强制运行")
    parser.add_argument("--demo", action="store_true", help="生成示范数据（离线自检用）")
    args = parser.parse_args()

    if args.demo:
        date_iso = (
            f"{args.date[:4]}-{args.date[4:6]}-{args.date[6:]}"
            if len(args.date) == 8
            else "2026-12-18"
        )
        payload = build_demo_payload(date_iso)
        save_outputs(payload)
        return

    trade_date = args.date.strip() or beijing_now().strftime("%Y%m%d")
    payload = run_live_pipeline(trade_date, force=args.force)
    if payload is not None:
        save_outputs(payload)


if __name__ == "__main__":
    main()
