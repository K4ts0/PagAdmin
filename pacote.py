"""Confere o .zip de atualização antes de ele chegar a qualquer loja."""
import ast
import hashlib
import io
import re
import zipfile

MAXIMO_DESCOMPACTADO = 60 * 1024 * 1024
MAXIMO_ARQUIVOS = 2000
PROIBIDOS = {"estoque.db", "config.json", "app.log", ".secret_key", ".env"}
RE_VERSAO = re.compile(r'^VERSAO\s*=\s*"(\d+(?:\.\d+){1,3})"', re.M)


class PacoteInvalido(ValueError):
    pass


def versao_tupla(texto):
    try:
        return tuple(int(p) for p in (texto or "").split("."))
    except ValueError:
        return ()


def conferir(conteudo):
    """Devolve {versao, sha256} ou levanta PacoteInvalido com o motivo."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(conteudo))
        itens = [i for i in zf.infolist() if not i.is_dir()]
    except zipfile.BadZipFile:
        raise PacoteInvalido("O arquivo não é um .zip válido.")
    if len(itens) > MAXIMO_ARQUIVOS or sum(i.file_size for i in itens) > MAXIMO_DESCOMPACTADO:
        raise PacoteInvalido("O pacote é grande demais depois de descompactado.")

    nomes = {i.filename.replace("\\", "/"): i for i in itens}
    if "api_flask.py" not in nomes:
        raise PacoteInvalido("O api_flask.py precisa estar na raiz do .zip.")
    for nome in nomes:
        partes = nome.split("/")
        base = partes[-1].lower()
        if nome.startswith("/") or ".." in partes or ":" in nome:
            raise PacoteInvalido(f"Caminho não permitido: {nome}")
        if base in PROIBIDOS or base.endswith((".db", ".lic", ".sqbpro", ".pyc")) or ".git" in partes:
            raise PacoteInvalido(f"O pacote não pode levar {nome}: é dado da loja, não código.")
        if nome.startswith("static/imagens/"):
            raise PacoteInvalido(f"O pacote não pode levar {nome}: trocaria o logo ou o Pix de cada loja.")
    try:
        codigo = zf.read(nomes["api_flask.py"]).decode("utf-8")
        ast.parse(codigo)
    except (UnicodeDecodeError, SyntaxError, zipfile.BadZipFile) as e:
        raise PacoteInvalido(f"O api_flask.py do pacote está com erro: {e}")
    versao = RE_VERSAO.search(codigo)
    if not versao:
        raise PacoteInvalido('Falta a linha VERSAO = "..." no api_flask.py.')
    return {"versao": versao.group(1), "sha256": hashlib.sha256(conteudo).hexdigest()}
