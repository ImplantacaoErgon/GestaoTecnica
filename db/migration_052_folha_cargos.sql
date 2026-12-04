-- 182ª rodada (cont.) — CARGOS_ (CARGO_FUNCAO): a procedure só conta como PROVIMENTO o evento cujo cargo tem
-- CARGO_FUNCAO = 'C' e como DESIGNAÇÃO (função) o de CARGO_FUNCAO = 'F' (PACK_ERGON.GET_CARGO_PROV / GET_FUNCAO_DESIG).
-- Rodar DEPOIS da 051. Idempotente.
CREATE TABLE IF NOT EXISTS ff_cad_cargos (
  projeto_id   uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  cargo        text NOT NULL,
  nome         text,
  categoria    text,
  subcategoria text,
  cargo_funcao text
);
CREATE INDEX IF NOT EXISTS idx_ff_cad_cargos ON ff_cad_cargos (projeto_id, cargo);

ALTER TABLE ff_cargas DROP CONSTRAINT IF EXISTS ff_cargas_lado_check;
ALTER TABLE ff_cargas ADD CONSTRAINT ff_cargas_lado_check
  CHECK (lado IN ('consist', 'ergon', 'depara', 'fontes', 'processamento',
                  'funcionarios', 'vinculos', 'eventos', 'vantagens', 'pensionistas', 'tipos_evento', 'setores', 'cargos'));
