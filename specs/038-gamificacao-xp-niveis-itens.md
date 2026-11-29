# 038 — Gamificação: XP, níveis, conquistas e itens do mascote

- **Status:** implementado no backend (2026-11-28); telas com o Mobile Specialist
- **Módulos:** novo `src/rag_cognus/gamification.py`; `src/rag_cognus/mascot.py`;
  `src/rag_cognus/api/app.py`, `api/schemas.py`
- **Testes:** novo `tests/test_gamification.py`, `tests/test_api.py`, `tests/test_mascot.py`
- **Relacionadas:** 008/018 (mascote), 034/035 (cenários), 039 (feedback em Stories)
- **Contrato do app:** `/Users/estevaolins/OpenBot/Shared/cognus-contrato-gamificacao-stories.md`

## Problema
O app tem streak, meta diária, um "nível" calculado pela nota média e 4 conquistas fixas, mas
nada acumula com o uso: não há pontos, recompensa ao fim de cada treino nem prêmio para buscar.

## Comportamento esperado
Cada sessão rende XP; o XP acumulado sobe o usuário por 10 níveis; subir de nível desbloqueia
itens cosméticos do mascote; conquistas marcam marcos (sequência, sessões, pitch vendido...).
O fim de cada sessão mostra quanto XP ganhou e o que desbloqueou. Tudo é derivado das sessões
salvas (funções puras), então nada se perde nem duplica.

## Regras de XP por sessão (em ordem cronológica)
- Sem XP (`capped`): fala com menos de 15 palavras (registros antigos sem contagem: menos de
  10 s), ou a 6ª sessão do dia em diante.
- `base` 10; `qualidade` = índice ÷ 5 (0–20); `primeira_do_dia` +10;
  `sequencia` +2 por dia de sequência a partir de 2 dias (máx. 20);
  `desafio` +15 (primeira sessão do dia com aquele desafio);
  `pitch` +20 se "compraria", +10 se "talvez"; `objecao` +15 se a objeção foi respondida.
- Níveis por XP total: 0, 100, 250, 450, 700, 1000, 1400, 1900, 2500, 3200.

## Critérios de aceite
- **AC-1:** `POST /v1/sessions` devolve `reward` (XP ganho com detalhamento, total, nível,
  `level_up`, conquistas e itens desbloqueados por esta sessão); sessões antigas: `reward: null`.
- **AC-2:** Fala curta e a 6ª sessão do dia rendem 0 XP com `capped=true` e motivo em português.
- **AC-3:** O bônus do pitch/objeção entra quando o cenário fica `ready`, atualizando `reward`.
- **AC-4:** `GET /v1/gamification` devolve XP total, nível, os 10 níveis, sequência, todas as
  conquistas (com progresso) e todos os itens (com nível de desbloqueio e estado).
- **AC-5:** As opções do mascote trazem `unlock_level` e `locked`; pele e figura nunca bloqueiam;
  `PUT /v1/profile` com item bloqueado → 422 "Desbloqueie no nível N.".
- **AC-6:** O XP total é o mesmo recalculado do zero (determinístico, sem contagem em dobro).

## Fora de escopo
- Prêmios fora do app, ranking entre usuários, missões semanais.

## Simulação com as sessões reais (2026-11-28)
5 sessões → 148 XP, nível 2 "Aprendiz" (headset liberado), conquistas: Primeira Sessão,
Pausas Estratégicas, Fala Limpa. Registros antigos recebem `session_id`/`words` ao iniciar a API.
