#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""secondhand-hunter :: filter.py

纯 Python 的二手商品过滤 / 比价 / 风险打分器，不依赖浏览器。

输入：search.py 生成的 JSON（也可传单个商品列表）
输出：终端表格 + 可选 JSON 报告（含判定、风险分、命中信号）

判定等级
--------
OK         未发现已知红旗（不等于安全）
CAUTION    存在弱信号，需要补充证据或压价
SUSPICIOUS 价格异常 / 信息缺失，默认不建议交易
REJECT     命中高危红线（ID 锁、引流、定金等），建议放弃

用法
----
    python scripts/filter.py data/search.json --budget 4500
    python scripts/filter.py data/search.json --budget 4500 --out data/report.json
    python scripts/filter.py data/search.json --format json
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VERSION = "0.1.0"

SEVERITY_WEIGHT = {"high": 45, "medium": 25, "low": 10}
VERDICT_RANK = {"OK": 0, "CAUTION": 1, "SUSPICIOUS": 2, "REJECT": 3}


@dataclass(frozen=True)
class Rule:
    code: str
    label: str
    severity: str
    pattern: re.Pattern[str]


# 说明：负向 lookbehind 用于避免把"无锁/无维修/无进水"误判为风险。
RULES: tuple[Rule, ...] = (
    Rule(
        "id_lock",
        "ID 锁 / 隐藏 ID",
        "high",
        re.compile(r"(?<!无)(?<!没有)(?:id\s*锁|隐藏\s*id|带\s*id)", re.IGNORECASE),
    ),
    Rule(
        "activation_lock",
        "激活锁 / 无法激活",
        "high",
        re.compile(r"激活锁|无法激活|不能激活|账号锁"),
    ),
    Rule(
        "carrier_lock",
        "卡贴 / 网络锁 / 有锁机",
        "high",
        re.compile(
            r"卡贴|黑解|内置卡贴|网络锁|有锁机|运营商锁|au\s*锁|docomo\s*锁",
            re.IGNORECASE,
        ),
    ),
    Rule(
        "mdm",
        "监管机 / 配置机 / MDM 锁",
        "high",
        re.compile(r"监管机|监管锁|配置机|配置锁|\bmdm\b", re.IGNORECASE),
    ),
    Rule(
        "refurbished",
        "组装 / 扩容 / 翻新机",
        "high",
        re.compile(r"组装机|妖机|扩容机|改版机|翻新机|翻新|组装"),
    ),
    Rule(
        "liquid_damage",
        "进水 / 大修 / 主板维修",
        "high",
        re.compile(r"(?<!无)(?<!没有)(?:进水|大修|主板修|修过主板)"),
    ),
    Rule(
        "baseband",
        "通信 / 基带故障",
        "high",
        re.compile(r"不能插卡|不读卡|无信号|基带(?:坏|故障|虚焊)"),
    ),
    Rule(
        "refuse_inspection",
        "拒绝验机 / 只走私下",
        "high",
        re.compile(r"不支持验机|拒绝验机|只走私下|私下交易|先确认收货"),
    ),
    Rule(
        "diversion",
        "引流站外",
        "high",
        re.compile(
            r"加\s*(?:微信|vx|v信|wx|qq)|微信\s*[:：]?\s*[a-z0-9_-]{4,}"
            r"|(?:vx|wx)\s*[:：]?\s*[a-z0-9_-]{4,}|qq\s*[:：]?\s*\d{5,}"
            r"|扫码|二维码|站外|主页有\s*(?:v|微信)",
            re.IGNORECASE,
        ),
    ),
    Rule(
        "phone_number",
        "直接留手机号",
        "high",
        re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    ),
    Rule(
        "deposit",
        "定金 / 押金 / 留货",
        "high",
        re.compile(r"定金|订金|押金|诚意金|留货|先款"),
    ),
    Rule(
        "blind_box",
        "盲盒 / 抽奖 / 福袋",
        "high",
        re.compile(r"盲盒|抽奖|随机发货|福袋"),
    ),
    Rule(
        "no_face_id",
        "面容 / 生物识别故障",
        "medium",
        re.compile(
            r"无面容|面容不可用|面容坏|face\s*id\s*(?:坏|不可用)", re.IGNORECASE
        ),
    ),
    Rule(
        "bypass",
        "无法更新/还原（绕过机）",
        "high",
        re.compile(r"(?:不可|不能)(?:更新|还原)|绕过激活|跳过激活|无法激活"),
    ),
    Rule(
        "modified_shell",
        "改装 / 换壳机",
        "medium",
        re.compile(r"改\s*\d+\s*pro|换壳|改壳|换后盖|改后盖", re.IGNORECASE),
    ),
    Rule(
        "screen_repair",
        "换屏 / 屏幕维修",
        "medium",
        re.compile(r"(?<!无)(?<!没有)(?:换(?:过|了)?(?:国产|原装|全新|oled|lcd)?屏(?:幕)?|压过屏)", re.IGNORECASE),
    ),
    Rule(
        "cracked",
        "碎裂 / 裂纹",
        "medium",
        re.compile(r"碎裂|裂纹|裂痕"),
    ),
    Rule(
        "screen_damage",
        "屏幕内爆 / 漏液 / 竖线",
        "high",
        re.compile(r"内爆|漏液|竖线|绿线|屏幕损坏"),
    ),
    Rule(
        "screen_defect",
        "屏幕老化 / 透图 / 坏点",
        "medium",
        re.compile(r"烧屏|透图|屏幕老化|亮点|坏点|黑斑|彩点|触摸不灵|屏幕有斑"),
    ),
    Rule(
        "repair_history",
        "有维修史",
        "medium",
        re.compile(r"(?<!无)(?<!没有)(?:维修|拆修|修过)"),
    ),
    Rule(
        "non_retail",
        "非零售机（资源/权益/展示机）",
        "medium",
        re.compile(r"资源机|权益机|展示机|官换机|官翻机|演示机"),
    ),
    Rule(
        "too_good_claim",
        "绝对化低价话术",
        "medium",
        re.compile(r"全网最低|史上最低|白菜价|捡漏价|骨折价"),
    ),
    Rule(
        "story_origin",
        "来源故事 / 急出",
        "low",
        re.compile(r"急出|急售|朋友代出|帮朋友|年会|抽奖|抵债|公司发的"),
    ),
)

TITLE_MAX = 46
DEFAULT_MAX_RATIO = 0.6


def configure_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # pragma: no cover
            pass


def log(message: str) -> None:
    print(f"[secondhand-hunter] {message}", file=sys.stderr, flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def coerce_price(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    if isinstance(value, str):
        match = re.search(r"[0-9][0-9,]*(?:\.[0-9]+)?", value)
        if match:
            try:
                return float(match.group(0).replace(",", ""))
            except ValueError:
                return None
    return None


def is_plain_item(item: dict[str, Any]) -> bool:
    return bool(clean(item.get("title")) or clean(item.get("description")))


def load_items(source: str) -> tuple[list[dict[str, Any]], str]:
    if source == "-":
        raw_text = sys.stdin.read()
        label = "<stdin>"
    else:
        path = Path(source)
        raw_text = path.read_text(encoding="utf-8")
        label = str(path)

    data = json.loads(raw_text)
    if isinstance(data, dict):
        items = data.get("items", [])
    elif isinstance(data, list):
        items = data
    else:
        raise ValueError("JSON 顶层必须是对象或数组")

    if not isinstance(items, list):
        raise ValueError("items 字段必须是数组")

    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            log(f"跳过第 {index + 1} 条：不是对象")
            continue
        if not is_plain_item(item):
            log(f"跳过第 {index + 1} 条：缺少标题/描述")
            continue
        normalized.append(dict(item))
    return normalized, label


def match_keyword_flags(text: str) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rule in RULES:
        if rule.code in seen:
            continue
        match = rule.pattern.search(text)
        if not match:
            continue
        seen.add(rule.code)
        flags.append(
            {
                "code": rule.code,
                "label": rule.label,
                "severity": rule.severity,
                "evidence": clean(match.group(0))[:60],
                "source": "keyword",
            }
        )
    return flags


def price_flags(
    price: float | None,
    baseline: float | None,
    max_ratio: float,
) -> list[dict[str, Any]]:
    if price is None:
        return [
            {
                "code": "price_missing",
                "label": "价格缺失",
                "severity": "medium",
                "evidence": "列表页未解析到价格，需人工确认",
                "source": "price",
            }
        ]
    if baseline is None or baseline <= 0:
        return []

    ratio = price / baseline
    if ratio < max_ratio:
        severity = "high" if ratio < max_ratio * 0.67 else "medium"
        return [
            {
                "code": "price_anomaly",
                "label": "异常低价",
                "severity": severity,
                "evidence": f"¥{price:,.0f} 仅为参考价 ¥{baseline:,.0f} 的 {ratio:.0%}",
                "source": "price",
                "ratio": round(ratio, 3),
            }
        ]
    return []


def verdict_for(flags: list[dict[str, Any]], score: int) -> str:
    has_high_keyword = any(
        flag["severity"] == "high" and flag["source"] == "keyword" for flag in flags
    )
    has_price_flag = any(flag["source"] == "price" for flag in flags)

    if has_high_keyword:
        return "REJECT"
    if has_price_flag:
        return "SUSPICIOUS"
    if score >= 60:
        return "SUSPICIOUS"
    if flags:
        return "CAUTION"
    return "OK"


def analyze(
    items: list[dict[str, Any]],
    budget: float | None,
    max_ratio: float,
    baseline_mode: str = "auto",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    prices = [p for p in (coerce_price(item.get("price")) for item in items) if p]
    median_price = statistics.median(prices) if prices else None

    if baseline_mode == "median":
        baseline = float(median_price) if median_price else None
        baseline_source = "median" if median_price else "none"
    elif baseline_mode == "budget":
        baseline = float(budget) if budget is not None else median_price
        baseline_source = "budget" if budget is not None else ("median" if median_price else "none")
    else:  # auto：预算只是上限，样本足够时用中位数更稳
        if median_price is not None and len(prices) >= 5:
            baseline = float(median_price)
            baseline_source = "median"
        elif budget is not None:
            baseline = float(budget)
            baseline_source = "budget"
        else:
            baseline = float(median_price) if median_price else None
            baseline_source = "median" if median_price else "none"

    analyzed: list[dict[str, Any]] = []
    for item in items:
        price = coerce_price(item.get("price"))
        text = clean(item.get("title")) + " " + clean(item.get("description"))

        flags = match_keyword_flags(text)
        flags.extend(price_flags(price, baseline, max_ratio))

        score = min(
            100,
            sum(SEVERITY_WEIGHT.get(flag["severity"], 0) for flag in flags),
        )
        verdict = verdict_for(flags, score)

        result = dict(item)
        result["price"] = price
        result["price_vs_baseline"] = (
            round(price / baseline, 3) if price and baseline else None
        )
        result["verdict"] = verdict
        result["risk_score"] = score
        result["flags"] = flags
        analyzed.append(result)

    counts = {name: 0 for name in VERDICT_RANK}
    for item in analyzed:
        counts[item["verdict"]] += 1

    meta = {
        "tool": "secondhand-hunter/filter",
        "version": VERSION,
        "generated_at": now_iso(),
        "total": len(analyzed),
        "budget": budget,
        "baseline_price": baseline,
        "baseline_source": baseline_source,
        "baseline_mode": baseline_mode,
        "median_price": median_price,
        "price_ratio_threshold": max_ratio,
        "counts": counts,
        "read_only": True,
        "disclaimer": (
            "本报告仅基于列表页公开文本做启发式筛查，不构成购买建议，"
            "也不能识别所有骗局。未发现红旗不等于商品安全，交易前请人工验机。"
        ),
    }
    return analyzed, meta


def sort_items(items: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    if mode == "price":
        return sorted(
            items,
            key=lambda it: (it.get("price") is None, it.get("price") or 0),
        )
    if mode == "risk":
        return sorted(
            items,
            key=lambda it: (
                -VERDICT_RANK.get(it["verdict"], 0),
                -(it.get("risk_score") or 0),
                it.get("price") or 0,
            ),
        )
    return items


def shorten(text: str, limit: int = TITLE_MAX) -> str:
    text = clean(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def table_cell(text: str) -> str:
    return shorten(text).replace("|", "\\|") or "-"


def format_table(items: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    baseline = meta.get("baseline_price")
    median = meta.get("median_price")
    counts = meta.get("counts", {})

    lines = [
        "## 筛选结论",
        "",
        f"- 基准价：{f'¥{baseline:,.0f}' if baseline else '无'}（{meta.get('baseline_source')}）"
        f"；样本中位数：{f'¥{median:,.0f}' if median else '无'}",
        f"- 判定分布：OK {counts.get('OK', 0)} / CAUTION {counts.get('CAUTION', 0)}"
        f" / SUSPICIOUS {counts.get('SUSPICIOUS', 0)} / REJECT {counts.get('REJECT', 0)}",
        "",
        "| # | 判定 | 价格 | 平台 | 标题 | 关键信号 |",
        "|---|------|------|------|------|----------|",
    ]

    for index, item in enumerate(items, start=1):
        price = item.get("price")
        price_text = f"¥{price:,.0f}" if price else "未知"
        signals = "; ".join(flag["label"] for flag in item.get("flags", [])) or "无"
        lines.append(
            "| {index} | {verdict} | {price} | {platform} | {title} | {signals} |".format(
                index=index,
                verdict=item["verdict"],
                price=price_text,
                platform=table_cell(str(item.get("platform_label") or item.get("platform") or "-")),
                title=table_cell(clean(item.get("title"))),
                signals=table_cell(signals),
            )
        )

    lines.extend(
        [
            "",
            "> 判定为启发式结果；REJECT 建议直接放弃，SUSPICIOUS 默认不建议交易。",
            "> 下一步需人工完成：平台内沟通、索要序列号/验机报告、优先面交或平台验机。",
        ]
    )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="过滤二手商品 JSON，检测骗局关键词与异常低价",
    )
    parser.add_argument("input", help="search.py 生成的 JSON 路径，'-' 表示 stdin")
    parser.add_argument("--budget", type=float, default=None, help="用户预算（上限，也是样本不足时的参考基准）")
    parser.add_argument(
        "--baseline",
        choices=["auto", "median", "budget"],
        default="auto",
        help="参考基准：auto=样本≥5用中位数，否则用预算（默认）；median=样本中位数；budget=预算",
    )
    parser.add_argument("--max-ratio", type=float, default=DEFAULT_MAX_RATIO,
                        help=f"低于基准价该比例标记为异常，默认 {DEFAULT_MAX_RATIO}")
    parser.add_argument("--out", type=Path, default=None, help="输出 JSON 报告路径")
    parser.add_argument(
        "--format",
        choices=["table", "json", "both"],
        default="table",
        help="stdout 输出格式，默认 table",
    )
    parser.add_argument(
        "--sort",
        choices=["risk", "price", "input"],
        default="risk",
        help="排序方式，默认 risk",
    )
    args = parser.parse_args(argv)

    if args.budget is not None and args.budget <= 0:
        parser.error("--budget 必须大于 0")
    if not 0.1 <= args.max_ratio <= 1:
        parser.error("--max-ratio 需在 0.1-1 之间")
    return args


def main(argv: list[str] | None = None) -> int:
    configure_console()
    args = parse_args(argv)

    try:
        items, label = load_items(args.input)
    except FileNotFoundError:
        log(f"输入文件不存在：{args.input}")
        return 1
    except (json.JSONDecodeError, ValueError) as exc:
        log(f"JSON 解析失败：{exc}")
        return 1
    except OSError as exc:
        log(f"读取失败：{exc}")
        return 1

    if not items:
        log("输入中没有可分析的商品。")
        return 1

    analyzed, meta = analyze(items, args.budget, args.max_ratio, args.baseline)
    meta["input"] = label
    ordered = sort_items(analyzed, args.sort)
    report = {"meta": meta, "items": ordered}

    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            log(f"报告已写入：{args.out}")
        except OSError as exc:
            log(f"写入报告失败：{exc}")
            return 1

    table = format_table(ordered, meta)
    if args.format in ("table", "both"):
        print(table)
    if args.format == "both":
        print()
    if args.format in ("json", "both"):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
