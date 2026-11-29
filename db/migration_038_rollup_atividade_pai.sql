-- ============================================================================
-- Migração 038 — 178ª rodada: atividade PAI derivada das FILHAS
-- ============================================================================
--
-- Pedido do usuário (verbatim):
--   "as atividades pais não devem ser computadas somadas às suas atividades
--    filhas. O atraso do pai é correspondente ao atrasos das filhas. Outra
--    questão, quando concluir todas as atividades filhas as pais devem ser
--    concluídas automaticamente com a data fim da filha mais atual."
--
-- Até aqui toda atividade — pai (tem subatividades via atividade_pai_id) ou
-- folha — entrava igual em todas as contagens (Total, Concluídas, "Deveria
-- estar concluído", Aderência ao prazo, Atrasadas, Curva S, resumo por
-- frente, Relatório Executivo). Um pai com 3 filhas contava 4 vezes, e o
-- próprio pai podia aparecer "atrasado" pela data dele mesmo, independente
-- das filhas.
--
-- Esta migração cria:
--   1. Funções de apoio usadas pelo backend e pelas views:
--        atividade_atrasada_propria(status, dtini_prev, dtfim_prev)
--        atividade_dias_atraso_propria(status, dtini_prev, dtfim_prev)
--        atividade_tem_filhas(id)
--        atividade_atrasada(id)      -- folha: regra própria; pai: alguma folha descendente atrasada
--        atividade_dias_atraso(id)   -- folha: regra própria; pai: maior atraso entre as folhas descendentes
--   2. Views vw_atividades_atrasadas / vw_resumo_frente recriadas contando
--      só FOLHAS (atividades sem filhas) — o pai não soma mais.
--   3. Trigger de rollup: sempre que status/percentual/datas reais/pai de
--      uma atividade mudam, o PAI é recalculado:
--        - todas as filhas concluídas (ou canceladas, com ao menos uma
--          concluída) -> pai concluído automaticamente: 100%, Fim Real = a
--          MAIOR Data Fim Real entre as filhas, Início Real = a menor (se o
--          pai ainda não tinha), e o rótulo de conclusão (Concluída / com
--          atraso / com esforço maior / com atraso e esforço maior) pelo
--          mesmo critério de classificar_conclusao() no backend.
--        - pai estava concluído e alguma filha deixou de estar (reaberta ou
--          nova filha criada) -> pai reaberto: "Em andamento" (ou "Não
--          iniciada" se nenhuma filha começou), Fim Real limpo e percentual =
--          média das filhas (limitado a 99).
--      O recálculo sobe em cascata pela árvore (avô, bisavô...), porque o
--      UPDATE no pai dispara o mesmo trigger. Pai "Cancelado" nunca é tocado.
--      Por ser trigger, vale pra TODOS os caminhos de gravação (tela, Edição
--      em lote, importação de cronograma, replanejamento).
--   4. Recálculo único de todos os pais já existentes (no fim do arquivo).
--
-- ATENÇÃO: o passo 4 altera dados. Para ver ANTES quais pais vão mudar,
-- rode só esta consulta (não altera nada):
--
--   SELECT p.codigo_wbs, p.nome, p.status, p.percentual_concluido, p.dtfim_real,
--          count(c.*) AS filhas,
--          count(c.*) FILTER (WHERE c.status IN ('Concluída','Concluída com atraso',
--            'Concluída com esforço maior','Concluída com atraso e esforço maior')) AS filhas_concluidas,
--          max(c.dtfim_real) AS maior_fim_real_filhas
--   FROM atividades p JOIN atividades c ON c.atividade_pai_id = p.id
--   GROUP BY p.id ORDER BY p.codigo_wbs;
--
-- Pode rodar a qualquer momento ANTES do deploy do código novo (o backend
-- novo usa as funções daqui; o antigo simplesmente não as usa).
-- ============================================================================

-- ---------------------------------------------------------------- funções
CREATE OR REPLACE FUNCTION atividade_atrasada_propria(
  p_status status_atividade_enum, p_dtini_prev date, p_dtfim_prev date
) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT p_status NOT IN ('Concluída','Concluída com atraso','Concluída com esforço maior',
                          'Concluída com atraso e esforço maior','Cancelada')
     AND (
       (p_dtfim_prev IS NOT NULL AND p_dtfim_prev < CURRENT_DATE)
       OR (p_status = 'Não iniciada' AND p_dtini_prev IS NOT NULL AND p_dtini_prev < CURRENT_DATE)
     )
$$;

CREATE OR REPLACE FUNCTION atividade_dias_atraso_propria(
  p_status status_atividade_enum, p_dtini_prev date, p_dtfim_prev date
) RETURNS integer LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN p_status = 'Não iniciada' AND p_dtini_prev IS NOT NULL AND p_dtini_prev < CURRENT_DATE
         AND (p_dtfim_prev IS NULL OR p_dtfim_prev >= CURRENT_DATE)
      THEN CURRENT_DATE - p_dtini_prev
    ELSE CURRENT_DATE - p_dtfim_prev
  END
$$;

CREATE OR REPLACE FUNCTION atividade_tem_filhas(p_id uuid) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (SELECT 1 FROM atividades c WHERE c.atividade_pai_id = p_id)
$$;

-- Folhas da subárvore de p_id (a própria atividade, se ela não tem filhas).
-- Limite de 50 níveis só como proteção contra um ciclo acidental em
-- atividade_pai_id (não existe hoje, mas um ciclo faria o WITH RECURSIVE
-- rodar pra sempre).
CREATE OR REPLACE FUNCTION atividade_folhas(p_id uuid) RETURNS SETOF atividades LANGUAGE sql STABLE AS $$
  WITH RECURSIVE arv(id, nivel) AS (
    SELECT p_id, 0
    UNION ALL
    SELECT c.id, arv.nivel + 1 FROM atividades c JOIN arv ON c.atividade_pai_id = arv.id
    WHERE arv.nivel < 50
  )
  SELECT a.* FROM atividades a JOIN arv ON arv.id = a.id
  WHERE NOT EXISTS (SELECT 1 FROM atividades x WHERE x.atividade_pai_id = a.id)
$$;

-- Atraso "efetivo": folha usa a regra própria; pai é atrasado se alguma
-- folha descendente estiver atrasada (a data do próprio pai não conta).
CREATE OR REPLACE FUNCTION atividade_atrasada(p_id uuid) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT COALESCE(bool_or(atividade_atrasada_propria(f.status, f.dtini_prev, f.dtfim_prev)), false)
  FROM atividade_folhas(p_id) f
  WHERE NOT EXISTS (SELECT 1 FROM atividades s WHERE s.id = p_id AND s.status = 'Cancelada')
$$;

CREATE OR REPLACE FUNCTION atividade_dias_atraso(p_id uuid) RETURNS integer LANGUAGE sql STABLE AS $$
  SELECT max(atividade_dias_atraso_propria(f.status, f.dtini_prev, f.dtfim_prev))
           FILTER (WHERE atividade_atrasada_propria(f.status, f.dtini_prev, f.dtfim_prev))
  FROM atividade_folhas(p_id) f
$$;

-- ---------------------------------------------------------------- views
-- DROP + CREATE pelo mesmo motivo da migração 020b (a.* muda de posição de
-- colunas). Só FOLHAS entram: o pai não soma mais com as filhas.
DROP VIEW IF EXISTS vw_atividades_atrasadas;
CREATE VIEW vw_atividades_atrasadas AS
SELECT a.*, e.numero AS etapa_numero, e.nome AS etapa_nome, f.nome AS frente_nome,
       (SELECT string_agg(r.nome, ', ' ORDER BY r.nome)
        FROM atividade_recurso ar JOIN recursos r ON r.id = ar.recurso_id
        WHERE ar.atividade_id = a.id) AS responsaveis_nomes,
       atividade_dias_atraso_propria(a.status, a.dtini_prev, a.dtfim_prev) AS dias_atraso
FROM atividades a
JOIN etapas e ON e.id = a.etapa_id
JOIN frentes_trabalho f ON f.id = a.frente_trabalho_id
WHERE atividade_atrasada_propria(a.status, a.dtini_prev, a.dtfim_prev)
  AND NOT EXISTS (SELECT 1 FROM atividades c WHERE c.atividade_pai_id = a.id);
COMMENT ON VIEW vw_atividades_atrasadas IS 'Atividades-FOLHA (sem subatividades) não concluídas/canceladas cujo fim previsto já passou, ou que nem começaram e já deveriam ter começado. Pais ficam de fora: o atraso do pai é o das filhas (migração 038).';

DROP VIEW IF EXISTS vw_resumo_frente;
CREATE VIEW vw_resumo_frente AS
SELECT f.projeto_id, f.id AS frente_trabalho_id, f.nome AS frente_nome,
       count(a.id) AS total_atividades,
       count(a.id) FILTER (WHERE a.status IN ('Concluída','Concluída com atraso','Concluída com esforço maior',
                                               'Concluída com atraso e esforço maior')) AS concluidas,
       count(a.id) FILTER (WHERE a.status = 'Em andamento') AS em_andamento,
       count(a.id) FILTER (WHERE a.status = 'Não iniciada') AS nao_iniciadas,
       count(a.id) FILTER (WHERE atividade_atrasada_propria(a.status, a.dtini_prev, a.dtfim_prev)) AS atrasadas
FROM frentes_trabalho f
LEFT JOIN atividades a ON a.frente_trabalho_id = f.id
                      AND NOT EXISTS (SELECT 1 FROM atividades c WHERE c.atividade_pai_id = a.id)
GROUP BY f.projeto_id, f.id, f.nome;

-- ---------------------------------------------------------------- rollup do pai
CREATE OR REPLACE FUNCTION recalcular_atividade_pai(p_pai uuid) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
  p atividades%ROWTYPE;
  v_total int; v_concl int; v_canc int; v_iniciadas int;
  v_fim date; v_ini date; v_pct numeric;
  v_status status_atividade_enum; v_novo_ini date;
  v_atrasada boolean; v_esforco boolean;
  familia CONSTANT status_atividade_enum[] := ARRAY['Concluída','Concluída com atraso',
    'Concluída com esforço maior','Concluída com atraso e esforço maior']::status_atividade_enum[];
BEGIN
  IF p_pai IS NULL THEN RETURN; END IF;
  SELECT * INTO p FROM atividades WHERE id = p_pai;
  IF NOT FOUND OR p.status = 'Cancelada' THEN RETURN; END IF;

  SELECT count(*),
         count(*) FILTER (WHERE status = ANY(familia)),
         count(*) FILTER (WHERE status = 'Cancelada'),
         count(*) FILTER (WHERE status <> 'Cancelada'
                            AND (status <> 'Não iniciada' OR percentual_concluido > 0 OR dtini_real IS NOT NULL)),
         max(dtfim_real) FILTER (WHERE status = ANY(familia)),
         min(dtini_real) FILTER (WHERE status <> 'Cancelada'),
         avg(percentual_concluido) FILTER (WHERE status <> 'Cancelada')
    INTO v_total, v_concl, v_canc, v_iniciadas, v_fim, v_ini, v_pct
  FROM atividades WHERE atividade_pai_id = p_pai;

  IF v_total = 0 THEN RETURN; END IF;  -- não é (mais) pai: nada a derivar

  IF v_concl > 0 AND v_concl + v_canc = v_total THEN
    -- Todas as filhas concluídas -> conclui o pai com o Fim Real da filha mais recente.
    v_atrasada := p.dtfim_prev IS NOT NULL AND v_fim IS NOT NULL AND v_fim > p.dtfim_prev;
    v_esforco  := p.prazo_horas IS NOT NULL AND p.horas_realizadas IS NOT NULL
                  AND p.horas_realizadas > p.prazo_horas;
    v_status := CASE
      WHEN v_fim IS NULL THEN 'Concluída'
      WHEN v_atrasada AND v_esforco THEN 'Concluída com atraso e esforço maior'
      WHEN v_atrasada THEN 'Concluída com atraso'
      WHEN v_esforco THEN 'Concluída com esforço maior'
      ELSE 'Concluída' END;
    v_novo_ini := COALESCE(p.dtini_real, v_ini);
    IF v_novo_ini IS NOT NULL AND v_fim IS NOT NULL AND v_novo_ini > v_fim THEN
      v_novo_ini := LEAST(COALESCE(v_ini, v_fim), v_fim);  -- respeita CHECK dtfim_real >= dtini_real
    END IF;
    IF p.status IS DISTINCT FROM v_status OR p.percentual_concluido IS DISTINCT FROM 100
       OR p.dtfim_real IS DISTINCT FROM v_fim OR p.dtini_real IS DISTINCT FROM v_novo_ini THEN
      UPDATE atividades
         SET status = v_status, percentual_concluido = 100, dtfim_real = v_fim, dtini_real = v_novo_ini
       WHERE id = p_pai;
    END IF;
  ELSIF p.status = ANY(familia) THEN
    -- Pai estava concluído mas nem todas as filhas estão mais -> reabre.
    UPDATE atividades
       SET status = CASE WHEN v_iniciadas > 0 THEN 'Em andamento' ELSE 'Não iniciada' END::status_atividade_enum,
           percentual_concluido = LEAST(99, round(COALESCE(v_pct, 0)))::smallint,
           dtfim_real = NULL
     WHERE id = p_pai;
  END IF;
END;
$$;

CREATE OR REPLACE FUNCTION trg_fn_rollup_atividade_pai() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP IN ('INSERT', 'UPDATE') THEN
    PERFORM recalcular_atividade_pai(NEW.atividade_pai_id);
  END IF;
  IF TG_OP = 'DELETE' OR (TG_OP = 'UPDATE' AND OLD.atividade_pai_id IS DISTINCT FROM NEW.atividade_pai_id) THEN
    PERFORM recalcular_atividade_pai(OLD.atividade_pai_id);
  END IF;
  -- Edição direta de um PAI (status/percentual/datas reais): volta a valer o
  -- que as filhas dizem, se houver contradição (ex.: pai marcado Concluída à
  -- mão com filha ainda em aberto).
  IF TG_OP = 'UPDATE' THEN
    PERFORM recalcular_atividade_pai(NEW.id);
  END IF;
  RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_atividades_rollup_pai ON atividades;
CREATE TRIGGER trg_atividades_rollup_pai
  AFTER INSERT OR DELETE OR UPDATE OF status, percentual_concluido, dtini_real, dtfim_real, atividade_pai_id
  ON atividades
  FOR EACH ROW EXECUTE FUNCTION trg_fn_rollup_atividade_pai();

-- ---------------------------------------------------------------- recálculo único
-- Pais mais profundos primeiro (o UPDATE de cada um já sobe em cascata pro avô).
DO $$
DECLARE r record;
BEGIN
  FOR r IN
    WITH RECURSIVE prof(id, nivel) AS (
      SELECT id, 0 FROM atividades WHERE atividade_pai_id IS NULL
      UNION ALL
      SELECT c.id, prof.nivel + 1 FROM atividades c JOIN prof ON c.atividade_pai_id = prof.id
      WHERE prof.nivel < 50
    )
    SELECT prof.id FROM prof
    WHERE EXISTS (SELECT 1 FROM atividades c WHERE c.atividade_pai_id = prof.id)
    ORDER BY prof.nivel DESC
  LOOP
    PERFORM recalcular_atividade_pai(r.id);
  END LOOP;
END $$;
