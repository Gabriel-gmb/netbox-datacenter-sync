"""Como falar com os equipamentos: SSH (netmiko), SNMP (snmpbulkwalk do net-snmp) e HTTPS (API do Proxmox).

Cada coletor recebe um "executor" e só chama `executor.executar(comando)`. Isso permite:
- testar os coletores com respostas gravadas, sem acesso aos equipamentos (ExecutorGravado);
- gravar as respostas reais num diretório para depurar depois (ExecutorQueGrava, --gravar-respostas).
Nenhuma senha é escrita em log, relatório ou arquivo de respostas.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("nbcoleta")


class ErroColeta(Exception):
    """Falha de conexão, autenticação ou comando em um equipamento."""


class Executor(Protocol):
    def executar(self, comando: str) -> Any: ...

    def fechar(self) -> None: ...


def nome_arquivo(comando: str) -> str:
    """'/interface print terse without-paging' -> 'interface_print_terse_without-paging'."""
    s = re.sub(r"[^A-Za-z0-9.-]+", "_", comando).strip("_")
    return s[:120] or "vazio"


# ---------------------------------------------------------------------------- SSH
class ExecutorSSH:
    """Abre uma sessão SSH com o netmiko e roda comandos de leitura (display/print)."""

    TIPOS_NETMIKO = {"huawei": "huawei", "mikrotik": "mikrotik_routeros"}

    def __init__(self, tipo: str, host: str, usuario: str, senha: str | None = None,
                 chave: str | None = None, porta: int = 22, timeout: int = 20):
        try:
            from netmiko import ConnectHandler  # importado aqui: os testes não precisam do netmiko
        except ImportError as e:  # pragma: no cover
            raise ErroColeta("biblioteca netmiko não instalada (pip install -r requirements.txt)") from e
        parametros = {
            "device_type": self.TIPOS_NETMIKO[tipo], "host": host, "port": porta, "username": usuario,
            "timeout": timeout, "conn_timeout": timeout, "auth_timeout": timeout,
            "fast_cli": False,
        }
        if chave:
            parametros.update(use_keys=True, key_file=chave)
        if senha:
            parametros["password"] = senha
        try:
            self.conexao = ConnectHandler(**parametros)
        except Exception as e:
            raise ErroColeta(f"SSH {host}:{porta}: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}") from e

    def executar(self, comando: str) -> str:
        try:
            if comando == "#prompt":  # pseudo-comando: devolve o prompt, ex.: <SW-Campus01>
                return self.conexao.find_prompt()
            return self.conexao.send_command(comando, read_timeout=90)
        except Exception as e:
            raise ErroColeta(f"comando '{comando}': {e}") from e

    def fechar(self) -> None:
        try:
            self.conexao.disconnect()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------- SNMP
class ExecutorSNMP:
    """Roda `snmpbulkwalk` (pacote Debian 'snmp') e devolve o texto com OIDs numéricos.

    O comando recebido é o OID a percorrer, ex.: '.1.3.6.1.2.1.2.2.1.2'.
    """

    def __init__(self, host: str, versao: str = "2c", comunidade: str | None = None,
                 usuario_v3: str | None = None, auth_proto: str = "SHA", auth_senha: str | None = None,
                 priv_proto: str = "AES", priv_senha: str | None = None, timeout: int = 3, porta: int = 161):
        if not shutil.which("snmpbulkwalk"):
            raise ErroColeta("comando snmpbulkwalk não encontrado (sudo apt install snmp)")
        self.host = f"{host}:{porta}" if porta != 161 else host
        base = ["snmpbulkwalk", "-On", "-Oe", "-t", str(timeout), "-r", "1", "-Cr25"]
        if versao == "3":
            if not usuario_v3:
                raise ErroColeta("SNMPv3 sem usuário (SNMP_V3_USUARIO)")
            nivel = "authPriv" if priv_senha else "authNoPriv" if auth_senha else "noAuthNoPriv"
            base += ["-v3", "-l", nivel, "-u", usuario_v3]
            if auth_senha:
                base += ["-a", auth_proto, "-A", auth_senha]
            if priv_senha:
                base += ["-x", priv_proto, "-X", priv_senha]
        else:
            if not comunidade:
                raise ErroColeta("SNMP v2c sem comunidade (SNMP_COMUNIDADE)")
            base += ["-v2c", "-c", comunidade]
        self._base = base

    def executar(self, comando: str) -> str:
        try:
            r = subprocess.run([*self._base, self.host, comando], capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired as e:
            raise ErroColeta(f"SNMP {self.host} {comando}: tempo esgotado") from e
        if r.returncode != 0 and not r.stdout:
            erro = (r.stderr or "").strip().splitlines()
            raise ErroColeta(f"SNMP {self.host} {comando}: {erro[-1] if erro else 'falhou'}")
        return r.stdout

    def fechar(self) -> None:
        pass


# ---------------------------------------------------------------------------- Proxmox
class ExecutorProxmox:
    """GET na API REST do Proxmox VE (porta 8006) com token de API somente leitura.

    O comando é o caminho da API sem o prefixo, ex.: '/nodes' ou '/cluster/resources?type=vm'.
    Devolve o conteúdo de "data" já decodificado do JSON.
    """

    def __init__(self, url: str, token_id: str, token_segredo: str, verificar_ssl: bool = True,
                 timeout: int = 20):
        import requests  # vem junto com o pynetbox

        if not token_id or not token_segredo:
            raise ErroColeta("defina PROXMOX_TOKEN_ID e PROXMOX_TOKEN_SECRET")
        self.base = url.rstrip("/") + "/api2/json"
        self.sessao = requests.Session()
        self.sessao.headers["Authorization"] = f"PVEAPIToken={token_id}={token_segredo}"
        self.sessao.verify = verificar_ssl
        self.timeout = timeout
        if not verificar_ssl:
            try:
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            except Exception:  # noqa: BLE001
                pass

    def executar(self, comando: str) -> Any:
        try:
            r = self.sessao.get(self.base + comando, timeout=self.timeout)
        except Exception as e:
            raise ErroColeta(f"Proxmox {self.base}{comando}: {type(e).__name__}") from e
        if r.status_code != 200:
            raise ErroColeta(f"Proxmox {comando}: HTTP {r.status_code} {r.reason}")
        return r.json().get("data")

    def fechar(self) -> None:
        self.sessao.close()


# ---------------------------------------------------------------------------- respostas gravadas
class ExecutorGravado:
    """Lê respostas de arquivos em vez de conectar. Usado nos testes e com --simular DIR.

    Arquivos: DIR/<nome_arquivo(comando)>.txt (SSH/SNMP) ou .json (Proxmox).
    Comando sem arquivo gera ErroColeta, como aconteceria com um comando que falhou no equipamento.
    """

    def __init__(self, pasta: Path):
        self.pasta = Path(pasta)
        if not self.pasta.is_dir():
            raise ErroColeta(f"pasta de respostas simuladas não encontrada: {self.pasta}")

    def executar(self, comando: str) -> Any:
        base = self.pasta / nome_arquivo(comando)
        if base.with_suffix(".json").is_file():
            return json.loads(base.with_suffix(".json").read_text(encoding="utf-8"))
        if base.with_suffix(".txt").is_file():
            return base.with_suffix(".txt").read_text(encoding="utf-8")
        raise ErroColeta(f"sem resposta gravada para '{comando}' em {self.pasta}")

    def fechar(self) -> None:
        pass


class ExecutorQueGrava:
    """Repassa para outro executor e salva cada resposta em DIR (para depurar os leitores depois)."""

    def __init__(self, interno: Executor, pasta: Path):
        self.interno = interno
        self.pasta = Path(pasta)
        self.pasta.mkdir(parents=True, exist_ok=True)

    def executar(self, comando: str) -> Any:
        resposta = self.interno.executar(comando)
        base = self.pasta / nome_arquivo(comando)
        if isinstance(resposta, str):
            base.with_suffix(".txt").write_text(resposta, encoding="utf-8")
        else:
            base.with_suffix(".json").write_text(json.dumps(resposta, ensure_ascii=False, indent=2),
                                                 encoding="utf-8")
        return resposta

    def fechar(self) -> None:
        self.interno.fechar()
