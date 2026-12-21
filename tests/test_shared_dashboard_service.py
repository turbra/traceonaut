"""End-to-end publication from one private snapshot with independent outputs."""
import configparser
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import render_dashboards as service
from build_release import build_release
from test_codex_beta_renderer import snapshot


class SharedDashboardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "sessions.json"
        self.config = self.root / "dashboards.json"
        self.options = {key: {"output": key + ".json"} for key in service.DASHBOARDS}
        self.data = snapshot()
        self.data["command_history"] = {"enabled": True, "scope": "all", "rows": []}
        self.save()
        self.output = self.root / "all-sessions.json"
        self.work = self.root / "work-overview.json"
        self.cwo = self.root / "cwo-overview.json"
        self.log = io.StringIO()
        for stream in (contextlib.redirect_stderr, contextlib.redirect_stdout):
            context = stream(self.log)
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)

    def save(self):
        self.source.write_text(json.dumps(self.data))
        self.source.chmod(0o600)

    def targets(self):
        self.config.write_text(json.dumps(self.options))
        return service.load_config(self.config, self.source, "default-prom", 2)

    def watch(self, targets, callbacks):
        clock = [0]
        stop = Mock()
        def tick(seconds):
            self.assertGreater(seconds, 0)
            clock[0] += seconds
            if not callbacks:
                return True
            callbacks.pop(0)()
            return False
        stop.wait.side_effect = tick
        with patch.object(service.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(service.run(targets, self.source, stop), 0)
        self.assertFalse(callbacks)

    def test_one_read_per_tick_same_size_rewrite_and_separate_intervals(self):
        self.options["all-sessions"]["watch_seconds"] = 4
        self.options["work-overview"]["datasource_uid"] = "work-prom"
        targets = self.targets()
        original = self.source.stat().st_mtime_ns

        def rename():
            self.data["sessions"][0]["title"] = "Check dashboard"
            old = self.source.stat().st_size
            self.save()
            self.assertEqual(self.source.stat().st_size, old)
            os.utime(self.source, ns=(original, original))

        def check_due():
            self.assertIn("Check dashboard", self.work.read_text())
            self.assertIn("Check dashboard", self.cwo.read_text())
            self.assertIn("Build dashboard", self.output.read_text())

        module = service.sessions
        with patch.object(module, "_read_snapshot_bytes", wraps=module._read_snapshot_bytes) as read, \
                patch.object(module, "_decode_snapshot", wraps=module._decode_snapshot) as decode:
            self.watch(targets, [rename, check_due, lambda: None])
        self.assertEqual(read.call_count, 4)
        self.assertEqual(decode.call_count, 2)
        self.assertIn("Check dashboard", self.output.read_text())
        for path in (self.output, self.work, self.cwo):
            self.assertIn("work-prom" if path == self.work else "default-prom", path.read_text())
            self.assertNotIn("${DS_PROMETHEUS}", path.read_text())

    def test_invalid_history_only_holds_cwo_and_recovers_mode_and_scope(self):
        def break_history():
            self.assertEqual(self.cwo.stat().st_mode & 0o777, 0o640)
            self.data["command_history"]["rows"] = [{"id": "bad"}]
            self.data["sessions"][0]["title"] = "New work"
            self.save()

        def restore():
            self.assertIn("New work", self.work.read_text())
            self.assertIn("New work", self.output.read_text())
            self.assertIn("Build dashboard", self.cwo.read_text())
            self.data["command_history"] = {"enabled": False}
            self.save()

        self.watch(self.targets(), [break_history, lambda: None, restore])
        self.assertEqual(self.log.getvalue().count("cwo-overview update failed"), 1)
        self.assertIn("New work", self.cwo.read_text())
        self.assertEqual(self.cwo.stat().st_mode & 0o777, 0o644)
        self.assertFalse({413, 414} & {p["id"] for p in json.loads(self.cwo.read_text())["panels"]})

    def test_private_metadata_and_template_changes_are_local(self):
        labels, registry, template = (self.root / name for name in ("aliases", "registry", "template"))
        self.options["work-overview"]["labels_file"] = labels.name
        self.options["cwo-overview"]["presentation_file"] = registry.name
        self.options["all-sessions"]["template"] = template.name
        draft = json.loads((service.TEMPLATES / "codex-all-sessions.json").read_text())
        template.write_text(json.dumps(draft))
        registry.write_text(json.dumps({"version": 1, "projects": {}, "dispatches": {}}))
        registry.chmod(0o600)
        labels.write_text(json.dumps({"version": 1, "sessions": {"parent": "Private alias"}}))
        labels.chmod(0o600)
        original = {}

        def change():
            self.assertIn("Private alias", self.work.read_text())
            self.assertNotIn("Private alias", self.output.read_text())
            self.assertNotIn("Private alias", self.cwo.read_text())
            original.update({p: p.stat().st_ino for p in (self.work, self.cwo)})
            registry.chmod(0o644)
            template.write_text(json.dumps({**draft, "title": "Updated inventory"}))
            labels.write_text("broken")

        def recover():
            self.assertEqual({p: p.stat().st_ino for p in original}, original)
            self.assertEqual(json.loads(self.output.read_text())["title"], "Updated inventory")
            registry.chmod(0o600)
            labels.write_text(json.dumps({"version": 1}))
            self.cwo.chmod(0o644)

        self.watch(self.targets(), [change, recover])
        self.assertIn("cwo-overview update failed", self.log.getvalue())
        self.assertIn("work-overview update failed", self.log.getvalue())
        self.assertIn("Build dashboard", self.work.read_text())
        self.assertEqual(self.cwo.stat().st_mode & 0o777, 0o640)

    def test_protected_shared_input_and_bad_single_output_recover(self):
        def revoke():
            self.source.chmod(0o644)
            self.work.unlink()

        def corrupt():
            self.assertFalse(self.work.exists())
            self.assertTrue(self.output.exists())
            self.source.write_text("{")
            self.source.chmod(0o600)

        def repair():
            self.assertFalse(self.work.exists())
            self.save()
            self.output.write_text('{"uid":"unrelated"}')

        self.watch(self.targets(), [revoke, corrupt, repair])
        self.assertTrue(self.work.exists())
        self.assertEqual(self.log.getvalue().count("Cannot read session snapshot"), 1)
        self.assertIn("available again", self.log.getvalue())
        self.assertIn("all-sessions update failed", self.log.getvalue())
        self.assertEqual(service.run(self.targets(), self.source), 1)
        self.assertEqual(self.output.read_text(), '{"uid":"unrelated"}')
        self.output.unlink()
        self.assertEqual(service.run(self.targets(), self.source), 0)

    def test_config_rejects_conflicting_paths_invalid_options_and_duplicate_keys(self):
        for change in [{"output": "sessions.json"}, {"output": "./dashboards.json"},
                       {"output": "sub/../work-overview.json"}, {"template": "cwo-overview.json"},
                       {"labels_file": "alias"}, {"watch_seconds": True}, {"watch_seconds": 61},
                       {"datasource_uid": None}, {"datasource_uid": "invalid uid"}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.options["all-sessions"] = {"output": "inventory", **change}
                self.targets()
        for value in ('{}', '{"unknown":{}}', '{"work-overview":{"output":"a","output":"b"}}'):
            self.config.write_text(value)
            with self.assertRaises(ValueError):
                service.load_config(self.config, self.source)
        self.assertFalse(self.work.exists())

    def test_only_selected_dashboard_runs_and_wrong_template_is_rejected(self):
        self.options = {"all-sessions": {"output": self.output.name}}
        self.data["cwo_shell_commands"] = []
        self.save()
        with patch.object(service.sessions, "_command_history", side_effect=AssertionError):
            self.assertEqual(service.run(self.targets(), self.source), 0)
        self.assertFalse(self.cwo.exists())
        self.assertFalse(self.work.exists())
        expected = self.output.read_bytes()
        self.options["all-sessions"]["template"] = str(service.TEMPLATES / "cwo-overview.json")
        self.assertEqual(service.run(self.targets(), self.source), 1)
        self.assertEqual(self.output.read_bytes(), expected)

    def test_invalid_template_keeps_last_good_file_and_other_outputs_current(self):
        template = self.root / "template"
        self.options["all-sessions"]["template"] = template.name
        original = (service.TEMPLATES / "codex-all-sessions.json").read_bytes()
        template.write_bytes(original)

        def break_template():
            template.write_text("{}")
            self.data["sessions"][0]["title"] = "Updated after error"
            self.save()

        def repair():
            self.assertIn("Updated after error", self.work.read_text())
            self.assertIn("Updated after error", self.cwo.read_text())
            self.assertIn("Build dashboard", self.output.read_text())
            template.write_bytes(original)

        self.watch(self.targets(), [break_template, repair])
        self.assertIn("Updated after error", self.output.read_text())
        with self.assertRaises(ValueError):
            service._read_file(Path(os.devnull))
        descriptors = Path("/proc/self/fd")
        if descriptors.exists():
            before = len(list(descriptors.iterdir()))
            for _ in range(3):
                with self.assertRaises(IsADirectoryError):
                    service._read_file(self.root)
            self.assertEqual(len(list(descriptors.iterdir())), before)

    def test_documented_service_from_the_isolated_bundle(self):
        release = build_release("dashboards", self.root / "releases")
        guide = (ROOT / "references/operations/automatic-name-updates.md").read_text()
        def example(name):
            pattern = r"<!-- shared-dashboard-" + name + r" -->\s*```\w+\n(.*?)\n```"
            return re.search(pattern, guide, re.S)[1]

        settings = example("config").replace("/var/lib/traceonaut-dashboards/codex", str(self.root))
        self.config.write_text(settings)
        service_text = (example("service").replace("/absolute/path/to/traceonaut", str(release))
                        .replace("%h/.local/share/traceonaut", str(self.root))
                        .replace("replace-with-existing-prometheus-uid", "perf"))
        unit = self.root / "traceonaut-dashboards.service"
        unit.write_text(service_text)
        if shutil.which("systemd-analyze"):
            subprocess.run(["systemd-analyze", "verify", "--man=no", unit], check=True, timeout=15)
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(service_text)
        cmd = shlex.split(parser["Service"]["ExecStart"])
        self.assertEqual(cmd[-2:], ["--watch-seconds", "2"])
        self.assertEqual(parser["Service"]["Restart"], "on-failure")
        process = subprocess.Popen(cmd, cwd=self.root, env={"PATH": os.environ["PATH"]},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(150):
                if all(p.is_file() for p in (self.work, self.output, self.cwo)) or process.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertIsNone(process.poll())
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=6)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(len(stdout.splitlines()), 3)
        for name, (template, uid) in service.DASHBOARDS.items():
            output = self.root / (name + ".json")
            self.assertEqual(json.loads(output.read_bytes())["uid"], uid)
            self.assertIn("Build dashboard", output.read_text())
            self.assertIn('"uid": "perf"', output.read_text())
            self.assertTrue((release / "examples/observability" / template).is_file())
        self.assertEqual(build_release("dashboards", self.root / "releases"), release)
