---
title: "Configure Prometheus scraping, alert rules, and Grafana"
description: "Add the Prometheus scrape job on port 9750, load alert rules for failed, stale, or skipped backups and exporter health, and import Grafana dashboard 25089."
---

# Prometheus and Grafana

## Prometheus configuration

Add the exporter as a scrape target:

```yaml
scrape_configs:
  - job_name: "duplicacy"
    static_configs:
      - targets: ["duplicacy-exporter:9750"]
        labels:
          instance: "my-server"
```

## Example alerting rules

The rules below are also in
[`docs/prometheus-alerts.yml`](https://github.com/GeiserX/duplicacy-exporter/blob/main/docs/prometheus-alerts.yml),
which CI checks with `promtool check rules`.

```yaml
--8<-- "prometheus-alerts.yml"
```

## Grafana dashboard

A ready-to-import dashboard is included in [`dashboard.json`](https://github.com/GeiserX/duplicacy-exporter/blob/main/dashboard.json) and published on [Grafana.com (#25089)](https://grafana.com/grafana/dashboards/25089).

Import it in Grafana via **Dashboards → Import → Upload JSON file** or use the dashboard ID `25089`.
