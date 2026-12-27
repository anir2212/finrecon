"""Command-line checks of pipeline.py against a published batch (core requirements only)."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pipeline
from batches import batch_paths, read_pointer, resolve_published

ROOT = Path(__file__).resolve().parent


def _cli(*arguments):
    return subprocess.run([sys.executable, str(ROOT / "pipeline.py"), *map(str, arguments)],
                          cwd=ROOT, capture_output=True, text=True, timeout=120, check=False)


def _append_blank_line(path: Path) -> None:
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")


class PublishedBatchCliTests(unittest.TestCase):
    """Read-only commands share one published batch."""

    @classmethod
    def setUpClass(cls):
        cls._folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls._folder.name) / "batches"
        cls.batch = pipeline.run_batch(cls.root, keep=3)["batch_id"]

    @classmethod
    def tearDownClass(cls):
        cls._folder.cleanup()

    def test_published_prints_the_pointer_and_its_batch_paths(self):
        done = _cli("published", "--batch-root", self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["batch_id"], self.batch)
        self.assertEqual(Path(body["warehouse"]), resolve_published(self.root).warehouse)
        self.assertEqual(Path(body["data_dir"]).parent.name, self.batch)

    def test_trace_returns_the_ledger_and_bank_source_rows(self):
        done = _cli("trace", "--batch-root", self.root, "--figure-id", "REC-PAY-00001")
        self.assertEqual(done.returncode, 0, done.stderr)
        evidence = json.loads(done.stdout)
        self.assertEqual({(item["source_name"], item["source_row"]) for item in evidence},
                         {("ledger", 3), ("bank", 2)})

    def test_contract_finding_trace_returns_the_contract_span(self):
        done = _cli("trace", "--batch-root", self.root, "--figure-id", "DOC-CT-00010")
        self.assertEqual(done.returncode, 0, done.stderr)
        evidence = json.loads(done.stdout)
        self.assertRegex(evidence["contract"]["source_text"], r"^\d+\.\d{2}$")
        self.assertTrue(evidence["invoice_sources"])

    def test_unknown_figure_is_rejected_with_exit_code_one(self):
        done = _cli("trace", "--batch-root", self.root, "--figure-id", "REC-PAY-99999")
        self.assertEqual(done.returncode, 1)
        self.assertIn("trace rejected", done.stderr)
        self.assertEqual(done.stdout, "")

    def test_trace_without_figure_id_is_a_usage_error(self):
        done = _cli("trace", "--batch-root", self.root)
        self.assertEqual(done.returncode, 2)
        self.assertIn("--figure-id is required", done.stderr)

    def test_only_one_explicit_path_is_refused(self):
        warehouse = resolve_published(self.root).warehouse
        done = _cli("quality", "--batch-root", self.root, "--warehouse", warehouse)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("pass both --warehouse and --data-dir", done.stderr)

    def test_quality_recheck_passes_and_stamps_the_published_batch(self):
        with tempfile.TemporaryDirectory() as reports:
            done = _cli("quality", "--batch-root", self.root, "--reports", reports)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["status"], "pass")
            written = json.loads((Path(reports) / "quality_report.json").read_text())
            self.assertEqual(written["batch"]["batch_id"], self.batch)
            self.assertEqual(written["batch"]["status"], "recheck")

    def test_quality_with_explicit_paths_carries_no_batch_id(self):
        paths = resolve_published(self.root)
        with tempfile.TemporaryDirectory() as reports:
            done = _cli("quality", "--warehouse", paths.warehouse, "--data-dir", paths.data_dir,
                        "--reports", reports)
            self.assertEqual(done.returncode, 0, done.stderr)
            written = json.loads((Path(reports) / "quality_report.json").read_text())
            self.assertIsNone(written["batch"]["batch_id"])

    def test_export_summary_needs_out_and_leaves_source_tables_behind(self):
        done = _cli("export-summary", "--batch-root", self.root)
        self.assertEqual(done.returncode, 2)
        self.assertIn("--out is required", done.stderr)
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "summary"
            done = _cli("export-summary", "--batch-root", self.root, "--out", out)
            self.assertEqual(done.returncode, 0, done.stderr)
            body = json.loads(done.stdout)
            self.assertEqual(body["batch_id"], self.batch)
            self.assertTrue(body["excluded_tables"])
            self.assertFalse(set(body["tables"]) & set(body["excluded_tables"]))
            self.assertTrue((out / "snapshot_manifest.json").is_file())


class ChangedSourceCliTests(unittest.TestCase):
    def test_no_published_batch_exits_with_a_message(self):
        with tempfile.TemporaryDirectory() as folder:
            done = _cli("published", "--batch-root", folder)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("no published batch", done.stderr)

    def test_changed_source_file_fails_trace_and_quality(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "batches"
            pipeline.run_batch(root, keep=3)
            _append_blank_line(resolve_published(root).data_dir / "bank.csv")
            done = _cli("trace", "--batch-root", root, "--figure-id", "REC-PAY-00001")
            self.assertEqual(done.returncode, 1)
            self.assertIn("source file changed", done.stderr)
            done = _cli("quality", "--batch-root", root, "--reports", Path(folder) / "reports")
            self.assertEqual(done.returncode, 1)
            self.assertNotEqual(json.loads(done.stdout)["status"], "pass")


class PublishValidationTests(unittest.TestCase):
    """A feed that changes between ingestion and publish must not become visible."""

    def test_source_changed_after_ingest_blocks_publish_and_keeps_previous_batch(self):
        real_run = pipeline.run

        def run_then_edit(data_dir, *arguments, **keywords):
            report = real_run(data_dir, *arguments, **keywords)
            _append_blank_line(Path(data_dir) / "ledger.csv")
            return report

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first = pipeline.run_batch(root, keep=3)["batch_id"]
            with mock.patch.object(pipeline, "run", run_then_edit):
                with self.assertRaisesRegex(ValueError, "ledger: source changed"):
                    pipeline.run_batch(root, keep=3)
            self.assertEqual(read_pointer(root)["batch_id"], first)
            failed = [path for path in root.iterdir()
                      if path.is_dir() and path.name != first]
            self.assertEqual(len(failed), 1)
            manifest = batch_paths(root, failed[0].name).manifest
            status = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "failed")
            self.assertIn("source changed", status["error"])


if __name__ == "__main__":
    unittest.main()
