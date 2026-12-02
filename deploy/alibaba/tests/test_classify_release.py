#!/usr/bin/env python3
"""Unit tests for PRODUCT/PLATFORM release classification."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from classify_release import (  # noqa: E402
    TREASURY_PRODUCT_PATHS,
    classify_files,
    classify_path,
    Bucket,
)


class TestClassifyPath(unittest.TestCase):
    def test_product_backend_src(self):
        self.assertEqual(classify_path("apps/backend/src/treasury_semantics.py"), Bucket.PRODUCT)

    def test_product_frontend(self):
        self.assertEqual(classify_path("apps/frontend/app/treasury/page.tsx"), Bucket.PRODUCT)

    def test_indexer_rejected_for_product_bucket(self):
        self.assertEqual(classify_path("apps/indexer/src/main.py"), Bucket.PLATFORM)

    def test_migration_platform(self):
        self.assertEqual(
            classify_path("apps/backend/migrations/versions/i9j0k1l2m3n4_historical_island_blocks.py"),
            Bucket.PLATFORM,
        )

    def test_shared_requirements_platform(self):
        self.assertEqual(classify_path("apps/backend/requirements.txt"), Bucket.PLATFORM)
        self.assertEqual(classify_path("apps/indexer/requirements.txt"), Bucket.PLATFORM)

    def test_deploy_infra_platform(self):
        self.assertEqual(classify_path("deploy/alibaba/remote-deploy.sh"), Bucket.PLATFORM)
        self.assertEqual(classify_path(".github/workflows/deploy-alibaba-sas.yml"), Bucket.PLATFORM)

    def test_unknown_fail_closed(self):
        self.assertEqual(classify_path("mystery/tool.sh"), Bucket.UNKNOWN)
        self.assertEqual(classify_path("apps/unknown_service/main.py"), Bucket.UNKNOWN)


class TestClassifyFiles(unittest.TestCase):
    def test_product_only_auto(self):
        r = classify_files(
            [
                "apps/backend/src/treasury_semantics.py",
                "apps/frontend/app/treasury/page.tsx",
                "apps/landing/components/faq.tsx",
            ],
            requested_mode="auto",
        )
        self.assertEqual(r.mode, "product")
        self.assertTrue(r.ok_for_requested)
        self.assertIn("polkaudit-backend", r.services)
        self.assertIn("polkaudit-frontend", r.services)
        self.assertTrue(r.landing_requires_vercel)

    def test_indexer_change_is_platform_auto(self):
        r = classify_files(["apps/indexer/src/scanner.py"], requested_mode="auto")
        self.assertEqual(r.mode, "platform")
        self.assertTrue(r.ok_for_requested)

    def test_product_request_rejects_indexer_fail_closed(self):
        r = classify_files(
            ["apps/backend/src/schemas/treasury.py", "apps/indexer/src/main.py"],
            requested_mode="product",
        )
        self.assertEqual(r.mode, "reject")
        self.assertFalse(r.ok_for_requested)
        self.assertIn("product_request_rejected_fail_closed", r.reasons)

    def test_product_request_rejects_migration(self):
        r = classify_files(
            ["apps/backend/migrations/versions/i9j0k1l2m3n4_historical_island_blocks.py"],
            requested_mode="product",
        )
        self.assertEqual(r.mode, "reject")
        self.assertFalse(r.ok_for_requested)

    def test_product_request_rejects_shared_deps(self):
        r = classify_files(["apps/backend/requirements.txt"], requested_mode="product")
        self.assertEqual(r.mode, "reject")

    def test_unknown_files_fail_closed(self):
        r = classify_files(["foo/bar.baz"], requested_mode="auto")
        self.assertEqual(r.mode, "reject")
        self.assertFalse(r.ok_for_requested)

    def test_product_never_silently_becomes_platform(self):
        r = classify_files(
            ["apps/backend/requirements.txt", "apps/frontend/app/page.tsx"],
            requested_mode="product",
        )
        self.assertNotEqual(r.mode, "platform")
        self.assertEqual(r.mode, "reject")

    def test_treasury_remediation_eligible(self):
        files = sorted(TREASURY_PRODUCT_PATHS)
        r = classify_files(files, requested_mode="product")
        self.assertEqual(r.mode, "product")
        self.assertTrue(r.ok_for_requested)

    def test_docs_only_product(self):
        r = classify_files(["docs/analysis/PRODUCT-ACCURACY-RELEASE-ISOLATION-BLOCK.md"])
        self.assertEqual(r.mode, "product")
        self.assertEqual(r.services, [])


class TestCli(unittest.TestCase):
    def test_cli_json_and_exit_codes(self):
        script = ROOT / "classify_release.py"
        with tempfile.TemporaryDirectory() as td:
            files = Path(td) / "files.txt"
            out = Path(td) / "out.json"
            files.write_text("apps/frontend/app/page.tsx\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--files-from",
                    str(files),
                    "--requested-mode",
                    "product",
                    "--json-out",
                    str(out),
                    "--require-mode",
                    "product",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["mode"], "product")

            files.write_text("apps/indexer/src/main.py\n", encoding="utf-8")
            proc2 = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--files-from",
                    str(files),
                    "--requested-mode",
                    "product",
                    "--json-out",
                    str(out),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc2.returncode, 1)


if __name__ == "__main__":
    unittest.main()
