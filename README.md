# Painel Administrativo — UNISYSTEM

Serviço separado do sistema local das lojas. Roda na internet e é o único lugar
onde dá pra ver todos os clientes cadastrados, quem está online agora e quantos
dias de licença cada um tem.

## Passo a passo para publicar (Supabase + Render + GitHub)

### 1. Banco de dados (Supabase)
1. Crie uma conta em https://supabase.com e um novo projeto.
2. Vá em **SQL Editor** → cole o conteúdo de `schema.sql` → Run.
3. Vá em **Project Settings → Database → Connection string** (modelo "URI") e copie —
   é o valor que vai virar a variável `DATABASE_URL`. Troque `[YOUR-PASSWORD]` pela
   senha do banco que você definiu na criação do projeto.

### 2. Subir o código pro GitHub
1. Crie um repositório novo no GitHub (pode ser privado).
2. Suba a pasta `admin_portal/` (só ela) para esse repositório.

### 3. Publicar no Render
1. Crie uma conta em https://render.com e conecte sua conta do GitHub.
2. **New → Web Service** → selecione o repositório.
3. Se o Render detectar o `render.yaml`, ele já configura tudo sozinho. Senão, configure manualmente:
   - Root Directory: `admin_portal` (se você subiu o repo inteiro em vez de só a pasta)
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `gunicorn app:app`
4. Em **Environment**, adicione:
   - `DATABASE_URL` → a connection string do Supabase (passo 1.3)
   - `SECRET_KEY` → o Render pode gerar um valor aleatório sozinho (já configurado no render.yaml)
5. Deploy. O Render te dá uma URL tipo `https://unisystem-admin-portal.onrender.com`.

> **Plano free do Render**: o serviço "dorme" depois de um tempo sem uso e demora
> uns segundos pra acordar na próxima visita — normal, não é bug. Se isso incomodar,
> dá pra trocar pro plano pago mais barato deles quando fizer sentido.

### 4. Criar seu login de administrador
Isso é feito **na sua máquina**, uma vez só, apontando para o banco do Supabase:

```bash
cd admin_portal
pip install -r requirements.txt
set DATABASE_URL=postgresql://... (cole a connection string do Supabase)
python criar_admin.py
```

Vai pedir usuário, senha e uma pergunta de segurança (tipo "nome do seu primeiro
pet") — isso protege o painel com duas camadas, já que ele fica acessível pela
internet.

### 5. Acessar
Abra a URL do Render, faça login, e pronto — o painel mostra os clientes conforme
eles forem se cadastrando pelo programa local (isso ainda precisa ser conectado
do lado do programa local, é o próximo passo).

## Rotas da API (usadas pelo programa local, não por humanos)

- `POST /api/registrar` — cadastra um cliente novo, concede um trial de licença.
- `POST /api/checkin` — o programa local chama periodicamente para renovar o
  status da licença e avisar "estou online".

Nenhuma das duas exige login — são chamadas pelo programa, não por uma pessoa.
