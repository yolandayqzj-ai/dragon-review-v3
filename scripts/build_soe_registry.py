#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
央国企 5 档底表全市场自动构建 / 季度更新脚本
分层标准：
  1. 北京央企 (+2.0): 中央国有企业/国务院国资委/财政部实控，且注册地/总部位于北京
  2. 京属央企 (+1.5): 中央国有企业二级/三级子公司，归属在京央企集团体系（如电科/中核/中航/华能/华电/国家电网/中国黄金等）
  3. 非京央企 (+1.0): 中央国有企业，总部位于京外（如中广核/中国远洋海运/东风/一汽/中船上海等）
  4. 地方国企 (+0.5): 省/市/区级国资委或地方财政实控
  5. 民企/无实控人 (+0.0): 其他

说明：本脚本会保留 data/soe_registry.csv 中已手工校准的核心条目，仅补全缺失股票，确保准确度。
"""

import os
import csv
import time
import logging
from typing import Dict, Set
import pandas as pd

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")
logger = logging.getLogger("soe_builder")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOE_CSV = os.path.join(BASE_DIR, "data", "soe_registry.csv")

BEIJING_CENTRAL_GROUP_KEYWORDS = [
    "电科", "中核", "核电", "华能", "华电", "大唐", "国家电投", "国电", "国家电网",
    "中航", "航发", "航天", "兵器", "中船", "中国黄金", "中金", "中铁", "铁建",
    "中交", "中建", "中石油", "中石化", "中海油", "中移动", "中联通", "中电信",
    "保利", "中粮", "五矿", "中煤", "中铝", "国药", "通用技术", "中化", "国机",
    "中国电子", "中建材", "中国节能", "国投", "诚通", "国新", "招商局", "华润"
]


def load_existing(path: str) -> Dict[str, dict]:
    existing = {}
    if not os.path.exists(path):
        return existing
    with open(path, "r", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            code = str(row.get("code", "")).strip().zfill(6)
            if code:
                existing[code] = row
    return existing


def fetch_board_codes(ak, board_name: str, board_type: str = "concept") -> Set[str]:
    """抓取东方财富概念板块或地域板块成分股代码集合"""
    codes: Set[str] = set()
    for attempt in range(3):
        try:
            if board_type == "concept":
                df = ak.stock_board_concept_cons_em(symbol=board_name)
            else:
                df = ak.stock_board_industry_cons_em(symbol=board_name)
            if df is not None and not df.empty and "代码" in df.columns:
                codes = {str(c).strip().zfill(6) for c in df["代码"].tolist()}
                logger.info("板块 [%s] 获取成功，共 %d 只", board_name, len(codes))
                return codes
        except Exception as exc:
            logger.warning("板块 [%s] 第 %d 次抓取失败: %s", board_name, attempt + 1, exc)
            time.sleep(2 * (attempt + 1))
    return codes


def main():
    import akshare as ak

    existing = load_existing(SOE_CSV)
    logger.info("已加载本地手工校准底表: %d 条", len(existing))

    # 1. 拉取全市场 A 股列表
    spot_df = ak.stock_zh_a_spot_em()
    code_to_name = {
        str(r["代码"]).strip().zfill(6): str(r["名称"]).strip()
        for _, r in spot_df.iterrows()
    }
    logger.info("全市场 A 股总数: %d", len(code_to_name))

    # 2. 通过概念板块快速构建央企 / 国企 / 北京板块集合（毫秒级，避免逐只请求 5000 次 F10 被封）
    central_codes = set()
    for name in ["央企国企改革", "中字头股票", "央企改革"]:
        central_codes |= fetch_board_codes(ak, name, "concept")

    local_soe_codes = set()
    for name in ["国企改革", "地方国企改革", "深圳国企改革", "上海国企改革", "北京国企改革"]:
        local_soe_codes |= fetch_board_codes(ak, name, "concept")

    beijing_codes = set()
    for name in ["北京板块", "京津冀"]:
        beijing_codes |= fetch_board_codes(ak, name, "concept")

    # 3. 合成并分级（已手工校准的条目优先保留）
    merged: Dict[str, dict] = dict(existing)
    added = 0
    for code, name in code_to_name.items():
        if code in merged:
            # 仅更新最新名称（如更名）
            merged[code]["name"] = name
            continue

        is_central = (code in central_codes) or name.startswith(("中国", "中核", "中航", "中船", "中铁", "中建", "中煤", "中油", "中远", "中粮", "中钢", "中金"))
        is_bj_group = any(k in name for k in BEIJING_CENTRAL_GROUP_KEYWORDS)
        is_beijing = code in beijing_codes

        if is_central and is_beijing:
            tier, ctrl, prov = "北京央企", "国务院国资委/中央部委(自动识别)", "北京市"
        elif is_central and is_bj_group:
            tier, ctrl, prov = "京属央企", "在京央企集团下属平台(自动识别)", "待校准"
        elif is_central:
            tier, ctrl, prov = "非京央企", "中央国有企业(自动识别)", "京外"
        elif code in local_soe_codes:
            tier, ctrl, prov = "地方国企", "地方国资委(自动识别)", "北京市" if is_beijing else "地方"
        else:
            continue  # 民企默认 +0.0，无需写入底表，保持 CSV 精简

        merged[code] = {
            "code": code,
            "name": name,
            "soe_tier": tier,
            "controller": ctrl,
            "province": prov,
        }
        added += 1

    # 4. 排序写回 CSV
    tier_order = {"北京央企": 1, "京属央企": 2, "非京央企": 3, "地方国企": 4, "民企/无实控人": 5}
    rows = sorted(merged.values(), key=lambda x: (tier_order.get(x["soe_tier"], 9), x["code"]))

    os.makedirs(os.path.dirname(SOE_CSV), exist_ok=True)
    with open(SOE_CSV, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["code", "name", "soe_tier", "controller", "province"])
        writer.writeheader()
        writer.writerows(rows)

    logger.info("央国企底表更新完成！新增 %d 条，当前总计 %d 条 -> %s", added, len(rows), SOE_CSV)


if __name__ == "__main__":
    main()
