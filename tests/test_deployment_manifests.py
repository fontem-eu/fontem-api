"""Manifest-level traps that no Python test would otherwise catch.

These are chart templates, so a mistake here does not fail the build or
the test suite -- it fails at sync time, in a cluster, as a PreSync hook
that blocks the whole deployment. fontem-api sat undeployable in testing
that way, with ArgoCD reporting only "one or more synchronization tasks
completed unsuccessfully".
"""
from __future__ import annotations

import pathlib
import re

_TEMPLATES = pathlib.Path("deployment/templates")


def _container_arg_blocks() -> list[tuple[pathlib.Path, str]]:
    """Every template that puts a shell script in container args."""
    return [
        (p, p.read_text(encoding="utf-8"))
        for p in _TEMPLATES.rglob("*.yaml")
        if "args:" in p.read_text(encoding="utf-8")
    ]


def test_no_bare_dollar_quote_in_container_args():
    """Kubernetes expands container args itself: $(VAR) is substituted
    and `$$` is the escape for a literal `$`.

    So a Postgres dollar-quoted block written `DO $$ ... END $$;` reaches
    psql as `DO $ ... END $;` and dies with `syntax error at or near
    "$"`. The shell heredoc around it is single-quoted, so the shell is
    not the culprit and none of the usual quoting fixes help -- which is
    what makes this cost an afternoon rather than a minute.

    A TAGGED dollar-quote (`$mig$`) contains no `$$` sequence and passes
    through untouched. Use one.
    """
    offenders = []
    for path, text in _container_arg_blocks():
        for i, line in enumerate(text.splitlines(), 1):
            # Comments are not passed to the container, and the comment
            # explaining this very trap has to be able to name it.
            if line.strip().startswith("#"):
                continue
            if "$$" in line:
                offenders.append(f"{path}:{i}: {line.strip()}")
    assert not offenders, (
        "bare $$ in container args -- Kubernetes collapses it to a single "
        "$ before the container sees it. Use a tagged dollar-quote "
        f"($mig$): {offenders}"
    )


def test_migration_hooks_do_not_retry():
    """A migration that failed once should be read by a human, not
    retried against a database it may have half-changed."""
    for path, text in _container_arg_blocks():
        if "hook: PreSync" not in text:
            continue
        assert re.search(r"backoffLimit:\s*0", text), (
            f"{path} is a PreSync migration hook without backoffLimit: 0"
        )


def test_job_hooks_disable_the_mesh_sidecar():
    """The linkerd sidecar never exits, so an injected Job never reaches
    Complete and ArgoCD waits on the hook forever."""
    for path, text in _container_arg_blocks():
        if "kind: Job" not in text:
            continue
        assert "linkerd.io/inject: disabled" in text, (
            f"{path} defines a Job without disabling mesh injection; "
            "ArgoCD would wait on it forever"
        )


def test_the_search_migration_carries_every_column_the_sink_writes():
    """The sink INSERTs name_lex_i18n and parts; a hook that does not add
    them turns every batch into a dead letter on a fresh database."""
    hook = (_TEMPLATES / "search-migrate-job.yaml").read_text(encoding="utf-8")
    for column in ("name_lex_i18n tsvector", "parts jsonb"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in hook, \
            f"search-migrate does not add {column}"
    # ...and a register's contract with no vector (words only): a NOT NULL
    # left in place fails that insert, and the sink skips its events.
    for column in ("embedding", "encoder_id"):
        assert f"ALTER COLUMN {column} DROP NOT NULL" in hook, \
            f"search-migrate leaves {column} NOT NULL"


#: Registries a Pod may pull from: our own, and the Nexus pull-through
#: mirrors. Everything else runs only while its layers happen to be cached
#: on the node -- which is how minio went ImagePullBackOff in fontem-shared
#: (2026-09-12) once Docker Hub stopped serving it anonymously, taking the
#: shared environment's health, and every prod promotion, with it.
_MIRRORS = (
    "contribute.void42.internal/", "dockerhub.void42.internal/",
    "mcr.void42.internal/", "lscr.void42.internal/", "ghcr.void42.internal/",
    "cgr.void42.internal/", "quay.void42.internal/", "l5d.void42.internal/",
)


def _image_ref(line: str) -> "str | None":
    """The concrete image in an `image:` / `repository:` line, if any.
    Templated values resolve to a values entry this same scan covers."""
    stripped = line.strip()
    for key in ("image:", "repository:"):
        if stripped.startswith(key):
            ref = stripped[len(key):].strip().strip("\"'")
            return ref if ref and "{{" not in ref else None
    return None


def _declared_images() -> list[tuple[pathlib.Path, str]]:
    """Every concrete image reference in every chart."""
    files = sorted(f for chart in pathlib.Path(".").glob("deployment*/")
                   for f in chart.rglob("*.yaml"))
    return [(f, ref) for f in files
            for ref in [_image_ref(line) for line in f.read_text(encoding="utf-8").splitlines()]
            if ref]


def test_every_chart_image_comes_from_an_internal_mirror():
    """A public-registry pin is a time bomb: it works until the node loses
    the layers. Add the image to a Nexus proxy (or mirror it into
    contribute.void42.internal) rather than widening this list."""
    images = _declared_images()
    assert images, "found no image references to check"
    offenders = [(str(f), ref) for f, ref in images if not ref.startswith(_MIRRORS)]
    assert not offenders, f"images not pulled through a mirror: {offenders}"


def _pod_templates() -> list[tuple[pathlib.Path, str]]:
    """Every chart template in the repo, both charts."""
    out = []
    for root in (pathlib.Path("deployment/templates"),
                 pathlib.Path("deployment-stats/templates")):
        for path in sorted(root.rglob("*.yaml")):
            out.append((path, path.read_text(encoding="utf-8")))
    return out


def test_a_template_that_pins_nodes_also_tolerates_their_taints():
    """nodeSelector and tolerations are two halves of one decision.

    The production nodes carry void42.internal/role=prod:NoSchedule. A
    pod selected onto them that cannot tolerate that taint is not
    "slow to schedule", it is unschedulable forever: no pod, no logs,
    no container to exec into, just a CronJob whose last success keeps
    receding. fontem-stats-sync-weekly sat like that -- the template
    rendered .Values.nodeSelector and never .Values.tolerations, while
    prod's values defined both -- and the only symptom was a Pending pod
    nobody looks at until someone asks why the data is stale.

    Rendering the selector without the toleration is therefore always a
    bug, whichever chart it is in.
    """
    offenders = [
        str(path)
        for path, text in _pod_templates()
        if ".Values.nodeSelector" in text and ".Values.tolerations" not in text
    ]
    assert not offenders, (
        "these templates pin pods to nodes but never render tolerations, so "
        "they cannot schedule onto tainted nodes: " + ", ".join(offenders)
    )


def test_the_stats_postgres_gets_the_settings_its_values_name():
    """Until 2026-11-21 nothing rendered values pgConfig: prod's
    shared_buffers "512MB" never reached Postgres, which ran on the image's
    128MB. The image ignores conf.d, so each setting has to be a `-c`
    argument, and the defaults must stay empty so an env that sets nothing
    keeps the image's postgresql.conf."""
    template = pathlib.Path(
        "deployment-stats/templates/statefulset.yaml").read_text(encoding="utf-8")
    assert "range $name, $value := .Values.pgConfig" in template
    assert 'printf "%s=%v" $name $value' in template
    values = pathlib.Path("deployment-stats/values.yaml").read_text(encoding="utf-8")
    assert re.search(r"^pgConfig: \{\}$", values, re.M)


def test_every_deployment_follows_the_env_placement():
    """A Deployment without the env's nodeSelector and tolerations lands
    on whatever node has room. In prod that put the Wikidata consumer and
    relay on a non-prod node, where they sat Pending for 8 h once that
    node died (2026-12-03)."""
    offenders = [
        str(p) for p in sorted(_TEMPLATES.rglob("*.yaml"))
        if re.search(r"^kind:\s*Deployment\b", p.read_text(encoding="utf-8"), re.M)
        and not all(v in p.read_text(encoding="utf-8")
                    for v in (".Values.nodeSelector", ".Values.tolerations"))
    ]
    assert not offenders, f"Deployments without the env placement: {offenders}"
