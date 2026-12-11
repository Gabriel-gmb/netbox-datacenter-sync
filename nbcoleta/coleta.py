"""Orquestra a coleta: para cada alvo, abre o transporte certo, roda o coletor e junta tudo numa Coleta."""

from __future__ import annotations

import logging
import socket
import time
from pathlib import Path

from .coletores import huawei, mikrotik, proxmox, snmp
from .inventario import Alvo, Credenciais
from .modelo import Coleta, DispositivoColetado
from .transporte import ErroColeta, ExecutorGravado, ExecutorProxmox, ExecutorQueGrava, ExecutorSNMP, ExecutorSSH

log = logging.getLogger("nbcoleta")


def abrir_executor(alvo: Alvo, simular: Path | None = None, gravar: Path | None = None):
    """Cria o executor do alvo. Com `simular`, lê respostas gravadas em simular/<nome>/."""
    if simular is not None:
        pasta = Path(simular) / ("proxmox" if alvo.tipo == "proxmox" else alvo.nome)
        ex = ExecutorGravado(pasta)
    elif alvo.tipo == "proxmox":
        c = Credenciais.proxmox()
        url = c["url"] or f"https://{alvo.ip}:{alvo.porta_efetiva()}"
        ex = ExecutorProxmox(url, c["token_id"], c["token_segredo"], c["verificar_ssl"])
    elif not alvo.ip:
        raise ErroColeta("sem IP de gerência")
    elif alvo.metodo == "snmp":
        ex = ExecutorSNMP(alvo.ip, porta=alvo.porta_efetiva(), **Credenciais.snmp(alvo.tipo))
    else:
        c = Credenciais.ssh(alvo.tipo)
        if not c["usuario"] or not (c["senha"] or c["chave"]):
            raise ErroColeta(f"defina SSH_USUARIO e SSH_SENHA (ou SSH_CHAVE) para {alvo.tipo}")
        ex = ExecutorSSH(alvo.tipo, alvo.ip, c["usuario"], c["senha"], c["chave"], porta=alvo.porta_efetiva())
    if gravar is not None:
        ex = ExecutorQueGrava(ex, Path(gravar) / ("proxmox" if alvo.tipo == "proxmox" else alvo.nome))
    return ex


def coletar_alvo(alvo: Alvo, simular: Path | None = None, gravar: Path | None = None) -> DispositivoColetado:
    try:
        ex = abrir_executor(alvo, simular, gravar)
    except ErroColeta as e:
        return DispositivoColetado(nome=alvo.nome, tipo=alvo.tipo, metodo=alvo.metodo, ip_gerencia=alvo.ip,
                                   erros=[str(e)])
    try:
        if alvo.metodo == "snmp":
            return snmp.coletar(ex, alvo.nome, alvo.ip, tipo_equip=alvo.tipo)
        if alvo.tipo == "huawei":
            return huawei.coletar(ex, alvo.nome, alvo.ip)
        return mikrotik.coletar(ex, alvo.nome, alvo.ip)
    finally:
        ex.fechar()


def executar_coleta(alvos: list[Alvo], simular: Path | None = None, gravar: Path | None = None) -> Coleta:
    coleta = Coleta()
    switches = [a for a in alvos if a.tipo in ("huawei", "mikrotik")]
    nos_proxmox = [a for a in alvos if a.tipo == "proxmox"]

    for a in switches:
        log.info("-> %-24s %-8s %-4s %s", a.nome, a.tipo, a.metodo, a.ip or "(sem IP)")
        inicio = time.monotonic()
        d = coletar_alvo(a, simular, gravar)
        coleta.dispositivos.append(d)
        if d.erros:
            for e in d.erros:
                log.warning("   [ERRO] %s", e)
        log.info("   %d interfaces, %d IPs, %d VLANs, %d vizinhos LLDP (%.1fs)", len(d.interfaces), len(d.ips),
                 len(d.vlans), len(d.vizinhos), time.monotonic() - inicio)

    if nos_proxmox:
        # Basta um nó responder: a API do cluster devolve todos os nós e VMs.
        erros = []
        for a in nos_proxmox:
            if simular is None and not a.ip and not Credenciais.proxmox()["url"]:
                continue
            log.info("-> Proxmox via %s", Credenciais.proxmox()["url"] or a.ip or a.nome)
            try:
                ex = abrir_executor(a, simular, gravar)
                try:
                    proxmox.coletar(ex, coleta)
                finally:
                    ex.fechar()
                break
            except ErroColeta as e:
                erros.append(f"{a.nome}: {e}")
                log.warning("   [ERRO] %s", e)
        else:
            coleta.avisos.append("Proxmox: nenhum nó respondeu. " + "; ".join(erros) if erros
                                 else "Proxmox: nenhum nó com IP de gerência (defina PROXMOX_URL ou o IP no alvos.toml)")
        hosts = [d for d in coleta.dispositivos if d.tipo == "proxmox"]
        if hosts:
            log.info("   %d hosts, %d VMs/contêineres", len(hosts), len(coleta.vms))
        # Nós que estão no NetBox mas não apareceram na API (nome diferente?)
        vistos = {d.nome.lower() for d in hosts}
        for a in nos_proxmox:
            if hosts and a.nome.lower() not in vistos:
                coleta.avisos.append(f"Proxmox: {a.nome} está no NetBox mas não aparece em /nodes (nome diferente?)")
    return coleta


# ---------------------------------------------------------------------------- teste de alcance
def _porta_tcp_aberta(ip: str, porta: int, timeout: float = 3.0) -> str:
    try:
        with socket.create_connection((ip, porta), timeout=timeout):
            return "aberta"
    except TimeoutError:
        return "sem resposta (filtrada?)"
    except ConnectionRefusedError:
        return "recusada"
    except OSError as e:
        return f"erro: {e.strerror or e}"


def testar_acesso(alvos: list[Alvo]) -> list[tuple[str, str, str, str, str]]:
    """Para cada alvo: (nome, ip, método/porta, alcance, login). Não grava nada em lugar nenhum."""
    linhas = []
    for a in alvos:
        ip = a.ip or (Credenciais.proxmox()["url"] if a.tipo == "proxmox" else None)
        if not ip:
            linhas.append((a.nome, "-", a.metodo, "sem IP", "-"))
            continue
        porta = a.porta_efetiva()
        if a.metodo == "snmp":
            alcance = "UDP (testado no login)"
        else:
            alvo_ip = a.ip or ip.split("//")[-1].split(":")[0]
            alcance = f"TCP {porta} " + _porta_tcp_aberta(alvo_ip, porta)
        login = "-"
        if a.metodo == "snmp" or "aberta" in alcance:
            try:
                ex = abrir_executor(a)
                try:
                    if a.tipo == "proxmox":
                        versao = ex.executar("/version") or {}
                        login = f"ok (PVE {versao.get('version', '?')})"
                    elif a.metodo == "snmp":
                        r = snmp.ler_walk(ex.executar(snmp.OID["sysName"]))
                        login = f"ok (sysName {next(iter(r.values()), ('', '?'))[1]})" if r else "sem resposta"
                    elif a.tipo == "huawei":
                        r = ex.executar("#prompt")
                        login = f"ok ({huawei.ler_sysname(r) or 'conectado'})"
                    else:
                        r = ex.executar("/system identity print")
                        login = f"ok ({mikrotik.ler_chave_valor(r).get('name', 'conectado')})"
                finally:
                    ex.fechar()
            except ErroColeta as e:
                login = f"FALHOU: {e}"
        linhas.append((a.nome, a.ip or ip, f"{a.metodo}/{porta}", alcance, login))
    return linhas
