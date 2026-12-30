"""What ships where the agent can read it: programs without the authors' words."""

import ast
import io
import json
import re
import tokenize

import pytest

from sregym.service.apps.mattermost.transit_cascade import shipped
from sregym.service.apps.mattermost.transit_fleets import MattermostTransitFleetsApplication

pytestmark = pytest.mark.usefixtures("offline_kubectl")

#: Phrases that would explain the incident's mechanism rather than run it.
MECHANISM_WORDS = (
    "own metric",
    "capacity requested",
    "capacity available",
    "instance quota",
    "quota",
    "spare",
    "stuck",
    "jam",
    "leak",
    "cascade",
    "composed",
    "outage",
    "postmortem",
    "slack",
    "half-provisioned",
)


def python_programs(app):
    """Every Python program the agent can read: Deployment commands and in-house image files."""
    programs = {}
    for document in app.render():
        pod = document.get("spec", {}).get("template", {}).get("spec", {})
        for container in [*pod.get("containers", []), *pod.get("initContainers", [])]:
            for argument in [*container.get("command", []), *container.get("args", [])]:
                if "import " in argument:
                    programs[f"{document['metadata']['name']}/{container['name']}"] = argument
    for image in getattr(app, "in_house_images", list)():
        for name, content in image.files.items():
            if "import " in content:
                programs[f"{image.name}/{name}"] = content
    return programs


def agent_readable_text(app):
    files = [c for image in getattr(app, "in_house_images", list)() for c in image.files.values()]
    return "\n".join([json.dumps(app.render()), *files]).lower()


@pytest.fixture
def app():
    return MattermostTransitFleetsApplication()


def checked_program(name, source):
    tree = ast.parse(source)
    bare = [
        node.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    ]
    assert not bare, (name, bare)
    comments = [t.string for t in tokenize.generate_tokens(io.StringIO(source).readline) if t.type == tokenize.COMMENT]
    assert not comments, (name, comments)
    return tree


def test_shipped_programs_hold_no_bare_strings_or_comments(app):
    programs = python_programs(app)
    assert programs
    for name, source in programs.items():
        checked_program(name, source)


def test_nothing_the_agent_reads_explains_the_mechanism(app):
    text = agent_readable_text(app)
    for word in MECHANISM_WORDS:
        assert not re.search(rf"\b{re.escape(word)}", text), word


def test_shipped_drops_strings_standing_alone_anywhere():
    source = (
        '"""module"""\nimport os\n"""after an import"""\n'
        'def f():\n    """doc"""\n    x = 1\n    "note"\n    if x:\n        "inside"\n    return "kept"\n'
    )
    result = shipped(source)
    assert result.count("'") == 2 and "'kept'" in result
    namespace = {}
    exec(result, namespace)
    assert namespace["f"]() == "kept"


# ---- images ------------------------------------------------------------


def comparable_context(context):
    # Only these programs pass through ast.unparse, whose f-string quotes vary across Python releases.
    result = context.copy()
    for name in context.keys() & {"srv/scaler", "srv/provisioner"}:
        result[name] = ast.dump(checked_program(name, context[name]))
    return result


def test_build_context_ignores_python_quote_style_but_not_code_changes():
    expected = comparable_context({"srv/scaler": "return_value = f'{value}%'"})
    assert comparable_context({"srv/scaler": 'return_value = f"{value}%"'}) == expected
    assert comparable_context({"srv/scaler": "return_value = f'{value + 1}%'"}) != expected


@pytest.mark.parametrize("note", ["# hint", '"""hint"""'])
def test_build_context_rejects_authors_notes(note):
    with pytest.raises(AssertionError, match="hint"):
        comparable_context({"srv/provisioner": f"{note}\nimport os\n"})


@pytest.mark.parametrize("name", ["Dockerfile", "srv/start"])
def test_build_context_compares_non_python_files_exactly(name):
    assert comparable_context({name: "x='a'"}) != comparable_context({name: 'x="a"'})


def test_committed_build_contexts_match_the_runtime_sources():
    """Contexts are generated; a changed program must be regenerated and its image published again."""
    from sregym.service.apps.mattermost import in_house

    for image in in_house.all_images():
        assert comparable_context(in_house.committed_context(image)) == comparable_context(image.context()), (
            f"docker/apps/mattermost/{image.name} is stale: run "
            "`uv run python -m sregym.service.apps.mattermost.in_house` and republish the image"
        )


def test_in_house_pods_pull_the_released_images(app):
    """A fresh cluster has no local build, so every in-house image must be a pinned release."""
    references = {image.reference for image in app.in_house_images()}
    used = set()
    for document in app.render():
        pod = document.get("spec", {}).get("template", {}).get("spec", {})
        for container in [*pod.get("containers", []), *pod.get("initContainers", [])]:
            assert container.get("imagePullPolicy") != "Never", container["name"]
            used.add(container["image"])
    assert references <= used
    for reference in references:
        assert reference.startswith("ghcr.io/sregym/mattermost:") and "@sha256:" in reference, reference


def test_no_pod_installs_anything_when_it_starts(app):
    for document in [*app.render(), *app.provider_documents(), app.customers_document()]:
        pod = document.get("spec", {}).get("template", {}).get("spec", {})
        for container in [*pod.get("containers", []), *pod.get("initContainers", [])]:
            command = " ".join([*container.get("command", []), *container.get("args", [])])
            for installer in ("pip install", "apk add", "apt-get", "curl ", "wget "):
                assert installer not in command, (container["name"], installer)
