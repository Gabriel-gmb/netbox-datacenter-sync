# netbox-datacenter-sync

Sincronização automática do inventário do **NetBox** a partir do repositório de documentação
[`GTEC-IFRO/documentacao_datacenter`](https://github.com/GTEC-IFRO/documentacao_datacenter),
do Datacenter LabZero (GTEC, IFRO Campus Porto Velho Zona Norte).

A ideia é simples: **a documentação em Markdown continua sendo a fonte da verdade**, e o NetBox
passa a refletir o que está documentado (servidores, switches, portas, cabos, VLANs, prefixos,
gateways, grupos e VMs planejadas). Assim o NetBox fica pronto para servir de base ao monitoramento
(Zabbix, Grafana etc.) sem cadastro manual repetido.

- Linguagem: Python 3 com [pynetbox](https://github.com/netbox-community/pynetbox) (API REST do NetBox).
- Testado contra **NetBox 4.7.3** (mesma versão da VM-NETBOX) com **pynetbox 7.9.0**.
- Por padrão **só simula** (dry-run). Só grava com `--aplicar`.
- **Idempotente**: busca antes de criar e só altera o que mudou. Rodar duas vezes seguidas não muda nada.
- **Nunca apaga** nada no NetBox.
- URL e token ficam em variáveis de ambiente (`.env`), nunca no código.

> **Dois módulos neste repositório**
>
> | Módulo | Comando | Fonte | Guia |
> | :--- | :--- | :--- | :--- |
> | `nbsync` | `python sincronizar.py` | Documentação em Markdown (`documentacao_datacenter`) | este README |
> | `nbcoleta` | `python coletar.py` | Os próprios equipamentos: API do Proxmox, SSH/SNMP nos switches Huawei e MikroTik, LLDP | [COLETA.md](COLETA.md) |
>
> Os dois seguem as mesmas regras (dry-run por padrão, idempotentes, nunca apagam) e usam tags
> diferentes (`documentacao-datacenter` e `coleta-equipamentos`), para saber de onde veio cada dado.

---

## Sumário

1. [Como a automação funciona](#1-como-a-automação-funciona-passo-a-passo)
2. [Configuração no NetBox (pela interface web)](#2-configuração-no-netbox-pela-interface-web)
3. [Instalação na VM-NETBOX](#3-instalação-na-VM-NETBOX)
4. [Primeira execução](#4-primeira-execução-em-etapas-sem-pressa)
5. [Uso no dia a dia](#5-uso-no-dia-a-dia)
6. [Ajustes sem mexer na lógica: `nbsync/mapeamento.py`](#6-ajustes-sem-mexer-na-lógica-nbsyncmapeamentopy)
7. [Avisos que a documentação atual gera](#7-avisos-que-a-documentação-atual-gera)
8. [Segurança](#8-segurança)
9. [Testes](#9-testes)
10. [Limitações e próximos passos](#10-limitações-e-próximos-passos)
11. [Estrutura do código](#11-estrutura-do-código)

---

## 1. Como a automação funciona (passo a passo)

```mermaid
flowchart LR
    subgraph DOCS["documentacao_datacenter (Markdown)"]
        MD["docs/00.1_servidores.md<br/>docs/00.3_storage.md<br/>docs/01.x_SW-*.md (portas)<br/>docs/02.1_vlans.md<br/>docs/02.2_enderecamento.md<br/>docs/iac/*.md"]
    end

    subgraph SYNC["netbox-datacenter-sync"]
        EXT["extrator.py<br/>- lê as tabelas Markdown<br/>- monta um modelo neutro<br/>- gera avisos"]
        SIN["sincronizador.py<br/>2. compara com o NetBox<br/>e cria/atualiza"]
        EXT --> SIN
    end

    subgraph NB["NetBox"]
        OBJ["Dispositivos<br/>Interfaces<br/>Cabos<br/>VLANs<br/>Prefixos/IPs<br/>Tenants<br/>Cluster/VMs"]
    end

    MD -- "1. lê" --> EXT
    SIN -- "3. API REST<br/>(pynetbox)" --> OBJ
```

1. **Leitura** (`nbsync/extrator.py`): o script percorre a pasta `docs/` do repositório e lê as
   tabelas Markdown. Ele não depende de nomes exatos de arquivo, e sim de padrões
   (`00.1_*.md`, `01.*_*.md`, `02.1_*.md`, `02.2_*.md`, `docs/iac/*.md`) e dos títulos das colunas.
2. **Modelo**: tudo vira um modelo neutro (dispositivos, interfaces, cabos, VLANs, prefixos, IPs,
   tenants, VMs). Você pode salvar esse modelo em JSON com `--exportar-json` para revisar o que foi
   entendido. Nessa etapa também são gerados **avisos** sobre inconsistências da documentação.
3. **Comparação e gravação** (`nbsync/sincronizador.py` e `nbsync/netbox.py`): para cada objeto,
   na ordem de dependência (tag → site → locais/rack → fabricantes/tipos/funções → VLANs →
   dispositivos → interfaces → cabos → prefixos/IPs → VMs), o script:
   - **busca** no NetBox pela chave natural (ex.: dispositivo = nome + site; VLAN = VID + site;
     interface = dispositivo + nome; prefixo = prefixo sem VRF);
   - se **não existe**, cria (`[CRIAR]`);
   - se **existe e algum campo mantido pela automação mudou**, atualiza só esses campos (`[ATUALIZAR]`);
   - se está igual, não faz nada (`[OK]`, visível com `-v`).
   - Cabos: só cria se nenhuma das duas portas já tiver cabo. Se já houver um cabo diferente,
     mostra `[CONFLITO]` e não mexe.
4. **Marcação**: todo objeto criado ou atualizado recebe a tag **`documentacao-datacenter`**, para você
   filtrar no NetBox o que veio da automação. Tags que já existiam no objeto são mantidas.
5. **Resumo**: no fim aparecem as contagens e os avisos. Com `--relatorio arquivo.md` isso também é salvo.

### O que é criado no NetBox

| Documentação | Objeto no NetBox | Detalhes |
| :--- | :--- | :--- |
| `00.1_servidores.md` (PVE Node 01..07, PBS Node 01) | **Dispositivos** `pve01`..`pve07`, `pbs01` | Fabricante/tipo (HPE ProLiant DL380 Gen10, Dell), função, plataforma (Proxmox VE / PBS), CPU/RAM/discos/NICs nos comentários. Os `pve` entram no cluster. |
| `00.3_storage.md` | Dispositivo `nas01` (QNAP TS-855X) | Atributos nos comentários. |
| `01.x_SW-*.md` (identificação) | **Dispositivos** switch (`SW-Core01-MKT100g`... `SW-Campus01`) | Fabricante/modelo, plataforma (RouterOS v7, Huawei VRP), local e rack. |
| `01.x_SW-*.md` (tabelas de portas) | **Interfaces** dos switches (inclusive as LIVRES) | Tipo físico (SFP28, SFP+, QSFP28, RJ45), velocidade, descrição, modo 802.1Q (access/tagged/tagged-all) e VLANs. |
| Destino das portas (`pve01 (Interface Ceph 1)` etc.) | **Interfaces dos servidores** e **LAGs** | `ceph1/ceph2` em `bond-ceph`, `prod1/prod2` em `bond-prod`, `backup1/backup2` em `bond-backup`, `mgmt`, `bmc` (iDRAC/iLO, só gerência), `eth-10g`/`eth-2.5g` no NAS. |
| Pares de portas | **Cabos** (56) | O ISL citado nos dois switches vira um cabo só. |
| `02.1_vlans.md` | **VLANs** (site `ifro-pvh-zona-norte`) | Nome, status, descrição, categoria/MTU/VNet nos comentários. |
| `02.2_enderecamento.md` | **Prefixos** (escopo: site) e **IPs de gateway** | Prefixo ligado à VLAN; gateway criado como IP com a máscara do prefixo. |
| `docs/iac/*.md` | **Tenants** (Equipe-Core, Equipe-Academica...) | Os VLANs, prefixos e gateways do grupo recebem o tenant. VLANs só citadas no IaC (101, 201, 298, 299) também são criadas. |
| `docs/iac/*.md` (inventário) | **VMs planejadas** (opcional) | Só com `--incluir-vms-planejadas`: status `planned`, VMID planejado nos comentários. Hoje são todas exemplos (`[Ex: ...]`). |
| (fixo) | Cluster `gtec-cluster-producao` (tipo Proxmox VE), local "Datacenter LabZero (GTEC)", rack "Rack Principal", local "Sala Técnica de Redes (CGTI)" | Nomes ajustáveis em `nbsync/mapeamento.py`. |

Com a documentação atual isso dá cerca de **390 objetos**: 15 dispositivos, 148 interfaces, 56 cabos,
37 VLANs, 36 prefixos, 13 gateways, 11 tenants e 45 VMs planejadas (se incluídas).

**O que já existe no NetBox não é perdido**: o site `ifro-pvh-zona-norte` e o fabricante `Dell` são
reaproveitados (o site nunca é alterado), e objetos fora da documentação, como o `estacao-01`
e os IPs `192.0.2.x/32`, não são tocados.

---

## 2. Configuração no NetBox (pela interface web)

Faça isso uma vez, logado como `admin` em http://192.0.2.10.

### 2.1. Criar um usuário só para a automação

Assim o token da automação não tem os poderes do admin e fica fácil saber o que foi feito por ela
(no **Changelog** do NetBox o autor aparece como esse usuário).

1. Menu **Admin → Authentication → Users → + Add** (`/users/users/add/`).
2. Username: `sync-documentacao`. Defina uma senha forte (ela não será usada pela automação).
   Deixe **Staff** e **Superuser** desmarcados. Salve.

### 2.2. Dar permissão só ao que a automação usa

1. Menu **Admin → Authentication → Permissions → + Add** (`/users/permissions/add/`).
2. Name: `Sincronizacao documentacao_datacenter`. **Enabled** marcado.
3. **Actions**: marque **Can view**, **Can add** e **Can change**. **Não** marque **Can delete**:
   a automação nunca apaga nada.
4. **Object types**, selecione:
   - DCIM: *Site, Location, Rack, Manufacturer, Device type, Device role, Platform, Device, Interface, Cable*
   - IPAM: *VLAN, Prefix, IP address*
   - Tenancy: *Tenant*
   - Extras: *Tag*
   - Virtualization: *Cluster type, Cluster, Virtual machine*
5. Em **Assignment → Users**, adicione `sync-documentacao`. Salve.

> [!NOTE]
> Essa lista exata de permissões foi testada num NetBox 4.7.3: a sincronização completa rodou sem erro
> com esse usuário.

### 2.3. Criar o token de API

1. Menu **Admin → Authentication → API Tokens → + Add** (`/users/tokens/`).
2. **User**: `sync-documentacao`. **Write enabled**: marcado. Descrição: `netbox-datacenter-sync`.
   Opcional: em **Allowed IPs**, coloque `192.0.2.10/32` (o token só funciona a partir da própria VM).
3. Salve e **copie o token na hora** (começa com `nbt_`). O NetBox 4.7 não mostra o valor de novo.
4. Guarde só no arquivo `.env` da VM (passo 3.3), nunca em commit, documento ou chat.

### 2.4. Tag, filtros e conferência

- A tag `documentacao-datacenter` é criada sozinha na primeira execução.
- Para ver tudo que veio da automação: **Customization → Tags → documentacao-datacenter**, ou adicione
  `?tag=documentacao-datacenter` em qualquer lista (ex.: `/dcim/devices/?tag=documentacao-datacenter`).
- Dica: salve esse filtro em **Customization → Saved Filters** para usar nas listas.
- Para auditar: **Operations → Change Log** (`/core/changelog/`), filtrando pelo usuário `sync-documentacao`.

### 2.5. Precisa de campos personalizados (Custom Fields)?

**Não.** A automação usa só campos nativos (descrição, comentários, tags, tenant, status). Se no futuro
o GTEC quiser campos estruturados (ex.: `vmid` nas VMs, `perna_lacp` nas interfaces), crie em
**Customization → Custom Fields** e acrescente o campo no `sincronizador.py`.

### 2.6. Recursos do NetBox que podem complementar (opcionais)

- **Event Rules + Webhooks** (**Operations → Integrations**): o NetBox pode avisar outro sistema quando
  um objeto muda. Exemplo para monitoramento: quando um dispositivo com a tag `documentacao-datacenter`
  for criado ou alterado, chamar um webhook que cadastra o host no Zabbix. É o caminho natural para
  "facilitar o monitoramento" depois que o inventário estiver no NetBox.
- **Data Sources** (**Operations → Data Sources**): o NetBox consegue sincronizar um repositório Git,
  mas para arquivos de scripts, templates e contexto de configuração, não para criar inventário a
  partir de Markdown. Por isso a leitura do Markdown fica neste script.
- **Custom Scripts** (**Customization → Scripts**): dá para empacotar esta sincronização como um script
  executado de dentro do NetBox (botão "Run" e agendamento pela interface). Fica como evolução futura;
  a versão em linha de comando é mais simples de testar e manter agora.

---

## 3. Instalação na VM-NETBOX

O venv `~/automacao-netbox/venv` já tem o pynetbox 7.9.0, então não precisa instalar nada novo.

### 3.1. Copiar este projeto para a VM

```bash
# na VM-NETBOX, como usuario
cd ~
# copie a pasta netbox-datacenter-sync para ~/netbox-datacenter-sync (scp, git clone ou pendrive)
cd ~/netbox-datacenter-sync
~/automacao-netbox/venv/bin/python -c "import pynetbox; print(pynetbox.__version__)"   # deve mostrar 7.9.0
```

Se for usar outro venv: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.

### 3.2. Clonar o repositório da documentação

O repositório é privado. Use uma **deploy key somente leitura** (recomendado) ou um token pessoal
*fine-grained* só com leitura de conteúdo desse repositório:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/documentacao_datacenter -N "" -C "VM-NETBOX leitura documentacao"
cat ~/.ssh/documentacao_datacenter.pub
# Um admin da organização cadastra essa chave em:
# GitHub > GTEC-IFRO/documentacao_datacenter > Settings > Deploy keys > Add (sem "Allow write access")
cat >> ~/.ssh/config <<'EOF'
Host github-documentacao
    HostName github.com
    User git
    IdentityFile ~/.ssh/documentacao_datacenter
EOF
git clone github-documentacao:GTEC-IFRO/documentacao_datacenter.git ~/documentacao_datacenter
```

### 3.3. Criar o arquivo `.env`

```bash
cd ~/netbox-datacenter-sync
cp .env.exemplo .env
chmod 600 .env
nano .env      # cole o token nbt_... do passo 2.3 e confira NETBOX_URL e DOCS_REPO
```

---

## 4. Primeira execução (em etapas, sem pressa)

Todos os comandos rodam em `~/netbox-datacenter-sync` com `PY=~/automacao-netbox/venv/bin/python`.

```bash
PY=~/automacao-netbox/venv/bin/python

# 1) Só ler a documentação (não conecta no NetBox). Mostra o que seria criado e os avisos.
$PY sincronizar.py --offline --relatorio relatorio-offline.md --exportar-json modelo.json

# 2) Comparar com o NetBox real, sem gravar (dry-run, o padrão).
$PY sincronizar.py --relatorio relatorio-dryrun.md

# 3) Backup do banco ANTES da primeira gravação.
sudo -u postgres pg_dump netbox | gzip > ~/backup_netbox_$(date +%F_%H%M).sql.gz

# 4) Gravar. Dá para ir por partes:
$PY sincronizar.py --aplicar --etapas base,dispositivos
$PY sincronizar.py --aplicar --etapas base,dispositivos,interfaces,cabos
$PY sincronizar.py --aplicar                                   # tudo (sem as VMs planejadas)
$PY sincronizar.py --aplicar --incluir-vms-planejadas          # opcional

# 5) Rodar de novo: o resumo deve mostrar só "objetos já corretos (sem mudança)".
$PY sincronizar.py
```

Depois confira na interface: **Devices → pve01 → Interfaces** (cabos e LAG), **IPAM → VLANs**,
**IPAM → Prefixes**, e use o botão **Trace** de uma interface para ver o caminho do cabo.

> [!TIP]
> Se você ainda não tiver certeza de que todo o hardware está instalado, use
> `--status-dispositivos planned` na primeira gravação. Depois é só mudar e rodar de novo.

---

## 5. Uso no dia a dia

Quando alguém atualizar a documentação no GitHub:

```bash
$PY sincronizar.py --git-pull            # atualiza o repositório e mostra o que mudaria
$PY sincronizar.py --git-pull --aplicar  # aplica
```

### Agendar (opcional)

Os arquivos em `exemplos/` criam um *timer* do systemd que roda todo dia às 06:00:

```bash
mkdir -p ~/netbox-datacenter-sync/logs
sudo cp exemplos/netbox-sync.service exemplos/netbox-sync.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now netbox-sync.timer
systemctl list-timers netbox-sync.timer
journalctl -u netbox-sync.service -n 100     # saída da última execução
```

Recomendação: só agende depois de algumas execuções manuais bem conferidas.

### Opções da linha de comando

| Opção | O que faz |
| :--- | :--- |
| *(nenhuma)* ou `--dry-run` / `--check` | Compara com o NetBox e mostra o que faria. Não grava. |
| `--aplicar` | Grava no NetBox. |
| `--offline` | Não conecta no NetBox; lista o que seria criado a partir da documentação. |
| `--repo PASTA` | Pasta do `documentacao_datacenter` (ou `DOCS_REPO` no `.env`). |
| `--git-pull` | Roda `git pull --ff-only` no repositório antes. |
| `--etapas a,b,c` | Limita as etapas: `base, dispositivos, interfaces, cabos, ipam, vms`. |
| `--incluir-vms-planejadas` | Cria as VMs de exemplo do IaC com status `planned`. |
| `--status-dispositivos X` | `active` (padrão), `planned`, `staged` ou `offline`. |
| `--relatorio ARQ.md` | Salva contagens, avisos e erros em Markdown. |
| `--exportar-json ARQ.json` | Salva o modelo lido da documentação. |
| `--env-file ARQ` | Outro arquivo de variáveis (padrão `.env`). |
| `-v` | Mostra também os objetos sem mudança. |

Código de saída: `0` sem erros, `1` se algum objeto falhou, `2` configuração faltando, `3` NetBox inacessível.

---

## 6. Ajustes sem mexer na lógica: `nbsync/mapeamento.py`

Todas as decisões de nomes estão nesse arquivo:

- `MODELOS`: texto "Fabricante / Modelo" da documentação → fabricante e modelo no NetBox
  (ex.: os modelos exatos do Dell do `pve07` e do `pbs01` ainda não constam na documentação).
- `LOCAIS`: localização física → Location e Rack.
- `FUNCOES`, `PLATAFORMAS`: nomes e cores das funções e sistemas operacionais.
- `CLUSTER_NOME`: nome do cluster Proxmox de produção (não consta na documentação; hoje é `gtec-cluster-producao`).
- `INTERFACES_SERVIDOR`: como "Interface Ceph 1", "Interface Prod 2" etc. viram `ceph1`, `prod2`...
- `VLAN_CORRECOES`: correções de numeração de VLAN (ver avisos abaixo).

Se a documentação ganhar um formato novo de linha, o script avisa ("sem regra em mapeamento...") em vez de inventar.

---

## 7. Avisos que a documentação atual gera

Na versão lida (zip de 03/12/2026) o script encontrou estes pontos, que valem uma revisão pelo GTEC:

1. **VLANs 4100, 4101, 4103, 4104 e 4105 são inválidas.** O padrão 802.1Q só vai até 4094 e o NetBox
   recusa esses números. Elas aparecem nas portas dos switches (Ceph, Corosync, backup, iDRAC) e no
   catálogo. Pelo catálogo, o mais provável é que sejam 4000, 4001, 4003 e 4004, mas isso precisa ser
   confirmado. Enquanto isso, as portas ficam sem essas VLANs. Depois da confirmação, basta preencher
   `VLAN_CORRECOES` e rodar de novo.
2. **Prefixos repetidos**: `10.20.110.0/24` está na VLAN 100 e na 1101 (Tooling); `10.20.120.0/24` na
   VLAN 200 e na 1102 (Core). O script mantém na primeira VLAN e avisa.
3. **VLANs só no IaC**: 101, 201, 298 e 299 (GTEC-Public e logs do Equipe-Core) não estão no catálogo `02.1`.
4. **VLAN 200** aparece como "Gerência de Servidores Core" no catálogo e como "Gerência Dedicada Ceph"
   nos switches de 100G.
5. Outros pontos vistos na leitura (não automatizados): a tabela de iDRAC/iLO do Huawei chama de iDRAC
   portas de servidores HP (que têm iLO); `03_storage.md` ainda cita o NAS ligado num "Switch Dell Core
   N1524" e os arquivos de IaC citam um "Switch Dell Core" que não está no inventário; o staging usa
   `10.200.41-44.x`, enquanto o catálogo indica `10.0.41-44.0/24`; as VMs do IaC ainda são só exemplos.

---

## 8. Segurança

- Token e URL só no `.env` (com `chmod 600`) ou em variáveis de ambiente. O `.env` está no `.gitignore`.
- Usuário dedicado com permissão mínima (sem *delete*), e token opcionalmente restrito ao IP da VM.
- O NetBox da VM usa HTTP sem TLS; por isso o ideal é rodar o script **na própria VM** (o token não
  passa pela rede). Quando o HTTPS for configurado, troque `NETBOX_URL` para `https://`.
- Faça backup do banco antes da primeira gravação e antes de mudanças grandes na documentação.

---

## 9. Testes

```bash
pip install -r requirements-dev.txt
python -m pytest -q testes          # testes offline com a documentação de exemplo em testes/dados
```

Validação feita durante o desenvolvimento, num NetBox **4.7.3** de teste (imagem Docker oficial
`netboxcommunity/netbox:v4.7.3`) com **pynetbox 7.9.0** e token v2 (`nbt_`):

- NetBox pré-carregado como o da VM (site `ifro-pvh-zona-norte`, fabricante Dell, `estacao-01`,
  IPs `192.0.2.x/32`): o dry-run reaproveitou o site e o Dell; a gravação criou 389 objetos sem erro;
  os objetos antigos ficaram intactos.
- Segunda execução: **0 criações, 0 atualizações** (391 objetos "já corretos").
- Descrição alterada à mão numa porta: o dry-run mostrou `[ATUALIZAR] ... description`.
- Cabo trocado à mão: o script mostrou `[CONFLITO]` e não mexeu.
- Banco novo com o usuário `sync-documentacao` (só view/add/change): sincronização completa sem erros.

---

## 10. Limitações e próximos passos

- **Monitoramento**: com o inventário no NetBox, o próximo passo é alimentar o Zabbix (o
  `zabbix-01` já está planejado no Equipe-Core), por Event Rules/Webhooks do NetBox ou por um
  script que leia o NetBox e cadastre os hosts.
- **VMs reais**: a documentação só tem VMs de exemplo. Para inventário real das VMs, o caminho é ler a
  API do Proxmox (ex.: projeto `netbox-proxbox` ou um script próprio), já que o Proxmox sabe o que
  está rodando.
- **IPs dos hosts**: a documentação de produção ainda não tem os IPs de gerência de cada servidor; quando
  tiver, dá para criar os IPs e ligar às interfaces `mgmt` e `bmc`.
- **Staging** (`docs/staging/`) e **RT-RNP** não são importados nesta versão.
- **Posição no rack (U)** não consta na documentação; os dispositivos entram no rack sem posição.

---

## 11. Estrutura do código

```text
netbox-datacenter-sync/
├── sincronizar.py            # linha de comando (dry-run, --aplicar, --offline, relatório)
├── nbsync/
│   ├── markdown.py           # leitor de tabelas Markdown
│   ├── extrator.py           # documentação -> modelo neutro + avisos
│   ├── mapeamento.py         # regras de nomes (o arquivo para ajustar)
│   ├── netbox.py             # acesso idempotente ao NetBox (buscar/criar/atualizar, nunca apagar)
│   └── sincronizador.py      # ordem das etapas e montagem dos objetos do NetBox
├── coletar.py                # coleta direta nos equipamentos (ver COLETA.md)
├── nbcoleta/                 # inventário, coletores (Proxmox, Huawei, MikroTik, SNMP), aplicador
├── COLETA.md                 # guia da coleta: credenciais, portas, checklist de alcance
├── testes/                   # pytest + documentação de exemplo + respostas simuladas dos equipamentos
├── exemplos/                 # service e timer do systemd, alvos.exemplo.toml
├── .env.exemplo              # modelo de configuração (sem segredos)
└── requirements.txt
```

---

**Projeto**: NetBox do LabZero / GTEC, IFRO Campus Porto Velho Zona Norte.<br>
**Autor**: Gabriel Mota Barroso. **Coordenação do GTEC**: Prof. Jhordano Malacarne Bravim.
