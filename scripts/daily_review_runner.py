#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股游资×量化融合全自动每日复盘引擎 (V3.1 四大重点游资×央国企云端版)
重点追踪游资：安贞门 / 彩田路 / 桑田路 / 三板哥(三板组)
运行时间：每个交易日 18:30 (北京时间 / UTC 10:30)
核心输出：
  - data/daily_data.json           (手机端 index.html 每次打开自动拉取)
  - data/archive/YYYY-MM-DD.json   (历史复盘快照)
  - data/archive/index.json        (历史日期下拉索引)

用法：
  python scripts/daily_review_runner.py                 # 实盘抓取当日数据（自动跳过非交易日）
  python scripts/daily_review_runner.py --date 20261229 --force
  python scripts/daily_review_runner.py --demo          # 生成含近期真实龙虎榜追踪的示范数据
"""

import argparse
import csv
import datetime
import json
import logging
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("daily_review_v31")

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


def match_youzi_entry(seat_name: str, youzi_cfg: dict) -> Optional[dict]:
    for item in youzi_cfg.get("famous_youzi", []):
        if any(k in seat_name for k in item.get("keywords", [])):
            return item
    return None


# =========================================================
# V3.1 龙虎榜席位 T1–T4 与四大重点游资穿透引擎
# =========================================================
def evaluate_lhb_seats(
    seats: List[dict],
    total_amount_wan: float,
    youzi_cfg: dict,
    is_high_pos: bool = False,
) -> Tuple[float, str, str, bool, List[str], List[dict]]:
    """
    返回: (score, tier_code, summary_tag, is_fatal_t4, seat_highlights, focus_youzi_hits)
    差异化规则：
      - 安贞门/彩田路/桑田路/章盟主等 core_youzi: 正常按 T1/T2 净买共振加分
      - 三板哥/三板组 (caution_youzi):
          * 若 2 席以上同榜协同，或高位出现 -> 触发预警扣分(-0.5)，防次日三板砸盘
          * 若低位首板单席试盘 -> 标提醒(+0.3)，提示次日高开防一日游兑现
    """
    if not seats:
        return 0.0, "NONE", "未登榜(以盘口封成比验伪)", False, [], []

    quant_keywords = youzi_cfg.get("quant_and_retail_warning", [])

    inst_net = 0.0
    north_net = 0.0
    core_youzi_net = 0.0
    lasa_buy = 0.0
    sanban_net = 0.0
    sanban_seat_count = 0

    youzi_hits: List[str] = []
    do_t_hits: List[str] = []
    highlights: List[str] = []
    focus_hits: List[dict] = []

    for s in seats:
        name = str(s.get("seat_name", ""))
        buy = safe_float(s.get("buy_amount", 0.0))
        sell = safe_float(s.get("sell_amount", 0.0))
        net = round(buy - sell, 1)
        max_side = max(buy, sell)
        min_side = min(buy, sell)
        symmetry = (min_side / max_side) if max_side > 0 else 0.0
        is_do_t = (symmetry >= 0.70 and (buy + sell) >= 2000.0)

        if "机构专用" in name:
            inst_net += net
        elif "沪股通" in name or "深股通" in name:
            north_net += net
        else:
            matched = match_youzi_entry(name, youzi_cfg)
            if matched:
                alias = matched.get("alias", name[:8])
                role = matched.get("role", "core_youzi")
                is_priority = bool(matched.get("priority", False))

                if role == "caution_youzi":
                    sanban_seat_count += 1
                    sanban_net += net
                    highlights.append(f"⚠️{alias}({net:+.0f}万)")
                else:
                    core_youzi_net += net
                    if abs(net) >= 800:
                        youzi_hits.append(f"{alias}({net:+.0f}万)")

                if is_priority:
                    focus_hits.append({
                        "alias": alias,
                        "role": role,
                        "seat_name": name,
                        "buy_wan": round(buy, 1),
                        "sell_wan": round(sell, 1),
                        "net_wan": net,
                        "symmetry_pct": round(symmetry * 100, 1),
                    })

        if "拉萨" in name:
            lasa_buy += buy
        elif is_do_t or any(k in name for k in quant_keywords):
            if is_do_t:
                do_t_hits.append(f"{name[:10]}(对称度{symmetry*100:.0f}%)")

    if abs(inst_net) >= 500:
        highlights.append(f"机构{inst_net:+.0f}万")
    if abs(north_net) >= 500:
        highlights.append(f"北向{north_net:+.0f}万")
    highlights.extend(youzi_hits[:3])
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
            focus_hits,
        )

    # T3: 量化倒T主导或纯拉萨散户接盘
    if len(do_t_hits) >= 2 or (
        total_amount_wan > 0
        and lasa_buy >= total_amount_wan * 0.08
        and core_youzi_net <= 0
        and inst_net <= 0
    ):
        return (
            -1.0,
            "T3",
            f"T3量化倒T/散户接盘预警({', '.join(do_t_hits[:2]) or '拉萨系主导'})",
            False,
            highlights,
            focus_hits,
        )

    # 三板组专属风控：2席以上同榜协同或高位接力 -> 预警扣分
    if sanban_seat_count >= 2 or (sanban_seat_count >= 1 and is_high_pos and core_youzi_net < 1500):
        return (
            -0.5,
            "T3",
            f"⚠️三板组协同/高位预警({sanban_seat_count}席,净{sanban_net:+.0f}万，防次日三板砸盘)",
            False,
            highlights,
            focus_hits,
        )

    # T1: 一线核心游资(含安贞门/彩田路/桑田路) + (机构或北向) 真合力锁仓共振
    if (core_youzi_net >= 1000.0 and (inst_net >= 1000.0 or north_net >= 1000.0)) or (
        inst_net >= 3000.0 and north_net >= 1000.0
    ):
        return (
            2.0,
            "T1",
            f"T1真合力锁仓({' + '.join(highlights[:3])})",
            False,
            highlights,
            focus_hits,
        )

    # T2: 重点游资/一线游资单边强引导
    if core_youzi_net >= 1500.0:
        return (
            1.5,
            "T2",
            f"T2一线游资单边引导({', '.join(youzi_hits[:2])})",
            False,
            highlights,
            focus_hits,
        )
    if inst_net >= 2000.0 or north_net >= 1500.0:
        return (
            1.2,
            "T2",
            f"T2机构/北向净买背书({' / '.join(highlights[:2])})",
            False,
            highlights,
            focus_hits,
        )

    # 三板组低位单席试盘
    if sanban_seat_count == 1 and sanban_net >= 800.0:
        return (
            0.3,
            "T2",
            f"三板组低位试盘(净+{sanban_net:.0f}万，次日高开防一日游兑现)",
            False,
            highlights,
            focus_hits,
        )

    return 0.3, "T2", f"常规席位接力({' / '.join(highlights[:2]) or '无明显倒T'})", False, highlights, focus_hits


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

    recent3_vol = float(np.mean(vols[-3:]))
    peak20_vol = float(np.max(vols[-20:])) if len(vols) >= 20 else float(np.max(vols))
    vol_ratio = round(recent3_vol / peak20_vol, 3) if peak20_vol > 0 else 1.0

    base60 = float(closes[-60]) if len(closes) >= 60 else float(closes[0])
    gain_60d = round((c - base60) / base60 * 100.0, 2) if base60 > 0 else 0.0
    max_250 = float(np.max(highs[-250:])) if len(highs) >= 250 else float(np.max(highs))
    min_250 = float(np.min(closes[-250:])) if len(closes) >= 250 else float(np.min(closes))
    pos_250 = (c - min_250) / (max_250 - min_250) if max_250 > min_250 else 0.5
    is_hist_top = (gain_60d >= 90.0 and pos_250 >= 0.92)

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


def is_trading_day(ak, trade_date_yyyymmdd: str) -> bool:
    df = retry_call(ak.tool_trade_date_hist_sina, retries=3, default=None)
    if df is None or df.empty:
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
        time.sleep(random.uniform(0.08, 0.18))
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


def scan_focus_youzi_all_lhb(
    ak,
    lhb_df: pd.DataFrame,
    trade_date_yyyymmdd: str,
    date_iso: str,
    youzi_cfg: dict,
    soe_map: Dict[str, dict],
    seats_cache: Dict[str, List[dict]],
) -> List[dict]:
    """
    全市场龙虎榜扫描：专门筛出【安贞门 / 彩田路 / 桑田路 / 三板哥(三板组)】当日所有买卖记录
    """
    focus_profiles = {}
    for item in youzi_cfg.get("famous_youzi", []):
        if item.get("priority"):
            alias = item["alias"]
            focus_profiles[alias] = {
                "alias": alias,
                "role": item.get("role", "core_youzi"),
                "style": item.get("style", ""),
                "keywords_preview": item.get("keywords", [])[:3],
                "trades": [],
            }

    if lhb_df is None or lhb_df.empty or "代码" not in lhb_df.columns:
        return list(focus_profiles.values())

    df = lhb_df.copy()
    df["code"] = df["代码"].astype(str).str.strip().str.zfill(6)
    df["name"] = df["名称"].astype(str).str.strip() if "名称" in df.columns else df["code"]
    # 剔除 ST 后按成交额/净买额取前 45 只热门龙虎榜标的，保证 30 秒内扫完
    df = df[~df["name"].str.contains("ST", case=False)].drop_duplicates(subset=["code"]).head(45)
    code_name_map = {r["code"]: r["name"] for _, r in df.iterrows()}

    missing_codes = [c for c in code_name_map if c not in seats_cache]
    if missing_codes:
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(fetch_lhb_seats_for_code, ak, c, trade_date_yyyymmdd): c for c in missing_codes}
            for fut in as_completed(futs):
                c = futs[fut]
                seats_cache[c] = fut.result()

    for code, name in code_name_map.items():
        seats = seats_cache.get(code, [])
        if not seats:
            continue
        inst_net = sum(s["buy_amount"] - s["sell_amount"] for s in seats if "机构专用" in s["seat_name"])
        north_net = sum(s["buy_amount"] - s["sell_amount"] for s in seats if ("沪股通" in s["seat_name"] or "深股通" in s["seat_name"]))
        soe_tier = soe_map.get(code, {}).get("soe_tier", "民企/无实控人")

        for s in seats:
            matched = match_youzi_entry(s["seat_name"], youzi_cfg)
            if not matched or not matched.get("priority"):
                continue
            alias = matched["alias"]
            buy = s["buy_amount"]
            sell = s["sell_amount"]
            net = round(buy - sell, 1)
            mx = max(buy, sell)
            mn = min(buy, sell)
            sym = (mn / mx) if mx > 0 else 0.0
            if sym >= 0.70 and (buy + sell) >= 2000:
                action = "日内倒T"
            elif net >= 1000 and sell <= buy * 0.15:
                action = "单边锁仓买"
            elif net > 0:
                action = "净买入"
            else:
                action = "净卖出兑现"

            co_tags = []
            if inst_net >= 1000:
                co_tags.append(f"机构+{inst_net:.0f}万")
            elif inst_net <= -1500:
                co_tags.append(f"机构{inst_net:.0f}万")
            if north_net >= 1000:
                co_tags.append(f"北向+{north_net:.0f}万")
            if soe_tier != "民企/无实控人":
                co_tags.append(soe_tier)

            focus_profiles[alias]["trades"].append({
                "date": date_iso[5:],
                "code": code,
                "name": name,
                "buy_wan": buy,
                "sell_wan": sell,
                "net_wan": net,
                "action": action,
                "note": " · ".join(co_tags) if co_tags else s["seat_name"][:14],
            })

    # 按绝对净额排序
    for prof in focus_profiles.values():
        prof["trades"].sort(key=lambda x: abs(x["net_wan"]), reverse=True)
    return list(focus_profiles.values())


def run_live_pipeline(trade_date_yyyymmdd: str, force: bool = False) -> Optional[dict]:
    import akshare as ak

    if not force and not is_trading_day(ak, trade_date_yyyymmdd):
        logger.info("%s 为非交易日，跳过本次跑盘（可用 --force 强制运行）。", trade_date_yyyymmdd)
        return None

    date_iso = f"{trade_date_yyyymmdd[:4]}-{trade_date_yyyymmdd[4:6]}-{trade_date_yyyymmdd[6:]}"
    logger.info("开始执行 V3.1 每日复盘流水线: %s", date_iso)

    soe_map = load_soe_registry()
    youzi_cfg = load_json_file("youzi_seats.json", {})
    overrides = load_json_file("manual_overrides.json", {})

    manual_bl_map = {str(x["code"]).zfill(6): x["reason"] for x in overrides.get("manual_blacklist", [])}
    catalyst_map = overrides.get("catalyst_bonus", {})
    cancel_codes = set(overrides.get("cancel_buyback_codes", []))
    a50_codes = set(overrides.get("a50_or_long_cap_codes", []))
    focus_lurk_codes = set(overrides.get("focus_lurk_codes", []))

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
    spot_df["gain_60d_spot"] = pd.to_numeric(spot_df["60日涨跌幅"], errors="coerce").fillna(0.0) if "60日涨跌幅" in spot_df.columns else 0.0

    valid_spot = spot_df[spot_df["close"].notna() & (spot_df["close"] > 0)].copy()
    total_amount_yi = round(float(valid_spot["amount"].sum()) / 1e8, 0)
    up_count = int((valid_spot["pct_chg"] > 0).sum())
    down_count = int((valid_spot["pct_chg"] < 0).sum())
    dt_count = int((valid_spot["pct_chg"] <= -9.8).sum())
    spot_lookup = {r["code"]: r for _, r in valid_spot.iterrows()}

    zt_df = retry_call(ak.stock_zt_pool_em, date=trade_date_yyyymmdd, retries=3, default=pd.DataFrame())
    zb_df = retry_call(ak.stock_zt_pool_zbgc_em, date=trade_date_yyyymmdd, retries=2, default=pd.DataFrame())
    zt_count = len(zt_df) if zt_df is not None else 0
    broken_count = len(zb_df) if zb_df is not None else 0
    seal_rate = round(zt_count / (zt_count + broken_count) * 100.0, 1) if (zt_count + broken_count) > 0 else 0.0
    max_boards = int(pd.to_numeric(zt_df["连板数"], errors="coerce").max()) if (zt_df is not None and not zt_df.empty and "连板数" in zt_df.columns) else 1

    lhb_df = retry_call(
        ak.stock_lhb_detail_em,
        start_date=trade_date_yyyymmdd,
        end_date=trade_date_yyyymmdd,
        retries=2,
        default=pd.DataFrame(),
    )
    lhb_codes = {str(c).strip().zfill(6) for c in lhb_df["代码"].tolist()} if (lhb_df is not None and not lhb_df.empty and "代码" in lhb_df.columns) else set()
    logger.info("涨停 %d 只 | 炸板 %d 只 | 封板率 %.1f%% | 龙虎榜 %d 只", zt_count, broken_count, seal_rate, len(lhb_codes))

    # 黑名单排雷
    blacklist: List[dict] = []
    bl_seen = set()
    for code, reason in manual_bl_map.items():
        r = spot_lookup.get(code)
        blacklist.append({"code": code, "name": r["name"] if r is not None else code, "tag": "人工终审/辟谣", "reason": reason})
        bl_seen.add(code)

    for _, r in valid_spot[(valid_spot["close"] <= 1.05) & (~valid_spot["name"].str.contains("ST", case=False))].head(4).iterrows():
        if r["code"] not in bl_seen:
            blacklist.append({"code": r["code"], "name": r["name"], "tag": "面值退市红线", "reason": f"收盘 {r['close']:.2f} 元逼近/跌破1元面值线，严格一票否决"})
            bl_seen.add(r["code"])

    for _, r in valid_spot[(valid_spot["turnover"] >= 32.0) & (valid_spot["gain_60d_spot"] >= 50.0) & (valid_spot["pct_chg"] <= -2.0) & (~valid_spot["name"].str.contains("ST", case=False))].sort_values("turnover", ascending=False).head(5).iterrows():
        if r["code"] not in bl_seen:
            blacklist.append({"code": r["code"], "name": r["name"], "tag": "高位死亡换手", "reason": f"换手率高达 {r['turnover']:.1f}% 且收跌 {r['pct_chg']:.2f}%，筹码松动防踩踏"})
            bl_seen.add(r["code"])

    # 一进二打板初筛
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
            if "ST" in name.upper() or code in manual_bl_map or close_px <= 1.10 or boards != 1 or first_time >= "143000" or turnover > 25.0 or broken_times >= 4:
                continue
            pool_a_pre.append({
                "code": code, "name": name, "sector": str(r.get("所属行业", "综合")).strip() or "综合",
                "close": round(close_px, 2), "pct_chg": round(safe_float(r.get("涨跌幅", 10.0)), 2),
                "amount_wan": round(safe_float(r.get("成交额", 0.0)) / 1e4, 1),
                "float_mv_wan": round(safe_float(r.get("流通市值", 0.0)) / 1e4, 1),
                "seal_wan": round(safe_float(r.get("封板资金", 0.0)) / 1e4, 1),
                "turnover": round(turnover, 2),
                "first_seal_time": f"{first_time[:2]}:{first_time[2:4]}:{first_time[4:6]}",
                "board_type": "双创20cm" if code.startswith(("30", "68")) else "主板10%",
            })

    # 趋势潜伏初筛
    lurk_mask = (
        (~valid_spot["name"].str.contains("ST|退", case=False))
        & (valid_spot["close"] > 2.0) & (valid_spot["pct_chg"] >= -6.0) & (valid_spot["pct_chg"] <= 5.5)
        & (valid_spot["amount"] >= 1.2e8) & (valid_spot["turnover"] >= 0.6) & (valid_spot["turnover"] <= 12.0)
        & (valid_spot["pe_ttm"] > 0) & (valid_spot["pe_ttm"] <= 120.0)
        & (valid_spot["gain_60d_spot"] >= -12.0) & (valid_spot["gain_60d_spot"] <= 55.0)
    )
    lurk_df = valid_spot[lurk_mask].copy()
    lurk_df["soe_bonus_tmp"] = lurk_df["code"].map(lambda c: SOE_BONUS_MAP.get(soe_map.get(c, {}).get("soe_tier", "民企/无实控人"), 0.0))
    lurk_df["focus_flag"] = lurk_df["code"].isin(focus_lurk_codes | cancel_codes | a50_codes).astype(int)
    lurk_df["rank_key"] = lurk_df["focus_flag"] * 10 + lurk_df["soe_bonus_tmp"] * 3 + np.log1p(lurk_df["amount"] / 1e8)
    lurk_shortlist_codes = lurk_df.sort_values("rank_key", ascending=False)["code"].head(100).tolist()
    for fc in focus_lurk_codes:
        if fc in spot_lookup and fc not in lurk_shortlist_codes and fc not in manual_bl_map:
            lurk_shortlist_codes.append(fc)

    # 并发 K 线计算
    all_kline_codes = list({x["code"] for x in pool_a_pre} | set(lurk_shortlist_codes))
    tech_map: Dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(fetch_single_kline, ak, c, trade_date_yyyymmdd): c for c in all_kline_codes}
        for fut in as_completed(futures):
            code, metrics = fut.result()
            if metrics is not None:
                tech_map[code] = metrics

    # 池 A 龙虎榜与打分
    seats_cache: Dict[str, List[dict]] = {}
    lhb_radar_bull: List[dict] = []
    lhb_radar_warn: List[dict] = []
    pool_a_scored: List[dict] = []

    for item in pool_a_pre:
        code = item["code"]
        soe_info = soe_map.get(code, {"soe_tier": "民企/无实控人", "controller": "民营/市场化"})
        soe_tier = soe_info["soe_tier"]
        soe_bonus = SOE_BONUS_MAP.get(soe_tier, 0.0)
        tech = tech_map.get(code)
        gain60 = tech["gain_60d"] if tech else 15.0
        is_high_pos = gain60 >= 45.0

        seats = fetch_lhb_seats_for_code(ak, code, trade_date_yyyymmdd) if code in lhb_codes else []
        if seats:
            seats_cache[code] = seats
        lhb_score, lhb_tier, lhb_tag, is_fatal_t4, seat_highlights, focus_hits = evaluate_lhb_seats(
            seats, item["amount_wan"], youzi_cfg, is_high_pos=is_high_pos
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

        cat_info = catalyst_map.get(code, {})
        score_cat = min(2.0, safe_float(cat_info.get("score", 1.3), 1.3))
        is_top = tech["is_historical_top"] if tech else False
        score_pos = 2.0 if (not is_top and gain60 < 45) else 1.0

        score_seal = (1.2 if (seal_to_amount >= 30.0 or seal_to_float >= 4.0) else (0.7 if (seal_to_amount >= 15.0 or seal_to_float >= 2.0) else 0.3))
        score_seal += (0.8 if 3.0 <= item["turnover"] <= 18.0 else (0.4 if item["turnover"] <= 22.0 else 0.0))
        score_sec = min(2.0, (1.2 if sec_zt >= 4 else (0.8 if sec_zt >= 2 else 0.4)) + (0.8 if (item["board_type"] == "双创20cm" and item["float_mv_wan"] <= 600000) else 0.5))
        score_trend = (2.0 if (tech["close"] >= tech["ma250"] and tech["close"] >= tech["ma60"]) else (1.3 if tech["close"] >= tech["ma20"] else 0.7)) if tech else 1.2
        ma5_px = tech["ma5"] if tech else round(item["close"] * 0.94, 2)

        strategy_score = round(score_cat + score_pos + score_seal + score_sec + score_trend, 2)
        total_score = round(strategy_score + soe_bonus + lhb_score, 2)

        pool_a_scored.append({
            "code": code, "name": item["name"], "sector": item["sector"], "board_type": item["board_type"],
            "close": item["close"], "pct_chg": item["pct_chg"], "turnover": item["turnover"],
            "first_seal_time": item["first_seal_time"], "seal_amount_wan": item["seal_wan"],
            "seal_to_amount": seal_to_amount, "seal_to_float": seal_to_float, "sector_zt_count": sec_zt,
            "soe_tier": soe_tier, "controller": soe_info.get("controller", ""), "soe_bonus": soe_bonus,
            "lhb_tier": lhb_tier, "lhb_score": lhb_score, "lhb_tag": lhb_tag,
            "seat_highlights": seat_highlights,
            "focus_youzi": [f"{x['alias']}({x['net_wan']:+.0f}万)" for x in focus_hits],
            "strategy_score": strategy_score, "total_score": total_score, "ma5": ma5_px,
            "catalyst": cat_info.get("note", f"{item['sector']}首板活口(板块涨停{sec_zt}只)，首封{item['first_seal_time']}"),
            "plan": (
                f"封成比{seal_to_amount}% / 封流比{seal_to_float}%。次日9:20-9:25盯平开~+3.5%良性承接"
                f"（高开>=5%缩量一致防量化砸盘不追）；分歧回踩分时均价线转强试错，破5日线({ma5_px})或30分钟三死叉止损。"
            ),
            "status": "待观察",
        })

    pool_1to2 = select_top_with_sector_cap(pool_a_scored, MAX_POOL_SIZE, MAX_PER_SECTOR)

    # 全市场龙虎榜扫描四大重点游资（安贞门 / 彩田路 / 桑田路 / 三板哥）
    focus_youzi_tracker = scan_focus_youzi_all_lhb(
        ak, lhb_df, trade_date_yyyymmdd, date_iso, youzi_cfg, soe_map, seats_cache
    )

    # 池 B 趋势潜伏打分
    zt_code_set = {x["code"] for x in pool_a_pre}
    pool_b_scored: List[dict] = []
    for code in lurk_shortlist_codes:
        if code in zt_code_set or code in manual_bl_map:
            continue
        r = spot_lookup.get(code)
        tech = tech_map.get(code)
        if r is None or tech is None or tech["is_historical_top"]:
            continue
        if tech["close"] < tech["ma60"] and tech["ma60"] < tech["ma120"]:
            continue
        if not (tech["close"] >= tech["ma250"] * 0.97 and tech["close"] >= tech["ma60"] * 0.97):
            continue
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
        tags = [t for cond, t in [(has_cancel, "100%真注销回购"), (has_a50, "A50/长线托底"), (vr <= 0.30, "相对缩量芝麻点")] if cond] or ["2+3年线多头回踩"]
        support_px = round(min(tech["ma20"], tech["ma30"]), 2)
        sector_guess = "央企/政策趋势" if soe_bonus >= 1.0 else "产业硬逻辑趋势"

        pool_b_scored.append({
            "code": code, "name": r["name"], "sector": sector_guess,
            "board_type": "双创20cm" if code.startswith(("30", "68")) else "主板10%",
            "close": tech["close"], "pct_chg": round(safe_float(r.get("pct_chg", 0.0)), 2),
            "pe_ttm": round(pe, 1), "vol_ratio_pct": round(vr * 100.0, 1),
            "ma20": tech["ma20"], "ma30": tech["ma30"], "ma250": tech["ma250"],
            "three_no_count": tech["three_no_count"],
            "soe_tier": soe_tier, "controller": soe_info.get("controller", ""), "soe_bonus": soe_bonus,
            "extra_bonus": extra_bonus, "has_cancel_buyback": has_cancel, "in_a50": has_a50,
            "safety_tags": tags, "strategy_score": strategy_score, "total_score": total_score,
            "catalyst": cat_info.get("note", f"站稳250日年线({tech['ma250']})及2+3暖空气带，近3日均量降至20日峰值{vr*100:.0f}%"),
            "plan": f"回踩20/30日线({tech['ma20']}/{tech['ma30']})缩量企稳分批潜伏，不追早盘第一波脉冲；波段硬防守看{support_px}与年线({tech['ma250']})，主升段严守'三不再'分批止盈。",
            "status": "待观察",
        })

    pool_lurk = select_top_with_sector_cap(pool_b_scored, MAX_POOL_SIZE, MAX_PER_SECTOR)
    temp, regime, pos_advice = compute_market_temperature(total_amount_yi, up_count, down_count, zt_count, dt_count, seal_rate, max_boards)

    return {
        "version": "V3.1-AUTO",
        "trade_date": date_iso,
        "generated_at": beijing_now().strftime("%Y-%m-%d %H:%M:%S CST"),
        "source": "GitHub Actions · AkShare 自动跑盘",
        "market": {
            "indices": indices, "total_amount_yi": total_amount_yi,
            "up_count": up_count, "down_count": down_count,
            "zt_count": zt_count, "dt_count": dt_count, "broken_count": broken_count,
            "seal_rate": seal_rate, "max_boards": max_boards,
            "temperature": temp, "regime": regime, "position_cap": pos_advice,
            "macro_notes": overrides.get("macro_calendar_notes", []),
        },
        "soe_stats": {
            "pool_1to2_soe_count": sum(1 for x in pool_1to2 if x["soe_bonus"] > 0),
            "pool_1to2_bj_central": sum(1 for x in pool_1to2 if x["soe_tier"] in ("北京央企", "京属央企")),
            "pool_lurk_soe_count": sum(1 for x in pool_lurk if x["soe_bonus"] > 0),
            "pool_lurk_bj_central": sum(1 for x in pool_lurk if x["soe_tier"] in ("北京央企", "京属央企")),
        },
        "focus_youzi_tracker": focus_youzi_tracker,
        "lhb_radar": {"bull_lock": lhb_radar_bull[:6], "warn_trap": lhb_radar_warn[:6]},
        "pool_1to2": pool_1to2,
        "pool_lurk": pool_lurk,
        "blacklist": blacklist[:12],
    }


# =========================================================
# 示范模式（含 2026-12-22 至 2026-12-29 实证龙虎榜四大重点游资追踪）
# =========================================================
def build_demo_payload(date_iso: str = "2026-12-29") -> dict:
    # 基于公开龙虎榜真实数据的近期四大游资追踪快照
    focus_youzi_tracker = [
        {
            "alias": "安贞门",
            "role": "core_youzi",
            "style": "国泰海通证券北京安贞门 · 大票/信创网安共振型，近期最活跃主攻席位",
            "keywords_preview": ["国泰海通证券股份有限公司北京安贞门"],
            "trades": [
                {"date": "12-29", "code": "000066", "name": "中国长城", "buy_wan": 12697.4, "sell_wan": 0.0, "net_wan": 12697.4, "action": "单边锁仓买", "note": "深股通+6657万 · 京属央企 · T1共振"},
                {"date": "12-29", "code": "002212", "name": "天融信", "buy_wan": 6186.2, "sell_wan": 1.6, "net_wan": 6184.6, "action": "单边锁仓买", "note": "机构专用同榜买三 · 网安主线"},
                {"date": "12-29", "code": "000795", "name": "英洛华", "buy_wan": 23.3, "sell_wan": 6175.2, "net_wan": -6151.9, "action": "净卖出兑现", "note": "涨停板逢高获利了结"},
                {"date": "12-28", "code": "600120", "name": "浙江东方", "buy_wan": 6181.5, "sell_wan": 0.0, "net_wan": 6181.5, "action": "单边锁仓买", "note": "买二席位 · 地方国企"},
                {"date": "12-25", "code": "002104", "name": "恒宝股份", "buy_wan": 3613.7, "sell_wan": 0.0, "net_wan": 3613.7, "action": "单边锁仓买", "note": "12-28已获利卖出兑现"}
            ]
        },
        {
            "alias": "彩田路",
            "role": "core_youzi",
            "style": "华泰证券深圳彩田路 · 科技/量子/端侧AI猛攻，偏爱只买不卖大单",
            "keywords_preview": ["华泰证券股份有限公司深圳彩田路"],
            "trades": [
                {"date": "12-25", "code": "002045", "name": "国光电器", "buy_wan": 6521.0, "sell_wan": 71.0, "net_wan": 6450.0, "action": "单边锁仓买", "note": "端侧AI高换手35.2% · 28日机构转净卖需防分歧"},
                {"date": "12-24", "code": "002017", "name": "东信和平", "buy_wan": 10500.0, "sell_wan": 0.0, "net_wan": 10500.0, "action": "单边锁仓买", "note": "3日榜买1.05亿零卖出 · 与安贞门/机构共振 · 京属央企"},
                {"date": "12-24", "code": "002724", "name": "海洋王", "buy_wan": 4155.0, "sell_wan": 0.0, "net_wan": 4155.0, "action": "净买入", "note": "与安贞门(+4150万)合力抱团"}
            ]
        },
        {
            "alias": "桑田路",
            "role": "core_youzi",
            "style": "国盛证券宁波桑田路 · 顶级大游资快进快出，近两日以逢高兑现为主",
            "keywords_preview": ["国盛证券股份有限公司宁波桑田路"],
            "trades": [
                {"date": "12-29", "code": "000795", "name": "英洛华", "buy_wan": 218.5, "sell_wan": 3070.1, "net_wan": -2851.6, "action": "净卖出兑现", "note": "与安贞门同步在卖榜兑现"},
                {"date": "12-28", "code": "000837", "name": "秦川机床", "buy_wan": 0.0, "sell_wan": 4067.0, "net_wan": -4067.0, "action": "净卖出兑现", "note": "机器人/机床方向兑现意图明确"},
                {"date": "12-25", "code": "600265", "name": "*ST景谷", "buy_wan": 154.1, "sell_wan": 0.0, "net_wan": 154.1, "action": "净买入", "note": "ST票被本系统Veto自动过滤"},
                {"date": "12-22", "code": "600246", "name": "万通发展", "buy_wan": 13000.0, "sell_wan": 0.0, "net_wan": 13000.0, "action": "单边锁仓买", "note": "1.30亿大手笔出击"}
            ]
        },
        {
            "alias": "三板哥/三板组",
            "role": "caution_youzi",
            "style": "联储宁波/华源深圳/天风江阴/招商建安路等 · 偏爱一日游与三板砸盘，须重点防核按钮",
            "keywords_preview": ["联储证券宁波分公司", "华源证券深圳分公司", "天风证券江阴人民东路"],
            "trades": [
                {"date": "12-25", "code": "000985", "name": "大庆华科", "buy_wan": 0.0, "sell_wan": 0.0, "net_wan": 0.0, "action": "⚠️三板组预警", "note": "2板以上近期连续2日不给溢价，管住手不追高"},
                {"date": "12-23", "code": "001376", "name": "埃泰克", "buy_wan": 0.0, "sell_wan": 1599.0, "net_wan": -1599.0, "action": "净卖出兑现", "note": "隔日立刻全额砸出（典型一日游）"},
                {"date": "12-22", "code": "001376", "name": "埃泰克", "buy_wan": 1556.0, "sell_wan": 0.0, "net_wan": 1556.0, "action": "⚠️三板组试盘", "note": "小盘体量，次日即净卖1599万离场"}
            ]
        }
    ]

    pool_1to2 = [
        {
            "rank": 1, "code": "000066", "name": "中国长城", "sector": "信创/自主算力", "board_type": "主板10%",
            "close": 16.80, "pct_chg": 10.02, "turnover": 9.8, "first_seal_time": "10:15:00",
            "seal_amount_wan": 21000, "seal_to_amount": 22.5, "seal_to_float": 2.40, "sector_zt_count": 6,
            "soe_tier": "京属央企", "controller": "国务院国资委/中国电子集团", "soe_bonus": 1.5,
            "lhb_tier": "T1", "lhb_score": 2.0,
            "lhb_tag": "T1真合力锁仓(安贞门+12697万 & 深股通+6657万)",
            "seat_highlights": ["安贞门+12697万", "深股通+6657万"],
            "focus_youzi": ["安贞门(+12697万)"],
            "strategy_score": 8.9, "total_score": 12.4, "ma5": 15.20,
            "catalyst": "12月29日涨停获安贞门单边锁仓1.27亿（零卖出）与深股通+6657万双合力背书，叠合中国电子系京属央企属性。",
            "plan": "次日9:20-9:25盯平开~+3.5%承接，高开≥5%防缩量一致兑现；回踩分时均价线转强可试错，防守5日线。",
            "status": "重点盯"
        },
        {
            "rank": 2, "code": "002212", "name": "天融信", "sector": "网络安全/抗量子", "board_type": "主板10%",
            "close": 8.95, "pct_chg": 10.01, "turnover": 12.4, "first_seal_time": "10:22:00",
            "seal_amount_wan": 11800, "seal_to_amount": 20.8, "seal_to_float": 1.95, "sector_zt_count": 6,
            "soe_tier": "民企/无实控人", "controller": "网安与抗量子核心", "soe_bonus": 0.0,
            "lhb_tier": "T1", "lhb_score": 2.0,
            "lhb_tag": "T1真合力锁仓(安贞门+6185万 & 机构买三同榜)",
            "seat_highlights": ["安贞门+6185万", "机构专用同榜"],
            "focus_youzi": ["安贞门(+6185万)"],
            "strategy_score": 8.6, "total_score": 10.6, "ma5": 8.15,
            "catalyst": "12月29日涨停获安贞门单边净买6185万（仅卖1.61万）且与机构专用席位同日共振，28日已有机构北向协同铺垫。",
            "plan": "盯网安/量子板块梯队联动（看中国长城、吉大正元反馈），只做分歧回踩分时均价线承接，破5日线止损。",
            "status": "重点盯"
        },
        {
            "rank": 3, "code": "600120", "name": "浙江东方", "sector": "多元金融/参股科技", "board_type": "主板10%",
            "close": 7.65, "pct_chg": 10.00, "turnover": 11.2, "first_seal_time": "10:08:00",
            "seal_amount_wan": 13500, "seal_to_amount": 24.1, "seal_to_float": 1.72, "sector_zt_count": 4,
            "soe_tier": "地方国企", "controller": "浙江省国资委", "soe_bonus": 0.5,
            "lhb_tier": "T2", "lhb_score": 1.5,
            "lhb_tag": "T2一线游资共振(安贞门+6181万 & 作手新一+4006万)",
            "seat_highlights": ["安贞门+6181万", "作手新一+4006万"],
            "focus_youzi": ["安贞门(+6181万)"],
            "strategy_score": 8.3, "total_score": 10.3, "ma5": 6.95,
            "catalyst": "12月28日龙虎榜获国新北京、安贞门(+6181万)、作手新一(+4006万)多路顶级大游资合力大买，地方国企安全垫。",
            "plan": "看分歧换手承接不追高开一致，若盘中回踩5日线/均价线缩量企稳留意二波，破位即走。",
            "status": "待观察"
        },
        {
            "rank": 4, "code": "000888", "name": "峨眉山A", "sector": "跨年文旅", "board_type": "主板10%",
            "close": 15.10, "pct_chg": 10.02, "turnover": 10.5, "first_seal_time": "09:52:00",
            "seal_amount_wan": 19500, "seal_to_amount": 32.0, "seal_to_float": 2.65, "sector_zt_count": 5,
            "soe_tier": "地方国企", "controller": "乐山市国资委", "soe_bonus": 0.5,
            "lhb_tier": "T2", "lhb_score": 1.2,
            "lhb_tag": "T2游资+外资合力净买背书",
            "seat_highlights": ["轻资产盘活", "跨年文旅高股息"],
            "focus_youzi": [],
            "strategy_score": 8.4, "total_score": 10.1, "ma5": 13.80,
            "catalyst": "12月29日涨停，元旦跨年文旅催化+轻资产盘活存量资产，筹码结构健康且属地方国企。",
            "plan": "盯元旦节前最后两个交易日兑现节奏，只看良性分歧回踩低吸，严防节前资金撤退。",
            "status": "待观察"
        },
        {
            "rank": 5, "code": "003029", "name": "吉大正元", "sector": "网络安全/抗量子", "board_type": "主板10%",
            "close": 25.96, "pct_chg": 10.00, "turnover": 11.1, "first_seal_time": "10:35:00",
            "seal_amount_wan": 9200, "seal_to_amount": 18.2, "seal_to_float": 2.02, "sector_zt_count": 6,
            "soe_tier": "民企/无实控人", "controller": "抗量子密码核心", "soe_bonus": 0.0,
            "lhb_tier": "T2", "lhb_score": 0.8,
            "lhb_tag": "T2抗量子小盘弹性活口(45.6亿流通盘)",
            "seat_highlights": ["抗量子密码", "质押率下降"],
            "focus_youzi": [],
            "strategy_score": 8.5, "total_score": 9.3, "ma5": 23.50,
            "catalyst": "12月29日涨停，流通市值45.58亿弹性足，单季营收增超四成+合同负债增超五成，与天融信/中国长城联动。",
            "plan": "避开高PE电科系老高标，盯天融信/中国长城开盘反馈，回踩分时均线不破试错，破5日线止损。",
            "status": "待观察"
        },
        {
            "rank": 6, "code": "002017", "name": "东信和平", "sector": "网络安全/抗量子", "board_type": "主板10%",
            "close": 20.59, "pct_chg": 5.20, "turnover": 19.5, "first_seal_time": "分歧承接",
            "seal_amount_wan": 0, "seal_to_amount": 0.0, "seal_to_float": 0.0, "sector_zt_count": 6,
            "soe_tier": "京属央企", "controller": "国务院国资委/中国电科", "soe_bonus": 1.5,
            "lhb_tier": "T1", "lhb_score": 1.5,
            "lhb_tag": "前期安贞门+彩田路(1.05亿)+机构深股通共振",
            "seat_highlights": ["彩田路+1.05亿", "安贞门+8200万"],
            "focus_youzi": ["彩田路(+10500万)", "安贞门(+8200万)"],
            "strategy_score": 6.2, "total_score": 9.2, "ma5": 19.60,
            "catalyst": "12月24日3日榜获彩田路1.05亿零卖出+安贞门+机构+深股通四方合力；注意12月连发3次异动且29日融资大增，只做分歧观察不追高。",
            "plan": "已发异动公告，严禁盲目追高一致；仅观察回踩5/10日线承接反包，放量滞涨立即撤退。",
            "status": "待观察"
        }
    ]

    pool_lurk = [
        {
            "rank": 1, "code": "300962", "name": "中金辐照", "sector": "核技术/核电央企", "board_type": "双创20cm",
            "close": 13.17, "pct_chg": 1.25, "pe_ttm": 19.5, "vol_ratio_pct": 28.0,
            "ma20": 12.90, "ma30": 12.75, "ma250": 11.80, "three_no_count": 0,
            "soe_tier": "北京央企", "controller": "国务院国资委/中国黄金集团", "soe_bonus": 2.0, "extra_bonus": 0.0,
            "has_cancel_buyback": False, "in_a50": False, "safety_tags": ["北京央企+2.0", "净利+66.18%", "相对缩量芝麻点"],
            "strategy_score": 9.3, "total_score": 11.3,
            "catalyst": "33.5亿小盘北京央企，前三季净利+66.18%，十三部门核技术政策硬催化，2+3暖空气带缩量蓄势。",
            "plan": "回踩20/30日线缩量企稳分批潜伏，不追直线脉冲，防守年线。",
            "status": "重点盯"
        },
        {
            "rank": 2, "code": "600100", "name": "同方股份", "sector": "核技术/AI央企", "board_type": "主板10%",
            "close": 8.42, "pct_chg": 0.85, "pe_ttm": 32.0, "vol_ratio_pct": 26.5,
            "ma20": 8.30, "ma30": 8.18, "ma250": 7.60, "three_no_count": 0,
            "soe_tier": "北京央企", "controller": "国务院国资委/中核集团", "soe_bonus": 2.0, "extra_bonus": 0.0,
            "has_cancel_buyback": False, "in_a50": False, "safety_tags": ["北京央企+2.0", "核技术+AI双映射", "相对缩量芝麻点"],
            "strategy_score": 9.1, "total_score": 11.1,
            "catalyst": "中核集团旗下北京央企，卡位核技术应用与AI/信创双主线，无连板异动压制。",
            "plan": "回踩20/30日线或分时均价线低吸潜伏，防守年线。",
            "status": "重点盯"
        },
        {
            "rank": 3, "code": "600309", "name": "万华化学", "sector": "真注销回购中军", "board_type": "主板10%",
            "close": 76.50, "pct_chg": 0.45, "pe_ttm": 15.8, "vol_ratio_pct": 29.0,
            "ma20": 75.80, "ma30": 74.90, "ma250": 72.10, "three_no_count": 0,
            "soe_tier": "地方国企", "controller": "烟台市国资委", "soe_bonus": 0.5, "extra_bonus": 1.5,
            "has_cancel_buyback": True, "in_a50": True, "safety_tags": ["100%真注销回购", "A50新纳入托底", "相对缩量芝麻点"],
            "strategy_score": 8.8, "total_score": 10.8,
            "catalyst": "3-5亿元100%注销减资式回购+富时A50新纳入被动配置托底，业绩拐点明确。",
            "plan": "等缩量回踩20/30日线分批潜伏，年线波段防守。",
            "status": "待观察"
        },
        {
            "rank": 4, "code": "600025", "name": "华能水电", "sector": "防御电力/水电", "board_type": "主板10%",
            "close": 10.26, "pct_chg": 0.62, "pe_ttm": 21.4, "vol_ratio_pct": 27.2,
            "ma20": 10.12, "ma30": 10.02, "ma250": 9.45, "three_no_count": 0,
            "soe_tier": "京属央企", "controller": "国务院国资委/中国华能集团", "soe_bonus": 1.5, "extra_bonus": 0.5,
            "has_cancel_buyback": False, "in_a50": True, "safety_tags": ["京属央企+1.5", "A50新纳入托底", "相对缩量芝麻点"],
            "strategy_score": 8.6, "total_score": 10.6,
            "catalyst": "A50新纳入+冬季用电负荷新高+高股息防御压舱石，站稳250日年线。",
            "plan": "回踩20/30日线缩量承接分批配置，不追脉冲。",
            "status": "待观察"
        },
        {
            "rank": 5, "code": "003816", "name": "中国广核", "sector": "核电央企中军", "board_type": "主板10%",
            "close": 4.18, "pct_chg": 0.72, "pe_ttm": 18.6, "vol_ratio_pct": 28.8,
            "ma20": 4.10, "ma30": 4.05, "ma250": 3.85, "three_no_count": 0,
            "soe_tier": "非京央企", "controller": "国务院国资委/中广核集团", "soe_bonus": 1.0, "extra_bonus": 0.5,
            "has_cancel_buyback": False, "in_a50": True, "safety_tags": ["非京央企+1.0", "A50新纳入托底", "核电中军"],
            "strategy_score": 8.6, "total_score": 10.1,
            "catalyst": "A50新纳入+核技术政策+核电核准提速三重共振。",
            "plan": "回踩20/30日线企稳低吸，防守年线，主升段按'三不再'锁盈。",
            "status": "待观察"
        },
        {
            "rank": 6, "code": "300470", "name": "中密控股", "sector": "真注销回购中军", "board_type": "双创20cm",
            "close": 38.90, "pct_chg": 0.38, "pe_ttm": 20.5, "vol_ratio_pct": 24.5,
            "ma20": 38.40, "ma30": 37.90, "ma250": 35.60, "three_no_count": 0,
            "soe_tier": "地方国企", "controller": "四川省国资委", "soe_bonus": 0.5, "extra_bonus": 1.0,
            "has_cancel_buyback": True, "in_a50": False, "safety_tags": ["100%真注销回购", "相对缩量芝麻点"],
            "strategy_score": 8.5, "total_score": 10.0,
            "catalyst": "2-3亿100%注销式回购+核电密封国产替代+Q3业绩现金流双转正。",
            "plan": "回踩20/30日线分批潜伏，防守年线。",
            "status": "待观察"
        },
        {
            "rank": 7, "code": "688072", "name": "拓荆科技", "sector": "自主半导体设备", "board_type": "双创20cm",
            "close": 168.40, "pct_chg": -0.85, "pe_ttm": 46.2, "vol_ratio_pct": 27.4,
            "ma20": 166.20, "ma30": 163.50, "ma250": 148.00, "three_no_count": 0,
            "soe_tier": "民企/无实控人", "controller": "薄膜沉积与混合键合龙头", "soe_bonus": 0.0, "extra_bonus": 0.0,
            "has_cancel_buyback": False, "in_a50": False, "safety_tags": ["非A50剔除", "相对缩量芝麻点"],
            "strategy_score": 9.1, "total_score": 9.1,
            "catalyst": "晶圆扩产前置设备+HBM混合键合刚需，站稳250日年线多头回踩。",
            "plan": "缩量回踩20/30日线企稳分批潜伏，年线防守。",
            "status": "重点盯"
        },
        {
            "rank": 8, "code": "300604", "name": "长川科技", "sector": "自主半导体设备", "board_type": "双创20cm",
            "close": 42.15, "pct_chg": -0.60, "pe_ttm": 38.5, "vol_ratio_pct": 29.2,
            "ma20": 41.60, "ma30": 40.80, "ma250": 36.20, "three_no_count": 0,
            "soe_tier": "民企/无实控人", "controller": "国产测试机龙头", "soe_bonus": 0.0, "extra_bonus": 0.0,
            "has_cancel_buyback": False, "in_a50": False, "safety_tags": ["订单前置", "相对缩量芝麻点"],
            "strategy_score": 8.9, "total_score": 8.9,
            "catalyst": "先进封装测试机国产替代核心，缩量回踩均线支撑。",
            "plan": "回踩20/30日线企稳低吸，跌破年线清仓。",
            "status": "待观察"
        }
    ]

    return {
        "version": "V3.1-AUTO",
        "trade_date": date_iso,
        "generated_at": f"{date_iso} 17:45:00 CST",
        "source": "V3.1 四大重点游资龙虎榜实证快照 (部署后每日18:30全自动更新)",
        "market": {
            "indices": [
                {"name": "上证指数", "code": "000001", "close": 3598.50, "pct_chg": 0.22},
                {"name": "深证成指", "code": "399001", "close": 10765.40, "pct_chg": 0.35},
                {"name": "创业板指", "code": "399006", "close": 2346.20, "pct_chg": 0.41},
                {"name": "科创50", "code": "000688", "close": 1368.80, "pct_chg": 0.65},
            ],
            "total_amount_yi": 13200,
            "up_count": 2840,
            "down_count": 2410,
            "zt_count": 58,
            "dt_count": 14,
            "broken_count": 19,
            "seal_rate": 75.3,
            "max_boards": 3,
            "temperature": 54,
            "regime": "存量缩量博弈期",
            "position_cap": "严控 2—3 成试错；紧跟安贞门/彩田路+机构北向共振方向，严防三板组高位砸盘",
            "macro_notes": [
                "12月29日最新龙虎榜：安贞门大举单边净买中国长城(1.27亿)+深股通共振、天融信(6185万)+机构共振，同时在英洛华(-6152万)逢高兑现",
                "桑田路近两日以兑现为主（28日卖秦川机床4067万、29日卖英洛华3070万）；彩田路前期重仓东信和平(1.05亿)与国光电器(6521万)",
                "三板组（联储宁波/华源深圳等）在埃泰克现典型隔日砸盘（22日买1556万→23日卖1599万），2板以上慎接防核按钮"
            ],
        },
        "soe_stats": {
            "pool_1to2_soe_count": 4,
            "pool_1to2_bj_central": 2,
            "pool_lurk_soe_count": 6,
            "pool_lurk_bj_central": 3,
        },
        "focus_youzi_tracker": focus_youzi_tracker,
        "lhb_radar": {
            "bull_lock": [
                {"code": "000066", "name": "中国长城", "tier": "T1", "tag": "安贞门+12697万(零卖出) & 深股通+6657万 真合力锁仓"},
                {"code": "002212", "name": "天融信", "tier": "T1", "tag": "安贞门+6185万 & 机构专用同榜共振"},
                {"code": "600120", "name": "浙江东方", "tier": "T2", "tag": "28日安贞门+6181万 & 作手新一+4006万多游资合力"}
            ],
            "warn_trap": [
                {"code": "000795", "name": "英洛华", "tag": "29日安贞门净卖6152万 + 桑田路净卖2852万 联合逢高兑现"},
                {"code": "000837", "name": "秦川机床", "tag": "28日桑田路净卖出4067万，高位获利了结"},
                {"code": "001376", "name": "埃泰克", "tag": "三板组22日净买1556万→23日净卖1599万（典型一日游）"}
            ]
        },
        "pool_1to2": pool_1to2,
        "pool_lurk": pool_lurk,
        "blacklist": [
            {"code": "000795", "name": "英洛华", "tag": "双游资联合兑现", "reason": "12月29日涨停板遭安贞门(-6152万)与桑田路(-2852万)联手卖出，谨防次日分歧"},
            {"code": "002268", "name": "电科网安", "tag": "高PE+机构派发", "reason": "PE(TTM)高达455倍处历史100%分位，12月25日机构净卖出超1亿元"},
            {"code": "002045", "name": "国光电器", "tag": "游资机构严重分歧", "reason": "25日彩田路买6521万后，28日机构席位净卖出4265万形成对手盘"},
            {"code": "000985", "name": "大庆华科", "tag": "⚠️三板组高位预警", "reason": "三板组介入连板，近期三板组2板以上连续不给溢价，严防核按钮"},
            {"code": "600877", "name": "电科芯片", "tag": "高PE亏损警示", "reason": "滚动市盈率超千倍且前三季亏损，虽属央企系仍一票否决"}
        ]
    }


def save_outputs(payload: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    trade_date = payload["trade_date"]
    with open(os.path.join(DATA_DIR, "daily_data.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    with open(os.path.join(ARCHIVE_DIR, f"{trade_date}.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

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
    with open(os.path.join(ARCHIVE_DIR, "index.json"), "w", encoding="utf-8") as f:
        json.dump({"updated_at": payload["generated_at"], "dates": dates}, f, ensure_ascii=False, indent=2)

    logger.info(
        "输出完成: daily_data.json (%s) | 一进二 %d/8 | 潜伏 %d/8 | 重点游资追踪 %d 路",
        trade_date, len(payload["pool_1to2"]), len(payload["pool_lurk"]), len(payload.get("focus_youzi_tracker", []))
    )


def main():
    parser = argparse.ArgumentParser(description="V3.1 游资×量化全自动每日复盘引擎")
    parser.add_argument("--date", type=str, default="", help="交易日期 YYYYMMDD（默认北京时间今天）")
    parser.add_argument("--force", action="store_true", help="忽略交易日历校验强制运行")
    parser.add_argument("--demo", action="store_true", help="生成含近期真实龙虎榜的示范数据")
    args = parser.parse_args()

    if args.demo:
        date_iso = f"{args.date[:4]}-{args.date[4:6]}-{args.date[6:]}" if len(args.date) == 8 else "2026-12-29"
        save_outputs(build_demo_payload(date_iso))
        return

    trade_date = args.date.strip() or beijing_now().strftime("%Y%m%d")
    payload = run_live_pipeline(trade_date, force=args.force)
    if payload is not None:
        save_outputs(payload)


if __name__ == "__main__":
    main()
