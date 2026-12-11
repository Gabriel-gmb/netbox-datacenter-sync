"""Grava a coleta no NetBox, reaproveitando o cliente idempotente do nbsync (dry-run, nunca apaga).

Regras principais:
- Dispositivos NÃO são criados: o inventário vem do NetBox. Equipamento coletado que não existe no
  NetBox aparece no relatório.
- Interfaces existentes são casadas pelo nome (com a equivalência de nomes de nomes.chave() e do
  alvos.toml). Portas físicas que não existem no NetBox só são criadas com --criar-interfaces;
  interfaces lógicas (Vlanif, bridge, VLAN, bond do Proxmox...) são criadas sempre.
- Descrição de interface só é preenchida quando está vazia no NetBox (a da documentação é mantida).
- VLANs que já existem não são renomeadas. VLANs novas são criadas no site.
- IP já ligado a outra interface não é movido: vira conflito no relatório.
- Cabos só são criados quando as duas pontas existem e nenhuma tem cabo; se o LLDP discorda de um
  cabo já cadastrado, aparece como divergência e nada é alterado.
- Tudo o que é criado ou alterado recebe a tag `coleta-equipamentos`.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from nbsync.netbox import ClienteNetBox, _id_de

from .coletores.proxmox import STATUS_VM
from .inventario import Alvo
from .modelo import Coleta, DispositivoColetado, InterfaceColetada
from .nomes import chave, nome_curto_host

log = logging.getLogger("nbcoleta")

TAG = {"name": "coleta-equipamentos", "slug": "coleta-equipamentos", "color": "8bc34a",
       "description": "Objeto criado ou atualizado pela coleta direta nos equipamentos (nbcoleta)"}
FUNCAO_VM = {"name": "Máquina Virtual", "slug": "maquina-virtual", "color": "9e9e9e", "vm_role": True}
ETAPAS = ("dispositivos", "vlans", "interfaces", "ips", "cabos", "vms")


@dataclass
class OpcoesAplicacao:
    site_slug: str = "ifro-pvh-zona-norte"
    cluster_nome: str = "gtec-cluster-producao"
    criar_interfaces: bool = False
    renomear_interfaces: bool = False
    vlans_ignoradas: frozenset[int] = frozenset({1})  # VLAN 1 (padrão de fábrica) não é cadastrada
    etapas: tuple[str, ...] = ETAPAS


@dataclass
class Achados:
    """O que precisa de olho humano. Vai para o relatório."""
    nao_cadastrados: list[str] = field(default_factory=list)
    interfaces_faltando: list[str] = field(default_factory=list)
    nomes_diferentes: list[str] = field(default_factory=list)
    lldp_nao_resolvido: list[str] = field(default_factory=list)
    divergencias: list[str] = field(default_factory=list)
    conflitos_ip: list[str] = field(default_factory=list)
    vms_nao_vistas: list[str] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)


class Aplicador:
    def __init__(self, cliente: ClienteNetBox, coleta: Coleta, alvos: dict[str, Alvo], opcoes: OpcoesAplicacao):
        self.c = cliente
        self.coleta = coleta
        self.alvos = {k.lower(): v for k, v in alvos.items()}
        self.o = opcoes
        self.achados = Achados()
        self.tag_ids: list[int] = []
        self.site = None
        self._devs: dict[str, Any] = {}                       # nome em minúsculas -> device
        self._ifs: dict[tuple[str, str], Any] = {}            # (device, nome real) -> interface
        self._ifs_nb: dict[int, dict[str, Any]] = {}          # device.id -> {chave(nome NetBox): interface}
        self._vlans: dict[int, Any] = {}
        self._cabos_vistos: set[frozenset] = set()

    # ------------------------------------------------------------------ util
    @staticmethod
    def _id(obj) -> int | None:
        return getattr(obj, "id", None)

    def _tags(self, obj) -> list[int]:
        atuais = _id_de(getattr(obj, "tags", None)) or []
        return sorted(set(atuais) | set(self.tag_ids))

    def _listar(self, caminho: str, **filtro) -> list:
        if self.c.api is None or any(isinstance(v, int) and v < 0 for v in filtro.values()):
            return []
        try:
            return list(self.c._endpoint(caminho).filter(**filtro))
        except Exception as e:  # noqa: BLE001
            self.c._erro("listar", caminho, str(filtro), e)
            return []

    def _buscar(self, caminho: str, chave_busca: dict):
        try:
            return self.c.buscar(caminho, chave_busca)
        except Exception as e:  # noqa: BLE001
            self.c._erro("buscar", caminho, str(chave_busca), e)
            return None

    # ------------------------------------------------------------------ execução
    def executar(self) -> None:
        tag = self.c.garantir("extras.tags", [{"slug": TAG["slug"]}], dict(TAG), TAG["slug"])
        self.tag_ids = [tag.id] if tag is not None else []
        self.site = self._buscar("dcim.sites", {"slug": self.o.site_slug})
        if self.site is None:
            if self.c.api is not None:
                log.error("Site '%s' não existe no NetBox; nada a fazer.", self.o.site_slug)
                self.c.erros.append(f"site {self.o.site_slug} não encontrado")
                return
            self.site = self.c._simulado({"slug": self.o.site_slug})

        log.info("== Dispositivos, VLANs, interfaces e IPs")
        for d in self.coleta.dispositivos:
            self._dispositivo(d)
        if "cabos" in self.o.etapas:
            log.info("== Cabos (LLDP)")
            for d in self.coleta.dispositivos:
                self._cabos(d)
        if "vms" in self.o.etapas and self.coleta.vms:
            log.info("== Máquinas virtuais (Proxmox)")
            self._vms()

    # ------------------------------------------------------------------ dispositivos
    def _dispositivo_por_nome(self, nome: str):
        k = nome.lower()
        if k in self._devs:
            return self._devs[k]
        sid = self._id(self.site)
        dev = self._buscar("dcim.devices", {"site_id": sid, "name": nome})
        if dev is None:
            dev = self._buscar("dcim.devices", {"site_id": sid, "name__ie": nome})
        if dev is None and nome_curto_host(nome) != nome:
            dev = self._buscar("dcim.devices", {"site_id": sid, "name__ie": nome_curto_host(nome)})
        self._devs[k] = dev
        return dev

    def _dispositivo(self, d: DispositivoColetado) -> None:
        if d.erros and not d.interfaces:
            self.achados.avisos.append(f"{d.nome}: coleta falhou ({d.erros[0]}); nada alterado")
            return
        dev = self._dispositivo_por_nome(d.nome)
        if dev is None:
            if self.c.api is not None:
                self.achados.nao_cadastrados.append(
                    f"{d.nome} ({d.tipo}, hostname {d.hostname or '?'}): não existe no NetBox; não foi criado")
                return
            dev = self.c._simulado({"name": d.nome})
            self._devs[d.nome.lower()] = dev
        if d.hostname and nome_curto_host(d.hostname).lower() != d.nome.lower():
            self.achados.avisos.append(f"{d.nome}: o equipamento se identifica como '{d.hostname}'")

        if "dispositivos" in self.o.etapas:
            mudancas = {"tags": self._tags(dev)}
            if d.serial:
                mudancas["serial"] = d.serial[:50]
            self.c.atualizar_campos("dcim.devices", dev, mudancas, d.nome)

        if "vlans" in self.o.etapas:
            for v in d.vlans:
                self._vlan(v.vid, v.nome)

        if "interfaces" in self.o.etapas:
            self._interfaces(d, dev)
        else:  # outras etapas ainda precisam achar as interfaces existentes
            for i in d.interfaces:
                existente = self._casar_interface(d.nome, dev, i.nome)
                if existente is not None:
                    self._ifs[(d.nome.lower(), i.nome)] = existente

        if "ips" in self.o.etapas:
            ips_criados = []
            for ip in d.ips:
                iface = self._ifs.get((d.nome.lower(), ip.interface))
                if iface is None:
                    self.achados.avisos.append(f"{d.nome}: IP {ip.endereco} em {ip.interface}, interface fora do NetBox")
                    continue
                obj = self._ip(ip.endereco, iface, "dcim.interface", f"{d.nome} {ip.interface}")
                if obj is not None:
                    ips_criados.append((ip.endereco, obj))
            self._ip_primario("dcim.devices", dev, d.nome, ips_criados, d.ip_gerencia)

    def _vlan(self, vid: int, nome: str = ""):
        if vid in self._vlans:
            return self._vlans[vid]
        if not 1 <= vid <= 4094 or vid in self.o.vlans_ignoradas:
            return None
        sid = self._id(self.site)
        obj = None
        if "vlans" in self.o.etapas:
            obj = self.c.garantir("ipam.vlans", [{"site_id": sid, "vid": vid}],
                                  {"vid": vid, "name": (nome or f"VLAN{vid:04d}")[:64], "site": sid,
                                   "status": "active", "tags": self.tag_ids},
                                  f"VLAN {vid} {nome}", atualizar=False)
        else:
            obj = self._buscar("ipam.vlans", {"site_id": sid, "vid": vid})
        self._vlans[vid] = obj
        return obj

    # ------------------------------------------------------------------ interfaces
    def _interfaces_netbox(self, dev) -> dict[str, Any]:
        did = self._id(dev)
        if did not in self._ifs_nb:
            self._ifs_nb[did] = {chave(i.name): i for i in self._listar("dcim.interfaces", device_id=did)}
        return self._ifs_nb[did]

    def _casar_interface(self, nome_dev: str, dev, nome_real: str):
        alvo = self.alvos.get(nome_dev.lower())
        nome_nb = alvo.interfaces.get(nome_real) if alvo else None
        existentes = self._interfaces_netbox(dev)
        return existentes.get(chave(nome_nb or nome_real))

    def _dados_vlan(self, i: InterfaceColetada) -> dict:
        if not i.modo:
            return {}
        dados: dict = {"mode": i.modo}
        if i.vlan_untagged:
            vlan = self._vlan(i.vlan_untagged)
            if vlan is not None:
                dados["untagged_vlan"] = self._id(vlan)
        if i.modo == "tagged":
            ids = [self._id(self._vlan(v)) for v in i.vlans_tagged]
            dados["tagged_vlans"] = sorted(x for x in ids if x is not None)
        return dados

    def _interfaces(self, d: DispositivoColetado, dev) -> None:
        did = self._id(dev)
        existentes = self._interfaces_netbox(dev)
        ordenadas = sorted(d.interfaces, key=lambda i: i.tipo != "lag")  # LAGs antes dos membros
        for i in ordenadas:
            rotulo = f"{d.nome} {i.nome}"
            ex = self._casar_interface(d.nome, dev, i.nome)
            lag = self._ifs.get((d.nome.lower(), i.lag)) if i.lag else None
            dados = {
                "enabled": i.habilitada, "mtu": i.mtu,
                "speed": i.velocidade_kbps if not i.virtual else None,
                "lag": self._id(lag), **self._dados_vlan(i),
            }
            dados = {k: v for k, v in dados.items() if v is not None}
            if ex is not None:
                if ex.name != i.nome:
                    if self.o.renomear_interfaces:
                        dados["name"] = i.nome
                    else:
                        self.achados.nomes_diferentes.append(f"{d.nome}: '{i.nome}' no equipamento = '{ex.name}' no NetBox")
                if i.descricao and not getattr(ex, "description", ""):
                    dados["description"] = i.descricao[:200]
                if i.tipo == "lag" and getattr(getattr(ex, "type", None), "value", getattr(ex, "type", None)) != "lag":
                    dados["type"] = "lag"
                dados["tags"] = self._tags(ex)
                obj = self.c.atualizar_campos("dcim.interfaces", ex, dados, rotulo)
            elif i.virtual or i.tipo == "lag" or self.o.criar_interfaces:
                obj = self.c.garantir("dcim.interfaces", [{"device_id": did, "name": i.nome}],
                                      {"device": did, "name": i.nome, "type": i.tipo or "other",
                                       "tags": self.tag_ids, **dados},
                                      rotulo, somente_criar={"description": i.descricao[:200] or None})
                if obj is not None:
                    existentes[chave(i.nome)] = obj
            else:
                self.achados.interfaces_faltando.append(
                    f"{d.nome}: {i.nome} ({i.tipo}){' - ' + i.descricao if i.descricao else ''}")
                continue
            if obj is not None:
                self._ifs[(d.nome.lower(), i.nome)] = obj
                if i.mac:
                    self._mac(obj, "dcim.interface", "interface_id", i.mac, rotulo)

    def _mac(self, iface, tipo_obj: str, filtro: str, mac: str, rotulo: str) -> None:
        obj = self.c.garantir("dcim.mac_addresses", [{"mac_address": mac, filtro: self._id(iface)}],
                              {"mac_address": mac, "assigned_object_type": tipo_obj,
                               "assigned_object_id": self._id(iface), "tags": self.tag_ids},
                              f"{rotulo} {mac}", atualizar=False)
        if obj is not None and not getattr(iface, "primary_mac_address", None):
            caminho = "dcim.interfaces" if tipo_obj == "dcim.interface" else "virtualization.interfaces"
            self.c.atualizar_campos(caminho, iface, {"primary_mac_address": self._id(obj)}, rotulo)

    # ------------------------------------------------------------------ IPs
    def _ip(self, endereco: str, iface, tipo_obj: str, rotulo: str):
        host = endereco.split("/")[0]
        existente = self._buscar("ipam.ip_addresses", {"address": host, "vrf_id": "null"})
        if existente is None:
            return self.c.garantir("ipam.ip_addresses", [{"address": endereco, "vrf_id": "null"}],
                                   {"address": endereco, "status": "active", "assigned_object_type": tipo_obj,
                                    "assigned_object_id": self._id(iface), "tags": self.tag_ids,
                                    "description": f"Coletado de {rotulo}"[:200]},
                                   endereco)
        if str(getattr(existente, "address", endereco)) != endereco:
            self.achados.divergencias.append(
                f"IP {host}: máscara no NetBox {existente.address}, no equipamento {endereco} ({rotulo})")
        atual = getattr(existente, "assigned_object_id", None)
        tipo_atual = getattr(existente, "assigned_object_type", None)
        if atual is None:
            return self.c.atualizar_campos("ipam.ip_addresses", existente,
                                           {"assigned_object_type": tipo_obj, "assigned_object_id": self._id(iface),
                                            "tags": self._tags(existente)}, endereco)
        if atual == self._id(iface) and (tipo_atual in (None, tipo_obj)):
            return self.c.atualizar_campos("ipam.ip_addresses", existente, {"tags": self._tags(existente)}, endereco)
        self.c.contagem["conflito ipam.ip_addresses"] += 1
        destino = getattr(existente, "assigned_object", None)
        self.achados.conflitos_ip.append(
            f"{endereco}: no equipamento está em {rotulo}; no NetBox já está ligado a "
            f"{getattr(destino, 'display', None) or getattr(destino, 'name', None) or f'objeto {atual}'} (não alterado)")
        return None

    def _ip_primario(self, caminho: str, obj, rotulo: str, ips: list[tuple[str, Any]], preferido: str | None):
        if obj is None or getattr(obj, "primary_ip4", None) or not ips:
            return
        v4 = [(e, o) for e, o in ips if ipaddress.ip_interface(e).version == 4]
        escolhido = next((o for e, o in v4 if preferido and e.split("/")[0] == preferido), None)
        if escolhido is None and caminho == "virtualization.virtual_machines" and v4:
            escolhido = v4[0][1]
        if escolhido is not None:
            self.c.atualizar_campos(caminho, obj, {"primary_ip4": self._id(escolhido)}, f"{rotulo} (IP primário)")

    # ------------------------------------------------------------------ cabos
    def _interface_remota(self, dev_remoto, nome_dev: str, *nomes: str):
        for n in nomes:
            if not n:
                continue
            obj = self._ifs.get((nome_dev.lower(), n)) or self._casar_interface(nome_dev, dev_remoto, n)
            if obj is not None:
                return obj
        return None

    def _cabos(self, d: DispositivoColetado) -> None:
        for v in d.vizinhos:
            rotulo = f"{d.nome} {v.interface_local} <-> {v.dispositivo_remoto} {v.interface_remota}"
            dev_a = self._devs.get(d.nome.lower())
            a = self._ifs.get((d.nome.lower(), v.interface_local))
            if dev_a is not None and a is None:
                a = self._casar_interface(d.nome, dev_a, v.interface_local)
            nome_b = nome_curto_host(v.dispositivo_remoto)
            dev_b = self._dispositivo_por_nome(nome_b)
            if a is None or dev_b is None:
                motivo = "porta local fora do NetBox" if a is None else "vizinho não cadastrado no NetBox"
                self.achados.lldp_nao_resolvido.append(f"{rotulo}: {motivo}")
                continue
            b = self._interface_remota(dev_b, dev_b.name if hasattr(dev_b, "name") else nome_b,
                                       v.interface_remota, v.descricao_porta_remota)
            if b is None:
                self.achados.lldp_nao_resolvido.append(f"{rotulo}: porta '{v.interface_remota}' não encontrada em {nome_b}")
                continue
            par = frozenset({self._id(a), self._id(b)})
            if par in self._cabos_vistos:
                continue
            self._cabos_vistos.add(par)
            antes = self.c.contagem["conflito dcim.cables"]
            self.c.garantir_cabo(a, b, rotulo, self.tag_ids, "Descoberto por LLDP (coleta-equipamentos)")
            if self.c.contagem["conflito dcim.cables"] > antes:
                self.achados.divergencias.append(f"Cabo: {rotulo}: o LLDP mostra esta ligação, mas uma das portas "
                                                 f"já tem outro cabo no NetBox (não alterado)")

    # ------------------------------------------------------------------ VMs
    def _vms(self) -> None:
        cluster = self._buscar("virtualization.clusters", {"name": self.o.cluster_nome})
        if cluster is None:
            if self.c.api is not None:
                self.achados.avisos.append(f"Cluster '{self.o.cluster_nome}' não existe no NetBox; VMs não gravadas "
                                           f"(ajuste NETBOX_CLUSTER)")
                return
            cluster = self.c._simulado({"name": self.o.cluster_nome})
        if self.coleta.cluster_proxmox and self.coleta.cluster_proxmox != self.o.cluster_nome:
            self.achados.avisos.append(f"O cluster se chama '{self.coleta.cluster_proxmox}' no Proxmox e "
                                       f"'{self.o.cluster_nome}' no NetBox")
        cid, sid = self._id(cluster), self._id(self.site)
        funcao = self.c.garantir("dcim.device_roles", [{"slug": FUNCAO_VM["slug"]}, {"name__ie": FUNCAO_VM["name"]}],
                                 dict(FUNCAO_VM), FUNCAO_VM["name"], atualizar=False)
        vistos: set[str] = set()
        for vm in self.coleta.vms:
            if vm.nome.lower() in vistos:
                self.achados.avisos.append(f"VM {vm.nome} (VMID {vm.vmid}): nome repetido no cluster; ignorada")
                continue
            vistos.add(vm.nome.lower())
            host = self._dispositivo_por_nome(vm.host) if vm.host else None
            dados = {"name": vm.nome, "cluster": cid, "site": sid, "device": self._id(host),
                     "status": STATUS_VM.get(vm.status, "active"),
                     "vcpus": vm.vcpus, "memory": vm.memoria_mb, "disk": vm.disco_mb, "serial": str(vm.vmid),
                     "tags": self.tag_ids}
            obj = self.c.garantir("virtualization.virtual_machines", [{"cluster_id": cid, "name": vm.nome}], dados,
                                  f"VM {vm.nome}",
                                  somente_criar={"role": self._id(funcao),
                                                 "comments": f"VMID {vm.vmid} ({vm.tipo}), coletado da API do Proxmox"})
            if obj is None:
                continue
            ifs = {}
            for i in vm.interfaces:
                rot = f"{vm.nome} {i.nome}"
                vmi = self.c.garantir("virtualization.interfaces",
                                      [{"virtual_machine_id": self._id(obj), "name": i.nome}],
                                      {"virtual_machine": self._id(obj), "name": i.nome, "enabled": i.habilitada,
                                       "mtu": i.mtu, "tags": self.tag_ids, **self._dados_vlan(i)},
                                      rot, somente_criar={"description": i.descricao[:200] or None})
                if vmi is None:
                    continue
                ifs[i.nome] = vmi
                if i.mac:
                    self._mac(vmi, "virtualization.vminterface", "vminterface_id", i.mac, rot)
            ips = []
            for ip in vm.ips:
                vmi = ifs.get(ip.interface)
                if vmi is not None:
                    o = self._ip(ip.endereco, vmi, "virtualization.vminterface", f"{vm.nome} {ip.interface}")
                    if o is not None:
                        ips.append((ip.endereco, o))
            self._ip_primario("virtualization.virtual_machines", obj, vm.nome, ips, None)

        for vm in self._listar("virtualization.virtual_machines", cluster_id=cid, tag=TAG["slug"]):
            if vm.name.lower() not in vistos:
                self.achados.vms_nao_vistas.append(f"{vm.name}: está no NetBox com a tag {TAG['slug']} mas não "
                                                   f"apareceu no Proxmox (apagada ou renomeada?). Nada foi alterado.")


# ---------------------------------------------------------------------------- relatório
def relatorio_markdown(coleta: Coleta, cliente: ClienteNetBox | None, achados: Achados | None, modo: str) -> str:
    def secao(titulo: str, itens: list[str]) -> list[str]:
        if not itens:
            return []
        return [f"## {titulo} ({len(itens)})", "", *[f"- {x}" for x in itens], ""]

    linhas = [
        "# Relatório da coleta nos equipamentos", "",
        f"- Data do relatório: {datetime.now():%d/%m/%Y %H:%M}",
        f"- Data da coleta: {coleta.data}",
        f"- Modo: {modo}", "",
        "## Equipamentos coletados", "",
        "| Equipamento | Tipo | Método | IP | Hostname | Modelo | Série | Versão | Interfaces | IPs | VLANs | LLDP | Erros |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for d in coleta.dispositivos:
        linhas.append(f"| {d.nome} | {d.tipo} | {d.metodo} | {d.ip_gerencia or '-'} | {d.hostname or '-'} | "
                      f"{d.modelo or '-'} | {d.serial or '-'} | {d.versao or '-'} | {len(d.interfaces)} | "
                      f"{len(d.ips)} | {len(d.vlans)} | {len(d.vizinhos)} | {len(d.erros)} |")
    linhas.append("")
    if coleta.vms:
        linhas += [f"VMs e contêineres no Proxmox: **{len(coleta.vms)}** "
                   f"(cluster `{coleta.cluster_proxmox or '?'}`).", ""]
    erros_coleta = [f"{d.nome}: {e}" for d in coleta.dispositivos for e in d.erros]
    linhas += secao("Erros de coleta", erros_coleta)
    linhas += secao("Avisos da coleta", coleta.avisos)
    if cliente is not None:
        linhas += ["## Operações no NetBox", "", *[f"- {k}: {v}" for k, v in sorted(cliente.contagem.items())], ""]
        linhas += secao("Erros do NetBox", cliente.erros)
    if achados is not None:
        linhas += secao("Equipamentos que não existem no NetBox", achados.nao_cadastrados)
        linhas += secao("Portas do equipamento sem correspondente no NetBox (use --criar-interfaces "
                        "ou mapeie no alvos.toml)", achados.interfaces_faltando)
        linhas += secao("Nomes diferentes entre equipamento e NetBox (use --renomear-interfaces para "
                        "adotar o nome real)", achados.nomes_diferentes)
        linhas += secao("Divergências (nada foi alterado)", achados.divergencias)
        linhas += secao("Conflitos de IP (nada foi alterado)", achados.conflitos_ip)
        linhas += secao("Vizinhos LLDP que não viraram cabo", achados.lldp_nao_resolvido)
        linhas += secao("VMs no NetBox que não apareceram no Proxmox", achados.vms_nao_vistas)
        linhas += secao("Outros avisos", achados.avisos)
    return "\n".join(linhas)
