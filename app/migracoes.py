"""Apoio à integração com o Flask-Migrate/Alembic (Etapa 5).

Este módulo só depende da biblioteca padrão e do Click (que o Flask já exige):
ele é importado por app/extensions.py e por app/__init__.py e não pode criar
importações circulares nem exigir SQLAlchemy.

O problema
----------
1. ``db.create_all()`` roda dentro de create_app(). Os comandos ``flask db ...``
   chamam create_app() ANTES de o Alembic começar. Em um banco vazio, o
   create_all criaria as tabelas "por fora" e o ``flask db migrate`` geraria uma
   migração vazia.
2. O SQLite recria tabelas nas migrações em lote (batch_alter_table: cria
   ``_alembic_tmp_x``, copia, ``DROP TABLE x``, renomeia). Com
   ``PRAGMA foreign_keys=ON``, o ``DROP TABLE`` faz um DELETE implícito que
   dispara ON DELETE CASCADE: recriar ``chamados`` apagaria o
   ``historico_chamados`` inteiro, sem erro (comprovado em
   tests/test_sqlite_recriacao.py). O PRAGMA é ignorado dentro de uma transação,
   então precisa estar definido quando a conexão é aberta.

A estratégia (em camadas)
-------------------------
* A política de chaves estrangeiras NÃO depende de adivinhar o comando pela linha
  de comando. Ela é ligada explicitamente, com escopo, em torno da execução de
  ``flask db upgrade`` e ``flask db downgrade`` (modo_migracao /
  migracao_segura). Só esses comandos executam scripts de migração. ``migrate``,
  ``stamp``, ``current`` etc. rodam com as chaves ligadas, como o resto do app.
* Antes de rodar, a migração CONFIRMA que o SQLite aceitou desligar as chaves
  (conexão nova com PRAGMA foreign_keys=0). Se não aceitou, nada é executado.
* Depois, as chaves são RESTAURADAS (o pool de conexões é descartado) e a
  restauração é confirmada em uma conexão nova.
* Por fim, ``PRAGMA foreign_key_check`` é executado em uma conexão
  somente-leitura. Qualquer violação faz o comando falhar, com mensagem clara,
  em vez de declarar sucesso.
* ``comando_flask_db()`` (sys.argv) é só uma DICA para pular o create_all. Quando
  a dica falha, uma trava (``create_all_executado``) impede os comandos que
  dependem do banco "limpo" de continuar. Limitações do sys.argv: não enxerga
  invocações dentro do mesmo processo (CliRunner, scripts, testes), nem
  wrappers que escondam o ``flask``; e, no momento em que create_app() roda, o
  Click ainda não sabe qual subcomando será executado.

Limitações que permanecem (ver README):
* Chamadas programáticas a ``flask_migrate.upgrade()`` não passam pelo grupo
  ``db`` do Click. Nelas, use ``with migracao_segura(...)`` explicitamente.
* O SQLite não desfaz alterações de esquema de forma confiável. A verificação
  detecta o problema depois; a recuperação é restaurar o backup.
"""

import contextlib
import copy
import functools
import re
import sqlite3
import sys
import threading
from pathlib import Path

import click

# ---------------------------------------------------------------------------
# 1. Dica por linha de comando: apenas para pular o db.create_all()
# ---------------------------------------------------------------------------

# Opções do comando ``flask`` que recebem o valor no argumento seguinte
# (ex.: ``flask --app run db upgrade``). Formas coladas, como ``--app=run``
# ou ``-Arun``, são um único argumento e já são ignoradas por começarem com "-".
_OPCOES_COM_VALOR = frozenset({"--app", "-A", "--env-file", "-e"})


def _e_programa_flask(argv0):
    """True se o programa em execução é o comando ``flask`` (ou ``python -m flask``)."""
    partes = [p for p in re.split(r"[\\/]", str(argv0)) if p]
    if not partes:
        return False
    nome = partes[-1].lower()
    if "." in nome:
        nome = nome.rsplit(".", 1)[0]  # flask.exe -> flask | __main__.py -> __main__
    if nome == "flask":
        return True
    return nome == "__main__" and len(partes) >= 2 and partes[-2].lower() == "flask"


def comando_flask_db(argv=None):
    """DICA: este processo parece ser um comando ``flask ... db <subcomando>``?

    Lê a linha de comando (sys.argv por padrão), pulando as opções globais do
    ``flask``. Exemplos que devolvem True:
        flask --app run db migrate
        flask -A run --debug db upgrade
        python -m flask --app run db stamp head
    Devolvem False: ``flask --app run run``, ``flask --app run listar-usuarios``,
    ``python run.py`` e ``python -m unittest discover -s tests``.

    NÃO é um mecanismo de segurança (veja o docstring do módulo): ele só evita
    um efeito colateral (create_all). Quem protege os dados é migracao_segura().
    """
    argv = list(sys.argv if argv is None else argv)
    if not argv or not _e_programa_flask(argv[0]):
        return False
    restantes = iter(argv[1:])
    for token in restantes:
        if token in _OPCOES_COM_VALOR:
            next(restantes, None)  # descarta o valor da opção
            continue
        if token.startswith("-"):
            continue
        return token == "db"
    return False


def deve_criar_tabelas(config, argv=None):
    """Decide se create_app() deve executar ``db.create_all()``.

    Exige AUTO_CREATE_TABLES ligado na configuração (padrão: ligado, que é o
    comportamento histórico do projeto) E que o processo não pareça ser
    ``flask db`` (dica por sys.argv, com trava de segurança em
    proteger_comandos_db caso a dica falhe).
    """
    return bool(config.get("AUTO_CREATE_TABLES", True)) and not comando_flask_db(argv)


# ---------------------------------------------------------------------------
# 2. Política de chaves estrangeiras: escopo explícito, por thread
# ---------------------------------------------------------------------------

# Por thread de propósito: se uma migração for chamada de dentro de um processo
# com várias threads, as conexões abertas pelas OUTRAS threads continuam com as
# chaves ligadas (falha segura para o app).
_estado = threading.local()


def modo_migracao_ativo():
    """True enquanto a thread atual está dentro de ``modo_migracao()``."""
    return bool(getattr(_estado, "ativo", False))


@contextlib.contextmanager
def modo_migracao():
    """Marca esta thread como "executando migrações" (aceita aninhamento).

    Só muda o que o listener de conexões (aplicar_pragma_fk) fará em conexões
    ABERTAS durante o bloco. Quem descarta o pool antes e depois é
    migracao_segura(); use-a em vez deste gerenciador diretamente.
    """
    anterior = modo_migracao_ativo()
    _estado.ativo = True
    try:
        yield
    finally:
        _estado.ativo = anterior


def aplicar_pragma_fk(dbapi_connection):
    """Define PRAGMA foreign_keys em uma conexão SQLite recém-aberta.

    ON no funcionamento normal; OFF dentro de ``modo_migracao()``. É chamada
    pelo listener "connect" de app/extensions.py. Precisa rodar ao abrir a
    conexão: o PRAGMA é ignorado dentro de uma transação.
    """
    estado = "OFF" if modo_migracao_ativo() else "ON"
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA foreign_keys={estado}")
    finally:
        cursor.close()


# ---------------------------------------------------------------------------
# 3. Verificação de integridade referencial (PRAGMA foreign_key_check)
# ---------------------------------------------------------------------------


class MigracaoInsegura(Exception):
    """A migração não pode ser considerada bem-sucedida (ou nem deveria começar)."""


def violacoes_fk(conexao):
    """Linhas de ``PRAGMA foreign_key_check``: (tabela, rowid, tabela_pai, nº_da_fk).

    Funciona com as chaves estrangeiras ligadas ou desligadas, e não altera nada.
    """
    return [tuple(linha) for linha in conexao.execute("PRAGMA foreign_key_check").fetchall()]


def _em_memoria(caminho):
    """True para banco SQLite sem arquivo (em memória) ou sem caminho conhecido."""
    return not caminho or str(caminho).startswith((":memory:", "file::memory:"))


def verificar_banco_somente_leitura(caminho):
    """Violações de FK de um arquivo SQLite, abrindo-o SOMENTE para leitura.

    Devolve None quando não há como verificar: sem caminho, banco em memória ou
    arquivo inexistente. Nunca cria nem modifica o arquivo (``mode=ro``).
    """
    if _em_memoria(caminho):
        return None
    arquivo = Path(caminho)
    if not arquivo.is_file():
        return None
    conexao = sqlite3.connect(arquivo.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return violacoes_fk(conexao)
    finally:
        conexao.close()


def formatar_violacoes(depois, antes=(), limite=10):
    """Texto claro para o terminal descrevendo as violações encontradas."""
    antes = set(antes or ())
    preexistentes = sum(1 for v in depois if v in antes)
    novas = len(depois) - preexistentes
    linhas = [
        "VIOLAÇÃO DE INTEGRIDADE REFERENCIAL: a migração NÃO pode ser considerada "
        "concluída com sucesso.",
        f"PRAGMA foreign_key_check encontrou {len(depois)} violação(ões): "
        f"{novas} nova(s) após a migração e {preexistentes} já existente(s) antes dela.",
    ]
    for tabela, rowid, pai, fk in depois[:limite]:
        linha = "?" if rowid is None else rowid
        linhas.append(
            f"  - tabela '{tabela}', linha {linha}: referência inválida a '{pai}' "
            f"(chave estrangeira nº {fk})"
        )
    if len(depois) > limite:
        linhas.append(f"  ... e mais {len(depois) - limite} violação(ões)")
    linhas.append(
        "As alterações já foram gravadas pelo SQLite e não são desfeitas "
        "automaticamente. Restaure o backup do arquivo .db antes de continuar."
    )
    return "\n".join(linhas)


# ---------------------------------------------------------------------------
# 4. Acesso ao banco (adaptador) e a migração segura
# ---------------------------------------------------------------------------


class AcessoBanco:
    """O que migracao_segura() precisa do banco. Existe para poder testá-la
    sem SQLAlchemy; a implementação de produção é AcessoSQLAlchemy."""

    def e_sqlite(self):
        raise NotImplementedError

    def caminho(self):
        """Caminho do arquivo SQLite, ou None (banco em memória/desconhecido)."""
        raise NotImplementedError

    def liberar_conexoes(self):
        """Fecha as conexões do pool para que as próximas sejam abertas de novo."""
        raise NotImplementedError

    def chaves_estrangeiras_ativas(self):
        """Abre uma conexão NOVA e diz se PRAGMA foreign_keys está ligado."""
        raise NotImplementedError


class AcessoSQLAlchemy(AcessoBanco):
    """Implementação de produção, sobre a instância ``db`` do Flask-SQLAlchemy."""

    def __init__(self, app, db):
        self._app = app
        self._db = db

    def e_sqlite(self):
        with self._app.app_context():
            return self._db.engine.dialect.name == "sqlite"

    def caminho(self):
        with self._app.app_context():
            return self._db.engine.url.database

    def liberar_conexoes(self):
        with self._app.app_context():
            self._db.engine.dispose()

    def chaves_estrangeiras_ativas(self):
        with self._app.app_context():
            bruta = self._db.engine.raw_connection()
            try:
                cursor = bruta.cursor()
                cursor.execute("PRAGMA foreign_keys")
                valor = cursor.fetchone()[0]
                cursor.close()
            finally:
                bruta.close()
        return valor == 1


def _saida_padrao(mensagem):
    click.echo(mensagem, err=True)


def _restaurar(acesso):
    """Volta ao funcionamento normal e CONFIRMA que as chaves estão ligadas."""
    acesso.liberar_conexoes()
    if not acesso.chaves_estrangeiras_ativas():
        raise MigracaoInsegura(
            "Não foi possível confirmar PRAGMA foreign_keys=ON depois da migração. "
            "Não use este processo para mais nada: reinicie-o e verifique o banco."
        )


@contextlib.contextmanager
def migracao_segura(acesso, comando="migração", saida=None):
    """Envolve a execução de migrações em um banco SQLite.

    1. Descarta o pool e entra em modo_migracao(): conexões novas abrem com
       PRAGMA foreign_keys=OFF (necessário para o batch do Alembic).
    2. CONFIRMA que as chaves ficaram desligadas; se não, aborta SEM executar nada.
    3. Executa o corpo do ``with`` (as migrações).
    4. Restaura o funcionamento normal e confirma PRAGMA foreign_keys=ON.
    5. Roda PRAGMA foreign_key_check em conexão somente-leitura; qualquer
       violação levanta MigracaoInsegura em vez de declarar sucesso.

    Para bancos que não são SQLite não faz nada além de executar o corpo. Em um
    SQLite EM MEMÓRIA a proteção também não é aplicada: descartar o pool apagaria
    o próprio banco (e não há dados persistentes em risco); avisa e executa o corpo.
    """
    saida = saida or _saida_padrao
    if not acesso.e_sqlite():
        yield
        return
    if _em_memoria(acesso.caminho()):
        saida(
            "AVISO: banco SQLite em memória: a proteção das chaves estrangeiras e a "
            "verificação NÃO foram aplicadas (descartar as conexões apagaria o banco)."
        )
        yield
        return

    antes = verificar_banco_somente_leitura(acesso.caminho())
    executou = False
    try:
        with modo_migracao():
            acesso.liberar_conexoes()
            if acesso.chaves_estrangeiras_ativas():
                raise MigracaoInsegura(
                    "Não foi possível desligar as chaves estrangeiras do SQLite para "
                    f"executar {comando} (PRAGMA foreign_keys continua ligado em conexões "
                    "novas). NADA foi executado: com as chaves ligadas, recriar uma "
                    "tabela em lote pode apagar linhas filhas (ON DELETE CASCADE) sem erro."
                )
            executou = True
            yield
    except BaseException:
        try:
            _restaurar(acesso)
        except Exception as erro_restauracao:  # não mascara o erro original
            saida(f"AVISO: {erro_restauracao}")
        if executou:
            saida(
                f"ATENÇÃO: {comando} foi interrompido por um erro. O SQLite não desfaz "
                "alterações de esquema de forma confiável: o banco pode estar "
                "parcialmente migrado. Restaure o backup antes de tentar de novo."
            )
        raise

    _restaurar(acesso)
    depois = verificar_banco_somente_leitura(acesso.caminho())
    if depois is None:
        saida(
            "AVISO: não foi possível verificar a integridade referencial "
            "(banco ausente ou em memória)."
        )
        return
    if depois:
        raise MigracaoInsegura(formatar_violacoes(depois, antes))
    saida(
        "Chaves estrangeiras restauradas (PRAGMA foreign_keys=ON). Integridade "
        "referencial verificada: nenhuma violação (PRAGMA foreign_key_check)."
    )


# ---------------------------------------------------------------------------
# 5. Ligação com o grupo de comandos "flask db"
# ---------------------------------------------------------------------------

# Comandos que EXECUTAM scripts de migração: chaves desligadas + verificação.
COMANDOS_COM_MIGRACAO_SEGURA = frozenset({"upgrade", "downgrade"})

# Comandos que dependem de o banco não ter sido tocado por create_all().
COMANDOS_QUE_EXIGEM_SEM_CREATE_ALL = frozenset(
    {"migrate", "revision", "upgrade", "downgrade", "stamp", "check"}
)

MENSAGEM_CREATE_ALL = (
    "O db.create_all() já foi executado neste processo (AUTO_CREATE_TABLES ligado e a "
    "linha de comando não foi reconhecida como 'flask db'). O banco pode ter sido "
    "alterado antes do Alembic. Defina AUTO_CREATE_TABLES=0 no .env ou no ambiente e "
    "execute o comando de novo. Nada foi migrado."
)


def _envolver_comando(app, acesso, nome, comando, create_all_executado):
    """Devolve uma CÓPIA do comando com a proteção aplicada (ou o próprio comando)."""
    precisa_trava = nome in COMANDOS_QUE_EXIGEM_SEM_CREATE_ALL
    precisa_migracao = nome in COMANDOS_COM_MIGRACAO_SEGURA
    if comando.callback is None or not (precisa_trava or precisa_migracao):
        return comando

    original = comando.callback

    @functools.wraps(original)
    def protegido(*args, **kwargs):
        if precisa_trava and create_all_executado:
            raise click.ClickException(MENSAGEM_CREATE_ALL)
        if not precisa_migracao:
            return original(*args, **kwargs)
        try:
            with migracao_segura(acesso, f"flask db {nome}"):
                return original(*args, **kwargs)
        except MigracaoInsegura as erro:
            raise click.ClickException(str(erro)) from erro

    copia = copy.copy(comando)  # o objeto original é compartilhado entre apps
    copia.callback = protegido
    return copia


def proteger_comandos_db(app, acesso, create_all_executado, nome_grupo="db"):
    """Troca, SÓ neste app, o grupo ``flask db`` por uma cópia protegida.

    Não altera o grupo original do Flask-Migrate (um objeto único compartilhado
    por todos os apps do processo). Devolve False se não há grupo ``db`` ou se
    ele já está protegido, o que torna a chamada idempotente.
    """
    original = app.cli.commands.get(nome_grupo)
    if not isinstance(original, click.Group) or getattr(original, "_helpdesk_protegido", False):
        return False
    grupo = copy.copy(original)
    grupo.commands = {
        nome: _envolver_comando(app, acesso, nome, comando, create_all_executado)
        for nome, comando in original.commands.items()
    }
    grupo._helpdesk_protegido = True
    app.cli.add_command(grupo, name=nome_grupo)
    return True
