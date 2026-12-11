"""Modelo neutro do que foi coletado nos equipamentos.

Os coletores (Proxmox, Huawei, MikroTik, SNMP) só preenchem estas classes; quem grava no NetBox
é o aplicador. Assim a coleta pode ser salva em JSON (--salvar-coleta) e aplicada depois
(--carregar-coleta), sem acesso aos equipamentos.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import datetime


@dataclass
class InterfaceColetada:
    nome: str
    tipo: str | None = None            # "type" do NetBox (ex.: 10gbase-x-sfpp, lag, virtual, bridge)
    descricao: str = ""
    habilitada: bool | None = None     # estado administrativo
    mtu: int | None = None
    velocidade_kbps: int | None = None
    mac: str | None = None
    lag: str | None = None             # nome da agregação (Eth-Trunk, bond) a que pertence
    modo: str | None = None            # access | tagged | tagged-all | None (sem informação)
    vlan_untagged: int | None = None
    vlans_tagged: list[int] = field(default_factory=list)
    virtual: bool = False              # Vlanif, bridge, VLAN, loopback... (não é porta física)


@dataclass
class IpColetado:
    endereco: str                      # com máscara, ex.: 192.0.2.10/24
    interface: str


@dataclass
class VlanColetada:
    vid: int
    nome: str = ""


@dataclass
class VizinhoLldp:
    interface_local: str
    dispositivo_remoto: str
    interface_remota: str
    descricao_porta_remota: str = ""


@dataclass
class DispositivoColetado:
    nome: str                          # nome do dispositivo no NetBox
    tipo: str                          # huawei | mikrotik | proxmox | snmp
    metodo: str                        # ssh | snmp | api
    ip_gerencia: str | None = None
    hostname: str | None = None        # nome que o próprio equipamento informa
    modelo: str | None = None
    serial: str | None = None
    versao: str | None = None
    interfaces: list[InterfaceColetada] = field(default_factory=list)
    ips: list[IpColetado] = field(default_factory=list)
    vlans: list[VlanColetada] = field(default_factory=list)
    vizinhos: list[VizinhoLldp] = field(default_factory=list)
    erros: list[str] = field(default_factory=list)


@dataclass
class VmColetada:
    nome: str
    vmid: int
    tipo: str                          # qemu | lxc
    host: str                          # nó Proxmox onde está rodando
    status: str                        # running | stopped | ...
    vcpus: float | None = None
    memoria_mb: int | None = None
    disco_mb: int | None = None
    interfaces: list[InterfaceColetada] = field(default_factory=list)
    ips: list[IpColetado] = field(default_factory=list)


@dataclass
class Coleta:
    data: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    dispositivos: list[DispositivoColetado] = field(default_factory=list)
    vms: list[VmColetada] = field(default_factory=list)
    cluster_proxmox: str | None = None
    avisos: list[str] = field(default_factory=list)

    def para_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def de_dict(cls, d: dict) -> Coleta:
        def montar(classe, dados):
            nomes = {f.name for f in fields(classe)}
            return classe(**{k: v for k, v in dados.items() if k in nomes})

        disps = []
        for dd in d.get("dispositivos", []):
            disp = montar(DispositivoColetado, dd)
            disp.interfaces = [montar(InterfaceColetada, i) for i in dd.get("interfaces", [])]
            disp.ips = [montar(IpColetado, i) for i in dd.get("ips", [])]
            disp.vlans = [montar(VlanColetada, v) for v in dd.get("vlans", [])]
            disp.vizinhos = [montar(VizinhoLldp, v) for v in dd.get("vizinhos", [])]
            disps.append(disp)
        vms = []
        for dv in d.get("vms", []):
            vm = montar(VmColetada, dv)
            vm.interfaces = [montar(InterfaceColetada, i) for i in dv.get("interfaces", [])]
            vm.ips = [montar(IpColetado, i) for i in dv.get("ips", [])]
            vms.append(vm)
        return cls(data=d.get("data", ""), dispositivos=disps, vms=vms,
                   cluster_proxmox=d.get("cluster_proxmox"), avisos=list(d.get("avisos", [])))

    def resumo(self) -> dict[str, int]:
        return {
            "dispositivos": len(self.dispositivos),
            "interfaces": sum(len(d.interfaces) for d in self.dispositivos),
            "ips": sum(len(d.ips) for d in self.dispositivos),
            "vlans": len({v.vid for d in self.dispositivos for v in d.vlans}),
            "vizinhos_lldp": sum(len(d.vizinhos) for d in self.dispositivos),
            "vms": len(self.vms),
            "erros_de_coleta": sum(len(d.erros) for d in self.dispositivos),
        }
