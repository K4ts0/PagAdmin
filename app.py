"""
Portal Administrativo — controla clientes (lojas usando o UNISYSTEM) e suas licenças.

Este é um projeto SEPARADO do sistema local (Flask + SQLite) usado nas lojas.
Ele roda na internet (Render) com banco de dados na nuvem (Supabase/Postgres),
e é o único lugar onde o dono do negócio (você) consegue:
  - ver todos os clientes cadastrados e há quanto tempo cada um está online
  - ver quantos dias de licença cada cliente ainda tem
  - emitir/renovar licenças

O programa local de cada cliente fala com este portal por duas rotas públicas
(/api/registrar e /api/checkin) — o resto (login, painel) é só para você.
"""

import math
import os
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps
from zoneinfo import ZoneInfo

import json
import psycopg
import psycopg.rows
from psycopg.types.json import Jsonb
from flask import Flask, request, jsonify, session, redirect, url_for, render_template, Response
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash

# O banco guarda tudo em UTC (padrão, e evita ambiguidade com clientes em fusos
# diferentes) — isso aqui é só para EXIBIR os horários no fuso de quem administra
# o painel. Ajuste se um dia o painel for usado por alguém em outro fuso.
FUSO_EXIBICAO = ZoneInfo("America/Sao_Paulo")

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1)
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")),  # o Render define RENDER=true
    MAX_CONTENT_LENGTH=25 * 1024 * 1024,
)
app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("Defina a variável de ambiente SECRET_KEY antes de rodar o portal.")

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("Defina a variável de ambiente DATABASE_URL (string de conexão do Supabase).")

# Cliente é considerado "online" se falou com o portal nos últimos X minutos
JANELA_ONLINE_MINUTOS = 15

# Dias de teste grátis concedidos automaticamente no primeiro cadastro
DIAS_TRIAL = 3

PLANOS_DIAS = {
    "trial": DIAS_TRIAL,
    "diaria": 1,
    "semanal": 7,
    "mensal": 30,
    "trimestral": 90,
    "semestral": 180,
    "anual": 365,
}


def get_db():
    conn = psycopg.connect(DATABASE_URL, row_factory=psycopg.rows.dict_row)
    return conn


def agora():
    return datetime.now(timezone.utc)


@app.errorhandler(psycopg.OperationalError)
def banco_indisponivel(e):
    """O Supabase gratuito pausa o projeto depois de dias sem uso, e aí toda
    página dava erro 500 sem explicação."""
    app.logger.error("Banco indisponível: %s", e)
    msg = "Banco de dados fora do ar. Abra o painel do Supabase e veja se o projeto está pausado."
    if request.path.startswith("/api/") or request.is_json:
        return jsonify({"error": msg}), 503
    return msg, 503


def ip_do_cliente():
    """No Render há mais de um proxy na frente do app; o IP de quem chamou é o
    primeiro da lista. Só informativo: esse cabeçalho pode ser forjado."""
    lista = request.headers.get("X-Forwarded-For", "")
    return (lista.split(",")[0].strip() or request.remote_addr or "")[:45]


def dias_ate(expira_em):
    """Dias restantes arredondados pra cima: com 23h de licença falta 1 dia, não 0."""
    return max(0, math.ceil((expira_em - agora()).total_seconds() / 86400))


def _ensure_portal_config_table():
    """Self-heal: cria a tabela portal_config se ainda não existir, pra quem já
    tinha o banco criado antes dela existir não precisar rodar schema.sql de novo."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS portal_config (chave text primary key, valor text)")
        conn.commit()
    finally:
        conn.close()


def _ensure_backups_table():
    """Self-heal: cria a tabela backups se ainda não existir."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS backups (
                    customer_id uuid primary key references customers(id) on delete cascade,
                    dados jsonb not null,
                    atualizado_em timestamptz not null default now()
                )
            """)
        conn.commit()
    finally:
        conn.close()


def _ensure_atualizacoes_tables():
    """Self-heal: cria as tabelas do sistema de atualização agendada se ainda
    não existirem."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS atualizacoes (
                    id uuid primary key default gen_random_uuid(),
                    versao text not null,
                    descricao text,
                    data_agendada timestamptz not null,
                    pacote_zip bytea not null,
                    criado_em timestamptz not null default now()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS atualizacoes_status (
                    customer_id uuid not null references customers(id) on delete cascade,
                    atualizacao_id uuid not null references atualizacoes(id) on delete cascade,
                    status text not null default 'pendente',
                    mensagem_erro text,
                    atualizado_em timestamptz not null default now(),
                    primary key (customer_id, atualizacao_id)
                )
            """)
        conn.commit()
    finally:
        conn.close()


def _migrar_data_agendada_para_timestamp():
    """Instalações antigas tinham atualizacoes.data_agendada como DATE (só o
    dia, sem hora) — o agendamento agora precisa do horário exato. Roda numa
    transação própria e isolada: se o ALTER falhar por qualquer motivo (ex:
    tabela ainda não existe), o rollback impede que a conexão fique numa
    transação abortada e derrube o restante do self-heal."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT data_type FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'atualizacoes' AND column_name = 'data_agendada'
            """)
            coluna = cur.fetchone()
            if not coluna or coluna["data_type"] != "date":
                return  # já convertida: não regravar a tabela a cada inicialização
            cur.execute("""
                ALTER TABLE atualizacoes
                ALTER COLUMN data_agendada TYPE timestamptz USING data_agendada::timestamptz
            """)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"[portal] migração de data_agendada falhou: {e}")
    finally:
        conn.close()


try:
    _ensure_portal_config_table()
    _ensure_backups_table()
    _ensure_atualizacoes_tables()
    _migrar_data_agendada_para_timestamp()
except Exception as e:
    print(f"[portal] não consegui preparar as tabelas: {e}")


# ============================================================
# AUTENTICAÇÃO DO PAINEL (só você acessa — usuário + senha + pergunta de segurança)
# ============================================================

def login_requerido(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("admin_id"):
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method in ("GET", "HEAD"):
        if session.get("admin_id"):
            return redirect(url_for("dashboard"))
        return render_template("login.html", erro=request.args.get("erro"))

    usuario = (request.form.get("usuario") or "").strip()
    senha = request.form.get("senha") or ""
    resposta = (request.form.get("resposta_seguranca") or "").strip()

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM admin_users WHERE usuario = %s", (usuario,))
            row = cur.fetchone()
    finally:
        conn.close()

    if (
        not row
        or not check_password_hash(row["senha_hash"], senha)
        or not check_password_hash(row["resposta_seguranca_hash"], resposta.lower())
    ):
        return redirect(url_for("login", erro="1"))

    session["admin_id"] = str(row["id"])
    session["admin_usuario"] = row["usuario"]
    return redirect(url_for("dashboard"))


@app.route("/login/pergunta", methods=["POST"])
def login_pergunta():
    """Usado pelo front-end para buscar a pergunta de segurança de um usuário
    antes de mostrar o campo de resposta (evita expor a lista de usuários)."""
    usuario = (request.get_json(silent=True) or {}).get("usuario", "").strip()
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pergunta_seguranca FROM admin_users WHERE usuario = %s", (usuario,))
            row = cur.fetchone()
    finally:
        conn.close()
    return jsonify({"pergunta": row["pergunta_seguranca"] if row else None})


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ============================================================
# PAINEL (protegido)
# ============================================================

@app.route("/")
@login_requerido
def dashboard():
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT c.*,
                       l.plano, l.expira_em, l.status as licenca_status,
                       b.atualizado_em as backup_em
                FROM customers c
                LEFT JOIN LATERAL (
                    SELECT * FROM licenses
                    WHERE customer_id = c.id
                    ORDER BY (status = 'ATIVA' AND expira_em > %s) DESC, expira_em DESC
                    LIMIT 1
                ) l ON true
                LEFT JOIN backups b ON b.customer_id = c.id
                ORDER BY c.criado_em DESC
            """, (agora(),))
            clientes = cur.fetchall()
    finally:
        conn.close()

    limite_online = agora() - timedelta(minutes=JANELA_ONLINE_MINUTOS)
    resultado = []
    for c in clientes:
        d = dict(c)
        expira_em = d.get("expira_em")
        if expira_em:
            d["dias_restantes"] = dias_ate(expira_em)
            d["licenca_ativa"] = expira_em > agora() and d.get("licenca_status") == "ATIVA"
        else:
            d["dias_restantes"] = None
            d["licenca_ativa"] = False
        last_seen = d.get("last_seen_at")
        d["online"] = bool(last_seen and last_seen > limite_online)
        d["last_seen_at"] = last_seen.astimezone(FUSO_EXIBICAO) if last_seen else None
        backup_em = d.get("backup_em")
        d["backup_em"] = backup_em.astimezone(FUSO_EXIBICAO) if backup_em else None
        resultado.append(d)

    total_online = sum(1 for c in resultado if c["online"])

    conn2 = get_db()
    try:
        with conn2.cursor() as cur:
            cur.execute("SELECT valor FROM portal_config WHERE chave = 'qrcode_pix'")
            row = cur.fetchone()
    finally:
        conn2.close()
    qrcode_pix = row["valor"] if row else None

    atualizacao_atual, status_atualizacao = _buscar_atualizacao_atual_e_status()

    return render_template("dashboard.html", clientes=resultado, total_online=total_online,
                            planos=PLANOS_DIAS, admin_usuario=session.get("admin_usuario"),
                            qrcode_pix=qrcode_pix,
                            atualizacao_atual=atualizacao_atual, status_atualizacao=status_atualizacao)


def _buscar_atualizacao_atual_e_status():
    """A 'atualização atual' é sempre a mais recente cadastrada (cada nova
    substitui a anterior como referência ativa; as antigas ficam só de
    histórico)."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, versao, descricao, data_agendada, criado_em
                FROM atualizacoes ORDER BY criado_em DESC LIMIT 1
            """)
            atual = cur.fetchone()
            status = []
            if atual:
                cur.execute("""
                    SELECT c.nome, s.status, s.mensagem_erro, s.atualizado_em
                    FROM atualizacoes_status s
                    JOIN customers c ON c.id = s.customer_id
                    WHERE s.atualizacao_id = %s
                    ORDER BY s.atualizado_em DESC
                """, (atual["id"],))
                status = cur.fetchall()
    finally:
        conn.close()
    if atual:
        atual["data_agendada"] = atual["data_agendada"].astimezone(FUSO_EXIBICAO)
        for s in status:
            s["atualizado_em"] = s["atualizado_em"].astimezone(FUSO_EXIBICAO)
    return atual, status


@app.route("/configuracoes/qrcode-pix", methods=["POST"])
@login_requerido
def salvar_qrcode_pix():
    """Recebe a imagem do QR Code Pix (upload) e guarda como data URI no banco —
    é assim que o dono do negócio recebe pagamento da licença dos clientes."""
    file = request.files.get("imagem")
    if not file or file.filename == "":
        return redirect(url_for("dashboard"))

    ext = (file.filename.rsplit(".", 1)[-1] or "").lower()
    if ext not in ("png", "jpg", "jpeg", "webp"):
        return redirect(url_for("dashboard", erro_qr="formato"))

    conteudo = file.read()
    if len(conteudo) > 2 * 1024 * 1024:
        return redirect(url_for("dashboard", erro_qr="tamanho"))

    import base64
    mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}"
    data_uri = f"data:{mime};base64,{base64.b64encode(conteudo).decode('ascii')}"

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO portal_config (chave, valor) VALUES ('qrcode_pix', %s)
                ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor
            """, (data_uri,))
        conn.commit()
    finally:
        conn.close()

    return redirect(url_for("dashboard"))


@app.route("/atualizacoes/agendar", methods=["POST"])
@login_requerido
def agendar_atualizacao():
    """Cadastra uma nova atualização agendada: versão, changelog e a data em
    que ela deve ser aplicada em todas as lojas, junto com o pacote (.zip) com
    os arquivos novos do sistema local."""
    versao = (request.form.get("versao") or "").strip()
    descricao = (request.form.get("descricao") or "").strip()
    data_agendada_str = (request.form.get("data_agendada") or "").strip()
    arquivo = request.files.get("pacote")

    if not versao or not data_agendada_str or not arquivo or arquivo.filename == "":
        return redirect(url_for("dashboard", erro_att="campos"))
    if not arquivo.filename.lower().endswith(".zip"):
        return redirect(url_for("dashboard", erro_att="formato"))

    # O campo é um <input type="datetime-local">, sem fuso — assume-se que é o
    # horário local de quem está agendando (América/São Paulo), e converte pra
    # UTC antes de gravar (banco guarda tudo em UTC).
    try:
        data_agendada = datetime.strptime(data_agendada_str, "%Y-%m-%dT%H:%M").replace(tzinfo=FUSO_EXIBICAO)
    except ValueError:
        return redirect(url_for("dashboard", erro_att="data"))

    conteudo = arquivo.read()
    if len(conteudo) > 20 * 1024 * 1024:
        return redirect(url_for("dashboard", erro_att="tamanho"))

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO atualizacoes (versao, descricao, data_agendada, pacote_zip)
                VALUES (%s, %s, %s, %s)
            """, (versao, descricao, data_agendada, conteudo))
        conn.commit()
    finally:
        conn.close()

    return redirect(url_for("dashboard"))


@app.route("/api/qrcode-pix", methods=["GET"])
def api_qrcode_pix():
    """Rota pública — o programa local de cada loja consulta isso pra mostrar o
    QR Code de pagamento da licença na tela de cadastro/renovação."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT valor FROM portal_config WHERE chave = 'qrcode_pix'")
            row = cur.fetchone()
    finally:
        conn.close()
    return jsonify({"qrcode_pix": row["valor"] if row else None})


@app.route("/clientes/<uuid:customer_id>/renovar", methods=["POST"])
@login_requerido
def renovar_licenca(customer_id):
    plano = request.form.get("plano", "mensal")
    dias = PLANOS_DIAS.get(plano)
    if not dias:
        try:
            dias = int(request.form.get("dias_customizado") or 0)
        except ValueError:
            dias = 0
    if dias <= 0:
        return redirect(url_for("dashboard"))

    conn = get_db()
    try:
        with conn.cursor() as cur:
            # Definir um plano sempre SUBSTITUI o vencimento por "agora + dias do
            # plano", nunca soma em cima do que já existia — senão escolher
            # "diária" (1 dia) numa licença que já tinha 3 dias restantes
            # resultaria em 4 dias, o que não faz sentido pra quem está
            # definindo o plano deliberadamente.
            nova_expiracao = agora() + timedelta(days=dias)

            # As consultas pegam a licença ATIVA de vencimento mais distante. Sem
            # encerrar a anterior, trocar "anual" por "mensal" não tinha efeito.
            cur.execute("""
                UPDATE licenses SET status = 'SUBSTITUIDA'
                WHERE customer_id = %s AND status = 'ATIVA'
            """, (customer_id,))
            cur.execute("""
                INSERT INTO licenses (customer_id, plano, dias_totais, expira_em, status, emitido_por)
                VALUES (%s, %s, %s, %s, 'ATIVA', %s)
            """, (customer_id, plano, dias, nova_expiracao, session.get("admin_usuario")))
        conn.commit()
    finally:
        conn.close()

    return redirect(url_for("dashboard"))


@app.route("/clientes/<uuid:customer_id>/cancelar", methods=["POST"])
@login_requerido
def cancelar_licenca(customer_id):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE licenses SET status = 'CANCELADA'
                WHERE customer_id = %s AND status = 'ATIVA'
            """, (customer_id,))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("dashboard"))


@app.route("/clientes/<uuid:customer_id>/backup/download")
@login_requerido
def baixar_backup_cliente(customer_id):
    """Baixa o backup mais recente de um cliente como arquivo .json — pra você
    poder enviar manualmente pro cliente restaurar no módulo de backup dele,
    caso ele precise de ajuda ou não consiga buscar o backup automaticamente."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT nome FROM customers WHERE id = %s", (customer_id,))
            cliente = cur.fetchone()
            if not cliente:
                return ("Cliente não encontrado", 404)
            cur.execute("SELECT dados FROM backups WHERE customer_id = %s", (customer_id,))
            row = cur.fetchone()
    finally:
        conn.close()

    if not row:
        return ("Este cliente ainda não tem nenhum backup.", 404)

    nome_seguro = "".join(c if c.isalnum() else "_" for c in cliente["nome"])[:40]
    corpo = json.dumps(row["dados"], ensure_ascii=False, indent=2).encode("utf-8")
    return Response(
        corpo, mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="backup_{nome_seguro}.json"'}
    )


# ============================================================
# API PÚBLICA — chamada pelo programa local de cada cliente
# ============================================================

@app.route("/api/registrar", methods=["POST"])
def api_registrar():
    data = request.get_json(silent=True) or {}
    nome = (data.get("nome") or "").strip()
    email = (data.get("email") or "").strip().lower()
    cidade = (data.get("cidade") or "").strip()
    bairro = (data.get("bairro") or "").strip()
    telefone = (data.get("telefone") or "").strip()
    install_id = (data.get("install_id") or "").strip() or str(uuid.uuid4())

    if not nome or not email:
        return jsonify({"error": "Nome e e-mail são obrigatórios"}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM customers WHERE install_id = %s", (install_id,))
            existente = cur.fetchone()
            if existente:
                return jsonify({"error": "Este dispositivo já está cadastrado", "install_id": install_id}), 409

            cur.execute("""
                INSERT INTO customers (install_id, nome, email, cidade, bairro, telefone, last_seen_at, last_seen_ip)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (install_id, nome, email, cidade, bairro, telefone, agora(), ip_do_cliente()))
            customer_id = cur.fetchone()["id"]
            # Sem trial automático: o cliente só usa o sistema depois de pagar.
            # Nenhuma licença é criada aqui — fica sem licença ativa até o dono
            # do negócio emitir uma manualmente (ex: após confirmar o pagamento).
        conn.commit()
    except psycopg.errors.UniqueViolation:
        conn.rollback()
        return jsonify({"error": "E-mail já cadastrado"}), 409
    finally:
        conn.close()

    return jsonify({
        "install_id": install_id,
        "licenca": {"ativa": False, "plano": None, "dias_restantes": None, "expira_em": None}
    }), 201


@app.route("/api/checkin", methods=["POST"])
def api_checkin():
    data = request.get_json(silent=True) or {}
    install_id = (data.get("install_id") or "").strip()
    if not install_id:
        return jsonify({"error": "install_id é obrigatório"}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM customers WHERE install_id = %s", (install_id,))
            cliente = cur.fetchone()
            if not cliente:
                return jsonify({"error": "install_id não encontrado", "cadastrado": False}), 404

            cur.execute("""
                UPDATE customers SET last_seen_at = %s, last_seen_ip = %s, app_version = %s
                WHERE id = %s
            """, (agora(), ip_do_cliente(), data.get("app_version"), cliente["id"]))

            cur.execute("""
                SELECT * FROM licenses WHERE customer_id = %s
                ORDER BY (status = 'ATIVA' AND expira_em > %s) DESC, expira_em DESC
                LIMIT 1
            """, (cliente["id"], agora()))
            licenca = cur.fetchone()
        conn.commit()
    finally:
        conn.close()

    if not licenca:
        return jsonify({"licenca": {"ativa": False, "dias_restantes": 0}})

    ativa = licenca["status"] == "ATIVA" and licenca["expira_em"] > agora()
    dias_restantes = dias_ate(licenca["expira_em"])
    return jsonify({
        "licenca": {
            "ativa": ativa,
            "plano": licenca["plano"],
            "dias_restantes": dias_restantes,
            "expira_em": licenca["expira_em"].isoformat(),
            "status": licenca["status"],
        }
    })


@app.route("/api/backup", methods=["POST", "GET"])
def api_backup():
    """Recebe (POST) ou devolve (GET) o backup mais recente dos dados de
    negócio de uma loja, identificada pelo install_id. Guarda só o backup mais
    recente por loja (upsert), não um histórico."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        install_id = (data.get("install_id") or "").strip()
        dados = data.get("dados")
        if not install_id or dados is None:
            return jsonify({"error": "install_id e dados são obrigatórios"}), 400

        conn = get_db()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM customers WHERE install_id = %s", (install_id,))
                cliente = cur.fetchone()
                if not cliente:
                    return jsonify({"error": "install_id não encontrado"}), 404
                cur.execute("""
                    INSERT INTO backups (customer_id, dados, atualizado_em)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (customer_id) DO UPDATE SET dados = EXCLUDED.dados, atualizado_em = EXCLUDED.atualizado_em
                """, (cliente["id"], Jsonb(dados), agora()))
            conn.commit()
        finally:
            conn.close()
        return jsonify({"success": True}), 201

    # GET
    install_id = (request.args.get("install_id") or "").strip()
    if not install_id:
        return jsonify({"error": "install_id é obrigatório"}), 400
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT b.dados, b.atualizado_em FROM backups b
                JOIN customers c ON c.id = b.customer_id
                WHERE c.install_id = %s
            """, (install_id,))
            row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"error": "Nenhum backup encontrado"}), 404
    return jsonify({"dados": row["dados"], "atualizado_em": row["atualizado_em"].isoformat()})


@app.route("/api/atualizacao", methods=["GET"])
def api_atualizacao():
    """Pública — o programa local consulta pra saber se há uma atualização
    agendada, mostrar o aviso da data e, quando o dia chegar, disparar o
    download do pacote."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, versao, descricao, data_agendada
                FROM atualizacoes ORDER BY criado_em DESC LIMIT 1
            """)
            row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"disponivel": False})
    return jsonify({
        "disponivel": True,
        "atualizacao_id": str(row["id"]),
        "versao": row["versao"],
        "descricao": row["descricao"],
        "data_agendada": row["data_agendada"].isoformat(),
    })


@app.route("/api/atualizacao/pacote", methods=["GET"])
def api_atualizacao_pacote():
    """Pública — baixa o .zip da atualização mais recente. Marca o status desta
    loja como 'atualizando' no mesmo passo (é chamado bem no início do processo
    de atualização do programa local)."""
    install_id = (request.args.get("install_id") or "").strip()
    if not install_id:
        return jsonify({"error": "install_id é obrigatório"}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM customers WHERE install_id = %s", (install_id,))
            cliente = cur.fetchone()
            if not cliente:
                return jsonify({"error": "install_id não encontrado"}), 404

            cur.execute("""
                SELECT id, pacote_zip FROM atualizacoes ORDER BY criado_em DESC LIMIT 1
            """)
            atualizacao = cur.fetchone()
            if not atualizacao:
                return jsonify({"error": "Nenhuma atualização disponível"}), 404

            cur.execute("""
                INSERT INTO atualizacoes_status (customer_id, atualizacao_id, status, atualizado_em)
                VALUES (%s, %s, 'atualizando', %s)
                ON CONFLICT (customer_id, atualizacao_id)
                DO UPDATE SET status = 'atualizando', mensagem_erro = NULL, atualizado_em = EXCLUDED.atualizado_em
            """, (cliente["id"], atualizacao["id"], agora()))
        conn.commit()
    finally:
        conn.close()

    return Response(bytes(atualizacao["pacote_zip"]), mimetype="application/zip")


@app.route("/api/atualizacao/status", methods=["POST"])
def api_atualizacao_status():
    """Pública — o programa local reporta o resultado (concluída ou erro) depois
    de tentar aplicar a atualização, pra você acompanhar pelo painel."""
    data = request.get_json(silent=True) or {}
    install_id = (data.get("install_id") or "").strip()
    atualizacao_id = (data.get("atualizacao_id") or "").strip()
    status = (data.get("status") or "").strip()
    mensagem_erro = data.get("mensagem_erro")

    if not install_id or not atualizacao_id or status not in ("concluida", "erro"):
        return jsonify({"error": "Dados inválidos"}), 400

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM customers WHERE install_id = %s", (install_id,))
            cliente = cur.fetchone()
            if not cliente:
                return jsonify({"error": "install_id não encontrado"}), 404
            cur.execute("""
                INSERT INTO atualizacoes_status (customer_id, atualizacao_id, status, mensagem_erro, atualizado_em)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (customer_id, atualizacao_id)
                DO UPDATE SET status = EXCLUDED.status, mensagem_erro = EXCLUDED.mensagem_erro, atualizado_em = EXCLUDED.atualizado_em
            """, (cliente["id"], atualizacao_id, status, mensagem_erro, agora()))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5001)))
