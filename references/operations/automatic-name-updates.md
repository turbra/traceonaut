---
slug: /operations/automatic-name-updates
title: Automatic Name Updates
description: Keep chat names and selectors current with a renderer and Grafana file provisioning.
---

# Automatic Name Updates

Metric values refresh from Prometheus. Names and selector choices come from the snapshot used when the dashboard JSON was rendered.

## Manual Imports

Run the dashboard's renderer again, then re-import its output using the same UID. This is enough for occasional name updates.

## File Provisioning

Grafana reads rendered dashboard files through a file provider. Use the shared
service below for Codex and CWO, or the [Bob watcher](#run-the-bob-watcher)
for IBM Bob. Each dashboard UID belongs to one provider.

Before switching an imported dashboard, export a backup from Grafana, including
any UI edits. Keep its UID and folder. Provisioning replaces the saved dashboard
with the rendered template; maintain later customizations in that template.

### Work Overview, All Sessions and CWO Overview

One service reads the Codex snapshot for all three dashboards. Include only the
dashboards you use. If you already provision them, keep their current output
paths and Grafana providers. Stop the individual watchers before starting this
service so each file has one writer.

For a new setup, create a directory that Grafana can read. Run the service as
the collector user. Replace the group name if your Grafana service uses a
different group.

```bash
sudo install -d -o "$USER" -g grafana -m 2750 /var/lib/traceonaut-dashboards/codex
```

Save this as `~/.local/share/traceonaut/dashboards.json` beside the private
`sessions.json` snapshot. Give each dashboard its own output file.

<!-- shared-dashboard-config -->
```json
{
  "work-overview": {"output": "/var/lib/traceonaut-dashboards/codex/work-overview.json"},
  "all-sessions": {"output": "/var/lib/traceonaut-dashboards/codex/all-sessions.json"},
  "cwo-overview": {"output": "/var/lib/traceonaut-dashboards/codex/cwo-overview.json"}
}
```

The service uses the bundled templates. You can set `template`, `datasource_uid`
and `watch_seconds` (1–60) on individual entries. Work Overview also accepts
`labels_file` for [aliases](../dashboards/work-overview.md#display-names). CWO Overview accepts
`presentation_file` for a controller name registry. Relative paths start at the
configuration directory.

Save this unit as `~/.config/systemd/user/traceonaut-dashboards.service`.
Replace the checkout path and Prometheus datasource UID. A pinned
[`dashboards` bundle](upgrade.md#pinned-bundles) can take the place of the checkout.

<!-- shared-dashboard-service -->
```ini
[Unit]
Description=Traceonaut Codex and CWO dashboard names

[Service]
ExecStart=/usr/bin/python3 -B /absolute/path/to/traceonaut/scripts/render_dashboards.py --config %h/.local/share/traceonaut/dashboards.json --snapshot-file %h/.local/share/traceonaut/sessions.json --datasource-uid replace-with-existing-prometheus-uid --watch-seconds 2
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now traceonaut-dashboards.service
journalctl --user -u traceonaut-dashboards.service -n 20
```

For a new setup, save `traceonaut-codex.yaml` in Grafana's dashboard provisioning
directory, normally `/etc/grafana/provisioning/dashboards/`. For container
Grafana, mount the output directory read-only at the same path. The CWO file
uses mode 640 with command history enabled.

<!-- shared-dashboard-provider -->
```yaml
apiVersion: 1
providers:
  - name: traceonaut-codex
    orgId: 1
    folder: Traceonaut
    type: file
    disableDeletion: true
    allowUiUpdates: false
    updateIntervalSeconds: 15
    options:
      path: /var/lib/traceonaut-dashboards/codex
```

Restart Grafana once after adding a provider. Allow 15 seconds for file updates,
then reload the dashboard page to see the new names.

Restart the service after editing `dashboards.json`. Snapshot, template and
label changes take effect automatically. If an update fails, the journal names
the affected dashboard. Its last good file stays in place while other dashboards
continue updating. A snapshot error pauses all updates until the next valid read.

To switch back, stop and disable `traceonaut-dashboards.service` before
restarting the individual watchers with the same outputs.

## IBM Bob

### Prepare a Publication Directory

This Linux example runs the watcher as the collector user and grants Grafana's
service group access to the output directory. Replace `grafana` if your service
uses another group. The snapshot stays in its existing mode-700 directory.

<!-- bob-publication-directory -->
```bash
sudo install -d -o "$USER" -g grafana -m 2750 /var/lib/traceonaut-dashboards/bob
```

The directory's group is inherited by each new file. Dashboard JSON contains chat
names; limit directory access to the watcher and Grafana. The renderer writes
mode-644 files atomically, so Grafana sees a complete old or new version.

For container Grafana, bind-mount **only this output directory**, read-only, at
`/var/lib/traceonaut-dashboards/bob` in the container. Grant its mapped service
user/group read and directory-traversal access; use your container platform's
volume-label option where required. Keep the collector snapshot outside that
mount. For remote Grafana, use a shared filesystem for the output or use manual
imports.

### Run the Bob Watcher

Use the UID of your existing Prometheus datasource from Grafana's datasource
settings. Provisioning uses that UID instead of the import-time picker.
From the Traceonaut checkout:

<!-- bob-name-watcher -->
```bash
TRACEONAUT_DATA_DIR="$HOME/.local/share/traceonaut"
python3 scripts/render_bob_dashboard.py \
  --template examples/observability/ibm-bob-beta.json \
  --snapshot-file "$TRACEONAUT_DATA_DIR/bob.json" \
  --datasource-uid "replace-with-existing-prometheus-uid" \
  --output /var/lib/traceonaut-dashboards/bob/ibm-bob-beta.json \
  --watch-seconds 2
```

Keep this process running, or use the service below. A missing or invalid Bob
snapshot keeps the last rendered dashboard until valid data returns. File
permission, template and output errors stop the watcher and appear in its log.

### Configure Grafana

Use one provider per output directory. For Bob, save this example as
`traceonaut-bob.yaml` in Grafana's dashboard-provisioning
directory, normally `/etc/grafana/provisioning/dashboards/`. Use the dashboard's
existing folder instead of `Traceonaut` if different. Ensure no other provider
scans the same dashboard UID, including a provider scanning a parent directory.

<!-- bob-name-provider -->
```yaml
apiVersion: 1
providers:
  - name: traceonaut-bob
    orgId: 1
    folder: Traceonaut
    type: file
    disableDeletion: true
    allowUiUpdates: false
    updateIntervalSeconds: 15
    options:
      path: /var/lib/traceonaut-dashboards/bob
```

Restart Grafana once to load the provider. It then checks for changed files every
15 seconds. **Reload the dashboard page to load new names and selector choices.**
The dashboard's Refresh button updates metric queries; it does not reload the
dashboard definition. No repeat render command or manual import is needed.

### Run the Watcher as a Service

Stop the foreground watcher. Save this as
`~/.config/systemd/user/traceonaut-bob-dashboard.service`. Replace the checkout
placeholder throughout the unit and the datasource UID in `ExecStart`. Adjust the snapshot
path if your collector writes elsewhere. Run this user service as the snapshot
owner; it does not depend on Codex collection.

<!-- bob-name-service -->
```ini
[Unit]
Description=Traceonaut Bob dashboard names

[Service]
Type=simple
WorkingDirectory=/absolute/path/to/traceonaut
ExecStart=/usr/bin/python3 /absolute/path/to/traceonaut/scripts/render_bob_dashboard.py --template /absolute/path/to/traceonaut/examples/observability/ibm-bob-beta.json --snapshot-file %h/.local/share/traceonaut/bob.json --datasource-uid replace-with-existing-prometheus-uid --output /var/lib/traceonaut-dashboards/bob/ibm-bob-beta.json --watch-seconds 2
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now traceonaut-bob-dashboard.service
journalctl --user -u traceonaut-bob-dashboard.service -n 20
```

See [Run as a Service](run-as-a-service.md) for starting user services at boot.

## Return to Manual Imports

1. Remove the dashboard from `dashboards.json` and restart the shared service,
   or stop the watcher if this is its only dashboard. Move the rendered JSON
   outside the provider directory. Keep `disableDeletion: true`.
2. Allow at least 15 seconds for Grafana to detect the missing file. Reload the
   dashboard and check that it still opens and is editable. Grafana has now kept
   its saved copy and released file ownership.
3. Keep the provider if it serves other dashboards. Otherwise remove its
   configuration and restart Grafana. Import your backup using the same UID and
   folder, then check folder permissions and datasource selection.

Keep the backup until these checks pass. Removing the provider before it releases
file ownership can delete the saved dashboard, even with `disableDeletion: true`.

See [Grafana provisioning](https://grafana.com/docs/grafana/latest/administration/provisioning/#dashboards).
