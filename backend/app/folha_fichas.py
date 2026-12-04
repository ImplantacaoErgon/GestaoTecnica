"""
180ª rodada — aba "Comparar Fichas" (menu Folha de Pagamento): motor da
comparação entre a ficha financeira do Consist (legado) e a do Ergon.

POR QUE NÃO É SÓ "A PROCEDURE EM PYTHON"
-----------------------------------------
A procedure TPCR_COMPARA_FOLHA (Oracle) compara UMA verba do Consist com UMA
rubrica do Ergon por vez: cada par (verba, rubrica) do de-para vira uma linha, e
o valor da rubrica inteira é jogado contra o valor de cada verba. Quando uma
verba do Consist foi dividida em 2-3 rubricas no Ergon (ex.: verba 0141 ->
rubricas 0326/0327/0341, conforme o órgão) ou quando várias verbas viraram uma
rubrica só, isso gera divergência falsa — e a procedure acabou acumulando uma
lista de exceções fixas (os `wGrava := 'N'`) pra esconder esses casos.

Aqui, por servidor, as verbas e rubricas que se relacionam pelo de-para formam
um GRUPO DE EQUIVALÊNCIA (componente conexo do grafo verba <-> rubrica,
restrito ao que o servidor realmente tem) e o grupo é comparado pela SOMA dos
dois lados. Uma divergência só aparece quando o total do grupo difere —
independe de qual das rubricas "absorveu" o valor.

Sobre cada divergência o motor ainda tenta explicar a CAUSA (ver
_diagnosticar): arredondamento, proporção fixa (ex.: Ergon = 50% do Consist),
referência/percentual diferente, de-para possivelmente trocado (valor idêntico
em outra rubrica sem par), diferenças que se compensam, e "efeito cascata" —
usando as dependências que a própria ficha do Ergon informa
(ITENS_COMP_CALC) pra separar a CAUSA RAIZ dos reflexos. As fórmulas dos fontes
da folha (.cpp) entram como contexto (atributos exigidos, condições).

Regras herdadas da procedure (todas configuráveis nas constantes abaixo):
tolerância de R$ 0,05, só COD_CALC 1/7 (folha mensal), rubrica 00022 é somada
na 00021, e verbas do grupo "Consignações" não são comparadas. As exceções que
dependem de cadastro (órgão, tipo de evento, categoria do cargo) NÃO são
replicadas — a ficha não traz esses dados.
"""
import re
from collections import defaultdict

from . import db
from . import folha_fichas_cadastro as cadastro
from . import folha_fichas_regras as regras_proc
from . import folha_fichas_rejeicoes as rejeicoes

TOLERANCIA = 0.05
ESCOPO_COD_CALC = (1, 7)
FUNDIR_RUBRICA = {"00022": "00021"}          # rubrica -> rubrica em que o valor é somado
GRUPOS_NAO_COMPARADOS = {"consignações", "consignacoes"}
BALDES = 12                                   # o processamento anda por pedaços de numfunc (memória)

S_OK = "NÃO DIVERGENTE"
S_NAO_CALC = "RUBRICA SIGEP NÃO CALCULADA"
S_NAO_PROG = "RUBRICA SIGEP NÃO PROGRAMADA"
S_CONSIST_MAIOR = "RUBRICA CONSIST A MAIOR"
S_ERGON_MAIOR = "RUBRICA SIGEP A MAIOR"
S_AUSENTE_CONSIST = "RUBRICA CONSIST AUSENTE FF"
S_VERBA_SEM_DEPARA = "VERBA CONSIST SEM DE-PARA"
S_RUBRICA_SEM_DEPARA = "RUBRICA ERGON SEM DE-PARA"
S_SEM_FICHA_CONSIST = "SEM FICHA NO CONSIST"
S_SEM_FICHA_ERGON = "SEM FICHA NO ERGON"
S_NAO_MIGRADO = "VÍNCULO NÃO MIGRADO"
S_NAO_COMPARADA = "NÃO COMPARADA (REGRA)"


# Situações que contam como DIVERGÊNCIA de valor. As demais não-OK ("sem de-para",
# "sem ficha", "não migrado") são ESTRUTURAIS: ficam visíveis (aba Cobertura),
# mas não entram na contagem/soma de divergências nem no ranking padrão.
SIT_DIVERGENTES = (S_NAO_CALC, S_NAO_PROG, S_CONSIST_MAIOR, S_ERGON_MAIOR, S_AUSENTE_CONSIST)
SIT_ESTRUTURAIS = (S_VERBA_SEM_DEPARA, S_RUBRICA_SEM_DEPARA, S_SEM_FICHA_CONSIST, S_SEM_FICHA_ERGON, S_NAO_MIGRADO)


def _sql_in(lista):
    return "(" + ",".join(db.q(x) for x in lista) + ")"


class FolhaFichasError(Exception):
    pass


# ----------------------------------------------------------------- utilidades

def _r2(x):
    return round(float(x) + 0.0, 2)


def _fmt(v):
    """1234.5 -> '1.234,50' (pra mensagens de diagnóstico)."""
    s = f"{abs(float(v)):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("-" if v < 0 else "") + s


def normalizar_mesano(v):
    """'2026-11', '2026-11-01', '11/2026', '01/11/2026' -> '2026-11-01'."""
    v = (v or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})(?:-\d{2})?$", v)
    if m:
        return f"{m.group(1)}-{m.group(2)}-01"
    m = re.match(r"^(?:\d{1,2}/)?(\d{1,2})/(\d{2,4})$", v)
    if m:
        ano = int(m.group(2))
        ano += 2000 if ano < 100 else 0
        return f"{ano:04d}-{int(m.group(1)):02d}-01"
    raise FolhaFichasError(f"Competência inválida: '{v}'.")


# ------------------------------------------------------------ índice do de-para

class IndiceDepara:
    def __init__(self, linhas):
        self.por_verba = defaultdict(set)      # "07 00054" -> {rubricas}
        self.rub_verbas = defaultdict(set)     # rubrica -> {"07 00054"}
        self.info_verba = {}                   # "07 00054" -> {nome, grupo, fato_origem, atributos}
        for l in linhas:
            ev, rub = l["empresa_verba"], l["rubrica_ergon"]
            self.por_verba[ev].add(rub)
            self.rub_verbas[rub].add(ev)
            iv = self.info_verba.setdefault(ev, {"nome": l.get("nome_verba"), "grupo": l.get("grupo"),
                                                 "fato_origem": set(), "atributos": set()})
            if l.get("fato_origem"):
                iv["fato_origem"].add(l["fato_origem"])
            if l.get("atributo"):
                iv["atributos"].add(l["atributo"])

    def nao_comparada(self, ev):
        g = (self.info_verba.get(ev) or {}).get("grupo") or ""
        return g.strip().lower() in GRUPOS_NAO_COMPARADOS


# ------------------------------------------------------------- núcleo (puro)

def uf_tem_rubrica(uf, ev):
    """A verba ainda tem alguma rubrica ligada a ela no agrupamento (depois de tirar os pares excluídos)?"""
    raiz = uf.find(("V", ev))
    return any(no[0] == "R" and uf.find(no) == raiz for no in list(uf.p))


class _UF:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


_PERCENTUAL = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_PROPORCOES = [(0.5, "50%"), (2.0, "o dobro"), (1 / 3, "1/3"), (3.0, "o triplo"), (2 / 3, "2/3"),
               (1.5, "150%"), (0.25, "25%"), (4.0, "o quádruplo"), (0.75, "75%")]


def _proporcao(consist, ergon):
    """Se ergon/consist é uma fração "redonda" (ou k/30 dias) devolve o texto."""
    if consist <= 0 or ergon <= 0:
        return None
    r = ergon / consist
    for alvo, nome in _PROPORCOES:
        if abs(r - alvo) / alvo <= 0.003:
            return f"O valor do Ergon é {nome} do Consist (razão {r:.4f}) — proporção fixa; verifique jornada, dias ou percentual aplicado."
    for k in range(1, 30):
        alvo = k / 30
        if abs(r - alvo) / alvo <= 0.002:
            return f"O valor do Ergon é {k}/30 do Consist (razão {r:.4f}) — parece proporcional a {k} dias do mês."
    return None


def comparar_pessoa(consist, ergon, idx, formulas, presenca, tem_numfunc=True, cad=None, ctx=None, regras=None):
    """Compara UM servidor.

    consist: [{empresa, codigo, tipo, valor, ref}] — por verba (já somado)
    ergon:   [{rubrica, vd('P'|'D'), valor, info, deps:set}] — por rubrica (já somado)
    formulas: {rubrica: {...}} dos fontes (pode ser vazio)
    presenca: 'ambos' | 'so_consist' | 'so_ergon'
    cad/ctx: cadastro do servidor no Ergon e contexto da competência (folha_fichas_cadastro) — opcionais
    regras: contexto das regras da procedure (folha_fichas_regras.contexto_regras) — opcional; com ele as
            rubricas que a procedure não compara (wGrava='N') saem da comparação, com o motivo
    Devolve lista de grupos (dicts) com situação/causa."""
    er = {}
    for e in ergon:
        er[e["rubrica"]] = {**e, "deps": set(e["deps"])}

    rub_excl, par_excl = regras_proc.exclusoes(regras) if regras else ({}, {})
    # a 00022 é somada na 00021: se a 00021 não é comparada, a 00022 também não
    for de, para in FUNDIR_RUBRICA.items():
        if para in rub_excl:
            rub_excl.setdefault(de, rub_excl[para])
    par_tocados = {}          # (verba, rubrica) da regra que existem na ficha desta pessoa -> motivo

    uf = _UF()
    # 00022 é somada na 00021 (regra da procedure): as duas entram no MESMO
    # grupo, então o valor da 00022 conta pro grupo da 00021 mesmo que a 00021
    # não tenha linha própria na ficha.
    for de, para in FUNDIR_RUBRICA.items():
        if de in er:
            uf.union(("R", de), ("R", para))
    verbas = {}
    for c in consist:
        ev = f"{c['empresa']} {c['codigo']}"
        verbas[ev] = c
        uf.find(("V", ev))
        cod5 = c["codigo"].zfill(5)
        for r in idx.por_verba.get(ev, ()):
            if (cod5, r) in par_excl:                 # o par verba x rubrica não é comparado: não liga os dois
                par_tocados[(ev, r)] = par_excl[(cod5, r)]
                continue
            uf.union(("V", ev), ("R", r))
    for r in er:
        uf.find(("R", r))

    comps = defaultdict(lambda: {"V": [], "R": []})
    for no in list(uf.p):
        comps[uf.find(no)][no[0]].append(no[1])

    grupos = []
    verba_par_excl = {}       # verba -> motivo, quando TODAS as rubricas dela foram excluídas por par
    for (ev, r), m in par_tocados.items():
        if not uf_tem_rubrica(uf, ev):
            verba_par_excl.setdefault(ev, m)
    rub_par_excl = {}         # rubrica ficou sem verba só por causa da exclusão do par
    for (ev, r), m in par_tocados.items():
        rub_par_excl.setdefault(r, m)
    for comp in comps.values():
        vs = sorted(comp["V"])
        rs_todas = sorted(comp["R"])
        # rubricas que a procedure não compara saem do valor do Ergon (a linha nem é gravada)
        rs = [r for r in rs_todas if r not in rub_excl]
        vals_c = [verbas[v] for v in vs]
        vc = _r2(sum(x["valor"] for x in vals_c))
        ve = _r2(sum(er[r]["valor"] for r in rs if r in er))
        motivo_regra = None
        if rs_todas and not rs:
            motivo_regra = rub_excl[rs_todas[0]]
            rs = rs_todas
            ve = _r2(sum(er[r]["valor"] for r in rs if r in er))
        elif not vs and rs_todas and all(r in rub_par_excl for r in rs_todas):
            motivo_regra = rub_par_excl[rs_todas[0]]
        elif vs and not rs_todas and all(v in verba_par_excl for v in vs):
            motivo_regra = verba_par_excl[vs[0]]
        if vc == 0 and ve == 0:
            continue
        # tipo
        if vals_c:
            pc = sum(x["valor"] for x in vals_c if x["tipo"] == "P")
            tipo = "P" if pc * 2 >= sum(x["valor"] for x in vals_c) else "D"
        else:
            tipo = er[next(r for r in rs if r in er)]["vd"]
        dif = _r2(vc - ve)
        ignorado = any(idx.nao_comparada(v) for v in vs)

        sem_depara_verba = bool(vs) and not rs and motivo_regra is None
        sem_depara_rubrica = (not vs) and all(not idx.rub_verbas.get(r) for r in rs)
        if motivo_regra:
            sit = S_NAO_COMPARADA
        elif sem_depara_verba:
            sit = S_VERBA_SEM_DEPARA
        elif sem_depara_rubrica:
            sit = S_RUBRICA_SEM_DEPARA
        elif abs(dif) <= TOLERANCIA:
            sit = S_OK
        elif dif > 0:
            sit = S_NAO_CALC if ve == 0 else S_CONSIST_MAIOR
            # "não programada": nenhuma fórmula nos fontes E o de-para também não diz
            # de onde a verba vem (atributo, evento de cargo, movimento...) — sem
            # nada que pudesse calculá-la. Com origem conhecida, é "não calculada".
            if sit == S_NAO_CALC and formulas and not any(r in formulas for r in rs) and not any(
                    idx.info_verba.get(v, {}).get("fato_origem") or idx.info_verba.get(v, {}).get("atributos") for v in vs):
                sit = S_NAO_PROG
        else:
            sit = S_AUSENTE_CONSIST if vc == 0 else S_ERGON_MAIOR
        # 183ª: rubrica sem fórmula programada (FORMULAS do Ergon) = NÃO PROGRAMADA em qualquer linha divergente (como a procedure)
        if (formulas and rs and not motivo_regra and sit in (S_NAO_CALC, S_CONSIST_MAIOR, S_ERGON_MAIOR, S_AUSENTE_CONSIST)
                and not any(r in formulas for r in rs)):
            sit = S_NAO_PROG
        if motivo_regra:
            pass
        elif presenca == "so_ergon":
            sit = S_SEM_FICHA_CONSIST if sit != S_RUBRICA_SEM_DEPARA else sit
        elif presenca == "so_consist":
            sit = S_NAO_MIGRADO if not tem_numfunc else S_SEM_FICHA_ERGON
            if sem_depara_verba:
                sit = S_VERBA_SEM_DEPARA
        chave = ("V:" + vs[0]) if (sem_depara_verba or (vs and not rs)) else ("R:" + ",".join(rs))
        grupos.append({
            "chave": chave, "tipo": tipo,
            "verbas": ",".join(v.split(" ")[1] for v in vs),
            "rubricas": ",".join(rs),
            "_vs": vs, "_rs": rs,
            "valor_consist": vc, "valor_ergon": ve, "dif": dif,
            "situacao": sit, "ignorado": ignorado or bool(motivo_regra),
            "causa": "REGRA_PROCEDURE" if motivo_regra else None,
            "causa_texto": f"Não comparada — regra da procedure: {motivo_regra}." if motivo_regra else None,
            "vantagem": None, "tem_atributo": None,
        })

    _diagnosticar(grupos, verbas, er, idx, formulas, presenca, cad, ctx, tem_numfunc)
    grupos.sort(key=lambda g: (0 if g["tipo"] == "P" else 1, g["rubricas"] or g["verbas"]))
    for i, g in enumerate(grupos):
        g["ordem"] = i
    return grupos


# Ordem de relevância da causa PRINCIPAL (a lista completa de dicas vai em causa_texto).
# O cadastro (evento/atributo) vem antes das causas genéricas: "sem atributo" explica
# melhor uma rubrica "não calculada" do que o próprio "não calculada".
_PRIORIDADE = ["DE_PARA_TROCADO", "REGRA_OUTRA_RUBRICA", "VINCULO_DESLIGADO", "REJEICAO_MIGRACAO", "SEM_EVENTO_CARGO", "CASCATA", "SEM_PROVIMENTO", "SEM_DESIGNACAO",
               "ATRIBUTO_DUPLICADO", "SEM_ATRIBUTO", "ATRIBUTO_FORA_VIGENCIA", "ATRIBUTO_OUTRA_VARIANTE", "ATRIBUTO_PARAMETRO", "ATRIBUTO_SO_ERGON",
               "REFERENCIA", "PROPORCAO", "ARREDONDAMENTO", "COMPENSACAO", "ATRIBUTO_SEM_CALCULO", "NAO_PROGRAMADA",
               "NAO_CALCULADA", "SEM_FICHA_COM_CADASTRO", "AUSENTE_CONSIST", "ATRIBUTO_OK", "RAIZ"]


def _diagnosticar(grupos, verbas, er, idx, formulas, presenca, cad=None, ctx=None, tem_numfunc=True):
    divergentes = [g for g in grupos if g["situacao"] not in (S_OK,) and not g["ignorado"]]
    if not divergentes:
        return
    grupo_da_rubrica = {}
    for g in grupos:
        for r in g["_rs"]:
            grupo_da_rubrica[r] = g

    def _eh_div(g):
        return g["situacao"] != S_OK and not g["ignorado"]

    estruturais = (S_VERBA_SEM_DEPARA, S_RUBRICA_SEM_DEPARA, S_NAO_MIGRADO, S_SEM_FICHA_ERGON, S_SEM_FICHA_CONSIST)
    for g in divergentes:
        dicas = []
        vc, ve, dif = g["valor_consist"], g["valor_ergon"], g["dif"]
        rs = g["_rs"]
        rot_rubs = ", ".join(rs)

        if g["situacao"] in estruturais:
            if g["situacao"] == S_VERBA_SEM_DEPARA:
                dicas.append(("DE_PARA", "A verba existe na ficha do Consist mas não tem rubrica correspondente no de-para — falta mapear ou a verba não deve migrar."))
            elif g["situacao"] == S_RUBRICA_SEM_DEPARA:
                dicas.append(("DE_PARA", "A rubrica existe na ficha do Ergon mas nenhuma verba do Consist aponta pra ela no de-para (rubrica só do Ergon, ou de-para incompleto)."))
            elif g["situacao"] == S_NAO_MIGRADO:
                dicas.append(("DE_PARA", "Servidor da ficha do Consist ainda sem NUMFUNC/NUMVINC no Ergon — vínculo não migrado."))
            elif g["situacao"] == S_SEM_FICHA_ERGON:
                dicas.append(("DE_PARA", "Servidor migrado, mas sem ficha financeira calculada no Ergon nesta competência."))
            else:
                dicas.append(("DE_PARA", "Servidor com ficha no Ergon e sem nenhuma linha de proventos/descontos no Consist (escopo de cálculo 1/7)."))
        else:
            ad = abs(dif)
            # --- arredondamento
            if TOLERANCIA < ad <= 1.00 and vc > 0 and ve > 0:
                dicas.append(("ARREDONDAMENTO", f"Diferença de R$ {_fmt(ad)} — provável arredondamento/truncamento entre os dois cálculos."))
            # --- proporção fixa
            p = _proporcao(vc, ve)
            if p:
                dicas.append(("PROPORCAO", p))
            # --- referência (só quando o Ergon informa percentual)
            if len(g["_vs"]) == 1 and len(rs) >= 1:
                c = verbas[g["_vs"][0]]
                infos = " ".join((er[r].get("info") or "") for r in rs if r in er)
                mp = _PERCENTUAL.search(infos)
                ref_c = c.get("ref")
                if mp and ref_c and ref_c > 0 and vc > 0 and ve > 0:
                    ref_e = float(mp.group(1))
                    if abs(ref_c - ref_e) > 0.011:
                        dicas.append(("REFERENCIA", f"Percentual diferente: Consist {_fmt(ref_c)}% × Ergon {_fmt(ref_e)}%."))
                    else:
                        base_c, base_e = vc * 100 / ref_c, ve * 100 / ref_e
                        dicas.append(("REFERENCIA", f"Mesmo percentual ({_fmt(ref_e)}%): a diferença vem da BASE de cálculo — implícita R$ {_fmt(base_c)} no Consist × R$ {_fmt(base_e)} no Ergon."))
            # --- valor idêntico em outro grupo sem par (de-para possivelmente trocado)
            if g["situacao"] in (S_NAO_CALC, S_NAO_PROG, S_AUSENTE_CONSIST):
                alvo = vc if ve == 0 else ve
                for o in grupos:
                    if o is g or o["ignorado"] or o["tipo"] != g["tipo"]:
                        continue
                    if g["situacao"] in (S_NAO_CALC, S_NAO_PROG):
                        if o["valor_consist"] == 0 and abs(o["valor_ergon"] - alvo) <= TOLERANCIA and o["valor_ergon"] > 0:
                            dicas.append(("DE_PARA_TROCADO", f"Valor idêntico (R$ {_fmt(alvo)}) ao da rubrica {o['rubricas']} do Ergon, que não tem verba correspondente no Consist — possível de-para trocado ou rubrica errada."))
                            break
                    else:
                        if o["valor_ergon"] == 0 and abs(o["valor_consist"] - alvo) <= TOLERANCIA and o["valor_consist"] > 0:
                            dicas.append(("DE_PARA_TROCADO", f"Valor idêntico (R$ {_fmt(alvo)}) ao da verba {o['verbas']} do Consist, que não foi calculada no Ergon — possível de-para trocado."))
                            break
            # --- o mesmo valor está num grupo que a procedure NÃO compara para este servidor (regra) — de-para x regra
            if g["situacao"] in (S_NAO_CALC, S_NAO_PROG, S_AUSENTE_CONSIST):
                for o in grupos:
                    if o is g or o["causa"] != "REGRA_PROCEDURE" or o["tipo"] != g["tipo"]:
                        continue
                    if vc == 0 and o["valor_consist"] > 0 and abs(o["valor_consist"] - ve) <= TOLERANCIA:
                        dicas.append(("REGRA_OUTRA_RUBRICA", f"O Ergon pagou R$ {_fmt(ve)} em {rot_rubs}, valor idêntico ao da verba {o['verbas']} do Consist — que a procedure NÃO compara para este servidor "
                                      f"(o de-para leva essa verba para {o['rubricas'] or 'rubricas que a regra exclui'}). Provável: para este tipo de servidor o Ergon paga em outra rubrica — o de-para precisa prever esse caso."))
                        break
                    if ve == 0 and o["valor_ergon"] > 0 and abs(o["valor_ergon"] - vc) <= TOLERANCIA:
                        dicas.append(("REGRA_OUTRA_RUBRICA", f"O Ergon pagou R$ {_fmt(vc)} na rubrica {o['rubricas']}, que a procedure NÃO compara para este servidor, e o Consist pagou o mesmo valor em {g['verbas']} — "
                                      "o de-para não leva essa verba para a rubrica que o Ergon usa neste caso."))
                        break
            # --- compensação com outro grupo
            for o in divergentes:
                if o is g or o["tipo"] != g["tipo"] or o["situacao"] in estruturais:
                    continue
                if g["dif"] * o["dif"] < 0 and abs(g["dif"] + o["dif"]) <= TOLERANCIA and abs(g["dif"]) > 1:
                    dicas.append(("COMPENSACAO", f"Compensa com {o['rubricas'] or o['verbas']} (diferença oposta de R$ {_fmt(abs(o['dif']))}) — o total do servidor bate; provável valor lançado na rubrica errada."))
                    break
            # --- cascata x causa raiz (dependências informadas pela ficha do Ergon)
            deps = set()
            for r in rs:
                if r in er:
                    deps |= er[r]["deps"]
            deps -= set(rs)
            if deps:
                pais = {id(grupo_da_rubrica[d]): grupo_da_rubrica[d] for d in deps if d in grupo_da_rubrica and grupo_da_rubrica[d] is not g}
                pais_div = [p for p in pais.values() if _eh_div(p)]
                if pais_div:
                    rot = ", ".join(sorted({(p["rubricas"] or p["verbas"]) for p in pais_div}))
                    dicas.append(("CASCATA", f"Efeito cascata: esta rubrica é calculada a partir de {rot}, que também diverge — corrija a origem primeiro."))
                elif pais:
                    dicas.append(("RAIZ", "Causa raiz provável: as rubricas de entrada do cálculo ({}) batem com o Consist.".format(
                        ", ".join(sorted({(p['rubricas'] or p['verbas']) for p in pais.values()})))))
                else:
                    dicas.append(("RAIZ", f"Composição do cálculo no Ergon: {', '.join(sorted(deps))} (bases/rubricas não comparáveis)."))
            # --- regra de cálculo (fontes)
            if g["situacao"] in (S_NAO_CALC, S_NAO_PROG):
                if g["situacao"] == S_NAO_PROG:
                    dicas.append(("NAO_PROGRAMADA", f"Não há fórmula (PER/TOT/LIQ) para {rot_rubs} nos fontes da folha e o de-para não indica atributo, evento ou movimento de origem — a rubrica provavelmente ainda não foi programada."))
                else:
                    fs = [formulas[r] for r in rs if r in formulas]
                    fatos = sorted({f for v in g["_vs"] for f in idx.info_verba.get(v, {}).get("fato_origem", ())})
                    atrs = sorted({a for v in g["_vs"] for a in idx.info_verba.get(v, {}).get("atributos", ())})
                    partes = ["O Ergon não calculou."]
                    if atrs:
                        partes.append(f"No de-para a verba migra como ATRIBUTO ({', '.join(atrs)}) — confira se o servidor recebeu esse atributo na migração, com valor e vigência da competência.")
                    elif fatos:
                        partes.append("No de-para a origem da verba é " + ", ".join(fatos).lower() + " — confira se esse dado foi migrado para o servidor.")
                    if fs:
                        atr = sorted({a for f in fs for a in f["atributos"]})
                        if atr:
                            partes.append(f"A fórmula de {rot_rubs} nos fontes exige o(s) atributo(s): {', '.join(atr)}.")
                        elif fs[0]["condicoes"]:
                            partes.append(f"A fórmula de {rot_rubs} nos fontes depende de: " + "; ".join(fs[0]["condicoes"][:3]) + ".")
                    elif formulas:
                        partes.append(f"{rot_rubs} não tem fórmula própria nos fontes — é calculada pelo padrão de vantagem/atributo.")
                    dicas.append(("NAO_CALCULADA", " ".join(partes)))
            elif g["situacao"] == S_AUSENTE_CONSIST:
                dicas.append(("AUSENTE_CONSIST", "O Ergon pagou e o Consist não — confira se a regra do Ergon deveria se aplicar a este servidor."))
        # cadastro do Ergon (evento de cargo + atributo): vem na frente, é a evidência mais forte
        if cad is not None and ctx is not None:
            d_cad, vant, tem_atr = cadastro.diagnosticar_cadastro(g, verbas, idx, cad, ctx, presenca, tem_numfunc)
            g["vantagem"], g["tem_atributo"] = vant, tem_atr
            dicas = d_cad + dicas
        if not dicas:
            continue
        causas = [c for c, _ in dicas]
        principal = next((c for c in _PRIORIDADE if c in causas), causas[0])
        g["causa"] = principal
        g["causa_texto"] = " • ".join(t for _, t in dicas)


# ---------------------------------------------------------- orquestração (DB)

def _pessoa_id(numfunc, numvinc, matricula, numpens=0):
    """"nf/nv" (servidor), "nf/nv/np" (pensionista) ou "M:matrícula" (ficha sem vínculo no Ergon)."""
    if numfunc is not None:
        base = f"{numfunc}/{numvinc if numvinc is not None else 0}"
        return f"{base}/{int(numpens)}" if numpens else base
    return f"M:{matricula or ''}"


def _carregar_depara(projeto_id):
    return db.fetch_all(
        "SELECT empresa_verba, rubrica_ergon, nome_verba, grupo, fato_origem, atributo "
        f"FROM ff_depara WHERE projeto_id = {db.q(projeto_id)}"
    )


def _carregar_formulas(projeto_id):
    rows = db.fetch_all(
        "SELECT rubrica, nome, atributos, condicoes, rubricas_ref "
        f"FROM ff_formulas WHERE projeto_id = {db.q(projeto_id)}"
    )
    return {r["rubrica"]: r for r in rows}


def _esc(v):
    if v is None or v == "":
        return "\\N"
    return str(v).replace("\\", "\\\\").replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _cadastro_carregado(projeto_id):
    """Quantas linhas de cada tabela do cadastro do Ergon o projeto tem (0 se a migração 050 ainda não rodou)."""
    pid = db.q(projeto_id)
    try:
        return db.fetch_one(
            f"SELECT (SELECT count(*) FROM ff_cad_funcionarios WHERE projeto_id = {pid}) AS funcionarios, "
            f"(SELECT count(*) FROM ff_cad_vinculos WHERE projeto_id = {pid}) AS vinculos, "
            f"(SELECT count(*) FROM ff_cad_eventos WHERE projeto_id = {pid}) AS eventos, "
            f"(SELECT count(*) FROM ff_cad_vantagens WHERE projeto_id = {pid}) AS vantagens, "
            f"(SELECT count(*) FROM ff_cad_pensionistas WHERE projeto_id = {pid}) AS pensionistas, "
            f"(SELECT count(*) FROM ff_cad_tipos_evento WHERE projeto_id = {pid}) AS tipos_evento, "
            + (f"(SELECT count(*) FROM ff_cad_setores WHERE projeto_id = {pid}) AS setores, " if _tabela_existe("ff_cad_setores") else "0 AS setores, ")
            + (f"(SELECT count(*) FROM ff_cad_cargos WHERE projeto_id = {pid}) AS cargos" if _tabela_existe("ff_cad_cargos") else "0 AS cargos"))
    except db.DbError:
        return {"funcionarios": 0, "vinculos": 0, "eventos": 0, "vantagens": 0, "pensionistas": 0, "tipos_evento": 0, "setores": 0, "cargos": 0}


def _tabela_existe(nome):
    try:
        return bool((db.fetch_one(f"SELECT to_regclass({db.q(nome)}) IS NOT NULL AS ok") or {}).get("ok"))
    except db.DbError:
        return False


def _coluna_existe(tabela, coluna):
    try:
        return (db.fetch_one("SELECT count(*) AS n FROM information_schema.columns "
                             f"WHERE table_name = {db.q(tabela)} AND column_name = {db.q(coluna)}") or {}).get("n", 0) > 0
    except db.DbError:
        return False


def _tem_colunas_novas():
    """A migração 050 acrescenta colunas em ff_grupos/ff_pessoas; sem ela o motor grava no formato antigo."""
    try:
        r = db.fetch_one("SELECT count(*) AS n FROM information_schema.columns "
                         "WHERE table_name IN ('ff_grupos', 'ff_pessoas') AND column_name IN ('tem_atributo', 'tem_evento', 'numpens')")
        return (r or {}).get("n", 0) >= 3
    except db.DbError:
        return False


def _modo_atributos(projeto_id, mesano, ini, fim):
    """Pra cada vantagem do de-para: o parâmetro migrado (VALOR) costuma ser igual à REFERÊNCIA do Consist
    ('ref') ou ao VALOR em R$ ('valor')? Só quando >= 60% dos servidores seguem a mesma relação o motor aponta
    'parâmetro diferente' — senão (ex.: VALOR = nº de quinquênios, referência = percentual) não há como afirmar."""
    pid, md = db.q(projeto_id), db.q(mesano)
    rows = db.fetch_all(f"""
        WITH dp AS (SELECT DISTINCT empresa_verba, atributo FROM ff_depara
                    WHERE projeto_id = {pid} AND atributo IS NOT NULL AND atributo <> ''),
        c AS (SELECT numfunc, numvinc, empresa || ' ' || codigo AS ev, sum(valor) AS valor, max(referencia) AS ref
              FROM ff_consist WHERE projeto_id = {pid} AND mesano = {md}::date AND numfunc IS NOT NULL
              GROUP BY numfunc, numvinc, empresa, codigo),
        j AS (SELECT dp.atributo, c.valor, c.ref, v.valor AS pv
              FROM c JOIN dp ON dp.empresa_verba = c.ev
              JOIN ff_cad_vantagens v ON v.projeto_id = {pid} AND v.numfunc = c.numfunc AND v.numvinc = c.numvinc
                   AND v.vantagem = dp.atributo AND v.valor IS NOT NULL
                   AND (v.dtini IS NULL OR v.dtini <= {db.q(fim)}::date) AND (v.dtfim IS NULL OR v.dtfim >= {db.q(ini)}::date))
        SELECT atributo, count(*) AS n,
               count(*) FILTER (WHERE ref IS NOT NULL AND abs(pv - ref) < 0.0051) AS n_ref,
               count(*) FILTER (WHERE abs(pv - valor) <= 0.05) AS n_valor
        FROM j GROUP BY atributo""")
    modos = {}
    for r in rows:
        n = r["n"] or 0
        if n < 5:
            continue
        pr, pv = r["n_ref"] / n, r["n_valor"] / n
        if max(pr, pv) >= cadastro.LIMIAR_MODO_ATRIBUTO:
            modos[r["atributo"]] = {"modo": "ref" if pr >= pv else "valor", "pct": 100 * max(pr, pv), "n": n}
    return modos


def _tipos_evento(projeto_id):
    """TIPOEVENTO (maiúsculo) -> NATUREZA_PRINCIPAL, da planilha de tipos de evento (opcional)."""
    return {r["tipoevento"].strip().upper(): (r["natureza_principal"] or "").strip().upper()
            for r in db.fetch_all(f"SELECT tipoevento, natureza_principal FROM ff_cad_tipos_evento WHERE projeto_id = {db.q(projeto_id)}")}


def _prioridades_evento(projeto_id):
    """TIPOEVENTO (maiúsculo) -> PRIORIDADE_EXERC (desempate do setor do servidor); vazio sem a migração 051."""
    if not _coluna_existe("ff_cad_tipos_evento", "prioridade_exerc"):
        return {}
    return {r["tipoevento"].strip().upper(): r["prioridade_exerc"] for r in db.fetch_all(
        f"SELECT tipoevento, prioridade_exerc FROM ff_cad_tipos_evento WHERE projeto_id = {db.q(projeto_id)}")}


def _setores(projeto_id):
    """HSETOR_ da carga (planilha de Setores) como IndiceSetores; vazio se não carregada."""
    if not _tabela_existe("ff_cad_setores"):
        return regras_proc.IndiceSetores()
    return regras_proc.IndiceSetores(db.fetch_all(
        "SELECT setor, emp_codigo, tiposetor, paisetor, to_char(dataini, 'YYYY-MM-DD') AS dataini, to_char(datafim, 'YYYY-MM-DD') AS datafim "
        f"FROM ff_cad_setores WHERE projeto_id = {db.q(projeto_id)}"))


def _cargos(projeto_id):
    """CARGO -> CARGO_FUNCAO ('C' cargo, 'F' função), da planilha de cargos (opcional; vazio sem a migração 052)."""
    if not _tabela_existe("ff_cad_cargos"):
        return {}
    return {r["cargo"].strip(): (r["cargo_funcao"] or "C").strip().upper() for r in db.fetch_all(
        f"SELECT cargo, cargo_funcao FROM ff_cad_cargos WHERE projeto_id = {db.q(projeto_id)}")}


def _agrupar(rows, chave="numfunc"):
    d = {}
    for r in rows:
        d.setdefault(r[chave], []).append(r)
    return d


def processar(projeto_id, mesano, ao_progredir=None):
    """Recalcula ff_grupos/ff_pessoas da competência a partir de ff_consist +
    ff_ergon + ff_depara. Anda por pedaços de numfunc (BALDES) pra não
    carregar a competência inteira na memória do servidor (512 MB)."""
    mesano = normalizar_mesano(mesano)
    dep = _carregar_depara(projeto_id)
    if not dep:
        raise FolhaFichasError("Carregue o de-para de verbas antes de processar.")
    idx = IndiceDepara(dep)
    formulas = _carregar_formulas(projeto_id)
    pid = db.q(projeto_id)
    md = db.q(mesano)

    n_c = db.fetch_one(f"SELECT count(*) AS n FROM ff_consist WHERE projeto_id = {pid} AND mesano = {md}::date")["n"]
    n_e = db.fetch_one(f"SELECT count(*) AS n FROM ff_ergon WHERE projeto_id = {pid} AND mesano = {md}::date")["n"]
    if not n_c or not n_e:
        raise FolhaFichasError("Carregue as duas fichas (Consist e Ergon) desta competência antes de processar.")

    db.execute(
        f"DELETE FROM ff_grupos WHERE projeto_id = {pid} AND mesano = {md}::date; "
        f"DELETE FROM ff_pessoas WHERE projeto_id = {pid} AND mesano = {md}::date",
        timeout=600,
    )
    escopo = ",".join(str(x) for x in ESCOPO_COD_CALC)
    totais = {"pessoas": 0, "grupos": 0}
    passos = list(range(BALDES)) + [-1]
    # cadastro do Ergon (181ª rodada) — opcional: sem ele o motor roda como antes
    cargas_cad = _cadastro_carregado(projeto_id)
    novas = _tem_colunas_novas()
    usa_cad = novas and any(cargas_cad[k] for k in ("vinculos", "eventos", "vantagens"))
    usa_pens = bool(novas and cargas_cad["pensionistas"])
    ctx = None
    if usa_cad:
        ini_m, fim_m = cadastro.limites_mes(mesano)
        modos = _modo_atributos(projeto_id, mesano, ini_m, fim_m) if cargas_cad["vantagens"] else {}
        ctx = cadastro.novo_ctx(mesano, cargas_cad["vinculos"], cargas_cad["eventos"], cargas_cad["vantagens"], modos,
                                tipos=_tipos_evento(projeto_id) if cargas_cad["tipos_evento"] else None,
                                cargos=_cargos(projeto_id) if cargas_cad["cargos"] else None)
    usa_regras = bool(usa_cad and cargas_cad["vinculos"])      # as regras da procedure precisam do vínculo (categoria, tipo, empresa)
    prio_ev = _prioridades_evento(projeto_id) if usa_regras else {}
    setores = _setores(projeto_id) if usa_regras else regras_proc.IndiceSetores()
    tipos_nat = ctx["tipos"] if ctx else {}
    rej_idx = rejeicoes.carregar_indice(projeto_id) if usa_cad else rejeicoes.IndiceRejeicoes()      # 183ª: rejeições da migração
    if ctx is not None:
        ctx["rej_indice"] = rej_idx
    totais["cadastro"] = {k: int(v) for k, v in cargas_cad.items()} if (usa_cad or usa_pens) else None
    for i, k in enumerate(passos):
        filtro_c = (f"mod(numfunc, {BALDES}) = {k}" if k >= 0 else "numfunc IS NULL")
        filtro_e = (f"mod(numfunc, {BALDES}) = {k}" if k >= 0 else "false")
        # Ficha do Consist sem NUMFUNC = pensionista (ou vínculo não migrado): liga pela matrícula
        # (13 primeiros caracteres) ao FLEX_CAMPO_14 da planilha de pensionistas -> NUMFUNC/NUMVINC/NUMPENS.
        pens_cte = (
            "WITH pm AS (SELECT DISTINCT ON (substr(matricula, 1, 13)) substr(matricula, 1, 13) AS m13, numfunc, numvinc, numpens "
            f"FROM ff_cad_pensionistas WHERE projeto_id = {pid} AND matricula IS NOT NULL "
            "ORDER BY substr(matricula, 1, 13), numfunc, numvinc, numpens) " if usa_pens else "")
        rows_c = db.fetch_all(
            pens_cte +
            "SELECT numfunc, numvinc, numpens, matricula, max(empresa) AS empresa, max(emp_codigo) AS emp_codigo, "
            "max(cod_lotacao) AS cod_lotacao, tipo_pag, codigo, sum(valor) AS valor, max(referencia) AS referencia FROM ("
            "SELECT " + ("coalesce(c.numfunc, pm.numfunc) AS numfunc, coalesce(c.numvinc, pm.numvinc) AS numvinc, coalesce(pm.numpens, 0) AS numpens, "
                         if usa_pens else "c.numfunc, c.numvinc, 0 AS numpens, ") +
            "c.matricula, c.empresa, c.emp_codigo, c.cod_lotacao, c.tipo_pag, c.codigo, c.valor, c.referencia "
            f"FROM ff_consist c " + ("LEFT JOIN pm ON c.numfunc IS NULL AND pm.m13 = substr(c.matricula, 1, 13) " if usa_pens else "") +
            f"WHERE c.projeto_id = {pid} AND c.mesano = {md}::date AND (c.cod_calc IS NULL OR c.cod_calc IN ({escopo}))"
            f") x WHERE {filtro_c} "
            "GROUP BY numfunc, numvinc, numpens, matricula, tipo_pag, codigo"
        )
        rows_e = db.fetch_all(
            "SELECT numfunc, numvinc, coalesce(numpens, 0) AS numpens, rubrica, desc_vant, max(emp_codigo) AS emp_codigo, sum(valor) AS valor, "
            "string_agg(DISTINCT NULLIF(info, ''), ' | ') AS info, string_agg(DISTINCT NULLIF(deps, ''), ',') AS deps "
            f"FROM ff_ergon WHERE projeto_id = {pid} AND mesano = {md}::date AND {filtro_e} "
            "GROUP BY numfunc, numvinc, coalesce(numpens, 0), rubrica, desc_vant"
        )
        vincs = evs = vants = {}
        vinc_matric = {}
        pens_info = {}
        if usa_pens and k >= 0:
            pens_info = {(r["numfunc"], r["numvinc"], r["numpens"]): r for r in db.fetch_all(
                "SELECT numfunc, numvinc, numpens, nome, cpf, matricula FROM ff_cad_pensionistas "
                f"WHERE projeto_id = {pid} AND mod(numfunc, {BALDES}) = {k}")}
        if usa_cad and k >= 0:
            fb = f"mod(numfunc, {BALDES}) = {k}"
            bp = f"projeto_id = {pid} AND {fb}"
            if cargas_cad["vinculos"]:
                vincs = {(r["numfunc"], r["numvinc"]): r for r in db.fetch_all(
                    "SELECT numfunc, numvinc, matricula, emp_codigo, regimejur, tipovinc, categoria, numvincant, numvincpos, orgao94, tipoapos, "
                    "to_char(dtnom, 'YYYY-MM-DD') AS dtnom, to_char(dtexerc, 'YYYY-MM-DD') AS dtexerc, "
                    "to_char(dtaposent, 'YYYY-MM-DD') AS dtaposent, to_char(dtvac, 'YYYY-MM-DD') AS dtvac "
                    f"FROM ff_cad_vinculos WHERE {bp}")}
            if cargas_cad["eventos"]:
                evs = _agrupar(db.fetch_all(
                    "SELECT numfunc, numvinc, tipoevento, formaprov, cargo, setor, referencia, jornada, emp_codigo, "
                    "to_char(dtini, 'YYYY-MM-DD') AS dtini, to_char(dtfim, 'YYYY-MM-DD') AS dtfim "
                    f"FROM ff_cad_eventos WHERE {bp}"))
            if cargas_cad["vantagens"]:
                vants = _agrupar(db.fetch_all(
                    "SELECT numfunc, numvinc, vantagem, rubrica, valor, info, valor2, valor3, obs_migracao, obs, "
                    "to_char(dtini, 'YYYY-MM-DD') AS dtini, to_char(dtfim, 'YYYY-MM-DD') AS dtfim "
                    f"FROM ff_cad_vantagens WHERE {bp}"))
        elif usa_cad and cargas_cad["vinculos"]:
            mats = sorted({r["matricula"][:13] for r in rows_c if r["matricula"]})
            if mats:
                vinc_matric = {r["m13"]: r for r in db.fetch_all(
                    "SELECT DISTINCT ON (substr(matricula, 1, 13)) substr(matricula, 1, 13) AS m13, numfunc, numvinc FROM ff_cad_vinculos "
                    f"WHERE projeto_id = {pid} AND substr(matricula, 1, 13) IN ({','.join(db.q(m) for m in mats)}) "
                    "ORDER BY substr(matricula, 1, 13), numfunc, numvinc")}
        pessoas = {}

        def _p(pidk, numfunc=None, numvinc=None, matricula=None, numpens=0):
            return pessoas.setdefault(pidk, {
                "numfunc": numfunc, "numvinc": numvinc, "matricula": matricula, "empresa": None,
                "emp_codigo": None, "cod_lotacao": None, "consist": [], "ergon": [], "numpens": int(numpens or 0),
            })

        for r in rows_c:
            p = _p(_pessoa_id(r["numfunc"], r["numvinc"], r["matricula"], r["numpens"]), r["numfunc"], r["numvinc"], r["matricula"], r["numpens"])
            p["empresa"] = p["empresa"] or r["empresa"]
            p["emp_codigo"] = p["emp_codigo"] or r["emp_codigo"]
            p["cod_lotacao"] = p["cod_lotacao"] or r["cod_lotacao"]
            p["consist"].append({"empresa": r["empresa"], "codigo": r["codigo"], "tipo": r["tipo_pag"],
                                 "valor": float(r["valor"]), "ref": float(r["referencia"]) if r["referencia"] is not None else None})
        for r in rows_e:
            p = _p(_pessoa_id(r["numfunc"], r["numvinc"], None, r["numpens"]), r["numfunc"], r["numvinc"], None, r["numpens"])
            p["emp_codigo"] = p["emp_codigo"] or r["emp_codigo"]
            p["ergon"].append({"rubrica": r["rubrica"], "vd": "P" if r["desc_vant"] == 1 else "D", "valor": float(r["valor"]),
                               "info": r["info"], "deps": set(x for x in (r["deps"] or "").split(",") if x)})
        out_g, out_p = [], []
        for pidk, p in pessoas.items():
            if p["consist"] and p["ergon"]:
                pres = "ambos"
            elif p["consist"]:
                pres = "so_consist"
            else:
                pres = "so_ergon"
            # várias empresas do legado podem aparecer pro mesmo servidor (raro): usa a de maior valor
            if p["consist"]:
                p["empresa"] = max(p["consist"], key=lambda c: c["valor"])["empresa"]
            cad = None
            if usa_cad:
                if p["numfunc"] is not None:
                    vi = vincs.get((p["numfunc"], p["numvinc"]))
                    ant = (vi or {}).get("numvincant")
                    ev_p = [e for e in evs.get(p["numfunc"], []) if e["numvinc"] == p["numvinc"]]
                    ev_a = [e for e in evs.get(p["numfunc"], []) if ant is not None and e["numvinc"] == ant]
                    va_p = [v for v in vants.get(p["numfunc"], []) if v["numvinc"] == p["numvinc"]]
                    cad = cadastro.montar_cad(vi, ev_p, ev_a, va_p, ctx, pensionista=bool(p["numpens"]))
                    if p["numpens"]:
                        cad["numpens"] = p["numpens"]
                        cad["numfunc"], cad["numvinc"] = p["numfunc"], p["numvinc"]
                        cad["pensionista"] = pens_info.get((p["numfunc"], p["numvinc"], p["numpens"]))
                        cad["situacao_cadastral"] = cad["situacao_cadastral"] or "Pensionista"
                else:
                    cad = {"matricula": p["matricula"], "vinculo_por_matricula": vinc_matric.get((p["matricula"] or "")[:13]),
                           "vinculo": None, "vantagens": [], "eventos": [], "cargo": None, "funcao": None,
                           "tem_evento": None, "situacao_cadastral": None, "sit_cod": None}
            if cad is not None and rej_idx:
                # pensionista: o NUMFUNC/NUMVINC é do instituidor — só a matrícula identifica a rejeição dele
                mats = [m for m in (p["matricula"], (cad.get("vinculo") or {}).get("matricula"), (cad.get("pensionista") or {}).get("matricula")) if m]
                cad["rejeicoes"] = rej_idx.da_pessoa(None if p["numpens"] else p["numfunc"], None if p["numpens"] else p["numvinc"], mats)
            reg = None
            if usa_regras and p["numfunc"] is not None and (cad or {}).get("vinculo"):
                reg = regras_proc.contexto_regras(cad["vinculo"], ev_p, ev_a, mesano, tipos_nat, prio_ev, setores, ctx.get("cargos"))
                cad["regras"] = reg
            gs = comparar_pessoa(p["consist"], p["ergon"], idx, formulas, pres, tem_numfunc=p["numfunc"] is not None, cad=cad, ctx=ctx, regras=reg)
            qtd = sum(1 for g in gs if not g["ignorado"])
            div = [g for g in gs if g["situacao"] in SIT_DIVERGENTES and not g["ignorado"]]
            pc = sum(c["valor"] for c in p["consist"] if c["tipo"] == "P")
            dc = sum(c["valor"] for c in p["consist"] if c["tipo"] == "D")
            pe = sum(e["valor"] for e in p["ergon"] if e["vd"] == "P")
            de = sum(e["valor"] for e in p["ergon"] if e["vd"] == "D")
            linha_p = [
                projeto_id, mesano, _esc(pidk), _esc(p["numfunc"]), _esc(p["numvinc"]), _esc(p["matricula"]),
                _esc(p["empresa"]), _esc(p["emp_codigo"]), _esc(p["cod_lotacao"]), pres, str(qtd), str(len(div)),
                str(_r2(pc)), str(_r2(dc)), str(_r2(pe)), str(_r2(de)),
                str(_r2(sum(abs(g["dif"]) for g in div))), "1" if p["numpens"] else "0",
            ]
            if novas:
                vi = (cad or {}).get("vinculo") or {}
                cg = (cad or {}).get("cargo") or {}
                linha_p += [_esc(p["numpens"] or None), _esc((cad or {}).get("tem_evento")), _esc((cad or {}).get("situacao_cadastral")), _esc(cg.get("cargo")),
                            _esc(cg.get("referencia")), _esc(vi.get("regimejur")), _esc(vi.get("tipovinc")), _esc(vi.get("categoria"))]
            out_p.append("\t".join(linha_p) + "\n")
            for g in gs:
                linha_g = [
                    projeto_id, mesano, _esc(pidk), _esc(g["chave"]), g["tipo"], _esc(g["verbas"]), _esc(g["rubricas"]),
                    str(g["valor_consist"]), str(g["valor_ergon"]), str(g["dif"]), _esc(g["situacao"]),
                    _esc(g["causa"]), _esc(g["causa_texto"]), "t" if g["ignorado"] else "f", str(g["ordem"]),
                ]
                if novas:
                    linha_g += [_esc(g.get("vantagem")), _esc(g.get("tem_atributo"))]
                out_g.append("\t".join(linha_g) + "\n")
        if out_p:
            db.execute_stream(
                "BEGIN;\nCOPY ff_pessoas (projeto_id, mesano, pessoa_id, numfunc, numvinc, matricula, empresa, emp_codigo, "
                "cod_lotacao, presenca, qtd_grupos, qtd_divergentes, prov_consist, desc_consist, prov_ergon, desc_ergon, "
                "soma_abs_dif, pensionistas" + (", numpens, tem_evento, situacao_cadastral, cargo, referencia, regimejur, tipovinc, categoria" if novas else "")
                + ") FROM STDIN WITH (FORMAT text);\n", out_p, "\\.\nCOMMIT;\n", timeout=600)
        if out_g:
            db.execute_stream(
                "BEGIN;\nCOPY ff_grupos (projeto_id, mesano, pessoa_id, chave, tipo, verbas, rubricas, valor_consist, valor_ergon, "
                "dif, situacao, causa, causa_texto, ignorado, ordem" + (", vantagem, tem_atributo" if novas else "")
                + ") FROM STDIN WITH (FORMAT text);\n", out_g, "\\.\nCOMMIT;\n", timeout=600)
        totais["pessoas"] += len(out_p)
        totais["grupos"] += len(out_g)
        if ao_progredir:
            ao_progredir(i + 1, len(passos))
    return totais


# ------------------------------------------------------------------- consultas

def competencias(projeto_id):
    pid = db.q(projeto_id)
    return db.fetch_all(f"""
        WITH c AS (SELECT mesano, count(*) AS n FROM ff_consist WHERE projeto_id = {pid} GROUP BY mesano),
             e AS (SELECT mesano, count(*) AS n FROM ff_ergon WHERE projeto_id = {pid} GROUP BY mesano),
             p AS (SELECT mesano, count(*) AS n FROM ff_pessoas WHERE projeto_id = {pid} GROUP BY mesano),
             pr AS (SELECT mesano, max(concluido_em) AS em FROM ff_cargas
                    WHERE projeto_id = {pid} AND lado = 'processamento' AND status = 'concluido' GROUP BY mesano)
        SELECT to_char(m.mesano, 'YYYY-MM-DD') AS mesano, to_char(m.mesano, 'MM/YYYY') AS rotulo,
               COALESCE(c.n, 0) AS linhas_consist, COALESCE(e.n, 0) AS linhas_ergon,
               COALESCE(p.n, 0) AS pessoas, pr.em AS processado_em
        FROM (SELECT mesano FROM c UNION SELECT mesano FROM e) m
        LEFT JOIN c USING (mesano) LEFT JOIN e USING (mesano) LEFT JOIN p USING (mesano) LEFT JOIN pr USING (mesano)
        ORDER BY m.mesano DESC
    """)


def estado_cargas(projeto_id):
    """Resumo do que já está carregado (de-para, fontes) + últimas cargas."""
    pid = db.q(projeto_id)
    dep = db.fetch_one(
        f"SELECT count(*) AS linhas, count(DISTINCT empresa_verba) AS verbas, max(atualizado_em) AS em FROM ff_depara WHERE projeto_id = {pid}")
    fon = db.fetch_one(
        f"SELECT count(*) AS formulas, max(atualizado_em) AS em, max(versao_fonte) AS arquivo FROM ff_formulas WHERE projeto_id = {pid}")
    cargas = db.fetch_all(
        "SELECT id, lado, status, nome_arquivo, linhas, linhas_total, mensagem_erro, avisos, to_char(mesano, 'YYYY-MM-DD') AS mesano, "
        "iniciado_por_nome, criado_em, concluido_em "
        f"FROM ff_cargas WHERE projeto_id = {pid} ORDER BY criado_em DESC LIMIT 12")
    cad = _cadastro_carregado(projeto_id)
    ultimas = {}
    try:
        for r in db.fetch_all(
                "SELECT DISTINCT ON (lado) lado, nome_arquivo, concluido_em FROM ff_cargas "
                f"WHERE projeto_id = {pid} AND status = 'concluido' AND lado IN ('funcionarios', 'vinculos', 'eventos', 'vantagens', 'pensionistas', 'tipos_evento', 'setores', 'cargos') "
                "ORDER BY lado, concluido_em DESC"):
            ultimas[r["lado"]] = r
    except db.DbError:
        pass
    cadastro_estado = {k: {"linhas": int(cad[k]), "arquivo": (ultimas.get(k) or {}).get("nome_arquivo"),
                           "em": (ultimas.get(k) or {}).get("concluido_em")} for k in ("funcionarios", "vinculos", "eventos", "vantagens", "pensionistas", "tipos_evento", "setores", "cargos")}
    return {"depara": dep, "fontes": fon, "cargas": cargas, "cadastro": cadastro_estado}


def _nomes(projeto_id):
    """rubrica(5 dígitos) -> nome, e 'EE VVVVV' -> nome da verba."""
    pid = db.q(projeto_id)
    rub = {}
    try:
        for r in db.fetch_all(
                f"SELECT lpad(codigo_ergon, 5, '0') AS c, max(nome_abreviado) AS n FROM rubricas "
                f"WHERE projeto_id = {pid} AND codigo_ergon IS NOT NULL AND nome_abreviado IS NOT NULL GROUP BY 1"):
            rub[r["c"]] = r["n"]
    except db.DbError:
        pass
    for r in db.fetch_all(f"SELECT rubrica, nome FROM ff_formulas WHERE projeto_id = {pid} AND nome IS NOT NULL"):
        rub[r["rubrica"]] = r["nome"]
    verba = {}
    for r in db.fetch_all(
            f"SELECT empresa_verba, max(nome_verba) AS n FROM ff_depara WHERE projeto_id = {pid} GROUP BY 1"):
        verba[r["empresa_verba"]] = r["n"]
    return rub, verba


def resumo(projeto_id, mesano):
    mesano = normalizar_mesano(mesano)
    pid, md = db.q(projeto_id), db.q(mesano)
    base = f"projeto_id = {pid} AND mesano = {md}::date"
    pessoas = db.fetch_one(f"""
        SELECT count(*) AS total,
               count(*) FILTER (WHERE presenca = 'ambos') AS ambos,
               count(*) FILTER (WHERE presenca = 'so_consist') AS so_consist,
               count(*) FILTER (WHERE presenca = 'so_ergon') AS so_ergon,
               count(*) FILTER (WHERE presenca = 'ambos' AND qtd_divergentes = 0) AS sem_divergencia,
               COALESCE(sum(prov_consist), 0) AS prov_consist, COALESCE(sum(desc_consist), 0) AS desc_consist,
               COALESCE(sum(prov_ergon), 0) AS prov_ergon, COALESCE(sum(desc_ergon), 0) AS desc_ergon
        FROM ff_pessoas WHERE {base}""")
    por_situacao = db.fetch_all(f"""
        SELECT situacao, count(*) AS grupos, count(DISTINCT pessoa_id) AS pessoas,
               COALESCE(sum(abs(dif)), 0) AS soma_abs_dif, COALESCE(sum(dif), 0) AS soma_dif
        FROM ff_grupos WHERE {base} AND NOT ignorado GROUP BY situacao ORDER BY count(*) DESC""")
    por_causa = db.fetch_all(f"""
        SELECT COALESCE(causa, 'SEM_DIAGNOSTICO') AS causa, count(*) AS grupos, COALESCE(sum(abs(dif)), 0) AS soma_abs_dif
        FROM ff_grupos WHERE {base} AND NOT ignorado AND situacao IN {_sql_in(SIT_DIVERGENTES)} GROUP BY 1 ORDER BY count(*) DESC""")
    por_empresa = db.fetch_all(f"""
        SELECT COALESCE(empresa, '—') AS empresa, count(*) AS pessoas,
               count(*) FILTER (WHERE qtd_divergentes > 0) AS com_divergencia,
               COALESCE(sum(soma_abs_dif), 0) AS soma_abs_dif
        FROM ff_pessoas WHERE {base} GROUP BY 1 ORDER BY count(*) DESC""")
    cad = {"por_tem_evento": [], "por_situacao_cadastral": [], "por_atributo": []}
    if _tem_colunas_novas():
        cad["por_tem_evento"] = db.fetch_all(
            f"SELECT tem_evento, count(*) AS pessoas FROM ff_pessoas WHERE {base} AND tem_evento IS NOT NULL GROUP BY 1 ORDER BY 2 DESC")
        cad["por_situacao_cadastral"] = db.fetch_all(
            f"SELECT situacao_cadastral, count(*) AS pessoas FROM ff_pessoas WHERE {base} AND situacao_cadastral IS NOT NULL GROUP BY 1 ORDER BY 2 DESC")
        cad["por_atributo"] = db.fetch_all(
            f"SELECT tem_atributo, count(*) AS grupos FROM ff_grupos WHERE {base} AND NOT ignorado AND tem_atributo IS NOT NULL "
            f"AND situacao IN {_sql_in(SIT_DIVERGENTES)} GROUP BY 1 ORDER BY 2 DESC")
    por_regra = db.fetch_all(f"""
        SELECT regexp_replace(replace(causa_texto, 'Não comparada — regra da procedure: ', ''), ' \\(servidor: [^)]*\\)', '') AS motivo,
               count(*) AS grupos, count(DISTINCT pessoa_id) AS pessoas
        FROM ff_grupos WHERE {base} AND causa = 'REGRA_PROCEDURE' GROUP BY 1 ORDER BY count(*) DESC LIMIT 12""")
    fora = []
    if _tem_colunas_novas():
        rot = dict(FORA_FOLHA_MOTIVOS)
        ordem = {k: i for i, (k, _) in enumerate(FORA_FOLHA_MOTIVOS)}
        for r in db.fetch_all(
                f"SELECT {_sql_motivo_fora('p')} AS codigo, count(*) AS pessoas, COALESCE(sum(prov_consist - desc_consist), 0) AS liquido "
                f"FROM ff_pessoas p WHERE {base} AND presenca = 'so_consist' GROUP BY 1"):
            fora.append({**r, "rotulo": rot.get(r["codigo"], r["codigo"])})
        fora.sort(key=lambda x: ordem.get(x["codigo"], 99))
    rej = {"disponivel": False}
    if fora:
        try:
            rej = rejeicoes.resumo_fora_folha(projeto_id, mesano, _sql_motivo_fora("p"))
        except db.DbError:
            rej = {"disponivel": False}
    return {"pessoas": pessoas, "por_situacao": por_situacao, "por_causa": por_causa, "por_empresa": por_empresa, "cadastro": cad,
            "por_regra": por_regra, "fora_folha": fora, "rejeicoes": rej}


def ranking_rubricas(projeto_id, mesano, limite=40, situacao=None, causa=None, escopo="divergencias"):
    """Padrões: por grupo de rubricas x situação — quantos servidores, impacto
    total e se a diferença é sempre a mesma (valor fixo)."""
    mesano = normalizar_mesano(mesano)
    pid, md = db.q(projeto_id), db.q(mesano)
    lista = SIT_ESTRUTURAIS if escopo == "estruturais" else SIT_DIVERGENTES
    filtro = f"projeto_id = {pid} AND mesano = {md}::date AND NOT ignorado AND situacao IN {_sql_in(lista)}"
    if situacao:
        filtro += f" AND situacao = {db.q(situacao)}"
    if causa:
        filtro += f" AND causa = {db.q(causa)}"
    rows = db.fetch_all(f"""
        WITH b AS (SELECT chave, situacao, tipo, verbas, rubricas, dif, valor_consist, valor_ergon, causa
                   FROM ff_grupos WHERE {filtro}),
        a AS (SELECT chave, situacao, max(tipo) AS tipo, count(*) AS servidores,
                     sum(abs(dif)) AS soma_abs_dif, sum(dif) AS soma_dif, avg(dif) AS dif_media,
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY dif) AS dif_mediana,
                     mode() WITHIN GROUP (ORDER BY dif) AS dif_moda,
                     max(rubricas) AS rubricas, max(verbas) AS verbas,
                     mode() WITHIN GROUP (ORDER BY causa) AS causa_principal,
                     sum(valor_consist) AS soma_consist, sum(valor_ergon) AS soma_ergon
              FROM b GROUP BY chave, situacao)
        SELECT a.*, (SELECT count(*) FROM b WHERE b.chave = a.chave AND b.situacao = a.situacao AND b.dif = a.dif_moda) AS servidores_na_moda
        FROM a ORDER BY a.soma_abs_dif DESC LIMIT {int(limite)}""")
    rub, verba = _nomes(projeto_id)
    for r in rows:
        r["rotulo"] = _rotulo_chave(r["chave"], r["rubricas"], r["verbas"], rub)
    return rows


def _rotulo_chave(chave, rubricas, verbas, rub):
    if chave.startswith("R:"):
        rs = [x for x in (rubricas or "").split(",") if x]
        return " + ".join(f"{r} {rub.get(r) or ''}".strip() for r in rs[:4]) + (" …" if len(rs) > 4 else "")
    return f"Verba {chave[2:]} (sem de-para)"


# Servidores FORA DA FOLHA DO ERGON: têm ficha no Consist e nenhuma no Ergon (presenca = 'so_consist').
FORA_FOLHA_MOTIVOS = [
    ("nao_migrado", "Sem vínculo no Ergon (matrícula não migrada)"),
    ("sem_vinculo_cadastro", "Vínculo da ficha fora do cadastro do Ergon"),
    ("desligado", "Vínculo desligado antes da competência"),
    ("aposentado", "Aposentado sem ficha calculada"),
    ("pensionista", "Pensionista sem ficha calculada"),
    ("sem_evento", "Sem nenhum evento de cargo"),
    ("evento_futuro", "Evento de cargo só começa depois da competência"),
    ("evento_encerrado", "Evento de cargo já encerrado"),
    ("cadastro_ok", "Cadastro completo, mas a folha não calculou"),
    ("sem_cadastro", "Sem como classificar (carregue Vínculos e Eventos)"),
]


def _sql_motivo_fora(a="p"):
    return (f"CASE WHEN {a}.numfunc IS NULL THEN 'nao_migrado' "
            f"WHEN {a}.situacao_cadastral = 'Vínculo fora do cadastro' THEN 'sem_vinculo_cadastro' "
            f"WHEN {a}.situacao_cadastral = 'Vínculo desligado' THEN 'desligado' "
            f"WHEN {a}.situacao_cadastral = 'Aposentado' THEN 'aposentado' "
            f"WHEN {a}.situacao_cadastral = 'Pensionista' OR COALESCE({a}.numpens, 0) > 0 THEN 'pensionista' "
            f"WHEN {a}.situacao_cadastral = 'Sem nenhum evento de cargo' THEN 'sem_evento' "
            f"WHEN {a}.situacao_cadastral = 'Evento de cargo só começa depois' THEN 'evento_futuro' "
            f"WHEN {a}.situacao_cadastral = 'Evento de cargo já encerrado' THEN 'evento_encerrado' "
            f"WHEN {a}.tem_evento IS NOT NULL THEN 'cadastro_ok' ELSE 'sem_cadastro' END")


def listar_pessoas(projeto_id, mesano, q=None, empresa=None, presenca=None, situacao=None, chave=None,
                   so_divergentes=True, ordem="soma", pagina=1, tamanho=50, causa=None, tem_atributo=None, situacao_cadastral=None, fora_motivo=None, rejeicao=None, rejeicao_erro=None):
    mesano = normalizar_mesano(mesano)
    pid, md = db.q(projeto_id), db.q(mesano)
    novas = _tem_colunas_novas()
    w = [f"p.projeto_id = {pid}", f"p.mesano = {md}::date"]
    if q:
        qq = q.strip()
        like = db.q("%" + qq.replace("%", "") + "%")
        cond = [f"p.matricula ILIKE {like}", f"p.pessoa_id ILIKE {like}"]
        if qq.isdigit():
            cond.append(f"p.numfunc = {int(qq)}")
        if novas:
            cond.append(f"f.nome ILIKE {like}")
            cond.append(f"pe.nome ILIKE {like}")
            cpf_like = db.q(re.sub(r"[^0-9]", "", qq) + "%") if re.sub(r"[^0-9]", "", qq) else None
            cond.append(f"f.cpf LIKE {cpf_like}" if cpf_like else "false")
            cond.append(f"pe.cpf LIKE {cpf_like}" if cpf_like else "false")
        w.append("(" + " OR ".join(cond) + ")")
    if novas and situacao_cadastral:
        w.append(f"p.situacao_cadastral = {db.q(situacao_cadastral)}")
    if novas and (causa or tem_atributo):
        sub = ["g.projeto_id = p.projeto_id", "g.mesano = p.mesano", "g.pessoa_id = p.pessoa_id", "NOT g.ignorado",
               f"g.situacao IN {_sql_in(SIT_DIVERGENTES)}"]
        if causa:
            sub.append(f"g.causa = {db.q(causa)}")
        if tem_atributo:
            sub.append(f"g.tem_atributo = {db.q(tem_atributo)}")
        w.append("EXISTS (SELECT 1 FROM ff_grupos g WHERE " + " AND ".join(sub) + ")")
    if fora_motivo and novas:
        presenca = "so_consist"
        if fora_motivo != "todos":
            w.append(f"{_sql_motivo_fora('p')} = {db.q(fora_motivo)}")
    cte_rej, join_rej = "", ""
    if (rejeicao or rejeicao_erro) and rejeicoes.disponivel():
        cond = rejeicoes.condicao_filtro(rejeicao, rejeicao_erro)
        if cond:
            cte_rej = "WITH " + rejeicoes.sql_flags(projeto_id, md) + " "
            join_rej = "LEFT JOIN fl ON fl.pessoa_id = p.pessoa_id "
            w.append(cond)
    if empresa:
        w.append(f"p.empresa = {db.q(empresa)}")
    if presenca:
        w.append(f"p.presenca = {db.q(presenca)}")
    if so_divergentes:
        w.append("p.qtd_divergentes > 0")
    if situacao or chave:
        sub = [f"g.projeto_id = p.projeto_id", "g.mesano = p.mesano", "g.pessoa_id = p.pessoa_id", "NOT g.ignorado"]
        if situacao:
            sub.append(f"g.situacao = {db.q(situacao)}")
        else:
            sub.append(f"g.situacao IN {_sql_in(SIT_DIVERGENTES)}")
        if chave:
            sub.append(f"g.chave = {db.q(chave)}")
        w.append("EXISTS (SELECT 1 FROM ff_grupos g WHERE " + " AND ".join(sub) + ")")
    order_by = {"soma": "p.soma_abs_dif DESC", "qtd": "p.qtd_divergentes DESC, p.soma_abs_dif DESC",
                "matricula": "p.matricula NULLS LAST, p.numfunc"}.get(ordem, "p.soma_abs_dif DESC")
    onde = " AND ".join(w)
    juncao = ("LEFT JOIN ff_cad_funcionarios f ON f.projeto_id = p.projeto_id AND f.numfunc = p.numfunc "
              "LEFT JOIN ff_cad_pensionistas pe ON pe.projeto_id = p.projeto_id AND pe.numfunc = p.numfunc "
              "AND pe.numvinc = p.numvinc AND pe.numpens = p.numpens AND p.numpens > 0" if novas else "")
    total = db.fetch_one(f"{cte_rej}SELECT count(*) AS n FROM ff_pessoas p {juncao} {join_rej}WHERE {onde}")["n"]
    pagina = max(1, int(pagina))
    tamanho = min(max(1, int(tamanho)), 200)
    extra = (", COALESCE(pe.nome, f.nome) AS nome, p.numpens, p.cargo, p.referencia, p.situacao_cadastral, p.tem_evento, " + _sql_motivo_fora("p") + " AS fora_motivo" if novas else "")
    itens = db.fetch_all(
        cte_rej + "SELECT p.pessoa_id, p.numfunc, p.numvinc, p.matricula, p.empresa, p.cod_lotacao, p.presenca, p.qtd_grupos, "
        f"p.qtd_divergentes, p.prov_consist, p.desc_consist, p.prov_ergon, p.desc_ergon, p.soma_abs_dif, p.pensionistas{extra} "
        f"FROM ff_pessoas p {juncao} {join_rej}WHERE {onde} ORDER BY {order_by} OFFSET {(pagina - 1) * tamanho} LIMIT {tamanho}")
    if novas:
        try:
            rejeicoes.anexar_resumo(projeto_id, itens)          # coluna rej_resumo (só para os itens da página)
        except db.DbError:
            pass
    return {"total": total, "pagina": pagina, "tamanho": tamanho, "itens": itens}


def contracheque(projeto_id, mesano, pessoa_id):
    """Os dois contracheques de um servidor, alinhados por grupo."""
    mesano = normalizar_mesano(mesano)
    pid, md = db.q(projeto_id), db.q(mesano)
    base = f"projeto_id = {pid} AND mesano = {md}::date AND pessoa_id = {db.q(pessoa_id)}"
    p = db.fetch_one(f"SELECT * FROM ff_pessoas WHERE {base}")
    if not p:
        raise FolhaFichasError("Servidor não encontrado nesta competência (reprocessar?).")
    grupos = db.fetch_all(f"SELECT * FROM ff_grupos WHERE {base} ORDER BY ordem")
    escopo = ",".join(str(x) for x in ESCOPO_COD_CALC)
    npens = int(p.get("numpens") or 0)
    if p["numfunc"] is not None and npens:
        # pensionista: a ficha do Consist não tem NUMFUNC — liga pela matrícula (13 primeiros caracteres)
        fc = f"numfunc IS NULL AND substr(matricula, 1, 13) = {db.q((p['matricula'] or '')[:13])}"
        fe = f"numfunc = {int(p['numfunc'])} AND numvinc = {int(p['numvinc'] or 0)} AND coalesce(numpens, 0) = {npens}"
    elif p["numfunc"] is not None:
        fc = f"numfunc = {int(p['numfunc'])} AND numvinc = {int(p['numvinc'] or 0)}"
        fe = f"numfunc = {int(p['numfunc'])} AND numvinc = {int(p['numvinc'] or 0)} AND coalesce(numpens, 0) = 0"
    else:
        fc, fe = f"numfunc IS NULL AND matricula = {db.q(p['matricula'])}", "false"
    linhas_c = db.fetch_all(
        "SELECT codigo, tipo_pag, empresa, cod_calc, sum(valor) AS valor, max(referencia) AS referencia "
        f"FROM ff_consist WHERE projeto_id = {pid} AND mesano = {md}::date AND {fc} "
        f"AND (cod_calc IS NULL OR cod_calc IN ({escopo})) GROUP BY codigo, tipo_pag, empresa, cod_calc ORDER BY tipo_pag DESC, codigo")
    outros = db.fetch_one(
        "SELECT count(*) AS n, COALESCE(sum(valor), 0) AS valor FROM ff_consist "
        f"WHERE projeto_id = {pid} AND mesano = {md}::date AND {fc} AND cod_calc IS NOT NULL AND cod_calc NOT IN ({escopo})")
    linhas_e = db.fetch_all(
        "SELECT rubrica, desc_vant, complemento, sum(valor) AS valor, string_agg(DISTINCT NULLIF(info, ''), ' | ') AS info, "
        "string_agg(DISTINCT NULLIF(deps, ''), ',') AS deps "
        f"FROM ff_ergon WHERE projeto_id = {pid} AND mesano = {md}::date AND {fe} "
        "GROUP BY rubrica, desc_vant, complemento ORDER BY desc_vant, rubrica")
    rub, verba = _nomes(projeto_id)
    for l in linhas_c:
        l["nome"] = verba.get(f"{l['empresa']} {l['codigo']}")
    for l in linhas_e:
        l["nome"] = rub.get(l["rubrica"])
    for g in grupos:
        g["rotulo"] = _rotulo_chave(g["chave"], g["rubricas"], g["verbas"], rub)
    # pessoas parecidas: quantos servidores têm o mesmo grupo divergente com a mesma diferença
    iguais = {}
    for g in grupos:
        if g["situacao"] == S_OK or g["ignorado"]:
            continue
        r = db.fetch_one(
            f"SELECT count(*) AS n, count(*) FILTER (WHERE dif = {db.q(float(g['dif']))}) AS mesma_dif "
            f"FROM ff_grupos WHERE projeto_id = {pid} AND mesano = {md}::date AND chave = {db.q(g['chave'])} "
            f"AND situacao = {db.q(g['situacao'])} AND NOT ignorado")
        iguais[g["chave"] + "|" + g["situacao"]] = r
    formulas = db.fetch_all(
        "SELECT rubrica, nome, atributos, rubricas_ref, condicoes, comentarios, codigo_fonte, ultima_manut "
        f"FROM ff_formulas WHERE projeto_id = {pid} AND rubrica IN ("
        + ",".join(db.q(x) for x in sorted({r for g in grupos if g['rubricas'] for r in g['rubricas'].split(',') if r})) + ")"
    ) if any(g["rubricas"] for g in grupos) else []
    return {"pessoa": p, "grupos": grupos, "consist": linhas_c, "ergon": linhas_e,
            "outros_calculos_consist": outros, "iguais": iguais, "formulas": {f["rubrica"]: f for f in formulas},
            "cadastro": _cadastro_servidor(projeto_id, mesano, p),
            "rejeicoes": _rejeicoes_servidor(projeto_id, p)}


def _rejeicoes_servidor(projeto_id, p):
    """Rejeições da migração do servidor (consulta ao vivo): por NUMFUNC/NUMVINC (fase 3) e pela matrícula (fases 2 e 3)."""
    try:
        pid = db.q(projeto_id)
        mats = [p.get("matricula")]
        if p.get("numfunc") is not None:
            v = db.fetch_one(f"SELECT matricula FROM ff_cad_vinculos WHERE projeto_id = {pid} AND numfunc = {int(p['numfunc'])} AND numvinc = {int(p['numvinc'] or 0)}")
            mats.append((v or {}).get("matricula"))
            if int(p.get("numpens") or 0):
                pe = db.fetch_one("SELECT matricula FROM ff_cad_pensionistas "
                                  f"WHERE projeto_id = {pid} AND numfunc = {int(p['numfunc'])} AND numvinc = {int(p['numvinc'] or 0)} AND numpens = {int(p['numpens'])}")
                mats.append((pe or {}).get("matricula"))
        pens = bool(int(p.get("numpens") or 0))
        return rejeicoes.da_pessoa(projeto_id, None if pens else p.get("numfunc"), None if pens else p.get("numvinc"), [m for m in mats if m])
    except db.DbError:
        return {"disponivel": False, "itens": [], "cargas": []}


def _cadastro_servidor(projeto_id, mesano, p):
    """Cadastro do servidor no Ergon (nome, vínculo, eventos e vantagens) com a vigência avaliada na competência."""
    if p["numfunc"] is None:
        return None
    pid = db.q(projeto_id)
    nf, nv = int(p["numfunc"]), int(p["numvinc"] or 0)
    ini, fim = cadastro.limites_mes(mesano)
    try:
        tipos = _tipos_evento(projeto_id)
        func = db.fetch_one(f"SELECT nome, cpf FROM ff_cad_funcionarios WHERE projeto_id = {pid} AND numfunc = {nf}")
        npens = int(p.get("numpens") or 0)
        pens = db.fetch_one(
            "SELECT nome, cpf, numpens, matricula FROM ff_cad_pensionistas "
            f"WHERE projeto_id = {pid} AND numfunc = {nf} AND numvinc = {nv} AND numpens = {npens}") if npens else None
        vinc = db.fetch_one(
            "SELECT matricula, emp_codigo, regimejur, tipovinc, categoria, tipoapos, numvincant, numvincpos, orgao94, "
            "to_char(dtnom, 'YYYY-MM-DD') AS dtnom, to_char(dtexerc, 'YYYY-MM-DD') AS dtexerc, "
            "to_char(dtaposent, 'YYYY-MM-DD') AS dtaposent, to_char(dtvac, 'YYYY-MM-DD') AS dtvac "
            f"FROM ff_cad_vinculos WHERE projeto_id = {pid} AND numfunc = {nf} AND numvinc = {nv}")
        eventos = db.fetch_all(
            "SELECT numvinc, emp_codigo, tipoevento, formaprov, cargo, setor, referencia, jornada, to_char(dtini, 'YYYY-MM-DD') AS dtini, "
            f"to_char(dtfim, 'YYYY-MM-DD') AS dtfim FROM ff_cad_eventos WHERE projeto_id = {pid} AND numfunc = {nf} "
            "ORDER BY dtini DESC NULLS LAST")
        vants = db.fetch_all(
            "SELECT vantagem, rubrica, valor, info, valor2, valor3, obs_migracao, obs, to_char(dtini, 'YYYY-MM-DD') AS dtini, "
            f"to_char(dtfim, 'YYYY-MM-DD') AS dtfim FROM ff_cad_vantagens WHERE projeto_id = {pid} AND numfunc = {nf} AND numvinc = {nv} "
            "ORDER BY vantagem")
    except db.DbError:
        return None
    regras = None
    if vinc:
        ant = vinc.get("numvincant")
        regras = regras_proc.contexto_regras(vinc, [e for e in eventos if e["numvinc"] == nv],
                                             [e for e in eventos if ant is not None and e["numvinc"] == ant], mesano,
                                             tipos, _prioridades_evento(projeto_id), _setores(projeto_id), _cargos(projeto_id) or None)
        regras["texto"] = regras_proc.rotulo_contexto(regras)
    eventos = eventos[:40]
    for e in eventos:
        e["vigente"] = cadastro._vigente(e["dtini"], e["dtfim"], ini, ini)
        e["natureza"] = cadastro.natureza_rotulo(e, tipos)
    for v in vants:
        v["vigente"] = cadastro._vigente(v["dtini"], v["dtfim"], ini, fim)
    if not (func or vinc or eventos or vants or pens):
        return None
    return {"funcionario": func, "pensionista": pens, "vinculo": vinc, "eventos": eventos, "vantagens": vants, "regras": regras}


def apagar_competencia(projeto_id, mesano):
    mesano = normalizar_mesano(mesano)
    pid, md = db.q(projeto_id), db.q(mesano)
    for t in ("ff_grupos", "ff_pessoas", "ff_consist", "ff_ergon"):
        db.execute(f"DELETE FROM {t} WHERE projeto_id = {pid} AND mesano = {md}::date", timeout=600)
    db.execute(f"DELETE FROM ff_cargas WHERE projeto_id = {pid} AND mesano = {md}::date")


def exportar_xlsx(projeto_id, mesano):
    """Planilha com todas as divergências (uma linha por servidor x grupo)."""
    import io
    from openpyxl import Workbook
    mesano = normalizar_mesano(mesano)
    pid, md = db.q(projeto_id), db.q(mesano)
    rub, verba = _nomes(projeto_id)
    wb = Workbook()
    ws = wb.active
    ws.title = "Divergências"
    ws.append(["Matrícula", "NUMFUNC", "NUMVINC", "Empresa", "Tipo", "Verbas Consist", "Rubricas Ergon", "Nome da rubrica",
               "Valor Consist", "Valor Ergon", "Diferença", "Situação", "Causa", "Diagnóstico", "Atributo esperado", "Tem atributo"])
    novas = _tem_colunas_novas()
    cur = db.fetch_all(
        "SELECT p.matricula, p.numfunc, p.numvinc, p.empresa, g.tipo, g.verbas, g.rubricas, g.chave, g.valor_consist, "
        "g.valor_ergon, g.dif, g.situacao, g.causa, g.causa_texto" + (", g.vantagem, g.tem_atributo " if novas else " ")
        + "FROM ff_grupos g JOIN ff_pessoas p USING (projeto_id, mesano, pessoa_id) "
        f"WHERE g.projeto_id = {pid} AND g.mesano = {md}::date AND NOT g.ignorado AND g.situacao <> {db.q(S_OK)} "
        "ORDER BY abs(g.dif) DESC LIMIT 200000")
    for r in cur:
        ws.append([r["matricula"], r["numfunc"], r["numvinc"], r["empresa"], r["tipo"], r["verbas"], r["rubricas"],
                   _rotulo_chave(r["chave"], r["rubricas"], r["verbas"], rub), float(r["valor_consist"]),
                   float(r["valor_ergon"]), float(r["dif"]), r["situacao"], r["causa"], r["causa_texto"],
                   r.get("vantagem"), r.get("tem_atributo")])
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
