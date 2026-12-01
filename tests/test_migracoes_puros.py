"""Testes das peças puras da integração com o Flask-Migrate (Etapa 5).

Não usam banco nem criam a aplicação: cobrem a detecção de "flask db"
(app/migracoes.py) e a leitura do AUTO_CREATE_TABLES (config.py).
"""

import os
import unittest
from unittest import mock

from app.migracoes import comando_flask_db, deve_criar_tabelas
from config import Config, TestingConfig, _ler_booleano


class TestComandoFlaskDb(unittest.TestCase):
    def test_reconhece_flask_db_com_varias_formas_de_chamada(self):
        casos = [
            ["flask", "--app", "run", "db", "migrate"],
            ["flask", "--app=run", "db", "upgrade"],
            ["flask", "-A", "run", "--debug", "db", "stamp", "head"],
            ["flask", "-Arun", "db", "current"],
            ["flask", "--env-file", ".env", "--app", "run", "db", "init"],
            ["flask", "db", "check"],
            ["/app/.venv/bin/flask", "--app", "run", "db", "upgrade"],
            [r"C:\proj\.venv\Scripts\flask.exe", "--app", "run", "db", "migrate"],
            ["/app/.venv/lib/python3.13/site-packages/flask/__main__.py",
             "--app", "run", "db", "migrate"],
            [r"C:\proj\.venv\Lib\site-packages\flask\__main__.py", "db", "upgrade"],
        ]
        for argv in casos:
            with self.subTest(argv):
                self.assertTrue(comando_flask_db(argv))

    def test_outros_comandos_flask_nao_sao_db(self):
        casos = [
            ["flask", "--app", "run", "run"],
            ["flask", "--app", "run", "listar-usuarios"],
            ["flask", "--app", "run", "criar-tecnico"],
            ["flask", "--app", "run", "promover-tecnico", "db@empresa.com"],
            ["flask", "--app", "run", "shell"],
            ["flask", "--app", "db", "run"],        # o app se chama "db"; o comando é "run"
            ["flask", "-A", "db", "routes"],
            ["flask", "--help"],
            ["flask"],
        ]
        for argv in casos:
            with self.subTest(argv):
                self.assertFalse(comando_flask_db(argv))

    def test_processos_que_nao_sao_o_flask_nunca_sao_db(self):
        casos = [
            ["run.py"],
            ["run.py", "db"],
            ["python", "run.py", "db"],
            ["/usr/lib/python3.13/unittest/__main__.py", "discover", "-s", "tests"],
            ["/usr/lib/python3.13/unittest/__main__.py", "db"],
            ["-c", "db"],
            ["gunicorn", "run:app", "db"],
            [],
            [""],
        ]
        for argv in casos:
            with self.subTest(argv):
                self.assertFalse(comando_flask_db(argv))

    def test_opcao_sem_valor_no_fim_nao_quebra(self):
        self.assertFalse(comando_flask_db(["flask", "--app"]))

    def test_usa_sys_argv_quando_nao_recebe_argumento(self):
        with mock.patch("sys.argv", ["flask", "--app", "run", "db", "migrate"]):
            self.assertTrue(comando_flask_db())
        with mock.patch("sys.argv", ["flask", "--app", "run", "run"]):
            self.assertFalse(comando_flask_db())


class TestDeveCriarTabelas(unittest.TestCase):
    PROCESSO_COMUM = ["python", "run.py"]
    PROCESSO_FLASK_DB = ["flask", "--app", "run", "db", "migrate"]

    def test_ligado_em_processo_comum_cria(self):
        self.assertTrue(deve_criar_tabelas({"AUTO_CREATE_TABLES": True}, self.PROCESSO_COMUM))

    def test_desligado_nao_cria(self):
        self.assertFalse(deve_criar_tabelas({"AUTO_CREATE_TABLES": False}, self.PROCESSO_COMUM))

    def test_flask_db_nao_cria_mesmo_com_opcao_ligada(self):
        self.assertFalse(deve_criar_tabelas({"AUTO_CREATE_TABLES": True}, self.PROCESSO_FLASK_DB))

    def test_sem_a_chave_mantem_o_comportamento_historico(self):
        # Uma configuração antiga, sem AUTO_CREATE_TABLES, continua criando as tabelas.
        self.assertTrue(deve_criar_tabelas({}, self.PROCESSO_COMUM))
        self.assertFalse(deve_criar_tabelas({}, self.PROCESSO_FLASK_DB))

    def test_outros_comandos_flask_continuam_criando(self):
        argv = ["flask", "--app", "run", "listar-usuarios"]
        self.assertTrue(deve_criar_tabelas({"AUTO_CREATE_TABLES": True}, argv))


class TestLerBooleano(unittest.TestCase):
    def ler(self, valor, padrao):
        ambiente = {} if valor is None else {"VAR_TESTE": valor}
        with mock.patch.dict(os.environ, ambiente, clear=False):
            if valor is None:
                os.environ.pop("VAR_TESTE", None)
            return _ler_booleano("VAR_TESTE", padrao)

    def test_valores_verdadeiros(self):
        for valor in ("1", "true", "TRUE", " Sim ", "on", "yes", "s"):
            with self.subTest(valor):
                self.assertIs(self.ler(valor, False), True)

    def test_valores_falsos(self):
        for valor in ("0", "false", "False", " NÃO ", "nao", "off", "no", "n"):
            with self.subTest(valor):
                self.assertIs(self.ler(valor, True), False)

    def test_ausente_ou_irreconhecivel_devolve_o_padrao(self):
        for padrao in (True, False):
            with self.subTest(padrao=padrao):
                self.assertIs(self.ler(None, padrao), padrao)
                self.assertIs(self.ler("", padrao), padrao)
                self.assertIs(self.ler("talvez", padrao), padrao)


class TestConfiguracaoDoFlag(unittest.TestCase):
    def test_testing_config_fixa_o_flag_ligado(self):
        # Os testes criam o esquema via create_all(): não podem depender do .env.
        self.assertIs(TestingConfig.AUTO_CREATE_TABLES, True)

    def test_config_base_define_o_flag_como_booleano(self):
        self.assertIsInstance(Config.AUTO_CREATE_TABLES, bool)


if __name__ == "__main__":
    unittest.main()
