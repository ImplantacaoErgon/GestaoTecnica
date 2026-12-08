#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Ponte local Oracle <-> Sistema de Implantação (186ª rodada).

O servidor do sistema fica na nuvem e NÃO alcança o Oracle do cliente (só o seu computador, pela rede/VPN, alcança).
Esta "ponte" roda no SEU computador, usa a SUA conexão com o Oracle (a mesma do extrair_fichas_oracle.py) e deixa a
aba "Comparar Fichas" do sistema, aberta no seu navegador, mandar extrair e carregar tudo com um clique.

  * Só escuta em 127.0.0.1 (este computador) e só atende a página do sistema (cabeçalho Origin conferido).
  * Só faz SELECT, reaproveitando as consultas do extrair_fichas_oracle.py (mesma pasta).
  * Usuário e senha Oracle são pedidos AQUI, no terminal, ao iniciar — a página nunca vê a senha e ela não é gravada.
  * Os CSV continuam sendo gravados em saida_comparar_fichas/AAAA-MM; a página os lê daqui e os envia ao sistema
    pelo mesmo caminho do botão "Escolher CSV" (conferência, descarte das linhas de base, envio em lotes).

Uso (VPN ligada ou na rede do cliente):
    pip install oracledb
    python ferramentas\\ponte_oracle_local.py
    ... deixe a janela aberta e use o cartão "⚡ Extrair do Oracle e carregar" na aba Comparar Fichas.
Ctrl+C encerra.
"""
import argparse
import getpass
import json
import os
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import extrair_fichas_oracle as ex  # noqa: E402  (mesma pasta)

VERSAO = 1
PORTA_PADRAO = 8765
# páginas autorizadas a falar com a ponte (além de qualquer localhost, para testes)
ORIGENS_PADRAO = {"https://implantacaoergon.onrender.com"}
_RE_LOCAL = re.compile(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$")
_RE_HOST = re.compile(r"^(127\.0\.0\.1|localhost)(:\d+)?$")

ARQ_CONSIST = "ficha_financeira_consist.csv"
ARQ_ERGON = "ficha_financeira_ergon.csv"
ARQUIVOS_VALIDOS = {ARQ_CONSIST, ARQ_ERGON, *ex.CADASTRO.keys()}


class Estado:
    usuario = None
    senha = None
    dsn = ex.DSN_PADRAO
    base = os.getcwd()          # pasta onde nasce saida_comparar_fichas/
    origens = set(ORIGENS_PADRAO)
    job = None                  # um trabalho por vez
    lock = threading.Lock()


def conectar():
    ex.oracledb.defaults.fetch_decimals = True
    return ex.oracledb.connect(user=Estado.usuario, password=Estado.senha, dsn=Estado.dsn)


def plano_arquivos(somente):
    """Ordem em que os arquivos nascem (e que a página os carrega): cadastro, Consist, Ergon."""
    nomes = []
    if "cadastro" in somente:
        nomes += list(ex.CADASTRO.keys())
    if "consist" in somente:
        nomes.append(ARQ_CONSIST)
    if "ergon" in somente:
        nomes.append(ARQ_ERGON)
    return nomes


# ----------------------------------------------------------------------------- trabalho de extração
def rodar(job, p):
    def progresso(arquivo, rotulo, n, fim):
        a = job["arquivos"].get(arquivo)
        if a is None:
            return
        a["linhas"] = n
        a["estado"] = "pronto" if fim else "extraindo"
        if fim:
            try:
                a["bytes"] = os.path.getsize(os.path.join(job["pasta"], arquivo))
            except OSError:
                pass
        job["etapa"] = f"{rotulo}: {n:,} linhas".replace(",", ".")

    ex.PROGRESSO = progresso
    conn = None
    try:
        conn = conectar()
        d1 = ex.primeiro_dia(p["mesano"])
        somente = set(p["somente"])
        numfuncs = [int(v) for v in p.get("numfunc", []) if str(v).strip().isdigit()]
        matriculas = [str(v).strip() for v in p.get("matricula", []) if str(v).strip()]
        filtrar = bool(numfuncs or matriculas)
        nfs, mats = numfuncs, [m[:13] for m in matriculas]
        if filtrar:
            job["etapa"] = "Resolvendo os servidores do filtro…"
            nfs, mats = ex.resolver_pessoas(conn, numfuncs, matriculas)
            if not nfs and not mats:
                raise RuntimeError("Nenhum servidor encontrado para os filtros informados.")
        if "cadastro" in somente:
            ex.extrair_cadastro(conn, job["pasta"], nfs, filtrar)
        if "consist" in somente:
            ex.extrair_consist(conn, job["pasta"], d1, nfs, mats, filtrar)
        if "ergon" in somente:
            ex.extrair_ergon(conn, job["pasta"], d1, p.get("numfolha"), nfs, filtrar)
        job["estado"] = "pronto"
        job["etapa"] = "Extração concluída."
    except SystemExit as e:          # o script de linha de comando usa sys.exit(msg)
        job["estado"], job["erro"] = "erro", str(e.code) if e.code not in (None, 0, 2) else "A competência tem mais de uma folha — escolha o NUM_FOLHA."
    except Exception as e:           # noqa: BLE001
        job["estado"], job["erro"] = "erro", str(e)
    finally:
        ex.PROGRESSO = None
        if conn is not None:
            try:
                conn.close()
            except Exception:        # noqa: BLE001
                pass
        job["fim"] = time.time()


def iniciar_job(p):
    with Estado.lock:
        if Estado.job and Estado.job["estado"] == "rodando":
            raise ValueError("Já existe uma extração em andamento.")
        d1 = ex.primeiro_dia(p["mesano"])
        somente = [x for x in p.get("somente", ["consist", "ergon", "cadastro"]) if x in ("consist", "ergon", "cadastro")]
        if not somente:
            raise ValueError("Escolha o que extrair (cadastro, Consist e/ou Ergon).")
        p["somente"] = somente
        pasta = os.path.join(Estado.base, "saida_comparar_fichas", f"{d1:%Y-%m}")
        os.makedirs(pasta, exist_ok=True)
        job = {
            "id": uuid.uuid4().hex[:12], "estado": "rodando", "etapa": "Conectando ao Oracle…", "erro": None,
            "mesano": f"{d1:%Y-%m}", "pasta": pasta, "inicio": time.time(), "fim": None,
            "arquivos": {n: {"nome": n, "estado": "aguardando", "linhas": 0, "bytes": 0} for n in plano_arquivos(somente)},
        }
        Estado.job = job
    threading.Thread(target=rodar, args=(job, p), daemon=True).start()
    return job


def publico(job):
    saida = {k: v for k, v in job.items() if k not in ("pasta", "arquivos")}
    saida["arquivos"] = list(job["arquivos"].values())
    return saida


def listar_folhas(mesano):
    d1 = ex.primeiro_dia(mesano)
    conn = conectar()
    try:
        cur = conn.cursor()
        cur.execute("SELECT NUM_FOLHA, COUNT(*) FROM ERGON.FICHAS_VINCULOS WHERE MES_ANO_FOLHA = :d1 GROUP BY NUM_FOLHA ORDER BY 1", {"d1": d1})
        return [{"numfolha": int(a), "fichas": int(b)} for a, b in cur.fetchall()]
    finally:
        conn.close()


# ----------------------------------------------------------------------------- HTTP
class Manipulador(BaseHTTPRequestHandler):
    server_version = "PonteOracleLocal/1"

    def log_message(self, fmt, *args):        # silencioso; o terminal fica para o progresso
        pass

    # -- segurança: só este computador (Host) e só a página do sistema (Origin)
    def _origem_ok(self):
        origem = self.headers.get("Origin")
        return bool(origem) and (origem in Estado.origens or bool(_RE_LOCAL.match(origem)))

    def _cabecalhos_cors(self):
        origem = self.headers.get("Origin")
        if origem and self._origem_ok():
            self.send_header("Access-Control-Allow-Origin", origem)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Ponte")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Private-Network", "true")   # Chrome: página https -> 127.0.0.1
            self.send_header("Access-Control-Max-Age", "600")

    def _json(self, codigo, obj):
        corpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self._cabecalhos_cors()
        self.end_headers()
        self.wfile.write(corpo)

    def _host_ok(self):
        return bool(_RE_HOST.match(self.headers.get("Host", "")))   # barra DNS rebinding

    def do_OPTIONS(self):
        if not (self._host_ok() and self._origem_ok()):
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self._cabecalhos_cors()
        self.end_headers()

    def _autorizar(self, publico_sem_origem=False):
        if not self._host_ok():
            self._json(403, {"erro": "Host não permitido."})
            return False
        if not self._origem_ok() and not (publico_sem_origem and not self.headers.get("Origin")):
            self._json(403, {"erro": "Origem não autorizada — use a página do sistema."})
            return False
        return True

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        # abrir http://127.0.0.1:8765/status direto no navegador mostra se a ponte está de pé
        if not self._autorizar(publico_sem_origem=(u.path == "/status")):
            return
        try:
            if u.path == "/status":
                return self._json(200, {"ok": True, "versao": VERSAO, "usuario": Estado.usuario, "dsn": Estado.dsn,
                                        "pasta": Estado.base, "job": publico(Estado.job) if Estado.job else None})
            if u.path == "/folhas":
                return self._json(200, {"folhas": listar_folhas((q.get("mesano") or [""])[0])})
            if u.path == "/job":
                if not Estado.job:
                    return self._json(404, {"erro": "Nenhuma extração iniciada."})
                return self._json(200, publico(Estado.job))
            if u.path.startswith("/arquivo/"):
                return self._arquivo(u.path[len("/arquivo/"):])
        except SystemExit as e:
            return self._json(400, {"erro": str(e.code)})
        except Exception as e:           # noqa: BLE001
            return self._json(500, {"erro": str(e)})
        self._json(404, {"erro": "Rota desconhecida."})

    def _arquivo(self, nome):
        job = Estado.job
        if not job or nome not in ARQUIVOS_VALIDOS or nome not in job["arquivos"]:
            return self._json(404, {"erro": "Arquivo não faz parte da extração atual."})
        if job["arquivos"][nome]["estado"] != "pronto":
            return self._json(409, {"erro": "Arquivo ainda não está pronto."})
        caminho = os.path.join(job["pasta"], nome)
        tam = os.path.getsize(caminho)
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Length", str(tam))
        self.send_header("Cache-Control", "no-store")
        self._cabecalhos_cors()
        self.send_header("Access-Control-Expose-Headers", "Content-Length")
        self.end_headers()
        with open(caminho, "rb") as f:
            while True:
                bloco = f.read(1 << 20)
                if not bloco:
                    break
                self.wfile.write(bloco)

    def do_POST(self):
        u = urlparse(self.path)
        if not self._autorizar():
            return
        if self.headers.get("X-Ponte") != "1":
            return self._json(400, {"erro": "Requisição inválida."})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            dados = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/extrair":
                p = {
                    "mesano": str(dados.get("mesano") or ""),
                    "numfolha": int(dados["numfolha"]) if str(dados.get("numfolha") or "").isdigit() else None,
                    "somente": list(dados.get("somente") or ["consist", "ergon", "cadastro"]),
                    "numfunc": [v for v in re.split(r"[,;\s]+", str(dados.get("numfunc") or "")) if v],
                    "matricula": [v.strip() for v in re.split(r"[,;\n]+", str(dados.get("matricula") or "")) if v.strip()],
                }
                return self._json(202, publico(iniciar_job(p)))
        except ValueError as e:
            return self._json(409 if "andamento" in str(e) else 400, {"erro": str(e)})
        except SystemExit as e:
            return self._json(400, {"erro": str(e.code)})
        except Exception as e:           # noqa: BLE001
            return self._json(500, {"erro": str(e)})
        self._json(404, {"erro": "Rota desconhecida."})


def main():
    ap = argparse.ArgumentParser(description="Ponte local Oracle <-> Sistema de Implantação (somente leitura).")
    ap.add_argument("--porta", type=int, default=PORTA_PADRAO)
    ap.add_argument("--dsn", default=ex.DSN_PADRAO, help=f"host:porta/serviço (padrão {ex.DSN_PADRAO})")
    ap.add_argument("--usuario", help="usuário Oracle (senão pergunta)")
    ap.add_argument("--origem", action="append", default=[], help="outra página autorizada (ex.: https://meu-sistema.exemplo.com); repetível")
    ap.add_argument("--pasta", default=os.getcwd(), help="onde criar saida_comparar_fichas/ (padrão: pasta atual)")
    a = ap.parse_args()

    Estado.dsn, Estado.base = a.dsn, os.path.abspath(a.pasta)
    Estado.origens |= {o.rstrip("/") for o in a.origem}
    Estado.usuario = a.usuario or input("Usuário Oracle: ").strip()
    Estado.senha = getpass.getpass("Senha Oracle (não aparece na tela): ")
    print(f"Testando a conexão com {Estado.dsn} …")
    try:
        conectar().close()
    except ex.oracledb.Error as e:
        sys.exit(f"Não consegui conectar: {e}\nConfira se a VPN está ligada e o usuário/senha.")
    print("Conexão Oracle OK.")

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", a.porta), Manipulador)
    except OSError as e:
        sys.exit(f"Não consegui abrir a porta {a.porta}: {e}\n(a ponte já está aberta em outra janela?)")
    print(f"\nPonte ativa em http://127.0.0.1:{a.porta}  (usuário Oracle: {Estado.usuario})")
    print(f"Arquivos em: {os.path.join(Estado.base, 'saida_comparar_fichas')}")
    print("Deixe esta janela aberta e use o cartão \"⚡ Extrair do Oracle e carregar\" na aba Comparar Fichas.  Ctrl+C encerra.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nPonte encerrada.")
    finally:
        Estado.senha = None
        srv.server_close()


if __name__ == "__main__":
    main()
