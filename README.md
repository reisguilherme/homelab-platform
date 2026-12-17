# homelab-platform (HUB)

Infraestrutura compartilhada do **HomeServer** no modelo **Hub & Spoke**, construída sobre **Proxmox VE + OpenTofu + Ansible + Traefik + Prometheus/Loki/Alloy/Alertmanager + K3s + FluxCD + SOPS/Age**.

> [!NOTE]
> O estado anterior ao refactor (`6641556`) foi preservado na branch/tag `archive/legacy-2026-11`. A branch `main` contém exclusivamente a arquitetura declarativa limpa.

## Arquitetura Geral

```mermaid
flowchart TB
    PVE["Proxmox VE (pve01)<br/>NVMe 1 + NVMe 2 (nvme-secondary) + HD USB 18 TB + iGPU QuickSync"]
    subgraph HUB["VM 100: homelab-hub (2,5 GiB RAM)"]
        TS["Tailscale + CoreDNS Split-DNS"]
        TR["Traefik Hub Ingress<br/>ACME Cloudflare DNS-01 (*.greis.dev.br)"]
        OBS["Prometheus + Loki + Grafana Alloy + Alertmanager + PVE Exporter"]
    end
    subgraph K3S["VM 200: homelab-k3s (10,0 GiB RAM)"]
        IN["Traefik K3s"]
        FLUX["FluxCD + SOPS/Age + Grafana Alloy + Prometheus-MCP"]
        S0["Namespace spoke-dashboard (homelab-dashboard)"]
        S1["Namespace spoke-mediaserver (homelab-mediaserver)"]
        S2["Namespace spoke-hermes (homelab-hermes)"]
        S3["Namespace spoke-vaultwarden (pronto p/ ativar)"]
    end
    PVE --> HUB
    PVE --> K3S
    TS --> TR
    TR -->|"Rede privada"| IN
    TR -->|"Proxmox VE"| PVE
    IN --> S0
    IN --> S1
    IN --> S2
    OBS -.->|"Scrape & Logs"| K3S
```

## Acesso e autenticação

O Hub termina TLS, restringe a origem com `private-network-only` e aplica `security-headers`. O Ingress de cada Spoke interno aceita apenas a VM 100 por meio de `hub-only`. A rota `spokes-external-ready` também permanece privada. A porta de TV `:8096` atende à rede local.

Cada serviço exige login nativo. No Proxmox, use `root@pam` pela interface privada ou pelo acesso LAN direto. Preserve o SSH administrativo por chave e a conta técnica `prometheus@pve` do exporter. A autenticação humana e a credencial de cada integração são independentes. Consulte o [roteiro de validação](docs/cutover-runbook.md#passo-5--checklist-de-aceite-e-encerramento-do-legado).

## Estrutura do Repositório

| Diretório | Responsabilidade |
|---|---|
| `infrastructure/proxmox/` | OpenTofu: VMs `100` e `200`, firewall do host e das VMs, passthrough USB/iGPU e backups `vzdump` no `nvme-secondary`. |
| `infrastructure/ansible/` | Playbooks Ansible: bootstrap da `homelab-hub`, mounts UUID com `RequiresMountsFor`, K3s e FluxCD + SOPS/Age. |
| `infrastructure/hub/` | Docker Compose da `VM 100`: Traefik, CoreDNS, Prometheus, Loki, Grafana Alloy, Alertmanager e PVE Exporter. |
| `kubernetes/clusters/homelab/` | Entrypoints raiz do FluxCD (`platform` + `spokes-registry`) com descriptografia `SOPS/Age`. |
| `kubernetes/platform/` | Namespaces de plataforma, `alloy`, `intel-gpu-exporter`, `kube-state-metrics` e `prometheus-mcp` (somente leitura para o Hermes). |
| `kubernetes/spokes-registry/` | Registro declarativo dos Spokes (`dashboard`, `mediaserver`, `hermes` e `vaultwarden` pronto para ativação). |
| `kubernetes/templates/spoke-starter/` | Template padrão (**Spoke Factory**) para criar novos Spokes em minutos. |
| `docs/` | ADRs arquiteturais (`docs/adr/`) e o roteiro de virada assistida (`docs/cutover-runbook.md`). |

## Validação Local

Requer Node.js (`>= 20`) e `kubectl` (`>= 1.30`, com `kustomize` embutido):

```bash
node scripts/validate.mjs
```

Para validar sintaxe OpenTofu localmente quando `tofu` estiver instalado:

```bash
tofu -chdir=infrastructure/proxmox init -backend=false
tofu -chdir=infrastructure/proxmox validate
```
