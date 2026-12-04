---
name: tracing-hibrido-local-databricks
description: Decisão de 2026-12-02 — traces no MLflow local e lote diário ao Databricks UC num schema próprio, fora da Gold
metadata:
  type: project
---

O tracing em tempo real continua 100% no MLflow local (http://127.0.0.1:5001, experimento do
`.env`, hoje rag-cognus-pitch). Um comando novo, `rag-cognus sync-traces`, agendado 1x/dia por
launchd/cron na máquina local, envia os traces novos ao experimento Databricks 536956732351452
(perfil `svc_residencia`), com storage no Unity Catalog num schema próprio (padrão
`cognus.observability`, configurável no `.env` por `MLFLOW_SYNC_UC_SCHEMA`), nunca em
`cognus.gold`. Spec: `specs/048-sync-traces-databricks.md`.

**Why:** manter o caminho da requisição sem depender do Databricks e ainda ter visão consolidada
online. O usuário recusou `cognus.gold` e o tracking `databricks://` direto sugeridos pelo
assistente de setup.

**How to apply:** a proibição de `databricks://` vale para o tracking em tempo real; a exceção é
só o sync em lote (destino lido de `MLFLOW_SYNC_TRACKING_URI`). O sync propaga exclusões LGPD
(spec 043) e nunca reenvia trace apagado. O usuário autorizou acesso ao Databricks e edições em
`.env`/AGENTS.md/hook para esta tarefa (2026-12-02).
