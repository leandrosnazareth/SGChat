"""Consumo do usuário (PostgreSQL, banco litellm) — SOMENTE pelas funções public.usage_events e
public.usage_sum (usage-portal/sql/init.sh). O papel usage_portal não lê tabelas: nunca vê o conteúdo das
conversas, só metadados (data, modelo, motivo do roteamento, tokens e custo). Qualquer falha vira
StoreUnavailable e a página diz que o consumo está indisponível.
"""

import logging
from datetime import datetime

import psycopg

logger = logging.getLogger("usage_portal.store")


class StoreUnavailable(RuntimeError):
    """Não foi possível ler o consumo."""


class UsageStore:
    def __init__(self, dsn: str, timeout: int = 5):
        self.dsn, self.timeout = dsn, timeout

    async def _connect(self):
        return await psycopg.AsyncConnection.connect(self.dsn, connect_timeout=self.timeout, autocommit=True)

    async def events(self, user: str, since: datetime, limit: int = 50) -> list:
        """Chamadas do próprio usuário, das mais recentes às mais antigas (só metadados)."""
        try:
            async with await self._connect() as conn:
                cur = await conn.execute("SELECT * FROM public.usage_events(%s, %s, %s)", (user, since, limit))
                cols = [c.name for c in cur.description]
                return [dict(zip(cols, row)) for row in await cur.fetchall()]
        except Exception as err:
            logger.error("falha ao ler o consumo (%s)", type(err).__name__)
            raise StoreUnavailable(str(err)) from err

    async def total(self, start: datetime, end: datetime, user: str | None, models, excluded) -> tuple:
        """(tokens, custo US$) das chamadas bem-sucedidas no intervalo. user None = todos (regra da empresa)."""
        try:
            async with await self._connect() as conn:
                cur = await conn.execute(
                    "SELECT tokens, cost FROM public.usage_sum(%s, %s, %s, %s, %s)",
                    (start, end, user, sorted(models) if models is not None else None, sorted(excluded) or None))
                tokens, cost = await cur.fetchone()
                return int(tokens or 0), float(cost or 0.0)
        except Exception as err:
            logger.error("falha ao somar o consumo (%s)", type(err).__name__)
            raise StoreUnavailable(str(err)) from err

    async def ping(self) -> bool:
        try:
            async with await self._connect() as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False
