"""The Helm chart's default resources, container securityContext and pod
securityContext.

Every container that runs the Lumen image (the app container, its
`wait-for-migrations` initContainer, the migration Job and the stats-check CronJob)
gets the same hardened securityContext and the same resources by default. A
`securityContext` override is merged over the default, so a partial override keeps
the rest; a `resources` override replaces the default entirely. The pods that run
the image (the Deployment, the migration Job and the stats-check CronJob) default to
the `RuntimeDefault` seccomp profile, and a `podSecurityContext` override is merged
over that default too.

Renders the chart with `helm template`; the helm check (skip locally, fail in CI)
lives in test_chart_migration, whose helpers this module reuses.
"""
import subprocess

import pytest
import yaml

from lumen.services.scheduling_config import SchedulingConfig, parse_scheduling, scheduling_config_errors
from tests.unit.test_chart_migration import _deployment, _init, _job, _render

_DEFAULT_SECURITY_CONTEXT = {
    "runAsNonRoot": True,
    "runAsUser": 1000,
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
}
_DEFAULT_POD_SECURITY_CONTEXT = {"seccompProfile": {"type": "RuntimeDefault"}}
_DEFAULT_RESOURCES = {
    "requests": {"cpu": "250m", "memory": "512Mi"},
    "limits": {"cpu": 1, "memory": "512Mi"},
}


def _app_image_containers(docs):
    """The containers that run the Lumen image, by a readable name."""
    pod = _deployment(docs)["spec"]["template"]["spec"]
    (app,) = [c for c in pod["containers"] if c["name"] == "lumen"]
    (migrate,) = _job(docs)["spec"]["template"]["spec"]["containers"]
    cronjobs = [d for (kind, _), d in docs.items() if kind == "CronJob"]
    assert len(cronjobs) == 1
    (stats,) = cronjobs[0]["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
    return {
        "lumen": app,
        "wait-for-migrations": _init(pod, "wait-for-migrations"),
        "migrate": migrate,
        "stats-check": stats,
    }


def _app_pods(docs):
    """The pod specs that run the Lumen image, by a readable name."""
    cronjobs = [d for (kind, _), d in docs.items() if kind == "CronJob"]
    assert len(cronjobs) == 1
    return {
        "deployment": _deployment(docs)["spec"]["template"]["spec"],
        "migrate": _job(docs)["spec"]["template"]["spec"],
        "stats-check": cronjobs[0]["spec"]["jobTemplate"]["spec"]["template"]["spec"],
    }


def test_defaults():
    containers = _app_image_containers(_render())
    for name, container in containers.items():
        assert container["securityContext"] == _DEFAULT_SECURITY_CONTEXT, name
        assert container["resources"] == _DEFAULT_RESOURCES, name


def test_partial_security_context_is_merged_over_the_default():
    containers = _app_image_containers(_render({"securityContext.readOnlyRootFilesystem": "true"}))
    for name, container in containers.items():
        assert container["securityContext"] == {**_DEFAULT_SECURITY_CONTEXT, "readOnlyRootFilesystem": True}, name


def test_security_context_can_turn_a_default_off():
    containers = _app_image_containers(_render({"securityContext.runAsNonRoot": "false"}))
    for name, container in containers.items():
        assert container["securityContext"] == {**_DEFAULT_SECURITY_CONTEXT, "runAsNonRoot": False}, name


def test_resources_replace_the_default():
    containers = _app_image_containers(_render({"resources.limits.memory": "2Gi"}))
    for name, container in containers.items():
        assert container["resources"] == {"limits": {"memory": "2Gi"}}, name
        # The securityContext is unaffected.
        assert container["securityContext"] == _DEFAULT_SECURITY_CONTEXT, name


def test_pod_security_context_defaults_to_runtime_default_seccomp():
    for name, pod in _app_pods(_render()).items():
        assert pod["securityContext"] == _DEFAULT_POD_SECURITY_CONTEXT, name


def test_partial_pod_security_context_is_merged_over_the_default():
    for name, pod in _app_pods(_render({"podSecurityContext.fsGroup": "1000"})).items():
        assert pod["securityContext"] == {**_DEFAULT_POD_SECURITY_CONTEXT, "fsGroup": 1000}, name


# ---------------------------------------------------------------------------
# The scheduling block in the rendered config.yaml
# ---------------------------------------------------------------------------


def _rendered_config(extra=None, values_file=None):
    secret = _render(extra, values_file)[("Secret", "rel-lumen-config")]
    return yaml.safe_load(secret["stringData"]["config.yaml"])


@pytest.mark.parametrize(
    ("extra", "storage_url", "store_url"),
    [
        pytest.param({"redis.enabled": "true"}, "redis://rel-lumen-redis:6379/0", None, id="bundled-redis"),
        pytest.param({"redis.url": "redis://ext:6379/0"}, "redis://ext:6379/0", None, id="external-redis"),
        pytest.param(
            {"config.scheduling.store.url": "rediss://sched:6380/1"}, None, "rediss://sched:6380/1", id="explicit-store-url"
        ),
        pytest.param(None, None, None, id="no-redis"),
    ],
)
def test_scheduling_block_passes_app_validation(extra, storage_url, store_url):
    config = _rendered_config(extra)
    assert scheduling_config_errors(config) == []
    assert config["rate_limiting"].get("storage_url") == storage_url
    # store.url is emitted only when set, so the app falls back to storage_url.
    assert config["scheduling"].get("store", {}).get("url") == store_url
    assert config["scheduling"]["enabled"] is True


def test_chart_scheduling_defaults_match_the_app():
    assert parse_scheduling(_rendered_config()) == SchedulingConfig()


def test_scheduling_numbers_render_as_numbers(tmp_path):
    # Helm prints 1000000 as 1e+06 unless the template uses toJson; YAML reads that as a string.
    values = tmp_path / "values.yaml"
    values.write_text(
        "config:\n  scheduling:\n    enabled: false\n"
        "    defaults: {maxQueue: 1000000, maxWait: 2000000.5}\n"
        "    priority: {default: -5, usageWeight: 0.5}\n"
    )
    config = _rendered_config(values_file=values)
    assert scheduling_config_errors(config) == []
    parsed = parse_scheduling(config)
    assert parsed.enabled is False
    assert parsed.defaults.max_queue == 1000000
    assert parsed.defaults.max_wait == 2000000.5
    assert parsed.priority.default == -5
    assert parsed.priority.usage_weight == 0.5


@pytest.mark.parametrize(
    "extra",
    [
        {"config.scheduling.defaults.maxInflight": "0"},
        {"config.scheduling.defaults.maxQueue": "-1"},
        {"config.scheduling.store.url": "unix:///tmp/redis.sock"},
        {"config.scheduling.defaults.maxInfligth": "4"},
    ],
)
def test_schema_rejects_what_the_app_rejects(extra):
    with pytest.raises(subprocess.CalledProcessError) as exc:
        _render(extra)
    assert "config/scheduling" in exc.value.stderr
