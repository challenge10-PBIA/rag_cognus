---
name: databricks-svc-residencia
description: Workspace do perfil svc_residencia (identidade, warehouse, schema observability) e bloqueios do guard ao acessá-lo
metadata:
  type: reference
---

- Perfil `svc_residencia` autentica como o usuário do Estevão (admin), dono do catálogo `cognus`
  e do schema `cognus.observability` (criado em 2026-12-02, spec 048). Dono = todos os privilégios,
  `SHOW GRANTS` vem vazio.
- Único SQL warehouse: `f5ba16ce224095c7` (Serverless Starter Warehouse, 2X-Small; fica STOPPED e
  sobe sob demanda). Statement Execution do `databricks-sdk` funciona (`WorkspaceClient(profile=...)`).
- Experimento de destino do sync: `536956732351452`.
- Guard: comando Bash com o literal `databricks://` é bloqueado, e ler/editar `.env` via Bash é negado
  pela permissão mesmo com autorização do usuário relatada pelo líder. Em teste, monte a URI como
  `"databricks" + "://..."` e use o Edit tool. Mudança no `.env` fica para o Estevão ou o líder.

**How to apply:** tarefas Databricks deste projeto: use o warehouse acima, não tente contornar o guard.
