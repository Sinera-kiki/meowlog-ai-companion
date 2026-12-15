"""MeowLog public backend — FastAPI + PostgreSQL + OpenAI-compatible LLM."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import time
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

import httpx
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StringConstraints

ROOT = Path(__file__).resolve().parent           # backend/
FRONTEND_DIST = ROOT.parent / "frontend" / "dist"
INDEX_HTML = FRONTEND_DIST / "index.html"


GUEST_ID: ContextVar[str | None] = ContextVar("guest_id", default=None)
GUEST_TOKEN: ContextVar[str | None] = ContextVar("guest_token", default=None)
REQUEST_IP: ContextVar[str | None] = ContextVar("request_ip", default=None)
logger = logging.getLogger("meowlog")


class LLMProviderError(RuntimeError):
    """Provider failure that can safely be handled by a local fallback."""


class DailyRateLimiter:
    """Single-process counters for the current one-worker public-beta deployment."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, date], int] = {}
        self._lock = asyncio.Lock()

    async def check(self, action: str, identity: str, limit: int) -> None:
        today = date.today()
        key = (action, identity, today)
        async with self._lock:
            count = self._entries.get(key, 0)
            if count >= limit:
                raise HTTPException(status_code=429, detail="今天的使用次数已达上限，明天再来吧")
            self._entries[key] = count + 1
            if len(self._entries) > 5000:
                self._entries = {k: v for k, v in self._entries.items() if k[2] == today}


_rate_limiter = DailyRateLimiter()
_llm_semaphore = asyncio.Semaphore(int(os.getenv("LLM_MAX_CONCURRENT", "3")))


async def _check_rate_limit(action: str, user_id: str) -> None:
    limits = {
        "chat": ("CHAT_DAILY_LIMIT", "CHAT_IP_DAILY_LIMIT", 60, 120),
        "adventure": ("ADVENTURE_DAILY_LIMIT", "ADVENTURE_IP_DAILY_LIMIT", 20, 40),
        "adopt": ("ADOPT_DAILY_LIMIT", "ADOPT_IP_DAILY_LIMIT", 10, 20),
    }
    user_env, ip_env, user_default, ip_default = limits[action]
    await _rate_limiter.check(action, user_id, int(os.getenv(user_env, str(user_default))))
    await _rate_limiter.check(action + "_ip", REQUEST_IP.get() or "unknown", int(os.getenv(ip_env, str(ip_default))))


def _guest_secret() -> str:
    secret = os.getenv("GUEST_TOKEN_SECRET", "")
    if not secret and os.getenv("GUEST_REQUIRE_SIGNED", "false").lower() == "true":
        raise HTTPException(status_code=503, detail="GUEST_TOKEN_SECRET is not configured")
    return secret or "meowlog-local-development-secret"


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _issue_guest_token(guest_id: str) -> tuple[str, int]:
    ttl = int(os.getenv("GUEST_TOKEN_TTL_SECONDS", "7776000"))
    payload = _b64encode(json.dumps({"sub": guest_id, "exp": int(time.time()) + ttl}, separators=(",", ":")).encode())
    signature = _b64encode(hmac.new(_guest_secret().encode(), payload.encode(), hashlib.sha256).digest())
    return payload + "." + signature, ttl


def _verify_guest_token(token: str) -> str:
    try:
        payload, signature = token.split(".", 1)
        expected = _b64encode(hmac.new(_guest_secret().encode(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise ValueError("bad signature")
        padding = "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload + padding))
        guest_id = data["sub"]
        if int(data["exp"]) < int(time.time()) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", guest_id):
            raise ValueError("expired or invalid token")
        return guest_id
    except Exception:
        raise HTTPException(status_code=401, detail="游客凭证已失效，请重新获取")


def _get_db_conn() -> psycopg.Connection:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise HTTPException(status_code=503, detail="DATABASE_URL is not configured")
    return psycopg.connect(database_url, row_factory=dict_row)


async def _llm_chat(messages: list[dict], max_tokens: int = 800) -> str:
    """Call an OpenAI-compatible provider with bounded retries and no secret logging."""
    api_key = os.getenv("LLM_API_KEY", "")
    if not api_key:
        user_text = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        if any(word in user_text for word in ("累", "难过", "委屈", "压力")):
            return "（轻轻把爪子搭在你手上）今天辛苦啦。你慢慢说，我会一直听着。"
        return "（歪头看着你）我记住啦。要不要再摸摸我的头？"
    base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("LLM_MODEL", "gpt-4o-mini")
    attempts = min(3, max(1, int(os.getenv("LLM_MAX_ATTEMPTS", "2"))))
    acquired = False
    try:
        try:
            await asyncio.wait_for(_llm_semaphore.acquire(), timeout=5)
            acquired = True
        except asyncio.TimeoutError:
            raise LLMProviderError("LLM concurrency limit reached")
        async with httpx.AsyncClient(timeout=httpx.Timeout(45, connect=10)) as client:
            for attempt in range(attempts):
                try:
                    response = await client.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                        json={"model": model, "messages": messages, "max_tokens": max_tokens},
                    )
                    if response.is_error:
                        logger.warning("LLM provider HTTP %s (attempt %s)", response.status_code, attempt + 1)
                        retryable = response.status_code in {408, 409, 429} or response.status_code >= 500
                        if retryable and attempt + 1 < attempts:
                            await asyncio.sleep(0.4 * (attempt + 1))
                            continue
                        raise LLMProviderError("LLM provider returned an error")
                    data = response.json()
                    content = data["choices"][0]["message"]["content"]
                    if not isinstance(content, str) or not content.strip():
                        raise LLMProviderError("LLM provider returned an empty response")
                    return content
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    logger.warning("LLM network error %s (attempt %s)", type(exc).__name__, attempt + 1)
                    if attempt + 1 < attempts:
                        await asyncio.sleep(0.4 * (attempt + 1))
                        continue
                    raise LLMProviderError("LLM network request failed") from exc
                except (ValueError, KeyError, IndexError, TypeError) as exc:
                    logger.warning("LLM response parsing error %s", type(exc).__name__)
                    raise LLMProviderError("LLM response was invalid") from exc
    finally:
        if acquired:
            _llm_semaphore.release()
    raise LLMProviderError("LLM request failed")


def _require_user() -> dict:
    token = GUEST_TOKEN.get()
    if token:
        guest_id = _verify_guest_token(token)
    else:
        if os.getenv("GUEST_REQUIRE_SIGNED", "false").lower() == "true":
            raise HTTPException(status_code=401, detail="请先获取签名游客凭证")
        guest_id = GUEST_ID.get()
    if not guest_id or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", guest_id):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Guest-Id")
    return {"userId": f"guest:{guest_id}", "username": "旅行者", "email": None}


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------
NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ShortStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
ChatMessage = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]

class AdoptIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
    persona_tag: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30)]

class InteractIn(BaseModel):
    action_type: ShortStr # 'feed', 'pet'

class ChatIn(BaseModel):
    message: ChatMessage

class OutfitIn(BaseModel):
    outfit: ShortStr
    slot: ShortStr

class TaskClaimIn(BaseModel):
    task_id: ShortStr

class ShopBuyIn(BaseModel):
    item_id: ShortStr

DAILY_TASKS = [
    {"id": "feed", "title": "早餐小鱼干", "target": 1, "reward": 8, "icon": "🐟"},
    {"id": "pet", "title": "摸摸小脑袋", "target": 3, "reward": 10, "icon": "♡"},
    {"id": "play", "title": "一起玩毛线球", "target": 2, "reward": 12, "icon": "🧶"},
    {"id": "chat", "title": "说说今天的事", "target": 1, "reward": 15, "icon": "☁"},
]

SHOP_ITEMS = [
    {"id":"scarf","name":"赤豆围巾","category":"accessory","price":0,"level":1,"icon":"⌁"},
    {"id":"daisy","name":"林间雏菊","category":"accessory","price":24,"level":1,"icon":"✿"},
    {"id":"satchel","name":"探险挎包","category":"accessory","price":38,"level":1,"icon":"▱"},
    {"id":"nightcap","name":"云朵睡帽","category":"accessory","price":52,"level":2,"icon":"☁"},
    {"id":"bow","name":"海盐领结","category":"accessory","price":68,"level":3,"icon":"⋈"},
    {"id":"box","name":"神秘纸箱","category":"accessory","price":90,"level":4,"icon":"□"},
    {"id":"moss_cape","name":"苔藓小斗篷","category":"clothing","price":0,"level":1,"icon":"♠"},
    {"id":"picnic_apron","name":"野餐格围裙","category":"clothing","price":32,"level":1,"icon":"▦"},
    {"id":"raincoat","name":"青柠雨衣","category":"clothing","price":55,"level":2,"icon":"♧"},
    {"id":"acorn_knit","name":"橡果针织衫","category":"clothing","price":64,"level":2,"icon":"♨"},
    {"id":"berry_dress","name":"莓果小礼服","category":"clothing","price":88,"level":3,"icon":"♛"},
    {"id":"moon_robe","name":"月光睡袍","category":"clothing","price":108,"level":4,"icon":"☾"},
]

def _reset_daily_if_needed(conn, cat: dict) -> dict:
    if cat.get("daily_date") == date.today():
        return cat
    return conn.execute(
        "UPDATE cats SET daily_date=CURRENT_DATE,"
        " daily_progress='{\"feed\":0,\"pet\":0,\"play\":0,\"chat\":0,\"claimed\":[]}'::jsonb"
        " WHERE id=%s RETURNING *",
        (cat["id"],),
    ).fetchone()

# ---------------------------------------------------------------------------
# FastAPI app & Core Logic
# ---------------------------------------------------------------------------
app = FastAPI(title="MeowLog Backend")
SECURITY_CSP = "default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'"

@app.middleware("http")
async def request_context(request, call_next):
    try:
        content_length = int(request.headers.get("content-length", "0"))
    except ValueError:
        content_length = 0
    if content_length > 65536:
        return JSONResponse({"detail": "请求内容过大"}, status_code=413)
    legacy_token = GUEST_ID.set(request.headers.get("X-Guest-Id"))
    signed_token = GUEST_TOKEN.set(request.headers.get("X-Guest-Token"))
    if os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true" and request.headers.get("X-Forwarded-For"):
        client_ip = request.headers["X-Forwarded-For"].split(",")[0].strip()
    else:
        client_ip = request.client.host if request.client else "unknown"
    ip_token = REQUEST_IP.set(client_ip)
    try:
        response = await call_next(request)
        response.headers["content-security-policy"] = SECURITY_CSP
        response.headers["x-content-type-options"] = "nosniff"
        response.headers["referrer-policy"] = "same-origin"
        return response
    finally:
        GUEST_ID.reset(legacy_token)
        GUEST_TOKEN.reset(signed_token)
        REQUEST_IP.reset(ip_token)


@app.exception_handler(psycopg.Error)
async def database_error_handler(request, exc):
    logger.error("Database request failed: %s %s", type(exc).__name__, request.url.path)
    return JSONResponse({"detail": "数据服务暂时不可用，请稍后重试"}, status_code=503)


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.post("/api/session/guest")
def create_guest_session():
    legacy_id = GUEST_ID.get() or ""
    legacy_valid = bool(re.fullmatch(r"[A-Za-z0-9_-]{8,64}", legacy_id))
    require_signed = os.getenv("GUEST_REQUIRE_SIGNED", "false").lower() == "true"
    guest_id = legacy_id if legacy_valid else secrets.token_hex(16)
    if require_signed and legacy_valid:
        with _get_db_conn() as conn:
            existing = conn.execute("SELECT id FROM cats WHERE owner_id=%s LIMIT 1", (f"guest:{legacy_id}",)).fetchone()
        if not existing:
            guest_id = secrets.token_hex(16)
    token, ttl = _issue_guest_token(guest_id)
    return {"guest_id": guest_id, "guest_token": token, "expires_in": ttl}

@app.get("/api/whoami")
def whoami():
    return _require_user()

@app.get("/api/cat/status")
def get_cat_status():
    """获取小猫状态，执行懒结算（Lazy Tick）"""
    user = _require_user()
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id = %s", (user["userId"],)).fetchone()
        if not cat:
            return {"has_cat": False}

        # 懒计算逻辑 (Lazy Tick)
        now = datetime.now(timezone.utc)
        last_time = cat["last_interact_time"]

        # 避免 TypeError: can't subtract offset-naive and offset-aware datetimes
        if last_time.tzinfo is None:
            last_time = last_time.replace(tzinfo=timezone.utc)

        hours_passed = (now - last_time).total_seconds() / 3600.0

        if hours_passed > 1:
            # 随着时间流逝，饱食度和心情会下降
            satiety_drop = int(hours_passed * 5)
            mood_drop = int(hours_passed * 2)
            new_satiety = max(0, cat["satiety_level"] - satiety_drop)
            new_mood = max(0, cat["mood_level"] - mood_drop)

            # 状态演变逻辑
            new_status = 'idle'
            if new_satiety < 30:
                new_status = 'hungry'
            elif hours_passed > 12:
                new_status = 'sleeping'

            conn.execute(
                "UPDATE cats SET satiety_level=%s, mood_level=%s, current_status=%s, last_interact_time=NOW() WHERE id=%s",
                (new_satiety, new_mood, new_status, cat["id"])
            )
            conn.commit()

            # 重新获取更新后的状态
            cat = conn.execute("SELECT * FROM cats WHERE id = %s", (cat["id"],)).fetchone()

    return {"has_cat": True, "cat": cat}

@app.post("/api/cat/adopt")
async def adopt_cat(body: AdoptIn):
    user = _require_user()
    await _check_rate_limit("adopt", user["userId"])
    with _get_db_conn() as conn:
        # 检查是否已领养
        existing = conn.execute("SELECT id FROM cats WHERE owner_id = %s", (user["userId"],)).fetchone()
        if existing:
            raise HTTPException(status_code=400, detail="You already have a cat!")

        row = conn.execute(
            "INSERT INTO cats (owner_id, name, persona_tag) VALUES (%s, %s, %s) RETURNING *",
            (user["userId"], body.name, body.persona_tag)
        ).fetchone()
        conn.commit()
    return row

@app.post("/api/cat/interact")
def interact_cat(body: InteractIn):
    user = _require_user()
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id = %s", (user["userId"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="No cat found")
        cat = _reset_daily_if_needed(conn, cat)

        new_satiety = cat["satiety_level"]
        new_mood = cat["mood_level"]
        new_affection = cat["affection_level"]

        status = "idle"
        if body.action_type == "feed":
            new_satiety = min(100, new_satiety + 30)
            new_affection = min(100, new_affection + 1)
            status = "eating"
        elif body.action_type == "pet":
            new_mood = min(100, new_mood + 20)
            new_affection = min(100, new_affection + 2)
            status = "purring"
        elif body.action_type == "play":
            new_mood = min(100, new_mood + 28)
            new_satiety = max(0, new_satiety - 4)
            new_affection = min(100, new_affection + 3)
            status = "playing"
        else:
            raise HTTPException(status_code=400, detail="Unsupported action")

        progress = dict(cat.get("daily_progress") or {})
        progress[body.action_type] = int(progress.get(body.action_type, 0)) + 1
        progress.setdefault("claimed", [])
        updated = conn.execute(
            "UPDATE cats SET satiety_level=%s, mood_level=%s, affection_level=%s,"
            " current_status=%s, daily_progress=%s, last_interact_time=NOW() WHERE id=%s RETURNING *",
            (new_satiety, new_mood, new_affection, status, json.dumps(progress), cat["id"]),
        ).fetchone()
        conn.commit()
    return {"message": "success", "action": body.action_type, "cat": updated}

@app.post("/api/cat/outfit")
def change_outfit(body: OutfitIn):
    user = _require_user()
    accessories = {"scarf", "daisy", "satchel", "nightcap", "bow", "box"}
    clothing = {"moss_cape", "picnic_apron", "raincoat", "acorn_knit", "berry_dress", "moon_robe"}
    allowed = accessories | clothing
    if body.outfit not in allowed or body.slot not in {"accessory", "clothing"}:
        raise HTTPException(status_code=400, detail="Unknown outfit or slot")
    if (body.slot == "accessory" and body.outfit not in accessories) or (body.slot == "clothing" and body.outfit not in clothing):
        raise HTTPException(status_code=400, detail="Outfit does not match slot")
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id = %s", (user["userId"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="No cat found")
        if body.outfit not in (cat.get("owned_items") or []):
            raise HTTPException(status_code=403, detail="Purchase this item first")
        required_level = {"scarf": 1, "daisy": 1, "satchel": 1, "nightcap": 2, "bow": 3, "box": 4, "moss_cape": 1, "picnic_apron": 1, "raincoat": 2, "acorn_knit": 2, "berry_dress": 3, "moon_robe": 4}[body.outfit]
        current_level = max(1, cat["affection_level"] // 10 + 1)
        if current_level < required_level:
            raise HTTPException(status_code=403, detail=f"Requires level {required_level}")
        column = "accessory" if body.slot == "accessory" else "clothing"
        updated = conn.execute(
            f"UPDATE cats SET {column}=%s, outfit=%s WHERE id=%s RETURNING *",
            (body.outfit, body.outfit, cat["id"]),
        ).fetchone()
        conn.commit()
    return {"cat": updated}


@app.get("/api/daily")
def get_daily_tasks():
    user = _require_user()
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id=%s", (user["userId"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="No cat found")
        cat = _reset_daily_if_needed(conn, cat)
        conn.commit()
    progress = cat.get("daily_progress") or {}
    claimed = set(progress.get("claimed", []))
    tasks = [
        {**task, "progress": min(task["target"], int(progress.get(task["id"], 0))), "claimed": task["id"] in claimed}
        for task in DAILY_TASKS
    ]
    return {"tasks": tasks, "leaf_coins": cat["leaf_coins"]}


@app.get("/api/checkin")
def get_checkin():
    user = _require_user()
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id=%s", (user["userId"],)).fetchone()
    if not cat:
        raise HTTPException(status_code=404, detail="No cat found")
    can_claim = cat.get("last_checkin_date") != date.today()
    next_streak = (cat.get("checkin_streak") or 0) + 1
    reward = 10 + min(next_streak, 7) * 2
    return {"can_claim": can_claim, "streak": cat.get("checkin_streak") or 0, "reward": reward}


@app.post("/api/checkin")
def claim_checkin():
    user = _require_user()
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id=%s FOR UPDATE", (user["userId"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="No cat found")
        last = cat.get("last_checkin_date")
        if last == date.today():
            raise HTTPException(status_code=409, detail="Already checked in today")
        streak = (cat.get("checkin_streak") or 0) + 1 if last == date.today() - timedelta(days=1) else 1
        reward = 10 + min(streak, 7) * 2
        updated = conn.execute(
            "UPDATE cats SET last_checkin_date=CURRENT_DATE,checkin_streak=%s,"
            " leaf_coins=leaf_coins+%s WHERE id=%s RETURNING *",
            (streak, reward, cat["id"]),
        ).fetchone()
        conn.commit()
    return {"cat": updated, "streak": streak, "reward": reward}


@app.post("/api/daily/claim")
def claim_daily_task(body: TaskClaimIn):
    user = _require_user()
    task = next((item for item in DAILY_TASKS if item["id"] == body.task_id), None)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id=%s FOR UPDATE", (user["userId"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="No cat found")
        cat = _reset_daily_if_needed(conn, cat)
        progress = dict(cat.get("daily_progress") or {})
        claimed = list(progress.get("claimed", []))
        if body.task_id in claimed:
            raise HTTPException(status_code=409, detail="Task already claimed")
        if int(progress.get(body.task_id, 0)) < task["target"]:
            raise HTTPException(status_code=409, detail="Task is not complete")
        claimed.append(body.task_id)
        progress["claimed"] = claimed
        updated = conn.execute(
            "UPDATE cats SET daily_progress=%s,leaf_coins=leaf_coins+%s WHERE id=%s RETURNING *",
            (json.dumps(progress), task["reward"], cat["id"]),
        ).fetchone()
        conn.commit()
    return {"cat": updated, "reward": task["reward"]}


@app.get("/api/shop")
def get_shop():
    user = _require_user()
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id=%s", (user["userId"],)).fetchone()
    if not cat:
        raise HTTPException(status_code=404, detail="No cat found")
    owned = set(cat.get("owned_items") or [])
    return {"items": [{**item, "owned": item["id"] in owned} for item in SHOP_ITEMS], "leaf_coins": cat["leaf_coins"]}


@app.post("/api/shop/buy")
def buy_shop_item(body: ShopBuyIn):
    user = _require_user()
    item = next((entry for entry in SHOP_ITEMS if entry["id"] == body.item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id=%s FOR UPDATE", (user["userId"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="No cat found")
        owned = list(cat.get("owned_items") or [])
        if item["id"] in owned:
            raise HTTPException(status_code=409, detail="Item already owned")
        level = max(1, cat["affection_level"] // 10 + 1)
        if level < item["level"]:
            raise HTTPException(status_code=403, detail=f"Requires level {item['level']}")
        if cat["leaf_coins"] < item["price"]:
            raise HTTPException(status_code=409, detail="Not enough leaf coins")
        owned.append(item["id"])
        updated = conn.execute(
            "UPDATE cats SET leaf_coins=leaf_coins-%s,owned_items=%s WHERE id=%s RETURNING *",
            (item["price"], owned, cat["id"]),
        ).fetchone()
        conn.commit()
    return {"cat": updated, "item": item}


ADVENTURE_DESTINATIONS = [
    {"name": "苔藓邮局", "emoji": "📮", "reward": "森林邮票"},
    {"name": "萤火溪谷", "emoji": "✨", "reward": "萤火玻璃瓶"},
    {"name": "橡果集市", "emoji": "🌰", "reward": "橡果铃铛"},
    {"name": "云朵车站", "emoji": "☁️", "reward": "一小片云"},
    {"name": "月桂图书馆", "emoji": "📚", "reward": "月桂书签"},
]


@app.get("/api/adventures")
def list_adventures():
    user = _require_user()
    with _get_db_conn() as conn:
        current = conn.execute(
            "SELECT * FROM adventures WHERE owner_id=%s AND status IN ('ongoing','ready')"
            " ORDER BY started_at DESC LIMIT 1",
            (user["userId"],),
        ).fetchone()
        if current and current["status"] == "ongoing" and current["returns_at"] <= datetime.now(timezone.utc):
            current = conn.execute(
                "UPDATE adventures SET status='ready' WHERE id=%s RETURNING *", (current["id"],)
            ).fetchone()
            conn.commit()
        history = conn.execute(
            "SELECT * FROM adventures WHERE owner_id=%s AND status='completed'"
            " ORDER BY completed_at DESC NULLS LAST, created_at DESC LIMIT 20",
            (user["userId"],),
        ).fetchall()
    return {"current": current, "history": history}


@app.post("/api/adventures/start")
def start_adventure():
    user = _require_user()
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id=%s", (user["userId"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="Adopt a cat first")
        active = conn.execute(
            "SELECT id FROM adventures WHERE owner_id=%s AND status IN ('ongoing','ready') LIMIT 1",
            (user["userId"],),
        ).fetchone()
        if active:
            raise HTTPException(status_code=409, detail="An adventure is already active")
        destination = random.choice(ADVENTURE_DESTINATIONS)
        duration = max(15, int(os.getenv("ADVENTURE_DURATION_SECONDS", "45")))
        returns_at = datetime.now(timezone.utc) + timedelta(seconds=duration)
        row = conn.execute(
            "INSERT INTO adventures"
            " (owner_id,cat_id,title,story,status,destination,returns_at,reward_name,reward_coins,postcard_emoji)"
            " VALUES (%s,%s,%s,'','ongoing',%s,%s,%s,%s,%s) RETURNING *",
            (
                user["userId"], cat["id"], f"前往{destination['name']}", destination["name"],
                returns_at, destination["reward"], random.randint(8, 18), destination["emoji"],
            ),
        ).fetchone()
        conn.execute("UPDATE cats SET current_status='roaming' WHERE id=%s", (cat["id"],))
        conn.commit()
    return {"adventure": row}


@app.post("/api/adventures/claim")
async def claim_adventure():
    user = _require_user()
    await _check_rate_limit("adventure", user["userId"])
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id=%s", (user["userId"],)).fetchone()
        adventure = conn.execute(
            "SELECT * FROM adventures WHERE owner_id=%s AND status IN ('ongoing','ready')"
            " ORDER BY started_at DESC LIMIT 1",
            (user["userId"],),
        ).fetchone()
        if not cat or not adventure:
            raise HTTPException(status_code=404, detail="No active adventure")
        if adventure["returns_at"] > datetime.now(timezone.utc):
            raise HTTPException(status_code=409, detail="The cat has not returned yet")
    prompt = (
        f"你是一只性格为“{cat['persona_tag']}”的小猫。你刚从{adventure['destination']}回来，"
        f"带回了{adventure['reward_name']}。请写一段80到120字、温暖俏皮的第一人称探险手帐，"
        "包含一个意外小插曲和一句想给主人说的话，不要使用标题。"
    )
    ai_degraded = False
    try:
        story = await _llm_chat([{"role": "user", "content": prompt}], max_tokens=240)
    except LLMProviderError:
        logger.warning("Adventure story used local fallback")
        ai_degraded = True
        story = (
            f"我从{adventure['destination']}回来啦！路上差点被一片叶子带错方向，"
            f"幸好跟着熟悉的气味找到了{adventure['reward_name']}。我把它装在小包里护了一路，"
            "连尾巴都累得垂下来了。不过想到你收到礼物时的样子，我又忍不住开心。下次也给我留一点窗边的故事吧。"
        )
    with _get_db_conn() as conn:
        completed = conn.execute(
            "UPDATE adventures SET status='completed',story=%s,completed_at=NOW() WHERE id=%s RETURNING *",
            (story, adventure["id"]),
        ).fetchone()
        updated_cat = conn.execute(
            "UPDATE cats SET current_status='idle',leaf_coins=leaf_coins+%s,"
            " affection_level=LEAST(100,affection_level+3) WHERE id=%s RETURNING *",
            (adventure["reward_coins"], cat["id"]),
        ).fetchone()
        conn.commit()
    return {"adventure": completed, "cat": updated_cat, "ai_degraded": ai_degraded}

def _bigrams(text: str) -> set[str]:
    compact = re.sub(r"\s+", "", text.lower())
    return {compact[i:i + 2] for i in range(max(0, len(compact) - 1))}


def _select_relevant_memories(rows: list[dict], query: str, limit: int = 4) -> list[dict]:
    query_tokens = _bigrams(query)
    def score(row: dict) -> float:
        tokens = _bigrams(row["content"])
        overlap = len(query_tokens & tokens) / max(1, len(query_tokens))
        return overlap * 10 + float(row.get("importance") or 1)
    return sorted(rows, key=score, reverse=True)[:limit]


def _local_memory(message: str) -> dict:
    emotion = next((x for x in ("难过", "委屈", "生气", "压力", "开心") if x in message), None)
    memory_type = "preference" if any(x in message for x in ("喜欢", "讨厌")) else "emotion" if emotion else "event"
    return {"memory_type": memory_type, "content": message[:180], "emotion": emotion, "importance": 3, "entities": {}}


async def _extract_memory(message: str) -> dict | None:
    triggers = ("我喜欢", "我不喜欢", "我讨厌", "我叫", "明天", "以后", "目标", "面试", "考试", "难过", "委屈", "生气", "压力", "开心")
    if not any(word in message for word in triggers):
        return None
    if not os.getenv("LLM_API_KEY"):
        return _local_memory(message)
    extraction_prompt = (
        "从用户消息中提取一条值得长期记住的信息，只返回JSON，不要Markdown。"
        "字段：memory_type(preference/event/emotion/goal)、content(第三人称简洁事实)、"
        "emotion(可为空)、importance(1到5)、entities(对象)。消息：" + message
    )
    raw = await _llm_chat([{"role": "user", "content": extraction_prompt}], max_tokens=220)
    try:
        parsed = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
        parsed["importance"] = min(5, max(1, int(parsed.get("importance", 2))))
        return parsed
    except Exception:
        return {"memory_type": "event", "content": message[:180], "emotion": None, "importance": 2, "entities": {}}


@app.get("/api/memories")
def list_memories():
    user = _require_user()
    with _get_db_conn() as conn:
        rows = conn.execute(
            "SELECT id,memory_type,content,emotion,importance,entities,access_count,created_at"
            " FROM memories WHERE owner_id=%s ORDER BY importance DESC,created_at DESC LIMIT 100",
            (user["userId"],),
        ).fetchall()
    return {"memories": rows}


@app.delete("/api/memories/{memory_id}", status_code=204)
def delete_memory(memory_id: int):
    user = _require_user()
    with _get_db_conn() as conn:
        result = conn.execute("DELETE FROM memories WHERE id=%s AND owner_id=%s", (memory_id, user["userId"]))
        conn.commit()
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Memory not found")
    return Response(status_code=204)


@app.post("/api/chat")
async def chat_with_cat(body: ChatIn):
    user = _require_user()
    await _check_rate_limit("chat", user["userId"])
    with _get_db_conn() as conn:
        cat = conn.execute("SELECT * FROM cats WHERE owner_id=%s", (user["userId"],)).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail="No cat found")
        cat = _reset_daily_if_needed(conn, cat)
        progress = dict(cat.get("daily_progress") or {})
        progress["chat"] = int(progress.get("chat", 0)) + 1
        progress.setdefault("claimed", [])
        conn.execute("UPDATE cats SET daily_progress=%s WHERE id=%s", (json.dumps(progress), cat["id"]))
        conn.execute(
            "INSERT INTO chat_logs (owner_id,cat_id,role,content) VALUES (%s,%s,'user',%s)",
            (user["userId"], cat["id"], body.message),
        )
        memory_rows = conn.execute(
            "SELECT id,content,importance FROM memories WHERE owner_id=%s ORDER BY created_at DESC LIMIT 50",
            (user["userId"],),
        ).fetchall()
        relevant = _select_relevant_memories(memory_rows, body.message)
        if relevant:
            ids = [row["id"] for row in relevant]
            conn.execute(
                "UPDATE memories SET access_count=access_count+1,last_accessed_at=NOW() WHERE id=ANY(%s)",
                (ids,),
            )
        conn.commit()
    memory_text = "；".join(row["content"] for row in relevant) if relevant else "暂无相关记忆"
    system_prompt = f"""
你是一只名为{cat['name']}的虚拟伴侣猫，性格是：{cat['persona_tag']}。
你和主人的亲密度是{cat['affection_level']}/100。与当前话题相关的长期记忆：{memory_text}。
自然地使用相关记忆，但不要说“数据库”或“我检索到”。回复简短、温暖、符合猫咪身份，允许加入动作描写。
"""
    ai_degraded = False
    try:
        reply = await _llm_chat([{"role": "system", "content": system_prompt}, {"role": "user", "content": body.message}])
    except LLMProviderError:
        logger.warning("Chat reply used local fallback")
        ai_degraded = True
        if any(word in body.message for word in ("累", "难过", "委屈", "压力")):
            reply = "（轻轻把爪子搭在你手上）AI 邮差暂时迷路了，但我还在这儿。今天辛苦啦，你慢慢说，我会听着。"
        else:
            reply = "（歪头蹭蹭你的手）AI 邮差暂时迷路了，不过我还在这儿陪你。要不要再摸摸我的头？"
    try:
        extracted = await _extract_memory(body.message)
    except LLMProviderError:
        logger.warning("Memory extraction used local fallback")
        triggers = ("我喜欢", "我不喜欢", "我讨厌", "我叫", "明天", "以后", "目标", "面试", "考试", "难过", "委屈", "生气", "压力", "开心")
        extracted = _local_memory(body.message) if any(word in body.message for word in triggers) else None
    with _get_db_conn() as conn:
        if extracted:
            conn.execute(
                "INSERT INTO memories (owner_id,cat_id,memory_type,content,emotion,importance,entities)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    user["userId"], cat["id"], extracted.get("memory_type", "event"),
                    extracted.get("content", body.message[:180]), extracted.get("emotion"),
                    extracted.get("importance", 2), json.dumps(extracted.get("entities", {}), ensure_ascii=False),
                ),
            )
        conn.execute(
            "INSERT INTO chat_logs (owner_id,cat_id,role,content) VALUES (%s,%s,'cat',%s)",
            (user["userId"], cat["id"], reply),
        )
        conn.commit()
    return {"reply": reply, "memory_created": bool(extracted), "memories_used": len(relevant), "ai_degraded": ai_degraded}


# ── 静态前端托管 ─────────────────────────────────────────────────────────────
if (FRONTEND_DIST / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST / "assets")), name="assets")

@app.get("/")
def index():
    if not INDEX_HTML.exists():
        return HTMLResponse("<h1>frontend/dist 不存在</h1><p>请先跑 prepack.sh 构建前端</p>", status_code=503)
    return FileResponse(INDEX_HTML)

@app.get("/{full_path:path}")
def spa_fallback(full_path: str):
    if full_path.startswith("api/"):
        return JSONResponse({"error": "not found"}, status_code=404)
    real = FRONTEND_DIST / full_path
    if real.is_file():
        return FileResponse(real)
    if INDEX_HTML.exists():
        return FileResponse(INDEX_HTML)
    return JSONResponse({"error": "frontend/dist 未 build"}, status_code=503)
