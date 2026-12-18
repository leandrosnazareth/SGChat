"""Biblioteca do policyctl: carrega as políticas com os MESMOS parsers dos hooks do gateway e valida o
conjunto (cada arquivo e as referências entre eles).

Roda dentro do container do gateway (scripts/validate-policies.sh, scripts/policy-apply.sh,
scripts/explain.sh): lá estão o LiteLLM, o PyYAML e os módulos de litellm/custom. Nada aqui chama
rede, modelo ou banco, e nada grava no disco.
"""

import importlib.util
import logging
import os
import re
from dataclasses import dataclass, field

import yaml

logging.disable(logging.CRITICAL)      # os hooks logam ao carregar; a ferramenta imprime só o relatório

CUSTOM_DIR = os.environ.get("POLICYCTL_CUSTOM_DIR", "/app/custom")
POLICY_DIR = os.environ.get("POLICYCTL_POLICY_DIR", "/app/policies")
CONFIG_PATH = os.environ.get("POLICYCTL_CONFIG", "/app/config.yaml")
AUDIT_POLICY_DIR = os.environ.get("POLICYCTL_AUDIT_POLICY_DIR", "/app/audit-policy")
AUDIT_MODULE = os.environ.get("POLICYCTL_AUDIT_MODULE", "/app/audit-policy-module/policy.py")

# nome da política → arquivo (relativo à pasta de políticas)
POLICY_FILES = {
    "model-access": "model-access.yaml",
    "security": "security.yaml",
    "quotas": "quotas.yaml",
    "routing": "routing.yaml",
    "messages": "messages.yaml",
}
OPTIONAL = {"messages"}          # ausente = aviso, não erro (o gateway usa os textos padrão)
URL_OR_IP = re.compile(r"https?://|\b\d{1,3}(?:\.\d{1,3}){3}\b")


# --- carga ----------------------------------------------------------------------------------

_modules: dict = {}


def hook_module(filename: str):
    """Carrega um módulo de litellm/custom pelo caminho (como o LiteLLM faz) e o guarda."""
    if filename not in _modules:
        path = os.path.join(CUSTOM_DIR, f"{filename}.py")
        spec = importlib.util.spec_from_file_location(f"policylib_{filename}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _modules[filename] = module
    return _modules[filename]


class UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader que recusa chave repetida no mesmo mapeamento (o PyYAML comum fica com a última
    em silêncio: um e-mail duplicado em `users:` apagaria os grupos do primeiro)."""


def _construct_mapping(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        try:
            key = loader.construct_object(key_node, deep=deep)
            hash(key)
        except TypeError:
            continue
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"chave repetida: {key!r}", key_node.start_mark)
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_yaml(path: str):
    with open(path, encoding="utf-8") as fh:
        return yaml.load(fh, Loader=UniqueKeyLoader)


@dataclass
class Report:
    errors: list = field(default_factory=list)       # (arquivo, mensagem)
    warnings: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    def error(self, where: str, message: str) -> None:
        self.errors.append((where, message))

    def warn(self, where: str, message: str) -> None:
        self.warnings.append((where, message))

    def note(self, where: str, message: str) -> None:
        self.notes.append((where, message))

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class PolicySet:
    """Políticas já interpretadas (None = ausente ou inválida)."""
    access: object = None
    security: object = None
    quotas: object = None
    routing: object = None
    messages: object = None
    models: frozenset = frozenset()
    audit: object = None


def _parse_file(report: Report, key: str, path: str, parser, errors: tuple):
    fname = os.path.basename(path)
    if not os.path.isfile(path):
        if key in OPTIONAL:
            report.note(fname, "arquivo ausente: o gateway usa os textos padrão")
        else:
            report.error(fname, "arquivo ausente")
        return None
    try:
        raw = load_yaml(path)
    except yaml.YAMLError as err:
        report.error(fname, f"YAML inválido: {str(err).splitlines()[0] if str(err) else err} {_where(err)}")
        return None
    except OSError as err:
        report.error(fname, f"não foi possível ler: {err}")
        return None
    try:
        return parser(raw)
    except errors as err:
        report.error(fname, str(err))
    except Exception as err:   # parser com defeito ou entrada inesperada: nunca derruba a ferramenta
        report.error(fname, f"{type(err).__name__}: {err}")
    return None


def _where(err) -> str:
    mark = getattr(err, "problem_mark", None)
    return f"(linha {mark.line + 1}, coluna {mark.column + 1})" if mark else ""


def model_names(config_path: str, report: Report) -> frozenset:
    try:
        config = yaml.safe_load(open(config_path, encoding="utf-8"))
        return frozenset(str(m["model_name"]) for m in config["model_list"])
    except Exception as err:
        report.error(os.path.basename(config_path), f"não foi possível ler model_list: {err}")
        return frozenset()


def load_policies(policy_dir: str, config_path: str, report: Report, audit_dir: str | None = None,
                  audit_module: str | None = None) -> PolicySet:
    ma, sr = hook_module("model_access"), hook_module("security_router")
    qp, mr, um = hook_module("quota_policy"), hook_module("model_router"), hook_module("user_messages")
    path = lambda key: os.path.join(policy_dir, POLICY_FILES[key])   # noqa: E731
    ps = PolicySet(
        access=_parse_file(report, "model-access", path("model-access"), ma.parse_policy, (ma.PolicyError,)),
        security=_parse_file(report, "security", path("security"), sr.parse_security, (sr.SecurityPolicyError,)),
        quotas=_parse_file(report, "quotas", path("quotas"), qp.parse_quotas, (qp.QuotaPolicyError,)),
        routing=_parse_file(report, "routing", path("routing"), mr.parse_routing, (mr.RoutingPolicyError,)),
        messages=_parse_file(report, "messages", path("messages"), um.parse_messages, (um.MessagesError,)),
        models=model_names(config_path, report),
    )
    audit_file = os.path.join(audit_dir or AUDIT_POLICY_DIR, "policy.yaml")
    module_path = audit_module or AUDIT_MODULE
    if os.path.isfile(audit_file) and os.path.isfile(module_path):
        spec = importlib.util.spec_from_file_location("policylib_audit_policy", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        ps.audit = _parse_file(report, "audit", audit_file, module.parse_policy, (module.PolicyError,))
    else:
        report.warn("audit-portal/policy.yaml", "política do portal de auditoria não encontrada: conferência de papéis ignorada")
    return ps


# --- verificações cruzadas -------------------------------------------------------------------------

def check_references(ps: PolicySet, report: Report) -> None:
    models = ps.models
    if ps.access is not None and models:
        for group, allowed in sorted(ps.access.groups.items()):
            for m in sorted(allowed - models):
                report.error("model-access.yaml", f"grupo {group}: o modelo {m!r} não existe no model_list do config.yaml")
    if ps.security is not None and models:
        for m in sorted(ps.security.local_models - models):
            report.error("security.yaml", f"local_models: o modelo {m!r} não existe no model_list do config.yaml")
    if ps.quotas is not None and models:
        for m in sorted(({ps.quotas.fallback_model} | set(ps.quotas.unlimited_models)) - models):
            report.error("quotas.yaml", f"o modelo {m!r} (fallback/ilimitado) não existe no model_list do config.yaml")
        for rule in ps.quotas.rules:
            for m in sorted((rule.models or frozenset()) - models):
                report.error("quotas.yaml", f"regra {rule.name}: o modelo {m!r} não existe no model_list do config.yaml")
    if ps.routing is not None and models:
        named = {ps.routing.auto_model, ps.routing.fallback_model} | set(ps.routing.models)
        for m in sorted(named - models):
            report.error("routing.yaml", f"o modelo {m!r} não existe no model_list do config.yaml")

    if ps.access is not None:
        groups = set(ps.access.groups)
        if ps.quotas is not None:
            for rule in ps.quotas.rules:
                if rule.target_kind == "group" and rule.target_value not in groups:
                    report.warn("quotas.yaml", f"regra {rule.name}: o grupo {rule.target_value!r} não existe em model-access.yaml (a regra nunca vale)")
                if rule.target_kind == "user" and rule.target_value not in ps.access.users:
                    report.warn("quotas.yaml", f"regra {rule.name}: o usuário {rule.target_value!r} não está em model-access.yaml (vale o grupo padrão {ps.access.default_group})")
        if ps.audit is not None:
            for role in sorted(set(ps.audit.roles) - groups):
                report.error("audit-portal/policy.yaml", f"o papel {role!r} não é um grupo de model-access.yaml (ninguém o receberia)")

        # A IA Local precisa estar em todo grupo: título das conversas, destino do conteúdo não público e do fallback de cota.
        needed = {}
        if ps.security is not None:
            needed[ps.security.local_model] = "conteúdo não público e títulos das conversas"
        if ps.quotas is not None:
            needed[ps.quotas.fallback_model] = "fallback de cota"
        if ps.routing is not None:
            needed[ps.routing.fallback_model] = "fallback do auto"
        for model, why in needed.items():
            missing = sorted(g for g, allowed in ps.access.groups.items() if model not in allowed)
            if missing:
                report.warn("model-access.yaml", f"o modelo {model!r} ({why}) não está nos grupos {', '.join(missing)}: "
                            f"nesses grupos o pedido é bloqueado em vez de redirecionado")


def check_quota_overrides(ps: PolicySet, report: Report) -> None:
    """`mode: override` substitui a regra inteira: avisa quando isso remove um limite sem querer."""
    if ps.quotas is None:
        return
    for rule in ps.quotas.rules:
        if rule.mode != "override":
            continue
        replaced = ps.quotas.suppressed_by(rule)
        if not replaced:
            report.note("quotas.yaml", f"regra {rule.name}: override sem regra mais geral a substituir (para esse modelo e período); vale como uma regra comum")
        for other in replaced:
            if other.max_cost_usd is not None and rule.max_cost_usd is None:
                report.warn("quotas.yaml", f"regra {rule.name} (override) substitui {other.name} e REMOVE o limite de US$ {other.max_cost_usd:g}; "
                            f"repita max_cost_usd na regra se quiser mantê-lo")
            if other.max_tokens is not None and rule.max_tokens is None:
                report.warn("quotas.yaml", f"regra {rule.name} (override) substitui {other.name} e REMOVE o limite de {other.max_tokens} tokens; "
                            f"repita max_tokens na regra se quiser mantê-lo")


def check_messages(ps: PolicySet, report: Report) -> None:
    """Os textos do catálogo não podem reclassificar a conversa: avisos viram parte do histórico."""
    if ps.messages is None or ps.security is None:
        return
    sr = hook_module("security_router")
    for key in sorted(ps.messages.texts):
        text = ps.messages.text(key, reason=None, model="gemini")
        findings = sr.local_findings(ps.security, text)
        leak = URL_OR_IP.search(text)
        if not findings and not leak:
            continue
        what = ", ".join(sorted({f.reason for f in findings})) or "endereço/URL"
        is_notice = key.startswith("NOTICE.")
        message = (f"mensagem {key}: o texto aciona regras de segurança ({what}); "
                   + ("ele fica no histórico da conversa e passaria a classificá-la como não pública" if is_notice
                      else "evite: pode reclassificar a conversa se o texto for mantido no histórico"))
        (report.error if is_notice else report.warn)("messages.yaml", message)


def validate(policy_dir: str = POLICY_DIR, config_path: str = CONFIG_PATH, audit_dir: str | None = None,
             audit_module: str | None = None) -> Report:
    report = Report()
    ps = load_policies(policy_dir, config_path, report, audit_dir, audit_module)
    check_references(ps, report)
    check_quota_overrides(ps, report)
    check_messages(ps, report)
    report.policies = ps
    return report


def render(report: Report) -> str:
    lines = []
    for where, message in report.errors:
        lines.append(f"  ✘ ERRO    {where}: {message}")
    for where, message in report.warnings:
        lines.append(f"  ⚠ AVISO   {where}: {message}")
    for where, message in report.notes:
        lines.append(f"  · nota    {where}: {message}")
    lines.append(f"{'FALHOU' if report.errors else 'OK'}: {len(report.errors)} erro(s), {len(report.warnings)} aviso(s).")
    return "\n".join(lines)
