#!/usr/bin/env python3
"""Render readable work names into Grafana without changing metric labels."""

from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
import threading
from typing import Any, Iterator

from traceonaut.observability_presentation import safe_load_presentation_registry
from render_codex_sessions_dashboard import (
    _WatchCache, _dashboard_bytes, load_snapshot, render_dashboard as render_session_names,
)


DATASOURCE_PLACEHOLDER = "${DS_PROMETHEUS}"
UUID_PATTERN = r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$"


def walk_panels(panels: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for panel in panels:
        yield panel
        yield from walk_panels(panel.get("panels", []))


def _mapping(names: dict[str, str], fallback: str) -> list[dict[str, Any]]:
    return [
        {"type": "value", "options": {key: {"text": name} for key, name in names.items()}},
        {"type": "regex", "options": {"pattern": UUID_PATTERN, "result": {"text": fallback}}},
    ]


def _custom_escape(value: str) -> str:
    # Grafana custom-variable separators; the selected values remain UUIDs.
    return value.replace("\\", "\\\\").replace(",", "\\,").replace(":", "\\:")


def _display_name(value: str) -> str:
    # Grafana expands displayName templates after rowsToFields. Never let a
    # supplied label expand __field.name into an otherwise hidden identity.
    if re.search(r"\$(?:\w|\{)|\[\[", value):
        return "Task name contains unsupported template syntax"
    return value


def _named_variable(variable: dict[str, Any], names: dict[str, str]) -> None:
    variable.update(
        type="custom", query=", ".join(
            _custom_escape(name) + " : " + identity
            for identity, name in names.items()
        ), hide=0 if names else 2,
        options=[{"text": "All", "value": "$__all", "selected": True}]
        + [{"text": name, "value": identity, "selected": False} for identity, name in names.items()],
        current={"text": "All", "value": "$__all", "selected": True},
    )
    for field in ("datasource", "definition", "refresh", "regex", "sort"):
        variable.pop(field, None)


def render_dashboard(
    template: dict[str, Any], registry: dict[str, Any], *, datasource_uid: str | None = None,
    session_snapshot: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Apply explicit labels only to presentation; all metric queries stay intact."""
    dashboard = copy.deepcopy(template)
    from traceonaut.command_details import validate_history
    history = (session_snapshot or {}).get('command_history')
    if history is None:
        history = (session_snapshot or {}).get('cwo_shell_commands', {}).get('history', {'enabled': False, 'rows': []})
    history = validate_history(history)
    all_commands = history['enabled'] and history.get('scope', 'cwo') == 'all'
    projects = {key: value["name"] for key, value in registry["projects"].items()}
    tasks = {key: value["task_name"] for key, value in registry["dispatches"].items()}
    workers = {key: value["agent_name"] for key, value in registry["dispatches"].items()}
    task_mapping = _mapping(tasks, "Task name not provided")
    worker_mapping = _mapping(workers, "Worker name not provided")
    variables = dashboard.get("templating", {}).get("list", [])
    if all_commands:
        for variable in variables:
            if variable.get('name') in {'project', 'session'}:
                query = variable.get('query')
                if isinstance(query, dict) and isinstance(query.get('query'), str):
                    query['query'] = query['query'].replace(
                        'cwo_codex_session_cwo_association_timestamp_seconds', 'cwo_codex_session_info')
                if isinstance(variable.get('definition'), str):
                    variable['definition'] = variable['definition'].replace(
                        'cwo_codex_session_cwo_association_timestamp_seconds', 'cwo_codex_session_info')
    session_selectors = any(variable.get("name") == "session" for variable in variables)
    for variable in variables:
        if variable["name"] == "project" and not session_selectors:
            _named_variable(variable, projects)
            variable["label"] = "Observed project"
        elif variable["name"] == "dispatch":
            _named_variable(variable, tasks)
            variable["label"] = "Observed task"
    for panel in walk_panels(dashboard["panels"]):
        if panel.get('id') == 412:
            panel['title'] = 'Command coverage · ' + ('all Codex sessions' if all_commands else 'CWO sessions')
        if panel.get('id') in {413, 414}:
            panel['description'] = ('Scope: all collected Codex sessions. ' if all_commands
                                    else 'Scope: CWO-associated sessions. ') + panel.get('description', '')
        # Technical diagnostics retain original identities for investigation.
        if panel.get("id", 0) < 100:
            continue
        if panel.get("type") == "bargauge" and any(
            item.get("id") == "rowsToFields"
            for item in panel.get("transformations", [])
        ):
            panel["fieldConfig"]["overrides"].extend(
                {"matcher": {"id": "byName", "options": identity},
                 "properties": [{"id": "displayName", "value": _display_name(name)}]}
                for identity, name in tasks.items()
            )
        for override in panel.get("fieldConfig", {}).get("overrides", []):
            name = override.get("matcher", {}).get("options")
            for prop in override.get("properties", []):
                if prop.get("id") == "mappings":
                    if name == "Task":
                        prop["value"] = copy.deepcopy(task_mapping)
                    elif name == "Worker":
                        prop["value"] = copy.deepcopy(worker_mapping)
    if session_snapshot is not None:
        # Reuse protected session-name validation/mapping without changing the
        # legacy dispatch variables or importing names into metric labels.
        native = [p for p in dashboard["panels"] if p.get("id") in {305, 401}]
        session_template = {"panels": native}
        if session_selectors:
            session_template["templating"] = dashboard["templating"]
        named = render_session_names(session_template, session_snapshot)
        by_id = {p["id"]: p for p in named["panels"]}
        dashboard["panels"] = [by_id.get(p["id"], p) for p in dashboard["panels"]]
        if session_selectors:
            # An empty local snapshot must not disable selectors that can still
            # discover historical identities from Prometheus.
            original = {variable["name"]: variable for variable in variables}
            dashboard["templating"] = named["templating"]
            dashboard["templating"]["list"] = [
                copy.deepcopy(original[variable["name"]])
                if variable.get("name") in {"project", "session"}
                and len(variable.get("options", [])) == 1
                else variable
                for variable in named["templating"]["list"]
            ]
    if not history['enabled']:
        removed = [p for p in dashboard['panels'] if p.get('id') in {413, 414}]
        dashboard['panels'] = [p for p in dashboard['panels'] if p.get('id') not in {413, 414}]
        for panel in dashboard['panels']:
            y = panel.get('gridPos', {}).get('y', 0)
            if 'gridPos' in panel:
                panel['gridPos']['y'] -= sum(p['gridPos']['h'] for p in removed
                    if p['gridPos']['y'] + p['gridPos']['h'] <= y)
    if datasource_uid is not None:
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", datasource_uid) is None:
            raise ValueError("invalid datasource UID")

        def bind(value: Any) -> Any:
            if isinstance(value, dict):
                return {key: bind(item) for key, item in value.items()}
            if isinstance(value, list):
                return [bind(item) for item in value]
            return datasource_uid if value == DATASOURCE_PLACEHOLDER else value

        dashboard = bind(dashboard)
        dashboard.pop("__inputs", None)
    return dashboard


def _validated_output_path(path: Path) -> Path:
    normalized = Path(os.path.abspath(path))
    for parent in normalized.parents:
        try:
            metadata = parent.lstat()
        except OSError:
            raise ValueError("dashboard output path invalid") from None
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise ValueError("dashboard output path invalid")
    try:
        metadata = normalized.lstat()
    except FileNotFoundError:
        return normalized
    except OSError:
        raise ValueError("dashboard output path invalid") from None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise ValueError("dashboard output path invalid")
    return normalized


def _matches_existing_output(path: Path, payload: bytes) -> bool:
    flags = os.O_RDONLY | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return False
    except OSError:
        raise ValueError("dashboard output path invalid") from None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("dashboard output path invalid")
        content = bytearray()
        maximum = len(payload) + 1
        while len(content) < maximum:
            chunk = os.read(descriptor, maximum - len(content))
            if not chunk:
                break
            content.extend(chunk)
        return bytes(content) == payload
    except OSError:
        raise ValueError("dashboard output path invalid") from None
    finally:
        os.close(descriptor)


def _output_mode(dashboard):
    return 0o640 if any(p.get('id') == 413 for p in walk_panels(dashboard['panels'])) else 0o644


def write_dashboard(path: Path, dashboard: dict[str, Any], *, _payload=None) -> bool:
    """Replace only changed content so file provisioning does not churn."""
    payload = _payload if _payload is not None else _dashboard_bytes(dashboard)
    path = _validated_output_path(path)
    mode = _output_mode(dashboard)
    if _matches_existing_output(path, payload) and stat.S_IMODE(path.stat().st_mode) == mode:
        return False
    descriptor, temporary = tempfile.mkstemp(prefix=".cwo-dashboard-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(payload)
            target.flush()
            os.fsync(target.fileno())
            os.fchmod(target.fileno(), mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--presentation-file", type=Path, help="controller name registry; required if --session-snapshot-file is omitted")
    parser.add_argument("--session-snapshot-file", type=Path, help="existing session snapshot for CWO session/project names; required if --presentation-file is omitted")
    parser.add_argument("--datasource-uid")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--watch-seconds", type=float, help="refresh local name mappings every 1 to 60 seconds")
    args = parser.parse_args(argv)
    if args.presentation_file is None and args.session_snapshot_file is None:
        parser.error("provide --presentation-file or --session-snapshot-file")
    if args.watch_seconds is not None and not 1 <= args.watch_seconds <= 60:
        parser.error("--watch-seconds must be between 1 and 60")
    stop = threading.Event()
    if args.watch_seconds is not None:
        signal.signal(signal.SIGTERM, lambda _signum, _frame: stop.set())
        signal.signal(signal.SIGINT, lambda _signum, _frame: stop.set())
    cache = _WatchCache(include_command_history=True) if args.watch_seconds is not None else None
    try:
        while True:
            template = json.loads(args.template.read_text(encoding="utf-8"))
            registry = (safe_load_presentation_registry(args.presentation_file) if args.presentation_file
                        else {"version": 1, "projects": {}, "dispatches": {}})
            session_snapshot = None
            if args.session_snapshot_file:
                session_snapshot = (cache.load(args.session_snapshot_file) if cache else
                                    load_snapshot(args.session_snapshot_file, include_command_history=True))

            def render():
                return render_dashboard(template, registry, datasource_uid=args.datasource_uid,
                                        session_snapshot=session_snapshot)

            if cache:
                changed = cache.publish(args.output, (template, registry, args.datasource_uid),
                                        render, write_dashboard, output_mode=_output_mode)
            else:
                changed = write_dashboard(args.output, render())
            if changed or args.watch_seconds is None:
                print(json.dumps({"status": "rendered", "changed": changed,
                                  "named_projects": len(registry["projects"]),
                                  "named_tasks": len(registry["dispatches"])}), flush=True)
            if args.watch_seconds is None or stop.wait(args.watch_seconds):
                break
    except FileNotFoundError as error:
        if (args.session_snapshot_file is not None
                and error.filename is not None
                and Path(os.path.abspath(error.filename)) == Path(os.path.abspath(args.session_snapshot_file))):
            print(f"Dashboard render unavailable: snapshot file not found: {args.session_snapshot_file}", file=sys.stderr)
        else:
            print("Dashboard render unavailable: check template, private labels, and output path.")
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        print("Dashboard render unavailable: check template, private labels, and output path.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
