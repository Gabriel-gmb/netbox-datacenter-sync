"""Nomes de interface: tipo físico, velocidade e comparação entre o nome real e o nome no NetBox.

O NetBox já tem as portas cadastradas pela sincronização da documentação, com os nomes usados
na documentação (ex.: "SFP+ 1", "ether1"). O equipamento usa o nome real (ex.: "sfp-sfpplus1",
"XGigabitEthernet0/0/1"). A função `chave()` reduz os dois a uma forma comum para casar um com o
outro. Quando não der para casar automaticamente, use a seção [alvo.interfaces] do alvos.toml.
"""

from __future__ import annotations

import re

# Abreviações do Huawei VRP -> forma curta usada na comparação. A ordem importa (o mais longo antes).
_HUAWEI = [
    (r"^xgigabitethernet", "xge"),
    (r"^gigabitethernet", "ge"),
    (r"^25ge", "25ge"),
    (r"^40ge", "40ge"),
    (r"^100ge", "100ge"),
    (r"^ethernet", "eth"),
    (r"^eth-trunk", "ethtrunk"),
    (r"^vlanif", "vlanif"),
    (r"^meth", "meth"),
    (r"^loopback", "loopback"),
]

# Abreviação (como aparece em "display interface description" e no LLDP) -> nome completo
ABREVIACOES_HUAWEI = {
    "XGE": "XGigabitEthernet",
    "GE": "GigabitEthernet",
    "Eth-Trunk": "Eth-Trunk",
    "MEth": "MEth",
    "Vlanif": "Vlanif",
    "Loop": "LoopBack",
}


def expandir_huawei(nome: str) -> str:
    """'XGE0/0/1' -> 'XGigabitEthernet0/0/1'; nomes completos ficam como estão."""
    m = re.match(r"^([A-Za-z-]+)(\d.*)$", nome)
    if not m:
        return nome
    prefixo, resto = m.groups()
    return ABREVIACOES_HUAWEI[prefixo] + resto if prefixo in ABREVIACOES_HUAWEI else nome


def chave(nome: str) -> str:
    """Forma reduzida para comparar nomes de interface vindos de fontes diferentes.

    'SFP+ 1' e 'sfp-sfpplus1' -> 'sfpplus1'; 'GE 0/0/1' e 'GigabitEthernet0/0/1' -> 'ge0/0/1'.
    """
    n = nome.strip().lower().replace("+", "plus")
    n = re.sub(r"[\s_]+", "", n)
    for padrao, curto in _HUAWEI:
        if re.match(padrao, n):
            n = re.sub(padrao, curto, n)
            break
    n = re.sub(r"^sfp-?(?=sfpplus)", "", n)     # MikroTik: sfp-sfpplus1 -> sfpplus1
    n = n.replace("-", "")
    return n


def tipo_por_nome(nome: str) -> tuple[str, bool]:
    """(tipo NetBox, é virtual?) a partir do nome real da interface (Huawei ou MikroTik)."""
    n = nome.lower()
    if "." in n:  # subinterface / VLAN do Linux (vmbr0.100, eno1.20)
        return "virtual", True
    regras = [
        (r"^(eth-trunk|bond|bonding)", "lag", False),
        (r"^(vlanif|vlan|loopback|lo$|null|tunnel|wg|wireguard|gre|eoip|vxlan|ovpn|pppoe|l2tp)", "virtual", True),
        (r"^(vmbr|bridge|br)", "bridge", True),
        (r"^100ge|^qsfp28", "100gbase-x-qsfp28", False),
        (r"^40ge|^qsfpplus", "40gbase-x-qsfpp", False),
        (r"^25ge|^sfp28", "25gbase-x-sfp28", False),
        (r"^xgigabitethernet|^xge|^sfp-sfpplus|^sfpplus", "10gbase-x-sfpp", False),
        (r"^sfp\d", "1000base-x-sfp", False),
        (r"^meth|^gigabitethernet|^ge\d|^ether|^combo", "1000base-t", False),
    ]
    for padrao, tipo, virtual in regras:
        if re.match(padrao, n):
            return tipo, virtual
    return "other", False


VELOCIDADE_POR_TIPO = {
    "1000base-t": 1_000_000,
    "1000base-x-sfp": 1_000_000,
    "10gbase-x-sfpp": 10_000_000,
    "25gbase-x-sfp28": 25_000_000,
    "40gbase-x-qsfpp": 40_000_000,
    "100gbase-x-qsfp28": 100_000_000,
}

# ifType do IF-MIB (SNMP) -> tipo NetBox
TIPO_SNMP = {
    6: None,          # ethernetCsmacd: decide pelo nome/velocidade
    24: "virtual",    # softwareLoopback
    53: "virtual",    # propVirtual
    135: "virtual",   # l2vlan
    136: "virtual",   # l3ipvlan
    161: "lag",       # ieee8023adLag
    209: "bridge",
}


def tipo_por_velocidade(mbps: int | None) -> str:
    return {1000: "1000base-t", 10000: "10gbase-x-sfpp", 25000: "25gbase-x-sfp28",
            40000: "40gbase-x-qsfpp", 100000: "100gbase-x-qsfp28"}.get(mbps or 0, "other")


def lista_vlans(texto: str) -> list[int]:
    """'1 10 20 30-32' ou '10,20,30-32' -> [1, 10, 20, 30, 31, 32]. Ignora IDs fora de 1..4094."""
    vids: set[int] = set()
    for parte in re.split(r"[\s,]+", texto.strip()):
        if not parte or parte in ("-", "--"):
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+)|\s+to\s+(\d+))?", parte)
        if not m:
            continue
        ini = int(m.group(1))
        fim = int(m.group(2) or m.group(3) or ini)
        vids.update(v for v in range(ini, fim + 1) if 1 <= v <= 4094)
    return sorted(vids)


def todas_as_vlans(vids: list[int]) -> bool:
    """Trunk que libera praticamente tudo (ex.: 1-4094 ou 2-4094) vira 'tagged-all' no NetBox."""
    return len(vids) >= 4000


def mac_normalizado(texto: str | None) -> str | None:
    """'48a9.8a00.0001', '48 A9 8A 00 00 01', '48:a9:8a:0:0:1' -> '48:A9:8A:00:00:01'."""
    if not texto:
        return None
    t = texto.strip().strip('"')
    if re.fullmatch(r"([0-9A-Fa-f]{1,2}[:\- ]){5}[0-9A-Fa-f]{1,2}", t):
        partes = re.split(r"[:\- ]", t)
    else:
        so_hex = re.sub(r"[^0-9A-Fa-f]", "", t)
        if len(so_hex) != 12:
            return None
        partes = [so_hex[i:i + 2] for i in range(0, 12, 2)]
    mac = ":".join(p.zfill(2).upper() for p in partes)
    return None if mac == "00:00:00:00:00:00" else mac


def nome_curto_host(nome: str) -> str:
    """'pve01.exemplo.local' -> 'pve01'."""
    nome = nome.strip()
    if re.fullmatch(r"[\d.]+", nome):  # é um IP, não um nome
        return nome
    return nome.split(".")[0]
