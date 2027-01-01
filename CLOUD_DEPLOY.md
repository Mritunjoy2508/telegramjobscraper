# Running `offcampus-bot` 24/7 in the Cloud

Because `offcampus-bot` uses **Python stdlib only** (~25 MB RAM, zero pip installs, Telegram long-polling — no open incoming ports required), it runs smoothly on the cheapest free cloud VM.

## Best Option: Oracle Cloud Always Free / AWS EC2 Free Tier (`systemd`)

1. **Create a small Ubuntu VM** (1 vCPU, 1 GB RAM is plenty — no inbound ports needed except SSH).
2. **Copy `offcampus-bot` from your laptop** (including `.env`, `config.json`, `resumes/`, and `data/offcampus.db` so you keep your dedup history):
   ```powershell
   scp -r "offcampus-bot" ubuntu@YOUR_SERVER_IP:/home/ubuntu/
   ```
   *(Never commit `.env`, `config.json`, or personal PDFs to a public GitHub repo.)*
3. **Check Python 3.10+ on the server** and verify stats:
   ```bash
   cd ~/offcampus-bot
   python3 --version
   python3 bot.py stats
   ```
4. **Enable 24/7 auto-start & auto-restart on crash/reboot:**
   ```bash
   sudo cp offcampus-bot.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now offcampus-bot
   sudo journalctl -u offcampus-bot -f
   ```

## Alternative: Docker (Railway / Fly.io / VPS)

Build & run using the included `Dockerfile` with persistent mounts for `/app/data`, `/app/resumes`, `/app/.env`, and `/app/config.json`:

```bash
docker build -t offcampus-bot .
docker run -d --name offcampus-bot --restart unless-stopped \
  -v "$(pwd)/.env:/app/.env:ro" \
  -v "$(pwd)/config.json:/app/config.json:ro" \
  -v "$(pwd)/resumes:/app/resumes:ro" \
  -v "$(pwd)/data:/app/data" \
  offcampus-bot
```

> **Important:** Always mount `/app/data` as a **persistent volume** on PaaS hosts (Railway/Fly/Render). Without it, every redeploy wipes `offcampus.db`, resetting duplicate protection and daily send limits.

## Important Rules
- **Run only ONE instance at a time.** If your laptop and cloud server both run `bot.py serve` using the same `TELEGRAM_BOT_TOKEN`, Telegram rejects one of them (`409 Conflict`). Stop your local terminal once the cloud service is running.
- `career_ops_dir: "../career-ops"` gracefully no-ops when `career-ops/` isn't on the cloud server — HN Who is Hiring, Jobicy India, Himalayas, Remotive, IMAP alerts, and Telegram paste-to-add all keep working normally.
- Note on Gmail SMTP: Some free PaaS hosts block outbound port `465`; if `sendtest` fails on a cloud host, try `SMTP_PORT=587` and `SMTP_USE_SSL=false` in `.env` (Oracle Cloud / AWS EC2 / Hetzner allow SMTP normally).
- Free **Render web services** sleep when idle and **PythonAnywhere free tier** restricts outbound SMTP/long-running bots — prefer a tiny always-on VM or Railway/Fly worker with a persistent volume.
