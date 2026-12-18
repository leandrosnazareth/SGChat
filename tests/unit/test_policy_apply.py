"""Testes de scripts/policy-apply.sh (validação + histórico + troca atômica + rollback), num sandbox.

Executados no container do gateway (tem bash, diff, cmp e o policyctl), sem pytest e sem Docker:

    tests/run-unit.sh policy_apply

O sandbox tem sua própria cópia de scripts/ e das políticas reais. O validate-policies.sh do sandbox é
um substituto que roda o policyctl REAL diretamente (o original chama `docker compose run`).
"""

import os
import shutil
import subprocess
import sys
import tempfile
import traceback

SRC_SCRIPTS = "/app/scripts-src"
REAL_POLICIES = "/app/policies"

STUB_VALIDATE = """#!/usr/bin/env bash
# substituto de teste: valida com o policyctl real, sem Docker
DIR=/app/policies; EXTRA=()
while (( $# )); do case "$1" in --dir) DIR="$2"; shift 2 ;; --strict) EXTRA+=(--strict); shift ;; *) shift ;; esac; done
exec python3 /app/tools/policyctl.py validate --dir "$DIR" "${EXTRA[@]}"
"""


def sandbox():
    root = tempfile.mkdtemp()
    os.makedirs(f"{root}/scripts/lib")
    shutil.copy(f"{SRC_SCRIPTS}/policy-apply.sh", f"{root}/scripts/policy-apply.sh")
    shutil.copy(f"{SRC_SCRIPTS}/lib/admin-log.sh", f"{root}/scripts/lib/admin-log.sh")
    with open(f"{root}/scripts/validate-policies.sh", "w") as fh:
        fh.write(STUB_VALIDATE)
    os.makedirs(f"{root}/litellm/policies")
    for name in os.listdir(REAL_POLICIES):
        if name.endswith(".yaml"):
            shutil.copy(f"{REAL_POLICIES}/{name}", f"{root}/litellm/policies/{name}")
    for script in ("policy-apply.sh", "validate-policies.sh"):
        os.chmod(f"{root}/scripts/{script}", 0o755)
    return root


def run(root, *args):
    env = dict(os.environ, LOCAL_AI_URL="http://gpu.corp.local:11434", LOCAL_AI_MODEL="qwen2.5:3b", USER="tester")
    p = subprocess.run(["bash", f"{root}/scripts/policy-apply.sh", *args], cwd=root, env=env, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def read(root, rel):
    return open(f"{root}/{rel}", encoding="utf-8").read()


def write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def candidate(root, name, edit):
    path = f"{root}/candidate-{name}.yaml"
    write(path, edit(read(root, f"litellm/policies/{name}.yaml")))
    return path


def history(root, name):
    d = f"{root}/litellm/policies/.history"
    return sorted(f for f in os.listdir(d) if f.startswith(name + ".")) if os.path.isdir(d) else []


MSG_EDIT = lambda t: t.replace("messages: {}", 'messages:\n  RATE_LIMITED: "Muitas requisições agora. Aguarde um instante e tente de novo."')  # noqa: E731
BAD_QUOTA = lambda t: t.replace("period: monthly", "period: anual")  # noqa: E731
WARN_EDIT = lambda t: t.replace("FINANCE:\n    models: [auto, local-ai]", "FINANCE:\n    models: [auto]")  # noqa: E731


def test_valid_change_is_applied_with_history_and_log():
    root = sandbox()
    before = read(root, "litellm/policies/messages.yaml")
    code, out = run(root, "messages", candidate(root, "messages", MSG_EDIT))
    assert code == 0, out
    assert "Aplicado" in out and "RATE_LIMITED" in out                       # mostra a diferença
    assert "Muitas requisições agora" in read(root, "litellm/policies/messages.yaml")
    hist = history(root, "messages")
    assert len(hist) == 1 and read(root, f"litellm/policies/.history/{hist[0]}") == before
    assert "policy-apply messages" in read(root, "logs/admin-actions.log") and "tester@" in read(root, "logs/admin-actions.log")
    assert not any(f.startswith(".messages") for f in os.listdir(f"{root}/litellm/policies"))       # sem arquivo temporário


def test_invalid_change_is_refused_and_nothing_changes():
    root = sandbox()
    before = read(root, "litellm/policies/quotas.yaml")
    code, out = run(root, "quotas", candidate(root, "quotas", BAD_QUOTA))
    assert code == 1 and "NÃO aplicado" in out and "period" in out, out
    assert read(root, "litellm/policies/quotas.yaml") == before
    assert history(root, "quotas") == [] and not os.path.exists(f"{root}/logs/admin-actions.log")


def test_unparseable_yaml_is_refused():
    root = sandbox()
    bad = f"{root}/ruim.yaml"
    write(bad, "version: 1\nrules: [quebrado\n")
    code, out = run(root, "quotas", bad)
    assert code == 1 and "YAML inválido" in out, out


def test_warnings_pass_but_strict_refuses():
    root = sandbox()
    cand = candidate(root, "model-access", WARN_EDIT)
    code, out = run(root, "model-access", cand, "--strict")
    assert code == 1 and "NÃO aplicado" in out, out
    code, out = run(root, "model-access", cand)
    assert code == 0 and "AVISO" in out and "Aplicado" in out, out


def test_identical_file_and_dry_run_change_nothing():
    root = sandbox()
    same = f"{root}/igual.yaml"
    shutil.copy(f"{root}/litellm/policies/routing.yaml", same)
    code, out = run(root, "routing", same)
    assert code == 0 and "idêntico" in out and history(root, "routing") == []
    before = read(root, "litellm/policies/messages.yaml")
    code, out = run(root, "messages", candidate(root, "messages", MSG_EDIT), "--dry-run")
    assert code == 0 and "dry-run" in out and read(root, "litellm/policies/messages.yaml") == before
    assert history(root, "messages") == []


def test_rollback_restores_the_previous_version():
    root = sandbox()
    original = read(root, "litellm/policies/messages.yaml")
    assert run(root, "messages", candidate(root, "messages", MSG_EDIT))[0] == 0
    assert read(root, "litellm/policies/messages.yaml") != original
    code, out = run(root, "--rollback", "messages")
    assert code == 0 and "Voltando messages.yaml" in out, out
    assert read(root, "litellm/policies/messages.yaml") == original
    assert len(history(root, "messages")) == 2                                      # a versão desfeita também fica guardada


def test_rollback_to_a_specific_version_and_listing():
    root = sandbox()
    original = read(root, "litellm/policies/messages.yaml")
    run(root, "messages", candidate(root, "messages", MSG_EDIT))
    second = candidate(root, "messages", lambda t: t.replace("Muitas requisições agora", "Calma, muitas requisições"))
    import time
    time.sleep(1.1)                                                                 # nomes do histórico têm resolução de 1 s
    assert run(root, "messages", second)[0] == 0
    code, out = run(root, "--history", "messages")
    names = out.split()
    assert code == 0 and len(names) == 2 and names == sorted(names), out
    assert run(root, "--rollback", "messages", names[0])[0] == 0
    assert read(root, "litellm/policies/messages.yaml") == original


def test_rollback_without_history_fails_cleanly():
    root = sandbox()
    code, out = run(root, "--rollback", "quotas")
    assert code == 1 and "sem histórico" in out, out


def test_usage_errors_exit_2():
    root = sandbox()
    assert run(root)[0] == 2
    assert run(root, "inexistente", "x.yaml")[0] == 2
    assert run(root, "quotas")[0] == 2
    assert run(root, "--history", "inexistente")[0] == 2
    code, out = run(root, "quotas", f"{root}/nao-existe.yaml")
    assert code == 1 and "não encontrado" in out


def test_history_is_pruned_to_the_last_50():
    root = sandbox()
    hist = f"{root}/litellm/policies/.history"
    os.makedirs(hist)
    for i in range(55):
        write(f"{hist}/messages.2026010{i % 10}T0000{i:02d}Z.yaml", "version: 1\n")
    code, out = run(root, "messages", candidate(root, "messages", MSG_EDIT))
    assert code == 0, out
    left = history(root, "messages")
    assert len(left) == 50, len(left)
    assert any(not f.startswith("messages.2026010") for f in left)                  # a versão nova (mais recente) ficou


if __name__ == "__main__" or True:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ✔ {name}")
        except Exception:
            failed += 1
            print(f"  ✘ {name}")
            traceback.print_exc()
    print(f"\nResultado: {len(tests) - failed} ok, {failed} falha(s)")
    sys.exit(1 if failed else 0)
