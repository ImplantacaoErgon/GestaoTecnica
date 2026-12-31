"""
Por que a data prevista na Rota da Atividade Master difere do cronograma.

Só regras sobre o que rota_folha_definitiva.calcular() já calculou: nenhuma
chamada a IA, nenhuma consulta extra ao banco. Mesmos dados = mesmo texto.

Ideia central (_causas): da atividade explicada, volta pela predecessora que
definiu cada data enquanto ela também estiver atrasada. Em cada passo, o atraso
que NÃO veio da predecessora nasceu ali: essas atividades são as causas. O que
sobra negativo é folga do caminho que absorveu parte do atraso.
"""
import math

from .cpm import dias_uteis_entre
from .relatorio_executivo import _parse_data

MAX_CAUSAS = 4


class Contexto:
    """folhas_de: {id do grupo: ids das folhas dele}; deps: dependências como estão no cronograma."""

    def __init__(self, by_id, proj, non_working, hoje, duracao, folhas_de, deps):
        self.by_id, self.proj, self.non_working, self.hoje, self.duracao = by_id, proj, non_working, hoje, duracao
        self.folhas_de, self.deps = folhas_de, deps

    def plano(self, n):
        a = self.by_id[n]
        return _parse_data(a.get("dtini_prev")), _parse_data(a.get("dtfim_prev"))

    def uteis(self, d1, d2):
        return dias_uteis_entre(d1, d2, self.non_working)

    def atraso(self, n):
        """Dias úteis entre o fim planejado e o projetado (>0 = depois do plano)."""
        fim_p = self.plano(n)[1]
        return self.uteis(fim_p, self.proj[n]["fim_proj"]) if fim_p else 0


def _d(d):
    return d.strftime("%d/%m/%Y") if d else "sem data"


def _dias(n):
    return f"{n} dia útil" if n == 1 else f"{n} dias úteis"


def _nome(a):
    nome = a["nome"] if len(a["nome"]) <= 90 else a["nome"][:87].rstrip() + "…"
    return f"{a.get('codigo_wbs') or '—'} “{nome}”"


def _motivo(ctx, n, pred):
    """Frase dizendo por que a atividade n termina em data diferente da planejada."""
    a, p = ctx.by_id[n], ctx.proj[n]
    ini_p, fim_p = ctx.plano(n)
    ini, fim, origem = p["inicio_proj"], p["fim_proj"], p["origem"]
    pct = a.get("percentual_concluido") or 0
    if origem == "concluida":
        return f"terminou em {_d(fim)}; o plano era {_d(fim_p)}"
    if not fim_p:
        return "não tem fim previsto no cronograma"
    if origem == "ritmo":
        feito = f"começou em {_d(ini)} e está com {pct}% depois de {_dias(max(1, ctx.uteis(ini, ctx.hoje)))}"
        if fim <= ctx.hoje:
            return f"{feito}; já deveria ter terminado, então conta como se terminasse hoje"
        return f"{feito}; nesse ritmo termina em {_d(fim)}, e o plano era {_d(fim_p)}"
    motivos = []
    if origem == "hoje":
        situacao = "está bloqueada e ainda não começou" if a["status"] == "Bloqueada" else "ainda não começou"
        motivos.append(f"deveria ter começado em {_d(ini_p)} e {situacao}, então o cálculo conta a partir de hoje")
    elif pred and ini_p and ini > ini_p:
        pred_fim_p = ctx.plano(pred)[1]
        if pred_fim_p and pred_fim_p >= ini_p:
            motivos.append(f"está planejada para começar em {_d(ini_p)}, mas depende de {_nome(ctx.by_id[pred])}, "
                           f"que no próprio cronograma só termina em {_d(pred_fim_p)}")
    if a["status"] == "Em andamento" and pct and not a.get("dtini_real"):
        motivos.append(f"está com {pct}% mas sem início real lançado, então o cálculo conta o que falta a partir de "
                       f"{_d(ini)}")
    elif ini_p:
        cabem, dur = ctx.uteis(ini_p, fim_p) + 1, ctx.duracao(a)
        if dur > cabem:
            horas = f"{float(a.get('prazo_horas') or 0):g}"
            motivos.append(f"o esforço de {horas} h pede {_dias(dur)}, mas entre {_d(ini_p)} e {_d(fim_p)} só "
                           f"cabem {max(0, cabem)}")
    if not motivos:
        motivos.append(f"pelas dependências vai de {_d(ini)} a {_d(fim)}; o plano era de {_d(ini_p)} a {_d(fim_p)}")
    return "; além disso, ".join(motivos)


def _definidora(ctx, n):
    """Predecessora que definiu o início de n (a mais atrasada, se empatam)."""
    return max(ctx.proj[n]["definidoras"], key=ctx.atraso, default=None)


def _causas(ctx, n):
    """Frases com as origens do atraso da folha n, da mais antiga para n."""
    causas, caminho, absorvido = [], [n], 0
    while True:
        pred = _definidora(ctx, n)
        atraso_pred = max(0, ctx.atraso(pred)) if pred else 0
        nasceu_aqui = ctx.atraso(n) - atraso_pred
        if nasceu_aqui > 0:
            causas.append((n, pred, nasceu_aqui))
        else:
            absorvido -= nasceu_aqui
        if not atraso_pred:
            break
        n = pred
        caminho.append(n)
    causas.reverse()
    caminho.reverse()
    # muitas causas: mostra as maiores, na ordem do caminho
    maiores = sorted(causas, key=lambda c: -c[2])[:MAX_CAUSAS]
    itens = [f"{_nome(ctx.by_id[m])} acrescenta {_dias(dias)}: {_motivo(ctx, m, p)}."
             for m, p, dias in causas if (m, p, dias) in maiores]
    resto = [c for c in causas if c not in maiores]
    if resto:
        itens.append(f"Outras {len(resto)} atividades do mesmo caminho acrescentam mais "
                     f"{_dias(sum(c[2] for c in resto))}.")
    if absorvido:
        itens.append(f"Folgas entre as atividades do caminho absorvem {_dias(absorvido)} desse atraso.")
    if len(caminho) > 1:
        cods = [ctx.by_id[c].get("codigo_wbs") or "—" for c in caminho]
        if len(cods) > 8:
            cods = cods[:4] + ["…"] + cods[-3:]
        itens.append("O atraso segue este caminho no cronograma: " + " → ".join(cods) + ".")
    return itens


def _mais_tardia(ctx, ids):
    return max((n for n in ids if n in ctx.proj), key=lambda n: (ctx.proj[n]["fim_proj"], ctx.atraso(n)), default=None)


def _por_que_antes(ctx, n):
    """A folha n é projetada para antes do plano."""
    pred = _definidora(ctx, n)
    fim = ctx.proj[n]["fim_proj"]
    if ctx.proj[n]["origem"] == "predecessora" and pred:
        texto = (f"{_nome(ctx.by_id[n])} pode terminar em {_d(fim)}: o cálculo a inicia logo depois da predecessora "
                f"que termina por último, {_nome(ctx.by_id[pred])} (fim projetado {_d(ctx.proj[pred]['fim_proj'])}), "
                f"sem esperar o início planejado de {_d(ctx.plano(n)[0])}.")
        # predecessora que é grupo com data maior que a das próprias filhas: o
        # plano espera o grupo, mas não há atividade que ocupe esses dias
        for d in ctx.deps:
            grupo = d["predecessora_id"]
            if d["atividade_id"] != n or grupo in ctx.proj or grupo not in ctx.by_id:
                continue
            fim_grupo = ctx.plano(grupo)[1]
            fins = [ctx.plano(f)[1] for f in ctx.folhas_de.get(grupo, ()) if f in ctx.proj and ctx.plano(f)[1]]
            if fim_grupo and fins and fim_grupo > max(fins) and fim_grupo > ctx.proj[pred]["fim_proj"]:
                texto += (f" O cronograma espera o grupo {_nome(ctx.by_id[grupo])} até {_d(fim_grupo)}, mas a última "
                          f"atividade dentro dele termina em {_d(max(fins))}: confira se falta atividade nesse grupo.")
        return texto
    return f"{_nome(ctx.by_id[n])}: {_motivo(ctx, n, pred)}."


def explicar_rede(ctx, alvo, folhas_alvo, plano, prevista, propria, concluida, gargalo, prazo):
    """Planejada x Prevista pela rede. None quando são iguais."""
    if not prevista or prevista == plano:
        return None
    dias = ctx.uteis(plano, prevista)
    titulo = f"Por que a rede prevê {_d(prevista)} e não {_d(plano)}"
    if concluida:
        return {"titulo": titulo, "itens": [f"A atividade-alvo já terminou: {_d(prevista)} é a data real."]}
    folha = _mais_tardia(ctx, folhas_alvo)
    if dias <= 0:
        return {"titulo": titulo, "itens": [_por_que_antes(ctx, folha)] if folha else []}

    if prevista > propria:  # empurrada pelo portão que fecha mais tarde
        fecha = _parse_data(gargalo["fechamento_projetado"])
        itens = [f"O portão “{gargalo['nome']}” fecha em {_d(fecha)}, {_dias(ctx.uteis(prazo, fecha))} depois do "
                 f"prazo dos portões ({_d(prazo)}). A atividade-alvo é empurrada pelos mesmos dias."]
        plano_portao = _parse_data(gargalo["fechamento_previsto_plano"])
        if plano_portao and plano_portao > prazo:
            itens.append(f"No próprio cronograma esse portão já fecha depois do prazo, em {_d(plano_portao)}.")
        ultima = _mais_tardia(ctx, [m["id"] for m in gargalo["_membros"] if ctx.proj.get(m["id"], {}).get("fim_proj") == fecha])
        if ultima:
            itens.append(f"A última atividade a terminar nele é {_nome(ctx.by_id[ultima])}.")
            if ctx.atraso(ultima) > 0:
                itens += _causas(ctx, ultima)
        return {"titulo": titulo, "itens": itens}

    itens = [f"A diferença é de {_dias(dias)} e vem da sequência de predecessoras da atividade-alvo no "
             "cronograma."]
    if folha and ctx.atraso(folha) > 0:
        itens += _causas(ctx, folha)
    elif folha:
        itens.append(f"A atividade-alvo é um grupo planejado para terminar em {_d(plano)}, mas {_nome(ctx.by_id[folha])}, "
                     f"dentro dela, vai até {_d(ctx.proj[folha]['fim_proj'])}.")
    return {"titulo": titulo, "itens": itens}


def aviso_fim_no_passado(ctx, ids):
    """Atividade em aberto não pode terminar no passado: sinal de lançamento
    faltando, que esconde atraso. None se não houver nenhuma entre os ids."""
    vencidas = [n for n in ids if ctx.proj[n]["fim_proj"] < ctx.hoje]
    if not vencidas:
        return None
    lista = ", ".join(ctx.by_id[n].get("codigo_wbs") or "—" for n in vencidas[:6])
    lista += f" e mais {len(vencidas) - 6}" if len(vencidas) > 6 else ""
    return (f"Cuidado: a previsão pode estar otimista. Em aberto, mas com fim projetado já no passado: {lista}. "
            "Lance o início real e atualize o % delas para o cálculo usar o ritmo verdadeiro.")


def explicar_portao(ctx, rp, abertas):
    """Fecha pelo plano x Fecha pela rede, para o detalhe do portão."""
    if not abertas or not rp["fechamento_projetado"]:
        return None
    plano, rede = _parse_data(rp["fechamento_previsto_plano"]), _parse_data(rp["fechamento_projetado"])
    ids = [m["id"] for m in abertas]
    itens = []
    if plano and rede > plano:
        ultima = _mais_tardia(ctx, ids)
        itens.append(f"A última atividade a terminar é {_nome(ctx.by_id[ultima])}, {_dias(ctx.uteis(plano, rede))} "
                     "depois do fechamento planejado.")
        itens += _causas(ctx, ultima)
    elif plano and rede < plano:
        ultima_plano = max((n for n in ids if ctx.plano(n)[1]), key=lambda n: ctx.plano(n)[1], default=None)
        if ultima_plano and ctx.plano(ultima_plano)[1] > rede:
            itens.append(_por_que_antes(ctx, ultima_plano))
        else:
            itens.append("A atividade que fecharia o portão por último no plano já está concluída.")
    aviso = aviso_fim_no_passado(ctx, ids)
    if aviso:
        itens.append(aviso)
    if not itens:
        return None
    titulo = (f"Por que a rede prevê o fechamento em {_d(rede)} e não {_d(plano)}" if plano and rede != plano
              else "Sobre a previsão deste portão")
    return {"titulo": titulo, "itens": itens}


def explicar_ritmo(ctx, plano, prevista_rede, faixa, gargalo, portoes, sem_previsao, prazo):
    """Faixa pelo ritmo real x plano e rede. None quando não há o que explicar."""
    com_ritmo = [rp for rp in portoes if rp["usa_ritmo"] and rp["abertas"]]
    if not com_ritmo:
        return {"titulo": "Por que as três datas do ritmo são iguais à da rede", "itens": [
            "Nenhum portão com atividades em aberto está com “Usar ritmo” ligado. Sem isso não há o que simular: a "
            "faixa repete a data da rede e a chance de cumprir o plano só pode dar 0% ou 100%, sem ser uma "
            "probabilidade medida. Para ter a faixa, ligue “Usar ritmo” em “Configuração dos portões”."]}
    parados = [rp for rp in com_ritmo if rp["chave"] in sem_previsao]
    if parados:
        return {"titulo": "Por que o ritmo real não dá uma data", "itens": [
            f"“{rp['nome']}” tem {rp['abertas']} atividade(s) em aberto e {rp['ritmo']['concluidas_na_janela']} "
            f"concluída(s) nas últimas {rp['ritmo']['janela_semanas']} semanas: nesse ritmo não há como prever o fim."
            for rp in parados]}
    provavel = _parse_data(faixa.get("provavel"))
    if not provavel or provavel == plano:
        return None
    titulo = f"Por que o ritmo real aponta {_d(provavel)} e não {_d(plano)}"
    fecha = _parse_data((gargalo.get("faixa_ritmo") or {}).get("provavel")) if gargalo and gargalo["usa_ritmo"] else None
    if not fecha or fecha <= prazo or provavel == prevista_rede:
        return {"titulo": titulo, "itens": ["No ritmo atual os portões não acrescentam atraso: a data provável é a "
                                           "mesma da rede, pelos motivos dela."]}
    media = f"{gargalo['ritmo']['media_semanal']:g}".replace(".", ",")
    item = (f"O portão “{gargalo['nome']}” é o mais lento: faltam {gargalo['abertas']} atividade(s) e a média das "
            f"últimas {gargalo['ritmo']['janela_semanas']} semanas é de {media} concluída(s) por semana. Assim ele "
            f"fecha por volta de {_d(fecha)}, depois do prazo dos portões ({_d(prazo)}).")
    semanas = (prazo - ctx.hoje).days / 7
    if semanas >= 1:
        item += f" Para fechar no prazo seriam necessárias cerca de {math.ceil(gargalo['abertas'] / semanas)} por semana."
    return {"titulo": titulo, "itens": [item]}
