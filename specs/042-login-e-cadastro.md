# 042 — Login e cadastro de usuário

- **Status:** backend implementado (2026-11-29): AC-1..AC-10 verdes, HARNESS OK, Postgres real
  migrado (`app:2`, `ml:2`); telas do app (AC-11, AC-12) com o Mobile Specialist.
  Notas: rotas em `api/auth_routes.py`; `PUT /v1/auth/password` aceita `refresh_token` opcional
  (mantém a sessão do aparelho); excluir conta com senha errada → 403; `db_migrate` (spec 041)
  agora copia `user_id`.
- **Módulos (backend):** novo `src/rag_cognus/auth/` (`passwords.py`, `tokens.py`, `service.py`),
  `src/rag_cognus/api/app.py` (rotas `/v1/auth/*` e dependência de usuário em todas as rotas),
  `src/rag_cognus/api/store.py` (`SqliteStore`/`PostgresStore` com `user_id`),
  `src/rag_cognus/api/schemas.py`, `src/rag_cognus/config.py`, `infra/postgres/init/`,
  `pyproject.toml`/`uv.lock` (extra `auth`)
- **Módulos (mobile, Mobile Specialist):** `mobile_cognus/src/app/(auth)/` (novas telas),
  `src/app/_layout.tsx`, `src/app/index.tsx`, `src/api/client.ts`, `src/state/AuthState.tsx`,
  `src/app/(tabs)/perfil.tsx`, `app.json` (plugin `expo-secure-store`)
- **Testes:** novos `tests/test_auth.py`, `tests/test_auth_api.py`; `tests/test_api.py`,
  `tests/test_store*.py` (isolamento por usuário); Postgres em `pytest -m postgres`
- **Relacionadas:** 002 (API), 008/018 (mascote do perfil), 014 (onboarding), 038 (XP),
  041 (Postgres), 019 (Docker)

## Problema
O Cognus é de um usuário só: `profile` tem `id = 1` fixo, e sessões, hábitos, avaliações, XP e
estado do app não têm dono. Qualquer pessoa com o endereço da API (`:8001`, aberta na rede Wi-Fi)
lê e grava tudo. Não há como ter mais de uma pessoa no app nem proteger os dados.

## Comportamento esperado
- Ao abrir o app sem sessão: tela de **boas-vindas** com "Criar conta" e "Já tenho conta".
- **Cadastro** com nome, e-mail, senha e aceite da privacidade (o passo de privacidade da spec 014
  passa a fazer parte do cadastro). Depois do cadastro, o fluxo segue para o onboarding atual
  (tutorial com o mascote, primeira vez).
- **Login** com e-mail e senha; a sessão fica salva no aparelho (não pede login a cada abertura).
- **Sair** e **Excluir conta** no Perfil. **Esqueci minha senha** com código por e-mail fica para
  quando houver um provedor de e-mail (fora do escopo; a tela mostra "em breve").
- Cada usuário vê só os próprios dados: perfil, mascote, sessões e áudios, hábitos, XP,
  conquistas, histórico e avaliações.
- Os dados de hoje viram a conta do primeiro usuário que se cadastrar (o dono atual), sem perda.

## Padrão adotado
- **Senha:** Argon2id (`argon2-cffi`, parâmetros padrão OWASP), mínimo 8 caracteres, com pelo
  menos uma letra e um número; nunca registrada em log, trace ou MLflow.
- **Tokens:** *access token* JWT (HS256, 15 min, `sub` = id do usuário, `jti`) +
  *refresh token* opaco (256 bits aleatórios, 30 dias), guardado no banco só como hash SHA-256,
  **rotacionado a cada uso**; reutilizar um refresh já usado revoga toda a família (detecção de
  roubo). Segredo do JWT em `AUTH_JWT_SECRET` no `.env` (obrigatório; mínimo 32 bytes).
- **No app:** tokens em `expo-secure-store` (Keychain/Keystore), nunca em AsyncStorage; o cliente
  renova o access token automaticamente ao receber 401 e repete a chamada uma vez.
- **Proteção:** limite de 5 tentativas de login por e-mail+IP a cada 15 min (429 com tempo de
  espera); mensagens de erro genéricas ("E-mail ou senha inválidos") para não revelar se o e-mail
  existe; e-mail normalizado (minúsculas, sem espaços).
- **API:** todas as rotas `/v1/*` exigem `Authorization: Bearer <access>`, exceto
  `/v1/health`, `/v1/auth/*`, `/v1/meta`, `/v1/privacy` (texto público) e `/docs`.
  O áudio da sessão (`/v1/sessions/{id}/audio`) também exige token e só serve ao dono.

## Contrato da API
| Rota | Corpo | Resposta |
|---|---|---|
| `POST /v1/auth/register` | `{name, email, password, accept_privacy: true, privacy_version}` | 201 `{user, access_token, refresh_token, expires_in}`; 409 e-mail já cadastrado; 422 validação |
| `POST /v1/auth/login` | `{email, password}` | 200 igual ao registro; 401 genérico; 429 limite |
| `POST /v1/auth/refresh` | `{refresh_token}` | 200 novo par (rotação); 401 se inválido, expirado ou reutilizado |
| `POST /v1/auth/logout` | `{refresh_token}` | 204 (revoga a família) |
| `GET /v1/auth/me` | — | 200 `{user}` |
| `PUT /v1/auth/password` | `{current_password, new_password}` | 204; revoga os demais refresh tokens |
| `DELETE /v1/auth/me` | `{password}` | 204; apaga usuário, dados e áudios (irreversível) |

`user = {id, name, email, created_at}`. O `GET/PUT /v1/profile` continua existindo (nome, meta,
mascote), agora do usuário do token.

## Modelo de dados
- Nova tabela `users (id uuid, email citext unique, name, password_hash, created_at,
  privacy_version, deleted_at)` e `refresh_tokens (id, user_id, family_id, token_hash,
  expires_at, used_at, revoked_at, created_at)`; `login_attempts` para o limite.
- `user_id` (FK, `NOT NULL` após a migração) em `profile` (sai o `id = 1`), `sessions`, `habits`,
  `evaluations`, `app_state`, e nas tabelas `ml.ask_log`/`ml.eval_cases` da spec 041.
  Índices por `user_id`. Áudios em `.cache/app/sessions/<user_id>/<session_id>.wav`.
- SQLite e Postgres com a mesma interface `Store`, agora recebendo `user_id` em toda leitura e
  escrita (nada de consulta sem filtro de dono).
- **Migração do dono atual:** ao subir, se existem dados sem dono e nenhum usuário, eles ficam
  "pendentes"; o primeiro `register` os assume (perfil, sessões, áudios, hábitos, XP). Idempotente
  e coberta por teste; o SQLite original nunca é apagado.

## Telas no app (seguindo o design atual: tokens, mascote, tema claro/escuro)
1. **Boas-vindas:** mascote animado, "Sua voz, com clareza", botões "Criar conta" e "Já tenho conta".
2. **Criar conta:** nome, e-mail, senha (mostrar/ocultar, regras ao vivo), aceite da privacidade
   com link para o texto; botão desabilitado até válido; erros do servidor inline.
3. **Entrar:** e-mail, senha, "Esqueci minha senha" (aviso "em breve"), link para criar conta.
4. **Perfil:** seção "Conta" com e-mail, "Alterar senha", "Sair" e "Excluir conta" (confirmação
   pedindo a senha, texto claro de que é irreversível).
- Navegação: `index.tsx` decide entre `(auth)` (sem token válido), onboarding (conta nova) ou
  `(tabs)`. Ao sair, limpa tokens, cache de dados e volta às boas-vindas.
- Acessibilidade: rótulos, `autoComplete`/`textContentType` de e-mail e senha (gerenciadores de
  senha), teclado de e-mail, foco no primeiro erro.

## Critérios de aceite
- **AC-1:** registro cria usuário com senha em Argon2id; e-mail duplicado → 409; senha fraca → 422
  com a regra que faltou.
- **AC-2:** login correto devolve access (15 min) + refresh (30 dias); errado → 401 genérico igual
  para e-mail inexistente e senha errada.
- **AC-3:** 6ª tentativa errada em 15 min → 429 com `retry_after`.
- **AC-4:** refresh rotaciona; reutilizar o refresh antigo → 401 e revoga a família inteira.
- **AC-5:** toda rota protegida sem token → 401; token expirado → 401 com `code: token_expired`.
- **AC-6:** usuário A nunca lê nem altera dados de B (sessões, áudio, hábitos, XP, histórico,
  avaliações) — teste com dois usuários em SQLite e Postgres.
- **AC-7:** o primeiro cadastro assume os dados existentes sem perda (5 sessões, áudios, XP).
- **AC-8:** logout e troca de senha revogam refresh tokens; excluir conta apaga dados e áudios.
- **AC-9:** senha e tokens nunca aparecem em logs, traces do MLflow, respostas de erro ou repr.
- **AC-10:** `AUTH_JWT_SECRET` ausente ou curto → a API não sobe, com mensagem em português.
- **AC-11 (app):** login persiste entre aberturas; 401 renova o token sozinho; sair limpa tudo.
- **AC-12 (app):** telas seguem o tema, funcionam em 320 px e com o teclado aberto.

## Fora de escopo
- Recuperação de senha por e-mail, verificação de e-mail, login social (Google/Apple), 2FA e
  painel de administração (próximas specs, quando houver provedor de e-mail e publicação do app).

## Plano (quando a implementação começar)
| Passo | O quê | Quem | Verificação |
|---|---|---|---|
| 1 | Testes vermelhos de AC-1..AC-10 | Cognus Specialist | falham pelo motivo certo |
| 2 | `auth/` (senhas, tokens, limite), tabelas e migração do dono | Cognus Specialist + BD Vector Cognus (Postgres) | AC-1..4, AC-7, AC-10 |
| 3 | `user_id` em todo o `Store` e dependência de usuário nas rotas | Cognus Specialist | AC-5, AC-6, AC-8, AC-9; HARNESS OK |
| 4 | Exportar `openapi.json` para o app | Cognus Specialist | tipos gerados sem `any` |
| 5 | Telas, `AuthState`, `secure-store`, renovação no cliente | Mobile Specialist | AC-11, AC-12; typecheck e lint |
| 6 | Teste ponta a ponta no Docker + celular | todos | cadastro → onboarding → sessão → sair → entrar |

## Revisão do Postgres (BD Vector Cognus, 2026-11-29)
Corrigidos (com testes antes): cadastros simultâneos não dividem mais sessões e áudios
(`claim_pending` com trava e `RETURNING`); `db-migrate` repetido depois do primeiro cadastro não
devolve os dados ao dono pendente (`--owner`). Corrigidos pelo Cognus Specialist: tentativas de
login reservadas antes da checagem da senha, numa operação atômica (trava por chave no Postgres),
com poda das antigas; excluir a conta apaga também `ml.eval_results` dos casos do usuário.
Pendentes (menores):
- Excluir a conta não remove as perguntas já publicadas no MLflow (dataset
  `cognus-online-asks` e traces). Próximo passo: `delete_records` + `delete_traces` pelos
  `ask_id` do usuário.
- Áudios são movidos depois do commit do `claim_pending`; se o processo cair no meio, falta um
  fallback de `audio_path` para a pasta raiz.
- Índice `sessions_created_at` redundante; `users.deleted_at` nunca é gravado (exclusão é
  definitiva). Sem efeito para o usuário.
