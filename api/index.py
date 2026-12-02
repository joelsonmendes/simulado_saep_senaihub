"""Entrada WSGI para as rotas do simulado na Vercel."""
import io
import logging
from http import HTTPStatus
from urllib.parse import parse_qs

from servidor import Servidor


class Requisicao(Servidor):
    def __init__(self, ambiente, rota):
        self.path = rota
        self.rfile = ambiente["wsgi.input"]
        self.headers = {
            "Content-Length": ambiente.get("CONTENT_LENGTH", ""),
            "Cookie": ambiente.get("HTTP_COOKIE", ""),
            "Content-Type": ambiente.get("CONTENT_TYPE", ""),
        }
        self.wfile = io.BytesIO()
        self.cabecalhos = []

    def send_response(self, status):
        self.status = f"{status} {HTTPStatus(status).phrase}"

    def send_header(self, chave, valor):
        self.cabecalhos.append((chave, valor))

    def end_headers(self):
        pass


def app(ambiente, iniciar_resposta):
    parametros = parse_qs(ambiente.get("QUERY_STRING", ""))
    # A Vercel reescreve as rotas públicas para a mesma função.
    rota = parametros.get("rota", [""])[0]
    caminho = "/api/" + rota if rota else "/"
    requisicao = Requisicao(ambiente, caminho)
    try:
        metodo = ambiente["REQUEST_METHOD"]
        if metodo == "GET":
            requisicao.do_GET()
        elif metodo == "POST":
            requisicao.do_POST()
        else:
            requisicao.responder(405, {"erro": "Método indisponível."}, headers={"Allow": "GET, POST"})
    except Exception:
        logging.exception("Falha no processamento do simulado")
        requisicao = Requisicao(ambiente, caminho)
        requisicao.responder(503, {"erro": "Serviço temporariamente indisponível. Tente novamente."})
    iniciar_resposta(requisicao.status, requisicao.cabecalhos)
    return [requisicao.wfile.getvalue()]
