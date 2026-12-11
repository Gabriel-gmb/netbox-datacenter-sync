"""Testes da coleta direta, sem rede: respostas gravadas em testes/dados/coleta e um NetBox falso."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from nbcoleta.aplicador import Aplicador, OpcoesAplicacao, relatorio_markdown
from nbcoleta.coleta import executar_coleta
from nbcoleta.coletores import huawei, snmp
from nbcoleta.inventario import Alvo, alvos_do_netbox, combinar, tipo_da_plataforma
from nbcoleta.modelo import Coleta
from nbcoleta.nomes import chave, lista_vlans, mac_normalizado, tipo_por_nome
from nbcoleta.transporte import ErroColeta
from nbsync.netbox import ClienteNetBox
from testes.netbox_falso import NetBoxFalso

DADOS = Path(__file__).parent / "dados" / "coleta"
ALVOS_TOML = Path(__file__).parent.parent / "exemplos" / "alvos.exemplo.toml"


def alvos():
    return combinar([], ALVOS_TOML)[0]


@pytest.fixture(scope="module")
def coleta():
    return executar_coleta(alvos(), simular=DADOS)


def disp(coleta, nome):
    return next(d for d in coleta.dispositivos if d.nome == nome)


# ---------------------------------------------------------------------------- nomes
def test_chave_casa_nome_real_com_nome_da_documentacao():
    assert chave("sfp-sfpplus1") == chave("SFP+ 1")
    assert chave("XGigabitEthernet0/0/1") == chave("XGE0/0/1") == chave("XGE 0/0/1")
    assert chave("GigabitEthernet0/0/1") == chave("GE0/0/1")
    assert chave("ether1") == chave("Ether 1")
    assert chave("GigabitEthernet0/0/1") != chave("XGigabitEthernet0/0/1")


def test_tipos_e_vlans():
    assert tipo_por_nome("qsfp28-1-1") == ("100gbase-x-qsfp28", False)
    assert tipo_por_nome("Eth-Trunk1") == ("lag", False)
    assert tipo_por_nome("Vlanif60") == ("virtual", True)
    assert tipo_por_nome("vmbr0.100") == ("virtual", True)
    assert lista_vlans("1 10 20-22 4100") == [1, 10, 20, 21, 22]
    assert mac_normalizado("bc24.11aa.0001") == "BC:24:11:AA:00:01"
    assert mac_normalizado("00:00:00:00:00:00") is None


# ---------------------------------------------------------------------------- coletores
def test_huawei(coleta):
    d = disp(coleta, "SW-Huawei01")
    assert not d.erros
    assert d.serial == "2102355KMR10P1000123"
    assert d.modelo == "S5735-L24T4X-A1"
    assert d.versao.startswith("5.170")
    ifs = {i.nome: i for i in d.interfaces}
    assert "NULL0" not in ifs
    assert ifs["XGigabitEthernet0/0/1"].lag == "Eth-Trunk1"
    assert ifs["GigabitEthernet0/0/1"].lag is None
    assert ifs["GigabitEthernet0/0/2"].habilitada is False
    assert ifs["GigabitEthernet0/0/1"].modo == "access" and ifs["GigabitEthernet0/0/1"].vlan_untagged == 60
    assert ifs["GigabitEthernet0/0/1"].descricao == "Estacao de gerencia"
    assert ifs["Eth-Trunk1"].modo == "tagged" and ifs["Eth-Trunk1"].vlans_tagged == [60, 100, 200, 201, 202]
    assert ifs["XGigabitEthernet0/0/3"].modo == "tagged-all"
    assert {v.vid: v.nome for v in d.vlans}[100] == "Producao"
    assert [(i.endereco, i.interface) for i in d.ips] == [("10.30.0.21/24", "Vlanif60")]
    assert d.vizinhos[0].interface_local == "XGigabitEthernet0/0/1"
    assert d.vizinhos[0].dispositivo_remoto == "SW-Teste01"


def test_huawei_lldp_com_outra_ordem_de_colunas():
    texto = ("Local Interface         Exptime(s) Neighbor Interface      Neighbor Device\n"
             "-------------------------------------------------------------------------\n"
             "GE0/0/24                     105      ether5                  SW-Core01\n")
    v = huawei.ler_lldp_brief(texto)[0]
    assert (v.interface_local, v.interface_remota, v.dispositivo_remoto) == ("GigabitEthernet0/0/24", "ether5", "SW-Core01")


def test_mikrotik(coleta):
    d = disp(coleta, "SW-Teste01")
    assert d.serial == "HD0123ABCDE" and d.versao == "7.16.1 (stable)"
    ifs = {i.nome: i for i in d.interfaces}
    assert ifs["sfp-sfpplus1"].descricao == "pve01 prod1"       # comentário ';;;'
    assert ifs["sfp-sfpplus2"].descricao == "ISL SW-Teste02"    # comment= com espaço
    assert ifs["sfp-sfpplus3"].habilitada is False
    assert ifs["ether1"].modo == "access" and ifs["ether1"].vlan_untagged == 60
    assert ifs["sfp-sfpplus2"].modo == "tagged" and ifs["sfp-sfpplus2"].vlans_tagged == [60, 100]
    assert ifs["bridge"].tipo == "bridge" and ifs["bridge"].modo is None
    assert ifs["ether1"].mac == "48:A9:8A:10:00:01"
    assert d.ips[0].endereco == "10.30.0.11/24"
    viz = {v.interface_local: v for v in d.vizinhos}
    assert viz["sfp-sfpplus1"].dispositivo_remoto == "pve01.exemplo.local"
    assert viz["sfp-sfpplus1"].interface_remota == "ens1f0"


def test_proxmox(coleta):
    assert coleta.cluster_proxmox == "pve-cluster"
    pve01 = disp(coleta, "pve01")
    ifs = {i.nome: i for i in pve01.interfaces}
    assert ifs["bond0"].tipo == "lag" and ifs["ens1f0"].lag == "bond0"
    assert ifs["vmbr0"].tipo == "bridge" and ifs["ens1f0"].mtu == 9000
    assert pve01.ips[0].endereco == "10.30.0.101/24"
    assert disp(coleta, "pve02").erros  # nó offline
    vms = {v.nome: v for v in coleta.vms}
    assert set(vms) == {"dns01", "web-01"}  # template fica de fora
    assert vms["dns01"].memoria_mb == 4096 and vms["dns01"].disco_mb == 32768 and vms["dns01"].vcpus == 2
    assert vms["dns01"].interfaces[0].vlan_untagged == 100
    assert [i.endereco for i in vms["dns01"].ips] == ["10.20.0.53/24"]  # guest agent, sem loopback/link-local
    assert [i.endereco for i in vms["web-01"].ips] == ["10.20.0.80/24"]  # IP fixo do contêiner


def test_snmp_basico():
    respostas = {
        snmp.OID["sysName"]: '.1.3.6.1.2.1.1.5.0 = STRING: "SW-Campus01"\n',
        snmp.OID["sysDescr"]: '.1.3.6.1.2.1.1.1.0 = STRING: "S5735-L24T4X-A1 Huawei Versatile Routing Platform '
                              'Software VRP (R) software,Version 5.170 (S5735 V200R022C00SPC500)"\n',
        snmp.OID["ifDescr"]: '.1.3.6.1.2.1.2.2.1.2.6 = STRING: "GigabitEthernet0/0/1"\n'
                             '.1.3.6.1.2.1.2.2.1.2.7 = STRING: "XGigabitEthernet0/0/1"\n'
                             '.1.3.6.1.2.1.2.2.1.2.50 = STRING: "Vlanif60"\n',
        snmp.OID["ifType"]: '.1.3.6.1.2.1.2.2.1.3.6 = INTEGER: 6\n.1.3.6.1.2.1.2.2.1.3.7 = INTEGER: 6\n'
                            '.1.3.6.1.2.1.2.2.1.3.50 = INTEGER: 136\n',
        snmp.OID["ifAdminStatus"]: '.1.3.6.1.2.1.2.2.1.7.6 = INTEGER: 1\n.1.3.6.1.2.1.2.2.1.7.7 = INTEGER: 2\n',
        snmp.OID["ifPhysAddress"]: '.1.3.6.1.2.1.2.2.1.6.6 = Hex-STRING: 48 A9 8A 00 00 06 \n',
        snmp.OID["ifHighSpeed"]: '.1.3.6.1.2.1.31.1.1.1.15.6 = Gauge32: 1000\n.1.3.6.1.2.1.31.1.1.1.15.7 = Gauge32: 10000\n',
        snmp.OID["ifAlias"]: '.1.3.6.1.2.1.31.1.1.1.18.6 = STRING: "Estacao"\n',
        snmp.OID["ipAdEntIfIndex"]: '.1.3.6.1.2.1.4.20.1.2.10.30.0.30 = INTEGER: 50\n',
        snmp.OID["ipAdEntNetMask"]: '.1.3.6.1.2.1.4.20.1.3.10.30.0.30 = IpAddress: 255.255.255.0\n',
        snmp.OID["entPhysicalClass"]: '.1.3.6.1.2.1.47.1.1.1.1.5.67108867 = INTEGER: 3\n',
        snmp.OID["entPhysicalSerialNum"]: '.1.3.6.1.2.1.47.1.1.1.1.11.67108867 = STRING: "2102355ABC"\n',
        snmp.OID["dot1dBasePortIfIndex"]: '.1.3.6.1.2.1.17.1.4.1.2.1 = INTEGER: 6\n.1.3.6.1.2.1.17.1.4.1.2.2 = INTEGER: 7\n',
        snmp.OID["dot1qVlanStaticName"]: '.1.3.6.1.2.1.17.7.1.4.3.1.1.60 = STRING: "Gerencia"\n',
        snmp.OID["dot1qVlanStaticEgressPorts"]: '.1.3.6.1.2.1.17.7.1.4.3.1.2.60 = Hex-STRING: C0 00 \n',
        snmp.OID["dot1qVlanStaticUntaggedPorts"]: '.1.3.6.1.2.1.17.7.1.4.3.1.4.60 = Hex-STRING: 80 00 \n',
        snmp.OID["dot1qPvid"]: '.1.3.6.1.2.1.17.7.1.4.5.1.1.1 = Gauge32: 60\n.1.3.6.1.2.1.17.7.1.4.5.1.1.2 = Gauge32: 1\n',
        snmp.OID["lldpLocPortDesc"]: '.1.0.8802.1.1.2.1.3.7.1.4.7 = STRING: "XGigabitEthernet0/0/1"\n',
        snmp.OID["lldpRemSysName"]: '.1.0.8802.1.1.2.1.4.1.1.9.0.7.1 = STRING: "SW-Core01"\n',
        snmp.OID["lldpRemPortId"]: '.1.0.8802.1.1.2.1.4.1.1.7.0.7.1 = STRING: "qsfp28-1-1"\n',
    }

    class Ex:
        def executar(self, oid):
            if oid not in respostas:
                raise ErroColeta("sem resposta")
            return respostas[oid]

    d = snmp.coletar(Ex(), "SW-Campus01", "10.30.0.30", tipo_equip="huawei")
    ifs = {i.nome: i for i in d.interfaces}
    assert d.hostname == "SW-Campus01" and d.serial == "2102355ABC" and d.versao.startswith("5.170")
    assert ifs["GigabitEthernet0/0/1"].mac == "48:A9:8A:00:00:06"
    assert ifs["GigabitEthernet0/0/1"].velocidade_kbps == 1_000_000
    assert ifs["XGigabitEthernet0/0/1"].habilitada is False
    assert ifs["Vlanif60"].virtual
    assert ifs["GigabitEthernet0/0/1"].modo == "access" and ifs["GigabitEthernet0/0/1"].vlan_untagged == 60
    assert ifs["XGigabitEthernet0/0/1"].modo == "tagged" and ifs["XGigabitEthernet0/0/1"].vlans_tagged == [60]
    assert [(i.endereco, i.interface) for i in d.ips] == [("10.30.0.30/24", "Vlanif60")]
    assert (d.vizinhos[0].interface_local, d.vizinhos[0].dispositivo_remoto, d.vizinhos[0].interface_remota) == \
        ("XGigabitEthernet0/0/1", "SW-Core01", "qsfp28-1-1")


def test_equipamento_inacessivel_vira_erro_e_nao_para_a_coleta(tmp_path):
    a = [Alvo(nome="SW-Fantasma", tipo="huawei", ip="10.0.0.1", metodo="ssh")]
    c = executar_coleta(a, simular=tmp_path)  # pasta vazia: nenhum arquivo de resposta
    assert c.dispositivos[0].erros


def test_coleta_salva_e_carregada_em_json(coleta):
    copia = Coleta.de_dict(json.loads(json.dumps(coleta.para_dict())))
    assert copia.resumo() == coleta.resumo()
    assert copia.dispositivos[0].interfaces[0] == coleta.dispositivos[0].interfaces[0]


# ---------------------------------------------------------------------------- inventário
def test_inventario_do_netbox_e_alvos_toml():
    assert tipo_da_plataforma("huawei-vrp") == "huawei"
    assert tipo_da_plataforma("routeros-v7") == "mikrotik"
    assert tipo_da_plataforma("proxmox-ve") == "proxmox"
    assert tipo_da_plataforma("proxmox-backup-server") is None
    nb = NetBoxFalso()
    site = nb.semear("dcim.sites", slug="ifro-pvh-zona-norte", name="Campus")
    plat = SimpleNamespace(slug="routeros-v7", name="RouterOS v7")
    nb.semear("dcim.devices", name="SW-Teste01", site=site.id, platform=plat,
              primary_ip4=SimpleNamespace(address="10.30.0.99/24"))
    nb.semear("dcim.devices", name="SW-Teste02", site=site.id, platform=plat, primary_ip4=None)
    nb.semear("dcim.devices", name="nas01", site=site.id, platform=SimpleNamespace(slug="qnap-qts", name="QNAP"))
    a, avisos = alvos_do_netbox(nb, "ifro-pvh-zona-norte")
    assert [x.nome for x in a] == ["SW-Teste01", "SW-Teste02"]
    assert a[0].ip == "10.30.0.99" and "SW-Teste02" in avisos[0]
    juntos, _ = combinar(a, ALVOS_TOML)
    por_nome = {x.nome: x for x in juntos}
    assert por_nome["SW-Teste01"].ip == "10.30.0.11"           # o alvos.toml corrige
    assert por_nome["SW-Teste01"].interfaces == {"sfp-sfpplus1": "SFP+ 1"}
    assert por_nome["SW-Teste02"].ip == "10.30.0.12"           # o alvos.toml completa
    assert por_nome["pve01"].metodo == "api"


# ---------------------------------------------------------------------------- gravação no NetBox
def netbox_com_documentacao() -> NetBoxFalso:
    """NetBox como ficou depois da sincronização da documentação (nomes de porta da documentação)."""
    nb = NetBoxFalso()
    site = nb.semear("dcim.sites", slug="ifro-pvh-zona-norte", name="IFRO Campus Porto Velho Zona Norte")
    nb.semear("virtualization.clusters", name="gtec-cluster-producao")
    devs = {n: nb.semear("dcim.devices", name=n, site=site.id, serial="", primary_ip4=None)
            for n in ("SW-Teste01", "SW-Teste02", "SW-Huawei01", "pve01")}
    for nome in ("SFP+ 1", "SFP+ 2", "SFP+ 3", "ether1"):
        nb.semear("dcim.interfaces", device=devs["SW-Teste01"].id, name=nome, type="10gbase-x-sfpp",
                  description="pela documentação" if nome == "SFP+ 1" else "", enabled=True)
    nb.semear("dcim.interfaces", device=devs["SW-Teste02"].id, name="SFP+ 2", type="10gbase-x-sfpp",
              description="", enabled=True)
    for nome in ("GE0/0/1", "XGE0/0/1", "XGE0/0/2"):
        nb.semear("dcim.interfaces", device=devs["SW-Huawei01"].id, name=nome, type="1000base-t",
                  description="", enabled=True)
    nb.semear("ipam.vlans", site=site.id, vid=60, name="GERENCIA-DOC")
    # IP de gateway cadastrado pela documentação, ainda sem interface
    nb.semear("ipam.ip_addresses", address="10.30.0.11/24", vrf=None, assigned_object_id=None,
              assigned_object_type=None)
    # IP que no NetBox já está em outro lugar: deve virar conflito
    outro = nb.semear("dcim.interfaces", device=devs["pve01"].id, name="mgmt", type="1000base-t", description="")
    nb.semear("ipam.ip_addresses", address="10.30.0.101/24", vrf=None, assigned_object_id=outro.id,
              assigned_object_type="dcim.interface", assigned_object=SimpleNamespace(display="pve01 mgmt"))
    return nb


def aplicar(nb, coleta, dry_run=False, **opcoes):
    cliente = ClienteNetBox(nb, dry_run=dry_run)
    ap = Aplicador(cliente, coleta, {a.nome: a for a in alvos()}, OpcoesAplicacao(**opcoes))
    ap.executar()
    return cliente, ap


def test_dry_run_nao_grava_nada(coleta):
    nb = netbox_com_documentacao()
    cliente, _ = aplicar(nb, coleta, dry_run=True)
    assert nb.criacoes == [] and nb.atualizacoes == []
    assert cliente.contagem["criar dcim.cables"] >= 1


def test_aplicar_grava_e_segunda_rodada_nao_muda_nada(coleta):
    nb = netbox_com_documentacao()
    cliente, ap = aplicar(nb, coleta)
    assert not cliente.erros, cliente.erros
    ifs = {(i.device, i.name): i for i in nb.endpoint("dcim.interfaces").registros}
    devs = {d.name: d for d in nb.endpoint("dcim.devices").registros}
    sw1, sw2, hw = devs["SW-Teste01"], devs["SW-Teste02"], devs["SW-Huawei01"]
    vlans = {v.vid: v for v in nb.endpoint("ipam.vlans").registros}

    # dispositivo: série e tag
    assert sw1.serial == "HD0123ABCDE"
    tag = nb.endpoint("extras.tags").registros[0]
    assert tag.slug == "coleta-equipamentos" and tag.id in sw1.tags

    # interfaces casadas com o nome da documentação, sem renomear e sem duplicar
    assert (sw1.id, "sfp-sfpplus1") not in ifs and (sw1.id, "SFP+ 1") in ifs
    assert ifs[(sw1.id, "SFP+ 1")].description == "pela documentação"          # descrição da doc mantida
    assert ifs[(sw1.id, "SFP+ 2")].description == "ISL SW-Teste02"              # vazia -> preenchida
    assert ifs[(sw1.id, "SFP+ 3")].enabled is False
    assert ifs[(sw1.id, "ether1")].mode == "access" and ifs[(sw1.id, "ether1")].untagged_vlan == vlans[60].id
    assert vlans[60].name == "GERENCIA-DOC"                                      # VLAN existente não é renomeada
    assert 1 not in vlans                                                        # VLAN 1 ignorada
    assert any("sfp-sfpplus1" in x and "SFP+ 1" in x for x in ap.achados.nomes_diferentes)

    # Huawei: LAG criado e portas membro ligadas a ele; porta física sem par no NetBox não é criada
    trunk = ifs[(hw.id, "Eth-Trunk1")]
    assert trunk.type == "lag" and ifs[(hw.id, "XGE0/0/1")].lag == trunk.id
    assert (hw.id, "XGigabitEthernet0/0/3") not in ifs
    assert any("XGigabitEthernet0/0/3" in x for x in ap.achados.interfaces_faltando)
    assert hw.primary_ip4 is not None                                            # IP de gerência vira primário

    # IP do gateway existente ganhou a interface; IP já usado em outro lugar não foi mexido
    ip11 = next(i for i in nb.endpoint("ipam.ip_addresses").registros if i.address == "10.30.0.11/24")
    assert ip11.assigned_object_id == ifs[(sw1.id, "vlan60-gerencia")].id
    assert any("10.30.0.101/24" in x for x in ap.achados.conflitos_ip)

    # cabos pelo LLDP entre as portas da documentação; o ISL visto pelos dois lados vira um cabo só
    cabos = [frozenset({c.a_terminations[0]["object_id"], c.b_terminations[0]["object_id"]})
             for c in nb.endpoint("dcim.cables").registros]
    assert sorted(map(sorted, cabos)) == sorted(map(sorted, [
        {ifs[(sw1.id, "SFP+ 2")].id, ifs[(sw2.id, "SFP+ 2")].id},
        {ifs[(hw.id, "XGE0/0/1")].id, ifs[(sw1.id, "SFP+ 3")].id},
    ]))
    # vizinho que não está no NetBox não vira cabo
    assert any("estacao-ti" in x for x in ap.achados.lldp_nao_resolvido)

    # VMs
    vms = {v.name: v for v in nb.endpoint("virtualization.virtual_machines").registros}
    assert vms["dns01"].vcpus == 2 and vms["dns01"].status == "active" and vms["dns01"].serial == "100"
    assert vms["web-01"].status == "offline" and vms["web-01"].device == devs["pve01"].id
    assert vms["dns01"].primary_ip4 is not None
    macs = {m.mac_address for m in nb.endpoint("dcim.mac_addresses").registros}
    assert "BC:24:11:AA:00:01" in macs

    # nada foi apagado e a segunda rodada não muda nada
    nb.zerar_historico()
    cliente2, _ = aplicar(nb, coleta)
    assert nb.criacoes == [], nb.criacoes
    assert nb.atualizacoes == [], nb.atualizacoes
    assert not any(k.startswith(("criar", "atualizar")) for k in cliente2.contagem)


def test_criar_e_renomear_interfaces(coleta):
    nb = netbox_com_documentacao()
    aplicar(nb, coleta, criar_interfaces=True, renomear_interfaces=True)
    nomes = {(i.device, i.name) for i in nb.endpoint("dcim.interfaces").registros}
    hw = next(d for d in nb.endpoint("dcim.devices").registros if d.name == "SW-Huawei01")
    sw1 = next(d for d in nb.endpoint("dcim.devices").registros if d.name == "SW-Teste01")
    assert (hw.id, "XGigabitEthernet0/0/3") in nomes
    assert (sw1.id, "sfp-sfpplus1") in nomes and (sw1.id, "SFP+ 1") not in nomes


def test_equipamento_fora_do_netbox_nao_e_criado(coleta):
    nb = netbox_com_documentacao()
    nb.endpoint("dcim.devices").registros = [d for d in nb.endpoint("dcim.devices").registros
                                             if d.name != "SW-Huawei01"]
    _, ap = aplicar(nb, coleta)
    assert not any(d.name == "SW-Huawei01" for d in nb.endpoint("dcim.devices").registros)
    assert any("SW-Huawei01" in x for x in ap.achados.nao_cadastrados)


def test_relatorio(coleta):
    nb = netbox_com_documentacao()
    cliente, ap = aplicar(nb, coleta, dry_run=True)
    texto = relatorio_markdown(coleta, cliente, ap.achados, "dry-run")
    assert "SW-Huawei01" in texto and "Conflitos de IP" in texto
    assert "senha" not in texto.lower()


def test_cli_demonstracao_sem_rede(tmp_path, monkeypatch):
    import coletar

    for var in ("NETBOX_URL", "NETBOX_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    rel = tmp_path / "rel.md"
    saida = tmp_path / "coleta.json"
    rc = coletar.main(["--sem-netbox", "--alvos", str(ALVOS_TOML), "--simular", str(DADOS),
                       "--relatorio", str(rel), "--salvar-coleta", str(saida), "--env-file", str(tmp_path / "x")])
    assert rc == 0 and rel.is_file()
    rc = coletar.main(["--sem-netbox", "--carregar-coleta", str(saida), "--alvos", str(ALVOS_TOML),
                       "--env-file", str(tmp_path / "x")])
    assert rc == 0
