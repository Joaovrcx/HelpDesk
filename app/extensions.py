"""Instâncias das extensões Flask.

Ficam em um módulo separado para evitar importações circulares: elas são
criadas aqui "vazias" e ligadas à aplicação em create_app() com init_app().
"""

import sqlite3

from flask_login import LoginManager
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app.migracoes import aplicar_pragma_fk

db = SQLAlchemy()

# Flask-Migrate (Alembic). Criado "vazio" aqui e ligado ao app em create_app().
migrate = Migrate()


@event.listens_for(Engine, "connect")
def _ativar_chaves_estrangeiras(dbapi_connection, connection_record):
    """O SQLite não aplica chaves estrangeiras por padrão; aqui ativamos.

    Sempre ON, exceto dentro de ``modo_migracao()`` (ligado só em torno de
    ``flask db upgrade/downgrade`` por app/migracoes.py): com as chaves ligadas,
    recriar "chamados" em lote apagaria o histórico por ON DELETE CASCADE. Esta
    função NÃO olha a linha de comando. O PRAGMA precisa ser definido ao abrir
    a conexão, pois é ignorado dentro de uma transação.
    """
    if isinstance(dbapi_connection, sqlite3.Connection):
        aplicar_pragma_fk(dbapi_connection)


csrf = CSRFProtect()

login_manager = LoginManager()
# Para onde redirecionar quem tenta acessar uma página protegida sem login
login_manager.login_view = "auth.login"
login_manager.login_message = "Faça login para acessar esta página."
login_manager.login_message_category = "warning"
# "basic": se o IP/User-Agent mudar (ex.: simulação mobile no DevTools), a sessão
# é apenas marcada como "não fresca" e o usuário continua logado. O modo "strong"
# apagava a sessão inteira, deslogando quem trocava de User-Agent. O app não usa
# fresh_login_required, então isso não altera nenhuma regra de acesso.
login_manager.session_protection = "basic"
