#!/usr/bin/env python3
"""Standalone V8.9 paper trader. Python 3.9+, standard library, no real orders.

Evolved from V8.8 with two 10-day backtest-verified mechanical fixes:
1) maxAdverseFundingRate relaxed from 0.0 to 0.0001 (+0.01% Binance baseline)
   so healthy LONG trends on neutral funding are no longer blocked;
2) per-symbol and global loss cooldowns disabled (0ms) so consecutive stops or
   winning exits do not lock out immediate trend continuations (15% daily halt
   and 8%/6% risk caps remain unchanged).
An independent ledger is mandatory. Nothing runs on import or without `run`.
"""

import argparse
import copy
import datetime as dt
import json
import math
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import terminal_view
import feishu_notify
import feishu_card
import binance_ws
from request_limits import RequestLimits


VERSION = "V8.9-candidate"
SCHEMA = "bian-python-v89-1"
EXIT_VARIANT = "v89_review"
INITIAL_BALANCE = 400.0
BAR = 300000
HOUR_BAR = 12 * BAR
FEE, SLIP = 0.0005, 0.0003
RULES = dict(version=VERSION, maxPositions=None, maxSameSide=None,
             rankSize=25, rankVolumeSize=15, rankVolumeMinAbsChangePct=3.0,
             maxAdverseFundingRate=0.0001, wsStopWatch=True,
             tradeRisk=0.02, minOrderRisk=0.01, portfolioRisk=0.08, sameSideRisk=0.06,
             tradeMargin=0.10, portfolioMargin=0.40, leverage=15,
             dailyLoss=0.15, stopAtr=2, stopFraction=0.02,
             trailAtr=3.5, trailActivateR=1.0, trailAtrStrong=5.0, trailStrongR=2.0,
             breakoutBars=8,
             align24h=True, require1hTrend=True, exit15mSlow=True, exit15mGraceR=0.5,
             partialOnlyBeforeProfit=True, partialMaxR=-0.3, partialSides="NONE",
             pyramidEnabled=True, pyramidRequireStopMoved=True, pyramidMinR=0.8,
             pyramidEntryTypes=["TREND_PULLBACK"],
             stopTriggerPrice="MARK", fastStopCheckSec=10,
             entryMs=180000, entryAtr=0.75, quoteMs=30000,
             gapMs=180000, lossCount=4, lossRiskThreshold=0.25,
             cooldownMs=0, symbolCooldownMs=0, symbolCooldownOnAnyClose=False)
BAR_FIELDS = ("openTime", "closeTime", "open", "high", "low", "close", "volume")
SHANGHAI = dt.timezone(dt.timedelta(hours=8))
SCAN_LOG_BYTES = 8 * 1024 * 1024
SCAN_LOG_BACKUPS = 7
EVENT_BATCH = 200
EVENT_ARCHIVES = 16
EVENT_ARCHIVE_BYTES = 1024 * 1024
MIN_FREE_BYTES = 128 * 1024 * 1024


class StorageFull(OSError):
    pass


def now_ms():
    return time.time_ns() // 1000000


def local_time(timestamp):
    return dt.datetime.fromtimestamp(timestamp / 1000, SHANGHAI).isoformat(timespec="milliseconds")


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def number(value):
    if value is None or value == "" or isinstance(value, bool):
        raise ValueError("Missing numeric value")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Non-finite numeric value")
    return result


def direction(side):
    if side not in ("LONG", "SHORT"):
        raise ValueError("Invalid side")
    return 1 if side == "LONG" else -1


def floor_step(value, step):
    return round(math.floor((value + step * 1e-9) / step) * step, 12)


def round_stop(value, side, tick):
    return (floor_step(value, tick) if side == "LONG" else
            round(math.ceil((value - tick * 1e-9) / tick) * tick, 12))


def fill_at(side, quote, exiting=False):
    return (quote["ask"] * (1 + SLIP) if (side == "LONG") != exiting
            else quote["bid"] * (1 - SLIP))


def risk_of(position):
    return position["qty"] * (position["initialDistance"] + position["entry"] * (2 * FEE + 2 * SLIP))


def margin_of(position):
    return position["entry"] * position["qty"] / position["leverage"]


def partial_allowed_for(side):
    mode = RULES.get("partialSides", "BOTH")
    if mode == "NONE":
        return False
    if mode in ("LONG", "SHORT"):
        return side == mode
    return True


def new_state(timestamp):
    return dict(schema=SCHEMA, mode="PAPER_ONLY", accountId="python-v89-" + str(uuid.uuid4()),
                portfolioVersion=VERSION, portfolioRules=copy.deepcopy(RULES), exitVariant=EXIT_VARIANT,
                initialBalance=INITIAL_BALANCE, balance=INITIAL_BALANCE, startedAt=timestamp, strategyV7EnabledAt=timestamp,
                runStatus="PAUSED", positions={}, markets={}, events=[], exitHistories={},
                lossStreak=0, cooldownUntil=0, daily=None, pendingDailyLiquidation=False,
                lastScanAt=None, lastQuotes={}, lastSummary=None)


def validate_state(state):
    if (state.get("schema") != SCHEMA or state.get("mode") != "PAPER_ONLY"
            or state.get("portfolioVersion") != VERSION or state.get("portfolioRules") != RULES
            or state.get("exitVariant") != EXIT_VARIANT):
        raise ValueError("Not this Python paper ledger; refusing conversion or changed rules")
    if not finite(state.get("balance")) or state.get("runStatus") not in ("PAUSED", "RUNNING"):
        raise ValueError("Invalid account")
    if not isinstance(state.get("events"), list):
        raise ValueError("Invalid event ledger")
    archives = state.get("eventArchives", [])
    if not isinstance(archives, list):
        raise ValueError("Invalid event archive manifest")
    names = set()
    for item in archives:
        if not isinstance(item, dict) or not isinstance(item.get("count"), int) or item["count"] <= 0:
            raise ValueError("Invalid event archive manifest")
        archive_path(Path("."), item.get("name"))
        if item["name"] in names:
            raise ValueError("Duplicate event archive")
        names.add(item["name"])
    for symbol, p in state["positions"].items():
        if p["symbol"] != symbol or symbol not in state["markets"] or p["side"] not in ("LONG", "SHORT"):
            raise ValueError("Invalid position identity")
        if any(not finite(p.get(k)) or p[k] <= 0 for k in ("qty", "entry", "stop", "leverage", "initialDistance")):
            raise ValueError("Invalid position amounts")
        if not finite(p.get("tradeNet")) or not p.get("structureExit"):
            raise ValueError("Invalid position accounting or exit state")


def validate_quote(q, symbol, timestamp, last=None):
    if (q.get("symbol") != symbol or any(not finite(q.get(k)) for k in ("time", "bid", "ask", "mark"))
            or q["bid"] <= 0 or q["ask"] < q["bid"] or q["mark"] <= 0
            or abs(timestamp - q["time"]) > RULES["quoteMs"]):
        raise ValueError("Missing, stale or mismatched quote")
    if last and q["time"] < last:
        raise ValueError("Quote clock moved backwards")
    if any(abs(timestamp - t) > RULES["quoteMs"] for t in q.get("sourceTimes", {}).values()):
        raise ValueError("Underlying quote timestamp expired")


def totals(state, quotes, timestamp):
    positions = []
    for p in state["positions"].values():
        q = quotes.get(p["symbol"], {})
        valid = (q.get("symbol") == p["symbol"] and finite(q.get("mark")) and q["mark"] > 0
                 and finite(q.get("time")) and abs(timestamp - q["time"]) <= RULES["quoteMs"]
                 and all(abs(timestamp - t) <= RULES["quoteMs"] for t in q.get("sourceTimes", {}).values()))
        floating = direction(p["side"]) * (q["mark"] - p["entry"]) * p["qty"] if valid else None
        margin = margin_of(p)
        positions.append(dict(symbol=p["symbol"], side=p["side"], qty=p["qty"], entry=p["entry"],
                              stop=p["stop"], leverage=p["leverage"], openedAt=p["openedAt"],
                              quoteTime=q["time"] if valid else None, mark=q["mark"] if valid else None,
                              floatingPnl=floating, margin=margin, reservedRisk=risk_of(p),
                              marginReturnPct=None if floating is None else floating / margin * 100,
                              tradeCumulativePnl=None if floating is None else p["tradeNet"] + floating))
    floating = sum(p["floatingPnl"] for p in positions) if all(p["floatingPnl"] is not None for p in positions) else None
    return dict(positions=positions, floatingPnl=floating,
                equity=None if floating is None else state["balance"] + floating,
                margin=sum(p["margin"] for p in positions), reservedRisk=sum(p["reservedRisk"] for p in positions))


def budget(state, quotes, timestamp):
    t = totals(state, quotes, timestamp)
    capital = None if t["equity"] is None else max(0, min(state["balance"], t["equity"]))
    used = {side: sum(risk_of(p) for p in state["positions"].values() if p["side"] == side)
            for side in ("LONG", "SHORT")}
    return dict(capital=capital, capitalBasis="MIN_BALANCE_AND_FRESH_EQUITY",
                tradeRiskLimit=None if capital is None else capital * RULES["tradeRisk"],
                riskLimit=None if capital is None else capital * RULES["portfolioRisk"], riskUsed=t["reservedRisk"],
                marginLimit=None if capital is None else capital * RULES["portfolioMargin"], marginUsed=t["margin"],
                sameSideRiskLimit=None if capital is None else capital * RULES["sameSideRisk"], sameSideUsed=used,
                positionCountLimit=None, sameSideCountLimit=None)


def signal_for(state, q, timestamp, change_pct=None):
    c, common = q.get("candle", {}), []
    positive = ("atr", "ema5", "ema15fast", "ema15slow", "close15",
                "ema1hfast", "ema1hslow", "close1h", "priorHigh", "priorLow")
    if (any(not finite(q.get(k)) or q[k] <= 0 for k in positive)
            or any(not finite(q.get(k)) for k in ("volumeRatio", "spread", "fundingRate")) or q["spread"] < 0
            or any(not finite(c.get(k)) or c[k] <= 0 for k in ("open", "high", "low", "close"))
            or c["low"] > min(c["open"], c["close"]) or c["high"] < max(c["open"], c["close"])):
        return dict(side=None, entryType=None, reasons={"data": ["INVALID_PRICE_DATA"]})
    if not finite(c.get("closeTime")) or c["closeTime"] >= min(q["time"], timestamp):
        return dict(side=None, entryType=None, reasons={"data": ["UNCONFIRMED_CANDLE"]})
    if c["closeTime"] <= state["strategyV7EnabledAt"]:
        common.append("BEFORE_V7_ACTIVATION")
    if abs(timestamp - q["time"]) > RULES["quoteMs"]:
        common.append("STALE_ENTRY_QUOTE")
    if max(timestamp, q["time"]) - c["closeTime"] > RULES["entryMs"]:
        common.append("TRIGGER_EXPIRED")
    if state["markets"].get(q["symbol"], {}).get("lastEntryCandle") == c["closeTime"]:
        common.append("TRIGGER_ALREADY_USED")
    if q["spread"] > 0.0015:
        common.append("SPREAD_TOO_WIDE")
    change = q.get("changePct") if change_pct is None else change_pct
    reasons, matches = {}, []
    for side in ("LONG", "SHORT"):
        d, failed = direction(side), list(common)
        if RULES["align24h"] and change is not None and (not finite(change) or d * change <= 0):
            failed.append("24H_CHANGE_NOT_ALIGNED")
        if RULES["maxAdverseFundingRate"] is not None and d * q["fundingRate"] > RULES["maxAdverseFundingRate"]:
            failed.append("ADVERSE_FUNDING_CROWDED")
        if RULES["require1hTrend"] and not (d * (q["close1h"] - q["ema1hfast"]) > 0 and d * (q["ema1hfast"] - q["ema1hslow"]) > 0):
            failed.append("1H_TREND_NOT_ALIGNED")
        if not (d * (q["close15"] - q["ema15fast"]) > 0 and d * (q["ema15fast"] - q["ema15slow"]) > 0):
            failed.append("15M_TREND_NOT_ALIGNED")
        if not (d * (c["close"] - c["open"]) > 0 and d * (c["close"] - q["ema5"]) > 0):
            failed.append("NO_DIRECTIONAL_CONFIRMATION")
        executable = q["bid"] if d > 0 else q["ask"]
        if abs(fill_at(side, q) - c["close"]) > RULES["entryAtr"] * q["atr"]:
            failed.append("PRICE_TOO_FAR_FROM_TRIGGER")
        breakout, pullback = list(failed), list(failed)
        level = q["priorHigh"] if d > 0 else q["priorLow"]
        if not (d * (c["close"] - level) > 0 and d * (executable - level) > 0 and d * (executable - q["ema5"]) > 0):
            breakout.append("NO_BREAKOUT_OR_CONFIRMATION_LOST")
        if q["volumeRatio"] < 1.2:
            breakout.append("BREAKOUT_VOLUME_BELOW_1_2")
        b, ema = q.get("pullback", {}).get("candle", {}), q.get("pullback", {}).get("ema")
        valid = (all(finite(b.get(k)) and b[k] > 0 for k in ("open", "high", "low", "close"))
                 and finite(ema) and ema > 0 and finite(b.get("closeTime"))
                 and b["closeTime"] + BAR == c["closeTime"]
                 and b["low"] <= min(b["open"], b["close"]) and b["high"] >= max(b["open"], b["close"]))
        recovery = (b["high"] if d > 0 else b["low"]) if valid else math.nan
        if not (valid and d * (b["close"] - b["open"]) < 0 and b["low"] <= ema + 0.5 * q["atr"]
                and b["high"] >= ema - 0.5 * q["atr"] and d * (b["close"] - ema) >= -0.5 * q["atr"]
                and d * (c["close"] - recovery) > 0 and d * (executable - recovery) > 0
                and d * (executable - q["ema5"]) > 0):
            pullback.append("NO_CONFIRMED_EMA_PULLBACK")
        if q["volumeRatio"] < 1:
            pullback.append("PULLBACK_VOLUME_BELOW_1")
        reasons[side] = dict(breakout=breakout, pullback=pullback)
        if not breakout:
            matches.append(dict(side=side, entryType="TREND_BREAKOUT", stopAnchor=c["low"] if d > 0 else c["high"]))
        elif not pullback:
            matches.append(dict(side=side, entryType="TREND_PULLBACK",
                                stopAnchor=min(b["low"], c["low"]) if d > 0 else max(b["high"], c["high"])))
    return dict(matches[0] if matches else dict(side=None, entryType=None), reasons=reasons,
                triggerCloseTime=c["closeTime"], signalAgeSeconds=(timestamp - c["closeTime"]) / 1000)


def size_order(state, q, setup, quotes, timestamp):
    t = totals(state, quotes, timestamp)
    if t["equity"] is None or t["equity"] <= 0 or q["symbol"] in state["positions"]:
        return None
    capital, d = min(state["balance"], t["equity"]), direction(setup["side"])
    i, entry = state["markets"][q["symbol"]]["instrument"], fill_at(setup["side"], q)
    distance = max(RULES["stopAtr"] * q["atr"], RULES["stopFraction"] * entry,
                   d * (entry - setup["stopAnchor"]) + 0.25 * q["atr"])
    stop = round_stop(entry - d * distance, setup["side"], i["tick"])
    distance = d * (entry - stop)
    if stop <= 0 or distance <= 0:
        return None
    leverage = max(1, min(RULES["leverage"], math.floor(0.4 * entry / distance)))
    unit_risk = distance + entry * (2 * FEE + 2 * SLIP)
    capital_cost = entry * FEE + max(0, d * (entry - q["mark"]))
    same = sum(risk_of(p) for p in state["positions"].values() if p["side"] == setup["side"])
    opposite = t["reservedRisk"] - same
    # Costs shrink both direction budgets; opposite risks never offset one another.
    def cap(fraction, used, unit):
        return (capital * fraction - used) / (unit + fraction * capital_cost)
    qty = floor_step(min(cap(RULES["tradeRisk"], 0, unit_risk),
                         cap(RULES["portfolioRisk"], t["reservedRisk"], unit_risk),
                         cap(RULES["sameSideRisk"], same, unit_risk),
                         cap(RULES["sameSideRisk"], opposite, 0),
                         cap(RULES["tradeMargin"], 0, entry / leverage),
                         cap(RULES["portfolioMargin"], t["margin"], entry / leverage), i["maxQty"]), i["step"])
    if qty <= 0 or qty < i["minQty"] or qty * entry < i["minNotional"]:
        return None
    estimated_risk = qty * unit_risk
    if RULES["minOrderRisk"] > 0 and estimated_risk < capital * RULES["minOrderRisk"] - 1e-12:
        return None
    return dict(entry=entry, stop=stop, distance=distance, qty=qty, leverage=leverage,
                fee=qty * entry * FEE, margin=qty * entry / leverage,
                plannedRisk=capital * RULES["tradeRisk"], estimatedRisk=estimated_risk)


def pyramid_ready(p, q):
    if not RULES.get("pyramidEnabled"):
        return False
    st = p.get("structureExit") or {}
    if RULES.get("pyramidRequireStopMoved") and not st.get("stopMoved"):
        return False
    d = direction(p["side"])
    trigger = stop_trigger_price(p, q)
    favorable = d * (trigger - p["entry"])
    if favorable <= 0:
        return False
    return favorable >= RULES.get("pyramidMinR", 1.0) * p["initialDistance"]


def size_pyramid_order(state, q, p, quotes, timestamp):
    """Size an add against the existing protective stop using remaining risk budgets."""
    t = totals(state, quotes, timestamp)
    if t["equity"] is None or t["equity"] <= 0 or q["symbol"] not in state["positions"]:
        return None
    capital, d = min(state["balance"], t["equity"]), direction(p["side"])
    i, entry = p["instrument"], fill_at(p["side"], q)
    stop = p["stop"]
    distance = d * (entry - stop)
    if stop <= 0 or distance <= 0:
        return None
    leverage = max(1, min(RULES["leverage"], math.floor(0.4 * entry / distance), int(p["leverage"])))
    unit_risk = distance + entry * (2 * FEE + 2 * SLIP)
    capital_cost = entry * FEE + max(0, d * (entry - q["mark"]))
    same = sum(risk_of(pos) for pos in state["positions"].values() if pos["side"] == p["side"])
    opposite = t["reservedRisk"] - same
    def cap(fraction, used, unit):
        return (capital * fraction - used) / (unit + fraction * capital_cost)
    qty = floor_step(min(cap(RULES["tradeRisk"], 0, unit_risk),
                         cap(RULES["portfolioRisk"], t["reservedRisk"], unit_risk),
                         cap(RULES["sameSideRisk"], same, unit_risk),
                         cap(RULES["sameSideRisk"], opposite, 0),
                         cap(RULES["tradeMargin"], 0, entry / leverage),
                         cap(RULES["portfolioMargin"], t["margin"], entry / leverage),
                         i["maxQty"] - p["qty"]), i["step"])
    if qty <= 0 or qty < i["minQty"] or qty * entry < i["minNotional"]:
        return None
    estimated_risk = qty * unit_risk
    if RULES["minOrderRisk"] > 0 and estimated_risk < capital * RULES["minOrderRisk"] - 1e-12:
        return None
    return dict(entry=entry, stop=stop, distance=distance, qty=qty, leverage=leverage,
                fee=qty * entry * FEE, margin=qty * entry / leverage,
                plannedRisk=capital * RULES["tradeRisk"], estimatedRisk=estimated_risk)


def pyramid_position(state, q, setup, order, quotes):
    p = state["positions"][q["symbol"]]
    d = direction(p["side"])
    add_qty, add_entry, fee = order["qty"], order["entry"], order["fee"]
    old_qty = p["qty"]
    new_qty = round(old_qty + add_qty, 12)
    new_entry = (p["entry"] * old_qty + add_entry * add_qty) / new_qty
    stop = p["stop"]
    # When the protective stop already locks profit (stop beyond avg entry), keep the
    # prior R-distance used by trailing/partial math; otherwise resync to the live stop.
    new_distance = d * (new_entry - stop)
    keep_distance = p["initialDistance"] if new_distance <= 0 else new_distance
    state["balance"] -= fee
    p["tradeNet"] -= fee
    p.update(entry=new_entry, qty=new_qty, originalQty=p.get("originalQty", old_qty) + add_qty,
             initialDistance=keep_distance, leverage=min(int(p["leverage"]), int(order["leverage"])))
    p["pyramidCount"] = int(p.get("pyramidCount") or 0) + 1
    state["markets"][q["symbol"]]["lastEntryCandle"] = setup["triggerCloseTime"]
    record(state, q, "PYRAMID", quotes, side=p["side"], entryType=setup["entryType"], price=add_entry,
           qty=add_qty, leverage=p["leverage"], stop=stop, fee=fee, margin=order["margin"],
           plannedRisk=order["plannedRisk"], estimatedRiskIncludingCosts=order["estimatedRisk"],
           triggerCloseTime=setup["triggerCloseTime"], positionQty=new_qty, avgEntry=new_entry,
           pyramidCount=p["pyramidCount"], reason="TREND_CONTINUATION_PULLBACK_ADD")
    return True


def ingest_bars(store, q):
    store.setdefault("bars", {})
    store.setdefault("revisions", 0)
    pb = q.get("pullback", {})
    for bar in (pb.get("priorCandle"), pb.get("candle"), q.get("candle")):
        if bar is None:
            continue
        if (not all(finite(bar.get(k)) for k in BAR_FIELDS) or bar["closeTime"] >= q["time"]
                or bar["closeTime"] - bar["openTime"] != BAR - 1):
            raise ValueError("Invalid or future structure candle")
        key = str(int(bar["closeTime"]))
        prior = store["bars"].get(key)
        if prior and any(abs(prior[k] - bar[k]) > max(1e-10, abs(prior[k]) * 1e-9) for k in BAR_FIELDS):
            store["revisions"] += 1
        if prior is None:
            store["bars"][key] = copy.deepcopy(bar)
    for key in sorted(store["bars"], key=int, reverse=True)[120:]:
        del store["bars"][key]


def confirmed_pivot(store, side, timestamp):
    bars = sorted((b for b in store.get("bars", {}).values() if b["closeTime"] < timestamp), key=lambda b: b["closeTime"])
    key, d, latest = ("low" if side == "LONG" else "high"), direction(side), None
    for i in range(1, len(bars) - 1):
        left, center, right = bars[i - 1:i + 2]
        if center["closeTime"] - left["closeTime"] != BAR or right["closeTime"] - center["closeTime"] != BAR:
            continue
        if all(d * (b[key] - center[key]) > 0 for b in (left, right)):
            latest = dict(price=center[key], pivotCloseTime=center["closeTime"], confirmedCloseTime=right["closeTime"])
    return latest


def stop_trigger_price(p, q):
    if RULES["stopTriggerPrice"] == "MARK":
        return q["mark"]
    return q["bid"] if direction(p["side"]) > 0 else q["ask"]


def initialize_exit(p, q, history=None):
    st = dict(bars=copy.deepcopy((history or {}).get("bars", {})), revisions=0, partialTaken=False,
              stopMoved=False,
              level=None, bestExecutable=stop_trigger_price(p, q),
              breakoutLevel=(q["priorHigh"] if p["side"] == "LONG" else q["priorLow"]) if p["entryType"] == "TREND_BREAKOUT" else None,
              reviewEvaluations=0, lastReviewBar=None)
    ingest_bars(st, q)
    level = confirmed_pivot(st, p["side"], q["time"])
    if level and direction(p["side"]) * (p["entry"] - level["price"]) > 0:
        st["level"] = level
    p["structureExit"], p["exitStrategyVersion"] = st, VERSION


def expected_net_at_stop(p, stop):
    d = direction(p["side"])
    price = stop * (1 - d * SLIP)
    return p["tradeNet"] + d * (price - p["entry"]) * p["qty"] - price * p["qty"] * FEE


def stalled_breakout(p, q):
    st, d = p["structureExit"], direction(p["side"])
    if p["entryType"] != "TREND_BREAKOUT" or not finite(st["breakoutLevel"]) or q["time"] - p["openedAt"] < 900000:
        return False
    bars = sorted((b for b in st["bars"].values() if b["openTime"] >= p["openedAt"] and b["closeTime"] < q["time"]),
                  key=lambda b: b["closeTime"])[-3:]
    if (len(bars) != 3 or bars[-1]["closeTime"] != q["candle"]["closeTime"]
            or any(bars[i]["closeTime"] - bars[i - 1]["closeTime"] != BAR for i in (1, 2))):
        return False
    if st["lastReviewBar"] != q["candle"]["closeTime"]:
        st["reviewEvaluations"] += 1
        st["lastReviewBar"] = q["candle"]["closeTime"]
    key = "high" if d > 0 else "low"
    return (all(d * (b[key] - bars[0][key]) <= 0 for b in bars[1:])
            and d * (bars[-1]["close"] - st["breakoutLevel"]) <= 0
            and bars[-1]["volume"] < (bars[0]["volume"] + bars[1]["volume"]) / 2)


def decide_exit(p, q):
    st, d = p["structureExit"], direction(p["side"])
    ingest_bars(st, q)
    trigger = stop_trigger_price(p, q)
    st["bestExecutable"] = (max if d > 0 else min)(st["bestExecutable"], trigger)
    if not finite(q.get("atr")) or q["atr"] <= 0:
        raise ValueError("Missing closed-bar volatility")
    favorable = d * (st["bestExecutable"] - p["entry"])
    activated = favorable >= RULES["trailActivateR"] * p["initialDistance"]
    trail_atr = RULES["trailAtr"]
    if favorable >= RULES.get("trailStrongR", 2.0) * p["initialDistance"]:
        trail_atr = RULES.get("trailAtrStrong", trail_atr)
    proposed = round_stop(st["bestExecutable"] - d * trail_atr * q["atr"], p["side"], p["instrument"]["tick"])
    protection = (proposed if activated and proposed > 0 and d * (proposed - p["stop"]) > 0
                  and expected_net_at_stop(p, proposed) > 0 else None)
    reason = None
    current_r = d * (q["candle"]["close"] - p["entry"]) / p["initialDistance"]
    allow_partial = (partial_allowed_for(p["side"])
                     and not st["partialTaken"]
                     and not (RULES["partialOnlyBeforeProfit"] and st.get("stopMoved"))
                     and current_r <= RULES["partialMaxR"])
    if allow_partial and q["candle"]["closeTime"] > p["triggerCloseTime"]:
        if st["level"] and d * (q["candle"]["close"] - st["level"]["price"]) < 0:
            reason = "SHORT_TERM_STRUCTURE_WEAKENED"
        elif stalled_breakout(p, q):
            reason = "BREAKOUT_STALLED_BACK_INSIDE_WITH_FADING_VOLUME"
    pivot = confirmed_pivot(st, p["side"], q["time"])
    if pivot and (not st["level"] or (pivot["pivotCloseTime"] > st["level"]["pivotCloseTime"] and d * (pivot["price"] - st["level"]["price"]) > 0)):
        st["level"] = pivot
    return dict(reason=reason, protectiveStop=protection)


def record(state, q, event_type, quotes, **details):
    t = totals(state, quotes, q["time"])
    event = dict(id=str(uuid.uuid4()), accountId=state["accountId"], mode="PAPER_ONLY", portfolioVersion=VERSION,
                 exitVariant=EXIT_VARIANT, type=event_type, time=q["time"], localTime=local_time(q["time"]),
                 symbol=q["symbol"], balance=state["balance"], equity=t["equity"], **details)
    state["events"].append(event)


def settle_funding(state, q, quotes):
    p = state["positions"].get(q["symbol"])
    if not p:
        return
    if not isinstance(q.get("funding"), list):
        raise ValueError("Missing funding history")
    rows = []
    for f in q["funding"]:
        mark, rate, timestamp = number(f.get("markPrice")), number(f.get("fundingRate")), number(f.get("fundingTime"))
        if f.get("symbol") != q["symbol"] or mark <= 0:
            raise ValueError("Invalid funding settlement")
        rows.append((timestamp, mark, rate))
    # Validate all rows before mutating money or the deduplication cursor.
    for timestamp, mark, rate in sorted(rows):
        if timestamp <= p["lastFundingTime"] or timestamp > q["time"]:
            continue
        cost = direction(p["side"]) * p["qty"] * mark * rate
        state["balance"] -= cost
        p["tradeNet"] -= cost
        p["lastFundingTime"] = timestamp
        record(state, q, "FUNDING", quotes, side=p["side"], settlementTime=timestamp,
               fundingRate=rate, fundingCost=cost, qty=p["qty"], leverage=p["leverage"])


def close_position(state, q, quotes, reason, fraction=1):
    p, i = state["positions"][q["symbol"]], state["positions"][q["symbol"]]["instrument"]
    qty = p["qty"] if fraction == 1 else floor_step(p["qty"] * fraction, i["step"])
    if qty <= 0 or (fraction != 1 and (min(qty, p["qty"] - qty) < i["minQty"]
                                     or min(qty, p["qty"] - qty) * q["mark"] < i["minNotional"])):
        return False
    price = fill_at(p["side"], q, True)
    fee = price * qty * FEE
    net = direction(p["side"]) * (price - p["entry"]) * qty - fee
    p["tradeNet"] += net
    state["balance"] += net
    p["qty"] = round(p["qty"] - qty, 12)
    complete = p["qty"] == 0
    if complete:
        orig_qty = p.get("originalQty", qty)
        est_risk = orig_qty * (p["initialDistance"] + p["entry"] * (2 * FEE + 2 * SLIP))
        significant_loss = p["tradeNet"] < 0 and (-p["tradeNet"] >= RULES["lossRiskThreshold"] * est_risk)
        if significant_loss:
            state["lossStreak"] += 1
        elif p["tradeNet"] > 0:
            state["lossStreak"] = 0
        if (significant_loss or RULES["symbolCooldownOnAnyClose"]) and RULES["symbolCooldownMs"] > 0:
            market = state["markets"].setdefault(q["symbol"], dict(lastValidCheck=None, lastEntryCandle=None))
            market["cooldownUntil"] = max(market.get("cooldownUntil", 0), q["time"] + RULES["symbolCooldownMs"])
        if state["lossStreak"] >= RULES["lossCount"]:
            if RULES["cooldownMs"] > 0:
                state["cooldownUntil"] = max(state["cooldownUntil"], q["time"] + RULES["cooldownMs"])
            state["lossStreak"] = 0
        del state["positions"][q["symbol"]]
    record(state, q, "CLOSE" if complete else "PARTIAL_CLOSE", quotes, side=p["side"], entryType=p["entryType"],
           entry=p["entry"], price=price, qty=qty, leverage=p["leverage"], stop=p["stop"], reason=reason,
           fee=fee, realizedPnlThisFill=net, tradePnlIncludingCosts=p["tradeNet"], remainingQty=p["qty"])
    return True


def manage_position(state, q, quotes):
    p = state["positions"].get(q["symbol"])
    if not p:
        return
    d, last = direction(p["side"]), state["markets"][q["symbol"]].get("lastValidCheck")
    trigger = stop_trigger_price(p, q)
    trend_line = q["ema15slow"] if RULES["exit15mSlow"] else q["ema15fast"]
    reason = None
    if last and q["time"] - last > RULES["gapMs"]:
        reason = "CHECK_GAP_OVER_3_MINUTES"
    elif d * (trigger - p["stop"]) <= 0:
        reason = "OBSERVED_STOP_BREACH"
    elif d * (q["close15"] - trend_line) < 0:
        # Hold through 15m chop while the position is still meaningfully in profit.
        close_r = d * (q["candle"]["close"] - p["entry"]) / p["initialDistance"]
        if close_r < RULES.get("exit15mGraceR", 0):
            reason = "CONFIRMED_15M_TREND_LOST"
    if reason:
        return close_position(state, q, quotes, reason)
    action = decide_exit(p, q)
    stop = action["protectiveStop"]
    if stop is not None and d * (stop - p["stop"]) >= p["instrument"]["tick"] * 0.99:
        if d * (trigger - stop) <= 0:
            return close_position(state, q, quotes, "OBSERVED_DYNAMIC_PROTECTION_BREACH")
        previous, p["stop"] = p["stop"], stop
        p["structureExit"]["stopMoved"] = True
        record(state, q, "STOP_ADJUSTED", quotes, side=p["side"], previousStop=previous, stop=stop,
               qty=p["qty"], entry=p["entry"], leverage=p["leverage"], reason="OBSERVED_EXTREME_MINUS_2_5ATR_COST_COVERED")
    allow_partial = (partial_allowed_for(p["side"])
                     and not p["structureExit"]["partialTaken"]
                     and not (RULES["partialOnlyBeforeProfit"] and p["structureExit"].get("stopMoved")))
    if action["reason"] and allow_partial:
        if close_position(state, q, quotes, action["reason"], 0.5):
            p["structureExit"]["partialTaken"] = True


def daily_guard(state, quotes, timestamp):
    equity = totals(state, quotes, timestamp)["equity"]
    if equity is None:
        return
    today = local_time(timestamp)[:10]
    daily = state["daily"]
    if daily is None:
        state["daily"] = dict(date=today, startEquity=equity, halted=False)
    elif daily["date"] != today:
        pending = bool(state["positions"]) and (state["pendingDailyLiquidation"] or equity <= daily["startEquity"] * 0.85)
        state["daily"] = dict(date=today, startEquity=equity, halted=pending)
        state["pendingDailyLiquidation"] = pending
    daily = state["daily"]
    if equity <= daily["startEquity"] * (1 - RULES["dailyLoss"]):
        daily["halted"] = True
    if daily["halted"] and state["positions"]:
        state["pendingDailyLiquidation"] = True


def entry_blockers(state, q, setup, quotes, timestamp, scan_gap):
    result, m = [], state["markets"][q["symbol"]]
    if scan_gap:
        result.append("SCAN_GAP_OVER_3_MINUTES")
    if not m.get("lastValidCheck"):
        result.append("FIRST_VALID_OBSERVATION")
    elif q["time"] - m["lastValidCheck"] > RULES["gapMs"]:
        result.append("SYMBOL_CHECK_GAP_OVER_3_MINUTES")
    if q["symbol"] in state["positions"]:
        result.append("SYMBOL_ALREADY_HELD")
    if (state["daily"] and state["daily"]["halted"]) or state["pendingDailyLiquidation"]:
        result.append("DAILY_HALT")
    if timestamp < state["cooldownUntil"]:
        result.append("LOSS_COOLDOWN")
    if timestamp < (m.get("cooldownUntil") or 0):
        result.append("SYMBOL_LOSS_COOLDOWN")
    if totals(state, quotes, timestamp)["equity"] is None:
        result.append("HELD_QUOTE_MISSING_OR_STALE")
    if not result and setup.get("side") and size_order(state, q, setup, quotes, timestamp) is None:
        result.append("PORTFOLIO_BUDGET_OR_MINIMUM_SIZE")
    return result


def open_position(state, q, setup, order, quotes):
    p = dict(symbol=q["symbol"], instrument=copy.deepcopy(state["markets"][q["symbol"]]["instrument"]),
             side=setup["side"], entryType=setup["entryType"], entry=order["entry"], stop=order["stop"],
             qty=order["qty"], originalQty=order["qty"], leverage=order["leverage"], initialDistance=order["distance"],
             openedAt=q["time"], lastFundingTime=q["time"], tradeNet=-order["fee"],
             triggerCloseTime=setup["triggerCloseTime"])
    initialize_exit(p, q, state["exitHistories"].get(q["symbol"]))
    state["balance"] -= order["fee"]
    state["positions"][q["symbol"]] = p
    state["markets"][q["symbol"]]["lastEntryCandle"] = setup["triggerCloseTime"]
    record(state, q, "OPEN", quotes, side=p["side"], entryType=p["entryType"], price=p["entry"], qty=p["qty"],
           leverage=p["leverage"], stop=p["stop"], fee=order["fee"], margin=order["margin"],
           plannedRisk=order["plannedRisk"], estimatedRiskIncludingCosts=order["estimatedRisk"],
           triggerCloseTime=setup["triggerCloseTime"], reason="CONFIRMED_TREND_PRICE_AND_VOLUME")


def scan(state, collector, clock=now_ms, stopped=lambda: False):
    validate_state(state)
    if state["runStatus"] != "RUNNING":
        raise ValueError("Account is paused; explicit run required")
    started, event_start = clock(), len(state["events"])
    deadline = started + 30000
    scan_gap = bool(state["lastScanAt"] and started - state["lastScanAt"] > RULES["gapMs"])
    quotes, rows, errors, failed_held = {}, [], [], set()
    held_symbols = list(state["positions"])

    def fail(symbol, error):
        errors.append(dict(symbol=symbol, time=clock(), message=str(error)))

    def collect_one(symbol):
        m, p = state["markets"][symbol], state["positions"].get(symbol)
        q = collector.quote(symbol, (p or m)["instrument"], copy.deepcopy(p))
        validate_quote(q, symbol, clock(), m.get("lastValidCheck"))
        return q

    def batches(symbols, is_held=False):
        with ThreadPoolExecutor(max_workers=4) as pool:
            for offset in range(0, len(symbols), 4):
                if stopped() or (not is_held and clock() > deadline):
                    break
                names = symbols[offset:offset + 4]
                futures = [(name, pool.submit(collect_one, name)) for name in names]
                for name, future in futures:
                    try:
                        quotes[name] = future.result()
                    except Exception as exc:
                        fail(name, exc)
                        if is_held:
                            failed_held.add(name)

    batches(held_symbols, True)
    for symbol in held_symbols:
        if stopped():
            break
        q = quotes.get(symbol)
        if q:
            try:
                validate_quote(q, symbol, clock())
                settle_funding(state, q, quotes)
            except Exception as exc:
                quotes.pop(symbol, None)
                failed_held.add(symbol)
                fail(symbol, exc)
    daily_guard(state, quotes, clock())
    for symbol in held_symbols:
        if stopped():
            break
        q = quotes.get(symbol)
        if q:
            try:
                validate_quote(q, symbol, clock())
                if state["pendingDailyLiquidation"]:
                    close_position(state, q, quotes, "DAILY_EQUITY_LOSS_LIMIT")
                else:
                    manage_position(state, q, quotes)
            except Exception as exc:
                failed_held.add(symbol)
                quotes.pop(symbol, None)
                fail(symbol, exc)
    if not state["positions"]:
        state["pendingDailyLiquidation"] = False
    daily_guard(state, quotes, clock())
    if state["pendingDailyLiquidation"] and not stopped():
        for symbol in list(state["positions"]):
            if stopped():
                break
            q = quotes.get(symbol)
            if q:
                try:
                    validate_quote(q, symbol, clock())
                    close_position(state, q, quotes, "DAILY_EQUITY_LOSS_LIMIT")
                except Exception as exc:
                    failed_held.add(symbol)
                    fail(symbol, exc)
        if not state["positions"]:
            state["pendingDailyLiquidation"] = False
    closed = any(e["type"] == "CLOSE" for e in state["events"][event_start:])
    universe = None
    if not stopped():
        try:
            universe = collector.universe()
        except Exception as exc:
            fail(None, exc)
    if universe and not stopped():
        eligible = []
        for row in universe["members"]:
            symbol = row["symbol"]
            state["markets"].setdefault(symbol, dict(lastValidCheck=None, lastEntryCandle=None))
            try:
                state["markets"][symbol]["instrument"] = parse_instrument(universe["contracts"][symbol])
                if symbol not in failed_held:
                    eligible.append(symbol)
            except Exception as exc:
                fail(symbol, exc)
        batches([symbol for symbol in eligible if symbol not in quotes])
        for row in universe["members"]:
            q = quotes.get(row["symbol"])
            if q is None or row["symbol"] not in eligible:
                continue
            setup = signal_for(state, q, clock(), row.get("changePct"))
            rows.append(dict(row, volumeRatio=q["volumeRatio"], setup=setup,
                             blockers=entry_blockers(state, q, setup, quotes, clock(), scan_gap)))
    daily_guard(state, quotes, clock())
    candidates = sorted((r for r in rows if r["setup"]["side"] and not r["blockers"]),
                        key=lambda r: (-r["volumeRatio"], -r["quoteVolume"], r["symbol"]))
    if universe and not failed_held and not scan_gap and not closed:
        for candidate in candidates:
            if stopped() or clock() > deadline:
                break
            try:
                q = collect_one(candidate["symbol"])
                if stopped() or clock() > deadline:
                    break
                quotes[q["symbol"]] = q
                daily_guard(state, quotes, clock())
                setup = signal_for(state, q, clock(), candidate.get("changePct"))
                blockers = entry_blockers(state, q, setup, quotes, clock(), False)
                if any(setup.get(k) != candidate["setup"].get(k) for k in ("side", "entryType", "triggerCloseTime")):
                    blockers.append("SIGNAL_CHANGED_ON_REVALIDATION")
                candidate["blockers"] = blockers
                if blockers or not setup["side"]:
                    continue
                order = size_order(state, q, setup, quotes, clock())
                if order is None:
                    continue
                projected = (totals(state, quotes, clock())["equity"] - order["fee"]
                             + direction(setup["side"]) * (q["mark"] - order["entry"]) * order["qty"])
                if projected <= state["daily"]["startEquity"] * (1 - RULES["dailyLoss"]):
                    candidate["blockers"].append("ENTRY_COSTS_EXCEED_DAILY_LOSS_BUDGET")
                    continue
                if not stopped():
                    open_position(state, q, setup, order, quotes)
            except Exception as exc:
                fail(candidate["symbol"], exc)
    if (RULES.get("pyramidEnabled") and universe and not failed_held and not scan_gap and not closed
            and not stopped()):
        allowed_types = tuple(RULES.get("pyramidEntryTypes") or ())
        for symbol in list(state["positions"]):
            if stopped() or clock() > deadline:
                break
            p = state["positions"].get(symbol)
            q = quotes.get(symbol)
            if not p or not q:
                continue
            try:
                change = 1.0 if p["side"] == "LONG" else -1.0
                setup = signal_for(state, q, clock(), change)
                if (not setup.get("side") or setup["side"] != p["side"]
                        or setup.get("entryType") not in allowed_types or not pyramid_ready(p, q)):
                    continue
                if state["markets"][symbol].get("lastEntryCandle") == setup.get("triggerCloseTime"):
                    continue
                if (state["daily"] and state["daily"]["halted"]) or state["pendingDailyLiquidation"]:
                    continue
                if clock() < state["cooldownUntil"]:
                    continue
                q = collect_one(symbol)
                if stopped() or clock() > deadline:
                    break
                quotes[symbol] = q
                daily_guard(state, quotes, clock())
                setup = signal_for(state, q, clock(), change)
                if (not setup.get("side") or setup["side"] != p["side"]
                        or setup.get("entryType") not in allowed_types or not pyramid_ready(p, q)):
                    continue
                if state["markets"][symbol].get("lastEntryCandle") == setup.get("triggerCloseTime"):
                    continue
                order = size_pyramid_order(state, q, p, quotes, clock())
                if order is None:
                    continue
                projected = (totals(state, quotes, clock())["equity"] - order["fee"]
                             + direction(p["side"]) * (q["mark"] - order["entry"]) * order["qty"])
                if state["daily"] and projected <= state["daily"]["startEquity"] * (1 - RULES["dailyLoss"]):
                    continue
                if not stopped():
                    pyramid_position(state, q, setup, order, quotes)
            except Exception as exc:
                fail(symbol, exc)
    timestamp = clock()
    for symbol, q in quotes.items():
        if symbol not in failed_held and not stopped():
            state["markets"][symbol]["lastValidCheck"] = q["time"]
            if abs(timestamp - q["time"]) <= RULES["quoteMs"]:
                ingest_bars(state["exitHistories"].setdefault(symbol, {}), q)
    if universe and quotes and not stopped():
        state["lastScanAt"] = timestamp
    state["lastQuotes"] = {symbol: {k: q[k] for k in ("symbol", "time", "mark", "sourceTimes") if k in q}
                           for symbol, q in quotes.items()}
    t = totals(state, quotes, timestamp)
    summary = dict(time=timestamp, localTime=local_time(timestamp), balance=state["balance"], **t,
                   budget=budget(state, quotes, timestamp), scanGap=scan_gap, errors=errors, candidates=rows,
                   checkedSymbols=list(quotes), rankingSymbols=[] if not universe else [r["symbol"] for r in universe["members"]],
                   status="paused" if stopped() else "data_error" if not universe or failed_held or t["equity"] is None else "partial" if errors else "ok")
    state["lastSummary"] = summary
    return dict(summary=summary, evidence=list(quotes.values()), events=state["events"][event_start:])


def fast_stop_scan(state, collector, clock=now_ms, stopped=lambda: False, ws_quotes=None):
    """Lightweight open-position stop check between 60s full scans; never opens new positions.

    Uses fresh public WebSocket quotes when supplied, falling back to REST `fast_quote`
    for any held symbol lacking a valid live WS quote.
    """
    validate_state(state)
    if state["runStatus"] != "RUNNING" or not state["positions"] or stopped():
        return None
    has_rest = hasattr(collector, "fast_quote")
    if not ws_quotes and not has_rest:
        return None
    event_start = len(state["events"])
    held_symbols = list(state["positions"])
    quotes, errors, failed_held = {}, [], set()
    need_rest = []

    for symbol in held_symbols:
        wq = ws_quotes.get(symbol) if isinstance(ws_quotes, dict) else None
        if wq is not None:
            try:
                m = state["markets"][symbol]
                validate_quote(wq, symbol, clock(), m.get("lastValidCheck"))
                quotes[symbol] = copy.deepcopy(wq)
                continue
            except Exception:
                pass
        if has_rest:
            need_rest.append(symbol)

    def collect_fast(symbol):
        m, p = state["markets"][symbol], state["positions"][symbol]
        q = collector.fast_quote(symbol, p["instrument"])
        validate_quote(q, symbol, clock(), m.get("lastValidCheck"))
        return q

    if need_rest:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for offset in range(0, len(need_rest), 4):
                if stopped():
                    break
                names = need_rest[offset:offset + 4]
                futures = [(name, pool.submit(collect_fast, name)) for name in names]
                for name, future in futures:
                    try:
                        quotes[name] = future.result()
                    except Exception as exc:
                        errors.append(dict(symbol=name, time=clock(), message=str(exc)))
                        failed_held.add(name)

    daily_guard(state, quotes, clock())
    for symbol in held_symbols:
        if stopped():
            break
        q = quotes.get(symbol)
        p = state["positions"].get(symbol)
        if not q or not p:
            continue
        try:
            validate_quote(q, symbol, clock())
            d = direction(p["side"])
            last = state["markets"][symbol].get("lastValidCheck")
            trigger = stop_trigger_price(p, q)
            if state["pendingDailyLiquidation"]:
                close_position(state, q, quotes, "DAILY_EQUITY_LOSS_LIMIT")
            elif last and q["time"] - last > RULES["gapMs"]:
                close_position(state, q, quotes, "CHECK_GAP_OVER_3_MINUTES")
            elif d * (trigger - p["stop"]) <= 0:
                close_position(state, q, quotes, "OBSERVED_STOP_BREACH")
        except Exception as exc:
            failed_held.add(symbol)
            quotes.pop(symbol, None)
            errors.append(dict(symbol=symbol, time=clock(), message=str(exc)))
    if not state["positions"]:
        state["pendingDailyLiquidation"] = False
    daily_guard(state, quotes, clock())
    if state["pendingDailyLiquidation"] and not stopped():
        for symbol in list(state["positions"]):
            if stopped():
                break
            q = quotes.get(symbol)
            if q:
                try:
                    validate_quote(q, symbol, clock())
                    close_position(state, q, quotes, "DAILY_EQUITY_LOSS_LIMIT")
                except Exception as exc:
                    failed_held.add(symbol)
                    errors.append(dict(symbol=symbol, time=clock(), message=str(exc)))
        if not state["positions"]:
            state["pendingDailyLiquidation"] = False

    new_events = state["events"][event_start:]
    if not new_events or stopped():
        return None
    timestamp = clock()
    for symbol, q in quotes.items():
        if symbol not in failed_held:
            state["markets"][symbol]["lastValidCheck"] = q["time"]
            state["lastQuotes"][symbol] = {k: q[k] for k in ("symbol", "time", "mark", "sourceTimes") if k in q}
    t = totals(state, quotes, timestamp)
    summary = dict(time=timestamp, localTime=local_time(timestamp), balance=state["balance"], **t,
                   budget=budget(state, quotes, timestamp), scanGap=False, fastStopCheck=True,
                   errors=errors, candidates=[], checkedSymbols=list(quotes), rankingSymbols=[],
                   status="partial" if errors else "ok")
    state["lastSummary"] = summary
    return dict(summary=summary, evidence=list(quotes.values()), events=new_events)


def parse_instrument(item):
    filters = {x["filterType"]: x for x in item["filters"]}
    lot, market, price, minimum = (filters[k] for k in ("LOT_SIZE", "MARKET_LOT_SIZE", "PRICE_FILTER", "MIN_NOTIONAL"))
    steps = [number(x["stepSize"]) for x in (lot, market) if number(x["stepSize"]) > 0]
    if not steps or any(abs(max(steps) / x - round(max(steps) / x)) > 1e-8 for x in steps):
        raise ValueError("Incompatible quantity steps")
    result = dict(step=max(steps), minQty=max(number(x["minQty"]) for x in (lot, market)),
                  maxQty=min(number(x["maxQty"]) for x in (lot, market)), tick=number(price["tickSize"]),
                  minNotional=number(minimum["notional"]))
    if any(v <= 0 for v in result.values()) or result["maxQty"] < result["minQty"]:
        raise ValueError("Invalid instrument filters")
    return result


def ema(values, length):
    value = sum(values[:length]) / length
    for x in values[length:]:
        value += 2 / (length + 1) * (x - value)
    return value


def atr(bars, length=14):
    ranges = [max(b["high"] - b["low"], abs(b["high"] - a["close"]), abs(b["low"] - a["close"]))
              for a, b in zip(bars, bars[1:])]
    value = sum(ranges[:length]) / length
    for x in ranges[length:]:
        value = (value * (length - 1) + x) / length
    return value


def closed_candles(raw, timestamp, interval):
    if not isinstance(raw, list):
        raise ValueError("Missing candles")
    bars = []
    for b in raw:
        if number(b[6]) >= timestamp:
            continue
        bar = dict(zip(BAR_FIELDS, [number(b[i]) for i in (0, 6, 1, 2, 3, 4, 5)]))
        if (min(bar[k] for k in ("open", "high", "low", "close")) <= 0 or bar["volume"] < 0
                or bar["low"] > min(bar["open"], bar["close"]) or bar["high"] < max(bar["open"], bar["close"])
                or bar["closeTime"] - bar["openTime"] != interval - 1
                or (bars and bar["openTime"] - bars[-1]["openTime"] != interval)):
            raise ValueError("Invalid or discontinuous candles")
        bars.append(bar)
    if len(bars) < 60 or timestamp - bars[-1]["closeTime"] > interval + 60000:
        raise ValueError("Insufficient or stale closed candles")
    return bars


def valid_symbol(symbol):
    return isinstance(symbol, str) and symbol.endswith("USDT") and all(c.isalnum() or c == "_" for c in symbol)


class BinancePublic:
    """Only GET requests to explicitly allowlisted public market-data endpoints."""

    ENDPOINTS = {"time", "exchangeInfo", "ticker/24hr", "ticker/bookTicker", "premiumIndex", "klines", "fundingRate"}

    def __init__(self, clock=now_ms, fetch=None):
        self.clock = clock
        self.fetch = fetch or self.http_get
        self.limits = RequestLimits(clock)
        self.stopped = lambda: False
        self.pool = ThreadPoolExecutor(max_workers=7)

    def close(self):
        self.pool.shutdown(wait=True)

    def http_get(self, endpoint, params):
        if endpoint not in self.ENDPOINTS:
            raise ValueError("Non-public endpoint forbidden")
        if self.stopped():
            raise RuntimeError("Worker stopping")
        self.limits.check()
        url = "https://fapi.binance.com/fapi/v1/" + endpoint
        if params:
            url += "?" + urlencode(params)
        request = Request(url, headers={"User-Agent": "BIAN-V82-Paper/1.0"}, method="GET")
        try:
            with urlopen(request, timeout=8) as response:
                headers = dict(response.headers.items())
                self.limits.observe(headers)
                raw = response.read(8 * 1024 * 1024 + 1)
        except HTTPError as exc:
            self.limits.observe(exc.headers or {}, exc.code)
            exc.close()
            raise
        except (URLError, TimeoutError, OSError):
            self.limits.observe({}, 503)
            raise
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Oversized market response")
        data = json.loads(raw)
        if endpoint == "exchangeInfo":
            self.limits.observe(headers, data=data)
        if isinstance(data, dict) and (data.get("success") is False or ("code" in data and str(data["code"]) not in ("0", "000000"))):
            raise ValueError("Binance rejected market request: " + str(data.get("msg", data.get("code"))))
        return data

    def bundle(self, requests):
        futures = {key: self.pool.submit(self.fetch, endpoint, params) for key, (endpoint, params) in requests.items()}
        result, error = {}, None
        for key, future in futures.items():
            try:
                result[key] = future.result()
            except Exception as exc:
                error = error or exc
        if error:
            raise error
        return result

    def universe(self):
        raw = self.bundle(dict(time=("time", {}), exchange=("exchangeInfo", {}), tickers=("ticker/24hr", {})))
        timestamp = number(raw["time"]["serverTime"])
        if abs(self.clock() - timestamp) > 120000:
            raise ValueError("Stale ranking clock")
        contracts = {x["symbol"]: x for x in raw["exchange"]["symbols"]
                     if x.get("status") == "TRADING" and x.get("contractType") == "PERPETUAL"
                     and x.get("quoteAsset") == "USDT" and x.get("marginAsset") == "USDT"
                     and x.get("underlyingType") == "COIN" and valid_symbol(x.get("symbol"))}
        rows = []
        for x in raw["tickers"]:
            if x.get("symbol") not in contracts:
                continue
            try:
                row = dict(symbol=x["symbol"], changePct=number(x["priceChangePercent"]), last=number(x["lastPrice"]),
                           quoteVolume=number(x["quoteVolume"]), closeTime=number(x["closeTime"]))
                if row["last"] > 0 and row["quoteVolume"] > 0 and abs(timestamp - row["closeTime"]) <= 120000:
                    rows.append(row)
            except (ValueError, KeyError):
                continue
        rank_size = RULES["rankSize"]
        gainers = sorted((r for r in rows if r["changePct"] > 0), key=lambda r: (-r["changePct"], r["symbol"]))[:rank_size]
        losers = sorted((r for r in rows if r["changePct"] < 0), key=lambda r: (r["changePct"], r["symbol"]))[:rank_size]
        members = gainers + losers
        seen = {r["symbol"] for r in members}
        vol_size = int(RULES.get("rankVolumeSize") or 0)
        min_abs = float(RULES.get("rankVolumeMinAbsChangePct") or 0)
        if vol_size > 0:
            added = 0
            for row in sorted(rows, key=lambda r: (-r["quoteVolume"], r["symbol"])):
                if row["symbol"] in seen or abs(row["changePct"]) < min_abs:
                    continue
                members.append(row)
                seen.add(row["symbol"])
                added += 1
                if added >= vol_size:
                    break
        if not members:
            raise ValueError("No fresh eligible contracts in rankings")
        return dict(time=timestamp, members=members, contracts=contracts)

    def fast_quote(self, symbol, instrument):
        if not valid_symbol(symbol):
            raise ValueError("Invalid symbol")
        raw = self.bundle(dict(time=("time", {}), book=("ticker/bookTicker", dict(symbol=symbol)),
                               premium=("premiumIndex", dict(symbol=symbol))))
        timestamp = number(raw["time"]["serverTime"])
        source_times = {name: number(raw[name]["time"]) for name in ("book", "premium")}
        if any(raw[name]["symbol"] != symbol for name in ("book", "premium")):
            raise ValueError("Unexpected instrument in response")
        q = dict(symbol=symbol, time=timestamp, bid=number(raw["book"]["bidPrice"]), ask=number(raw["book"]["askPrice"]),
                 mark=number(raw["premium"]["markPrice"]), sourceTimes=source_times, funding=[])
        validate_quote(q, symbol, self.clock())
        q["spread"] = (q["ask"] - q["bid"]) / q["mark"]
        return q

    def quote(self, symbol, instrument, position=None):
        if not valid_symbol(symbol):
            raise ValueError("Invalid symbol")
        requests = dict(time=("time", {}), book=("ticker/bookTicker", dict(symbol=symbol)),
                        premium=("premiumIndex", dict(symbol=symbol)),
                        five=("klines", dict(symbol=symbol, interval="5m", limit=100)),
                        fifteen=("klines", dict(symbol=symbol, interval="15m", limit=100)),
                        one_hour=("klines", dict(symbol=symbol, interval="1h", limit=100)))
        if position:
            requests["funding"] = ("fundingRate", dict(symbol=symbol, startTime=int(position["lastFundingTime"] + 1), limit=1000))
        raw = self.bundle(requests)
        timestamp = number(raw["time"]["serverTime"])
        source_times = {name: number(raw[name]["time"]) for name in ("book", "premium")}
        if any(raw[name]["symbol"] != symbol for name in ("book", "premium")):
            raise ValueError("Unexpected instrument in response")
        q = dict(symbol=symbol, time=timestamp, bid=number(raw["book"]["bidPrice"]), ask=number(raw["book"]["askPrice"]),
                 mark=number(raw["premium"]["markPrice"]), fundingRate=number(raw["premium"]["lastFundingRate"]),
                 sourceTimes=source_times, funding=raw.get("funding", []))
        validate_quote(q, symbol, self.clock())
        if position and (not isinstance(q["funding"], list) or len(q["funding"]) >= 1000):
            raise ValueError("Missing or potentially truncated funding history")
        five = closed_candles(raw["five"], timestamp, BAR)
        fifteen = closed_candles(raw["fifteen"], timestamp, 3 * BAR)
        one_hour = closed_candles(raw["one_hour"], timestamp, HOUR_BAR)
        c5, c15, c1h = [b["close"] for b in five], [b["close"] for b in fifteen], [b["close"] for b in one_hour]
        mean_volume = sum(b["volume"] for b in five[-13:-1]) / 12
        if mean_volume <= 0:
            raise ValueError("No baseline trading volume")
        lookback = RULES["breakoutBars"]
        q.update(spread=(q["ask"] - q["bid"]) / q["mark"], candle=five[-1], atr=atr(five), ema5=ema(c5, 20),
                 ema15fast=ema(c15, 20), ema15slow=ema(c15, 50), close15=c15[-1],
                 ema1hfast=ema(c1h, 20), ema1hslow=ema(c1h, 50), close1h=c1h[-1],
                 pullback=dict(candle=five[-2], priorCandle=five[-3], ema=ema(c5[:-1], 20)),
                 priorHigh=max(b["high"] for b in five[-lookback - 1:-1]),
                 priorLow=min(b["low"] for b in five[-lookback - 1:-1]),
                 volumeRatio=five[-1]["volume"] / mean_volume)
        return q


def json_text(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def print_trade_events(events, snapshot=None, initial_balance=None, output_format="table"):
    if not events:
        return
    if output_format == "json":
        for event in events:
            payload = event if snapshot is None else dict(event=event, accountSnapshot=snapshot)
            print(json_text(payload), flush=True)
    else:
        parts = [terminal_view.format_events(events)]
        if snapshot is not None:
            parts.append(terminal_view.format_snapshot(snapshot, initial_balance))
        print("\n\n".join(parts), flush=True)


def saved_status_snapshot(state, checked_at):
    """Historical valuation for display only; never used by order/risk decisions."""
    summary = state.get("lastSummary") or {}
    saved_at = summary.get("time")
    if not finite(saved_at) or saved_at > checked_at or summary.get("balance") != state["balance"]:
        return None
    saved_positions = summary.get("positions")
    if not isinstance(saved_positions, list):
        return None
    by_symbol = {p.get("symbol"): p for p in saved_positions}
    keys = ("symbol", "side", "qty", "entry", "stop", "leverage", "openedAt")
    if (len(by_symbol) != len(saved_positions) or set(by_symbol) != set(state["positions"])
            or any(any(by_symbol[symbol].get(k) != p.get(k) for k in keys)
                   for symbol, p in state["positions"].items())):
        return None
    quotes = {}
    for symbol, p in state["positions"].items():
        q = state["lastQuotes"].get(symbol, {})
        sources = q.get("sourceTimes", {})
        if (finite(q.get("time")) and p["openedAt"] <= q["time"] <= saved_at
                and isinstance(sources, dict) and all(finite(t) for t in sources.values())):
            quotes[symbol] = q
    # Use the original scan time, not a relaxed freshness limit. Missing quotes stay unknown.
    saved = totals(state, quotes, saved_at)
    fresh = {p["symbol"]: p for p in totals(state, quotes, checked_at)["positions"]}
    for p in saved["positions"]:
        q = quotes.get(p["symbol"], {})
        valid_saved = p["floatingPnl"] is not None
        p["quoteStatus"] = ("FRESH" if fresh[p["symbol"]]["floatingPnl"] is not None else "STALE") if valid_saved else "MISSING_OR_INVALID"
        oldest = min([q["time"], *q.get("sourceTimes", {}).values()]) if valid_saved else None
        p["quoteAgeSeconds"] = max(0, (checked_at - oldest) / 1000) if oldest is not None else None
    return dict(time=saved_at, checkedAt=checked_at, snapshotAgeSeconds=(checked_at - saved_at) / 1000,
                valuationBasis="SAVED_QUOTES_AT_SCAN_COMPLETION", balance=state["balance"], **saved)


def save_json(path, value):
    payload = json_text(value) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=".v82-" + path.name + "-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def file_lock(path, blocking=False):
    # Keep the lock inode: unlinking a lock permits two independent writers.
    with open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def load_state(root):
    with open(root / "state.json", encoding="utf-8") as handle:
        state = json.load(handle)
    validate_state(state)
    return state


def archive_path(root, name):
    if (not isinstance(name, str) or len(name) != 44 or not name.startswith("events-")
            or not name.endswith(".json") or any(c not in "0123456789abcdef" for c in name[7:-5])):
        raise ValueError("Invalid event archive name")
    return root / "event-history" / name


def clean_event_orphans(root, state):
    directory = root / "event-history"
    keep = {item["name"] for item in state.get("eventArchives", [])}
    for path in directory.glob("events-*.json"):
        archive_path(root, path.name)
        if path.name not in keep:
            path.unlink()
    for path in directory.glob(".v82-*.tmp"):
        path.unlink()


def commit_state(root, state):
    """Publish immutable archive files via the same atomic account-state commit."""
    with file_lock(root / ".history.lock", blocking=True):
        manifest = list(state.get("eventArchives", []))
        count = max(0, (len(state["events"]) - EVENT_BATCH) // EVENT_BATCH * EVENT_BATCH)
        batches = []
        for start in range(0, count, EVENT_BATCH):
            events = state["events"][start:start + EVENT_BATCH]
            item = dict(name="events-" + uuid.uuid4().hex + ".json", count=len(events))
            manifest.append(item)
            batches.append((item, events))
        if count:
            directory = root / "event-history"
            directory.mkdir(exist_ok=True, mode=0o700)
            retained = manifest[-EVENT_ARCHIVES:]
            names = {item["name"] for item in retained}
            for item, events in batches:
                if item["name"] not in names:
                    continue
                payload = dict(accountId=state["accountId"], events=events)
                if len(json_text(payload).encode("utf-8")) + 1 > EVENT_ARCHIVE_BYTES:
                    raise ValueError("Event archive exceeds size limit; account not committed")
                save_json(archive_path(root, item["name"]), payload)
            state["eventArchives"] = retained
            state["eventHistoryDropped"] = state.get("eventHistoryDropped", 0) + sum(
                item["count"] for item in manifest[:-EVENT_ARCHIVES])
            state["events"] = state["events"][count:]
        save_json(root / "state.json", state)
        # Cleanup only after publication. Unreferenced files from interrupted commits
        # are invisible to readers and can be removed on the next worker start.
        clean_event_orphans(root, state)


def read_event_snapshot(root, state=None):
    """Read one history manifest; supplied state is owned by the locked writer."""
    with file_lock(root / ".history.lock", blocking=True):
        if state is None:
            state = load_state(root)
        events = []
        for item in state.get("eventArchives", []):
            with open(archive_path(root, item["name"]), encoding="utf-8") as handle:
                saved = json.load(handle)
            if saved.get("accountId") != state["accountId"] or len(saved["events"]) != item["count"]:
                raise ValueError("Event archive does not match account")
            events.extend(saved["events"])
        events.extend(state["events"])
        return state, events, state.get("eventHistoryDropped", 0)


def read_events(root, state=None):
    _, events, dropped = read_event_snapshot(root, state)
    return events, dropped


def append_scan(root, result):
    payload = (json_text(result) + "\n").encode("utf-8")
    if len(payload) > SCAN_LOG_BYTES:
        raise ValueError("Scan log record exceeds size limit")
    path = root / "scans.jsonl"
    if path.exists() and path.stat().st_size + len(payload) > SCAN_LOG_BYTES:
        for index in range(SCAN_LOG_BACKUPS, 0, -1):
            source = path if index == 1 else root / ("scans.jsonl.%d" % (index - 1))
            if source.exists():
                os.replace(source, root / ("scans.jsonl.%d" % index))
    with open(path, "ab") as handle:
        handle.write(payload)


def check_storage(root):
    free = shutil.disk_usage(root).free
    if free < MIN_FREE_BYTES:
        raise StorageFull("Low disk space (%d bytes free); paused without liquidating. Free space before restarting." % free)
    return free


def init_account(root, timestamp=None):
    # Existing directories, including every JS account, are never initialized over.
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    state = new_state(now_ms() if timestamp is None else timestamp)
    save_json(root / "state.json", state)
    return state


def lock_busy(root):
    try:
        with file_lock(root / ".writer.lock"):
            return False
    except (BlockingIOError, PermissionError):
        return True


def request_pause(root, timeout=90):
    load_state(root)
    with file_lock(root / ".control.lock", blocking=True):
        save_json(root / "pause-request.json", dict(requestedAt=now_ms()))
    end = time.monotonic() + timeout
    while True:
        try:
            with file_lock(root / ".writer.lock"):
                state = load_state(root)
                state.update(runStatus="PAUSED", pausedAt=now_ms(), pauseReason="USER_REQUESTED_PAUSE_NO_LIQUIDATION")
                save_json(root / "state.json", state)
                return state
        except (BlockingIOError, PermissionError):
            if time.monotonic() >= end:
                raise TimeoutError("Pause requested but worker has not confirmed exit; inspect status")
            time.sleep(0.2)


def run_account(root, once=False, collector_factory=BinancePublic, output_format="table", feishu_config=None):
    load_state(root)
    stop = threading.Event()
    previous_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[sig] = signal.signal(sig, lambda *_: stop.set())
    collector, notifier = None, None
    try:
        with file_lock(root / ".writer.lock"):
            state = load_state(root)
            with file_lock(root / ".history.lock", blocking=True):
                clean_event_orphans(root, state)
            for temporary in root.glob(".v82-state.json-*.tmp"):
                temporary.unlink()
            check_storage(root)
            commit_state(root, state)
            with file_lock(root / ".control.lock", blocking=True):
                request = root / "pause-request.json"
                if request.exists():
                    request.unlink()
                # Explicit run starts/resumes only this independent account.
                state.update(runStatus="RUNNING", resumedAt=now_ms(), workerPid=os.getpid())
                save_json(root / "state.json", state)
            def stopped():
                return stop.is_set() or request.exists()
            ws_stream = None
            try:
                notifier = feishu_notify.FeishuNotifier(root, state["accountId"], save_json, feishu_config,
                                                       history_reader=lambda current: read_events(root, current))
                notifier.start()
                collector = collector_factory()
                ws_alert = threading.Event()
                if isinstance(collector, BinancePublic):
                    collector.stopped = stopped
                    collector.limits.restore(state.get("runtime", {}).get("api", {}))
                    if RULES.get("wsStopWatch"):
                        ws_stream = binance_ws.BinancePublicStream(alert_event=ws_alert)
                        ws_stream.start()

                def sync_ws_targets():
                    if ws_stream is not None:
                        ws_stream.set_positions({sym: (p["side"], p["stop"]) for sym, p in state["positions"].items()})

                def publish_cycle(next_state, result, started_tick, free_bytes):
                    nonlocal state
                    next_state["runtime"] = dict(scanDurationSeconds=round(time.monotonic() - started_tick, 3),
                                                 completedAt=now_ms(), freeDiskBytes=free_bytes)
                    if isinstance(collector, BinancePublic):
                        next_state["runtime"]["api"] = collector.limits.snapshot()
                    notifier.stage(next_state, result)
                    next_state["runtime"]["feishuEnabled"] = notifier.enabled
                    next_state["runtime"]["feishuLocalError"] = notifier.last_log
                    commit_state(root, next_state)
                    state = next_state
                    sync_ws_targets()
                    notifier.wake.set()
                    # Only committed events are printed. Archives are referenced by state.json.
                    snapshot = {k: result["summary"][k] for k in
                                ("time", "localTime", "balance", "equity", "positions", "floatingPnl", "margin", "reservedRisk")
                                if k in result["summary"]}
                    print_trade_events(result["events"], snapshot, state["initialBalance"], output_format)
                    append_scan(root, result)
                    if result["summary"]["errors"]:
                        errors, timestamp_ms = result["summary"]["errors"], now_ms()
                        message = (json_text(dict(time=timestamp_ms, errors=errors)) if output_format == "json"
                                   else terminal_view.format_errors(errors, timestamp_ms))
                        print(message, file=sys.stderr, flush=True)

                sync_ws_targets()
                while not stopped():
                    tick = time.monotonic()
                    free = check_storage(root)
                    next_state = copy.deepcopy(state)
                    result = scan(next_state, collector, stopped=stopped)
                    publish_cycle(next_state, result, tick, free)
                    if once:
                        break
                    deadline = tick + 60
                    fast_interval = RULES.get("fastStopCheckSec", 0)
                    next_fast = time.monotonic() + fast_interval if fast_interval > 0 else deadline
                    last_ws_check = 0.0
                    while not stopped() and time.monotonic() < deadline:
                        now_mono = time.monotonic()
                        ws_triggered = (ws_stream is not None and ws_alert.is_set()
                                        and state["positions"] and now_mono - last_ws_check >= 1.0)
                        rest_due = (fast_interval > 0 and state["positions"] and hasattr(collector, "fast_quote")
                                    and now_mono >= next_fast and deadline - now_mono >= 3)
                        if ws_triggered or rest_due:
                            if ws_triggered:
                                ws_alert.clear()
                                last_ws_check = now_mono
                            fast_tick = time.monotonic()
                            fast_free = check_storage(root)
                            fast_state = copy.deepcopy(state)
                            ws_snap = ws_stream.snapshot() if ws_stream is not None else None
                            fast_result = fast_stop_scan(fast_state, collector, stopped=stopped, ws_quotes=ws_snap)
                            if fast_result is not None:
                                publish_cycle(fast_state, fast_result, fast_tick, fast_free)
                            if rest_due:
                                next_fast = time.monotonic() + fast_interval
                            continue
                        wait_until = min(deadline, next_fast) if (fast_interval > 0 and state["positions"] and hasattr(collector, "fast_quote")) else deadline
                        step = min(0.25, max(0, wait_until - time.monotonic()))
                        if ws_stream is not None and state["positions"]:
                            ws_alert.wait(step)
                        else:
                            stop.wait(step)
                    # Overruns skip missed intervals; never overlap or replay checks.
            finally:
                if ws_stream:
                    ws_stream.close()
                if notifier:
                    notifier.close()
                # A replace may succeed before directory fsync or log output fails.
                # Reload the published version rather than overwrite it with an old cycle.
                state = load_state(root)
                state.update(runStatus="PAUSED", pausedAt=now_ms(), pauseReason="WORKER_EXIT_NO_LIQUIDATION")
                if isinstance(collector, BinancePublic):
                    state.setdefault("runtime", {})["api"] = collector.limits.snapshot()
                state.pop("workerPid", None)
                save_json(root / "state.json", state)
    finally:
        if collector:
            collector.close()
        for sig, previous in previous_handlers.items():
            signal.signal(sig, previous)


def main(argv=None):
    parser = argparse.ArgumentParser(description="V8.9 PAPER_ONLY strategy. No real orders, no automatic start.")
    parser.add_argument("command", choices=("init", "status", "run", "pause", "events", "notify-test"))
    parser.add_argument("--data-dir", type=Path, required=True, help="Dedicated NEW Python account directory; never the JS account")
    parser.add_argument("--once", action="store_true", help="With run: explicitly execute one scan, then pause")
    parser.add_argument("--format", choices=("table", "json"), default="table", help="Terminal tables by default; json keeps machine-readable output")
    parser.add_argument("--feishu-config", type=Path, help="Optional private webhook JSON; otherwise use FEISHU_CONFIG")
    args = parser.parse_args(argv)
    root = args.data_dir.expanduser().resolve()
    if args.once and args.command != "run":
        parser.error("--once is valid only with run")
    try:
        if args.command == "init":
            state = init_account(root)
            payload = dict(accountId=state["accountId"], status="PAUSED", balance=state["balance"], dataDir=str(root))
            print(json_text(payload) if args.format == "json" else terminal_view.format_receipt(payload))
        elif args.command == "run":
            run_account(root, args.once, output_format=args.format, feishu_config=args.feishu_config)
        elif args.command == "notify-test":
            config = feishu_notify.load_config(args.feishu_config)
            if config is None:
                raise ValueError("Feishu webhook is not configured")
            state, events, dropped = read_event_snapshot(root)
            timestamp = now_ms()
            snapshot = saved_status_snapshot(state, timestamp) or dict(time=timestamp, balance=state["balance"],
                                                                      **totals(state, state["lastQuotes"], timestamp))
            event = dict(id=str(uuid.uuid4()), type="TEST", time=timestamp, accountId=state["accountId"],
                         portfolioVersion=state["portfolioVersion"])
            client = feishu_notify.FeishuClient(config)
            history = feishu_card.closing_history(events, state["accountId"], timestamp, bool(dropped))
            for index, part in enumerate(feishu_card.format_cards(event, snapshot, state["initialBalance"], history)):
                if index:
                    time.sleep(1.1)
                client.send(part)
            print("Feishu test message accepted; no trade executed and no account data changed.")
        elif args.command == "pause":
            state = request_pause(root)
            payload = dict(status="PAUSED", positionCount=len(state["positions"]), liquidated=False)
            print(json_text(payload) if args.format == "json" else terminal_view.format_receipt(payload))
        elif args.command == "events":
            events, dropped = read_events(root)
            if dropped:
                print("History retention: %d older events expired; account balances are unchanged." % dropped, file=sys.stderr)
            if not events and args.format == "table":
                print(terminal_view.format_events(events))
            else:
                print_trade_events(events, output_format=args.format)
        else:
            state = load_state(root)
            active = lock_busy(root)
            checked_at = now_ms()
            payload = dict(accountId=state["accountId"], savedRunStatus=state["runStatus"], workerActive=active,
                           balance=state["balance"], lastScanAt=state["lastScanAt"],
                           pauseRequested=(root / "pause-request.json").exists(),
                           runtime=state.get("runtime"), eventHistoryDropped=state.get("eventHistoryDropped", 0),
                           feishu=feishu_notify.delivery_status(root, state),
                           quoteNotice="Saved quotes only; missing/stale valuation is null, not zero",
                           checkedAt=checked_at, savedSnapshot=saved_status_snapshot(state, checked_at),
                           **totals(state, state["lastQuotes"], checked_at))
            print(json_text(payload) if args.format == "json" else terminal_view.format_status(payload, state["initialBalance"]))
    except Exception as exc:
        print("ERROR: " + str(exc), file=sys.stderr)
        return 78 if isinstance(exc, StorageFull) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
