"""Testes da migração segura no SQLite (Etapa 5): chaves estrangeiras com escopo,
verificação com PRAGMA foreign_key_check e proteção do grupo "flask db".

Usam arquivos SQLite temporários (sqlite3 puro), Flask e Click reais, e NÃO
dependem de SQLAlchemy: o acesso ao banco passa por um adaptador de teste
(AcessoSqlite3) que abre conexões com aplicar_pragma_fk, a MESMA função que o
listener de produção (app/extensions.py) usa. Nenhum teste toca em
instance/helpdesk.db nem executa migrações do Alembic.
"""

import hashlib
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import click
from click.testing import CliRunner
from flask import Flask
from flask.cli import FlaskGroup

from app.migracoes import (
    COMANDOS_COM_MIGRACAO_SEGURA,
    AcessoBanco,
    MigracaoInsegura,
    aplicar_pragma_fk,
    formatar_violacoes,
    migracao_segura,
    modo_migracao,
    modo_migracao_ativo,
    proteger_comandos_db,
    verificar_banco_somente_leitura,
    violacoes_fk,
)

ESQUEMA = """
CREATE TABLE usuarios (
    id INTEGER NOT NULL, nome VARCHAR(100) NOT NULL,
    PRIMARY KEY (id)
);
CREATE TABLE chamados (
    id INTEGER NOT NULL, titulo VARCHAR(150) NOT NULL, solicitante_id INTEGER NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(solicitante_id) REFERENCES usuarios (id)
);
CREATE TABLE historico_chamados (
    id INTEGER NOT NULL, chamado_id INTEGER NOT NULL, autor_id INTEGER NOT NULL,
    descricao TEXT NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(chamado_id) REFERENCES chamados (id) ON DELETE CASCADE,
    FOREIGN KEY(autor_id) REFERENCES usuarios (id)
);
"""

ANTES = {"usuarios": 2, "chamados": 1, "historico_chamados": 2}


def criar_banco(caminho, orfao_preexistente=False):
    """Arquivo SQLite com 2 usuários, 1 chamado e 2 eventos (opcionalmente 1 órfão)."""
    con = sqlite3.connect(caminho, isolation_level=None)
    con.execute("PRAGMA foreign_keys=OFF")
    con.executescript(ESQUEMA)
    con.execute("INSERT INTO usuarios VALUES (1, 'Ana'), (2, 'Tec')")
    con.execute("INSERT INTO chamados VALUES (1, 'Impressora', 1)")
    con.execute("INSERT INTO historico_chamados VALUES (1, 1, 1, 'abertura'), (2, 1, 2, 'assumido')")
    if orfao_preexistente:
        con.execute("INSERT INTO historico_chamados VALUES (3, 999, 1, 'órfão antigo')")
    con.close()


def contagens(con):
    return {
        t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("usuarios", "chamados", "historico_chamados")
    }


def recriar_tabela(con, tabela):
    """Mesma sequência do batch_alter_table(recreate='always') do Alembic."""
    ddl = con.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (tabela,)
    ).fetchone()[0]
    tmp = f"_alembic_tmp_{tabela}"
    con.execute(ddl.replace(f"CREATE TABLE {tabela}", f"CREATE TABLE {tmp}", 1))
    con.execute(f"INSERT INTO {tmp} SELECT * FROM {tabela}")
    con.execute(f"DROP TABLE {tabela}")
    con.execute(f"ALTER TABLE {tmp} RENAME TO {tabela}")


def sha256(caminho):
    return hashlib.sha256(Path(caminho).read_bytes()).hexdigest()


class AcessoSqlite3(AcessoBanco):
    """Adaptador de teste: arquivo SQLite real, sem SQLAlchemy.

    Imita o pool (guarda as conexões abertas; liberar_conexoes() as fecha) e abre
    conexões com aplicar_pragma_fk, como o listener "connect" de produção.
    """

    def __init__(self, caminho, sqlite=True, honrar_modo=True):
        self._caminho = str(caminho)
        self._sqlite = sqlite
        self._honrar_modo = honrar_modo
        self.abertas = []
        self.liberacoes = 0

    def e_sqlite(self):
        return self._sqlite

    def caminho(self):
        return self._caminho

    def abrir(self):
        con = sqlite3.connect(self._caminho, isolation_level=None)
        if self._honrar_modo:
            aplicar_pragma_fk(con)
        else:  # simula um listener que NÃO consegue desligar as chaves
            con.execute("PRAGMA foreign_keys=ON")
        self.abertas.append(con)
        return con

    def liberar_conexoes(self):
        for con in self.abertas:
            con.close()
        self.abertas.clear()
        self.liberacoes += 1

    def chaves_estrangeiras_ativas(self):
        con = self.abrir()
        try:
            return con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        finally:
            con.close()
            self.abertas.remove(con)


class BaseBanco(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="helpdesk_migseg_")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.caminho = Path(self.tmpdir) / "teste.db"
        self.mensagens = []

    def saida(self, mensagem):
        self.mensagens.append(mensagem)

    def pragma_fk_novo(self):
        con = sqlite3.connect(self.caminho)
        try:
            aplicar_pragma_fk(con)
            return con.execute("PRAGMA foreign_keys").fetchone()[0]
        finally:
            con.close()

    def contar(self):
        con = sqlite3.connect(self.caminho)
        try:
            return contagens(con)
        finally:
            con.close()


class TestModoMigracao(unittest.TestCase):
    def test_desligado_por_padrao(self):
        self.assertFalse(modo_migracao_ativo())

    def test_liga_dentro_do_bloco_e_desliga_depois(self):
        with modo_migracao():
            self.assertTrue(modo_migracao_ativo())
        self.assertFalse(modo_migracao_ativo())

    def test_aceita_aninhamento(self):
        with modo_migracao():
            with modo_migracao():
                self.assertTrue(modo_migracao_ativo())
            self.assertTrue(modo_migracao_ativo())
        self.assertFalse(modo_migracao_ativo())

    def test_desliga_mesmo_com_excecao(self):
        with self.assertRaises(RuntimeError):
            with modo_migracao():
                raise RuntimeError("falha")
        self.assertFalse(modo_migracao_ativo())

    def test_outras_threads_nao_entram_no_modo(self):
        """Falha segura: em um processo com várias threads, só a da migração desliga."""
        vistos = []
        with modo_migracao():
            t = threading.Thread(target=lambda: vistos.append(modo_migracao_ativo()))
            t.start()
            t.join()
        self.assertEqual(vistos, [False])


class TestAplicarPragmaFk(BaseBanco):
    def valor(self):
        con = sqlite3.connect(":memory:")
        try:
            aplicar_pragma_fk(con)
            return con.execute("PRAGMA foreign_keys").fetchone()[0]
        finally:
            con.close()

    def test_liga_no_funcionamento_normal(self):
        self.assertEqual(self.valor(), 1)

    def test_desliga_dentro_do_modo_migracao(self):
        with modo_migracao():
            self.assertEqual(self.valor(), 0)

    def test_liga_de_novo_depois_do_modo_migracao(self):
        with modo_migracao():
            pass
        self.assertEqual(self.valor(), 1)


class TestVerificacaoDeIntegridade(BaseBanco):
    def test_banco_limpo_nao_tem_violacoes(self):
        criar_banco(self.caminho)
        self.assertEqual(verificar_banco_somente_leitura(self.caminho), [])

    def test_detecta_orfao_com_tabela_linha_pai_e_fk(self):
        criar_banco(self.caminho, orfao_preexistente=True)
        violacoes = verificar_banco_somente_leitura(self.caminho)
        self.assertEqual(len(violacoes), 1)
        # O 4º valor (nº da FK) é numerado pelo SQLite em ordem inversa à declaração.
        self.assertEqual(violacoes[0][:3], ("historico_chamados", 3, "chamados"))
        self.assertIsInstance(violacoes[0][3], int)

    def test_funciona_com_chaves_ligadas_na_conexao(self):
        criar_banco(self.caminho, orfao_preexistente=True)
        con = sqlite3.connect(self.caminho)
        con.execute("PRAGMA foreign_keys=ON")
        try:
            self.assertEqual(len(violacoes_fk(con)), 1)
        finally:
            con.close()

    def test_arquivo_inexistente_devolve_none_e_nao_cria_o_arquivo(self):
        self.assertIsNone(verificar_banco_somente_leitura(self.caminho))
        self.assertFalse(self.caminho.exists())

    def test_memoria_e_vazio_devolvem_none(self):
        for valor in (":memory:", "", None, "file::memory:?cache=shared"):
            with self.subTest(valor):
                self.assertIsNone(verificar_banco_somente_leitura(valor))

    def test_nao_modifica_o_arquivo(self):
        criar_banco(self.caminho, orfao_preexistente=True)
        antes = sha256(self.caminho)
        verificar_banco_somente_leitura(self.caminho)
        self.assertEqual(sha256(self.caminho), antes)
        self.assertEqual([p.name for p in Path(self.tmpdir).iterdir()], ["teste.db"])

    def test_abre_o_arquivo_somente_para_leitura(self):
        """O hash do arquivo não distingue ler de escrever; por isso confere-se COMO abre."""
        criar_banco(self.caminho)
        abertas = []
        conectar_original = sqlite3.connect

        def espiao(destino, *args, **kwargs):
            abertas.append((destino, kwargs))
            return conectar_original(destino, *args, **kwargs)

        with mock.patch("app.migracoes.sqlite3.connect", espiao):
            verificar_banco_somente_leitura(self.caminho)
        self.assertEqual(len(abertas), 1)
        destino, kwargs = abertas[0]
        self.assertTrue(destino.startswith("file:"), destino)
        self.assertTrue(destino.endswith("?mode=ro"), destino)
        self.assertIs(kwargs.get("uri"), True)

    def test_caminho_com_espacos_e_acentos(self):
        pasta = Path(self.tmpdir) / "pasta com espaço e acentuação"
        pasta.mkdir()
        arquivo = pasta / "ban co.db"
        criar_banco(arquivo)
        self.assertEqual(verificar_banco_somente_leitura(arquivo), [])

    def test_mensagem_separa_novas_de_preexistentes_e_limita_a_lista(self):
        antes = [("t", 1, "p", 0)]
        depois = [("t", 1, "p", 0)] + [("t", n, "p", 0) for n in range(2, 15)]
        texto = formatar_violacoes(depois, antes, limite=10)
        self.assertIn("NÃO pode ser considerada concluída com sucesso", texto)
        self.assertIn("14 violação(ões): 13 nova(s) após a migração e 1 já existente(s)", texto)
        self.assertIn("... e mais 4 violação(ões)", texto)
        self.assertIn("Restaure o backup", texto)

    def test_mensagem_aceita_rowid_nulo(self):
        self.assertIn("linha ?", formatar_violacoes([("t", None, "p", 0)]))


class TestMigracaoSegura(BaseBanco):
    def acesso(self, **kw):
        return AcessoSqlite3(self.caminho, **kw)

    def rodar(self, acesso, corpo, **kw):
        with migracao_segura(acesso, "flask db upgrade", saida=self.saida, **kw):
            corpo(acesso)

    # -- o risco que motivou tudo -------------------------------------------------
    def test_sem_a_protecao_recriar_chamados_apaga_o_historico(self):
        criar_banco(self.caminho)
        acesso = self.acesso()
        con = acesso.abrir()  # chaves ligadas, como no app
        recriar_tabela(con, "chamados")
        con.close()
        self.assertEqual(self.contar()["historico_chamados"], 0)

    def test_com_a_protecao_recriar_tabelas_preserva_todos_os_dados(self):
        criar_banco(self.caminho)

        def corpo(acesso):
            con = acesso.abrir()
            recriar_tabela(con, "chamados")
            recriar_tabela(con, "usuarios")

        self.rodar(self.acesso(), corpo)
        self.assertEqual(self.contar(), ANTES)
        self.assertTrue(any("Integridade referencial verificada" in m for m in self.mensagens))

    # -- restauração --------------------------------------------------------------
    def test_chaves_ligadas_de_novo_depois_do_sucesso(self):
        criar_banco(self.caminho)
        acesso = self.acesso()
        self.rodar(acesso, lambda a: None)
        self.assertFalse(modo_migracao_ativo())
        self.assertEqual(self.pragma_fk_novo(), 1)
        self.assertTrue(acesso.chaves_estrangeiras_ativas())
        self.assertEqual(acesso.abertas, [])  # pool descartado

    def test_chaves_ligadas_de_novo_depois_de_erro_na_migracao(self):
        criar_banco(self.caminho)

        def corpo(acesso):
            raise ValueError("falha no meio da migração")

        with self.assertRaises(ValueError):
            self.rodar(self.acesso(), corpo)
        self.assertFalse(modo_migracao_ativo())
        self.assertEqual(self.pragma_fk_novo(), 1)
        textos = " ".join(self.mensagens)
        self.assertIn("parcialmente migrado", textos)
        self.assertIn("Restaure o backup", textos)

    def test_chaves_ficam_desligadas_durante_a_migracao(self):
        criar_banco(self.caminho)
        vistos = []

        def corpo(acesso):
            con = acesso.abrir()
            vistos.append(con.execute("PRAGMA foreign_keys").fetchone()[0])

        self.rodar(self.acesso(), corpo)
        self.assertEqual(vistos, [0])

    def test_falha_se_nao_conseguir_confirmar_a_restauracao(self):
        criar_banco(self.caminho)

        class SondaMentirosa(AcessoSqlite3):
            def chaves_estrangeiras_ativas(self):
                return False  # diz que as chaves estão desligadas até no final

        with self.assertRaises(MigracaoInsegura) as ctx:
            self.rodar(SondaMentirosa(self.caminho), lambda a: None)
        self.assertIn("foreign_keys=ON", str(ctx.exception))

    # -- falha segura antes de executar ------------------------------------------
    def test_nao_executa_nada_se_nao_conseguir_desligar_as_chaves(self):
        criar_banco(self.caminho)
        executou = []
        with self.assertRaises(MigracaoInsegura) as ctx:
            self.rodar(self.acesso(honrar_modo=False), lambda a: executou.append(True))
        self.assertEqual(executou, [])
        self.assertIn("NADA foi executado", str(ctx.exception))
        self.assertEqual(self.contar(), ANTES)
        self.assertFalse(modo_migracao_ativo())

    # -- verificação pós-migração --------------------------------------------------
    def test_violacao_nova_faz_falhar_sem_declarar_sucesso(self):
        criar_banco(self.caminho)

        def corpo(acesso):
            acesso.abrir().execute("INSERT INTO historico_chamados VALUES (9, 999, 1, 'órfão')")

        with self.assertRaises(MigracaoInsegura) as ctx:
            self.rodar(self.acesso(), corpo)
        texto = str(ctx.exception)
        self.assertIn("NÃO pode ser considerada concluída com sucesso", texto)
        self.assertIn("1 nova(s)", texto)
        self.assertIn("historico_chamados", texto)
        self.assertFalse(any("verificada" in m for m in self.mensagens))
        self.assertEqual(self.pragma_fk_novo(), 1)  # restaurou mesmo assim

    def test_violacao_preexistente_tambem_impede_o_sucesso_e_e_identificada(self):
        criar_banco(self.caminho, orfao_preexistente=True)
        with self.assertRaises(MigracaoInsegura) as ctx:
            self.rodar(self.acesso(), lambda a: None)
        self.assertIn("0 nova(s)", str(ctx.exception))
        self.assertIn("1 já existente(s)", str(ctx.exception))

    def test_banco_que_nao_e_sqlite_apenas_executa_o_corpo(self):
        executou = []
        acesso = self.acesso(sqlite=False)
        self.rodar(acesso, lambda a: executou.append(True))
        self.assertEqual(executou, [True])
        self.assertEqual(acesso.liberacoes, 0)
        self.assertEqual(self.mensagens, [])

    def test_banco_em_memoria_nao_e_descartado_e_o_aviso_e_claro(self):
        """Descartar o pool de um SQLite em memória apagaria o próprio banco."""

        class EmMemoria(AcessoSqlite3):
            def caminho(self):
                return ":memory:"

        criar_banco(self.caminho)
        acesso = EmMemoria(self.caminho)
        executou = []
        self.rodar(acesso, lambda a: executou.append(True))
        self.assertEqual(executou, [True])
        self.assertEqual(acesso.liberacoes, 0)  # não descartou conexão nenhuma
        self.assertTrue(any("em memória" in m and "NÃO foram aplicadas" in m for m in self.mensagens))

    def test_nao_modifica_o_banco_quando_o_corpo_nao_faz_nada(self):
        criar_banco(self.caminho)
        antes = sha256(self.caminho)
        self.rodar(self.acesso(), lambda a: None)
        self.assertEqual(sha256(self.caminho), antes)


class TestProtegerComandosDb(BaseBanco):
    """O grupo "flask db" executado pelo Click de verdade (FlaskGroup)."""

    def montar_grupo_db(self, registro, corpo_upgrade=None):
        """Grupo "db" falso, igual em estrutura ao do Flask-Migrate (um objeto compartilhado)."""

        @click.group()
        def db():
            """db falso"""

        def definir(nome, corpo=None):
            @db.command(nome)
            def _comando():
                registro.append((nome, modo_migracao_ativo()))
                if corpo:
                    corpo()

        for nome in ("upgrade", "downgrade", "migrate", "stamp", "check", "current", "init"):
            definir(nome, corpo_upgrade if nome == "upgrade" else None)
        return db

    def novo_app(self, grupo_db, acesso, create_all_executado=False):
        app = Flask("teste_" + str(id(acesso)))
        app.cli.add_command(grupo_db)
        proteger_comandos_db(app, acesso, create_all_executado)
        return app

    def invocar(self, app, *args):
        grupo = FlaskGroup(create_app=lambda: app, load_dotenv=False, set_debug_flag=False)
        return CliRunner().invoke(grupo, list(args))

    def test_so_upgrade_e_downgrade_rodam_com_as_chaves_desligadas(self):
        criar_banco(self.caminho)
        registro = []
        app = self.novo_app(self.montar_grupo_db(registro), AcessoSqlite3(self.caminho))
        for comando in ("upgrade", "downgrade", "migrate", "stamp", "check", "current", "init"):
            resultado = self.invocar(app, "db", comando)
            self.assertEqual(resultado.exit_code, 0, f"{comando}: {resultado.output}")
        self.assertEqual(
            dict(registro),
            {
                "upgrade": True,
                "downgrade": True,
                "migrate": False,
                "stamp": False,
                "check": False,
                "current": False,
                "init": False,
            },
        )
        self.assertEqual(COMANDOS_COM_MIGRACAO_SEGURA, {"upgrade", "downgrade"})

    def test_upgrade_com_sucesso_verifica_restaura_e_preserva_dados(self):
        criar_banco(self.caminho)
        acesso = AcessoSqlite3(self.caminho)

        def corpo():
            recriar_tabela(acesso.abrir(), "chamados")

        app = self.novo_app(self.montar_grupo_db([], corpo), acesso)
        resultado = self.invocar(app, "db", "upgrade")
        self.assertEqual(resultado.exit_code, 0, resultado.output)
        self.assertIn("Integridade referencial verificada", resultado.output)
        self.assertEqual(self.contar(), ANTES)
        self.assertEqual(self.pragma_fk_novo(), 1)

    def test_upgrade_com_violacao_termina_com_erro_e_mensagem_clara(self):
        criar_banco(self.caminho)
        acesso = AcessoSqlite3(self.caminho)

        def corpo():
            acesso.abrir().execute("INSERT INTO historico_chamados VALUES (9, 999, 1, 'órfão')")

        app = self.novo_app(self.montar_grupo_db([], corpo), acesso)
        resultado = self.invocar(app, "db", "upgrade")
        self.assertEqual(resultado.exit_code, 1)
        self.assertIn("NÃO pode ser considerada concluída com sucesso", resultado.output)
        self.assertIn("historico_chamados", resultado.output)
        self.assertNotIn("Integridade referencial verificada", resultado.output)
        self.assertEqual(self.pragma_fk_novo(), 1)

    def test_trava_quando_o_create_all_ja_executou(self):
        criar_banco(self.caminho)
        registro = []
        app = self.novo_app(
            self.montar_grupo_db(registro), AcessoSqlite3(self.caminho), create_all_executado=True
        )
        for comando in ("upgrade", "downgrade", "migrate", "stamp", "check"):
            resultado = self.invocar(app, "db", comando)
            self.assertEqual(resultado.exit_code, 1, comando)
            self.assertIn("AUTO_CREATE_TABLES=0", resultado.output)
            self.assertIn("Nada foi migrado", resultado.output)
        self.assertEqual(registro, [])  # nenhum comando chegou a executar

    def test_comandos_que_nao_dependem_do_banco_limpo_nao_sao_travados(self):
        criar_banco(self.caminho)
        registro = []
        app = self.novo_app(
            self.montar_grupo_db(registro), AcessoSqlite3(self.caminho), create_all_executado=True
        )
        for comando in ("current", "init"):
            self.assertEqual(self.invocar(app, "db", comando).exit_code, 0)
        self.assertEqual([nome for nome, _ in registro], ["current", "init"])

    def test_o_grupo_original_compartilhado_nao_e_alterado(self):
        criar_banco(self.caminho)
        grupo = self.montar_grupo_db([])
        callback_original = grupo.commands["upgrade"].callback
        comandos_originais = dict(grupo.commands)
        app = self.novo_app(grupo, AcessoSqlite3(self.caminho))
        self.assertIsNot(app.cli.commands["db"], grupo)
        self.assertTrue(app.cli.commands["db"]._helpdesk_protegido)
        self.assertFalse(hasattr(grupo, "_helpdesk_protegido"))
        self.assertIs(grupo.commands["upgrade"].callback, callback_original)
        self.assertEqual(grupo.commands, comandos_originais)

    def test_dois_apps_com_o_mesmo_grupo_tem_travas_independentes(self):
        criar_banco(self.caminho)
        registro = []
        grupo = self.montar_grupo_db(registro)  # um único objeto, como o do Flask-Migrate
        travado = self.novo_app(grupo, AcessoSqlite3(self.caminho), create_all_executado=True)
        livre = self.novo_app(grupo, AcessoSqlite3(self.caminho), create_all_executado=False)
        self.assertEqual(self.invocar(travado, "db", "upgrade").exit_code, 1)
        self.assertEqual(self.invocar(livre, "db", "upgrade").exit_code, 0)
        self.assertEqual(registro, [("upgrade", True)])

    def test_protecao_e_idempotente(self):
        criar_banco(self.caminho)
        app = self.novo_app(self.montar_grupo_db([]), AcessoSqlite3(self.caminho))
        self.assertFalse(proteger_comandos_db(app, AcessoSqlite3(self.caminho), False))

    def test_sem_grupo_db_nao_faz_nada(self):
        app = Flask("sem_db")
        self.assertFalse(proteger_comandos_db(app, AcessoSqlite3(self.caminho), False))

    def test_funciona_sem_depender_de_sys_argv(self):
        """Invocação dentro do mesmo processo (sys.argv é o deste teste, não 'flask db')."""
        import sys

        self.assertNotIn("db", sys.argv[1:2])
        criar_banco(self.caminho)
        registro = []
        app = self.novo_app(self.montar_grupo_db(registro), AcessoSqlite3(self.caminho))
        self.assertEqual(self.invocar(app, "db", "upgrade").exit_code, 0)
        self.assertEqual(registro, [("upgrade", True)])


if __name__ == "__main__":
    unittest.main()
