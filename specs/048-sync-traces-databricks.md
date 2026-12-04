# 048 — Envio diário dos traces do MLflow local ao Databricks (Unity Catalog)

- **Status:** aprovado (2026-12-02, Estevão: "ok"; padrões: cognus.observability, lote 2.000,
  janela 1 h, deploy/launchd/)
- **Módulos:** `src/rag_cognus/trace_sync.py` (novo), `src/rag_cognus/cli.py` (`sync-traces`),
  `src/rag_cognus/config.py` (parte Databricks do sync), `src/rag_cognus/privacy_purge.py`
  (tombstones), `hermes/hooks/guard.py`, `AGENTS.md`, `deploy/launchd/` (novo, agendamento)
- **Testes:** `tests/test_trace_sync.py`, `tests/test_cli.py` (ou `tests/test_trace_sync_cli.py`),
  `tests/test_hermes_guard.py`, `tests/test_privacy_purge.py`

## Problema
Os traces do app (autolog em `evaluation.py`, spans manuais em `retrieval.py`, `chain.py`,
`coach.py`, cenários da API) só existem no MLflow local (`http://127.0.0.1:5001`, experimento
`MLFLOW_EXPERIMENT_ID=2`, rag-cognus-pitch; specs 036/047). Não há visão consolidada online:
quem não está na máquina do Estevão não vê nada. O Databricks não alcança o MLflow local, e
mandar o tracking em tempo real para lá (`databricks://`) colocaria o Databricks no caminho de cada
requisição, o que o projeto proíbe.

## Comportamento esperado
1. O tracking em tempo real não muda: continua 100% no MLflow local, e `ensure_local_tracking`
   continua recusando `databricks://` em `MLFLOW_TRACKING_URI`.
2. Novo comando `rag-cognus sync-traces`, rodado 1x/dia por launchd (macOS) ou cron, na máquina
   do Estevão. Ele lê os traces novos do MLflow local e os envia ao experimento Databricks
   `536956732351452` (`/Users/estevaolins94@gmail.com/rag_cognus-20261202-162519-47459`), perfil
   `svc_residencia`, com os traces guardados no Unity Catalog em
   `cognus.<MLFLOW_SYNC_UC_SCHEMA>` (padrão `cognus.observability`, prefixo de tabela
   `536956732351452`). Nunca em `cognus.gold`, que segue só leitura.
3. Cada trace chega uma vez só (mesmo com o comando rodando de novo ou caindo no meio), com os
   spans, tempos, status, `session_id`, ambiente, tag de dono (`cognus.user`) e previews.
4. Exclusão LGPD (spec 043): o que foi apagado no local também é apagado no Databricks no próximo
   ciclo, e um trace apagado nunca é reenviado.
5. O experimento no Databricks tem uma descrição curta do app.
6. Saída do comando em português, uma linha por fase (`enviados`, `já enviados`, `apagados no
   UC`, `falhas`), código de saída 0 se tudo foi enviado, 1 se houve falha parcial (o próximo
   ciclo retoma).

### Config nova (só no `.env`, não commitada)
| Chave | Exemplo | Papel |
|---|---|---|
| `MLFLOW_SYNC_TRACKING_URI` | `databricks://svc_residencia` | destino do sync (único lugar onde `databricks://` é aceito) |
| `MLFLOW_SYNC_EXPERIMENT_ID` | `536956732351452` | experimento de destino |
| `MLFLOW_SYNC_UC_SCHEMA` | `observability` (padrão) | schema próprio em `cognus`; `gold` é recusado |
| `MLFLOW_TRACING_SQL_WAREHOUSE_ID` | (id do warehouse) | lido pelo MLflow para criar/ler as tabelas de trace no UC |

Sem `MLFLOW_SYNC_TRACKING_URI` ou `MLFLOW_SYNC_EXPERIMENT_ID`, o comando sai com mensagem clara e
código 2, sem tocar em rede. As chaves entram no `.env.example` comentadas (sem valores reais); o
guard bloqueia agentes de editar `.env.example`, então o Estevão aplica essa linha à mão.

## Critérios de aceite
- **AC-1 (isolamento do tempo real):** `ensure_local_tracking` continua recusando
  `databricks://…` em `MLFLOW_TRACKING_URI`; carregar as settings do sync não altera
  `mlflow.get_tracking_uri()` do processo da API nem do Streamlit. Só o processo de
  `sync-traces` aponta para o destino Databricks.
- **AC-2 (validação da config do sync):** `MLFLOW_SYNC_TRACKING_URI` precisa começar com
  `databricks://`; `MLFLOW_SYNC_UC_SCHEMA` vazio vira `observability`; schema `gold` (qualquer
  caixa) é recusado com `ValueError` em português; faltando URI ou experimento, `sync-traces` sai
  com código 2 e mensagem que cita as chaves faltantes, sem chamada de rede.
- **AC-3 (destino UC):** o sync chama `mlflow.set_experiment(experiment_id=<MLFLOW_SYNC_EXPERIMENT_ID>,
  trace_location=UnityCatalog(catalog_name="cognus", schema_name=<schema>,
  table_prefix=<MLFLOW_SYNC_EXPERIMENT_ID>))` uma vez por execução, com o tracking URI do sync,
  e desliga qualquer autolog no processo antes de copiar.
- **AC-4 (leitura incremental):** lê do MLflow local (client com o `MLFLOW_TRACKING_URI` local)
  só traces em estado final (`OK`/`ERROR`) do experimento local configurado, com
  `timestamp_ms >= checkpoint - janela de sobreposição` (padrão 1 h, para traces que terminam
  fora de ordem), paginando até o fim.
- **AC-5 (cópia fiel):** cada trace enviado preserva no destino: árvore de spans (nome, tipo,
  pai, inputs/outputs, atributos, eventos, início/fim, status), tags de usuário (incluindo
  `cognus.user`, `scenario`, ambiente), metadados (incluindo `mlflow.trace.session`),
  `request_preview` e `response_preview`, e ganha a tag `cognus.source_trace_id=<id local>`.
- **AC-6 (idempotência por trace_id):** um trace cujo `trace_id` local já consta no registro de
  envio como enviado não é copiado de novo; rodar o comando duas vezes seguidas sem traces novos
  envia 0. Antes de copiar um trace que não está no registro, o sync procura no destino a tag
  `cognus.source_trace_id`; se achar, só grava o registro (cobre queda entre o envio e a
  gravação).
- **AC-7 (checkpoint):** o checkpoint (maior `timestamp_ms` enviado com sucesso, sem buracos
  anteriores) é gravado só depois do flush do exportador (`mlflow.flush_trace_async_logging()`),
  em armazenamento local durável. Não avança além do primeiro trace que falhou.
- **AC-8 (falha parcial):** se a cópia falhar no meio (ex.: o 3º de 5 lança erro), os traces
  anteriores ficam registrados como enviados, o checkpoint para antes do que falhou, o comando
  continua com os demais (até um limite de falhas seguidas, padrão 5, para não martelar o
  serviço fora do ar), sai com código 1 e o próximo ciclo reenvia só o que faltou.
- **AC-9 (LGPD — propagar exclusões):** quando `privacy_purge` apaga traces locais de um titular,
  grava um tombstone durável (pseudônimo `cognus.user` e ids locais apagados; nenhum conteúdo).
  No ciclo seguinte, antes de enviar, o sync apaga no destino todos os traces com
  `tags.cognus.user = <pseudônimo>` (busca no destino) e os ids remotos mapeados no registro, e
  marca o tombstone como propagado só depois de o destino confirmar. Se o destino falhar, o
  tombstone fica pendente e é tentado no próximo ciclo.
- **AC-10 (LGPD — nunca reenviar):** um trace cujo id local ou cujo `cognus.user` consta num
  tombstone não é enviado, mesmo que ainda apareça na leitura (corrida entre leitura e purge). Se
  a purge acontecer durante o envio, o trace enviado é apagado no destino no mesmo ciclo.
- **AC-11 (sem segredos):** nenhum valor de token, senha, `DATABRICKS_TOKEN`, `DATABASE_URL` ou do
  `.env` aparece nos traces enviados, nos logs do comando nem no checkpoint/registro. Atributos
  de span cujas chaves casem com `token|secret|password|api_key|authorization` (sem caixa) são
  trocados por `"[removido]"` antes do envio. O repositório só ganha nomes de chaves, nunca
  valores.
- **AC-12 (descrição do experimento):** a cada execução o sync garante, via
  `MlflowClient(<URI do sync>).set_experiment_tag(<id>, "mlflow.note.content", <texto>)`, a
  descrição do experimento: resumo do app (RAG sobre a Gold `cognus.gold.vw_rag_conhecimento`,
  coach de fala com mascote, LLM local no Ollama), origem dos traces (MLflow local, envio diário
  por `rag-cognus sync-traces`), aviso de LGPD (traces pseudonimizados, exclusões propagadas) e
  link para esta spec. Só grava se o texto atual for diferente.
- **AC-13 (agendamento):** o repositório traz um modelo de LaunchAgent
  (`deploy/launchd/ai.cognus.sync-traces.plist.example`, 1x/dia, `RunAtLoad=false`, log em
  `~/Library/Logs/rag-cognus/sync-traces.log`) e a linha de cron equivalente no README do
  diretório; nenhum dos dois contém segredos nem caminho de `.env`. Um teste valida que o plist é
  XML válido e chama `rag-cognus sync-traces`.
- **AC-14 (regra do projeto e guard):** `AGENTS.md` passa a dizer "URIs `databricks://` são
  proibidas no tracking em tempo real; a única exceção é o destino do `rag-cognus sync-traces`
  (spec 048), lido de `MLFLOW_SYNC_TRACKING_URI`". `hermes/hooks/guard.py`: a razão do bloqueio de
  `databricks://` em comandos muda para "tracking em tempo real no Databricks é proibido; o sync
  lê o destino do .env"; `rag-cognus sync-traces` entra na lista de comandos que acessam o
  Databricks real (agentes pedem ao usuário, como `sync-gold`). Testes do guard cobrem os dois.
- **AC-15 (testes offline):** todos os testes acima usam fakes/monkeypatch (client local falso,
  destino falso que registra cópias e exclusões); nenhum teste abre rede, cria trace real ou lê o
  `.env`. `python hermes/harness/check.py` passa.

## Design

### Versão instalada
`mlflow==3.18.0` no `.venv` (checado em 2026-12-02 com
`.venv/bin/python -c "import mlflow; print(mlflow.__version__)"`).

### Como copiar traces entre backends (investigação no código do mlflow 3.18.0)
O MLflow não tem uma API pública "exportar do servidor A, importar no B" que preserve o
`trace_id`. O que existe:

| API | Onde | O que faz | Serve? |
|---|---|---|---|
| `mlflow.tracing.utils.copy.copy_trace_to_experiment(trace_dict, experiment_id)` | `mlflow/tracing/utils/copy.py` | Recria cada span com `LiveSpan.from_immutable_span` no tracer atual, copia tags de usuário (sem `mlflow.*`) e `trace_metadata`, fecha a raiz e o exportador ativo envia. **Gera um trace_id novo.** É o que `MlflowClient._log_trace` usa. | Sim (escolhida, com ajustes) |
| `mlflow.log_trace(...)` | `mlflow/tracing/fluent.py` | Cria trace de um span só (request/response). | Não: perde a árvore |
| `TracingClient(uri).log_spans(location, spans)` | `mlflow/tracing/client.py` → `DatabricksTracingRestStore.log_spans` | POST OTLP em `/api/2.0/otel/v1/traces` com o header da tabela UC; mantém ids OTel. | Alternativa de baixo nível (ver abaixo) |
| `MlflowClient.delete_traces(experiment_id, trace_ids=[...])` | `RestStore._delete_traces` | Exclusão por id no destino. | Sim, para LGPD (ver risco 2) |

**Abordagem escolhida:** `trace_sync.copy_trace(trace, source_id)` segue o mesmo algoritmo de
`copy_trace_to_experiment` (spans clonados na ordem pai → filho, raiz fechada por último), com o
processo apontado para `MLFLOW_SYNC_TRACKING_URI` e o destino UC fixado por
`mlflow.set_experiment(..., trace_location=UnityCatalog(...))`. Diferenças em relação à função
do MLflow, por isso uma cópia própria de ~40 linhas em vez de chamá-la direto: (a) também copia
`request_preview`/`response_preview` (a função do MLflow não copia); (b) acrescenta
`cognus.source_trace_id`; (c) passa os atributos pelo filtro de segredos (AC-11). Como o id muda,
a idempotência vem do registro local `id local → id remoto` (AC-6/AC-7) mais a tag
`cognus.source_trace_id` no destino. Motivos: usa só o caminho de exportação suportado pelo
MLflow para UC (o mesmo do tracing normal), não depende de schema de tabela, e o exportador cuida
de autenticação via perfil `svc_residencia`.

**Alternativa (se a cópia nativa falhar contra o UC, ex.: o exportador v4 rejeitar spans com
tempos no passado):** (1) `TracingClient(uri).log_spans("cognus.<schema>.536956732351452",
spans)` + `start_trace(TraceInfo)` com a localização UC, preservando o trace_id OTel original
(idempotência natural). É API interna (`mlflow.tracing.client`), pode mudar entre versões; o
teste fixa o contrato. (2) Último recurso: gravar os spans exportados (`Trace.to_dict()`) numa
tabela Delta própria `cognus.<schema>.cognus_traces_raw` via SQL warehouse (Statement Execution
API do `databricks-sdk`, já dependência), com `MERGE` por `trace_id`. Perde a UI de traces
do experimento, mas mantém os dados consultáveis.

### Registro de envio e checkpoint
Tabela `ml.trace_sync` no banco do app (mesma migração `db.migrate(components=("ml",))` da fila
de purge da spec 043): `local_trace_id` (PK), `remote_trace_id`, `owner_tag`, `timestamp_ms`,
`sent_at`, `deleted_at`. Tombstones em `ml.trace_sync_tombstone` (`owner_tag` ou
`local_trace_id`, `created_at`, `propagated_at`). Checkpoint em `ml.trace_sync_state`
(`experiment_local`, `experiment_remote`, `watermark_ms`). Só ids e pseudônimos, nenhum conteúdo.
Se o app estiver sem Postgres (SQLite local), o mesmo esquema vai para o SQLite do app.

### LGPD
`privacy_purge` (spec 043) ganha uma linha: ao apagar `user_traces`/`trace`, grava tombstone. O
sync processa tombstones **antes** de enviar (AC-9) e filtra a leitura por eles (AC-10). Como o
destino só tem traces pseudonimizados (`cognus.user` = hash), a busca no destino por tag não expõe
o id do titular.

### Isolamento
`sync-traces` roda em processo próprio (launchd). Dentro dele: leitura com
`MlflowClient(tracking_uri=<local>)`; escrita com o tracking global apontado para o destino. A
API e o Streamlit nunca importam `trace_sync`. `ensure_local_tracking` não muda.

## Fora de escopo
- Mudar o tracking em tempo real, o autolog ou os spans manuais.
- Reenviar traces anteriores ao primeiro ciclo além do que existir hoje no MLflow local (o
  primeiro ciclo envia tudo que existir, com checkpoint 0).
- Runs, métricas e datasets de avaliação (só traces).
- Dashboards/alertas no Databricks.
- Criar o experimento no Databricks (já existe: 536956732351452).

## Riscos e dúvidas abertas
1. **Ligação permanente:** `set_experiment(trace_location=...)` grava a tag de destino no
   experimento; ligar depois a outro schema falha ("already linked to a different trace
   location"). Escolher o schema antes do primeiro ciclo.
2. **Exclusão no UC:** `DatabricksTracingRestStore` não sobrescreve `_delete_traces`; não está
   confirmado que `DeleteTraces` apaga linhas das tabelas OTel no UC. Se não apagar, a propagação
   LGPD (AC-9) cai para `DELETE FROM cognus.<schema>.<tabela_spans> WHERE trace_id IN (...)` via
   SQL warehouse. Verificar no primeiro ciclo real (engenheiro de dados).
3. **Nomes de tabela com prefixo numérico** (`536956732351452_...`): SQL manual precisa de
   crases. Confirmar os nomes reais devolvidos pelo backend.
4. **Exportador assíncrono:** sem `flush_trace_async_logging()` o processo pode sair antes de
   enviar; o checkpoint só avança depois do flush (AC-7).
5. **Backfill grande:** o primeiro ciclo pode ter milhares de traces; definir lote por ciclo
   (proposta: 2.000) para não estourar cota.
6. **Credenciais:** o perfil `svc_residencia` (`~/.databrickscfg`) precisa existir na máquina do
   launchd; launchd não carrega o shell do usuário, então o plist chama o binário do `.venv` com
   `WorkingDirectory` no repo (o `.env` é lido pelo app, não pelo plist).
7. **Dependências:** nenhuma nova prevista (`mlflow` 3.18 já traz o exportador UC; o
   `databricks-sdk>=0.70,<1` já está no `pyproject.toml`). Se a alternativa (2) for usada, o
   SQL pode ir pela Statement Execution API do `databricks-sdk` (sem dependência nova);
   `databricks-sql-connector` não está no `pyproject.toml`.
8. **`.env.example`** é protegido pelo guard; as chaves novas entram à mão pelo Estevão.

## Plano (preenchido depois da aprovação)
| Passo | Arquivo | Dono | Verificação |
|---|---|---|---|
| 1 | Warehouse, `cognus.observability` (schema, grants para `svc_residencia`), ligação experimento ↔ UC no primeiro ciclo; confirmar riscos 2 e 3 | engenheiro-dados | consulta das tabelas de spans criadas |
| 2 | `src/rag_cognus/config.py` (settings do sync: AC-1, AC-2) + testes | engenheiro-dados | `pytest -q tests/test_config.py` |
| 3 | `tests/test_trace_sync.py` vermelho (AC-3 a AC-12) | engenheiro-ia | testes falham pelo motivo certo |
| 4 | `src/rag_cognus/trace_sync.py` (leitura, cópia, registro, checkpoint, filtro de segredos, descrição) | engenheiro-ia | `python hermes/harness/check.py --changed` |
| 5 | `src/rag_cognus/privacy_purge.py` (tombstones, AC-9/AC-10) + testes | engenheiro-ia | `pytest -q tests/test_privacy_purge.py` |
| 6 | `src/rag_cognus/cli.py` (`sync-traces`, códigos 0/1/2), `deploy/launchd/` (AC-13) + testes | engenheiro-devops | `pytest -q tests/test_trace_sync_cli.py` |
| 7 | `AGENTS.md`, `hermes/hooks/guard.py`, `tests/test_hermes_guard.py` (AC-14); `pyproject.toml` só se precisar de dependência | engenheiro-devops | `pytest -q tests/test_hermes_guard.py` |
| 8 | Harness final | líder técnico | `python hermes/harness/check.py` |
| 9 | Primeiro ciclo real e instalação do LaunchAgent | Estevão (comando real, acessa Databricks) | `rag-cognus sync-traces` → linha `enviados N` |
