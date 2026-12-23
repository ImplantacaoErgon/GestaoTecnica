-- ============================================================================
-- Migração 056 — Segundo par de datas na atividade: FollowUp do cliente
-- ============================================================================
-- Registra, ao lado de dtini_prev/dtfim_prev (que continuam sendo as datas do
-- cronograma), as datas que o CLIENTE prevê para a mesma atividade no
-- documento FollowUp. É só para comparação: não entra no CPM, na cascata de
-- dependências, no cálculo de atraso nem no Replanejamento.
-- Aplicar ANTES do deploy do código que usa estas colunas.
ALTER TABLE atividades
  ADD COLUMN IF NOT EXISTS dtini_followup date,
  ADD COLUMN IF NOT EXISTS dtfim_followup date;

COMMENT ON COLUMN atividades.dtini_followup IS 'Início previsto pelo cliente no documento FollowUp -- informativo, não participa de CPM/cascata/atraso.';
COMMENT ON COLUMN atividades.dtfim_followup IS 'Fim previsto pelo cliente no documento FollowUp -- informativo, não participa de CPM/cascata/atraso.';
