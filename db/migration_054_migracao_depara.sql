-- 185ª rodada: guarda os DE-PARA da migração (planilha "De-Para referência salarial transformação de cargos funções")
-- para a análise das rejeições por item de migração (Migração › Rejeições).
--
-- A planilha tem 3 abas e cada uma vira uma "aba" aqui:
--   referencia -- DE-PARA REF SALARIAL    (EMP, TABELA CONSIST, JORNADA, SIGLA TABELA ERGON, REF ERGON)
--   cargo      -- DE-PARA TRANSF CARGO    (EMP, COD CARGO CONSIST, TABELA CONSIST, JORNADA, SIGLA, REF ERGON, COD CARGO ERGON)
--   funcao     -- DE-PARA FUNCOES         (mesmas colunas de cargo)
--
-- Só existe UMA carga ativa por (projeto, aba): carregar de novo substitui a anterior (as linhas saem por cascata).
-- `emps` guarda o conjunto de empresas da coluna EMP ("7 / 8 / 18" -> {7,8,18}); vazio = vale para qualquer empresa.
-- `tabela_norm` é a TABELA CONSIST sem espaços e em maiúsculas (a mesma normalização usada para casar com a
-- mensagem de erro da Fase 2).
--
-- Espaço: ~65 mil linhas na planilha atual (~10 MB com os índices). Seguro rodar mais de uma vez.

CREATE TABLE IF NOT EXISTS migracao_depara_cargas (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  projeto_id        uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  aba               text NOT NULL CHECK (aba IN ('referencia', 'cargo', 'funcao')),
  nome_arquivo      text,
  origem            text,
  total_linhas      integer NOT NULL DEFAULT 0,
  total_nao_criado  integer NOT NULL DEFAULT 0,
  iniciado_por      uuid REFERENCES usuarios(id),
  iniciado_por_nome text,
  criado_em         timestamptz NOT NULL DEFAULT now(),
  UNIQUE (projeto_id, aba)
);
COMMENT ON TABLE migracao_depara_cargas IS '185ª rodada: cabeçalho da carga ativa de cada aba do de-para da migração (referência/cargo/função) -- ver app/migracao_depara.py.';

CREATE TABLE IF NOT EXISTS migracao_depara_linhas (
  carga_id            uuid NOT NULL REFERENCES migracao_depara_cargas(id) ON DELETE CASCADE,
  aba                 text NOT NULL,
  emps                integer[] NOT NULL DEFAULT '{}',
  cod_legado          text,
  tabela_norm         text,
  tabela_consist      text,
  jornada             text,
  sigla_tabela_ergon  text,
  ref_ergon           text,
  cod_cargo_ergon     text,
  nao_criado          boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS idx_migracao_depara_linhas_chave ON migracao_depara_linhas (carga_id, tabela_norm, cod_legado);
COMMENT ON TABLE migracao_depara_linhas IS '185ª rodada: linhas do de-para da migração (uma por linha da planilha), usadas para explicar as rejeições da Fase 2 e da Fase 3.';
