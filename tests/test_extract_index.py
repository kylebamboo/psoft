import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pcembed import extract, index


def ae_sql(sqlid, text, effdt="1900-01-01", dbtype=" ", text_dbtype=" ", seq=0):
    return dict(AE_APPLID="APP", AE_SECTION="MAIN", AE_STEP="S1", AE_STMT_TYPE="S", MARKET="GBL",
                DBTYPE=dbtype, EFFDT=effdt, SQLID=sqlid, TEXT_MARKET="GBL", TEXT_DBTYPE=text_dbtype,
                TEXT_EFFDT="1900-01-01", SEQNUM=seq, SQLTEXT=text)


def ae_pcode(text, effdt="1900-01-01", dbtype="default"):
    values = ("APP", "MAIN", "GBL", dbtype, effdt, "S1", "OnExecute")
    row = {f"OBJECTID{i}": v for i, v in enumerate((66, 77, 39, 20, 21, 78, 12), 1)}
    row.update({f"OBJECTVALUE{i}": v for i, v in enumerate(values, 1)}, PROGSEQ=0, PCTEXT=text)
    return row


class Extract(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp())

    def sql(self, *rows):
        extract.extract_sql(list(rows), self.out)
        return (self.out / "appengine/APP/MAIN/S1/SQL.sql").read_text()

    def test_variants_are_never_spliced(self):
        self.assertIn(self.sql(ae_sql("A", "UPDATE PS_A"), ae_sql("B", "UPDATE PS_B")),
                      ("UPDATE PS_A", "UPDATE PS_B"))

    def test_other_database_statement_is_ignored(self):
        self.assertEqual(self.sql(ae_sql("A", "ok"), ae_sql("B", "db2", "2020-01-01", dbtype="1")), "ok")

    def test_future_rows_are_ignored_and_oracle_beats_generic(self):
        self.assertEqual(self.sql(ae_sql("A", "now"), ae_sql("B", "later", "2999-01-01")), "now")
        self.assertEqual(self.sql(ae_sql("A", "generic", "2000-01-01"), ae_sql("B", "oracle", dbtype="2")), "oracle")

    def test_app_engine_peoplecode_picks_the_current_variant(self):
        extract.extract([ae_pcode("new", "2020-01-01"), ae_pcode("old"), ae_pcode("future", "2999-01-01")], self.out)
        self.assertEqual((self.out / "appengine/APP/MAIN/S1/OnExecute.pcode").read_text(), "new")

    def test_removed_programs_are_deleted_but_other_files_stay(self):
        mine = self.out / "notes.pcode"
        mine.write_text("keep")
        keep, gone = ae_pcode("a"), ae_pcode("b")
        gone["OBJECTVALUE6"] = "S2"
        extract.sync(self.out, "pcode", extract.extract([keep, gone], self.out))
        extract.sync(self.out, "pcode", extract.extract([keep], self.out))
        self.assertFalse((self.out / "appengine/APP/MAIN/S2/OnExecute.pcode").exists())
        self.assertTrue((self.out / "appengine/APP/MAIN/S1/OnExecute.pcode").exists())
        self.assertTrue(mine.exists())
        extract.sync(self.out, "pcode", [])  # an empty export must not wipe everything
        self.assertTrue((self.out / "appengine/APP/MAIN/S1/OnExecute.pcode").exists())

    def test_csv_field_limit_fits_windows(self):
        with mock.patch("csv.field_size_limit") as limit:
            path = self.out / "r.csv"
            path.write_text("a\n1\n")
            list(extract.csv_rows(path))
        self.assertLess(limit.call_args[0][0], 2**31)


class Index(unittest.TestCase):
    def test_server_log_directory_is_created(self):
        log_dir = Path(tempfile.mkdtemp()) / "missing"
        with mock.patch.object(index, "_healthy", side_effect=[False, True]), \
                mock.patch("subprocess.Popen") as popen, mock.patch("atexit.register"):
            popen.return_value.poll.return_value = None
            index.ensure_server(log_dir)
        self.assertTrue((log_dir / "llama-embed.log").exists())

    def test_keyword_search_needs_no_server(self):
        con = index.connect(Path(tempfile.mkdtemp()) / "t.db")
        con.execute("INSERT INTO chunks(id, model, vec) VALUES(1, ?, ?)", (index.MODEL.name, bytes(4)))
        con.execute("INSERT INTO fts(rowid, text) VALUES(1, 'JOB EMPLID')")
        with mock.patch.object(index, "ensure_server", side_effect=AssertionError("started")):
            self.assertEqual(index.Searcher(con).rank("JOB.EMPLID", "keyword"), [1])


if __name__ == "__main__":
    unittest.main()
