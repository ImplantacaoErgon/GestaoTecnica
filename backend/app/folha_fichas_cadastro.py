"""
181ª rodada — "Comparar Fichas" cruza a ficha financeira com o CADASTRO do Ergon:
Funcionários, Vínculos, Eventos de Cargo e Vantagens (atributos).

As tabelas Eventos e Vantagens alimentam mais de 80% do cálculo da folha, então
a primeira pergunta diante de uma rubrica que o Ergon não calculou (ou calculou
diferente) é sempre a mesma: "o servidor TEM o dado que dispara o cálculo?".
Este módulo responde isso por servidor, com a mesma lógica dos campos
TEM_ATRIBUTO / TEM_EVENTO da procedure TPCR_COMPARA_FOLHA:

  * atributo  — o de-para diz, por verba, qual VANTAGEM do Ergon a carrega
                (coluna "atributo", ex.: R00032_QUINQUENIO). O servidor tem essa
                vantagem VIGENTE na competência? (Sim/Não)
  * evento    — o servidor tem evento de provimento (cargo) e/ou de designação
                (função) vigente? ("Com PROV Sem DESIG" etc.)

Tudo aqui é puro (sem banco): o motor em folha_fichas.py carrega as linhas e
chama montar_cad() / diagnosticar_cadastro().
"""
import re
from datetime import date, timedelta

# Eventos de DESIGNAÇÃO (função) x PROVIMENTO (cargo). O Ergon guarda essa natureza em
# TIPO_EVENTO_.NATUREZA_PRINCIPAL (PROVIMENTO, DESIGNACAO, SUBSTITUICAO, SUBST AUSENCIA, CONVOCACAO, OUTROS).
# Quando a planilha de tipos de evento foi carregada, ela manda (ctx["tipos"]); sem ela a natureza é inferida
# do próprio dado: formas de provimento "DESIGNACAO ..." e tipos "FG ..." / "FUNCAO ..." são função.
_NAT_FUNCAO = {"DESIGNACAO", "SUBSTITUICAO", "SUBST AUSENCIA"}   # eventos que pagam função: contam como "designação"
_NAT_ROTULO = {"PROVIMENTO": "Provimento", "DESIGNACAO": "Designação", "SUBSTITUICAO": "Substituição",
               "SUBST AUSENCIA": "Substituição (ausência)", "CONVOCACAO": "Convocação", "OUTROS": "Outros"}
_TIPOS_DESIGNACAO = {"MEMBRO DE CONSELHO", "CONSELHEIRO TUTELAR"}

# Rubricas que dependem de cargo (vencimento) e de função/designação — igual à procedure
RUBRICAS_PROVIMENTO = {"00001", "00002", "00004"}
RUBRICAS_DESIGNACAO = {"00019", "00020", "00021", "00022", "00023", "00024", "00025", "00026"}

# vantagens com parâmetro: só se aponta "parâmetro diferente" quando o atributo tem uma relação
# CONFIÁVEL (>= 60% dos servidores) entre o valor migrado e a referência/valor do Consist
LIMIAR_MODO_ATRIBUTO = 0.60


def _d(iso):
    """'2026-11-30' -> '30/11/2026'"""
    if not iso:
        return "—"
    s = str(iso)[:10]
    return f"{s[8:10]}/{s[5:7]}/{s[0:4]}" if len(s) == 10 and s[4] == "-" else s


def _n(v):
    s = f"{abs(float(v)):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    s = s[:-3] if s.endswith(",00") else s
    return ("-" if v < 0 else "") + s


def limites_mes(mesano):
    """'2026-11-01' -> ('2026-11-01', '2026-11-30')"""
    ano, mes = int(mesano[0:4]), int(mesano[5:7])
    prox = date(ano + (mes == 12), 1 if mes == 12 else mes + 1, 1)
    return f"{ano:04d}-{mes:02d}-01", (prox - timedelta(days=1)).isoformat()


def natureza_principal(ev, tipos=None):
    """NATUREZA_PRINCIPAL do evento (da planilha de tipos, quando carregada; senão inferida)."""
    tipo = (ev.get("tipoevento") or "").strip().upper()
    if tipos and tipo in tipos and tipos[tipo]:
        return tipos[tipo]
    return "DESIGNACAO" if _inferir_designacao(ev) else "PROVIMENTO"


def natureza_rotulo(ev, tipos=None):
    return _NAT_ROTULO.get(natureza_principal(ev, tipos), natureza_principal(ev, tipos).capitalize())


def eh_designacao(ev, tipos=None):
    return natureza_principal(ev, tipos) in _NAT_FUNCAO


def _inferir_designacao(ev):
    tipo = (ev.get("tipoevento") or "").upper()
    forma = (ev.get("formaprov") or "").upper()
    return forma.startswith("DESIGNACAO") or tipo.startswith("FG ") or tipo.startswith("FUNCAO") or tipo in _TIPOS_DESIGNACAO


def _vigente(dtini, dtfim, ini, fim):
    """Vigência concomitante com [ini, fim] (pack_hades.eh_concomitante da procedure)."""
    return (not dtini or dtini <= fim) and (not dtfim or dtfim >= ini)


def novo_ctx(mesano, vinculos, eventos, vantagens, modo_atributo=None, tipos=None, cargos=None):
    ini, fim = limites_mes(mesano)
    return {"ini": ini, "fim": fim, "mes_rot": f"{mesano[5:7]}/{mesano[0:4]}",
            "vinculos": bool(vinculos), "eventos": bool(eventos), "vantagens": bool(vantagens),
            "modo_atributo": modo_atributo or {}, "tipos": tipos or {}, "cargos": cargos or {}}


def montar_cad(vinc, eventos_pessoa, eventos_vincant, vantagens_pessoa, ctx, pensionista=False):
    """Cadastro de UM servidor na competência.

    vinc: linha de ff_cad_vinculos ou None; eventos_pessoa: eventos do (numfunc, numvinc);
    eventos_vincant: eventos do numvincant (designações migradas ficam no vínculo anterior);
    vantagens_pessoa: vantagens do (numfunc, numvinc)."""
    ini, fim = ctx["ini"], ctx["fim"]
    evs, futuros, passados = [], [], []
    # A procedure (GET_CARGO_PROV/GET_FUNCAO_DESIG) avalia os eventos NO 1º DIA da competência: evento que começa
    # no meio do mês (ex.: admissão em 06/11) não conta — confirmado contra a TPCR_CONVERGENCIA_FOLHA (182ª rodada).
    cargos = ctx.get("cargos") or {}
    for e in list(eventos_pessoa or ()) + [x for x in (eventos_vincant or ()) if eh_designacao(x, ctx.get("tipos"))]:
        if cargos:
            # GET_CARGO_PROV / GET_FUNCAO_DESIG juntam o evento com CARGOS: provimento só com CARGO_FUNCAO='C', função só com 'F'
            tipo_cargo = cargos.get(str(e.get("cargo") or "").strip())
            if tipo_cargo != ("F" if eh_designacao(e, ctx.get("tipos")) else "C"):
                continue
        if _vigente(e.get("dtini"), e.get("dtfim"), ini, ini):
            evs.append({**e, "natureza": "D" if eh_designacao(e, ctx.get("tipos")) else "P",
                        "natureza_rot": natureza_rotulo(e, ctx.get("tipos"))})
        elif e.get("dtini") and e["dtini"] > ini:
            futuros.append(e)
        else:
            passados.append(e)
    futuros.sort(key=lambda e: e["dtini"])
    passados.sort(key=lambda e: e.get("dtfim") or "")
    prov = sorted((e for e in evs if e["natureza"] == "P"), key=lambda e: e.get("dtini") or "")
    desig = sorted((e for e in evs if e["natureza"] == "D"), key=lambda e: e.get("dtini") or "")
    cargo = prov[-1] if prov else None
    funcao = desig[-1] if desig else None
    vants = []
    for v in vantagens_pessoa or ():
        vants.append({**v, "vigente": _vigente(v.get("dtini"), v.get("dtfim"), ini, fim)})

    tem_evento = None
    if ctx["eventos"]:
        tem_evento = ("Com PROV Com DESIG" if cargo and funcao else "Com PROV Sem DESIG" if cargo
                      else "Sem PROV Com DESIG" if funcao else "Sem PROV Sem DESIG")

    # sit_cod/situacao_cadastral: rótulo curto (agrupável); detalhe: texto com datas
    sit, sit_cod, detalhe = None, None, None
    if vinc and ctx["vinculos"]:
        dtvac, dtapo = vinc.get("dtvac"), vinc.get("dtaposent")
        if dtvac and dtvac < ini and not pensionista:     # a procedure marca "Vínculo Desligado" mesmo para aposentado com vacância
            sit_cod, sit, detalhe = "DESLIGADO", "Vínculo desligado", f"Vínculo desligado (vacância em {_d(dtvac)})" + (f", aposentado desde {_d(dtapo)}" if dtapo else "")
        elif dtapo and dtapo <= fim:
            sit_cod, sit, detalhe = "APOSENTADO", "Aposentado", f"Aposentado desde {_d(dtapo)}"
        elif ctx["eventos"] and not cargo and not funcao and not pensionista and not dtvac:
            sit_cod, sit = "SEM_EVENTO", "Sem evento de cargo"
            detalhe = f"Sem evento de cargo/designação vigente em {ctx['mes_rot']}"
            if futuros:
                f0 = futuros[0]
                detalhe += f" — o evento {f0.get('tipoevento') or ''} (cargo {f0.get('cargo') or '—'}) só começa em {_d(f0['dtini'])}, depois do 1º dia da competência (a procedure avalia os eventos no dia 1)"
                sit = "Evento de cargo só começa depois"
            elif passados:
                p0 = passados[-1]
                detalhe += f" — o último evento ({p0.get('tipoevento') or ''}, cargo {p0.get('cargo') or '—'}) terminou em {_d(p0.get('dtfim'))}"
                sit = "Evento de cargo já encerrado"
            else:
                detalhe += " — o servidor não tem nenhum evento de cargo no cadastro"
                sit = "Sem nenhum evento de cargo"
    elif ctx["vinculos"] and not vinc:
        sit_cod, sit, detalhe = "SEM_VINCULO", "Vínculo fora do cadastro", "Vínculo não encontrado no cadastro do Ergon"
    return {"vinculo": vinc, "eventos": evs, "cargo": cargo, "funcao": funcao, "vantagens": vants,
            "tem_evento": tem_evento, "situacao_cadastral": sit, "sit_cod": sit_cod, "detalhe": detalhe}


def _desc_vantagem(v, ctx):
    partes = [v["vantagem"]]
    if v.get("valor") is not None:
        partes.append(f"valor {_n(v['valor'])}")
    if v.get("info"):
        partes.append(f"“{v['info']}”")
    partes.append(f"vigência {_d(v.get('dtini'))} a {_d(v.get('dtfim')) if v.get('dtfim') else 'sem fim'}")
    partes.append("carga automática da migração" if v.get("obs_migracao") else "lançamento manual" + (f" ({v['obs'][:60]})" if v.get("obs") else ""))
    return ", ".join(partes)


def atributos_do_grupo(g, idx, cad, ctx):
    """(vantagem, tem_atributo, dicas) do grupo de verbas/rubricas."""
    if not (cad and ctx["vantagens"]):
        return None, None, []
    esperadas = sorted({a for v in g["_vs"] for a in idx.info_verba.get(v, {}).get("atributos", ())})
    rs = set(g["_rs"])
    vigentes = {v["vantagem"]: v for v in cad["vantagens"] if v["vigente"]}
    todas = cad["vantagens"]
    if esperadas:
        achou = [a for a in esperadas if a in vigentes]
        if achou:
            return achou[0], "Sim", []
        # não tem a esperada vigente — o que existe?
        fora = [v for v in todas if v["vantagem"] in esperadas and not v["vigente"]]
        rubs_esp = {m.group(1) for a in esperadas for m in [re.match(r"^R(\d{5})_", a)] if m} | rs
        variante = [v for v in vigentes.values() if v.get("rubrica") in rubs_esp and v["vantagem"] not in esperadas]
        if fora:
            v = fora[0]
            return esperadas[0], "Não", [("ATRIBUTO_FORA_VIGENCIA",
                f"O servidor tem o atributo {v['vantagem']}, mas a vigência ({_d(v.get('dtini'))} a {_d(v.get('dtfim')) if v.get('dtfim') else 'sem fim'}) "
                f"não cobre {ctx['mes_rot']} — o Ergon ignora o atributo nesta competência.")]
        if variante:
            v = variante[0]
            return esperadas[0], "Não", [("ATRIBUTO_OUTRA_VARIANTE",
                f"O de-para espera o atributo {', '.join(esperadas)}, mas o servidor tem {v['vantagem']} (mesma rubrica, outra variante — "
                f"ex.: ativo x aposentado). Confira o atributo cadastrado e o de-para desta empresa.")]
        return esperadas[0], "Não", [("SEM_ATRIBUTO",
            f"O servidor não possui o atributo {', '.join(esperadas)} vigente em {ctx['mes_rot']} no Ergon — a verba do Consist migra por atributo "
            f"e a vantagem não foi criada pela migração (ou foi criada para outro período).")]
    # de-para sem atributo: usa o que o servidor tiver ligado às rubricas do grupo
    rel = [v for v in todas if v.get("rubrica") in rs]
    if rel:
        vig = [v for v in rel if v["vigente"]]
        return (vig or rel)[0]["vantagem"], "Sim" if vig else "Não", []
    return None, None, []


def _modo(ctx, atributo):
    return (ctx.get("modo_atributo") or {}).get(atributo)


def diagnosticar_cadastro(g, verbas, idx, cad, ctx, presenca, tem_numfunc):
    """Dicas [(causa, texto)] vindas do cadastro + (vantagem, tem_atributo)."""
    if not cad:
        return [], None, None
    dicas = []
    sit = g["situacao"]
    rs = set(g["_rs"])
    vantagem, tem_atr, d_attr = atributos_do_grupo(g, idx, cad, ctx)
    if vantagem and tem_atr == "Sim":
        dup = [v for v in cad["vantagens"] if v["vantagem"] == vantagem and v["vigente"]]
        if len(dup) > 1:
            dicas.append(("ATRIBUTO_DUPLICADO",
                "O servidor tem %d lançamentos vigentes do atributo %s. A rotina de comparação responde 'Não' para atributo duplicado "
                "(a consulta devolve mais de uma linha) e o cálculo da folha pode pagar em dobro ou ignorar — ajuste o cadastro." % (len(dup), vantagem)))
    nao_calculada = sit in ("RUBRICA SIGEP NÃO CALCULADA", "RUBRICA SIGEP NÃO PROGRAMADA")
    vc, ve = g["valor_consist"], g["valor_ergon"]
    rej = cad.get("rejeicoes") or []                       # rejeições da migração (183ª rodada)

    def _dica_rejeicao(rows):
        from . import folha_fichas_rejeicoes as fr
        return ("REJEICAO_MIGRACAO", fr.texto_diagnostico(rows, ctx.get("rej_indice"), vinculo_existe=bool(cad.get("vinculo")),
                                                          evento_vigente=bool(cad.get("cargo") or cad.get("funcao"))))

    if sit == "VÍNCULO NÃO MIGRADO":
        if ctx["vinculos"]:
            vm = cad.get("vinculo_por_matricula")
            if vm:
                dicas.append(("NAO_MIGRADO", f"A matrícula {cad.get('matricula')} existe nos vínculos do Ergon (NUMFUNC/NUMVINC {vm['numfunc']}/{vm['numvinc']}), "
                              "mas a ficha do Consist veio sem NUMFUNC/NUMVINC — ligar a ficha ao vínculo migrado."))
            else:
                dicas.append(("NAO_MIGRADO", f"A matrícula {cad.get('matricula') or '—'} não consta nos Vínculos nem nos Pensionistas (FLEX_CAMPO_14) do Ergon — o vínculo/pensionista ainda não foi migrado (ou a matrícula difere do Consist)."))
        if rej:
            dicas.insert(0, _dica_rejeicao(rej))
        return dicas, None, None

    # ---- servidor sem ficha no Ergon / não migrado: o cadastro explica o porquê
    if sit == "SEM FICHA NO ERGON":
        if cad.get("numpens"):
            pe = cad.get("pensionista") or {}
            quem = f"{pe['nome']} (NUMPENS {cad['numpens']})" if pe.get("nome") else f"NUMPENS {cad['numpens']}"
            dicas.append(("PENSIONISTA_SEM_FICHA", f"Pensionista {quem} cadastrado no Ergon (NUMFUNC/NUMVINC {cad.get('numfunc')}/{cad.get('numvinc')}), "
                          "mas sem ficha financeira calculada nesta competência — a folha de pensionistas ainda não foi calculada no Ergon para ele."))
        elif cad["sit_cod"] == "DESLIGADO":
            dicas.append(("VINCULO_DESLIGADO", f"{cad['detalhe']}: o vínculo está encerrado no Ergon e por isso não tem ficha, mas o Consist ainda pagou — confira o desligamento."))
        elif cad["sit_cod"] == "SEM_EVENTO":
            dicas.append(("SEM_EVENTO_CARGO", f"{cad['detalhe']} — sem provimento o Ergon não calcula a folha do vínculo."))
        elif cad["sit_cod"] == "APOSENTADO":
            dicas.append(("APOSENTADO_SEM_FICHA", f"{cad['detalhe']}: aposentado sem ficha calculada no Ergon nesta competência — confira se o benefício/provento foi calculado (regra de aposentadoria, paridade) ou se o servidor ficou fora da folha."))
        elif cad["sit_cod"] == "SEM_VINCULO":
            dicas.append(("DE_PARA", "O NUMFUNC/NUMVINC da ficha do Consist não consta nos vínculos do Ergon — vínculo não carregado."))
        elif cad["tem_evento"] and cad["sit_cod"] in (None, "APOSENTADO"):
            dicas.append(("SEM_FICHA_COM_CADASTRO", f"O vínculo está no Ergon com {cad['tem_evento'].lower()} ({cad['cargo']['cargo'] if cad['cargo'] else 'sem cargo'}"
                          f"{', ref. ' + cad['cargo']['referencia'] if cad['cargo'] and cad['cargo'].get('referencia') else ''}) mas não tem ficha calculada nesta competência — o cálculo não rodou para ele ou foi excluído da folha."))
        if rej:
            dicas.insert(0, _dica_rejeicao(rej))
        return dicas, vantagem, tem_atr

    # ---- grupos de valor
    if nao_calculada:
        if cad["sit_cod"] == "DESLIGADO":
            dicas.append(("VINCULO_DESLIGADO", f"{cad['detalhe']} — o Ergon não calcula para vínculo encerrado antes da competência."))
        elif cad["sit_cod"] == "SEM_EVENTO":
            dicas.append(("SEM_EVENTO_CARGO", f"{cad['detalhe']} — sem provimento o Ergon não calcula."))
        if ctx["eventos"]:
            if rs & RUBRICAS_PROVIMENTO and not cad["cargo"]:
                dicas.append(("SEM_PROVIMENTO", f"Rubrica de vencimento ({', '.join(sorted(rs & RUBRICAS_PROVIMENTO))}) sem evento de provimento (cargo) vigente em {ctx['mes_rot']} — sem cargo o Ergon não calcula."))
            if rs & RUBRICAS_DESIGNACAO and not cad["funcao"]:
                dicas.append(("SEM_DESIGNACAO", f"Rubrica de função/designação ({', '.join(sorted(rs & RUBRICAS_DESIGNACAO))}) sem evento de designação vigente em {ctx['mes_rot']}."))
        if rej and any(c in ("SEM_EVENTO_CARGO", "SEM_PROVIMENTO", "SEM_DESIGNACAO") for c, _ in dicas):
            # o evento que faltaria foi rejeitado na migração: é a causa raiz do "sem provimento/designação"
            dicas.insert(0, _dica_rejeicao([r for r in rej if r["escopo"] in ("evento", "vinculo")] or rej))
        dicas.extend(d_attr)
        if tem_atr == "Sim" and vantagem:
            v = next((x for x in cad["vantagens"] if x["vantagem"] == vantagem and x["vigente"]), None)
            if v:
                dicas.append(("ATRIBUTO_SEM_CALCULO",
                    f"O atributo existe e está vigente ({_desc_vantagem(v, ctx)}), mas o Ergon não calculou a rubrica — a causa está na fórmula/condições "
                    f"(regime, categoria, cargo, jornada) e não na falta do dado."))
    elif sit == "RUBRICA CONSIST AUSENTE FF":
        rel = [v for v in cad["vantagens"] if v.get("rubrica") in rs and v["vigente"]]
        if rel:
            dicas.append(("ATRIBUTO_SO_ERGON",
                f"O Ergon pagou porque o servidor tem o atributo {_desc_vantagem(rel[0], ctx)}; o Consist não pagou — atributo a mais no Ergon ou verba ausente no Consist."))
        dicas.extend(d_attr if not rel else [])
    elif sit in ("RUBRICA CONSIST A MAIOR", "RUBRICA SIGEP A MAIOR") and vantagem and tem_atr == "Sim":
        v = next((x for x in cad["vantagens"] if x["vantagem"] == vantagem and x["vigente"]), None)
        modo = _modo(ctx, vantagem)
        if v and v.get("valor") is not None and modo:
            ref_c = max((verbas[x].get("ref") for x in g["_vs"] if verbas[x].get("ref") is not None), default=None)
            alvo, rot = (ref_c, "referência") if modo["modo"] == "ref" else (vc, "valor")
            if alvo is not None and abs(float(v["valor"]) - float(alvo)) > (0.0051 if modo["modo"] == "ref" else TOLERANCIA_VALOR):
                razao = ""
                if alvo and float(alvo) > 0:
                    r = float(v["valor"]) / float(alvo)
                    razao = f" (o atributo está {r:.2f}× o do Consist)".replace(".", ",")
                dicas.append(("ATRIBUTO_PARAMETRO",
                    f"O atributo {vantagem} foi migrado com valor {_n(v['valor'])}, mas o Consist tem {rot} {_n(alvo)}{razao} — nos demais servidores esta vantagem costuma "
                    f"ter {rot} igual ao valor do atributo ({modo['pct']:.0f}% dos casos). Provável erro de migração do parâmetro."))
            else:
                dicas.append(("ATRIBUTO_OK",
                    f"O atributo {vantagem} está vigente e o parâmetro migrado ({_n(v['valor'])}) confere com o {rot} do Consist — a diferença vem da regra/base de cálculo do Ergon, não do cadastro."))
        elif v:
            dicas.append(("ATRIBUTO_OK", f"O atributo {vantagem} está vigente ({_desc_vantagem(v, ctx)}) — a diferença vem da regra/base de cálculo, não da falta do atributo."))
    return dicas, vantagem, tem_atr


TOLERANCIA_VALOR = 0.05
