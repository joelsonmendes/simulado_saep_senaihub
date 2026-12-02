import csv
import hmac
import io
import json
import os
import secrets
import socket
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from questoes import QUESTOES, TOTAL_M, TOTAL_P

BASE = Path(__file__).resolve().parent
ONLINE = bool(os.environ.get("VERCEL") or os.environ.get("DATABASE_URL"))
CHAVE = os.environ.get("SAEP_SENHA") or (None if ONLINE else secrets.token_urlsafe(12))
SEGREDO_SESSAO = os.environ.get("SAEP_SESSAO") or (None if ONLINE else secrets.token_urlsafe(32))
DURACAO_SESSAO = 8 * 60 * 60
COOKIE_FLAGS = "HttpOnly; SameSite=Strict; Path=/" + ("; Secure" if ONLINE else "")


class BancoPostgres:
    def __init__(self, conexao):
        self.conexao = conexao

    def execute(self, sql, parametros=()):
        if sql == "BEGIN IMMEDIATE":
            # Preserva a serialização das escritas do banco local.
            return self.conexao.execute("SELECT pg_advisory_xact_lock(81202611)")
        if sql.startswith("INSERT OR IGNORE"):
            sql = sql.replace("INSERT OR IGNORE", "INSERT", 1) + " ON CONFLICT (pin) DO NOTHING"
        return self.conexao.execute(sql.replace("rowid DESC", "id DESC").replace("COLLATE NOCASE", "").replace("?", "%s"), parametros)


@contextmanager
def banco():
    if ONLINE:
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5, row_factory=dict_row,
                              prepare_threshold=None) as conexao:
            conexao.execute("SET LOCAL search_path = simulado_saep, pg_catalog")
            yield BancoPostgres(conexao)
        return

    db = sqlite3.connect(os.environ.get("SAEP_BANCO", BASE / "resultados_saep_v2.sqlite3"))
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def assinar_sessao(valor):
    return hmac.digest(SEGREDO_SESSAO.encode(), valor.encode(), "sha256").hex()


def emitir_sessao():
    valor = f"{int(time.time()) + DURACAO_SESSAO}.{secrets.token_urlsafe(24)}"
    return f"{valor}.{assinar_sessao(valor)}"


def sessao_valida(token):
    if not SEGREDO_SESSAO or len(token) > 150:
        return False
    try:
        corpo, assinatura = token.rsplit(".", 1)
        validade, _ = corpo.split(".", 1)
        return int(validade) > time.time() and hmac.compare_digest(assinatura.encode(), assinar_sessao(corpo).encode())
    except ValueError:
        return False


def iniciar_banco():
    with banco() as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS turmas (
                pin TEXT PRIMARY KEY, nome TEXT NOT NULL, aberta INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS tentativas (
                token TEXT PRIMARY KEY, pin TEXT NOT NULL REFERENCES turmas(pin),
                aluno TEXT NOT NULL, identidade TEXT NOT NULL,
                respostas TEXT, entrega INTEGER, UNIQUE(pin, identidade)
            );
        """)

def pontuar(respostas):
    return [resposta == questao["correta"] for resposta, questao in zip(respostas, QUESTOES)]

def resultado(respostas):
    acertos = pontuar(respostas)
    return {"acertos": sum(acertos), "total": len(QUESTOES),
            "matematica": sum(acertos[:TOTAL_M]), "portugues": sum(acertos[TOTAL_M:]),
            "totalMatematica": TOTAL_M, "totalPortugues": TOTAL_P}

def relatorio(db, pin):
    turma = db.execute("SELECT * FROM turmas WHERE pin = ?", (pin,)).fetchone()
    if turma is None:
        raise ValueError("Turma não encontrada.")
    tentativas = db.execute("SELECT aluno, respostas, entrega FROM tentativas WHERE pin = ? ORDER BY aluno COLLATE NOCASE", (pin,)).fetchall()
    alunos = []
    por_item = [0] * len(QUESTOES)
    for tentativa in tentativas:
        if tentativa["respostas"] is None:
            continue
        respostas = json.loads(tentativa["respostas"])
        por_item = [total + acerto for total, acerto in zip(por_item, pontuar(respostas))]
        alunos.append({"nome": tentativa["aluno"], "entrega": tentativa["entrega"], **resultado(respostas)})
    return {"turma": dict(turma), "total": len(QUESTOES), "totalMatematica": TOTAL_M,
            "totalPortugues": TOTAL_P, "inscritos": len(tentativas), "alunos": alunos,
            "itens": [{"area": q["area"], "texto": q["comando"], "acertos": total}
                      for q, total in zip(QUESTOES, por_item)]}

class Servidor(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def responder(self, status, dados, tipo="application/json; charset=utf-8", headers=None):
        if not isinstance(dados, bytes):
            dados = json.dumps(dados, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(dados)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for chave, valor in (headers or {}).items():
            self.send_header(chave, valor)
        self.end_headers()
        self.wfile.write(dados)

    def docente(self):
        return any(sessao_valida(item.strip().removeprefix("saep="))
                   for item in self.headers.get("Cookie", "").split(";")
                   if item.strip().startswith("saep="))

    def do_GET(self):
        rota = urlsplit(self.path).path
        if rota == "/":
            self.responder(200, (BASE / "interface.html").read_bytes(), "text/html; charset=utf-8")
            return
        if not rota.startswith("/api/docente/"):
            self.responder(404, {"erro": "Página não encontrada."})
            return
        if not self.docente():
            self.responder(401, {"erro": "Entre no painel do docente."})
            return
        with banco() as db:
            if rota == "/api/docente/turmas":
                turmas = db.execute("SELECT * FROM turmas ORDER BY rowid DESC")
                self.responder(200, [dict(turma) for turma in turmas])
                return
            partes = rota.split("/")
            if len(partes) not in (4, 5) or (len(partes) == 5 and partes[4] != "csv"):
                self.responder(404, {"erro": "Página não encontrada."})
                return
            try:
                dados = relatorio(db, partes[3])
            except ValueError as erro:
                self.responder(404, {"erro": str(erro)})
                return
            if len(partes) == 4:
                self.responder(200, dados)
                return
        saida = io.StringIO()
        tabela = csv.writer(saida, delimiter=";")
        tabela.writerow(["Aluno", f"Matemática ({TOTAL_M})", f"Português ({TOTAL_P})", f"Total ({len(QUESTOES)})", "Aproveitamento (%)"])
        for aluno in dados["alunos"]:
            nome = aluno["nome"]
            if nome.startswith(("=", "+", "-", "@")):
                nome = "'" + nome
            tabela.writerow([nome, aluno["matematica"], aluno["portugues"], aluno["acertos"],
                            f'{100 * aluno["acertos"] / aluno["total"]:.1f}'.replace(".", ",")])
        self.responder(200, saida.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                       {"Content-Disposition": f'attachment; filename="SAEP_{partes[3]}.csv"'})

    def do_POST(self):
        rota = urlsplit(self.path).path
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            self.responder(415, {"erro": "Formato inválido."})
            return
        try:
            tamanho = int(self.headers.get("Content-Length", "0"))
            if not 0 < tamanho <= 8192:
                raise ValueError("Tamanho de solicitação inválido.")
            dados = json.loads(self.rfile.read(tamanho))
            if not isinstance(dados, dict):
                raise ValueError("Solicitação inválida.")
            if rota == "/api/login":
                senha = str(dados.get("senha", ""))
                if not CHAVE or not SEGREDO_SESSAO:
                    self.responder(503, {"erro": "O acesso docente precisa ser configurado."})
                    return
                if not hmac.compare_digest(senha.encode(), CHAVE.encode()):
                    self.responder(401, {"erro": "Senha incorreta."})
                    return
                self.responder(200, {}, headers={"Set-Cookie": f"saep={emitir_sessao()}; Max-Age={DURACAO_SESSAO}; {COOKIE_FLAGS}"})
                return
            if rota == "/api/sair":
                self.responder(200, {}, headers={"Set-Cookie": f"saep=; Max-Age=0; {COOKIE_FLAGS}"})
                return
            if rota.startswith("/api/docente/") and not self.docente():
                self.responder(401, {"erro": "Entre no painel do docente."})
                return
            with banco() as db:
                db.execute("BEGIN IMMEDIATE")
                resposta = self.processar(db, rota, dados)
            self.responder(200, resposta)
        except ValueError as erro:
            self.responder(400, {"erro": str(erro)})

    def processar(self, db, rota, dados):
        nome = " ".join(str(dados.get("nome", "")).split())
        pin = str(dados.get("pin", "")).strip()
        if rota == "/api/docente/criar":
            if not 2 <= len(nome) <= 100:
                raise ValueError("Informe o nome da turma.")
            while True:
                pin = str(secrets.randbelow(900000) + 100000)
                cursor = db.execute("INSERT OR IGNORE INTO turmas (pin, nome) VALUES (?, ?)", (pin, nome))
                if cursor.rowcount:
                    return {"pin": pin}
        if rota == "/api/docente/encerrar":
            db.execute("UPDATE turmas SET aberta = 0 WHERE pin = ?", (pin,))
            return {}
        if rota == "/api/entrar":
            if len(nome.split()) < 2 or len(nome) > 120 or not all(any(c.isalpha() for c in parte) for parte in nome.split()):
                raise ValueError("Informe seu nome completo.")
            turma = db.execute("SELECT * FROM turmas WHERE pin = ?", (pin,)).fetchone()
            if turma is None or not turma["aberta"]:
                raise ValueError("PIN inválido ou turma encerrada.")
            identidade = unicodedata.normalize("NFC", nome.casefold())
            token = secrets.token_urlsafe(32)
            cursor = db.execute(
                "INSERT INTO tentativas (token, pin, aluno, identidade) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (pin, identidade) DO NOTHING", (token, pin, nome, identidade)
            )
            if not cursor.rowcount:
                raise ValueError("Já existe uma entrada com esse nome na turma. Retome no navegador em que você iniciou ou procure o docente.")
            return {"token": token, "turma": turma["nome"], "nome": nome,
                    "questoes": [{k: v for k, v in q.items() if k != "correta"} for q in QUESTOES]}
        if rota == "/api/entregar":
            tentativa = db.execute("SELECT * FROM tentativas WHERE token = ?", (str(dados.get("token", "")),)).fetchone()
            if tentativa is None:
                raise ValueError("Tentativa inválida.")
            if tentativa["respostas"] is not None:
                return resultado(json.loads(tentativa["respostas"]))
            aberta = db.execute("SELECT aberta FROM turmas WHERE pin = ?", (tentativa["pin"],)).fetchone()["aberta"]
            if not aberta:
                raise ValueError("O docente encerrou a turma.")
            respostas = dados.get("respostas")
            if not isinstance(respostas, list) or len(respostas) != len(QUESTOES) or any(type(valor) is not int or not 0 <= valor < len(q["alternativas"])
                       for valor, q in zip(respostas, QUESTOES)):
                raise ValueError("Responda a todas as questões.")
            db.execute("UPDATE tentativas SET respostas = ?, entrega = ? WHERE token = ?",
                       (json.dumps(respostas), int(time.time()), tentativa["token"]))
            return resultado(respostas)
        raise ValueError("Operação desconhecida.")

if __name__ == "__main__":
    if not ONLINE:
        iniciar_banco()
    porta = int(os.environ.get("SAEP_PORTA", "8080"))
    servidor = ThreadingHTTPServer(("0.0.0.0", porta), Servidor)
    print(f"Docente: http://localhost:{porta}/", flush=True)
    print(f"Senha do docente: {CHAVE}", flush=True)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rede:
            rede.connect(("192.0.2.1", 80))
            print(f"Endereço para alunos na mesma rede: http://{rede.getsockname()[0]}:{porta}/", flush=True)
    except OSError:
        print("Consulte o endereço IPv4 da rede local para compartilhar com os alunos.", flush=True)
    servidor.serve_forever()
