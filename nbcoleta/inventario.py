"""Inventário de alvos (quem coletar e como) e credenciais (lidas do ambiente / .env).

Fonte principal: o próprio NetBox. Cada dispositivo do site com plataforma conhecida e IP de gerência
(primary IPv4 ou OOB IP) vira um alvo. O arquivo alvos.toml (opcional) completa ou corrige isso:
informa IPs que ainda não estão no NetBox, troca o método (ssh/snmp), ignora um equipamento ou diz
como o nome real de uma porta corresponde ao nome cadastrado.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomllib

log = logging.getLogger("nbcoleta")

TIPOS = ("huawei", "mikrotik", "proxmox")
METODO_PADRAO = {"huawei": "ssh", "mikrotik": "ssh", "proxmox": "api"}


def tipo_da_plataforma(slug: str | None, nome: str | None = None) -> str | None:
    """Plataforma do NetBox -> tipo de coletor. 'huawei-vrp' -> huawei, 'routeros-v7' -> mikrotik."""
    t = f"{slug or ''} {nome or ''}".lower()
    if "vrp" in t or "huawei" in t:
        return "huawei"
    if "routeros" in t or "mikrotik" in t:
        return "mikrotik"
    if "proxmox-ve" in t or "proxmox ve" in t:
        return "proxmox"
    return None


@dataclass
class Alvo:
    nome: str
    tipo: str
    ip: str | None = None
    metodo: str = "ssh"
    porta: int | None = None
    interfaces: dict[str, str] = field(default_factory=dict)  # nome real -> nome no NetBox
    origem: str = "netbox"

    def porta_efetiva(self) -> int:
        if self.porta:
            return self.porta
        return {"ssh": 22, "snmp": 161, "api": 8006}[self.metodo]


def _ip_sem_mascara(obj: Any) -> str | None:
    if not obj:
        return None
    end = getattr(obj, "address", None) or (obj.get("address") if isinstance(obj, dict) else None)
    return end.split("/")[0] if end else None


def alvos_do_netbox(api: Any, site_slug: str) -> tuple[list[Alvo], list[str]]:
    """Lê do NetBox os dispositivos do site que têm plataforma conhecida."""
    alvos, avisos = [], []
    for dev in api.dcim.devices.filter(site=site_slug):
        plat = getattr(dev, "platform", None)
        tipo = tipo_da_plataforma(getattr(plat, "slug", None), getattr(plat, "name", None)) if plat else None
        if not tipo:
            continue
        ip = (_ip_sem_mascara(getattr(dev, "primary_ip4", None)) or _ip_sem_mascara(getattr(dev, "primary_ip", None))
              or _ip_sem_mascara(getattr(dev, "oob_ip", None)))
        alvos.append(Alvo(nome=dev.name, tipo=tipo, ip=ip, metodo=METODO_PADRAO[tipo]))
        if not ip:
            avisos.append(f"{dev.name}: sem IP de gerência no NetBox (primary IPv4/OOB); informe no alvos.toml")
    return alvos, avisos


def ler_alvos_toml(caminho: Path) -> tuple[dict, list[dict]]:
    dados = tomllib.loads(Path(caminho).read_text(encoding="utf-8"))
    return dados.get("padrao", {}), dados.get("alvo", [])


def combinar(alvos_nb: list[Alvo], caminho_toml: Path | None) -> tuple[list[Alvo], list[str]]:
    """Aplica o alvos.toml por cima do que veio do NetBox."""
    avisos: list[str] = []
    por_nome = {a.nome.lower(): a for a in alvos_nb}
    padrao: dict = {}
    entradas: list[dict] = []
    if caminho_toml:
        padrao, entradas = ler_alvos_toml(caminho_toml)
    for a in por_nome.values():
        if a.tipo in ("huawei", "mikrotik") and padrao.get("metodo_switch"):
            a.metodo = padrao["metodo_switch"]
    for e in entradas:
        nome = e.get("nome")
        if not nome:
            avisos.append("alvos.toml: entrada [[alvo]] sem 'nome' ignorada")
            continue
        a = por_nome.get(nome.lower())
        if e.get("ignorar"):
            por_nome.pop(nome.lower(), None)
            continue
        if a is None:
            tipo = e.get("tipo")
            if tipo not in TIPOS:
                avisos.append(f"alvos.toml: {nome} precisa de tipo = huawei | mikrotik | proxmox")
                continue
            metodo = METODO_PADRAO[tipo]
            if tipo != "proxmox" and padrao.get("metodo_switch"):
                metodo = padrao["metodo_switch"]
            a = por_nome[nome.lower()] = Alvo(nome=nome, tipo=tipo, metodo=metodo, origem="alvos.toml")
        if e.get("tipo") in TIPOS:
            a.tipo = e["tipo"]
        for campo in ("ip", "metodo", "porta"):
            if e.get(campo):
                setattr(a, campo, e[campo])
        a.interfaces.update({str(k): str(v) for k, v in (e.get("interfaces") or {}).items()})
    alvos = sorted(por_nome.values(), key=lambda x: (x.tipo, x.nome))
    for a in alvos:
        validos = ("api",) if a.tipo == "proxmox" else ("ssh", "snmp")
        if a.metodo not in validos:
            avisos.append(f"{a.nome}: método '{a.metodo}' inválido para {a.tipo}; usando {validos[0]}")
            a.metodo = validos[0]
    return alvos, avisos


# ---------------------------------------------------------------------------- credenciais
def _env(*nomes: str, padrao: str | None = None) -> str | None:
    for n in nomes:
        v = os.environ.get(n)
        if v:
            return v
    return padrao


def falso(valor: str | None) -> bool:
    return (valor or "").strip().lower() in ("0", "false", "nao", "não", "no")


@dataclass
class Credenciais:
    """Tudo vem de variáveis de ambiente (ou do .env). Nada disso é salvo em relatório ou JSON."""

    @staticmethod
    def ssh(tipo: str) -> dict:
        prefixo = tipo.upper()  # HUAWEI_SSH_USUARIO sobrepõe SSH_USUARIO
        return {
            "usuario": _env(f"{prefixo}_SSH_USUARIO", "SSH_USUARIO"),
            "senha": _env(f"{prefixo}_SSH_SENHA", "SSH_SENHA"),
            "chave": _env(f"{prefixo}_SSH_CHAVE", "SSH_CHAVE"),
        }

    @staticmethod
    def snmp(tipo: str) -> dict:
        p = tipo.upper()
        return {
            "versao": _env(f"{p}_SNMP_VERSAO", "SNMP_VERSAO", padrao="2c"),
            "comunidade": _env(f"{p}_SNMP_COMUNIDADE", "SNMP_COMUNIDADE"),
            "usuario_v3": _env(f"{p}_SNMP_V3_USUARIO", "SNMP_V3_USUARIO"),
            "auth_proto": _env(f"{p}_SNMP_V3_AUTH_PROTO", "SNMP_V3_AUTH_PROTO", padrao="SHA"),
            "auth_senha": _env(f"{p}_SNMP_V3_AUTH_SENHA", "SNMP_V3_AUTH_SENHA"),
            "priv_proto": _env(f"{p}_SNMP_V3_PRIV_PROTO", "SNMP_V3_PRIV_PROTO", padrao="AES"),
            "priv_senha": _env(f"{p}_SNMP_V3_PRIV_SENHA", "SNMP_V3_PRIV_SENHA"),
        }

    @staticmethod
    def proxmox() -> dict:
        return {
            "url": _env("PROXMOX_URL"),
            "token_id": _env("PROXMOX_TOKEN_ID"),
            "token_segredo": _env("PROXMOX_TOKEN_SECRET"),
            "verificar_ssl": not falso(_env("PROXMOX_VERIFY_SSL", padrao="true")),
        }
