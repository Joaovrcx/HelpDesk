"""Testes da infraestrutura de migrações (Etapa 5).

Verificam que o Flask-Migrate está ligado ao app, que AUTO_CREATE_TABLES
controla o db.create_all(), que "flask db ..." nunca executa o create_all()
e que as chaves estrangeiras do SQLite ficam desligadas só nesse caso.

Todos os bancos são arquivos temporários criados por BaseTestCase: nenhum teste
toca em instance/helpdesk.db. Nenhuma migração é criada ou executada aqui.
"""

import sqlite3
import unittest
from pathlib import Path
from unittest import mock

from base_testes import BaseTestCase

from app import create_app
from app.extensions import db, migrate
from app.migracoes import AcessoSQLAlchemy, MigracaoInsegura, migracao_segura, modo_migracao
from config import BASE_DIR, TestingConfig

TABELAS = {"usuarios", "chamados", "historico_chamados"}
ARGV_FLASK_DB = ["flask", "--app", "run", "db", "migrate"]
ARGV_FLASK_OUTRO = ["flask", "--app", "run", "listar-usuarios"]


class BaseMigracoes(BaseTestCase):
    """Auxiliares para criar apps com o AUTO_CREATE_TABLES ligado ou desligado."""

    def app_com_flag(self, flag, arquivo, argv=None):
        """Cria um app em um NOVO arquivo de banco temporário e devolve (app, caminho)."""
        caminho = Path(self.tmpdir) / arquivo
        config = type(
            "ConfigFlag",
            (TestingConfig,),
            {
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{caminho.as_posix()}",
                "AUTO_CREATE_TABLES": flag,
            },
        )
        if argv is None:
            app = create_app(config)
        else:
            with mock.patch("sys.argv", argv):
                app = create_app(config)
        self._apps.append(app)
        return app, caminho

    def tabelas_em(self, caminho):
        """Nomes das tabelas do arquivo; vazio se o arquivo nem existe."""
        if not caminho.exists():
            return set()
        con = sqlite3.connect(caminho)
        try:
            linhas = con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        finally:
            con.close()
        return {linha[0] for linha in linhas}

    def esquema_em(self, caminho):
        con = sqlite3.connect(caminho)
        try:
            return con.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
        finally:
            con.close()


class TestFlaskMigrateInicializado(BaseMigracoes):
    def test_extensao_registrada_no_app(self):
        self.assertIn("migrate", self.app.extensions)
        self.assertIs(migrate.db, db)

    def test_render_as_batch_ligado_para_sqlite(self):
        self.assertIs(migrate.alembic_ctx_kwargs["render_as_batch"], True)

    def test_pasta_de_migracoes_fica_na_raiz_do_projeto(self):
        self.assertEqual(migrate.directory, str(BASE_DIR / "migrations"))

    def test_grupo_de_comandos_db_registrado(self):
        self.assertIn("db", self.app.cli.commands)
        subcomandos = set(self.app.cli.commands["db"].commands)
        for esperado in ("init", "migrate", "upgrade", "stamp"):
            self.assertIn(esperado, subcomandos)

    def test_ajuda_do_flask_db_funciona_sem_pasta_de_migracoes(self):
        resultado = self.app.test_cli_runner().invoke(args=["db", "--help"])
        self.assertEqual(resultado.exit_code, 0, resultado.output)
        self.assertIn("upgrade", resultado.output)

    def test_comandos_administrativos_continuam_registrados(self):
        for nome in ("criar-tecnico", "promover-tecnico", "rebaixar-tecnico", "listar-usuarios"):
            self.assertIn(nome, self.app.cli.commands)

    def test_nova_aplicacao_tambem_registra_o_migrate(self):
        outro, _ = self.app_com_flag(True, "outro.db")
        self.assertIn("migrate", outro.extensions)
        self.assertIn("db", outro.cli.commands)


class TestAutoCreateTables(BaseMigracoes):
    def test_ligado_cria_as_tres_tabelas_e_nada_do_alembic(self):
        _, caminho = self.app_com_flag(True, "ligado.db")
        tabelas = self.tabelas_em(caminho)
        self.assertTrue(TABELAS <= tabelas, tabelas)
        self.assertNotIn("alembic_version", tabelas)

    def test_desligado_nao_cria_tabelas(self):
        _, caminho = self.app_com_flag(False, "desligado.db")
        self.assertEqual(self.tabelas_em(caminho), set())

    def test_desligado_nao_altera_banco_existente(self):
        usuario_id = self.criar_usuario()
        antes = self.esquema_em(self.db_path)
        usuarios_antes = self.sql("SELECT id, email, tipo FROM usuarios")

        config = type("ConfigDesligada", (self.config_teste,), {"AUTO_CREATE_TABLES": False})
        app = create_app(config)
        self._apps.append(app)

        self.assertEqual(self.esquema_em(self.db_path), antes)
        self.assertEqual(self.sql("SELECT id, email, tipo FROM usuarios"), usuarios_antes)
        self.assertEqual(usuarios_antes[0][0], usuario_id)

    def test_flag_decide_se_tabela_apagada_volta(self):
        """Mesmo cenário do teste de preservação da Etapa 3, agora com o flag."""
        self.criar_usuario()
        with self.app.app_context():
            db.metadata.tables["historico_chamados"].drop(db.engine)
            db.metadata.tables["chamados"].drop(db.engine)
        self.assertEqual(self.tabelas_em(self.db_path), {"usuarios"})

        desligada = type("ConfigDesligada", (self.config_teste,), {"AUTO_CREATE_TABLES": False})
        self._apps.append(create_app(desligada))
        self.assertEqual(self.tabelas_em(self.db_path), {"usuarios"})  # nada foi criado

        self.novo_app()  # flag ligado (TestingConfig): create_all() recria as tabelas
        self.assertEqual(self.tabelas_em(self.db_path), TABELAS)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM usuarios")[0][0], 1)

    def test_comando_flask_db_nao_cria_tabelas_mesmo_com_flag_ligado(self):
        _, caminho = self.app_com_flag(True, "flask_db.db", argv=ARGV_FLASK_DB)
        self.assertEqual(self.tabelas_em(caminho), set())

    def test_outros_comandos_flask_continuam_criando_tabelas(self):
        _, caminho = self.app_com_flag(True, "outro_comando.db", argv=ARGV_FLASK_OUTRO)
        self.assertTrue(TABELAS <= self.tabelas_em(caminho))


class TestChavesEstrangeirasEModoMigracao(BaseMigracoes):
    """O listener de app/extensions.py (via SQLAlchemy) obedece ao escopo explícito
    modo_migracao() e NÃO à linha de comando."""

    def pragma_foreign_keys(self, argv=None):
        """Valor do PRAGMA em uma conexão NOVA (o listener roda ao abrir a conexão)."""
        with self.app.app_context():
            db.engine.dispose()
            if argv is None:
                bruta = db.engine.raw_connection()
            else:
                with mock.patch("sys.argv", argv):
                    bruta = db.engine.raw_connection()
            try:
                cursor = bruta.cursor()
                cursor.execute("PRAGMA foreign_keys")
                valor = cursor.fetchone()[0]
                cursor.close()
            finally:
                bruta.close()
            db.engine.dispose()
        return valor

    def test_ligadas_no_funcionamento_normal(self):
        self.assertEqual(self.pragma_foreign_keys(), 1)

    def test_a_linha_de_comando_nao_desliga_as_chaves(self):
        # Antes (revisão 1) sys.argv de "flask db" desligava as chaves em TODAS as conexões.
        self.assertEqual(self.pragma_foreign_keys(ARGV_FLASK_DB), 1)
        self.assertEqual(self.pragma_foreign_keys(ARGV_FLASK_OUTRO), 1)

    def test_desligadas_somente_dentro_do_modo_migracao(self):
        with modo_migracao():
            self.assertEqual(self.pragma_foreign_keys(), 0)

    def test_ligadas_de_novo_depois_do_modo_migracao(self):
        with modo_migracao():
            self.pragma_foreign_keys()
        self.assertEqual(self.pragma_foreign_keys(), 1)


class TestMigracaoSeguraComSQLAlchemy(BaseMigracoes):
    """migracao_segura() com o adaptador de produção, em um banco temporário.

    O corpo NÃO executa o Alembic: só recria tabelas em SQL, como o batch faria.
    """

    def acesso(self):
        return AcessoSQLAlchemy(self.app, db)

    def test_adaptador_de_producao_enxerga_banco_e_dialeto(self):
        acesso = self.acesso()
        self.assertTrue(acesso.e_sqlite())
        self.assertEqual(Path(acesso.caminho()).resolve(), self.db_path.resolve())
        self.assertTrue(acesso.chaves_estrangeiras_ativas())

    def test_recriar_chamados_preserva_o_historico_e_restaura_as_chaves(self):
        self.criar_usuario()
        self.novo_chamado()  # grava o chamado e o evento de histórico pelo caminho real do app
        eventos_antes = self.sql("SELECT COUNT(*) FROM historico_chamados")[0][0]
        self.assertGreaterEqual(eventos_antes, 1)
        mensagens = []
        acesso = self.acesso()
        with self.app.app_context():
            with migracao_segura(acesso, "teste", saida=mensagens.append):
                with db.engine.begin() as con:
                    ddl = con.exec_driver_sql(
                        "SELECT sql FROM sqlite_master WHERE name = 'chamados'"
                    ).scalar()
                    con.exec_driver_sql(ddl.replace("CREATE TABLE chamados", "CREATE TABLE tmp", 1))
                    con.exec_driver_sql("INSERT INTO tmp SELECT * FROM chamados")
                    con.exec_driver_sql("DROP TABLE chamados")
                    con.exec_driver_sql("ALTER TABLE tmp RENAME TO chamados")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM historico_chamados")[0][0], eventos_antes)
        self.assertEqual(self.sql("PRAGMA foreign_key_check"), [])
        self.assertTrue(acesso.chaves_estrangeiras_ativas())
        self.assertTrue(any("Integridade referencial verificada" in m for m in mensagens))

    def test_violacao_depois_da_migracao_levanta_erro(self):
        autor = self.criar_usuario()
        acesso = self.acesso()
        with self.app.app_context():
            with self.assertRaises(MigracaoInsegura):
                with migracao_segura(acesso, "teste", saida=lambda m: None):
                    with db.engine.begin() as con:
                        con.exec_driver_sql(
                            "INSERT INTO historico_chamados (chamado_id, autor_id, tipo, "
                            "descricao, criado_em) VALUES (999, ?, 'abertura', 'x', '2026-01-01')",
                            (autor,),
                        )
        self.assertTrue(acesso.chaves_estrangeiras_ativas())


class TestGrupoDbProtegido(BaseMigracoes):
    def test_grupo_db_do_flask_migrate_foi_protegido_neste_app(self):
        self.assertTrue(getattr(self.app.cli.commands["db"], "_helpdesk_protegido", False))

    def test_grupo_compartilhado_do_flask_migrate_nao_foi_alterado(self):
        from flask_migrate.cli import db as grupo_original

        self.assertFalse(hasattr(grupo_original, "_helpdesk_protegido"))

    def test_ajuda_do_flask_db_continua_funcionando(self):
        resultado = self.app.test_cli_runner().invoke(args=["db", "--help"])
        self.assertEqual(resultado.exit_code, 0, resultado.output)
        self.assertIn("upgrade", resultado.output)

    def test_trava_quando_o_create_all_ja_executou_neste_processo(self):
        # sys.argv é o do teste (não é "flask db"): o create_all roda e a trava deve agir.
        app, caminho = self.app_com_flag(True, "trava.db")
        for comando in ("upgrade", "migrate", "stamp"):
            with self.subTest(comando):
                resultado = app.test_cli_runner().invoke(args=["db", comando])
                self.assertEqual(resultado.exit_code, 1, resultado.output)
                self.assertIn("AUTO_CREATE_TABLES=0", resultado.output)
                self.assertIn("Nada foi migrado", resultado.output)
        self.assertNotIn("alembic_version", self.tabelas_em(caminho))


if __name__ == "__main__":
    unittest.main()
