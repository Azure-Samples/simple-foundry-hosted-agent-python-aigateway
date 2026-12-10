import hashlib
import importlib.util
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "normalize_public_lock", ROOT / "scripts/normalize-public-lock.py"
)
normalizer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(normalizer)


class PublicLockTests(unittest.TestCase):
    def artifact(self, data):
        return {
            "url": "https://packagefeed" "proxy.microsoft.io/package-1.0.tar.gz",
            "hash": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }

    def test_artifact_path_comes_from_verified_bytes(self):
        data = b"test-only package artifact"
        digest = hashlib.blake2b(data, digest_size=32).hexdigest()
        self.assertEqual(
            normalizer.canonical_url(self.artifact(data), io.BytesIO(data)),
            f"https://files.pythonhosted.org/packages/{digest[:2]}/{digest[2:4]}/{digest[4:]}/package-1.0.tar.gz",
        )

    def test_hash_and_size_mismatches_are_rejected(self):
        data = b"test-only package artifact"
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            normalizer.canonical_url(self.artifact(data), io.BytesIO(b"changed"))
        artifact = self.artifact(data)
        artifact["size"] += 1
        with self.assertRaisesRegex(ValueError, "size"):
            normalizer.canonical_url(artifact, io.BytesIO(data))

    def test_failed_download_preserves_lockfile(self):
        text = (
            'version = 1\n[[package]]\nname = "test-package"\nversion = "1.0"\n'
            'source = { registry = "https://packagefeed' 'proxy.microsoft.io/pypi/simple/" }\n'
            'sdist = { url = "https://packagefeed' 'proxy.microsoft.io/package-1.0.tar.gz", '
            'hash = "sha256:invalid", size = 1 }\n'
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "uv.lock"
            path.write_text(text)
            with patch.object(normalizer, "normalize_artifact", side_effect=ValueError("test failure")):
                with self.assertRaises(ValueError):
                    normalizer.normalize(path)
            self.assertEqual(path.read_text(), text)

    def test_normalization_rewrites_registry_and_artifact_together(self):
        data = b"test-only package artifact"
        artifact = self.artifact(data)
        registry = "https://packagefeed" "proxy.microsoft.io/pypi/simple/"
        text = (
            'version = 1\n[[package]]\nname = "test-package"\nversion = "1.0"\n'
            f'source = {{ registry = "{registry}" }}\n'
            f'sdist = {{ url = "{artifact["url"]}", hash = "{artifact["hash"]}", size = {artifact["size"]} }}\n'
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "uv.lock"
            path.write_text(text)
            with patch.object(normalizer.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(data)
                self.assertEqual(normalizer.normalize(path), 1)
            result = path.read_text()
            self.assertIn('registry = "https://pypi.org/simple"', result)
            self.assertIn(normalizer.canonical_url(artifact, io.BytesIO(data)), result)
            self.assertIn(artifact["hash"], result)
            self.assertNotIn(registry, result)

    def test_non_mirror_urls_are_rejected_without_fetching(self):
        artifact = self.artifact(b"data")
        artifact["url"] = "https://unrelated.invalid/package.tar.gz"
        with patch.object(normalizer.urllib.request, "build_opener") as opener:
            with self.assertRaisesRegex(ValueError, "Microsoft mirror"):
                normalizer.normalize_artifact(artifact)
            opener.assert_not_called()


class MaintenancePolicyTests(unittest.TestCase):
    def run_manifest_checks(self, root, temporary):
        source = (ROOT / "scripts/check-sample-hygiene.sh").read_text()
        code = source.split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
        return subprocess.run(
            [sys.executable, "-", str(root), str(temporary)],
            input=code,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_lock_url_guard_rejects_nonpublic_and_insecure_sources(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for url in (
                "http://pypi.org/simple",
                "file:///tmp/private.whl",
                "https://unrelated.invalid/package.whl",
            ):
                with self.subTest(url=url):
                    (root / "uv.lock").write_text(
                        f'[[package]]\nsource = {{ registry = "{url}" }}\n'
                    )
                    result = self.run_manifest_checks(root, root)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("non-public package source", result.stderr)

    def test_manifest_copy_excludes_active_developer_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "source"
            target = Path(temporary) / "check"
            root.mkdir()
            target.mkdir()
            (root / "uv.lock").write_text(
                '[[package]]\nsource = { registry = "https://pypi.org/simple" }\n'
            )
            for filename in ("azure.yaml", "Dockerfile", "pyproject.toml", "main.py"):
                shutil.copyfile(ROOT / filename, root / filename)
            (root / ".env").write_text("TEST_ONLY=preserve\n")
            (root / ".azure").mkdir()
            (root / ".azure/live-marker").write_text("preserve")
            result = self.run_manifest_checks(root, target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((target / "agent/.env").exists())
            self.assertFalse((target / "agent/.azure").exists())
            self.assertEqual((root / ".env").read_text(), "TEST_ONLY=preserve\n")
            self.assertEqual((root / ".azure/live-marker").read_text(), "preserve")

    def test_skill_and_agent_guidance_require_the_audit(self):
        skill = (ROOT / ".github/skills/sample-maintenance/SKILL.md").read_text()
        metadata = yaml.safe_load(skill.split("---", 2)[1])
        self.assertEqual(metadata["name"], "sample-maintenance")
        self.assertTrue(metadata["description"])
        for text in ((ROOT / "AGENTS.md").read_text(), skill):
            self.assertIn("bash scripts/check-sample-hygiene.sh --audit", text)
            self.assertIn(".azure/", text)
            self.assertIn(".env", text)
            self.assertNotIn("\u2014", text)
        self.assertTrue((ROOT / "scripts/check-sample-hygiene.sh").is_file())

    def test_pr_and_weekly_runs_enforce_the_audit(self):
        workflow = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
        triggers = workflow["on"]
        for trigger in ("pull_request", "push", "schedule", "workflow_dispatch"):
            self.assertIn(trigger, triggers)
        self.assertEqual(triggers["schedule"], [{"cron": "0 15 * * 1"}])
        checks = [
            step
            for step in workflow["jobs"]["test"]["steps"]
            if "bash scripts/check-sample-hygiene.sh --audit" in step.get("run", "")
        ]
        self.assertEqual(len(checks), 1)
        self.assertNotIn("continue-on-error", checks[0])
        self.assertNotIn("if", checks[0])

    def test_dependabot_groups_all_supported_ecosystems_weekly(self):
        config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
        self.assertEqual(config["version"], 2)
        updates = config["updates"]
        self.assertEqual(
            {update["package-ecosystem"] for update in updates},
            {"uv", "docker", "github-actions"},
        )
        for update in updates:
            self.assertEqual(update["directory"], "/")
            self.assertEqual(update["schedule"], {"interval": "weekly", "day": "monday"})
            self.assertTrue(any(group["patterns"] == ["*"] for group in update["groups"].values()))
