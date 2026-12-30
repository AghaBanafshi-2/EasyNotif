# -*- coding: utf-8 -*-
"""Async EasyNotif: public Telegram preview monitor with Bale notifications."""

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp
from bs4 import BeautifulSoup
from cryptography.fernet import Fernet, InvalidToken

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.enc"
CHANNEL = os.getenv("TELEGRAM_CHANNEL", "mofidsecuritiesofficial").strip().lstrip("@")
TAG = "#عرضه_اولیه"
BALE_API = "https://tapi.bale.ai/bot{}/{}"
TELEGRAM_PAGE = "https://t.me/s/{}"
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20, connect=8)
MAX_TELEGRAM_PAGES = 15
MAX_BALE_TEXT = 3900
RUN_DURATION_SECONDS = 355 * 60
BALE_POLL_INTERVAL_SECONDS = 3
CHANNEL_CHECK_INTERVAL_SECONDS = 60
DEBUG_QUEUE_SIZE = 500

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
        "debug_users": [],
    }


def load_state(fernet: Fernet) -> dict[str, Any]:
    if not STATE_FILE.exists():
        return empty_state()
    try:
        state = json.loads(fernet.decrypt(STATE_FILE.read_bytes()).decode("utf-8"))
        base = empty_state()
        base.update(state)
        base["users"] = sorted({str(item) for item in base.get("users", [])})
        base["debug_users"] = sorted({str(item) for item in base.get("debug_users", [])})
        return base
    except (InvalidToken, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            "Cannot decrypt state.enc. Check that STATE_ENCRYPTION_KEY has not changed."
        ) from exc


def save_state(state: dict[str, Any], fernet: Fernet) -> None:
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    STATE_FILE.write_bytes(fernet.encrypt(raw))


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


def has_target_tag(body: str) -> bool:
    return re.search(r"(?<!\w)#عرضه_اولیه(?!\w)", body or "") is not None


def parse_channel_posts(html: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    posts: list[dict[str, Any]] = []
    for node in soup.select(".tgme_widget_message[data-post]"):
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


async def http_get_text(
    session: aiohttp.ClientSession, url: str, params: dict[str, Any] | None = None
) -> str:
    async with session.get(url, params=params) as response:
        response.raise_for_status()
        return await response.text()


async def fetch_channel_page(
    session: aiohttp.ClientSession, before: int | None = None
) -> list[dict[str, Any]]:
    url = TELEGRAM_PAGE.format(quote(CHANNEL, safe=""))
    params = {"before": before} if before is not None else None
    html = await http_get_text(session, url, params)
    posts = parse_channel_posts(html)
    if not posts:
        raise RuntimeError(
            "No channel posts were found in the public preview. "
            "The channel may be unavailable or Telegram may have changed its page."
        )
    return posts


async def fetch_new_posts(
    session: aiohttp.ClientSession, last_id: int
) -> list[dict[str, Any]]:
    page = await fetch_channel_page(session)
    collected = {post["id"]: post for post in page}
    oldest_id = min(collected)
    if oldest_id <= last_id:
        return sorted(
            (post for post in collected.values() if post["id"] > last_id),
            key=lambda item: item["id"],
        )

    for _ in range(MAX_TELEGRAM_PAGES - 1):
        await asyncio.sleep(0.25)
        older_page = await fetch_channel_page(session, before=oldest_id)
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


async def bale_call(
    session: aiohttp.ClientSession, token: str, method: str, payload: dict[str, Any]
) -> dict[str, Any]:
    url = BALE_API.format(token, method)
    async with session.post(url, json=payload) as response:
        response.raise_for_status()
        data = await response.json(content_type=None)
    if not data.get("ok", False):
        raise RuntimeError(f"Bale API {method} failed: {data}")
    return data


async def send_bale_message(
    session: aiohttp.ClientSession, token: str, chat_id: str, message: str
) -> None:
    await bale_call(
        session, token, "sendMessage", {"chat_id": chat_id, "text": message}
    )


def queue_debug(
    queue: asyncio.Queue[tuple[str, str]],
    state: dict[str, Any],
    message: str,
) -> None:
    log.info("[DEVDEBUG] %s", message)
    for chat_id in list(state.get("debug_users", [])):
        try:
            queue.put_nowait(
                (str(chat_id), "🛠 EasyNotif DEBUG\n" + message[:3500])
            )
        except asyncio.QueueFull:
            log.warning("Debug queue is full; dropping one diagnostic message.")
            break


async def debug_sender(
    session: aiohttp.ClientSession,
    token: str,
    queue: asyncio.Queue[tuple[str, str]],
) -> None:
    while True:
        chat_id, message = await queue.get()
        try:
            await send_bale_message(session, token, chat_id, message)
        except Exception:
            log.exception("Could not deliver a queued debug update.")
        finally:
            queue.task_done()


async def test_channel_now(
    session: aiohttp.ClientSession,
    token: str,
    state: dict[str, Any],
    chat_id: str,
    debug_queue: asyncio.Queue[tuple[str, str]],
) -> None:
    queue_debug(debug_queue, state, "Manual /testdev started in background.")
    posts = await fetch_channel_page(session)
    posts.sort(key=lambda item: item["id"], reverse=True)
    tagged = [post for post in posts if has_target_tag(post.get("text", ""))]
    latest = posts[0]
    lines = [
        "🧪 تست زنده کانال انجام شد.",
        f"کانال: @{CHANNEL}",
        f"آخرین پست دیده‌شده: {latest['id']}",
        f"هشتگ در آخرین پست: {'✅ دارد' if has_target_tag(latest.get('text', '')) else '❌ ندارد'}",
        f"پست‌های دارای {TAG} در صفحه فعلی: {len(tagged)}",
    ]
    if tagged:
        chosen = tagged[0]
        full_text = (chosen.get("text") or "").strip() or (
            "(متن قابل استخراجی در پیش‌نمایش عمومی وجود ندارد)"
        )
        lines += ["", "متن پست دارای هشتگ:", full_text, "", "لینک پست:", chosen["url"]]
    else:
        lines.append("در پست‌های قابل مشاهده در صفحه فعلی، این هشتگ پیدا نشد.")
    for part in split_message("\n".join(lines)):
        await send_bale_message(session, token, chat_id, part)
    queue_debug(
        debug_queue,
        state,
        f"/testdev completed: latest_post={latest['id']}, tagged_posts_in_page={len(tagged)}.",
    )


async def poll_bale_users(
    session: aiohttp.ClientSession,
    token: str,
    state: dict[str, Any],
    debug_queue: asyncio.Queue[tuple[str, str]],
) -> None:
    offset = int(state.get("last_update_id", 0)) + 1
    updates = (
        await bale_call(
            session, token, "getUpdates", {"offset": offset, "timeout": 0}
        )
    ).get("result") or []
    users = set(state.get("users", []))
    debug_users = set(state.get("debug_users", []))

    for update in updates:
        state["last_update_id"] = max(
            int(state.get("last_update_id", 0)), int(update.get("update_id", 0))
        )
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
                await send_bale_message(
                    session,
                    token,
                    chat_id,
                    "عضویت شما در EasyNotif فعال شد.\n"
                    "از این به بعد اطلاعیه‌های جدید دارای هشتگ #عرضه_اولیه را دریافت می‌کنید.\n"
                    "برای لغو عضویت: /stop",
                )
                queue_debug(debug_queue, state, f"New subscriber registered: chat_id={chat_id}.")
        elif command == "/stop":
            if chat_id in users:
                users.remove(chat_id)
                await send_bale_message(session, token, chat_id, "عضویت شما در EasyNotif لغو شد.")
                queue_debug(debug_queue, state, f"Subscriber unsubscribed: chat_id={chat_id}.")
        elif command == "/devdebug":
            if chat_id not in debug_users:
                debug_users.add(chat_id)
                state["debug_users"] = sorted(debug_users)
                await send_bale_message(
                    session,
                    token,
                    chat_id,
                    "🛠 گزارش دیباگ فعال شد. از این به بعد رویدادهای اجرای ربات برایت ارسال می‌شود. برای توقف: /stopdebug",
                )
                log.info("A chat enabled private debug notifications.")
            else:
                await send_bale_message(session, token, chat_id, "گزارش دیباگ برای این گفتگو از قبل فعال است.")
        elif command == "/stopdebug":
            if chat_id in debug_users:
                debug_users.remove(chat_id)
                state["debug_users"] = sorted(debug_users)
            await send_bale_message(session, token, chat_id, "گزارش دیباگ برای این گفتگو غیرفعال شد.")
        elif command in {"/testdev", "/devtest"}:
            # Acknowledge first. The network check runs independently and cannot block polling.
            await send_bale_message(
                session, token, chat_id,
                "⏳ درخواست تست دریافت شد؛ نتیجه به‌محض پایان بررسی ارسال می‌شود.",
            )
            asyncio.create_task(
                run_test_task(session, token, state, chat_id, debug_queue),
                name=f"testdev-{chat_id}",
            )

    state["users"] = sorted(users)
    state["debug_users"] = sorted(debug_users)


async def run_test_task(
    session: aiohttp.ClientSession,
    token: str,
    state: dict[str, Any],
    chat_id: str,
    debug_queue: asyncio.Queue[tuple[str, str]],
) -> None:
    try:
        await test_channel_now(session, token, state, chat_id, debug_queue)
    except Exception as exc:
        log.exception("/testdev failed.")
        try:
            await send_bale_message(
                session, token, chat_id,
                f"❌ تست کانال ناموفق بود: {type(exc).__name__}: {str(exc)[:1800]}",
            )
        except Exception:
            log.exception("Could not send /testdev failure message.")
        queue_debug(debug_queue, state, f"/testdev failed: {type(exc).__name__}: {exc}")


async def deliver_post(
    session: aiohttp.ClientSession, token: str, users: list[str], post: dict[str, Any]
) -> None:
    body = (post.get("text") or "").strip()
    outgoing = (
        "🔔 اطلاعیه عرضه اولیه جدید\n\n"
        f"{body}\n\n"
        f"مشاهده پست اصلی: {post['url']}"
    )

    semaphore = asyncio.Semaphore(8)

    async def deliver_one(chat_id: str) -> None:
        async with semaphore:
            for chunk in split_message(outgoing):
                await send_bale_message(session, token, chat_id, chunk)

    results = await asyncio.gather(
        *(deliver_one(chat_id) for chat_id in users), return_exceptions=True
    )
    failures = [result for result in results if isinstance(result, Exception)]
    if failures:
        raise RuntimeError(f"Delivery failed for {len(failures)} subscriber(s); cursor was not advanced.")


async def check_channel(
    session: aiohttp.ClientSession,
    token: str,
    state: dict[str, Any],
    debug_queue: asyncio.Queue[tuple[str, str]],
) -> None:
    if not state.get("initialized"):
        latest = await fetch_channel_page(session)
        state["last_message_id"] = max(post["id"] for post in latest)
        state["initialized"] = True
        queue_debug(
            debug_queue, state,
            "First-run baseline saved at message ID "
            + str(state["last_message_id"]) + "; old posts will not be sent.",
        )
        return

    last_id = int(state.get("last_message_id", 0))
    new_posts = await fetch_new_posts(session, last_id)
    if not new_posts:
        queue_debug(debug_queue, state, "Telegram check completed: no new posts.")
        return

    users = list(state.get("users", []))
    for post in new_posts:
        message_id = int(post["id"])
        if has_target_tag(post.get("text", "")):
            queue_debug(
                debug_queue, state,
                "Matching post found: id=" + str(message_id) + ", url=" + post["url"] + ".",
            )
            if users:
                await deliver_post(session, token, users, post)
            else:
                queue_debug(debug_queue, state, "Matching post found, but there are no Bale subscribers.")
        else:
            queue_debug(
                debug_queue, state,
                "New Telegram post id=" + str(message_id) + " checked; target hashtag absent.",
            )
        state["last_message_id"] = message_id


async def main_async() -> None:
    token = os.getenv("BALE_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing BALE_BOT_TOKEN GitHub Secret.")

    fernet = get_fernet()
    state = load_state(fernet)
    headers = {
        "User-Agent": "EasyNotif/2.1 (public Telegram channel monitor)",
        "Accept": "text/html,application/json",
        "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.7",
    }
    connector = aiohttp.TCPConnector(limit=30, ttl_dns_cache=300)
    async with aiohttp.ClientSession(
        timeout=REQUEST_TIMEOUT, headers=headers, connector=connector
    ) as session:
        debug_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue(maxsize=DEBUG_QUEUE_SIZE)
        debug_task = asyncio.create_task(
            debug_sender(session, token, debug_queue), name="debug-sender"
        )
        started_at = time.monotonic()
        stop_at = started_at + RUN_DURATION_SECONDS
        next_channel_check = started_at
        channel_task: asyncio.Task | None = None
        queue_debug(
            debug_queue, state,
            f"Async cycle started. Bale polling every {BALE_POLL_INTERVAL_SECONDS}s; "
            f"Telegram check every {CHANNEL_CHECK_INTERVAL_SECONDS}s.",
        )
        log.info(
            "Async EasyNotif active for %d minutes. Bale polling=%ds, Telegram check=%ds.",
            RUN_DURATION_SECONDS // 60,
            BALE_POLL_INTERVAL_SECONDS,
            CHANNEL_CHECK_INTERVAL_SECONDS,
        )

        try:
            while time.monotonic() < stop_at:
                cycle_started = time.monotonic()
                try:
                    # Bale polling is independent of Telegram work and debug delivery.
                    await poll_bale_users(session, token, state, debug_queue)
                    save_state(state, fernet)
                except Exception as exc:
                    log.exception("Bale polling failed.")
                    queue_debug(debug_queue, state, f"Bale polling error: {type(exc).__name__}: {exc}")

                now = time.monotonic()
                if now >= next_channel_check and now < stop_at and (
                    channel_task is None or channel_task.done()
                ):
                    async def channel_job() -> None:
                        try:
                            queue_debug(debug_queue, state, "Scheduled Telegram check started.")
                            await check_channel(session, token, state, debug_queue)
                            save_state(state, fernet)
                        except Exception as exc:
                            log.exception("Telegram channel check failed.")
                            queue_debug(debug_queue, state, f"Telegram check error: {type(exc).__name__}: {exc}")

                    # Do not await a slow channel request in the Bale polling loop.
                    channel_task = asyncio.create_task(channel_job(), name="telegram-check")
                    next_channel_check = now + CHANNEL_CHECK_INTERVAL_SECONDS

                elapsed = time.monotonic() - cycle_started
                await asyncio.sleep(max(0.1, BALE_POLL_INTERVAL_SECONDS - elapsed))
        finally:
            save_state(state, fernet)
            queue_debug(debug_queue, state, "Async cycle finished.")
            await asyncio.sleep(0.2)
            debug_task.cancel()
            try:
                await debug_task
            except asyncio.CancelledError:
                pass


def main() -> None:
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
