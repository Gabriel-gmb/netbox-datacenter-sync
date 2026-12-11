#!/usr/bin/env python3
"""Sincroniza o inventário do NetBox com o repositório GTEC-IFRO/documentacao_datacenter.

Por padrão roda em modo de simulação (dry-run): mostra o que seria criado ou alterado
e não grava nada. Para gravar, use --aplicar.

Exemplos:
    python sincronizar.py --repo ~/documentacao_datacenter --offline     # só lê a documentação
    python sincronizar.py --repo ~/documentacao_datacenter               # compara com o NetBox (dry-run)
    python sincronizar.py --repo ~/documentacao_datacenter --aplicar     # grava no NetBox
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from nbsync import __version__
from nbsync.extrator import Extrator
from nbsync.netbox import ClienteNetBox
from nbsync.sincronizador import Opcoes, Sincronizador

ETAPAS = ("base", "dispositivos", "interfaces", "cabos", "ipam", "vms")
log = logging.getLogger("nbsync")


def carregar_env(caminho: Path) -> None:
    """Lê um arquivo .env simples (CHAVE=valor). Variáveis já definidas no ambiente têm prioridade."""
    if not caminho.is_file():
        return
    for linha in caminho.read_text(encoding="utf-8").splitlines():
        linha = linha.strip()
        if not linha or linha.startswith("#") or "=" not in linha:
            continue
        chave, _, valor = linha.partition("=")
        os.environ.setdefault(chave.strip(), valor.strip().strip('"').strip("'"))


def argumentos(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default=None,
                   help="pasta local do repositório documentacao_datacenter (ou variável DOCS_REPO)")
    modo = p.add_mutually_exclusive_group()
    modo.add_argument("--aplicar", action="store_true", help="grava as mudanças no NetBox")
    modo.add_argument("--dry-run", "--check", action="store_true",
                      help="só simula (padrão; a opção existe para deixar explícito)")
    modo.add_argument("--offline", action="store_true",
                      help="não conecta ao NetBox: lista tudo que seria criado a partir da documentação")
    p.add_argument("--git-pull", action="store_true", help="roda 'git pull --ff-only' no repositório antes")
    p.add_argument("--etapas", default=",".join(ETAPAS),
                   help=f"etapas separadas por vírgula (padrão: todas). Opções: {', '.join(ETAPAS)}")
    p.add_argument("--incluir-vms-planejadas", action="store_true",
                   help="cria as VMs de exemplo dos arquivos docs/iac com status 'planned'")
    p.add_argument("--status-dispositivos", default=None,
                   choices=["active", "planned", "staged", "offline"],
                   help="status dos dispositivos físicos no NetBox (padrão: active)")
    p.add_argument("--exportar-json", metavar="ARQ", help="salva o modelo extraído da documentação em JSON")
    p.add_argument("--relatorio", metavar="ARQ", help="salva um relatório Markdown com contagens e avisos")
    p.add_argument("--env-file", default=".env", help="arquivo com variáveis de ambiente (padrão: .env)")
    p.add_argument("-v", "--verbose", action="store_true", help="mostra também os objetos sem mudança")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args(argv)


def conectar(args: argparse.Namespace):
    if args.offline:
        return None
    url, token = os.environ.get("NETBOX_URL"), os.environ.get("NETBOX_TOKEN")
    if not url or not token:
        log.error("Defina NETBOX_URL e NETBOX_TOKEN (no ambiente ou no arquivo .env), ou use --offline.")
        sys.exit(2)
    import pynetbox  # importado aqui para o modo --offline funcionar sem a biblioteca

    api = pynetbox.api(url, token=token)
    verificar = os.environ.get("NETBOX_VERIFY_SSL", "true").lower() not in ("0", "false", "nao", "não")
    api.http_session.verify = verificar
    try:
        status = api.status()
    except Exception as e:  # noqa: BLE001
        log.error("Não foi possível conectar ao NetBox em %s: %s", url, e)
        sys.exit(3)
    log.info("Conectado ao NetBox %s em %s", status.get("netbox-version", "?"), url)
    return api


def relatorio(caminho: str, args, modelo, cliente, repo: Path) -> None:
    linhas = [
        "# Relatório da sincronização NetBox x documentacao_datacenter", "",
        f"- Data: {datetime.now():%d/%m/%Y %H:%M}",
        f"- Modo: {'aplicar' if args.aplicar else 'offline' if args.offline else 'dry-run'}",
        f"- Repositório: `{repo}`", "",
        "## Lido da documentação", "",
        *[f"- {k}: {v}" for k, v in modelo.resumo().items() if k != "avisos"], "",
        "## Operações no NetBox", "",
        *[f"- {k}: {v}" for k, v in sorted(cliente.contagem.items())], "",
        f"## Avisos sobre a documentação ({len(modelo.avisos)})", "",
        *[f"- {a}" for a in modelo.avisos], "",
    ]
    if cliente.erros:
        linhas += [f"## Erros ({len(cliente.erros)})", "", *[f"- {e}" for e in cliente.erros], ""]
    Path(caminho).write_text("\n".join(linhas), encoding="utf-8")
    log.info("Relatório salvo em %s", caminho)


def main(argv: list[str] | None = None) -> int:
    args = argumentos(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")
    carregar_env(Path(args.env_file))
    # Os padrões vêm do ambiente/.env, que só é carregado depois de ler os argumentos.
    args.repo = args.repo or os.environ.get("DOCS_REPO", "documentacao_datacenter")
    args.status_dispositivos = args.status_dispositivos or os.environ.get("NETBOX_STATUS_DISPOSITIVOS", "active")

    repo = Path(args.repo).expanduser().resolve()
    if args.git_pull:
        log.info("Atualizando %s (git pull --ff-only)", repo)
        subprocess.run(["git", "-C", str(repo), "pull", "--ff-only"], check=True)

    modelo = Extrator(repo).extrair()
    log.info("Documentação lida: %s", ", ".join(f"{k}={v}" for k, v in modelo.resumo().items()))
    if args.exportar_json:
        Path(args.exportar_json).write_text(json.dumps(modelo.para_dict(), ensure_ascii=False, indent=2),
                                            encoding="utf-8")
        log.info("Modelo salvo em %s", args.exportar_json)

    etapas = tuple(e.strip() for e in args.etapas.split(",") if e.strip())
    invalidas = set(etapas) - set(ETAPAS)
    if invalidas:
        log.error("Etapas desconhecidas: %s", ", ".join(sorted(invalidas)))
        return 2

    api = conectar(args)
    cliente = ClienteNetBox(api, dry_run=not args.aplicar)
    opcoes = Opcoes(
        site_slug=os.environ.get("NETBOX_SITE_SLUG", "ifro-pvh-zona-norte"),
        site_nome=os.environ.get("NETBOX_SITE_NOME", "IFRO Campus Porto Velho Zona Norte"),
        status_dispositivos=args.status_dispositivos,
        incluir_vms_planejadas=args.incluir_vms_planejadas,
        etapas=etapas,
    )
    titulo = "APLICANDO no NetBox" if args.aplicar else "SIMULAÇÃO (nada será gravado)"
    log.info("=== %s ===", titulo)
    Sincronizador(cliente, modelo, opcoes).executar()

    log.info("\n=== Resumo ===")
    for chave, n in sorted(cliente.contagem.items()):
        if args.verbose or not chave.startswith("ok "):
            log.info("  %-45s %d", chave, n)
    sem_mudanca = sum(n for k, n in cliente.contagem.items() if k.startswith("ok "))
    log.info("  %-45s %d", "objetos já corretos (sem mudança)", sem_mudanca)
    if modelo.avisos:
        log.info("\n=== Avisos sobre a documentação (%d) ===", len(modelo.avisos))
        for a in modelo.avisos:
            log.info("  - %s", a)
    if args.relatorio:
        relatorio(args.relatorio, args, modelo, cliente, repo)
    if not args.aplicar:
        log.info("\nNada foi gravado. Revise a saída e rode de novo com --aplicar para gravar.")
    return 1 if cliente.erros else 0


if __name__ == "__main__":
    sys.exit(main())
