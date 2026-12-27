"""The README's quick start, applied unchanged to a fresh project, and the wheel's contents.

`tests/quickstart.py` is what CI's package job and the release-candidate workflow run on
a built wheel, installed in a fresh venv and served under uvicorn. These tests run the
parts that need no network, no bus and no server: reading the README, applying it to a
fresh `startproject` with this venv's Django, and checking a wheel's file list.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
import time
import tomllib
import zipfile
from typing import TYPE_CHECKING

import pytest

from tests import quickstart

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

PACKAGING = "acceptance.md#packaging-and-documentation"

# The blocks the quick start has today: an extractor that finds fewer has stopped reading it.
FILES = {
    "mysite/settings.py",
    "mysite/urls.py",
    "chat/topics.py",
    "chat/fragments.py",
    "chat/templates/chat/_messages.html",
    "chat/templates/chat/rooms.html",
    "chat/services.py",
}


def _manage(project: Path, *args: str) -> str:
    # pytest-django exports the test project's settings; manage.py only sets a default.
    env = {name: value for name, value in os.environ.items() if name != "DJANGO_SETTINGS_MODULE"}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "manage.py", *args],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"manage.py {' '.join(args)}:\n{result.stdout}\n{result.stderr}"
    return result.stdout + result.stderr


@pytest.mark.spec(PACKAGING)
@pytest.mark.timeout(90)
def test_the_quick_start_applies_unchanged_and_passes_check(tmp_path: Path) -> None:
    project = quickstart.create_project(sys.executable, tmp_path)

    _manage(project, "makemigrations", "chat")
    _manage(project, "migrate")
    output = _manage(project, "check")
    assert "System check identified no issues" in output
    for placement in quickstart.placements(quickstart.quick_start_blocks(quickstart.README.read_text())):
        written = (project / placement.path).read_text()
        assert quickstart.unelided(placement.text) in written, placement.path
    settings = (project / "mysite" / "settings.py").read_text()
    assert '"BACKEND": "django_live_fragments.backends.pubsub.PubSubBackend"' in settings


@pytest.mark.spec(PACKAGING)
def test_every_quick_start_block_is_placed() -> None:
    blocks = quickstart.quick_start_blocks(quickstart.README.read_text())

    placed = {placement.path for placement in quickstart.placements(blocks)}

    assert placed == FILES


@pytest.mark.spec(PACKAGING)
def test_a_block_with_no_file_to_place_it_in_fails() -> None:
    readme = quickstart.README.read_text().replace(
        "**Declare a topic once**",
        "**A step:**\n\n```python\nfrom chat.models import Room\n```\n\n**Declare a topic once**",
    )

    with pytest.raises(quickstart.QuickStartError, match="no file"):
        quickstart.placements(quickstart.quick_start_blocks(readme))


@pytest.mark.spec(PACKAGING)
def test_the_quick_start_ends_at_the_next_section() -> None:
    readme = quickstart.README.read_text()
    after = readme.replace("## How it works", "## How it works\n\n```python\nraise SystemExit\n```\n")

    assert quickstart.quick_start_blocks(after) == quickstart.quick_start_blocks(readme)


@pytest.mark.spec(PACKAGING)
def test_unelided_names_the_list_it_extends() -> None:
    assert quickstart.unelided('INSTALLED_APPS = [..., "x"]') == 'INSTALLED_APPS = [*INSTALLED_APPS, "x"]'
    assert quickstart.unelided("urlpatterns = [\n    ...,\n    path()\n]") == (
        "urlpatterns = [\n    *urlpatterns,\n    path()\n]"
    )
    assert quickstart.unelided("x = f(...)") == "x = f(...)"


@pytest.mark.spec(PACKAGING)
def test_the_install_line_names_the_project_and_an_extra() -> None:
    pyproject = tomllib.loads((quickstart.ROOT / "pyproject.toml").read_text())

    name, extras = quickstart.install_requirement(quickstart.quick_start_blocks(quickstart.README.read_text()))

    assert name == pyproject["project"]["name"]
    assert extras
    assert set(extras) <= set(pyproject["project"]["optional-dependencies"])


@pytest.mark.spec(PACKAGING)
def test_an_install_line_for_another_project_fails() -> None:
    readme = quickstart.README.read_text().replace('pip install "django-htmx-live-fragments[', 'pip install "other[')

    with pytest.raises(quickstart.QuickStartError, match="pip install"):
        quickstart.install_requirement(quickstart.quick_start_blocks(readme))


def _wheel(path: Path, names: list[str]) -> Path:
    with zipfile.ZipFile(path, "w") as wheel:
        for name in names:
            wheel.writestr(name, "x")
    return path


@pytest.mark.spec(PACKAGING)
def test_a_wheel_with_the_js_asset_and_py_typed_passes(tmp_path: Path) -> None:
    wheel = _wheel(tmp_path / "w.whl", [quickstart.CLIENT_JS, quickstart.PY_TYPED, "django_live_fragments/__init__.py"])

    quickstart.check_wheel(wheel)


@pytest.mark.spec(PACKAGING)
@pytest.mark.parametrize("missing", [quickstart.CLIENT_JS, quickstart.PY_TYPED])
def test_a_wheel_without_the_js_asset_or_py_typed_fails(tmp_path: Path, missing: str) -> None:
    names = [name for name in (quickstart.CLIENT_JS, quickstart.PY_TYPED) if name != missing]
    wheel = _wheel(tmp_path / "w.whl", names)

    with pytest.raises(quickstart.QuickStartError, match=missing):
        quickstart.check_wheel(wheel)


@pytest.mark.spec(PACKAGING)
def test_the_checked_paths_are_the_package_s_own() -> None:
    source = quickstart.ROOT / "src"

    assert (source / quickstart.CLIENT_JS).is_file()
    assert (source / quickstart.PY_TYPED).is_file()


WORKFLOWS = quickstart.ROOT / ".github" / "workflows"


def _job(workflow: str, name: str) -> str:
    """The text of a workflow's job, up to the next job."""
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    match = re.search(rf"^  {name}:\n(.*?)(?=^  \S|\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, f"{workflow} has no `{name}` job"
    return match.group(1)


README_BUS = re.compile(r'ports: \["6379:6379"\]')


@pytest.mark.spec(PACKAGING)
def test_ci_s_package_job_runs_the_checks_on_the_built_wheel() -> None:
    job = _job("ci.yml", "package")

    assert README_BUS.search(job)
    assert re.search(r"run: uv build$", job, re.MULTILINE)
    assert re.search(r"run: uv run .*tests/quickstart\.py wheel dist/\*\.whl$", job, re.MULTILINE)
    assert re.search(r"run: uv run .*tests/quickstart\.py run dist/\*\.whl$", job, re.MULTILINE)
    assert re.search(r"run: uv run .*python tests/licences\.py$", job, re.MULTILINE)


@pytest.mark.spec(PACKAGING)
def test_ci_s_browser_job_runs_the_readme_s_bus() -> None:
    assert README_BUS.search(_job("ci.yml", "browser"))


@pytest.mark.spec(PACKAGING)
def test_the_release_candidate_runs_the_checks_on_the_wheel_from_testpypi() -> None:
    build = _job("release-candidate.yml", "build")
    publish = _job("release-candidate.yml", "publish")
    install = _job("release-candidate.yml", "install")

    assert re.search(r"run: uv build$", build, re.MULTILINE)
    assert re.search(r"run: uv run .*tests/quickstart\.py wheel dist/\*\.whl$", build, re.MULTILINE)
    assert "--publish-url https://test.pypi.org/legacy/" in publish
    assert "--index-url https://test.pypi.org/simple/" in install
    assert "sha256sum --check" in install
    assert README_BUS.search(install)
    assert re.search(r'run: uv run .*tests/quickstart\.py run "from-testpypi/\$WHEEL"$', install, re.MULTILINE)
    assert re.search(r"run: uv run .*python tests/licences\.py$", install, re.MULTILINE)


RELEASE = "release-candidate.yml"
PINNED = re.compile(r"^\S+@[0-9a-f]{40}(?: #.*)?$")
# The jobs that hold the token, with every command each runs.
UPLOADS = {
    "publish": [
        "run: uv publish --trusted-publishing always --publish-url https://test.pypi.org/legacy/ dist/*",
    ],
    "publish-pypi": [
        "run: diff <(cd dist && sha256sum *) <(printf '%s\\n' \"$SUMS\")",
        "run: uv publish --trusted-publishing always dist/*",
    ],
}


def _steps(job: str) -> list[str]:
    """A job's steps, each as its own text."""
    steps = job.split("\n    steps:\n", 1)[1]
    return re.split(r"^      - ", steps, flags=re.MULTILINE)[1:]


def test_only_the_publishing_jobs_of_the_release_candidate_hold_the_token() -> None:
    text = (WORKFLOWS / RELEASE).read_text(encoding="utf-8")
    jobs = text.split("\njobs:\n", 1)

    assert re.search(r"^permissions:\n  contents: read\n\Z", jobs[0], re.MULTILINE)
    assert text.count("id-token") == len(UPLOADS)
    for name in UPLOADS:
        assert re.search(r"^    permissions:\n      id-token: write\n    \S", _job(RELEASE, name), re.MULTILINE), name
    assert "uv build" in _job(RELEASE, "build")
    # `write-all` grants the token without naming it: every other job inherits `contents: read`.
    others = [name for name in re.findall(r"^  (\S+):$", jobs[1], re.MULTILINE) if name not in UPLOADS]
    assert others == ["build", "install"]
    for name in others:
        assert not re.search(r"^    permissions:", _job(RELEASE, name), re.MULTILINE), name


@pytest.mark.parametrize("name", UPLOADS)
def test_a_publishing_job_only_downloads_and_uploads_the_build(name: str) -> None:
    build = _job(RELEASE, "build")
    publish = _job(RELEASE, name)
    steps = _steps(publish)
    uses = [m.group(1) for step in steps if (m := re.match(r"uses: (.*)", step))]
    runs = [step.splitlines()[0] for step in steps if step.startswith("run:")]
    artifact = re.compile(r"^\s+name: (\S+)$", re.MULTILINE)

    assert len(uses) + len(runs) == len(steps), "every step is a pinned action or a one-line command"
    assert all(PINNED.match(action) for action in uses), uses
    assert [action.split("@")[0] for action in uses] == ["actions/download-artifact", "astral-sh/setup-uv"]
    setup_uv = steps[1]
    assert re.search(r'^\s+version: "\d+\.\d+\.\d+"$', setup_uv, re.MULTILINE)
    assert re.search(r"^\s+enable-cache: false$", setup_uv, re.MULTILINE)
    assert re.search(r"^\s+require-checksums: true$", setup_uv, re.MULTILINE)
    assert runs == UPLOADS[name]
    assert not re.search(r"checkout|uvx|pip |uv build|uv run|uv sync", publish)
    assert not re.search(r"^    (container|services):", publish, re.MULTILINE)
    upload = next(step for step in _steps(build) if step.startswith("uses: actions/upload-artifact@"))
    assert PINNED.match(upload.splitlines()[0].removeprefix("uses: "))
    assert artifact.findall(upload) == artifact.findall(steps[0])
    assert re.search(r"^\s+path: dist/$", upload, re.MULTILINE)
    assert re.search(r"^\s+path: dist/$", steps[0], re.MULTILINE)


def test_pypi_gets_a_version_only_after_its_install_from_testpypi() -> None:
    publish = _job(RELEASE, "publish")
    pypi = _job(RELEASE, "publish-pypi")

    assert re.search(r"^    needs: build$", publish, re.MULTILINE)
    assert re.search(r"^    environment: testpypi$", publish, re.MULTILINE)
    assert re.search(r"^    needs: \[build, install\]$", pypi, re.MULTILINE)
    assert re.search(r"^    environment: pypi$", pypi, re.MULTILINE)
    # `if: always()` runs a job whose `needs` failed, and `continue-on-error` hides the failure.
    for name in ("build", "publish", "install", "publish-pypi"):
        assert not re.search(r"^\s+(- )?(if|continue-on-error):", _job(RELEASE, name), re.MULTILINE), name


def _bash(script: str, cwd: Path, **variables: str) -> int:
    """The exit code of a workflow's `run:` script, under the shell GitHub runs it with."""
    command = ["bash", "-e", "-c", script]
    environment = {"PATH": os.environ["PATH"], **variables}
    return subprocess.run(command, cwd=cwd, env=environment, capture_output=True, check=False).returncode  # noqa: S603


def _change(dist: Path) -> None:
    (dist / "p-1.0.tar.gz").write_text("another sdist")


def _add(dist: Path) -> None:
    (dist / "p-1.0-py2-none-any.whl").write_text("a second wheel")


def _drop(dist: Path) -> None:
    (dist / "p-1.0.tar.gz").unlink()


@pytest.mark.parametrize("tamper", [_change, _add, _drop])
def test_pypi_gets_only_the_files_the_build_job_hashed(tamper: Callable[[Path], None], tmp_path: Path) -> None:
    build, pypi = _job(RELEASE, "build"), _job(RELEASE, "publish-pypi")
    assert "      sums: ${{ steps.built.outputs.sums }}\n" in build
    assert "      SUMS: ${{ needs.build.outputs.sums }}\n" in pypi
    hashes = next(step for step in _steps(build) if step.startswith("id: built")).split("run: |\n", 1)[1]
    compare = next(step for step in _steps(pypi) if step.startswith("run:")).splitlines()[0].removeprefix("run: ")
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "p-1.0-py3-none-any.whl").write_text("the wheel")
    (dist / "p-1.0.tar.gz").write_text("the sdist")
    output = tmp_path / "output"

    assert _bash(textwrap.dedent(hashes), tmp_path, GITHUB_OUTPUT=str(output)) == 0
    sums = re.search(r"^sums<<EOF\n(.*?)\nEOF$", output.read_text(), re.MULTILINE | re.DOTALL)
    assert sums
    assert _bash(compare, tmp_path, SUMS=sums[1]) == 0
    tamper(dist)
    assert _bash(compare, tmp_path, SUMS=sums[1]) == 1


def test_the_install_job_checks_the_hash_the_build_job_computed() -> None:
    build = _job(RELEASE, "build")
    install = _job(RELEASE, "install")

    assert re.search(r"^    needs: \[build, publish\]$", install, re.MULTILINE)
    for name in ("wheel", "sha256", "version"):
        assert f"{name}: ${{{{ steps.built.outputs.{name} }}}}" in build
        assert f"{name.upper()}: ${{{{ needs.build.outputs.{name} }}}}" in install


@pytest.mark.spec(PACKAGING)
def test_heartbeats_past_the_deadline_end_the_wait_for_a_refresh() -> None:
    heartbeats = iter([{"event": "heartbeat", "data": ""}] * 3)

    assert not quickstart._refreshed(heartbeats, "chat.messages:1", time.monotonic() - 1)  # noqa: SLF001


@pytest.mark.spec(PACKAGING)
def test_a_refresh_of_the_ref_ends_the_wait() -> None:
    frames = iter([{"event": "heartbeat", "data": ""}, {"event": "refresh", "data": '["chat.messages:1"]'}])

    assert quickstart._refreshed(frames, "chat.messages:1", time.monotonic() + 60)  # noqa: SLF001
