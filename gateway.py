"""Optional, stdlib-only API gateway for the local Strata engine."""

import base64
import datetime
import hashlib
import http.client
import json
import secrets
import shutil
import socket
import threading
import time
import urllib.parse
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from gateway_db import Store
from pricing import (DEFAULT_ESTIMATE_PRICING, PRICING_PRESETS, QUOTA_PRICING,
                     cost as pricing_cost, get_pricing, public_presets)


DEFAULT_CONFIG = {
    "enabled": False,
    "port": 18080,
    "public_url": "",
    "key_hash": "",
    "key_id": "",
    "keys": [],
    "quota_version": 3,
    "rate_per_min": 30,
    "daily_tokens": 1000000,
    "max_body_bytes": 4194304,
    "max_tokens": 8192,
    "short_queue_tokens": 262144,
    "long_queue_tokens": 2097152,
    "long_context_threshold": 32768,
    "store_content": False,
    "content_max_chars": 0,
    "queue_timeout_s": 30,
    "upstream_timeout_s": 1800,
    "low_resource": False,
    "low_resource_model": "",
    "low_resource_return_model": "",
    "low_resource_max_tokens": 32768,
    "low_resource_context_tokens": 65536,
    "estimate_pricing": DEFAULT_ESTIMATE_PRICING,
}

LIMITS = {
    "port": (1024, 65535),
    "rate_per_min": (1, 1000),
    "max_body_bytes": (65536, 67108864),
    "max_tokens": (1, 131072),
    "short_queue_tokens": (1024, 268435456),
    "long_queue_tokens": (1024, 268435456),
    "long_context_threshold": (1024, 1048576),
    "content_max_chars": (0, 4000000),
    "queue_timeout_s": (1, 300),
    "upstream_timeout_s": (30, 86400),
    "low_resource_max_tokens": (1, 32768),
    "low_resource_context_tokens": (1024, 262144),
}

ALLOWED_ROUTES = {
    ("GET", "/v1/models"),
    ("POST", "/v1/chat/completions"),
    ("POST", "/v1/messages"),
}

# A waiter re-checks the queue at least this often. Waiting only on notify_all()
# leaves the whole queue stalled until its 300 s deadline whenever a wakeup is
# missed or the smallest ticket belongs to a thread that is not awake yet.
QUEUE_TICK_S = 1.0

# Images that arrive with a request are kept in the database next to the audit
# row. Retention is whichever comes first: the request older than
# IMAGE_RETENTION_DAYS, or the stored bytes passing IMAGES_MAX_TOTAL_BYTES.
# Audit rows and their text use TEXT_RETENTION_DAYS / TEXT_MAX_ROWS the same way;
# deleting a request takes its content and its images with it.
IMAGE_DIR = "gateway-images"
IMAGE_MAX_COUNT = 8
IMAGE_MAX_BYTES = 16 * 1024 * 1024
IMAGE_MAX_REQUEST_BYTES = 48 * 1024 * 1024
IMAGES_MAX_TOTAL_BYTES = 20 * 1024 * 1024 * 1024
IMAGE_RETENTION_DAYS = 30
TEXT_RETENTION_DAYS = 30
TEXT_MAX_ROWS = 200000
PRUNE_INTERVAL_S = 600
IMAGE_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}


def validate_quota(daily_tokens):
    if daily_tokens is None:
        return None
    if (isinstance(daily_tokens, bool) or not isinstance(daily_tokens, int)
            or not 0 <= daily_tokens <= 1000000000):
        raise ValueError("每日额度必须是 0–1000000000 之间的整数，null 为不限")
    return daily_tokens


def validate_money(daily_money):
    if daily_money is None:
        return None
    if not isinstance(daily_money, dict) or daily_money.get("currency") not in ("CNY", "USD"):
        raise ValueError("金额额度必须指定 CNY 或 USD")
    amount = daily_money.get("amount")
    if (isinstance(amount, bool) or not isinstance(amount, (int, float))
            or not 0 <= amount <= 1000000):
        raise ValueError("金额必须是 0–1000000 之间的数字")
    return {"currency": daily_money["currency"], "amount": float(amount)}


def validate_key(name, daily_tokens):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
        raise ValueError("Key 名称必须为 1–40 个字符")
    return name.strip(), validate_quota(daily_tokens)


def validate_config(data):
    if not isinstance(data, dict):
        raise ValueError("配置必须是对象")
    version = data.get("quota_version", 1)
    if version not in (1, 2, 3):
        raise ValueError("不支持的额度配置版本")
    cfg = dict(DEFAULT_CONFIG)
    for key, value in data.items():
        if key in cfg:
            cfg[key] = value
    if not isinstance(cfg["enabled"], bool):
        raise ValueError("enabled 必须是布尔值")
    if not isinstance(cfg["store_content"], bool):
        raise ValueError("store_content 必须是布尔值")
    if not isinstance(cfg["low_resource"], bool):
        raise ValueError("low_resource 必须是布尔值")
    for key in ("low_resource_model", "low_resource_return_model"):
        if not isinstance(cfg[key], str) or len(cfg[key]) > 200:
            raise ValueError(f"{key} 必须是最长 200 字符的字符串")
    if cfg["low_resource"] and not cfg["low_resource_model"]:
        raise ValueError("低占用模式必须指定目标模型")
    if cfg["estimate_pricing"] not in PRICING_PRESETS:
        raise ValueError("不支持的估算价格基准")
    for key, (low, high) in LIMITS.items():
        value = cfg[key]
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{key} 必须是 {low}–{high} 之间的整数")
    if version == 1 and cfg["daily_tokens"] == 0:
        cfg["daily_tokens"] = None
    cfg["daily_tokens"] = validate_quota(cfg["daily_tokens"])
    if not isinstance(cfg["public_url"], str):
        raise ValueError("public_url 必须是字符串")
    url = cfg["public_url"].strip().rstrip("/")
    if url:
        if len(url) > 300:
            raise ValueError("公网地址过长")
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.netloc
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("公网地址必须是合法的 http(s) URL")
    cfg["public_url"] = url
    for key in ("key_hash", "key_id"):
        if not isinstance(cfg[key], str):
            raise ValueError(f"{key} 必须是字符串")
    if not isinstance(cfg["keys"], list):
        raise ValueError("keys 必须是数组")
    if not cfg["keys"] and cfg["key_hash"]:
        cfg["keys"] = [{"id": cfg["key_id"], "name": "主 Key", "hash": cfg["key_hash"],
                        "daily_tokens": cfg["daily_tokens"], "enabled": True,
                        "created_at": None}]
    keys = []
    ids = set()
    for item in cfg["keys"]:
        if not isinstance(item, dict):
            raise ValueError("Key 条目必须是对象")
        item = dict(item)
        if version == 1 and item.get("daily_tokens") == 0:
            item["daily_tokens"] = None
        key_id = item.get("id")
        key_hash = item.get("hash")
        if (not isinstance(key_id, str) or not key_id or len(key_id) > 64 or key_id in ids
                or not isinstance(key_hash, str) or len(key_hash) != 64):
            raise ValueError("Key ID 或哈希无效")
        name, daily = validate_key(item.get("name"), item.get("daily_tokens"))
        if not isinstance(item.get("enabled"), bool):
            raise ValueError("Key enabled 必须是布尔值")
        if not isinstance(item.get("disable_thinking", False), bool):
            raise ValueError("disable_thinking 必须是布尔值")
        created = item.get("created_at")
        if created is not None and (isinstance(created, bool) or not isinstance(created, (int, float))):
            raise ValueError("Key created_at 无效")
        ids.add(key_id)
        keys.append({"id": key_id, "name": name, "hash": key_hash,
                     "daily_tokens": daily, "daily_money": validate_money(item.get("daily_money")),
                     "disable_thinking": item.get("disable_thinking", False),
                     "enabled": item["enabled"], "created_at": created})
    cfg["keys"] = keys
    cfg["key_hash"] = ""
    cfg["key_id"] = ""
    cfg["quota_version"] = 3
    return cfg


def hash_key(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def estimate_context_tokens(data):
    if not isinstance(data, dict):
        return 0
    state = {"bytes": 0, "images": 0}

    def measure(value, key=""):
        if isinstance(value, dict):
            kind = str(value.get("type") or value.get("kind") or "").lower()
            if kind in ("image", "image_url", "input_image"):
                state["images"] += 1
                return
            for child_key, child in value.items():
                measure(child, child_key)
        elif isinstance(value, list):
            for child in value:
                measure(child, key)
        elif isinstance(value, str):
            if value.startswith("data:image/"):
                state["images"] += 1
            elif key not in ("model", "role", "type", "kind"):
                state["bytes"] += len(value.encode("utf-8"))
        elif value is not None:
            state["bytes"] += 1

    measure(data)
    output = data.get("max_tokens") or 0
    return max(1, (state["bytes"] + 2) // 3) + state["images"] * 2048 + 32 + output


def image_payload(value):
    """Return (mime, raw bytes) for an image part or data URL, else (None, None)."""
    if isinstance(value, str):
        head, _, payload = value.partition(",")
        if not head.startswith("data:image/") or not payload:
            return None, None
        mime = head[5:].split(";")[0] or "image/png"
        try:
            return mime, base64.b64decode(payload)
        except ValueError:
            return None, None
    if not isinstance(value, dict):
        return None, None
    source = value.get("source")
    if isinstance(source, dict):
        data = source.get("data")
        mime = str(source.get("media_type") or "image/png")
        if isinstance(data, str) and data:
            try:
                return mime, base64.b64decode(data)
            except ValueError:
                return None, None
    url = value.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    if isinstance(url, str) and url.startswith("data:image/"):
        return image_payload(url)
    return None, None


def sanitize_request(data, max_chars, save_image=None):
    if not isinstance(data, dict):
        return ""

    def clean(value):
        if isinstance(value, dict):
            kind = str(value.get("type") or value.get("kind") or "").lower()
            if kind in ("image", "image_url", "input_image"):
                mime, raw = image_payload(value)
                name = save_image(mime, raw) if (save_image and raw) else ""
                return {"type": kind, "source": f"[图片 {name}]" if name else "[图片内容省略]"}
            return {key: clean(child) for key, child in value.items()}
        if isinstance(value, list):
            return [clean(child) for child in value]
        if isinstance(value, str) and value.startswith("data:image/"):
            mime, raw = image_payload(value)
            name = save_image(mime, raw) if (save_image and raw) else ""
            return f"[图片 {name}]" if name else "[图片 Base64 省略]"
        return value

    request = {key: clean(data[key]) for key in ("system", "messages", "tools") if key in data}
    return json.dumps(request, ensure_ascii=False)[:max_chars] if max_chars > 0 \
        else json.dumps(request, ensure_ascii=False)


def append_response(content, chunk, path, max_chars):
    if not isinstance(chunk, dict):
        return
    choices = chunk.get("choices") or []
    for choice in choices:
        message = choice.get("message") or choice.get("delta") or {}
        content["response"] += message.get("content") or ""
        content["reasoning"] += message.get("reasoning_content") or ""
    if path == "/v1/messages":
        message = chunk.get("message") or chunk
        for part in message.get("content") or []:
            if isinstance(part, dict):
                content["response"] += part.get("text") or ""
                content["reasoning"] += part.get("thinking") or ""
        delta = chunk.get("delta") or {}
        content["response"] += delta.get("text") or ""
        content["reasoning"] += delta.get("thinking") or ""
    if max_chars > 0:
        content["response"] = content["response"][:max_chars]
        content["reasoning"] = content["reasoning"][:max_chars]


class Reject(Exception):
    def __init__(self, status, message, retry_after=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


class GatewayService:
    def __init__(self, app_dir, upstream="127.0.0.1", upstream_port=8080,
                 models=None, on_switch=None, counter=None):
        self.app_dir = Path(app_dir)
        self.upstream = upstream
        self.upstream_port = upstream_port
        self.models = models
        self.on_switch = on_switch
        self.counter = counter
        self.config_file = self.app_dir / "gateway.json"
        self.state_file = self.app_dir / "gateway-state.json"
        self.audit_file = self.app_dir / "gateway-audit.jsonl"
        self.content_file = self.app_dir / "gateway-content.jsonl"
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.queue = {}
        self.queue_tokens = {"short": 0, "long": 0}
        self.queue_sequence = 0
        self.schedule = 0
        self.active = 0
        self.max_active = 1
        self.active_kind = ""
        self.active_tokens = 0
        self.waiting = 0
        self.mode_changing = False
        self.httpd = None
        self.thread = None
        self.rate = deque()
        self._images_pruned = 0.0
        self._rows_pruned = 0.0
        self._imported = None
        self.config = self._load_config()
        self.state = self._load_state()
        self.store = Store(self.app_dir / "strata-lab.db")
        self._import_legacy()
        self._rebuild_state_from_audit()
        if self.config["keys"] and not self.state["key_days"]:
            today = self.state["days"].get(self._day())
            if today:
                self.state["key_days"][self.config["keys"][0]["id"]] = {self._day(): dict(today)}

    def _rebuild_state_from_audit(self):
        totals = self.store.audit_totals()
        if not totals["total_requests"]:
            return
        self.state["days"] = totals["days"]
        self.state["key_days"] = totals["key_days"]
        self.state["total_requests"] = totals["total_requests"]
        self.state["total_tokens"] = totals["total_tokens"]
        self._save_json(self.state_file, self.state)

    def _load_config(self):
        try:
            return validate_config(json.loads(self.config_file.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return dict(DEFAULT_CONFIG)

    def context_tokens(self, data, path):
        if self.counter is not None and isinstance(data, dict) and data.get("model"):
            try:
                return self.counter(data["model"], data, path)
            except Exception as exc:
                raise Reject(400, f"无法计算目标模型 token 数：{str(exc)[:200]}")
        return estimate_context_tokens(data)

    def _load_state(self):
        blank = {"total_requests": 0, "total_tokens": 0, "days": {}, "key_days": {}}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("days"), dict):
                blank.update(data)
            if not isinstance(blank.get("key_days"), dict):
                blank["key_days"] = {}
            for day in blank["days"].values():
                day.setdefault("quota_cost_cny", day.get("cost_cny", 0))
                day.setdefault("quota_cost_usd", day.get("cost_usd", 0))
            for days in blank["key_days"].values():
                for day in days.values():
                    day.setdefault("quota_cost_cny", day.get("cost_cny", 0))
                    day.setdefault("quota_cost_usd", day.get("cost_usd", 0))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
        return blank

    def _save_json(self, path, data):
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)

    def _import_legacy(self):
        """Move gateway-*.jsonl and gateway-images/ into the database once."""
        audit_files = [self.audit_file.with_suffix(".jsonl.1"), self.audit_file]
        legacy = audit_files + [self.content_file]
        images_dir = self.app_dir / IMAGE_DIR
        if not any(path.exists() for path in legacy) and not images_dir.is_dir():
            return
        summary = self.store.migrate(audit_files, [self.content_file], images_dir)
        stored = self.store.counts()
        if (summary["requests"] and stored["requests"] < summary["requests"]) or \
                (summary["contents"] and stored["contents"] < summary["contents"]) or \
                (summary["images_found"] and stored["images"] < summary["images"]):
            raise RuntimeError("旧文件导入不完整，已保留原文件：" + json.dumps(
                {"imported": summary, "stored": stored}, ensure_ascii=False))
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        for path in legacy:
            if path.exists():
                path.replace(path.with_suffix(path.suffix + f".imported-{stamp}"))
        if images_dir.is_dir():
            images_dir.replace(self.app_dir / f"{IMAGE_DIR}.imported-{stamp}")
        self._imported = {"stamp": stamp, **summary, **stored}

    def content(self, request_id):
        return self.store.content(request_id)

    @staticmethod
    def _day():
        return datetime.datetime.now().strftime("%Y-%m-%d")

    def _active_keys(self):
        return [item for item in self.config["keys"] if item["enabled"]]

    def image(self, request_id, name):
        return self.store.image(request_id, name)

    def _find_key(self, key_id):
        return next((item for item in self.config["keys"] if item["id"] == key_id), None)

    def keys_public(self):
        with self.lock:
            result = []
            for item in self.config["keys"]:
                day = self.state["key_days"].get(item["id"], {}).get(self._day(), {})
                result.append({
                    "id": item["id"], "name": item["name"],
                    "daily_tokens": item["daily_tokens"], "daily_money": item["daily_money"],
                    "disable_thinking": item["disable_thinking"],
                    "enabled": item["enabled"], "created_at": item["created_at"],
                    "today_tokens": int(day.get("tokens", 0)),
                    "today_requests": int(day.get("requests", 0)),
                    "today_cost_cny": float(day.get("cost_cny", 0)),
                    "today_cost_usd": float(day.get("cost_usd", 0)),
                })
            return result

    def apply_key_policy(self, key_id, data, path):
        item = self._find_key(key_id)
        if not item or not item["disable_thinking"] or not isinstance(data, dict):
            return data
        data = dict(data)
        if path == "/v1/chat/completions":
            data["reasoning_effort"] = "none"
        elif path == "/v1/messages":
            data["thinking"] = {"type": "disabled"}
        return data

    def route_model(self, model):
        if self.config["low_resource"]:
            return self.config["low_resource_model"]
        return model

    def max_tokens_limit(self):
        if self.config["low_resource"]:
            return self.config["low_resource_max_tokens"]
        return self.config["max_tokens"]

    def set_active_slots(self, slots):
        with self.condition:
            self.max_active = max(1, min(8, int(slots)))
            self.condition.notify_all()

    def begin_mode_change(self):
        with self.condition:
            if self.mode_changing:
                raise RuntimeError("另一个模式切换正在进行")
            self.mode_changing = True
            deadline = time.monotonic() + self.config["upstream_timeout_s"]
            try:
                while self.active or self.waiting:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("等待已接收请求完成时超时")
                    self.condition.wait(remaining)
            except Exception:
                self.mode_changing = False
                self.condition.notify_all()
                raise

    def end_mode_change(self):
        with self.condition:
            self.mode_changing = False
            self.condition.notify_all()

    def public(self):
        with self.lock:
            active_keys = self._active_keys()
            cfg = {k: v for k, v in self.config.items() if k not in ("key_hash", "keys")}
            cfg.update({
                "running": self.httpd is not None,
                "listen": f"http://127.0.0.1:{self.config['port']}",
                "key_set": bool(active_keys),
                "key_id": active_keys[0]["id"] if active_keys else "",
                "key_count": len(self.config["keys"]),
                "active": self.active,
                "max_active": self.max_active,
                "active_kind": self.active_kind,
                "active_tokens": self.active_tokens,
                "waiting": self.waiting,
                "mode_changing": self.mode_changing,
                "waiting_tokens": dict(self.queue_tokens),
                "pricing_presets": public_presets(),
                "pricing_version": (get_pricing(self.config["estimate_pricing"]) or {}).get("version"),
                "quota_pricing": QUOTA_PRICING,
            })
            return cfg

    def pricing_public(self):
        with self.lock:
            return {"estimate_pricing": self.config["estimate_pricing"],
                    "quota_pricing": QUOTA_PRICING,
                    "presets": public_presets()}

    def start(self):
        with self.lock:
            if self.httpd is not None:
                return
            if not self._active_keys():
                raise ValueError("请先注册 API Key")
            service = self

            class Handler(GatewayHandler):
                gateway = service

            self.httpd = GatewayServer(("127.0.0.1", self.config["port"]), Handler)
            self.thread = threading.Thread(target=self.httpd.serve_forever,
                                           name="strata-gateway", daemon=True)
            self.thread.start()

    def stop(self):
        with self.lock:
            httpd, thread = self.httpd, self.thread
            self.httpd = self.thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=3)

    def configure(self, data):
        if not isinstance(data, dict):
            raise ValueError("配置必须是对象")
        allowed = {k: v for k, v in data.items() if k in DEFAULT_CONFIG
                   and k not in ("key_hash", "key_id", "keys")}
        cfg = validate_config(dict(self.config, **allowed))
        if cfg["enabled"] and not any(item["enabled"] for item in cfg["keys"]):
            raise ValueError("启用前请先注册 API Key")
        was_running = self.httpd is not None
        restart = was_running and cfg["port"] != self.config["port"]
        if restart or (was_running and not cfg["enabled"]):
            self.stop()
        self.config = cfg
        self._save_json(self.config_file, cfg)
        if cfg["enabled"] and self.httpd is None:
            self.start()
        return self.public()

    def generate_key(self, name=None, daily_tokens=Ellipsis, daily_money=Ellipsis,
                     disable_thinking=False):
        with self.lock:
            if daily_tokens is Ellipsis:
                daily_tokens = self.config["daily_tokens"]
            if daily_money is Ellipsis:
                daily_money = None
            if not isinstance(disable_thinking, bool):
                raise ValueError("disable_thinking 必须是布尔值")
            daily_money = validate_money(daily_money)
            name, daily_tokens = validate_key(name or f"API Key {len(self.config['keys']) + 1}",
                                              daily_tokens)
            if any(item["name"].casefold() == name.casefold() for item in self.config["keys"]):
                raise ValueError("Key 名称已存在")
            key = "sk-strata-" + secrets.token_urlsafe(32)
            digest = hash_key(key)
            key_id = digest[:10]
            while self._find_key(key_id):
                key = "sk-strata-" + secrets.token_urlsafe(32)
                digest = hash_key(key)
                key_id = digest[:10]
            self.config["keys"].append({
                "id": key_id, "name": name, "hash": digest,
                "daily_tokens": daily_tokens, "daily_money": daily_money,
                "disable_thinking": disable_thinking,
                "enabled": True, "created_at": time.time(),
            })
            self._save_json(self.config_file, self.config)
            return key, self.public()

    def update_key(self, key_id, data):
        if not isinstance(data, dict):
            raise ValueError("配置必须是对象")
        with self.lock:
            item = self._find_key(key_id)
            if not item:
                raise ValueError("Key 不存在")
            name, daily = validate_key(data.get("name", item["name"]),
                                       data.get("daily_tokens", item["daily_tokens"]))
            daily_money = validate_money(data.get("daily_money", item["daily_money"]))
            if any(other["id"] != key_id and other["name"].casefold() == name.casefold()
                   for other in self.config["keys"]):
                raise ValueError("Key 名称已存在")
            enabled = data.get("enabled", item["enabled"])
            if not isinstance(enabled, bool):
                raise ValueError("enabled 必须是布尔值")
            disable_thinking = data.get("disable_thinking", item["disable_thinking"])
            if not isinstance(disable_thinking, bool):
                raise ValueError("disable_thinking 必须是布尔值")
            item.update(name=name, daily_tokens=daily, daily_money=daily_money,
                        disable_thinking=disable_thinking, enabled=enabled)
            self._save_json(self.config_file, self.config)
            return self.keys_public()

    def delete_key(self, key_id):
        with self.lock:
            remaining = [item for item in self.config["keys"] if item["id"] != key_id]
            if len(remaining) == len(self.config["keys"]):
                raise ValueError("Key 不存在")
            self.config["keys"] = remaining
            self._save_json(self.config_file, self.config)
            return self.keys_public()

    def _authenticated(self, handler):
        supplied = handler.headers.get("X-API-Key", "")
        authorization = handler.headers.get("Authorization", "")
        if authorization:
            scheme, _, value = authorization.partition(" ")
            supplied = value.strip() if scheme.lower() == "bearer" else ""
        if not supplied:
            raise Reject(401, "需要 Authorization: Bearer <API Key>")
        digest = hash_key(supplied)
        for item in self._active_keys():
            if secrets.compare_digest(digest, item["hash"]):
                return item["id"], item["name"]
        raise Reject(401, "API Key 无效")

    def _check_rate(self):
        now = time.monotonic()
        with self.lock:
            while self.rate and now - self.rate[0] >= 60:
                self.rate.popleft()
            if len(self.rate) >= self.config["rate_per_min"]:
                retry = max(1, int(60 - (now - self.rate[0])) + 1)
                raise Reject(429, "超过每分钟请求限制", retry)
            self.rate.append(now)

    def _check_quota(self, key_id):
        item = self._find_key(key_id)
        if not item:
            return
        day = self.state["key_days"].get(key_id, {}).get(self._day(), {})
        if item["daily_tokens"] is not None and int(day.get("tokens", 0)) >= item["daily_tokens"]:
            raise Reject(429, f"Key「{item['name']}」已达到今日 token 额度")
        money = item["daily_money"]
        if money is not None:
            currency = money["currency"]
            key = "quota_cost_usd" if currency == "USD" else "quota_cost_cny"
            cost = float(day.get(key, day.get("cost_usd" if currency == "USD" else "cost_cny", 0)))
            if cost >= money["amount"]:
                symbol = "$" if currency == "USD" else "¥"
                raise Reject(429, f"Key「{item['name']}」已达到今日金额额度 {symbol}{money['amount']:g}")

    def _next_ticket_locked(self):
        if self.active >= self.max_active or not self.queue:
            return None
        kinds = {item["kind"] for item in self.queue.values()}
        if len(kinds) == 2:
            kind = "long" if self.schedule % 3 == 2 else "short"
        else:
            kind = next(iter(kinds))
        self.schedule += 1
        return min(ticket for ticket, item in self.queue.items() if item["kind"] == kind)

    def _enter_queue(self, context_tokens=0):
        if self.config["low_resource"] and context_tokens > self.config["low_resource_context_tokens"]:
            raise Reject(400, "低占用模式的输入与 max_tokens 合计不能超过 "
                              f"{self.config['low_resource_context_tokens']} tokens")
        kind = "long" if context_tokens >= self.config["long_context_threshold"] else "short"
        budget = self.config[kind + "_queue_tokens"]
        if context_tokens > budget:
            raise Reject(429, f"单请求超过{kind}上下文队列预算 {budget} tokens", 5)
        deadline = time.monotonic() + self.config["queue_timeout_s"]
        with self.condition:
            if self.mode_changing:
                raise Reject(503, "正在切换运行模式，请稍后重试", 5)
            if self.queue_tokens[kind] + context_tokens > budget:
                raise Reject(429, f"{kind}上下文队列 token 预算已满", 5)
            self.queue_sequence += 1
            ticket = self.queue_sequence
            self.queue[ticket] = {"kind": kind, "tokens": context_tokens}
            self.queue_tokens[kind] += context_tokens
            self.waiting += 1
            acquired = False
            try:
                while True:
                    if self._next_ticket_locked() == ticket:
                        acquired = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self.condition.wait(min(remaining, QUEUE_TICK_S))
                if not acquired:
                    raise Reject(429, "排队超时", 5)
                self.active += 1
                self.active_kind = kind if self.active == 1 else "mixed"
                self.active_tokens = context_tokens if self.active == 1 else 0
            finally:
                item = self.queue.pop(ticket, None)
                if item is not None:
                    self.queue_tokens[kind] = max(0, self.queue_tokens[kind] - item["tokens"])
                self.waiting = max(0, self.waiting - 1)
                self.condition.notify_all()

    def _leave_queue(self):
        with self.condition:
            self.active = max(0, self.active - 1)
            if self.active == 0:
                self.active_kind = ""
                self.active_tokens = 0
            else:
                self.active_kind = "mixed"
                self.active_tokens = 0
            self.condition.notify_all()

    def _engine_model(self):
        conn = http.client.HTTPConnection(self.upstream, self.upstream_port, timeout=3)
        try:
            conn.request("GET", "/health")
            response = conn.getresponse()
            data = json.loads(response.read(65536).decode("utf-8"))
            if response.status != 200 or not data.get("loaded") or not data.get("model"):
                raise Reject(503, "Strata 引擎尚未就绪")
            return data["model"]
        except Reject:
            raise
        except (OSError, ValueError, json.JSONDecodeError):
            raise Reject(503, "无法连接 Strata 引擎")
        finally:
            conn.close()

    def ensure_model(self, model):
        if self.on_switch is None:
            active_model = self._engine_model()
            if model != active_model:
                raise Reject(400, f"model 必须是当前引擎模型：{active_model}")
            return active_model
        if self.models is not None:
            available = {item.get("id") for item in self.models().get("data", [])}
            if model not in available:
                raise Reject(400, f"本机没有可用模型：{model}")
        try:
            return self.on_switch(model)
        except LookupError:
            raise Reject(400, f"本机没有可用模型：{model}")
        except Exception as exc:
            raise Reject(503, f"模型加载失败：{str(exc)[:300]}")

    def _store_image(self, audit_id, mime, raw, index):
        if not raw or index >= IMAGE_MAX_COUNT or len(raw) > IMAGE_MAX_BYTES:
            return ""
        extension = IMAGE_EXTENSIONS.get(str(mime or "").lower(), "bin")
        name = f"img-{index}.{extension}"
        try:
            self.store.add_image(audit_id, name, mime, raw)
        except Exception:
            return ""
        self._prune_images()
        return f"{IMAGE_DIR}/{audit_id}/{name}"

    def _prune_images(self):
        now = time.monotonic()
        if now - self._images_pruned < PRUNE_INTERVAL_S:
            return
        self._images_pruned = now
        self.store.prune(TEXT_RETENTION_DAYS, TEXT_MAX_ROWS,
                         IMAGE_RETENTION_DAYS, IMAGES_MAX_TOTAL_BYTES)

    def _record(self, row, content=None):
        quota_cny = pricing_cost(row.get("prompt_tokens"), row.get("cached_tokens"),
                                 row.get("completion_tokens"), "CNY", QUOTA_PRICING)
        quota_usd = pricing_cost(row.get("prompt_tokens"), row.get("cached_tokens"),
                                 row.get("completion_tokens"), "USD", QUOTA_PRICING)
        with self.lock:
            day_name = self._day()
            day = self.state["days"].setdefault(
                day_name, {"requests": 0, "rejected": 0, "tokens": 0,
                           "quota_cost_cny": 0, "quota_cost_usd": 0})
            day.setdefault("quota_cost_cny", day.get("cost_cny", 0))
            day.setdefault("quota_cost_usd", day.get("cost_usd", 0))
            day["requests"] = int(day.get("requests", 0)) + 1
            if row["status"] >= 400:
                day["rejected"] = int(day.get("rejected", 0)) + 1
            tokens = int(row.get("total_tokens") or 0)
            day["tokens"] = int(day.get("tokens", 0)) + tokens
            day["cost_cny"] = float(day.get("cost_cny", 0)) + float(row.get("cost_cny") or 0)
            day["cost_usd"] = float(day.get("cost_usd", 0)) + float(row.get("cost_usd") or 0)
            day["quota_cost_cny"] = float(day.get("quota_cost_cny", 0)) + quota_cny
            day["quota_cost_usd"] = float(day.get("quota_cost_usd", 0)) + quota_usd
            self.state["total_requests"] = int(self.state.get("total_requests", 0)) + 1
            self.state["total_tokens"] = int(self.state.get("total_tokens", 0)) + tokens
            for old in sorted(self.state["days"])[:-62]:
                self.state["days"].pop(old, None)
            key_id = row.get("key_id")
            if key_id and key_id != "—":
                key_days = self.state["key_days"].setdefault(key_id, {})
                key_day = key_days.setdefault(
                    day_name, {"requests": 0, "rejected": 0, "tokens": 0,
                               "quota_cost_cny": 0, "quota_cost_usd": 0})
                key_day.setdefault("quota_cost_cny", key_day.get("cost_cny", 0))
                key_day.setdefault("quota_cost_usd", key_day.get("cost_usd", 0))
                key_day["requests"] = int(key_day.get("requests", 0)) + 1
                if row["status"] >= 400:
                    key_day["rejected"] = int(key_day.get("rejected", 0)) + 1
                key_day["tokens"] = int(key_day.get("tokens", 0)) + tokens
                key_day["cost_cny"] = float(key_day.get("cost_cny", 0)) + float(row.get("cost_cny") or 0)
                key_day["cost_usd"] = float(key_day.get("cost_usd", 0)) + float(row.get("cost_usd") or 0)
                key_day["quota_cost_cny"] = float(key_day.get("quota_cost_cny", 0)) + quota_cny
                key_day["quota_cost_usd"] = float(key_day.get("quota_cost_usd", 0)) + quota_usd
                for old in sorted(key_days)[:-62]:
                    key_days.pop(old, None)
            record = None
            if content and self.config["store_content"]:
                record = dict(content)
                record.update({"id": row["id"], "ts": row["ts"], "key_id": row["key_id"],
                               "key_name": row["key_name"], "model": row["model"],
                               "status": row["status"]})
            try:
                self.store.add(row, record)
                self._save_json(self.state_file, self.state)
            except Exception:
                pass
            if time.monotonic() - self._rows_pruned > PRUNE_INTERVAL_S:
                self._rows_pruned = time.monotonic()
                self.store.prune(TEXT_RETENTION_DAYS, TEXT_MAX_ROWS,
                                 IMAGE_RETENTION_DAYS, IMAGES_MAX_TOTAL_BYTES)

    def monitor(self, key_id=None):
        with self.lock:
            if key_id:
                day = dict(self.state["key_days"].get(key_id, {}).get(self._day(),
                             {"requests": 0, "rejected": 0, "tokens": 0}))
            else:
                day = dict(self.state["days"].get(self._day(),
                             {"requests": 0, "rejected": 0, "tokens": 0}))
            return {
                "gateway": self.public(),
                "keys": self.keys_public(),
                "selected_key": key_id or "",
                "today": day,
                "total_requests": self.state.get("total_requests", 0),
                "total_tokens": self.state.get("total_tokens", 0),
                "recent": self.store.recent(key_id or None, 100),
                "audit": ("本机记录提示词和生成内容；不保存 API Key" if self.config["store_content"]
                          else "仅元数据；不保存 API Key、提示词或生成内容"),
            }

    def clear_audit(self):
        with self.lock:
            self.state = {"total_requests": 0, "total_tokens": 0, "days": {}, "key_days": {}}
            self._save_json(self.state_file, self.state)
            self.store.clear()
            shutil.rmtree(self.app_dir / IMAGE_DIR, ignore_errors=True)


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "StrataGateway/0.4"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _error(self, status, message, retry_after=None):
        body = json.dumps({"error": {"message": message, "type": "gateway_error"}},
                          ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _empty(self, status):
        self.send_response_only(status)
        if status != 204:
            self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.response_started = True
        self.close_connection = True
        return status

    def _read_json(self):
        if self.headers.get("Transfer-Encoding"):
            raise Reject(400, "不支持 Transfer-Encoding")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise Reject(400, "Content-Length 无效")
        if size <= 0:
            raise Reject(400, "请求体不能为空")
        if size > self.gateway.config["max_body_bytes"]:
            raise Reject(413, "请求体超过大小限制")
        raw = self.rfile.read(size)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise Reject(400, "请求体必须是 UTF-8 JSON")
        if not isinstance(data, dict):
            raise Reject(400, "JSON 顶层必须是对象")
        return data

    @staticmethod
    def _usage(usage, chunk):
        if not isinstance(chunk, dict):
            return
        direct = chunk.get("usage")
        if isinstance(direct, dict):
            if isinstance(direct.get("prompt_tokens"), int):
                usage["prompt"] = direct["prompt_tokens"]
            if isinstance(direct.get("completion_tokens"), int):
                usage["completion"] = direct["completion_tokens"]
            if isinstance(direct.get("input_tokens"), int):
                usage["prompt"] = direct["input_tokens"]
            if isinstance(direct.get("output_tokens"), int):
                usage["completion"] = direct["output_tokens"]
            details = direct.get("prompt_tokens_details")
            if isinstance(details, dict) and isinstance(details.get("cached_tokens"), int):
                usage["cached"] = details["cached_tokens"]
            if isinstance(direct.get("cache_read_input_tokens"), int):
                usage["cached"] = direct["cache_read_input_tokens"]
        message = chunk.get("message")
        if isinstance(message, dict):
            GatewayHandler._usage(usage, {"usage": message.get("usage")})

    def _forward(self, method, path, data, stream, usage, content):
        cfg = self.gateway.config
        body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
        headers = {
            "Accept": self.headers.get("Accept", "application/json"),
            "Authorization": "Bearer strata-local",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        for name in ("Anthropic-Version", "Anthropic-Beta"):
            if self.headers.get(name):
                headers[name] = self.headers[name]
        conn = http.client.HTTPConnection(self.gateway.upstream, self.gateway.upstream_port,
                                          timeout=cfg["upstream_timeout_s"])
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            self.send_response(response.status)
            self.send_header("Content-Type", response.getheader("Content-Type")
                             or "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            payload = None
            if not stream:
                payload = response.read()
                self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.response_started = True
            self.close_connection = True
            if not stream:
                self.wfile.write(payload)
                try:
                    parsed = json.loads(payload.decode("utf-8"))
                    self._usage(usage, parsed)
                    append_response(content, parsed, path, cfg["content_max_chars"])
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
            else:
                for raw in response:
                    self.wfile.write(raw)
                    self.wfile.flush()
                    if raw.startswith(b"data:"):
                        try:
                            chunk = json.loads(raw[5:].strip().decode("utf-8"))
                            self._usage(usage, chunk)
                            append_response(content, chunk, path, cfg["content_max_chars"])
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            pass
            return response.status
        finally:
            conn.close()

    def _send_models(self, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.response_started = True
        self.close_connection = True
        self.wfile.write(raw)
        return 200

    def _handle(self):
        gateway = self.gateway
        started = time.monotonic()
        audit_id = uuid.uuid4().hex[:12]
        key_id = ""
        key_name = ""
        model = ""
        requested_model = ""
        stream = False
        context_tokens = 0
        usage = {}
        content = {"request": "", "response": "", "reasoning": ""}
        status = 500
        self.response_started = False
        error = ""
        path = self.path.partition("?")[0]
        try:
            if self.command == "GET" and path in ("/", "/favicon.ico"):
                status = self._empty(204 if path == "/favicon.ico" else 200)
                return status
            if self.command == "GET" and path == "/v1/models":
                pass
            elif self.command == "POST" and path in ("/v1/chat/completions", "/v1/messages"):
                pass
            elif path in {route for _method, route in ALLOWED_ROUTES}:
                raise Reject(405, "请求方法不允许")
            else:
                raise Reject(404, "端点不存在")
            key_id, key_name = gateway._authenticated(self)
            gateway._check_rate()
            data = None
            if self.command == "GET" and gateway.models is not None:
                gateway._check_quota(key_id)
                context_tokens = gateway.context_tokens(data, path)
                gateway._enter_queue(context_tokens)
                try:
                    status = self._send_models(gateway.models())
                    return status
                finally:
                    gateway._leave_queue()
            if self.command == "POST":
                data = self._read_json()
                data = gateway.apply_key_policy(key_id, data, path)
                saved = [0, 0]

                def save_image(mime, raw):
                    if saved[1] + len(raw) > IMAGE_MAX_REQUEST_BYTES:
                        return ""
                    name = gateway._store_image(audit_id, mime, raw, saved[0])
                    if name:
                        saved[0] += 1
                        saved[1] += len(raw)
                    return name

                content["request"] = sanitize_request(
                    data, gateway.config["content_max_chars"],
                    save_image if gateway.config["store_content"] else None)
                requested_model = data.get("model") or ""
                if not isinstance(requested_model, str) or not requested_model or len(requested_model) > 200:
                    raise Reject(400, "model 必填")
                model = gateway.route_model(requested_model)
                data["model"] = model
                max_limit = gateway.max_tokens_limit()
                if path == "/v1/chat/completions":
                    if "max_completion_tokens" in data:
                        alternate = data["max_completion_tokens"]
                        if "max_tokens" in data and data["max_tokens"] != alternate:
                            raise Reject(400, "max_tokens 与 max_completion_tokens 不能不一致")
                        data["max_tokens"] = alternate
                        data.pop("max_completion_tokens")
                    data.setdefault("max_tokens", max_limit)
                max_tokens = data.get("max_tokens")
                if (isinstance(max_tokens, bool) or not isinstance(max_tokens, int)
                        or not 1 <= max_tokens <= max_limit):
                    raise Reject(400, f"max_tokens 范围为 1–{max_limit}；Anthropic 请求必填")
                if "stream" in data and not isinstance(data["stream"], bool):
                    raise Reject(400, "stream 必须是布尔值")
                stream = bool(data.get("stream"))
            context_tokens = gateway.context_tokens(data, path)
            gateway._enter_queue(context_tokens)
            try:
                gateway._check_quota(key_id)
                if self.command == "POST":
                    data["model"] = gateway.ensure_model(model)
                status = self._forward(self.command, path, data, stream, usage, content)
            finally:
                gateway._leave_queue()
        except Reject as exc:
            status = exc.status
            error = exc.message
            if not self.response_started:
                try:
                    self._error(exc.status, exc.message, exc.retry_after)
                except (BrokenPipeError, ConnectionResetError):
                    status = 499
        except (BrokenPipeError, ConnectionResetError):
            status = 499
            error = "client_disconnected"
        except (socket.timeout, TimeoutError):
            status = 504
            error = "upstream_timeout"
            if not self.response_started:
                try:
                    self._error(status, "上游请求超时")
                except (BrokenPipeError, ConnectionResetError):
                    status = 499
        except Exception as exc:
            status = 502
            error = type(exc).__name__
            if not self.response_started:
                try:
                    self._error(status, "Gateway 转发失败")
                except (BrokenPipeError, ConnectionResetError):
                    status = 499
        finally:
            prompt = int(usage.get("prompt") or 0)
            completion = int(usage.get("completion") or 0)
            cached = min(prompt, max(0, int(usage.get("cached") or 0)))
            pricing_id = gateway.config["estimate_pricing"]
            preset = get_pricing(pricing_id) or {}
            cost_usd = pricing_cost(prompt, cached, completion, "USD", pricing_id)
            cost_cny = pricing_cost(prompt, cached, completion, "CNY", pricing_id)
            gateway._record({
                "id": audit_id,
                "ts": time.time(),
                "key_id": key_id or "—",
                "key_name": key_name or "—",
                "route": path,
                "method": self.command,
                "model": model,
                "requested_model": requested_model,
                "low_resource": bool(requested_model and gateway.config["low_resource"]),
                "status": status,
                "ms": round((time.monotonic() - started) * 1000),
                "context_tokens": context_tokens,
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "cached_tokens": cached,
                "total_tokens": prompt + completion,
                "cost_cny": cost_cny,
                "cost_usd": cost_usd,
                "pricing_id": pricing_id,
                "pricing_version": preset.get("version"),
                "pricing_json": json.dumps(preset, ensure_ascii=False, separators=(",", ":")),
                "stream": stream,
                "error": error,
            }, content)
