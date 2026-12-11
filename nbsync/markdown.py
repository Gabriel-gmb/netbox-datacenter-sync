"""Leitura de tabelas Markdown (formato GitHub) usadas na documentação do datacenter."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_SEPARADOR = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


@dataclass
class Tabela:
    cabecalho: list[str]
    linhas: list[dict[str, str]] = field(default_factory=list)
    secao: str = ""  # último título (#, ##, ###) antes da tabela

    def coluna(self, *candidatos: str) -> str | None:
        """Devolve o nome real da coluna cujo texto contém um dos candidatos (sem diferenciar maiúsculas)."""
        for cand in candidatos:
            for col in self.cabecalho:
                if cand.lower() in col.lower():
                    return col
        return None


def limpar(celula: str) -> str:
    """Remove formatação Markdown (negrito, itálico, crases) e espaços extras."""
    txt = celula.replace("**", "").replace("`", "")
    txt = re.sub(r"(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"\1", txt)  # *itálico*
    txt = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", txt)  # [texto](link)
    return re.sub(r"[ \t]+", " ", txt).strip()


def partes(celula: str) -> list[str]:
    """Divide uma célula que usa <br> para várias linhas."""
    return [limpar(p) for p in re.split(r"<br\s*/?>", celula, flags=re.I) if limpar(p)]


def _celulas(linha: str) -> list[str]:
    linha = linha.strip()
    if linha.startswith("|"):
        linha = linha[1:]
    if linha.endswith("|"):
        linha = linha[:-1]
    return [c.strip() for c in linha.split("|")]


def tabelas(texto: str) -> list[Tabela]:
    """Extrai todas as tabelas de um texto Markdown, ignorando blocos de código."""
    resultado: list[Tabela] = []
    linhas = texto.splitlines()
    secao = ""
    em_codigo = False
    i = 0
    while i < len(linhas):
        linha = linhas[i]
        if linha.strip().startswith("```"):
            em_codigo = not em_codigo
            i += 1
            continue
        if em_codigo:
            i += 1
            continue
        if linha.lstrip().startswith("#"):
            secao = linha.lstrip("# ").strip()
        if (
            linha.strip().startswith("|")
            and i + 1 < len(linhas)
            and _SEPARADOR.match(linhas[i + 1].strip())
        ):
            cab = [limpar(c) for c in _celulas(linha)]
            tab = Tabela(cabecalho=cab, secao=secao)
            i += 2
            while i < len(linhas) and linhas[i].strip().startswith("|"):
                cels = _celulas(linhas[i])
                cels += [""] * (len(cab) - len(cels))
                tab.linhas.append(dict(zip(cab, cels)))  # células cruas (sem limpar)
                i += 1
            resultado.append(tab)
            continue
        i += 1
    return resultado
