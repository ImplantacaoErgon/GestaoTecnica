-- 181ª rodada — "Comparar Fichas" passa a cruzar a ficha financeira com o
-- CADASTRO do Ergon (Funcionários, Vínculos, Eventos de Cargo, Vantagens e Pensionistas).
--
-- Pedido do usuário (verbatim): "ajuste o processo, vou incluir mais 4
-- planilhas que são Funcionarios - as pessoas migradas / Vínculos / Eventos de
-- Cargos - é onde estão cargo, lotação e referencia salarias / Vantagens - São
-- os atributos. AS tabelas Eventos e Vantagens abrangem mais de 80% de todo o
-- cálculo" + escolha: "Diagnóstico por atributo".
--
-- Com isso o motor passa a dizer, p/ cada rubrica não calculada ou divergente,
-- se o servidor TEM a vantagem (atributo) que o de-para indica, se ela está
-- vigente na competência, se o parâmetro migrado bate com o Consist, e se o
-- servidor tem evento de cargo/designação (mesma lógica de TEM_ATRIBUTO e
-- TEM_EVENTO da procedure TPCR_COMPARA_FOLHA).
--
-- Estas 4 tabelas valem pro PROJETO inteiro (não por competência): são o
-- retrato do cadastro no Ergon; a vigência (DTINI/DTFIM) é avaliada contra a
-- competência que está sendo comparada. Recarregar um arquivo substitui o anterior.
-- Rode DEPOIS da migration_049. O código tolera "deploy antes da migração".

CREATE TABLE IF NOT EXISTS ff_cad_funcionarios (
  projeto_id uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  numfunc    integer NOT NULL,
  nome       text,
  cpf        text,
  PRIMARY KEY (projeto_id, numfunc)
);

CREATE TABLE IF NOT EXISTS ff_cad_vinculos (
  projeto_id uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  numfunc    integer NOT NULL,
  numvinc    integer NOT NULL,
  matricula  text,
  emp_codigo integer,
  regimejur  text,
  tipovinc   text,
  categoria  text,
  dtnom      date,
  dtexerc    date,
  dtaposent  date,
  dtvac      date,
  tipoapos   text,
  numvincant integer,
  numvincpos integer,
  orgao94    text,                  -- FLEX_CAMPO_17 (ORGAO_94 da procedure)
  PRIMARY KEY (projeto_id, numfunc, numvinc)
);
CREATE INDEX IF NOT EXISTS idx_ff_cad_vinc_matricula ON ff_cad_vinculos(projeto_id, matricula);

CREATE TABLE IF NOT EXISTS ff_cad_eventos (
  projeto_id  uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  numev       bigint,
  numfunc     integer NOT NULL,
  numvinc     integer NOT NULL,
  tipoevento  text,
  formaprov   text,
  dtini       date,
  dtfim       date,
  cargo       text,
  setor       text,
  referencia  text,                  -- referência salarial (ex.: G11T1-A-01)
  jornada     text,
  emp_codigo  integer
);
CREATE INDEX IF NOT EXISTS idx_ff_cad_eventos_pessoa ON ff_cad_eventos(projeto_id, numfunc, numvinc);

CREATE TABLE IF NOT EXISTS ff_cad_vantagens (
  projeto_id    uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  numfunc       integer NOT NULL,
  numvinc       integer NOT NULL,
  vantagem      text NOT NULL,       -- "R00032_QUINQUENIO"
  rubrica       text GENERATED ALWAYS AS (substring(vantagem from '^R(\d{5})_')) STORED,
  dtini         date,
  dtfim         date,
  valor         numeric(18,4),       -- parâmetro do atributo (nº de quinquênios, valor R$, percentual...)
  info          text,
  valor2        numeric(18,4),
  valor3        numeric(18,4),
  obs_migracao  boolean NOT NULL DEFAULT false,   -- OBS = "Carga Automática por rotina de migração..."
  obs           text                              -- só quando NÃO é carga automática (ex.: lançamento manual)
);
CREATE INDEX IF NOT EXISTS idx_ff_cad_vant_pessoa ON ff_cad_vantagens(projeto_id, numfunc, numvinc);
CREATE INDEX IF NOT EXISTS idx_ff_cad_vant_rubrica ON ff_cad_vantagens(projeto_id, rubrica);

-- Pensionistas: liga a ficha do Consist (que vem SEM NUMFUNC/NUMVINC/NUMPENS) ao Ergon.
-- Regra do usuário: Matrícula do Consist = FLEX_CAMPO_14 da planilha de pensionistas
-- (mesmos 13 primeiros caracteres, como a procedure TPCR_COMPARA_FOLHA).
CREATE TABLE IF NOT EXISTS ff_cad_pensionistas (
  projeto_id uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  numfunc    integer NOT NULL,
  numvinc    integer NOT NULL,
  numpens    integer NOT NULL,       -- NUMERO da planilha de pensionistas
  nome       text,
  cpf        text,
  emp_codigo integer,
  matricula  text,                   -- FLEX_CAMPO_14
  PRIMARY KEY (projeto_id, numfunc, numvinc, numpens)
);
CREATE INDEX IF NOT EXISTS idx_ff_cad_pens_matricula ON ff_cad_pensionistas(projeto_id, substr(matricula, 1, 13));

-- Tipos de evento (TIPO_EVENTO_): NATUREZA_PRINCIPAL diz se o evento é PROVIMENTO (cargo), DESIGNACAO (função),
-- SUBSTITUICAO, SUBST AUSENCIA, CONVOCACAO ou OUTROS. Opcional: sem ela o motor infere pelo texto do evento.
CREATE TABLE IF NOT EXISTS ff_cad_tipos_evento (
  projeto_id         uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  tipoevento         text NOT NULL,
  nome               text,
  natureza           text,
  natureza_principal text,
  PRIMARY KEY (projeto_id, tipoevento)
);

-- as cargas do cadastro (sem competência) usam a mesma tabela de andamento
ALTER TABLE ff_cargas DROP CONSTRAINT IF EXISTS ff_cargas_lado_check;
ALTER TABLE ff_cargas ADD CONSTRAINT ff_cargas_lado_check
  CHECK (lado IN ('consist', 'ergon', 'depara', 'fontes', 'processamento',
                  'funcionarios', 'vinculos', 'eventos', 'vantagens', 'pensionistas', 'tipos_evento'));

-- resultado: o que o cadastro revelou (espelha TEM_ATRIBUTO/TEM_EVENTO da procedure)
ALTER TABLE ff_grupos  ADD COLUMN IF NOT EXISTS vantagem     text;   -- atributo esperado pelo de-para ("R00032_QUINQUENIO")
ALTER TABLE ff_grupos  ADD COLUMN IF NOT EXISTS tem_atributo text;   -- 'Sim' | 'Não' | NULL (rubrica sem atributo)
ALTER TABLE ff_pessoas ADD COLUMN IF NOT EXISTS numpens      integer;  -- pensionista (0/NULL = o próprio servidor)
ALTER TABLE ff_pessoas ADD COLUMN IF NOT EXISTS tem_evento   text;   -- 'Com PROV Sem DESIG' etc.
ALTER TABLE ff_pessoas ADD COLUMN IF NOT EXISTS situacao_cadastral text;  -- 'Sem evento de cargo' | 'Vínculo desligado' | 'Aposentado'...
ALTER TABLE ff_pessoas ADD COLUMN IF NOT EXISTS cargo        text;
ALTER TABLE ff_pessoas ADD COLUMN IF NOT EXISTS referencia   text;
ALTER TABLE ff_pessoas ADD COLUMN IF NOT EXISTS regimejur    text;
ALTER TABLE ff_pessoas ADD COLUMN IF NOT EXISTS tipovinc     text;
ALTER TABLE ff_pessoas ADD COLUMN IF NOT EXISTS categoria    text;
CREATE INDEX IF NOT EXISTS idx_ff_grupos_causa ON ff_grupos(projeto_id, mesano, causa);

COMMENT ON TABLE ff_cad_vantagens IS '181ª rodada — vantagens (atributos) do Ergon; VANTAGEM = R+rubrica+_NOME. Ver app/folha_fichas.py.';
