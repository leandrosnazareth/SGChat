#!/usr/bin/env bash
# Atalho antigo para scripts/users.sh create (o auto-registro está desabilitado; usuários são criados pelo
# administrador).
#
#   scripts/create-user.sh <e-mail> <nome> <usuário> [--save]
#
# Para definir os grupos de modelos já na criação: scripts/users.sh create <e-mail> <nome> <usuário> --groups G1,G2
exec "$(dirname "$0")/users.sh" create "$@"
