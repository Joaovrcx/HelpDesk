"""Comportamento do SQLite ao recriar tabelas (Etapa 5).

Justifica a regra de app/migracoes.py: nos comandos "flask db" as chaves
estrangeiras ficam desligadas. Usa só o módulo sqlite3, em memória, com uma
versão reduzida do esquema do HelpDesk (mesmas chaves e o mesmo ON DELETE CASCADE).

A recriação imita a sequência do batch_alter_table do Alembic no SQLite:
cria "_alembic_tmp_<tabela>", copia as linhas, apaga a tabela antiga e
renomeia a nova.
"""

import sqlite3
import unittest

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


def banco_em_memoria(chaves_estrangeiras):
    """Banco com 2 usuários, 1 chamado e 2 eventos de histórico."""
    con = sqlite3.connect(":memory:", isolation_level=None)  # sem BEGIN implícito
    estado = "ON" if chaves_estrangeiras else "OFF"
    con.execute(f"PRAGMA foreign_keys={estado}")
    con.executescript(ESQUEMA)
    con.execute("INSERT INTO usuarios VALUES (1, 'Ana'), (2, 'Tec')")
    con.execute("INSERT INTO chamados VALUES (1, 'Impressora', 1)")
    con.execute("INSERT INTO historico_chamados VALUES (1, 1, 1, 'abertura'), (2, 1, 2, 'assumido')")
    return con


def recriar_tabela(con, tabela):
    """Mesma sequência do batch_alter_table(recreate='always') do Alembic."""
    ddl = con.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (tabela,)
    ).fetchone()[0]
    temporaria = f"_alembic_tmp_{tabela}"
    con.execute(ddl.replace(f"CREATE TABLE {tabela}", f"CREATE TABLE {temporaria}", 1))
    con.execute(f"INSERT INTO {temporaria} SELECT * FROM {tabela}")
    con.execute(f"DROP TABLE {tabela}")
    con.execute(f"ALTER TABLE {temporaria} RENAME TO {tabela}")


def contagens(con):
    return {
        tabela: con.execute(f"SELECT COUNT(*) FROM {tabela}").fetchone()[0]
        for tabela in ("usuarios", "chamados", "historico_chamados")
    }


class TestRecriacaoDeTabelasNoSQLite(unittest.TestCase):
    ANTES = {"usuarios": 2, "chamados": 1, "historico_chamados": 2}

    def test_com_chaves_ligadas_recriar_chamados_apaga_o_historico(self):
        """O risco que o listener de extensions.py evita nos comandos flask db."""
        con = banco_em_memoria(chaves_estrangeiras=True)
        self.addCleanup(con.close)
        self.assertEqual(contagens(con), self.ANTES)

        recriar_tabela(con, "chamados")

        depois = contagens(con)
        self.assertEqual(depois["chamados"], 1)
        self.assertEqual(depois["historico_chamados"], 0)  # perdido por ON DELETE CASCADE
        # E o foreign_key_check NÃO acusa a perda: é preciso comparar contagens.
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_com_chaves_ligadas_recriar_usuarios_falha_sem_perder_dados(self):
        con = banco_em_memoria(chaves_estrangeiras=True)
        self.addCleanup(con.close)
        with self.assertRaises(sqlite3.IntegrityError):
            recriar_tabela(con, "usuarios")
        self.assertEqual(contagens(con), self.ANTES)

    def test_com_chaves_desligadas_recriar_tabelas_preserva_tudo(self):
        con = banco_em_memoria(chaves_estrangeiras=False)
        self.addCleanup(con.close)

        recriar_tabela(con, "chamados")
        recriar_tabela(con, "usuarios")

        self.assertEqual(contagens(con), self.ANTES)
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        regras = {
            (r[2], r[3]): r[6] for r in con.execute("PRAGMA foreign_key_list(historico_chamados)")
        }
        self.assertEqual(regras[("chamados", "chamado_id")], "CASCADE")

    def test_pragma_dentro_de_transacao_e_ignorado(self):
        """Por isso o listener define o PRAGMA ao abrir a conexão, não durante a migração."""
        con = banco_em_memoria(chaves_estrangeiras=True)
        self.addCleanup(con.close)
        con.execute("BEGIN")
        con.execute("PRAGMA foreign_keys=OFF")
        self.assertEqual(con.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        con.execute("ROLLBACK")
        con.execute("PRAGMA foreign_keys=OFF")
        self.assertEqual(con.execute("PRAGMA foreign_keys").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
