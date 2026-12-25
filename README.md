# Painel Administrativo — UNISYSTEM

Serviço separado do sistema local das lojas. Roda na internet e é o único lugar
onde dá pra ver todos os clientes cadastrados, quem está online agora e quantos
dias de licença cada um tem.

## Passo a passo para publicar (Supabase + Render + GitHub)

### 1. Banco de dados (Supabase)
1. Crie uma conta em https://supabase.com e um novo projeto.
2. Vá em **SQL Editor** → cole o conteúdo de `schema.sql` → Run.
3. Clique no botão verde **"Connect"** (topo do painel) → aba **"Direct"** → em
   **Connection Method** escolha **"Session pooler"** (não "Direct connection" —
   essa usa IPv6 por padrão e costuma falhar em rede doméstica/Brasil) → copie a
   URI mostrada. Ela é o valor da variável `DATABASE_URL`.
4. Troque `[YOUR-PASSWORD]` pela senha do banco. **Se a senha tiver caracteres
   especiais** (`# + / @ : espaço` etc.), é obrigatório
   [percent-encodá-los](https://www.w3schools.com/tags/ref_urlencode.ASP) antes de
   colar na URI (ex.: `#` vira `%23`, `/` vira `%2F`, `+` vira `%2B`) — senão a
   conexão quebra de um jeito confuso. Na dúvida, clique em "Reset password" nessa
   mesma tela do Supabase pra gerar uma senha nova só com letras/números.

### 2. Subir o código pro GitHub
1. Crie um repositório novo no GitHub (pode ser privado).
2. Suba a pasta `admin_portal/` (só ela) para esse repositório.

### 3. Publicar no Render
1. Crie uma conta em https://render.com e conecte sua conta do GitHub.
2. **New → Web Service** → selecione o repositório.
3. Se o Render detectar o `render.yaml`, ele já configura tudo sozinho. Senão, configure manualmente
   nos campos do formulário (cole só o texto abaixo, **sem as crases/aspas** — elas são só
   formatação deste documento, não fazem parte do comando):
   - Root Directory: (se você subiu o repo inteiro em vez de só a pasta) →
     ```
     admin_portal
     ```
   - Build Command:
     ```
     pip install -r requirements.txt
     ```
   - Start Command:
     ```
     gunicorn app:app
     ```
4. Em **Environment**, adicione:
   - `DATABASE_URL` → a connection string do Supabase (passo 1.3)
   - `SECRET_KEY` → o Render pode gerar um valor aleatório sozinho (já configurado no render.yaml)
5. Deploy. O Render te dá uma URL tipo `https://unisystem-admin-portal.onrender.com`.

> **Plano free do Render**: o serviço "dorme" depois de um tempo sem uso e demora
> uns segundos pra acordar na próxima visita — normal, não é bug. Se isso incomodar,
> dá pra trocar pro plano pago mais barato deles quando fizer sentido.

### 4. Criar seu login de administrador
Isso é feito **na sua máquina**, uma vez só, apontando para o banco do Supabase.

No **PowerShell** (padrão no Windows e no terminal do VSCode — o prompt começa com `PS C:\...>`):
```powershell
cd admin_portal
pip install -r requirements.txt
$env:DATABASE_URL = "postgresql://...."   # cole a connection string do Supabase
python criar_admin.py
```

No **CMD clássico** (prompt começa só com `C:\...>`, sem o `PS`):
```bat
cd admin_portal
pip install -r requirements.txt
set DATABASE_URL=postgresql://....
python criar_admin.py
```

> Se aparecer erro tentando instalar `psycopg[binary]`, quase sempre é versão do
> Python muito nova pro pacote ainda ter um instalador pronto — tente
> `pip install --upgrade pip` primeiro, e se persistir, use uma instalação de
> Python 3.11 ou 3.12 só para rodar este script (não precisa ser a mesma versão
> usada pelo programa local da loja).

Vai pedir usuário, senha e uma pergunta de segurança (tipo "nome do seu primeiro
pet") — isso protege o painel com duas camadas, já que ele fica acessível pela
internet.

### 5. Acessar
Abra a URL do Render, faça login, e pronto. Quando o programa local de uma loja
rodar com a variável `ADMIN_PORTAL_URL` apontando para essa URL, o cadastro e o
check-in de licença aparecem aqui automaticamente.

## Rotas da API (usadas pelo programa local, não por humanos)

- `POST /api/registrar` — cadastra um cliente novo, sem licença: ela só existe depois que você emite.
- `POST /api/checkin` — o programa local chama periodicamente para renovar o
  status da licença e avisar "estou online".

Nenhuma das duas exige login — são chamadas pelo programa, não por uma pessoa.
