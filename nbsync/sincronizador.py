"""Aplica o modelo extraído da documentação no NetBox, na ordem de dependência dos objetos."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from . import mapeamento as mp
from .extrator import Modelo, slugify
from .netbox import ClienteNetBox

log = logging.getLogger("nbsync")


@dataclass
class Opcoes:
    site_slug: str = "ifro-pvh-zona-norte"
    site_nome: str = "IFRO Campus Porto Velho Zona Norte"
    status_dispositivos: str = "active"
    incluir_vms_planejadas: bool = False
    etapas: tuple[str, ...] = ("base", "dispositivos", "interfaces", "cabos", "ipam", "vms")


class Sincronizador:
    def __init__(self, cliente: ClienteNetBox, modelo: Modelo, opcoes: Opcoes):
        self.c = cliente
        self.m = modelo
        self.o = opcoes
        self.tag_ids: list[int] = []
        self.site = None
        self._cache: dict[tuple, object] = {}
        self._disp: dict[str, object] = {}
        self._ifs: dict[tuple[str, str], object] = {}
        self._vlans: dict[int, object] = {}
        self._tenants: dict[str, object] = {}

    # ------------------------------------------------------------------ util
    def _g(self, caminho, chaves, dados, rotulo, atualizar=True, cache=None):
        if cache and cache in self._cache:
            return self._cache[cache]
        if "tags" not in dados and caminho != "extras.tags":
            dados = {**dados, "tags": self.tag_ids}
        obj = self.c.garantir(caminho, chaves, dados, rotulo, atualizar)
        if cache:
            self._cache[cache] = obj
        return obj

    @staticmethod
    def _id(obj):
        return getattr(obj, "id", None)

    # ------------------------------------------------------------------ execução
    def executar(self) -> None:
        log.info("== Base (tag, site, locais, fabricantes, funções, tenants)")
        self._base()
        if self.site is None:
            log.error("Site '%s' indisponível; abortando.", self.o.site_slug)
            return
        if "ipam" in self.o.etapas or "interfaces" in self.o.etapas:
            log.info("== VLANs")
            self._vlans_netbox()
        if "dispositivos" in self.o.etapas:
            log.info("== Dispositivos")
            self._dispositivos()
        if "interfaces" in self.o.etapas:
            log.info("== Interfaces")
            self._interfaces()
        if "cabos" in self.o.etapas:
            log.info("== Cabos")
            self._cabos()
        if "ipam" in self.o.etapas:
            log.info("== Prefixos e IPs")
            self._ipam()
        if "vms" in self.o.etapas and self.o.incluir_vms_planejadas:
            log.info("== VMs planejadas (status 'planned')")
            self._vms()

    # ------------------------------------------------------------------ etapas
    def _base(self) -> None:
        tag = self._g("extras.tags", [{"slug": mp.TAG["slug"]}], dict(mp.TAG), mp.TAG["slug"])
        self.tag_ids = [tag.id] if tag is not None else []
        # O site já existe no NetBox do LabZero: só é criado se faltar, e nunca é alterado.
        self.site = self._g("dcim.sites", [{"slug": self.o.site_slug}],
                            {"name": self.o.site_nome, "slug": self.o.site_slug, "status": "active"},
                            self.o.site_slug, atualizar=False)
        for t in self.m.tenants:
            self._tenants[t.slug] = self._g("tenancy.tenants", [{"slug": t.slug}, {"name__ie": t.nome}],
                                            {"name": t.nome, "slug": t.slug, "description": t.descricao[:200]},
                                            t.nome)

    def _local(self, local_doc: str):
        regra = mp.LOCAIS.get(local_doc, mp.LOCAIS[mp.LOCAL_PADRAO])
        sid = self._id(self.site)
        loc = self._g("dcim.locations", [{"site_id": sid, "slug": slugify(regra["local"])}],
                      {"name": regra["local"], "slug": slugify(regra["local"]), "site": sid, "status": "active"},
                      regra["local"], cache=("loc", regra["local"]))
        rack = None
        if regra["rack"]:
            rack = self._g("dcim.racks", [{"site_id": sid, "name": regra["rack"]}],
                           {"name": regra["rack"], "site": sid, "location": self._id(loc), "status": "active"},
                           regra["rack"], cache=("rack", regra["rack"]))
        return loc, rack

    def _fabricante(self, nome: str):
        return self._g("dcim.manufacturers", [{"slug": slugify(nome)}, {"name__ie": nome}],
                       {"name": nome, "slug": slugify(nome)}, nome, atualizar=False, cache=("fab", nome))

    def _tipo(self, fabricante: str, modelo: str):
        fab = self._fabricante(fabricante)
        slug = slugify(f"{fabricante}-{modelo}")
        return self._g("dcim.device_types",
                       [{"manufacturer_id": self._id(fab), "model__ie": modelo}, {"slug": slug}],
                       {"manufacturer": self._id(fab), "model": modelo, "slug": slug},
                       f"{fabricante} {modelo}", atualizar=False, cache=("tipo", fabricante, modelo))

    def _funcao(self, chave: str):
        nome, slug, cor = mp.FUNCOES[chave]
        return self._g("dcim.device_roles", [{"slug": slug}, {"name__ie": nome}],
                       {"name": nome, "slug": slug, "color": cor, "vm_role": chave == "vm"},
                       nome, atualizar=False, cache=("funcao", chave))

    def _plataforma(self, nome: str | None):
        if not nome:
            return None
        return self._g("dcim.platforms", [{"slug": slugify(nome)}, {"name__ie": nome}],
                       {"name": nome, "slug": slugify(nome)}, nome, atualizar=False, cache=("plat", nome))

    def _cluster(self):
        sid = self._id(self.site)
        tipo = self._g("virtualization.cluster_types", [{"slug": slugify(mp.CLUSTER_TIPO)}],
                       {"name": mp.CLUSTER_TIPO, "slug": slugify(mp.CLUSTER_TIPO)}, mp.CLUSTER_TIPO,
                       atualizar=False, cache=("ctipo",))
        return self._g("virtualization.clusters", [{"name": mp.CLUSTER_NOME}],
                       {"name": mp.CLUSTER_NOME, "type": self._id(tipo), "status": "active",
                        "scope_type": "dcim.site", "scope_id": sid},
                       mp.CLUSTER_NOME, cache=("cluster",))

    def _dispositivos(self) -> None:
        sid = self._id(self.site)
        for d in self.m.dispositivos:
            loc, rack = self._local(d.local_doc)
            dados = {
                "name": d.nome, "site": sid, "location": self._id(loc), "rack": self._id(rack),
                "device_type": self._id(self._tipo(d.fabricante, d.modelo)),
                "role": self._id(self._funcao(d.funcao)),
                "platform": self._id(self._plataforma(d.plataforma)),
                "status": self.o.status_dispositivos,
                "description": d.descricao[:200],
                "comments": f"{d.comentarios}\n\n_Fonte: documentacao_datacenter/{d.origem}_".strip(),
                "cluster": self._id(self._cluster()) if d.no_cluster else None,
            }
            self._disp[d.nome] = self._g("dcim.devices", [{"site_id": sid, "name": d.nome}], dados, d.nome)

    def _vlans_netbox(self) -> None:
        sid = self._id(self.site)
        for v in self.m.vlans:
            self._vlans[v.vid] = self._g(
                "ipam.vlans", [{"site_id": sid, "vid": v.vid}],
                {"vid": v.vid, "name": v.nome, "site": sid, "status": v.status, "description": v.descricao,
                 "tenant": self._id(self._tenants.get(v.tenant)) if v.tenant else None,
                 "comments": f"{v.comentarios.strip()}\n\n_Fonte: documentacao_datacenter/{v.origem}_"},
                f"VLAN {v.vid} {v.nome}")

    def _interfaces(self) -> None:
        # LAGs primeiro, para que as interfaces membro possam apontar para eles.
        ordenadas = sorted(self.m.interfaces, key=lambda i: i.tipo != "lag")
        for i in ordenadas:
            disp = self._disp.get(i.dispositivo)
            if disp is None:
                log.warning("  [PULAR]     interface %s %s: dispositivo não sincronizado", i.dispositivo, i.nome)
                continue
            lag = self._ifs.get((i.dispositivo, i.lag)) if i.lag else None
            untagged = self._vlans.get(i.vlan_untagged) if i.vlan_untagged else None
            tagged = [self._id(self._vlans[v]) for v in i.vlans_tagged if v in self._vlans]
            dados = {
                "device": self._id(disp), "name": i.nome, "type": i.tipo, "speed": i.velocidade,
                "description": i.descricao, "mgmt_only": i.mgmt_only, "lag": self._id(lag),
                "mode": i.modo,
                "untagged_vlan": self._id(untagged) if i.modo == "access" else None,
                "tagged_vlans": tagged if i.modo == "tagged" else None,
            }
            self._ifs[(i.dispositivo, i.nome)] = self._g(
                "dcim.interfaces", [{"device_id": self._id(disp), "name": i.nome}], dados,
                f"{i.dispositivo} {i.nome}")

    def _cabos(self) -> None:
        for cb in self.m.cabos:
            a = self._ifs.get((cb.a_dispositivo, cb.a_interface))
            b = self._ifs.get((cb.b_dispositivo, cb.b_interface))
            if a is None or b is None:
                log.warning("  [PULAR]     cabo %s %s <-> %s %s: interface não sincronizada",
                            cb.a_dispositivo, cb.a_interface, cb.b_dispositivo, cb.b_interface)
                continue
            self.c.garantir_cabo(a, b, f"{cb.a_dispositivo} {cb.a_interface} <-> {cb.b_dispositivo} {cb.b_interface}",
                                 self.tag_ids, cb.descricao)

    def _ipam(self) -> None:
        sid = self._id(self.site)
        for p in self.m.prefixos:
            self._g("ipam.prefixes", [{"prefix": p.prefixo, "vrf_id": "null"}],
                    {"prefix": p.prefixo, "status": p.status, "description": p.descricao,
                     "scope_type": "dcim.site", "scope_id": sid,
                     "vlan": self._id(self._vlans.get(p.vid)) if p.vid else None,
                     "tenant": self._id(self._tenants.get(p.tenant)) if p.tenant else None},
                    p.prefixo)
        for ip in self.m.ips:
            self._g("ipam.ip_addresses", [{"address": ip.endereco, "vrf_id": "null"}],
                    {"address": ip.endereco, "status": "active", "description": ip.descricao,
                     "tenant": self._id(self._tenants.get(ip.tenant)) if ip.tenant else None},
                    ip.endereco)

    def _vms(self) -> None:
        cluster = self._cluster()
        funcao = self._funcao("vm")
        for vm in self.m.vms_planejadas:
            self._g("virtualization.virtual_machines",
                    [{"cluster_id": self._id(cluster), "name": vm.nome}],
                    {"name": vm.nome, "cluster": self._id(cluster), "status": "planned",
                     "role": self._id(funcao), "site": self._id(self.site),
                     "tenant": self._id(self._tenants.get(vm.tenant)) if vm.tenant else None,
                     "description": vm.funcao_texto[:200],
                     "comments": f"VMID planejado: {vm.vmid or 'a definir'}\n\n"
                                 f"_Fonte: documentacao_datacenter/{vm.origem} (exemplo de planejamento)_"},
                    vm.nome)
