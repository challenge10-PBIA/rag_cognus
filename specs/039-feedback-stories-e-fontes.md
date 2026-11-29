# 039 — Feedback em Stories e dicas da base que fazem sentido

- **Status:** implementado no backend (2026-11-28); tela Stories com o Mobile Specialist
- **Módulos:** `src/rag_cognus/feedback.py`, `src/rag_cognus/api/app.py` (títulos das fontes);
  tela no `mobile_cognus` (Mobile Specialist)
- **Testes:** `tests/test_feedback.py`, `tests/test_api.py`

## Problema
1. A tela de feedback é uma rolagem longa: até ~25 blocos por sessão.
2. Validação com 5 sessões reais (2026-11-28): as sub-dicas da base (`guided_feedback[].subs`)
   saem quebradas, porque o modo padrão (sem LLM) pega a **primeira frase de cada trecho**
   recuperado, sem checar relevância: "contando um segredo.", uma frase sobre sarcasmo com uma
   palavra por linha (em "vícios de linguagem") e "Referências ..........". Os títulos das fontes
   aparecem com URL codificada ("Apostila%20-%20Orat%C3%B3ria%20Avan%C3%A7ada.pdf").

## Comportamento esperado
O app mostra 4 telas curtas (nota, ponto forte, um ajuste com exercício, recompensa) e um
"Ver tudo". No backend, cada sub-dica é a frase do trecho mais ligada ao foco, inteira e legível,
ou não aparece: melhor nenhuma dica do que uma dica sem sentido. Títulos ficam legíveis.

## Critérios de aceite
- **AC-1:** A sub-dica é a frase do trecho com mais termos do foco (consulta do pilar/vício), com
  espaços normalizados (sem uma palavra por linha).
- **AC-2:** Frases com menos de 25 ou mais de 220 caracteres, sumário/índice ("....", "Referências"),
  ou com menos de 2 termos do foco são descartadas; se nenhuma frase serve, o trecho não vira sub-dica.
- **AC-3:** Títulos de fonte decodificados e sem extensão: "Apostila de Comunicação — Apostila -
  Oratória Avançada".
- **AC-4 (validação real):** nas sessões gravadas do usuário, nenhuma sub-dica fica com fragmento,
  índice ou texto de outro assunto (conferido à mão e registrado aqui).

## Validação real (AC-4, 2026-11-28)
As 5 sessões gravadas pelo usuário foram retranscritas e passadas pela nova seleção contra a base
real (`scripts/validate_tips.py` do agente, banco do app intocado).
- Antes: fragmentos ("contando um segredo."), índice ("Referências ......"), frase sobre sarcasmo
  com uma palavra por linha em "vícios", títulos com `%20`.
- Depois: nenhuma dessas; cada sub-dica é uma frase inteira ligada ao foco (ex.: pausas → "Faça
  pausas estratégicas para dar ênfase e permitir que a audiência absorva a informação.").
- Ajustes que a validação pediu: consultas próprias das sub-dicas (`GUIDED_QUERIES`; a de ritmo
  trazia aquecimento vocal), mínimo de 2 termos do foco, sem perguntas, títulos em caixa alta,
  começos cortados, citações "(Autor, ano)", duplicadas e texto clínico/gagueira em vícios.
- Limite conhecido: às vezes a melhor frase é uma definição, não um conselho (ex.: "A dicção
  refere-se à articulação clara..."). Melhorar isso pede o caminho com LLM (`guided_chat`).
