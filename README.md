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
        FLUX["FluxCD + SOPS/Age + Grafana Alloy"]
        MCP["platform-observability<br/>prometheus-mcp + ops-mcp"]
        S0["Namespace spoke-dashboard (homelab-dashboard)"]
        S1["Namespace spoke-mediaserver (homelab-mediaserver)"]
        S2["Namespace spoke-hermes (homelab-hermes)"]
    end
    PVE --> HUB
    PVE --> K3S
    TS --> TR
    TR -->|"Rede privada"| IN
    TR -->|"Proxmox VE"| PVE
    IN --> S0
    IN --> S1
    IN --> S2
    S2 -->|"MCP interno"| MCP
    MCP -->|"ops-mcp"| FLUX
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
| `kubernetes/platform/` | Namespaces, `alloy`, `intel-gpu-exporter`, `kube-state-metrics`, `prometheus-mcp` para consultas e `ops-mcp` para operações restritas. |
| `ops-mcp/` | Serviço MCP interno do Hermes, testes e Dockerfile. |
| `kubernetes/spokes-registry/` | Registro declarativo dos Spokes `dashboard`, `mediaserver` e `hermes`. |
| `kubernetes/templates/spoke-starter/` | Template padrão (**Spoke Factory**) para criar novos Spokes em minutos. |
| `docs/` | ADRs arquiteturais (`docs/adr/`) e o roteiro de virada assistida (`docs/cutover-runbook.md`). |

## Armazenamento do Proxmox

O [coletor do PVE](infrastructure/ansible/playbooks/files/homelab-pve-host) é instalado pelo playbook `pve.yml` com a tag `pve_host_collector`. A cada minuto o serviço `homelab-textfile@pve-host` publica atomicamente os valores para o Node Exporter. O Prometheus consulta o job `pve-host` a cada 30 segundos.

- `pve_nvme_media_errors`, `pve_nvme_temperature_celsius` e `pve_nvme_percentage_used` vêm do SMART. Os rótulos identificam o controlador e um nome curto do modelo. A [regra S70BladeMediaErrors](infrastructure/hub/observability/prometheus/rules/storage.yml) envia um alerta crítico ao Alertmanager quando o total do S70 Blade supera 16. O receptor padrão não tem webhook externo.
- `pve_nvme_timeouts_total` e `pve_nvme_resets_total` contam eventos do kernel mantidos no journal do boot atual. Reinícios ou expiração do journal podem reduzir as contagens.
- `pve_vzdump_last_timestamp_seconds` é o fim em tempo Unix da última tarefa de backup concluída no nó. `pve_vzdump_last_success` vale 1 para OK e 0 para outro resultado. Esses valores descrevem a tarefa inteira.
- `pve_host_collect_success` indica se a coleta de cada fonte funcionou. Uma falha omite os dados indisponíveis. O MCP descarta leituras com erro de textfile, exportador fora do ar ou arquivo com 180 segundos ou mais. Valide o limiar com `promtool test rules scripts/storage-rules.test.yml`.

## Operações pelo Hermes

O Hermes acessa o `ops-mcp` em `http://ops-mcp.platform-observability.svc.cluster.local:8085/mcp` com `OPS_MCP_HERMES_TOKEN`. A [política de rede](kubernetes/platform/observability/ops-mcp.yaml) aceita apenas o pod do Hermes. O serviço consulta inventário, Flux, Prometheus, Loki e PRs do Renovate. A contagem do Compose indica contêineres em execução. Métricas ausentes ou antigas retornam `null`.

O [RBAC e a política de admissão](kubernetes/platform/observability/ops-mcp-access.yaml) impedem acesso a Secrets e restringem alterações diretas à solicitação de reconciliação e à pausa ou retomada das Kustomizations dos três Spokes. Cada escrita exige prévia e aprovação humana. O `confirm_token` vale cinco minutos, uma operação e uma revisão.

Os dois tokens GitHub opcionais estão ausentes. Sem `OPS_GITHUB_READ_TOKEN`, as consultas ao GitHub e a verificação da revisão para reconciliar ficam limitadas aos repositórios públicos. Sem `OPS_GITHUB_WRITE_TOKEN`, ficam bloqueados reinícios, Jobs, edições de configuração e reversões via Git. Para habilitá-los, use credenciais dedicadas no Secret `ops-mcp-secrets` com SOPS/Age. Restrinja a escrita aos Spokes e nunca reutilize o token do Renovate.

Após publicar uma alteração em `main`, o serviço acompanha a reconciliação e a prontidão por até 90 segundos. Em caso de falha, tenta reverter o próprio commit. Se houver conflito com outra revisão, exige intervenção manual.

Para testar sem acesso ao cluster, use Git, Node.js e Python com as dependências de `ops-mcp/requirements.txt` instaladas em um ambiente virtual fora do repositório.

```bash
(cd ops-mcp && python -B -m unittest discover -v -s tests)
```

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
