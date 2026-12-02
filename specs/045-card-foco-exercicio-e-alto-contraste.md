# 045 — Card de foco e exercício redesenhado e alto contraste

- **Status:** aprovado (2026-12-02, Estevão: "ok, aprovado")
- **Módulos (mobile):** `mobile_cognus/src/components/FeedbackStories.tsx` (história "um ajuste"),
  novo `src/feedback/focusCard.ts` (regras puras), novo `src/components/GuidedExercise.tsx`;
  `src/theme/tokens.ts`, `src/theme/ThemeProvider.tsx`, novo `src/theme/contrast.ts`,
  `src/state/prefs.ts`, `src/app/(tabs)/perfil.tsx`, `src/app/onboarding.tsx`
- **Testes:** `mobile_cognus/tests/focus-contrast.test.mjs` (`npm test`), `npm run typecheck`,
  `npm run lint`; backend sem mudança (harness do rag_cognus só confirma que nada quebrou)
- **Referência visual:** https://equipepeao-ci7r.vercel.app/ (cards com borda grossa e sombra,
  chips de tempo, ícone em círculo, toggle de alto contraste)

## Problema
Na história "um ajuste" do feedback (spec 039) três blocos têm o mesmo peso (foco, citação solta
com barra lateral, exercício); a mesma apostila aparece duas vezes; a referência do artigo é o maior
texto do card; "Ver os 4 passos" parece texto solto e tem alvo pequeno; "27 S" é ambíguo; o
conteúdo encosta na borda. O leitor de tela lê os emojis 📚 e ↗ dos links. Não há modo de alto
contraste.

## Comportamento esperado
1. Topo: "Prática espontânea · 27 segundos" + barras de progresso.
2. Mascote + balão (sem mudança).
3. **Card Foco** (destaque): overline "FOCO", título curto pelo pilar e pelo rótulo (ex.: pausas
   "excessivas" → "Use menos pausas"), uma linha de porquê, sem link.
4. **Card Exercício como missão:** ícone em círculo, chips "5 min" e "Treina: <foco>", título
   curto, todos os passos numerados em círculos; botão "Começar" abre o modo guiado (1 passo por
   tela + timer).
5. Recolhível **"Por que funciona? · N fontes"** no fim: a citação com contexto e as fontes em
   linhas curtas ("Apostila · Oratória Avançada", "Artigo · Borrego & Behlau, 2025"), sem repetir.
6. Rodapé desta história: principal "Começar exercício", secundário "Ver relatório".
- Espaçamento em escala de 4: padding lateral 20, 24 entre blocos, 16 dentro do card, 8 entre
  título e texto. Tipografia: overline 12 maiúsculas, título 20–22 semibold, texto 16 (altura de
  linha 1,5), detalhe 13–14.

**Alto contraste** (Perfil › Acessibilidade e conforto, e no onboarding): Padrão / Alto / Seguir o
sistema (iOS `isDarkerSystemColorsEnabled`, Android `isHighTextContrastEnabled`), salvo no
aparelho. Tokens: fundo #000, texto #FFF, links #FFE45C sempre sublinhados, bordas sólidas de 2 px,
sem fundos translúcidos ou tons pastel, botão principal branco com texto preto.

## Critérios de aceite
- **AC-1:** o título do foco vem de uma tabela por pilar e rótulo (`focusTitle`), nunca vazio.
- **AC-2:** as fontes são encurtadas (`shortSource`, até ~40 caracteres com reticências, sem
  "Finalizada") e deduplicadas por URL/título (`whyItWorksSources`); autores viram
  "Sobrenome & Sobrenome, ano" (`shortAuthors`). A citação começa numa frase inteira
  (`quoteFromStart`); sem frase inteira, a tela não mostra a citação, só as fontes.
- **AC-3:** o exercício mostra todos os passos numerados, sem "Ver os N passos"; chips de duração
  e foco; "Começar" abre o modo guiado com 1 passo por tela, anterior/próximo e um timer.
- **AC-4:** links das fontes têm `accessibilityLabel` "Abrir fonte: <título> (abre no navegador)" e
  o texto visível não tem emoji; alvos interativos ≥ 44 pt.
- **AC-5:** `resolveContrast(escolha, sistema)` devolve alto contraste para "high", padrão para
  "standard" e segue o sistema em "system"; a escolha persiste (`cognus:contraste`).
- **AC-6:** com alto contraste a paleta é a de alto contraste (fundo #000, texto #FFF, links
  #FFE45C, botão principal branco/preto, sem tons translúcidos) em claro e escuro; o interruptor
  ligado tem botão preto sobre trilho branco.
- **AC-7:** a duração no topo dos stories aparece por extenso ("27 segundos", "1 min 05 s").
- **AC-8:** typecheck, lint e `npm test` passam; o harness do rag_cognus segue OK.

## Fora de escopo
- Avanço automático dos stories (não existe hoje: só avançam por toque; o WCAG 2.2.1 não se aplica).
- Escala de fonte a 200% foi checada só no navegador (zoom), não em aparelho.
