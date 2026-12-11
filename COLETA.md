# Coleta direta nos equipamentos (`coletar.py`)

O `sincronizar.py` lê a **documentação** (repositório `documentacao_datacenter`) e grava no NetBox.
O `coletar.py` faz o caminho complementar: pergunta **aos próprios equipamentos** como eles estão
agora e atualiza o NetBox com isso. Não depende do GitHub.

| Fonte | Como | O que traz |
| :--- | :--- | :--- |
| Cluster **Proxmox VE** (pve01..pve07) | API REST, porta **8006/TCP**, token somente leitura | Interfaces e IPs dos hosts (eno*, bond*, vmbr*), **VMs e contêineres** (nome, VMID, nó, estado, vCPU, memória, disco, placas de rede, MAC, VLAN, IPs) |
| Switches **Huawei** (VRP) | **SSH**, porta **22/TCP**, usuário de nível 1 (comandos `display`) | Série (ESN), versão, interfaces, estado, descrições, Eth-Trunk e membros, modo e VLANs por porta, VLANs, IPs (Vlanif), vizinhos **LLDP** |
| Switches **MikroTik** (RouterOS v7) | **SSH**, porta **22/TCP**, usuário do grupo de leitura (comandos `print`) | Série, versão, interfaces, MAC, comentários, bonding, VLANs da bridge, IPs, vizinhos **LLDP** |
| Qualquer um dos switches, se o SSH não for liberado | **SNMP** v2c ou v3, porta **161/UDP**, somente leitura | Interfaces, MAC, velocidade, IPs, série, vizinhos LLDP e, se o equipamento expuser a Q-BRIDGE-MIB, VLANs |

Os **cabos** saem do **LLDP**: se o switch A diz que na porta X está o equipamento B pela porta Y, e as
duas portas existem no NetBox sem cabo, o cabo é criado.

Mesmo padrão do sync da documentação:

- **Dry-run por padrão.** Só grava com `--aplicar`.
- **Idempotente.** Busca antes de criar e só altera o que mudou. Rodar duas vezes seguidas não muda nada
  (há teste automático para isso).
- **Nunca apaga** nada no NetBox. O que sumiu do equipamento só aparece no relatório.
- **Tag própria:** tudo que a coleta cria ou altera recebe a tag **`coleta-equipamentos`**
  (`/dcim/interfaces/?tag=coleta-equipamentos`).
- **Credenciais só de leitura**, num `.env` que não vai para o git (`chmod 600 .env`).
- **Relatório** em Markdown com `--relatorio`.

> [!NOTE]
> **Estado atual (04/12/2026):** o código está pronto e testado só com respostas simuladas
> (`testes/dados/coleta`) e um NetBox falso em memória. Ainda **não foi rodado contra os equipamentos
> reais**, porque falta confirmar que a VM alcança os IPs de gerência e criar as contas de leitura. As
> seções 4 e 5 são o roteiro para isso. Na primeira rodada real, use `--gravar-respostas respostas/`: se
> algum leitor não entender a saída de uma versão específica do VRP ou do RouterOS, essas respostas
> brutas permitem corrigir o código sem precisar acessar o equipamento de novo.

---

## Sumário

1. [Como funciona](#1-como-funciona)
2. [O que precisa existir em cada equipamento (contas de leitura)](#2-o-que-precisa-existir-em-cada-equipamento-contas-de-leitura)
3. [Portas que precisam estar liberadas](#3-portas-que-precisam-estar-liberadas)
4. [Checklist de teste de alcance](#4-checklist-de-teste-de-alcance-rodar-na-vm-ssh-usuario1920210)
5. [Instalação e uso na VM-NETBOX](#5-instalação-e-uso-na-VM-NETBOX)
6. [Segurança](#6-segurança)
7. [Testes](#7-testes)
8. [Limitações conhecidas](#8-limitações-conhecidas)
9. [Estrutura do código](#9-estrutura-do-código)

---

## 1. Como funciona

```mermaid
flowchart LR
    subgraph ORIGEM["NetBox (inventário de alvos)"]
        ALVOS["dispositivos + plataforma<br/>+ IP de gerência"]
    end

    subgraph COLETAR["coletar.py"]
        INV["inventario.py<br/>(+ alvos.toml)"]
        subgraph COL["2. coleta (somente leitura)"]
            CPX["coletores/proxmox.py"]
            CHW["coletores/huawei.py"]
            CMK["coletores/mikrotik.py"]
            CSN["coletores/snmp.py"]
        end
        MOD["3. modelo neutro<br/>(modelo.py)"]
        APL["aplicador.py<br/>compara e grava"]
        INV --> COL --> MOD --> APL
    end

    subgraph EQUIP["Equipamentos"]
        PX[("Proxmox")]
        HW[("Huawei")]
        MK[("MikroTik")]
    end

    subgraph DESTINO["NetBox"]
        NB["série, interfaces<br/>VLANs, IPs, MACs<br/>cabos (LLDP)<br/>VMs e interfaces"]
    end

    JSON[/"coleta.json (opcional)"/]
    REL[/"relatório .md"/]

    ALVOS -- "1. lê" --> INV
    CPX -- "API REST · 8006" --> PX
    CHW -- "SSH (display) · 22" --> HW
    CMK -- "SSH (print) · 22" --> MK
    CSN -. "SNMP · 161" .-> HW
    CSN -. "SNMP · 161" .-> MK
    MOD --> JSON
    APL -- "4. grava<br/>(dry-run padrão)" --> NB
    APL --> REL
```

1. **Inventário** (`nbcoleta/inventario.py`): pega no NetBox os dispositivos do site
   `ifro-pvh-zona-norte` cuja **plataforma** é Huawei VRP, RouterOS ou Proxmox VE e que têm IP de
   gerência (**Primary IPv4** ou **OOB IP**). O arquivo opcional `alvos.toml` completa o que falta (IP
   que ainda não está no NetBox, método SNMP, equipamento a ignorar, nomes de porta).
2. **Coleta** (`nbcoleta/coletores/`): cada coletor roda só comandos de leitura e devolve um modelo
   neutro (`nbcoleta/modelo.py`). Um equipamento que não responde vira erro no relatório e **não
   interrompe** os outros. Para o Proxmox basta um nó responder: a API do cluster devolve todos os nós
   e todas as VMs.
3. **Modelo neutro**: pode ser salvo em JSON (`--salvar-coleta`) e aplicado depois
   (`--carregar-coleta`), sem acessar os equipamentos de novo.
4. **Aplicação** (`nbcoleta/aplicador.py`): reaproveita o cliente idempotente do sync da documentação
   (`nbsync/netbox.py`) e segue estas regras:

| Objeto | Regra |
| :--- | :--- |
| Dispositivo | **Não é criado.** Precisa existir no NetBox (o sync da documentação já criou os 15). Recebe a **série** e a tag. Se não tiver IP primário, o IP de gerência coletado vira o Primary IPv4. |
| Interface que já existe | Casada pelo nome. Atualiza **habilitada, MTU, velocidade, LAG, modo 802.1Q e VLANs**. A **descrição** só é preenchida se estiver vazia (a da documentação é mantida). |
| Nome diferente | A documentação usa nomes como `SFP+ 1`; o equipamento usa `sfp-sfpplus1`. A coleta reconhece os dois como a mesma porta (`nbcoleta/nomes.py`) e **não renomeia**, só lista no relatório. Com `--renomear-interfaces` passa a usar o nome real. Se a equivalência automática não bastar, declare no `alvos.toml`. |
| Porta física que não existe no NetBox | **Não é criada**, só listada no relatório. Com `--criar-interfaces` é criada. |
| Interface lógica (Vlanif, bridge, VLAN, Eth-Trunk, bond) | Criada se faltar. |
| MAC | Cadastrado em *MAC Addresses* (NetBox 4.2+) e marcado como MAC primário da interface. |
| VLAN | Criada no site se faltar. VLAN existente **não é renomeada**. A VLAN 1 é ignorada (`COLETA_VLANS_IGNORADAS`). |
| IP | Criado se faltar e ligado à interface. IP que já existe sem interface (ex.: gateway vindo da documentação) ganha a interface. IP já ligado a **outra** interface **não é movido**: vira conflito no relatório. |
| Cabo | Criado pelo LLDP quando as duas portas existem e nenhuma tem cabo. Se uma delas já tem outro cabo, aparece como divergência e nada muda. O mesmo enlace visto pelos dois lados vira um cabo só. |
| VM / contêiner | Criado ou atualizado no cluster `gtec-cluster-producao`: estado (`running` → active, `stopped` → offline), vCPU, memória, disco, nó (device), VMID no campo *Serial*. VM planejada pela documentação com o mesmo nome passa a refletir a real. Placas de rede, MAC, VLAN e IPs também. VM que sumiu do Proxmox **não é apagada**, só listada. |

---

## 2. O que precisa existir em cada equipamento (contas de leitura)

Crie **uma conta só de leitura por tipo de equipamento**, de preferência limitada ao IP da VM
(`192.0.2.10`).

> [!WARNING]
> Os comandos abaixo são exemplos: confira com o GTEC e com a versão do sistema antes de
> aplicar, porque são mudanças de configuração nos equipamentos de produção.

### 2.1. Proxmox VE: usuário `netbox@pve` com papel `PVEAuditor`

Num shell de qualquer nó (ou em *Datacenter → Permissions* na interface web):

```bash
pveum user add netbox@pve --comment "Leitura para o NetBox (coleta-equipamentos)"
pveum acl modify / --users netbox@pve --roles PVEAuditor
pveum user token add netbox@pve coleta --privsep 0     # mostra o segredo UMA vez: copie para o .env
```

- `PVEAuditor` só lê (nós, rede, VMs, configurações). Não liga, não desliga, não altera nada.
- `--privsep 0` faz o token herdar as permissões do usuário. Se preferir `--privsep 1`, aplique a
  mesma ACL ao token: `pveum acl modify / --tokens 'netbox@pve!coleta' --roles PVEAuditor`.
- **Opcional (IPs das VMs pelo QEMU Guest Agent):** o `PVEAuditor` não lê o guest agent. Para isso crie
  um papel extra com `VM.Monitor` (PVE 8) ou `VM.GuestAgent.Audit` (PVE 9) e aplique em `/vms`. Sem
  ele, as VMs entram sem IP (os contêineres LXC com IP fixo entram com IP de qualquer forma) e o
  relatório avisa.

### 2.2. Huawei (VRP): usuário local de nível 1 com SSH

```text
system-view
 aaa
  local-user netbox-leitura password irreversible-cipher <SENHA_FORTE>
  local-user netbox-leitura privilege level 1
  local-user netbox-leitura service-type ssh
  quit
 ssh user netbox-leitura authentication-type password
 ssh user netbox-leitura service-type stelnet
 stelnet server enable
 lldp enable                          # se o LLDP ainda não estiver ligado (necessário para os cabos)
```

Comandos que a coleta usa (todos `display`): `display version`, `display esn`,
`display interface brief`, `display interface description`, `display port vlan`, `display vlan`,
`display ip interface brief`, `display lldp neighbor brief`. O nome do switch vem do prompt.

Se algum deles for recusado no nível 1, o relatório mostra qual. Aí há duas saídas: subir o usuário
para o nível 2, ou liberar só aquele comando no nível 1, por exemplo
`command-privilege level 1 view shell display port vlan`.

Restrinja o acesso SSH ao IP da VM com uma ACL na VTY (`acl 2000` + `user-interface vty 0 4` +
`acl 2000 inbound`), conforme o padrão do GTEC.

### 2.3. MikroTik (RouterOS v7): grupo só de leitura

```text
/user group add name=netbox-leitura policy=ssh,read,!local,!telnet,!ftp,!reboot,!write,!policy,!test,!winbox,!password,!web,!sniff,!sensitive,!api,!romon,!rest-api
/user add name=netbox-leitura group=netbox-leitura password=<SENHA_FORTE> address=192.0.2.10/32
/ip neighbor discovery-settings set discover-interface-list=all protocol=lldp,mndp,cdp   # LLDP para os cabos
```

- `address=192.0.2.10/32` faz o usuário só conseguir entrar a partir da VM.
- `!sensitive` esconde senhas e chaves da configuração mesmo para leitura.
- Comandos usados (todos `print`): `/system identity|resource|routerboard print`,
  `/interface print`, `/interface bonding|vlan|bridge port|bridge vlan print`,
  `/ip address print`, `/ip neighbor print`.

### 2.4. SNMP (opcional, só se o SSH não puder ser liberado)

Prefira **SNMPv3** com autenticação e criptografia, só leitura, limitado ao IP da VM.

- MikroTik:
  ```text
  /snmp community add name=netbox security=private authentication-protocol=SHA1 encryption-protocol=AES authentication-password=<SENHA1> encryption-password=<SENHA2> read-access=yes write-access=no addresses=192.0.2.10/32
  /snmp set enabled=yes
  ```
  (o nome da community é o usuário SNMPv3)
- Huawei: crie um grupo v3 com `read-view` (sem `write-view`) e um `usm-user` com autenticação SHA e
  privacidade AES (`snmp-agent group v3 ... privacy read-view ...` e
  `snmp-agent usm-user v3 ...`). A sintaxe muda entre versões do VRP: confira na documentação do modelo.

Depois, no `alvos.toml`, use `metodo = "snmp"` para esse switch (ou `metodo_switch = "snmp"` em
`[padrao]` para todos). Na VM é preciso o pacote `snmp` (`sudo apt install snmp`).

### 2.5. NetBox: permissões do token

O token usado pelo `coletar.py` precisa de **view, add e change** (nunca delete) em:

- DCIM: *Device* (só change), *Interface*, *Cable*, **MAC address**, *Device role*
- IPAM: *VLAN*, *IP address*
- Virtualization: *Cluster* (só view), **Virtual machine**, **Interface** (de VM)
- Extras: *Tag*

Recomendado: um usuário separado, `coleta-equipamentos`, com esse conjunto e um token próprio. Assim o
*Changelog* do NetBox mostra o que veio da documentação e o que veio dos equipamentos. Também dá para
reaproveitar o token do `sync-documentacao`, acrescentando *MAC address*, *Virtual machine* e
*Interface (virtualization)* à permissão dele.

---

## 3. Portas que precisam estar liberadas

Todas no sentido **VM (192.0.2.10) → IP de gerência do equipamento**. Nada precisa entrar na VM.

| Porta | Protocolo | Destino | Para quê |
| :--- | :--- | :--- | :--- |
| **22** | TCP | switches Huawei e MikroTik | SSH (coleta principal dos switches) |
| **161** | UDP | switches (só os que usarem SNMP) | SNMP somente leitura |
| **8006** | TCP | pelo menos um nó Proxmox (pve01..pve07) | API do Proxmox |

> [!IMPORTANT]
> Lembre que a VM-NETBOX é um contêiner LXC no GTEC: além dos firewalls do caminho, a rede de gerência
> dos equipamentos precisa ter rota a partir de `192.0.2.0/24`. Quem roda a coleta é a VM, não o seu PC
> pela VPN.

---

## 4. Checklist de teste de alcance (rodar na VM, `ssh usuario@192.0.2.10`)

Troque `IP` pelo IP de gerência de cada equipamento. Marque cada linha:

```bash
sudo apt install -y netcat-openbsd snmp      # uma vez
```

- [ ] **Rota existe:** `ip route get IP` mostra uma saída (via 192.0.2.1 ou direta), sem `unreachable`.
- [ ] **Responde a ping** (pode estar bloqueado; não é obrigatório): `ping -c 3 IP`
- [ ] **SSH aberto nos switches:** `nc -zv -w 3 IP 22` → `succeeded`/`open`.
- [ ] **API do Proxmox aberta:** `nc -zv -w 3 IP 8006` e
      `curl -k -s -o /dev/null -w '%{http_code}\n' https://IP:8006/api2/json/version`
      → `401` significa **alcançou** (só falta o token). `000` significa que não chegou.
- [ ] **Token do Proxmox funciona:**
      `curl -k -s -H 'Authorization: PVEAPIToken=netbox@pve!coleta=SEGREDO' https://IP:8006/api2/json/nodes`
      → lista os nós. (Use `read -s SEGREDO` para não deixar o segredo no histórico.)
- [ ] **Login SSH manual nos switches:** `ssh netbox-leitura@IP`, depois `display version` (Huawei) ou
      `/system resource print` (MikroTik). Aceite a chave do host na primeira vez.
- [ ] **SNMP (só se for usar):**
      `snmpget -v3 -l authPriv -u netbox -a SHA -A 'SENHA1' -x AES -X 'SENHA2' IP 1.3.6.1.2.1.1.5.0`
      → devolve o nome do switch. Sem resposta = UDP 161 bloqueado ou credencial errada.
- [ ] **LLDP ligado:** `display lldp neighbor brief` (Huawei) ou `/ip neighbor print` (MikroTik)
      mostra vizinhos.
- [ ] **Teste da própria ferramenta:** `python coletar.py --testar-acesso` mostra uma tabela com
      alcance e login de cada equipamento. Tudo `ok` = pronto para coletar.

---

## 5. Instalação e uso na VM-NETBOX

```bash
cd ~/netbox-datacenter-sync
git fetch origin && git checkout main && git pull      # depois que este código for mesclado
source ~/automacao-netbox/venv/bin/activate
pip install -r requirements.txt                       # agora inclui o netmiko (SSH)
sudo apt install -y snmp                              # só se for usar SNMP
nano .env                                             # acrescente o bloco "Coleta direta" do .env.exemplo
chmod 600 .env
cp exemplos/alvos.exemplo.toml alvos.toml             # opcional: ajuste nomes e IPs reais
```

### Primeira execução, em etapas

```bash
# 0. Demonstração sem rede nenhuma (respostas simuladas; não conecta no NetBox nem nos equipamentos)
python coletar.py --sem-netbox --alvos exemplos/alvos.exemplo.toml --simular testes/dados/coleta

# 1. Quem seria coletado e se a VM alcança cada um
python coletar.py --testar-acesso

# 2. Coleta real de UM equipamento, só simulando no NetBox, guardando as respostas brutas
python coletar.py --apenas SW-Core01-MKT100g --gravar-respostas respostas/ --relatorio relatorio-coleta.md

# 3. Todos, ainda em simulação
python coletar.py --gravar-respostas respostas/ --salvar-coleta coleta.json --relatorio relatorio-coleta.md

# 4. Revisou o relatório? Grava, começando pelo que tem menos risco
python coletar.py --carregar-coleta coleta.json --etapas dispositivos,vlans,interfaces --aplicar
python coletar.py --carregar-coleta coleta.json --aplicar
```

Leia no relatório, antes de aplicar: **Portas sem correspondente no NetBox** (decida entre mapear no
`alvos.toml` ou usar `--criar-interfaces`), **Nomes diferentes**, **Conflitos de IP** e
**Divergências de cabo**. São esses os pontos em que documentação e realidade discordam.

### Opções da linha de comando

| Opção | O que faz |
| :--- | :--- |
| *(nenhuma)* | Coleta tudo e compara com o NetBox, sem gravar (dry-run) |
| `--aplicar` | Grava no NetBox |
| `--testar-acesso` | Só testa alcance e login de cada alvo |
| `--sem-netbox` | Não conecta ao NetBox (alvos só do `alvos.toml`; tudo aparece como novo) |
| `--alvos ARQ` | Arquivo TOML que completa o inventário (ou variável `COLETA_ALVOS`) |
| `--apenas A,B` | Só esses equipamentos |
| `--etapas ...` | `dispositivos,vlans,interfaces,ips,cabos,vms` (padrão: todas) |
| `--criar-interfaces` | Cria as portas físicas que existem no equipamento e faltam no NetBox |
| `--renomear-interfaces` | Renomeia as interfaces do NetBox para o nome real |
| `--salvar-coleta ARQ` / `--carregar-coleta ARQ` | Separa coleta e gravação (JSON sem senhas) |
| `--gravar-respostas DIR` | Guarda as respostas brutas dos equipamentos (para depurar os leitores) |
| `--simular DIR` | Usa respostas gravadas em vez de conectar (testes/demonstração) |
| `--relatorio ARQ` | Relatório Markdown |
| `-v` | Mostra também o que não mudou |

O código de saída é `0` quando tudo correu bem e `1` quando houve erro de gravação no NetBox (útil se
um dia for agendado com o `systemd`, como em `exemplos/`).

### Arquivo `alvos.toml`

Veja `exemplos/alvos.exemplo.toml`. Resumo:

```toml
[padrao]
metodo_switch = "ssh"            # ou "snmp"

[[alvo]]
nome = "SW-Core01-MKT100g"       # nome do dispositivo no NetBox
tipo = "mikrotik"                # huawei | mikrotik | proxmox
ip = "IP_DE_GERENCIA"
  [alvo.interfaces]              # nome real = nome no NetBox (só quando não casar sozinho)
  "qsfp28-1-1" = "QSFP28 1 (breakout 1)"
```

---

## 6. Segurança

- Credenciais ficam **só** no `.env` (fora do git, `chmod 600`). Não vão para o JSON da coleta, para as
  respostas gravadas, para o relatório nem para o log.
- Todas as contas nos equipamentos são **somente leitura** e, quando o equipamento permite, só aceitam
  login a partir de `192.0.2.10`.
- A coleta só roda comandos de leitura (`display`, `print`, `GET`). Não há nenhum comando de
  configuração no código.
- No NetBox, o token não precisa de permissão de **delete**, porque a ferramenta nunca apaga.
- SNMP: prefira v3 com `authPriv`. Com v2c, a comunidade trafega em texto puro. Note também que o
  `snmpbulkwalk` recebe a senha na linha de comando, que outros usuários da mesma máquina poderiam ver
  com `ps`. Na VM-NETBOX, que só você usa, isso é aceitável.
- `PROXMOX_VERIFY_SSL=false` só enquanto o Proxmox usar o certificado autoassinado de fábrica.

---

## 7. Testes

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

`testes/test_coleta.py` roda sem rede: usa respostas gravadas de um Huawei, dois MikroTik e um
cluster Proxmox (`testes/dados/coleta/`) e um NetBox falso em memória (`testes/netbox_falso.py`). Os
testes verificam os leitores de cada fabricante, o SNMP, o JSON da coleta, o inventário, que o dry-run
não grava nada, que a segunda rodada não muda nada, que portas com nome da documentação são
reconhecidas, que IP de outra interface não é movido e que o enlace LLDP visto pelos dois lados vira um
cabo só.

Quando houver respostas reais em `respostas/`, elas podem virar novos casos de teste (copie a pasta
para `testes/dados/coleta/<equipamento>/`).

---

## 8. Limitações conhecidas

- **Nomes de porta:** a equivalência automática cobre os padrões comuns (`SFP+ 1` = `sfp-sfpplus1`,
  `GE0/0/1` = `GigabitEthernet0/0/1`). Nomes da documentação muito diferentes (ex.: `QSFP28 1 (breakout 1)`)
  precisam do mapeamento no `alvos.toml`.
- **Interfaces dos servidores:** o sync da documentação criou nomes lógicos (`ceph1`, `prod1`, `mgmt`),
  enquanto o Proxmox informa os nomes do Linux (`ens1f0`, `eno1`). Até mapear no `alvos.toml`, os cabos
  switch ↔ servidor descobertos pelo LLDP aparecem em "LLDP sem cabo".
- **Hosts Proxmox:** a API não informa o número de série nem o modelo do servidor. Essas informações
  continuam vindo da documentação (ou do iDRAC/iLO no futuro).
- **Leitores de texto:** a saída de `display` e `print` muda entre versões. Os leitores foram escritos
  para o VRP V200R0xx (S5735) e o RouterOS 7.x e testados com saídas de exemplo, não com os
  equipamentos do LabZero. A primeira rodada real deve usar `--gravar-respostas`.
- **Nada é apagado:** VMs removidas, portas que sumiram e cabos que o LLDP não vê mais só aparecem no
  relatório. A limpeza fica manual, de propósito.

---

## 9. Estrutura do código

```text
coletar.py                      linha de comando
nbcoleta/
  inventario.py                 alvos (NetBox + alvos.toml) e credenciais (.env)
  transporte.py                 SSH (netmiko), SNMP (snmpbulkwalk), API Proxmox (requests), respostas gravadas
  coleta.py                     orquestra a coleta e o --testar-acesso
  coletores/huawei.py           leitores dos comandos display do VRP
  coletores/mikrotik.py         leitores dos comandos print do RouterOS
  coletores/snmp.py             IF-MIB, IP-MIB, ENTITY-MIB, LLDP-MIB, Q-BRIDGE-MIB
  coletores/proxmox.py          nós, rede, VMs e contêineres
  modelo.py                     modelo neutro (vira o JSON da coleta)
  nomes.py                      tipos de porta e equivalência de nomes
  aplicador.py                  regras de gravação no NetBox e relatório
nbsync/netbox.py                cliente idempotente compartilhado com o sync da documentação
testes/test_coleta.py, testes/netbox_falso.py, testes/dados/coleta/
exemplos/alvos.exemplo.toml
```
