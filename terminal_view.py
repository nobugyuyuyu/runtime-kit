"""Read-only Chinese terminal presentation. No trading or persistence imports."""

import datetime as dt
import math
import shutil
import unicodedata
from decimal import Decimal


TIMEZONE = dt.timezone(dt.timedelta(hours=8))
ACTIONS = {"OPEN": "开仓", "PARTIAL_CLOSE": "减仓", "CLOSE": "平仓",
           "STOP_ADJUSTED": "调整止损", "FUNDING": "资金费结算"}
SIDES = {"LONG": "多", "SHORT": "空"}
REASONS = {
    "CONFIRMED_TREND_PRICE_AND_VOLUME": "趋势、价格与成交量确认",
    "CHECK_GAP_OVER_3_MINUTES": "有效检测间隔超过 3 分钟",
    "OBSERVED_STOP_BREACH": "观察到价格触及或越过止损",
    "OBSERVED_DYNAMIC_PROTECTION_BREACH": "价格已越过新计算的保护止损",
    "CONFIRMED_15M_TREND_LOST": "15 分钟趋势失效",
    "SHORT_TERM_STRUCTURE_WEAKENED": "5 分钟价格结构转弱",
    "BREAKOUT_STALLED_BACK_INSIDE_WITH_FADING_VOLUME": "突破停滞、退回区间且缩量",
    "OBSERVED_EXTREME_MINUS_2ATR_COST_COVERED": "按观测极值与 2 ATR 收紧止损，估计可覆盖成本",
    "OBSERVED_EXTREME_MINUS_2_5ATR_COST_COVERED": "盈利达 1R 后按观测极值与 2.5 ATR 收紧止损，估计可覆盖成本",
    "OBSERVED_EXTREME_MINUS_4ATR_COST_COVERED": "盈利达 1.5R 后按观测极值与 4 ATR 收紧止损，估计可覆盖成本",
    "CONFIRMED_4H_DONCHIAN_EXIT": "4 小时收盘跌破/突破 5 日反向通道",
    "CONFIRMED_1H_DONCHIAN_EXIT": "1 小时收盘跌破/突破 5 日反向通道",
    "DAILY_EQUITY_LOSS_LIMIT": "触发每日权益亏损限制",
}


def numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def amount(value, signed=False, places=4):
    if not numeric(value):
        return "未知"
    value = 0.0 if round(value, places) == 0 else value
    return format(value, ("+" if signed else "") + ",." + str(places) + "f")


def precise(value):
    if not numeric(value):
        return "--"
    return format(Decimal(str(value)), ",.12f").rstrip("0").rstrip(".")


def timestamp(value, milliseconds=False):
    if not numeric(value):
        return "--"
    try:
        text = dt.datetime.fromtimestamp(value / 1000, TIMEZONE).strftime("%Y-%m-%d %H:%M:%S.%f")
        return text[:-3] if milliseconds else text[:-7]
    except (ValueError, OverflowError, OSError):
        return "--"


def clean(value):
    # Never interpret terminal escape sequences from persisted or remote data.
    return "".join(" " if unicodedata.category(c).startswith("C") or c.isspace() else c
                   for c in str(value))


def display_width(text):
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
               for c in text)


def terminal_width(width=None):
    return max(24, width if width is not None else shutil.get_terminal_size((120, 24)).columns)


def wrapped(text, width):
    lines, current, used = [], "", 0
    for char in clean(text):
        size = display_width(char)
        if current and used + size > width:
            lines.append(current)
            current, used = "", 0
        current += char
        used += size
    return lines + [current]


def padded(text, width, right=False):
    padding = " " * max(0, width - display_width(text))
    return padding + text if right else text + padding


def table(headers, rows, numeric_columns=(), width=None):
    width = terminal_width(width)
    headers = [clean(h) for h in headers]
    rows = [[clean(c) for c in row] for row in rows]
    widths = [max([display_width(h)] + [display_width(row[i]) for row in rows]) for i, h in enumerate(headers)]
    if sum(widths) + 3 * len(headers) + 1 > width:
        # A narrow terminal gets per-record field/value tables rather than clipped prices.
        key_width = min(max(map(display_width, headers)), (width - 7) // 2)
        value_width = width - key_width - 7
        border = "+-" + "-" * key_width + "-+-" + "-" * value_width + "-+"
        result = []
        for row in rows:
            result.append(border)
            for key, value in zip(headers, row):
                keys, values = wrapped(key, key_width), wrapped(value, value_width)
                for i in range(max(len(keys), len(values))):
                    a = keys[i] if i < len(keys) else ""
                    b = values[i] if i < len(values) else ""
                    result.append("| " + padded(a, key_width) + " | " + padded(b, value_width) + " |")
            result.append(border)
        return "\n".join(result)
    border = "+-" + "-+-".join("-" * size for size in widths) + "-+"
    result = [border, "| " + " | ".join(padded(h, size) for h, size in zip(headers, widths)) + " |", border]
    for row in rows:
        result.append("| " + " | ".join(padded(cell, size, i in numeric_columns)
                                         for i, (cell, size) in enumerate(zip(row, widths))) + " |")
    return "\n".join(result + [border])


def note(text, width=None):
    return "\n".join(wrapped(text, terminal_width(width)))


def format_events(events, width=None):
    if not events:
        return "暂无交易记录。"
    rows, details = [], []
    for index, e in enumerate(events, 1):
        kind = e.get("type")
        fill = kind in ("OPEN", "CLOSE", "PARTIAL_CLOSE")
        impact = e.get("realizedPnlThisFill")
        if kind == "OPEN":
            impact = -e["fee"] if numeric(e.get("fee")) else None
        elif kind == "FUNDING":
            impact = -e["fundingCost"] if numeric(e.get("fundingCost")) else None
        elif kind == "STOP_ADJUSTED":
            impact = None
        rows.append([str(index), e.get("symbol", "--"), ACTIONS.get(kind, kind or "--"),
                     SIDES.get(e.get("side"), "--"), precise(e.get("qty")) if fill else "--",
                     precise(e.get("price")) if fill else "--", amount(impact, signed=True) if numeric(impact) else "--"])
        info = [str(index) + ". " + str(e.get("symbol", "--")) + " | " + timestamp(e.get("time"), True),
                "杠杆 " + precise(e.get("leverage")) + "x"]
        if kind == "STOP_ADJUSTED":
            info.append("止损 " + precise(e.get("previousStop")) + " -> " + precise(e.get("stop")))
            info.append("关联剩余数量 " + precise(e.get("qty")) + "（无成交）")
        else:
            if e.get("stop") is not None:
                info.append(("平仓前止损 " if kind == "CLOSE" else "止损 ") + precise(e["stop"]))
            if numeric(e.get("fee")):
                info.append("本次手续费 " + amount(e["fee"]) + " U")
        if kind == "FUNDING":
            cost = e.get("fundingCost")
            info.append("资金费 " + ("支付 " if numeric(cost) and cost >= 0 else "收取 " if numeric(cost) else "")
                        + amount(abs(cost) if numeric(cost) else None) + " U")
            info.append("结算时点 " + timestamp(e.get("settlementTime")))
        if numeric(e.get("tradePnlIncludingCosts")):
            label = "本笔最终净盈亏 " if kind == "CLOSE" else "本笔已记净额（不含剩余浮盈） "
            info.append(label + amount(e["tradePnlIncludingCosts"], True) + " U")
        if numeric(e.get("remainingQty")):
            info.append("剩余数量 " + precise(e["remainingQty"]))
        if numeric(e.get("estimatedRiskIncludingCosts")):
            info.append("含成本估计风险 " + amount(e["estimatedRiskIncludingCosts"]) + " U（非亏损保证）")
        reason = e.get("reason")
        info.append("原因 " + REASONS.get(reason, reason or ("资金费结算" if kind == "FUNDING" else "未提供")))
        details.extend([note(" | ".join(info), width), note("   事件 ID: " + str(e.get("id", "--")), width)])
    return "\n".join([note("模拟交易操作（北京时间）", width),
                      table(["序号", "币种", "动作", "方向", "成交数量", "成交价", "本次记账(U)"], rows, (0, 4, 5, 6), width),
                      *details])


def format_snapshot(snapshot, initial_balance=None, width=None):
    equity = snapshot.get("equity")
    pnl = equity - initial_balance if numeric(equity) and numeric(initial_balance) else None
    pct = pnl / initial_balance * 100 if numeric(pnl) and initial_balance > 0 else None
    positions = snapshot.get("positions", [])
    summary = [
        ["余额(U)", amount(snapshot.get("balance"))], ["权益(U)", amount(equity)],
        ["合计浮盈(U)", amount(snapshot.get("floatingPnl"), True)],
        ["总盈亏(U)", amount(pnl, True)], ["总收益率", amount(pct, True, 2) + "%" if numeric(pct) else "未知"],
        ["占用保证金(U)", amount(snapshot.get("margin"))], ["预留风险(U)", amount(snapshot.get("reservedRisk"))],
        ["实际持仓", str(len(positions)) + " 笔"],
    ]
    title = "账户快照（已保存数据）"
    historical = snapshot.get("valuationBasis") == "SAVED_QUOTES_AT_SCAN_COMPLETION"
    if numeric(snapshot.get("time")):
        title += " " + timestamp(snapshot["time"]) + " 北京时间"
    parts = [note(title, width)]
    if historical:
        parts.append(note("以下为最近一轮保存时的估值，不是查询此刻的即时权益或盈亏。", width))
        parts.append(note("快照距查询 " + amount(snapshot.get("snapshotAgeSeconds"), places=1) + " 秒。", width))
    parts.append(table(["账户指标", "数值"], summary, (1,), width))
    if positions:
        rows = [[p.get("symbol", "--"), SIDES.get(p.get("side"), "--"), precise(p.get("leverage")) + "x",
                 amount(p.get("margin")), amount(p.get("floatingPnl"), True),
                 amount(p.get("marginReturnPct"), True, 2) + "%" if numeric(p.get("marginReturnPct")) else "未知",
                 amount(p.get("tradeCumulativePnl"), True)] for p in positions]
        parts.extend(["持仓收益", table(["币种", "方向", "杠杆", "保证金(U)", "浮盈(U)", "保证金收益率", "本笔累计(U)"],
                                       rows, (3, 4, 5, 6), width)])
        prices = [[p.get("symbol", "--"), precise(p.get("qty")), precise(p.get("entry")), precise(p.get("mark")),
                   precise(p.get("stop")), timestamp(p.get("quoteTime"), True)] for p in positions]
        parts.extend([note("持仓价格与各自报价时间（北京时间）", width),
                      table(["币种", "剩余数量", "开仓价", "标记价", "止损价", "报价时间"], prices, (1, 2, 3, 4), width)])
        if historical:
            labels = {"FRESH": "30秒内，仍为保存值", "STALE": "已过期，仅历史估值", "MISSING_OR_INVALID": "缺失或无效，盈亏未知"}
            ages = [[p.get("symbol", "--"), amount(p.get("quoteAgeSeconds"), places=1),
                     labels.get(p.get("quoteStatus"), "未知")] for p in positions]
            parts.extend(["查询时的报价时效", table(["币种", "最旧报价年龄(秒)", "时效"], ages, (1,), width)])
    else:
        parts.append("当前保存快照无持仓。")
    caveat = ("超过30秒的报价仅用于查看历史快照，不供交易使用；缺失或无效报价仍显示未知，不按零计算。" if historical
              else "仅为保存报价，不是本次查询的新行情；过期或缺失报价显示未知，不能按零盈亏理解。")
    parts.append(note(caveat, width))
    parts.append(note("本笔累计已含已记手续费和资金费，不重复扣费；浮盈未扣未来平仓成本。模拟收益不保证兑现。", width))
    return "\n".join(parts)


def format_status(status, initial_balance=None, width=None):
    active, saved = status.get("workerActive"), status.get("savedRunStatus")
    runtime = "运行中" if active else "已暂停" if saved == "PAUSED" else "进程未运行（账本仍标记 RUNNING）"
    fields = [["账户", status.get("accountId", "--")], ["模式", "仅模拟交易"], ["运行状态", runtime],
              ["最近完成检测", timestamp(status.get("lastScanAt")) + " 北京时间"],
              ["暂停请求", "已发出，等待确认" if status.get("pauseRequested") else "无"]]
    if numeric(status.get("checkedAt")):
        fields.append(["查询时间", timestamp(status["checkedAt"]) + " 北京时间"])
    notifications = status.get("feishu")
    if isinstance(notifications, dict):
        enabled = notifications.get("enabledAtLastScan")
        fields.extend([["飞书通知（上次检测）", "启用" if enabled is True else "未启用" if enabled is False else "尚未记录"],
                       ["飞书待发送消息", precise(notifications.get("pendingMessages"))],
                       ["飞书最近成功发送", timestamp(notifications.get("lastSentAt"))],
                       ["飞书发送错误", notifications.get("lastError") or "无"],
                       ["飞书本地异常（上次检测）", notifications.get("localErrorAtLastScan") or "无"]])
    return "\n".join(["策略状态", table(["项目", "内容"], fields, width=width),
                      format_snapshot(status.get("savedSnapshot") or status, initial_balance, width)])


def format_receipt(payload, width=None):
    labels = {"accountId": "账户", "status": "状态", "balance": "余额(U)", "dataDir": "账本目录",
              "positionCount": "持仓数量", "liquidated": "是否执行平仓"}
    rows = []
    for key, value in payload.items():
        shown = ("是" if value else "否") if isinstance(value, bool) else "已暂停" if value == "PAUSED" else str(value)
        rows.append([labels.get(key, key), shown])
    return table(["项目", "内容"], rows, width=width)


def format_errors(errors, timestamp_ms, width=None):
    rows = [[item.get("symbol") or "全市场", timestamp(item.get("time", timestamp_ms)), item.get("message", "未知错误")]
            for item in errors]
    return "采集错误（北京时间）\n" + table(["范围", "时间", "错误"], rows, width=width)
