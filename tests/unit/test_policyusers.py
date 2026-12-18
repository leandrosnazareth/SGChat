"""Testes unitários da edição do bloco `users:` e da listagem de usuários (litellm/tools/policyusers.py).

Executados no container do gateway, sem pytest:

    tests/run-unit.sh policyusers
"""

import io
import json
import logging
import os
import sys
import traceback
from contextlib import redirect_stdout

import yaml

logging.disable(logging.CRITICAL)
os.environ["LOCAL_AI_URL"] = "http://gpu.corp.local:11434"
os.environ["LOCAL_AI_MODEL"] = "qwen2.5:3b"
sys.path.insert(0, "/app/tools")
import policylib  # noqa: E402
import policyctl  # noqa: E402
import policyusers as pu  # noqa: E402

REAL = open("/app/policies/model-access.yaml", encoding="utf-8").read().replace("\r\n", "\n")

SAMPLE = """# cabeçalho do arquivo
version: 1
default_group: USER
groups:
  USER: {models: [local-ai, gemini]}
  FINANCE: {models: [local-ai]}
  ADMIN: {models: [local-ai, gemini]}

# usuários: e-mail → grupos
users:
  ana@corp.local: [USER]           # dev sênior
  # comentário solto entre entradas
  bruno@corp.local: [FINANCE]
  "carla@corp.local": [USER, FINANCE]

# rodapé
"""


def users_of(text):
    return {k: v for k, v in (yaml.safe_load(text).get("users") or {}).items()}


# --- edição -----------------------------------------------------------------------------------------------------

def test_set_replaces_groups_and_keeps_comments_and_other_lines():
    out = pu.edit_users(SAMPLE, "ana@corp.local", "set", ["FINANCE", "ADMIN"])
    assert users_of(out)["ana@corp.local"] == ["FINANCE", "ADMIN"]
    assert "ana@corp.local: [FINANCE, ADMIN]           # dev sênior" in out                      # comentário da linha preservado
    assert "# comentário solto entre entradas" in out and "# rodapé" in out and out.startswith("# cabeçalho")
    assert users_of(out)["bruno@corp.local"] == ["FINANCE"]                              # as outras entradas não mudam
    assert out.replace("ana@corp.local: [FINANCE, ADMIN]", "ana@corp.local: [USER]") == SAMPLE


def test_add_and_remove_groups():
    out = pu.edit_users(SAMPLE, "bruno@corp.local", "add", ["USER", "FINANCE"])      # FINANCE já existe: não duplica
    assert users_of(out)["bruno@corp.local"] == ["FINANCE", "USER"]
    out = pu.edit_users(out, "bruno@corp.local", "remove", ["FINANCE"])
    assert users_of(out)["bruno@corp.local"] == ["USER"]


def test_removing_the_last_group_drops_the_entry():
    out = pu.edit_users(SAMPLE, "bruno@corp.local", "remove", ["FINANCE"])
    assert "bruno@corp.local" not in users_of(out) and "# comentário solto entre entradas" in out


def test_delete_entry():
    out = pu.edit_users(SAMPLE, "ana@corp.local", "delete")
    assert "ana@corp.local" not in users_of(out) and len(users_of(out)) == 2
    try:
        pu.edit_users(out, "ana@corp.local", "delete")
    except pu.EditError as err:
        assert "grupo padrão" in str(err)
    else:
        raise AssertionError("deveria recusar remover quem não tem entrada")


def test_new_user_is_inserted_after_the_last_entry_inside_the_block():
    out = pu.edit_users(SAMPLE, "Diego@Corp.local", "set", ["ADMIN"])                # e-mail normalizado
    assert users_of(out)["diego@corp.local"] == ["ADMIN"]
    lines = out.split("\n")
    assert lines.index("  diego@corp.local: [ADMIN]") == lines.index('  "carla@corp.local": [USER, FINANCE]') + 1
    assert "# rodapé" in out


def test_quoted_keys_and_case_insensitive_match():
    out = pu.edit_users(SAMPLE, "CARLA@corp.local", "set", ["ADMIN"])
    assert users_of(out)["carla@corp.local"] == ["ADMIN"] and out.count("carla@corp.local") == 1


def test_inline_empty_users_and_missing_block():
    base = SAMPLE.split("# usuários:")[0] + "users: {}   # ninguém ainda\n"
    out = pu.edit_users(base, "ana@corp.local", "set", ["USER"])
    assert users_of(out) == {"ana@corp.local": ["USER"]} and "# ninguém ainda" in out
    without = SAMPLE.split("# usuários:")[0]
    out = pu.edit_users(without, "ana@corp.local", "set", ["USER"])
    assert users_of(out) == {"ana@corp.local": ["USER"]}


def test_crlf_files_keep_crlf():
    crlf = SAMPLE.replace("\n", "\r\n")
    out = pu.edit_users(crlf, "ana@corp.local", "set", ["ADMIN"])
    assert "\r\n" in out and "\n" not in out.replace("\r\n", "")
    assert users_of(out)["ana@corp.local"] == ["ADMIN"]


def test_invalid_inputs_are_refused():
    for email, groups in (("sem-arroba", ["USER"]), ("a b@x.com", ["USER"]), ("ok@corp.local", ["GRUPO COM ESPAÇO"]),
                          ("ok@corp.local", ["A:B"]), ("ok@corp.local", [])):
        try:
            pu.edit_users(SAMPLE, email, "set", groups)
        except pu.EditError:
            continue
        raise AssertionError(f"aceitou {email} {groups}")


def test_unsupported_user_format_is_refused_instead_of_corrupted():
    block_style = SAMPLE.replace("  bruno@corp.local: [FINANCE]\n", "  bruno@corp.local:\n    - FINANCE\n")
    try:
        pu.edit_users(block_style, "ana@corp.local", "set", ["ADMIN"])
    except pu.EditError as err:
        assert "não suportado" in str(err)
    else:
        raise AssertionError("deveria recusar o formato em bloco")


def test_duplicate_user_entry_is_caught_by_the_postcondition():
    dup = SAMPLE.replace("  bruno@corp.local: [FINANCE]\n", "  bruno@corp.local: [FINANCE]\n  ana@corp.local: [ADMIN]\n")
    try:
        pu.edit_users(dup, "ana@corp.local", "set", ["FINANCE"])
    except pu.EditError:
        pass
    else:
        raise AssertionError("YAML com chave repetida deve ser recusado")


def test_real_policy_edits_stay_valid_for_the_gateway():
    ma = policylib.hook_module("model_access")
    out = pu.edit_users(REAL, "nova.pessoa@corporate-ai.local", "set", ["FINANCE"])
    policy = ma.parse_policy(yaml.safe_load(out))
    assert policy.users["nova.pessoa@corporate-ai.local"] == ("FINANCE",)
    assert policy.allowed_models("nova.pessoa@corporate-ai.local") == policy.groups["FINANCE"]
    assert out.count("\n") >= REAL.count("\n") and all(line in out for line in REAL.split("\n") if line.strip().startswith("#"))
    out = pu.edit_users(out, "ana.teste@corporate-ai.local", "add", ["FINANCE"])
    assert ma.parse_policy(yaml.safe_load(out)).users["ana.teste@corporate-ai.local"] == ("DEVELOPER", "FINANCE")


def test_current_groups_reader():
    assert pu.current_groups(SAMPLE, "carla@corp.local") == ["USER", "FINANCE"]
    assert pu.current_groups(SAMPLE, "ninguem@corp.local") is None


# --- listagem ------------------------------------------------------------------------------------------------------

def policy():
    return policylib.hook_module("model_access").parse_policy(yaml.safe_load(REAL))


ACCOUNTS = [
    {"email": "Ana.Teste@corporate-ai.local", "name": "Ana", "role": "USER"},
    {"email": "novo@corporate-ai.local", "name": "Novo", "role": "USER"},
    {"email": "edu.admin@corporate-ai.local", "name": "Edu", "role": "ADMIN"},
]


def test_list_flags_missing_entries_orphans_and_admins():
    rows = pu.list_users(ACCOUNTS, policy())
    by = {r["email"]: r for r in rows}
    assert by["ana.teste@corporate-ai.local"]["groups"] == ["DEVELOPER"] and by["ana.teste@corporate-ai.local"]["listed"]
    assert not by["novo@corporate-ai.local"]["listed"] and by["novo@corporate-ai.local"]["groups"] == ["USER"]
    assert any("grupo padrão" in f for f in by["novo@corporate-ai.local"]["flags"])
    assert any("administrador" in f for f in by["edu.admin@corporate-ai.local"]["flags"])
    orphans = [r for r in rows if not r["account"]]
    assert {r["email"] for r in orphans} == {"bruno.teste@corporate-ai.local", "carla.auditora@corporate-ai.local", "diego.master@corporate-ai.local"}
    assert all("SEM CONTA" in r["flags"][0] for r in orphans)
    text = pu.render_users(rows)
    assert "novo@corporate-ai.local" in text and "(padrão)" in text and "3 conta(s)" in text and "3 entrada(s) sem conta" in text


# --- linha de comando --------------------------------------------------------------------------------------------------

def run_cli(args, stdin=""):
    out, old = io.StringIO(), sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        with redirect_stdout(out):
            code = policyctl.main(args)
    finally:
        sys.stdin = old
    return code, out.getvalue()


def test_cli_users_edit_from_stdin_and_exit_codes():
    code, out = run_cli(["users-edit", "--email", "x@corp.local", "--add", "ADMIN"], SAMPLE)
    assert code == 0 and users_of(out)["x@corp.local"] == ["ADMIN"]
    code, out = run_cli(["users-edit", "--email", "ana@corp.local", "--delete"], SAMPLE)
    assert code == 0 and "ana@corp.local" not in users_of(out)
    code, out = run_cli(["users-edit", "--email", "sem-arroba", "--set", "USER"], SAMPLE)
    assert code == 1 and out == ""


def test_cli_users_list_reads_librechat_json():
    payload = "ruído do connect\n@@JSON@@" + json.dumps(ACCOUNTS) + "\n"
    code, out = run_cli(["users-list", "--dir", "/app/policies"], payload)
    assert code == 0 and "ana.teste@corporate-ai.local" in out and "SEM CONTA" in out
    code, out = run_cli(["users-list", "--dir", "/app/policies", "--json"], payload)
    assert code == 0 and len(json.loads(out)) == 6


if __name__ == "__main__" or True:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ✔ {name}")
        except BaseException:
            failed += 1
            print(f"  ✘ {name}")
            traceback.print_exc()
    print(f"\nResultado: {len(tests) - failed} ok, {failed} falha(s)")
    sys.exit(1 if failed else 0)
