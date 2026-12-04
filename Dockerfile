FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py i18n.py mailer.py spotify.py schema.sql ./
COPY static ./static
COPY templates ./templates

RUN mkdir /data && chown 10001:10001 /data
USER 10001:10001
ENV QOTT_DATABASE=/data/qott.sqlite3
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=4s --start-period=5s \
    CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/api/health', timeout=2).close()"
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--worker-class", "gthread", "--threads", "8", "app:create_app()"]
