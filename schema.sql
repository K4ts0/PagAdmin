-- Schema do Portal Administrativo (rodar isso no SQL Editor do Supabase, uma vez)

create extension if not exists pgcrypto;

create table if not exists admin_users (
    id uuid primary key default gen_random_uuid(),
    usuario text not null unique,
    senha_hash text not null,
    pergunta_seguranca text not null,
    resposta_seguranca_hash text not null,
    criado_em timestamptz not null default now()
);

create table if not exists customers (
    id uuid primary key default gen_random_uuid(),
    install_id text not null unique,          -- identificador único gerado pelo programa local na primeira execução
    nome text not null,
    email text not null unique,
    cidade text,
    bairro text,
    telefone text,
    criado_em timestamptz not null default now(),
    last_seen_at timestamptz,                 -- atualizado a cada check-in do programa local
    last_seen_ip text,
    app_version text
);

create table if not exists licenses (
    id uuid primary key default gen_random_uuid(),
    customer_id uuid not null references customers(id) on delete cascade,
    plano text not null,                      -- 'trial','diaria','semanal','mensal','trimestral','anual'
    dias_totais integer not null,
    ativado_em timestamptz not null default now(),
    expira_em timestamptz not null,
    status text not null default 'ATIVA',     -- ATIVA, EXPIRADA, CANCELADA
    emitido_por text,                         -- usuário admin que emitiu (nulo = automático/trial)
    observacao text,
    criado_em timestamptz not null default now()
);

create index if not exists idx_licenses_customer on licenses(customer_id);
create index if not exists idx_licenses_expira on licenses(expira_em);
create index if not exists idx_customers_install on customers(install_id);

-- Configurações gerais do portal (ex: QR Code Pix do dono do negócio, mostrado
-- pros clientes pagarem a licença). Chave/valor simples; o valor da imagem é
-- guardado como data URI (base64) direto no banco, já que o Render não mantém
-- arquivos em disco entre deploys.
create table if not exists portal_config (
    chave text primary key,
    valor text
);
