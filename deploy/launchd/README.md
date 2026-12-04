# Sync diário de traces

Envia uma vez por dia (03:00) os traces do MLflow local ao Databricks com
`rag-cognus sync-traces` (spec [048](../../specs/048-sync-traces-databricks.md)). O destino e as
credenciais ficam na configuração do repositório; nada disso vai no plist.

## macOS (LaunchAgent)

```bash
REPO="$(pwd)"   # rode na raiz do repositório
mkdir -p ~/Library/Logs/rag-cognus
sed -e "s#__REPO__#$REPO#g" -e "s#__HOME__#$HOME#g" \
  deploy/launchd/ai.cognus.sync-traces.plist.example \
  > ~/Library/LaunchAgents/ai.cognus.sync-traces.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/ai.cognus.sync-traces.plist
launchctl kickstart gui/$(id -u)/ai.cognus.sync-traces   # opcional: roda agora
```

Log: `~/Library/Logs/rag-cognus/sync-traces.log`. Para remover:
`launchctl bootout gui/$(id -u)/ai.cognus.sync-traces`.

## Linux / cron (equivalente)

Em `crontab -e`, troque `/caminho/do/repo` pelo caminho do repositório:

```cron
0 3 * * * cd /caminho/do/repo && .venv/bin/rag-cognus sync-traces >> "$HOME/Library/Logs/rag-cognus/sync-traces.log" 2>&1
```
