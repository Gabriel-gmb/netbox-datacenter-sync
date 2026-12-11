"""Extrai do repositório documentacao_datacenter um modelo neutro do inventário.

O extrator só lê arquivos. Ele não fala com o NetBox: isso permite revisar
o que foi entendido da documentação (opção --exportar-json) antes de qualquer gravação.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import mapeamento as mp
from .markdown import Tabela, limpar, partes, tabelas


def slugify(texto: str) -> str:
    t = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    t = re.sub(r"[^a-zA-Z0-9]+", "-", t).strip("-").lower()
    return t[:100]


# --------------------------------------------------------------------------- modelo
@dataclass
class Dispositivo:
    nome: str
    funcao: str
    fabricante: str
    modelo: str
    plataforma: str | None = None
    local_doc: str = mp.LOCAL_PADRAO
    descricao: str = ""
    comentarios: str = ""
    no_cluster: bool = False
    origem: str = ""


@dataclass
class Interface:
    dispositivo: str
    nome: str
    tipo: str
    velocidade: int | None = None
    descricao: str = ""
    modo: str | None = None  # access | tagged | tagged-all
    vlan_untagged: int | None = None
    vlans_tagged: list[int] = field(default_factory=list)
    lag: str | None = None
    mgmt_only: bool = False
    origem: str = ""


@dataclass
class Cabo:
    a_dispositivo: str
    a_interface: str
    b_dispositivo: str
    b_interface: str
    descricao: str = ""


@dataclass
class Vlan:
    vid: int
    nome: str
    descricao: str = ""
    status: str = "active"
    tenant: str | None = None
    comentarios: str = ""
    origem: str = ""


@dataclass
class Prefixo:
    prefixo: str
    vid: int | None
    descricao: str = ""
    status: str = "active"
    tenant: str | None = None
    origem: str = ""


@dataclass
class EnderecoIP:
    endereco: str  # com máscara, ex.: 192.0.2.254/24
    descricao: str = ""
    tenant: str | None = None
    origem: str = ""


@dataclass
class Tenant:
    nome: str
    slug: str
    descricao: str = ""


@dataclass
class MaquinaVirtual:
    nome: str
    tenant: str | None
    vmid: str = ""
    funcao_texto: str = ""
    origem: str = ""


@dataclass
class Modelo:
    dispositivos: list[Dispositivo] = field(default_factory=list)
    interfaces: list[Interface] = field(default_factory=list)
    cabos: list[Cabo] = field(default_factory=list)
    vlans: list[Vlan] = field(default_factory=list)
    prefixos: list[Prefixo] = field(default_factory=list)
    ips: list[EnderecoIP] = field(default_factory=list)
    tenants: list[Tenant] = field(default_factory=list)
    vms_planejadas: list[MaquinaVirtual] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)

    def para_dict(self) -> dict:
        return asdict(self)

    def resumo(self) -> dict[str, int]:
        return {k: len(v) for k, v in self.para_dict().items()}


# --------------------------------------------------------------------------- utilidades
def _ler(caminho: Path) -> str:
    return caminho.read_text(encoding="utf-8")


def _rel(caminho: Path, raiz: Path) -> str:
    return str(caminho.relative_to(raiz))


def _modelo(texto: str, avisos: list[str], origem: str) -> tuple[str, str]:
    texto = texto.strip()
    if texto in mp.MODELOS:
        return mp.MODELOS[texto]
    for chave, valor in mp.MODELOS.items():
        if texto.lower().startswith(chave.lower()) and len(chave) > 6:
            return valor
    fab, _, mod = texto.partition(" ")
    avisos.append(f"{origem}: modelo '{texto}' sem regra em mapeamento.MODELOS; usando fabricante '{fab}'.")
    return fab, mod or texto


def _vids(texto: str, avisos: list[str] | None = None, contexto: str = "") -> list[int]:
    """Números de VLAN de um texto, aplicando VLAN_CORRECOES e descartando IDs fora de 1-4094."""
    saida = set()
    for v in (int(x) for x in re.findall(r"\b(\d{1,4})\b", texto)):
        v = mp.VLAN_CORRECOES.get(v, v)
        if 1 <= v <= 4094:
            saida.add(v)
        elif avisos is not None:
            msg = f"{contexto}: VLAN {v} é inválida (802.1Q aceita 1-4094); ignorada. Ver mapeamento.VLAN_CORRECOES."
            if msg not in avisos:
                avisos.append(msg)
    return sorted(saida)


def _cidrs(texto: str) -> list[str]:
    saida = []
    for c in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}/\d{1,2}\b", texto):
        saida.append(str(ipaddress.ip_network(c, strict=False)))
    return saida


def _ip(texto: str) -> str | None:
    m = re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", texto)
    return m.group(0) if m else None


# --------------------------------------------------------------------------- extração
class Extrator:
    def __init__(self, raiz: str | Path):
        self.raiz = Path(raiz)
        self.docs = self.raiz / "docs"
        if not self.docs.is_dir():
            raise FileNotFoundError(f"Pasta 'docs' não encontrada em {self.raiz}")
        self.m = Modelo()
        self._disp: dict[str, Dispositivo] = {}
        self._ifs: dict[tuple[str, str], Interface] = {}
        self._vlans: dict[int, Vlan] = {}
        self._prefixos: dict[str, Prefixo] = {}
        self._portas_switch: dict[str, list[dict]] = {}
        self._arquivo = ""

    # ------------------------------------------------------------------ API
    def extrair(self) -> Modelo:
        self._servidores()
        self._nas()
        self._switches()
        self._vlans_catalogo()
        self._enderecamento()
        self._iac()
        self._cabos_e_interfaces()
        self._vlans_referenciadas()
        self.m.dispositivos = list(self._disp.values())
        self.m.interfaces = list(self._ifs.values())
        self.m.vlans = sorted(self._vlans.values(), key=lambda v: v.vid)
        self.m.prefixos = list(self._prefixos.values())
        return self.m

    def _aviso(self, msg: str) -> None:
        if msg not in self.m.avisos:
            self.m.avisos.append(msg)

    # ------------------------------------------------------------------ servidores
    def _servidores(self) -> None:
        for arq in sorted(self.docs.glob("00.1_*.md")):
            origem = _rel(arq, self.raiz)
            for t in tabelas(_ler(arq)):
                col_nome = t.coluna("Servidor")
                col_modelo = t.coluna("Modelo")
                if not col_nome or not col_modelo:
                    continue
                for l in t.linhas:
                    nome = mp.nome_servidor(limpar(l[col_nome]))
                    fab, mod = _modelo(limpar(l[col_modelo]), self.m.avisos, origem)
                    funcao = "pbs" if nome.startswith("pbs") else "pve"
                    coment = []
                    for rotulo, chave in (("CPU", "CPU"), ("Memória RAM", "Memória"),
                                          ("Armazenamento físico", "Armazenamento Físico"),
                                          ("Storage local", "Storage Local"), ("NICs", "Interfaces")):
                        col = t.coluna(chave)
                        if col and l.get(col):
                            coment.append(f"- **{rotulo}:** {'; '.join(partes(l[col]))}")
                    col_func = t.coluna("Função")
                    self._disp[nome] = Dispositivo(
                        nome=nome, funcao=funcao, fabricante=fab, modelo=mod,
                        plataforma=mp.PLATAFORMAS[funcao],
                        descricao=" ".join(partes(l[col_func])) if col_func else "",
                        comentarios="\n".join(coment), no_cluster=(funcao == "pve"), origem=origem,
                    )

    def _nas(self) -> None:
        for arq in sorted(self.docs.glob("00.3_*.md")):
            origem = _rel(arq, self.raiz)
            for t in tabelas(_ler(arq)):
                if not t.coluna("Atributo"):
                    continue
                attrs = {limpar(l[t.cabecalho[0]]): l[t.cabecalho[1]] for l in t.linhas}
                modelo_txt = next((limpar(v) for k, v in attrs.items() if "Modelo" in k), None)
                if not modelo_txt:
                    continue
                fab, mod = _modelo(modelo_txt, self.m.avisos, origem)
                coment = [f"- **{k}:** {'; '.join(partes(v))}" for k, v in attrs.items()]
                self._disp[mp.NOME_NAS] = Dispositivo(
                    nome=mp.NOME_NAS, funcao="nas", fabricante=fab, modelo=mod,
                    plataforma=mp.PLATAFORMAS["nas"],
                    descricao="Storage NAS secundário (retenção fria, ISOs, backups de projetos)",
                    comentarios="\n".join(coment), origem=origem,
                )
                return

    # ------------------------------------------------------------------ switches
    def _switches(self) -> None:
        for arq in sorted(self.docs.glob("01.*_*.md")):
            origem = _rel(arq, self.raiz)
            self._arquivo = origem
            ident: dict[str, str] = {}
            portas: list[dict] = []
            for t in tabelas(_ler(arq)):
                if t.coluna("Parâmetro") and not t.coluna("Porta"):
                    ident.update({limpar(l[t.cabecalho[0]]): limpar(l[t.cabecalho[1]]) for l in t.linhas})
                elif t.coluna("Porta Física") and t.coluna("Destino"):
                    portas.extend(self._linhas_porta(t))
            nome = next((v for k, v in ident.items() if "Hostname" in k), None)
            if not nome:
                self._aviso(f"{origem}: tabela de identificação sem 'Hostname'; arquivo ignorado.")
                continue
            modelo_txt = next((v for k, v in ident.items() if "Modelo" in k), "")
            fab, mod = _modelo(modelo_txt, self.m.avisos, origem)
            so = next((v for k, v in ident.items() if "Sistema Operacional" in k), None)
            local = next((v for k, v in ident.items() if "Localização" in k), mp.LOCAL_PADRAO)
            if local not in mp.LOCAIS:
                self._aviso(f"{origem}: localização '{local}' sem regra em mapeamento.LOCAIS; usando o rack principal.")
                local = mp.LOCAL_PADRAO
            coment = [f"- **{k}:** {v}" for k, v in ident.items()]
            self._disp[nome] = Dispositivo(
                nome=nome, funcao="switch", fabricante=fab, modelo=mod,
                plataforma=mp.PLATAFORMAS.get(so, so) if so else None, local_doc=local,
                descricao=next((v for k, v in ident.items() if "Função" in k), "")[:200],
                comentarios="\n".join(coment), origem=origem,
            )
            self._portas_switch[nome] = portas
            for p in portas:
                p["origem"] = origem
                self._ifs[(nome, p["porta"])] = Interface(
                    dispositivo=nome, nome=p["porta"], tipo=mp.tipo_porta_switch(p["porta"], p["velocidade"]),
                    velocidade=mp.velocidade_kbps(p["velocidade"]), descricao=p["descricao"][:200],
                    modo=p["modo"], vlan_untagged=p["untagged"], vlans_tagged=p["tagged"], origem=origem,
                )

    def _linhas_porta(self, t: Tabela) -> list[dict]:
        c_porta = t.coluna("Porta Física")
        c_vel = t.coluna("Velocidade")
        c_dest = t.coluna("Destino")
        c_modo = t.coluna("Modo")
        c_vlan = t.coluna("VLAN")
        c_papel = t.coluna("Papel")
        saida = []
        for l in t.linhas:
            porta = limpar(l[c_porta])
            destino_cru = l[c_dest]
            destino = limpar(destino_cru)
            vlan_txt = limpar(l.get(c_vlan, "")) if c_vlan else ""
            modo_txt = limpar(l.get(c_modo, "")).lower() if c_modo else ""
            livre = destino.upper().startswith("LIVRE")
            remoto, detalhe = None, ""
            if not livre:
                m = re.match(r"^`([^`]+)`\s*(?:\((.*)\))?\s*$", destino_cru.strip().replace("**", ""))
                if m:
                    remoto, detalhe = m.group(1).strip(), limpar(m.group(2) or "")
            vids = _vids(vlan_txt, self.m.avisos, self._arquivo)
            modo, untagged, tagged = None, None, []
            if modo_txt.startswith("access") and vids:
                modo, untagged = "access", vids[0]
            elif modo_txt.startswith("trunk"):
                if "todas" in vlan_txt.lower():
                    modo = "tagged-all"
                else:
                    modo, tagged = "tagged", vids
            desc = limpar(l.get(c_papel, "")) if c_papel else ""
            if livre:
                desc = "LIVRE - " + desc if desc else "LIVRE"
            elif remoto:
                desc = f"{remoto} ({detalhe}) - {desc}" if detalhe else f"{remoto} - {desc}"
            if "uso vms" in vlan_txt.lower() or "redes campus" in vlan_txt.lower():
                desc += " [VLANs de VMs não listadas na doc]"
            saida.append({"porta": porta, "velocidade": limpar(l.get(c_vel, "")) if c_vel else "",
                          "remoto": remoto, "detalhe": detalhe, "modo": modo, "untagged": untagged,
                          "tagged": tagged, "descricao": desc})
        return saida

    # ------------------------------------------------------------------ cabos e interfaces dos servidores
    def _cabos_e_interfaces(self) -> None:
        vistos: set[frozenset] = set()
        for sw, portas in self._portas_switch.items():
            for p in portas:
                remoto = p["remoto"]
                if not remoto:
                    continue
                if remoto in self._portas_switch:
                    porta_remota = self._resolver_porta_switch(sw, p, remoto)
                    if not porta_remota:
                        self._aviso(f"{p['origem']}: não foi possível descobrir a porta de '{remoto}' ligada a {sw} {p['porta']}; cabo não criado.")
                        continue
                elif remoto in self._disp:
                    porta_remota = self._interface_servidor(remoto, p)
                    if not porta_remota:
                        continue
                else:
                    self._aviso(f"{p['origem']}: {sw} {p['porta']} aponta para '{remoto}', que não está no inventário; cabo não criado.")
                    continue
                chave = frozenset({(sw, p["porta"]), (remoto, porta_remota)})
                if chave in vistos:
                    continue
                vistos.add(chave)
                self.m.cabos.append(Cabo(sw, p["porta"], remoto, porta_remota, p["descricao"][:200]))

    def _resolver_porta_switch(self, sw: str, p: dict, remoto: str) -> str | None:
        nomes_remotos = {q["porta"] for q in self._portas_switch[remoto]}
        candidatos = [q for q in self._portas_switch[remoto] if q["remoto"] == sw]
        for q in candidatos:  # o outro lado cita explicitamente esta porta
            if q["detalhe"] == p["porta"]:
                return q["porta"]
        if p["detalhe"] in nomes_remotos:  # este lado cita a porta remota
            return p["detalhe"]
        if len(candidatos) == 1:
            return candidatos[0]["porta"]
        return None

    def _interface_servidor(self, disp: str, p: dict) -> str | None:
        for regex, (modelo_nome, tipo, lag, mgmt) in mp.INTERFACES_SERVIDOR:
            m = re.search(regex, p["detalhe"], re.I)
            if not m:
                continue
            nome = modelo_nome.format(*m.groups())
            vel = mp.velocidade_kbps(p["velocidade"])
            if (disp, nome) not in self._ifs:
                self._ifs[(disp, nome)] = Interface(
                    dispositivo=disp, nome=nome, tipo=tipo, velocidade=vel, lag=lag, mgmt_only=mgmt,
                    descricao=p["detalhe"][:200], origem=p["origem"],
                )
            if lag and (disp, lag) not in self._ifs:
                self._ifs[(disp, lag)] = Interface(dispositivo=disp, nome=lag, tipo="lag",
                                                   descricao="Agregação LACP (802.3ad)", origem=p["origem"])
            return nome
        self._aviso(f"{p['origem']}: interface '{p['detalhe']}' de {disp} sem regra em mapeamento.INTERFACES_SERVIDOR.")
        return None

    # ------------------------------------------------------------------ VLANs e IPAM
    def _vlans_catalogo(self) -> None:
        for arq in sorted(self.docs.glob("02.1_*.md")):
            origem = _rel(arq, self.raiz)
            for t in tabelas(_ler(arq)):
                c_id, c_nome = t.coluna("VLAN ID"), t.coluna("Nome")
                if not c_id or not c_nome:
                    continue
                c_cat, c_papel, c_mtu = t.coluna("Categoria"), t.coluna("Papel"), t.coluna("MTU")
                for l in t.linhas:
                    vid_txt = limpar(l[c_id])
                    if not vid_txt.isdigit():
                        self._aviso(f"{origem}: VLAN '{vid_txt}' não é um número; ignorada (faixa ou reserva).")
                        continue
                    vids = _vids(vid_txt, self.m.avisos, origem)
                    if not vids:
                        continue
                    vid = vids[0]
                    papel = limpar(l.get(c_papel, "")) if c_papel else ""
                    titulo, _, resto = papel.partition(":")
                    coment = []
                    if c_cat:
                        coment.append(f"- **Categoria:** {limpar(l[c_cat])}")
                    if c_mtu:
                        coment.append(f"- **MTU:** {limpar(l[c_mtu])}")
                    coment.append(f"- **Descrição:** {papel}")
                    self._vlans[vid] = Vlan(vid=vid, nome=limpar(l[c_nome])[:64],
                                            descricao=(titulo if resto else papel)[:200],
                                            comentarios="\n".join(coment), origem=origem)

    def _enderecamento(self) -> None:
        for arq in sorted(self.docs.glob("02.2_*.md")):
            origem = _rel(arq, self.raiz)
            for t in tabelas(_ler(arq)):
                c_id, c_rede = t.coluna("VLAN ID"), t.coluna("Sub-rede")
                if not c_id or not c_rede:
                    continue
                c_gw, c_st, c_fin = t.coluna("Gateway"), t.coluna("Status"), t.coluna("Finalidade")
                for l in t.linhas:
                    vids = _vids(limpar(l[c_id]))
                    if not vids:
                        continue
                    vid = vids[0]
                    status_txt = limpar(l.get(c_st, "")).lower() if c_st else ""
                    st = next((v for k, v in mp.STATUS_PREFIXO.items() if status_txt.startswith(k)), "active")
                    if vid in self._vlans:
                        self._vlans[vid].status = next(
                            (v for k, v in mp.STATUS_VLAN.items() if status_txt.startswith(k)), "active")
                    fin = limpar(l.get(c_fin, "")) if c_fin else ""
                    redes = _cidrs(l[c_rede])
                    for rede in redes:
                        self._add_prefixo(Prefixo(rede, vid, fin[:200], st, origem=origem))
                    gw = _ip(l.get(c_gw, "")) if c_gw else None
                    if gw:
                        self._add_gateway(gw, redes, vid, None, origem)

    def _add_prefixo(self, p: Prefixo) -> None:
        if p.prefixo in self._prefixos:
            atual = self._prefixos[p.prefixo]
            if atual.vid != p.vid:
                self._aviso(f"{p.origem}: prefixo {p.prefixo} aparece na VLAN {atual.vid} e na VLAN {p.vid}; "
                            f"mantido na VLAN {atual.vid}.")
            if p.tenant and not atual.tenant:
                atual.tenant = p.tenant
            return
        self._prefixos[p.prefixo] = p

    def _add_gateway(self, gw: str, redes: list[str], vid: int, tenant: str | None, origem: str) -> None:
        rede = next((r for r in redes if ipaddress.ip_address(gw) in ipaddress.ip_network(r)), None)
        if not rede:
            self._aviso(f"{origem}: gateway {gw} da VLAN {vid} fora das sub-redes {redes}; ignorado.")
            return
        end = f"{gw}/{ipaddress.ip_network(rede).prefixlen}"
        if any(i.endereco == end for i in self.m.ips):
            for i in self.m.ips:
                if i.endereco == end and tenant and not i.tenant:
                    i.tenant = tenant
            return
        self.m.ips.append(EnderecoIP(end, f"Gateway da VLAN {vid}", tenant, origem))

    def _iac(self) -> None:
        for arq in sorted((self.docs / "iac").glob("*.md")):
            origem = _rel(arq, self.raiz)
            texto = _ler(arq)
            m = re.search(r"Grupo:\s*([^\n]+)", texto)
            grupo = limpar(m.group(1)) if m else arq.stem
            sub = re.search(r"Subdom[ií]nio Base:\**\s*`?([\w.-]+)`?", texto)
            self.m.tenants.append(Tenant(grupo, slugify(grupo),
                                         f"Grupo de servidores (IaC). Subdomínio: {sub.group(1)}" if sub else
                                         "Grupo de servidores (IaC)"))
            for t in tabelas(texto):
                if t.coluna("Parâmetro de Rede"):
                    self._iac_parametros(t, grupo, origem)
                elif t.coluna("VMID"):
                    self._iac_inventario(t, grupo, origem)

    def _iac_parametros(self, t: Tabela, grupo: str, origem: str) -> None:
        params = {limpar(l[t.cabecalho[0]]): l[t.cabecalho[1]] for l in t.linhas}
        get = lambda chave: next((v for k, v in params.items() if chave.lower() in k.lower()), "")  # noqa: E731
        vlans = [(int(m.group(1)), limpar(m.group(2)))
                 for p in partes(get("VLAN")) if (m := re.match(r"VLAN (\d+):\s*(.*)", p))]
        vnets = [limpar(re.split(r"[\s(]", p)[0]) for p in partes(get("VNet"))]
        faixas = {}
        for p in partes(get("Faixa de IP (IPv4)") or get("Faixas de IP (IPv4)")):
            nome, _, cidr = p.partition(":")
            faixas[nome.strip()] = _cidrs(cidr)
        gws = {}
        for p in partes(get("Gateway")):
            nome, _, valor = p.partition(":")
            gws[nome.strip()] = _ip(valor)
        for i, (vid, desc) in enumerate(vlans):
            vnet = vnets[i] if i < len(vnets) else None
            if vid not in self._vlans:
                self._aviso(f"{origem}: VLAN {vid} ({vnet or desc}) não consta no catálogo 02.1; criada a partir do IaC.")
                self._vlans[vid] = Vlan(vid=vid, nome=(vnet or f"VLAN-{vid}")[:64], descricao=desc[:200], origem=origem)
            v = self._vlans[vid]
            v.tenant = v.tenant or slugify(grupo)
            if vnet and "VNet" not in v.comentarios:
                v.comentarios += f"\n- **VNet Proxmox SDN:** {vnet} (grupo {grupo})"
            redes = faixas.get(vnet, []) if vnet else []
            for rede in redes:
                if rede in self._prefixos:
                    pref = self._prefixos[rede]
                    if pref.vid != vid:
                        self._aviso(f"{origem}: prefixo {rede} está na VLAN {vid} no IaC, mas na VLAN {pref.vid} no 02.2.")
                    pref.tenant = pref.tenant or slugify(grupo)
                else:
                    self._add_prefixo(Prefixo(rede, vid, f"{grupo}: {desc}"[:200], "active", slugify(grupo), origem))
            gw = gws.get(vnet) if vnet else None
            if gw:
                self._add_gateway(gw, redes, vid, slugify(grupo), origem)

    def _iac_inventario(self, t: Tabela, grupo: str, origem: str) -> None:
        c_vmid, c_host = t.coluna("VMID"), t.coluna("Hostname")
        c_func = t.coluna("Função") or t.coluna("Disciplina") or t.cabecalho[-1]
        for l in t.linhas:
            vmid, host = limpar(l[c_vmid]), limpar(l[c_host])
            exemplo = "Ex:" in vmid or host.startswith("[")
            host = host.strip("[]")
            vmid = re.sub(r"[^\d]", "", vmid)
            if not host:
                continue
            self.m.vms_planejadas.append(MaquinaVirtual(host, slugify(grupo), vmid, limpar(l[c_func]), origem))
            if not exemplo:
                self._aviso(f"{origem}: VM '{host}' parece real (não é exemplo); confira se deve sair do modo planejado.")

    def _vlans_referenciadas(self) -> None:
        for i in self._ifs.values():
            for vid in ([i.vlan_untagged] if i.vlan_untagged else []) + i.vlans_tagged:
                if vid not in self._vlans:
                    self._aviso(f"{i.origem}: VLAN {vid} usada na porta {i.dispositivo} {i.nome} não consta no catálogo 02.1; "
                                f"criada como 'VLAN-{vid}'. Confira se deveria ser outra VLAN do catálogo.")
                    self._vlans[vid] = Vlan(vid=vid, nome=f"VLAN-{vid}",
                                            descricao="Usada nas portas dos switches; ausente do catálogo 02.1",
                                            origem=i.origem)
