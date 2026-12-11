"""Acesso idempotente ao NetBox: buscar antes de criar, só atualizar o que mudou, nunca apagar.

Em modo dry-run nada é gravado: as criações devolvem um registro provisório com id negativo,
para que as etapas seguintes (ex.: interfaces de um dispositivo novo) também sejam simuladas.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

log = logging.getLogger("nbsync")


class RegistroSimulado:
    """Registro que existiria se a criação tivesse sido feita (usado só em dry-run)."""

    def __init__(self, id_: int, dados: dict):
        self.id = id_
        self.cable = None
        for k, v in dados.items():
            setattr(self, k, v)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<simulado {self.id}>"


def _id_de(valor: Any) -> Any:
    """Normaliza um valor lido do pynetbox para comparar com o que seria enviado."""
    if valor is None or isinstance(valor, (str, int, float, bool)):
        return valor
    if isinstance(valor, (list, tuple)):
        return sorted((_id_de(v) for v in valor), key=lambda x: (str(type(x)), x))
    if isinstance(valor, dict):
        if "id" in valor:
            return valor["id"]
        if "value" in valor:
            return valor["value"]
        return valor
    for atributo in ("id", "value"):
        v = getattr(valor, atributo, None)
        if v is not None:
            return v
    return valor


class ClienteNetBox:
    def __init__(self, api: Any | None, dry_run: bool = True):
        """api: instância pynetbox.api, ou None para o modo offline (tudo é tratado como novo)."""
        self.api = api
        self.dry_run = dry_run or api is None
        self.contagem: Counter[str] = Counter()
        self.erros: list[str] = []
        self._proximo_id = -1

    # ------------------------------------------------------------------ internos
    def _endpoint(self, caminho: str):
        app, ep = caminho.split(".")
        return getattr(getattr(self.api, app), ep)

    def _simulado(self, dados: dict) -> RegistroSimulado:
        r = RegistroSimulado(self._proximo_id, dados)
        self._proximo_id -= 1
        return r

    @staticmethod
    def _depende_de_simulado(chave: dict) -> bool:
        return any(isinstance(v, int) and v < 0 for v in chave.values())

    def buscar(self, caminho: str, chave: dict) -> Any | None:
        if self.api is None or self._depende_de_simulado(chave):
            return None
        resultados = list(self._endpoint(caminho).filter(**chave))
        if len(resultados) > 1:
            log.warning("  [AVISO] %s %s retornou %d objetos; usando o primeiro (id %s)",
                        caminho, chave, len(resultados), resultados[0].id)
        return resultados[0] if resultados else None

    # ------------------------------------------------------------------ API
    def garantir(self, caminho: str, chaves: list[dict], dados: dict, rotulo: str,
                 atualizar: bool = True, somente_criar: dict | None = None) -> Any | None:
        """Busca o objeto pelas chaves (na ordem); cria se não existir; atualiza campos diferentes.

        - Campos com valor None em `dados` são ignorados (não apagam o que já existe).
        - `tags` é somado às tags existentes, nunca substituído.
        - `somente_criar`: campos usados só na criação (não sobrescrevem um objeto existente).
        """
        dados = {k: v for k, v in dados.items() if v is not None}
        extras = {k: v for k, v in (somente_criar or {}).items() if v is not None}
        existente = None
        try:
            for chave in chaves:
                existente = self.buscar(caminho, chave)
                if existente is not None:
                    break
        except Exception as e:  # noqa: BLE001 - erro de rede/permissão deve aparecer, não parar tudo
            return self._erro("buscar", caminho, rotulo, e)

        if existente is None:
            self.contagem[f"criar {caminho}"] += 1
            log.info("  [CRIAR]     %-34s %s", caminho, rotulo)
            if self.dry_run:
                return self._simulado({**extras, **dados})
            try:
                return self._endpoint(caminho).create({**extras, **dados})
            except Exception as e:  # noqa: BLE001
                return self._erro("criar", caminho, rotulo, e)

        if not atualizar:
            self.contagem[f"ok {caminho}"] += 1
            log.debug("  [OK]        %-34s %s", caminho, rotulo)
            return existente

        mudancas = {}
        for campo, desejado in dados.items():
            atual = _id_de(getattr(existente, campo, None))
            if campo == "tags":
                atuais = set(atual or [])
                if not set(desejado) <= atuais:
                    mudancas[campo] = sorted(atuais | set(desejado))
                continue
            alvo = _id_de(desejado)
            if (atual or None) != (alvo or None):
                mudancas[campo] = desejado
        if not mudancas:
            self.contagem[f"ok {caminho}"] += 1
            log.debug("  [OK]        %-34s %s", caminho, rotulo)
            return existente

        self.contagem[f"atualizar {caminho}"] += 1
        log.info("  [ATUALIZAR] %-34s %s: %s", caminho, rotulo, ", ".join(sorted(mudancas)))
        if self.dry_run:
            return existente
        try:
            existente.update(mudancas)
        except Exception as e:  # noqa: BLE001
            return self._erro("atualizar", caminho, rotulo, e)
        return existente

    def atualizar_campos(self, caminho: str, objeto: Any, mudancas: dict, rotulo: str) -> Any:
        """Atualiza campos de um objeto já encontrado (sem nova busca). Respeita o dry-run."""
        mudancas = {k: v for k, v in mudancas.items()
                    if _id_de(getattr(objeto, k, None)) != _id_de(v)}
        if not mudancas:
            self.contagem[f"ok {caminho}"] += 1
            return objeto
        self.contagem[f"atualizar {caminho}"] += 1
        log.info("  [ATUALIZAR] %-34s %s: %s", caminho, rotulo, ", ".join(sorted(mudancas)))
        if self.dry_run or getattr(objeto, "id", 0) < 0:
            for k, v in mudancas.items():
                setattr(objeto, k, v)
            return objeto
        try:
            objeto.update(mudancas)
        except Exception as e:  # noqa: BLE001
            return self._erro("atualizar", caminho, rotulo, e)
        return objeto

    def garantir_cabo(self, a: Any, b: Any, rotulo: str, tags: list[int], descricao: str) -> None:
        """Cria um cabo entre duas interfaces se nenhuma delas já tiver cabo."""
        if a is None or b is None:
            return
        cabo_a, cabo_b = getattr(a, "cable", None), getattr(b, "cable", None)
        if cabo_a or cabo_b:
            if cabo_a and cabo_b and _id_de(cabo_a) == _id_de(cabo_b):
                self.contagem["ok dcim.cables"] += 1
                log.debug("  [OK]        %-34s %s", "dcim.cables", rotulo)
            else:
                self.contagem["conflito dcim.cables"] += 1
                log.warning("  [CONFLITO]  %-34s %s: já existe outro cabo em uma das pontas; não alterado",
                            "dcim.cables", rotulo)
            return
        self.contagem["criar dcim.cables"] += 1
        log.info("  [CRIAR]     %-34s %s", "dcim.cables", rotulo)
        if self.dry_run or a.id < 0 or b.id < 0:
            a.cable = b.cable = self._simulado({})
            return
        try:
            cabo = self._endpoint("dcim.cables").create({
                "a_terminations": [{"object_type": "dcim.interface", "object_id": a.id}],
                "b_terminations": [{"object_type": "dcim.interface", "object_id": b.id}],
                "status": "connected", "description": descricao[:200], "tags": tags,
            })
            a.cable = b.cable = cabo
        except Exception as e:  # noqa: BLE001
            self._erro("criar", "dcim.cables", rotulo, e)

    def _erro(self, acao: str, caminho: str, rotulo: str, e: Exception) -> None:
        msg = f"{acao} {caminho} '{rotulo}': {getattr(e, 'error', e)}"
        self.erros.append(msg)
        self.contagem[f"erro {caminho}"] += 1
        log.error("  [ERRO]      %s", msg)
        return None
