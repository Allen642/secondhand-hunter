#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""secondhand-hunter :: search.py

只读搜索闲鱼（goofish）在售商品，输出 JSON 供 filter.py 分析。
转转网页版目前没有公开搜索入口，脚本会跳过并给出说明。

设计原则
--------
1. 只读：只做"打开搜索页 -> 滚动列表 -> 读取公开字段"，不点购买/出价/联系卖家。
2. 有头模式：patchright 启动真实 Chrome 窗口，绝不使用 headless。
3. 节奏拟人：导航、滚动、输入之间随机等待 3-8 秒。
4. 遇验证码/登录墙：立即暂停自动化，等待人工接管；绝不自动破解。

用法
----
    python scripts/search.py "iPhone 14 Pro" --max-price 4500 --min-storage 256
    python scripts/search.py "iPhone 14 Pro" --platform xianyu --limit 20
    python scripts/search.py --mock "iPhone 14 Pro" --out data/mock.json

退出码
------
0 成功 / 1 参数或运行时错误 / 2 缺少依赖
3 需要人工接管 / 4 被风控拦截且未恢复 / 130 用户中断
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

VERSION = "0.1.0"

PLATFORMS: dict[str, dict[str, Any]] = {
    "xianyu": {
        "label": "闲鱼",
        "home": "https://www.goofish.com/",
        "search_url": "https://www.goofish.com/search?q={q}",
        "search_supported": True,
    },
    "zhuanzhuan": {
        "label": "转转",
        "home": "https://www.zhuanzhuan.com/",
        # 2026-12 实测：/search?keyword= 返回 404；robots.txt 为 Disallow: /*?*
        # 网页端仅保留详情页（detail.html?infoId=）。如平台恢复搜索，可用 --search-url 覆盖。
        "search_url": None,
        "search_supported": False,
    },
}

# 只在列表页出现这些文案时，才认为触发了验证/风控
CAPTCHA_TEXT_HINTS = (
    "滑动验证",
    "拖动滑块",
    "请完成验证",
    "安全验证",
    "请输入验证码",
    "验证码错误",
    "异常访问",
    "访问过于频繁",
    "操作过于频繁",
    "环境异常",
)
CAPTCHA_URL_HINTS = ("punish", "captcha", "nocaptcha", "/_____tmd_____", "verify")

# 登录墙的强信号（普通的"登录"按钮不算）
LOGIN_STRONG_TEXT_HINTS = (
    "请先登录",
    "登录后查看",
    "登录后继续",
    "请登录后",
    "手机扫码安全登录",
)
LOGIN_WEAK_TEXT_HINTS = ("登录后可以",)
LOGIN_URL_HINTS = ("login.taobao.com", "login.tmall.com", "passport.", "/login")
LOGIN_FRAME_HINTS = (
    "passport.goofish.com",
    "passport.taobao.com",
    "mini_login",
    "login.goofish.com",
    "login.taobao.com",
    "login.tmall.com",
)

PRICE_PATTERNS = (
    re.compile(r"[¥￥]\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)"),
    re.compile(r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*元"),
)
STORAGE_RE = re.compile(r"(?<!\d)(\d{1,4})\s*(tb|t|gb|g)(?![a-z])", re.IGNORECASE)

JS_EXTRACT_CARDS = r"""
() => {
  const out = [];
  const seen = new Set();
  const anchors = Array.from(document.querySelectorAll('a[href]'));
  for (const a of anchors) {
    let href = '';
    try {
      href = new URL(a.getAttribute('href'), location.href).href;
    } catch (e) {
      continue;
    }
    if (!/(item|detail|commodity|product|goods)/i.test(href)) continue;
    if (seen.has(href)) continue;

    // 以卡片本身为根，最多向上补两层；绝不爬到列表/页面容器
    let root = a;
    for (let i = 0; i < 2; i++) {
      if ((root.innerText || '').trim().length >= 8) break;
      if (root.parentElement) root = root.parentElement;
    }
    const text = (root.innerText || '').trim();
    const titleEl = root.querySelector(
      '[class*="main-title"], [class*="item-title"], [class*="goods-title"], [class*="title"]'
    );
    const title = (titleEl ? titleEl.innerText : (a.getAttribute('title') || '')).trim();
    if (!text && !title) continue;

    seen.add(href);
    out.push({ href: href, title: title, text: text });
    if (out.length >= 200) break;
  }
  return out;
}
"""


class HumanInterventionRequired(RuntimeError):
    """需要用户到场：登录、验证码、风控拦截。"""


class PlatformUnavailable(RuntimeError):
    """平台没有可用的公开搜索入口。"""


def configure_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # pragma: no cover - 非 TTY 或旧环境
            pass


def log(message: str) -> None:
    print(f"[secondhand-hunter] {message}", file=sys.stderr, flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def human_pause(low: float = 3.0, high: float = 8.0, label: str = "") -> None:
    delay = random.uniform(low, high)
    if label:
        log(f"{label}（等待 {delay:.1f}s）")
    time.sleep(delay)


def default_profile_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
    if base:
        return Path(base) / "secondhand-hunter" / "chrome-profile"
    return Path.home() / ".cache" / "secondhand-hunter" / "chrome-profile"


def default_out_path(keyword: str, platform: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", keyword).strip("-")[:40] or "search"
    return Path("data") / f"search-{platform}-{safe}-{stamp}.json"


def extract_price(text: str) -> float | None:
    for pattern in PRICE_PATTERNS:
        for match in pattern.finditer(text or ""):
            raw = match.group(1).replace(",", "")
            try:
                value = float(raw)
            except ValueError:
                continue
            if 1 <= value <= 10_000_000:
                return round(value, 2)
    return None


def detect_storage_gb(text: str) -> int | None:
    best: int | None = None
    for match in STORAGE_RE.finditer(text or ""):
        size = int(match.group(1))
        unit = match.group(2).lower()
        gb = size * 1024 if unit.startswith("t") else size
        if 8 <= gb <= 8192:
            best = gb if best is None else max(best, gb)
    return best


def item_id_from_url(href: str) -> str:
    match = re.search(r"[?&](?:id|itemId|iid|goodsId)=([\w-]+)", href)
    if match:
        return match.group(1)
    match = re.search(r"/(?:item|detail|commodity|product|goods)/([\w-]+)", href)
    if match:
        return match.group(1)
    return "u" + hashlib.sha1(href.encode("utf-8")).hexdigest()[:12]


def build_search_url(platform: str, keyword: str, override: str | None) -> str | None:
    if override:
        return override.replace("{q}", quote(keyword))
    template = PLATFORMS[platform].get("search_url")
    if not template:
        return None
    return template.format(q=quote(keyword))


def detect_block(page: Any) -> str | None:
    """返回风控/验证原因；None 表示未检测到。"""
    try:
        url = (page.url or "").lower()
    except Exception:
        url = ""
    for hint in CAPTCHA_URL_HINTS:
        if hint in url:
            return f"页面被重定向到验证地址：{url}"

    try:
        body = page.inner_text("body", timeout=3000).lower()
    except Exception:
        body = ""
    for hint in CAPTCHA_TEXT_HINTS:
        if hint.lower() in body:
            return f"页面出现验证提示：{hint}"

    try:
        for frame in page.frames:
            frame_url = (frame.url or "").lower()
            if any(hint in frame_url for hint in ("captcha", "punish", "verify")):
                return f"检测到验证 iframe：{frame_url}"
    except Exception:
        pass
    return None


def detect_login_wall(page: Any) -> str | None:
    try:
        url = (page.url or "").lower()
    except Exception:
        url = ""
    for hint in LOGIN_URL_HINTS:
        if hint in url:
            return f"页面跳转到登录地址：{url}"

    # 闲鱼搜索的登录弹窗是 passport.goofish.com 的 iframe，必须单独识别
    try:
        frames = list(page.frames)
    except Exception:
        frames = []
    for frame in frames:
        try:
            frame_url = (frame.url or "").lower()
        except Exception:
            continue
        if any(hint in frame_url for hint in LOGIN_FRAME_HINTS):
            return f"检测到登录 iframe：{frame.url[:160]}"

    try:
        body = page.inner_text("body", timeout=3000)
    except Exception:
        body = ""
    for hint in LOGIN_STRONG_TEXT_HINTS:
        if hint in body:
            return f"页面要求登录：{hint}"
    # 弱文案（底部运营位）只在列表尚未渲染时才算登录墙
    if count_item_anchors(page) == 0:
        for hint in LOGIN_WEAK_TEXT_HINTS:
            if hint in body:
                return f"页面要求登录：{hint}"
    return None


def wait_for_human(
    page: Any,
    reason: str,
    timeout_sec: int,
    no_wait: bool = False,
) -> None:
    """显式暂停：等待用户处理验证码/登录，超时则抛异常终止本次采集。"""
    log("=" * 64)
    log("需要人工接管，自动化已暂停")
    log(f"原因：{reason}")
    log(f"可选：--no-wait 立即退出；--human-timeout {timeout_sec} 调整等待时间")
    log("浏览器窗口保持打开，请手动完成登录/验证码。Agent 不会尝试破解。")
    log("=" * 64)

    if no_wait:
        raise HumanInterventionRequired(reason)

    deadline = time.time() + max(30, timeout_sec)
    prompted = False

    if sys.stdin is not None and sys.stdin.isatty():
        try:
            input(">>> 处理完成后按 Enter 继续（Ctrl+C 中止本次采集）：")
            prompted = True
        except EOFError:
            prompted = False

    if not prompted:
        log("非交互终端：每 5 秒检查一次验证状态。")

    while True:
        still_blocked = detect_block(page) or detect_login_wall(page)
        if not still_blocked:
            # 登录 iframe 在跳转瞬间可能短暂消失，连续两次确认才算通过
            clear_streak += 1
            if clear_streak >= 2:
                log("已验证通过，继续只读采集。")
                return
            time.sleep(3)
            continue
        clear_streak = 0
        if time.time() >= deadline:
            raise HumanInterventionRequired(f"{reason}（等待 {timeout_sec}s 仍未解除）")
        time.sleep(5)


def handle_gate(page: Any, args: argparse.Namespace, where: str) -> None:
    reason = detect_block(page) or detect_login_wall(page)
    if reason:
        wait_for_human(page, f"{where} - {reason}", args.human_timeout, args.no_wait)


def random_mouse_move(page: Any) -> None:
    try:
        page.mouse.move(
            random.randint(120, 1200),
            random.randint(120, 700),
            steps=random.randint(6, 18),
        )
    except Exception:
        pass


def extract_cards(page: Any) -> list[dict[str, Any]]:
    try:
        cards = page.evaluate(JS_EXTRACT_CARDS)
        return cards if isinstance(cards, list) else []
    except Exception as exc:
        log(f"列表解析失败（可能改版）：{exc}")
        return []


def count_item_anchors(page: Any) -> int:
    try:
        return int(
            page.evaluate(
                """() => document.querySelectorAll(
                  'a[href*="item"], a[href*="detail"], a[href*="commodity"]'
                ).length"""
            )
        )
    except Exception:
        return 0


def wait_for_results(page: Any, args: argparse.Namespace, where: str, timeout: int = 25) -> bool:
    """等待 CSR 列表渲染；期间若弹出登录/验证，转入人工接管。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if count_item_anchors(page) > 0:
            return True
        reason = detect_block(page) or detect_login_wall(page)
        if reason:
            wait_for_human(page, f"{where} - {reason}", args.human_timeout, args.no_wait)
            deadline = time.time() + timeout
            continue
        time.sleep(2)
    return count_item_anchors(page) > 0


def normalize_card(platform: str, card: dict[str, Any]) -> dict[str, Any] | None:
    href = clean(card.get("href"))
    if not href.startswith("http"):
        return None
    if any(token in href.lower() for token in ("/search", "login", "passport")):
        return None

    text = clean(card.get("text"))
    title = clean(card.get("title"))
    price = extract_price(text) or extract_price(title)
    if price is None:
        return None  # 没有价格的通常是导航/广告位

    if len(title) < 2:
        head = re.split(r"[¥￥]|\d+\s*元", text, maxsplit=1)[0]
        title = clean(head)[:120]
    if len(title) < 2:
        title = text[:120]
    if not title:
        return None

    description = text[:800]

    return {
        "id": item_id_from_url(href),
        "platform": platform,
        "platform_label": PLATFORMS[platform]["label"],
        "title": title[:200],
        "price": price,
        "description": description,
        "url": href,
        "storage_gb": detect_storage_gb(f"{title} {description}"),
        "collected_at": now_iso(),
        "source": "web-list",
    }


def search_platform(
    context: Any,
    platform: str,
    keyword: str,
    args: argparse.Namespace,
) -> list[dict[str, Any]]:
    label = PLATFORMS[platform]["label"]
    url = build_search_url(platform, keyword, args.search_url if args.platform != "both" else None)
    if not url:
        raise PlatformUnavailable(
            "转转网页版未提供公开搜索入口（2026-12 实测 /search 返回 404；"
            "robots.txt 禁止带查询参数的路径）。请提供商品详情链接做单条分析，"
            "或平台恢复后用 --search-url 指定新入口。"
        )
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        log(f"打开{label}搜索页：{url}")
        page.goto(url, wait_until="domcontentloaded", timeout=args.nav_timeout * 1000)
        human_pause(3, 8, "等待首屏渲染")
        handle_gate(page, args, f"{label}搜索页")

        if not wait_for_results(page, args, f"{label}搜索页"):
            log(f"{label}：等待 25s 仍未出现商品卡片，可能被风控或登录未完成。")

        collected: dict[str, dict[str, Any]] = {}
        for index in range(args.scrolls):
            random_mouse_move(page)
            try:
                page.mouse.wheel(0, random.randint(500, 1100))
            except Exception:
                pass
            human_pause(3, 8, f"滚动加载第 {index + 1}/{args.scrolls} 屏")

            if index % 2 == 1:
                handle_gate(page, args, f"{label}滚动中")

            for card in extract_cards(page):
                item = normalize_card(platform, card)
                if item:
                    collected.setdefault(item["id"], item)

            if len(collected) >= args.limit * 3:
                break

        items = list(collected.values())

        if args.max_price is not None:
            items = [it for it in items if it["price"] <= args.max_price]

        if args.min_storage is not None:
            kept = []
            for item in items:
                storage = item.get("storage_gb")
                if storage is None:
                    item["storage_match"] = "unknown"
                    kept.append(item)
                elif storage >= args.min_storage:
                    item["storage_match"] = "ok"
                    kept.append(item)
                else:
                    item["storage_match"] = "below"
            items = kept

        items = items[: args.limit]
        log(f"{label}：解析到 {len(items)} 条候选（已按预算/容量过滤）")
        return items
    finally:
        try:
            page.close()
        except Exception:
            pass


def launch_context(playwright: Any, args: argparse.Namespace) -> Any:
    profile_dir = Path(args.profile_dir).expanduser()
    profile_dir.mkdir(parents=True, exist_ok=True)

    common: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": False,  # 硬性红线：必须有头
        "locale": "zh-CN",
        "viewport": {"width": 1440, "height": 900},
        "slow_mo": args.slow_mo,
        "args": ["--start-maximized"],
    }

    try:
        return playwright.chromium.launch_persistent_context(
            channel=args.channel, **common
        )
    except Exception as exc:
        log(f"未能启动 {args.channel}（{exc.__class__.__name__}），回退到 patchright 自带 Chromium。")
        return playwright.chromium.launch_persistent_context(**common)


# ---------------------------------------------------------------------------
# 离线样例：用于不访问真实平台时验证 filter.py
# ---------------------------------------------------------------------------

MOCK_SAMPLES: list[dict[str, Any]] = [
    {
        "title": "{kw} 256G 国行 电池92% 无拆无修",
        "price": 4299,
        "storage_gb": 256,
        "location": "上海",
        "description": "自用一手机，箱说全，支持平台验机，可上海面交。",
    },
    {
        "title": "{kw} 256G 朋友代出 低价急出",
        "price": 1999,
        "storage_gb": 256,
        "location": "深圳",
        "description": "朋友代出，加微信 vx: hunter2024 详聊，先付 200 定金留货。",
    },
    {
        "title": "{kw} 256G 美版卡贴机",
        "price": 2599,
        "storage_gb": 256,
        "location": "广州",
        "description": "卡贴机，id 可退，懂的来，不议价。",
    },
    {
        "title": "{kw} 128G 国行 功能正常",
        "price": 3999,
        "storage_gb": 128,
        "location": "杭州",
        "description": "无拆无修，电池 85%，可验机。",
    },
    {
        "title": "{kw} 256G 官方换新机",
        "price": 4199,
        "storage_gb": 256,
        "location": "北京",
        "description": "官换机，无拆无修，有换机凭证。",
    },
    {
        "title": "{kw} 512G 公司发的监管机",
        "price": 3699,
        "storage_gb": 512,
        "location": "成都",
        "description": "监管机，不能还原，便宜出。",
    },
    {
        "title": "{kw} 256G 国行 自用",
        "price": 2100,
        "storage_gb": 256,
        "location": "苏州",
        "description": "自用一手机，功能正常，可验机，诚心要的联系。",
    },
    {
        "title": "{kw} 512G 国行 有发票",
        "price": 4480,
        "storage_gb": 512,
        "location": "上海",
        "description": "自用，电池 89%，箱说发票齐全，支持验机。",
    },
    {
        "title": "{kw} 256G 换过屏幕",
        "price": 3899,
        "storage_gb": 256,
        "location": "武汉",
        "description": "换过屏幕，其他正常，低价出，可小刀。",
    },
    {
        "title": "{kw} 256G 全新未拆封",
        "price": 4599,
        "storage_gb": 256,
        "location": "未知",
        "description": "年会抽奖中的，全新未拆封，不支持验机。",
    },
    {
        "title": "{kw} 512G 旗舰配置",
        "price": 5999,
        "storage_gb": 512,
        "location": "南京",
        "description": "自用，无拆无修。",
    },
]


def mock_items(
    platforms: list[str],
    keyword: str,
    args: argparse.Namespace,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for index, sample in enumerate(MOCK_SAMPLES):
        platform = platforms[index % len(platforms)]
        price = sample["price"]
        storage = sample["storage_gb"]

        if args.max_price is not None and price > args.max_price:
            continue
        if args.min_storage is not None and storage < args.min_storage:
            continue

        items.append(
            {
                "id": f"mock-{index:03d}",
                "platform": platform,
                "platform_label": PLATFORMS[platform]["label"],
                "title": sample["title"].format(kw=keyword)[:200],
                "price": price,
                "description": sample["description"],
                "url": f"{PLATFORMS[platform]['home']}item?id=mock-{index:03d}",
                "location": sample["location"],
                "storage_gb": storage,
                "storage_match": "ok",
                "collected_at": now_iso(),
                "source": "mock",
            }
        )
    return items[: args.limit]


def build_payload(
    items: list[dict[str, Any]],
    args: argparse.Namespace,
    platforms: list[str],
    errors: list[str],
) -> dict[str, Any]:
    return {
        "meta": {
            "tool": "secondhand-hunter/search",
            "version": VERSION,
            "generated_at": now_iso(),
            "keyword": args.keyword,
            "platforms": platforms,
            "max_price": args.max_price,
            "min_storage_gb": args.min_storage,
            "count": len(items),
            "read_only": True,
            "headless": False,
            "delay_range_sec": [3, 8],
            "mock": bool(args.mock),
            "errors": errors,
            "disclaimer": (
                "列表页快照，价格/库存可能已变化；本项目只读，不代购、不议价、不支付。"
                "遇到验证码请人工处理。"
            ),
        },
        "items": items,
    }


def write_payload(payload: dict[str, Any], out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return out_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="只读搜索闲鱼在售商品（patchright，有头模式）；转转无公开搜索入口",
    )
    parser.add_argument("keyword", help="搜索关键词，例如 'iPhone 14 Pro'")
    parser.add_argument("--max-price", type=float, default=None, help="价格上限（元）")
    parser.add_argument("--min-storage", type=int, default=None, help="最低存储容量（GB）")
    parser.add_argument(
        "--platform",
        choices=["xianyu", "zhuanzhuan", "both"],
        default="xianyu",
        help="目标平台，默认 xianyu；zhuanzhuan 目前无公开搜索入口",
    )
    parser.add_argument("--limit", type=int, default=20, help="每个平台最多保留条数，默认 20")
    parser.add_argument("--scrolls", type=int, default=3, help="滚动屏数，默认 3")
    parser.add_argument("--out", type=Path, default=None, help="输出 JSON 路径")
    parser.add_argument("--profile-dir", default=str(default_profile_dir()), help="Chrome 用户目录")
    parser.add_argument("--human-timeout", type=int, default=300, help="等待人工处理验证码的秒数")
    parser.add_argument("--no-wait", action="store_true", help="遇到验证码立即退出，不等待")
    parser.add_argument("--nav-timeout", type=int, default=45, help="页面导航超时秒数")
    parser.add_argument("--channel", default="chrome", help="浏览器 channel，默认 chrome")
    parser.add_argument("--slow-mo", type=int, default=0, help="Playwright slow_mo 毫秒")
    parser.add_argument("--search-url", default=None, help="覆盖搜索 URL，可用 {q} 占位")
    parser.add_argument("--mock", action="store_true", help="离线样例模式，不启动浏览器")
    args = parser.parse_args(argv)

    if args.max_price is not None and args.max_price <= 0:
        parser.error("--max-price 必须大于 0")
    if args.min_storage is not None and args.min_storage <= 0:
        parser.error("--min-storage 必须大于 0")
    if not 1 <= args.limit <= 100:
        parser.error("--limit 需在 1-100 之间")
    if not 1 <= args.scrolls <= 10:
        parser.error("--scrolls 需在 1-10 之间")
    if args.search_url and args.platform == "both":
        parser.error("--search-url 只能配合单一 --platform 使用")
    return args


def main(argv: list[str] | None = None) -> int:
    configure_console()
    args = parse_args(argv)
    platforms = ["xianyu", "zhuanzhuan"] if args.platform == "both" else [args.platform]
    errors: list[str] = []
    items: list[dict[str, Any]] = []

    if args.mock:
        log("离线样例模式：不访问真实平台，仅用于验证 filter.py。")
        items = mock_items(platforms, args.keyword, args)
    else:
        try:
            from patchright.sync_api import sync_playwright
        except ImportError:
            log("缺少依赖 patchright。请执行：pip install -r requirements.txt")
            return 2

        try:
            with sync_playwright() as playwright:
                context = launch_context(playwright, args)
                try:
                    for platform in platforms:
                        try:
                            items.extend(
                                search_platform(context, platform, args.keyword, args)
                            )
                        except HumanInterventionRequired:
                            raise
                        except Exception as exc:
                            message = f"{platform}: {exc.__class__.__name__}: {exc}"
                            log(f"平台采集失败 - {message}")
                            errors.append(message)
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
        except HumanInterventionRequired as exc:
            log(f"采集终止：{exc}")
            log("请人工完成验证后重新运行；已采集数据不会写入不完整报告。")
            return 3
        except KeyboardInterrupt:
            log("用户中止。")
            return 130
        except Exception as exc:
            log(f"浏览器启动失败：{exc.__class__.__name__}: {exc}")
            return 4

    if not items:
        log("未获取到任何商品。可能被风控拦截、登录未完成或筛选条件过严。")
        for message in errors:
            log(f"  - {message}")
        log("不生成空报告；请处理登录/验证码后重试。")
        return 4

    payload = build_payload(items, args, platforms, errors)
    out_path = args.out or default_out_path(args.keyword, args.platform)
    if out_path.exists() and out_path.is_dir():
        log(f"输出路径是目录：{out_path}")
        return 1
    try:
        written = write_payload(payload, out_path)
    except OSError as exc:
        log(f"写入失败：{exc}")
        return 1

    log(f"完成：{len(items)} 条 -> {written}")
    for item in items[:5]:
        log(f"  ¥{item['price']:>7.0f}  [{item['platform_label']}] {item['title'][:42]}")
    if len(items) > 5:
        log(f"  ... 其余 {len(items) - 5} 条见 JSON")
    log("提示：结果仅为列表页快照；下一步请运行 filter.py 做风险过滤。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
