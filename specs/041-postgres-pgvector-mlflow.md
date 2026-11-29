# 041 — PostgreSQL para o app, pgvector para os dados de IA e MLflow incremental

- **Status:** aprovado (2026-11-29) — parte de dados implementada; passo 6 (API) pendente
- **Módulos:** `compose.yaml` (novo, raiz), `infra/postgres/init/01-init.sql` (novo),
  `src/rag_cognus/db.py` (novo: conexão, pool, migrações versionadas),
  `src/rag_cognus/api/store.py` (`SqliteStore` atual + `PostgresStore` + `open_store`),
  `src/rag_cognus/db_migrate.py` (novo: cópia SQLite → Postgres), `src/rag_cognus/vectors.py`
  (novo: pgvector da Gold), `src/rag_cognus/ml_store.py` (novo: casos, asks, resultados),
  `src/rag_cognus/mlflow_history.py` (novo: cópia do histórico do MLflow),
  `src/rag_cognus/retrieval.py` (backend `pgvector`), `src/rag_cognus/evaluation.py`
  (datasets, impressão digital, modo incremental, comparação), `src/rag_cognus/config.py`,
  `src/rag_cognus/cli.py`, `pyproject.toml`, `uv.lock`, `.env.example`
- **Testes:** `tests/test_store_contract.py`, `tests/test_db_migrate.py`, `tests/test_vectors.py`,
  `tests/test_ml_store.py`, `tests/test_evaluation_incremental.py`,
  `tests/test_mlflow_history.py`, `tests/test_compose_postgres.py`, `tests/test_config.py`,
  `tests/test_cli_mlflow_local.py`. Os marcados `@pytest.mark.postgres` só rodam com
  `TEST_DATABASE_URL` (banco com "test" no nome; eles apagam os schemas `app`/`ml`).
- **Divisão:** BD Vector Cognus — Postgres, migração, pgvector, MLflow (passos 1–5). Cognus
  Specialist — integração na API (`api/app.py`), contratos e `.env` (passo 6).
- **Relacionada:** 019 (Compose único, rascunho): este `compose.yaml` só tem o `postgres`; a 019
  acrescenta os outros serviços no mesmo arquivo.

## Decisões do usuário (aprovação de 2026-11-29)
1. **PostgreSQL 18** (`pgvector/pgvector:0.8.7-pg18`).
2. **Sem fallback automático** para SQLite quando o Postgres cai: a API não sobe e explica.
3. **Retriever padrão = pgvector quando `DATABASE_URL` existe**; sem `DATABASE_URL` (testes,
   harness, fallback por configuração) continua `bm25`. `RAG_RETRIEVER` explícito vence; `bm25` e
   `dense` seguem selecionáveis. (O `.env` atual tem `RAG_RETRIEVER=bm25`; o Cognus Specialist
   troca para `pgvector` no passo 6, aprovado pelo usuário.)
4. **Histórico do MLflow: copiar** `.cache/mlflow/mlflow.db` e `./mlflow.db` para o Postgres, só
   cópia (originais e `./mlruns` intactos), com relatório do que passou e do que não passou.
5. **Dados de IA: só asks e casos de avaliação.** Transcrições de sessões **não** são guardadas
   (sem `ml.session_samples`, sem casos de sessão).
6. Extra `postgres` (`psycopg[binary]`, `psycopg-pool`, `pgvector`), mudança no `uv.lock` e
   `compose.yaml` na raiz: aprovados.

## Problema
Os dados do app ficam num SQLite (`.cache/app/cognus.db`: profile 1, sessions 5, habits 2,
evaluations 8, app_state 3) e os áudios em `.cache/app/sessions/*.wav`. O modo `dense` recalcula
os embeddings dos 738 trechos da Gold a cada start. O MLflow usa SQLite e cada avaliação em lote
roda do zero; o que o app aprende com o uso real (asks julgados) não vira conjunto de avaliação,
então não dá para comparar versões ao longo do tempo.

## Comportamento esperado
- `docker compose up -d postgres` sobe PostgreSQL 18 + pgvector em `127.0.0.1:5432`.
- Com `DATABASE_URL`, a API grava e lê do Postgres; vazio, continua no SQLite. Contrato HTTP e
  app mobile não mudam (os retornos do `Store` são idênticos, inclusive a ordem das chaves).
- `rag-cognus db-migrate` copia o SQLite para o Postgres quantas vezes for rodado, sem apagar nem
  alterar o SQLite nem os WAVs.
- Com `RAG_RETRIEVER=pgvector` a busca usa embeddings guardados no Postgres; o start só embute o
  que mudou. `embed-gold` (e `sync-gold`) re-embute só o que mudou.
- `rag-cognus mlflow-local` usa o Postgres como backend store com `MLFLOW_BACKEND_STORE_URI`;
  `mlflow-copy-history` traz o histórico antigo.
- Cada ask julgado pode virar caso `online_ask` no Postgres e no dataset do MLflow
  `cognus-online-asks`; `evaluate --incremental` avalia só o que falta para a configuração atual e
  `eval-compare` compara com a linha de base.

## Desenho (como foi implementado)

### 1. Postgres local (Docker)
- `compose.yaml` (raiz), serviço `postgres`: imagem `pgvector/pgvector:0.8.7-pg18`, porta
  `127.0.0.1:5432:5432`, volume nomeado `cognus_pgdata` em `/var/lib/postgresql` (no PG 18 os
  dados ficam em `/var/lib/postgresql/18/docker`), `POSTGRES_USER=cognus`, `POSTGRES_DB=cognus`,
  senha obrigatória de `POSTGRES_PASSWORD` no `.env`, `healthcheck` com `pg_isready`.
- `infra/postgres/init/01-init.sql` (só no 1º start do volume): extensão `vector`, schemas `app` e
  `ml`, banco `mlflow`.
- `.env.example`: `POSTGRES_PASSWORD=`, `DATABASE_URL=`, `MLFLOW_BACKEND_STORE_URI=`.
- `config.py`: `database_url` (fora do `repr`), aceito só em loopback
  (`ensure_local_database`). `RAG_RETRIEVER=pgvector` sem `DATABASE_URL` é erro.

### 2. Dados do app (schema `app`)
- `SqliteStore` é o código atual (o nome `Store` continua apontando para ele). `PostgresStore`
  tem os mesmos métodos e retornos. `open_store(settings, pasta)` escolhe pelo `DATABASE_URL`.
- Tabelas `app.profile`, `app.sessions` (+ `seq` para desempate da ordem), `app.habits` (id
  identity), `app.evaluations`, `app.app_state`; versões em `public.cognus_schema`, aplicadas em
  transação com advisory lock (`db.migrate`, idempotente).
- Colunas JSON são `json` (não `jsonb`): guardam o texto como veio, então a **ordem das chaves**
  devolvida ao app é a mesma do SQLite. Datas devolvidas pela API ficam em `text COLLATE "C"`
  (mesmo texto e mesma ordem do SQLite).
- `update_session`/`update_record`: `SELECT ... FOR UPDATE` + mescla rasa (`dict |`) na mesma
  transação. Correções de start (avaliação `pending` → `error`, specs 004/034; registro antigo da
  spec 038) valem nos dois backends.
- Áudio continua em disco (`<pasta>/sessions/<id>.wav`). Pool `psycopg_pool` (1–4 conexões),
  fechado no fim do processo. Postgres fora do ar → `DatabaseUnavailable` com mensagem em
  português (sem usuário/senha).

### 3. Migração (`rag-cognus db-migrate [--sqlite] [--dry-run] [--update]`)
- Lê o SQLite em modo `ro` (nunca pelo `SqliteStore`, que escreve no start), aplica em memória as
  correções de start e faz uma cópia de segurança com a API de backup do sqlite em
  `.cache/app/backup/cognus-<data-hora>.db`.
- Uma transação: insere o que falta por chave primária; linha existente igual conta como
  "iguais"; diferente é reportada (`--update` faz o SQLite vencer). `habits` mantém os ids e a
  sequência continua depois do maior. `--dry-run` desfaz a transação e não faz backup.
- Depois confere linha a linha (JSON canônico) e lista sessões sem WAV. Código de saída ≠ 0 se
  houver linha diferente. Grava `app_state.migrated_from_sqlite_at`.

### 4. pgvector (schema `ml`)
- `ml.gold_chunks(chunk_id PK, doc_id, doc_version, title, source_url, page_content, metadata
  json, nichos text[] (GIN), content_sha256, snapshot_sha256, active, embed_model,
  embedding vector(768), embedded_at, updated_at)`.
- `PgVectorIndex.sync`: embute (lotes de 16) só trecho novo, com texto alterado ou com outro
  `embed_model`; metadado alterado só atualiza a linha; com `deactivate_missing` o que sumiu fica
  `active = false` (nunca apagado). Embute tudo antes de gravar: dimensão ≠ 768 falha sem
  escrever nada.
- Busca exata por cosseno (`1 - (embedding <=> q)`), filtro de nicho por `nichos @> ARRAY[...]`,
  só entre os documentos do retriever e do mesmo `embed_model`, `dense_min_score` e `k` como no
  `dense`. Sem índice ANN nesta escala (HNSW com filtro pode devolver menos que k).
- `GoldRetriever` com `backend="pgvector"`: o start chama `sync` (normalmente 0 embeddings) e
  devolve os mesmos `Document` (metadados e `doc_uri` iguais ao `dense`).
- `rag-cognus embed-gold`: Gold + `phonetics.jsonl` (se existir, o mesmo conjunto da API), marca
  inativos os que sumiram. `sync-gold` chama no fim quando há `DATABASE_URL`.

### 5. Dados de IA, MLflow no Postgres e avaliação incremental
- `ml.eval_cases` (casos de `questions.jsonl` → `cognus-golden`, `pitch_cases.jsonl` →
  `cognus-pitch`, e `online_ask` → `cognus-online-asks`), `ml.ask_log` (pergunta, nicho, trechos,
  resposta, abstenção, notas, `trace_id`, `run_id`, impressão digital), `ml.eval_fingerprints`,
  `ml.eval_results (case_id, config_fingerprint)`.
- `ml_store.record_online_ask(settings, ask_id, ...)`: para a API chamar depois do juiz online;
  grava `ask_log` + caso `online_ask` (`draft`, sem gabarito) e publica no dataset do MLflow.
  Idempotente por `ask_id`; falha no MLflow não desfaz o Postgres (vem em `mlflow_error`).
- Datasets do MLflow (`mlflow.genai.datasets`): `merge_records` (upsert por `inputs`). Como o
  `digest` do MLflow muda a cada merge, a versão vem de `dataset_digest` (hash do conteúdo).
- **Impressão digital** (`config_fingerprint`, 16 hex): modo, juiz sim/não, backend, `top_k`,
  `embed_model`/`dense_min_score` (fora do bm25), `chat_model` e opções (modo RAG), juiz e opções,
  hash dos prompts (`chain.SYSTEM`, `judges.SYSTEM`) e da Gold.
- **`evaluate --incremental [--dataset arquivo|nome]`**: avalia só casos sem resultado para a
  impressão digital atual, grava por caso em `ml.eval_results` e loga no run `cases_new`,
  `cases_total`, `cumulative/<métrica>` (todos os casos daquela impressão digital) e, com linha de
  base, `delta/<métrica>` nos casos em comum; tags `config_fingerprint`, `dataset`,
  `dataset_digest`, `baseline_fingerprint`. Nada novo → run só com o acumulado.
- **`eval-compare [--dataset] [--current] [--against] [--promote] [--list]`**: tabela por métrica
  nos casos em comum; `--promote` grava a tag de experimento `baseline_fingerprint`.
  **`eval-review CASE_ID --expectations JSON`**: revisão humana (`human_verified`).
- **MLflow:** `mlflow-local --backend-store-uri` ou `MLFLOW_BACKEND_STORE_URI` (só Postgres em
  loopback ou sqlite); vazio = sqlite como antes; artefatos seguem em `.cache/mlflow/artifacts`.
- **`mlflow-copy-history [--source ...] [--dry-run]`**: lê cópias temporárias das fontes
  (padrão `.cache/mlflow/mlflow.db` e `./mlflow.db`), inicializa o schema do MLflow no Postgres e
  insere tabela a tabela com `ON CONFLICT DO NOTHING` (re-executável). A primeira fonte mantém
  nomes e ids; as seguintes entram como `legado-<pasta>/<nome>`. Colunas geradas são puladas;
  texto maior que o `VARCHAR(n)` do Postgres é cortado no limite e reportado (o SQLite não impõe
  tamanho). Confere com o cliente do MLflow: runs, métricas, params, traces e assessments por
  experimento. Não copia: `./mlruns/1` (só pastas de artefato, sem metadados de run) e tabelas de
  execução do servidor (jobs, locks).

### 6. Dependências
- Extra `postgres`: `psycopg[binary]>=3.3,<4` (3.3.9), `psycopg-pool>=3.3,<4` (3.3.3),
  `pgvector>=0.5,<0.6` (0.5.1). `uv.lock` ganhou `pgvector`, `psycopg`, `psycopg-binary`,
  `psycopg-pool`. A roda binária do psycopg funciona no Python 3.14/macOS arm64. Sem
  `langchain-postgres` (exige `pgvector<0.4` e cria tabelas próprias).

## Riscos
- Docker Desktop desligado com `DATABASE_URL` definido = API fora do ar (decisão 2).
- Dois bancos divergindo se alguém alternar SQLite e Postgres: `db-migrate` só vai SQLite →
  Postgres e mostra as linhas diferentes.
- Volume do PG 18 no caminho errado perde dados ao recriar o container (o compose usa o certo).
- `vector(768)` prende o modelo de embedding; trocar de dimensão exige migração.
- Cópia do MLflow: prévias de trace acima de 1000 caracteres são cortadas no limite.

## Critérios de aceite
- **AC-1:** `compose.yaml` com `postgres` (`pgvector/pgvector:0.8.7-pg18`, `127.0.0.1:5432`,
  volume `cognus_pgdata` em `/var/lib/postgresql`, `pg_isready`, senha de `POSTGRES_PASSWORD`,
  init com `vector`, `app`, `ml` e banco `mlflow`); `.env.example` documenta as variáveis.
- **AC-2:** Sem `DATABASE_URL`, `open_store` devolve o `SqliteStore`, o retriever padrão é `bm25`
  e os testes atuais passam sem mudança.
- **AC-3:** `DATABASE_URL` fora do loopback é recusado em português; a senha não aparece no
  `repr`; com URL local, `open_store` devolve `PostgresStore`; com `DATABASE_URL` e
  `RAG_RETRIEVER` vazio, o backend é `pgvector`.
- **AC-4:** O mesmo roteiro (perfil, estado, sessões e mesclas, áudio, hábitos, avaliações) dá
  retornos idênticos no `SqliteStore` e no `PostgresStore`, inclusive a ordem das chaves.
- **AC-5:** Reabrir o `PostgresStore` transforma avaliação e cenário `pending` em `error` com
  "Avaliação interrompida.".
- **AC-6:** `db-migrate` duas vezes: mesmas linhas conferidas, nada duplicado, sequência de
  `habits` continua, um backup por execução, SQLite e WAVs idênticos (hash). Linha diferente no
  Postgres é reportada e `--update` corrige. Comandos de banco sem `DATABASE_URL` saem com erro.
- **AC-7:** `--dry-run` não grava nada nem faz backup; registro antigo chega corrigido (038).
- **AC-8:** `sync`/`embed-gold`: segunda execução não chama o embedder; texto alterado re-embute
  só ele; metadado alterado não re-embute; trecho ausente fica inativo; outro `embed_model`
  re-embute; o start do retriever não re-embute.
- **AC-9:** Retriever `pgvector`: nicho, ordem por similaridade, `dense_min_score`, `k`, mesmos
  metadados e `doc_uri`; nicho desconhecido dá `ValueError`; trecho fora dos documentos do
  retriever não aparece.
- **AC-10:** Dimensão ≠ 768 falha antes de gravar, com mensagem em português.
- **AC-11:** `mlflow-local` usa `MLFLOW_BACKEND_STORE_URI` (Postgres local) sem mostrar a senha;
  vazio = sqlite de hoje; `databricks://` ou host remoto = erro. `mlflow-copy-history` copia
  runs, métricas, params, traces e assessments, é re-executável e não altera as fontes.
- **AC-12:** `record_online_ask` grava `ask_log` e um caso `online_ask` (`draft`) no Postgres e
  no dataset `cognus-online-asks`; repetir o `ask_id` não duplica. Sessões não viram casos.
- **AC-13:** 10 casos avaliados + 2 novos → `evaluate --incremental` só avalia os 2 e loga
  `cases_new=2`, `cases_total=12`, `cumulative/*`, `config_fingerprint`, `dataset_digest`; nada
  novo não chama o avaliador; mudar o `chat_model` (modo RAG) reavalia tudo.
- **AC-14:** `eval-compare` mostra a diferença por métrica nos casos em comum; `--promote` grava
  `baseline_fingerprint`; o run incremental loga `delta/*` contra a linha de base.
- **AC-15:** Nenhum comando desta spec apaga ou altera `.cache/app/cognus.db`, os WAVs,
  `./mlflow.db`, `./mlruns` ou `.cache/mlflow/mlflow.db`.

## Fora de escopo
- App mobile e contrato HTTP (não mudam); áudio no banco; transcrições de sessões como dados de IA.
- Interface de revisão de casos; deploy fora da máquina; backup automático; compose dos outros
  serviços (spec 019).

## Plano
| Passo | Arquivo | Dono | Verificação |
|---|---|---|---|
| 1 | `compose.yaml`, `infra/postgres/init/`, `.env.example`, `pyproject.toml`, `uv.lock` | BD Vector Cognus | AC-1 ✓ |
| 2 | `config.py`, `db.py`, `api/store.py` | BD Vector Cognus | AC-2–AC-5 ✓ |
| 3 | `db_migrate.py`, `cli.py` | BD Vector Cognus | AC-6, AC-7, AC-15 ✓ |
| 4 | `vectors.py`, `retrieval.py`, `cli.py` | BD Vector Cognus | AC-8–AC-10 ✓ |
| 5 | `ml_store.py`, `evaluation.py`, `mlflow_history.py`, `cli.py` | BD Vector Cognus | AC-11–AC-14 ✓ |
| 6 | `api/app.py` (`open_store`, `record_online_ask`), `.env` | Cognus Specialist | AC-2, AC-12 |
| 7 | — | ambos | `python hermes/harness/check.py` → HARNESS OK |

## Comandos para o usuário (na raiz do `rag_cognus`)
1. No `.env`: `POSTGRES_PASSWORD=<senha>`,
   `DATABASE_URL=postgresql://cognus:<senha>@127.0.0.1:5432/cognus`,
   `MLFLOW_BACKEND_STORE_URI=postgresql+psycopg://cognus:<senha>@127.0.0.1:5432/mlflow`.
2. `docker compose up -d postgres` (Docker Desktop aberto).
3. `.venv/bin/rag-cognus db-migrate --dry-run` e depois `.venv/bin/rag-cognus db-migrate`.
4. `.venv/bin/rag-cognus embed-gold` (Ollama no ar; ~20 s para 738 trechos).
5. Com o MLflow local **parado**: `.venv/bin/rag-cognus mlflow-copy-history`; depois
   `.venv/bin/rag-cognus mlflow-local` (já no Postgres).
6. Opcional: `.venv/bin/rag-cognus evaluate --incremental` e `.venv/bin/rag-cognus eval-compare`.
