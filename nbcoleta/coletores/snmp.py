"""Coletor genérico por SNMP (v2c ou v3, somente leitura), para Huawei, MikroTik ou outro equipamento.

Use quando o SSH não estiver liberado. Lê MIBs padrão, que os dois fabricantes implementam:
    SNMPv2-MIB     sysName, sysDescr
    IF-MIB         nomes, descrições (ifAlias), tipo, MTU, velocidade, MAC, estado administrativo
    IP-MIB         endereços IPv4 e máscaras
    ENTITY-MIB     número de série e modelo do chassi
    LLDP-MIB       vizinhos (para os cabos)
    BRIDGE-MIB / Q-BRIDGE-MIB   VLANs e portas tagged/untagged (quando o equipamento expõe)
"""

from __future__ import annotations

import ipaddress
import re

from ..modelo import DispositivoColetado, InterfaceColetada, IpColetado, VizinhoLldp, VlanColetada
from ..nomes import TIPO_SNMP, VELOCIDADE_POR_TIPO, mac_normalizado, tipo_por_nome, tipo_por_velocidade, todas_as_vlans
from ..transporte import ErroColeta, Executor

OID = {
    "sysDescr": ".1.3.6.1.2.1.1.1",
    "sysName": ".1.3.6.1.2.1.1.5",
    "ifDescr": ".1.3.6.1.2.1.2.2.1.2",
    "ifType": ".1.3.6.1.2.1.2.2.1.3",
    "ifMtu": ".1.3.6.1.2.1.2.2.1.4",
    "ifPhysAddress": ".1.3.6.1.2.1.2.2.1.6",
    "ifAdminStatus": ".1.3.6.1.2.1.2.2.1.7",
    "ifName": ".1.3.6.1.2.1.31.1.1.1.1",
    "ifHighSpeed": ".1.3.6.1.2.1.31.1.1.1.15",
    "ifAlias": ".1.3.6.1.2.1.31.1.1.1.18",
    "ipAdEntIfIndex": ".1.3.6.1.2.1.4.20.1.2",
    "ipAdEntNetMask": ".1.3.6.1.2.1.4.20.1.3",
    "entPhysicalClass": ".1.3.6.1.2.1.47.1.1.1.1.5",
    "entPhysicalSerialNum": ".1.3.6.1.2.1.47.1.1.1.1.11",
    "entPhysicalModelName": ".1.3.6.1.2.1.47.1.1.1.1.13",
    "lldpLocPortId": ".1.0.8802.1.1.2.1.3.7.1.3",
    "lldpLocPortDesc": ".1.0.8802.1.1.2.1.3.7.1.4",
    "lldpRemPortId": ".1.0.8802.1.1.2.1.4.1.1.7",
    "lldpRemPortDesc": ".1.0.8802.1.1.2.1.4.1.1.8",
    "lldpRemSysName": ".1.0.8802.1.1.2.1.4.1.1.9",
    "dot1dBasePortIfIndex": ".1.3.6.1.2.1.17.1.4.1.2",
    "dot1qPvid": ".1.3.6.1.2.1.17.7.1.4.5.1.1",
    "dot1qVlanStaticName": ".1.3.6.1.2.1.17.7.1.4.3.1.1",
    "dot1qVlanStaticEgressPorts": ".1.3.6.1.2.1.17.7.1.4.3.1.2",
    "dot1qVlanStaticUntaggedPorts": ".1.3.6.1.2.1.17.7.1.4.3.1.4",
}

_LINHA = re.compile(r"^(\.[\d.]+)\s*=\s*(?:([A-Za-z0-9-]+):\s*)?(.*)$")


def ler_walk(texto: str) -> dict[str, tuple[str, str]]:
    """Saída do snmpbulkwalk -On -> {oid: (tipo, valor)}. Junta as linhas de Hex-STRING quebradas."""
    saida: dict[str, tuple[str, str]] = {}
    ultimo = None
    for linha in texto.splitlines():
        m = _LINHA.match(linha)
        if m:
            oid, tipo, valor = m.group(1), (m.group(2) or ""), m.group(3).strip()
            if "No Such" in valor or "No more variables" in valor:
                continue
            if tipo == "STRING" and valor.startswith('"') and valor.endswith('"') and len(valor) >= 2:
                valor = valor[1:-1]
            saida[oid] = (tipo, valor)
            ultimo = oid
        elif ultimo and linha.strip():
            tipo, valor = saida[ultimo]
            saida[ultimo] = (tipo, f"{valor} {linha.strip()}")
    return saida


def _por_indice(walk: dict, base: str) -> dict[str, tuple[str, str]]:
    """Recorta um walk: {'sufixo do índice': (tipo, valor)}."""
    prefixo = base + "."
    return {oid[len(prefixo):]: v for oid, v in walk.items() if oid.startswith(prefixo)}


def _texto(v: tuple[str, str] | None) -> str:
    if not v:
        return ""
    tipo, valor = v
    if tipo == "Hex-STRING":
        try:
            b = bytes(int(x, 16) for x in valor.split())
            t = b.decode("utf-8").rstrip("\x00")
            return t if t.isprintable() else valor
        except (ValueError, UnicodeDecodeError):
            return valor
    return valor


def _inteiro(v: tuple[str, str] | None) -> int | None:
    if not v:
        return None
    m = re.search(r"-?\d+", v[1])
    return int(m.group(0)) if m else None


def _bitmap(v: tuple[str, str] | None) -> list[int]:
    """PortList (Q-BRIDGE) -> números de porta da bridge (1 = bit mais significativo do 1º byte)."""
    if not v:
        return []
    tipo, valor = v
    if tipo == "Hex-STRING":
        octetos = [int(x, 16) for x in valor.split()]
    else:
        octetos = [ord(c) for c in valor]
    portas = []
    for i, o in enumerate(octetos):
        for bit in range(8):
            if o & (0x80 >> bit):
                portas.append(i * 8 + bit + 1)
    return portas


def coletar(executor: Executor, nome: str, ip: str | None = None, tipo_equip: str = "snmp") -> DispositivoColetado:
    d = DispositivoColetado(nome=nome, tipo=tipo_equip, metodo="snmp", ip_gerencia=ip)
    w: dict[str, dict] = {}
    for k, oid in OID.items():
        try:
            w[k] = _por_indice(ler_walk(executor.executar(oid) or ""), oid)
        except ErroColeta as e:
            w[k] = {}
            if k in ("sysName", "ifDescr"):
                d.erros.append(str(e))
                if k == "sysName":
                    return d  # não respondeu nem ao sysName: equipamento inacessível
    d.hostname = _texto(w["sysName"].get("0")) or None
    descr = _texto(w["sysDescr"].get("0"))
    m = re.search(r"Version\s+([^\r\n]+)|RouterOS\s+(\S+)", descr)
    if m:
        d.versao = (m.group(1) or m.group(2)).strip()
    for idx, cls in w["entPhysicalClass"].items():
        if _inteiro(cls) == 3:  # chassis
            d.serial = _texto(w["entPhysicalSerialNum"].get(idx)) or None
            d.modelo = _texto(w["entPhysicalModelName"].get(idx)) or None
            if d.serial:
                break

    # Interfaces
    nome_por_ifindex: dict[str, str] = {}
    for idx, descr_if in w["ifDescr"].items():
        nome_if = _texto(w["ifName"].get(idx)) or _texto(descr_if)
        if not nome_if or re.match(r"^(NULL\d|InLoopBack\d|lo)$", nome_if, re.IGNORECASE):
            continue
        nome_por_ifindex[idx] = nome_if
        tipo, virtual = tipo_por_nome(nome_if)
        tipo_snmp = TIPO_SNMP.get(_inteiro(w["ifType"].get(idx)) or 0)
        if tipo_snmp:
            tipo, virtual = tipo_snmp, tipo_snmp in ("virtual", "bridge")
        mbps = _inteiro(w["ifHighSpeed"].get(idx))
        if tipo == "other" and mbps:
            tipo = tipo_por_velocidade(mbps)
        mtu = _inteiro(w["ifMtu"].get(idx))
        d.interfaces.append(InterfaceColetada(
            nome=nome_if, tipo=tipo, virtual=virtual,
            habilitada=_inteiro(w["ifAdminStatus"].get(idx)) == 1 if w["ifAdminStatus"].get(idx) else None,
            mtu=mtu if mtu and mtu > 0 else None,
            velocidade_kbps=(mbps * 1000 if mbps else None) or VELOCIDADE_POR_TIPO.get(tipo),
            mac=mac_normalizado(_texto(w["ifPhysAddress"].get(idx)) if w["ifPhysAddress"].get(idx, ("", ""))[0] != "Hex-STRING"
                                else w["ifPhysAddress"][idx][1]),
            descricao=_texto(w["ifAlias"].get(idx))[:200],
        ))

    # IPs
    for ip_txt, v in w["ipAdEntIfIndex"].items():
        nome_if = nome_por_ifindex.get(str(_inteiro(v)))
        mascara = _texto(w["ipAdEntNetMask"].get(ip_txt))
        if not nome_if or not mascara or ip_txt.startswith("127."):
            continue
        try:
            prefixo = ipaddress.IPv4Network(f"0.0.0.0/{mascara}").prefixlen
        except ValueError:
            continue
        d.ips.append(IpColetado(endereco=f"{ip_txt}/{prefixo}", interface=nome_if))

    # VLANs (Q-BRIDGE-MIB): porta da bridge -> ifIndex -> nome
    porta_para_nome = {p: nome_por_ifindex.get(str(_inteiro(v))) for p, v in w["dot1dBasePortIfIndex"].items()}
    por_nome = {i.nome: i for i in d.interfaces}
    tagged: dict[str, set[int]] = {}
    untagged: dict[str, set[int]] = {}
    for idx, nome_v in w["dot1qVlanStaticName"].items():
        vid = int(idx.split(".")[-1])
        if not 1 <= vid <= 4094:
            continue
        d.vlans.append(VlanColetada(vid=vid, nome=_texto(nome_v) or f"VLAN{vid:04d}"))
        sem_tag = set(_bitmap(w["dot1qVlanStaticUntaggedPorts"].get(idx)))
        for porta in _bitmap(w["dot1qVlanStaticEgressPorts"].get(idx)):
            n = porta_para_nome.get(str(porta))
            if n:
                (untagged if porta in sem_tag else tagged).setdefault(n, set()).add(vid)
    pvids = {porta_para_nome.get(p): _inteiro(v) for p, v in w["dot1qPvid"].items()}
    for n, i in por_nome.items():
        t, u = sorted(tagged.get(n, ())), sorted(untagged.get(n, ()))
        if t:
            i.modo = "tagged-all" if todas_as_vlans(t) else "tagged"
            i.vlans_tagged = [] if i.modo == "tagged-all" else t
            i.vlan_untagged = pvids.get(n) if pvids.get(n) in u else None
        elif u:
            i.modo, i.vlan_untagged = "access", pvids.get(n) or u[0]
    d.vlans.sort(key=lambda v: v.vid)

    # LLDP: índice do vizinho = timeMark.localPortNum.remIndex
    nomes_conhecidos = {n.lower(): n for n in por_nome}
    for idx, sysname in w["lldpRemSysName"].items():
        partes = idx.split(".")
        if len(partes) < 3:
            continue
        porta_local = partes[1]
        candidato = _texto(w["lldpLocPortDesc"].get(porta_local)) or _texto(w["lldpLocPortId"].get(porta_local))
        local = nomes_conhecidos.get(candidato.lower()) or nome_por_ifindex.get(porta_local) or candidato
        remota = _texto(w["lldpRemPortId"].get(idx))
        if mac_normalizado(remota):  # alguns equipamentos mandam o MAC como port-id; a descrição ajuda mais
            remota = _texto(w["lldpRemPortDesc"].get(idx)) or remota
        if local and _texto(sysname):
            d.vizinhos.append(VizinhoLldp(interface_local=local, dispositivo_remoto=_texto(sysname),
                                          interface_remota=remota,
                                          descricao_porta_remota=_texto(w["lldpRemPortDesc"].get(idx))[:100]))
    return d
