# EasyNotif

EasyNotif monitors the public web preview of the Telegram channel
[@mofidsecuritiesofficial](https://t.me/mofidsecuritiesofficial) using Python
requests. New posts containing the exact hashtag `#عرضه_اولیه` are forwarded
as text plus the original post link to users who have started the Bale bot.

## No Telegram account session required

This branch uses the public channel preview at `https://t.me/s/<channel>`.
It does not use Telethon and does not require a Telegram phone login,
`api_id`, `api_hash`, or String Session.

## GitHub Actions secrets

Add only these two repository secrets:

| Secret | Value |
| --- | --- |
| `BALE_BOT_TOKEN` | Token of your Bale bot |
| `STATE_ENCRYPTION_KEY` | Fernet key used to encrypt state |

Generate a Fernet key locally:

```bash
python -m pip install cryptography
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## Run

1. Add both secrets under **Settings → Secrets and variables → Actions**.
2. Open **Actions → EasyNotif notifier**.
3. Run the workflow manually once.
4. The first successful run records the newest channel post ID and sends no
   historical posts.
5. Users send `/start` to the Bale bot to subscribe. Send `/stop` to unsubscribe.

The workflow is scheduled every five minutes. GitHub may delay scheduled runs.
Scheduled workflows run on the repository's default branch; merge this branch
into the default branch to enable the schedule there.

## Notes and limitations

- Only new posts containing the exact hashtag are sent.
- Notifications contain post text and its original Telegram link, not media.
- The public Telegram preview can change or become temporarily unavailable.
  The workflow reports an error rather than trying to bypass access controls.
- Subscriber IDs and cursors are stored in encrypted `state.enc`.
- Keep the Fernet key private and do not change it after state has been saved.
- A failed delivery leaves the post cursor unchanged. Retrying can therefore
  duplicate a message already delivered to some subscribers.
