#!/usr/bin/env python3
"""Retenção dos backups do SGChat (usada por scripts/backup.sh).

Pastas de backup se chamam AAAAMMDD-HHMMSS (UTC) e contêm um arquivo MANIFEST. Mantém:
- DIÁRIOS:  o backup mais novo de cada um dos últimos N dias que têm backup;
- SEMANAIS: o backup mais novo de cada uma das últimas M semanas (ISO) que têm backup;
- sempre o backup mais recente.
O resto é apagado. Só pastas com esse nome E com MANIFEST são consideradas (nada mais é tocado).

    backup_prune.py <diretório> <diários> <semanais> [--dry-run]
"""

import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

NAME = re.compile(r"^(\d{8})-(\d{6})$")


def parse(name: str):
    m = NAME.match(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def select_to_delete(names, keep_daily: int, keep_weekly: int):
    """names: nomes de backups válidos. Devolve (manter, apagar), ambos ordenados do mais novo ao mais antigo."""
    stamped = sorted(((parse(n), n) for n in names if parse(n)), reverse=True)
    keep = set()
    if stamped:
        keep.add(stamped[0][1])                      # o mais recente nunca é apagado
    days, weeks = [], []
    for when, name in stamped:                       # do mais novo ao mais antigo: o 1º de cada dia/semana é o mais novo
        day = when.date()
        if day not in days:
            days.append(day)
            if len(days) <= keep_daily:
                keep.add(name)
        iso = when.isocalendar()
        week = (iso[0], iso[1])
        if week not in weeks:
            weeks.append(week)
            if len(weeks) <= keep_weekly:
                keep.add(name)
    kept = [n for _, n in stamped if n in keep]
    dropped = [n for _, n in stamped if n not in keep]
    return kept, dropped


def main(argv) -> int:
    args = [a for a in argv[1:] if a != "--dry-run"]
    dry = "--dry-run" in argv
    if len(args) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    root, daily, weekly = Path(args[0]), int(args[1]), int(args[2])
    if daily < 1 or weekly < 0:
        print("diários deve ser ≥ 1 e semanais ≥ 0", file=sys.stderr)
        return 2
    names = [p.name for p in root.iterdir() if p.is_dir() and parse(p.name) and (p / "MANIFEST").is_file()] \
        if root.is_dir() else []
    kept, dropped = select_to_delete(names, daily, weekly)
    for name in dropped:
        print(("apagaria " if dry else "apagando ") + name)
        if not dry:
            shutil.rmtree(root / name)
    print(f"retenção: {len(kept)} backup(s) mantido(s), {len(dropped)} {'a apagar' if dry else 'apagado(s)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
