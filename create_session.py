# Run locally once: python create_session.py
# Keep the printed session string private and save it as TELEGRAM_SESSION in GitHub Secrets.
from telethon.sync import TelegramClient
from telethon.sessions import StringSession

api_id = int(input("Telegram API ID: ").strip())
api_hash = input("Telegram API HASH: ").strip()
phone = input("Phone number (with country code): ").strip()

with TelegramClient(StringSession(), api_id, api_hash) as client:
    client.start(phone=phone)
    print("\nYour TELEGRAM_SESSION (keep it secret):\n")
    print(client.session.save())
