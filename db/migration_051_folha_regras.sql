-- 182ª rodada — regras de comparação da procedure TPCR_COMPARA_FOLHA (aba Comparar Fichas)
-- Rodar DEPOIS da 050. Idempotente.
--
-- 1) HSETOR_ (setores): a procedure descobre o ÓRGÃO/SECRETARIA do servidor subindo a árvore de setores
--    (C_ERGON.TPCR_GET_SECRETARIA) e algumas rubricas deixam de ser comparadas por órgão (14, 18, 29).
-- 2) PRIORIDADE_EXERC no tipo de evento: desempate do setor do servidor (PACK_ERGON.GET_SETOR_FUNC).

CREATE TABLE IF NOT EXISTS ff_cad_setores (
  projeto_id uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  setor      text NOT NULL,
  emp_codigo integer,
  tiposetor  text,
  paisetor   text,
  dataini    date,
  datafim    date,
  nomesetor  text
);
CREATE INDEX IF NOT EXISTS idx_ff_cad_setores ON ff_cad_setores (projeto_id, setor, emp_codigo);

ALTER TABLE ff_cad_tipos_evento ADD COLUMN IF NOT EXISTS prioridade_exerc integer;

ALTER TABLE ff_cargas DROP CONSTRAINT IF EXISTS ff_cargas_lado_check;
ALTER TABLE ff_cargas ADD CONSTRAINT ff_cargas_lado_check
  CHECK (lado IN ('consist', 'ergon', 'depara', 'fontes', 'processamento',
                  'funcionarios', 'vinculos', 'eventos', 'vantagens', 'pensionistas', 'tipos_evento', 'setores'));
