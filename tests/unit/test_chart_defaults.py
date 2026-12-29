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
import re

import yaml

from lumen.services.config_watcher import DEFAULT_GITHUB_URL
from tests.unit.test_chart_migration import CHART, _deployment, _init, _job, _render

_DEFAULT_SECURITY_CONTEXT = {
    "runAsNonRoot": True,
    "runAsUser": 65532,
    "runAsGroup": 65532,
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


def test_overriding_only_run_as_user_keeps_run_as_group_and_the_rest():
    containers = _app_image_containers(_render({"securityContext.runAsUser": "1000"}))
    for name, container in containers.items():
        # The default's runAsGroup: 65532 and the rest are kept.
        assert container["securityContext"] == {**_DEFAULT_SECURITY_CONTEXT, "runAsUser": 1000}, name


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
    for name, pod in _app_pods(_render({"podSecurityContext.fsGroup": "65532"})).items():
        assert pod["securityContext"] == {**_DEFAULT_POD_SECURITY_CONTEXT, "fsGroup": 65532}, name


def _config(docs):
    return yaml.safe_load(docs[("Secret", "rel-lumen-config")]["stringData"]["config.yaml"])


def test_github_url_defaults_to_the_app_default():
    assert _config(_render())["app"]["github_url"] == DEFAULT_GITHUB_URL


def test_github_url_reaches_config_yaml():
    config = _config(_render({"config.githubUrl": "https://git.example.com/lumen"}))
    assert config["app"]["github_url"] == "https://git.example.com/lumen"


def test_empty_github_url_is_left_out_of_config_yaml():
    # The app then falls back to its own default.
    assert "github_url" not in _config(_render({"config.githubUrl": ""}))["app"]


def _unread_paths(node, path, templates):
    """Value paths under `path` that no template reads.

    A value is read when its own path appears, or when an ancestor is read whole
    (for example `toYaml .Values.redis.resources`).
    """
    if re.search(re.escape(path) + r"(?![\w.])", templates):
        return []
    if isinstance(node, dict) and node:
        return [p for key, value in node.items() for p in _unread_paths(value, f"{path}.{key}", templates)]
    return [path]


def test_every_redis_value_is_read_by_a_template():
    """A redis.* value that no template reads is a setting that silently does nothing."""
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    templates = "\n".join(p.read_text() for p in (CHART / "templates").rglob("*") if p.is_file())
    # `(.Values.redis.persistence).size` reads the same value as `.Values.redis.persistence.size`.
    templates = re.sub(r"\((\.Values[\w.]*)\)\.", r"\1.", templates)
    assert _unread_paths(values["redis"], ".Values.redis", templates) == []
