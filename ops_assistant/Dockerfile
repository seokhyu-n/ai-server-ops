# zabbix-mcp, logs-mcp, dev-agent, ops-agent, ops-assistant가 같이 쓰는 이미지. 빌드 맥락은 ops_assistant/ 폴더 자체.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8
WORKDIR /app
# git: dev-agent가 배포 기록을 읽는다
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /app/ops_assistant/requirements.txt
RUN pip install --no-cache-dir -r /app/ops_assistant/requirements.txt
COPY . /app/ops_assistant
RUN useradd -r -u 10001 ops && mkdir -p /data/trace /data/state && chown ops /data/trace /data/state
USER ops
CMD ["python", "-m", "ops_assistant.zabbix_mcp"]
