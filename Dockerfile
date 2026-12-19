FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    TZ=Europe/Moscow

WORKDIR /app

COPY hh_config.py hh_storage.py hh_mailbox.py hh_filters.py hh_summary.py hh_scout.py hh_daily.py hh_ai.py hh_resume.py /app/

RUN mkdir -p /data /mailbox/to_bot /mailbox/to_hh

CMD ["python", "/app/hh_daily.py", "--loop"]
