# Runbook de Cutover — Etapa 5 (Janela Assistida no Proxmox)

Este roteiro executa a transição limpa para `VM 100 (homelab-hub)` + `VM 200 (homelab-k3s)` **sem apagar as VMs antigas (`110`, `111`, `120`, `121`) até a validação completa em produção**.

## Pré-requisitos Offline (Antes da Janela)

1. **Delegação DNS Cloudflare (sem proxy HTTP):**
   - No painel do Registro.br, apontar os Nameservers (NS) de `greis.dev.br` para a Cloudflare (plano gratuito).
   - Criar na Cloudflare um API Token com permissão `Zone:DNS:Edit` apenas para a zona `greis.dev.br` (`CF_DNS_API_TOKEN`).
   - Configurar os registros `A` iniciais apontando `*.greis.dev.br` para o IP Tailscale da futura `homelab-hub` (com proxy nuvem cinza / **DNS-only**).
2. **SOPS/Age e credenciais nativas**
   - Confira os destinatários públicos em cada `.sops.yaml` e a disponibilidade da identidade Age no controlador. Mantenha as chaves de recuperação fora dos repositórios.
   - Use o contrato de Secret de cada Spoke. Gere hashes e credenciais em memória e grave apenas `*.sops.yaml` cifrado. Habilite `no_log: true` em toda tarefa Ansible que trate dados sensíveis.
   - Preserve as chaves de API dos aplicativos migrados e os tokens dedicados aos clientes internos. Confira a configuração de Cloudflare DNS-01 e o token da conta `prometheus@pve`.
3. **Subir branches `main` (e tags `legacy-2026-11`) para o GitHub** nos repositórios `homelab-platform`, `homelab-mediaserver` e `homelab-hermes`.

## Passo 1 — Preparação do `nvme-secondary` e Mapeamentos no Proxmox (`pve01`)

1. Conferir pelo shell do Proxmox o dispositivo exato do 2º SSD NVMe (512 GB, preservado desmontado até aqui) e o dispositivo PCI da iGPU Intel (`lspci -nn | grep -i vga`).
2. Inicializar o 2º NVMe no Proxmox como datastore `nvme-secondary` habilitando os tipos `images,rootdir,backup` (ex.: `pvesm add dir nvme-secondary --path /mnt/pve/nvme-secondary --content images,backup,iso,snippets`).
3. Criar no Datacenter do Proxmox os Resource Mappings:
   - USB Mapping (`media-hdd-18tb`) apontando pelo Vendor/Product ou porta física para o HD USB de 18 TB.
   - PCI Mapping (`intel-igpu-qsv`) apontando para o device PCI da Intel UHD iGPU.
4. Garantir imagem cloud-init Ubuntu 24.04 (`noble-server-cloudimg-amd64.img`) em `/var/lib/vz/template/iso/` ou template VM no Proxmox.

## Passo 2 — Snapshot Consistente de Appdatas e Quiescência das VMs Antigas

1. Na VM antiga `120 (mediaserver-core)`:
   - Pausar downloads/containers de escrita (`docker compose stop` no core/mcp) mantendo os torrents concluídos preservados no `/srv/appdata/core/qbittorrent` e os bancos SQLite consistentes.
   - Copiar `/srv/appdata/core/{radarr,sonarr,prowlarr,bazarr,seerr,qbittorrent}` via `rsync -aHAX` para área de staging no `/mnt/pve/nvme-secondary/migration-appdata/core/`.
   - **Não tocar** nos arquivos de mídia em `/srv/external3/homeserver/{media,torrents}` (eles permanecerão intactos no HD de 18 TB).
2. Na VM antiga `121 (mediaserver-playback)`:
   - Parar o Jellyfin limpo (`docker compose stop`) e copiar `/srv/appdata/jellyfin` para `/mnt/pve/nvme-secondary/migration-appdata/playback/jellyfin/`.
3. Na VM antiga `111 (homelab-hermes)`:
   - Copiar o estado pareado do WhatsApp e memórias (se desejar preservar sessão) para `/mnt/pve/nvme-secondary/migration-appdata/hermes/`.
4. Desligar de forma limpa as VMs `110`, `111`, `120` e `121` (`qm shutdown <id>`) e remover a VM `122` (`mediaserver-edge`, já aposentada). Desmarcar `onboot=0` nas antigas enquanto ficam de reserva.

## Passo 3 — Provisionamento Declarativo (`OpenTofu` + `Ansible`)

Antes de aplicar o plano que anexa a iGPU, prepare o host pelo checkout de `main` no controlador `pve01`. Em `infrastructure/ansible/`, use o inventário de produção. Se a VM 200 já existir, prepare primeiro o driver do próximo boot com `ansible-playbook -i inventory/hosts.yml playbooks/k3s.yml --tags igpu`. Execute `ansible-playbook -i inventory/hosts.yml playbooks/pve.yml --tags igpu` para reservar apenas a Intel `8086:4680` no initramfs. Reinicie o Proxmox na janela de manutenção e confirme, por SSH, que `lspci -nnk -s 00:02.0` mostra `Kernel driver in use: vfio-pci`. O painel interno pode perder o console do host.

1. Em `homelab-platform/infrastructure/proxmox/`:
   - Copiar `terraform.tfvars.example` para `terraform.tfvars` (gitignored) preenchendo endpoint PVE, chaves SSH, token e IDs dos mappings.
   - Rodar `tofu init` e revisar `tofu plan -out=tfplan`. Se houver remoção ou substituição de VM ou disco, interromper e investigar. Aplicar somente o plano aprovado com `tofu apply tfplan`. A opção de produção está em `igpu.auto.tfvars`. Para uma VM 200 já existente, assegurar uma parada limpa e partida a frio para o QEMU carregar `hostpci0`.
   - Conferir que `VM 100 (homelab-hub)` e `VM 200 (homelab-k3s)` subiram em `local-lvm`, com firewall PVE ativo e `onboot=1`.
2. Em `homelab-platform/infrastructure/ansible/`:
   - Preencher `inventory/hosts.yml` (gitignored) e os arquivos privados em `/opt/homelab-hub/.env` na `VM 100`.
   - Rodar `ansible-playbook -i inventory/hosts.yml playbooks/hub.yml`:
     - Autenticar o Tailscale na VM 100. Conferir os sete serviços do Compose e validar o TLS wildcard `*.greis.dev.br`. Manter as rotas restritas à rede privada.
   - Rodar `ansible-playbook -i inventory/hosts.yml playbooks/k3s.yml`:
     - Conferir `/mnt/storage` (18 TB ext4 montado por UUID), `/mnt/transcode` (disco de scratch 48 GiB), `/dev/dri/renderD128`, `RequiresMountsFor` no `k3s.service`, e `flux-system` com a chave `sops-age`.

Para devolver a iGPU ao host, altere `igpu.auto.tfvars` para `false` e `reserve_intel_igpu` em `pve.yml` para `false` em um commit revisado. Aplique o plano que remove `hostpci0`, confirme a remoção em `qm config 200`, execute o playbook do PVE com `--tags igpu` e reinicie o host. Confirme o retorno de `i915` com `lspci -nnk -s 00:02.0`.

## Passo 4 — Restauração de Appdata & Ativação GitOps (`FluxCD`)

1. Na `VM 200 (homelab-k3s)`, garantir as pastas de PVCs/hostPaths:
   - `/mnt/storage/homeserver` (já contém `media/` e `torrents/` intactos com os hardlinks).
   - `/mnt/transcode/jellyfin` (UID/GID `1000:1000`).
2. Preparar na `main` as réplicas dos serviços que receberão dados em zero. Reconciliar o bootstrap do FluxCD a partir de `kubernetes/clusters/homelab` e aguardar a criação dos PVCs. Garantir que não há escritores antes de restaurar os dados.
3. Usar um procedimento declarativo de restauração revisado para recuperar os bancos, configurações e permissões no volume correto. Preservar os IDs das contas, as chaves de API e os hardlinks do acervo.
4. Restaurar as réplicas pela `main` dos Spokes. Conferir as imagens por digest do GHCR, a reconciliação dos Secrets pelo Flux e o acesso nativo antes de liberar cada endereço.

## Passo 5 — Checklist de Aceite e Encerramento do Legado

- [ ] Validar TLS nos domínios privados, recusa fora da rede autorizada, desafio de login nativo sem sessão e acesso autenticado como `root`. Verificar a recusa do acesso direto ao Ingress interno a partir de outro host.
- [ ] Na VM 100, `curl -fsSG http://172.28.64.100:9090/api/v1/query --data-urlencode 'query=up{job=~"pve|pve-host|nodes"}'` retorna `1` para o exporter do Proxmox, o host e ambas as VMs.
- [ ] Verificar 7/7 serviços do Hub, 100% dos alvos ativos do Prometheus em `UP`, ausência de alertas e revisão aplicada pelo Flux em cada Spoke.
- [ ] Na VM 100, `curl -fsSG http://172.28.64.100:3100/loki/api/v1/query_range --data-urlencode 'query={job="traefik"}' --data 'since=5m' --data 'limit=1'` retorna um evento recente após um acesso ao HomeShip. Confira o mesmo fluxo no Loki Explorer do portal.
- [ ] `https://jellyfin.greis.dev.br/` e `http://<IP-LAN-HUB>:8096/` reproduzem vídeo com tema Abyss, mídia RO e transcode QuickSync `/dev/dri`.
- [ ] Comparar os hashes dos torrents e o estado de seeding com o inventário antes da janela. Exigir zero `missingFiles` e hardlinks de `/data` preservados.
- [ ] Hermes (`https://hermes.greis.dev.br` e WhatsApp) consulta biblioteca/alertas e completa pedido + preview + download via `arr-mcp` sem erros.
- [ ] Confirmar backups diários no `nvme-secondary`. Desativar recursos antigos e ativar novos Spokes somente em mudanças autorizadas separadamente.

## Acesso ao Proxmox VE

O administrador usa `root@pam` em `https://proxmox.greis.dev.br` ou diretamente na LAN em `https://192.168.1.20:8006`. Confirme o acesso pela API com TLS verificado e uma segunda conexão por chave SSH. A conta técnica `prometheus@pve` e seu token precisam permanecer funcionais.

Para uma rotação autorizada do PAM, publique o hash cifrado em `infrastructure/ansible/secrets/pve01-pam.sops.yaml`. No controlador sincronizado com a revisão aprovada de `main`, a partir de `infrastructure/ansible/`, execute `ansible-playbook -i inventory/hosts.yml playbooks/pve-root-pam.yml --limit pve01 --check`. Confira o resultado e execute sem `--check`. Confirme a autenticação nativa e por chave em conexões novas.
