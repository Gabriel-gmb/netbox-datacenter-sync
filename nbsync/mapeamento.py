"""Regras de mapeamento entre a documentação e o NetBox.

Este é o arquivo para ajustar quando a documentação mudar de nomenclatura ou quando
o GTEC decidir outro padrão de nomes no NetBox. Nenhuma credencial fica aqui.
"""

from __future__ import annotations

import re

# Tag aplicada a todo objeto criado ou atualizado pela sincronização.
TAG = {"name": "documentacao-datacenter", "slug": "documentacao-datacenter", "color": "2196f3",
       "description": "Objeto mantido pela sincronização com GTEC-IFRO/documentacao_datacenter"}

# Local físico (Location) e rack. O site vem da variável NETBOX_SITE_SLUG.
LOCAIS = {
    "Rack Principal do Datacenter LabZero (GTEC)": {"local": "Datacenter LabZero (GTEC)", "rack": "Rack Principal"},
    "Sala Técnica de Redes / CGTI": {"local": "Sala Técnica de Redes (CGTI)", "rack": None},
}
LOCAL_PADRAO = "Rack Principal do Datacenter LabZero (GTEC)"

# Texto "Fabricante / Modelo" da documentação -> (fabricante, modelo no NetBox).
MODELOS = {
    "HP ProLiant DL380 Gen10": ("HPE", "ProLiant DL380 Gen10"),
    "Dell EMC": ("Dell Inc.", "PowerEdge (modelo a confirmar - PVE)"),
    "Dell": ("Dell Inc.", "PowerEdge (modelo a confirmar - PBS)"),
    "MikroTik CRS504-4XQ-IN": ("MikroTik", "CRS504-4XQ-IN"),
    "MikroTik CRS317-1G-16S+RM": ("MikroTik", "CRS317-1G-16S+RM"),
    "MikroTik CRS354-48G-4S+2Q+RM": ("MikroTik", "CRS354-48G-4S+2Q+RM"),
    "Huawei S5735-L24T4X-A1": ("Huawei", "S5735-L24T4X-A1"),
    "Huawei (24x 1G RJ45 + 4x 10G SFP+)": ("Huawei", "S5735-L24T4X-A1"),
    "Huawei 4x10G + 24x1G": ("Huawei", "S5735-L24T4X-A1"),
    "QNAP TS-855X": ("QNAP", "TS-855X"),
}

# Nome usado na documentação de hardware -> nome do dispositivo no NetBox.
def nome_servidor(texto: str) -> str:
    """'PVE Node 01' -> 'pve01'; 'PBS Node 01' -> 'pbs01'."""
    m = re.match(r"\s*(PVE|PBS)\s+Node\s+(\d+)", texto, re.I)
    if m:
        return f"{m.group(1).lower()}{int(m.group(2)):02d}"
    return texto.strip().lower().replace(" ", "-")


NOME_NAS = "nas01"

# Funções (Device Roles): chave interna -> (nome, slug, cor)
FUNCOES = {
    "pve": ("Servidor Proxmox VE", "servidor-proxmox-ve", "ff9800"),
    "pbs": ("Servidor de Backup", "servidor-backup", "f44336"),
    "nas": ("Storage NAS", "storage-nas", "00bcd4"),
    "switch": ("Switch", "switch", "4caf50"),
    "vm": ("Máquina Virtual", "maquina-virtual", "9e9e9e"),
}

# Sistema operacional (Platform) por texto da documentação.
PLATAFORMAS = {
    "RouterOS v7": "RouterOS v7",
    "VRP (Versatile Routing Platform)": "Huawei VRP",
    "pve": "Proxmox VE",
    "pbs": "Proxmox Backup Server",
    "nas": "QNAP QTS",
}

CLUSTER_TIPO = "Proxmox VE"
CLUSTER_NOME = "gtec-cluster-producao"  # nome real não consta na documentação; ajuste se necessário

# Interfaces dos servidores, a partir do texto entre parênteses na tabela do switch.
# Cada regra: regex -> (nome da interface, tipo NetBox, LAG ou None, só gerência?)
INTERFACES_SERVIDOR = [
    (r"Interface Ceph (\d+)", ("ceph{0}", "25gbase-x-sfp28", "bond-ceph", False)),
    (r"Interface Prod (\d+)", ("prod{0}", "10gbase-x-sfpp", "bond-prod", False)),
    (r"Interface Backup (\d+)", ("backup{0}", "10gbase-x-sfpp", "bond-backup", False)),
    (r"Interface Ger[eê]ncia OS", ("mgmt", "1000base-t", None, False)),
    (r"Controladora iDRAC", ("bmc", "1000base-t", None, True)),
    (r"Porta 10G", ("eth-10g", "10gbase-t", None, False)),
    (r"Porta 2\.?5G", ("eth-2.5g", "2.5gbase-t", None, False)),
]


def tipo_porta_switch(nome: str, velocidade: str) -> str:
    """Tipo físico (choice do NetBox) de uma porta de switch."""
    n, v = nome.upper(), velocidade.upper()
    if "BREAKOUT" in n:
        return "25gbase-x-sfp28"
    if "QSFP28" in n:
        return "100gbase-x-qsfp28"
    if "QSFP+" in n:
        return "40gbase-x-qsfpp"
    if "SFP+" in n or "XGE" in n or "SFP+" in v:
        return "10gbase-x-sfpp"
    return "1000base-t"


def velocidade_kbps(texto: str) -> int | None:
    m = re.search(r"([\d.,]+)\s*Gbps", texto)
    if not m:
        return None
    return int(float(m.group(1).replace(",", ".")) * 1_000_000)


# Status da documentação -> status do NetBox
STATUS_PREFIXO = {
    "ativo": "active",
    "homologação": "active",
    "em definição": "reserved",
    "reserva": "reserved",
}
STATUS_VLAN = {
    "ativo": "active",
    "homologação": "active",
    "em definição": "reserved",
    "reserva": "reserved",
}

# Correções de VLAN. O padrão 802.1Q só aceita IDs de 1 a 4094, e a documentação usa
# 4100, 4101, 4103, 4104 e 4105 (o NetBox recusa esses números). Enquanto o GTEC não
# confirmar a numeração certa, essas VLANs ficam de fora e aparecem nos avisos.
# Para corrigir, preencha o dicionário, por exemplo (palpite, a confirmar):
#   VLAN_CORRECOES = {4100: 4000, 4101: 4001, 4103: 4003, 4105: 4004}
VLAN_CORRECOES: dict[int, int] = {}
