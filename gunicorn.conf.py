# Lido sozinho pelo comando "gunicorn app:app". Com o padrão (1 requisição por vez),
# uma única conexão lenta parava o portal inteiro.
workers = 1        # os limites de acesso ficam na memória deste processo
threads = 8
timeout = 90
graceful_timeout = 20
keepalive = 5
limit_request_line = 4094
limit_request_fields = 60
