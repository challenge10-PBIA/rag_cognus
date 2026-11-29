# 043 — LGPD: apagar dados, excluir conta, baixar dados e tela de despedida

- **Status:** implementado (2026-11-29): backend, purga do MLflow/base legada e telas do app
- **Módulos (backend):** `src/rag_cognus/auth/service.py`, `src/rag_cognus/api/auth_routes.py`,
  `src/rag_cognus/api/store.py`, `src/rag_cognus/api/schemas.py`; purga do MLflow e dos arquivos
  legados em `src/rag_cognus/ml_store.py`/`db_migrate.py` (BD Vector Cognus)
- **Módulos (mobile, Mobile Specialist):** Perfil › "Privacidade e dados", fluxos de confirmação,
  tela de despedida
- **Testes:** `tests/test_auth.py`, `tests/test_auth_api.py`, `tests/test_privacy_purge.py`
- **Relacionadas:** 042 (login), 041 (Postgres/MLflow), 014 (consentimento)

## Problema
A LGPD (art. 18) garante ao titular **acesso**, **portabilidade** e **eliminação** dos seus dados,
e a eliminação precisa ser feita pelo próprio usuário, sem depender de ninguém. Hoje:
`DELETE /v1/auth/me` apaga conta, banco e áudios, mas **ficam cópias**: as perguntas publicadas no
MLflow (dataset `cognus-online-asks` e traces), e — para a conta que herdou a base antiga — o
SQLite original (`.cache/app/cognus.db`) e os backups em `.cache/app/backup/`. Não há como apagar
só os dados mantendo a conta, nem como baixar os dados, e o app não tem essas opções nem uma
despedida.

## Comportamento esperado (app)
Perfil › **Privacidade e dados**, com três ações e o texto da política (spec 014):
1. **Baixar meus dados:** gera um arquivo JSON com tudo o que é do usuário e abre o
   compartilhamento do sistema (salvar, enviar por e-mail).
2. **Apagar meus dados:** apaga sessões, áudios, hábitos, XP, conquistas, histórico, avaliações e
   perguntas; **mantém a conta** (e-mail, nome, mascote e o aceite da privacidade). O app volta ao
   início "zerado".
3. **Excluir minha conta:** apaga tudo do item 2 **e** a conta. Sai do app e mostra a despedida.
- Cada ação destrutiva mostra **o que será apagado**, avisa que é **irreversível**, oferece
  "Baixar meus dados antes", pede a **senha** e tem um botão final vermelho ("Excluir
  definitivamente"). Erro de senha aparece no campo.
- **Tela de despedida** (após excluir a conta): mascote acenando, "Sua conta foi excluída",
  resumo do que foi apagado (com a data), "Obrigado por treinar com o Cognus", botões "Criar nova
  conta" e "Fechar". Sem caminho de volta para a conta apagada.
- Depois de "Apagar meus dados": mensagem "Seus dados foram apagados" com o mascote e volta ao
  Início vazio (o XP recomeça do nível 1).

## Contrato da API
| Rota | Corpo | Resposta |
|---|---|---|
| `GET /v1/me/export` | — | 200 JSON `{exported_at, user, profile, sessions, habits, gamification, evaluations, asks}` (sem hashes, tokens ou áudio; os áudios ficam listados com o id da sessão) |
| `DELETE /v1/me/data` | `{password}` | 200 `{deleted: {sessions, audios, habits, evaluations, asks, mlflow_traces, mlflow_records}, deleted_at}`; 403 senha errada |
| `DELETE /v1/auth/me` | `{password}` | 200 mesmo resumo + `account: true`; revoga todos os tokens; 403 senha errada |

## Critérios de aceite
- **AC-1:** `GET /v1/me/export` traz só os dados do usuário do token (teste com 2 usuários) e
  nunca contém `password_hash`, tokens ou dados de outro usuário.
- **AC-2:** `DELETE /v1/me/data` apaga sessões, áudios, hábitos, avaliações, estado de jogo e as
  linhas `ml.*` do usuário; a conta, o perfil (nome/mascote) e o aceite da privacidade ficam; o
  login continua funcionando; `GET /v1/gamification` volta a 0 XP.
- **AC-3:** `DELETE /v1/auth/me` apaga tudo do AC-2, a conta e os refresh tokens; o login seguinte
  com o mesmo e-mail dá 401 e um novo cadastro com o e-mail é permitido.
- **AC-4:** as duas exclusões apagam no MLflow os traces e os registros do dataset
  `cognus-online-asks` das perguntas do usuário; falha do MLflow não impede a exclusão no banco,
  mas o item fica numa fila de purga que é refeita ao subir a API (nada fica para trás).
- **AC-5:** se o usuário é o dono que herdou a base antiga (marcado no `claim_pending`), excluir a
  conta ou apagar os dados também apaga o SQLite legado `.cache/app/cognus.db`, os backups de
  `.cache/app/backup/` e os WAVs antigos na raiz de `.cache/app/sessions/`.
- **AC-6:** cada exclusão grava um registro mínimo de auditoria (`app.deletion_log`: hash SHA-256
  do id do usuário, escopo `data`/`account`, data e contagens), sem e-mail nem conteúdo.
- **AC-7:** senha errada → 403 e nada é apagado; sem token → 401.
- **AC-8 (app):** os três fluxos funcionam no celular, com confirmação por senha, aviso de
  irreversível, opção de baixar antes, e a despedida aparece depois de excluir a conta.

## Fora de escopo
- Prazo de retenção automática e anonimização estatística (próxima spec, se houver métricas
  agregadas a preservar).
- Encarregado (DPO) e canal de contato: texto da política (spec 014) deve indicar quando o app
  for publicado.

## Implementação (2026-11-29)
- API (Cognus Specialist): `/v1/me/export`, `/v1/me/data`, `DELETE /v1/auth/me` com resumo,
  `app.deletion_log`, ganchos `purge_ml`/`purge_legacy`, refazer a fila de purga ao subir a API, e
  `trace_owner`: todo trace criado numa requisição autenticada (RAG, conversa, cenário, agentes,
  mascote) leva a tag pseudônima `cognus.user`, para a purga achar todos os traces do titular.
- Purga (BD Vector Cognus): `privacy_purge.purge_user` (traces, artefatos, registros do dataset e
  runs do MLflow; fila durável `ml.purge_queue` sem conteúdo) e `purge_legacy` (SQLite legado,
  `cognus.pre-042.db`, backups, WAVs soltos; lápide `LEGACY_PURGED.json`; `db-migrate` recusa
  rodar depois).
- App (Mobile Specialist): Perfil › Privacidade e dados, confirmação destrutiva com senha,
  "Seus dados foram apagados" e tela de despedida.

## Decisão do usuário (2026-11-29)
Os arquivos do MLflow anteriores ao Postgres (`.cache/mlflow/mlflow.db`, `./mlflow.db`,
`./mlruns`) **ficam guardados como arquivo** e não entram na purga automática. Eles contêm
perguntas e transcrições antigas do dono da base legada; o conteúdo já copiado para o MLflow no
Postgres é purgado normalmente. Lacuna conhecida e aceita.
