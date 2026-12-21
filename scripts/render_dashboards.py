#!/usr/bin/env python3
"""Publish Work Overview, All Sessions and CWO Overview from one Codex snapshot."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import threading
import time

import render_codex_beta_dashboard as work
import render_codex_sessions_dashboard as sessions
import render_observability_dashboard as cwo
from traceonaut.observability_presentation import empty_presentation_registry, load_presentation_registry


TEMPLATES = Path(__file__).resolve().parents[1] / "examples/observability"
DASHBOARDS = {
    "work-overview": ("codex-work-overview-beta.json", work.BETA_UID),
    "all-sessions": ("codex-all-sessions.json", "cwo-supervisor-observability-v1"),
    "cwo-overview": ("cwo-overview.json", "cwo-dispatch-observability-v1"),
}
INPUT_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError)


def _path(base, name):
    if not isinstance(name, str) or not name.strip() or "\0" in name:
        raise ValueError("expected a file path")
    return base / name


def _interval(value):
    if type(value) not in (float, int) or not 1 <= value <= 60:
        raise ValueError("watch interval must be between 1 and 60 seconds")
    return value


def _read_file(path):
    # One misconfigured pipe or device must not stall every dashboard.
    def nonblocking(name, flags):
        return os.open(name, flags | os.O_NONBLOCK)

    with open(path, "rb", opener=nonblocking) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("expected a regular file")
        if info.st_size > work.MAX_DASHBOARD_BYTES:
            raise ValueError("dashboard file is too large")
        raw = source.read(info.st_size + 1)
    if len(raw) != info.st_size:
        raise ValueError("dashboard file changed while reading")
    return raw


class Dashboard:
    def __init__(self, name, options, base, datasource_uid, interval):
        template, self.uid = DASHBOARDS[name]
        self.name = name
        extra = {"work-overview": "labels_file", "cwo-overview": "presentation_file"}.get(name)
        fields = {"output", "template", "datasource_uid", "watch_seconds"}
        if extra:
            fields.add(extra)
        if not isinstance(options, dict) or "output" not in options or options.keys() - fields:
            raise ValueError(f"check the output and settings for {name}")
        self.output = _path(base, options["output"])
        self.template = _path(base, options["template"]) if "template" in options else TEMPLATES / template
        self.metadata = _path(base, options[extra]) if extra in options else None
        self.datasource = options.get("datasource_uid", datasource_uid)
        if (self.datasource is not None or "datasource_uid" in options) and (
            not isinstance(self.datasource, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.datasource)
        ):
            raise ValueError(f"invalid datasource UID for {name}")
        self.interval = _interval(options.get("watch_seconds", interval))
        self.cache = sessions._WatchCache(include_command_history=name == "cwo-overview")
        self._template_bytes = None
        self._revision = 0
        self.failed = False

    def _read_template(self):
        raw = _read_file(self.template)
        if raw != self._template_bytes:
            value = json.loads(raw, object_pairs_hook=sessions._object_without_duplicates)
            if (not isinstance(value, dict) or value.get("uid") != self.uid
                    or not isinstance(value.get("panels"), list) or not value["panels"]):
                raise ValueError("wrong dashboard template")
            self._template = value
            self._template_bytes = raw
            self._revision += 1
        return self._template

    def _write(self, output, dashboard, *, _payload):
        if dashboard.get("uid") != self.uid or len(_payload) > work.MAX_DASHBOARD_BYTES:
            raise ValueError("invalid dashboard output")
        sessions._check_dashboard_uid(output, self.uid, work.MAX_DASHBOARD_BYTES)
        writer = cwo.write_dashboard if self.name == "cwo-overview" else sessions.write_dashboard
        return writer(output, dashboard, _payload=_payload)

    def publish(self, source):
        snapshot = self.cache.use_snapshot(source)
        template = self._read_template()
        inputs = (self._revision, self.datasource)
        if self.name == "work-overview":
            labels = work.load_labels(self.metadata)
            return self.cache.publish(
                self.output, (*inputs, labels),
                lambda: work.render_dashboard(template, snapshot, self.datasource, labels), self._write)
        if self.name == "cwo-overview":
            registry = load_presentation_registry(self.metadata) if self.metadata else empty_presentation_registry()
            return self.cache.publish(
                self.output, (*inputs, registry),
                lambda: cwo.render_dashboard(template, registry, datasource_uid=self.datasource,
                                             session_snapshot=snapshot),
                self._write, output_mode=cwo._output_mode)
        return self.cache.publish(
            self.output, inputs, lambda: sessions.render_dashboard(template, snapshot, self.datasource),
            self._write)


def load_config(config, snapshot, datasource_uid=None, interval=2):
    config = config.absolute()
    options = json.loads(_read_file(config), object_pairs_hook=sessions._object_without_duplicates)
    if not isinstance(options, dict) or not options or options.keys() - DASHBOARDS.keys():
        raise ValueError("select work-overview, all-sessions or cwo-overview")
    dashboards = [Dashboard(key, value, config.parent, datasource_uid, interval)
                  for key, value in options.items()]
    inputs = {config.resolve(), snapshot.resolve()}
    outputs = set()
    for item in dashboards:
        inputs.add(item.template.resolve())
        if item.metadata:
            inputs.add(item.metadata.resolve())
        outputs.add(item.output.resolve())
    if len(outputs) != len(dashboards) or outputs & inputs:
        raise ValueError("each dashboard needs a separate output, distinct from all inputs")
    return dashboards


def run(dashboards, snapshot, stop=None):
    source = sessions._SnapshotCache(include_command_history=any(d.name == "cwo-overview" for d in dashboards))
    due = dict.fromkeys(dashboards, time.monotonic())
    source_failed = False
    while True:
        now = time.monotonic()
        ready = [item for item in dashboards if due[item] <= now]
        try:
            source.load(snapshot)
        except INPUT_ERRORS:
            if not source_failed:
                print(f"Cannot read session snapshot. Check {snapshot} and its permissions.", file=sys.stderr)
            source_failed = True
        else:
            if source_failed:
                print("Session snapshot available again.", flush=True)
            source_failed = False
            for item in ready:
                try:
                    changed = item.publish(source)
                except INPUT_ERRORS:
                    if not item.failed:
                        print(f"{item.name} update failed. Check template, metadata and output.", file=sys.stderr)
                    item.failed = True
                    continue
                if changed or item.failed or stop is None:
                    print(json.dumps({"dashboard": item.uid, "changed": changed}), flush=True)
                item.failed = False
        if stop is None:
            return int(source_failed or any(item.failed for item in dashboards))
        # Anchor all schedules to the same start and skip missed intervals.
        finished = time.monotonic()
        for item in ready:
            due[item] += (int((finished - due[item]) / item.interval) + 1) * item.interval
        if stop.wait(max(0, min(due.values()) - finished)):
            return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="JSON settings for the selected dashboards")
    parser.add_argument("--snapshot-file", required=True, type=Path)
    parser.add_argument("--datasource-uid", help="default Prometheus datasource UID")
    parser.add_argument("--watch-seconds", type=float, help="watch for changes every 1 to 60 seconds")
    args = parser.parse_args(argv)
    stop = None
    try:
        interval = 2 if args.watch_seconds is None else _interval(args.watch_seconds)
        dashboards = load_config(args.config, args.snapshot_file, args.datasource_uid, interval)
    except (OSError, RuntimeError, UnicodeError, json.JSONDecodeError):
        parser.error("check the dashboard configuration file and paths")
    except ValueError as error:
        parser.error(str(error))
    if args.watch_seconds is not None:
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
    return run(dashboards, args.snapshot_file, stop)


if __name__ == "__main__":
    raise SystemExit(main())
