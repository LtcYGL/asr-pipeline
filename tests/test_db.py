"""db 层：事务可嵌套（merge_speakers 现在把 diar/chunks/sentences 放同一个事务里）。"""
import sqlite3

from app import db


def _conn():
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE t (v INTEGER)")
    return c


def test_tx_nested_reuses_outer():
    c = _conn()
    with db.tx(c):
        c.execute("INSERT INTO t VALUES (1)")
        with db.tx(c):
            c.execute("INSERT INTO t VALUES (2)")
    assert [r[0] for r in c.execute("SELECT v FROM t ORDER BY v")] == [1, 2]


def test_tx_rolls_back_outer():
    c = _conn()
    try:
        with db.tx(c):
            c.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
