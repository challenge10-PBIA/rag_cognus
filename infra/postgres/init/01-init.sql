-- Spec 041: roda só no primeiro start do volume (docker-entrypoint-initdb.d).
-- As tabelas são criadas pelas migrações do app (src/rag_cognus/db.py) e pelo MLflow.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS app;
CREATE SCHEMA IF NOT EXISTS ml;
-- Banco separado para o backend store do MLflow (ele gerencia as próprias tabelas).
CREATE DATABASE mlflow OWNER cognus;
