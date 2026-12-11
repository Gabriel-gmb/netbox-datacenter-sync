"""Coletor dos switches Huawei (VRP, ex.: S5735) por SSH, só com comandos 'display'.

Comandos usados (todos de leitura; o usuário pode ser de nível 1/monitoramento).
O nome do switch vem do prompt (<SW-Campus01>), sem precisar de 'display current-configuration',
que no VRP exige nível 3.
    display version
    display esn
    display interface brief
    display interface description
    display port vlan
    display vlan
    display ip interface brief
    display lldp neighbor brief
"""

from __future__ import annotations

import logging
import re

from ..modelo import DispositivoColetado, InterfaceColetada, IpColetado, VizinhoLldp, VlanColetada
from ..nomes import VELOCIDADE_POR_TIPO, chave, expandir_huawei, lista_vlans, tipo_por_nome, todas_as_vlans
from ..transporte import ErroColeta, Executor

log = logging.getLogger("nbcoleta")

IGNORAR = re.compile(r"^(NULL\d|InLoopBack\d|Console)", re.IGNORECASE)


def ler_sysname(texto: str) -> str | None:
    """Nome do switch a partir do prompt ('<SW-Campus01>' ou '[SW-Campus01]') ou de 'sysname X'."""
    m = re.search(r"^\s*sysname\s+(\S+)", texto, re.MULTILINE) or re.search(r"[<\[]([^<>\[\]\s]+)[>\]]", texto)
    return m.group(1) if m else None


def ler_versao(texto: str) -> tuple[str | None, str | None]:
    """(versão, modelo) de 'display version'."""
    versao = modelo = None
    m = re.search(r"VRP \(R\) software,\s*Version\s+(.+)", texto)
    if m:
        versao = m.group(1).strip()
    m = re.search(r"^\s*HUAWEI\s+(\S+)\s+.*uptime", texto, re.MULTILINE | re.IGNORECASE)
    if m:
        modelo = m.group(1)
    return versao, modelo


def ler_esn(texto: str) -> str | None:
    m = re.search(r"ESN of [^:]+:\s*(\S+)", texto)
    return m.group(1) if m else None


def _linhas_apos_cabecalho(texto: str, *palavras: str) -> tuple[str, list[str]]:
    """Devolve (linha de cabeçalho, linhas seguintes) da primeira linha que tem todas as palavras."""
    linhas = texto.splitlines()
    for i, l in enumerate(linhas):
        if all(p.lower() in l.lower() for p in palavras):
            return l, [x for x in linhas[i + 1:] if x.strip() and not set(x.strip()) <= {"-", "="}]
    return "", []


def ler_interface_brief(texto: str) -> list[InterfaceColetada]:
    """'display interface brief'. Portas recuadas logo abaixo de um Eth-Trunk são membros dele."""
    _, linhas = _linhas_apos_cabecalho(texto, "Interface", "PHY", "Protocol")
    saida: list[InterfaceColetada] = []
    trunk_atual = None
    for l in linhas:
        m = re.match(r"^(\s*)(\S+)\s+(\*?\w+(?:\([a-z]+\))?|\^?\w+)\s+(\S+)", l)
        if not m:
            continue
        recuo, nome, phy, _proto = m.groups()
        nome = expandir_huawei(nome)
        if IGNORAR.match(nome):
            continue
        tipo, virtual = tipo_por_nome(nome)
        i = InterfaceColetada(nome=nome, tipo=tipo, virtual=virtual, habilitada=not phy.startswith("*"),
                              velocidade_kbps=VELOCIDADE_POR_TIPO.get(tipo))
        if tipo == "lag":
            trunk_atual = nome
        elif recuo and trunk_atual:
            i.lag = trunk_atual
        else:
            trunk_atual = None
        saida.append(i)
    return saida


def ler_descricoes(texto: str) -> dict[str, str]:
    """'display interface description' -> {chave(nome): descrição}."""
    cab, linhas = _linhas_apos_cabecalho(texto, "Interface", "Description")
    if not cab:
        return {}
    col = cab.lower().index("description")
    saida = {}
    for l in linhas:
        nome = l.split()[0] if l.split() else ""
        if not nome or nome.lower().startswith(("phy", "*down", "(")):
            continue
        desc = l[col:].strip() if len(l) > col else ""
        if desc:
            saida[chave(expandir_huawei(nome))] = desc
    return saida


def ler_port_vlan(texto: str) -> dict[str, dict]:
    """'display port vlan' -> {chave(nome): {modo, untagged, tagged}}."""
    _, linhas = _linhas_apos_cabecalho(texto, "Port", "Link Type")
    saida: dict[str, dict] = {}
    ultimo = None
    for l in linhas:
        m = re.match(r"^(\S+)\s+(access|trunk|hybrid|dot1q-tunnel|qinq|desirable|auto)\s+(\d+|-)\s*(.*)$", l)
        if m:
            nome, tipo_link, pvid, lista = m.groups()
            ultimo = chave(expandir_huawei(nome))
            saida[ultimo] = {"link": tipo_link, "pvid": int(pvid) if pvid.isdigit() else None, "lista": lista}
        elif ultimo and re.fullmatch(r"\s+[\d\s-]+", l):  # continuação da lista de VLANs
            saida[ultimo]["lista"] += " " + l.strip()
    for d in saida.values():
        vids = lista_vlans(d.pop("lista"))
        pvid = d.pop("pvid")
        link = d.pop("link")
        if link == "access":
            d.update(modo="access", untagged=pvid, tagged=[])
        elif todas_as_vlans(vids):
            d.update(modo="tagged-all", untagged=pvid, tagged=[])
        else:
            d.update(modo="tagged", untagged=pvid, tagged=[v for v in vids if v != pvid])
    return saida


def ler_vlans(texto: str) -> list[VlanColetada]:
    """Segunda tabela do 'display vlan' (VID Status Property ... Description)."""
    saida = {}
    for l in texto.splitlines():
        m = re.match(r"^\s*(\d+)\s+(enable|disable)\s+\S+\s+\S+\s+\S+\s*(.*)$", l)
        if m:
            vid = int(m.group(1))
            if 1 <= vid <= 4094:
                saida[vid] = VlanColetada(vid=vid, nome=m.group(3).strip() or f"VLAN{vid:04d}")
    if not saida:  # versões sem a tabela de descrição: pega só os VIDs da primeira tabela
        for l in texto.splitlines():
            m = re.match(r"^\s*(\d+)\s+(common|super|sub|mux|smart)\b", l)
            if m and 1 <= int(m.group(1)) <= 4094:
                saida[int(m.group(1))] = VlanColetada(vid=int(m.group(1)), nome=f"VLAN{int(m.group(1)):04d}")
    return [saida[v] for v in sorted(saida)]


def ler_ip_brief(texto: str) -> list[IpColetado]:
    saida = []
    for l in texto.splitlines():
        m = re.match(r"^(\S+)\s+(\d+\.\d+\.\d+\.\d+/\d+)\s+", l)
        if m and not IGNORAR.match(m.group(1)):
            saida.append(IpColetado(endereco=m.group(2), interface=expandir_huawei(m.group(1))))
    return saida


def ler_lldp_brief(texto: str) -> list[VizinhoLldp]:
    """'display lldp neighbor brief'. A ordem das colunas muda entre versões do VRP, então
    a posição de cada coluna é descoberta pelo cabeçalho."""
    rotulos = {
        "local": ("local intf", "local interface", "local port"),
        "disp": ("neighbor dev", "neighbor device", "system name", "neighbor name"),
        "porta": ("neighbor intf", "neighbor interface", "neighbor port", "port id"),
        "exp": ("exptime", "expire"),
    }
    linhas = texto.splitlines()
    for i, cab in enumerate(linhas):
        baixo = cab.lower()
        if not any(r in baixo for r in rotulos["local"]):
            continue
        posicoes = {}
        for campo, opcoes in rotulos.items():
            for o in opcoes:
                if o in baixo:
                    posicoes[campo] = baixo.index(o)
                    break
        if not {"local", "disp", "porta"} <= posicoes.keys():
            return []
        ordem = sorted(posicoes, key=posicoes.get)
        saida = []
        for l in linhas[i + 1:]:
            if not l.strip() or set(l.strip()) <= {"-"}:
                continue
            partes = l.split()
            if len(partes) == len(ordem):
                valores = dict(zip(ordem, partes))
            else:  # nome com espaço: recorta pelas posições do cabeçalho
                cortes = sorted(posicoes.values()) + [len(l) + 1]
                valores = {c: l[cortes[k]:cortes[k + 1]].strip() for k, c in enumerate(ordem)}
            if not valores.get("local") or not valores.get("disp"):
                continue
            saida.append(VizinhoLldp(interface_local=expandir_huawei(valores["local"]),
                                     dispositivo_remoto=valores["disp"],
                                     interface_remota=valores.get("porta", "")))
        return saida
    return []


COMANDOS = {
    "sysname": "#prompt",
    "versao": "display version",
    "esn": "display esn",
    "brief": "display interface brief",
    "descricao": "display interface description",
    "port_vlan": "display port vlan",
    "vlan": "display vlan",
    "ip": "display ip interface brief",
    "lldp": "display lldp neighbor brief",
}


def coletar(executor: Executor, nome: str, ip: str | None = None) -> DispositivoColetado:
    d = DispositivoColetado(nome=nome, tipo="huawei", metodo="ssh", ip_gerencia=ip)
    saidas: dict[str, str] = {}
    for chave_cmd, cmd in COMANDOS.items():
        try:
            saidas[chave_cmd] = executor.executar(cmd) or ""
        except ErroColeta as e:
            d.erros.append(str(e))
            saidas[chave_cmd] = ""
        if chave_cmd == "sysname" and not saidas["sysname"] and d.erros:
            break  # nem o primeiro comando funcionou: provavelmente a sessão caiu
    for k, v in saidas.items():
        if re.search(r"^\s*Error:", v, re.MULTILINE):  # comando inexistente nesta versão ou sem permissão
            d.erros.append(f"VRP recusou '{COMANDOS[k]}': {re.search(r'Error:.*', v).group(0)[:100]}")
            saidas[k] = ""

    d.hostname = ler_sysname(saidas.get("sysname", ""))
    d.versao, d.modelo = ler_versao(saidas.get("versao", ""))
    d.serial = ler_esn(saidas.get("esn", ""))
    d.interfaces = ler_interface_brief(saidas.get("brief", ""))
    descricoes = ler_descricoes(saidas.get("descricao", ""))
    vlans_porta = ler_port_vlan(saidas.get("port_vlan", ""))
    for i in d.interfaces:
        k = chave(i.nome)
        i.descricao = descricoes.get(k, "")
        if k in vlans_porta:
            pv = vlans_porta[k]
            i.modo, i.vlan_untagged, i.vlans_tagged = pv["modo"], pv["untagged"], pv["tagged"]
    d.vlans = ler_vlans(saidas.get("vlan", ""))
    d.ips = ler_ip_brief(saidas.get("ip", ""))
    d.vizinhos = ler_lldp_brief(saidas.get("lldp", ""))
    return d
