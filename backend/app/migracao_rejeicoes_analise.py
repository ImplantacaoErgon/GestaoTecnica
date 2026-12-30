"""
185ª rodada -- análise das rejeições da migração por ITEM DE MIGRAÇÃO (tabela), sempre juntando as duas fases do mesmo
ciclo: Fase 2 (De-Para, LISTA_P_REJ_DP_*) e Fase 3 (Carga final, LISTA_P_REJ_ERG_*).

Entrada: as cargas já importadas em Migração › Rejeições (migracao_rejeicoes*, migração 038) e, opcionalmente, os
de-para carregados (migracao_depara*, migração 054 -- ver app/migracao_depara.py).

Saída (`analisar`): funil de servidores entre as fases, erros por fase, as chaves de cargo/função/referência/jornada
rejeitadas na Fase 2 confrontadas com o de-para, as rejeições de referência/jornada da Fase 3 (ERG-00101/01209/03923)
confrontadas com o que o de-para envia por cargo, e uma "leitura rápida" em texto.
"""
import io
import re
from collections import defaultdict

from . import db, migracao_depara as dp

F2 = "fase2_depara"
F3 = "fase3_carga_final"
FASE_ROTULO = {F2: "Fase 2 · De-Para", F3: "Fase 3 · Carga final"}

STATUS_ROTULO = {
    "ausente": "Falta no de-para",
    "outra_empresa": "Só existe p/ outra empresa",
    "nao_criado": "Ergon: NÃO CRIADO",
    "presente": "Está no de-para",
    "sem_depara": "De-para não carregado",
    "no_depara_fora_limite": "De-para envia, mas o Ergon rejeita",
    "nao_prevista": "De-para não prevê",
    "cargo_fora": "Cargo Ergon fora do de-para",
    "info": "Conferir",
}

_RE_CARGO = re.compile(r"Empresa:\s*(\d+)\.\s*Cargo Funcao:\s*(\S+?)\.\s*REF:\s*(.+?)\s*$")
_RE_FUNCAO = re.compile(r"Empresa:\s*(\d+)\.\s*Funcao SIGEP:\s*(\S+?)\.\s*REF:\s*(.+?)\s*$")
_RE_REF = re.compile(r"Emp LEGADO:\s*(\d+)\.\s*Ref Tabela:\s*(.+?)\.?\s*$")
_RE_JORNADA = re.compile(r"JORNADA LEGADO:\s*(.+?)\s*$")
_RE_TIPO_CARGO = re.compile(r'c[óo]digo:\s*"?(\d+)"?')
_RE_F3_REF = re.compile(r"Refer[êe]ncia salarial \(([^)]+)\) fora dos limites .*?pelo cargo (\d+)")
_RE_F3_JORNADA = re.compile(r"Jornada\s+(\S+)\s+n[ãa]o est[áa] cadastrado para o cargo (\d+)")


class AnaliseError(Exception):
    pass


# ------------------------------------------------------------------ seleção do item / ciclo

def norm_matricula(m):
    """'07 0001172980' -> '070001172980' (as planilhas trazem a matrícula com ou sem espaço)."""
    s = re.sub(r"[^0-9A-Za-z]", "", (m or "")[:13]).upper()
    return s or None


def itens_com_rejeicoes(projeto_id):
    """Itens de migração que têm alguma carga de rejeições, com os ciclos disponíveis."""
    rows = db.fetch_all(
        "SELECT i.id, i.nome_tabela_legado, i.nome_tabela_destino, c.numero_ciclo, "
        "       bool_or(k.fase = 'fase2_depara') AS tem_f2, bool_or(k.fase = 'fase3_carga_final') AS tem_f3, "
        "       sum(k.total_linhas)::int AS linhas "
        "FROM migracao_rejeicoes_cargas k "
        "JOIN itens_migracao i ON i.id = k.item_migracao_id "
        "JOIN ciclos_migracao c ON c.id = k.ciclo_migracao_id "
        f"WHERE k.projeto_id = {db.q(projeto_id)} "
        "GROUP BY i.id, i.nome_tabela_legado, i.nome_tabela_destino, c.numero_ciclo "
        "ORDER BY i.nome_tabela_destino, i.nome_tabela_legado, c.numero_ciclo DESC"
    )
    itens = {}
    for r in rows:
        it = itens.setdefault(r["id"], {
            "id": r["id"], "nome": _nome_item(r), "ciclos": [],
        })
        it["ciclos"].append({"numero": r["numero_ciclo"], "fase2": bool(r["tem_f2"]), "fase3": bool(r["tem_f3"]),
                             "linhas": r["linhas"]})
    return list(itens.values())


def _nome_item(it):
    leg, dest = it.get("nome_tabela_legado"), it.get("nome_tabela_destino")
    if leg and dest:
        return f"{leg} → {dest}"
    return dest or leg or "(sem nome)"


# ------------------------------------------------------------------ análise

def _rejeicoes(projeto_id, item_id, numero_ciclo):
    return db.fetch_all(
        "SELECT k.fase, r.tipo_erro_chave, r.msg_erro, r.dados ->> 'MATRICULA' AS matricula, "
        "       r.dados ->> 'NUMFUNC' AS numfunc, r.dados ->> 'CARGO' AS cargo, r.dados ->> 'REFERENCIA' AS referencia, "
        "       r.dados ->> 'EMP_CODIGO' AS emp "
        "FROM migracao_rejeicoes r "
        "JOIN migracao_rejeicoes_cargas k ON k.id = r.carga_id "
        "JOIN ciclos_migracao c ON c.id = k.ciclo_migracao_id "
        f"WHERE k.projeto_id = {db.q(projeto_id)} AND k.item_migracao_id = {db.q(item_id)} "
        f"AND c.numero_ciclo = {db.q(numero_ciclo)}",
        timeout=300,
    )


def _servidor(r):
    m = norm_matricula(r.get("matricula"))
    if m:
        return m
    nf = (r.get("numfunc") or "").strip()
    return f"F{nf}" if nf else None


def _acoes(fase):
    rows = db.fetch_all(
        f"SELECT tipo_erro_chave, descricao_erro, acao_sugerida FROM migracao_rejeicoes_acoes_sugeridas WHERE fase = {db.q(fase)}"
    )
    return {r["tipo_erro_chave"]: r for r in rows}


def _erros_por_fase(rows, fase):
    por = defaultdict(lambda: {"qtd": 0, "serv": set(), "msg": None})
    todos = set()
    for r in rows:
        if r["fase"] != fase:
            continue
        e = por[r["tipo_erro_chave"]]
        e["qtd"] += 1
        e["msg"] = e["msg"] or r.get("msg_erro")
        s = _servidor(r)
        if s:
            e["serv"].add(s)
            todos.add(s)
    total = sum(e["qtd"] for e in por.values())
    acoes = _acoes(fase)
    saida = []
    for chave, e in sorted(por.items(), key=lambda kv: -kv[1]["qtd"]):
        a = acoes.get(chave) or {}
        saida.append({
            "chave": chave, "qtd": e["qtd"], "servidores": len(e["serv"]),
            "pct": round(100.0 * e["qtd"] / total, 1) if total else 0,
            "exemplo": e["msg"], "descricao": a.get("descricao_erro"), "acao": a.get("acao_sugerida"),
        })
    return saida, todos, total


def _agrupar_chaves(rows, tipo, regex, grupos):
    """Agrupa as rejeições de um tipo pela chave extraída da mensagem -> lista de {chave..., linhas, servidores}."""
    por = {}
    for r in rows:
        if r["fase"] != F2 or r["tipo_erro_chave"] != tipo:
            continue
        m = regex.search(r.get("msg_erro") or "")
        if not m:
            continue
        chave = tuple(m.group(i).strip() for i in grupos)
        g = por.setdefault(chave, {"linhas": 0, "serv": set()})
        g["linhas"] += 1
        s = _servidor(r)
        if s:
            g["serv"].add(s)
    return por


def _status_f2(indice, aba, por):
    """Cada chave (emp, cod, tabela) / (emp, tabela) -> item com o status no de-para."""
    itens = []
    for chave, g in por.items():
        if aba == "referencia":
            emp, tabela = chave
            cod = None
        else:
            emp, cod, tabela = chave
        emp_i = int(emp) if str(emp).isdigit() else None
        status, linhas = indice.procurar(aba, emp_i, cod, tabela)
        detalhe = None
        if status == "outra_empresa":
            emps = sorted({e for l in linhas for e in l["emps"]})
            detalhe = "EMP no de-para: " + (" / ".join(str(e) for e in emps) or "—")
        elif status == "ausente" and aba == "referencia":
            detalhe = f"Incluir no de-para de referências: empresa {emp}, tabela {tabela}."
        elif status == "ausente":
            n, tabs = indice.tabelas_do_codigo(aba, cod)
            detalhe = f"Incluir no de-para: empresa {emp}, código {cod}, tabela {tabela}." + (
                f" O código já existe no de-para com {tabs} outra(s) tabela(s)." if n else " O código não existe no de-para.")
        elif status in ("presente", "nao_criado") and linhas:
            l = linhas[0]
            detalhe = " · ".join(x for x in (l.get("sigla_tabela_ergon"), l.get("ref_ergon"), l.get("cod_cargo_ergon")) if x)
        itens.append({
            "emp": emp, "cod": cod, "tabela": tabela, "linhas": g["linhas"], "servidores": len(g["serv"]),
            "status": status, "status_rotulo": STATUS_ROTULO[status], "detalhe": detalhe,
        })
    itens.sort(key=lambda x: (-x["linhas"], x["tabela"] or ""))
    return itens


def _resumo_status(itens):
    por = defaultdict(lambda: {"chaves": 0, "linhas": 0})
    for it in itens:
        por[it["status"]]["chaves"] += 1
        por[it["status"]]["linhas"] += it["linhas"]
    return [{"status": s, "rotulo": STATUS_ROTULO[s], **v} for s, v in sorted(por.items(), key=lambda kv: -kv[1]["linhas"])]


def _norm_jornada(j):
    return re.sub(r"\s+", "", str(j or "")).upper()


def _f3_referencias(rows, indice):
    por = {}
    for r in rows:
        if r["fase"] != F3 or r["tipo_erro_chave"] not in ("ERG-00101", "ERG-01209"):
            continue
        m = _RE_F3_REF.search(r.get("msg_erro") or "")
        if not m:
            continue
        g = por.setdefault((r["tipo_erro_chave"], m.group(2), m.group(1).strip()), {"linhas": 0, "serv": set()})
        g["linhas"] += 1
        s = _servidor(r)
        if s:
            g["serv"].add(s)
    itens = []
    for (erro, cargo, ref), g in por.items():
        item = {"erro": erro, "cargo": cargo, "referencia": ref, "linhas": g["linhas"], "servidores": len(g["serv"])}
        if "cargo" not in indice.carregadas:
            item.update(status="sem_depara", detalhe=None)
        else:
            todas, certas = indice.cargo_ergon_para_ref(cargo, ref)
            if not todas:
                item.update(status="cargo_fora", detalhe=f"O cargo Ergon {cargo} não é destino de nenhuma linha do de-para de cargos.")
            elif certas:
                item.update(status="no_depara_fora_limite",
                            detalhe=f"{len(certas)} linha(s) do de-para mandam o cargo {cargo} para a ref. {ref} (ex.: legado {certas[0]['cod_legado']}, tabela {certas[0]['tabela_consist']}); "
                                    "o limite de referências do cargo no Ergon não a aceita.")
            else:
                refs = sorted({l["ref_ergon"] for l in todas if l["ref_ergon"]})
                detalhe = f"O de-para só envia ao cargo {cargo}: {', '.join(refs[:6])}{'…' if len(refs) > 6 else ''}."
                if "referencia" in indice.carregadas and indice.ref_so_nao_criada(ref):
                    detalhe += f" A ref. {ref} está como NÃO CRIADO no de-para de referências."
                item.update(status="nao_prevista", detalhe=detalhe)
        item["status_rotulo"] = STATUS_ROTULO[item["status"]]
        itens.append(item)
    itens.sort(key=lambda x: (-x["linhas"], x["cargo"]))
    return itens


def _f3_jornadas(rows, indice):
    por = {}
    for r in rows:
        if r["fase"] != F3 or r["tipo_erro_chave"] != "ERG-03923":
            continue
        m = _RE_F3_JORNADA.search(r.get("msg_erro") or "")
        if not m:
            continue
        g = por.setdefault((m.group(2), m.group(1).strip()), {"linhas": 0, "serv": set()})
        g["linhas"] += 1
        s = _servidor(r)
        if s:
            g["serv"].add(s)
    itens = []
    for (cargo, jornada), g in por.items():
        item = {"cargo": cargo, "jornada": jornada, "linhas": g["linhas"], "servidores": len(g["serv"])}
        if "cargo" not in indice.carregadas:
            item.update(status="sem_depara", detalhe=None)
        else:
            jornadas = indice.jornadas_do_cargo_ergon(cargo)
            if not jornadas and not indice._por_cargo_ergon.get(dp.norm_codigo(cargo)):
                item.update(status="cargo_fora", detalhe=f"O cargo Ergon {cargo} não é destino de nenhuma linha do de-para de cargos.")
            elif _norm_jornada(jornada) in {_norm_jornada(j) for j in jornadas}:
                item.update(status="no_depara_fora_limite",
                            detalhe=f"O de-para envia a jornada {jornada} ao cargo {cargo}, mas o cargo não a tem cadastrada no período -- cadastrar a jornada no cargo do Ergon.")
            else:
                item.update(status="nao_prevista",
                            detalhe=f"O de-para só envia ao cargo {cargo} as jornadas: {', '.join(jornadas) or '(sem jornada informada)'}.")
        item["status_rotulo"] = STATUS_ROTULO[item["status"]]
        itens.append(item)
    itens.sort(key=lambda x: (-x["linhas"], x["cargo"]))
    return itens


def _outros_itens(projeto_id, item_id, numero_ciclo, servidores):
    """Quantos dos `servidores` também aparecem nas rejeições dos OUTROS itens do mesmo ciclo."""
    if not servidores:
        return 0, []
    rows = db.fetch_all(
        "SELECT i.nome_tabela_legado, i.nome_tabela_destino, r.dados ->> 'MATRICULA' AS matricula, r.dados ->> 'NUMFUNC' AS numfunc "
        "FROM migracao_rejeicoes r JOIN migracao_rejeicoes_cargas k ON k.id = r.carga_id "
        "JOIN itens_migracao i ON i.id = k.item_migracao_id JOIN ciclos_migracao c ON c.id = k.ciclo_migracao_id "
        f"WHERE k.projeto_id = {db.q(projeto_id)} AND k.item_migracao_id <> {db.q(item_id)} "
        f"AND c.numero_ciclo = {db.q(numero_ciclo)}",
        timeout=300,
    )
    achados, por_item = set(), defaultdict(set)
    for r in rows:
        s = _servidor(r)
        if s in servidores:
            achados.add(s)
            por_item[_nome_item(r)].add(s)
    return len(achados), [{"item": k, "servidores": len(v)} for k, v in sorted(por_item.items(), key=lambda kv: -len(kv[1]))]


def analisar(projeto_id, item_migracao_id, numero_ciclo=None):
    item = db.fetch_one(f"SELECT * FROM itens_migracao WHERE id = {db.q(item_migracao_id)}")
    if not item:
        raise AnaliseError("Item de migração não encontrado.")
    ciclos = db.fetch_all(
        "SELECT c.numero_ciclo, bool_or(k.fase = 'fase2_depara') AS f2, bool_or(k.fase = 'fase3_carga_final') AS f3 "
        "FROM migracao_rejeicoes_cargas k JOIN ciclos_migracao c ON c.id = k.ciclo_migracao_id "
        f"WHERE k.projeto_id = {db.q(projeto_id)} AND k.item_migracao_id = {db.q(item_migracao_id)} "
        "GROUP BY c.numero_ciclo ORDER BY c.numero_ciclo DESC"
    )
    if not ciclos:
        raise AnaliseError("Este item ainda não tem nenhuma planilha de rejeições carregada.")
    if numero_ciclo in (None, ""):
        numero_ciclo = ciclos[0]["numero_ciclo"]
    numero_ciclo = int(numero_ciclo)
    if numero_ciclo not in {c["numero_ciclo"] for c in ciclos}:
        raise AnaliseError(f"O ciclo {numero_ciclo} não tem rejeições carregadas para este item.")
    cargas = db.fetch_all(
        "SELECT k.fase, k.nome_arquivo, k.total_linhas, k.criado_em FROM migracao_rejeicoes_cargas k "
        "JOIN ciclos_migracao c ON c.id = k.ciclo_migracao_id "
        f"WHERE k.projeto_id = {db.q(projeto_id)} AND k.item_migracao_id = {db.q(item_migracao_id)} AND c.numero_ciclo = {db.q(numero_ciclo)}"
    )
    cargas_por_fase = {c["fase"]: c for c in cargas}

    rows = _rejeicoes(projeto_id, item_migracao_id, numero_ciclo)
    erros2, serv2, tot2 = _erros_por_fase(rows, F2)
    erros3, serv3, tot3 = _erros_por_fase(rows, F3)

    indice = dp.indice(projeto_id)
    depara_status = dp.status(projeto_id)

    f2 = {}
    for rotulo, aba, tipo, regex, grupos in (
        ("cargo", "cargo", "DP_CARGO_NAO_LOCALIZADO", _RE_CARGO, (1, 2, 3)),
        ("funcao", "funcao", "DP_FUNCAO_NAO_LOCALIZADA", _RE_FUNCAO, (1, 2, 3)),
        ("referencia", "referencia", "DP_REFERENCIA_NAO_LOCALIZADA", _RE_REF, (1, 2)),
    ):
        por = _agrupar_chaves(rows, tipo, regex, grupos)
        itens = _status_f2(indice, aba, por)
        f2[rotulo] = {"aba": aba, "rotulo": dp.ROTULO_ABA[aba], "chaves": len(itens),
                      "linhas": sum(i["linhas"] for i in itens), "resumo": _resumo_status(itens), "itens": itens}
    # jornada legado (sem chave no de-para carregado: só lista) e tipo de cargo (cargo Ergon destino)
    jor = []
    for (j,), g in _agrupar_chaves(rows, "DP_JORNADA_NAO_LOCALIZADA", _RE_JORNADA, (1,)).items():
        jor.append({"jornada": j, "linhas": g["linhas"], "servidores": len(g["serv"])})
    jor.sort(key=lambda x: -x["linhas"])
    f2["jornada"] = {"chaves": len(jor), "linhas": sum(i["linhas"] for i in jor), "itens": jor}
    tc = []
    for (cod,), g in _agrupar_chaves(rows, "DP_TIPO_CARGO_NAO_IDENTIFICADO", _RE_TIPO_CARGO, (1,)).items():
        existe = bool(indice._por_cargo_ergon.get(cod)) if "cargo" in indice.carregadas else None
        tc.append({"cargo_ergon": cod, "linhas": g["linhas"], "servidores": len(g["serv"]), "no_depara": existe})
    tc.sort(key=lambda x: -x["linhas"])
    f2["tipo_cargo"] = {"chaves": len(tc), "linhas": sum(i["linhas"] for i in tc), "itens": tc}

    f3 = {"referencias": _f3_referencias(rows, indice), "jornadas": _f3_jornadas(rows, indice)}
    for k in ("referencias", "jornadas"):
        f3[k + "_resumo"] = _resumo_status(f3[k])

    # servidores que o De-Para barrou por "vínculo não carregado": a causa está em OUTRO item?
    serv_sem_vinculo = {_servidor(r) for r in rows if r["fase"] == F2 and r["tipo_erro_chave"] == "DP_VINCULO_NAO_CARREGADO"} - {None}
    explicados, por_item = _outros_itens(projeto_id, item_migracao_id, numero_ciclo, serv_sem_vinculo)

    ambos, so2, so3 = serv2 & serv3, serv2 - serv3, serv3 - serv2
    resultado = {
        "item": {"id": item["id"], "nome": _nome_item(item)},
        "ciclo": numero_ciclo,
        "ciclos": [{"numero": c["numero_ciclo"], "fase2": bool(c["f2"]), "fase3": bool(c["f3"])} for c in ciclos],
        "fases": {
            F2: {"rotulo": FASE_ROTULO[F2], "carregada": F2 in cargas_por_fase,
                 "arquivo": (cargas_por_fase.get(F2) or {}).get("nome_arquivo"), "linhas": tot2, "servidores": len(serv2)},
            F3: {"rotulo": FASE_ROTULO[F3], "carregada": F3 in cargas_por_fase,
                 "arquivo": (cargas_por_fase.get(F3) or {}).get("nome_arquivo"), "linhas": tot3, "servidores": len(serv3)},
        },
        "funil": {"servidores": len(serv2 | serv3), "ambas": len(ambos), "so_fase2": len(so2), "so_fase3": len(so3)},
        "erros": {F2: erros2, F3: erros3},
        "depara_status": depara_status,
        "fase2": f2,
        "fase3": f3,
        "vinculo_nao_carregado": {"servidores": len(serv_sem_vinculo), "explicados_em_outros_itens": explicados, "itens": por_item},
    }
    resultado["leitura"] = _leitura(resultado)
    return resultado


# ------------------------------------------------------------------ leitura rápida

def _n(v):
    return f"{int(v):,}".replace(",", ".")


def _leitura(r):
    txt = []
    f = r["fases"]
    fu = r["funil"]
    if not f[F2]["carregada"] or not f[F3]["carregada"]:
        faltam = [FASE_ROTULO[x] for x in (F2, F3) if not f[x]["carregada"]]
        txt.append("Falta carregar a planilha de " + " e ".join(faltam) + " deste item/ciclo -- a análise abaixo está incompleta.")
    txt.append(
        f"Ciclo {r['ciclo']} de {r['item']['nome']}: a Fase 2 barrou {_n(f[F2]['linhas'])} linha(s) ({_n(f[F2]['servidores'])} servidor(es)) e a Fase 3 "
        f"rejeitou {_n(f[F3]['linhas'])} linha(s) ({_n(f[F3]['servidores'])} servidor(es)). Ao todo são {_n(fu['servidores'])} servidor(es) afetados: "
        f"{_n(fu['ambas'])} nas duas fases, {_n(fu['so_fase2'])} só na Fase 2 e {_n(fu['so_fase3'])} só na Fase 3."
    )
    for fase in (F2, F3):
        e = r["erros"][fase]
        if e:
            top = e[0]
            txt.append(f"{FASE_ROTULO[fase]}: o erro mais frequente é {top['chave']} ({_n(top['qtd'])} linhas, {top['pct']}%).")
    vn = r["vinculo_nao_carregado"]
    if vn["servidores"]:
        sobra = vn["servidores"] - vn["explicados_em_outros_itens"]
        txt.append(
            f"{_n(vn['servidores'])} servidor(es) foram barrados por \"vínculo não carregado\": {_n(vn['explicados_em_outros_itens'])} aparecem nas rejeições de outro item deste ciclo "
            f"e {_n(sobra)} não têm rejeição em lugar nenhum -- o vínculo simplesmente não entrou na carga (conferir o filtro/extração do item de vínculos)."
        )
    sem = [a["rotulo"] for a in r["depara_status"] if not a["carregada"]]
    for chave in ("cargo", "funcao", "referencia"):
        b = r["fase2"][chave]
        if not b["chaves"]:
            continue
        if f"{b['rotulo']}" in sem:
            txt.append(f"{b['rotulo']}: {_n(b['chaves'])} chave(s) rejeitada(s) na Fase 2 ({_n(b['linhas'])} linhas), mas o de-para dessa aba não está carregado.")
            continue
        partes = [f"{_n(s['chaves'])} {s['rotulo'].lower()}" for s in b["resumo"]]
        txt.append(f"{b['rotulo']} (Fase 2): {_n(b['chaves'])} chave(s) distintas ({_n(b['linhas'])} linhas) -- " + "; ".join(partes) + ".")
    for chave, nome in (("referencias", "referência salarial fora dos limites do cargo"), ("jornadas", "jornada não cadastrada no cargo")):
        its = r["fase3"][chave]
        if its:
            partes = [f"{_n(s['chaves'])} {s['rotulo'].lower()}" for s in r["fase3"][chave + "_resumo"]]
            txt.append(f"Fase 3, {nome}: {_n(len(its))} combinação(ões) cargo/{'ref.' if chave == 'referencias' else 'jornada'} -- " + "; ".join(partes) + ".")
    return txt


# ------------------------------------------------------------------ exportação das pendências

def pendencias_xlsx(resultado):
    """XLSX com tudo o que precisa entrar/ajustar no de-para (uma aba por tipo de pendência)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook()
    wb.remove(wb.active)

    def aba(nome, cab, linhas):
        ws = wb.create_sheet(nome[:31])
        ws.append(cab)
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1F4E78")
        for l in linhas:
            ws.append(l)
        ws.freeze_panes = "A2"
        for i, w in enumerate([max(len(str(c.value or "")) for c in col) for col in ws.columns], start=1):
            ws.column_dimensions[ws.cell(1, i).column_letter].width = min(max(w + 2, 10), 70)

    f2 = resultado["fase2"]
    for chave, titulo in (("cargo", "F2 Cargo"), ("funcao", "F2 Função")):
        aba(titulo, ["Empresa", "Código legado", "Tabela (REF)", "Linhas", "Servidores", "Situação no de-para", "Detalhe"],
            [[i["emp"], i["cod"], i["tabela"], i["linhas"], i["servidores"], i["status_rotulo"], i["detalhe"]] for i in f2[chave]["itens"]])
    aba("F2 Referência", ["Empresa legado", "Tabela (REF)", "Linhas", "Servidores", "Situação no de-para", "Detalhe"],
        [[i["emp"], i["tabela"], i["linhas"], i["servidores"], i["status_rotulo"], i["detalhe"]] for i in f2["referencia"]["itens"]])
    aba("F2 Jornada", ["Jornada legado", "Linhas", "Servidores"], [[i["jornada"], i["linhas"], i["servidores"]] for i in f2["jornada"]["itens"]])
    aba("F2 Tipo de cargo", ["Cargo Ergon", "Linhas", "Servidores", "É destino no de-para de cargos?"],
        [[i["cargo_ergon"], i["linhas"], i["servidores"], {True: "sim", False: "não", None: "de-para não carregado"}[i["no_depara"]]] for i in f2["tipo_cargo"]["itens"]])
    f3 = resultado["fase3"]
    aba("F3 Referência x cargo", ["Erro", "Cargo Ergon", "Referência", "Linhas", "Servidores", "Situação", "Detalhe"],
        [[i["erro"], i["cargo"], i["referencia"], i["linhas"], i["servidores"], i["status_rotulo"], i["detalhe"]] for i in f3["referencias"]])
    aba("F3 Jornada x cargo", ["Cargo Ergon", "Jornada", "Linhas", "Servidores", "Situação", "Detalhe"],
        [[i["cargo"], i["jornada"], i["linhas"], i["servidores"], i["status_rotulo"], i["detalhe"]] for i in f3["jornadas"]])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
