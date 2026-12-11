"""Um NetBox de mentira, em memória, que imita o pedaço do pynetbox usado pelo nbsync/nbcoleta.

Serve para testar a gravação (criar, atualizar, idempotência) sem um NetBox de verdade.
Só implementa os filtros que o código usa.
"""

from __future__ import annotations

from types import SimpleNamespace


class RegistroFalso:
    def __init__(self, banco: NetBoxFalso, caminho: str, id_: int, dados: dict):
        self._banco = banco
        self._caminho = caminho
        self.id = id_
        self.cable = None
        self.tags = []
        for k, v in dados.items():
            setattr(self, k, v)

    def update(self, dados: dict) -> bool:
        self._banco.atualizacoes.append((self._caminho, self.id, dict(dados)))
        for k, v in dados.items():
            setattr(self, k, v)
        return True

    def __repr__(self) -> str:  # pragma: no cover
        return f"<{self._caminho} {self.id} {getattr(self, 'name', getattr(self, 'address', ''))}>"


class EndpointFalso:
    def __init__(self, banco: NetBoxFalso, caminho: str):
        self.banco = banco
        self.caminho = caminho
        self.registros: list[RegistroFalso] = []

    def _casa(self, r: RegistroFalso, k: str, v) -> bool:
        if k == "name__ie":
            return str(getattr(r, "name", "")).lower() == str(v).lower()
        if k == "model__ie":
            return str(getattr(r, "model", "")).lower() == str(v).lower()
        if k == "vrf_id":
            return v == "null" and getattr(r, "vrf", None) is None
        if k == "address":
            return str(getattr(r, "address", "")).split("/")[0] == str(v).split("/")[0]
        if k == "interface_id":
            return getattr(r, "assigned_object_type", None) == "dcim.interface" and r.assigned_object_id == v
        if k == "vminterface_id":
            return getattr(r, "assigned_object_type", None) == "virtualization.vminterface" and r.assigned_object_id == v
        if k == "tag":
            tag = next((t for t in self.banco.endpoint("extras.tags").registros if t.slug == v), None)
            return tag is not None and tag.id in (r.tags or [])
        if k == "site" and isinstance(v, str):
            site = next((s for s in self.banco.endpoint("dcim.sites").registros if s.slug == v), None)
            return site is not None and getattr(r, "site", None) == site.id
        if k.endswith("_id") and k != "id":
            return getattr(r, k[:-3], None) == v
        return getattr(r, k, None) == v

    def filter(self, **filtro):
        return [r for r in self.registros if all(self._casa(r, k, v) for k, v in filtro.items())]

    def all(self):
        return list(self.registros)

    def create(self, dados: dict) -> RegistroFalso:
        self.banco.criacoes.append((self.caminho, dict(dados)))
        self.banco._seq += 1
        r = RegistroFalso(self.banco, self.caminho, self.banco._seq, dados)
        if self.caminho == "dcim.cables":
            for lado in ("a_terminations", "b_terminations"):
                for t in dados[lado]:
                    iface = self.banco.obter("dcim.interfaces", t["object_id"])
                    iface.cable = r.id
        self.registros.append(r)
        return r


class NetBoxFalso:
    def __init__(self):
        self._seq = 0
        self._endpoints: dict[str, EndpointFalso] = {}
        self.criacoes: list[tuple[str, dict]] = []
        self.atualizacoes: list[tuple[str, int, dict]] = []

    def endpoint(self, caminho: str) -> EndpointFalso:
        if caminho not in self._endpoints:
            self._endpoints[caminho] = EndpointFalso(self, caminho)
        return self._endpoints[caminho]

    def obter(self, caminho: str, id_: int) -> RegistroFalso:
        return next(r for r in self.endpoint(caminho).registros if r.id == id_)

    def __getattr__(self, app: str):
        if app.startswith("_"):
            raise AttributeError(app)
        return _App(self, app)

    def semear(self, caminho: str, **dados) -> RegistroFalso:
        """Cadastra algo 'que já existia' no NetBox (não conta como criação)."""
        self._seq += 1
        r = RegistroFalso(self, caminho, self._seq, dados)
        self.endpoint(caminho).registros.append(r)
        return r

    def zerar_historico(self) -> None:
        self.criacoes.clear()
        self.atualizacoes.clear()


class _App(SimpleNamespace):
    def __init__(self, banco: NetBoxFalso, app: str):
        super().__init__()
        self._banco = banco
        self._app = app

    def __getattr__(self, ep: str):
        return self._banco.endpoint(f"{self._app}.{ep}")
