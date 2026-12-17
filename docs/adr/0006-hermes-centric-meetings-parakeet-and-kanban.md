# ADR-0006: Consolidação Hermes-Centric de Reuniões Near-Real-Time, Parakeet STT (ONNX INT8 CPU), Widget de Triagem e Kanban SPA Dedicado

- **Status** — Arquivado. O piloto foi encerrado e a arquitetura anterior do [ADR-0005](0005-hermes-domain-isolated-sdd-profiles.md) permanece inativa. O Hermes usa um único container de aplicação para Web, WhatsApp e API interna, com transcrição de áudio via OpenAI.
- **Contexto:** A arquitetura multi-spoke considerada anteriormente distribuía o fluxo de captura de reuniões e gestão de tarefas por três Spokes separados (`spoke-overseer`, `spoke-kanban` com Kaneo + PostgreSQL 16 e `spoke-hermes`), exigindo dois adaptadores MCP dedicados (`overseer-mcp` e `kanban-mcp`), ingestão via WebSocket de PCM bruto, banco relacional adicional com `CronJob` de backup e manutenção de três repositórios e pipelines CI/CD distintos. Esse desenho introduzia múltiplos pontos de falha, maior consumo basal de memória (~1,5 GiB idle / ~4,3 GiB pico fora o Hermes) e duplicação de motores Parakeet entre o `spoke-overseer` e o STT do WhatsApp no Hermes. Paralelamente, o Hermes Agent (`v0.23.3+`) já oferece nativamente `TranscriptionProvider` plugável (`stt.provider`), adaptador de webhooks com HMAC-V2 e pré-processamento por script (`platforms.webhook`), banco Kanban SQLite WAL nativo (`kanban.db`) com boards múltiplos e APIs de plugin do dashboard (`/api/plugins/*`).

## Decisão

1. **Consolidação Integral em `spoke-hermes` (Zero Spokes Extras):**
   - O pod `hermes-agent` em `spoke-hermes` reúne quatro containers de aplicação. `hermes` mantém o gateway e o WhatsApp, `parakeet` faz a transcrição PT-BR, `meetings` mantém a API e a extração incremental de tarefas, e `kanban-ui` serve a SPA. Os bancos SQLite e os pesos persistem no PVC `hermes-data`. Os spokes legados permanecem durante o piloto.

2. **Plugin Nativo `parakeet-stt` em ONNX INT8 CPU (Baseado em `alexandreacff/hermes-parakeet-stt`):**
   - O plugin `parakeet-stt` do WhatsApp e a API de reuniões enviam áudio ao mesmo worker pelo socket Unix `/run/parakeet/stt.sock`. O preflight baixa a revisão fixada do modelo PT-BR e verifica o SHA-256 de cada arquivo. No pod de aplicação, o worker opera com `HF_HUB_OFFLINE=1`, verifica os pesos antes de abrir o socket e carrega a sessão ONNX sob demanda. O processo de inferência sai após 120 segundos ocioso.
   - Respeitando `security.allow_lazy_installs: false`, as dependências (`onnxruntime`, `numpy`, `huggingface_hub`, `ffmpeg`) e o código do plugin são embutidos na imagem Docker do `homelab-hermes`, com pesos cacheados em `/opt/data/cache/parakeet-stt`.

3. **Ingestão em lotes com confirmação durável**
   - A extensão Chromium e a CLI enviam janelas Opus de 10 s com passo de 9 s. O Hub aceita POST no caminho exato `/webhooks/meeting-chunk` de `hermes.greis.dev.br` pela rede privada. O receptor verifica HMAC-V2 sobre o timestamp e o corpo bruto.
   - O servidor ASGI de `meetings` escuta em `127.0.0.1:8644` no pod. A resposta identifica reunião, evento e sequência após o commit SQLite. O coletor mantém o lote na fila local até obter esse recibo. O SQLite sincroniza FTS e eventos e a transcrição usa armazenamento temporário independente do PVC.
   - A extração incremental roda fora da requisição de ingestão, após 12 lotes com 180 palavras novas ou ao encerrar a reunião. A Responses API recebe a janela textual com `store: false`. O extrator valida a citação literal e o segmento de origem antes de inserir sugestões em `meetings.db`.

4. **Widget de Triagem (`Entrada`) Sem Auto-Dispatch + SPA Dedicado em `https://kanban.greis.dev.br`:**
   - A API dedicada do Kanban usa os módulos SQLite nativos do Hermes e oferece os contratos REST e WebSocket que a SPA consome. O cursor de eventos permite restabelecer a sessão após uma queda de rede.
   - Sugestões descartadas (`Descartar`) permanecem apenas como `dismissed` em `meetings.db` sem poluir `kanban.db`. Sugestões aceitas (`✓ Aceitar`) criam o card via `kanban_db.create_task(..., board=..., assignee="human", triage=True)` — mantendo `kanban.db` protegido contra promoção automática de `recompute_ready()` por meio do assignee não-spawnável `"human"`.
   - **SPA Dedicado (`homelab-hermes/apps/kanban-web/`) + Sidecar `kanban-ui` (`nginx:alpine` `:8080`) no mesmo pod:** mantém a identidade visual do Kanban do Hermes integrada a um **painel lateral de reuniões no estilo `entmoot` (Overseer)** com busca full-text, badge `LIVE`, filtro de falantes e salto de citação para timestamp, além da rota `/widget` (`TASKS` com abas `Entrada`, `Hoje`, `Projetos`, `Ver trecho`, edição inline e botão `📌` via Document Picture-in-Picture API).
   - O Hub exige rede privada para o Kanban. O Ingress K3s aceita a VM do Hub. No listener `:8080`, o Nginx exige HTTP Basic para `root` com `htpasswd` projetado de Secret SOPS. Uma allowlist de caminhos e métodos libera a SPA, a API e os dois WebSockets. O listener `:8081` recebe exclusivamente o POST de ingestão no host Hermes e no caminho exato assinado. A credencial do dashboard administrativo em `9119` permanece fora da SPA.

5. **Política de Auto-Dispatch Guarded (5 Travas Obrigatórias):**
   - `kanban.auto_decompose: false` (nenhum card sai de `triage` automaticamente);
   - `kanban.review_dispatch: false` (revisão é estritamente humana);
   - `kanban.auto_subscribe_on_create: false` (sem cascata de sessões despertadas por webhook);
   - `kanban.failure_limit: 2` com orçamento curto por worker (`max_turns: 12`, `run_budget_seconds: 180`, modelo padrão `gpt-6-luna`);
   - `kanban.dispatch_profiles` configurado como allowlist explícita *fail-closed* (nunca incluindo `default` nem `human`), aliado a Boards separados por domínio (`homelab`, `personal`, `work-*`) e proibição de `deliver: whatsapp` em boards de trabalho.

6. **Promoção em dois estágios via FluxCD**
   - O primeiro commit, preparado com `promote-meetings.mjs --preflight`, adiciona um Job no mesmo nó do Hermes. Ele usa `hermes-ghcr` para obter as duas imagens privadas por digest, executa `nginx -t` e prepara os pesos no PVC enquanto a versão ativa continua atendendo.
   - O segundo commit usa os mesmos digests e exige `Complete=True` no Job correspondente e um desafio HTTP Basic (`401`) no acesso HTTPS anônimo ao Kanban. O Flux aplica os quatro containers e retira o Job. Os limites de memória somam 3776 MiB, dentro da quota de `4Gi` do namespace.

7. **Descomissionamento posterior de `homelab-overseer` e `homelab-kanban`**
   - A ativação exige a rota privada do Kanban com login nativo. O piloto Meet, a restauração testada dos dados legados e a decisão sobre sua retenção precedem o descomissionamento. O Seerr usa `seerr.greis.dev.br` e `jellyseerr.greis.dev.br` para os pedidos de mídia.

## Alternativas Consideradas

- **Manter OpenVINO FP16 upstream direto (`alexandreacff/hermes-parakeet-stt` sem adaptação):** exigiria ~1,3 GB de modelo + cache compilado, ~2,0–2,4 GiB de RAM no pico e wheel pesada do `openvino` sem haver Intel NPU no `pve01` (i5-14500T) ou `pve02` (i5-6500T). A versão ONNX INT8 CPU corta disco e RAM pela metade mantendo o mesmo contrato de plugin e subprocesso.
- **Manter `spoke-kanban` (Kaneo + PostgreSQL 16) e `spoke-overseer` separados:** adicionaria ~1,5–4,3 GiB de RAM, backup de Postgres, dois adaptadores MCP customizados e sincronização entre 3 repositórios apenas para replicar capacidades já nativas no Hermes.
- **Fachada Traefik simples sobre `:9119/kanban` sem SPA dedicado:** impediria integrar o painel lateral de reuniões no estilo `entmoot`, o widget `/widget` de triagem em `Entrada` com citação literal e o isolamento rígido de endpoints administrativos (`/api/pty`, `/api/fs`, `/api/secrets`) na borda do domínio `kanban.greis.dev.br`.
- **Upload monolítico pós-reunião (1 POST de até 32 MB ao fim da call):** impediria acompanhamento *near-real-time* da transcrição e das tasks durante a reunião e aumentaria risco de timeout HTTP em reuniões longas.
- **Staging de sugestões dentro do próprio `kanban.db`:** sujeitaria rascunhos descartáveis ao ciclo de vida e eventos do Kanban e correria risco de colisão com `recompute_ready()`. Manter `meetings.db` separado garante higiene total do board.

## Consequências

- **Redução drástica de complexidade operacional:** cai de 3 Spokes para 1 (`spoke-hermes`), de 4 bancos para SQLite WAL local no mesmo PVC e de 2 MCPs customizados para chamadas nativas em processo/plugin.
- O STT do WhatsApp passa a usar inferência local. A quota de memória de 4 GiB comporta os limites do Hermes (1536 MiB), do worker (1792 MiB), da API de reuniões (384 MiB) e da UI (64 MiB). O piloto mede consumo efetivo e latência na VM 200 com 6 vCPU e 10 GiB.
- Os boards e os perfis compartilham o pod e o PVC. O isolamento de projetos é lógico. A UI privada é administrativa e pode consultar os boards habilitados. Um cliente que exija separação física demanda um Deployment dedicado.
