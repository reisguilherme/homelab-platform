# homelab-platform — Guia do Agente (HUB)

Este repositório define a **Camada 0 (Proxmox VE)** e a **Camada 1 (HUB — `VM 100 homelab-hub`)**, além do bootstrap do cluster **K3s + FluxCD (`VM 200 homelab-k3s`)** e do **Registry Declarativo de Spokes**.

## Fronteiras do Repositório

- **O que pertence aqui:**
  - `infrastructure/proxmox/`: OpenTofu declarativo das VMs `100` (`homelab-hub`) e `200` (`homelab-k3s`), firewall do host Proxmox e VMs, mapeamentos USB/PCI (HD 18 TB + iGPU Intel QuickSync) e backups diários `vzdump` no `nvme-secondary`.
  - `infrastructure/ansible/`: Playbooks idempotentes para Ubuntu 24.04 (`hub` com Docker + Tailscale; `k3s` com mounts UUID via `systemd RequiresMountsFor`, `/dev/dri`, K3s, `sops-age` e `flux bootstrap`).
  - `infrastructure/hub/` contém os sete serviços da VM 100 — Traefik com ACME Cloudflare DNS-01 `*.greis.dev.br`, CoreDNS Split-DNS, Prometheus, Loki, Grafana Alloy, Alertmanager e PVE Exporter.
  - Traefik limita a origem pela rede privada. Cada serviço autentica `root` no próprio domínio. No PVE, preservar `root@pam`, acesso SSH por chave e a conta técnica `prometheus@pve`.
  - `kubernetes/` reúne o bootstrap FluxCD (`clusters/homelab/`), os agentes de observabilidade e os serviços internos `prometheus-mcp` e `ops-mcp` (`platform/`), o registro de Spokes (`spokes-registry/`) e o modelo `templates/spoke-starter/`. O código de `ops-mcp/` segue os [limites de operação](README.md#operações-pelo-hermes).
  - `docs/`: ADRs (`docs/adr/`) e runbook de cutover (`docs/cutover-runbook.md`).
- **O que é PROIBIDO aqui:**
  - Nunca colocar código, manifests de aplicação, regexes de API, flags de cookie ou regras de negócio específicas de um Spoke (como Jellyfin, \*arr ou Hermes) neste repositório.
  - Nunca adicionar diários datados de execução neste `AGENTS.md` ou no `README.md` (use `docs/adr/`).
  - Nunca criar worktrees ou pastas de lixo (`.artifacts/`, `.runtime/`, `.worktrees/`, `backup/`).
  - Nunca desabilitar logs (`error_log /dev/null`) nem commitar `.env` ou chaves privadas em texto claro (apenas `*.example` ou `*.sops.yaml`).

## Validação Local Obrigatória

Antes de qualquer commit em `homelab-platform`:

```bash
node scripts/validate.mjs
```

O validador verifica ausência de pastas temporárias e segredos em texto claro e executa `kubectl kustomize` em `clusters/homelab`, `platform`, `spokes-registry` e `templates/spoke-starter`.

## Como Registrar um Novo Spoke

1. Copie `kubernetes/templates/spoke-starter/` como base no novo repositório do Spoke (`homelab-<nome>`).
2. Adicione o par `GitRepository` + `Kustomization` em `kubernetes/spokes-registry/` (referenciando `./kubernetes` do repo do Spoke com descriptografia SOPS).
3. Aplique `hub-only` ao Ingress interno, verifique o login nativo e teste o bloqueio sem sessão. No Hub, mantenha `private-network-only` e `security-headers`. A rota genérica `spokes-internal` atende aos serviços privados. O HomeShip descobre novos Spokes pelas annotations do namespace e do Ingress.
