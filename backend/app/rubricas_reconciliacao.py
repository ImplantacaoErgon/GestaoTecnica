"""179ª rodada — reconciliação planilha × banco das Rubricas por IDENTIDADE.

Pedido do usuário (verbatim): "essas mensagens já ocorriam e já houve diversas
confirmação. Elabore algum procedimento que faça uma análise do que tem na
planilha e como está nosso banco de dados e faça os ajustes necessários."

O problema de fundo
-------------------
Desde a 53ª rodada a chave de reimportação das rubricas é o NÚMERO DA LINHA da
planilha (`linha_planilha`). Quando alguém insere/apaga/reordena linhas no meio
da planilha do cliente, todas as linhas abaixo mudam de número e o upsert por
linha grava o conteúdo de uma rubrica em cima do registro de OUTRA (mesmo id,
mesmo histórico de envio à Techne, mesmo vínculo com atividade). A 175ª rodada
só passou a AVISAR ("em 229 de 564 linhas... o Código ERGON/nome é diferente"),
mas a importação continuou sendo confirmada assim, várias vezes.

A correção
----------
Cada linha da planilha passa a ser casada com o registro do banco que é a MESMA
rubrica — pela identificação dela (Código ERGON, Nome abreviado, Verba 07 e
Descrição do legado) — e não pela posição. O número da linha vira só um dado
(é corrigido no registro casado). Como Código ERGON e Verba repetem de propósito
entre linhas de empresas diferentes (ver migration_029), o casamento é feito em
duas etapas:

  1. Alinhamento de sequência (difflib) entre a ordem do banco e a ordem da
     planilha usando a identificação completa. É o que resolve linhas
     inseridas/apagadas no meio: os blocos iguais casam na ordem certa, mesmo
     com identificações repetidas.
  2. Para o que sobrou (linhas movidas de lugar, identificação parcialmente
     editada, registros sem linha — ex.: Excluídas que voltaram), casamento por
     chaves cada vez mais frouxas: (código, nome, verba, descrição) → (código,
     nome, verba) → (código, nome) → (código, verba) → (verba, descrição) →
     (nome, descrição). Dentro de uma mesma chave, pareia na ordem das linhas.

Resultado (o "plano"), aplicado numa única transação:
  - pares: o registro existente recebe o conteúdo da sua própria linha e o
    número de linha correto (os ids, histórico e vínculos ficam com a rubrica
    certa daqui pra frente);
  - novas: linhas da planilha sem correspondente → INSERT;
  - sumidas: registros sem correspondente → status Excluída, linha_planilha
    NULL (se a rubrica voltar numa planilha futura, é reencontrada pela
    identificação);
  - duplicadas "fantasma": registros sem correspondente cuja identificação
    COMPLETA é igual à de outro registro que casou — cópias deixadas pelas
    importações deslocadas (uma linha que sumiu do fim da planilha ficou com o
    conteúdo de uma rubrica que continua viva em outra linha). São removidas.

Limitação: o que já foi trocado entre ids nas importações deslocadas do passado
(entradas do histórico de envio à Techne e o vínculo com atividade, que são por
id) não tem como ser desfeito com certeza — o banco nunca guardou qual rubrica
cada id era em cada momento. A partir desta rodada isso não volta a acontecer.
"""
import difflib
import re
import unicodedata

from . import db

FAMILIA_ATIVA_IGNORAR = ("Excluída",)


def _norm(v):
    if v is None:
        return ""
    s = str(v).strip()
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"\s+", " ", s)
    if re.fullmatch(r"\d+(\.0+)?", s):  # "00057" == "57", "57.0" == "57"
        s = str(int(float(s)))
    return s


def _ident(r):
    return (_norm(r.get("codigo_ergon")), _norm(r.get("nome_abreviado")),
            _norm(r.get("verba_legado")), _norm(r.get("descricao_legado")))


# (nome da chave, índices de _ident usados, exige todos preenchidos)
_CHAVES = [
    ("código+nome+verba+descrição", (0, 1, 2, 3)),
    ("código+nome+verba", (0, 1, 2)),
    ("código+nome", (0, 1)),
    ("código+verba", (0, 2)),
    ("verba+descrição", (2, 3)),
    ("nome+descrição", (1, 3)),
]
_CHAVES_FORTES = {"identificação idêntica (alinhamento)", "código+nome+verba+descrição", "código+nome+verba", "código+nome"}


def _rotulo(r):
    cod = (r.get("codigo_ergon") or "").strip()
    nome = (r.get("nome_abreviado") or r.get("descricao_legado") or "").strip()
    if cod and nome:
        return f"{cod} - {nome}"
    return cod or nome or f"linha {r.get('linha_planilha')}"


def carregar_existentes(projeto_id):
    return db.fetch_all(
        "SELECT id, linha_planilha, status, codigo_ergon, nome_abreviado, verba_legado, descricao_legado "
        f"FROM rubricas WHERE projeto_id = {db.q(projeto_id)} "
        "ORDER BY linha_planilha NULLS LAST, criado_em, id"
    )


def analisar(existentes, itens):
    """Monta o plano de reconciliação. `existentes`: linhas de carregar_existentes();
    `itens`: itens da planilha (parse_rubricas_document), TODOS. Não grava nada."""
    itens = [it for it in itens if it.get("linha_planilha")]
    itens = sorted(itens, key=lambda it: it["linha_planilha"])
    com_linha = [r for r in existentes if r.get("linha_planilha") is not None]
    com_linha.sort(key=lambda r: r["linha_planilha"])

    par_por_item = {}       # índice em itens -> (registro, chave)
    usados = set()          # ids de registros já casados

    # 1) alinhamento de sequência pela identificação completa
    seq_db = [_ident(r) for r in com_linha]
    seq_pl = [_ident(it) for it in itens]
    sm = difflib.SequenceMatcher(None, seq_db, seq_pl, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            continue
        for k in range(i2 - i1):
            r, j = com_linha[i1 + k], j1 + k
            if not any(seq_pl[j]):
                continue  # linha sem identificação nenhuma: não casa por alinhamento
            par_por_item[j] = (r, "identificação idêntica (alinhamento)")
            usados.add(r["id"])

    # 2) chaves progressivamente mais frouxas para o que sobrou
    for nome_chave, idx in _CHAVES:
        livres_db = {}
        for r in existentes:  # já em ordem de linha (NULLS LAST)
            if r["id"] in usados:
                continue
            ident = _ident(r)
            chave = tuple(ident[i] for i in idx)
            if all(chave):
                livres_db.setdefault(chave, []).append(r)
        if not livres_db:
            break
        for j, it in enumerate(itens):
            if j in par_por_item:
                continue
            ident = _ident(it)
            chave = tuple(ident[i] for i in idx)
            if not all(chave):
                continue
            fila = livres_db.get(chave)
            if fila:
                r = fila.pop(0)
                par_por_item[j] = (r, nome_chave)
                usados.add(r["id"])

    pares, novas = [], []
    for j, it in enumerate(itens):
        if j in par_por_item:
            r, chave = par_por_item[j]
            pares.append({
                "id": r["id"], "linha_anterior": r.get("linha_planilha"), "linha_nova": it["linha_planilha"],
                "chave": chave, "status_anterior": r.get("status"),
                "rotulo_anterior": _rotulo(r), "rotulo_novo": _rotulo(it),
            })
        else:
            novas.append({"linha_nova": it["linha_planilha"], "rotulo": _rotulo(it)})

    ident_casadas = {_ident(r) for r in existentes if r["id"] in usados}
    sumidas, duplicadas = [], []
    for r in existentes:
        if r["id"] in usados:
            continue
        info = {"id": r["id"], "linha_anterior": r.get("linha_planilha"), "status": r.get("status"),
                "rotulo": _rotulo(r)}
        if any(_ident(r)) and _ident(r) in ident_casadas:
            duplicadas.append(info)
        else:
            sumidas.append(info)

    mudaram_linha = [p for p in pares if p["linha_anterior"] != p["linha_nova"]]
    # "Seriam trocadas" pela lógica antiga (por número de linha): a linha da
    # planilha cai num registro que é OUTRA rubrica.
    ident_por_linha = {r["linha_planilha"]: _ident(r) for r in com_linha}
    trocas_evitadas = sum(
        1 for it in itens
        if it["linha_planilha"] in ident_por_linha and ident_por_linha[it["linha_planilha"]] != _ident(it)
    )
    return {
        "pares": pares,
        "novas": novas,
        "sumidas": sumidas,                     # viram Excluída (as que ainda não eram)
        "duplicadas": duplicadas,               # removidas
        "mudaram_linha": len(mudaram_linha),
        "trocas_evitadas": trocas_evitadas,
        "casadas_por_chave_parcial": [p for p in pares if p["chave"] not in _CHAVES_FORTES],
        "reaparecidas": [p for p in pares if p["status_anterior"] == "Excluída"],
    }


def resumo_e_avisos(plano):
    """Resumo numérico + avisos legíveis para a prévia/atualização automática."""
    sumidas_ativas = [s for s in plano["sumidas"] if s["status"] != "Excluída"]
    resumo = {
        "ja_existentes": len(plano["pares"]),
        "novas": len(plano["novas"]),
        "mudaram_de_linha": plano["mudaram_linha"],
        "trocas_evitadas": plano["trocas_evitadas"],
        "sumidas_serao_excluidas": len(sumidas_ativas),
        "duplicadas_removidas": len(plano["duplicadas"]),
        "casadas_por_chave_parcial": len(plano["casadas_por_chave_parcial"]),
        "reaparecidas": len(plano["reaparecidas"]),
    }
    avisos = []
    if plano["mudaram_linha"]:
        avisos.append(
            f"{plano['mudaram_linha']} rubrica(s) mudaram de posição na planilha (linhas inseridas, apagadas ou "
            "reordenadas). Elas foram reconhecidas pela identificação (Código ERGON, nome, verba e descrição) e "
            "cada uma será atualizada no SEU próprio cadastro — o número da linha é corrigido, nenhum dado é "
            "trocado entre rubricas."
            + (f" Pela regra antiga (por número de linha) {plano['trocas_evitadas']} rubrica(s) teriam o conteúdo "
               "trocado com o de outra." if plano["trocas_evitadas"] else "")
        )
    if plano["duplicadas"]:
        exemplos = "; ".join(f'"{d["rotulo"]}"' for d in plano["duplicadas"][:5])
        avisos.append(
            f"{len(plano['duplicadas'])} cadastro(s) duplicado(s) deixados por importações anteriores com linhas "
            f"deslocadas (mesma identificação de outra rubrica que continua na planilha) serão removidos: {exemplos}"
            + (" ..." if len(plano["duplicadas"]) > 5 else "") + "."
        )
    if plano["casadas_por_chave_parcial"]:
        exemplos = "; ".join(
            f'linha {p["linha_nova"]}: "{p["rotulo_anterior"]}" → "{p["rotulo_novo"]}" ({p["chave"]})'
            for p in plano["casadas_por_chave_parcial"][:5]
        )
        avisos.append(
            f"{len(plano['casadas_por_chave_parcial'])} rubrica(s) foram reconhecidas por correspondência PARCIAL "
            f"(código ou nome mudou na planilha) — confira: {exemplos}"
            + (" ..." if len(plano["casadas_por_chave_parcial"]) > 5 else "") + "."
        )
    if plano["reaparecidas"]:
        avisos.append(f"{len(plano['reaparecidas'])} rubrica(s) que estavam Excluídas voltaram à planilha e serão reativadas.")
    return resumo, avisos


def aplicar(projeto_id, plano, itens, selecionadas=None, usuario=None, origem="importação de planilha"):
    """Grava o plano numa única transação. `itens`: TODOS os itens da planilha;
    `selecionadas`: conjunto de linha_planilha cujo CONTEÚDO deve ser gravado (None =
    todas). Linhas desmarcadas na prévia ainda têm o número de linha corrigido (pra
    não deixar a chave inconsistente), só o conteúdo não é atualizado agora; e não
    são inseridas se forem novas. Retorna contagens."""
    from .main import RUBRICA_UPSERT_COLUMNS, _rubrica_campos_gravaveis, _valor_sql, _prelude_autoria_rubricas

    por_linha = {it["linha_planilha"]: it for it in itens if it.get("linha_planilha")}
    sel = set(por_linha) if selecionadas is None else set(selecionadas)
    cols = _rubrica_campos_gravaveis(RUBRICA_UPSERT_COLUMNS)
    if not any("motivo_envio_techne" in it for it in por_linha.values()):
        cols = [c for c in cols if c != "motivo_envio_techne"]  # layout antigo: não apaga motivos

    stmts = []
    prelude = _prelude_autoria_rubricas(usuario, origem)
    if prelude:
        stmts.append(prelude)
    pid = db.q(projeto_id)
    # libera o índice único (projeto_id, linha_planilha) antes de renumerar
    stmts.append(f"UPDATE rubricas SET linha_planilha = NULL WHERE projeto_id = {pid} AND linha_planilha IS NOT NULL;")
    atualizados = 0
    for p in plano["pares"]:
        it = por_linha[p["linha_nova"]]
        sets = [f"linha_planilha = {db.q(p['linha_nova'])}"]
        if p["linha_nova"] in sel:
            sets += [f"{c} = {_valor_sql(it.get(c))}" for c in cols]
            atualizados += 1
        stmts.append(f"UPDATE rubricas SET {', '.join(sets)} WHERE id = {db.q(p['id'])};")
    inseridos = 0
    for n in plano["novas"]:
        if n["linha_nova"] not in sel:
            continue
        it = por_linha[n["linha_nova"]]
        colunas = ["projeto_id", "linha_planilha"] + cols
        valores = [pid, db.q(n["linha_nova"])] + [_valor_sql(it.get(c)) for c in cols]
        stmts.append(f"INSERT INTO rubricas ({', '.join(colunas)}) VALUES ({', '.join(valores)});")
        inseridos += 1
    excluidas = 0
    ids_sumidas = [s["id"] for s in plano["sumidas"]]
    if ids_sumidas:
        lista = ", ".join(db.q(i) for i in ids_sumidas)
        stmts.append(f"UPDATE rubricas SET status = 'Excluída' WHERE id IN ({lista}) AND status <> 'Excluída';")
        excluidas = sum(1 for s in plano["sumidas"] if s["status"] != "Excluída")
    removidas = 0
    if plano["duplicadas"]:
        lista = ", ".join(db.q(d["id"]) for d in plano["duplicadas"])
        stmts.append(f"DELETE FROM rubricas WHERE id IN ({lista});")
        removidas = len(plano["duplicadas"])

    db.execute("BEGIN;\n" + "\n".join(stmts) + "\nCOMMIT", timeout=300)
    return {
        "inseridos": inseridos, "atualizados": atualizados, "excluidas": excluidas,
        "duplicadas_removidas": removidas, "mudaram_de_linha": plano["mudaram_linha"],
    }
