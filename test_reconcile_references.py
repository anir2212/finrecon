"""Repeated references must produce one traceable figure, not abort the run."""
import csv
import tempfile
import unittest
from pathlib import Path

from gen.synthetic import HEADERS, generate
from reconcile_engine import reconcile
from warehouse import connect, ingest, trace


class RepeatedReferenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name) / "generated"
        generate(self.data, seed=7, count=60)
        self.db_path = Path(folder.name) / "w.duckdb"

    def _append_copies(self, feed, edits):
        path = self.data / f"{feed}.csv"
        with path.open(newline="", encoding="utf-8") as file:
            rows = list(csv.DictReader(file))
        rows += [{**rows[0], **edit} for edit in edits]
        with path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=HEADERS[feed])
            writer.writeheader()
            writer.writerows(rows)
        return rows[0]["reference"]

    def _reconcile(self):
        db = connect(self.db_path)
        self.addCleanup(db.close)
        ingest(db, self.data)
        return db, reconcile(db)

    def test_two_bank_only_rows_with_one_reference(self):
        self._append_copies("bank", [{"id": "B-X1", "reference": "ORPHAN-1"},
                                     {"id": "B-X2", "reference": "ORPHAN-1"}])
        db, results = self._reconcile()
        [item] = [row for row in results if row["reference"] == "ORPHAN-1"]
        self.assertEqual(item["status"], "missing_in_ledger")
        self.assertEqual(item["bank_ids"], ["B-X1", "B-X2"])
        self.assertEqual(len(trace(db, item["figure_id"])), 2)

    def test_reference_on_two_ledger_rows_is_unexplained(self):
        reference = self._append_copies("ledger", [{"id": "L-X1"}])
        db, results = self._reconcile()
        [item] = [row for row in results if row["reference"] == reference]
        self.assertEqual(item["status"], "unexplained")
        self.assertEqual(len(item["ledger_ids"]), 2)
        self.assertEqual(len(trace(db, item["figure_id"])),
                         len(item["ledger_ids"]) + len(item["bank_ids"]))


if __name__ == "__main__":
    unittest.main()
