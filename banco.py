"""Acesso ao banco (Supabase/Postgres) e preparo das tabelas do portal."""
import os
import threading
from contextlib import contextmanager

import psycopg
import psycopg.rows

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("Defina a variável de ambiente DATABASE_URL (string de conexão do Supabase).")

# Tudo idempotente: roda uma vez por inicialização e serve tanto para um banco
# novo quanto para um que já existia. schema.sql documenta o resultado final.
MIGRACOES = [
    """create table if not exists admin_users (
        id uuid primary key default gen_random_uuid(), usuario text not null unique,
        senha_hash text not null, pergunta_seguranca text not null,
        resposta_seguranca_hash text not null, criado_em timestamptz not null default now())""",
    """create table if not exists customers (
        id uuid primary key default gen_random_uuid(), install_id text not null unique,
        nome text not null, email text not null unique, cidade text, bairro text, telefone text,
        criado_em timestamptz not null default now(), last_seen_at timestamptz,
        last_seen_ip text, app_version text)""",
    """create table if not exists licenses (
        id uuid primary key default gen_random_uuid(),
        customer_id uuid not null references customers(id) on delete cascade,
        plano text not null, dias_totais integer not null, ativado_em timestamptz not null default now(),
        expira_em timestamptz not null, status text not null default 'ATIVA', emitido_por text,
        observacao text, criado_em timestamptz not null default now())""",
    "create table if not exists portal_config (chave text primary key, valor text)",
    """create table if not exists backups (
        customer_id uuid primary key references customers(id) on delete cascade,
        dados jsonb not null, atualizado_em timestamptz not null default now())""",
    """create table if not exists atualizacoes (
        id uuid primary key default gen_random_uuid(), versao text not null, descricao text,
        data_agendada timestamptz not null, pacote_zip bytea not null,
        criado_em timestamptz not null default now())""",
    """create table if not exists atualizacoes_status (
        customer_id uuid not null references customers(id) on delete cascade,
        atualizacao_id uuid not null references atualizacoes(id) on delete cascade,
        status text not null default 'pendente', mensagem_erro text,
        atualizado_em timestamptz not null default now(), primary key (customer_id, atualizacao_id))""",
    # --- revisão de 25/12/2026
    "alter table atualizacoes add column if not exists ativa boolean not null default true",
    "alter table atualizacoes add column if not exists piloto_id uuid",
    "alter table atualizacoes add column if not exists sha256 text",
    """create table if not exists planos (
        chave text primary key, nome text not null, dias integer not null, preco numeric(10,2),
        ativo boolean not null default true, visivel boolean not null default false,
        ordem integer not null default 0)""",
    """create table if not exists backups_historico (
        id uuid primary key default gen_random_uuid(),
        customer_id uuid not null references customers(id) on delete cascade,
        dados jsonb not null, criado_em timestamptz not null)""",
    """create table if not exists login_falhas (
        id uuid primary key default gen_random_uuid(), chave text not null, em timestamptz not null)""",
    """create table if not exists portal_auditoria (
        id uuid primary key default gen_random_uuid(), em timestamptz not null, usuario text,
        ip text, acao text not null, detalhe text)""",
    "create index if not exists idx_licenses_customer on licenses(customer_id)",
    "create index if not exists idx_atualizacoes_status_atualizacao on atualizacoes_status(atualizacao_id)",
    "create index if not exists idx_backups_historico_loja on backups_historico(customer_id, criado_em)",
    "create index if not exists idx_login_falhas on login_falhas(chave, em)",
    "create index if not exists idx_portal_auditoria_em on portal_auditoria(em)",
] + [
    # A API REST do Supabase não pode ler nem gravar nada aqui.
    f"alter table {t} enable row level security"
    for t in ("planos", "backups_historico", "login_falhas", "portal_auditoria")
]

PLANOS_INICIAIS = [
    ("trial", "Teste", 3), ("diaria", "Diária", 1), ("semanal", "Semanal", 7),
    ("mensal", "Mensal", 30), ("trimestral", "Trimestral", 90),
    ("semestral", "Semestral", 180), ("anual", "Anual", 365),
]

_pronto = False
_trava = threading.Lock()


@contextmanager
def _conexao():
    conn = psycopg.connect(DATABASE_URL, row_factory=psycopg.rows.dict_row, connect_timeout=10)
    try:
        with conn.cursor() as cur:
            yield cur
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _preparar():
    """Se o banco estiver fora do ar na inicialização, tenta de novo no próximo
    acesso: antes, as tabelas novas só eram criadas se tudo estivesse no ar."""
    global _pronto
    with _trava:
        if _pronto:
            return
        with _conexao() as cur:
            for sql in MIGRACOES:
                cur.execute(sql)
            cur.execute("select count(*) as n from planos")
            if cur.fetchone()["n"] == 0:
                for ordem, (chave, nome, dias) in enumerate(PLANOS_INICIAIS):
                    cur.execute("insert into planos (chave, nome, dias, ordem) values (%s, %s, %s, %s)",
                                (chave, nome, dias, ordem))
        _pronto = True


@contextmanager
def banco():
    """`with banco() as cur:` — grava ao sair; qualquer erro desfaz tudo."""
    if not _pronto:
        _preparar()
    with _conexao() as cur:
        yield cur
