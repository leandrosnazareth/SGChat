#!/usr/bin/env bash
# Chat de teste e medição de latência da IA Local (Ollama na máquina da GPU), executado a partir
# do container do gateway (que alcança LOCAL_AI_URL). Uso:
#   tests/smoke/local-ai-bench.sh [repetições]
set -euo pipefail
cd "$(dirname "$0")/../.."
set -a; . ./.env; set +a

RUNS="${1:-3}"
MODEL="${LOCAL_AI_MODEL:-qwen2.5:3b}"
echo "modelo: $MODEL  (servidor: $LOCAL_AI_URL)"

docker compose exec -T -e RUNS="$RUNS" -e MODEL="$MODEL" litellm python3 - <<'PY'
import json, os, sys, time, urllib.request

url, model, runs = os.environ["LOCAL_AI_URL"].rstrip("/"), os.environ["MODEL"], int(os.environ["RUNS"])
body = json.dumps({"model": model, "max_tokens": 120, "temperature": 0, "messages": [
    {"role": "user", "content": "Explique em três frases o que é um garbage collector."}]}).encode()


def call():
    req = urllib.request.Request(f"{url}/v1/chat/completions", data=body, headers={"Content-Type": "application/json"})
    start = time.time()
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.load(r)
    return time.time() - start, data


try:
    call()  # aquecimento (carrega o modelo na GPU)
except Exception as err:
    sys.exit(f"FALHA: aquecimento: {type(err).__name__}: {err}")
total = 0.0
for i in range(1, runs + 1):
    secs, data = call()
    tokens = data["usage"]["completion_tokens"]
    total += secs
    print(f"execução {i}: {secs:.2f}s, {tokens} tokens, {tokens / secs:.1f} tokens/s")
print(f"média: {total / runs:.2f}s")
with urllib.request.urlopen(f"{url}/api/ps", timeout=10) as r:
    for m in json.load(r).get("models", []):
        size, vram = m.get("size", 0), m.get("size_vram", 0)
        print(f"em memória: {m.get('name')}  VRAM {vram / 1e9:.1f} GB de {size / 1e9:.1f} GB ({100 * vram // size if size else 0}% na GPU)")
print("resposta:", data["choices"][0]["message"]["content"][:200].replace("\n", " "))
PY
