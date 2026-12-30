# EasyNotif

EasyNotif checks the public preview of the Telegram channel
[@mofidsecuritiesofficial](https://t.me/mofidsecuritiesofficial) for new posts
containing the exact hashtag `#عرضه_اولیه`, then sends the complete available
post text and its original link to subscribed Bale users.

## How it works

- Bale commands are polled independently so channel checks do not block bot replies.
- The public Telegram channel is checked once per hour.
- New matching posts are delivered to all users who have subscribed with `/start`.
- Users can unsubscribe at any time with `/stop`.
- The first run stores the latest visible post as a baseline and does not send old posts.
- Subscriber IDs and the post cursor are stored in encrypted `state.enc`.

The project uses the public Telegram preview page. It does not require a Telegram
phone login, `api_id`, `api_hash`, Telethon, or a String Session.

## GitHub Actions setup

Add these repository secrets under **Settings → Secrets and variables → Actions**:

| Secret | Value |
| --- | --- |
| `BALE_BOT_TOKEN` | Your Bale bot token |
| `STATE_ENCRYPTION_KEY` | A Fernet-compatible encryption key |

Generate a key with:

```bash
python -m pip install cryptography
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Keep both secrets private. Do not change the encryption key after the bot has
created `state.enc`, or the existing state cannot be decrypted.

## Run and test

1. Add both secrets to the repository.
2. Open **Actions → EasyNotif notifier** and run the workflow manually once.
3. The first successful run saves the current latest post ID as the starting point.
4. Open the Bale bot and send `/start` to subscribe.

GitHub Actions is scheduled hourly on the repository's default branch. GitHub may
delay scheduled workflow starts, so this is an hourly target rather than a
guaranteed exact-time delivery service. Each run stays active for about 55 minutes
to keep Bale command handling responsive between scheduled channel checks.

## Bale commands

| Command | Action |
| --- | --- |
| `/start` | Subscribe to notifications |
| `/stop` | Unsubscribe |
| `/testdev` or `/devtest` | Check the currently visible channel preview immediately |
| `/devdebug` | Enable diagnostic messages for the current chat |
| `/stopdebug` | Disable diagnostic messages |

## Limitations

- Only newly discovered posts containing the exact hashtag are forwarded.
- The bot sends available post text and the original link; it does not copy media.
- The public Telegram preview may be unavailable or change its page structure.
- If a notification delivery fails, the post cursor is not advanced. A retry may
  therefore send a duplicate to users who received the earlier attempt.
- GitHub Actions is not an always-on server and scheduled starts can be delayed.
