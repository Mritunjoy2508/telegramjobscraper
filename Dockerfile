FROM python:3.12-slim

WORKDIR /app

# Zero external pip dependencies — Python stdlib only
COPY bot.py ./
COPY offcampus/ ./offcampus/

# Mount these at runtime (do NOT bake secrets or resumes into the image):
#   - /app/.env
#   - /app/config.json
#   - /app/resumes/   (your 2 CV PDFs)
#   - /app/data/      (persistent SQLite DB so dedup & cooldown survive restarts)
RUN mkdir -p /app/data /app/resumes

ENV PYTHONUNBUFFERED=1

CMD ["python", "bot.py", "serve", "--auto-scan-minutes", "60"]
