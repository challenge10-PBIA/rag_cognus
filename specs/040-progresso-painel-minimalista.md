# 040 — Progresso minimalista: painel, gráficos e atalhos

- **Status:** implementado no backend (2026-11-29); telas com o Mobile Specialist
- **Módulos:** `src/rag_cognus/progress.py`, `src/rag_cognus/api/app.py`, `api/schemas.py`;
  telas no `mobile_cognus` (Mobile Specialist)
- **Testes:** `tests/test_progress.py`, `tests/test_api.py`
- **Prévia aprovada:** `/Users/estevaolins/OpenBot/Shared/cognus-progresso-combinado.png`

## Problema
A tela de Progresso é uma rolagem longa de texto ("Estou melhorando?", pilares, constância, "O que
fazer agora", histórico com as 4 conquistas antigas). O usuário quer uma tela minimalista, sem
rolagem e sem espaço vazio embaixo: gráficos e botões que abrem cada detalhe.

## Comportamento esperado
Uma tela com: barras das habilidades (pilares), índice por dia (barras) e tempo por modo (rosca),
e 4 atalhos: Histórico (lista por semana com filtros), Conquistas (a tela nova de medalhas e níveis),
Treinar agora e Constância. As 4 conquistas antigas saem da tela (a API mantém o campo).

## Critérios de aceite
- **AC-1:** `GET /v1/progress` traz `modes`: minutos por modo no período, com `mode`, `label`,
  `minutes` e `share` (0–1), do maior para o menor; período sem sessões → `[]`.
- **AC-2:** `GET /v1/progress` traz `active_days`: dias distintos com sessão no período.
- **AC-3:** `GET /v1/sessions` traz em cada item `focus_pillar` (o pilar de menor nota da sessão,
  o mesmo do `next_step`), para a linha do histórico ("foco: pausas").
