FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY *.py ./
RUN mkdir -p /app/data

VOLUME ["/app/data"]

CMD ["python", "bot.py"]
