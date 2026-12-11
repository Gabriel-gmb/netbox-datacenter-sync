#!/usr/bin/env python3
"""Coleta o inventário direto dos equipamentos (Proxmox, Huawei, MikroTik) e atualiza o NetBox.

Por padrão roda em modo de simulação (dry-run): mostra o que seria criado ou alterado e não
grava nada. Para gravar, use --aplicar. Nunca apaga nada no NetBox.

Exemplos:
    python coletar.py --testar-acesso                         # só testa alcance e login em cada equipamento
    python coletar.py                                         # coleta e compara com o NetBox (dry-run)
    python coletar.py --relatorio relatorio-coleta.md         # idem, salvando o relatório
    python coletar.py --aplicar                               # coleta e grava no NetBox
    python coletar.py --salvar-coleta coleta.json --sem-netbox --alvos alvos.toml   # só coleta
    python coletar.py --carregar-coleta coleta.json           # usa uma coleta salva (sem acessar equipamentos)
    python coletar.py --sem-netbox --alvos exemplos/alvos.exemplo.toml --simular testes/dados/coleta
                                                              # demonstração sem rede nenhuma
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from nbcoleta import __version__
from nbcoleta.aplicador import ETAPAS, Aplicador, OpcoesAplicacao, relatorio_markdown
from nbcoleta.coleta import executar_coleta, testar_acesso
from nbcoleta.inventario import Alvo, alvos_do_netbox, combinar
from nbcoleta.modelo import Coleta
from nbsync.netbox import ClienteNetBox
from sincronizar import carregar_env

log = logging.getLogger("nbcoleta")


def argumentos(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modo = p.add_mutually_exclusive_group()
    modo.add_argument("--aplicar", action="store_true", help="grava as mudanças no NetBox")
    modo.add_argument("--dry-run", "--check", action="store_true", help="só simula (padrão)")
    modo.add_argument("--testar-acesso", action="store_true",
                      help="só testa se a VM alcança cada equipamento e se o login funciona")
    p.add_argument("--sem-netbox", action="store_true",
                   help="não conecta ao NetBox: alvos só do alvos.toml, e mostra tudo como se fosse novo")
    p.add_argument("--alvos", metavar="ARQ", default=os.environ.get("COLETA_ALVOS"),
                   help="arquivo TOML que completa/corrige o inventário de alvos (ver exemplos/alvos.exemplo.toml)")
    p.add_argument("--apenas", metavar="NOMES", help="coleta só estes equipamentos (separados por vírgula)")
    p.add_argument("--etapas", default=",".join(ETAPAS),
                   help=f"etapas de gravação separadas por vírgula (padrão: todas). Opções: {', '.join(ETAPAS)}")
    p.add_argument("--criar-interfaces", action="store_true",
                   help="cria no NetBox as portas físicas que existem no equipamento e faltam no NetBox")
    p.add_argument("--renomear-interfaces", action="store_true",
                   help="renomeia as interfaces do NetBox para o nome real do equipamento")
    p.add_argument("--salvar-coleta", metavar="ARQ", help="salva o que foi coletado em JSON (sem senhas)")
    p.add_argument("--carregar-coleta", metavar="ARQ", help="não acessa os equipamentos: usa uma coleta salva")
    p.add_argument("--simular", metavar="DIR",
                   help="lê respostas gravadas em DIR/<equipamento>/ em vez de conectar (testes e demonstração)")
    p.add_argument("--gravar-respostas", metavar="DIR",
                   help="salva as respostas brutas de cada equipamento em DIR (para ajustar os leitores)")
    p.add_argument("--relatorio", metavar="ARQ", help="salva um relatório Markdown")
    p.add_argument("--env-file", default=".env", help="arquivo com variáveis de ambiente (padrão: .env)")
    p.add_argument("-v", "--verbose", action="store_true", help="mostra também os objetos sem mudança")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args(argv)


def conectar_netbox():
    url, token = os.environ.get("NETBOX_URL"), os.environ.get("NETBOX_TOKEN")
    if not url or not token:
        log.error("Defina NETBOX_URL e NETBOX_TOKEN (no ambiente ou no .env), ou use --sem-netbox.")
        sys.exit(2)
    import pynetbox

    api = pynetbox.api(url, token=token)
    api.http_session.verify = os.environ.get("NETBOX_VERIFY_SSL", "true").lower() not in ("0", "false", "nao", "não")
    try:
        status = api.status()
    except Exception as e:  # noqa: BLE001
        log.error("Não foi possível conectar ao NetBox em %s: %s", url, e)
        sys.exit(3)
    log.info("Conectado ao NetBox %s em %s", status.get("netbox-version", "?"), url)
    return api


def montar_alvos(args, api, site: str) -> list[Alvo]:
    alvos_nb, avisos = ([], []) if api is None else alvos_do_netbox(api, site)
    alvos, avisos2 = combinar(alvos_nb, Path(args.alvos) if args.alvos else None)
    if args.apenas:
        nomes = {n.strip().lower() for n in args.apenas.split(",") if n.strip()}
        alvos = [a for a in alvos if a.nome.lower() in nomes]
    for a in avisos + avisos2:
        log.warning("  [AVISO] %s", a)
    log.info("Alvos: %d (%s)", len(alvos), ", ".join(f"{a.nome}/{a.metodo}" for a in alvos) or "nenhum")
    return alvos


def main(argv: list[str] | None = None) -> int:
    args = argumentos(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")
    logging.getLogger("nbsync").setLevel(logging.DEBUG if args.verbose else logging.INFO)
    for ruidoso in ("paramiko", "netmiko", "urllib3"):
        logging.getLogger(ruidoso).setLevel(logging.WARNING)
    carregar_env(Path(args.env_file))
    site = os.environ.get("NETBOX_SITE_SLUG", "ifro-pvh-zona-norte")

    etapas = tuple(e.strip() for e in args.etapas.split(",") if e.strip())
    if set(etapas) - set(ETAPAS):
        log.error("Etapas desconhecidas: %s", ", ".join(sorted(set(etapas) - set(ETAPAS))))
        return 2
    if args.sem_netbox and args.aplicar:
        log.error("--aplicar precisa do NetBox; tire o --sem-netbox.")
        return 2

    api = None if args.sem_netbox else conectar_netbox()

    # 1. Coleta
    if args.carregar_coleta:
        coleta = Coleta.de_dict(json.loads(Path(args.carregar_coleta).read_text(encoding="utf-8")))
        alvos = combinar([], Path(args.alvos) if args.alvos else None)[0]
        log.info("Coleta carregada de %s (feita em %s)", args.carregar_coleta, coleta.data)
    else:
        alvos = montar_alvos(args, api, site)
        if not alvos:
            log.error("Nenhum alvo. Cadastre plataforma e IP de gerência no NetBox ou use --alvos.")
            return 2
        if args.testar_acesso:
            linhas = testar_acesso(alvos)
            larg = [max(len(str(l[k])) for l in linhas + [("Equipamento", "IP", "Método", "Alcance", "Login")])
                    for k in range(5)]
            for l in [("Equipamento", "IP", "Método", "Alcance", "Login"), *linhas]:
                log.info("  ".join(str(c).ljust(larg[k]) for k, c in enumerate(l)))
            return 0 if all(l[4].startswith("ok") for l in linhas) else 1
        log.info("=== Coletando ===")
        coleta = executar_coleta(alvos, Path(args.simular) if args.simular else None,
                                 Path(args.gravar_respostas) if args.gravar_respostas else None)
    log.info("Coletado: %s", ", ".join(f"{k}={v}" for k, v in coleta.resumo().items()))
    if args.salvar_coleta:
        Path(args.salvar_coleta).write_text(json.dumps(coleta.para_dict(), ensure_ascii=False, indent=2),
                                            encoding="utf-8")
        log.info("Coleta salva em %s", args.salvar_coleta)

    # 2. Comparação/gravação no NetBox
    cliente = ClienteNetBox(api, dry_run=not args.aplicar)
    opcoes = OpcoesAplicacao(site_slug=site, cluster_nome=os.environ.get("NETBOX_CLUSTER", "gtec-cluster-producao"),
                             criar_interfaces=args.criar_interfaces, renomear_interfaces=args.renomear_interfaces,
                             etapas=etapas,
                             vlans_ignoradas=frozenset(int(v) for v in os.environ.get("COLETA_VLANS_IGNORADAS", "1")
                                                       .replace(",", " ").split() if v.isdigit()))
    log.info("=== %s ===", "APLICANDO no NetBox" if args.aplicar else "SIMULAÇÃO (nada será gravado)")
    aplicador = Aplicador(cliente, coleta, {a.nome: a for a in alvos}, opcoes)
    aplicador.executar()

    log.info("\n=== Resumo ===")
    for k, n in sorted(cliente.contagem.items()):
        if args.verbose or not k.startswith("ok "):
            log.info("  %-45s %d", k, n)
    log.info("  %-45s %d", "objetos já corretos (sem mudança)",
             sum(n for k, n in cliente.contagem.items() if k.startswith("ok ")))
    a = aplicador.achados
    for titulo, itens in (("Equipamentos fora do NetBox", a.nao_cadastrados),
                          ("Portas sem correspondente no NetBox", a.interfaces_faltando),
                          ("Nomes diferentes", a.nomes_diferentes), ("Divergências", a.divergencias),
                          ("Conflitos de IP", a.conflitos_ip), ("LLDP sem cabo", a.lldp_nao_resolvido),
                          ("VMs não vistas", a.vms_nao_vistas), ("Avisos", a.avisos + coleta.avisos)):
        if itens:
            log.info("\n--- %s (%d) ---", titulo, len(itens))
            for x in itens[:15]:
                log.info("  - %s", x)
            if len(itens) > 15:
                log.info("  ... mais %d (veja o relatório)", len(itens) - 15)
    modo = "aplicar" if args.aplicar else ("dry-run sem NetBox" if api is None else "dry-run")
    if args.relatorio:
        Path(args.relatorio).write_text(relatorio_markdown(coleta, cliente, a, modo), encoding="utf-8")
        log.info("\nRelatório salvo em %s", args.relatorio)
    if not args.aplicar:
        log.info("\nNada foi gravado. Revise a saída e rode de novo com --aplicar para gravar.")
    return 1 if cliente.erros else 0


if __name__ == "__main__":
    sys.exit(main())
