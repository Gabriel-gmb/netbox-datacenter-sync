"""Coletor dos switches MikroTik (RouterOS v7, ex.: CRS504, CRS317, CRS354) por SSH.

Comandos usados (todos 'print', de leitura; basta um usuário do grupo 'read'):
    /system identity print
    /system resource print
    /system routerboard print
    /interface print terse without-paging
    /interface bonding print terse without-paging
    /interface vlan print terse without-paging
    /interface bridge port print terse without-paging
    /interface bridge vlan print terse without-paging
    /ip address print terse without-paging
    /ip neighbor print terse without-paging     (vizinhos LLDP/MNDP/CDP)
"""

from __future__ import annotations

import re

from ..modelo import DispositivoColetado, InterfaceColetada, IpColetado, VizinhoLldp, VlanColetada
from ..nomes import VELOCIDADE_POR_TIPO, lista_vlans, mac_normalizado, tipo_por_nome, todas_as_vlans
from ..transporte import ErroColeta, Executor

_CHAVE = re.compile(r"(?:(?<=\s)|^)([a-z][a-z0-9-]*(?:\.[a-z0-9-]+)*)=")


def ler_terse(texto: str) -> list[dict]:
    """Saída de 'print terse' -> lista de dicionários. Cada item ganha '_flags' (ex.: 'RS', 'X').

    Ex.: ' 0  R  name=ether1 type=ether mtu=1500 mac-address=48:A9:8A:00:00:01'
    Valores com espaço (comentários) ficam inteiros até a próxima 'chave='.
    """
    registros: list[list[str]] = []
    comentario_solto = None
    for linha in texto.splitlines():
        if not linha.strip():
            continue
        m = re.match(r"^\s*(\d+)\s+((?:[A-Z*]+\s+)*)(.*)$", linha)
        if m:
            registros.append([m.group(2).replace(" ", ""), m.group(3), comentario_solto])
            comentario_solto = None
        elif linha.strip().startswith(";;;") and not registros:
            comentario_solto = linha.strip()[3:].strip()
        elif registros:  # continuação da linha anterior
            registros[-1][1] += " " + linha.strip()
    itens = []
    for flags, resto, comentario in registros:
        if ";;;" in resto:
            antes, _, depois = resto.partition(";;;")
            m = _CHAVE.search(depois)
            comentario = (depois[:m.start()] if m else depois).strip()
            resto = antes + " " + (depois[m.start():] if m else "")
        item: dict = {"_flags": flags}
        posicoes = [(mm.end(), mm.group(1), mm.start(1)) for mm in _CHAVE.finditer(resto)]
        for k, (fim_chave, nome, _ini) in enumerate(posicoes):
            prox = posicoes[k + 1][2] if k + 1 < len(posicoes) else len(resto)
            item[nome] = resto[fim_chave:prox].strip().strip('"')
        if comentario and "comment" not in item:
            item["comment"] = comentario
        itens.append(item)
    return itens


def ler_chave_valor(texto: str) -> dict:
    """Saída de 'print' sem terse (ex.: /system resource print) -> {'version': '7.16.1 (stable)', ...}."""
    saida = {}
    for l in texto.splitlines():
        m = re.match(r"^\s*([a-z][a-z0-9-]*):\s*(.*)$", l)
        if m:
            saida[m.group(1)] = m.group(2).strip()
    return saida


def _lista(valor: str | None) -> list[str]:
    return [x for x in (valor or "").split(",") if x]


COMANDOS = {
    "identidade": "/system identity print",
    "recursos": "/system resource print",
    "routerboard": "/system routerboard print",
    "interfaces": "/interface print terse without-paging",
    "bonding": "/interface bonding print terse without-paging",
    "vlan_if": "/interface vlan print terse without-paging",
    "bridge_port": "/interface bridge port print terse without-paging",
    "bridge_vlan": "/interface bridge vlan print terse without-paging",
    "ip": "/ip address print terse without-paging",
    "vizinhos": "/ip neighbor print terse without-paging",
}


def coletar(executor: Executor, nome: str, ip: str | None = None) -> DispositivoColetado:
    d = DispositivoColetado(nome=nome, tipo="mikrotik", metodo="ssh", ip_gerencia=ip)
    s: dict[str, str] = {}
    for k, cmd in COMANDOS.items():
        try:
            s[k] = executor.executar(cmd) or ""
        except ErroColeta as e:
            d.erros.append(str(e))
            s[k] = ""
        if re.search(r"(bad command name|syntax error|expected end of command)", s[k]):
            d.erros.append(f"comando recusado pelo RouterOS: {cmd}")
            s[k] = ""

    d.hostname = ler_chave_valor(s["identidade"]).get("name")
    rec = ler_chave_valor(s["recursos"])
    rb = ler_chave_valor(s["routerboard"])
    d.versao = rec.get("version")
    d.modelo = rb.get("model") or rec.get("board-name")
    d.serial = rb.get("serial-number")

    # Interfaces
    membros_bond = {}
    for b in ler_terse(s["bonding"]):
        for membro in _lista(b.get("slaves")):
            membros_bond[membro] = b.get("name")
    for it in ler_terse(s["interfaces"]):
        nome_if = it.get("name")
        if not nome_if:
            continue
        tipo_ros = it.get("type", "")
        tipo, virtual = tipo_por_nome(nome_if)
        if tipo_ros == "bond":
            tipo, virtual = "lag", False
        elif tipo_ros in ("bridge",):
            tipo, virtual = "bridge", True
        elif tipo_ros in ("vlan", "loopback", "wg", "gre-tunnel", "eoip", "vxlan", "ovpn-out", "pppoe-out"):
            tipo, virtual = "virtual", True
        desabilitada = "X" in it["_flags"] or it.get("disabled") in ("yes", "true")
        mtu = it.get("mtu") or it.get("actual-mtu")
        d.interfaces.append(InterfaceColetada(
            nome=nome_if, tipo=tipo, virtual=virtual, habilitada=not desabilitada,
            mtu=int(mtu) if mtu and mtu.isdigit() else None,
            velocidade_kbps=VELOCIDADE_POR_TIPO.get(tipo),
            mac=mac_normalizado(it.get("mac-address")), lag=membros_bond.get(nome_if),
            descricao=it.get("comment", "")[:200],
        ))

    # VLANs: nomes vêm das interfaces VLAN (se houver); IDs vêm também da tabela da bridge
    nomes_vlan: dict[int, str] = {}
    for v in ler_terse(s["vlan_if"]):
        if v.get("vlan-id", "").isdigit():
            nomes_vlan.setdefault(int(v["vlan-id"]), v.get("name", ""))
    tagged: dict[str, set[int]] = {}
    untagged: dict[str, set[int]] = {}
    vids_vistos: set[int] = set(nomes_vlan)
    for bv in ler_terse(s["bridge_vlan"]):
        vids = lista_vlans(bv.get("vlan-ids", ""))
        vids_vistos.update(vids)
        portas_t = _lista(bv.get("tagged")) or _lista(bv.get("current-tagged"))
        portas_u = _lista(bv.get("untagged")) or _lista(bv.get("current-untagged"))
        for p in portas_t:
            tagged.setdefault(p, set()).update(vids)
        for p in portas_u:
            untagged.setdefault(p, set()).update(vids)
    pvid = {bp.get("interface"): int(bp["pvid"]) for bp in ler_terse(s["bridge_port"])
            if bp.get("pvid", "").isdigit()}
    pontes = {i.nome for i in d.interfaces if i.tipo == "bridge"}
    for i in d.interfaces:
        if i.nome in pontes:
            continue
        t, u = sorted(tagged.get(i.nome, ())), sorted(untagged.get(i.nome, ()))
        if t:
            i.modo = "tagged-all" if todas_as_vlans(t) else "tagged"
            i.vlans_tagged = [] if i.modo == "tagged-all" else t
            nativa = pvid.get(i.nome)
            i.vlan_untagged = nativa if nativa in u else (u[0] if u else None)
        elif u or i.nome in pvid:
            i.modo = "access"
            i.vlan_untagged = pvid.get(i.nome) or u[0]
    d.vlans = [VlanColetada(vid=v, nome=nomes_vlan.get(v) or f"VLAN{v:04d}")
               for v in sorted(vids_vistos) if 1 <= v <= 4094]

    for a in ler_terse(s["ip"]):
        if a.get("address") and a.get("interface") and "X" not in a["_flags"]:
            d.ips.append(IpColetado(endereco=a["address"], interface=a["interface"]))

    for n in ler_terse(s["vizinhos"]):
        local = _lista(n.get("interface"))
        remoto = n.get("identity") or n.get("system-name")
        if not local or not remoto:
            continue
        d.vizinhos.append(VizinhoLldp(interface_local=local[0], dispositivo_remoto=remoto,
                                      interface_remota=n.get("interface-name", ""),
                                      descricao_porta_remota=n.get("system-description", "")[:100]))
    return d
