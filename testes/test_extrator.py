"""Testes offline: leitura da documentação de exemplo (testes/dados) e simulação sem NetBox."""

from pathlib import Path

from nbsync.extrator import Extrator
from nbsync.markdown import limpar, tabelas
from nbsync.netbox import ClienteNetBox
from nbsync.sincronizador import Opcoes, Sincronizador

DADOS = Path(__file__).parent / "dados"


def modelo():
    return Extrator(DADOS).extrair()


def test_limpar_remove_formatacao():
    assert limpar("**`SW-Core01`**") == "SW-Core01"
    assert limpar("*[Ex: 100]*") == "[Ex: 100]"


def test_tabela_ignora_blocos_de_codigo():
    texto = "```\n| a | b |\n| --- | --- |\n| 1 | 2 |\n```\n| x | y |\n| :--- | :--- |\n| 3 | 4 |\n"
    ts = tabelas(texto)
    assert len(ts) == 1 and ts[0].cabecalho == ["x", "y"]


def test_dispositivos_e_modelos():
    m = modelo()
    nomes = {d.nome: d for d in m.dispositivos}
    assert set(nomes) == {"pve01", "SW-Teste01", "SW-Teste02"}
    assert (nomes["pve01"].fabricante, nomes["pve01"].modelo) == ("HPE", "ProLiant DL380 Gen10")
    assert nomes["pve01"].no_cluster


def test_interfaces_servidor_e_lag():
    m = modelo()
    ifs = {(i.dispositivo, i.nome): i for i in m.interfaces}
    assert ifs[("pve01", "prod1")].lag == "bond-prod"
    assert ifs[("pve01", "bond-prod")].tipo == "lag"
    assert ifs[("pve01", "mgmt")].tipo == "1000base-t"


def test_vlans_da_porta_e_vlan_invalida():
    m = modelo()
    ifs = {(i.dispositivo, i.nome): i for i in m.interfaces}
    sfp1 = ifs[("SW-Teste01", "SFP+ 1")]
    assert sfp1.modo == "tagged" and sfp1.vlans_tagged == [100]  # 4100 é inválida e é descartada
    assert ifs[("SW-Teste01", "SFP+ 2")].modo == "tagged-all"
    assert ifs[("SW-Teste01", "ether1")].vlan_untagged == 60
    assert any("VLAN 4100 é inválida" in a for a in m.avisos)


def test_cabos_resolvem_porta_do_outro_switch():
    m = modelo()
    pares = {(c.a_dispositivo, c.a_interface, c.b_dispositivo, c.b_interface) for c in m.cabos}
    assert ("SW-Teste01", "SFP+ 2", "SW-Teste02", "SFP+ 2") in pares
    assert ("SW-Teste01", "SFP+ 1", "pve01", "prod1") in pares
    assert len(m.cabos) == 3  # o ISL aparece nos dois arquivos, mas vira um cabo só


def test_ipam_e_iac():
    m = modelo()
    prefixos = {p.prefixo: p for p in m.prefixos}
    assert prefixos["10.20.10.0/24"].vid == 100 and prefixos["10.20.10.0/24"].tenant == "equipe-core"
    assert prefixos["10.20.29.0/24"].vid == 299  # VLAN só existe no IaC
    assert {i.endereco for i in m.ips} == {"10.20.60.252/24", "10.20.10.254/24"}
    assert any("VLAN 299" in a for a in m.avisos)
    assert m.vms_planejadas[0].nome == "fw-core-01" and m.vms_planejadas[0].vmid == "100"


def test_simulacao_offline_nao_precisa_de_netbox():
    m = modelo()
    cliente = ClienteNetBox(None)
    Sincronizador(cliente, m, Opcoes(incluir_vms_planejadas=True)).executar()
    assert cliente.contagem["criar dcim.devices"] == 3
    assert cliente.contagem["criar dcim.cables"] == 3
    assert cliente.contagem["criar virtualization.virtual_machines"] == 1
    assert not cliente.erros
