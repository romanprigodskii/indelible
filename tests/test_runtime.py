"""Host adapters preserve an existing learner record and surrounding instructions."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

try:
    from helpers import REPO_DIR, SKILL_DIR, make_ws, run
except ImportError:
    from tests.helpers import REPO_DIR, SKILL_DIR, make_ws, run

from lib import cmd_setup


class AgentInstructions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="indelible-runtime-")
        self.addCleanup(self.tmp.cleanup)
        self.root = make_ws(Path(self.tmp.name), "A")

    def snapshot_records(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file() and p.suffix in (".json", ".jsonl")}

    def test_new_workspace_and_subject_route_to_one_shared_record(self):
        for folder in (self.root, self.root / "ielts"):
            text = (folder / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("CLAUDE.md", text)
            self.assertIn("brief", text)
            self.assertIn("key open", text)
            self.assertEqual(text.count(cmd_setup.AGENT_BEGIN), 1)
            self.assertEqual(text.count(cmd_setup.AGENT_END), 1)

    def test_backfill_preserves_notes_and_records_and_is_idempotent(self):
        for folder in (self.root, self.root / "ielts"):
            (folder / "AGENTS.md").unlink()
        original = "# Existing instructions\n\nKeep my local conventions.\n"
        (self.root / "AGENTS.md").write_text(original, encoding="utf-8")
        notes = (self.root / "ielts" / "CLAUDE.md").read_bytes()
        before = self.snapshot_records()
        result = run(["instructions"], ws=self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.root / "AGENTS.md").read_text(encoding="utf-8").startswith(original))
        self.assertEqual((self.root / "AGENTS.md.bak").read_text(encoding="utf-8"), original)
        self.assertTrue((self.root / "ielts" / "AGENTS.md").exists())
        self.assertEqual((self.root / "ielts" / "CLAUDE.md").read_bytes(), notes)
        self.assertEqual(self.snapshot_records(), before)
        paths = [self.root / "AGENTS.md", self.root / "ielts" / "AGENTS.md"]
        stamps = [p.stat().st_mtime_ns for p in paths]
        result = run(["instructions"], ws=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already current", result.stdout)
        self.assertEqual([p.stat().st_mtime_ns for p in paths], stamps)

    def test_refresh_replaces_only_managed_block(self):
        path = self.root / "ielts" / "AGENTS.md"
        old = ("# Before\n" + cmd_setup.AGENT_BEGIN + "\nOld adapter\n" +
               cmd_setup.AGENT_END + "\n# After\nKeep this exactly.\n")
        path.write_text(old, encoding="utf-8")
        result = run(["instructions"], ws=self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        new = path.read_text(encoding="utf-8")
        self.assertTrue(new.startswith("# Before\n"))
        self.assertTrue(new.endswith("\n# After\nKeep this exactly.\n"))
        self.assertNotIn("Old adapter", new)
        self.assertEqual(path.with_suffix(".md.bak").read_text(encoding="utf-8"), old)

    def test_invalid_markers_refuse_all_changes(self):
        root_agent = self.root / "AGENTS.md"
        subject_agent = self.root / "ielts" / "AGENTS.md"
        bad_blocks = [cmd_setup.AGENT_BEGIN, cmd_setup.AGENT_END,
                      cmd_setup.AGENT_END + cmd_setup.AGENT_BEGIN,
                      cmd_setup.AGENT_BEGIN + cmd_setup.AGENT_END + cmd_setup.AGENT_END]
        for bad in bad_blocks:
            with self.subTest(bad=bad):
                root_agent.write_text("# Keep this\n", encoding="utf-8")
                subject_agent.write_text(bad, encoding="utf-8")
                result = run(["instructions"], ws=self.root)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("markers", result.stdout)
                self.assertEqual(root_agent.read_text(encoding="utf-8"), "# Keep this\n")
                self.assertEqual(subject_agent.read_text(encoding="utf-8"), bad)

    def test_init_with_broken_adapter_creates_no_learning_data(self):
        target = Path(self.tmp.name) / "broken"
        target.mkdir()
        (target / "AGENTS.md").write_text(cmd_setup.AGENT_BEGIN, encoding="utf-8")
        result = run(["init", target])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((target / "indelible.json").exists())

    def test_legacy_and_shadow_are_skipped_but_paused_is_supported(self):
        for state in ("legacy", "shadow", "paused"):
            result = run(["subject", "add", state, "--title", state.title(),
                          "--profile", "course", "--state", state], ws=self.root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (self.root / "paused" / "AGENTS.md").unlink()
        result = run(["instructions"], ws=self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.root / "paused" / "AGENTS.md").exists())
        for state in ("legacy", "shadow"):
            self.assertFalse((self.root / state / "AGENTS.md").exists())

    def test_brief_reads_canonical_notes_on_every_host(self):
        path = self.root / "ielts" / "CLAUDE.md"
        text = path.read_text(encoding="utf-8").replace("## Learner notes\n", "## Learner notes\n\nPrefer short reading passages.\n")
        path.write_text(text, encoding="utf-8")
        result = run(["brief", "ielts"], ws=self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Prefer short reading passages.", result.stdout)
        self.assertNotIn("Prefer short reading passages.", (path.parent / "AGENTS.md").read_text(encoding="utf-8"))


class Packaging(unittest.TestCase):
    def test_portable_and_claude_manifests_identify_the_same_plugin(self):
        portable = json.loads((REPO_DIR / "plugin.json").read_text(encoding="utf-8"))
        claude = json.loads((REPO_DIR / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        for key in ("name", "version", "author", "homepage", "repository", "license"):
            self.assertEqual(portable[key], claude[key], key)
        self.assertTrue(portable["$schema"].endswith("plugin.schema.json"))
        marketplace = json.loads((REPO_DIR / ".agents" / "plugins" / "marketplace.json").read_text(encoding="utf-8"))
        entry = marketplace["plugins"][0]
        self.assertEqual(entry["name"], portable["name"])
        self.assertEqual((REPO_DIR / entry["source"]["path"]).resolve(), REPO_DIR)
        self.assertTrue((SKILL_DIR / "agents" / "openai.yaml").is_file())

    def test_privacy_allowlist_is_limited_to_public_identity_fields(self):
        spec = importlib.util.spec_from_file_location("privacy_grep", REPO_DIR / "dev" / "privacy_grep.py")
        privacy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(privacy)
        handle = "synthetic-author"
        lines = ['  "author": {"name": "%s"},' % handle,
                 '  "description": "%s"' % handle]
        masked = privacy.allowlist_mask("plugin.json", lines, handle)
        self.assertNotIn(handle, masked[0])
        self.assertIn(handle, masked[1])
        self.assertEqual(privacy.allowlist_mask("notes/plugin.json", lines, handle), lines)
        command = "codex plugin marketplace add synthetic-author/indelible"
        self.assertNotIn(handle, privacy.allowlist_mask("README.md", [command], handle)[0])
        self.assertIn(handle, privacy.allowlist_mask("README.md", [command + " extra"], handle)[0])


if __name__ == "__main__":
    unittest.main()
