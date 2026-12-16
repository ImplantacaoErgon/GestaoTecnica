-- ============================================================================
-- Migração 055 — Rota para a folha definitiva: configuração dos portões
-- ============================================================================
-- Guarda, por projeto, qual é a atividade-alvo (ex: WBS 11.05 "Processamento
-- da Folha Definitiva"), o marco de corte (ex: 11.01 Go Live) e quais prefixos
-- WBS compõem cada portão (pré-requisito). Sem linha aqui, o backend usa a
-- configuração padrão de app/rota_folha_definitiva.py (CONFIG_PADRAO), então o
-- painel funciona mesmo antes desta migração — ela só é necessária para SALVAR
-- uma configuração editada na tela.
CREATE TABLE IF NOT EXISTS rota_folha_config (
  projeto_id    uuid PRIMARY KEY REFERENCES projetos(id) ON DELETE CASCADE,
  config        jsonb NOT NULL,
  atualizado_em timestamptz NOT NULL DEFAULT now()
);
