# -*- coding: utf-8 -*-
"""EasyNotif 2: monitor a public Telegram channel page and notify Bale subscribers."""

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup
from cryptography.fernet import Fernet, InvalidToken

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.enc"
CHANNEL = os.getenv("TELEGRAM_CHANNEL", "mofidsecuritiesofficial").strip().lstrip("@")
TAG = "#عرضه_اولیه"
BALE_API = "https://tapi.bale.ai/bot{}/{}"
TELEGRAM_PAGE = "https://t.me/s/{}"
REQUEST_TIMEOUT = 30
MAX_TELEGRAM_PAGES = 15
MAX_BALE_TEXT = 3900
RUN_DURATION_SECONDS = 355 * 60
BALE_POLL_INTERVAL_SECONDS = 30
CHANNEL_CHECK_INTERVAL_SECONDS = 60 * 60

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("EasyNotif")


def get_session() -> requests.Session:
    session = requests.Session()
    # Ordinary HTTP negotiation headers; no attempt is made to bypass access controls.
    session.headers.update({
        "User-Agent": "EasyNotif/2.0 (public Telegram channel monitor)",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.7",
    })
    return session


def get_fernet() -> Fernet:
    key = os.getenv("STATE_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("Missing STATE_ENCRYPTION_KEY GitHub Secret.")
    try:
        return Fernet(key.encode("utf-8"))
    except Exception as exc:
        raise RuntimeError("STATE_ENCRYPTION_KEY is not a valid Fernet key.") from exc


def empty_state() -> dict[str, Any]:
    return {"initialized": False, "last_message_id": 0, "last_update_id": 0, "users": []}


def load_state(fernet: Fernet) -> dict[str, Any]:
    if not STATE_FILE.exists():
        return empty_state()
    try:
        state = json.loads(fernet.decrypt(STATE_FILE.read_bytes()).decode("utf-8"))
        base = empty_state()
        base.update(state)
        base["users"] = sorted({str(item) for item in base.get("users", [])})
        return base
    except (InvalidToken, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            "Cannot decrypt state.enc. Check that STATE_ENCRYPTION_KEY has not changed."
        ) from exc


def save_state(state: dict[str, Any], fernet: Fernet) -> None:
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    STATE_FILE.write_bytes(fernet.encrypt(raw))


def bale_call(token: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    response = requests.post(
        BALE_API.format(token, method), json=payload, timeout=REQUEST_TIMEOUT
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("ok", False):
        raise RuntimeError(f"Bale API {method} failed: {data}")
    return data


def send_bale_message(token: str, chat_id: str, message: str) -> None:
    bale_call(token, "sendMessage", {"chat_id": chat_id, "text": message})


def poll_bale_users(token: str, state: dict[str, Any]) -> None:
    offset = int(state.get("last_update_id", 0)) + 1
    updates = bale_call(
        token, "getUpdates", {"offset": offset, "timeout": 0}
    ).get("result") or []
    users = set(state.get("users", []))

    for update in updates:
        update_id = int(update.get("update_id", 0))
        state["last_update_id"] = max(int(state.get("last_update_id", 0)), update_id)
        message = update.get("message") or update.get("edited_message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        body = (message.get("text") or "").strip()
        if chat_id is None or not body:
            continue

        chat_id = str(chat_id)
        command = body.split()[0].split("@")[0].lower()
        if command == "/start":
            if chat_id not in users:
                users.add(chat_id)
                send_bale_message(
                    token,
                    chat_id,
                    "عضویت شما در EasyNotif فعال شد.\n"
                    "از این به بعد اطلاعیه‌های جدید دارای هشتگ #عرضه_اولیه را دریافت می‌کنید.\n"
                    "برای لغو عضویت: /stop",
                )
                log.info("New Bale subscriber registered.")
        elif command == "/stop" and chat_id in users:
            users.remove(chat_id)
            send_bale_message(token, chat_id, "عضویت شما در EasyNotif لغو شد.")

    state["users"] = sorted(users)


def has_target_tag(body: str) -> bool:
    return re.search(r"(?<!\w)#عرضه_اولیه(?!\w)", body or "") is not None


def parse_channel_posts(html: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    posts: list[dict[str, Any]] = []
    nodes = soup.select(".tgme_widget_message[data-post]")

    for node in nodes:
        post_ref = node.get("data-post", "")
        try:
            message_id = int(post_ref.rsplit("/", 1)[1])
        except (IndexError, ValueError):
            continue

        text_node = node.select_one(".tgme_widget_message_text")
        body = text_node.get_text("\n", strip=True) if text_node else ""
        permalink_node = node.select_one("a.tgme_widget_message_date")
        link = (
            permalink_node.get("href")
            if permalink_node and permalink_node.get("href")
            else f"https://t.me/{CHANNEL}/{message_id}"
        )
        posts.append({"id": message_id, "text": body, "url": link})

    return posts


def fetch_channel_page(session: requests.Session, before: int | None = None) -> list[dict[str, Any]]:
    url = TELEGRAM_PAGE.format(quote(CHANNEL, safe=""))
    params = {"before": before} if before is not None else None
    response = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    posts = parse_channel_posts(response.text)
    if not posts:
        raise RuntimeError(
            "No channel posts were found in the public preview. "
            "The channel may be unavailable or Telegram may have changed its page."
        )
    return posts


def fetch_new_posts(session: requests.Session, last_id: int) -> list[dict[str, Any]]:
    """Fetch pages until the saved cursor is reached, so bursts are not silently skipped."""
    page = fetch_channel_page(session)
    collected = {post["id"]: post for post in page}
    oldest_id = min(collected)

    if oldest_id <= last_id:
        return sorted(
            (post for post in collected.values() if post["id"] > last_id),
            key=lambda item: item["id"],
        )

    for _ in range(MAX_TELEGRAM_PAGES - 1):
        time.sleep(1.0)
        older_page = fetch_channel_page(session, before=oldest_id)
        next_oldest = min(post["id"] for post in older_page)
        if next_oldest >= oldest_id:
            raise RuntimeError("Telegram pagination did not move to older posts.")
        collected.update({post["id"]: post for post in older_page})
        oldest_id = next_oldest
        if oldest_id <= last_id:
            return sorted(
                (post for post in collected.values() if post["id"] > last_id),
                key=lambda item: item["id"],
            )

    raise RuntimeError(
        "More than the configured Telegram page limit of new posts are waiting. "
        "Cursor was not advanced; increase MAX_TELEGRAM_PAGES and rerun."
    )


def split_message(message: str, limit: int = MAX_BALE_TEXT) -> list[str]:
    chunks: list[str] = []
    remaining = message.strip()
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks or [""]


def deliver_post(token: str, users: list[str], post: dict[str, Any]) -> None:
    body = (post.get("text") or "").strip()
    outgoing = (
        "🔔 اطلاعیه عرضه اولیه جدید\n\n"
        f"{body}\n\n"
        f"مشاهده پست اصلی: {post['url']}"
    )
    failures = []
    for chat_id in users:
        try:
            for chunk in split_message(outgoing):
                send_bale_message(token, chat_id, chunk)
        except Exception as exc:
            failures.append((chat_id, str(exc)))
            log.exception("Delivery failed for one Bale subscriber.")
    if failures:
        raise RuntimeError(
            f"Delivery failed for {len(failures)} subscriber(s); cursor was not advanced."
        )


def check_channel(token: str, state: dict[str, Any]) -> None:
    with get_session() as session:
        if not state.get("initialized"):
            latest = fetch_channel_page(session)
            state["last_message_id"] = max(post["id"] for post in latest)
            state["initialized"] = True
            log.info(
                "First-run baseline saved at message ID %s; old posts will not be sent.",
                state["last_message_id"],
            )
            return

        last_id = int(state.get("last_message_id", 0))
        new_posts = fetch_new_posts(session, last_id)
        if not new_posts:
            log.info("No new channel posts.")
            return

        users = list(state.get("users", []))
        for post in new_posts:
            message_id = int(post["id"])
            body = post.get("text", "")
            if has_target_tag(body):
                log.info("Matching post found: %s", message_id)
                if users:
                    deliver_post(token, users, post)
                else:
                    log.info("Matching post found, but there are no Bale subscribers.")
            else:
                log.info("New post %s has no target hashtag.", message_id)

            state["last_message_id"] = message_id


def main() -> None:
    token = os.getenv("BALE_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing BALE_BOT_TOKEN GitHub Secret.")

    fernet = get_fernet()
    state = load_state(fernet)
    started_at = time.monotonic()
    stop_at = started_at + RUN_DURATION_SECONDS
    next_bale_poll = started_at
    next_channel_check = started_at

    log.info(
        "EasyNotif active for %d minutes. Bale polling: every %d seconds; Telegram: every %d seconds.",
        RUN_DURATION_SECONDS // 60,
        BALE_POLL_INTERVAL_SECONDS,
        CHANNEL_CHECK_INTERVAL_SECONDS,
    )

    while time.monotonic() < stop_at:
        now = time.monotonic()

        if now >= next_bale_poll:
            poll_bale_users(token, state)
            save_state(state, fernet)
            next_bale_poll = time.monotonic() + BALE_POLL_INTERVAL_SECONDS

        now = time.monotonic()
        if now >= next_channel_check and now < stop_at:
            check_channel(token, state)
            save_state(state, fernet)
            next_channel_check = time.monotonic() + CHANNEL_CHECK_INTERVAL_SECONDS

        now = time.monotonic()
        wake_at = min(next_bale_poll, next_channel_check, stop_at)
        time.sleep(max(1.0, min(5.0, wake_at - now)))

    save_state(state, fernet)
    log.info(
        "Six-hour cycle finished. Subscribers: %d | Last channel message ID: %s",
        len(state["users"]),
        state["last_message_id"],
    )


if __name__ == "__main__":
    main()
