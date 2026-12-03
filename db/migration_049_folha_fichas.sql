-- 180ª rodada — nova aba "Comparar Fichas" (menu Folha de Pagamento).
--
-- Pedido do usuário (verbatim): "Está na hora de evoluir esse sistema na
-- questão da comparação da folha [...] construa no menu Folha de pagamento
-- uma nova aba que faça essa comparação entre as fichas financeiras de forma
-- inteligente, que apresente os dois contracheques lado a lado e que analise
-- as diferenças."
--
-- Diferente da aba "Comparação Folha" (que importa o RESULTADO já calculado
-- pela procedure TPCR_COMPARA_FOLHA do Oracle), esta aba recebe as DUAS
-- fichas financeiras cruas (Consist/legado e Ergon) + o de-para de verbas e
-- faz a comparação aqui dentro, com um agrupamento mais esperto que o da
-- procedure (verba 1->N rubricas e N->1 comparadas pela SOMA do grupo, não
-- uma a uma) e com diagnóstico da causa de cada diferença.
--
-- Tudo é por (projeto, competência), exceto o de-para e as fórmulas dos
-- fontes da folha, que valem pro projeto inteiro até serem reenviados.
--
-- Volume de referência (1 competência real, 41 mil servidores): ~360 mil
-- linhas de proventos/descontos do Consist (o navegador descarta as ~1,5
-- milhão de linhas de base de cálculo antes de enviar) e ~206 mil linhas de
-- proventos/descontos do Ergon.

-- ---------------------------------------------------------------- de-para
CREATE TABLE ff_depara (
  projeto_id    uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  empresa_verba text NOT NULL,          -- "07 00054" (empresa do Consist + verba)
  empresa_origem text,
  verba_origem  text,
  rubrica_ergon text NOT NULL,          -- "00041" (5 dígitos)
  nome_verba    text,
  fato_origem   text,
  atributo      text,                   -- atributo do Ergon que carrega a verba (VANT_VALOR/VANT_INFO), quando fato_origem = ATRIBUTO
  grupo         text,                   -- "Consignações", "Verbas salariais"...
  obs           text,
  condicional   boolean NOT NULL DEFAULT false,  -- tem REGIMEJUR/TIPOVINC/CATEGORIA preenchido (a regra só vale pra um recorte)
  atualizado_em timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_ff_depara_projeto ON ff_depara(projeto_id, empresa_verba);
CREATE INDEX idx_ff_depara_rubrica ON ff_depara(projeto_id, rubrica_ergon);

-- ----------------------------------------------- ficha do Consist (legado)
-- Só proventos (P) e descontos (D). As linhas de base (B) e informativas (S)
-- do Consist não têm de-para e são descartadas no navegador antes do envio.
CREATE TABLE ff_consist (
  projeto_id  uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  mesano      date NOT NULL,
  numfunc     integer,                  -- nulo = servidor ainda não migrado pro Ergon
  numvinc     integer,
  matricula   text,
  empresa     text,                     -- "07" (empresa do legado)
  emp_codigo  integer,
  cod_calc    integer,                  -- 1 = folha mensal, 7 = ... (a procedure só compara 1 e 7)
  tipo_pag    char(1) NOT NULL,         -- P / D
  cod_lotacao text,
  codigo      text NOT NULL,            -- verba, 5 dígitos
  referencia  numeric(14,4),
  valor       numeric(14,2) NOT NULL
);
CREATE INDEX idx_ff_consist_pessoa ON ff_consist(projeto_id, mesano, numfunc, numvinc);
CREATE INDEX idx_ff_consist_matric ON ff_consist(projeto_id, mesano, matricula);

-- ------------------------------------------------------------ ficha Ergon
-- Só linhas com DESC_VANT <> 0 e TIPO_RUBRICA em (1, 4) (mesmo filtro da
-- procedure). `deps` = códigos das rubricas que compõem esta (resolvidos no
-- navegador a partir de ITENS_COMP_CALC, que aponta pra LINHA da mesma ficha).
CREATE TABLE ff_ergon (
  projeto_id   uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  mesano       date NOT NULL,
  ficha        bigint,
  numfunc      integer NOT NULL,
  numvinc      integer NOT NULL,
  numpens      integer,
  emp_codigo   integer,
  rubrica      text NOT NULL,           -- 5 dígitos
  tipo_rubrica smallint,
  desc_vant    smallint NOT NULL,       -- 1 = vantagem (provento), 2 = desconto
  complemento  text,
  valor        numeric(14,2) NOT NULL,
  info         text,                    -- "ICC=20.00%" etc. (como o cálculo chegou no valor)
  deps         text                     -- "00002,09997"
);
CREATE INDEX idx_ff_ergon_pessoa ON ff_ergon(projeto_id, mesano, numfunc, numvinc);

-- ------------------------------------------------- fórmulas dos fontes .cpp
CREATE TABLE ff_formulas (
  projeto_id    uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  rubrica       text NOT NULL,
  nome          text,
  atributos     text[] NOT NULL DEFAULT '{}',
  rubricas_ref  text[] NOT NULL DEFAULT '{}',
  condicoes     text[] NOT NULL DEFAULT '{}',
  comentarios   text,
  codigo_fonte  text,
  vigencia_ini  integer,
  vigencia_fim  integer,
  ultima_manut  text,
  tipos         text,                   -- fórmulas da rubrica nos fontes: PER (período), TOT (total), LIQ (líquido)
  versao_fonte  text,                   -- nome do arquivo/zip de onde veio
  atualizado_em timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (projeto_id, rubrica)
);

-- ------------------------------------------------------ resultado (cache)
CREATE TABLE ff_pessoas (
  projeto_id      uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  mesano          date NOT NULL,
  pessoa_id       text NOT NULL,        -- "4333687/1" ou "M:01 0000002321" (sem numfunc)
  numfunc         integer,
  numvinc         integer,
  matricula       text,
  empresa         text,
  emp_codigo      integer,
  cod_lotacao     text,
  presenca        text NOT NULL,        -- ambos | so_consist | so_ergon
  qtd_grupos      integer NOT NULL DEFAULT 0,
  qtd_divergentes integer NOT NULL DEFAULT 0,
  prov_consist    numeric(14,2) NOT NULL DEFAULT 0,
  desc_consist    numeric(14,2) NOT NULL DEFAULT 0,
  prov_ergon      numeric(14,2) NOT NULL DEFAULT 0,
  desc_ergon      numeric(14,2) NOT NULL DEFAULT 0,
  soma_abs_dif    numeric(14,2) NOT NULL DEFAULT 0,
  pensionistas    integer NOT NULL DEFAULT 0,
  PRIMARY KEY (projeto_id, mesano, pessoa_id)
);
CREATE INDEX idx_ff_pessoas_div ON ff_pessoas(projeto_id, mesano, qtd_divergentes DESC);

CREATE TABLE ff_grupos (
  projeto_id     uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  mesano         date NOT NULL,
  pessoa_id      text NOT NULL,
  chave          text NOT NULL,         -- identifica o grupo de equivalência (igual pra todo servidor)
  tipo           char(1) NOT NULL,      -- P / D
  verbas         text,                  -- "00054,00212"
  rubricas       text,                  -- "00041,00042"
  valor_consist  numeric(14,2) NOT NULL DEFAULT 0,
  valor_ergon    numeric(14,2) NOT NULL DEFAULT 0,
  dif            numeric(14,2) NOT NULL DEFAULT 0,   -- consist - ergon
  situacao       text NOT NULL,
  causa          text,                  -- código curto (ARREDONDAMENTO, CASCATA...)
  causa_texto    text,
  ignorado       boolean NOT NULL DEFAULT false,     -- ex.: Consignações (a procedure também não compara)
  ordem          integer NOT NULL DEFAULT 0
);
CREATE INDEX idx_ff_grupos_pessoa ON ff_grupos(projeto_id, mesano, pessoa_id);
CREATE INDEX idx_ff_grupos_chave  ON ff_grupos(projeto_id, mesano, chave, situacao);

-- ------------------------------------------------ andamento das cargas
CREATE TABLE ff_cargas (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  projeto_id    uuid NOT NULL REFERENCES projetos(id) ON DELETE CASCADE,
  mesano        date,
  lado          text NOT NULL CHECK (lado IN ('consist', 'ergon', 'depara', 'fontes', 'processamento')),
  status        text NOT NULL DEFAULT 'em_andamento' CHECK (status IN ('em_andamento', 'concluido', 'erro')),
  nome_arquivo  text,
  linhas        integer NOT NULL DEFAULT 0,
  linhas_total  integer,
  avisos        jsonb,
  mensagem_erro text,
  iniciado_por_nome text,
  criado_em     timestamptz NOT NULL DEFAULT now(),
  concluido_em  timestamptz
);
CREATE INDEX idx_ff_cargas_projeto ON ff_cargas(projeto_id, criado_em DESC);

COMMENT ON TABLE ff_consist IS '180ª rodada — linhas P/D da ficha financeira do Consist, já filtradas no navegador. Ver app/folha_fichas.py.';
COMMENT ON TABLE ff_ergon   IS '180ª rodada — linhas de vantagem/desconto da ficha do Ergon (DESC_VANT<>0, TIPO_RUBRICA 1/4). Ver app/folha_fichas.py.';
COMMENT ON TABLE ff_grupos  IS '180ª rodada — resultado da comparação: uma linha por servidor x grupo de equivalência verba(s)/rubrica(s).';
