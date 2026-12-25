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
    status text not null default 'ATIVA',     -- ATIVA, EXPIRADA, CANCELADA, SUBSTITUIDA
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

-- Backup dos dados de negócio de cada loja (produtos, serviços, clientes,
-- atendimentos, compras etc.), enviado automaticamente pelo programa local a
-- cada 24h. Guarda só o backup MAIS RECENTE de cada loja (não um histórico),
-- pra não crescer sem limite — o objetivo é permitir restaurar o estado mais
-- atual em caso de perda, não navegar por versões antigas.
create table if not exists backups (
    customer_id uuid primary key references customers(id) on delete cascade,
    dados jsonb not null,
    atualizado_em timestamptz not null default now()
);

-- Atualizações agendadas do sistema: você sobe um pacote (.zip com os arquivos
-- novos) e define uma data E HORA exatas. Nesse momento, o programa local de
-- cada loja baixa e substitui os arquivos sozinho (sem reiniciar o processo —
-- só avisa pra reabrir). O pacote fica em bytea porque é só um punhado de
-- arquivos de código, não tem porque usar um serviço de storage separado.
create table if not exists atualizacoes (
    id uuid primary key default gen_random_uuid(),
    versao text not null,
    descricao text,
    data_agendada timestamptz not null,
    pacote_zip bytea not null,
    criado_em timestamptz not null default now()
);

-- Status de aplicação da atualização, por loja — pra você ver no painel quem já
-- atualizou, quem está atualizando agora e quem deu erro.
create table if not exists atualizacoes_status (
    customer_id uuid not null references customers(id) on delete cascade,
    atualizacao_id uuid not null references atualizacoes(id) on delete cascade,
    status text not null default 'pendente',  -- pendente, atualizando, concluida, erro
    mensagem_erro text,
    atualizado_em timestamptz not null default now(),
    primary key (customer_id, atualizacao_id)
);

-- O Supabase publica as tabelas do schema public numa API REST. Com RLS ligado e
-- nenhuma política, essa API não lê nem grava nada aqui. O portal continua
-- funcionando porque conecta como dono das tabelas, que não passa pelo RLS.
alter table admin_users enable row level security;
alter table customers enable row level security;
alter table licenses enable row level security;
alter table portal_config enable row level security;
alter table backups enable row level security;
alter table atualizacoes enable row level security;
alter table atualizacoes_status enable row level security;

-- Revisão de 25/12/2026. O portal cria tudo isto sozinho ao iniciar (banco.py);
-- fica aqui para quem montar um banco novo à mão.
alter table atualizacoes add column if not exists ativa boolean not null default true;
alter table atualizacoes add column if not exists piloto_id uuid;
alter table atualizacoes add column if not exists sha256 text;

create table if not exists planos (
    chave text primary key, nome text not null, dias integer not null, preco numeric(10,2),
    ativo boolean not null default true, visivel boolean not null default false,
    ordem integer not null default 0
);
create table if not exists backups_historico (
    id uuid primary key default gen_random_uuid(),
    customer_id uuid not null references customers(id) on delete cascade,
    dados jsonb not null, criado_em timestamptz not null
);
create table if not exists login_falhas (
    id uuid primary key default gen_random_uuid(), chave text not null, em timestamptz not null
);
create table if not exists portal_auditoria (
    id uuid primary key default gen_random_uuid(), em timestamptz not null, usuario text,
    ip text, acao text not null, detalhe text
);
create index if not exists idx_atualizacoes_status_atualizacao on atualizacoes_status(atualizacao_id);
create index if not exists idx_backups_historico_loja on backups_historico(customer_id, criado_em);
create index if not exists idx_login_falhas on login_falhas(chave, em);
create index if not exists idx_portal_auditoria_em on portal_auditoria(em);
alter table planos enable row level security;
alter table backups_historico enable row level security;
alter table login_falhas enable row level security;
alter table portal_auditoria enable row level security;
