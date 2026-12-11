# Planejamento de IaC - Grupo: Equipe-Core

*   **Subdomínio Base:** `exemplo.local`

| Parâmetro de Rede | Valor Planejado | Descrição / Notas |
| :--- | :--- | :--- |
| **VLANs Associadas** | **VLAN 100:** Comunicação interna<br>**VLAN 299:** Logs | - |
| **VNets ID (Proxmox SDN)** | **CORE100** (para VLAN 100)<br>**Logs299** (para VLAN 299) | - |
| **Faixas de IP (IPv4)** | **CORE100:** 10.20.10.0/24<br>**Logs299:** 10.20.29.0/24 | - |
| **Gateways (IPv4)** | **CORE100:** 10.20.10.254<br>**Logs299:** Não há | - |

| VMID Proxmox | Hostname | IP Dedicado | vCPU | RAM (GB) | Storage (GB) | Função Principal / Notas |
| :---: | :--- | :--- | :---: | :---: | :---: | :--- |
| *[Ex: 100]* | *[fw-core-01]* | *[A definir]* | *[A definir]* | *[A definir]* | *[A definir]* | Firewall |
