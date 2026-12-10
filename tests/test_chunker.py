import unittest
from pathlib import Path

from pcembed.chunker import chunk_source, sql_references


def chunks(code, path="record/R/F/FieldChange.pcode"):
    found, errors = chunk_source(code, path)
    assert not errors, errors
    return found


def refs(code, path="record/R/F/FieldChange.pcode"):
    return chunks(code, path)[-1].refs


class FieldReferences(unittest.TestCase):
    def test_property_change_is_not_a_write(self):
        r = refs("JOB.LOCATION.Visible = False;\nJOB.DEPTID.Value = 1;\nJOB.ACTION = 2;")
        self.assertEqual(r["writes"], ["JOB.DEPTID", "JOB.ACTION"])
        self.assertEqual(r["property_writes"], ["JOB.LOCATION.Visible"])

    def test_compound_assignment(self):
        r = refs('JOB.COMPRATE.Value += 1;\nJOB.NOTE.Value |= "a -= b";')
        self.assertEqual(r["writes"], ["JOB.COMPRATE", "JOB.NOTE"])
        self.assertEqual(r["reads"], ["JOB.COMPRATE", "JOB.NOTE"])


class SqlReferences(unittest.TestCase):
    def test_update_set_and_for_update_of_are_not_tables(self):
        r = sql_references("MERGE INTO PS_T D USING PS_S S ON (1=1) WHEN MATCHED THEN UPDATE SET D.B=1")
        self.assertEqual(r["table_writes"], ["PS_T"])
        self.assertNotIn("table_writes", sql_references("SELECT A FROM PS_T FOR UPDATE OF A"))

    def test_comment_markers_inside_strings(self):
        r = sql_references("SELECT A FROM PS_FOO WHERE B <> '--' AND EXISTS (SELECT 'X' FROM PS_BAR)")
        self.assertEqual(r["tables"], ["PS_FOO", "PS_BAR"])
        self.assertEqual(sql_references("SELECT '/*', A FROM PS_FOO /* x */ , PS_BAR")["tables"], ["PS_FOO", "PS_BAR"])

    def test_delete_without_from_and_insert_select(self):
        self.assertEqual(sql_references("DELETE PS_FOO WHERE 1=1")["table_writes"], ["PS_FOO"])
        r = sql_references("%InsertSelect(DISTINCT, XX_STG, JOB J) FROM PS_JOB J")
        self.assertEqual(r["table_writes"], ["PS_XX_STG"])

    def test_concatenated_sql(self):
        r = refs('SQLExec("SELECT NAME " | "FROM PS_PERSONAL_DATA WHERE EMPLID = " | &id, &n);')
        self.assertEqual(r["tables"], ["PS_PERSONAL_DATA"])
        self.assertEqual(refs('&s = &s | "FROM PS_JOB J";')["tables"], ["PS_JOB"])

    def test_messages_are_not_sql(self):
        for text in ("Update from the payroll system failed", "Selected rows were removed from the grid",
                     "Delete from this list is not allowed", "Select a value from the list"):
            r = refs(f'Error "{text}";')
            self.assertNotIn("tables", r, text)
            self.assertNotIn("table_writes", r, text)


CLASS = """
class A
   method Init();
   method Save(&x As PKG:One);
   method Other(&x As PKG:Two);
private
   instance Record &rec;
   instance array of PKG:Item &list;
end-class;

method Init
   &rec = &row.GetRecord(Record.XX_HDR);
end-method;

method Save
   &rec.EMPLID.Value = "1";
   &rec.Insert();
   &list.Push(1);
   &x.Go();
end-method;

method Other
   &x.Go();
end-method;
"""


class Classes(unittest.TestCase):
    def setUp(self):
        self.units = {c.name: c.refs for c in chunks(CLASS, "apppackage/P/A.pcode")}

    def test_record_variable_shared_between_methods(self):
        self.assertEqual(self.units["Save"]["writes"], ["XX_HDR.EMPLID"])
        self.assertEqual(self.units["Save"]["table_writes"], ["PS_XX_HDR"])

    def test_only_application_classes_in_class_calls(self):
        self.assertEqual(self.units["Save"]["class_calls"], ["PKG:One.Go"])

    def test_parameters_are_scoped_to_their_method(self):
        self.assertEqual(self.units["Other"]["class_calls"], ["PKG:Two.Go"])


class Samples(unittest.TestCase):
    def test_every_sample_chunks_without_errors(self):
        root = Path(__file__).parent.parent / "samples"
        files = [f for f in root.rglob("*") if f.suffix in (".pcode", ".sql")]
        self.assertTrue(any(f.suffix == ".sql" for f in files))
        for f in files:
            with self.subTest(f.relative_to(root).as_posix()):
                found, errors = chunk_source(f.read_text(), f.relative_to(root).as_posix())
                self.assertTrue(found)
                self.assertEqual(errors, [])


class Layout(unittest.TestCase):
    def test_main_line_range_with_functions(self):
        code = ("Local string &a;\n\nFunction F()\n   Local string &s;\nEnd-Function;\n\n"
                "Local string &s;\n&s = \"x\";\n")
        main = [c for c in chunks(code) if c.kind == "main"][0]
        self.assertEqual((main.start_line, main.end_line), (1, 8))
        self.assertNotIn("Function", main.code)

    def test_very_long_concatenation_stays_searchable(self):
        found, _ = chunk_source("&s = " + " | ".join(['"a"'] * 5000) + ";", "record/R/F/E.pcode")
        self.assertTrue(found)


if __name__ == "__main__":
    unittest.main()
