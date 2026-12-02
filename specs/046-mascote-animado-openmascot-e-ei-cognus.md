# 046 — Mascote animado (teste do OpenMascot) e aviso de "pode falar" no "Ei Cognus"

- **Status:** aprovado (2026-12-02, Estevão: "aprovado"); parte A implementada; parte B implementada,
  falta a medição no iPhone
- **Módulos (mobile):** `mobile_cognus/src/components/Mascot.tsx`, `src/components/MascotDock.tsx`,
  `src/voice/assistant.ts`, `src/voice/AssistantHost.tsx`; novos `src/voice/listenCue.ts` (regra
  pura), `src/mascot/openmascot/` (só na parte B, atrás de uma chave de teste)
- **Testes:** `mobile_cognus/tests/listen-cue.test.mjs` (`npm test`), `npm run typecheck`,
  `npm run lint`; backend sem mudança (o harness do rag_cognus só confirma que nada quebrou)
- **Referência:** OpenMascot (MIT, v0.1.0): https://jbraunschweiger.github.io/openmascot/#/studio ·
  https://github.com/jbraunschweiger/openmascot · plano mobile em `docs/mobile.md` do repositório

## Problema
1. Quando a pessoa diz "Ei Cognus", o app passa para "ouvindo", mas o sinal é pequeno: a borda do
   mascote engrossa um pouco e aparece "Ouvindo…". Não fica claro **quando** já se pode falar.
   Quem começa cedo demais perde o começo da pergunta; quem espera demais acha que não funcionou.
2. O mascote só tem três humores (feliz, pensativo, neutro), pisca e mexe a boca. Ele não reage com
   o corpo nos momentos importantes (gravação, feedback, XP).
3. O OpenMascot oferece animações de personagem prontas: ouvir, pensar, incentivar, acertar, errar
   com leveza, comemorar, efeitos de "+XP", check e confete, além de giros com efeito de 3D. Mas ele
   tem 7 semanas, um único autor e **ainda não roda no React Native**. O motor central roda; a
   camada que desenha no celular ainda não existe.

## Comportamento esperado

### Parte A — Aviso de "pode falar" no "Ei Cognus" (vale com ou sem OpenMascot)
1. **Acordar (≤ 0,6 s):** ao reconhecer "Ei Cognus", o mascote reage na hora: dá um pulinho,
   arregala os olhos, um anel se expande à volta dele e o aparelho dá uma vibração curta. O balão
   diz **"Pode falar"**.
2. O aviso só aparece **quando o microfone já está gravando a pergunta**, nunca antes. O que a
   pessoa falar a partir do aviso entra na pergunta.
3. **Ouvindo (enquanto grava):** o mascote fica inclinado para a frente, com o anel pulsando no
   ritmo da voz (nível do microfone). Em silêncio, o anel fica parado e visível. O texto continua
   "Pode falar" até a primeira fala e passa a "Ouvindo…" quando ela começa.
4. **Fim:** quando a pessoa para de falar, o anel se recolhe e o mascote vai para "Pensando…"
   (pose de pensar). Se ninguém falar em 6 s, o mascote volta a esperar com o aviso "Não ouvi
   nada." (comportamento atual).
5. O mesmo aviso vale para "Perguntar falando" (tocar ou segurar o mascote), sem o pulinho de
   acordar: só o anel, a vibração e "Pode falar".
6. **Acessibilidade:**
   - Com "reduzir movimento", não há pulinho nem pulsação: o anel fica fixo e visível, com a
     vibração e o texto.
   - O leitor de tela anuncia "Pode falar".
   - O aviso não depende só de cor (tem forma, texto e vibração).
   - Em alto contraste (spec 045), o anel é branco e sólido.

### Parte B — Teste do OpenMascot (experimento, sem trocar o mascote atual)
1. Converter **só a cabeça** do mascote atual (figura padrão, cabelo cacheado, sem acessório) para
   o formato do OpenMascot: um SVG com as partes marcadas por `data-om-*`.
2. Escrever um desenhador mínimo para o celular sobre o `react-native-svg`, seguindo o plano do
   próprio projeto (`docs/mobile.md`): a árvore é montada uma vez e as transformações mudam a
   cada quadro sem redesenhar a tela toda.
3. Ligar o experimento só numa tela de teste escondida (chave de desenvolvimento), com três
   momentos:
   - **ouvir** (`listen`), no "Ei Cognus" da parte A;
   - **incentivar** (`encourage`), na história "um ajuste" do feedback;
   - **ganhar XP** (efeito `xp` + `sparkles`), na recompensa.
4. Medir no iPhone do Estevão: quadros por segundo durante cada animação, uso de CPU e tempo para
   o mascote aparecer.
5. **Decisão no fim:**
   - Se ficar fluido (≥ 55 fps, sem travar o toque), escrever a spec de adoção com a migração das
     variações (figura, cabelos, cores, gorro, coroa, chamas) como peças trocáveis.
   - Se não ficar, descartar o código do teste e manter só a parte A no mascote atual.

## Critérios de aceite
- **AC-1:** `listenCue(prev, next, origem)` devolve `'acordar'` na entrada em `listening` vinda do
  "Ei Cognus" (antes dela a fase é `speaking`, a saudação do mascote, ou `waiting`); `'ouvir'` na
  entrada vinda do toque; `'recolher'` na saída de `listening`; e `null` nos outros casos. A
  saudação falada passa a ser só "Oi!" (`wakeGreeting`): o "Pode falar" vem do aviso, quando o
  microfone já grava.
- **AC-2:** o aviso "Pode falar" (anel, vibração, texto e anúncio do leitor de tela) só dispara
  depois que a gravação da pergunta começou (fase `listening` com o microfone gravando), nunca no
  trecho de espera do chamado.
- **AC-3:** a animação de acordar dura no máximo 0,6 s; o anel acompanha o nível do microfone
  enquanto ouve.
- **AC-4:** com "reduzir movimento", não há pulinho nem pulsação; o anel, o texto e a vibração
  continuam.
- **AC-5:** em alto contraste, o anel é branco e sólido, com 2 px de borda ou mais.
- **AC-6 (parte B):** a tela de teste mostra a cabeça no OpenMascot com `listen`, `encourage` e
  `xp`; o resultado da medição (fps, CPU, tempo para aparecer) fica anotado nesta spec, com a
  decisão de adotar ou descartar.
- **AC-7:** typecheck, lint e `npm test` passam; o harness do rag_cognus segue OK; nada do OpenMascot
  aparece para quem usa o app enquanto a decisão da parte B não for tomada.

## Resultado (2026-12-02)
- **Parte A:** `src/voice/listenCue.ts`, `src/components/ListenRing.tsx` (anel, pulinho, vibração
  curta com `expo-haptics`, anúncio "Pode falar"), `assistant.ts` (origem da escuta e "já falou",
  saudação "Oi!"), `AssistantHost.tsx` e `MascotDock.tsx`. Conferido no navegador pela simulação do
  laboratório, em padrão e alto contraste; o microfone de verdade e a vibração só no aparelho.
- **Parte B:** `src/mascot/openmascot/cognusHead.ts` (cabeça em SVG anotado, rig sem avisos),
  `RNMascot.tsx` (desenhador sobre o `react-native-svg`), `src/app/laboratorio-mascote.tsx` (só no
  modo de desenvolvimento; entrada no Perfil "Laboratório do mascote (dev)"). Pacotes
  `@openmascot/core` e `@openmascot/characters` 0.1.0.
- **Medição:** no navegador do Mac, 57–60 fps, pior quadro 17–51 ms e 2–12 ms para aparecer; isso
  não vale como medição do celular. **Falta:** o Estevão abrir o laboratório no iPhone e anotar fps,
  pior quadro e tempo para aparecer, com e sem "Ouvir"/"Incentivar"/"+XP"; a CPU fica no Xcode/Instruments.
- **Decisão:** pendente da medição no iPhone (AC-6).

## Fora de escopo
- Trocar o mascote do app pelo OpenMascot (fica para uma spec de adoção, se o teste passar).
- Redesenhar o corpo inteiro, as figuras e os acessórios no formato do OpenMascot.
- Mudar o reconhecimento do "Ei Cognus" em si (detecção, transcrição, Whisper local).
- Som de aviso (opcional numa próxima spec; hoje só vibração, para não entrar na gravação).

## Riscos
- O OpenMascot é muito novo (v0.1.0, um autor). Se adotarmos, o desenhador para o celular fica no
  nosso código e passa a ser responsabilidade nossa.
- Desempenho no celular: atualizar dezenas de grupos SVG a cada quadro pode pesar em aparelhos mais
  simples. A medição da parte B decide.
- A vibração do aviso pode ser captada pelo microfone. Por isso ela dispara antes de o trecho da
  pergunta começar a contar.

## Plano (preenchido depois da aprovação)
| Passo | Arquivo | Quem | Verificação |
|---|---|---|---|
| 1 | `tests/listen-cue.test.mjs` | Cognus Specialist | testes falham por AC-1 |
| 2 | `src/voice/listenCue.ts`, `assistant.ts`, `AssistantHost.tsx` | Cognus Specialist | AC-1, AC-2 verdes |
| 3 | `Mascot.tsx`, `MascotDock.tsx` (anel, pulinho, texto, vibração) | Mobile Specialist Developer, conferido por mim | AC-3 a AC-5; prints padrão, alto contraste e reduzir movimento |
| 4 | `src/mascot/openmascot/` (SVG marcado + desenhador + tela de teste) | Cognus Specialist | AC-6; medição no iPhone feita pelo Estevão |
| 5 | checagens | Cognus Specialist | `npm test`, typecheck, lint, `python hermes/harness/check.py` |
