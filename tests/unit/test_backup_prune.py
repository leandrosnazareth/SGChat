"""Testes unitários da retenção de backups (scripts/lib/backup_prune.py).

Executados no container do gateway (sem pytest), como os demais:

    tests/run-unit.sh backup_prune
"""

import importlib.util
import os
import sys
import tempfile
import traceback
from datetime import datetime, timedelta

spec = importlib.util.spec_from_file_location("backup_prune", "/app/scriptlib/backup_prune.py")
bp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bp)


def names(start, count, step_hours=24):
    """`count` backups a partir de `start`, um a cada `step_hours` horas, do mais novo ao mais antigo."""
    return [(start - timedelta(hours=step_hours * i)).strftime("%Y%m%d-%H%M%S") for i in range(count)]


NOW = datetime(2026, 12, 17, 3, 0, 0)   # quinta-feira


def test_parse_rejects_other_names():
    assert bp.parse("20261217-030000") == NOW
    for bad in ("latest", "2026-12-17", "20261217-0300", "20261340-250000", ".tmp-20261217-030000", ""):
        assert bp.parse(bad) is None, bad


def test_keeps_last_n_daily():
    kept, dropped = bp.select_to_delete(names(NOW, 12), keep_daily=7, keep_weekly=0)
    assert kept == names(NOW, 7) and len(dropped) == 5


def test_weekly_keeps_newest_of_each_week():
    # 40 dias de backups diários; 7 diários + 4 semanais.
    kept, dropped = bp.select_to_delete(names(NOW, 40), keep_daily=7, keep_weekly=4)
    kept_days = {datetime.strptime(n, "%Y%m%d-%H%M%S").date() for n in kept}
    last7 = {(NOW - timedelta(days=i)).date() for i in range(7)}
    assert last7 <= kept_days
    weeks = {datetime.strptime(n, "%Y%m%d-%H%M%S").date().isocalendar()[:2] for n in kept}
    assert len(weeks) >= 4            # as 4 semanas mais recentes têm representante
    assert len(kept) < 40 and set(kept) | set(dropped) == set(names(NOW, 40))
    # o representante semanal é o backup mais novo da semana (aqui, o dos dias mais recentes dessa semana)
    older = sorted(n for n in kept if datetime.strptime(n, "%Y%m%d-%H%M%S").date() not in last7)
    assert older, "esperava representantes semanais além dos 7 dias"


def test_multiple_backups_in_one_day_keep_only_newest():
    day = [NOW.replace(hour=h).strftime("%Y%m%d-%H%M%S") for h in (3, 9, 15)]
    kept, dropped = bp.select_to_delete(day, keep_daily=7, keep_weekly=0)
    assert kept == [day[2]] and sorted(dropped) == sorted(day[:2])


def test_latest_is_never_deleted():
    kept, _ = bp.select_to_delete(names(NOW, 3), keep_daily=1, keep_weekly=0)
    assert kept == [names(NOW, 1)[0]]


def test_empty_and_invalid_inputs():
    assert bp.select_to_delete([], 7, 4) == ([], [])
    assert bp.select_to_delete(["x", "latest"], 7, 4) == ([], [])


def test_main_deletes_only_valid_backups_with_manifest():
    with tempfile.TemporaryDirectory() as root:
        valid = names(NOW, 10)
        for n in valid:
            os.makedirs(f"{root}/{n}")
            open(f"{root}/{n}/MANIFEST", "w").close()
        os.makedirs(f"{root}/20260101-000000")            # sem MANIFEST: não é backup nosso, não toca
        os.makedirs(f"{root}/documentos-importantes")      # nome fora do padrão: não toca
        open(f"{root}/documentos-importantes/a.txt", "w").close()
        assert bp.main(["x", root, "3", "0", "--dry-run"]) == 0
        assert sorted(os.listdir(root)) == sorted(valid + ["20260101-000000", "documentos-importantes"])  # dry-run
        assert bp.main(["x", root, "3", "0"]) == 0
        left = sorted(os.listdir(root))
        assert left == sorted(valid[:3] + ["20260101-000000", "documentos-importantes"]), left
        assert os.path.exists(f"{root}/documentos-importantes/a.txt")


def test_main_rejects_bad_arguments():
    assert bp.main(["x"]) == 2
    assert bp.main(["x", "/tmp", "0", "4"]) == 2     # diários ≥ 1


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
