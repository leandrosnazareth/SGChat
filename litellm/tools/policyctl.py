#!/usr/bin/env python3
"""policyctl — validação das políticas do gateway (e, nas próximas tarefas, explicação de decisões).

Executado DENTRO do container do gateway pelos scripts do host (não rode direto no host):

    scripts/validate-policies.sh [--dir PASTA] [--strict]
    scripts/policy-apply.sh <política> <arquivo>
    scripts/explain.sh --user E --model M --text "..."

    policyctl.py validate [--dir PASTA] [--config ARQUIVO] [--audit-dir PASTA] [--strict]
    policyctl.py explain  --user E --model M (--text T | --file F) [--dir PASTA] [--semantic] [--quota] ...

Saída: erros (✘), avisos (⚠) e notas. Código de saída: 0 sem erros; 1 com erros (ou, com --strict, com
avisos); 2 uso incorreto.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import policylib  # noqa: E402


def cmd_validate(args) -> int:
    report = policylib.validate(args.dir, args.config, args.audit_dir)
    print(policylib.render(report))
    if report.errors or (args.strict and report.warnings):
        return 1
    return 0


def cmd_explain(args) -> int:
    if args.text is not None:
        text = args.text
    elif args.file:
        text = open(args.file, encoding="utf-8").read()
    else:
        text = sys.stdin.read()
    report = policylib.validate(args.dir, args.config, args.audit_dir)
    if report.errors:
        print(policylib.render(report))
        print("\nexplain: corrija os erros acima; com política inválida o gateway nega ou redireciona tudo (fail-closed).")
        return 1
    import policyexplain
    result = policyexplain.run_simulation(args.dir, args.user, args.model, text, presidio=not args.no_presidio,
                                          semantic=args.semantic, quota=args.quota, show_match=args.show_match)
    print(policyexplain.to_json(result) if args.json else policyexplain.render(result))
    return 0


def cmd_users_edit(args) -> int:
    import policyusers
    text = open(args.file, encoding="utf-8", newline="").read() if args.file else sys.stdin.read()
    mode = "delete" if args.delete else "set" if args.set is not None else "add" if args.add is not None else "remove"
    groups = [g for g in (args.set if args.set is not None else args.add if args.add is not None else args.remove or "").split(",") if g.strip()]
    try:
        new = policyusers.edit_users(text, args.email, mode, groups)
    except policyusers.EditError as err:
        print(f"users-edit: {err}", file=sys.stderr)
        return 1
    sys.stdout.write(new)
    return 0


def cmd_users_list(args) -> int:
    import json

    import policyusers
    accounts = [row for line in sys.stdin.read().splitlines() if line.startswith("@@JSON@@")
                for row in json.loads(line[len("@@JSON@@"):])]
    report = policylib.Report()
    ps = policylib.load_policies(args.dir, args.config, report, args.audit_dir)
    if ps.access is None:
        print(policylib.render(report))
        return 1
    rows = policyusers.list_users(accounts, ps.access)
    print(json.dumps(rows, ensure_ascii=False, indent=2) if args.json else policyusers.render_users(rows))
    return 0


def _read(args) -> str:
    return open(args.file, encoding="utf-8", newline="").read() if args.file else sys.stdin.read()


def cmd_quotas_set(args) -> int:
    import yaml

    import policyquotas
    text = _read(args)
    try:
        entry = policyquotas.make_entry(args.target, args.model, args.period, args.tokens, args.usd, args.action, args.override)
        qp = policylib.hook_module("quota_policy")
        current = qp.parse_quotas(yaml.load(text, Loader=policylib.UniqueKeyLoader))
        if entry["models"] != "external" and set(entry["models"]) & set(current.unlimited_models):
            raise policyquotas.QuotaEditError(f"o modelo {entry['models'][0]!r} é ilimitado (unlimited_models em quotas.yaml): regras de cota para ele nunca valem")
        new = policyquotas.edit_rules(text, "upsert", entry=entry)
    except (policyquotas.QuotaEditError, ValueError) as err:
        print(f"quotas-set: {err}", file=sys.stderr)
        return 1
    # Dica: se uma regra mais geral continuar valendo para o usuário, a mais restritiva vence.
    try:
        after = qp.parse_quotas(yaml.load(new, Loader=policylib.UniqueKeyLoader))
        report = policylib.Report()
        ps = policylib.load_policies(args.dir, args.config, report, args.audit_dir)
        if entry["applies_to"].startswith("user:") and ps.access is not None and entry["models"] != "external":
            user = entry["applies_to"][5:]
            groups = tuple(ps.access.groups_for(user))
            model = entry["models"][0]
            same = [r for r in after.applicable(user, groups, model) if r.period == entry["period"] and r.name != entry["name"]
                    and r.target_kind != "global"]
            if same and entry["mode"] != "override":
                print(f"quotas-set: atenção: {len(same)} regra(s) mais geral(is) ({', '.join(r.name for r in same)}) continuam valendo para "
                      f"{user} em {model}/{entry['period']}; vale a mais restritiva. Use --override para a regra do usuário SUBSTITUÍ-LAS.",
                      file=sys.stderr)
    except Exception:
        pass   # a dica nunca impede a edição
    sys.stdout.write(new)
    return 0


def cmd_quotas_remove(args) -> int:
    import policyquotas
    try:
        new = policyquotas.edit_rules(_read(args), "remove", name=args.name)
    except policyquotas.QuotaEditError as err:
        print(f"quotas-remove: {err}", file=sys.stderr)
        return 1
    sys.stdout.write(new)
    return 0


def cmd_quotas_list(args) -> int:
    import policyquotas
    try:
        print(policyquotas.list_rules(_read(args)))
    except policyquotas.QuotaEditError as err:
        print(f"quotas-list: {err}", file=sys.stderr)
        return 1
    return 0


def cmd_quotas_show(args) -> int:
    import policyexplain
    report = policylib.Report()
    ps = policylib.load_policies(args.dir, args.config, report, args.audit_dir)
    if ps.access is None or ps.quotas is None:
        print(policylib.render(report))
        return 1
    user = args.user.strip().lower()
    groups = list(ps.access.groups_for(user))
    models = sorted(ps.access.allowed_models(user) - {ps.routing.auto_model if ps.routing else "auto"})
    usage = policyexplain.PsycopgUsage(os.environ["DATABASE_URL"])
    status = policyexplain.quota_status(args.dir, user, groups, models, usage)
    print(f"Usuário: {user}   grupos: {', '.join(groups)}")
    for model in models:
        rows = status.get(model)
        print(f"\n{model}:")
        if rows == "ilimitado" or not rows:
            print("  sem limite")
            continue
        for s in rows:
            print("  " + policyexplain._fmt_rule(s))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="policyctl", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("validate", help="valida todas as políticas e as referências entre elas")
    v.add_argument("--dir", default=policylib.POLICY_DIR, help="pasta com os YAML das políticas")
    v.add_argument("--config", default=policylib.CONFIG_PATH, help="config.yaml do LiteLLM (model_list)")
    v.add_argument("--audit-dir", default=None, help="pasta com o policy.yaml do portal de auditoria")
    v.add_argument("--strict", action="store_true", help="trata avisos como erro")
    v.set_defaults(func=cmd_validate)

    e = sub.add_parser("explain", help="simula um pedido e explica a decisão do gateway (nada é gravado)")
    e.add_argument("--user", required=True, help="e-mail do usuário (como no portal)")
    e.add_argument("--model", required=True, help="modelo escolhido: auto, local-ai, gemini...")
    src = e.add_mutually_exclusive_group()
    src.add_argument("--text", help="texto da mensagem")
    src.add_argument("--file", help="arquivo com o texto da mensagem (sem --text/--file, lê a entrada padrão)")
    e.add_argument("--dir", default=policylib.POLICY_DIR, help="pasta com as políticas (padrão: as em uso)")
    e.add_argument("--config", default=policylib.CONFIG_PATH)
    e.add_argument("--audit-dir", default=None)
    e.add_argument("--semantic", action="store_true", help="consulta o classificador semântico (IA Local, na GPU)")
    e.add_argument("--no-presidio", action="store_true", help="não consulta o Presidio")
    e.add_argument("--quota", action="store_true", help="usa o consumo REAL de cota e mostra as regras efetivas (lê LiteLLM_SpendLogs)")
    e.add_argument("--show-match", action="store_true", help="mostra o trecho (mascarado) que acionou cada regra")
    e.add_argument("--json", action="store_true", help="saída em JSON")
    e.set_defaults(func=cmd_explain)

    ue = sub.add_parser("users-edit", help="edita o bloco users: de model-access.yaml (texto novo na saída padrão)")
    ue.add_argument("--email", required=True)
    action = ue.add_mutually_exclusive_group(required=True)
    action.add_argument("--set", help="define os grupos (lista separada por vírgula)")
    action.add_argument("--add", help="acrescenta grupos")
    action.add_argument("--remove", help="remove grupos (sem nenhum, o usuário volta ao grupo padrão)")
    action.add_argument("--delete", action="store_true", help="remove a entrada do usuário")
    ue.add_argument("--file", help="model-access.yaml (sem isso, lê a entrada padrão)")
    ue.set_defaults(func=cmd_users_edit)

    ul = sub.add_parser("users-list", help="contas do LibreChat (JSON na entrada padrão) × model-access.yaml")
    ul.add_argument("--dir", default=policylib.POLICY_DIR)
    ul.add_argument("--config", default=policylib.CONFIG_PATH)
    ul.add_argument("--audit-dir", default=None)
    ul.add_argument("--json", action="store_true")
    ul.set_defaults(func=cmd_users_list)

    qs = sub.add_parser("quotas-set", help="cria/atualiza uma regra no bloco gerenciado do quotas.yaml (texto novo na saída)")
    qs.add_argument("target", help="e-mail, group:NOME ou all")
    qs.add_argument("model", help="modelo (nome lógico do gateway) ou external")
    qs.add_argument("period", choices=["daily", "weekly", "monthly"])
    qs.add_argument("--tokens", type=int)
    qs.add_argument("--usd", type=float)
    qs.add_argument("--action", choices=["BLOCK", "LOCAL_FALLBACK"])
    qs.add_argument("--override", action="store_true", help="substitui as regras mais gerais (mesmo modelo e período)")
    qs.add_argument("--file", help="quotas.yaml (sem isso, lê a entrada padrão)")
    qs.add_argument("--dir", default=policylib.POLICY_DIR)
    qs.add_argument("--config", default=policylib.CONFIG_PATH)
    qs.add_argument("--audit-dir", default=None)
    qs.set_defaults(func=cmd_quotas_set)

    qr = sub.add_parser("quotas-remove", help="remove uma regra gerenciada")
    qr.add_argument("name")
    qr.add_argument("--file")
    qr.set_defaults(func=cmd_quotas_remove)

    ql = sub.add_parser("quotas-list", help="lista as regras do quotas.yaml (gerenciadas e manuais)")
    ql.add_argument("--file")
    ql.set_defaults(func=cmd_quotas_list)

    qw = sub.add_parser("quotas-show", help="limites efetivos e consumo real de um usuário, por modelo")
    qw.add_argument("--user", required=True)
    qw.add_argument("--dir", default=policylib.POLICY_DIR)
    qw.add_argument("--config", default=policylib.CONFIG_PATH)
    qw.add_argument("--audit-dir", default=None)
    qw.set_defaults(func=cmd_quotas_show)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
