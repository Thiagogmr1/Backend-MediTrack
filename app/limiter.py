from slowapi import Limiter
from slowapi.util import get_remote_address

# Instância única compartilhada entre main.py e todas as rotas com rate limit.
limiter = Limiter(key_func=get_remote_address)
