# 048 — Voz do ElevenLabs sem trocar para a voz do aparelho (fila e nova tentativa)

- **Status:** aprovado (2026-12-04, Estevão: "Voz falhando, trocando o tempo todo, verifique")
- **Módulos:** `src/rag_cognus/voice.py`
- **Testes:** `tests/test_voice.py` (novos casos da spec 048)

## Problema
A conta do ElevenLabs aceita no máximo 2 sínteses ao mesmo tempo. Com 5 pedidos simultâneos, 3
voltam `429 concurrent_limit_exceeded` (testado em 2026-12-04). A API transforma isso em 503 e o
app cai para a voz do aparelho: a voz do mascote alterna entre a do ElevenLabs e a do celular. Os
pedidos se sobrepõem quando a pessoa passa os stories rápido ou quando dica e narração se cruzam.
O app cancela o pedido anterior, mas a API continua sintetizando. O motivo dos 503 da voz não
aparecia no log.

## Comportamento esperado
1. A API manda ao ElevenLabs no máximo `ELEVENLABS_CONCURRENCY` sínteses ao mesmo tempo (padrão
   2). As outras esperam a vez, no máximo `TTS_TIMEOUT` segundos.
2. Um `429` com `concurrent_limit_exceeded` (por exemplo, outra máquina usando a mesma conta) é
   repetido até 3 vezes, com esperas curtas (0,4 s, 0,8 s, 1,2 s). Outros `429` (cota) e os demais
   erros falham na hora, como hoje.
3. Toda falha da voz (503) vai para o log com o motivo, sem a chave nem o texto falado.

## Critérios de aceite
- **AC-1:** com 6 pedidos simultâneos e limite 2, nunca há mais de 2 chamadas ao ElevenLabs ao
  mesmo tempo, e os 6 devolvem áudio.
- **AC-2:** `429 concurrent_limit_exceeded` seguido de 200 devolve áudio (uma nova tentativa).
- **AC-3:** `429 concurrent_limit_exceeded` 4 vezes seguidas → `VoiceUnavailable` com "limite";
  um `429` de cota (outro código) não é repetido.
- **AC-4:** sem vaga na fila dentro de `TTS_TIMEOUT` → `VoiceUnavailable` "ocupado".
- **AC-5:** o motivo de cada `VoiceUnavailable` do ElevenLabs vai para o log (warning), sem a chave.
- **AC-6:** os testes de voz existentes continuam passando; harness OK.

## Fora de escopo
- Cancelar no servidor a síntese que o app abandonou (o áudio fica no cache e serve na próxima vez).
- Usar a voz local (Piper) no lugar da do aparelho quando o ElevenLabs falha. Também trocaria a voz;
  fica para outra spec, se o Estevão quiser.

## Como aplicar
`docker compose up -d --build api` (recria só a API; não apaga volumes).
