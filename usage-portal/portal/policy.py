"""Políticas lidas pelo portal "Meu consumo": grupos/modelos de cada usuário (model-access.yaml) e cotas
(quotas.yaml). As cotas usam o MESMO núcleo do gateway (litellm/custom/quota_core.py, montado em
/app/shared): precedência `override`, períodos e status são calculados pelo mesmo código, então os números
daqui são os que o gateway aplica.

Os arquivos são recarregados quando mudam (data e tamanho). Arquivo ausente ou inválido → None: o portal
mostra "limites indisponíveis" em vez de inventar números.
"""

import importlib.util
import logging
import os
from dataclasses import dataclass

import yaml

logger = logging.getLogger("usage_portal.policy")
CORE_PATH = os.environ.get("QUOTA_CORE_PATH", "/app/shared/quota_core.py")


def load_core(path: str = CORE_PATH):
    spec = importlib.util.spec_from_file_location("usage_portal_quota_core", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PolicyError(ValueError):
    """Política ausente ou inválida."""


@dataclass(frozen=True)
class Access:
    default_group: str
    groups: dict
    users: dict

    def groups_for(self, email: str) -> tuple:
        return self.users.get(email.strip().lower(), (self.default_group,))

    def allowed_models(self, email: str) -> frozenset:
        allowed = set()
        for group in self.groups_for(email):
            allowed |= self.groups[group]
        return frozenset(allowed)


def parse_access(raw) -> Access:
    """Mesma estrutura de litellm/custom/model_access.py (aqui só a leitura, sem o hook)."""
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise PolicyError("model-access.yaml deve ser um mapeamento com version: 1")
    groups_raw = raw.get("groups")
    if not isinstance(groups_raw, dict) or not groups_raw:
        raise PolicyError("'groups' deve ser um mapeamento não vazio")
    groups = {}
    for name, spec in groups_raw.items():
        models = spec.get("models") if isinstance(spec, dict) else None
        if not isinstance(models, list) or not models or not all(isinstance(m, str) and m for m in models):
            raise PolicyError(f"grupo {name!r}: 'models' deve ser uma lista não vazia")
        groups[str(name)] = frozenset(models)
    default_group = raw.get("default_group")
    if default_group not in groups:
        raise PolicyError("'default_group' não existe em 'groups'")
    users = {}
    for email, user_groups in (raw.get("users") or {}).items():
        if not isinstance(user_groups, list) or not user_groups or any(g not in groups for g in user_groups):
            raise PolicyError(f"usuário {email!r}: grupos inválidos")
        users[str(email).strip().lower()] = tuple(user_groups)
    return Access(default_group, groups, users)


class FileStore:
    """Carrega um YAML com `parser` e recarrega quando o arquivo muda; erro → None (registrado uma vez)."""

    def __init__(self, path: str, parser, label: str):
        self.path, self.parser, self.label = path, parser, label
        self._signature, self._value, self._error = None, None, None

    def get(self):
        try:
            st = os.stat(self.path)
            signature = (st.st_mtime, st.st_size)
        except OSError as err:
            self._fail(f"{self.label} inacessível: {err}")
            return None
        if signature != self._signature:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    value = self.parser(yaml.safe_load(fh))
            except Exception as err:
                self._signature = signature
                self._fail(f"{self.label} inválido: {err}")
                return None
            self._signature, self._value, self._error = signature, value, None
        return self._value

    def _fail(self, message: str) -> None:
        if message != self._error:
            logger.error("%s", message)
        self._value, self._error = None, message
