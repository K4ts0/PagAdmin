"""
Script para criar (ou trocar a senha d)o seu usuário administrador do Painel.

Rode isso UMA VEZ localmente, na sua máquina, depois que o banco (Supabase) já
existir e schema.sql já tiver sido executado. Ele nunca deve rodar automaticamente
no servidor — é só para você mesmo criar/gerenciar seu próprio acesso.

Uso:
    PowerShell (padrão no Windows/VSCode):
        $env:DATABASE_URL = "postgresql://..."
        python criar_admin.py

    CMD (prompt de comando clássico, NÃO PowerShell):
        set DATABASE_URL=postgresql://...
        python criar_admin.py
"""
import getpass
import os

import psycopg
from werkzeug.security import generate_password_hash

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise SystemExit("Defina a variável de ambiente DATABASE_URL antes de rodar este script.")


def main():
    usuario = input("Usuário admin: ").strip()
    senha = getpass.getpass("Senha: ")
    senha2 = getpass.getpass("Confirme a senha: ")
    if senha != senha2:
        raise SystemExit("As senhas não coincidem.")
    if len(senha) < 8:
        raise SystemExit("Use uma senha com pelo menos 8 caracteres — este painel fica exposto na internet.")

    pergunta = input("Pergunta de segurança (ex: Nome do seu primeiro pet?): ").strip()
    resposta = getpass.getpass("Resposta (não aparece na tela): ").strip().lower()
    if not pergunta or not resposta:
        raise SystemExit("Pergunta e resposta de segurança são obrigatórias.")

    conn = psycopg.connect(DATABASE_URL)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM admin_users WHERE usuario = %s", (usuario,))
            if cur.fetchone():
                confirmar = input(f'Usuário "{usuario}" já existe. Atualizar senha/pergunta? (s/N): ')
                if confirmar.strip().lower() != "s":
                    print("Cancelado.")
                    return
                cur.execute("""
                    UPDATE admin_users SET senha_hash=%s, pergunta_seguranca=%s, resposta_seguranca_hash=%s
                    WHERE usuario=%s
                """, (generate_password_hash(senha), pergunta, generate_password_hash(resposta), usuario))
            else:
                cur.execute("""
                    INSERT INTO admin_users (usuario, senha_hash, pergunta_seguranca, resposta_seguranca_hash)
                    VALUES (%s, %s, %s, %s)
                """, (usuario, generate_password_hash(senha), pergunta, generate_password_hash(resposta)))
        conn.commit()
        print(f'Pronto! Usuário "{usuario}" configurado.')
    finally:
        conn.close()


if __name__ == "__main__":
    main()
