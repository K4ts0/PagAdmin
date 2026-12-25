"""
Portal Administrativo — controla clientes (lojas usando o UNISYSTEM) e suas licenças.

Projeto SEPARADO do sistema local (Flask + SQLite) usado nas lojas. Roda no Render
com banco no Supabase, e é onde o dono do negócio:
  - vê as lojas, há quanto tempo falaram com o portal e o estado do backup
  - emite, renova e cancela licenças, e define planos e preços
  - publica atualizações do sistema, primeiro numa loja piloto se quiser

As lojas falam com as rotas /api/*. O resto é só do administrador.

  banco.py      conexão e tabelas        seguranca.py  limites e cabeçalhos
  pacote.py     conferência do .zip      gunicorn.conf.py  servidor
"""
import base64
import json
import math
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from zoneinfo import ZoneInfo

import psycopg
from flask import (Flask, Response, flash, jsonify, redirect, render_template, request,
                   session, url_for)
from itsdangerous import BadSignature, URLSafeSerializer
from psycopg.types.json import Jsonb
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from banco import banco
from pacote import PacoteInvalido, conferir, versao_tupla
from seguranca import cabecalhos, ip_do_cliente, limitador, muitas_tentativas, proteger_requisicao

# O banco guarda tudo em UTC; isto é só para exibir.
FUSO_EXIBICAO = ZoneInfo("America/Sao_Paulo")
JANELA_ONLINE_HORAS = 7        # o programa local faz check-in a cada 6 h
DIAS_AVISO_VENCIMENTO = 7
DIAS_BACKUP_ATRASADO = 3
BACKUPS_GUARDADOS = 5
TABELAS_ESSENCIAIS_BACKUP = ("produtos", "servicos", "clientes", "atendimentos", "compras")

MAXIMO_FALHAS_LOGIN = 8
JANELA_FALHAS_MINUTOS = 15
VALIDADE_ETAPA_LOGIN = 300     # segundos entre a senha e a resposta de segurança

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("Defina a variável de ambiente SECRET_KEY antes de rodar o portal.")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1)
NO_RENDER = bool(os.environ.get("RENDER"))
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=NO_RENDER,
    SESSION_COOKIE_HTTPONLY=True,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,
)
app.before_request(proteger_requisicao)
app.after_request(cabecalhos)
_dispositivos = URLSafeSerializer(app.secret_key, salt="dispositivo-conhecido")
_HASH_FALSO = generate_password_hash(secrets.token_hex(16))


# ============================================================
# ERROS
# ============================================================

@app.errorhandler(psycopg.OperationalError)
def banco_indisponivel(e):
    """O Supabase gratuito pausa o projeto depois de dias sem uso."""
    app.logger.error("Banco indisponível: %s", e)
    msg = "Banco de dados fora do ar. Abra o painel do Supabase e veja se o projeto está pausado."
    if request.path.startswith("/api/"):
        return jsonify({"error": msg}), 503
    return render_template("erro.html", titulo="Banco fora do ar", mensagem=msg), 503


@app.errorhandler(404)
def nao_encontrado(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Não encontrado"}), 404
    return render_template("erro.html", titulo="Página não encontrada",
                           mensagem="O endereço não existe ou a loja foi excluída."), 404


@app.errorhandler(413)
def grande_demais(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Conteúdo grande demais"}), 413
    return render_template("erro.html", titulo="Arquivo grande demais",
                           mensagem="O limite é de 20 MB."), 413


# ============================================================
# AJUDANTES
# ============================================================

def agora():
    return datetime.now(timezone.utc)


def dias_ate(expira_em):
    """Dias restantes arredondados pra cima: com 23h de licença falta 1 dia, não 0."""
    return max(0, math.ceil((expira_em - agora()).total_seconds() / 86400))


def texto(dados, campo, maximo=120):
    valor = dados.get(campo)
    if not isinstance(valor, str):
        return ""
    return " ".join(valor.replace("\x00", "").split())[:maximo]


def uuid_valido(valor):
    try:
        return str(uuid.UUID(str(valor)))
    except ValueError:
        return None


def corpo_json():
    dados = request.get_json(silent=True)
    return dados if isinstance(dados, dict) else {}


def auditar(cur, acao, detalhe=None, usuario=None):
    cur.execute("insert into portal_auditoria (em, usuario, ip, acao, detalhe) values (%s, %s, %s, %s, %s)",
                (agora(), usuario or session.get("admin_usuario"), ip_do_cliente(), acao, detalhe))


def melhor_licenca(licencas):
    """A que vale agora: a ATIVA que vence mais tarde; sem nenhuma, a última que venceu."""
    if not licencas:
        return None
    return max(licencas, key=lambda l: (l["status"] == "ATIVA" and l["expira_em"] > agora(), l["expira_em"]))


def licenca_vale(l):
    return bool(l) and l["status"] == "ATIVA" and l["expira_em"] > agora()


@app.template_filter("datahora")
def _datahora(d):
    return d.astimezone(FUSO_EXIBICAO).strftime("%d/%m/%Y %H:%M") if d else "—"


@app.template_filter("data")
def _data(d):
    return d.astimezone(FUSO_EXIBICAO).strftime("%d/%m/%Y") if d else "—"


@app.template_filter("reais")
def _reais(v):
    if v is None:
        return "—"
    return "R$ " + f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


# ============================================================
# LOGIN — senha primeiro, pergunta de segurança depois
# ============================================================

def _impressao(row):
    """Muda quando a senha muda: derruba as sessões antigas."""
    return row["senha_hash"][-16:]


def login_requerido(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        admin_id = session.get("admin_id")
        if not admin_id:
            return redirect(url_for("login"))
        with banco() as cur:
            cur.execute("select senha_hash from admin_users where id = %s", (admin_id,))
            row = cur.fetchone()
        if not row or session.get("v") != _impressao(row):
            session.clear()
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


def _baldes_login(usuario):
    """Onde as falhas são contadas. Quem já entrou neste navegador tem contagem
    própria: assim um atacante errando de propósito não tranca o dono para fora."""
    try:
        cookie = _dispositivos.loads(request.cookies.get("dispositivo", ""))
        if cookie.get("u") == usuario.lower():
            return [f"dispositivo:{cookie['id']}"]
    except (BadSignature, AttributeError, KeyError):
        pass
    return [f"usuario:{usuario.lower()}", f"ip:{ip_do_cliente()}"]


def _login_bloqueado(cur, baldes):
    desde = agora() - timedelta(minutes=JANELA_FALHAS_MINUTOS)
    for chave in baldes:
        cur.execute("select count(*) as n from login_falhas where chave = %s and em > %s", (chave, desde))
        if cur.fetchone()["n"] >= MAXIMO_FALHAS_LOGIN:
            return True
    return False


def _falhou(cur, baldes, usuario, etapa):
    for chave in baldes:
        cur.execute("insert into login_falhas (chave, em) values (%s, %s)", (chave, agora()))
    cur.execute("delete from login_falhas where em < %s", (agora() - timedelta(days=1),))
    auditar(cur, "login_falhou", etapa, usuario=usuario)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method in ("GET", "HEAD"):
        if session.get("admin_id"):
            return redirect(url_for("dashboard"))
        return render_template("login.html", etapa="senha")

    usuario = texto(request.form, "usuario", 80)
    senha = (request.form.get("senha") or "")[:200]
    if not limitador.passou(("login", ip_do_cliente()), 30, 900):
        return render_template("login.html", etapa="senha", erro="bloqueado"), 429

    baldes = _baldes_login(usuario)
    with banco() as cur:
        if _login_bloqueado(cur, baldes):
            return render_template("login.html", etapa="senha", erro="bloqueado"), 429
        cur.execute("select * from admin_users where usuario = %s", (usuario,))
        row = cur.fetchone()
        # Confere um hash mesmo sem usuário: o tempo de resposta não revela quem existe.
        if not check_password_hash(row["senha_hash"] if row else _HASH_FALSO, senha) or not row:
            _falhou(cur, baldes, usuario, "senha")
            row = None
    if not row:
        return render_template("login.html", etapa="senha", erro="credenciais"), 401

    session.clear()
    session["etapa"] = {"id": str(row["id"]), "em": int(time.time())}
    return redirect(url_for("login_confirmar"))


@app.route("/login/confirmar", methods=["GET", "POST"])
def login_confirmar():
    etapa = session.get("etapa") or {}
    if not etapa or time.time() - etapa.get("em", 0) > VALIDADE_ETAPA_LOGIN:
        session.clear()
        return redirect(url_for("login"))
    with banco() as cur:
        cur.execute("select * from admin_users where id = %s", (etapa["id"],))
        row = cur.fetchone()
        if not row:
            session.clear()
            return redirect(url_for("login"))
        if request.method in ("GET", "HEAD"):
            return render_template("login.html", etapa="resposta", pergunta=row["pergunta_seguranca"])

        baldes = _baldes_login(row["usuario"])
        if _login_bloqueado(cur, baldes):
            session.clear()
            return render_template("login.html", etapa="senha", erro="bloqueado"), 429
        resposta = (request.form.get("resposta_seguranca") or "").strip().lower()[:200]
        certo = check_password_hash(row["resposta_seguranca_hash"], resposta)
        if certo:
            for chave in baldes:
                cur.execute("delete from login_falhas where chave = %s", (chave,))
            auditar(cur, "login", usuario=row["usuario"])
        else:
            _falhou(cur, baldes, row["usuario"], "resposta de segurança")
    if not certo:
        return render_template("login.html", etapa="resposta", pergunta=row["pergunta_seguranca"],
                               erro="resposta"), 401

    session.clear()
    session.permanent = True
    session["admin_id"] = str(row["id"])
    session["admin_usuario"] = row["usuario"]
    session["v"] = _impressao(row)
    resp = redirect(url_for("dashboard"))
    resp.set_cookie("dispositivo", _dispositivos.dumps({"u": row["usuario"].lower(), "id": secrets.token_hex(8)}),
                    max_age=180 * 86400, httponly=True, samesite="Lax", secure=NO_RENDER)
    return resp


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/seguranca/senha", methods=["POST"])
@login_requerido
def trocar_senha():
    atual, nova = request.form.get("senha_atual") or "", request.form.get("senha_nova") or ""
    if not limitador.passou(("trocar-senha", session["admin_id"]), 5, 900):
        flash("Muitas tentativas. Espere 15 minutos.", "erro")
    elif len(nova) < 12:
        flash("A senha nova precisa ter pelo menos 12 caracteres.", "erro")
    elif nova != request.form.get("senha_confirma"):
        flash("A confirmação não bate com a senha nova.", "erro")
    else:
        with banco() as cur:
            cur.execute("select senha_hash from admin_users where id = %s", (session["admin_id"],))
            if check_password_hash(cur.fetchone()["senha_hash"], atual):
                novo_hash = generate_password_hash(nova)
                cur.execute("update admin_users set senha_hash = %s where id = %s", (novo_hash, session["admin_id"]))
                auditar(cur, "trocou_senha")
                session["v"] = novo_hash[-16:]
                flash("Senha trocada. As outras sessões foram encerradas.", "ok")
            else:
                flash("A senha atual está errada.", "erro")
    return redirect(url_for("dashboard", aba="seguranca"))


# ============================================================
# PAINEL
# ============================================================

ABAS = ("lojas", "planos", "atualizacoes", "cobranca", "seguranca")
SITUACOES = {"ativa": "Em dia", "vencendo": "Vencendo", "vencida": "Vencidas", "sem": "Sem licença"}


def _montar_loja(c, licencas, backup_em):
    l = melhor_licenca(licencas)
    vale = licenca_vale(l)
    dias = dias_ate(l["expira_em"]) if vale else None
    if vale:
        situacao = "vencendo" if dias <= DIAS_AVISO_VENCIMENTO else "ativa"
    else:
        situacao = "vencida" if l else "sem"
    visto = c["last_seen_at"]
    return {**c, "licenca": l, "dias": dias, "situacao": situacao, "backup_em": backup_em,
            "online": bool(visto and visto > agora() - timedelta(hours=JANELA_ONLINE_HORAS)),
            "backup_atrasado": vale and (not backup_em or backup_em < agora() - timedelta(days=DIAS_BACKUP_ATRASADO))}


def _planos(cur, so_ativos=False):
    cur.execute("select * from planos " + ("where ativo " if so_ativos else "") + "order by ordem, dias")
    return cur.fetchall()


@app.route("/")
@login_requerido
def dashboard():
    aba = request.args.get("aba")
    aba = aba if aba in ABAS else "lojas"
    ctx = {"aba": aba, "situacoes": SITUACOES}
    with banco() as cur:
        cur.execute("select * from customers order by nome")
        clientes = cur.fetchall()
        cur.execute("select * from licenses")
        por_loja = {}
        for l in cur.fetchall():
            por_loja.setdefault(l["customer_id"], []).append(l)
        cur.execute("select customer_id, atualizado_em from backups")
        backups = {b["customer_id"]: b["atualizado_em"] for b in cur.fetchall()}
        lojas = [_montar_loja(c, por_loja.get(c["id"]), backups.get(c["id"])) for c in clientes]
        ctx["totais"] = {
            "lojas": len(lojas), "online": sum(l["online"] for l in lojas),
            **{s: sum(l["situacao"] == s for l in lojas) for s in SITUACOES},
            "backup": sum(l["backup_atrasado"] for l in lojas)}

        if aba == "lojas":
            busca, filtro = texto(request.args, "q", 80), request.args.get("situacao")
            if busca:
                b = busca.lower()
                lojas = [l for l in lojas if any(b in (l[k] or "").lower()
                                                 for k in ("nome", "email", "cidade", "bairro", "telefone"))]
            if filtro in SITUACOES:
                lojas = [l for l in lojas if l["situacao"] == filtro]
            elif filtro == "backup":
                lojas = [l for l in lojas if l["backup_atrasado"]]
            ordem = {"vencendo": 0, "vencida": 1, "sem": 2, "ativa": 3}
            lojas.sort(key=lambda l: (ordem[l["situacao"]], l["dias"] or 0, l["nome"].lower()))
            ctx.update(lojas=lojas, busca=busca, filtro=filtro, planos=_planos(cur, so_ativos=True))
        elif aba == "planos":
            ctx["planos"] = _planos(cur)
        elif aba == "atualizacoes":
            cur.execute("""select a.id, a.versao, a.descricao, a.data_agendada, a.criado_em, a.ativa, a.sha256,
                                  a.piloto_id, c.nome as piloto_nome
                           from atualizacoes a left join customers c on c.id = a.piloto_id
                           order by a.criado_em desc limit 10""")
            ctx["atualizacoes"] = cur.fetchall()
            cur.execute("""select s.*, c.nome from atualizacoes_status s join customers c on c.id = s.customer_id
                           order by s.atualizado_em desc""")
            ctx["status"] = {}
            for s in cur.fetchall():
                ctx["status"].setdefault(s["atualizacao_id"], []).append(s)
            ctx["lojas"] = lojas
        elif aba == "cobranca":
            cur.execute("select valor from portal_config where chave = 'qrcode_pix'")
            row = cur.fetchone()
            ctx["qrcode_pix"] = row["valor"] if row else None
        else:
            cur.execute("select * from portal_auditoria order by em desc limit 60")
            ctx["auditoria"] = cur.fetchall()
    return render_template("dashboard.html", **ctx)


@app.route("/clientes/<uuid:customer_id>")
@login_requerido
def ver_loja(customer_id):
    with banco() as cur:
        cur.execute("select * from customers where id = %s", (customer_id,))
        c = cur.fetchone()
        if not c:
            return nao_encontrado(None)
        cur.execute("select * from licenses where customer_id = %s order by criado_em desc", (customer_id,))
        licencas = cur.fetchall()
        cur.execute("select atualizado_em from backups where customer_id = %s", (customer_id,))
        b = cur.fetchone()
        cur.execute("""select id, criado_em from backups_historico where customer_id = %s
                       order by criado_em desc""", (customer_id,))
        historico = cur.fetchall()
        planos = _planos(cur, so_ativos=True)
    return render_template("loja.html", loja=_montar_loja(c, licencas, b["atualizado_em"] if b else None),
                           licencas=licencas, historico=historico, planos=planos, aba="lojas")


def _voltar(customer_id):
    if request.form.get("volta") == "loja":
        return redirect(url_for("ver_loja", customer_id=customer_id))
    return redirect(url_for("dashboard"))


@app.route("/clientes/<uuid:customer_id>/renovar", methods=["POST"])
@login_requerido
def renovar_licenca(customer_id):
    chave = request.form.get("plano") or ""
    with banco() as cur:
        cur.execute("select nome from customers where id = %s", (customer_id,))
        cliente = cur.fetchone()
        if not cliente:
            return nao_encontrado(None)
        if chave == "personalizado":
            try:
                dias = int(request.form.get("dias") or 0)
            except ValueError:
                dias = 0
        else:
            cur.execute("select dias from planos where chave = %s and ativo", (chave,))
            plano = cur.fetchone()
            dias = plano["dias"] if plano else 0
        if not 1 <= dias <= 36500:
            flash("Escolha um plano ou informe de 1 a 36.500 dias.", "erro")
            return _voltar(customer_id)

        cur.execute("select * from licenses where customer_id = %s", (customer_id,))
        atual = melhor_licenca(cur.fetchall())
        # "somar": quem paga antes do vencimento não perde os dias que ainda tinha.
        inicio = atual["expira_em"] if request.form.get("modo") == "somar" and licenca_vale(atual) else agora()
        expira = inicio + timedelta(days=dias)
        cur.execute("update licenses set status = 'SUBSTITUIDA' where customer_id = %s and status = 'ATIVA'",
                    (customer_id,))
        cur.execute("""insert into licenses (customer_id, plano, dias_totais, expira_em, status, emitido_por, observacao)
                       values (%s, %s, %s, %s, 'ATIVA', %s, %s)""",
                    (customer_id, chave, dias, expira, session.get("admin_usuario"),
                     texto(request.form, "observacao", 200) or None))
        auditar(cur, "renovou_licenca", f"{cliente['nome']}: {chave}, {dias} dia(s), até {_data(expira)}")
    flash(f"{cliente['nome']}: licença até {_data(expira)}. A loja recebe no próximo contato com o portal.", "ok")
    return _voltar(customer_id)


@app.route("/clientes/<uuid:customer_id>/cancelar", methods=["POST"])
@login_requerido
def cancelar_licenca(customer_id):
    with banco() as cur:
        cur.execute("select nome from customers where id = %s", (customer_id,))
        cliente = cur.fetchone()
        if not cliente:
            return nao_encontrado(None)
        cur.execute("update licenses set status = 'CANCELADA' where customer_id = %s and status = 'ATIVA'",
                    (customer_id,))
        auditar(cur, "cancelou_licenca", cliente["nome"])
    flash(f"Licença de {cliente['nome']} cancelada.", "ok")
    return _voltar(customer_id)


@app.route("/clientes/<uuid:customer_id>/editar", methods=["POST"])
@login_requerido
def editar_loja(customer_id):
    dados = {k: texto(request.form, k) for k in ("nome", "email", "cidade", "bairro", "telefone")}
    if not dados["nome"] or not RE_EMAIL.match(dados["email"]):
        flash("Informe um nome e um e-mail válido.", "erro")
        return redirect(url_for("ver_loja", customer_id=customer_id))
    try:
        with banco() as cur:
            cur.execute("""update customers set nome = %s, email = %s, cidade = %s, bairro = %s, telefone = %s
                           where id = %s""",
                        (dados["nome"], dados["email"].lower(), dados["cidade"], dados["bairro"],
                         dados["telefone"], customer_id))
            auditar(cur, "editou_loja", dados["nome"])
        flash("Dados salvos.", "ok")
    except psycopg.errors.UniqueViolation:
        flash("Já existe outra loja com esse e-mail.", "erro")
    return redirect(url_for("ver_loja", customer_id=customer_id))


@app.route("/clientes/<uuid:customer_id>/excluir", methods=["POST"])
@login_requerido
def excluir_loja(customer_id):
    with banco() as cur:
        cur.execute("select nome from customers where id = %s", (customer_id,))
        cliente = cur.fetchone()
        if not cliente:
            return nao_encontrado(None)
        if texto(request.form, "confirma") != texto(cliente, "nome"):
            flash("O nome digitado não bate. Nada foi excluído.", "erro")
            return redirect(url_for("ver_loja", customer_id=customer_id))
        cur.execute("delete from customers where id = %s", (customer_id,))
        auditar(cur, "excluiu_loja", cliente["nome"])
    flash(f"{cliente['nome']} foi excluída, com licenças e backups.", "ok")
    return redirect(url_for("dashboard"))


@app.route("/clientes/<uuid:customer_id>/backup/download")
@login_requerido
def baixar_backup_cliente(customer_id):
    versao = request.args.get("versao")
    with banco() as cur:
        cur.execute("select nome from customers where id = %s", (customer_id,))
        cliente = cur.fetchone()
        if versao:
            cur.execute("select dados from backups_historico where customer_id = %s and id = %s",
                        (customer_id, uuid_valido(versao)))
        else:
            cur.execute("select dados from backups where customer_id = %s", (customer_id,))
        row = cur.fetchone()
        if not cliente or not row:
            return nao_encontrado(None)
        auditar(cur, "baixou_backup", cliente["nome"])
    nome = re.sub(r"[^A-Za-z0-9]+", "_", cliente["nome"])[:40] or "loja"
    return Response(json.dumps(row["dados"], ensure_ascii=False, indent=2).encode("utf-8"),
                    mimetype="application/json",
                    headers={"Content-Disposition": f'attachment; filename="backup_{nome}.json"'})


# ============================================================
# PLANOS E COBRANÇA
# ============================================================

@app.route("/planos/salvar", methods=["POST"])
@login_requerido
def salvar_plano():
    f = request.form
    nome = texto(f, "nome", 40)
    try:
        dias, ordem = int(f.get("dias") or 0), int(f.get("ordem") or 0)
        bruto = (f.get("preco") or "").replace("R$", "").strip()
        if "," in bruto:
            bruto = bruto.replace(".", "").replace(",", ".")
        preco = Decimal(bruto).quantize(Decimal("0.01")) if bruto else None
    except (ValueError, InvalidOperation):
        dias, ordem, preco = 0, 0, None
    if not nome or not 1 <= dias <= 36500 or (preco is not None and not 0 <= preco < 1000000):
        flash("Confira o nome, os dias (1 a 36.500) e o preço do plano.", "erro")
        return redirect(url_for("dashboard", aba="planos"))
    ativo, visivel = f.get("ativo") == "1", f.get("visivel") == "1"
    if visivel and preco is None:
        flash("Para mostrar o plano às lojas, informe o preço.", "erro")
        return redirect(url_for("dashboard", aba="planos"))
    chave = f.get("chave") or re.sub(r"[^a-z0-9]+", "-", nome.lower()).strip("-")[:30] or "plano"
    with banco() as cur:
        cur.execute("select 1 as x from planos where chave = %s", (chave,))
        existe = cur.fetchone()
        if f.get("chave") and existe:
            cur.execute("""update planos set nome = %s, dias = %s, preco = %s, ativo = %s, visivel = %s, ordem = %s
                           where chave = %s""", (nome, dias, preco, ativo, visivel, ordem, chave))
        elif existe or chave == "personalizado":
            flash("Já existe um plano com esse nome.", "erro")
            return redirect(url_for("dashboard", aba="planos"))
        else:
            cur.execute("""insert into planos (chave, nome, dias, preco, ativo, visivel, ordem)
                           values (%s, %s, %s, %s, %s, %s, %s)""", (chave, nome, dias, preco, ativo, visivel, ordem))
        auditar(cur, "salvou_plano", f"{nome}: {dias} dia(s), {_reais(preco)}")
    _cache.clear()
    flash(f"Plano {nome} salvo.", "ok")
    return redirect(url_for("dashboard", aba="planos"))


ASSINATURAS_IMAGEM = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg"}


@app.route("/configuracoes/qrcode-pix", methods=["POST"])
@login_requerido
def salvar_qrcode_pix():
    """Guarda a imagem no banco: o Render não mantém arquivos entre deploys."""
    arquivo = request.files.get("imagem")
    conteudo = arquivo.read() if arquivo else b""
    # O tipo vem do conteúdo, não do nome do arquivo.
    mime = next((m for a, m in ASSINATURAS_IMAGEM.items() if conteudo.startswith(a)), None)
    if conteudo[:4] == b"RIFF" and conteudo[8:12] == b"WEBP":
        mime = "image/webp"
    if not mime or len(conteudo) > 2 * 1024 * 1024:
        flash("Envie uma imagem PNG, JPG ou WEBP de até 2 MB.", "erro")
        return redirect(url_for("dashboard", aba="cobranca"))
    uri = f"data:{mime};base64,{base64.b64encode(conteudo).decode('ascii')}"
    with banco() as cur:
        cur.execute("""insert into portal_config (chave, valor) values ('qrcode_pix', %s)
                       on conflict (chave) do update set valor = excluded.valor""", (uri,))
        auditar(cur, "trocou_qrcode_pix")
    _cache.clear()
    flash("QR Code Pix salvo. Confira lendo com o celular antes de avisar as lojas.", "ok")
    return redirect(url_for("dashboard", aba="cobranca"))


# ============================================================
# ATUALIZAÇÕES
# ============================================================

@app.route("/atualizacoes/agendar", methods=["POST"])
@login_requerido
def agendar_atualizacao():
    destino = redirect(url_for("dashboard", aba="atualizacoes"))
    arquivo = request.files.get("pacote")
    conteudo = arquivo.read() if arquivo else b""
    if not conteudo or len(conteudo) > 20 * 1024 * 1024:
        flash("Envie um .zip de até 20 MB.", "erro")
        return destino
    try:
        info = conferir(conteudo)
        # datetime-local vem sem fuso: é o horário de São Paulo de quem agenda.
        quando = datetime.strptime(request.form.get("data_agendada") or "", "%Y-%m-%dT%H:%M")
    except PacoteInvalido as e:
        flash(str(e), "erro")
        return destino
    except ValueError:
        flash("Informe a data e a hora.", "erro")
        return destino
    piloto = uuid_valido(request.form.get("piloto") or "")
    with banco() as cur:
        cur.execute("select versao from atualizacoes where sha256 is not null")
        maior = max((versao_tupla(a["versao"]) for a in cur.fetchall()), default=())
        if versao_tupla(info["versao"]) <= maior:
            flash(f"A versão {info['versao']} não é maior que a última enviada. Aumente VERSAO no api_flask.py.", "erro")
            return destino
        if not piloto:
            cur.execute("update atualizacoes set ativa = false")
        cur.execute("""insert into atualizacoes (versao, descricao, data_agendada, pacote_zip, sha256, piloto_id)
                       values (%s, %s, %s, %s, %s, %s)""",
                    (info["versao"], texto(request.form, "descricao", 300) or None,
                     quando.replace(tzinfo=FUSO_EXIBICAO), conteudo, info["sha256"], piloto))
        auditar(cur, "agendou_atualizacao", f"{info['versao']}{' (piloto)' if piloto else ''}")
    _cache.clear()
    flash(f"Versão {info['versao']} agendada " + ("só para a loja piloto." if piloto else "para todas as lojas."), "ok")
    return destino


@app.route("/atualizacoes/<uuid:atualizacao_id>/<acao>", methods=["POST"])
@login_requerido
def mudar_atualizacao(atualizacao_id, acao):
    if acao not in ("cancelar", "liberar"):
        return nao_encontrado(None)
    with banco() as cur:
        cur.execute("select versao from atualizacoes where id = %s", (atualizacao_id,))
        a = cur.fetchone()
        if not a:
            return nao_encontrado(None)
        if acao == "cancelar":
            cur.execute("update atualizacoes set ativa = false where id = %s", (atualizacao_id,))
        else:
            cur.execute("update atualizacoes set ativa = false where id <> %s", (atualizacao_id,))
            cur.execute("update atualizacoes set ativa = true, piloto_id = null where id = %s", (atualizacao_id,))
        auditar(cur, f"{acao}_atualizacao", a["versao"])
    _cache.clear()
    flash(f"Versão {a['versao']} " + ("cancelada: nenhuma loja vai mais baixá-la." if acao == "cancelar"
                                      else "liberada para todas as lojas."), "ok")
    return redirect(url_for("dashboard", aba="atualizacoes"))


# ============================================================
# API — chamada pelo programa local de cada loja
# ============================================================

RE_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
_cache = {}


def em_cache(chave, montar, segundos=30):
    """Respostas iguais para todas as lojas: uma enxurrada de acessos não vira
    uma enxurrada de consultas ao banco."""
    guardado = _cache.get(chave)
    if guardado and time.monotonic() - guardado[0] < segundos:
        return guardado[1]
    valor = montar()
    _cache[chave] = (time.monotonic(), valor)
    return valor


def _loja(cur, install_id):
    if not isinstance(install_id, str) or not 8 <= len(install_id) <= 64:
        return None
    cur.execute("select id, nome from customers where install_id = %s", (install_id,))
    return cur.fetchone()


@app.route("/api/qrcode-pix")
def api_qrcode_pix():
    def montar():
        with banco() as cur:
            cur.execute("select valor from portal_config where chave = 'qrcode_pix'")
            row = cur.fetchone()
        return {"qrcode_pix": row["valor"] if row else None}
    return jsonify(em_cache("qrcode", montar))


@app.route("/api/planos")
def api_planos():
    """Só os planos marcados para aparecer às lojas."""
    def montar():
        with banco() as cur:
            cur.execute("""select nome, dias, preco from planos
                           where ativo and visivel and preco is not null order by ordem, dias""")
            return {"planos": [{**p, "preco": float(p["preco"])} for p in cur.fetchall()]}
    return jsonify(em_cache("planos", montar))


@app.route("/api/registrar", methods=["POST"])
def api_registrar():
    if not limitador.passou(("registrar", ip_do_cliente()), 5, 3600):
        return muitas_tentativas(3600)
    d = corpo_json()
    nome, email = texto(d, "nome"), texto(d, "email").lower()
    install_id = uuid_valido(d.get("install_id")) or str(uuid.uuid4())
    if not nome or not RE_EMAIL.match(email):
        return jsonify({"error": "Nome e e-mail válido são obrigatórios"}), 400
    try:
        with banco() as cur:
            if _loja(cur, install_id):
                return jsonify({"error": "Este dispositivo já está cadastrado", "install_id": install_id}), 409
            # Sem trial automático: a licença só existe depois que o dono emite.
            cur.execute("""insert into customers (install_id, nome, email, cidade, bairro, telefone,
                                                  last_seen_at, last_seen_ip)
                           values (%s, %s, %s, %s, %s, %s, %s, %s)""",
                        (install_id, nome, email, texto(d, "cidade"), texto(d, "bairro"),
                         texto(d, "telefone", 40), agora(), ip_do_cliente()))
            auditar(cur, "loja_cadastrada", nome, usuario="loja")
    except psycopg.errors.UniqueViolation:
        return jsonify({"error": "E-mail já cadastrado"}), 409
    return jsonify({"install_id": install_id, "licenca": {
        "ativa": False, "plano": None, "dias_restantes": None, "expira_em": None}}), 201


@app.route("/api/checkin", methods=["POST"])
def api_checkin():
    d = corpo_json()
    if not limitador.passou(("checkin", ip_do_cliente()), 60, 600):
        return muitas_tentativas()
    with banco() as cur:
        loja = _loja(cur, d.get("install_id"))
        if not loja:
            return jsonify({"error": "install_id não encontrado", "cadastrado": False}), 404
        cur.execute("update customers set last_seen_at = %s, last_seen_ip = %s, app_version = %s where id = %s",
                    (agora(), ip_do_cliente(), texto(d, "app_version", 20), loja["id"]))
        cur.execute("select * from licenses where customer_id = %s", (loja["id"],))
        l = melhor_licenca(cur.fetchall())
    if not l:
        return jsonify({"licenca": {"ativa": False, "dias_restantes": 0}})
    return jsonify({"licenca": {
        "ativa": licenca_vale(l), "plano": l["plano"], "dias_restantes": dias_ate(l["expira_em"]),
        "expira_em": l["expira_em"].isoformat(), "status": l["status"]}})


def _linhas(dados):
    return sum(len(dados.get(t) or []) for t in TABELAS_ESSENCIAIS_BACKUP)


@app.route("/api/backup", methods=["POST", "GET"])
def api_backup():
    """POST guarda o backup do dia e mantém os últimos no histórico. GET devolve o
    mais recente para a própria loja restaurar."""
    d = corpo_json() if request.method == "POST" else {}
    install_id = d.get("install_id") or request.headers.get("X-Install-Id") or request.args.get("install_id") or ""
    if not limitador.passou(("backup", ip_do_cliente()), 20, 3600):
        return muitas_tentativas(3600)
    with banco() as cur:
        loja = _loja(cur, install_id)
        if not loja:
            return jsonify({"error": "install_id não encontrado"}), 404
        cur.execute("select dados, atualizado_em from backups where customer_id = %s", (loja["id"],))
        anterior = cur.fetchone()

        if request.method == "GET":
            if not anterior:
                return jsonify({"error": "Nenhum backup encontrado"}), 404
            auditar(cur, "loja_baixou_backup", loja["nome"], usuario="loja")
            return jsonify({"dados": anterior["dados"], "atualizado_em": anterior["atualizado_em"].isoformat()})

        dados = d.get("dados")
        if not isinstance(dados, dict) or any(not isinstance(dados.get(t), list) for t in TABELAS_ESSENCIAIS_BACKUP):
            return jsonify({"error": "Backup em formato inválido"}), 400
        # Um banco apagado ou recém-criado não pode passar por cima do backup bom.
        if anterior and _linhas(dados) == 0 and _linhas(anterior["dados"]) > 0:
            return jsonify({"error": "Backup vazio recusado: o anterior tem dados e foi mantido"}), 409
        if anterior and anterior["atualizado_em"].date() != agora().date():
            cur.execute("""insert into backups_historico (customer_id, dados, criado_em)
                           select customer_id, dados, atualizado_em from backups where customer_id = %s""",
                        (loja["id"],))
            cur.execute("""delete from backups_historico where customer_id = %s and id not in (
                             select id from backups_historico where customer_id = %s
                             order by criado_em desc limit %s)""", (loja["id"], loja["id"], BACKUPS_GUARDADOS))
        cur.execute("""insert into backups (customer_id, dados, atualizado_em) values (%s, %s, %s)
                       on conflict (customer_id) do update
                       set dados = excluded.dados, atualizado_em = excluded.atualizado_em""",
                    (loja["id"], Jsonb(dados), agora()))
    return jsonify({"success": True}), 201


def _atualizacao_para(cur, customer_id):
    """A mais recente liberada para todos ou, se esta loja for a piloto, para ela."""
    cur.execute("""select id, versao, descricao, data_agendada, sha256 from atualizacoes
                   where ativa and (piloto_id is null or piloto_id = %s)
                   order by criado_em desc limit 1""", (customer_id,))
    return cur.fetchone()


def _resposta_atualizacao(a):
    if not a:
        return {"disponivel": False}
    return {"disponivel": True, "atualizacao_id": str(a["id"]), "versao": a["versao"],
            "descricao": a["descricao"], "data_agendada": a["data_agendada"].isoformat(), "sha256": a["sha256"]}


@app.route("/api/atualizacao")
def api_atualizacao():
    install_id = request.headers.get("X-Install-Id")
    if not install_id:          # programas antigos não se identificam: nunca veem a piloto
        def montar():
            with banco() as cur:
                return _resposta_atualizacao(_atualizacao_para(cur, None))
        return jsonify(em_cache("atualizacao", montar))
    with banco() as cur:
        loja = _loja(cur, install_id)
        return jsonify(_resposta_atualizacao(_atualizacao_para(cur, loja["id"] if loja else None)))


@app.route("/api/atualizacao/pacote")
def api_atualizacao_pacote():
    if not limitador.passou(("pacote", ip_do_cliente()), 10, 3600):
        return muitas_tentativas(3600)
    identificada = request.headers.get("X-Install-Id")
    with banco() as cur:
        loja = _loja(cur, identificada or request.args.get("install_id"))
        if not loja:
            return jsonify({"error": "install_id não encontrado"}), 404
        a = _atualizacao_para(cur, loja["id"] if identificada else None)
        if not a:
            return jsonify({"error": "Nenhuma atualização disponível"}), 404
        cur.execute("select pacote_zip from atualizacoes where id = %s", (a["id"],))
        conteudo = bytes(cur.fetchone()["pacote_zip"])
        cur.execute("""insert into atualizacoes_status (customer_id, atualizacao_id, status, atualizado_em)
                       values (%s, %s, 'atualizando', %s)
                       on conflict (customer_id, atualizacao_id) do update
                       set status = 'atualizando', mensagem_erro = null, atualizado_em = excluded.atualizado_em""",
                    (loja["id"], a["id"], agora()))
    return Response(conteudo, mimetype="application/zip")


@app.route("/api/atualizacao/status", methods=["POST"])
def api_atualizacao_status():
    d = corpo_json()
    atualizacao_id, status = uuid_valido(d.get("atualizacao_id")), d.get("status")
    if not atualizacao_id or status not in ("concluida", "erro"):
        return jsonify({"error": "Dados inválidos"}), 400
    with banco() as cur:
        loja = _loja(cur, d.get("install_id"))
        cur.execute("select 1 as x from atualizacoes where id = %s", (atualizacao_id,))
        if not cur.fetchone() or not loja:
            return jsonify({"error": "Loja ou atualização não encontrada"}), 404
        cur.execute("""insert into atualizacoes_status (customer_id, atualizacao_id, status, mensagem_erro, atualizado_em)
                       values (%s, %s, %s, %s, %s)
                       on conflict (customer_id, atualizacao_id) do update
                       set status = excluded.status, mensagem_erro = excluded.mensagem_erro,
                           atualizado_em = excluded.atualizado_em""",
                    (loja["id"], atualizacao_id, status, texto(d, "mensagem_erro", 500) or None, agora()))
    return jsonify({"success": True})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5001)))
