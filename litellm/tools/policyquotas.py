"""Edição segura do quotas.yaml pelo scripts/quotas.sh: um BLOCO GERENCIADO no fim da lista `rules:`.

    rules:
      - name: regra-escrita-à-mão        ← regras e comentários manuais nunca são tocados
        ...
      # >>> quotas.sh (gerenciado: não edite entre as marcas; use scripts/quotas.sh)
      - {name: u-ana-teste-gemini-monthly, applies_to: "user:ana@corp.local", models: [gemini], period: monthly, max_tokens: 100, mode: override}
      # <<< quotas.sh

Só esse bloco é reescrito. Se a estrutura do arquivo não permitir (por exemplo, `rules:` não é o último
bloco, ou as marcas estão quebradas), a edição é RECUSADA com uma explicação, em vez de arriscar corromper.
Funções puras: nada aqui lê ou grava arquivo.
"""

import io
import re

import policylib

BEGIN = "  # >>> quotas.sh (gerenciado: não edite entre as marcas; use scripts/quotas.sh)"
END = "  # <<< quotas.sh"
BEGIN_RE = re.compile(r"^\s*#\s*>>>\s*quotas\.sh\b")
END_RE = re.compile(r"^\s*#\s*<<<\s*quotas\.sh\b")
RULES_RE = re.compile(r"^rules[ \t]*:[ \t]*(?P<inline>\[[ \t]*\])?[ \t]*(?P<comment>\#.*)?$")
TOP_KEY = re.compile(r"^[^\s#]")
EMAIL = re.compile(r"^[^\s@:#'\"]+@[^\s@:#'\"]+$")
NAME = re.compile(r"^[A-Za-z0-9_.:/-]+$")
PERIODS = ("daily", "weekly", "monthly")
ACTIONS = ("BLOCK", "LOCAL_FALLBACK")


class QuotaEditError(ValueError):
    """Edição impossível ou insegura: o arquivo precisa ser editado à mão."""


def _split(text: str):
    newline = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n").split("\n"), newline


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _locate(lines):
    """(índice de `rules:`, início do bloco gerenciado|None, fim do bloco|None). Recusa estruturas inseguras."""
    rules_at = next((i for i, line in enumerate(lines) if RULES_RE.match(line)), None)
    if rules_at is None:
        raise QuotaEditError("não encontrei `rules:` no quotas.yaml; edite o arquivo à mão")
    for j in range(rules_at + 1, len(lines)):
        if lines[j].strip() and TOP_KEY.match(lines[j]):
            raise QuotaEditError(f"`rules:` não é o último bloco do arquivo (há `{lines[j].split(':')[0]}` na linha {j + 1}): "
                                 "o bloco gerenciado precisa ficar no fim da lista; mova `rules:` para o fim ou edite à mão")
    begins = [i for i, line in enumerate(lines) if BEGIN_RE.match(line)]
    ends = [i for i, line in enumerate(lines) if END_RE.match(line)]
    if not begins and not ends:
        return rules_at, None, None
    if len(begins) != 1 or len(ends) != 1 or begins[0] > ends[0] or begins[0] < rules_at:
        raise QuotaEditError("as marcas `# >>> quotas.sh` / `# <<< quotas.sh` estão quebradas (faltando, repetidas ou fora de ordem); "
                             "corrija à mão")
    if any(line.strip() and not line.strip().startswith("#") for line in lines[ends[0] + 1:]):
        raise QuotaEditError("há conteúdo depois do bloco gerenciado; o bloco precisa ficar no fim do arquivo")
    return rules_at, begins[0], ends[0]


def _load_rules(text: str) -> list:
    import yaml

    try:
        data = yaml.load(io.StringIO(text), Loader=policylib.UniqueKeyLoader)
    except yaml.YAMLError as err:
        raise QuotaEditError(f"o quotas.yaml não é um YAML válido: {err}") from err
    return list((data or {}).get("rules") or [])


def managed_rules(text: str) -> list:
    """Regras (dicts) do bloco gerenciado."""
    lines, _ = _split(text)
    _, begin, end = _locate(lines)
    if begin is None:
        return []
    return _load_rules("rules:\n" + "\n".join(lines[begin + 1:end]) + "\n")


def _fmt(entry: dict) -> str:
    parts = [f"name: {entry['name']}", f'applies_to: "{entry["applies_to"]}"']
    models = entry["models"]
    parts.append("models: external" if models == "external" else f"models: [{', '.join(models)}]")
    parts.append(f"period: {entry['period']}")
    if entry.get("max_tokens") is not None:
        parts.append(f"max_tokens: {entry['max_tokens']}")
    if entry.get("max_cost_usd") is not None:
        parts.append(f"max_cost_usd: {entry['max_cost_usd']:g}")
    if entry.get("action"):
        parts.append(f"action: {entry['action']}")
    if entry.get("mode") == "override":
        parts.append("mode: override")
    return "  - {" + ", ".join(parts) + "}"


def make_entry(target: str, model: str, period: str, tokens=None, usd=None, action=None, override=False) -> dict:
    target = target.strip()
    if target.lower() in ("all", "all_users"):
        applies_to, tag = "all_users", "todos"
    elif target.lower().startswith("group:"):
        group = target.split(":", 1)[1].strip()
        if not re.match(r"^[A-Za-z0-9_-]+$", group):
            raise QuotaEditError(f"nome de grupo inválido: {group!r}")
        applies_to, tag = f"group:{group}", f"g-{_slug(group)}"
    elif EMAIL.match(target.lower()):
        applies_to, tag = f"user:{target.lower()}", f"u-{_slug(target)}"
    else:
        raise QuotaEditError(f"alvo inválido: {target!r} (use um e-mail, group:NOME ou all)")
    model = model.strip()
    if model != "external" and not NAME.match(model):
        raise QuotaEditError(f"nome de modelo inválido: {model!r}")
    if period not in PERIODS:
        raise QuotaEditError(f"período inválido: {period!r} (use {', '.join(PERIODS)})")
    if tokens is None and usd is None:
        raise QuotaEditError("informe --tokens e/ou --usd")
    if tokens is not None and (isinstance(tokens, bool) or int(tokens) != tokens or tokens < 0):
        raise QuotaEditError("--tokens deve ser um inteiro ≥ 0")
    if usd is not None and float(usd) < 0:
        raise QuotaEditError("--usd deve ser ≥ 0")
    if action is not None and action not in ACTIONS:
        raise QuotaEditError(f"ação inválida: {action!r} (use {', '.join(ACTIONS)})")
    name = f"{tag}-{'externos' if model == 'external' else _slug(model)}-{period}"
    return {"name": name, "applies_to": applies_to, "models": "external" if model == "external" else [model], "period": period,
            "max_tokens": None if tokens is None else int(tokens), "max_cost_usd": None if usd is None else float(usd),
            "action": action, "mode": "override" if override else "add"}


def _write_block(lines, rules_at, begin, end, entries):
    block = [BEGIN, *[_fmt(e) for e in sorted(entries, key=lambda e: e["name"])], END] if entries else []
    if begin is not None:
        lines[begin:end + 1] = block
        while lines and lines[-1] == "" and len(lines) > 1 and lines[-2] == "":
            lines.pop()
        return
    if not block:
        return
    match = RULES_RE.match(lines[rules_at])
    if match.group("inline"):                                      # `rules: []` → lista em bloco
        comment = match.group("comment")
        lines[rules_at] = "rules:" + (f"  {comment}" if comment else "")
    while lines and lines[-1] == "":
        lines.pop()
    lines += ["", *block, ""]


def edit_rules(text: str, op: str, entry: dict | None = None, name: str | None = None) -> str:
    """op: upsert (entry) | remove (name). Devolve o novo texto do quotas.yaml."""
    lines, newline = _split(text)
    rules_at, begin, end = _locate(lines)
    managed = managed_rules(text)
    managed_names = {r["name"] for r in managed}
    if op == "upsert":
        others = {r.get("name") for r in _load_rules(text)} - managed_names
        if entry["name"] in others:
            raise QuotaEditError(f"já existe uma regra manual chamada {entry['name']!r} no quotas.yaml; remova-a ou renomeie")
        managed = [r for r in managed if r["name"] != entry["name"]] + [entry]
    elif op == "remove":
        if name not in managed_names:
            manual = name in {r.get("name") for r in _load_rules(text)}
            raise QuotaEditError(f"{name!r} é uma regra manual: edite o quotas.yaml à mão" if manual
                                 else f"não há regra gerenciada chamada {name!r} (veja: scripts/quotas.sh list)")
        managed = [r for r in managed if r["name"] != name]
    else:
        raise QuotaEditError(f"operação desconhecida: {op}")
    _write_block(lines, rules_at, begin, end, managed)
    out = newline.join(lines)
    if not out.endswith(newline):
        out += newline
    _check(out, managed)
    return out


def _check(text: str, managed: list) -> None:
    """Pós-condição: o bloco relido tem exatamente as regras esperadas e o arquivo continua sendo YAML."""
    reread = {r["name"]: r for r in managed_rules(text)}
    if set(reread) != {r["name"] for r in managed}:
        raise QuotaEditError("a edição não produziu o bloco esperado; edite o arquivo à mão")
    _load_rules(text)


# --- listagem ---------------------------------------------------------------------------------------------------------------

def describe(rule: dict) -> str:
    limits = []
    if rule.get("max_tokens") is not None:
        limits.append(f"{rule['max_tokens']:,} tokens".replace(",", "."))
    if rule.get("max_cost_usd") is not None:
        limits.append(f"US$ {float(rule['max_cost_usd']):g}")
    models = "externos" if rule.get("models") == "external" else ",".join(rule.get("models") or [])
    extra = ", ".join(x for x in (rule.get("action"), "substitui regras mais gerais" if rule.get("mode") == "override" else None) if x)
    return f"{rule['name']:<38} {rule['applies_to']:<34} {models:<14} {rule['period']:<8} {' + '.join(limits):<28}" + (f" {extra}" if extra else "")


def list_rules(text: str) -> str:
    managed = {r["name"] for r in managed_rules(text)}
    rules = _load_rules(text)
    if not rules:
        return "Nenhuma regra de cota."
    lines = [f"{'REGRA':<38} {'ALVO':<34} {'MODELOS':<14} {'PERÍODO':<8} {'LIMITE':<28} ORIGEM/OBSERVAÇÃO"]
    for rule in rules:
        origin = "[gerenciada]" if rule["name"] in managed else "[manual]"
        lines.append(describe(rule) + f"  {origin}")
    lines.append("")
    lines.append(f"{len(rules)} regra(s): {len(managed)} gerenciada(s) por scripts/quotas.sh, {len(rules) - len(managed)} manual(is).")
    return "\n".join(lines)
