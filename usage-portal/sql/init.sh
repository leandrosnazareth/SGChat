#!/usr/bin/env bash
# Acesso do portal "Meu consumo" ao consumo registrado pelo gateway — instalação idempotente.
# Executado pelo one-shot usage-db-init (imagem postgres) como superusuário, a cada subida, DEPOIS de o
# LiteLLM ter criado suas tabelas (depends_on litellm healthy):
#   - papel usage_portal (login, sem superusuário), que NÃO lê tabela nenhuma;
#   - duas funções SECURITY DEFINER no banco litellm, as únicas coisas que o papel pode executar:
#       public.usage_events(usuário, desde, limite) → chamadas do próprio usuário, SÓ metadados
#       public.usage_sum(...)                      → somas de tokens e custo (para as cotas)
#     Nenhuma devolve conteúdo (messages, response, proxy_server_request ficam de fora).
# Funções (e não uma view) para uma atualização do LiteLLM que altere colunas não ser bloqueada por
# dependência de objeto. Guia: docs/quotas.md.
set -euo pipefail
: "${PGHOST:?}" "${PGPASSWORD:?}" "${USAGE_DB_PASSWORD:?defina USAGE_DB_PASSWORD no .env}"
export PGUSER=postgres

psql -v ON_ERROR_STOP=1 -d postgres -v pwd="$USAGE_DB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE usage_portal LOGIN PASSWORD %L', :'pwd')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'usage_portal') \gexec
ALTER ROLE usage_portal LOGIN PASSWORD :'pwd' NOSUPERUSER NOCREATEDB NOCREATEROLE;
GRANT CONNECT ON DATABASE litellm TO usage_portal;
SQL

psql -v ON_ERROR_STOP=1 -d litellm <<'SQL'
-- O papel não enxerga tabelas: só executa as funções abaixo.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM usage_portal;
REVOKE CREATE ON SCHEMA public FROM usage_portal;
GRANT USAGE ON SCHEMA public TO usage_portal;

-- Chamadas de UM usuário (mais recentes primeiro). startTime é gravado em UTC, sem fuso.
CREATE OR REPLACE FUNCTION public.usage_events(p_user text, p_since timestamptz, p_limit integer DEFAULT 50)
RETURNS TABLE (
    started_at timestamptz, model_group text, requested_model text, effective_model text,
    routing_reason text, status text, prompt_tokens integer, completion_tokens integer,
    total_tokens integer, spend double precision
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT ("startTime" AT TIME ZONE 'UTC'), coalesce(model_group, ''),
           coalesce(metadata::jsonb -> 'spend_logs_metadata' ->> 'requested_model', ''),
           coalesce(metadata::jsonb -> 'spend_logs_metadata' ->> 'effective_model', model_group, ''),
           coalesce(metadata::jsonb -> 'spend_logs_metadata' ->> 'routing_reason', ''),
           coalesce(status, ''), prompt_tokens, completion_tokens, total_tokens, spend
    FROM public."LiteLLM_SpendLogs"
    WHERE lower(end_user) = lower(p_user) AND "startTime" >= (p_since AT TIME ZONE 'UTC')
    ORDER BY "startTime" DESC
    LIMIT least(greatest(coalesce(p_limit, 50), 1), 200)
$$;

-- Soma de tokens e custo das chamadas bem-sucedidas no intervalo. p_user NULL = todos os usuários (regra
-- global da empresa); p_models NULL = qualquer modelo; p_excluded = modelos a ignorar (ilimitados).
CREATE OR REPLACE FUNCTION public.usage_sum(p_since timestamptz, p_until timestamptz, p_user text,
                                            p_models text[], p_excluded text[])
RETURNS TABLE (tokens bigint, cost double precision)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT coalesce(sum(total_tokens), 0)::bigint, coalesce(sum(spend), 0)::double precision
    FROM public."LiteLLM_SpendLogs"
    WHERE status = 'success'
      AND "startTime" >= (p_since AT TIME ZONE 'UTC') AND "startTime" < (p_until AT TIME ZONE 'UTC')
      AND (p_user IS NULL OR lower(end_user) = lower(p_user))
      AND (p_models IS NULL OR model_group = ANY (p_models))
      AND (p_excluded IS NULL OR model_group IS NULL OR NOT (model_group = ANY (p_excluded)))
$$;

REVOKE ALL ON FUNCTION public.usage_events(text, timestamptz, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.usage_sum(timestamptz, timestamptz, text, text[], text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.usage_events(text, timestamptz, integer),
                          public.usage_sum(timestamptz, timestamptz, text, text[], text[]) TO usage_portal;
SQL

echo "usage-db-init: acesso ao consumo pronto (papel usage_portal, funções usage_events e usage_sum)."
