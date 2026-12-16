"""
Rota para a folha definitiva — previsão de conclusão da atividade-alvo (por
padrão o WBS 11.05, "Processamento da Folha Definitiva") a partir dos seus
PORTÕES (pré-requisitos), com a lista do que está travando cada um.

Pedido do usuário (verbatim):
  "Analise uma forma do nosso sistema 'prever' a real data de conclusão com
   base nas demais atividades, deveria ser pelo caminho crítico. Há
   pré-requisitos para essa conclusão: Folha 100% programada e homologada;
   Todas as integrações homologadas; Todas as customizações homologadas;
   Pelo menos 1 paralelo realizado. O que vc sugere para que possamos ter uma
   consulta dos 'gargalos' que impedem o atendimento dessa atividade"

Duas camadas, calculadas aqui e exibidas na aba Cronograma › Rota da Folha
Definitiva:

1. Previsão pelo cronograma (rede de dependências). Cada atividade em aberto é
   projetada A PARTIR DE HOJE com o mesmo motor da reprojeção do Relatório
   Executivo (relatorio_executivo._projetar_datas: concluída = data real; em
   andamento = extrapola o ritmo; não iniciada = depois das predecessoras).
   O fechamento de um portão é o maior Fim projetado entre as suas atividades.
   Como o cronograma importado não liga os portões à atividade-alvo, este
   módulo cria LIGAÇÕES VIRTUAIS "folhas do portão -> marco de corte" (por
   padrão o Go Live, 11.01: os portões precisam estar fechados antes dele) e
   avisa disso na tela, em vez de fingir que a rede está completa.
   A folga de cada atividade é a folga total contra o prazo do marco de corte
   (passada de trás pra frente, CPM clássico), em dias úteis.

2. Previsão pelo ritmo real (Monte Carlo de vazão). Para cada portão, conta
   quantas atividades foram concluídas por semana nas últimas N semanas e
   sorteia semanas desse histórico até zerar o que falta. Repetido milhares de
   vezes, dá uma FAIXA: otimista (P15), provável (P50), pessimista (P85) —
   método de previsão por vazão usado em gestão ágil, que não depende da
   estimativa de duração de cada tarefa. A data da atividade-alvo em cada
   rodada é o plano dela deslocado pelo atraso do portão mais tardio.

Atividade "pai" (tem filhas por atividade_pai_id OU por código WBS, porque o
cronograma importado do MS Project só tem a hierarquia no codigo_wbs) não
conta: só folhas, como no resto do sistema (migração 038).
"""
import json
import random
from datetime import date, timedelta

import networkx as nx

from . import db
from .cpm import _dur_dias, _business_day_offset, dias_uteis_entre
from .relatorio_executivo import STATUS_FAMILIA_CONCLUIDA, _parse_data

CONFIG_PADRAO = {
    "alvo_wbs": "11.05",
    "marco_corte_wbs": "11.01",
    "folga_alerta_dias": 10,
    "janela_ritmo_semanas": 12,
    "portoes": [
        {"chave": "folha", "nome": "Folha 100% programada e homologada",
         "prefixos": ["8"], "usa_ritmo": True},
        {"chave": "integracoes", "nome": "Todas as integrações homologadas",
         "prefixos": ["6"], "usa_ritmo": True},
        {"chave": "customizacoes", "nome": "Todas as customizações homologadas",
         "prefixos": ["5.4.01", "5.5", "5.6", "5.7", "5.8", "5.9", "5.10", "5.11"], "usa_ritmo": True},
        {"chave": "paralelo", "nome": "Pelo menos 1 paralelo realizado",
         "prefixos": ["10.04.01", "10.04.02", "10.04.03", "10.04.04", "10.04.05"], "usa_ritmo": False},
    ],
}

SIMULACOES = 4000
PERCENTIS = {"otimista": 0.15, "provavel": 0.50, "pessimista": 0.85}
# teto da simulação: além disso o portão é tratado como "sem previsão" (ritmo
# baixo demais pra projetar algo honesto)
MAX_SEMANAS_SIMULADAS = 260


class RotaFolhaError(Exception):
    pass


# --------------------------------------------------------------- configuração
def carregar_config(projeto_id):
    """Config salva do projeto (tabela rota_folha_config, migração 055) ou a
    padrão. Se a migração ainda não foi aplicada, segue com a padrão."""
    try:
        row = db.fetch_one(f"SELECT config FROM rota_folha_config WHERE projeto_id = {db.q(projeto_id)}")
    except db.DbError:
        row = None
    cfg = json.loads(json.dumps(CONFIG_PADRAO))
    if row and row.get("config"):
        salvo = row["config"] if isinstance(row["config"], dict) else json.loads(row["config"])
        cfg.update({k: v for k, v in salvo.items() if k in CONFIG_PADRAO})
    return cfg


def validar_config(cfg):
    if not isinstance(cfg, dict):
        raise RotaFolhaError("Configuração inválida.")
    limpo = {}
    for k in ("alvo_wbs", "marco_corte_wbs"):
        v = (cfg.get(k) or "").strip()
        if k == "alvo_wbs" and not v:
            raise RotaFolhaError("Informe o código WBS da atividade-alvo.")
        limpo[k] = v
    for k, lo, hi in (("folga_alerta_dias", 0, 120), ("janela_ritmo_semanas", 4, 52)):
        try:
            limpo[k] = max(lo, min(hi, int(cfg.get(k, CONFIG_PADRAO[k]))))
        except (TypeError, ValueError):
            raise RotaFolhaError(f"Valor inválido para {k}.")
    portoes = cfg.get("portoes") or []
    if not portoes:
        raise RotaFolhaError("Informe ao menos um portão.")
    chaves = set()
    limpo["portoes"] = []
    for i, p in enumerate(portoes):
        nome = (p.get("nome") or "").strip()
        prefixos = [s.strip() for s in (p.get("prefixos") or []) if s and s.strip()]
        if not nome or not prefixos:
            raise RotaFolhaError(f"Portão {i + 1}: informe nome e ao menos um prefixo WBS.")
        chave = (p.get("chave") or f"portao{i + 1}").strip()
        if chave in chaves:
            chave = f"{chave}_{i + 1}"
        chaves.add(chave)
        limpo["portoes"].append({"chave": chave, "nome": nome, "prefixos": prefixos,
                                 "usa_ritmo": bool(p.get("usa_ritmo", True))})
    return limpo


def salvar_config(projeto_id, cfg):
    cfg = validar_config(cfg)
    db.execute(
        "INSERT INTO rota_folha_config (projeto_id, config, atualizado_em) "
        f"VALUES ({db.q(projeto_id)}, {db.q(json.dumps(cfg, ensure_ascii=False))}::jsonb, now()) "
        "ON CONFLICT (projeto_id) DO UPDATE SET config = EXCLUDED.config, atualizado_em = now();"
    )
    return cfg


# ------------------------------------------------------------------- apoio
def _norm_wbs(w):
    # o cronograma importado tem códigos como "5.10,04" — vírgula vale como ponto
    return (w or "").strip().replace(",", ".")


def _casa_prefixo(wbs, prefixo):
    p = _norm_wbs(prefixo).rstrip(".")
    return bool(wbs) and (wbs == p or wbs.startswith(p + "."))


def _concluida(a):
    return a["status"] in STATUS_FAMILIA_CONCLUIDA or (a.get("percentual_concluido") or 0) >= 100


def _atraso_proprio(a, hoje):
    """Mesma regra de atividade_atrasada_propria/atividade_dias_atraso_propria
    (migração 038), em Python. Retorna dias de atraso (>0) ou 0."""
    if a["status"] in STATUS_FAMILIA_CONCLUIDA or a["status"] == "Cancelada":
        return 0
    ini, fim = _parse_data(a.get("dtini_prev")), _parse_data(a.get("dtfim_prev"))
    if a["status"] == "Não iniciada" and ini and ini < hoje and (fim is None or fim >= hoje):
        return (hoje - ini).days
    if fim and fim < hoje:
        return (hoje - fim).days
    return 0


def _offset_dias_uteis(base, non_working, n):
    """Como _business_day_offset, mas aceita n negativo (volta no calendário)."""
    if n >= 0:
        return _business_day_offset(base, non_working, n)
    d, contados = base, 0
    while contados < -n:
        d -= timedelta(days=1)
        if d.weekday() < 5 and d not in non_working:
            contados += 1
    return d


def _quebrar_ciclos(g):
    """Remove uma aresta de cada ciclo até o grafo ficar acíclico. Devolve as
    arestas removidas, pra tela avisar — um ciclo não pode travar o painel."""
    removidas = []
    while True:
        try:
            ciclo = nx.find_cycle(g)
        except nx.NetworkXNoCycle:
            return removidas
        u, v = ciclo[-1][0], ciclo[-1][1]
        g.remove_edge(u, v)
        removidas.append((u, v))


def _proxima_janela_mensal(planejada, projetada):
    """Folha é mensal: se a data projetada passa da planejada, a próxima
    oportunidade real é o mesmo dia do(s) mês(es) seguinte(s)."""
    if not planejada or not projetada or projetada <= planejada:
        return None
    ano, mes = planejada.year, planejada.month
    while True:
        mes += 1
        if mes > 12:
            ano, mes = ano + 1, 1
        dia = min(planejada.day, 28)
        candidata = date(ano, mes, dia)
        if candidata >= projetada:
            return candidata


def _rede_de_folhas(atividades, folhas_ids, deps, horas_dia_util):
    """Grafo só de FOLHAS, com as dependências dos pais herdadas pelas filhas.

    No MS Project é comum ligar um resumo (pai) a outra atividade. Aqui:
      - predecessora é um pai  -> FS/FF valem a partir de TODAS as folhas dele
        (o pai só termina quando a última termina); SS/SF a partir das folhas
        que iniciam o pai (sem predecessora dentro dele).
      - sucessora é um pai     -> FS/SS valem para as folhas que iniciam o pai;
        FF/SF para todas as folhas dele.
    Devolve (grafo, {id_do_pai: set(ids das folhas)})."""
    by_id = {a["id"]: a for a in atividades}
    filhos = {}
    for a in atividades:
        if a.get("atividade_pai_id") in by_id:
            filhos.setdefault(a["atividade_pai_id"], set()).add(a["id"])
    # hierarquia pelo código WBS (o cronograma importado só tem essa)
    por_wbs = {a["_wbs"]: a["id"] for a in atividades if a["_wbs"]}
    for a in atividades:
        w = a["_wbs"]
        if w and "." in w:
            pai_wbs = w.rsplit(".", 1)[0]
            if pai_wbs in por_wbs and por_wbs[pai_wbs] != a["id"]:
                filhos.setdefault(por_wbs[pai_wbs], set()).add(a["id"])

    folhas_de = {}

    def folhas(n, visit=None):
        if n in folhas_de:
            return folhas_de[n]
        visit = visit or set()
        if n in visit:
            return set()
        visit.add(n)
        if n in folhas_ids or n not in filhos:
            res = {n}
        else:
            res = set()
            for c in filhos[n]:
                res |= folhas(c, visit)
        folhas_de[n] = res
        return res

    for n in by_id:
        folhas(n)

    deps_folhas = [(d["predecessora_id"], d["atividade_id"]) for d in deps
                   if d["predecessora_id"] in folhas_ids and d["atividade_id"] in folhas_ids]
    preds_internas = {}
    for p, s in deps_folhas:
        preds_internas.setdefault(s, set()).add(p)

    def iniciais(n):
        fs = folhas_de.get(n, {n})
        ini = {f for f in fs if not (preds_internas.get(f, set()) & fs)}
        return ini or fs

    g = nx.DiGraph()
    g.add_nodes_from(folhas_ids)
    for d in deps:
        p, s = d["predecessora_id"], d["atividade_id"]
        if p not in by_id or s not in by_id:
            continue
        # ligação entre uma atividade e o próprio pai/avô (ou filha) não é
        # dependência de verdade (MS Project nem aceita) e viraria ciclo na herança
        wp, ws = by_id[p]["_wbs"], by_id[s]["_wbs"]
        if wp and ws and (wp.startswith(ws + ".") or ws.startswith(wp + ".")):
            continue
        tipo = d.get("tipo") or "FS"
        lag = _dur_dias(d["lag_horas"], horas_dia_util) if d.get("lag_horas") else 0
        origens = folhas_de[p] if tipo in ("FS", "FF") else iniciais(p)
        destinos = iniciais(s) if tipo in ("FS", "SS") else folhas_de[s]
        for o in origens:
            for t in destinos:
                if o != t and o in folhas_ids and t in folhas_ids:
                    g.add_edge(o, t, tipo=tipo, lag=lag)
    return g, folhas_de


def _projetar_folhas(by_id, g, horas_dia_util, non_working, hoje):
    """Mesmas regras de relatorio_executivo._projetar_datas, mas sobre o grafo
    de folhas (com herança dos pais). Concluída = data real; em andamento com %
    = extrapola o ritmo; data fixada = plano; senão começa depois das
    predecessoras (ou hoje, se o início previsto já passou)."""
    import math
    inicio, fim = {}, {}
    for n in nx.topological_sort(g):
        a = by_id[n]
        status, pct = a["status"], a.get("percentual_concluido") or 0
        ini_r, fim_r = _parse_data(a.get("dtini_real")), _parse_data(a.get("dtfim_real"))
        ini_p, fim_p = _parse_data(a.get("dtini_prev")), _parse_data(a.get("dtfim_prev"))
        dur = _dur_dias(a.get("prazo_horas"), horas_dia_util)
        if status in STATUS_FAMILIA_CONCLUIDA or pct >= 100:
            f = fim_r or fim_p or hoje
            inicio[n], fim[n] = ini_r or ini_p or f, f
            continue
        if status == "Em andamento" and pct > 0 and ini_r:
            ritmo = pct / max(1, dias_uteis_entre(ini_r, hoje, non_working))
            if ritmo > 0:
                inicio[n] = ini_r
                fim[n] = max(_business_day_offset(ini_r, non_working, math.ceil(100 / ritmo)), hoje)
                continue
        if a.get("data_execucao_fixada") and ini_p and fim_p:
            inicio[n], fim[n] = ini_r or ini_p, fim_p
            continue
        cands = []
        for pred, _, e in g.in_edges(n, data=True):
            if pred not in fim:
                continue
            tipo, lag = e["tipo"], e["lag"]
            if tipo == "SS":
                cands.append(_business_day_offset(inicio[pred], non_working, lag))
            elif tipo == "FF":
                cands.append(fim[pred] + timedelta(days=lag) - timedelta(days=dur))
            elif tipo == "SF":
                cands.append(inicio[pred] + timedelta(days=lag) - timedelta(days=dur))
            else:
                cands.append(_business_day_offset(fim[pred], non_working, lag))
        if not ini_r and ini_p and ini_p <= hoje and status in ("Não iniciada", "Bloqueada"):
            cands.append(hoje)
        base = ini_r or ini_p or hoje
        ini = _business_day_offset(max(cands) if cands else base, non_working, 0)
        restante = dur if not (status == "Em andamento" and pct > 0) else max(1, round(dur * (100 - pct) / 100))
        inicio[n], fim[n] = ini, _business_day_offset(ini, non_working, restante)
    return {n: {"inicio_proj": inicio[n], "fim_proj": fim[n]} for n in fim}


# ---------------------------------------------------------------- cálculo
def calcular(projeto_id, hoje=None):
    hoje = hoje or date.today()
    projeto = db.fetch_one(f"SELECT * FROM projetos WHERE id = {db.q(projeto_id)}")
    if not projeto:
        raise RotaFolhaError("Projeto não encontrado.")
    cfg = carregar_config(projeto_id)
    horas_dia_util = float(projeto.get("horas_dia_util") or 8.0)
    excecoes = db.fetch_all(
        f"SELECT data FROM calendario_util WHERE projeto_id = {db.q(projeto_id)} AND util = FALSE")
    non_working = {_parse_data(e["data"]) for e in excecoes}

    atividades = db.fetch_all(f"""
        SELECT a.id, a.codigo_wbs, a.nome, a.status, a.percentual_concluido, a.prazo_horas,
               a.dtini_prev, a.dtfim_prev, a.dtini_real, a.dtfim_real, a.atividade_pai_id,
               a.atualizado_em, a.data_execucao_fixada,
               (SELECT string_agg(r.nome, ', ' ORDER BY r.nome)
                  FROM atividade_recurso ar JOIN recursos r ON r.id = ar.recurso_id
                 WHERE ar.atividade_id = a.id) AS responsaveis
          FROM atividades a WHERE a.projeto_id = {db.q(projeto_id)}
    """)
    if not atividades:
        raise RotaFolhaError("Projeto sem atividades no cronograma.")
    by_id = {a["id"]: a for a in atividades}
    for a in atividades:
        a["_wbs"] = _norm_wbs(a.get("codigo_wbs"))
    by_wbs = {}
    for a in atividades:
        if a["_wbs"]:
            by_wbs.setdefault(a["_wbs"], a)

    alvo = by_wbs.get(_norm_wbs(cfg["alvo_wbs"]))
    if not alvo:
        raise RotaFolhaError(f"Atividade-alvo com WBS {cfg['alvo_wbs']} não encontrada no cronograma.")
    corte = by_wbs.get(_norm_wbs(cfg.get("marco_corte_wbs"))) if cfg.get("marco_corte_wbs") else None
    corte = corte or alvo

    # folhas: sem filhas por atividade_pai_id nem por código WBS
    com_filhas = {a["atividade_pai_id"] for a in atividades if a.get("atividade_pai_id")}
    pais_wbs = set()
    for a in atividades:
        partes = a["_wbs"].split(".") if a["_wbs"] else []
        for i in range(1, len(partes)):
            pais_wbs.add(".".join(partes[:i]))

    def eh_folha(a):
        return a["id"] not in com_filhas and a["_wbs"] not in pais_wbs

    folhas_ids = {a["id"] for a in atividades if eh_folha(a)}
    deps = db.fetch_all(
        "SELECT ad.atividade_id, ad.predecessora_id, ad.tipo, ad.lag_horas FROM atividade_dependencia ad "
        f"JOIN atividades a ON a.id = ad.atividade_id AND a.projeto_id = {db.q(projeto_id)}")
    g, folhas_de = _rede_de_folhas(atividades, folhas_ids, deps, horas_dia_util)
    ciclos_removidos = _quebrar_ciclos(g)

    # projeção "a partir de hoje" nas folhas (mesmas regras do Relatório Executivo)
    proj = _projetar_folhas(by_id, g, horas_dia_util, non_working, hoje)

    def fim_proj(a):
        if a["id"] in proj:
            return proj[a["id"]]["fim_proj"]
        fins = [proj[f]["fim_proj"] for f in folhas_de.get(a["id"], ()) if f in proj]
        return max(fins) if fins else (_parse_data(a.get("dtfim_prev")) or hoje)

    # membros de cada portão (folhas não canceladas)
    portoes = []
    usados = set()
    for p in cfg["portoes"]:
        membros = [a for a in atividades
                   if a["status"] != "Cancelada" and eh_folha(a)
                   and any(_casa_prefixo(a["_wbs"], pre) for pre in p["prefixos"])]
        usados.update(m["id"] for m in membros)
        portoes.append({**p, "_membros": membros})

    # nó sintético PRAZO = "início do marco de corte". Recebe as predecessoras
    # reais das folhas do marco (herdadas do pai, se for o caso) e, para cada
    # folha de portão que não chega lá pela rede, uma ligação VIRTUAL.
    PRAZO = "__prazo_portoes__"
    folhas_corte = folhas_de.get(corte["id"]) or {corte["id"]}
    g_virtual = g.copy()
    g_virtual.add_node(PRAZO)
    for c in folhas_corte:
        for pred in list(g.predecessors(c)) if c in g else []:
            if pred not in folhas_corte:
                g_virtual.add_edge(pred, PRAZO, tipo="FS", lag=0)
    ancestrais_reais_corte = nx.ancestors(g_virtual, PRAZO)
    ligacoes_virtuais = 0
    # liga primeiro as folhas "terminais" (sem sucessora); as demais costumam
    # chegar ao prazo através delas, e só as que ainda não chegam ganham ligação
    for so_terminais in (True, False):
        alcancam = nx.ancestors(g_virtual, PRAZO)
        for p in portoes:
            for m in p["_membros"]:
                if m["id"] in folhas_corte or m["id"] in alcancam or g_virtual.has_edge(m["id"], PRAZO):
                    continue
                if so_terminais and any(True for _ in g.successors(m["id"])):
                    continue
                g_virtual.add_edge(m["id"], PRAZO, tipo="FS", lag=0, virtual=True)
                ligacoes_virtuais += 1
    ciclos_removidos += _quebrar_ciclos(g_virtual)
    folhas_alvo = folhas_de.get(alvo["id"]) or {alvo["id"]}
    alvo_sem_pred = not any(list(g.predecessors(f)) for f in folhas_alvo if f in g)

    # prazo: os portões precisam fechar antes do INÍCIO planejado do marco de corte
    corte_ini_plan = _parse_data(corte.get("dtini_prev")) or _parse_data(corte.get("dtfim_prev"))
    alvo_fim_plan = _parse_data(alvo.get("dtfim_prev"))
    if not corte_ini_plan or not alvo_fim_plan:
        raise RotaFolhaError("A atividade-alvo e o marco de corte precisam ter datas previstas.")
    prazo_portoes = _offset_dias_uteis(corte_ini_plan, non_working, -1)

    # passada de trás pra frente (folga total contra o prazo), em dias úteis
    # relativos a hoje
    def idx(d):
        return dias_uteis_entre(hoje, d, non_working)

    dur = {n: _dur_dias(by_id[n].get("prazo_horas"), horas_dia_util) for n in by_id}
    dur[PRAZO] = 0
    ancestrais = nx.ancestors(g_virtual, PRAZO)
    sub = g_virtual.subgraph(ancestrais | {PRAZO})
    LF = {PRAZO: idx(prazo_portoes) + 1}
    LS = {PRAZO: LF[PRAZO]}
    for n in reversed(list(nx.topological_sort(sub))):
        if n == PRAZO:
            continue
        cands = []
        for _, s, e in sub.out_edges(n, data=True):
            if s not in LS:
                continue
            tipo, lag = e.get("tipo", "FS"), e.get("lag", 0)
            if tipo == "SS":
                cands.append(LS[s] - lag + dur[n])
            elif tipo == "FF":
                cands.append(LF[s] - lag)
            elif tipo == "SF":
                cands.append(LF[s] - lag + dur[n])
            else:
                cands.append(LS[s] - lag)
        if cands:
            LF[n] = min(cands)
            LS[n] = LF[n] - dur[n]

    def folga_de(a):
        if _concluida(a) or a["id"] not in LF:
            return None
        return LF[a["id"]] - idx(fim_proj(a))

    # ---------------------------------------------------- camada 1: portões
    sucessoras = {n: set(g.successors(n)) for n in g}
    predecessoras = {n: set(g.predecessors(n)) for n in g}
    resultado_portoes = []
    for p in portoes:
        membros = p["_membros"]
        abertas = [m for m in membros if not _concluida(m)]
        concluidas = len(membros) - len(abertas)
        fechamento = max((fim_proj(m) for m in membros), default=None)
        if abertas:
            fechamento = max(fim_proj(m) for m in abertas)
        folga = dias_uteis_entre(fechamento, prazo_portoes, non_working) if fechamento else None
        bloqueantes = []
        for m in abertas:
            atraso = _atraso_proprio(m, hoje)
            sem_resp = not (m.get("responsaveis") or "").strip()
            sem_data = not m.get("dtfim_prev")
            sem_pred = not predecessoras.get(m["id"])
            sem_suc = not sucessoras.get(m["id"])
            motivos = []
            f = folga_de(m)
            if f is not None and f < 0:
                motivos.append("folga negativa")
            if atraso:
                motivos.append("atrasada")
            if m["status"] == "Bloqueada":
                motivos.append("bloqueada")
            if sem_resp:
                motivos.append("sem responsável")
            if sem_data:
                motivos.append("sem data")
            if sem_suc:
                motivos.append("sem sucessora")
            bloqueantes.append({
                "id": m["id"], "codigo_wbs": m.get("codigo_wbs"), "nome": m["nome"], "status": m["status"],
                "percentual_concluido": m.get("percentual_concluido") or 0,
                "fim_previsto": m.get("dtfim_prev"), "fim_projetado": fim_proj(m).isoformat(),
                "folga_dias": f, "dias_atraso": atraso, "responsaveis": m.get("responsaveis"),
                "sem_responsavel": sem_resp, "sem_data": sem_data,
                "sem_predecessora": sem_pred, "sem_sucessora": sem_suc, "motivos": motivos,
            })
        bloqueantes.sort(key=lambda b: (
            b["folga_dias"] if b["folga_dias"] is not None else 10 ** 6,
            -b["dias_atraso"], not b["sem_responsavel"], not b["sem_data"], b["codigo_wbs"] or ""))
        ultima_conclusao = max((_parse_data(m.get("dtfim_real")) for m in membros if m.get("dtfim_real")),
                               default=None)
        resultado_portoes.append({
            "chave": p["chave"], "nome": p["nome"], "prefixos": p["prefixos"], "usa_ritmo": p["usa_ritmo"],
            "total": len(membros), "concluidas": concluidas, "abertas": len(abertas),
            "percentual": round(100 * concluidas / len(membros), 1) if membros else None,
            "atrasadas": sum(1 for b in bloqueantes if b["dias_atraso"]),
            "sem_responsavel": sum(1 for b in bloqueantes if b["sem_responsavel"]),
            "fechamento_previsto_plano": max((_parse_data(m.get("dtfim_prev")) for m in membros
                                              if m.get("dtfim_prev")), default=None),
            "fechamento_projetado": fechamento.isoformat() if fechamento else None,
            "folga_dias": folga,
            "ultima_conclusao": ultima_conclusao.isoformat() if ultima_conclusao else None,
            "bloqueantes": bloqueantes,
            "_membros": membros,
        })
        if resultado_portoes[-1]["fechamento_previsto_plano"]:
            resultado_portoes[-1]["fechamento_previsto_plano"] = resultado_portoes[-1]["fechamento_previsto_plano"].isoformat()

    def semaforo(folga):
        if folga is None:
            return "cinza"
        if folga < 0:
            return "vermelho"
        if folga < cfg["folga_alerta_dias"]:
            return "amarelo"
        return "verde"

    for rp in resultado_portoes:
        rp["semaforo"] = semaforo(rp["folga_dias"]) if rp["total"] else "cinza"

    # data da atividade-alvo pela rede: plano deslocado pelo atraso do portão mais tardio
    def alvo_para(fechamento_portoes):
        if not fechamento_portoes:
            return alvo_fim_plan
        excesso = dias_uteis_entre(prazo_portoes, fechamento_portoes, non_working)
        if excesso <= 0:
            return alvo_fim_plan
        return _offset_dias_uteis(alvo_fim_plan, non_working, excesso)

    com_data = [rp for rp in resultado_portoes if rp["fechamento_projetado"]]
    gargalo = min(com_data, key=lambda rp: rp["folga_dias"]) if com_data else None
    fech_max = date.fromisoformat(gargalo["fechamento_projetado"]) if gargalo else None
    alvo_rede = alvo_para(fech_max)

    # ---------------------------------------------- camada 2: ritmo real (MC)
    semanas = cfg["janela_ritmo_semanas"]
    inicio_janela = hoje - timedelta(days=7 * semanas)
    rng = random.Random(f"{projeto_id}-{hoje.isoformat()}")  # estável no dia: recarregar não "pula"
    ritmo_portoes = {}
    for rp in resultado_portoes:
        membros = rp["_membros"]
        vazao = [0] * semanas
        for m in membros:
            dfr = _parse_data(m.get("dtfim_real"))
            if _concluida(m) and dfr and inicio_janela < dfr <= hoje:
                semana = min(semanas - 1, (hoje - dfr).days // 7)
                vazao[semana] += 1
        rp["ritmo"] = {
            "janela_semanas": semanas,
            "concluidas_na_janela": sum(vazao),
            "media_semanal": round(sum(vazao) / semanas, 2),
            "vazao_semanal": list(reversed(vazao)),  # da mais antiga pra mais recente
        }
        ritmo_portoes[rp["chave"]] = vazao

    rodadas_portao = {rp["chave"]: [] for rp in resultado_portoes}
    rodadas_alvo = []
    rodadas_alvo_alt = []  # portão sem ritmo usa a data da rede, pra ainda haver uma faixa
    sem_previsao = set()
    for _ in range(SIMULACOES):
        fech_rodada = None
        fech_alt = None
        for rp in resultado_portoes:
            if not rp["total"]:
                continue
            if not rp["usa_ritmo"] or rp["abertas"] == 0:
                f = date.fromisoformat(rp["fechamento_projetado"]) if rp["fechamento_projetado"] else hoje
            else:
                vazao = ritmo_portoes[rp["chave"]]
                if sum(vazao) == 0:
                    sem_previsao.add(rp["chave"])
                    f = None
                else:
                    faltam, sem = rp["abertas"], 0
                    while faltam > 0 and sem < MAX_SEMANAS_SIMULADAS:
                        faltam -= rng.choice(vazao)
                        sem += 1
                    if faltam > 0:
                        sem_previsao.add(rp["chave"])
                        f = None
                    else:
                        f = hoje + timedelta(days=7 * sem)
            rodadas_portao[rp["chave"]].append(f)
            f_alt = f or (date.fromisoformat(rp["fechamento_projetado"]) if rp["fechamento_projetado"] else hoje)
            fech_alt = max(fech_alt, f_alt) if fech_alt else f_alt
            if f is None:
                fech_rodada = "inf"
            elif fech_rodada != "inf":
                fech_rodada = max(fech_rodada, f) if fech_rodada else f
        rodadas_alvo.append(None if fech_rodada == "inf" else alvo_para(fech_rodada))
        rodadas_alvo_alt.append(alvo_para(fech_alt))

    def percentis(valores):
        n = len(valores)
        if not n:
            return {k: None for k in PERCENTIS}
        ordenados = sorted(valores, key=lambda d: d or date.max)
        out = {}
        for k, q in PERCENTIS.items():
            v = ordenados[min(n - 1, int(q * n))]
            out[k] = v.isoformat() if v else None
        return out

    for rp in resultado_portoes:
        rp["faixa_ritmo"] = percentis(rodadas_portao[rp["chave"]]) if rp["usa_ritmo"] else None
        rp["sem_previsao_por_ritmo"] = rp["chave"] in sem_previsao
    faixa_alvo = percentis(rodadas_alvo)
    prob_no_prazo = round(100 * sum(1 for d in rodadas_alvo if d and d <= alvo_fim_plan) / len(rodadas_alvo)) \
        if rodadas_alvo else None

    # gargalo pelo ritmo: portão cujo P50 é o mais tardio
    def chave_p50(rp):
        fx = rp.get("faixa_ritmo") or {}
        v = fx.get("provavel") if rp["usa_ritmo"] else rp["fechamento_projetado"]
        return date.max if v is None else date.fromisoformat(v)
    gargalo_ritmo = max((rp for rp in resultado_portoes if rp["total"]), key=chave_p50, default=None)

    # ------------------------------------------------------------ alertas
    alertas = []
    if alvo_sem_pred:
        alertas.append({"tipo": "rede", "texto":
            f"A atividade-alvo ({alvo.get('codigo_wbs')}) não tem predecessoras no cronograma. "
            "O painel liga os portões a ela por ligações virtuais; corrija o cronograma para que a rede real responda."})
    if ligacoes_virtuais:
        alertas.append({"tipo": "rede", "texto":
            f"{ligacoes_virtuais} atividades dos portões não chegam ao marco de corte "
            f"({corte.get('codigo_wbs')}) pelas predecessoras (já considerando a herança pai → filhas) "
            "e foram ligadas virtualmente a ele."})
    if ciclos_removidos:
        nomes = ", ".join(f"{by_id[u].get('codigo_wbs')} → {by_id[v].get('codigo_wbs')}"
                          for u, v in ciclos_removidos[:5])
        alertas.append({"tipo": "ciclo", "texto":
            f"{len(ciclos_removidos)} dependência(s) em ciclo ignoradas no cálculo: {nomes}."})
    for rp in resultado_portoes:
        if not rp["total"]:
            alertas.append({"tipo": "config", "texto":
                f"O portão “{rp['nome']}” não encontrou nenhuma atividade com os prefixos {', '.join(rp['prefixos'])}."})
        if rp["chave"] in sem_previsao and rp["abertas"]:
            alertas.append({"tipo": "ritmo", "texto":
                f"“{rp['nome']}”: no ritmo das últimas {semanas} semanas não termina em {MAX_SEMANAS_SIMULADAS // 52} anos "
                "(ou não houve conclusão alguma). A faixa pelo ritmo fica sem data."})
    fora = [a for a in atividades if eh_folha(a) and a["id"] in ancestrais_reais_corte and a["id"] not in usados
            and not _concluida(a) and a["status"] != "Cancelada"]
    if fora:
        alertas.append({"tipo": "config", "texto":
            f"{len(fora)} atividade(s) em aberto antecedem o marco de corte pela rede mas não pertencem a nenhum portão."})

    for rp in resultado_portoes:
        rp.pop("_membros", None)

    ultima_atualizacao = max((a["atualizado_em"] for a in atividades if a.get("atualizado_em")), default=None)

    return {
        "gerado_em": hoje.isoformat(),
        "ultima_atualizacao_cronograma": ultima_atualizacao,
        "config": cfg,
        "alvo": {
            "id": alvo["id"], "codigo_wbs": alvo.get("codigo_wbs"), "nome": alvo["nome"],
            "fim_planejado": alvo_fim_plan.isoformat(),
            "fim_previsto_rede": alvo_rede.isoformat() if alvo_rede else None,
            "folga_rede_dias": dias_uteis_entre(alvo_rede, alvo_fim_plan, non_working) if alvo_rede else None,
            "proxima_janela_mensal": (lambda j: j.isoformat() if j else None)(_proxima_janela_mensal(alvo_fim_plan, alvo_rede)),
            "faixa_ritmo": faixa_alvo,
            # quando algum portão não tem ritmo medido, a faixa acima fica sem data;
            # esta usa a data da rede para esses portões (piso otimista, não previsão)
            "faixa_ritmo_parcial": percentis(rodadas_alvo_alt) if sem_previsao else None,
            "portoes_sem_ritmo": sorted(sem_previsao),
            "probabilidade_no_prazo": prob_no_prazo,
        },
        "marco_corte": {"codigo_wbs": corte.get("codigo_wbs"), "nome": corte["nome"],
                        "inicio_planejado": corte_ini_plan.isoformat(),
                        "prazo_portoes": prazo_portoes.isoformat()},
        "gargalo_rede": gargalo["chave"] if gargalo else None,
        "gargalo_ritmo": gargalo_ritmo["chave"] if gargalo_ritmo else None,
        "portoes": resultado_portoes,
        "alertas": alertas,
        "metodo": {
            "simulacoes": SIMULACOES,
            "percentis": {k: int(v * 100) for k, v in PERCENTIS.items()},
        },
    }
