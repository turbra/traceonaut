"""Exercise the three watch loops with real protected input and output files."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import render_codex_beta_dashboard as work
import render_codex_sessions_dashboard as sessions
import render_observability_dashboard as cwo
from test_codex_beta_renderer import snapshot


class DashboardWatchTests(unittest.TestCase):
    def test_warm_loops_recheck_content_and_output(self):
        for module, template in ((work, "codex-work-overview-beta"),
                                 (sessions, "codex-all-sessions"), (cwo, "cwo-overview")):
            with self.subTest(template=template), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source, output = root / "source", root / "output"
                data = snapshot()
                source.write_text(json.dumps(data))
                source.chmod(0o600)
                draft = root / "template"
                draft.write_bytes((ROOT / "examples/observability" / (template + ".json")).read_bytes())
                args = ["--template", str(draft), "--output", str(output), "--watch-seconds", "2",
                        "--session-snapshot-file" if module is cwo else "--snapshot-file", str(source)]
                publications = []

                def wait(seconds):
                    self.assertEqual(seconds, 2)
                    publications.append((output.stat().st_ino, output.read_bytes()))
                    cycle = len(publications)
                    if cycle == 1:
                        return False
                    if cycle == 2:
                        data["sessions"].reverse()
                        data["scan_timestamp_seconds"] = 42
                        source.write_text(json.dumps(data))
                    if cycle == 3:
                        modified = source.stat().st_mtime_ns
                        source.write_bytes(source.read_bytes().replace(b"Build dashboard", b"Check dashboard"))
                        os.utime(source, ns=(modified, modified))
                    if cycle == 4:
                        output.unlink()
                    if cycle == 5:
                        draft.write_text(json.dumps({**json.loads(draft.read_bytes()), "title": "Updated"}))
                    if cycle == 6:
                        source.chmod(0o644)
                    return cycle >= 7

                with patch.object(module.threading, "Event") as stop, patch.object(module.signal, "signal"), \
                        patch.object(module, "render_dashboard", wraps=module.render_dashboard) as render, \
                        patch.object(sessions, "_decode_snapshot", wraps=sessions._decode_snapshot) as decode, \
                        patch("builtins.print"):
                    stop.return_value.wait.side_effect = wait
                    self.assertEqual(module.main(args), 1)
                self.assertEqual(len(publications), 6)
                self.assertEqual(decode.call_count, 3)
                self.assertEqual(render.call_count, 3 if module is work else 4)
                self.assertEqual(publications[:3], [publications[0]] * 3)
                self.assertIn(b"Check dashboard", publications[3][1])
                self.assertEqual(publications[4][1], publications[3][1])
                self.assertEqual(json.loads(publications[5][1])["title"], "Updated")
                self.assertEqual(output.read_bytes(), publications[-1][1])

    def test_history_scope_registry_mode_and_malformed_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, output = Path(tmp) / "snapshot", Path(tmp) / "out"
            cache = sessions._WatchCache(include_command_history=True)
            data = snapshot()
            history = data["command_history"] = {"enabled": True, "scope": "all", "rows": []}
            template = json.loads((ROOT / "examples/observability/cwo-overview.json").read_text())
            registry = {"version": 1, "projects": {}, "dispatches": {}}
            calls = []

            def poll(uid="source"):
                path.write_text(json.dumps(data))
                path.chmod(0o600)
                observed = cache.load(path)

                def render():
                    calls.append(uid)
                    return cwo.render_dashboard(template, registry, datasource_uid=uid, session_snapshot=observed)

                return cache.publish(output, (template, registry, uid), render, cwo.write_dashboard,
                                     output_mode=cwo._output_mode)

            self.assertTrue(poll())
            self.assertEqual(output.stat().st_mode & 0o777, 0o640)
            history["rows"].append({"id": "a" * 64, "summary": "git status"})
            self.assertFalse(poll())
            self.assertEqual(len(calls), 1)
            output.chmod(0o644)
            self.assertTrue(poll())
            self.assertEqual(output.stat().st_mode & 0o777, 0o640)
            history["scope"] = "cwo"
            self.assertTrue(poll())
            registry["projects"]["p"] = {"name": "Project"}
            poll()
            self.assertEqual(len(calls), 4)
            self.assertTrue(poll("different"))
            history["rows"].append(history["rows"][0])
            with self.assertRaises(ValueError):
                poll("different")
            history["enabled"] = False
            self.assertTrue(poll())
            self.assertEqual(output.stat().st_mode & 0o777, 0o644)
