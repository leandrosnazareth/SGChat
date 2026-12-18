"""Edição segura do bloco `users:` de model-access.yaml e listagem cruzada com as contas do LibreChat.

A edição é por LINHA: só as linhas de usuário do bloco `users:` mudam; comentários, ordem, os outros
blocos e o estilo de quebra de linha (LF/CRLF) ficam como estão (o PyYAML reescreveria o arquivo
inteiro e perderia os comentários). Depois de editar, o resultado é relido com o parser do YAML e
conferido (pós-condição), e quem aplica (scripts/policy-apply.sh) ainda valida o conjunto inteiro.

Funções puras: nada aqui lê ou grava arquivo por conta própria.
"""

import re

import policylib

EMAIL = re.compile(r"^[^\s@:#'\"]+@[^\s@:#'\"]+$")
GROUP = re.compile(r"^[A-Za-z0-9_-]+$")
TOP_KEY = re.compile(r"^[^\s#]")                       # linha que começa na coluna 0 (não comentário)
ENTRY = re.compile(r"""^(?P<indent>[ \t]+)(?P<q>["']?)(?P<email>[^\s"':#]+@[^\s"':#]+)(?P=q)[ \t]*:[ \t]*(?P<value>\[[^\]\n]*\])(?P<gap>[ \t]*)(?P<comment>\#.*)?$""")
EMAILISH_BLOCK = re.compile(r"^[ \t]+[\"']?[^\s\"':#]+@[^\s\"':#]+[\"']?[ \t]*:")      # parece usuário, mas não no formato suportado
USERS_HEADER = re.compile(r"^users[ \t]*:[ \t]*(?P<inline>\{[ \t]*\})?[ \t]*(?P<comment>\#.*)?$")


class EditError(ValueError):
    """Edição impossível ou insegura: o arquivo precisa ser editado à mão."""


def _split(text: str):
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    return lines, newline


def _clean_groups(groups) -> list:
    out = []
    for group in groups:
        group = group.strip()
        if not GROUP.match(group):
            raise EditError(f"nome de grupo inválido: {group!r} (use letras, números, _ e -)")
        if group not in out:
            out.append(group)
    return out


def _flow(groups: list) -> str:
    return "[" + ", ".join(groups) + "]"


def _find_block(lines):
    """(índice do cabeçalho `users:`, fim exclusivo do bloco) ou (None, None)."""
    for i, line in enumerate(lines):
        if USERS_HEADER.match(line):
            end = len(lines)
            for j in range(i + 1, len(lines)):
                if lines[j].strip() and TOP_KEY.match(lines[j]):
                    end = j
                    break
            return i, end
    return None, None


def current_groups(text: str, email: str):
    """Grupos do e-mail em `users:` (lista) ou None se não houver entrada."""
    lines, _ = _split(text)
    start, end = _find_block(lines)
    if start is None:
        return None
    for line in lines[start + 1:end]:
        m = ENTRY.match(line)
        if m and m.group("email").lower() == email.lower():
            return [g.strip() for g in m.group("value").strip("[]").split(",") if g.strip()]
    return None


def edit_users(text: str, email: str, mode: str, groups=()) -> str:
    """mode: set | add | remove | delete. Devolve o novo texto do model-access.yaml."""
    email = email.strip().lower()
    if not EMAIL.match(email):
        raise EditError(f"e-mail inválido: {email!r}")
    if mode not in ("set", "add", "remove", "delete"):
        raise EditError(f"modo desconhecido: {mode}")
    groups = _clean_groups(groups)
    if mode in ("set", "add", "remove") and not groups:
        raise EditError("informe ao menos um grupo")

    lines, newline = _split(text)
    start, end = _find_block(lines)
    entry_index, current, entry_match = None, [], None
    if start is not None:
        for j in range(start + 1, end):
            line = lines[j]
            m = ENTRY.match(line)
            if m:
                if m.group("email").lower() == email:
                    entry_index, entry_match = j, m
                    current = [g.strip() for g in m.group("value").strip("[]").split(",") if g.strip()]
            elif EMAILISH_BLOCK.match(line):
                raise EditError(f"formato de usuário não suportado em `users:` (linha {j + 1}): edite o arquivo à mão")

    if mode == "set":
        result = groups
    elif mode == "add":
        result = current + [g for g in groups if g not in current]
    elif mode == "remove":
        result = [g for g in current if g not in groups]
    else:
        result = []

    if result:
        if entry_index is not None:
            comment = entry_match.group("comment")
            gap = entry_match.group("gap") or "  "
            lines[entry_index] = f"{entry_match.group('indent')}{email}: {_flow(result)}" + (f"{gap}{comment}" if comment else "")
        else:
            new_line = f"  {email}: {_flow(result)}"
            if start is None:                                     # não há bloco `users:`: cria no fim do arquivo
                while lines and lines[-1] == "":
                    lines.pop()
                lines += ["", "users:", new_line, ""]
            else:
                if USERS_HEADER.match(lines[start]).group("inline"):      # `users: {}` → bloco
                    comment = USERS_HEADER.match(lines[start]).group("comment")
                    lines[start] = "users:" + (f"  {comment}" if comment else "")
                last = start
                for j in range(start + 1, end):
                    if ENTRY.match(lines[j]):
                        last = j
                lines.insert(last + 1, new_line)
    elif entry_index is not None:
        del lines[entry_index]
    elif mode in ("remove", "delete"):
        raise EditError(f"o usuário {email} não tem entrada em `users:` (já usa o grupo padrão)")

    out = newline.join(lines)
    _check(out, email, result)
    return out


def _check(text: str, email: str, expected: list) -> None:
    """Pós-condição: relê o YAML e confere que só esta entrada mudou como esperado."""
    import io

    import yaml

    try:
        data = yaml.load(io.StringIO(text), Loader=policylib.UniqueKeyLoader)
    except yaml.YAMLError as err:
        raise EditError(f"a edição produziria um YAML inválido: {err}") from err
    users = {str(k).strip().lower(): v for k, v in ((data or {}).get("users") or {}).items()}
    got = users.get(email)
    if (expected or None) != (got or None):
        raise EditError(f"a edição não produziu o resultado esperado para {email}: {got!r} ≠ {expected!r}; edite à mão")


# --- listagem cruzada com o LibreChat -----------------------------------------------------------------------------

def list_users(accounts: list, access) -> list:
    """Linhas: dict(email, name, role, groups, models, flags). `access` é o Policy de model_access."""
    rows, seen = [], set()
    for acc in sorted(accounts, key=lambda a: a["email"].lower()):
        email = acc["email"].strip().lower()
        seen.add(email)
        listed = email in access.users
        flags = []
        if not listed:
            flags.append(f"sem entrada no model-access.yaml → grupo padrão {access.default_group}")
        if acc.get("role") == "ADMIN":
            flags.append("administrador do LibreChat")
        rows.append({"email": email, "name": acc.get("name", ""), "role": acc.get("role", "USER"),
                     "groups": list(access.groups_for(email)), "models": sorted(access.allowed_models(email)),
                     "listed": listed, "account": True, "flags": flags})
    for email in sorted(set(access.users) - seen):
        rows.append({"email": email, "name": "", "role": "", "groups": list(access.users[email]),
                     "models": sorted(access.allowed_models(email)), "listed": True, "account": False,
                     "flags": ["SEM CONTA no LibreChat (entrada órfã em model-access.yaml)"]})
    return rows


def render_users(rows: list) -> str:
    if not rows:
        return "Nenhuma conta encontrada."
    width = max(len(r["email"]) for r in rows)
    lines = [f"{'E-MAIL':<{width}}  {'NOME':<22} {'GRUPOS':<22} MODELOS"]
    for r in rows:
        groups = ",".join(r["groups"]) + ("" if r["listed"] else " (padrão)")
        lines.append(f"{r['email']:<{width}}  {r['name'][:22]:<22} {groups:<22} {', '.join(r['models'])}")
        for flag in r["flags"]:
            lines.append(f"{'':<{width}}  ⚠ {flag}")
    orphans = sum(1 for r in rows if not r["account"])
    no_entry = sum(1 for r in rows if r["account"] and not r["listed"])
    lines.append("")
    lines.append(f"{sum(1 for r in rows if r['account'])} conta(s) · {no_entry} sem entrada em model-access.yaml (grupo padrão) · {orphans} entrada(s) sem conta")
    return "\n".join(lines)
