# IA Local na máquina da GPU

O Ollama (a IA Local do SGChat) roda **nesta pasta, em outra máquina da LAN**, com placa de vídeo
NVIDIA. O servidor principal não o executa: o gateway (LiteLLM) o acessa por `LOCAL_AI_URL`.

```
servidor principal  ──HTTP :11434──▶  máquina da GPU (Windows + Docker Desktop)
(LiteLLM, classificador)               container ollama (GPU)
```

## Pré-requisitos (máquina Windows)

1. Driver NVIDIA atualizado (`nvidia-smi` no PowerShell deve listar a placa).
2. WSL2 habilitado e **Docker Desktop** com o backend WSL2. A GPU fica disponível aos containers
   pelo driver do Windows, sem instalar nada extra dentro do WSL.
3. Este repositório (ou só a pasta `local-ai-host/`) na máquina. Faça o checkout com os finais de
   linha do repositório (LF em `*.sh`; o `.gitattributes` cuida disso). Um `pull-model.sh` com CRLF
   não executa no container.

Linux com NVIDIA: o mesmo compose vale; instale o `nvidia-container-toolkit`.

## Subir

```powershell
cd local-ai-host
copy .env.example .env      # ajuste LOCAL_AI_MODEL etc.
docker compose up -d        # a primeira subida baixa o modelo (≈2 GB para o qwen2.5:3b)
docker compose ps           # ollama deve ficar "healthy"
docker compose exec ollama ollama ps   # com o modelo em uso: coluna PROCESSOR deve mostrar "100% GPU"
```

`LOCAL_AI_MODEL` deve ser o **mesmo** valor do `.env` do servidor principal.

## Firewall (obrigatório)

O Ollama **não tem autenticação**. Libere a porta só para o IP do servidor principal, em um
PowerShell **como Administrador**:

```powershell
.\firewall.ps1 -ServerIp 192.168.1.20      # IP do servidor principal
.\firewall.ps1 -Action Show                 # lista as regras
```

O script cria uma regra de permissão para o servidor e uma regra de bloqueio para todos os outros
endereços (o Docker Desktop cria regras de permissão por programa para qualquer origem; só uma regra
de bloqueio as sobrepõe). **Verifique sempre** depois de aplicar:

- De **outra máquina da rede**: `curl.exe -m 5 http://<IP desta máquina>:11434/api/tags` → deve falhar (timeout).
- Do **servidor principal**: `curl -m 5 http://<IP desta máquina>:11434/api/tags` → deve listar o modelo.

> O script não foi validado em uma máquina real durante o desenvolvimento: confirme o comportamento
> com o teste acima antes de entrar em produção. Se o bloqueio não valer para a porta publicada pelo
> Docker Desktop, alternativas são publicar o Ollama só na interface da LAN (`OLLAMA_PORT` com
> `ports: "<IP da LAN>:11434:11434"`) combinado com firewall de borda, ou rodar o Ollama nativo no
> Windows.

## No servidor principal

No `.env` do servidor:

```
LOCAL_AI_URL=http://<IP da máquina da GPU>:11434
LOCAL_AI_MODEL=qwen2.5:3b
```

`scripts/healthcheck.sh` e `tests/smoke/local-ai-remote.sh` verificam a conexão e o modelo.

## Limites e riscos conhecidos

- O tráfego entre o servidor e a GPU (conteúdo das conversas e do classificador) vai em HTTP puro na
  LAN. Mantenha as duas máquinas em um segmento confiável.
- Se a máquina da GPU cair, a IA Local fica indisponível: o `auto` e o `local-ai` falham e o
  classificador de segurança passa a tratar tudo como não público (conteúdo não sai para o Gemini).
- Qualquer container do servidor com acesso à rede `edge` alcança esta porta; só o IP do servidor é
  liberado no firewall, não cada container.
