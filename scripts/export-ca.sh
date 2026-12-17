#!/usr/bin/env bash
# Exporta o certificado raiz da CA interna do Caddy (usada nos certificados HTTPS dos portais).
#
#   scripts/export-ca.sh [--quiet] [arquivo]     (padrão: ./sgchat-root-ca.crt)
#
# Cada máquina cliente precisa confiar nesse certificado UMA vez; sem isso o navegador mostra
# aviso de certificado. Só o certificado público é exportado (a chave fica em caddy-data).
set -euo pipefail
cd "$(dirname "$0")/.."

quiet=0
if [[ "${1:-}" == "--quiet" ]]; then quiet=1; shift; fi
out="${1:-sgchat-root-ca.crt}"

# O Caddy cria a CA ao emitir o primeiro certificado (alguns segundos depois de subir).
for _ in $(seq 1 30); do
  if docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt "$out" >/dev/null 2>&1 && [[ -s "$out" ]]; then
    found=1; break
  fi
  sleep 1
done
[[ "${found:-0}" == 1 ]] || { echo "export-ca: CA do Caddy não encontrada (o serviço caddy está no ar?)" >&2; exit 1; }
chmod 644 "$out"

(( quiet )) && exit 0
echo "export-ca: certificado raiz gravado em $out"
command -v openssl >/dev/null 2>&1 && openssl x509 -in "$out" -noout -subject -fingerprint -sha256 -enddate || true
cat <<'EOF'

Como instalar (uma vez por máquina cliente):

  Windows (administrador):  certutil -addstore -f "ROOT" sgchat-root-ca.crt
                            (em domínio: distribuir por GPO em Configuração do Computador →
                             Configurações do Windows → Configurações de Segurança →
                             Políticas de Chave Pública → Autoridades de Certificação Raiz Confiáveis)
  macOS:                    sudo security add-trusted-cert -d -r trustRoot \
                              -k /Library/Keychains/System.keychain sgchat-root-ca.crt
  Linux (Debian/Ubuntu):    sudo cp sgchat-root-ca.crt /usr/local/share/ca-certificates/ \
                              && sudo update-ca-certificates
  Firefox:                  Configurações → Privacidade e segurança → Certificados →
                            Ver certificados → Autoridades → Importar (ou habilitar
                            security.enterprise_roots.enabled para usar o do sistema).

Confira a impressão digital (SHA-256) acima com a exibida pelo navegador antes de confiar.
EOF
