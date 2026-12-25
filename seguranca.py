"""Proteções do portal: limites de acesso, cabeçalhos, origem e bloqueio de login."""
import ipaddress
import threading
import time
from collections import deque
from urllib.parse import urlsplit

from flask import jsonify, request

LIMITE_CORPO_API = 64 * 1024          # só o backup pode ser maior
LIMITE_CORPO_BACKUP = 20 * 1024 * 1024


def ip_do_cliente():
    """O Render fica atrás do Cloudflare, que sobrescreve CF-Connecting-IP com o IP
    real. O começo do X-Forwarded-For é escrito por quem chama e pode ser forjado:
    fica só de reserva."""
    for valor in (request.headers.get("CF-Connecting-IP"),
                  request.headers.get("X-Forwarded-For", "").split(",")[0], request.remote_addr):
        try:
            return str(ipaddress.ip_address((valor or "").strip()))
        except ValueError:
            continue
    return "desconhecido"


class Limitador:
    """Janela deslizante em memória. Basta porque o portal roda com um processo só
    (gunicorn.conf.py). Com mais de um, isto precisa ir para o banco."""

    def __init__(self, maximo_chaves=20000):
        self._acessos = {}
        self._trava = threading.Lock()
        self._maximo = maximo_chaves

    def passou(self, chave, maximo, janela):
        agora = time.monotonic()
        with self._trava:
            if len(self._acessos) > self._maximo:
                self._acessos = {k: v for k, v in self._acessos.items() if v and agora - v[-1] < 3600}
                if len(self._acessos) > self._maximo:
                    self._acessos.clear()
            fila = self._acessos.setdefault(chave, deque())
            while fila and agora - fila[0] > janela:
                fila.popleft()
            if len(fila) >= maximo:
                return False
            fila.append(agora)
            return True


limitador = Limitador()


def muitas_tentativas(segundos=600):
    r = jsonify({"error": "Muitas requisições. Tente novamente mais tarde."})
    r.status_code = 429
    r.headers["Retry-After"] = str(segundos)
    return r


def proteger_requisicao():
    """before_request: limites gerais e origem dos formulários."""
    ip = ip_do_cliente()
    if request.path.startswith("/static/"):
        return None
    if not limitador.passou(("geral", ip), 300, 300):
        return muitas_tentativas(300)

    if request.path.startswith("/api/"):
        limite = LIMITE_CORPO_BACKUP if request.path == "/api/backup" else LIMITE_CORPO_API
        if (request.content_length or 0) > limite:
            return jsonify({"error": "Conteúdo grande demais"}), 413
        return None

    # Formulários do painel: outro site não pode enviá-los em nome do admin (CSRF).
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origem = request.headers.get("Origin") or request.headers.get("Referer") or ""
        if urlsplit(origem).netloc != request.host:
            return "Origem não permitida. Recarregue a página e tente de novo.", 403
    return None


def cabecalhos(resp):
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.is_secure:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    if not request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp
