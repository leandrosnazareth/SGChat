# Portal de auditoria (Fase 9) — docs/audit.md
FROM python:3.13.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && useradd --system --uid 10001 --no-create-home audit
COPY portal ./portal

USER 10001
EXPOSE 8080
# --proxy-headers: o IP do cliente vem de X-Forwarded-For, mas só quando a conexão é de um
# IP listado em FORWARDED_ALLOW_IPS (o Caddy); de outras origens o cabeçalho é ignorado.
CMD ["uvicorn", "portal.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-server-header", "--log-level", "info", "--proxy-headers"]
