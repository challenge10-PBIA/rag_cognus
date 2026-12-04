# Cognus — backend

Backend do app Cognus (treino de fala): API FastAPI que analisa a fala, responde dúvidas com RAG
sobre uma base de conhecimento, gera feedback, cenários (Pitch de Venda), XP e conquistas.
O app mobile (`../mobile_cognus`) consome essa API.

```mermaid
flowchart LR
    app["App mobile<br/>(celular / Expo)"] -- "Wi-Fi :8001" --> api
    subgraph docker["Docker Compose — docker compose up -d"]
        api["api<br/>FastAPI :8001"] --> pg[("postgres<br/>PostgreSQL 18 + pgvector<br/>:5432")]
        api --> mlflow["mlflow<br/>avaliações :5001"] --> pg
    end
    api -- "host.docker.internal:11434" --> ollama["Ollama no Mac<br/>LLM + embeddings"]
```

O **Ollama fica fora do Docker**, rodando no Mac: só assim ele usa a GPU. Todo o resto sobe e
desce com um comando.

## 1. Pré-requisitos (uma vez)

1. **Docker Desktop** instalado e aberto.
2. **Ollama** instalado e aberto, com os dois modelos:
   ```bash
   ollama pull eriktonon/deepseek-v4.1-flash-1017:latest
   ollama pull embeddinggemma:latest
   ```
3. **`.env`** na raiz: copie o modelo e preencha.
   ```bash
   cp .env.example .env
   ```
   Obrigatórios para o Docker:
   ```
   POSTGRES_PASSWORD=escolha-uma-senha
   DATABASE_URL=postgresql://cognus:escolha-uma-senha@127.0.0.1:5432/cognus
   MLFLOW_BACKEND_STORE_URI=postgresql+psycopg://cognus:escolha-uma-senha@127.0.0.1:5432/mlflow
   RAG_RETRIEVER=pgvector
   ```
   Use a **mesma senha** nas três linhas. Opcionais: `ELEVENLABS_API_KEY` e `ELEVENLABS_VOICE_ID`
   para a voz do mascote (sem elas, a voz usa o Piper local).
4. **Base de conhecimento** em `.cache/gold.jsonl`. Ela vem do Databricks com
   `rag-cognus sync-gold` (ver o [guia avançado](docs/guia-avancado.md)).

## 2. Subir e derrubar

```bash
docker compose up -d --build   # sobe postgres, mlflow e api (o --build aplica mudanças no código)
docker compose down            # derruba tudo; os dados ficam guardados
```

> ⚠️ **Nunca use `docker compose down -v`.** O `-v` apaga o volume do banco: perfil, sessões, XP e
> histórico do MLflow somem.

Pronto quando os três aparecem `healthy`:

```bash
docker compose ps
```

| O quê | Endereço |
|---|---|
| API e documentação interativa | http://localhost:8001/docs |
| Saúde da API (Ollama, voz, base) | http://localhost:8001/v1/health |
| App no celular (mesmo Wi-Fi) | `http://<IP-do-Mac>:8001`, em `EXPO_PUBLIC_API_URL` no `.env` do `mobile_cognus` |
| MLflow (avaliações e traces) | http://127.0.0.1:5001 |
| PostgreSQL | `127.0.0.1:5432` (usuário `cognus`) |

Para descobrir o IP do Mac: `ipconfig getifaddr en0`.

## 3. Primeira vez: trazer os dados antigos (opcional)

Só se você já usava o app com SQLite. Com os containers no ar:

```bash
.venv/bin/rag-cognus db-migrate --dry-run   # mostra o que será copiado, sem gravar
.venv/bin/rag-cognus db-migrate             # copia perfil, sessões, hábitos e avaliações
docker compose stop mlflow
.venv/bin/rag-cognus mlflow-copy-history    # copia o histórico antigo do MLflow
docker compose start mlflow
```

As duas cópias só leem o SQLite e nunca apagam nada. Os embeddings da base de conhecimento são
criados pela própria API ao subir: 738 trechos, cerca de 20 s na primeira vez.

## 4. Dia a dia

| Preciso… | Comando |
|---|---|
| Ver logs da API | `docker compose logs -f api` |
| Aplicar mudança no código | `docker compose up -d --build` |
| Reiniciar só a API | `docker compose restart api` |
| Rodar os testes (lint + testes) | `python hermes/harness/check.py` |

## 5. Problemas comuns

| Sintoma | Causa e solução |
|---|---|
| `port is already allocated` (5432, 5001 ou 8001) | Outro processo usa a porta: pare a API ou o MLflow rodando fora do Docker e repita `docker compose up -d`. |
| `PostgreSQL indisponível` | O Docker Desktop está fechado ou o container `postgres` não subiu: abra o Docker e rode `docker compose up -d`. |
| `password authentication failed` | As senhas do `.env` estão diferentes entre `POSTGRES_PASSWORD` e as duas URLs. |
| `/v1/health` com `"ollama": false` | Abra o Ollama no Mac. |
| O celular não conecta | Celular e Mac precisam estar no mesmo Wi-Fi; confira se o IP do Mac mudou (`ipconfig getifaddr en0`). |
| A primeira transcrição demora | O Whisper baixa o modelo (~460 MB) uma vez e guarda no volume `cognus_hf`. |
| Respostas lentas | Ajuste o Ollama para o seu Mac: veja [Ajustes por hardware](docs/guia-avancado.md#ajustes-por-hardware). |

## Sem Docker (desenvolvimento)

```bash
uv sync --extra api --extra audio --extra postgres --extra voice --extra dev
docker compose up -d postgres           # só o banco
.venv/bin/rag-cognus mlflow-local       # terminal 1
.venv/bin/rag-cognus api --host 0.0.0.0 # terminal 2
```

Antes, derrube a `api` e o `mlflow` do Docker (`docker compose stop api mlflow`) para liberar
as portas.

## Mais documentação

- [Guia avançado](docs/guia-avancado.md): avaliação, agentes, voz, Hermes, Grafana e métricas.
- [`AGENTS.md`](AGENTS.md): fluxo de desenvolvimento (spec → teste → harness).
- [Sync diário de traces](deploy/launchd/README.md): LaunchAgent/cron do `rag-cognus sync-traces`.
- [`specs/`](specs/): decisões de cada funcionalidade (019: Docker; 041: Postgres e pgvector).
