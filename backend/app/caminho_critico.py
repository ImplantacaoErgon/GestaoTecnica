"""
Caminho crítico por atividade Master (★ atividades.eh_atividade_master).

Pedido do usuário (verbatim):
  "O caminho critico deve ser calculado com base na conclusão das atividades
   Master. Assim, podemos ter mais de um caminho Crítico, refaça essa ação e
   sempre deve ser informada uma atividade Master para o cálculo do caminho
   crítico"

Como funciona, para UMA Master:
  1. Entram na rede só as atividades em aberto das quais a Master depende,
     direta ou indiretamente. Dependência ligada a um grupo (pai) vale para as
     atividades de dentro dele (rota_folha_definitiva._rede_de_folhas).
  2. As datas são as do cronograma. A duração é o intervalo Início–Fim previsto,
     não as horas. Só há deslocamento quando o plano já não é possível: atividade
     vencida e não concluída passa a contar de hoje, e predecessora que termina
     depois empurra a sucessora. Nada é antecipado em relação ao plano.
  3. De trás para frente, a partir do Fim previsto da Master, sai o "limite" de
     cada atividade: a última data em que ela pode terminar sem atrasar a Master.
     Folga = dias úteis entre o fim esperado e o limite (negativa = já atrasa).
  4. Críticas são as de folga zero ou negativa. Se nenhuma antecessora chega a
     zero, é crítica a cadeia de menor folga (a que comanda a data da Master).

Contas em dias úteis corridos a partir de hoje, com fim EXCLUSIVO: uma atividade
de um dia ocupa [n, n+1). Assim um marco de duração zero cabe no fim do mesmo dia
da predecessora, como no MS Project.

As colunas atividades.cpm_* (Gantt, Dashboard, relatórios, exportação XML)
guardam a união dos caminhos de TODAS as Masters do projeto; se uma atividade
está em mais de um, vale o de menor folga.
"""
import math
from datetime import date, timedelta

import networkx as nx

from . import db
from .cpm import _dur_dias, dias_uteis_entre
from .relatorio_executivo import _parse_data
from .rota_folha_definitiva import (
    _concluida, _norm_wbs, _offset_dias_uteis, _ordem_wbs, _quebrar_ciclos, _rede_de_folhas)


# posição de quem já terminou e não tem antecessora em aberto (nunca limita)
PASSADO = -10 ** 6


class CaminhoCriticoError(ValueError):
    pass


def _carregar(projeto_id):
    projeto = db.fetch_one(f"SELECT * FROM projetos WHERE id = {db.q(projeto_id)}")
    if not projeto:
        raise CaminhoCriticoError("Projeto não encontrado.")
    atividades = db.fetch_all(f"""
        SELECT a.id, a.codigo_wbs, a.nome, a.status, a.percentual_concluido, a.prazo_horas,
               a.dtini_prev, a.dtfim_prev, a.dtini_real, a.dtfim_real, a.atividade_pai_id,
               a.data_execucao_fixada, a.eh_atividade_master, f.nome AS frente_nome
          FROM atividades a LEFT JOIN frentes_trabalho f ON f.id = a.frente_trabalho_id
         WHERE a.projeto_id = {db.q(projeto_id)}
    """)
    deps = db.fetch_all(
        "SELECT ad.atividade_id, ad.predecessora_id, ad.tipo, ad.lag_horas FROM atividade_dependencia ad "
        f"JOIN atividades a ON a.id = ad.atividade_id AND a.projeto_id = {db.q(projeto_id)}")
    excecoes = db.fetch_all(
        f"SELECT data FROM calendario_util WHERE projeto_id = {db.q(projeto_id)} AND util = FALSE")
    return projeto, atividades, deps, {_parse_data(e["data"]) for e in excecoes}


class _Rede:
    """Rede de atividades do projeto, com as datas esperadas já calculadas. É a
    mesma para todas as Masters; o que muda é a volta. Concluídas e canceladas
    ficam só como passagem, com duração zero: não seguram ninguém, mas mantêm a
    ligação entre uma antecessora ainda em aberto e o resto da cadeia."""

    def __init__(self, projeto, atividades, deps, non_working, hoje):
        self.hoje, self.non_working = hoje, non_working
        self.horas_dia_util = float(projeto.get("horas_dia_util") or 8.0)
        self.by_id = {a["id"]: a for a in atividades}
        for a in atividades:
            a["_wbs"] = _norm_wbs(a.get("codigo_wbs"))
        pais_id = {a["atividade_pai_id"] for a in atividades if a.get("atividade_pai_id")}
        pais_wbs = {a["_wbs"].rsplit(".", i)[0] for a in atividades
                    for i in range(1, a["_wbs"].count(".") + 1)}
        self.folhas = {a["id"] for a in atividades
                       if a["id"] not in pais_id and a["_wbs"] not in pais_wbs}
        g, self.folhas_de = _rede_de_folhas(atividades, self.folhas, deps, self.horas_dia_util)
        self.g = g
        self.ciclos = _quebrar_ciclos(self.g)
        self.ini, self.fim, self.dur = {}, {}, {}
        self._ida()

    @staticmethod
    def aberta(a):
        return not _concluida(a) and a["status"] != "Cancelada"

    def idx(self, d):
        """Dias úteis de hoje até d (negativo se já passou)."""
        return dias_uteis_entre(self.hoje, d, self.non_working)

    def idx_fim(self, d):
        return self.idx(d + timedelta(days=1))

    def data_ini(self, i):
        return _offset_dias_uteis(self.hoje, self.non_working, i)

    def data_fim(self, i):
        """Último dia ocupado por quem termina na posição i (fim exclusivo)."""
        return _offset_dias_uteis(self.hoje, self.non_working, i - 1)

    def plano(self, a):
        """(início, fim) previstos em dias úteis; (None, None) se não há data."""
        ini, fim = _parse_data(a.get("dtini_prev")), _parse_data(a.get("dtfim_prev"))
        if not ini and not fim:
            return None, None
        dur = _dur_dias(a.get("prazo_horas"), self.horas_dia_util)
        i = self.idx(ini) if ini else self.idx_fim(fim) - dur
        f = self.idx_fim(fim) if fim else i + dur
        horas = a.get("prazo_horas")
        if ini and ini == fim and horas is not None and float(horas) == 0:
            i = f  # marco: acontece no fim do dia
        return min(i, f), f

    def _ida(self):
        for n in nx.topological_sort(self.g):
            a = self.by_id[n]
            if not self.aberta(a):
                self.ini[n] = self.fim[n] = max((self.fim[p] for p in self.g.predecessors(n)), default=PASSADO)
                self.dur[n] = 0
                continue
            i, f = self.plano(a)
            dur = f - i if f is not None else _dur_dias(a.get("prazo_horas"), self.horas_dia_util)
            real = _parse_data(a.get("dtini_real"))
            if real or a["status"] == "Em andamento":
                ini = self.idx(real) if real else (i if i is not None else 0)
                fim = f if f is not None else ini + dur
                if fim <= 0:  # venceu: o que falta conta de hoje
                    falta = 1 - (a.get("percentual_concluido") or 0) / 100
                    fim = max(1, math.ceil(dur * falta))
            elif a.get("data_execucao_fixada") and i is not None:
                ini, fim = i, f
            else:
                cands = [0] if i is None else [i, 0]
                for p, _, e in self.g.in_edges(n, data=True):
                    tipo, lag = e["tipo"], e["lag"]
                    if tipo == "SS":
                        cands.append(self.ini[p] + lag)
                    elif tipo == "FF":
                        cands.append(self.fim[p] + lag - dur)
                    elif tipo == "SF":
                        cands.append(self.ini[p] + lag - dur)
                    else:
                        cands.append(self.fim[p] + lag)
                ini = max(cands)
                fim = ini + dur
            self.ini[n], self.fim[n], self.dur[n] = ini, fim, fim - ini

    def volta(self, master):
        """{id: folga} das antecessoras em aberto e da própria Master."""
        alvos = {f for f in self.folhas_de.get(master["id"], {master["id"]}) if self.aberta(self.by_id[f])}
        fim_plano = _parse_data(master.get("dtfim_prev"))
        prazo = self.idx_fim(fim_plano) if fim_plano else max(self.fim[t] for t in alvos)
        nos = set(alvos)
        for t in alvos:
            nos |= nx.ancestors(self.g, t)
        limite = {}
        for n in reversed(list(nx.topological_sort(self.g.subgraph(nos)))):
            cands = [prazo] if n in alvos else []
            for _, s, e in self.g.out_edges(n, data=True):
                if s not in limite:
                    continue
                tipo, lag = e["tipo"], e["lag"]
                ini_s = limite[s] - self.dur[s]
                if tipo == "SS":
                    cands.append(ini_s - lag + self.dur[n])
                elif tipo == "FF":
                    cands.append(limite[s] - lag)
                elif tipo == "SF":
                    cands.append(limite[s] - lag + self.dur[n])
                else:
                    cands.append(ini_s - lag)
            limite[n] = min(cands)
        folga = {n: limite[n] - self.fim[n] for n in limite if self.aberta(self.by_id[n])}
        anteriores = [folga[n] for n in folga if n not in alvos]
        corte = max(0, min(anteriores)) if anteriores else 0
        criticas = {n for n in folga if folga[n] <= corte}
        return {"alvos": alvos, "prazo": prazo, "limite": limite, "folga": folga,
                "criticas": criticas, "corte": corte}


def _masters(atividades):
    return sorted((a for a in atividades if a.get("eh_atividade_master")),
                  key=lambda a: _ordem_wbs(_norm_wbs(a.get("codigo_wbs"))))


def _iso(d):
    return d.isoformat() if d else None


def _resultado(rede, master, volta):
    base = {"master": {"id": master["id"], "codigo_wbs": master.get("codigo_wbs"), "nome": master["nome"],
                       "inicio_previsto": master.get("dtini_prev"), "fim_previsto": master.get("dtfim_prev")},
            "hoje": rede.hoje.isoformat()}
    if volta is None:
        return {**base, "master_concluida": True, "atividades": [], "total_criticas": 0}
    linhas = []
    for n in sorted(volta["folga"], key=lambda n: (rede.ini[n], rede.fim[n], _ordem_wbs(rede.by_id[n]["_wbs"]))):
        a = rede.by_id[n]
        plano_fim = rede.plano(a)[1]
        linhas.append({
            "id": n, "codigo_wbs": a.get("codigo_wbs"), "nome": a["nome"], "frente_nome": a.get("frente_nome"),
            "status": a["status"], "percentual_concluido": a.get("percentual_concluido") or 0,
            "inicio_previsto": a.get("dtini_prev"), "fim_previsto": a.get("dtfim_prev"),
            "fim_esperado": _iso(rede.data_fim(rede.fim[n])),
            "deslocada": plano_fim is None or rede.fim[n] > plano_fim,
            "fim_limite": _iso(rede.data_fim(volta["limite"][n])),
            "folga_dias": volta["folga"][n], "critica": n in volta["criticas"], "eh_master": n in volta["alvos"],
        })
    # Em aberto, com fim previsto até a data da Master, e sem caminho até ela na
    # rede: um atraso ali não aparece neste cálculo.
    fora = {}
    for n in rede.g:
        a = rede.by_id[n]
        f = rede.plano(a)[1]
        if not rede.aberta(a) or n in volta["folga"] or f is None or f > volta["prazo"]:
            continue
        raiz = a["_wbs"].split(".")[0]
        fora[raiz] = fora.get(raiz, 0) + 1
    nome_wbs = {a["_wbs"]: a["nome"] for a in rede.by_id.values()}
    fim_master = max(rede.fim[t] for t in volta["alvos"])
    return {
        **base, "master_concluida": False, "atividades": linhas,
        "total_criticas": len(volta["criticas"]),
        "folga_corte": volta["corte"],
        "fim_esperado": _iso(rede.data_fim(fim_master)),
        "atraso_dias": max(0, fim_master - volta["prazo"]),
        "sem_ligacao": [{"codigo_wbs": w, "nome": nome_wbs.get(w, w), "atividades": fora[w]}
                        for w in sorted(fora, key=_ordem_wbs)],
        "ciclos_ignorados": len(rede.ciclos),
    }


def _calcular(projeto_id, master_id, hoje):
    if not master_id:
        raise CaminhoCriticoError("Informe a atividade Master para calcular o caminho crítico.")
    projeto, atividades, deps, non_working = _carregar(projeto_id)
    master = next((a for a in atividades if a["id"] == master_id), None)
    if not master:
        raise CaminhoCriticoError("Atividade Master não encontrada neste projeto.")
    if not master.get("eh_atividade_master"):
        raise CaminhoCriticoError(
            f"A atividade {master.get('codigo_wbs') or ''} {master['nome']} não está marcada como ★ Master.")
    rede = _Rede(projeto, atividades, deps, non_working, hoje or date.today())
    voltas = {}
    for m in _masters(atividades):
        aberta = any(rede.aberta(rede.by_id[f]) for f in rede.folhas_de.get(m["id"], {m["id"]}))
        voltas[m["id"]] = rede.volta(m) if aberta else None
    return projeto, rede, voltas, _resultado(rede, master, voltas[master_id])


def calcular(projeto_id, master_id, hoje=None):
    """Caminho crítico de uma Master, com as datas de agora. Não grava nada."""
    return _calcular(projeto_id, master_id, hoje)[3]


def recalcular(projeto_id, master_id, hoje=None):
    """Calcula o caminho da Master informada e atualiza a marca de crítica usada
    no resto do sistema, com a união dos caminhos de todas as Masters."""
    projeto, rede, voltas, resultado = _calcular(projeto_id, master_id, hoje)
    melhor = {}
    for v in voltas.values():
        for n, folga in (v["folga"] if v else {}).items():
            critica = n in v["criticas"]
            if n not in melhor or (not critica, folga) < (not melhor[n][0], melhor[n][1]):
                melhor[n] = (critica, folga, v["limite"][n])

    # cpm_*_dias continuam contados a partir do início do projeto (ver schema.sql)
    inicio_projeto = _parse_data(projeto.get("data_inicio"))
    base = rede.idx(inicio_projeto) if inicio_projeto else 0
    stmts = ["BEGIN;",
             "UPDATE atividades SET cpm_es_dias=NULL, cpm_ef_dias=NULL, cpm_ls_dias=NULL, cpm_lf_dias=NULL, "
             "cpm_folga_dias=NULL, cpm_critica=FALSE, cpm_es_data=NULL, cpm_ef_data=NULL, cpm_ls_data=NULL, "
             f"cpm_lf_data=NULL, cpm_calculado_em=now() WHERE projeto_id={db.q(projeto_id)};"]
    for n, (critica, folga, lf) in melhor.items():
        es, ef, ls = rede.ini[n], rede.fim[n], lf - rede.dur[n]
        stmts.append(
            "UPDATE atividades SET "
            f"cpm_es_dias={es - base}, cpm_ef_dias={ef - base}, cpm_ls_dias={ls - base}, cpm_lf_dias={lf - base}, "
            f"cpm_folga_dias={folga}, cpm_critica={'TRUE' if critica else 'FALSE'}, "
            f"cpm_es_data={db.q(_iso(rede.data_ini(es)))}, cpm_ef_data={db.q(_iso(rede.data_fim(ef)))}, "
            f"cpm_ls_data={db.q(_iso(rede.data_ini(ls)))}, cpm_lf_data={db.q(_iso(rede.data_fim(lf)))} "
            f"WHERE id={db.q(n)};")
    stmts.append("COMMIT;")
    db.execute("\n".join(stmts))
    return resultado
