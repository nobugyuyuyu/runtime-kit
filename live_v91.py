#!/usr/bin/env python3
"""V9.1 LIVE Binance USD-M Futures runner (1h-triggered 10d/5d Donchian + 4h ATR).

Strictly separate from PAPER_ONLY strategy_v82.py:
- Requires explicit --i-understand-real-money flag AND private credential file.
- Enforces One-way position mode, ISOLATED margin, leverage <= 10x, and a hard
  max_capital USD cap (default 500 U) on position sizing.
- Places an exchange-side MARK_PRICE STOP_MARKET order immediately after every
  market fill; if stop placement fails, immediately emergency-closes the position.
- Never touches pre-existing or manually opened positions on Binance.
- Supports `preflight` (signed read-only check) and `run --dry-run` before live use.
"""

import argparse
import copy
import json
import math
import os
import signal
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import binance_live as bl
import feishu_notify
import strategy_v82 as v

LIVE_SCHEMA = "bian-live-v91-1"
LIVE_VERSION = "V9.1-live"
LIVE_MODE = "LIVE_REAL_MONEY"


def new_live_state(timestamp, max_capital=500.0, initial_balance=None):
    if max_capital is not None and (not v.finite(max_capital) or max_capital <= 0):
        raise ValueError("max_capital must be positive or None")
    init_bal = float(initial_balance if initial_balance is not None else (max_capital if max_capital is not None else 500.0))
    if not v.finite(init_bal) or init_bal <= 0:
        raise ValueError("initial_balance must be positive")
    return dict(
        schema=LIVE_SCHEMA,
        mode=LIVE_MODE,
        accountId="live-v91-" + str(uuid.uuid4()),
        portfolioVersion=LIVE_VERSION,
        portfolioRules=copy.deepcopy(v.RULES),
        exitVariant=v.EXIT_VARIANT,
        maxCapital=None if max_capital is None else float(max_capital),
        initialBalance=init_bal,
        balance=init_bal,
        startedAt=timestamp,
        strategyV7EnabledAt=timestamp,
        runStatus="PAUSED",
        positions={},
        ignoredSymbols=[],
        markets={},
        events=[],
        exitHistories={},
        lossStreak=0,
        cooldownUntil=0,
        daily=None,
        pendingDailyLiquidation=False,
        lastScanAt=None,
        lastQuotes={},
        lastSummary=None,
    )


def validate_live_state(state):
    if (state.get("schema") != LIVE_SCHEMA or state.get("mode") != LIVE_MODE
            or state.get("portfolioVersion") != LIVE_VERSION
            or state.get("portfolioRules") != v.RULES
            or state.get("exitVariant") != v.EXIT_VARIANT):
        raise ValueError("Not this V9.1 LIVE ledger; refusing conversion or changed rules")
    mc = state.get("maxCapital")
    if mc is not None and (not v.finite(mc) or mc <= 0):
        raise ValueError("Invalid maxCapital")
    if state.get("runStatus") not in ("PAUSED", "RUNNING"):
        raise ValueError("Invalid runStatus")


def load_live_state(root):
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    validate_live_state(state)
    return state


def init_live_account(root, max_capital=500.0, timestamp=None):
    root.mkdir(parents=True, exist_ok=True)
    path = root / "state.json"
    if path.exists():
        raise FileExistsError(f"Live account already exists at {path}")
    state = new_live_state(v.now_ms() if timestamp is None else timestamp, max_capital=max_capital)
    v.save_json(path, state)
    return state


def effective_capital(state, wallet_balance, equity):
    """Size capital by min(wallet_balance, equity), optionally capped by state['maxCapital']."""
    vals = [x for x in (wallet_balance, equity, state.get("maxCapital")) if v.finite(x)]
    return max(0.0, min(vals)) if vals else 0.0


def _exchange_stop_exists(symbol, open_orders, open_algos, expected_stop_id=None):
    for o in open_orders:
        if o.get("symbol") == symbol and o.get("type") == "STOP_MARKET":
            if expected_stop_id is None or str(o.get("orderId")) == str(expected_stop_id):
                return dict(kind="ORDER", orderId=str(o["orderId"]), stopPrice=float(o.get("stopPrice") or 0))
    for ao in open_algos:
        if ao.get("symbol") == symbol and ao.get("orderType", ao.get("type")) == "STOP_MARKET":
            aid = ao.get("algoId") or ao.get("orderId")
            if expected_stop_id is None or str(aid) == str(expected_stop_id):
                return dict(kind="ALGO", orderId=str(aid), stopPrice=float(ao.get("triggerPrice") or 0))
    return None


def _realized_pnl_since(client, symbol, start_time_ms):
    try:
        trades = client.get_user_trades(symbol, start_time=start_time_ms, limit=50)
    except Exception:
        return None, None
    if not trades:
        return None, None
    realized = sum(float(t.get("realizedPnl") or 0) - float(t.get("commission") or 0) for t in trades)
    last_px = float(trades[-1].get("price") or 0) or None
    return realized, last_px


def _place_stop_with_retry(client, symbol, side, stop_price, tick, attempts=3):
    last_err = None
    for idx in range(attempts):
        try:
            cid = f"v91stp-{symbol[:8]}-{int(time.time() * 1000) % 100000000}-{idx}"
            return client.place_stop_market(symbol, side, stop_price, tick, client_order_id=cid)
        except Exception as exc:
            last_err = exc
            time.sleep(0.3 * (idx + 1))
    raise last_err


def _emergency_close(client, symbol, pos_side, qty, step):
    close_side = "SELL" if pos_side == "LONG" else "BUY"
    for idx in range(3):
        try:
            return client.place_market_order(symbol, close_side, qty, step, reduce_only=True)
        except Exception:
            if idx == 2:
                raise
            time.sleep(0.3 * (idx + 1))


def reconcile_with_exchange(state, client, clock=v.now_ms, dry_run=False):
    """Sync bot-managed positions against real Binance account state.

    - Detects manual positions (not opened by bot) and records them as ignored.
    - Detects bot positions already closed on Binance (e.g. STOP_MARKET filled),
      cleans up leftover stop orders, and records a CLOSE event.
    - Self-heals any bot position missing its protective STOP_MARKET order.
    """
    acct = client.get_account()
    wallet_balance = float(acct.get("totalWalletBalance") or 0)
    margin_balance = float(acct.get("totalMarginBalance") or wallet_balance)
    ex_positions = client.get_positions()
    open_orders = client.get_open_orders()
    open_algos = client.get_open_algo_orders()

    state["balance"] = wallet_balance
    ignored = set(state.get("ignoredSymbols") or [])
    for sym in ex_positions:
        if sym not in state["positions"]:
            ignored.add(sym)
    # Remove from ignored once manually closed on exchange.
    ignored = {sym for sym in ignored if sym in ex_positions}
    state["ignoredSymbols"] = sorted(ignored)

    reconciled_events = []
    errors = []

    for sym in list(state["positions"]):
        p = state["positions"][sym]
        ex_p = ex_positions.get(sym)
        ex_amt = float(ex_p.get("positionAmt") or 0) if ex_p else 0.0
        if abs(ex_amt) <= 0:
            # Closed on exchange (likely exchange STOP_MARKET filled).
            if not dry_run:
                try:
                    client.cancel_all_symbol_stops(sym)
                except Exception as exc:
                    errors.append(dict(symbol=sym, time=clock(), message=f"cleanup_stop_failed: {exc}"))
            realized, exit_px = _realized_pnl_since(client, sym, int(p["openedAt"]))
            now = clock()
            ev = dict(
                id=str(uuid.uuid4()),
                accountId=state["accountId"],
                mode=LIVE_MODE,
                portfolioVersion=LIVE_VERSION,
                exitVariant=v.EXIT_VARIANT,
                type="CLOSE",
                time=now,
                localTime=v.local_time(now),
                symbol=sym,
                balance=wallet_balance,
                equity=margin_balance,
                side=p["side"],
                entryType=p["entryType"],
                entry=p["entry"],
                price=exit_px or p["stop"],
                qty=p["qty"],
                leverage=p["leverage"],
                stop=p["stop"],
                reason="EXCHANGE_STOP_OR_EXTERNAL_CLOSE",
                fee=0.0,
                realizedPnlThisFill=realized if realized is not None else 0.0,
                tradePnlIncludingCosts=realized if realized is not None else 0.0,
                remainingQty=0,
            )
            state["events"].append(ev)
            reconciled_events.append(ev)
            del state["positions"][sym]
            continue

        # Sync live quantity & average entry from exchange truth.
        p["qty"] = abs(ex_amt)
        ex_entry = float(ex_p.get("entryPrice") or 0)
        if ex_entry > 0:
            p["entry"] = ex_entry

        # Self-heal: ensure exchange protective STOP_MARKET is active!
        existing_stop = _exchange_stop_exists(sym, open_orders, open_algos)
        if existing_stop is None and not dry_run:
            try:
                ref = _place_stop_with_retry(client, sym, p["side"], p["stop"], p["instrument"]["tick"])
                p["stopOrder"] = dict(kind=ref["kind"], orderId=ref["orderId"], stopPrice=ref["stopPrice"])
            except Exception as exc:
                errors.append(dict(symbol=sym, time=clock(), message=f"missing_stop_heal_failed: {exc}"))
        elif existing_stop is not None:
            p["stopOrder"] = existing_stop

    return dict(
        walletBalance=wallet_balance,
        marginBalance=margin_balance,
        exchangePositions=ex_positions,
        reconciledEvents=reconciled_events,
        errors=errors,
    )


def _live_daily_guard(state, margin_balance, timestamp):
    today = v.local_time(timestamp)[:10]
    daily = state.get("daily")
    if daily is None:
        state["daily"] = dict(date=today, startEquity=margin_balance, halted=False)
    elif daily["date"] != today:
        pending = bool(state["positions"]) and (state["pendingDailyLiquidation"] or margin_balance <= daily["startEquity"] * (1 - v.RULES["dailyLoss"]))
        state["daily"] = dict(date=today, startEquity=margin_balance, halted=pending)
        state["pendingDailyLiquidation"] = pending
    daily = state["daily"]
    if margin_balance <= daily["startEquity"] * (1 - v.RULES["dailyLoss"]):
        daily["halted"] = True
    if daily["halted"] and state["positions"]:
        state["pendingDailyLiquidation"] = True


def _execute_live_close(state, client, q, quotes, reason, wallet_balance, margin_balance, dry_run=False):
    sym = q["symbol"]
    p = state["positions"][sym]
    close_side = "SELL" if p["side"] == "LONG" else "BUY"
    if dry_run:
        fill_px = v.fill_at(p["side"], q, exiting=True)
        realized = v.direction(p["side"]) * (fill_px - p["entry"]) * p["qty"]
    else:
        resp = client.place_market_order(sym, close_side, p["qty"], p["instrument"]["step"], reduce_only=True)
        client.cancel_all_symbol_stops(sym)
        avg = float(resp.get("avgPrice") or 0)
        fill_px = avg if avg > 0 else v.fill_at(p["side"], q, exiting=True)
        realized, _ = _realized_pnl_since(client, sym, int(p["openedAt"]))
        if realized is None:
            realized = v.direction(p["side"]) * (fill_px - p["entry"]) * p["qty"]
    ev = dict(
        id=str(uuid.uuid4()),
        accountId=state["accountId"],
        mode=LIVE_MODE,
        portfolioVersion=LIVE_VERSION,
        exitVariant=v.EXIT_VARIANT,
        type="CLOSE",
        time=q["time"],
        localTime=v.local_time(q["time"]),
        symbol=sym,
        balance=wallet_balance,
        equity=margin_balance,
        side=p["side"],
        entryType=p["entryType"],
        entry=p["entry"],
        price=fill_px,
        qty=p["qty"],
        leverage=p["leverage"],
        stop=p["stop"],
        reason=reason,
        fee=fill_px * p["qty"] * v.FEE,
        realizedPnlThisFill=realized,
        tradePnlIncludingCosts=realized,
        remainingQty=0,
    )
    state["events"].append(ev)
    del state["positions"][sym]
    return ev


def _execute_live_open(state, client, q, setup, order, wallet_balance, margin_balance, dry_run=False):
    sym = q["symbol"]
    side = setup["side"]
    entry_side = "BUY" if side == "LONG" else "SELL"
    inst = state["markets"][sym]["instrument"]
    d = v.direction(side)

    if dry_run:
        fill_px = order["entry"]
        exec_qty = order["qty"]
        stop_px = order["stop"]
        stop_ref = dict(kind="DRY_RUN", orderId="dry-run-stop", stopPrice=stop_px)
    else:
        # 1) Enforce ISOLATED margin and bounded leverage BEFORE entry.
        client.ensure_isolated_and_leverage(sym, order["leverage"])
        # 2) Submit MARKET entry.
        cid = f"v91opn-{sym[:8]}-{int(q['time']) % 100000000}"
        resp = client.place_market_order(sym, entry_side, order["qty"], inst["step"], reduce_only=False, client_order_id=cid)
        exec_qty = float(resp.get("executedQty") or 0)
        if exec_qty <= 0:
            raise RuntimeError(f"Market entry for {sym} returned zero executedQty")
        avg = float(resp.get("avgPrice") or 0)
        fill_px = avg if avg > 0 else order["entry"]
        # 3) Compute protective stop against REAL fill price and place STOP_MARKET immediately.
        dist = max(v.RULES["stopAtr"] * q["atr"], v.RULES["stopFraction"] * fill_px)
        stop_px = v.round_stop(fill_px - d * dist, side, inst["tick"])
        try:
            stop_ref = _place_stop_with_retry(client, sym, side, stop_px, inst["tick"], attempts=3)
        except Exception as stop_exc:
            # SAFETY FAILSAFE: never leave a real position naked without a stop on Binance!
            try:
                _emergency_close(client, sym, side, exec_qty, inst["step"])
            except Exception as close_exc:
                raise RuntimeError(
                    f"CRITICAL: stop placement failed ({stop_exc}) AND emergency close failed ({close_exc}) for {sym}"
                ) from close_exc
            raise RuntimeError(f"Protective stop failed for {sym} ({stop_exc}); position emergency-closed") from stop_exc

    dist_live = d * (fill_px - stop_px)
    fee = exec_qty * fill_px * v.FEE
    p = dict(
        symbol=sym,
        instrument=copy.deepcopy(inst),
        side=side,
        entryType=setup["entryType"],
        entry=fill_px,
        stop=stop_px,
        stopOrder=dict(kind=stop_ref["kind"], orderId=stop_ref["orderId"], stopPrice=stop_ref["stopPrice"]),
        qty=exec_qty,
        originalQty=exec_qty,
        leverage=order["leverage"],
        initialDistance=dist_live,
        openedAt=q["time"],
        lastFundingTime=q["time"],
        tradeNet=-fee,
        triggerCloseTime=setup["triggerCloseTime"],
    )
    v.initialize_exit(p, q, state["exitHistories"].get(sym))
    state["positions"][sym] = p
    state["markets"][sym]["lastEntryCandle"] = setup["triggerCloseTime"]
    ev = dict(
        id=str(uuid.uuid4()),
        accountId=state["accountId"],
        mode=LIVE_MODE,
        portfolioVersion=LIVE_VERSION,
        exitVariant=v.EXIT_VARIANT,
        type="OPEN",
        time=q["time"],
        localTime=v.local_time(q["time"]),
        symbol=sym,
        balance=wallet_balance,
        equity=margin_balance,
        side=side,
        entryType=setup["entryType"],
        price=fill_px,
        qty=exec_qty,
        leverage=order["leverage"],
        stop=stop_px,
        fee=fee,
        margin=exec_qty * fill_px / order["leverage"],
        plannedRisk=order["plannedRisk"],
        estimatedRiskIncludingCosts=exec_qty * (dist_live + fill_px * (2 * v.FEE + 2 * v.SLIP)),
        triggerCloseTime=setup["triggerCloseTime"],
        reason="CONFIRMED_TREND_PRICE_AND_VOLUME" + ("_DRY_RUN" if dry_run else ""),
    )
    state["events"].append(ev)
    return ev


def _replace_live_stop(state, client, p, q, new_stop, wallet_balance, margin_balance, dry_run=False):
    sym = p["symbol"]
    old_stop = p["stop"]
    old_ref = p.get("stopOrder")
    if dry_run:
        new_ref = dict(kind="DRY_RUN", orderId="dry-run-stop-adj", stopPrice=new_stop)
    else:
        # Prefer placing NEW stop before cancelling old; if Binance rejects with -4130
        # (only one closePosition=true STOP_MARKET allowed per direction), cancel old first
        # and immediately place the new tighter stop.
        try:
            new_ref = _place_stop_with_retry(client, sym, p["side"], new_stop, p["instrument"]["tick"], attempts=1)
            if old_ref and old_ref.get("orderId") != new_ref.get("orderId"):
                try:
                    client.cancel_stop(sym, old_ref)
                except Exception:
                    pass
        except bl.BinanceAPIError as exc:
            if exc.code != -4130:
                raise
            if old_ref:
                client.cancel_stop(sym, old_ref)
            else:
                client.cancel_all_symbol_stops(sym)
            try:
                new_ref = _place_stop_with_retry(client, sym, p["side"], new_stop, p["instrument"]["tick"], attempts=3)
            except Exception:
                # Best-effort restore old stop so position is never left uncovered!
                if old_stop:
                    try:
                        restored = _place_stop_with_retry(client, sym, p["side"], old_stop, p["instrument"]["tick"], attempts=2)
                        p["stopOrder"] = dict(kind=restored["kind"], orderId=restored["orderId"], stopPrice=restored["stopPrice"])
                    except Exception:
                        pass
                raise
    p["stop"] = new_ref["stopPrice"]
    p["stopOrder"] = dict(kind=new_ref["kind"], orderId=new_ref["orderId"], stopPrice=new_ref["stopPrice"])
    p["structureExit"]["stopMoved"] = True
    ev = dict(
        id=str(uuid.uuid4()),
        accountId=state["accountId"],
        mode=LIVE_MODE,
        portfolioVersion=LIVE_VERSION,
        exitVariant=v.EXIT_VARIANT,
        type="STOP_ADJUSTED",
        time=q["time"],
        localTime=v.local_time(q["time"]),
        symbol=sym,
        balance=wallet_balance,
        equity=margin_balance,
        side=p["side"],
        previousStop=old_stop,
        stop=p["stop"],
        qty=p["qty"],
        entry=p["entry"],
        leverage=p["leverage"],
        reason="OBSERVED_EXTREME_MINUS_4ATR_COST_COVERED",
    )
    state["events"].append(ev)
    return ev


def live_scan(state, collector, client, clock=v.now_ms, stopped=lambda: False, dry_run=False):
    """One full live V9.1 scan cycle with exchange reconciliation and real order execution."""
    validate_live_state(state)
    if state["runStatus"] != "RUNNING":
        raise ValueError("Live account is paused")
    started, event_start = clock(), len(state["events"])
    deadline = started + 45000
    scan_gap = bool(state["lastScanAt"] and started - state["lastScanAt"] > v.RULES["gapMs"])
    quotes, rows, errors, failed_held = {}, [], [], set()

    def fail(symbol, err):
        errors.append(dict(symbol=symbol, time=clock(), message=str(err)))

    # 1) Exchange truth reconciliation FIRST.
    recon = reconcile_with_exchange(state, client, clock=clock, dry_run=dry_run)
    wallet_bal = recon["walletBalance"]
    margin_bal = recon["marginBalance"]
    errors.extend(recon["errors"])
    _live_daily_guard(state, margin_bal, clock())

    held_symbols = list(state["positions"])

    def collect_one(symbol):
        m, p = state["markets"][symbol], state["positions"].get(symbol)
        q = collector.quote(symbol, (p or m)["instrument"], None)
        v.validate_quote(q, symbol, clock(), m.get("lastValidCheck"))
        return q

    def batches(symbols, is_held=False):
        with ThreadPoolExecutor(max_workers=6) as pool:
            for offset in range(0, len(symbols), 6):
                if stopped() or (not is_held and clock() > deadline):
                    break
                names = symbols[offset:offset + 6]
                futs = [(name, pool.submit(collect_one, name)) for name in names]
                for name, fut in futs:
                    try:
                        quotes[name] = fut.result()
                    except Exception as exc:
                        fail(name, exc)
                        if is_held:
                            failed_held.add(name)

    batches(held_symbols, True)

    # 2) Manage held positions (daily halt liquidation, 5d Donchian exit, or 4*ATR trailing stop).
    for sym in list(held_symbols):
        if stopped():
            break
        q = quotes.get(sym)
        p = state["positions"].get(sym)
        if not q or not p:
            continue
        try:
            v.validate_quote(q, sym, clock())
            d = v.direction(p["side"])
            if state["pendingDailyLiquidation"]:
                _execute_live_close(state, client, q, quotes, "DAILY_EQUITY_LOSS_LIMIT", wallet_bal, margin_bal, dry_run=dry_run)
                continue
            # 5d 1h Donchian channel exit on closed 1h bar after entry candle
            ch_lvl = q.get("exitLow") if d > 0 else q.get("exitHigh")
            candle = q.get("candle") or {}
            if (v.finite(ch_lvl) and v.finite(candle.get("close")) and v.finite(candle.get("closeTime"))
                    and candle["closeTime"] > p["triggerCloseTime"]
                    and d * (candle["close"] - ch_lvl) < 0):
                _execute_live_close(state, client, q, quotes, "CONFIRMED_1H_DONCHIAN_EXIT", wallet_bal, margin_bal, dry_run=dry_run)
                continue
            # Trailing stop update (atomic replace on Binance!)
            action = v.decide_exit(p, q)
            new_stop = action["protectiveStop"]
            if new_stop is not None and d * (new_stop - p["stop"]) >= p["instrument"]["tick"] * 0.99:
                trigger = v.stop_trigger_price(p, q)
                if d * (trigger - new_stop) <= 0:
                    _execute_live_close(state, client, q, quotes, "OBSERVED_DYNAMIC_PROTECTION_BREACH", wallet_bal, margin_bal, dry_run=dry_run)
                else:
                    _replace_live_stop(state, client, p, q, new_stop, wallet_bal, margin_bal, dry_run=dry_run)
        except Exception as exc:
            failed_held.add(sym)
            fail(sym, exc)

    if not state["positions"]:
        state["pendingDailyLiquidation"] = False

    closed = any(e["type"] == "CLOSE" for e in state["events"][event_start:])
    universe = None
    if not stopped():
        try:
            universe = collector.universe()
        except Exception as exc:
            fail(None, exc)

    ignored_set = set(state.get("ignoredSymbols") or [])
    if universe and not stopped():
        eligible = []
        for row in universe["members"]:
            sym = row["symbol"]
            if sym in ignored_set:
                continue
            state["markets"].setdefault(sym, dict(lastValidCheck=None, lastEntryCandle=None))
            try:
                state["markets"][sym]["instrument"] = v.parse_instrument(universe["contracts"][sym])
                if sym not in failed_held:
                    eligible.append(sym)
            except Exception as exc:
                fail(sym, exc)
        batches([sym for sym in eligible if sym not in quotes])
        for row in universe["members"]:
            sym = row["symbol"]
            q = quotes.get(sym)
            if q is None or sym not in eligible:
                continue
            setup = v.signal_for(state, q, clock(), row.get("changePct"))
            blockers = v.entry_blockers(state, q, setup, quotes, clock(), scan_gap)
            rows.append(dict(row, volumeRatio=q["volumeRatio"], setup=setup, blockers=blockers))

    # 3) Rank and execute new live entries with strict maxCapital cap.
    candidates = sorted(
        (r for r in rows if r["setup"]["side"] and not r["blockers"]),
        key=lambda r: (-(r["setup"].get("priorityScore") if v.finite(r["setup"].get("priorityScore")) else r["volumeRatio"]),
                       -r["quoteVolume"], r["symbol"]),
    )
    if universe and not failed_held and not scan_gap and not closed and not (state["daily"] and state["daily"]["halted"]):
        for cand in candidates:
            if stopped() or clock() > deadline:
                break
            sym = cand["symbol"]
            if sym in ignored_set or sym in state["positions"]:
                continue
            try:
                q = collect_one(sym)
                if stopped() or clock() > deadline:
                    break
                quotes[sym] = q
                setup = v.signal_for(state, q, clock(), cand.get("changePct"))
                blockers = v.entry_blockers(state, q, setup, quotes, clock(), False)
                if any(setup.get(k) != cand["setup"].get(k) for k in ("side", "entryType", "triggerCloseTime")):
                    blockers.append("SIGNAL_CHANGED_ON_REVALIDATION")
                cand["blockers"] = blockers
                if blockers or not setup["side"]:
                    continue
                # Size against min(wallet_bal, equity), optionally capped by maxCapital (None = natural compounding)
                mc = state.get("maxCapital")
                cap_state = copy.deepcopy(state)
                cap_state["balance"] = min(wallet_bal, mc) if v.finite(mc) else wallet_bal
                order = v.size_order(cap_state, q, setup, quotes, clock())
                if order is None:
                    continue
                _execute_live_open(state, client, q, setup, order, wallet_bal, margin_bal, dry_run=dry_run)
            except Exception as exc:
                fail(sym, exc)

    timestamp = clock()
    for sym, q in quotes.items():
        if sym not in failed_held and not stopped():
            state["markets"][sym]["lastValidCheck"] = q["time"]
            if abs(timestamp - q["time"]) <= v.RULES["quoteMs"]:
                v.ingest_bars(state["exitHistories"].setdefault(sym, {}), q)
    if universe and quotes and not stopped():
        state["lastScanAt"] = timestamp
    state["lastQuotes"] = {sym: {k: q[k] for k in ("symbol", "time", "mark", "sourceTimes") if k in q}
                           for sym, q in quotes.items()}
    t = v.totals(state, quotes, timestamp)
    t["equity"] = margin_bal
    summary = dict(
        time=timestamp,
        localTime=v.local_time(timestamp),
        balance=wallet_bal,
        **t,
        budget=v.budget(state, quotes, timestamp),
        scanGap=scan_gap,
        errors=errors,
        candidates=rows,
        checkedSymbols=list(quotes),
        rankingSymbols=[] if not universe else [r["symbol"] for r in universe["members"]],
        ignoredSymbols=state["ignoredSymbols"],
        dryRun=dry_run,
        status="paused" if stopped() else "data_error" if not universe or failed_held else "partial" if errors else "ok",
    )
    state["lastSummary"] = summary
    return dict(summary=summary, evidence=list(quotes.values()), events=state["events"][event_start:])


def preflight(config_path):
    key, secret = bl.load_credentials(config_path)
    client = bl.BinanceLiveClient(key, secret)
    server_time = client.sync_time()
    is_hedge = client.get_position_mode()
    acct = client.get_account()
    positions = client.get_positions()
    open_orders = client.get_open_orders()
    open_algos = client.get_open_algo_orders()
    result = dict(
        ok=not is_hedge and float(acct.get("totalWalletBalance") or 0) > 0,
        serverTime=server_time,
        timeOffsetMs=client.time_offset_ms,
        positionMode="HEDGE_MODE_BLOCKED" if is_hedge else "ONE_WAY_OK",
        totalWalletBalance=float(acct.get("totalWalletBalance") or 0),
        totalMarginBalance=float(acct.get("totalMarginBalance") or 0),
        availableBalance=float(acct.get("availableBalance") or 0),
        canTrade=bool(acct.get("canTrade")),
        openPositionCount=len(positions),
        openPositions=[dict(symbol=s, amt=float(p["positionAmt"]), entry=float(p["entryPrice"]),
                            uPnl=float(p["unRealizedProfit"])) for s, p in positions.items()],
        openOrderCount=len(open_orders) + len(open_algos),
    )
    return result


def run_live(root, config_path, once=False, dry_run=False, feishu_config=None):
    key, secret = bl.load_credentials(config_path)
    client = bl.BinanceLiveClient(key, secret)
    client.sync_time()
    if client.get_position_mode():
        raise RuntimeError("Refusing to run in Hedge Mode. Switch Binance USD-M Futures to One-way Mode first.")
    load_live_state(root)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    collector = None
    notifier = None
    with v.file_lock(root / ".writer.lock"):
        state = load_live_state(root)
        state.update(runStatus="RUNNING", resumedAt=v.now_ms(), workerPid=os.getpid())
        v.save_json(root / "state.json", state)
        try:
            notifier = feishu_notify.FeishuNotifier(
                root, state["accountId"], v.save_json, feishu_config,
                history_reader=lambda current: v.read_events(root, current),
            )
            notifier.start()
            collector = v.BinancePublic()
            collector.stopped = stop.is_set
            while not stop.is_set():
                started = time.monotonic()
                try:
                    next_state = copy.deepcopy(state)
                    result = live_scan(next_state, collector, client, stopped=stop.is_set, dry_run=dry_run)
                    next_state["runtime"] = dict(
                        scanDurationSeconds=round(time.monotonic() - started, 3),
                        completedAt=v.now_ms(),
                        dryRun=dry_run,
                        api=collector.limits.snapshot(),
                    )
                    notifier.stage(next_state, result)
                    next_state["runtime"]["feishuEnabled"] = notifier.enabled
                    next_state["runtime"]["feishuLocalError"] = notifier.last_log
                    v.commit_state(root, next_state)
                    state = next_state
                    notifier.wake.set()
                    v.append_scan(root, result)
                except bl.BinanceAPIError as exc:
                    print(f"LIVE_SCAN_TRANSIENT_ERROR: {exc}", file=sys.stderr, flush=True)
                    if once:
                        raise
                    stop.wait(30.0)
                    continue
                if once:
                    break
                wait = max(1.0, 60.0 - (time.monotonic() - started))
                stop.wait(wait)
        finally:
            if collector is not None:
                collector.close()
            if notifier is not None:
                notifier.close()
            state.update(runStatus="PAUSED", pausedAt=v.now_ms(), pauseReason="STOPPED_LIVE_NO_LIQUIDATION")
            v.save_json(root / "state.json", state)


def main(argv=None):
    parser = argparse.ArgumentParser(description="V9.1 LIVE Binance USD-M Futures runner (REAL MONEY).")
    sub = parser.add_subparsers(dest="command", required=True)

    pf = sub.add_parser("preflight", help="Signed read-only Binance account & safety check.")
    pf.add_argument("--config", type=Path, required=True, help="Restricted JSON file containing api_key and api_secret")

    init_p = sub.add_parser("init", help="Initialize isolated live ledger directory.")
    init_p.add_argument("--data-dir", type=Path, required=True)
    init_p.add_argument("--max-capital", type=float, default=500.0)

    run_p = sub.add_parser("run", help="Run V9.1 live trader (requires --i-understand-real-money).")
    run_p.add_argument("--data-dir", type=Path, required=True)
    run_p.add_argument("--config", type=Path, required=True)
    run_p.add_argument("--feishu-config", type=Path, default=None)
    run_p.add_argument("--dry-run", action="store_true", help="Signed account read + simulated order preview only")
    run_p.add_argument("--once", action="store_true")
    run_p.add_argument("--i-understand-real-money", action="store_true", required=True)

    args = parser.parse_args(argv)
    if args.command == "preflight":
        print(json.dumps(preflight(args.config), indent=2, ensure_ascii=False))
    elif args.command == "init":
        mc = None if (args.max_capital is not None and args.max_capital <= 0) else args.max_capital
        st = init_live_account(args.data_dir, max_capital=mc)
        print(json.dumps(dict(accountId=st["accountId"], maxCapital=st["maxCapital"], dir=str(args.data_dir)), indent=2))
    elif args.command == "run":
        if not args.i_understand_real_money:
            raise SystemExit("Refusing to run without --i-understand-real-money")
        run_live(args.data_dir, args.config, once=args.once, dry_run=args.dry_run, feishu_config=args.feishu_config)


if __name__ == "__main__":
    main()
