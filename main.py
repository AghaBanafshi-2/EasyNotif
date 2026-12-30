# -*- coding: utf-8 -*-
"""EasyNotif: forward only newly published IPO-tagged channel posts to Bale users."""

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import requests
from cryptography.fernet import Fernet, InvalidToken
from telethon import TelegramClient
from telethon.sessions import StringSession

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.enc"
CHANNEL = os.getenv("TELEGRAM_CHANNEL", "mofidsecuritiesofficial").lstrip("@")
TAG = "#عرضه_اولیه"
BALE_API = "https://tapi.bale.ai/bot{}/{}"
REQUEST_TIMEOUT = 25

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("EasyNotif")


def get_fernet() -> Fernet:
    key = os.getenv("STATE_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("Missing STATE_ENCRYPTION_KEY GitHub Secret.")
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise RuntimeError("STATE_ENCRYPTION_KEY is not a valid Fernet key.") from exc


def empty_state() -> dict[str, Any]:
    return {
        "initialized": False,
        "last_message_id": 0,
        "last_update_id": 0,
        "users": [],
    }


def load_state(fernet: Fernet) -> dict[str, Any]:
    if not STATE_FILE.exists():
        return empty_state()
    try:
        raw = fernet.decrypt(STATE_FILE.read_bytes())
        state = json.loads(raw.decode("utf-8"))
        base = empty_state()
        base.update(state)
        base["users"] = sorted({str(x) for x in base.get("users", [])})
        return base
    except (InvalidToken, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            "Cannot decrypt state.enc. Check that STATE_ENCRYPTION_KEY has not changed."
        ) from exc


def save_state(state: dict[str, Any], fernet: Fernet) -> None:
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    STATE_FILE.write_bytes(fernet.encrypt(payload))


def bale_call(token: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = BALE_API.format(token, method)
    response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    data = response.json()
    if not data.get("ok", False):
        raise RuntimeError(f"Bale API {method} failed: {data}")
    return data


def send_bale_message(token: str, chat_id: str, text: str) -> None:
    bale_call(token, "sendMessage", {"chat_id": chat_id, "text": text})


def poll_bale_users(token: str, state: dict[str, Any]) -> None:
    """Register /start users and allow /stop to unsubscribe."""
    offset = int(state.get("last_update_id", 0)) + 1
    data = bale_call(token, "getUpdates", {"offset": offset, "timeout": 0})
    updates = data.get("result") or []
    users = set(state.get("users", []))

    for update in updates:
        update_id = int(update.get("update_id", 0))
        state["last_update_id"] = max(int(state.get("last_update_id", 0)), update_id)
        message = update.get("message") or update.get("edited_message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        text = (message.get("text") or "").strip()
        if chat_id is None or not text:
            continue

        chat_id = str(chat_id)
        command = text.split()[0].split("@")[0].lower()

        if command == "/start":
            is_new = chat_id not in users
            users.add(chat_id)
            if is_new:
                send_bale_message(
                    token,
                    chat_id,
                    "عضویت شما در EasyNotif فعال شد. از این به بعد فقط اطلاعیه‌های جدید دارای هشتگ #عرضه_اولیه برایتان ارسال می‌شوند.\nبرای لغو عضویت: /stop",
                )
                log.info("New Bale subscriber registered.")
        elif command == "/stop":
            if chat_id in users:
                users.remove(chat_id)
                send_bale_message(token, chat_id, "عضویت شما در EasyNotif لغو شد.")

    state["users"] = sorted(users)


def has_target_tag(text: str) -> bool:
    # Match the exact hashtag, while allowing punctuation around it.
    return re.search(r"(?<!\w)#عرضه_اولیه(?!\w)", text or "") is not None


async def check_channel(token: str, state: dict[str, Any]) -> None:
    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
    session = os.getenv("TELEGRAM_SESSION", "").strip()
    if not api_id or not api_hash or not session:
        raise RuntimeError(
            "Missing TELEGRAM_API_ID, TELEGRAM_API_HASH, or TELEGRAM_SESSION secret."
        )

    client = TelegramClient(StringSession(session), int(api_id), api_hash)
    await client.start()
    try:
        channel = await client.get_entity(CHANNEL)

        # First run is a baseline only: save the newest ID and do NOT replay history.
        if not state.get("initialized"):
            latest = await client.get_messages(channel, limit=1)
            state["last_message_id"] = int(latest[0].id) if latest else 0
            state["initialized"] = True
            log.info(
                "First run baseline saved at message ID %s; old posts will not be sent.",
                state["last_message_id"],
            )
            return

        last_id = int(state.get("last_message_id", 0))
        new_messages = []
        async for msg in client.iter_messages(channel, min_id=last_id, reverse=True):
            if int(msg.id) > last_id:
                new_messages.append(msg)

        if not new_messages:
            log.info("No new channel posts.")
            return

        users = list(state.get("users", []))
        for msg in new_messages:
            msg_id = int(msg.id)
            body = (msg.message or "").strip()

            if has_target_tag(body):
                source_link = f"https://t.me/{CHANNEL}/{msg_id}"
                outgoing = (
                    "🔔 اطلاعیه عرضه اولیه جدید\n\n"
                    f"{body}\n\n"
                    f"مشاهده پست اصلی: {source_link}"
                )
                log.info("Matching post found: %s", msg_id)
                for chat_id in users:
                    try:
                        send_bale_message(token, chat_id, outgoing)
                    except requests.HTTPError as exc:
                        # A user may have blocked the bot; continue notifying others.
                        log.warning("Could not send to one subscriber: %s", exc)
                    except Exception:
                        log.exception("Unexpected delivery error for one subscriber.")
            else:
                log.info("New post %s has no target hashtag.", msg_id)

            # Advance for every new post, not only matching posts, preventing rescans.
            state["last_message_id"] = msg_id

    finally:
        await client.disconnect()


def main() -> None:
    token = os.getenv("BALE_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing BALE_BOT_TOKEN GitHub Secret.")

    fernet = get_fernet()
    state = load_state(fernet)

    # Poll /start and /stop first so new subscribers are ready for this run.
    poll_bale_users(token, state)
    asyncio.run(check_channel(token, state))

    save_state(state, fernet)
    log.info(
        "Run complete. Subscribers: %d | Last channel message ID: %s",
        len(state["users"]),
        state["last_message_id"],
    )


if __name__ == "__main__":
    main()
