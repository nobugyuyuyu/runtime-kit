"""Optional Feishu webhook notifications; no trading or account writes here."""

import base64
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import terminal_view as view
import feishu_card


MAX_PENDING = 256
MAX_QUEUE_BYTES = 2 * 1024 * 1024
MAX_AGE_MS = 24 * 60 * 60 * 1000
TEXT_BYTES = 12000
RECEIPT_FILE = "feishu-delivery.json"


def now_ms():
    return time.time_ns() // 1000000


def encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


class NotificationError(Exception):
    """Only static error labels/codes: never include URLs, secrets or response text."""

    def __init__(self, code, retry_seconds=0):
        super().__init__(code)
        self.retry_seconds = retry_seconds


def load_config(path=None, environ=None):
    env = os.environ if environ is None else environ
    config = {}
    filename = path or env.get("FEISHU_CONFIG")
    if filename:
        try:
            with open(Path(filename).expanduser(), encoding="utf-8") as handle:
                config = json.loads(handle.read(16385))
            if not isinstance(config, dict):
                raise ValueError()
        except Exception:
            raise NotificationError("CONFIG_UNREADABLE_OR_INVALID") from None
    url = env.get("FEISHU_WEBHOOK_URL", config.get("webhook_url", ""))
    secret = env.get("FEISHU_SECRET", config.get("secret", ""))
    if not isinstance(url, str) or not isinstance(secret, str):
        raise NotificationError("CONFIG_INVALID_FIELDS")
    if not url.strip():
        return None
    url = url.strip()
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "https" and parsed.hostname in ("open.feishu.cn", "open.larksuite.com", "open.larkoffice.com")
                 and parsed.port in (None, 443) and not parsed.username and not parsed.password
                 and not parsed.query and not parsed.fragment
                 and re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]{16,128}", parsed.path)
                 and not any(c.isspace() or ord(c) < 32 for c in url))
    except ValueError:
        valid = False
    if not valid:
        raise NotificationError("CONFIG_INVALID_WEBHOOK")
    return dict(webhook_url=url, secret=secret.strip())


def make_payload(message, secret="", timestamp=None):
    if isinstance(message, str):
        payload = dict(msg_type="text", content=dict(text=message))
    elif isinstance(message, dict) and message.get("schema") == "2.0":
        payload = dict(msg_type="interactive", card=message)
    else:
        raise NotificationError("INVALID_MESSAGE")
    if secret:
        timestamp = str(int(time.time()) if timestamp is None else int(timestamp))
        key = (timestamp + "\n" + secret).encode("utf-8")
        payload.update(timestamp=timestamp, sign=base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode("ascii"))
    data = encoded(payload)
    if len(data) > 20000:
        raise NotificationError("MESSAGE_TOO_LARGE")
    return data


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class FeishuClient:
    def __init__(self, config):
        self.config = config
        self.opener = build_opener(NoRedirect())

    def send(self, message):
        request = Request(self.config["webhook_url"], data=make_payload(message, self.config["secret"]),
                          headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        try:
            with self.opener.open(request, timeout=5) as response:
                raw = response.read(65537)
                if len(raw) > 65536:
                    raise NotificationError("RESPONSE_TOO_LARGE")
            data = json.loads(raw)
            code = data.get("code") if isinstance(data, dict) else None
            if type(code) is not int or code != 0:
                label = "API_%d" % code if type(code) is int else "INVALID_RESPONSE"
                raise NotificationError(label, 60 if code == 11232 else 0)
        except HTTPError as exc:
            retry = (exc.headers or {}).get("Retry-After", "0")
            try:
                delay = float(retry)
            except (ValueError, TypeError):
                try:
                    delay = parsedate_to_datetime(retry).timestamp() - time.time()
                except (ValueError, TypeError, OverflowError):
                    delay = 0
            status = exc.code
            exc.close()
            raise NotificationError("HTTP_%d" % status, max(0, delay) if view.numeric(delay) else 0) from None
        except NotificationError:
            raise
        except Exception:
            raise NotificationError("NETWORK_OR_RESPONSE_ERROR") from None


def safe(value):
    # Text webhooks interpret at-tags; never allow remote text to mention people.
    return view.clean(value).replace("<", "[").replace(">", "]")


def format_message(event, snapshot, initial_balance):
    kind = event.get("type")
    action = view.ACTIONS.get(kind, "测试消息（未执行交易）" if kind == "TEST" else safe(kind))
    lines = ["模拟交易 | " + safe(event.get("symbol", "账户")) + " | " + action,
             "事件时间：" + view.timestamp(event.get("time"), True) + " 北京时间",
             "账户：" + safe(event.get("accountId", "--")), "事件ID：" + safe(event.get("id", "--"))]
    if kind in view.ACTIONS:
        lines.append("方向：" + view.SIDES.get(event.get("side"), "--") + " | 杠杆：" + view.precise(event.get("leverage")) + "x")
    if kind in ("OPEN", "PARTIAL_CLOSE", "CLOSE"):
        lines.append("成交数量：" + view.precise(event.get("qty")) + " | 模拟成交价：" + view.precise(event.get("price")) + " U")
    if kind == "STOP_ADJUSTED":
        lines.append("止损：" + view.precise(event.get("previousStop")) + " -> " + view.precise(event.get("stop")) + "（无成交）")
    elif kind != "TEST":
        lines.append("事件止损：" + view.precise(event.get("stop")))
    if view.numeric(event.get("fee")):
        lines.append("本次手续费：" + view.amount(event["fee"]) + " U（已记账）")
    if kind == "FUNDING":
        cost = event.get("fundingCost")
        lines.append("本次资金费净影响：" + view.amount(-cost if view.numeric(cost) else None, True) + " U")
    if view.numeric(event.get("tradePnlIncludingCosts")):
        label = "本笔最终净盈亏：" if kind == "CLOSE" else "本笔已记净额（不含剩余浮盈）："
        lines.append(label + view.amount(event["tradePnlIncludingCosts"], True) + " U")
    reason = event.get("reason")
    if reason:
        lines.append("原因：" + safe(view.REASONS.get(reason, reason)))
    total = snapshot.get("equity")
    pnl = total - initial_balance if view.numeric(total) and view.numeric(initial_balance) else None
    lines.extend(["", "本轮结束账户快照：" + view.timestamp(snapshot.get("time"), True) + " 北京时间",
                  "余额：" + view.amount(snapshot.get("balance")) + " U | 权益：" + view.amount(total) + " U",
                  "总浮盈：" + view.amount(snapshot.get("floatingPnl"), True) + " U | 相对初始总盈亏：" + view.amount(pnl, True) + " U",
                  "占用保证金：" + view.amount(snapshot.get("margin")) + " U"])
    positions = snapshot.get("positions", [])
    lines.append("全部持仓：%d 笔" % len(positions))
    for p in positions:
        lines.extend(["", safe(p["symbol"]) + " " + view.SIDES.get(p.get("side"), "--") + " " + view.precise(p.get("leverage")) + "x",
                      "数量 " + view.precise(p.get("qty")) + " | 开仓 " + view.precise(p.get("entry")) + " | 标记 " + view.precise(p.get("mark")),
                      "止损 " + view.precise(p.get("stop")) + " | 浮盈 " + view.amount(p.get("floatingPnl"), True) + " U",
                      "本笔累计 " + view.amount(p.get("tradeCumulativePnl"), True) + " U | 保证金收益率 " + view.amount(p.get("marginReturnPct"), True, 2) + "%",
                      "报价时间 " + view.timestamp(p.get("quoteTime"), True)])
    if not positions:
        lines.append("空仓")
    lines.extend(["", "以上是保存快照，不是送达时的即时报价；缺失估值为未知。",
                  "本笔累计含已记费用，浮盈未扣未来平仓成本。模拟收益不保证兑现。"])
    return "\n".join(lines)


def split_message(text, event_id):
    # Count JSON-escaped UTF-8 bytes, not characters; preserve every position.
    pieces, part, size = [], [], 0
    for char in text:
        cost = len(encoded(char)) - 2
        if size + cost > TEXT_BYTES:
            pieces.append("".join(part))
            part, size = [], 0
        part.append(char)
        size += cost
    pieces.append("".join(part))
    if len(pieces) == 1:
        return pieces
    return ["模拟交易 | 事件 %s | %d/%d\n%s" % (safe(event_id), i, len(pieces), piece)
            for i, piece in enumerate(pieces, 1)]


def read_receipt(root, account_id):
    path = root / RECEIPT_FILE
    if not path.exists():
        return dict(accountId=account_id, ackSequence=0, attempts=0, nextAttemptAt=0, lastError=None)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        if (data.get("accountId") != account_id or type(data.get("ackSequence")) is not int or data["ackSequence"] < 0
                or type(data.get("attempts")) is not int or data["attempts"] < 0
                or not view.numeric(data.get("nextAttemptAt"))):
            raise ValueError()
        return data
    except Exception:
        raise NotificationError("DELIVERY_STATE_INVALID") from None


def checked_outbox(state, ack_sequence=0):
    outbox = state.get("feishuOutbox", dict(pending=[], lastSequence=0, droppedMessages=0))
    if (not isinstance(outbox, dict) or type(outbox.get("lastSequence")) is not int
            or outbox["lastSequence"] < 0 or not isinstance(outbox.get("pending"), list)
            or type(outbox.get("droppedMessages")) is not int or outbox["droppedMessages"] < 0):
        raise NotificationError("OUTBOX_STATE_INVALID")
    previous = 0
    for item in outbox["pending"]:
        if (not isinstance(item, dict) or type(item.get("sequence")) is not int
                or not previous < item["sequence"] <= outbox["lastSequence"]
                or not view.numeric(item.get("createdAt")) or item["createdAt"] < 0
                or not isinstance(item.get("eventId"), str) or not item["eventId"]):
            raise NotificationError("OUTBOX_STATE_INVALID")
        legacy = isinstance(item.get("text"), str) and "card" not in item
        card = item.get("card")
        current = ("text" not in item and isinstance(card, dict) and card.get("schema") == "2.0"
                   and isinstance(card.get("body"), dict) and isinstance(card["body"].get("elements"), list))
        if not (legacy or current):
            raise NotificationError("OUTBOX_STATE_INVALID")
        previous = item["sequence"]
    if ack_sequence > outbox["lastSequence"]:
        raise NotificationError("DELIVERY_STATE_AHEAD_OF_ACCOUNT")
    return outbox


def stage_notifications(state, events, summary, ack_sequence, timestamp, history=None):
    old = checked_outbox(state, ack_sequence)
    queue = [m for m in old.get("pending", []) if m["sequence"] > ack_sequence]
    fresh = [m for m in queue if timestamp - m["createdAt"] <= MAX_AGE_MS]
    dropped = old.get("droppedMessages", 0) + len(queue) - len(fresh)
    sequence = old.get("lastSequence", 0)
    if history is None:
        history = feishu_card.closing_history(state["events"] + events, state["accountId"], summary.get("time", timestamp),
                                             bool(state.get("eventArchives") or state.get("eventHistoryDropped")))
    for event in events:
        if event.get("type") not in view.ACTIONS:
            continue
        for part in feishu_card.format_cards(event, summary, state["initialBalance"], history):
            sequence += 1
            fresh.append(dict(sequence=sequence, eventId=event["id"], createdAt=timestamp, card=part))
    sizes = [len(json.dumps(item, ensure_ascii=True, separators=(",", ":"))) + 1 for item in fresh]
    total, remove = sum(sizes), 0
    while len(fresh) - remove > MAX_PENDING or total > MAX_QUEUE_BYTES:
        total -= sizes[remove]
        remove += 1
    state["feishuOutbox"] = dict(pending=fresh[remove:], lastSequence=sequence, droppedMessages=dropped + remove)
    return dropped + remove > old.get("droppedMessages", 0)


def delivery_status(root, state):
    runtime = state.get("runtime", {})
    try:
        receipt = read_receipt(root, state["accountId"])
        outbox = checked_outbox(state)
        if receipt["ackSequence"] > outbox["lastSequence"]:
            # A scan may have committed after the caller read its account snapshot.
            with open(root / "state.json", encoding="utf-8") as handle:
                current = json.load(handle)
            if current.get("accountId") != state["accountId"]:
                raise NotificationError("ACCOUNT_CHANGED")
            outbox = checked_outbox(current, receipt["ackSequence"])
        return dict(receipt, enabledAtLastScan=runtime.get("feishuEnabled"), localErrorAtLastScan=runtime.get("feishuLocalError"),
                    pendingMessages=sum(m["sequence"] > receipt["ackSequence"] for m in outbox.get("pending", [])),
                    droppedMessages=outbox.get("droppedMessages", 0))
    except NotificationError as exc:
        return dict(lastError=str(exc), pendingMessages=None)
    except Exception:
        return dict(lastError="DELIVERY_STATE_UNREADABLE", pendingMessages=None)


class FeishuNotifier:
    def __init__(self, root, account_id, save, config_path=None, client=None, clock=now_ms, history_reader=None):
        self.root, self.account_id, self.save, self.clock = root, account_id, save, clock
        self.history_reader = history_reader
        self.stop, self.wake, self.lock = threading.Event(), threading.Event(), threading.Lock()
        self.thread, self.client, self.enabled = None, None, False
        self.last_log = None
        self.receipt = dict(ackSequence=0)
        self.receipt_dirty = False
        try:
            config = load_config(config_path) if client is None else None
            if config is None and client is None:
                return
            self.receipt = read_receipt(root, account_id)
            with open(root / "state.json", encoding="utf-8") as handle:
                state = json.load(handle)
            if state.get("accountId") != account_id:
                raise NotificationError("ACCOUNT_CHANGED")
            checked_outbox(state, self.receipt["ackSequence"])
            self.client = client or FeishuClient(config)
            self.enabled = True
        except NotificationError as exc:
            self.report(str(exc))
        except Exception:
            self.report("DELIVERY_STATE_UNREADABLE")

    def report(self, label):
        if label != self.last_log:
            try:
                print("FEISHU: " + label + "; strategy continues; inspect notification status.", file=sys.stderr, flush=True)
            except OSError:
                pass
            self.last_log = label

    def start(self):
        if self.enabled:
            self.thread = threading.Thread(target=self.run, name="feishu-notifier", daemon=True)
            self.thread.start()

    def stage(self, state, result):
        if self.enabled:
            try:
                with self.lock:
                    ack = self.receipt["ackSequence"]
                history = None
                if self.history_reader and any(e.get("type") in view.ACTIONS for e in result["events"]):
                    try:
                        events, dropped = self.history_reader(state)
                        incomplete = bool(dropped)
                    except Exception:
                        events, incomplete = state["events"], True
                        self.report("CLOSING_HISTORY_UNAVAILABLE")
                    history = feishu_card.closing_history(events, state["accountId"], result["summary"]["time"], incomplete)
                if stage_notifications(state, result["events"], result["summary"], ack, self.clock(), history):
                    self.report("OUTBOX_RETENTION_EXCEEDED")
            except NotificationError as exc:
                self.disable(str(exc))
            except Exception:
                self.report("OUTBOX_FORMAT_FAILED")

    def disable(self, label):
        self.enabled = False
        self.stop.set()
        self.wake.set()
        self.report(label)

    def flush_receipt(self):
        with self.lock:
            receipt = dict(self.receipt)
        self.save(self.root / RECEIPT_FILE, receipt)
        self.receipt_dirty = False
        if self.last_log == "DELIVERY_RECEIPT_WRITE_FAILED":
            self.last_log = None

    def step(self):
        if not self.enabled:
            return
        if self.receipt_dirty:
            # Retry local persistence, not an already accepted webhook request.
            self.flush_receipt()
            return
        with self.lock:
            receipt = dict(self.receipt)
        now = self.clock()
        if receipt["nextAttemptAt"] > now:
            return
        with open(self.root / "state.json", encoding="utf-8") as handle:
            state = json.load(handle)
        if state["accountId"] != self.account_id:
            raise NotificationError("ACCOUNT_CHANGED")
        pending = checked_outbox(state, receipt["ackSequence"])["pending"]
        item = next((m for m in pending if m["sequence"] > receipt["ackSequence"]), None)
        if item is None or self.stop.is_set():
            return
        expired = now - item["createdAt"] > MAX_AGE_MS
        try:
            if not expired:
                self.client.send(item["card"] if "card" in item else item["text"])
            receipt.update(ackSequence=item["sequence"], attempts=0, nextAttemptAt=self.clock() + 1100,
                           lastError=None, lastEventId=item["eventId"], updatedAt=self.clock())
            if expired:
                receipt["expiredMessages"] = receipt.get("expiredMessages", 0) + 1
                self.report("MESSAGE_EXPIRED")
            else:
                receipt["lastSentAt"] = self.clock()
                self.last_log = None
        except NotificationError as exc:
            attempts = min(receipt["attempts"] + 1, 20)
            delay = max(min(5 * 2 ** (attempts - 1), 300), exc.retry_seconds)
            receipt.update(attempts=attempts, nextAttemptAt=self.clock() + delay * 1000,
                           lastError=str(exc), updatedAt=self.clock())
            self.report(str(exc))
        with self.lock:
            self.receipt = receipt
        self.receipt_dirty = True
        self.flush_receipt()

    def run(self):
        while not self.stop.is_set():
            try:
                self.step()
            except NotificationError as exc:
                self.disable(str(exc))
                break
            except Exception:
                self.report("DELIVERY_RECEIPT_WRITE_FAILED" if self.receipt_dirty else "DELIVERY_IO_ERROR")
                if self.stop.wait(10):
                    break
            self.wake.wait(1)
            self.wake.clear()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=6)
            if self.thread.is_alive():
                self.report("DELIVERY_SHUTDOWN_PENDING")
