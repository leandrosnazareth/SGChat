# Portal "Meu consumo" — o usuário vê o próprio consumo e as cotas por modelo. docs/quotas.md
FROM python:3.13.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && useradd --system --uid 10002 --no-create-home usage
COPY portal ./portal

USER 10002
EXPOSE 8080
# --proxy-headers: o IP do cliente vem de X-Forwarded-For, mas só de FORWARDED_ALLOW_IPS (o Caddy).
CMD ["uvicorn", "portal.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-server-header", "--log-level", "info", "--proxy-headers"]
