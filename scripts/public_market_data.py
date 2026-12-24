#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公开行情数据层（新浪财经 + 腾讯财经，完全不依赖东方财富 push2）

设计目的：
  GitHub Actions 共享出口 IP 频繁触发东方财富 push2 限流，导致每日复盘与
  央国企底表季度同步失败。本模块只使用新浪 / 腾讯的公开免费接口：

  - 全市场快照 / 概念与地域板块 / 行业成分 / 交易日历：新浪财经
  - 指数与个股实时报价（含涨停价、买一封单）/ 前复权日线 / 分时：腾讯财经
  - 龙虎榜上榜名单与营业部买卖明细：新浪财经（JSONP）

所有函数返回 pandas.DataFrame 或与原 AkShare 版等价的字典结构，便于上层
打分与输出 schema 保持不变。
"""

import datetime
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, List, Optional, Set, Tuple

import pandas as pd
import requests

SINA_QUOTE_API = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
SINA_LHB_PAGE = "https://vip.stock.finance.sina.com.cn/q/go.php/vInvestConsult/kind/lhb/index.phtml"
SINA_LHB_JSONP = "https://vip.stock.finance.sina.com.cn/q/api/jsonp.php/var%20details=/InvestConsultService.getLHBComBSData"
TENCENT_QT = "https://qt.gtimg.cn/q="
TENCENT_KLINE = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
TENCENT_MINUTE = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"
TENCENT_HISTORY_MINUTE = "https://web.ifzq.gtimg.cn/appstock/app/day/query"

SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://finance.sina.com.cn/",
}
TENCENT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://gu.qq.com/",
}


def _get(url: str, headers: dict, timeout: int = 15, retries: int = 2, encoding: str = "utf-8") -> Optional[str]:
    for i in range(retries + 1):
        try:
            r = requests.get(url, headers=headers, timeout=timeout)
            r.raise_for_status()
            if encoding:
                r.encoding = encoding
            return r.text
        except Exception:
            if i < retries:
                time.sleep(0.6 * (i + 1))
    return None


def _get_json(url: str, headers: dict, timeout: int = 15, retries: int = 2):
    txt = _get(url, headers, timeout=timeout, retries=retries, encoding="gb18030")
    if not txt:
        return None
    txt = txt.strip()
    # 兼容 JSON 数组（新浪行情列表）与 JSONP（/*<script>...*/ var details=({...});）
    try:
        return json.loads(txt)
    except Exception:
        pass
    decoder = json.JSONDecoder()
    if "details=" in txt:
        pos = txt.find("{", txt.find("details="))
        if pos >= 0:
            try:
                return decoder.raw_decode(txt[pos:])[0]
            except Exception:
                pass
    for pos in (0, txt.find("["), txt.find("{")):
        if pos < 0:
            continue
        try:
            return decoder.raw_decode(txt[pos:])[0]
        except Exception:
            continue
    return None


def to_tencent_code(code: str) -> str:
    c = str(code).strip().zfill(6)
    if c.startswith("6"):
        return "sh" + c
    if c.startswith(("8", "4", "92")):
        return "bj" + c
    return "sz" + c


def _round2(val: float) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def limit_ratio(code: str, name: str = "") -> float:
    c = str(code).strip().zfill(6)
    if c.startswith(("8", "4", "92")):
        return 0.30
    if c.startswith(("300", "301", "302", "688", "689")):
        return 0.20
    if "ST" in str(name).upper() or "退" in str(name):
        return 0.05
    return 0.10


def limit_up_price(prev_close: float, code: str, name: str = "") -> float:
    if prev_close <= 0:
        return 0.0
    return _round2(prev_close * (1.0 + limit_ratio(code, name)))


def _map_concurrent(items, worker, max_workers: int = 5):
    results = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(worker, it) for it in items]
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception:
                pass
    return results


# ---------------------------------------------------------------------
# 1. 交易日历 / 指数 / 全市场快照
# ---------------------------------------------------------------------
def fetch_trade_dates(count: int = 340) -> Set[str]:
    """以上证指数日线的交易日作为 A 股交易日历（YYYYMMDD 集合）。"""
    symbol = "sh000001"
    url = f"{TENCENT_KLINE}?param={symbol},day,,,{count},qfq"
    data = _get_json(url, TENCENT_HEADERS)
    if not data:
        return set()
    node = (data.get("data") or {}).get(symbol) or {}
    rows = node.get("qfqday") or node.get("day") or []
    return {str(r[0]).replace("-", "")[:8] for r in rows if r and str(r[0]).startswith("20")}


def fetch_tencent_quotes(codes: List[str]) -> Dict[str, dict]:
    """腾讯批量实时报价（每批 40 只），含涨停价、买一量(封单)等。"""
    uniq = list(dict.fromkeys(str(c).strip().zfill(6) for c in codes if str(c).strip().isdigit()))
    chunks = [uniq[i : i + 40] for i in range(0, len(uniq), 40)]

    def _one(chunk):
        qs = ",".join(to_tencent_code(c) for c in chunk)
        txt = _get(TENCENT_QT + qs, TENCENT_HEADERS, timeout=12, encoding="gb18030")
        out = {}
        if not txt:
            return out
        for line in txt.splitlines():
            m = re.search(r'v_(sh|sz|bj)(\d{6})="([^"]+)"', line)
            if not m:
                continue
            code = m.group(2)
            p = m.group(3).split("~")
            if len(p) < 48:
                continue
            def fnum(idx, default=0.0):
                try:
                    return float(p[idx])
                except Exception:
                    return default
            out[code] = {
                "name": p[1].strip(),
                "close": fnum(3),
                "prev_close": fnum(4),
                "open": fnum(5),
                "buy1_price": fnum(9),
                "buy1_vol_hands": fnum(10),  # 手
                "high": fnum(33),
                "low": fnum(34),
                "amount_wan": fnum(37),
                "turnover": fnum(38),
                "pe": fnum(39) or fnum(52),
                "float_mv_yi": fnum(44),
                "total_mv_yi": fnum(45),
                "limit_up": fnum(47),
                "limit_down": fnum(48),
                "timestamp": p[30] if len(p) > 30 else "",
            }
        return out

    merged: Dict[str, dict] = {}
    for res in _map_concurrent(chunks, _one, max_workers=4):
        merged.update(res)
    return merged


def fetch_indices() -> List[dict]:
    """四大指数实时行情（腾讯 qt），输出与原 fetch_indices_ak 一致。"""
    targets = [
        ("000001", "上证指数", "sh000001"),
        ("399001", "深证成指", "sz399001"),
        ("399006", "创业板指", "sz399006"),
        ("000688", "科创50", "sh000688"),
    ]
    txt = _get(TENCENT_QT + ",".join(t[2] for t in targets), TENCENT_HEADERS, timeout=12, encoding="gb18030")
    quotes: Dict[str, dict] = {}
    for line in (txt or "").splitlines():
        m = re.search(r'v_(sh|sz|bj)(\d{6})="([^"]+)"', line)
        if not m:
            continue
        p = m.group(3).split("~")
        if len(p) < 33:
            continue
        try:
            quotes[m.group(1) + m.group(2)] = {"close": float(p[3]), "prev_close": float(p[4])}
        except Exception:
            pass
    results = []
    for code, name, tc in targets:
        q = quotes.get(tc)
        results.append({
            "name": name,
            "code": code,
            "close": round(q["close"], 2) if q and q["close"] > 0 else 0.0,
            "pct_chg": round((q["close"] - q["prev_close"]) / q["prev_close"] * 100.0, 2)
            if q and q["prev_close"] > 0 else 0.0,
        })
    return results


def _sina_node_count(node: str) -> int:
    url = f"{SINA_QUOTE_API}/Market_Center.getHQNodeStockCount?node={node}"
    txt = _get(url, SINA_HEADERS, timeout=12)
    m = re.search(r'"(\d+)"', txt or "")
    return int(m.group(1)) if m else 0


def fetch_sina_node_rows(node: str, page_size: int = 100, max_workers: int = 5) -> List[dict]:
    """分页抓取新浪行情节点（hs_a / hs_bjs / 行业 / 概念 / 地域）。"""
    total = _sina_node_count(node)
    if total <= 0:
        return []
    pages = list(range(1, (total + page_size - 1) // page_size + 1))

    def _page(p):
        url = (
            f"{SINA_QUOTE_API}/Market_Center.getHQNodeData"
            f"?page={p}&num={page_size}&sort=symbol&asc=1&node={node}"
        )
        data = _get_json(url, SINA_HEADERS, timeout=15)
        return data if isinstance(data, list) else []

    rows: List[dict] = []
    seen = set()
    for part in _map_concurrent(pages, _page, max_workers=max_workers):
        for r in part:
            code = str(r.get("code", "")).strip().zfill(6)
            if code and code not in seen:
                seen.add(code)
                rows.append(r)
    return rows


def fetch_spot_df() -> pd.DataFrame:
    """全市场 A 股（沪深 + 北交所）快照，列名与 AkShare stock_zh_a_spot_em 对齐。"""
    rows = []
    for node in ("hs_a", "hs_bjs"):
        rows.extend(fetch_sina_node_rows(node, page_size=100, max_workers=6))

    records = []
    for r in rows:
        code = str(r.get("code", "")).strip().zfill(6)
        if not code.isdigit() or len(code) != 6:
            continue
        try:
            close = float(r.get("trade") or 0)
        except Exception:
            close = 0.0
        if close <= 0:
            continue
        def fnum(key, default=0.0):
            try:
                v = float(r.get(key))
                return v if v == v else default  # NaN guard
            except Exception:
                return default
        records.append({
            "代码": code,
            "名称": str(r.get("name", "")).strip(),
            "最新价": close,
            "涨跌幅": fnum("changepercent"),
            "成交额": fnum("amount"),
            "换手率": fnum("turnoverratio"),
            "流通市值": fnum("nmc") * 1e4,  # 新浪 nmc 单位：万元 -> 元
            "市盈率-动态": fnum("per"),
            "最高": fnum("high"),
            "昨收": fnum("settlement"),
            "60日涨跌幅": 0.0,
        })
    return pd.DataFrame(records)


def fetch_industry_map() -> Dict[str, str]:
    """新浪行业分类（新浪行业 + 细分行业）：股票代码 -> 所属行业名称。"""
    items = []
    for url in (
        "https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php",
        "https://money.finance.sina.com.cn/q/view/newFLJK.php?param=industry",
    ):
        txt = _get(url, SINA_HEADERS, encoding="gb18030")
        if not txt:
            continue
        try:
            sectors = json.loads(txt[txt.find("{") : txt.rfind("}") + 1])
        except Exception:
            continue
        for key, val in sectors.items():
            parts = val.split(",")
            if len(parts) >= 2 and key:
                items.append((key, parts[1]))
    items = list(dict.fromkeys(items))

    def _sector(node_label):
        node, label = node_label
        return {str(r.get("code", "")).strip().zfill(6): label
                for r in fetch_sina_node_rows(node, page_size=100, max_workers=4)
                if str(r.get("code", "")).strip().isdigit()}

    mapping: Dict[str, str] = {}
    for part in _map_concurrent(items, _sector, max_workers=6):
        mapping.update(part)
    return mapping


# ---------------------------------------------------------------------
# 2. 涨停池 / 炸板池（新浪快照 + 腾讯涨停价/封单/分时/日线）
# ---------------------------------------------------------------------
def _scan_minute_rows(rows, limit_px: float) -> Tuple[str, int]:
    """从分钟价格序列计算 (首次封板时间 HHMMSS, 炸板次数)。"""
    first_seal = ""
    broken = 0
    was_limit = False
    for row in rows or []:
        if isinstance(row, str):
            row = row.split()
        if len(row) < 2:
            continue
        t = str(row[0]).strip()
        if not re.fullmatch(r"\d{4}", t) or not ("0930" <= t <= "1500"):
            continue
        try:
            px = float(row[1])
        except Exception:
            continue
        at_limit = limit_px > 0 and px >= limit_px - 0.011
        if at_limit:
            if not first_seal:
                first_seal = t + "00"
        elif was_limit:
            broken += 1
        was_limit = at_limit
    return first_seal or "100000", broken


def _minute_details(code: str, limit_px: float, date_yyyymmdd: str = "") -> Tuple[str, int]:
    """返回 (首次封板时间 HHMMSS, 炸板次数)；仅使用与目标交易日一致的分时数据。
    当日运行用实时分时，重跑历史日期时回退到腾讯历史分时（最近 5 个交易日）。
    """
    tc = to_tencent_code(code)
    rows = None
    data = _get_json(f"{TENCENT_MINUTE}?code={tc}", TENCENT_HEADERS, timeout=10, retries=1)
    if data:
        inner = ((data.get("data") or {}).get(tc) or {}).get("data") or {}
        if not date_yyyymmdd or str(inner.get("date", "")).replace("-", "")[:8] == date_yyyymmdd:
            rows = inner.get("data") or []

    if rows is None and date_yyyymmdd and len(date_yyyymmdd) == 8:
        date_iso = f"{date_yyyymmdd[:4]}-{date_yyyymmdd[4:6]}-{date_yyyymmdd[6:]}"
        hist = _get_json(
            f"{TENCENT_HISTORY_MINUTE}?code={tc}&date={date_iso}",
            TENCENT_HEADERS,
            timeout=10,
            retries=1,
        )
        if hist:
            for day in ((hist.get("data") or {}).get(tc) or {}).get("data") or []:
                if str(day.get("date", "")).replace("-", "")[:8] == date_yyyymmdd:
                    rows = [str(x).split() for x in (day.get("data") or [])]
                    break
    return _scan_minute_rows(rows, limit_px)


def _consecutive_boards(code: str, date_iso: str, ratio: float) -> int:
    """用前复权日线估算连板数（含当日）。"""
    df = fetch_daily_kline(code, date_iso, count=40)
    if df is None or len(df) < 2:
        return 1
    df = df.sort_values("日期").reset_index(drop=True)
    if str(df.iloc[-1]["日期"])[:10] != date_iso:
        return 1
    boards = 0
    for i in range(len(df) - 1, 0, -1):
        prev_c = float(df.iloc[i - 1]["收盘"])
        c = float(df.iloc[i]["收盘"])
        if prev_c > 0 and (c / prev_c - 1.0) >= ratio - 0.004:
            boards += 1
        else:
            break
    return boards


def fetch_limit_pools(
    spot_df: pd.DataFrame, industry_map: Dict[str, str], date_iso: str
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """基于理论涨停价 + 腾讯实时涨停价识别涨停池与炸板池。"""
    if spot_df is None or spot_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    df = spot_df.copy()
    df["limit_px"] = [
        limit_up_price(float(r["昨收"]), r["代码"], r["名称"])
        for _, r in df.iterrows()
    ]
    df["high"] = pd.to_numeric(df["最高"], errors="coerce").fillna(0.0)
    # 候选：日内最高价触及理论涨停价（含 1 分钱容差）
    candidates = df[df["high"] >= df["limit_px"] - 0.02].copy()
    quotes = fetch_tencent_quotes(candidates["代码"].tolist())

    zt_rows: List[dict] = []
    zb_rows: List[dict] = []
    for _, r in candidates.iterrows():
        code = r["代码"]
        q = quotes.get(code) or {}
        limit_px = float(q.get("limit_up") or 0) or float(r["limit_px"])
        close = float(q.get("close") or r["最新价"])
        high = max(float(q.get("high") or 0), float(r["high"]))
        if limit_px <= 0 or high < limit_px - 0.011:
            continue

        turnover = float(q.get("turnover") or r["换手率"])
        amount = float(q.get("amount_wan") or 0) * 1e4 or float(r["成交额"])
        float_mv = float(q.get("float_mv_yi") or 0) * 1e8 or float(r["流通市值"])
        pct_chg = float(r["涨跌幅"])
        sector = industry_map.get(code, "综合") or "综合"
        common = {
            "代码": code,
            "名称": r["名称"],
            "涨跌幅": pct_chg,
            "换手率": turnover,
            "成交额": amount,
            "流通市值": float_mv,
            "最新价": close,
            "所属行业": sector,
        }
        if close >= limit_px - 0.011:
            b1p = float(q.get("buy1_price") or 0)
            b1v = float(q.get("buy1_vol_hands") or 0)
            seal_yuan = b1p * b1v * 100.0 if b1p >= limit_px - 0.011 and b1v > 0 else 0.0
            zt_rows.append({**common, "封板资金": seal_yuan})
        else:
            zb_rows.append(common)

    # 涨停池补充首次封板时间、炸板次数、连板数
    def _enrich_zt(item):
        code = item["代码"]
        first_t, broken = _minute_details(
            code, float(quotes.get(code, {}).get("limit_up") or 0), date_iso.replace("-", "")
        )
        boards = _consecutive_boards(code, date_iso, limit_ratio(code, item["名称"]))
        return {**item, "首次封板时间": first_t, "炸板次数": broken, "连板数": boards}

    zt_enriched = _map_concurrent(zt_rows, _enrich_zt, max_workers=4)
    zt_df = pd.DataFrame(zt_enriched)
    zb_df = pd.DataFrame(zb_rows)
    return zt_df, zb_df


# ---------------------------------------------------------------------
# 3. 龙虎榜（新浪每日详情 + 营业部买卖 JSONP）
# ---------------------------------------------------------------------
def fetch_lhb(date_yyyymmdd: str) -> Tuple[Set[str], Dict[str, List[dict]]]:
    """返回 (上榜股票代码集合, {code: [seat_dict, ...]})，金额单位万元。"""
    date_iso = f"{date_yyyymmdd[:4]}-{date_yyyymmdd[4:6]}-{date_yyyymmdd[6:]}"
    txt = _get(SINA_LHB_PAGE, SINA_HEADERS, timeout=20, encoding="gb18030")
    if not txt:
        return set(), {}
    pairs = re.findall(r"showDetail\('(\d+)','(\d{6})','(\d{4}-\d{2}-\d{2})'", txt)
    tasks = list(dict.fromkeys((typ, code) for typ, code, dt in pairs if dt == date_iso))
    lhb_codes = {code for _, code in tasks}

    def _seats(task):
        typ, code = task
        url = f"{SINA_LHB_JSONP}?symbol={code}&tradedate={date_iso}&type={typ}"
        data = _get_json(url, SINA_HEADERS, timeout=10, retries=1)
        if not data:
            return code, []
        seats: Dict[str, dict] = {}
        for side in ("buy", "sell"):
            for row in data.get(side) or []:
                name = str(row.get("comName", "")).strip()
                if not name:
                    continue
                try:
                    buy_wan = float(row.get("buyAmount") or 0)
                    sell_wan = float(row.get("sellAmount") or 0)
                except Exception:
                    continue
                if name not in seats:
                    seats[name] = {"seat_name": name, "buy_amount": 0.0, "sell_amount": 0.0}
                seats[name]["buy_amount"] = max(seats[name]["buy_amount"], round(buy_wan, 1))
                seats[name]["sell_amount"] = max(seats[name]["sell_amount"], round(sell_wan, 1))
        return code, list(seats.values())

    seats_by_code: Dict[str, List[dict]] = {}
    for code, items in _map_concurrent(tasks, _seats, max_workers=5):
        if items:
            existing = seats_by_code.setdefault(code, [])
            existing.extend(items)
    return lhb_codes, seats_by_code


# ---------------------------------------------------------------------
# 4. 前复权日线（腾讯 qfq）
# ---------------------------------------------------------------------
def fetch_daily_kline(code: str, end_date_iso: str, count: int = 330) -> Optional[pd.DataFrame]:
    """腾讯前复权日线，返回与原 AkShare stock_zh_a_hist(adjust='qfq') 兼容的中文列。"""
    tc = to_tencent_code(code)
    url = f"{TENCENT_KLINE}?param={tc},day,,,{count},qfq"
    data = _get_json(url, TENCENT_HEADERS, timeout=12, retries=1)
    if not data:
        return None
    node = (data.get("data") or {}).get(tc) or {}
    rows = node.get("qfqday") or node.get("day") or []
    recs = []
    for r in rows:
        if len(r) < 6:
            continue
        d = str(r[0])[:10]
        if d > end_date_iso:
            continue
        try:
            o, c, h, l, v = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
        except Exception:
            continue
        if c <= 0:
            continue
        recs.append({
            "日期": d,
            "开盘": o,
            "收盘": c,
            "最高": h,
            "最低": l,
            "成交量": v,
            "成交额": float(r[8]) if len(r) > 8 and str(r[8]).replace(".", "", 1).isdigit() else 0.0,
        })
    if not recs:
        return None
    return pd.DataFrame(recs).sort_values("日期").reset_index(drop=True)


# ---------------------------------------------------------------------
# 5. 新浪概念 / 地域板块成分（供 SOE 底表季度同步）
# ---------------------------------------------------------------------
def fetch_sina_concept_index() -> Dict[str, str]:
    """新浪概念板块 key -> 板块名称。"""
    txt = _get("https://money.finance.sina.com.cn/q/view/newFLJK.php?param=class", SINA_HEADERS, encoding="gb18030")
    if not txt:
        return {}
    try:
        j = json.loads(txt[txt.find("{") : txt.rfind("}") + 1])
    except Exception:
        return {}
    out = {}
    for key, val in j.items():
        parts = val.split(",")
        if len(parts) >= 2:
            out[key] = parts[1]
    return out


def fetch_sina_area_index() -> Dict[str, str]:
    """新浪地域板块 key -> 板块名称。"""
    txt = _get("https://money.finance.sina.com.cn/q/view/newFLJK.php?param=area", SINA_HEADERS, encoding="gb18030")
    if not txt:
        return {}
    try:
        j = json.loads(txt[txt.find("{") : txt.rfind("}") + 1])
    except Exception:
        return {}
    out = {}
    for key, val in j.items():
        parts = val.split(",")
        if len(parts) >= 2:
            out[key] = parts[1]
    return out


def fetch_sector_codes(node: str) -> Set[str]:
    rows = fetch_sina_node_rows(node, page_size=100, max_workers=4)
    return {str(r.get("code", "")).strip().zfill(6) for r in rows
            if str(r.get("code", "")).strip().isdigit()}
