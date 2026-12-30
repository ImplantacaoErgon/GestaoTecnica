"""
Dados consolidados do projeto — a parte numérica/determinística que alimenta
os cards do Dashboard (previsão das atividades ★ master) e o PDF do Dashboard
(app/dashboard_pdf.py). NÃO chama IA nenhuma.

O nome do módulo é histórico: ele nasceu como base do "Relatório Executivo
(IA)", removido em 30/12/2026 a pedido do usuário por consumir muitos tokens.
O cálculo ficou porque é compartilhado com o Dashboard, o Caminho Crítico e a
Rota da Atividade Master.

`_projetar_datas()` reprojeta a data de término de cada atividade a partir do
que REALMENTE aconteceu até hoje (conclusões, % executado, bloqueios),
propagando atraso pelas dependências — bem diferente do caminho crítico "de
plano" (app/cpm.py), que é calculado só a partir da duração planejada. É essa
reprojeção que sustenta a previsão da(s) atividade(s) "master" (ver
atividades.eh_atividade_master).

O método é uma extrapolação linear simples (ritmo observado até agora = %
concluído dividido pelos dias úteis decorridos desde o início real, projetado
até 100%) — uma aproximação de gestão de projetos (na família de "earned
schedule"), não uma ciência exata. Descrita no README, seção "Previsão das
atividades master".
"""
import math
from datetime import date, timedelta

import networkx as nx

from . import comparacao_folha, cronograma_anomalias, db
from .cpm import _dur_dias, _business_day_offset, dias_uteis_entre

LIMITE_ATRASADAS_AMOSTRA = 40  # não devolve a lista inteira se o projeto tiver centenas — uma amostra + o total

# Mesma família de status "concluído" de backend/app/main.py (duplicada aqui de propósito
# — importar de main.py criaria import circular, já que main.py importa este módulo).
# Mantenha as duas listas em sincronia se algum dia mudar (ver 29ª rodada/migração 020).
STATUS_FAMILIA_CONCLUIDA = {
    "Concluída", "Concluída com atraso", "Concluída com esforço maior", "Concluída com atraso e esforço maior",
}


class RelatorioExecutivoError(Exception):
    pass


def _parse_data(v):
    if not v:
        return None
    return date.fromisoformat(v) if isinstance(v, str) else v


def _projetar_datas(projeto_id, horas_dia_util, non_working):
    """Retorna {atividade_id: {"inicio_proj": date, "fim_proj": date, "confianca": str}}.
    "confianca": "alta" (já aconteceu — concluída), "média" (extrapolação de ritmo ou
    duração planejada restante), "baixa" (atividade bloqueada — data é um piso, não
    uma previsão confiável, porque não sabemos quando o bloqueio será resolvido) ou
    "fixada" (57ª/58ª rodada — atividade com Data de Execução Fixada que ainda não
    começou de verdade: o Fim projetado é o próprio Fim previsto no plano, nunca
    recalculado a partir do que aconteceu com as predecessoras)."""
    atividades = db.fetch_all(f"""
        SELECT id, status, percentual_concluido, prazo_horas, dtini_prev, dtfim_prev, dtini_real, dtfim_real,
               data_execucao_fixada
        FROM atividades WHERE projeto_id = {db.q(projeto_id)}
    """)
    if not atividades:
        return {}
    by_id = {a["id"]: a for a in atividades}

    deps = db.fetch_all(
        "SELECT ad.atividade_id, ad.predecessora_id, ad.tipo, ad.lag_horas "
        "FROM atividade_dependencia ad "
        f"JOIN atividades a ON a.id = ad.atividade_id AND a.projeto_id = {db.q(projeto_id)}"
    )
    g = nx.DiGraph()
    g.add_nodes_from(by_id.keys())
    for d in deps:
        if d["atividade_id"] in by_id and d["predecessora_id"] in by_id:
            lag_dias = _dur_dias(d["lag_horas"], horas_dia_util) if d.get("lag_horas") else 0
            g.add_edge(d["predecessora_id"], d["atividade_id"], tipo=d["tipo"], lag=lag_dias)

    try:
        ordem = list(nx.topological_sort(g))
    except nx.NetworkXUnfeasible:
        # ciclo de dependências — não deveria acontecer (a tela de Caminho Crítico já
        # bloquearia isso ao recalcular), mas o Dashboard não pode travar por causa disso
        ordem = list(by_id.keys())

    hoje = date.today()
    inicio_proj, fim_proj, confianca = {}, {}, {}

    for n in ordem:
        a = by_id[n]
        status = a["status"]
        dtini_real, dtfim_real = _parse_data(a.get("dtini_real")), _parse_data(a.get("dtfim_real"))
        dtini_prev, dtfim_prev = _parse_data(a.get("dtini_prev")), _parse_data(a.get("dtfim_prev"))
        pct = a.get("percentual_concluido") or 0
        dur_planejada = _dur_dias(a.get("prazo_horas"), horas_dia_util)

        # Trata como concluída tanto quando o Status diz isso (qualquer uma das 4
        # variantes de Concluída — ver STATUS_FAMILIA_CONCLUIDA) quanto quando os
        # dados já dizem isso sozinhos (100% + Fim Real preenchido) — a partir da 28ª
        # rodada o backend passa a impedir gravar essa combinação com um Status fora
        # da família, mas dado já existente (import de cronograma, ou gravado antes
        # dessa validação existir) pode continuar assim, e a projeção não deveria
        # quebrar/mostrar atraso falso por causa disso.
        if status in STATUS_FAMILIA_CONCLUIDA or (pct >= 100 and dtfim_real):
            fim = dtfim_real or dtfim_prev or hoje
            inicio_proj[n] = dtini_real or dtini_prev or fim
            fim_proj[n] = fim
            confianca[n] = "alta"
            continue

        if status == "Em andamento" and pct > 0 and dtini_real:
            dias_decorridos = max(1, dias_uteis_entre(dtini_real, hoje, non_working))
            ritmo = pct / dias_decorridos  # % concluído por dia útil decorrido
            if ritmo > 0:
                dias_totais_estimados = math.ceil(100 / ritmo)
                fim = _business_day_offset(dtini_real, non_working, dias_totais_estimados)
                inicio_proj[n] = dtini_real
                fim_proj[n] = max(fim, hoje)
                confianca[n] = "média"
                continue

        # Atividade com Data de Execução Fixada (57ª/58ª rodada — migração 031) que
        # ainda não começou de verdade (sem dtini_real): a mesma trava que já vale pro
        # Replanejamento e pela cascata da Edição em Lote (não recalcular
        # dtini_prev/dtfim_prev a partir de dependências) também precisa valer aqui —
        # senão a projeção "antecipa" (ou atrasa) uma atividade fixada só porque uma
        # predecessora terminou mais cedo/tarde do que o plano, o que contradiz a
        # trava. Fim projetado = o próprio Fim previsto no plano, sem olhar pro grafo.
        # Uma vez que a atividade realmente começa (dtini_real preenchido, ramo "Em
        # andamento" acima), a extrapolação de ritmo real volta a valer normalmente —
        # a trava é sobre o PLANO, não sobre esconder o andamento real já observado.
        if a.get("data_execucao_fixada") and dtini_prev and dtfim_prev:
            inicio_proj[n] = dtini_real or dtini_prev
            fim_proj[n] = dtfim_prev
            confianca[n] = "fixada"
            continue

        # Fallback: não iniciada, bloqueada, ou em andamento sem % lançado ainda.
        # Início = o mais tarde entre: fim projetado dos predecessores (considerando o
        # tipo de dependência), o início real/previsto já registrado, e hoje (se o
        # início previsto já passou e a atividade nem começou — isso por si só já é
        # um atraso que precisa aparecer na projeção).
        candidatos_inicio = []
        for pred, _, edata in g.in_edges(n, data=True):
            tipo, lag = edata["tipo"], edata["lag"]
            pred_ini, pred_fim = inicio_proj.get(pred), fim_proj.get(pred)
            if pred_ini is None or pred_fim is None:
                continue
            if tipo == "FS":
                candidatos_inicio.append(_business_day_offset(pred_fim, non_working, lag))
            elif tipo == "SS":
                candidatos_inicio.append(_business_day_offset(pred_ini, non_working, lag))
            elif tipo == "FF":
                # aproximação por dias corridos (mesmo critério já adotado para FF/SF no
                # motor de Caminho Crítico — app/cpm.py — que também trata esses dois
                # tipos como aproximação, não como cálculo exato de dias úteis)
                alvo_fim = pred_fim + timedelta(days=lag)
                candidatos_inicio.append(alvo_fim - timedelta(days=dur_planejada))
            elif tipo == "SF":
                alvo_fim = pred_ini + timedelta(days=lag)
                candidatos_inicio.append(alvo_fim - timedelta(days=dur_planejada))

        if not dtini_real and dtini_prev and dtini_prev <= hoje and status in ("Não iniciada", "Bloqueada"):
            candidatos_inicio.append(hoje)

        base = dtini_real or dtini_prev or hoje
        inicio = max(candidatos_inicio) if candidatos_inicio else base
        inicio = _business_day_offset(inicio, non_working, 0)  # rola pro próximo dia útil se cair em fim de semana

        dur_restante = dur_planejada
        if status == "Em andamento" and pct > 0:
            dur_restante = max(1, round(dur_planejada * (100 - pct) / 100))

        inicio_proj[n] = inicio
        fim_proj[n] = _business_day_offset(inicio, non_working, dur_restante)
        confianca[n] = "baixa" if status == "Bloqueada" else "média"

    return {
        n: {"inicio_proj": inicio_proj[n], "fim_proj": fim_proj[n], "confianca": confianca[n]}
        for n in inicio_proj
    }


def _bloqueios_no_caminho(atividade_id, deps_por_sucessora, by_id, visitados=None):
    """Lista (nome, codigo_wbs) de toda atividade BLOQUEADA que é predecessora, direta ou
    indireta, de `atividade_id` — para avisar quando a atividade master depende de algo
    travado, o sinal de risco mais concreto que existe num cronograma."""
    if visitados is None:
        visitados = set()
    achados = []
    for pred_id in deps_por_sucessora.get(atividade_id, []):
        if pred_id in visitados:
            continue
        visitados.add(pred_id)
        pred = by_id.get(pred_id)
        if not pred:
            continue
        if pred["status"] == "Bloqueada":
            achados.append({"codigo_wbs": pred.get("codigo_wbs"), "nome": pred["nome"]})
        achados.extend(_bloqueios_no_caminho(pred_id, deps_por_sucessora, by_id, visitados))
    return achados


def _migracao_de_dados(projeto_id):
    """Quadro comparativo de Migração de Dados: para cada item (tabela do
    legado), compara o ÚLTIMO ciclo de execução registrado com o
    imediatamente anterior, e calcula o % de evolução (positivo) ou
    involução (negativo) — tudo em Python, determinístico, igual ao resto
    deste módulo. Um item com um único ciclo (ainda comum
    nesta fase do projeto) aparece com "ciclo_anterior": None e
    "evolucao_percentual": None — não dá pra comparar o que não existe. Cada
    ciclo (em "ultimo_ciclo"/"ciclo_anterior") também carrega "rejeitado" e
    "percentual_rejeicao" (coluna gerada pelo banco), usados na tabela para
    mostrar a taxa de rejeição do último ciclo por item."""
    linhas = db.fetch_all(f"""
        SELECT im.id AS item_id, im.nome_tabela_legado, im.nome_tabela_destino,
               im.qtd_registros_estimada, im.status,
               c.numero_ciclo, c.data_execucao, c.qtd_registros_extraidos,
               c.qtd_registros_carregados, c.qtd_rejeicoes, c.percentual_rejeicao
        FROM itens_migracao im
        JOIN ciclos_migracao c ON c.item_migracao_id = im.id
        WHERE im.projeto_id = {db.q(projeto_id)}
        ORDER BY im.nome_tabela_legado, c.numero_ciclo DESC
    """)

    # 138ª rodada — mantém até 5 ciclos por item (não só os 2 últimos): os 2
    # primeiros continuam alimentando "ultimo_ciclo"/"ciclo_anterior" (tabela
    # comparativa, sem mudança), e a lista completa (até 5) alimenta o gráfico
    # de evolução por item embutido no PDF (ver app/relatorio_graficos.py e
    # app/dashboard_pdf.py) — mesmos "últimos 5 ciclos" que a Visão Executiva
    # já mostra (131ª/136ª rodadas).
    CICLOS_PARA_GRAFICO = 5
    por_item = {}
    ordem_itens = []
    for l in linhas:
        item_id = l["item_id"]
        if item_id not in por_item:
            por_item[item_id] = {
                "tabela_legado": l["nome_tabela_legado"], "tabela_destino": l["nome_tabela_destino"],
                "meta": l.get("qtd_registros_estimada"), "status": l["status"], "ciclos": [],
            }
            ordem_itens.append(item_id)
        # já vem ORDER BY numero_ciclo DESC — os 2 primeiros de cada item são o
        # último ciclo e o imediatamente anterior
        if len(por_item[item_id]["ciclos"]) < CICLOS_PARA_GRAFICO:
            por_item[item_id]["ciclos"].append({
                "numero": l["numero_ciclo"], "data": l["data_execucao"],
                "extraido": l.get("qtd_registros_extraidos") or 0,
                "carregado": l["qtd_registros_carregados"] or 0,
                # 51ª rodada — % de rejeição do ciclo, já calculado pelo banco (coluna
                # gerada ciclos_migracao.percentual_rejeicao) — só passa adiante, não recalcula.
                "rejeitado": l["qtd_rejeicoes"] or 0,
                "percentual_rejeicao": l.get("percentual_rejeicao"),
            })

    itens = []
    total_ultimo_geral = 0
    total_ultimo_comparavel, total_anterior_comparavel, itens_com_2_ciclos = 0, 0, 0
    for item_id in ordem_itens:
        it = por_item[item_id]
        ciclos = it["ciclos"]
        ultimo = ciclos[0] if ciclos else None
        anterior = ciclos[1] if len(ciclos) > 1 else None

        evolucao_percentual = None
        evolucao_observacao = None
        if ultimo:
            total_ultimo_geral += ultimo["carregado"]
        if ultimo and anterior:
            carregado_ultimo, carregado_anterior = ultimo["carregado"], anterior["carregado"]
            if carregado_anterior > 0:
                evolucao_percentual = round(100 * (carregado_ultimo - carregado_anterior) / carregado_anterior, 2)
            elif carregado_ultimo > 0:
                evolucao_observacao = "carga iniciada neste ciclo (0 no ciclo anterior)"
            else:
                evolucao_percentual = 0.0
            total_ultimo_comparavel += carregado_ultimo
            total_anterior_comparavel += carregado_anterior
            itens_com_2_ciclos += 1
        elif ultimo:
            evolucao_observacao = "sem ciclo anterior para comparação (só 1 ciclo registrado)"

        itens.append({
            # 139ª rodada — "_item_id": usado só pelo PDF do Dashboard (app/dashboard_pdf.py)
            # pra filtrar quais itens o usuário escolheu ter gráfico no documento (modal "até
            # 5 tabelas"); nome com "_" na frente de propósito (mesmo padrão já usado em
            # "_por_tiporubr_grafico" na Folha de Pagamento, abaixo).
            "_item_id": item_id,
            "tabela_legado": it["tabela_legado"], "tabela_destino": it["tabela_destino"],
            "meta": it["meta"], "status": it["status"],
            "ultimo_ciclo": ultimo, "ciclo_anterior": anterior,
            # 138ª rodada — ordem cronológica (mais antigo -> mais recente), só para o
            # gráfico embutido no PDF.
            "ciclos_recentes": list(reversed(ciclos)),
            "evolucao_percentual": evolucao_percentual, "evolucao_observacao": evolucao_observacao,
        })

    evolucao_percentual_global = None
    if itens_com_2_ciclos and total_anterior_comparavel > 0:
        evolucao_percentual_global = round(
            100 * (total_ultimo_comparavel - total_anterior_comparavel) / total_anterior_comparavel, 2
        )

    return {
        "itens": itens,
        "resumo": {
            "total_itens": len(itens),
            "itens_com_ciclo_anterior_para_comparar": itens_com_2_ciclos,
            "total_carregado_ultimo_ciclo": total_ultimo_geral,
            "total_carregado_ciclo_anterior_itens_comparaveis": total_anterior_comparavel if itens_com_2_ciclos else None,
            "evolucao_percentual_global": evolucao_percentual_global,
        },
    }


# 138ª rodada — pedido do usuário (verbatim): "o relatório gerencial contempla
# as últimas novidades que incluímos no projeto, como a comparação da folha?"
# — não contemplava: "folha_de_pagamento" ficava fixo num placeholder de
# "ainda sem dados estruturados" escrito antes de existirem o funil de
# Rubricas e a Comparação Folha × Ergon (118ª rodada em diante). Substitui
# por dados reais, no mesmo espírito do resto do módulo (tudo pré-calculado
# em Python).
#
# Só contagens agregadas de LINHAS COMPARADAS (quantas rubricas bateram/não
# bateram entre o legado e o Ergon, por status/situação/tipo) saem daqui —
# nenhum dado de servidor/folha real do órgão — mesma categoria de dado "de processo de implantação" que
# migração de dados já manda (contagens de registros migrados, não os
# registros em si).
def _comparacao_folha(projeto_id):
    rubricas_rows = db.fetch_all(f"""
        SELECT status, count(*) AS total FROM rubricas
        WHERE projeto_id = {db.q(projeto_id)} AND status <> 'Excluída'
        GROUP BY status
    """)
    por_status = {r["status"]: r["total"] for r in rubricas_rows}
    ordem_status = ["Em levantamento", "Enviada à Techne", "Liberada para testes", "Em homologação", "Homologada"]
    rubricas_funil = {
        "total_levantadas": sum(por_status.values()),
        "por_status": [{"status": s, "total": por_status.get(s, 0)} for s in ordem_status],
    }

    comp = comparacao_folha.resumo_por_competencia(projeto_id, limite=5)
    competencias = comp["competencias"]
    if not competencias:
        return {
            "detalhamento_disponivel": rubricas_funil["total_levantadas"] > 0,
            "rubricas_funil": rubricas_funil,
            "comparacao_disponivel": False,
            "observacao": "Nenhuma competência de Comparação Folha × Ergon importada ainda.",
        }

    # Tabela "por Situação" já pivotada (uma linha por situação, uma coluna por
    # competência) — mesmo critério de frontend/index.html:_vexTabelaPorSituacao:
    # "Não Divergente" sempre primeiro; mais de 6 outras situações viram uma
    # linha "Outras situações" agregada.
    mapa_sit, total_por_sit = {}, {}
    for l in comp["por_situacao"]:
        sit = l["situacao"]
        mapa_sit.setdefault(sit, {})[l["mesano"]] = int(l["total"] or 0)
        total_por_sit[sit] = total_por_sit.get(sit, 0) + int(l["total"] or 0)
    categorias = sorted(mapa_sit.keys(), key=lambda s: -total_por_sit[s])
    if "Não Divergente" in categorias:
        categorias.remove("Não Divergente")
        categorias.insert(0, "Não Divergente")
    LIMITE = 6
    linhas_show, resto = categorias[:LIMITE], categorias[LIMITE:]
    if resto:
        outras = {m: sum(mapa_sit[c].get(m, 0) for c in resto) for m in competencias}
        mapa_sit["Outras situações"] = outras
        linhas_show.append("Outras situações")
    total_por_mes = {m: sum(mapa_sit[c].get(m, 0) for c in linhas_show) for m in competencias}

    tabela_por_situacao = []
    for cat in linhas_show:
        linha = {"situacao": cat, "por_competencia": []}
        for m in competencias:
            v = mapa_sit[cat].get(m, 0)
            tm = total_por_mes.get(m, 0)
            linha["por_competencia"].append({
                "competencia": m, "total": v, "percentual_do_mes": round(100 * v / tm) if tm else 0,
            })
        tabela_por_situacao.append(linha)

    # Tabela "por Tipo de Rubrica" (Vantagem/Desconto) — % convergente por
    # competência (mesmo critério de _vexTabelaPorTipoRubrica).
    mapa_tipo = {}
    for l in comp["por_tiporubr"]:
        tipo = l["tiporubr"] or "(sem tipo)"
        total_linhas = int(l.get("total_linhas") or 0)
        convergente = int(l.get("total_sem_divergencia") or 0)
        mapa_tipo.setdefault(tipo, {})[l["mesano"]] = {
            "total_linhas": total_linhas,
            "percentual_convergente": round(100 * convergente / total_linhas) if total_linhas else None,
        }
    ordem_pref = ["VANTAGEM", "DESCONTO"]
    tipos = sorted(mapa_tipo.keys(), key=lambda t: (ordem_pref.index(t.upper()) if t.upper() in ordem_pref else 99, t))
    tabela_por_tipo = []
    for t in tipos:
        linha = {"tipo": t, "por_competencia": []}
        for m in competencias:
            c = mapa_tipo[t].get(m)
            linha["por_competencia"].append({
                "competencia": m,
                "total_linhas": c["total_linhas"] if c else 0,
                "percentual_convergente": c["percentual_convergente"] if c else None,
            })
        tabela_por_tipo.append(linha)

    return {
        "detalhamento_disponivel": True,
        "rubricas_funil": rubricas_funil,
        "comparacao_disponivel": True,
        "competencias": competencias,
        "comparacao_por_situacao": tabela_por_situacao,
        "comparacao_por_tipo_rubrica": tabela_por_tipo,
        # Campos com "_" na frente: só para os GRÁFICOS do PDF do Dashboard
        # (ver app/dashboard_pdf.py/app/relatorio_graficos.py).
        "_por_tiporubr_grafico": comp["por_tiporubr"],
    }


def coletar_dados_projeto(projeto_id):
    """Monta o retrato completo de dados que embasa os cards e o PDF do
    Dashboard — tudo calculado em Python a partir do banco."""
    projeto = db.fetch_one(f"SELECT * FROM projetos WHERE id = {db.q(projeto_id)}")
    if not projeto:
        raise RelatorioExecutivoError("Projeto não encontrado.")
    horas_dia_util = float(projeto.get("horas_dia_util") or 8.0)

    atividades = db.fetch_all(f"""
        SELECT a.*, f.nome AS frente_nome,
               (SELECT string_agg(r.nome, ', ' ORDER BY r.nome)
                FROM atividade_recurso ar JOIN recursos r ON r.id = ar.recurso_id
                WHERE ar.atividade_id = a.id) AS responsaveis_nomes,
               -- 178ª rodada (migração 038): pai = derivado das filhas (atrasado se
               -- alguma folha descendente estiver; dias = maior atraso entre elas).
               atividade_tem_filhas(a.id) AS tem_filhas,
               atividade_atrasada(a.id) AS atrasada,
               atividade_dias_atraso(a.id) AS dias_atraso
        FROM atividades a
        -- LEFT JOIN (migração 026) — frente_trabalho_id pode ser NULL agora; um INNER
        -- JOIN excluiria essas atividades do Relatório Executivo sem nenhum aviso.
        LEFT JOIN frentes_trabalho f ON f.id = a.frente_trabalho_id
        WHERE a.projeto_id = {db.q(projeto_id)}
    """)
    by_id = {a["id"]: a for a in atividades}
    # 178ª rodada — pedido do usuário: "as atividades pais não devem ser computadas
    # somadas às suas atividades filhas". Todas as contagens (KPIs, atrasadas, resumo
    # por frente) usam só as FOLHAS; o pai continua em `atividades`/`by_id` (Atividades
    # master, projeção de datas), mas o status/atraso dele já vem derivado das filhas.
    folhas = [a for a in atividades if not a.get("tem_filhas")]
    total = len(folhas)

    excecoes = db.fetch_all(f"SELECT data FROM calendario_util WHERE projeto_id = {db.q(projeto_id)} AND util = FALSE")
    non_working = {_parse_data(e["data"]) for e in excecoes}

    hoje = date.today()

    # ---------------- KPIs gerais ----------------
    concluidas = sum(1 for a in folhas if a["status"] in STATUS_FAMILIA_CONCLUIDA)
    em_andamento = sum(1 for a in folhas if a["status"] == "Em andamento")
    bloqueadas = sum(1 for a in folhas if a["status"] == "Bloqueada")
    canceladas = sum(1 for a in folhas if a["status"] == "Cancelada")
    atrasadas_todas = sorted(
        [a for a in folhas if a["atrasada"]], key=lambda a: -(a["dias_atraso"] or 0)
    )
    criticas = sum(1 for a in folhas if a.get("cpm_critica"))

    kpis = {
        "total_atividades": total,
        "concluidas": concluidas,
        "percentual_concluido_geral": round(100 * concluidas / total, 1) if total else 0,
        "em_andamento": em_andamento,
        "bloqueadas": bloqueadas,
        "canceladas": canceladas,
        "atrasadas": len(atrasadas_todas),
        "no_caminho_critico_do_plano": criticas,
    }

    atrasadas_amostra = [
        {
            "codigo_wbs": a.get("codigo_wbs"), "nome": a["nome"], "frente": a["frente_nome"] or "Sem frente de trabalho",
            "status": a["status"], "fim_previsto": a.get("dtfim_prev"), "dias_atraso": a["dias_atraso"],
            "responsaveis": a.get("responsaveis_nomes"),
        }
        for a in atrasadas_todas[:LIMITE_ATRASADAS_AMOSTRA]
    ]

    # ---------------- resumo por frente ----------------
    # atividades sem Frente de trabalho (migração 026 — a importação de cronograma
    # pode deixar em branco quando não identifica com confiança um cadastro já
    # existente) entram num grupo próprio, em vez de quebrar o sorted() abaixo
    # (comparar None com str dá erro) ou desaparecer silenciosamente do resumo.
    por_frente = {}
    for a in folhas:
        f = por_frente.setdefault(a["frente_nome"] or "Sem frente de trabalho",
                                   {"total": 0, "concluidas": 0, "em_andamento": 0, "atrasadas": 0})
        f["total"] += 1
        if a["status"] in STATUS_FAMILIA_CONCLUIDA:
            f["concluidas"] += 1
        if a["status"] == "Em andamento":
            f["em_andamento"] += 1
        if a["atrasada"]:
            f["atrasadas"] += 1
    resumo_frentes = [
        {"frente": nome, "total": v["total"], "concluidas": v["concluidas"],
         "em_andamento": v["em_andamento"], "atrasadas": v["atrasadas"],
         "percentual_concluido": round(100 * v["concluidas"] / v["total"], 1) if v["total"] else 0}
        for nome, v in sorted(por_frente.items())
    ]

    # ---------------- bloqueios ativos ----------------
    bloqueios_ativos = [
        {"codigo_wbs": a.get("codigo_wbs"), "nome": a["nome"], "frente": a["frente_nome"] or "Sem frente de trabalho"}
        for a in atividades if a["status"] == "Bloqueada"
    ]

    # ---------------- marcos ----------------
    marcos = db.fetch_all(f"SELECT * FROM marcos WHERE projeto_id = {db.q(projeto_id)}")
    marcos_atrasados = sorted(
        [m for m in marcos if not m.get("data_real") and _parse_data(m["data_prevista"]) and _parse_data(m["data_prevista"]) < hoje],
        key=lambda m: m["data_prevista"],
    )
    marcos_proximos = sorted(
        [m for m in marcos if not m.get("data_real") and _parse_data(m["data_prevista"]) and _parse_data(m["data_prevista"]) >= hoje],
        key=lambda m: m["data_prevista"],
    )[:8]

    # ---------------- riscos abertos ----------------
    riscos = db.fetch_all(
        f"SELECT descricao, categoria, probabilidade, impacto, status FROM riscos "
        f"WHERE projeto_id = {db.q(projeto_id)} AND status != 'Encerrado' ORDER BY "
        f"CASE probabilidade WHEN 'Alto' THEN 0 WHEN 'Médio' THEN 1 ELSE 2 END, "
        f"CASE impacto WHEN 'Alto' THEN 0 WHEN 'Médio' THEN 1 ELSE 2 END"
    )

    # ---------------- atividades master: projeção ----------------
    projecao = _projetar_datas(projeto_id, horas_dia_util, non_working)
    deps_raw = db.fetch_all(
        "SELECT ad.atividade_id, ad.predecessora_id FROM atividade_dependencia ad "
        f"JOIN atividades a ON a.id = ad.atividade_id AND a.projeto_id = {db.q(projeto_id)}"
    )
    deps_por_sucessora = {}
    for d in deps_raw:
        deps_por_sucessora.setdefault(d["atividade_id"], []).append(d["predecessora_id"])

    atividades_master = []
    for a in atividades:
        if not a.get("eh_atividade_master"):
            continue
        proj = projecao.get(a["id"])
        dtfim_prev = _parse_data(a.get("dtfim_prev"))
        item = {
            "codigo_wbs": a.get("codigo_wbs"), "nome": a["nome"], "frente": a["frente_nome"] or "Sem frente de trabalho",
            "status": a["status"], "percentual_concluido": a.get("percentual_concluido"),
            "responsaveis": a.get("responsaveis_nomes"),
            "fim_previsto_no_plano": a.get("dtfim_prev"),
            "no_caminho_critico_do_plano": bool(a.get("cpm_critica")),
        }
        if proj and proj["fim_proj"]:
            item["fim_projetado"] = proj["fim_proj"].isoformat()
            item["confianca_da_previsao"] = proj["confianca"]
            if dtfim_prev:
                item["atraso_projetado_dias_uteis"] = dias_uteis_entre(dtfim_prev, proj["fim_proj"], non_working)
        else:
            item["fim_projetado"] = None
            item["confianca_da_previsao"] = "indeterminada"
        bloqueios = _bloqueios_no_caminho(a["id"], deps_por_sucessora, by_id)
        if bloqueios:
            item["bloqueada_por"] = bloqueios
        atividades_master.append(item)

    return {
        "projeto": {
            "nome": projeto.get("nome"), "sigla": projeto.get("sigla"), "cliente": projeto.get("cliente"),
            "data_inicio": projeto.get("data_inicio"), "data_fim_prevista": projeto.get("data_fim_prevista"),
            "prazo_total_meses": projeto.get("prazo_total_meses"),
        },
        "gerado_em": hoje.isoformat(),
        "kpis": kpis,
        "atividades_atrasadas_amostra": atrasadas_amostra,
        "atividades_atrasadas_total": len(atrasadas_todas),
        "resumo_por_frente": resumo_frentes,
        "bloqueios_ativos": bloqueios_ativos,
        "marcos_atrasados": [{"nome": m["nome"], "data_prevista": m["data_prevista"]} for m in marcos_atrasados],
        "marcos_proximos": [{"nome": m["nome"], "data_prevista": m["data_prevista"]} for m in marcos_proximos],
        "riscos_abertos": riscos,
        "atividades_master": atividades_master,
        # 57ª/58ª rodada (migração 031) — atividades com data_execucao_fixada=true cuja
        # data prevista já não respeita o que uma predecessora direta exige hoje (ver
        # app/cronograma_anomalias.py). Reaproveita o mesmo detector do card do
        # Dashboard, por isso passa a própria STATUS_FAMILIA_CONCLUIDA deste módulo
        # (duplicada de main.py de propósito — ver comentário no topo do arquivo).
        "anomalias_data_fixada": cronograma_anomalias.detectar(projeto_id, STATUS_FAMILIA_CONCLUIDA),
        # 50ª rodada — dois temas novos:
        "migracao_de_dados": _migracao_de_dados(projeto_id),
        # 138ª rodada — antes era um placeholder fixo de "ainda sem dados"; agora reflete
        # o funil de Rubricas + a Comparação Folha × Ergon reais (ver _comparacao_folha()).
        "folha_de_pagamento": _comparacao_folha(projeto_id),
    }
