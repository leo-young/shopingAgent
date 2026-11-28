#!/usr/bin/env python3
"""A small, deterministic shopping-agent demo. Standard library only."""
from __future__ import annotations

import json
import copy
import os
import re
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
import secure_memory as secure_memory_module
from secure_memory import SecureStorageError, decrypt_memory, encrypt_memory, read_secure, write_secure

ROOT = Path(__file__).parent
DATA = ROOT / "data"
MEMORY_FILE = DATA / "memory.enc"
LEGACY_MEMORY_FILE = DATA / "memory.json"
TRACE_FILE = DATA / "traces.jsonl"

PRODUCTS = [
    {"id": "p1", "name": "Sony WH-1000XM5 降噪耳机", "category": "数码", "price": 2299, "stock": 8},
    {"id": "p2", "name": "Bose QuietComfort Ultra 耳机", "category": "数码", "price": 2499, "stock": 5},
    {"id": "p3", "name": "Apple AirPods Pro 2", "category": "数码", "price": 1699, "stock": 12},
    {"id": "p4", "name": "小米空气净化器 4", "category": "家电", "price": 899, "stock": 10},
    {"id": "p5", "name": "Sony WH-1000XM5 降噪耳机", "category": "数码", "price": 2199, "stock": 2, "channel": "特价店"},
]
MENUS = [
    {"id": "f1", "name": "黄焖鸡米饭", "shop": "老街黄焖鸡", "price": 26, "stock": 10, "tags": ["微辣", "米饭"]},
    {"id": "f2", "name": "番茄牛腩饭", "shop": "巷口小馆", "price": 32, "stock": 10, "tags": ["不辣", "米饭"]},
    {"id": "f3", "name": "鸡排饭", "shop": "饭点便当", "price": 24, "stock": 10, "tags": ["少辣", "米饭"]},
    {"id": "f4", "name": "香菇青菜饭", "shop": "清味小厨", "price": 18, "stock": 10, "tags": ["不辣", "米饭"]},
]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def empty_memory() -> dict[str, Any]:
    return {"schema_version": 1, "preferences": {}, "addresses": {}, "tasks": [], "orders": [], "events": []}


def validate_memory(mem: Any) -> dict[str, Any]:
    if not isinstance(mem, dict):
        raise ValueError("memory 根节点必须是对象")
    version = mem.get("schema_version", 1)
    if type(version) is not int or version != 1:
        raise ValueError(f"不支持的 memory schema_version：{version}")
    allowed = {"schema_version", "preferences", "addresses", "tasks", "orders", "events"}
    if set(mem) - allowed:
        raise ValueError("memory 含有未知字段")
    result = {**empty_memory(), **mem, "schema_version": 1}
    for section in ("preferences", "addresses"):
        values = result[section]
        if not isinstance(values, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in values.items()):
            raise ValueError(f"memory.{section} 必须是字符串到字符串的映射")
        if any(len(k) > 80 or len(v) > 2000 for k, v in values.items()):
            raise ValueError(f"memory.{section} 字段长度超限")
    for section in ("tasks", "orders", "events"):
        if not isinstance(result[section], list) or any(not isinstance(row, dict) for row in result[section]):
            raise ValueError(f"memory.{section} 必须是对象列表")
    for task in result["tasks"]:
        allowed_task_fields = {"id", "item_id", "item", "threshold", "address", "address_key",
                               "status", "idempotency_key", "created_at", "order_id", "last_error"}
        if not all(k in task for k in ("id", "item_id", "threshold", "status")):
            raise ValueError("任务缺少必需字段")
        if (set(task) - allowed_task_fields
                or not isinstance(task["id"], str) or not task["id"]
                or not isinstance(task["item_id"], str) or not task["item_id"]
                or type(task["threshold"]) is not int or task["threshold"] <= 0
                or not isinstance(task["status"], str)
                or task["status"] not in {"active", "ordering", "paused", "cancelled", "completed"}
                or any(k in task and not isinstance(task[k], str)
                       for k in ("item", "address", "address_key", "created_at", "order_id", "idempotency_key", "last_error"))):
            raise ValueError("任务阈值或状态无效")
    for order in result["orders"]:
        allowed_order_fields = {"id", "item_id", "item", "quantity", "amount", "address", "note",
                                "status", "created_at", "idempotency_key"}
        if not all(k in order for k in ("id", "item_id", "amount", "status")):
            raise ValueError("订单缺少必需字段")
        if (set(order) - allowed_order_fields
                or not isinstance(order["id"], str) or not order["id"]
                or not isinstance(order["item_id"], str) or not order["item_id"]
                or type(order["amount"]) is not int or order["amount"] < 0
                or not isinstance(order["status"], str)
                or order["status"] not in {"模拟已下单", "已取消"}
                or any(k in order and not isinstance(order[k], str)
                       for k in ("item", "address", "note", "created_at", "idempotency_key"))
                or ("quantity" in order and (type(order["quantity"]) is not int or order["quantity"] < 1))):
            raise ValueError("订单金额无效")
    for event in result["events"]:
        if (set(event) != {"type", "order_id", "at"}
                or not all(isinstance(event.get(k), str) and event[k]
                           for k in ("type", "order_id", "at"))):
            raise ValueError("事件缺少必需字段或字段类型无效")
    return result


def load_memory() -> dict[str, Any]:
    if MEMORY_FILE.exists():
        return validate_memory(read_secure(MEMORY_FILE))
    if LEGACY_MEMORY_FILE.exists():
        try:
            legacy = json.loads(LEGACY_MEMORY_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise ValueError("旧版明文 memory.json 损坏；文件保留未改动，请先备份并修复。") from exc
        migrated = validate_memory(legacy)
        write_secure(MEMORY_FILE, migrated)
        LEGACY_MEMORY_FILE.unlink()
        return migrated
    return empty_memory()


def save_memory(mem: dict[str, Any]) -> None:
    write_secure(MEMORY_FILE, validate_memory(mem))


def log_trace(trace: dict[str, Any]) -> None:
    DATA.mkdir(exist_ok=True, mode=0o700)
    try:
        os.chmod(DATA, 0o700)
    except OSError:
        pass
    with TRACE_FILE.open("a", encoding="utf-8") as f:
        os.chmod(TRACE_FILE, 0o600)
        f.write(json.dumps(trace, ensure_ascii=False) + "\n")


def redact_trace(value: Any, key: str = "") -> Any:
    if key.lower() in {"address", "addresses"}:
        return "[已隐藏]"
    if isinstance(value, dict):
        return {k: redact_trace(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_trace(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"((?:收货)?地址(?:是|设为|记为|改成|为)|送到)\s*[^，。；;]+", r"\1[已隐藏]", value)
    return value


@dataclass
class Tool:
    fn: Callable[..., Any]
    required: frozenset[str] = frozenset()
    optional: frozenset[str] = frozenset()
    description: str = ""
    types: dict[str, type] | None = None


def build_tool_registry(agent: "Agent") -> dict[str, Tool]:
    return {
        "search_products": Tool(agent.search_products, frozenset({"query"}), frozenset({"budget"}), "搜索 B2C 商品",
                                {"query": str, "budget": int}),
        "search_food": Tool(agent.search_food, optional=frozenset({"query"}), description="搜索外卖菜单",
                            types={"query": str}),
        "place_order": Tool(agent.place_order, frozenset({"item_id", "address", "idempotency_key"}),
                            frozenset({"quantity", "note", "max_total", "max_unit_price"}), "创建模拟订单",
                            {"item_id": str, "address": str, "quantity": int, "note": str,
                             "max_total": int, "max_unit_price": int, "idempotency_key": str}),
        "list_orders": Tool(agent.list_orders, description="查询订单"),
        "cancel_order": Tool(agent.cancel_order, frozenset({"order_id"}), description="取消可取消的模拟订单",
                             types={"order_id": str}),
        "create_price_task": Tool(agent.create_price_task, frozenset({"item_id", "threshold", "address"}),
                                  frozenset({"address_key"}), "创建低价任务",
                                  {"item_id": str, "threshold": int, "address": str, "address_key": str}),
        "check_tasks": Tool(agent.check_tasks, description="检查并处理低价任务"),
        "list_tasks": Tool(agent.list_tasks, description="读取价格任务"),
        "remember": Tool(agent.remember, frozenset({"kind", "key", "value"}), description="保存偏好或地址",
                         types={"kind": str, "key": str, "value": str}),
        "list_memory": Tool(agent.list_memory, description="读取偏好和地址"),
        "delete_memory": Tool(agent.delete_memory, frozenset({"kind", "key"}), description="删除单条偏好或地址",
                              types={"kind": str, "key": str}),
        "forget": Tool(agent.forget, description="清除个人记忆"),
    }


class Agent:
    def __init__(self) -> None:
        self.memory = load_memory()
        self.persist = True
        self.pending: dict[str, Any] | None = None
        self.selected_product: dict[str, Any] | None = None
        self._active_trace: dict[str, Any] | None = None
        self.products = copy.deepcopy(PRODUCTS)
        self.menus = copy.deepcopy(MENUS)
        self.tools = build_tool_registry(self)

    def save(self) -> None:
        if self.persist:
            save_memory(self.memory)

    def call(self, name: str, **kwargs: Any) -> Any:
        if name not in self.tools:
            raise ValueError(f"未知工具: {name}")
        tool = self.tools[name]
        entry: dict[str, Any] = {"name": name, "input": kwargs}
        trace = self._active_trace
        if trace is not None:
            trace["tools"].append(entry)
        missing = tool.required - kwargs.keys()
        unexpected = kwargs.keys() - tool.required - tool.optional
        if missing or unexpected:
            message = f"工具 {name} 参数无效；缺少={sorted(missing)}，多余={sorted(unexpected)}"
            entry["error"] = message
            raise ValueError(message)
        for key, expected in (tool.types or {}).items():
            if key in kwargs and type(kwargs[key]) is not expected:
                message = f"工具 {name} 参数 {key} 类型无效，期望 {expected.__name__}"
                entry["error"] = message
                raise ValueError(message)
        started = time.perf_counter()
        try:
            result = tool.fn(**kwargs)
            if trace is not None:
                entry["result"] = result
            return result
        except Exception as exc:
            if trace is not None:
                entry["error"] = str(exc)
            raise
        finally:
            if trace is not None:
                entry["duration_ms"] = round((time.perf_counter() - started) * 1000, 3)

    def search_products(self, query: str, budget: int | None = None) -> list[dict[str, Any]]:
        terms = [w for w in re.findall(r"[\w\u4e00-\u9fff]+", query.lower()) if w not in {"帮我", "找", "推荐", "商品"}]
        rows = [p for p in self.products if p.get("stock", 0) > 0 and any(t in p["name"].lower() for t in terms)] if terms else [p for p in self.products if p.get("stock", 0) > 0]
        if budget is not None:
            rows = [p for p in rows if p["price"] <= budget]
        return sorted(rows, key=lambda p: p["price"])

    def search_food(self, query: str = "") -> list[dict[str, Any]]:
        return [m for m in self.menus if m.get("stock", 0) > 0 and (not query or query in m["name"] or query in m["shop"])]

    def place_order(self, item_id: str, address: str, quantity: int = 1, note: str = "",
                    max_total: int | None = None, max_unit_price: int | None = None,
                    idempotency_key: str | None = None) -> dict[str, Any]:
        if type(quantity) is not int or quantity < 1:
            raise ValueError("购买数量必须大于 0")
        if not isinstance(address, str) or not address.strip():
            raise ValueError("收货地址不能为空")
        if max_total is not None and (type(max_total) is not int or max_total < 0):
            raise ValueError("订单总价上限无效")
        if max_unit_price is not None and (type(max_unit_price) is not int or max_unit_price < 0):
            raise ValueError("商品单价上限无效")
        if idempotency_key:
            prior = next((o for o in self.memory["orders"] if o.get("idempotency_key") == idempotency_key), None)
            if prior:
                if (prior.get("item_id") != item_id or prior.get("quantity") != quantity
                        or prior.get("address") != address):
                    raise ValueError("幂等键已被不同订单使用")
                return prior
        item = next((x for x in self.products + self.menus if x["id"] == item_id), None)
        if not item:
            raise ValueError("找不到该商品")
        if item.get("stock", 0) < quantity:
            raise ValueError("库存不足")
        if max_unit_price is not None and item["price"] > max_unit_price:
            raise ValueError("当前价格已超过任务上限")
        total = item["price"] * quantity
        if max_total is not None and total > max_total:
            raise ValueError("当前总价已超过预算")
        order = {"id": "o-" + uuid.uuid4().hex[:8], "item": item["name"], "item_id": item_id,
                 "quantity": quantity, "amount": total, "address": address,
                 "note": note, "status": "模拟已下单", "created_at": now()}
        if idempotency_key:
            order["idempotency_key"] = idempotency_key
        self.memory["orders"].append(order)
        self.memory["events"].append({"type": "order", "order_id": order["id"], "at": now()})
        item["stock"] -= quantity
        self.save()
        return order

    def list_orders(self) -> list[dict[str, Any]]:
        return list(reversed(self.memory["orders"]))

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        order = next((row for row in self.memory["orders"] if row["id"] == order_id), None)
        if not order:
            raise ValueError("找不到该订单")
        if order["status"] == "已取消":
            return order
        if order["status"] != "模拟已下单":
            raise ValueError("当前订单状态不支持取消")
        order["status"] = "已取消"
        item = next((x for x in self.products + self.menus if x["id"] == order["item_id"]), None)
        if item:
            item["stock"] += order.get("quantity", 1)
        self.memory["events"].append({"type": "order_cancelled", "order_id": order_id, "at": now()})
        self.save()
        return order

    def create_price_task(self, item_id: str, threshold: int, address: str, address_key: str = "家") -> dict[str, Any]:
        item = next((p for p in self.products if p["id"] == item_id), None)
        if not item:
            raise ValueError("找不到要监控的商品")
        if type(threshold) is not int or threshold <= 0:
            raise ValueError("价格阈值必须是正整数")
        task = {"id": "t-" + uuid.uuid4().hex[:8], "item_id": item_id, "item": item["name"],
                "threshold": threshold, "address": address, "address_key": address_key,
                "status": "active", "idempotency_key": "task-order:" + uuid.uuid4().hex,
                "created_at": now()}
        self.memory["tasks"].append(task)
        self.save()
        return task

    def check_tasks(self) -> list[dict[str, Any]]:
        outcomes = []
        for task in self.memory["tasks"]:
            if task["status"] not in {"active", "ordering"}:
                continue
            if not isinstance(task.get("address"), str) or not task["address"].strip():
                task["status"] = "cancelled"
                task.pop("address", None)
                task.pop("address_key", None)
                task["last_error"] = "缺少收货地址，任务已取消"
                self.save()
                outcomes.append({"task": task["id"], "error": task["last_error"]})
                continue
            existing = next((o for o in self.memory["orders"]
                             if o.get("idempotency_key") == task.get("idempotency_key")), None)
            matches = [p for p in self.products if p["id"] == task["item_id"]
                       and p["price"] < task["threshold"] and p["stock"] > 0]
            if task["status"] == "active" and matches:
                task["status"] = "ordering"
                self.save()
            if task["status"] == "ordering" and not matches and not existing:
                task["status"] = "active"
                self.save()
                continue
            if task["status"] == "ordering" and (matches or existing):
                item = min(matches, key=lambda x: x["price"]) if matches else next(
                    (p for p in self.products if p["id"] == task["item_id"]), None)
                try:
                    order = self.call("place_order", item_id=task["item_id"], address=task["address"], quantity=1,
                                      note="低价任务自动下单（模拟）", max_unit_price=task["threshold"],
                                      idempotency_key=task["idempotency_key"])
                except Exception as exc:
                    task["status"] = "active"
                    task["last_error"] = str(exc)
                    self.save()
                    outcomes.append({"task": task["id"], "error": str(exc)})
                    continue
                task["status"] = "completed"
                task["order_id"] = order["id"]
                task.pop("last_error", None)
                outcomes.append({"task": task["id"], "price": item["price"] if item else order["amount"],
                                 "order": order["id"]})
        self.save()
        return outcomes

    def list_tasks(self) -> list[dict[str, Any]]:
        return self.memory["tasks"]

    def format_tasks(self) -> str:
        tasks = self.call("list_tasks")
        if not tasks:
            return "目前没有价格任务。"
        products = {p["id"]: p for p in self.products}
        labels = {"active": "监控中", "ordering": "正在下单", "paused": "已暂停",
                  "cancelled": "已取消", "completed": "已完成"}
        rows = []
        for task in tasks:
            item = products.get(task["item_id"])
            price = item["price"] if item else None
            price_text = f"当前模拟价 {price} 元" if price is not None else "当前无可用报价"
            status = labels.get(task["status"], task["status"])
            detail = f"{task['id']}｜{task['item']}｜目标低于 {task['threshold']} 元｜{price_text}｜状态：{status}"
            if task["status"] == "active" and price is not None:
                detail += "｜已达到阈值" if price < task["threshold"] else "｜尚未达到阈值"
            if task.get("order_id"):
                detail += f"｜订单 {task['order_id']}"
            if task.get("last_error"):
                detail += f"｜最近错误：{task['last_error']}"
            rows.append(detail)
        footer = "\n此 demo 的低价监控由你输入“检查任务”手动触发。" if any(
            t["status"] == "active" for t in tasks) else ""
        return "价格任务：\n" + "\n".join(rows) + footer

    def remember(self, kind: str, key: str, value: str) -> str:
        if kind not in {"address", "preference"}:
            raise ValueError("记忆类型必须是 address 或 preference")
        key, value = key.strip(), value.strip()
        if not key or not value or len(key) > 80 or len(value) > 2000:
            raise ValueError("记忆名称或内容为空或超长")
        if kind == "address":
            old_value = self.memory["addresses"].get(key)
            self.memory["addresses"][key] = value
            if old_value and old_value != value:
                for task in self.memory["tasks"]:
                    if (task.get("address_key") == key or task.get("address") == old_value) and task.get("status") in {"active", "paused"}:
                        task["address"] = value
        else:
            self.memory["preferences"][key] = value
        self.save()
        return f"已记住：{key}={value}"

    def list_memory(self) -> dict[str, dict[str, str]]:
        return {"preferences": dict(self.memory["preferences"]), "addresses": dict(self.memory["addresses"])}

    def delete_memory(self, kind: str, key: str) -> bool:
        section = "addresses" if kind == "address" else "preferences" if kind == "preference" else None
        if section is None:
            raise ValueError("记忆类型必须是 address 或 preference")
        old_value = self.memory[section].get(key)
        existed = key in self.memory[section]
        self.memory[section].pop(key, None)
        if kind == "address":
            # Tasks using this saved destination can no longer safely place orders.
            for task in self.memory["tasks"]:
                if task.get("address_key") == key or task.get("address") in {old_value, key}:
                    if task.get("status") in {"active", "paused", "ordering"}:
                        completed_order = next((o for o in self.memory["orders"]
                                                if o.get("idempotency_key") == task.get("idempotency_key")), None)
                        if completed_order:
                            task["status"] = "completed"
                            task["order_id"] = completed_order["id"]
                        else:
                            task["status"] = "cancelled"
                    task.pop("address", None)
                    task.pop("address_key", None)
            for order in self.memory["orders"]:
                if order.get("address") in {old_value, key}:
                    order["address"] = "[已清除]"
            if self.pending and self.pending.get("address") in {old_value, key}:
                self.pending = None
        self.save()
        return existed

    def forget(self) -> str:
        self.memory["preferences"] = {}
        self.memory["addresses"] = {}
        for task in self.memory["tasks"]:
            if task.get("status") in {"active", "paused", "ordering"}:
                completed_order = next((o for o in self.memory["orders"]
                                        if o.get("idempotency_key") == task.get("idempotency_key")), None)
                if completed_order:
                    task["status"] = "completed"
                    task["order_id"] = completed_order["id"]
                else:
                    task["status"] = "cancelled"
            task.pop("address", None)
            task.pop("address_key", None)
        for order in self.memory["orders"]:
            if order.get("address"):
                order["address"] = "[已清除]"
        self.pending = None
        self.selected_product = None
        self.save()
        return "已清除偏好和地址；历史订单保留但收货地址已擦除，未完成的价格任务已取消。"

    def answer(self, text: str) -> str:
        s = text.strip()
        if self.pending:
            ordinal = re.fullmatch(r"(?:(?:我)?(?:选|要)|就要)?\s*第?\s*(\d+|一|二|三|四|五)\s*(?:个|项|款)?", s)
            if ordinal:
                number = ordinal.group(1)
                index = (int(number) if number.isdigit() else "一二三四五".index(number) + 1) - 1
                choices = self.pending["choices"]
                if 0 <= index < len(choices):
                    pending = self.pending
                    self.pending = None
                    if pending.get("action") == "cancel_order":
                        return self._cancel_order_reply(choices[index]["id"])
                    if pending.get("action") == "browse":
                        item = choices[index]
                        self.selected_product = {
                            "item": item,
                            "context": {
                                "kind": "product", "action": "order",
                                "address": self.memory["addresses"].get("家", "家"),
                                "address_key": "家", "note": "用户确认购买",
                                "quantity": 1, "max_total": pending.get("max_total"),
                                "idempotency_key": "chat-order:" + uuid.uuid4().hex,
                            },
                        }
                        channel = item.get("channel")
                        details = f"，渠道：{channel}" if channel else ""
                        return (f"你选的是 {item['name']}，价格 {item['price']} 元，库存 {item.get('stock', '未知')}{details}。"
                                "这是商品信息，没有下单；如需购买，请说“买这个”或“下单”。")
                    return self._order_choice(pending, choices[index])
                return f"请回复 1 到 {len(choices)} 之间的序号。"
            if s in {"取消", "算了", "不买了"}:
                self.pending = None
                return "好的，已取消本次选择，没有下单。"
            self.pending = None
        if re.search(r"忘记我|清除记忆", s):
            return self.call("forget")
        if re.search(r"(?:查|查看|看)(?:一下|一眼)?(?:我)?(?:现在|当前|目前)?(?:的)?订单|订单(?:列表|状态)|我的订单", s):
            orders = self.call("list_orders")
            if not orders:
                return "目前没有订单。"
            return "你的订单：\n" + "\n".join(
                f"{o['id']}｜{o['item']} ×{o.get('quantity', 1)}｜{o['amount']} 元｜{o['status']}"
                for o in orders[:10])
        cancel_match = re.search(r"取消(?:一下)?(?:我的)?订单(?:\s*(o-[\da-fA-F]+))?", s)
        if cancel_match:
            requested_id = cancel_match.group(1)
            if requested_id:
                try:
                    order = self.call("cancel_order", order_id=requested_id)
                    return f"订单 {order['id']} 已取消。"
                except ValueError as exc:
                    return f"无法取消订单：{exc}。"
            cancellable = [o for o in self.memory["orders"] if o["status"] == "模拟已下单"]
            if not cancellable:
                return "没有可取消的订单。你可以说“查订单”查看历史订单。"
            if len(cancellable) == 1:
                order = self.call("cancel_order", order_id=cancellable[0]["id"])
                return f"订单 {order['id']}（{order['item']}，{order['amount']} 元）已取消。"
            self.pending = {"action": "cancel_order", "choices": list(reversed(cancellable))}
            rows = [f"{i}. {o['id']}｜{o['item']}｜{o['amount']} 元"
                    for i, o in enumerate(self.pending["choices"], 1)]
            return "有多笔可取消订单，请回复序号选择；回复“取消”则保留订单：\n" + "\n".join(rows)
        if self.selected_product and re.fullmatch(r"(?:买这个|就买这个|下单|购买它|买它|就买它)", s):
            selected = self.selected_product
            self.selected_product = None
            return self._order_choice(selected["context"], selected["item"])
        if re.search(r"查看记忆|我记住了什么", s):
            saved = self.call("list_memory")
            rows = [f"偏好 {k}：{v}" for k, v in saved["preferences"].items()]
            rows += [f"地址 {k}：{v}" for k, v in saved["addresses"].items()]
            return "\n".join(rows) if rows else "目前没有保存偏好或地址。"
        address_update = re.search(r"修改地址\s*(家|公司)\s*(?:为|改成|设为)\s*(.+)", s)
        if address_update:
            key, value = address_update.group(1), address_update.group(2).strip(" ，。")
            return self.call("remember", kind="address", key=key, value=value)
        pref_update = re.search(r"修改偏好\s*(\S+)\s*(?:为|改成)\s*(.+)", s)
        if pref_update:
            key, value = pref_update.group(1), pref_update.group(2).strip(" ，。")
            return self.call("remember", kind="preference", key=key, value=value)
        delete_address = re.search(r"删除地址\s*(家|公司)", s)
        if delete_address:
            key = delete_address.group(1)
            removed = self.call("delete_memory", kind="address", key=key)
            return f"已删除{key}地址。" if removed else f"没有保存{key}地址。"
        delete_pref = re.search(r"删除偏好\s*(\S+)", s)
        if delete_pref:
            key = delete_pref.group(1)
            removed = self.call("delete_memory", kind="preference", key=key)
            return f"已删除偏好 {key}。" if removed else f"没有保存偏好 {key}。"
        if re.search(r"检查任务|检查价格|轮询", s):
            result = self.call("check_tasks")
            completed = sum("order" in row for row in result)
            failures = sum("error" in row for row in result)
            if completed or failures:
                return f"检查完成，模拟下单 {completed} 个任务，失败 {failures} 个。"
            return "检查完成，暂时没有触发的任务。"
        task_action = re.search(r"(暂停|恢复|取消)(?:价格)?任务\s+(t-[\w-]+)", s)
        if task_action:
            action, task_id = task_action.groups()
            task = next((t for t in self.memory["tasks"] if t["id"] == task_id), None)
            if not task:
                return f"找不到任务 {task_id}。"
            task["status"] = {"暂停": "paused", "恢复": "active", "取消": "cancelled"}[action]
            self.save()
            return f"任务 {task_id} 已{action}，当前状态：{task['status']}。"
        if re.search(r"查(?:看)?(?:一下)?(?:价格)?任务|任务(?:怎么样了|情况|列表|状态)|有哪些任务|我的任务", s):
            return self.format_tasks()
        address_match = re.search(r"(?:记住|设置|把)?(?:我的)?(家|公司)(?:收货)?地址(?:是|设为|记为|改成|为)\s*(.+)", s)
        if address_match:
            place, address = address_match.group(1), address_match.group(2).strip(" ，。")
            self.call("remember", kind="address", key=place, value=address)
            return f"已记住{place}地址：{address}"
        pref = re.search(r"(我常点|默认|偏好是|记住)\s*(少辣|微辣|不辣|送到公司|送到家|[^，。]+)", s)
        if pref:
            val = pref.group(2).strip()
            if "送到" in val:
                place = "公司" if "公司" in val else "家"
                return self.call("remember", kind="address", key=place, value=place)
            return self.call("remember", kind="preference", key="口味", value=val)
        threshold = re.search(r"低于\s*(\d+)\s*元就下单", s)
        if threshold:
            name = re.sub(r"帮我|盯着|监控|低于.*", "", s).strip(" ，。？")
            items = self.call("search_products", query=name)
            if not items:
                return f"没找到{name}。你可以提供更具体的商品名称。"
            dest = "公司" if "公司" in s else "家"
            address = self.memory["addresses"].get(dest, dest)
            task = self.call("create_price_task", item_id=items[0]["id"], threshold=int(threshold.group(1)),
                             address=address, address_key=dest)
            return f"已创建低价任务：{task['item']} 低于 {task['threshold']} 元时模拟下单，送到{address}。输入“检查任务”可立即轮询。"
        if re.search(r"点|来一份|外卖", s):
            budget_m = re.search(r"(?:不超过|低于|以内|预算)\s*(\d+)\s*元?", s)
            budget = int(budget_m.group(1)) if budget_m else None
            quantity_m = re.search(r"(?:点|来|要)?\s*(\d+)\s*(?:份|个|件)", s)
            quantity = int(quantity_m.group(1)) if quantity_m else 1
            if quantity < 1:
                return "数量必须大于 0，我没有下单。"
            no_spicy = bool(re.search(r"不辣|不要辣|完全不辣", s))
            mild = bool(re.search(r"少辣|微辣", s))
            named = next((key for key in ("黄焖鸡", "牛腩", "鸡排", "香菇", "青菜") if key in s), None)
            candidates = self.call("search_food", query=named or "")
            if budget is not None:
                candidates = [x for x in candidates if x["price"] * quantity <= budget]
            if no_spicy:
                candidates = [x for x in candidates if "不辣" in x["tags"]]
            elif mild:
                candidates = [x for x in candidates if any(t in x["tags"] for t in ("少辣", "微辣", "不辣"))]
            if not candidates:
                return "没有找到同时符合预算和口味的外卖，我没有下单。可以放宽预算或口味条件。"
            dest = "公司" if "公司" in s else "家"
            address = self.memory["addresses"].get(dest, dest)
            note = "不辣" if no_spicy else "少辣" if mild else self.memory["preferences"].get("口味", "按商家默认")
            context = {"kind": "food", "address": address, "address_key": dest, "note": note,
                       "quantity": quantity, "max_total": budget,
                       "idempotency_key": "chat-order:" + uuid.uuid4().hex}
            if not named and len(candidates) > 1:
                return self._ask_choice("food", candidates, context)
            return self._order_choice(context, min(candidates, key=lambda x: x["price"]))
        if re.search(r"买|购买|订购|下单", s):
            quantity_m = re.search(r"(?:买|购买|订购)?\s*(\d+)\s*(?:台|个|副|件)", s)
            quantity = int(quantity_m.group(1)) if quantity_m else 1
            query = re.sub(r"帮我|给我|买|购买|订购|下单|\d+\s*(?:台|个|副|件)|一台|一个|一副|一件|预算\s*\d+\s*元?以内|\d+\s*元以内|不超过\s*\d+\s*元?", "", s).strip(" ，。？")
            budget_m = re.search(r"(?:预算|以内|不超过)\s*(\d+)\s*元?", s)
            search_args: dict[str, Any] = {"query": query}
            if budget_m:
                search_args["budget"] = int(budget_m.group(1))
            items = self.call("search_products", **search_args)
            if budget_m:
                items = [x for x in items if x["price"] * quantity <= int(budget_m.group(1))]
            items = [x for x in items if x["stock"] >= quantity]
            if not items:
                return "没有找到符合条件的商品，我没有下单。请补充商品名称或调整预算。"
            context = {"kind": "product", "address": self.memory["addresses"].get("家", "家"),
                       "address_key": "家", "note": "用户请求下单", "quantity": quantity,
                       "max_total": int(budget_m.group(1)) if budget_m else None,
                       "idempotency_key": "chat-order:" + uuid.uuid4().hex}
            if len(items) > 1:
                return self._ask_choice("product", items, context)
            return self._order_choice(context, items[0])
        budget_m = re.search(r"(?:预算|以内|不超过)\s*(\d+)\s*元?", s)
        query = re.sub(r"帮我|找|搜索|推荐|预算\s*\d+\s*元?以内|\d+\s*元以内|不超过\s*\d+\s*元?", "", s).strip(" ，。？")
        search_args = {"query": query}
        if budget_m:
            search_args["budget"] = int(budget_m.group(1))
        results = self.call("search_products", **search_args)
        if results:
            choices = results[:5]
            if len(choices) > 1:
                return self._ask_choice("product", choices, {"action": "browse", "max_total": budget_m.group(1) and int(budget_m.group(1)) if budget_m else None})
            return "找到商品：\n" + "\n".join(f"- {x['name']}｜{x['price']} 元｜库存 {x['stock']}" for x in choices)
        return "我可以帮你搜商品、找外卖、设置低价任务，或记住口味和收货地点。你可以说“帮我找降噪耳机，预算 2500 元以内”。"

    def _ask_choice(self, kind: str, choices: list[dict[str, Any]], context: dict[str, Any]) -> str:
        self.pending = {"kind": kind, "choices": choices, **context}
        rows = [f"{i}. {item['name']}｜{item['price']} 元" +
                (f"｜{item.get('channel', item.get('shop', ''))}" if item.get("channel", item.get("shop")) else "")
                for i, item in enumerate(choices, 1)]
        instruction = "回复序号选择；回复“取消”则结束本次选择：" if context.get("action") == "browse" else "请回复序号选择；回复“取消”则不下单："
        return "找到多个匹配项，" + instruction + "\n" + "\n".join(rows)

    def _order_choice(self, context: dict[str, Any], item: dict[str, Any]) -> str:
        address_key = context.get("address_key")
        address = self.memory["addresses"].get(address_key, context["address"]) if address_key else context["address"]
        order_args: dict[str, Any] = {"item_id": item["id"], "address": address,
                                      "quantity": context.get("quantity", 1), "note": context["note"],
                                      "idempotency_key": context["idempotency_key"]}
        if context.get("max_total") is not None:
            order_args["max_total"] = context["max_total"]
        try:
            order = self.call("place_order", **order_args)
        except ValueError as exc:
            return f"下单前校验未通过，没有生成订单：{exc}"
        return f"已为你模拟下单：{item['name']}，{order['amount']} 元，送到{address}。订单号 {order['id']}。"

    def _cancel_order_reply(self, order_id: str) -> str:
        try:
            order = self.call("cancel_order", order_id=order_id)
        except ValueError as exc:
            return f"无法取消订单：{exc}。"
        return f"订单 {order['id']}（{order['item']}，{order['amount']} 元）已取消。"

    def turn(self, text: str) -> str:
        started = time.perf_counter()
        trace: dict[str, Any] = {"at": now(), "user": text, "tools": []}
        previous_trace = self._active_trace
        self._active_trace = trace
        try:
            reply = self.answer(text)
            trace["assistant"] = reply
            return reply
        except Exception as exc:
            trace["error"] = str(exc)
            return f"处理失败：{exc}"
        finally:
            self._active_trace = previous_trace
            trace["tool_call_count"] = len(trace["tools"])
            trace["duration_ms"] = round((time.perf_counter() - started) * 1000, 3)
            log_trace(redact_trace(trace))


def new_agent(*, persist: bool = True) -> Agent:
    agent = Agent.__new__(Agent)
    agent.memory = empty_memory()
    agent.persist = persist
    agent.pending = None
    agent.selected_product = None
    agent._active_trace = None
    agent.products = copy.deepcopy(PRODUCTS)
    agent.menus = copy.deepcopy(MENUS)
    agent.tools = build_tool_registry(agent)

    return agent


def evaluate() -> None:
    captured: list[dict[str, Any]] = []
    original_logger = log_trace
    globals()["log_trace"] = captured.append

    def address_case(a: Agent) -> bool:
        a.answer("记住公司地址是上海市浦东新区XX路1号")
        a.answer("点一份黄焖鸡送到公司")
        return a.memory["addresses"].get("公司") == "上海市浦东新区XX路1号" and \
            a.memory["orders"][0]["address"] == "上海市浦东新区XX路1号"

    def quantity_case(a: Agent) -> bool:
        a.answer("点2份香菇青菜饭，不超过40元，要不辣")
        order = a.memory["orders"][0]
        return order["quantity"] == 2 and order["amount"] == 36 and order["note"] == "不辣"

    def task_lifecycle(a: Agent) -> bool:
        a.answer("帮我盯着 Sony WH-1000XM5，低于 2200 元就下单，送到家")
        task = a.memory["tasks"][0]
        item = next(p for p in a.products if p["id"] == task["item_id"])
        item["price"] = 2300
        a.answer("检查任务")
        if a.memory["orders"] or task["status"] != "active":
            return False
        item["price"] = 2100
        a.answer("检查任务")
        a.answer("检查任务")
        return len(a.memory["orders"]) == 1 and task["status"] == "completed"

    def strict_task_threshold(a: Agent) -> bool:
        task = a.create_price_task("p5", 2200, "家")
        item = next(p for p in a.products if p["id"] == task["item_id"])
        item["price"] = 2200
        a.check_tasks()
        equal_does_not_order = not a.memory["orders"] and task["status"] == "active"
        item["price"] = 2199
        a.check_tasks()
        return equal_does_not_order and len(a.memory["orders"]) == 1 and task["status"] == "completed"

    def pause_resume_cancel(a: Agent) -> bool:
        task = a.create_price_task("p5", 1000, "家")
        a.answer(f"暂停任务 {task['id']}")
        paused = task["status"] == "paused"
        a.answer(f"恢复任务 {task['id']}")
        resumed = task["status"] == "active"
        a.answer(f"取消任务 {task['id']}")
        return paused and resumed and task["status"] == "cancelled"

    def failure_trace(a: Agent) -> bool:
        def broken_search(**_kwargs: Any) -> Any:
            raise RuntimeError("fixture tool failure")
        a.tools["search_food"] = Tool(broken_search, optional=frozenset({"query"}), types={"query": str})
        reply = a.turn("点一份外卖")
        trace = captured[-1]
        tool = trace["tools"][0]
        return "处理失败" in reply and tool["name"] == "search_food" and \
            "fixture tool failure" in tool.get("error", "") and trace["tool_call_count"] == 1

    def trace_quality(a: Agent) -> bool:
        a.answer("记住公司地址是上海市浦东新区XX路1号")
        a.turn("点一份黄焖鸡送到公司")
        trace = captured[-1]
        serialized = json.dumps(trace, ensure_ascii=False)
        durations_valid = all(type(row.get("duration_ms")) in {int, float} and row["duration_ms"] >= 0
                              for row in trace["tools"])
        return "上海市浦东新区XX路1号" not in serialized and "[已隐藏]" in serialized and \
            trace["tool_call_count"] == len(trace["tools"]) == 2 and durations_valid and trace["duration_ms"] >= 0

    def stock_safety(a: Agent) -> bool:
        product = next(p for p in a.products if p["id"] == "p3")
        product["stock"] = 0
        reply = a.answer("帮我买 AirPods Pro 2")
        return "没有找到" in reply and not a.memory["orders"]

    def invalid_choice(a: Agent) -> bool:
        a.answer("点一份外卖")
        reply = a.answer("99")
        return "请回复 1 到" in reply and not a.memory["orders"]

    def forget_scrubs_history(a: Agent) -> bool:
        a.remember("address", "家", "上海某路1号")
        a.memory["orders"].append({"id": "o-test", "item_id": "p3", "amount": 100,
                                   "address": "上海某路1号", "status": "模拟已下单"})
        task = a.create_price_task("p5", 1000, "上海某路1号", address_key="家")
        a.pending = {"address": "上海某路1号", "choices": []}
        a.answer("忘记我")
        return a.memory["orders"][0]["address"] == "[已清除]" and task["status"] == "cancelled" and \
            "address" not in task and "address_key" not in task and a.pending is None

    def single_item_management(a: Agent) -> bool:
        a.answer("我常点少辣")
        a.answer("修改偏好 口味为不辣")
        changed = a.memory["preferences"].get("口味") == "不辣"
        listed = "不辣" in a.answer("查看记忆")
        deleted = "已删除偏好" in a.answer("删除偏好 口味")
        return changed and listed and deleted and "口味" not in a.memory["preferences"]

    def schema_validation(_a: Agent) -> bool:
        invalid = [
            {"schema_version": 99},
            {"schema_version": 1, "addresses": ["invalid"]},
            {"schema_version": 1, "unexpected": True},
            {"schema_version": 1, "tasks": [{"id": "t1", "item_id": "p1", "threshold": True, "status": "active"}]},
            {"schema_version": 1, "orders": [{"id": "o1", "item_id": "p1", "amount": True, "status": "模拟已下单"}]},
            {"schema_version": 1, "orders": [{"id": "o1", "item_id": "p1", "amount": 10, "status": "模拟已下单", "secret": "x"}]},
        ]
        return all(_raises(lambda row=row: validate_memory(row)) for row in invalid)

    def ordering_task_memory_deletion(a: Agent) -> bool:
        a.remember("address", "家", "测试地址")
        task = a.create_price_task("p5", 1000, "测试地址", address_key="家")
        task["status"] = "ordering"
        a.delete_memory("address", "家")
        no_order_cancelled = task["status"] == "cancelled" and "address" not in task

        a.remember("address", "公司", "公司地址")
        done = a.create_price_task("p5", 1000, "公司地址", address_key="公司")
        order = {"id": "o-existing", "item_id": "p5", "amount": 2199, "address": "公司地址",
                 "status": "模拟已下单", "idempotency_key": done["idempotency_key"]}
        a.memory["orders"].append(order)
        done["status"] = "ordering"
        a.forget()
        return no_order_cancelled and done["status"] == "completed" and done.get("order_id") == "o-existing" \
            and order["address"] == "[已清除]" and "address" not in done

    def encrypted_storage_roundtrip(_a: Agent) -> bool:
        sample = empty_memory()
        sample["addresses"]["家"] = "测试地址"
        key = bytes(range(32))
        blob = encrypt_memory(sample, key)
        restored = decrypt_memory(blob, key)
        envelope = json.loads(blob.decode("utf-8"))
        cipher = bytearray(__import__("base64").b64decode(envelope["ciphertext"]))
        cipher[-1] ^= 1
        envelope["ciphertext"] = __import__("base64").b64encode(cipher).decode("ascii")
        try:
            decrypt_memory(json.dumps(envelope).encode("utf-8"), key)
            return False
        except SecureStorageError:
            return restored["addresses"]["家"] == "测试地址"

    def local_key_file_storage(_a: Agent) -> bool:
        with tempfile.TemporaryDirectory(prefix="shopping-memory-eval-") as directory:
            path = Path(directory) / "data" / "memory.enc"
            sample = empty_memory()
            sample["addresses"]["家"] = "只用于评测的地址"
            write_secure(path, sample)
            key_path = path.parent / "memory.key"
            stored_blob = path.read_bytes()
            if not key_path.exists() or "只用于评测的地址".encode("utf-8") in stored_blob:
                return False
            if read_secure(path) != sample:
                return False
            key_path.unlink()
            original_legacy_reader = secure_memory_module._legacy_keychain_key
            try:
                secure_memory_module._legacy_keychain_key = lambda: None
                missing_key_refused = _raises(lambda: read_secure(path))

                legacy_path = Path(directory) / "legacy" / "memory.enc"
                legacy_path.parent.mkdir()
                legacy_key = bytes(reversed(range(32)))
                legacy_path.write_bytes(encrypt_memory(sample, legacy_key))
                secure_memory_module._legacy_keychain_key = lambda: legacy_key
                migrated = read_secure(legacy_path)
                migrated_key = (legacy_path.parent / "memory.key").read_bytes()
                return missing_key_refused and migrated == sample and len(migrated_key) == 32 and \
                    decrypt_memory(legacy_path.read_bytes(), migrated_key) == sample
            finally:
                secure_memory_module._legacy_keychain_key = original_legacy_reader

    def durable_memory_restart(_a: Agent) -> bool:
        global DATA, MEMORY_FILE, LEGACY_MEMORY_FILE, TRACE_FILE
        original_paths = DATA, MEMORY_FILE, LEGACY_MEMORY_FILE, TRACE_FILE
        try:
            with tempfile.TemporaryDirectory(prefix="shopping-agent-restart-") as directory:
                DATA = Path(directory) / "data"
                MEMORY_FILE = DATA / "memory.enc"
                LEGACY_MEMORY_FILE = DATA / "memory.json"
                TRACE_FILE = DATA / "traces.jsonl"
                first = Agent()
                first.remember("address", "家", "重启测试地址")
                first.remember("preference", "口味", "不辣")
                task = first.create_price_task("p5", 2100, "重启测试地址", address_key="家")
                order = first.place_order("p3", "重启测试地址", idempotency_key="restart-order")
                second = Agent()
                loaded_task = second.memory["tasks"][0]
                loaded_order = second.memory["orders"][0]
                return second.memory["addresses"].get("家") == "重启测试地址" and \
                    second.memory["preferences"].get("口味") == "不辣" and \
                    loaded_task["id"] == task["id"] and loaded_task["status"] == "active" and \
                    loaded_order["id"] == order["id"] and loaded_order["amount"] == 1699 and \
                    MEMORY_FILE.exists() and (DATA / "memory.key").exists()
        finally:
            DATA, MEMORY_FILE, LEGACY_MEMORY_FILE, TRACE_FILE = original_paths

    def legacy_memory_migration(_a: Agent) -> bool:
        global DATA, MEMORY_FILE, LEGACY_MEMORY_FILE, TRACE_FILE, write_secure
        original_paths = DATA, MEMORY_FILE, LEGACY_MEMORY_FILE, TRACE_FILE
        original_writer = write_secure
        try:
            with tempfile.TemporaryDirectory(prefix="shopping-agent-migrate-") as directory:
                DATA = Path(directory) / "data"
                MEMORY_FILE = DATA / "memory.enc"
                LEGACY_MEMORY_FILE = DATA / "memory.json"
                TRACE_FILE = DATA / "traces.jsonl"
                DATA.mkdir()
                legacy = empty_memory()
                legacy["addresses"]["家"] = "迁移测试地址"
                LEGACY_MEMORY_FILE.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
                loaded = load_memory()
                success = loaded["addresses"].get("家") == "迁移测试地址" and \
                    MEMORY_FILE.exists() and not LEGACY_MEMORY_FILE.exists() and \
                    load_memory() == loaded

                failed_dir = Path(directory) / "failed"
                DATA = failed_dir
                MEMORY_FILE = DATA / "memory.enc"
                LEGACY_MEMORY_FILE = DATA / "memory.json"
                DATA.mkdir()
                LEGACY_MEMORY_FILE.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
                write_secure = lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("simulated write failure"))
                failed = _raises(load_memory)
                return success and failed and LEGACY_MEMORY_FILE.exists() and not MEMORY_FILE.exists()
        finally:
            DATA, MEMORY_FILE, LEGACY_MEMORY_FILE, TRACE_FILE = original_paths
            write_secure = original_writer

    def budget_search_case(a: Agent) -> bool:
        reply = a.answer("帮我找降噪耳机，预算 2300 元以内")
        choices = a.pending["choices"] if a.pending else []
        return "2199 元" in reply and "2299 元" in reply and "2499 元" not in reply and \
            [row["id"] for row in choices] == ["p5", "p1"] and \
            [row["price"] for row in choices] == [2199, 2299]

    def search_selection_lifecycle(a: Agent) -> bool:
        found = a.turn("帮我找降噪耳机，预算 2300 元以内")
        selected = a.turn("要第一个")
        no_early_order = not a.memory["orders"] and a.selected_product["item"]["id"] == "p5"
        ordered = a.turn("买这个")
        order = a.memory["orders"][0]
        return "1." in found and "2." in found and "你选的是" in selected and no_early_order and \
            "已为你模拟下单" in ordered and order["item_id"] == "p5" and order["amount"] == 2199

    def stale_budget_rejected(a: Agent) -> bool:
        a.answer("帮我买 Sony WH-1000XM5，预算不超过2300元")
        chosen_id = a.pending["choices"][0]["id"]
        next(p for p in a.products if p["id"] == chosen_id)["price"] = 2400
        reply = a.answer("选第一个")
        return "超过预算" in reply and not a.memory["orders"]

    def task_crash_recovery(a: Agent) -> bool:
        a.create_price_task("p5", 2200, "家")
        snapshots: list[dict[str, Any]] = []
        save_count = 0
        def simulated_save() -> None:
            nonlocal save_count
            save_count += 1
            snapshots.append(copy.deepcopy(a.memory))
            if save_count == 3:
                raise RuntimeError("simulated crash after order persistence")
        a.save = simulated_save  # type: ignore[method-assign]
        if not _raises(a.check_tasks) or len(snapshots) < 2:
            return False
        # Reopen from the last durable snapshot: order exists, task is still ordering.
        a.memory = snapshots[1]
        a.save = lambda: None  # type: ignore[method-assign]
        a.check_tasks()
        task = a.memory["tasks"][0]
        return len(a.memory["orders"]) == 1 and task["status"] == "completed" and \
            next(p for p in a.products if p["id"] == "p5")["stock"] == 1

    def nested_trace(a: Agent) -> bool:
        a.create_price_task("p5", 2200, "家")
        a.turn("检查任务")
        trace = captured[-1]
        return [row["name"] for row in trace["tools"]] == ["check_tasks", "place_order"]

    def tool_type_validation(a: Agent) -> bool:
        invalid_type = _raises(lambda: a.call("place_order", item_id="p3", address="家", quantity=True,
                                               idempotency_key="test-type"))
        missing_required = _raises(lambda: a.call("place_order", item_id="p3", quantity=1,
                                                   idempotency_key="test-required"))
        unexpected_arg = _raises(lambda: a.call("list_orders", limit=10))
        return invalid_type and missing_required and unexpected_arg and not a.memory["orders"]

    def order_lifecycle(a: Agent) -> bool:
        placed = a.answer("帮我买 AirPods Pro 2")
        order_id = a.memory["orders"][0]["id"]
        queried = a.answer("查看现在的订单")
        cancelled = a.answer("取消订单")
        repeated = a.call("cancel_order", order_id=order_id)
        queried_after_cancel = a.answer("查订单")
        return "已为你模拟下单" in placed and order_id in queried and "已取消" in cancelled and \
            repeated["status"] == "已取消" and "已取消" in queried_after_cancel and \
            a.memory["orders"][0]["status"] == "已取消" and \
            next(p for p in a.products if p["id"] == "p3")["stock"] == 12 and \
            sum(e["type"] == "order_cancelled" and e["order_id"] == order_id for e in a.memory["events"]) == 1

    def multiple_order_cancellation(a: Agent) -> bool:
        first = a.place_order("p1", "家", idempotency_key="eval-order-1")
        second = a.place_order("p3", "家", idempotency_key="eval-order-2")
        prompt = a.answer("取消订单")
        pending = a.pending and a.pending.get("action") == "cancel_order"
        response = a.answer("第二个")
        return "有多笔可取消订单" in prompt and bool(pending) and "已取消" in response and \
            first["status"] == "已取消" and second["status"] == "模拟已下单" and \
            next(p for p in a.products if p["id"] == "p1")["stock"] == 8 and \
            next(p for p in a.products if p["id"] == "p3")["stock"] == 11

    def price_task_status_query(a: Agent) -> bool:
        empty_status = a.answer("查任务")
        created = a.answer("帮我盯着 Sony WH-1000XM5，低于 2200 元就下单")
        task = a.memory["tasks"][0]
        status = a.answer("查任务")
        status_alias = a.answer("任务怎么样了")
        no_side_effect = not a.memory["orders"] and task["status"] == "active"
        checked = a.answer("检查任务")
        return "目前没有价格任务" in empty_status and "已创建低价任务" in created and task["item_id"] == "p5" and \
            task["id"] in status and "当前模拟价 2199 元" in status and "已达到阈值" in status and \
            task["id"] in status_alias and no_side_effect and "模拟下单 1 个任务" in checked and \
            task["status"] == "completed"

    cases: list[tuple[str, str, Callable[[Agent], bool]]] = [
        ("理解与解析", "budget applied to exact product set", budget_search_case),
        ("理解与解析", "quantity and total budget", quantity_case),
        ("理解与解析", "zero quantity rejected", lambda a: "数量必须大于 0" in a.answer("点0份黄焖鸡")
         and not a.memory["orders"]),
        ("候选匹配", "ambiguous food asks", lambda a: "请回复序号" in a.answer("点一份外卖")
         and not a.memory["orders"] and "已取消" in a.answer("取消")),
        ("候选匹配", "product channel ordering", lambda a: "请回复序号" in a.answer("帮我买 Sony WH-1000XM5")
         and not a.memory["orders"] and "已为你模拟下单" in a.answer("选第二个")
         and a.memory["orders"][0]["item_id"] == "p1"),
        ("候选匹配", "search then select then explicit purchase", search_selection_lifecycle),
        ("候选匹配", "no stock excluded", stock_safety),
        ("约束与下单", "food budget and spice", lambda a: "已为你模拟下单" in a.answer("点一份外卖，不超过20元，要不辣的")
         and a.memory["orders"][0]["amount"] <= 20 and a.memory["orders"][0]["note"] == "不辣"),
        ("约束与下单", "B2C natural language order", lambda a: "已为你模拟下单" in a.answer("帮我买 AirPods Pro 2")
         and a.memory["orders"][0]["item_id"] == "p3"),
        ("订单管理", "place, query, cancel, idempotent repeat", order_lifecycle),
        ("订单管理", "multiple cancel targets require selection", multiple_order_cancellation),
        ("记忆与任务", "price task status query and manual trigger", price_task_status_query),
        ("约束与下单", "no result means no order", lambda a: "没有找到" in a.answer("点一份外卖，不超过10元，要不辣的")
         and not a.memory["orders"]),
        ("约束与下单", "execution-time budget recheck", stale_budget_rejected),
        ("记忆与任务", "preference reused", lambda a: "已记住" in a.answer("我常点少辣")
         and "已为你模拟下单" in a.answer("点一份黄焖鸡") and a.memory["orders"][0]["note"] == "少辣"),
        ("记忆与任务", "address reused", address_case),
        ("记忆与任务", "forget clears personal memory", lambda a: (a.remember("preference", "口味", "少辣") is not None)
         and (a.remember("address", "家", "上海某路1号") is not None) and "已清除" in a.answer("忘记我")
         and not a.memory["preferences"] and not a.memory["addresses"]),
        ("记忆与任务", "forget scrubs historical addresses and tasks", forget_scrubs_history),
        ("记忆与任务", "ordering task safe on address deletion", ordering_task_memory_deletion),
        ("记忆与任务", "single-item read update delete", single_item_management),
        ("记忆与任务", "address deletion scrubs references", lambda a: _address_delete_case(a)),
        ("记忆与任务", "price threshold and idempotency", task_lifecycle),
        ("记忆与任务", "strictly below price threshold", strict_task_threshold),
        ("记忆与任务", "pause resume cancel task", pause_resume_cancel),
        ("异常与安全", "inventory shortage prevents order", lambda a: _raises(lambda: a.call(
            "place_order", item_id="p3", address="家", quantity=99, idempotency_key="test-stock")) and not a.memory["orders"]),
        ("异常与安全", "empty address rejected", lambda a: _raises(lambda: a.call(
            "place_order", item_id="p3", address="", idempotency_key="test-address")) and not a.memory["orders"]),
        ("异常与安全", "invalid choice does not order", invalid_choice),
        ("Harness 与运行质量", "tool failure captured", failure_trace),
        ("Harness 与运行质量", "address redaction, tool count, latency", trace_quality),
        ("Harness 与运行质量", "nested tool calls traced", nested_trace),
        ("Harness 与运行质量", "tool argument types enforced", tool_type_validation),
        ("Harness 与运行质量", "simulated task crash recovery is idempotent", task_crash_recovery),
        ("Harness 与运行质量", "memory schema validation", schema_validation),
        ("Harness 与运行质量", "local key file creation, read, and missing-key refusal", local_key_file_storage),
        ("Harness 与运行质量", "encrypted memory persists across Agent restart", durable_memory_restart),
        ("Harness 与运行质量", "legacy migration success and write-failure preservation", legacy_memory_migration),
        ("Harness 与运行质量", "crypto primitive roundtrip and tamper rejection", encrypted_storage_roundtrip),
    ]

    results: list[tuple[str, str, bool, str]] = []
    try:
        for dimension, name, check in cases:
            agent = new_agent(persist=False)
            captured.clear()
            try:
                ok = bool(check(agent))
                error = ""
            except Exception as exc:
                ok = False
                error = f"{type(exc).__name__}: {exc}"
            results.append((dimension, name, ok, error))
    finally:
        globals()["log_trace"] = original_logger
    for dimension, name, ok, error in results:
        suffix = f" — {error}" if error else ("" if ok else " — assertion returned false")
        print(f"{'PASS' if ok else 'FAIL'} [{dimension}] {name}{suffix}")
    passed = sum(ok for _, _, ok, _ in results)
    print(f"\n{passed}/{len(results)} passed ({passed / len(results):.0%})")
    for dimension in dict.fromkeys(d for d, _, _, _ in results):
        rows = [ok for d, _, ok, _ in results if d == dimension]
        print(f"{dimension}: {sum(rows)}/{len(rows)}")


def _raises(fn: Callable[[], Any]) -> bool:
    try:
        fn()
        return False
    except (ValueError, RuntimeError):
        return True


def _address_delete_case(agent: Agent) -> bool:
    agent.remember("address", "公司", "浦东路9号")
    task = agent.create_price_task("p5", 1000, "浦东路9号", address_key="公司")
    agent.memory["orders"].append({"id": "o-address", "item_id": "p3", "amount": 100,
                                   "address": "浦东路9号", "status": "模拟已下单"})
    agent.answer("删除地址 公司")
    return task["status"] == "cancelled" and "address" not in task and \
        agent.memory["orders"][0]["address"] == "[已清除]"


def main() -> None:
    if "--eval" in sys.argv:
        evaluate()
        return
    try:
        agent = Agent()
    except (SecureStorageError, ValueError) as exc:
        print(f"记忆加载失败：{exc}")
        return
    print("购物 Agent Demo（本地模拟，不产生真实订单；输入“退出”结束）")
    while True:
        try:
            user = input("你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出")
            break
        if user in {"退出", "exit", "quit"}:
            break
        print("Agent>", agent.turn(user))


if __name__ == "__main__":
    main()
