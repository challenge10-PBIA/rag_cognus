# 044 — Ofensivas "Chama da Voz": estágios, foguinhos, descongelar, missões e baús

- **Status:** aprovado (2026-12-01, Estevão: "pode mandar bala")
- **Módulos (backend):** novo `src/rag_cognus/streak.py` (funções puras); `src/rag_cognus/progress.py`
  (`streak` passa a considerar dias descongelados e só sessões válidas);
  `src/rag_cognus/gamification.py` (bloco `streak` no resumo); `src/rag_cognus/mascot.py`
  (`unlock_streak` em `UNLOCKABLE`); `src/rag_cognus/api/store.py` (tabelas `unfreezes` e
  `chests_opened` no `SqliteStore` **e** no `PostgresStore`, com `user_id`);
  `src/rag_cognus/api/app.py`, `api/schemas.py`; `src/rag_cognus/privacy.py` (exportar/apagar);
  `compose.yaml` (fuso horário)
- **Módulos (mobile, Mobile Specialist):** `Mascot.tsx` (estados da chama), tela de Progresso
  (calendário do mês e trilha de marcos), baú, aviso local das 21h (`expo-notifications`)
- **Testes:** novo `tests/test_streak.py`; `tests/test_gamification.py`, `tests/test_progress.py`,
  `tests/test_api.py`, `tests/test_mascot.py`, `tests/test_privacy.py`; Postgres em `-m postgres`
- **Relacionadas:** 038 (XP, regra de sessão válida, itens do mascote), 040 (Progresso),
  041 (Postgres), 042 (multiusuário), 043 (LGPD: exportar e apagar)
- **Referência visual:** simulação do Estevão (artifact do claude.ai `1n4V6yrnF1r6MM925u2ViN`)

## Problema
A sequência de dias hoje é só um número (`progress.streak`) e um bônus de XP (spec 038). Ela não
tem identidade, não perdoa um dia perdido, não dá recompensa visível a cada marco e não avisa o
usuário antes de a sequência quebrar. Também conta qualquer sessão, mesmo uma fala de 3 palavras.

## Comportamento esperado
A sequência vira a **Chama da Voz**: cresce por estágios, rende uma moeda (**foguinhos**), pode
ser **descongelada** depois de um dia perdido, tem **3 missões diárias** e **baús** nos marcos. O
mascote mostra o estado da chama, o Progresso ganha um calendário do mês e uma trilha de marcos, e
o celular avisa às 21h quem ainda não treinou. Tudo é derivado das sessões salvas (como o XP),
exceto os gastos (descongelar) e os baús abertos, que ficam em tabelas próprias.

## Regras

### Dia válido e fuso horário
- Um dia conta quando tem **pelo menos 1 sessão válida**: 15+ palavras faladas (a mesma regra de
  fala curta da spec 038; registros antigos sem contagem de palavras: 10+ s). O limite de 5
  sessões com XP por dia **não** impede o dia de contar.
- O "dia" é o dia civil no fuso `America/Sao_Paulo` (configurável por `COGNUS_TZ`). Hoje o
  container grava `created_at` em UTC (sem `TZ`), o que joga sessões depois das 21h para o dia
  seguinte; esta spec corrige isso (AC-1).

### Estágios da chama (por dias seguidos)
| Dias | Estágio |
|---|---|
| 1–2 | Fagulha (sem nome de marco; chama pequena) |
| 3 | Faísca |
| 7 | Chama |
| 14 | Fogueira |
| 30 | Azul |
| 100 | Dourada |
O estágio é só visual e de marco; não há multiplicador de XP (fora do recorte).

### Estados
- **ativa:** treinou hoje.
- **em_risco:** treinou ontem, ainda não treinou hoje (mascote suando).
- **congelada:** o último dia treinado foi anteontem ou antes, e ainda está dentro do prazo de
  descongelar (mascote com frio e cachecol); a contagem fica pausada.
- **apagada:** o prazo passou sem descongelar, ou nunca treinou; dias = 0.

### Descongelar (substitui o estoque de congeladores)
- Quando um dia termina sem sessão válida (dia perdido `M`), a chama **congela às 00:00 de M+1**
  e fica pausada por **48 h** (até 00:00 de M+3).
- `POST /v1/streak/unfreeze` dentro do prazo custa **50 foguinhos** e grava o dia `M` em
  `unfreezes`; a partir daí `M` conta como dia da sequência (em `progress.streak`, no calendário e
  no bônus de sequência do XP).
- Fora do prazo, sem saldo ou sem nada congelado → 422 com mensagem em português.
- Ver a decisão D1 sobre dois dias perdidos seguidos.

### Foguinhos (moeda)
- **+10** por sessão válida, até **3 por dia** (máx. +30/dia).
- **+5** por missão diária cumprida (máx. +15/dia).
- **+20** no **dia perfeito** (as 3 missões no mesmo dia).
- **+40 a +200** ao abrir um baú (valor do sorteio determinístico).
- Saldo = soma dos ganhos derivados das sessões + baús abertos − gastos (`unfreezes`). Nunca
  negativo. Recalculado do zero dá o mesmo valor.

### Missões diárias (medidas pelos pilares)
Três missões fixas, recalculadas a cada dia a partir das sessões válidas do dia:
| Missão | Cumprida quando | Valor proposto |
|---|---|---|
| Minutos | minutos falados no dia ≥ meta | 3 min (D3) |
| Ritmo | alguma sessão do dia com pilar `pace` ≥ limite | 80 (D3) |
| Vícios | alguma sessão do dia com pilar `fillers` ≥ limite | 80 (D3) |

### Baús
- Marcos **7, 14, 30, 60, 100 e 365** dias seguidos. Ao atingir o marco, o baú fica **pendente**
  até ser aberto (`POST /v1/streak/chests/{marco}/open`).
- Conteúdo por **sorteio determinístico**: semente = SHA-256 de `user_id` + marco; o mesmo
  usuário e marco sempre dão o mesmo resultado. Foguinhos entre 40 e 200 (faixa sobe com o marco)
  e o item exclusivo do marco, se houver (`unlock_streak` em `mascot.UNLOCKABLE`).
- Cada marco abre **uma vez na vida** da conta (`chests_opened`, único por usuário e marco).
- Itens exclusivos propostos (D5): 7 cachecol de chamas, 14 broche de fogueira, 30 aura azul,
  60 headset de fogo, 100 coroa dourada de chamas, 365 cabelo de fogo.

## Contrato da API
| Rota | Corpo | Resposta |
|---|---|---|
| `GET /v1/gamification` | — | igual à spec 038 **+ `streak`** (abaixo) |
| `POST /v1/streak/unfreeze` | — | 200 `{streak}` atualizado; 422 `{detail, code}` com `code` ∈ `nothing_frozen`, `deadline_passed`, `insufficient_balance` |
| `POST /v1/streak/chests/{marco}/open` | — | 200 `{foguinhos, item, streak}`; 404 marco inválido; 409 já aberto; 422 marco não atingido |
| `GET /v1/streak/calendar?month=AAAA-MM` | — | 200 `{month, days: [{date, trained, unfrozen, perfect}]}` |

Bloco `streak`:
```
{ days, stage: {id, label, min_days}, state: "ativa"|"em_risco"|"congelada"|"apagada",
  foguinhos, unfreeze: {cost: 50, deadline: iso|null, missed_day: date|null, affordable},
  missions: [{id, label, target, progress, done}], perfect_today,
  next_milestone: {days, stage_id|null, chest: bool, remaining} | null,
  pending_chests: [7, 14, ...], milestones: [{days, stage_id|null, chest, reached, opened}] }
```
`SessionResult.reward` ganha `foguinhos_gained` (sessão + missões + dia perfeito desta sessão).

## Critérios de aceite
- **AC-1 (fuso):** `created_at` de sessões, hábitos e gastos é gravado no fuso `COGNUS_TZ`
  (padrão `America/Sao_Paulo`); o `compose.yaml` define `TZ` para a API; uma sessão às 22h de
  Brasília conta no mesmo dia. Registros já gravados não são reescritos (D7).
- **AC-2 (dia válido):** só sessões com 15+ palavras (ou 10+ s em registros antigos) contam para
  a sequência; a 6ª sessão do dia (sem XP) conta.
- **AC-3 (estágios):** `stage` segue a tabela (3 Faísca, 7 Chama, 14 Fogueira, 30 Azul, 100
  Dourada; 1–2 Fagulha).
- **AC-4 (estados):** `state` é ativa/em_risco/congelada/apagada conforme as regras, testado com
  relógio fixo em cada fronteira (23:59, 00:00 e o fim das 48 h).
- **AC-5 (descongelar):** com saldo ≥ 50 e dentro do prazo, `POST /v1/streak/unfreeze` grava o dia
  perdido, desconta 50 foguinhos e a sequência volta a contar esse dia; `progress.streak`, o
  calendário e o bônus de sequência do XP (spec 038) passam a incluí-lo.
- **AC-6 (erros de descongelar):** sem nada congelado, fora do prazo ou com saldo < 50 → 422 com
  `code` e mensagem em português; nada é gravado.
- **AC-7 (foguinhos):** +10 por sessão válida até 3/dia, +5 por missão, +20 no dia perfeito, baús
  creditados ao abrir, menos os gastos; o saldo recalculado do zero é igual (determinístico).
- **AC-8 (missões):** as 3 missões e o `perfect_today` refletem as sessões válidas do dia, com
  `progress` e `target`; o dia perfeito paga uma vez só.
- **AC-9 (baús):** atingir 7/14/30/60/100/365 deixa o baú em `pending_chests`; abrir devolve o
  mesmo sorteio para o mesmo usuário e marco, credita os foguinhos e libera o item; segunda
  abertura → 409; marco não atingido → 422.
- **AC-10 (itens):** itens com `unlock_streak` aparecem bloqueados nas opções do mascote até o
  baú do marco ser aberto; `PUT /v1/profile` com item não liberado → 422 "Abra o baú de N dias.".
- **AC-11 (calendário):** `GET /v1/streak/calendar` marca cada dia do mês como treinado,
  descongelado e/ou dia perfeito, só do usuário do token.
- **AC-12 (gamification):** `GET /v1/gamification` traz o bloco `streak` completo; sessões e
  contas sem histórico devolvem `state: "apagada"`, `days: 0`, `foguinhos: 0`.
- **AC-13 (multiusuário e bancos):** `unfreezes` e `chests_opened` existem no SQLite e no
  Postgres, com `user_id` e `ON DELETE CASCADE`; usuário A nunca vê nem gasta o saldo de B.
- **AC-14 (LGPD, spec 043):** `GET /v1/me/export` inclui descongelamentos e baús;
  "apagar meus dados" e "excluir conta" apagam as duas tabelas.
- **AC-15 (app — mascote):** o mascote mostra aura de fogo (ativa), suor (em_risco), frio com
  cachecol (congelada) e chama apagada; respeita "reduzir movimento".
- **AC-16 (app — Progresso):** calendário do mês com os três marcadores e trilha de marcos com
  estágios, baús (pendente/aberto) e o próximo marco; sem rolagem extra na tela (spec 040).
- **AC-17 (app — aviso das 21h):** notificação local às 21h com contagem até a meia-noite, só se
  ainda não houve sessão válida no dia; cancelada ao treinar; nada no backend.
- **AC-18 (app — descongelar e baú):** quando congelada, o app mostra o prazo e o botão
  "Descongelar (50 🔥)" (desabilitado sem saldo); baú pendente abre com animação e mostra o item.

## Fora de escopo
Multiplicador de XP, chama azul como mecânica à parte, itens vivos, porcentagem de raridade,
liga e duelo. Notificações remotas (push pelo servidor).

## Decisões (propostas da spec; resolvidas em 2026-12-01)
- **D1 — dois dias perdidos seguidos:** proposta: um descongelar cobre **só um** dia perdido; se
  o segundo dia seguido também terminar sem treino, a chama apaga na hora (mesmo dentro das 48 h).
  Alternativa: o descongelar cobre todos os dias perdidos dentro das 48 h pelo mesmo preço.
- **D2 — tabela `unfreezes` "SQLite":** o app roda em Postgres (spec 041) e é multiusuário
  (spec 042); proposta: tabelas nos **dois** backends, com `user_id`.
- **D3 — metas das missões:** proposta 3 min, ritmo ≥ 80, vícios ≥ 80 (fixas). Alternativa:
  usar a meta diária do perfil (padrão 10 min, que acho alta para missão).
- **D4 — dia válido muda a sequência atual:** hoje `progress.streak` conta qualquer sessão. Passar
  a exigir 15+ palavras pode reduzir a sequência e o bônus de XP de quem já treinou com falas
  curtas. Proposta: aplicar a todos (é a regra que você escolheu).
- **D5 — itens exclusivos dos baús:** confirmar a lista proposta (7 cachecol de chamas, 14 broche,
  30 aura azul, 60 headset de fogo, 100 coroa de chamas, 365 cabelo de fogo) e o conteúdo da
  faixa de foguinhos por marco (proposta: 7→40–60, 14→50–80, 30→80–120, 60→100–150,
  100→150–200, 365→200).
- **D6 — baú reabre após apagar?** Proposta: cada marco abre **uma vez na vida**; reconstruir a
  chama não dá baús de novo. Alternativa: cada nova sequência dá os baús de novo.
- **D7 — sessões antigas gravadas em UTC:** proposta: não reescrever (poucas sessões, risco baixo);
  só as novas passam a usar o fuso certo.
- **D8 — o descongelar mexe no XP passado:** como o XP é recalculado do zero, descongelar um dia
  aumenta o bônus de sequência das sessões seguintes (retroativo). Proposta: aceitar.
- **D9 — pedido de permissão das notificações:** proposta: pedir ao terminar a primeira sessão
  válida (não no onboarding).

## Decisões aprovadas (2026-12-01)
Valem as propostas de D1 a D9 como escritas acima, com um ajuste no D4:
- **D1:** um descongelar cobre um único dia perdido; dois dias perdidos seguidos apagam a chama.
- **D2:** `unfreezes` e `chests_opened` nos dois backends (SQLite e Postgres), com `user_id`.
- **D3:** missões fixas: 3 min falados, ritmo (`pace`) ≥ 80, vícios (`fillers`) ≥ 80.
- **D4 (ajustado):** a regra de 15+ palavras para a sequência vale **só a partir da data de
  lançamento** (`STREAK_VALID_SINCE = 2026-12-01`); dias anteriores contam pela regra antiga
  (qualquer sessão), para ninguém perder dias que já tinha. Foguinhos e missões usam sessões
  válidas em qualquer data.
- **D5:** itens e faixas de foguinhos dos baús como na tabela proposta.
- **D6:** cada baú abre uma vez na vida da conta.
- **D7:** sessões antigas gravadas em UTC não são reescritas.
- **D8:** descongelar aumenta o bônus de sequência do XP das sessões seguintes (retroativo).
- **D9:** a permissão de notificação é pedida ao fim da primeira sessão válida.
