#!/usr/bin/env bash
# Executa todos os testes unitÃ¡rios (tests/unit/test_*.py) em containers descartÃ¡veis, sem
# precisar da stack no ar. Cada arquivo Ã© um script com runner prÃ³prio (sem pytest) que
# termina com cÃ³digo â‰  0 se algum teste falhar.
#
#   tests/run-unit.sh              # todos
#   tests/run-unit.sh quota model  # sÃ³ arquivos cujo nome contÃ©m algum dos filtros
#
# Alvos:
#   litellm      â†’ imagem do gateway, com litellm/custom, policies, tools e config montados em /app
#   audit-portal â†’ imagem construÃ­da de audit-portal/
#   usage-portal â†’ imagem construÃ­da de usage-portal/
set -uo pipefail
cd "$(dirname "$0")/.."

LITELLM_IMAGE="$(grep -m1 -oE 'docker\.litellm\.ai/berriai/litellm:[^ "]+' docker-compose.yml)"
[[ -n "$LITELLM_IMAGE" ]] || { echo "run-unit: imagem do LiteLLM nÃ£o encontrada no docker-compose.yml" >&2; exit 2; }

target_of() {
  case "$(basename "$1")" in
    test_audit_portal.py) echo audit-portal ;;
    test_usage_portal.py) echo usage-portal ;;
    *) echo litellm ;;
  esac
}

build_once() {  # <dir> <tag>
  docker build -q -t "$2" "$1" >/dev/null || { echo "run-unit: falha ao construir $1" >&2; return 1; }
}

run_test() {  # <arquivo>
  local file="$1" target
  target="$(target_of "$file")"
  case "$target" in
    litellm)
      docker run --rm --entrypoint python3 \
        -v "$PWD/litellm/custom:/app/custom:ro" \
        -v "$PWD/litellm/policies:/app/policies:ro" \
        -v "$PWD/litellm/tools:/app/tools:ro" \
        -v "$PWD/scripts/lib:/app/scriptlib:ro" \
        -v "$PWD/scripts:/app/scripts-src:ro" \
        -v "$PWD/litellm/config.yaml:/app/config.yaml:ro" \
        -v "$PWD/audit-portal/policy:/app/audit-policy:ro" \
        -v "$PWD/audit-portal/portal/policy.py:/app/audit-policy-module/policy.py:ro" \
        -v "$PWD/tests/unit:/app/tests:ro" \
        "$LITELLM_IMAGE" "/app/tests/$(basename "$file")" ;;
    audit-portal)
      build_once audit-portal sgchat-unit/audit-portal || return 1
      docker run --rm --entrypoint python3 -v "$PWD/audit-portal/portal:/app/portal:ro" \
        -v "$PWD/tests/unit:/tests:ro" sgchat-unit/audit-portal "/tests/$(basename "$file")" ;;
    usage-portal)
      build_once usage-portal sgchat-unit/usage-portal || return 1
      docker run --rm --entrypoint python3 \
        -v "$PWD/usage-portal/portal:/app/portal:ro" \
        -v "$PWD/litellm/custom/quota_core.py:/app/shared/quota_core.py:ro" \
        -v "$PWD/litellm/policies:/app/policies:ro" \
        -v "$PWD/tests/unit:/tests:ro" sgchat-unit/usage-portal "/tests/$(basename "$file")" ;;
  esac
}

filters=("$@")
failed=(); passed=0
for file in tests/unit/test_*.py; do
  if ((${#filters[@]})); then
    match=0; for f in "${filters[@]}"; do [[ "$file" == *"$f"* ]] && match=1; done
    ((match)) || continue
  fi
  echo "== $file"
  if run_test "$file"; then passed=$((passed + 1)); else failed+=("$file"); fi
done

echo
echo "run-unit: ${passed} arquivo(s) ok, ${#failed[@]} com falha."
if ((${#failed[@]})); then printf '  FALHOU: %s\n' "${failed[@]}"; exit 1; fi
