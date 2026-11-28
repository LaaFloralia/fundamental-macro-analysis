"""CME FedWatch 確率スクレイパー（マルチソース）

ソース優先順:
  1. Investing.com Fed Rate Monitor — Stealth Playwright で「Target Rate / Probability」テーブル抽出
     URL: https://www.investing.com/central-banks/fed-rate-monitor
     取得: 次回 FOMC 日、Future Price、各 Target Rate ごとの (現在/前日/前週) 確率
     CME 公式の Fed Funds Futures から計算しているため数値は CME FedWatch Tool と同一。
  CME 公式ページへのフォールバックは2026-11-28に廃止（CMEの利用規約が自動取得を禁止、IP遮断。BUS-268）。
  Investing.com が取れない時は `error` が「FedWatch欠測」で始まる結果を返す。

旧 CME 直接 Page.goto は Cloudflare timeout で殆ど失敗するため、Investing.com を最優先化した
（2026-05-14 改修）。CME 公式 paid API (`https://markets.api.cmegroup.com/fedwatch/v1`) は
OAuth2 + 有償のため非採用。
"""

from __future__ import annotations

import asyncio
import re
import sys
from datetime import date
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

from playwright.async_api import async_playwright
from config import BROWSER_TIMEOUT, USER_AGENT
from scrapers.fedwatch_history import validate_meeting_date, validate_target_rates


async def _scrape_investing_fedwatch() -> Optional[dict]:
    """Investing.com Fed Rate Monitor から FedWatch データを取得する。

    ページ構造（2026-05 時点）:
        Meeting Time: <next FOMC date>
        Future Price: <CME Fed Funds future price>
        <Target Rate range> <Current Probability%>
        ...
        Target Rate | Current Probability% | Previous Day Probability% | Previous Week Probability%
        <range> | <cur%> | <prev_day%> | <prev_week%>
        ...

    抽出データ:
        - next_fomc_date (例: "Jun 17, 2026")
        - future_price (例: 96.370)
        - target_rates: [{"range": "3.50 - 3.75", "current": 99.0, "prev_day": 99.2, "prev_week": 94.6}, ...]
        - target_rates のみを事実として採用する。政策変更分類には現行の公式
          target range が別途必要なため、このスクレイパーでは算出しない。
    """
    url = "https://www.investing.com/central-banks/fed-rate-monitor"
    result = {
        "source": "Investing.com Fed Rate Monitor (CME Fed Funds futures)",
        "next_fomc_date": None,
        "future_price": None,
        "target_rates": [],
        "cut_25bp_pct": None,
        "cut_50bp_pct": None,
        "hold_pct": None,
        "hike_25bp_pct": None,
        "raw_probabilities": None,
        "error": None,
    }

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = await browser.new_context(
                user_agent=USER_AGENT,
                extra_http_headers={
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
                ignore_https_errors=True,
            )
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page = await context.new_page()
            await page.goto(url, timeout=60000, wait_until="domcontentloaded")
            await page.wait_for_timeout(8000)

            body_text = await page.inner_text("body")
            await browser.close()
    except Exception as e:
        result["error"] = f"Investing.com fed-rate-monitor 失敗: {e}"
        return result

    return _parse_investing_body(body_text, result)


def _parse_investing_body(
    body_text: str,
    result: Optional[dict] = None,
    today: Optional[date] = None,
) -> dict:
    """Investing.com の本文を、政策変更分類を推測せずに構造化する。"""
    if result is None:
        result = {
            "source": "Investing.com Fed Rate Monitor (CME Fed Funds futures)",
            "next_fomc_date": None,
            "future_price": None,
            "target_rates": [],
            "cut_25bp_pct": None,
            "cut_50bp_pct": None,
            "hold_pct": None,
            "hike_25bp_pct": None,
            "raw_probabilities": None,
            "error": None,
        }
    today = today or date.today()

    # 1) Meeting Time: <date>
    meet = re.search(r"Meeting Time:\s*(\w{3}\s+\d{1,2},\s*\d{4})", body_text)
    if meet:
        result["next_fomc_date"] = meet.group(1)

    # 2) Future Price: <price>
    fp = re.search(r"Future Price:\s*([\d.]+)", body_text)
    if fp:
        try:
            result["future_price"] = float(fp.group(1))
        except ValueError:
            pass

    # 3) Target Rate テーブル。金利レンジで始まり、4セルすべてを持つ
    # 行だけを対象にする。確率セルの空欄やダッシュは欠測として保持し、
    # 後続の市況表（例: S&P 500 VIX）は対象にしない。
    rate_candidate_re = re.compile(
        r"^\s*(\d+\.\d{2}\s*-\s*\d+\.\d{2})(?=[ \t]*\t)"
    )
    rate_label_re = re.compile(r"\d+\.\d{2}\s*-\s*\d+\.\d{2}")
    missing_tokens = {"—", "–", "-", "N/A"}

    def parse_probability(cell: str, field: str) -> Optional[float]:
        value = cell.strip()
        if not value or value.upper() in missing_tokens:
            return None
        match = re.fullmatch(r"([0-9]{1,3}(?:\.[0-9]+)?)\s*%", value)
        if not match:
            raise ValueError(f"一部行を数値として解析できない: {field} ({value})")
        number = float(match.group(1))
        if not 0.0 <= number <= 100.0:
            raise ValueError(f"{field} が0〜100の範囲外 ({value})")
        return number

    detailed_rate_lines = []
    parsed_rates = []
    row_parse_errors = []
    for line in body_text.splitlines():
        candidate = rate_candidate_re.match(line)
        if not candidate:
            continue
        detailed_rate_lines.append(line.strip())
        columns = line.split("\t")
        if len(columns) != 4:
            row_parse_errors.append(
                f"{re.sub(r'\s+', '', candidate.group(1))}: レート行の4列形式が不正"
            )
            continue
        label = columns[0].strip()
        if not rate_label_re.fullmatch(label):
            row_parse_errors.append(
                f"{re.sub(r'\s+', '', candidate.group(1))}: レート行の4列形式が不正"
            )
            continue
        rng = re.sub(r"\s+", "", label)
        low, high = (float(value) for value in re.split(r"-", rng))
        if high <= low:
            row_parse_errors.append(f"{rng}: レートレンジの順序が不正")
            continue
        try:
            current, prev_day, prev_week = (
                parse_probability(columns[1], "current"),
                parse_probability(columns[2], "prev_day"),
                parse_probability(columns[3], "prev_week"),
            )
        except ValueError as exc:
            row_parse_errors.append(f"{rng}: {exc}")
            continue
        row = {
            "range": rng,
            "current": current,
            "prev_day": prev_day,
            "prev_week": prev_week,
        }
        parsed_rates.append(row)

    result["target_rates"] = [row for row in parsed_rates if row["current"] is not None]
    result["unavailable_target_rates"] = [
        {**row, "availability": "unavailable"}
        for row in parsed_rates
        if row["current"] is None
    ]
    result["raw_target_rates"] = [dict(row) for row in parsed_rates]
    result["raw_target_rate_lines"] = detailed_rate_lines
    result["row_parse_errors"] = row_parse_errors
    is_partial = bool(result["unavailable_target_rates"])
    result["completeness"] = "partial" if is_partial else "complete"
    result["known_current_total"] = round(
        sum(row["current"] for row in result["target_rates"]), 3
    )
    result["note"] = (
        "current確率が欠測のレートレンジは0補完せず別枠で保持。全体分布は未確定"
        if is_partial else None
    )
    row_parse_error = "; ".join(row_parse_errors) if row_parse_errors else None
    validation_errors = [
        error
        for error in (
            validate_meeting_date(result.get("next_fomc_date"), today),
            row_parse_error,
            validate_target_rates(
                parsed_rates,
                require_total=not is_partial,
                allow_missing_current=is_partial,
            ) if parsed_rates else "レートレンジ別確率が未取得",
        )
        if error
    ]
    if validation_errors:
        result["target_rates"] = []
        result["unavailable_target_rates"] = []
        result["completeness"] = "invalid"
        result["error"] = "Investing.com FedWatch検証失敗: " + "; ".join(validation_errors)

    return result


async def scrape_fedwatch() -> dict:
    """FedWatch 確率データを取得する。

    取得元は Investing.com Fed Rate Monitor (CME Fed Funds Futures 経由) だけ。
    失敗時は `error` が「FedWatch欠測」で始まる欠測結果を返す（CME 公式ページは自動取得しない）。

    Returns:
        {
            "source": str,
            "next_fomc_date": str | None,
            "future_price": float | None (Investing 経由のみ),
            "target_rates": list[dict] (Investing 経由のみ、各 rate range の確率),
            "cut_25bp_pct": float | None,
            "cut_50bp_pct": float | None,
            "hold_pct": float | None,
            "hike_25bp_pct": float | None,
            "raw_probabilities": dict | None,
            "error": str | None,
        }
    """
    # 1. Investing.com を最優先で試行
    inv = await _scrape_investing_fedwatch()
    if inv and inv.get("error") is None and (
        inv.get("hold_pct") is not None
        or inv.get("target_rates")
        or inv.get("unavailable_target_rates")
    ):
        return inv

    # CME 公式ページへの自動取得は行わない（利用規約が自動取得を禁じ、IP遮断も受けた。BUS-268、2026-11-28）。
    # Investing.com が取れない時は欠測として返し、数値を推測で埋めない。
    result = {
        "source": "Investing.com Fed Rate Monitor (CME Fed Funds futures)",
        "next_fomc_date": None,
        "future_price": None,
        "target_rates": [],
        "cut_25bp_pct": None,
        "cut_50bp_pct": None,
        "hold_pct": None,
        "hike_25bp_pct": None,
        "raw_probabilities": None,
        "error": "FedWatch欠測",
    }
    detail = inv.get("error") if inv else None
    if detail:
        result["error"] = f"FedWatch欠測: {detail}"
    return result

if __name__ == "__main__":
    data = asyncio.run(scrape_fedwatch())
    print("\n--- FedWatch ---")
    for k, v in data.items():
        if k not in ("raw_text", "raw_probabilities"):
            print(f"  {k}: {v}")
    if data.get("raw_probabilities"):
        print(f"  raw_probabilities: {data['raw_probabilities'][:10]}")
