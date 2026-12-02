# 047 — Tracing do MLflow retoma quando o MLflow sobe depois da API

- **Status:** aprovado (2026-12-02, Estevão via BD Vector Cognus: "pode mandar para ele")
- **Módulos:** `src/rag_cognus/evaluation.py` (`ensure_tracking`), `src/rag_cognus/cli.py`
  (`serve_api`), `src/rag_cognus/api/app.py` (middleware), `compose.yaml` (api → mlflow saudável)
- **Testes:** `tests/test_tracking_recovery.py`

## Problema
Na subida do stack Docker, a API (cognus-api-1) subiu 0,6 s depois do MLflow, antes de ele
responder. `serve_api` viu o MLflow fora, fez só `set_tracking_uri` e pulou `configure_tracking`
(experimento + `mlflow.langchain.autolog`). Nada tentava de novo: desde 29/11 cada pergunta loga
"No active trace found … update_current_trace" e nenhum trace chega aos experimentos rag-cognus
e rag-cognus-pitch. Os runs da avaliação online seguem chegando porque se configuram sozinhos.
Além disso, o `compose.yaml` libera a API com o MLflow só "iniciado", não "saudável".

## Comportamento esperado
1. O `compose.yaml` só sobe a API depois que o MLflow passa na checagem de saúde.
2. Se mesmo assim o MLflow estiver fora na subida (ou cair e voltar antes da configuração), a API
   sobe normalmente. Assim que a checagem de saúde em cache (30 s) vê o MLflow de volta, a API
   configura o tracking **uma vez**: experimento e autolog. Isso roda em segundo plano, sem
   segurar nenhuma requisição. A partir daí os traces voltam a chegar.
3. Com o MLflow no ar desde a subida, nada muda: configura na subida, como hoje.

## Critérios de aceite
- **AC-1:** `ensure_tracking(settings)` com o MLflow fora não configura nada e devolve `False`, sem
  chamada HTTP além da checagem de saúde em cache.
- **AC-2:** com o MLflow de volta, a primeira chamada dispara a configuração (experimento +
  autolog) em segundo plano e não espera por ela; depois que ela termina, as chamadas seguintes
  devolvem `True` sem configurar de novo.
- **AC-3:** chamadas simultâneas de várias threads configuram uma vez só.
- **AC-4:** se a configuração falhar (MLflow caiu de novo no meio), a próxima chamada com o
  MLflow no ar tenta de novo.
- **AC-5:** a API chama `ensure_tracking` a cada requisição (middleware, custo de uma checagem em
  memória quando já está configurado); `serve_api` marca o tracking como configurado quando
  configura na subida.
- **AC-6:** `compose.yaml`: `api.depends_on.mlflow.condition: service_healthy`.
- **AC-7:** testes offline (sem MLflow real, sem criar traces nem runs); harness OK.

## Fora de escopo
- Qual experimento recebe os traces. O `.env` tem `MLFLOW_EXPERIMENT_ID=2` (rag-cognus-pitch), que
  vence `MLFLOW_EXPERIMENT_NAME=rag-cognus` (spec 036). O Estevão confirmou em 2026-12-02: manter
  `rag-cognus-pitch` como destino de todos os traces da API.
- Reenviar os traces perdidos desde 29/11 (não existem: os spans viraram no-op).

## Como aplicar
Sem rebuild da imagem, o código novo não entra no contêiner. O Estevão roda:
`docker compose up -d --build api` (recria só a API; não usa `down`, não apaga volumes).
