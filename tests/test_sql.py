import unittest

from packages.adapters.sql import UnknownStatement, normalize, read_query


class ReadQueryTests(unittest.TestCase):
    def classify(self, statement: str, *, nested: bool = False) -> str | None:
        return read_query(normalize(statement), nested=nested)

    def test_reads(self):
        for statement in (
            "SELECT a FROM t WHERE id = $1", "(SELECT 1) UNION (SELECT 2)", "WITH x AS (SELECT 1) SELECT * FROM x",
            "TABLE t", "VALUES (1)", "/* tag */ select 1", "COPY t (a, b) TO STDOUT", "COPY t TO STDOUT",
        ):
            with self.subTest(statement=statement):
                self.assertIsNotNone(self.classify(statement))

    def test_statements_that_do_not_read(self):
        for statement in (
            "BEGIN", "COMMIT", 'SAVEPOINT "_pg3_1"', "SHOW transaction isolation level", "FETCH FORWARD 5 FROM cur",
            "INSERT INTO t VALUES ($1)", "COPY t (a) FROM STDIN", "DO $$ BEGIN END $$", "CREATE TABLE t (a int)",
            "DROP TABLE t", "TRUNCATE t", "-- nothing",
        ):
            with self.subTest(statement=statement):
                self.assertIsNone(self.classify(statement))

    def test_unknown_statements_are_refused(self):
        for statement in ("EXPLAIN SELECT 1", "CREATE TABLE a AS SELECT 1", "EXECUTE plan", "VACUUM t", "REFRESH x"):
            with self.subTest(statement=statement), self.assertRaises(UnknownStatement):
                self.classify(statement)

    def test_cursors_are_identified_by_their_query(self):
        first, second = (
            self.classify(f'DECLARE "c_{name}" CURSOR FOR SELECT a FROM t WHERE id < $1') for name in ("1a", "2b")
        )
        self.assertEqual((first, second), ("select a from t where id < ?",) * 2)

    def test_a_copied_query_counts_once(self):
        statement = "COPY (SELECT a FROM t) TO STDOUT"
        self.assertIsNone(self.classify(statement))
        self.assertIsNotNone(self.classify(statement, nested=True))

    def test_only_a_nested_foreign_key_check_belongs_to_its_write(self):
        check = 'SELECT $2 FROM ONLY "public"."o" x WHERE "id" OPERATOR(pg_catalog.=) $1 FOR KEY SHARE OF x'
        self.assertIsNone(self.classify(check, nested=True))
        self.assertIsNotNone(self.classify(check))


if __name__ == "__main__":
    unittest.main()
