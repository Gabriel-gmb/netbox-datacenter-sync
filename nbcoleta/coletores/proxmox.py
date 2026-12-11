"""Coletor do cluster Proxmox VE pela API REST (porta 8006), com token somente leitura (papel PVEAuditor).

Basta alcançar UM nó do cluster: a API devolve os dados de todos os nós e de todas as VMs.
Chamadas usadas (todas GET):
    /cluster/status                         nome do cluster
    /nodes                                  nós (pve01..pve07)
    /nodes/{no}/status                      versão do PVE, CPU
    /nodes/{no}/network                     interfaces do host (eno*, bond*, vmbr*), IPs
    /cluster/resources?type=vm              VMs e contêineres (vmid, nome, nó, estado, CPU, memória, disco)
    /nodes/{no}/{qemu|lxc}/{vmid}/config    placas de rede (MAC, bridge, VLAN) e IP fixo dos contêineres
    /nodes/{no}/qemu/{vmid}/agent/network-get-interfaces   IPs das VMs com o QEMU Guest Agent
"""

from __future__ import annotations

import ipaddress
import logging
import re

from ..modelo import Coleta, DispositivoColetado, InterfaceColetada, IpColetado, VmColetada
from ..nomes import mac_normalizado, nome_curto_host
from ..transporte import ErroColeta, Executor

log = logging.getLogger("nbcoleta")

STATUS_VM = {"running": "active", "stopped": "offline", "paused": "offline", "suspended": "offline"}


def _opcoes(texto: str) -> dict[str, str]:
    """'virtio=BC:24:11:AA:BB:CC,bridge=vmbr0,tag=100' -> {'virtio': 'BC:..', 'bridge': 'vmbr0', 'tag': '100'}."""
    saida = {}
    for parte in (texto or "").split(","):
        k, _, v = parte.partition("=")
        if k:
            saida[k.strip()] = v.strip()
    return saida


def placas_de_rede(config: dict, tipo: str) -> tuple[list[InterfaceColetada], list[IpColetado]]:
    """Interfaces (net0, net1...) de uma VM/contêiner a partir do config. Contêiner traz IP fixo."""
    interfaces, ips = [], []
    for chave_cfg in sorted(k for k in config if re.fullmatch(r"net\d+", k)):
        o = _opcoes(config[chave_cfg])
        if tipo == "lxc":
            nome = o.get("name") or chave_cfg
            mac = o.get("hwaddr")
        else:
            nome = chave_cfg
            modelos = ("virtio", "e1000", "e1000e", "rtl8139", "vmxnet3", "i82551", "i82557b", "i82559er")
            mac = next((o[m] for m in modelos if m in o), None)
        tag = o.get("tag")
        i = InterfaceColetada(
            nome=nome, tipo="virtual", virtual=True, mac=mac_normalizado(mac),
            habilitada=o.get("link_down") != "1",
            mtu=int(o["mtu"]) if o.get("mtu", "").isdigit() and o["mtu"] != "1" else None,
            descricao=f"bridge {o.get('bridge', '?')}" + (f", VLAN {tag}" if tag else ""),
        )
        if tag and tag.isdigit():
            i.modo, i.vlan_untagged = "access", int(tag)
        interfaces.append(i)
        for campo in ("ip", "ip6"):
            valor = o.get(campo, "")
            if "/" in valor:
                ips.append(IpColetado(endereco=valor, interface=nome))
    return interfaces, ips


def ips_do_agente(resposta, interfaces: list[InterfaceColetada]) -> list[IpColetado]:
    """IPs informados pelo QEMU Guest Agent, ligados à placa pelo MAC."""
    if isinstance(resposta, dict):
        resposta = resposta.get("result", [])
    por_mac = {i.mac: i.nome for i in interfaces if i.mac}
    ips = []
    for placa in resposta or []:
        nome = por_mac.get(mac_normalizado(placa.get("hardware-address")))
        if not nome:
            continue
        for e in placa.get("ip-addresses", []):
            try:
                ip = ipaddress.ip_interface(f"{e.get('ip-address')}/{e.get('prefix')}")
            except ValueError:
                continue
            if ip.ip.is_loopback or ip.ip.is_link_local:
                continue
            ips.append(IpColetado(endereco=str(ip), interface=nome))
    return ips


def coletar(executor: Executor, coleta: Coleta, url: str = "") -> None:
    """Preenche a coleta com os hosts (como dispositivos) e as VMs do cluster."""
    try:
        status_cluster = executor.executar("/cluster/status") or []
        coleta.cluster_proxmox = next((s.get("name") for s in status_cluster if s.get("type") == "cluster"), None)
    except ErroColeta as e:
        coleta.avisos.append(f"Proxmox: não foi possível ler /cluster/status ({e})")
    nos = executor.executar("/nodes") or []  # se falhar aqui, quem chamou registra o erro

    for no in sorted(nos, key=lambda n: n.get("node", "")):
        nome = no.get("node")
        d = DispositivoColetado(nome=nome, tipo="proxmox", metodo="api", ip_gerencia=None, hostname=nome)
        coleta.dispositivos.append(d)
        if no.get("status") != "online":
            d.erros.append(f"nó {nome} está '{no.get('status')}' no cluster; dados do host não coletados")
            continue
        try:
            st = executor.executar(f"/nodes/{nome}/status") or {}
            d.versao = st.get("pveversion")
        except ErroColeta as e:
            d.erros.append(str(e))
        try:
            rede = executor.executar(f"/nodes/{nome}/network") or []
        except ErroColeta as e:
            d.erros.append(str(e))
            rede = []
        membros: dict[str, str] = {}
        for r in rede:
            if r.get("type") == "bond":
                for s in (r.get("slaves") or "").split():
                    membros[s] = r["iface"]
        for r in sorted(rede, key=lambda x: x.get("iface", "")):
            iface, tipo_px = r.get("iface"), r.get("type")
            if not iface or iface == "lo":
                continue
            if tipo_px == "eth":
                tipo, virtual = "other", False
            elif tipo_px == "bond":
                tipo, virtual = "lag", False
            elif tipo_px in ("bridge", "OVSBridge"):
                tipo, virtual = "bridge", True
            else:
                tipo, virtual = "virtual", True
            desc = r.get("comments", "").strip()
            if tipo_px == "bond" and r.get("bond_mode"):
                desc = (desc + f" (bond {r['bond_mode']})").strip()
            if tipo_px in ("bridge", "OVSBridge") and r.get("bridge_ports"):
                desc = (desc + f" (portas: {r['bridge_ports']})").strip()
            mtu = r.get("mtu")
            d.interfaces.append(InterfaceColetada(
                nome=iface, tipo=tipo, virtual=virtual, habilitada=bool(r.get("active", 1)),
                mtu=int(mtu) if str(mtu or "").isdigit() else None, lag=membros.get(iface),
                descricao=desc[:200],
            ))
            for campo in ("cidr", "cidr6"):
                if r.get(campo):
                    d.ips.append(IpColetado(endereco=r[campo], interface=iface))
            if not r.get("cidr") and r.get("address") and r.get("netmask"):
                try:
                    rede_ip = ipaddress.IPv4Interface(f"{r['address']}/{r['netmask']}")
                    d.ips.append(IpColetado(endereco=str(rede_ip), interface=iface))
                except ValueError:
                    pass

    # VMs e contêineres
    try:
        recursos = executor.executar("/cluster/resources?type=vm") or []
    except ErroColeta as e:
        coleta.avisos.append(f"Proxmox: não foi possível listar as VMs ({e})")
        return
    for r in sorted(recursos, key=lambda x: x.get("vmid", 0)):
        if r.get("template"):
            continue
        tipo, vmid, no = r.get("type"), r.get("vmid"), r.get("node")
        vm = VmColetada(
            nome=r.get("name") or f"vm{vmid}", vmid=int(vmid), tipo=tipo, host=nome_curto_host(no or ""),
            status=r.get("status", ""), vcpus=r.get("maxcpu"),
            memoria_mb=int(r["maxmem"] / 2**20) if r.get("maxmem") else None,
            disco_mb=int(r["maxdisk"] / 2**20) if r.get("maxdisk") else None,
        )
        try:
            config = executor.executar(f"/nodes/{no}/{tipo}/{vmid}/config") or {}
            vm.interfaces, vm.ips = placas_de_rede(config, tipo)
            if tipo == "qemu" and vm.status == "running" and str(config.get("agent", "0")).split(",")[0] in ("1", "enabled=1"):
                try:
                    resposta = executor.executar(f"/nodes/{no}/qemu/{vmid}/agent/network-get-interfaces")
                    vm.ips += ips_do_agente(resposta, vm.interfaces)
                except ErroColeta:
                    coleta.avisos.append(f"VM {vm.nome} ({vmid}): guest agent habilitado mas não respondeu")
        except ErroColeta as e:
            coleta.avisos.append(f"VM {vm.nome} ({vmid}): config não lido ({e})")
        coleta.vms.append(vm)
