-- 183ª rodada: liga as REJEIÇÕES DA MIGRAÇÃO (migracao_rejeicoes, migração 038) às fichas de "Comparar Fichas".
--
-- Um servidor sem ficha no Ergon, sem vínculo ou sem evento de cargo quase sempre tem a explicação numa das
-- planilhas de rejeitados que o Ergon devolve em cada ciclo de migração:
--   Fase 2 (De-Para, LISTA_P_REJ_DP_*)   -- só traz a MATRÍCULA (ex.: "07 0001172980")
--   Fase 3 (Carga final, LISTA_P_REJ_ERG_*) -- traz NUMFUNC + NUMVINC (eventos) ou NUMFUNC + NUMERO (vínculos)
-- cada uma em duas versões: vínculos (VINC) e eventos de cargo (EV).
--
-- Nada é copiado: a view abaixo só LÊ migracao_rejeicoes (JSONB `dados`) e expõe as chaves de ligação já
-- normalizadas. Ela mostra apenas o CICLO MAIS RECENTE de cada (projeto, fase, escopo) -- o ciclo antigo continua
-- guardado na tela de Rejeições da Migração, mas não explica a competência atual.
--
-- Não cria tabela (o plano free do Supabase está sem espaço) e é seguro rodar mais de uma vez.

-- "07 0001172980" -> "070001172980" (só letras e números, maiúsculas); vazio -> NULL
CREATE OR REPLACE FUNCTION ff_mat_norm(t text) RETURNS text
LANGUAGE sql IMMUTABLE AS
$$ SELECT NULLIF(upper(regexp_replace(COALESCE(t, ''), '[^0-9A-Za-z]', '', 'g')), '') $$;

-- texto -> inteiro sem estourar com lixo ("4283382", "4283382.0", "" , "abc")
CREATE OR REPLACE FUNCTION ff_int_seguro(t text) RETURNS integer
LANGUAGE sql IMMUTABLE AS
$$ SELECT CASE WHEN regexp_replace(btrim(COALESCE(t, '')), '\.0+$', '') ~ '^[0-9]{1,9}$'
               THEN regexp_replace(btrim(t), '\.0+$', '')::integer END $$;

CREATE OR REPLACE VIEW v_ff_rejeicoes AS
SELECT x.projeto_id, x.carga_id, x.rejeicao_id, x.fase, x.escopo, x.numero_ciclo, x.data_ciclo,
       x.linha_planilha, x.tipo_erro_chave, x.msg_erro,
       x.matricula, ff_mat_norm(x.matricula) AS matricula_norm,
       ff_int_seguro(x.dados ->> 'NUMFUNC') AS numfunc,
       ff_int_seguro(COALESCE(NULLIF(x.dados ->> 'NUMVINC', ''), x.dados ->> 'NUMERO')) AS numvinc,
       ff_int_seguro(x.dados ->> 'EMP_CODIGO') AS emp_codigo,
       NULLIF(x.dados ->> 'DTINI', '')                                    AS dtini,
       NULLIF(x.dados ->> 'DTFIM', '')                                    AS dtfim,
       NULLIF(COALESCE(NULLIF(x.dados ->> 'CARGO', ''), x.dados ->> 'CARGO_FUNCAO'), '') AS cargo,
       NULLIF(x.dados ->> 'FUNCAO_CONSIST', '')                           AS funcao,
       NULLIF(x.dados ->> 'REFERENCIA', '')                               AS referencia,
       NULLIF(x.dados ->> 'SETOR', '')                                    AS setor,
       NULLIF(x.dados ->> 'TIPOEVENTO', '')                               AS tipoevento,
       NULLIF(x.dados ->> 'JORNADA', '')                                  AS jornada,
       NULLIF(x.dados ->> 'CPF', '')                                      AS cpf,
       a.descricao_erro, a.acao_sugerida
FROM (
  SELECT c.projeto_id, c.id AS carga_id, r.id AS rejeicao_id, c.fase, cm.numero_ciclo, cm.data_execucao AS data_ciclo,
         r.linha_planilha, r.tipo_erro_chave, r.msg_erro, r.dados,
         NULLIF(r.dados ->> 'MATRICULA', '') AS matricula,
         CASE WHEN r.dados ? 'DTNOM' OR r.dados ? 'REGIMEJUR' THEN 'vinculo'
              WHEN r.dados ? 'DTINI' THEN 'evento' ELSE 'outro' END AS escopo,
         max(cm.numero_ciclo) OVER (
           PARTITION BY c.projeto_id, c.fase,
                        CASE WHEN r.dados ? 'DTNOM' OR r.dados ? 'REGIMEJUR' THEN 'vinculo'
                             WHEN r.dados ? 'DTINI' THEN 'evento' ELSE 'outro' END) AS ciclo_max
  FROM migracao_rejeicoes r
  JOIN migracao_rejeicoes_cargas c ON c.id = r.carga_id
  JOIN ciclos_migracao cm ON cm.id = c.ciclo_migracao_id
) x
LEFT JOIN migracao_rejeicoes_acoes_sugeridas a ON a.fase = x.fase AND a.tipo_erro_chave = x.tipo_erro_chave
WHERE x.numero_ciclo = x.ciclo_max;

COMMENT ON VIEW v_ff_rejeicoes IS '183ª rodada: rejeições da migração (ciclo mais recente por fase/escopo) com as chaves de ligação a Comparar Fichas -- matrícula normalizada (fase 2 e 3) e NUMFUNC/NUMVINC (fase 3).';

-- Códigos que apareceram nas planilhas da 183ª rodada e ainda não tinham "ação sugerida" no catálogo (editável pela tela).
INSERT INTO migracao_rejeicoes_acoes_sugeridas (fase, tipo_erro_chave, descricao_erro, acao_sugerida) VALUES
('fase3_carga_final', 'ERG-00134', 'Cargo do evento não pode ser posterior ao cargo anterior segundo a regra de relacionamento de cargos da espécie de evento (ex.: ADESAO PCCDV).',
 'Revisar o relacionamento de cargos da espécie de evento no Ergon (cargo anterior x posterior) ou a sequência de eventos do servidor no legado, e reprocessar.'),
('fase3_carga_final', 'ERG-00000', 'Erro no cadastro do evento: data de início maior que a data final.',
 'Corrigir no legado a data de início/fim do evento (início posterior ao fim) e reprocessar.'),
('fase3_carga_final', 'ERG-00335', 'Funcionário com menos de 18 anos na data de início do contrato.',
 'Conferir a data de nascimento e a data de nomeação/exercício do vínculo no legado; corrigir a data errada (ou tratar a exceção no Ergon) e reprocessar.')
ON CONFLICT (fase, tipo_erro_chave) DO NOTHING;
