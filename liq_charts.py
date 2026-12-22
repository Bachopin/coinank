#!/usr/bin/env python3
"""
用交易所公开数据估算并绘制 BTC 清算图。

数据来源（均无需 API Key）：
- Binance USD-M: K 线 + 持仓量历史
- Bybit / OKX: 用于全网聚合清算图

这些图是模型估算，不是交易所披露的真实仓位。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import requests
from matplotlib import font_manager
from matplotlib.colors import LinearSegmentedColormap

logger = logging.getLogger(__name__)

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 CoinankLocalChart/1.1"})

LEVERAGE_WEIGHTS = (
    (5, 0.22),
    (10, 0.28),
    (25, 0.22),
    (50, 0.18),
    (100, 0.10),
)
MMR = 0.004
REQUEST_TIMEOUT = 25
MAX_FETCH_RETRIES = 5
_BINANCE_CACHE: dict[int, list[Candle]] = {}


@dataclass
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    taker_buy: Optional[float]
    oi_usd: float


@dataclass
class Level:
    price: float
    usd: float
    side: str
    leverage: int
    exchange: str


def _get_json(url: str, params: Optional[dict] = None):
    last_error = None
    for attempt in range(MAX_FETCH_RETRIES):
        try:
            response = SESSION.get(url, params=params, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            return response.json()
        except Exception as exc:
            last_error = exc
            wait = 2.5 * (attempt + 1)
            if "418" in str(exc) or "429" in str(exc):
                wait = 6 * (attempt + 1)
            time.sleep(wait)
    raise RuntimeError(f"请求失败 {url}: {last_error}")


def _setup_font():
    candidates = [
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            font_manager.fontManager.addfont(path)
            plt.rcParams["font.family"] = font_manager.FontProperties(fname=path).get_name()
            break
    plt.rcParams["axes.unicode_minus"] = False


def fetch_binance_hourly(hours: int) -> list[Candle]:
    cached = _BINANCE_CACHE.get(hours)
    if cached:
        return cached
    # 热力图会先拉 30 天，聚合图可直接复用更长缓存
    for cached_hours, candles in _BINANCE_CACHE.items():
        if cached_hours >= hours and len(candles) >= hours:
            return candles[-hours:]

    klines = _get_json(
        "https://fapi.binance.com/fapi/v1/klines",
        {"symbol": "BTCUSDT", "interval": "1h", "limit": min(hours + 2, 1500)},
    )
    oi_rows = []
    end_time = None
    while len(oi_rows) < hours + 2:
        params = {"symbol": "BTCUSDT", "period": "1h", "limit": 500}
        if end_time is not None:
            params["endTime"] = end_time
        batch = _get_json("https://fapi.binance.com/futures/data/openInterestHist", params)
        if not batch:
            break
        oi_rows = batch + oi_rows
        end_time = int(batch[0]["timestamp"]) - 1
        if len(batch) < 500:
            break

    oi_map = {int(row["timestamp"]): float(row["sumOpenInterestValue"]) for row in oi_rows}
    candles = []
    for row in klines:
        ts = int(row[0])
        if ts not in oi_map:
            continue
        candles.append(
            Candle(
                ts=ts,
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
                taker_buy=float(row[9]),
                oi_usd=oi_map[ts],
            )
        )
    candles.sort(key=lambda c: c.ts)
    if len(candles) < max(24, hours // 3):
        raise RuntimeError(f"Binance 小时数据不足: {len(candles)}")
    result = candles[-hours:]
    _BINANCE_CACHE[hours] = result
    return result


def fetch_bybit_hourly(hours: int) -> list[Candle]:
    klines = []
    end = None
    while len(klines) < hours + 2:
        params = {"category": "linear", "symbol": "BTCUSDT", "interval": "60", "limit": 200}
        if end is not None:
            params["end"] = end
        payload = _get_json("https://api.bybit.com/v5/market/kline", params)
        batch = payload.get("result", {}).get("list") or []
        if not batch:
            break
        klines.extend(batch)
        oldest = min(int(item[0]) for item in batch)
        end = oldest - 1
        if len(batch) < 200:
            break

    oi_rows = []
    cursor = None
    while len(oi_rows) < hours + 2:
        params = {
            "category": "linear",
            "symbol": "BTCUSDT",
            "intervalTime": "1h",
            "limit": 200,
        }
        if cursor:
            params["cursor"] = cursor
        payload = _get_json("https://api.bybit.com/v5/market/open-interest", params)
        result = payload.get("result", {})
        batch = result.get("list") or []
        if not batch:
            break
        oi_rows.extend(batch)
        cursor = result.get("nextPageCursor")
        if not cursor or len(batch) < 200:
            break

    close_map = {int(item[0]): float(item[4]) for item in klines}
    oi_map = {}
    for row in oi_rows:
        ts = int(row["timestamp"])
        close = close_map.get(ts)
        if close:
            oi_map[ts] = float(row["openInterest"]) * close

    candles = []
    for item in klines:
        ts = int(item[0])
        if ts not in oi_map:
            continue
        candles.append(
            Candle(
                ts=ts,
                open=float(item[1]),
                high=float(item[2]),
                low=float(item[3]),
                close=float(item[4]),
                volume=float(item[5]),
                taker_buy=None,
                oi_usd=oi_map[ts],
            )
        )
    candles.sort(key=lambda c: c.ts)
    return candles[-hours:]


def fetch_okx_hourly(hours: int) -> list[Candle]:
    klines = []
    after = None
    while len(klines) < hours + 2:
        params = {"instId": "BTC-USDT-SWAP", "bar": "1H", "limit": 100}
        if after is not None:
            params["after"] = after
        payload = _get_json("https://www.okx.com/api/v5/market/history-candles", params)
        batch = payload.get("data") or []
        if not batch:
            break
        klines.extend(batch)
        after = batch[-1][0]
        if len(batch) < 100:
            break

    oi_rows = []
    end = None
    while len(oi_rows) < hours + 2:
        params = {"instId": "BTC-USDT-SWAP", "period": "1H", "limit": 100}
        if end is not None:
            params["end"] = end
        payload = _get_json(
            "https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-history",
            params,
        )
        batch = payload.get("data") or []
        if not batch:
            break
        oi_rows.extend(batch)
        end = batch[-1][0]
        if len(batch) < 100:
            break

    oi_map = {int(row[0]): float(row[3]) for row in oi_rows}
    candles = []
    for item in klines:
        ts = int(item[0])
        if ts not in oi_map:
            continue
        candles.append(
            Candle(
                ts=ts,
                open=float(item[1]),
                high=float(item[2]),
                low=float(item[3]),
                close=float(item[4]),
                volume=float(item[6] or item[5]),
                taker_buy=None,
                oi_usd=oi_map[ts],
            )
        )
    candles.sort(key=lambda c: c.ts)
    return candles[-hours:]


def _buy_share(candle: Candle) -> float:
    if candle.taker_buy is not None and candle.volume > 0:
        return min(0.8, max(0.2, candle.taker_buy / candle.volume))
    if candle.close >= candle.open:
        return 0.55
    return 0.45


def build_levels(candles: list[Candle], exchange: str) -> tuple[list[Level], list[list[Level]]]:
    """返回最终存活清算档，以及每小时结束时的快照。"""
    levels: list[Level] = []
    snapshots: list[list[Level]] = []
    prev_oi = None

    for candle in candles:
        # 价格扫过的档位视为已被清算
        survivors = []
        for level in levels:
            if level.side == "long" and candle.low <= level.price:
                continue
            if level.side == "short" and candle.high >= level.price:
                continue
            survivors.append(level)
        levels = survivors

        if prev_oi is None:
            prev_oi = candle.oi_usd
            snapshots.append([Level(**level.__dict__) for level in levels])
            continue

        if candle.oi_usd < prev_oi and prev_oi > 0:
            scale = candle.oi_usd / prev_oi
            for level in levels:
                level.usd *= scale
            levels = [level for level in levels if level.usd >= 1]
        elif candle.oi_usd > prev_oi:
            delta = candle.oi_usd - prev_oi
            typical = (candle.high + candle.low + candle.close) / 3
            buy_share = _buy_share(candle)
            side_mass = {
                "long": delta * min(1.0, 2 * buy_share),
                "short": delta * min(1.0, 2 * (1 - buy_share)),
            }
            for side, mass in side_mass.items():
                for leverage, weight in LEVERAGE_WEIGHTS:
                    if side == "long":
                        liq_price = typical * (1 - 1 / leverage + MMR)
                    else:
                        liq_price = typical * (1 + 1 / leverage - MMR)
                    levels.append(
                        Level(
                            price=liq_price,
                            usd=mass * weight,
                            side=side,
                            leverage=leverage,
                            exchange=exchange,
                        )
                    )
        prev_oi = candle.oi_usd
        snapshots.append([Level(**level.__dict__) for level in levels])

    return levels, snapshots


def _price_grid(candles: list[Candle], levels: Iterable[Level], bins: int = 220) -> np.ndarray:
    prices = [c.low for c in candles] + [c.high for c in candles] + [lv.price for lv in levels]
    low = min(prices) * 0.985
    high = max(prices) * 1.015
    return np.linspace(low, high, bins)


def render_heatmap(candles: list[Candle], snapshots: list[list[Level]], output: Path) -> Path:
    _setup_font()
    all_levels = [level for snap in snapshots for level in snap]
    grid_prices = _price_grid(candles, all_levels)
    heat = np.zeros((len(grid_prices) - 1, len(candles)))

    for x, snapshot in enumerate(snapshots):
        for level in snapshot:
            idx = np.searchsorted(grid_prices, level.price) - 1
            if 0 <= idx < heat.shape[0]:
                heat[idx, x] += level.usd

    # 轻微纵向平滑，避免单档过碎
    kernel = np.array([0.15, 0.7, 0.15])
    heat = np.apply_along_axis(lambda col: np.convolve(col, kernel, mode="same"), 0, heat)

    cmap = LinearSegmentedColormap.from_list(
        "liqheat",
        ["#12061f", "#3b0f70", "#8c2981", "#de4968", "#fe9f6d", "#fcfdbf"],
    )

    fig, ax = plt.subplots(figsize=(15.4, 8.4), dpi=120)
    fig.patch.set_facecolor("#0f1220")
    ax.set_facecolor("#0f1220")

    times = [datetime.fromtimestamp(c.ts / 1000, tz=timezone.utc) for c in candles]
    extent = [
        mdates.date2num(times[0]),
        mdates.date2num(times[-1]),
        grid_prices[0],
        grid_prices[-1],
    ]
    vmax = np.percentile(heat[heat > 0], 98) if np.any(heat > 0) else 1
    mesh = ax.imshow(
        heat,
        aspect="auto",
        origin="lower",
        extent=extent,
        cmap=cmap,
        vmin=0,
        vmax=max(vmax, 1),
        interpolation="nearest",
    )
    ax.plot(times, [c.close for c in candles], color="#7CFFB2", linewidth=1.4, label="BTC 收盘价")

    ax.set_title("BTC 清算热力图 · 1M · Binance 模型估算", color="white", fontsize=16, pad=12)
    ax.set_ylabel("价格 (USDT)", color="#d7dbe7")
    ax.tick_params(colors="#d7dbe7")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
    ax.legend(facecolor="#1b2033", edgecolor="#1b2033", labelcolor="white", loc="upper left")
    cbar = fig.colorbar(mesh, ax=ax, pad=0.01)
    cbar.set_label("估算清算强度 (USD)", color="#d7dbe7")
    cbar.ax.yaxis.set_tick_params(color="#d7dbe7")
    plt.setp(cbar.ax.get_yticklabels(), color="#d7dbe7")
    fig.text(
        0.01,
        0.01,
        "数据: Binance 公开 K 线 + 持仓量  ·  非交易所真实仓位  ·  仅供研究",
        color="#9aa3b8",
        fontsize=9,
    )
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    fig.savefig(output, facecolor=fig.get_facecolor())
    plt.close(fig)
    return output


def _leverage_group(leverage: int) -> str:
    if leverage <= 10:
        return "低杠杆"
    if leverage <= 25:
        return "中杠杆"
    return "高杠杆"


def render_aggregate_map(
    candles_by_exchange: dict[str, list[Candle]],
    levels: list[Level],
    output: Path,
) -> Path:
    _setup_font()
    spot = np.mean([series[-1].close for series in candles_by_exchange.values() if series])
    price_min = min(lv.price for lv in levels) if levels else spot * 0.9
    price_max = max(lv.price for lv in levels) if levels else spot * 1.1
    price_min = min(price_min, spot * 0.92)
    price_max = max(price_max, spot * 1.08)

    step = 100 if spot > 20000 else 50
    edges = np.arange(np.floor(price_min / step) * step, np.ceil(price_max / step) * step + step, step)
    centers = (edges[:-1] + edges[1:]) / 2
    groups = ["低杠杆", "中杠杆", "高杠杆"]
    colors = {"低杠杆": "#4C8DFF", "中杠杆": "#9B7BFF", "高杠杆": "#FF9A4C"}
    long_hist = {g: np.zeros(len(centers)) for g in groups}
    short_hist = {g: np.zeros(len(centers)) for g in groups}

    for level in levels:
        idx = np.searchsorted(edges, level.price) - 1
        if not (0 <= idx < len(centers)):
            continue
        group = _leverage_group(level.leverage)
        if level.side == "long":
            long_hist[group][idx] += level.usd
        else:
            short_hist[group][idx] += level.usd

    long_total = sum(long_hist.values())
    short_total = sum(short_hist.values())
    long_cum = np.cumsum(long_total[::-1])[::-1]
    short_cum = np.cumsum(short_total)

    fig, ax = plt.subplots(figsize=(15.4, 7.6), dpi=120)
    fig.patch.set_facecolor("#f7f8fb")
    ax.set_facecolor("#f7f8fb")

    width = step * 0.82
    long_bottom = np.zeros(len(centers))
    short_bottom = np.zeros(len(centers))
    for group in groups:
        ax.bar(centers, long_hist[group], width=width, bottom=long_bottom, color=colors[group], label=group)
        ax.bar(centers, short_hist[group], width=width, bottom=short_bottom, color=colors[group])
        long_bottom += long_hist[group]
        short_bottom += short_hist[group]

    ax2 = ax.twinx()
    ax2.plot(centers, long_cum, color="#ef6b6b", linewidth=2.0, label="多单累计")
    ax2.plot(centers, short_cum, color="#3ecf8e", linewidth=2.0, label="空单累计")
    ax.axvline(spot, color="#e23b3b", linestyle="--", linewidth=1.4)
    ax.text(spot, ax.get_ylim()[1] * 0.96, f"  当前价格: {spot:,.0f}", color="#e23b3b", fontsize=10)

    ax.set_title("BTC 全网聚合清算图 · 1W · Binance / Bybit / OKX 模型估算", fontsize=16, pad=12)
    ax.set_xlabel("价格 (USDT)")
    ax.set_ylabel("估算清算强度 (USD)")
    ax2.set_ylabel("累计清算强度 (USD)")
    handles1, labels1 = ax.get_legend_handles_labels()
    handles2, labels2 = ax2.get_legend_handles_labels()
    ax.legend(handles1 + handles2, labels1 + labels2, loc="upper right", ncol=3, frameon=False)
    fig.text(
        0.01,
        0.01,
        "数据: Binance / Bybit / OKX 公开 K 线 + 持仓量  ·  非交易所真实仓位  ·  仅供研究",
        color="#667085",
        fontsize=9,
    )
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    fig.savefig(output)
    plt.close(fig)
    return output


def generate_heatmap_chart(output: Path, hours: int = 24 * 30) -> Path:
    logger.info("开始生成清算热力图，回看 %s 小时", hours)
    candles = fetch_binance_hourly(hours)
    _, snapshots = build_levels(candles, "Binance")
    render_heatmap(candles, snapshots, output)
    logger.info("清算热力图已生成: %s (%.1f KB)", output, output.stat().st_size / 1024)
    return output


def generate_aggregate_map_chart(output: Path, hours: int = 24 * 7) -> Path:
    logger.info("开始生成全网聚合清算图，回看 %s 小时", hours)
    series = {}
    all_levels: list[Level] = []
    fetchers = {
        "Binance": fetch_binance_hourly,
        "Bybit": fetch_bybit_hourly,
        "OKX": fetch_okx_hourly,
    }
    for exchange, fetcher in fetchers.items():
        try:
            candles = fetcher(hours)
            if len(candles) < 24:
                raise RuntimeError(f"{exchange} 数据不足: {len(candles)}")
            levels, _ = build_levels(candles, exchange)
            series[exchange] = candles
            all_levels.extend(levels)
            logger.info("%s 可用小时数 %s，存活清算档 %s", exchange, len(candles), len(levels))
        except Exception as exc:
            logger.warning("%s 数据获取失败，跳过该交易所: %s", exchange, exc)

    if not series or not all_levels:
        raise RuntimeError("聚合清算图没有可用数据")
    render_aggregate_map(series, all_levels, output)
    logger.info("聚合清算图已生成: %s (%.1f KB)", output, output.stat().st_size / 1024)
    return output
