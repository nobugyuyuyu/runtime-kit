"""Read-only Feishu Card 2.0 presentation and closing-history summaries."""

import json
import math

import terminal_view as view


WINDOW_MS = 12 * 60 * 60 * 1000
CARD_BYTES = 18000  # Leave room for the webhook envelope and signature.
ROWS_PER_CARD = 10


def md(value):
    text = view.clean(value)
    return "".join("&#%d;" % ord(char) if char in "&<>*~[]()#:_`\\" else char for char in text)


def markdown(content, caption=False):
    return dict(tag="markdown", content=content, text_size="notation" if caption else "normal")


def total(records, field):
    values = [e.get(field) for e in records]
    return math.fsum(values) if all(view.numeric(n) for n in values) else None


def closing_history(events, account_id, as_of, incomplete=False):
    """Window is (as_of - 12h, as_of]; never add cumulative partial PnL."""
    unique = {}
    for event in events:
        if not isinstance(event, dict):
            incomplete = True
            continue
        if event.get("type") not in ("PARTIAL_CLOSE", "CLOSE"):
            continue
        if event.get("accountId") != account_id or not view.numeric(event.get("time")) or not event.get("id"):
            incomplete = True
            continue
        if not as_of - WINDOW_MS < event["time"] <= as_of:
            continue
        key = event["id"]
        if key in unique and event != unique[key]:
            incomplete = True
        else:
            unique[key] = event
    rows = sorted(unique.values(), key=lambda e: (e["time"], e["id"]), reverse=True)
    closed = [e for e in rows if e["type"] == "CLOSE"]
    return dict(start=as_of - WINDOW_MS, end=as_of, records=rows, incomplete=incomplete,
                closeCount=len(closed), partialCount=len(rows) - len(closed),
                fillPnl=total(rows, "realizedPnlThisFill"),
                closedTradePnl=total(closed, "tradePnlIncludingCosts"))


def table(columns, rows, element_id):
    return dict(tag="table", element_id=element_id, page_size=10, row_height="auto",
                freeze_first_column=True,
                header_style=dict(bold=True, background_style="grey", lines=2),
                columns=[dict(name=name, display_name=label, data_type="text", width="auto")
                         for name, label in columns], rows=rows)


def position_row(p):
    return dict(symbol=view.clean(p.get("symbol", "--")) + "\n" + view.SIDES.get(p.get("side"), "--")
                       + " · " + view.precise(p.get("leverage")) + "x",
                size=view.precise(p.get("qty")) + "\n" + view.amount(p.get("margin")) + " U",
                prices=view.precise(p.get("entry")) + "\n" + view.precise(p.get("mark")),
                stop=view.precise(p.get("stop")), floating=view.amount(p.get("floatingPnl"), True),
                roi=view.amount(p.get("marginReturnPct"), True, 2) + "%",
                net=view.amount(p.get("tradeCumulativePnl"), True),
                quote=view.timestamp(p.get("quoteTime"), True))


def close_row(e):
    return dict(symbol=view.clean(e.get("symbol", "--")), time=view.timestamp(e.get("time"), True),
                action=view.SIDES.get(e.get("side"), "--") + " · " + view.ACTIONS[e["type"]],
                qty=view.precise(e.get("qty")), price=view.precise(e.get("price")),
                fill=view.amount(e.get("realizedPnlThisFill"), True),
                net=view.amount(e.get("tradePnlIncludingCosts"), True) if e["type"] == "CLOSE" else "未结清",
                reason=view.clean(view.REASONS.get(e.get("reason"), e.get("reason", "--"))))


def action_text(event):
    kind = event.get("type")
    if kind == "TEST":
        return "测试消息（未执行交易）"
    lines = ["本次操作：**%s %s · %s · %sx**" %
             (md(event.get("symbol", "--")), md(view.ACTIONS.get(kind, kind)),
              view.SIDES.get(event.get("side"), "--"), view.precise(event.get("leverage")))]
    if kind in ("OPEN", "PARTIAL_CLOSE", "CLOSE"):
        lines.append("数量 %s · 模拟成交价 %s U · 手续费 %s U" %
                     (view.precise(event.get("qty")), view.precise(event.get("price")), view.amount(event.get("fee"))))
        if kind == "OPEN":
            lines.append("止损 %s U" % view.precise(event.get("stop")))
        else:
            lines.append("本次成交净额 %s U · %s %s U" %
                         (view.amount(event.get("realizedPnlThisFill"), True),
                          "整笔最终净收益" if kind == "CLOSE" else "本笔已记净额（未结清）",
                          view.amount(event.get("tradePnlIncludingCosts"), True)))
    elif kind == "STOP_ADJUSTED":
        lines.append("止损 %s → %s U（无成交）" %
                     (view.precise(event.get("previousStop")), view.precise(event.get("stop"))))
    elif kind == "FUNDING":
        cost = event.get("fundingCost")
        lines.append("资金费净影响 %s U" % view.amount(-cost if view.numeric(cost) else None, True))
    if event.get("reason"):
        lines.append("原因：" + md(view.REASONS.get(event["reason"], event["reason"])))
    return "\n".join(lines)


def build_card(event, snapshot, initial_balance, history, positions, closes, position_start, close_start,
               page=1, pages=1):
    equity = snapshot.get("equity")
    pnl = equity - initial_balance if view.numeric(equity) and view.numeric(initial_balance) else None
    pct = pnl / initial_balance * 100 if view.numeric(pnl) and initial_balance > 0 else None
    all_positions, all_closes = snapshot.get("positions", []), history["records"]
    account_elements = [markdown("**1、账户快照**"),
                        markdown("## <font color='blue'>%s U</font>" % view.amount(equity)),
                        markdown("账户权益 · 总收益 %s U（%s%%）" %
                                 (view.amount(pnl, True), view.amount(pct, True, 2))),
                        markdown("余额 **%s U** · 浮动盈亏 **%s U**\n初始资金 %s U · 占用保证金 %s U" %
                                 (view.amount(snapshot.get("balance")), view.amount(snapshot.get("floatingPnl"), True),
                                  view.amount(initial_balance), view.amount(snapshot.get("margin")))),
                        markdown("保存时间：%s 北京时间" % view.timestamp(snapshot.get("time")), True),
                        markdown(action_text(event))]
    elements = [dict(tag="column_set", flex_mode="none", columns=[
        dict(tag="column", width="weighted", weight=1, background_style="blue-50", padding="12px",
             vertical_spacing="4px", elements=account_elements)])]
    position_label = "**2、持仓信息 · %d 笔**" % len(all_positions)
    if pages > 1:
        position_label += "（本页 %s）" % ("%d–%d" % (position_start + 1, position_start + len(positions)) if positions else "无记录")
    elements.append(markdown(position_label))
    if positions:
        elements.append(table([("symbol", "币种 / 方向"), ("size", "数量 / 保证金"), ("prices", "开仓 / 标记价"),
                               ("stop", "止损价"), ("floating", "浮盈 U"), ("roi", "保证金收益率"),
                               ("net", "本笔累计 U"), ("quote", "报价时间（北京）")], positions, "positions"))
    else:
        elements.append(markdown("当前空仓" if not all_positions else "持仓明细见前页。", True))
    close_label = "**3、最近 12 小时平仓 · %d 次**" % len(all_closes)
    if pages > 1:
        close_label += "（本页 %s）" % ("%d–%d" % (close_start + 1, close_start + len(closes)) if closes else "无记录")
    elements.extend([markdown(close_label),
                     markdown("%s 至 %s 北京时间\n全部平仓 %d 次 · 减仓 %d 次\n"
                              "平仓成交净额 **%s U** · 已结束交易整笔净收益 **%s U**" %
                              (view.timestamp(history["start"]), view.timestamp(history["end"]),
                               history["closeCount"], history["partialCount"], view.amount(history["fillPnl"], True),
                               view.amount(history["closedTradePnl"], True)))])
    if history["incomplete"]:
        elements.append(markdown("历史明细缺失或已过期：以下仅为可核实记录及小计，不能视为完整 12 小时统计。", True))
    if closes:
        elements.append(table([("symbol", "币种"), ("time", "平仓时间（北京）"), ("action", "方向 / 操作"),
                               ("qty", "平仓数量"), ("price", "成交价"), ("fill", "本次净额 U"),
                               ("net", "整笔最终 U"), ("reason", "原因")], closes, "closes"))
    else:
        elements.append(markdown(("可核实记录中暂无平仓" if history["incomplete"] else "近 12 小时暂无平仓")
                                 if not all_closes else "平仓明细见前页。", True))
    elements.extend([markdown("成交净额已扣本次平仓费；整笔净收益只统计已全部平仓的交易，含已记开仓费、资金费及此前减仓，"
                              "可能跨越 12 小时窗口。两项不可相加，均不等于区间账户收益。", True),
                     markdown("持仓累计含已记费用，浮盈未扣未来平仓成本；各币报价不同步，是保存快照而非送达时现价。"
                              "止损不保证成交价，模拟收益不保证兑现。\n账户：%s\n事件 ID：%s" %
                              (md(event.get("accountId", "--")), md(event.get("id", "--"))), True)])
    title = "模拟交易 · " + view.clean(event.get("symbol", "账户")) + " · " + view.ACTIONS.get(event.get("type"), "通知测试")
    if pages > 1:
        title += "（%d/%d）" % (page, pages)
    version = view.clean(event.get("portfolioVersion") or "V9.1").split("-")[0]
    is_live = event.get("mode") == "LIVE_REAL_MONEY"
    mode_tag = "LIVE · 实盘" if is_live else "PAPER_ONLY"
    header_tpl = "orange" if is_live else "blue"
    if is_live:
        title = title.replace("模拟交易 · ", "实盘交易 · ", 1)
    return dict(schema="2.0", config=dict(width_mode="fill", summary=dict(content=title)),
                header=dict(template=header_tpl, title=dict(tag="plain_text", content=title),
                            subtitle=dict(tag="plain_text", content=view.timestamp(event.get("time")) + " 北京时间 · " + version + " · " + mode_tag)),
                body=dict(direction="vertical", padding="12px", vertical_spacing="8px", elements=elements))


def card_size(card):
    return len(json.dumps(card, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))


def format_cards(event, snapshot, initial_balance, history):
    positions = [position_row(p) for p in snapshot.get("positions", [])]
    closes = [close_row(e) for e in history["records"]]
    chunks, pi, ci = [], 0, 0
    while not chunks or pi < len(positions) or ci < len(closes):
        np, nc = min(ROWS_PER_CARD, len(positions) - pi), min(ROWS_PER_CARD, len(closes) - ci)
        while True:
            card = build_card(event, snapshot, initial_balance, history, positions[pi:pi + np], closes[ci:ci + nc],
                              pi, ci, 999999, 999999)
            if card_size(card) <= CARD_BYTES:
                break
            if np + nc <= 1:
                raise ValueError("Card row or context exceeds size limit")
            if nc >= np:
                nc -= 1
            else:
                np -= 1
        chunks.append((pi, ci, np, nc))
        pi, ci = pi + np, ci + nc
    return [build_card(event, snapshot, initial_balance, history, positions[pi:pi + np], closes[ci:ci + nc],
                       pi, ci, index, len(chunks))
            for index, (pi, ci, np, nc) in enumerate(chunks, 1)]
