"""Each spec path gets its own work folder when ``taskrunner.workspace_dir`` is unset.

A folder named by the spec stem alone, ``<work dir>/<spec stem>``, is one every project's
``TASK.md`` shares: a continued run reads the other project's files, and a repository
one run leaves there makes the next run work in a worktree its end removes. The real
planner, checkpoint, step executor, review and git run; only the model is a stand-in,
doing each step's file work in the folder the runner opened its session in.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import unicodedata
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from taskrunner_helpers import _make_mock_provider, _make_mock_sessions

from conftest import requires_git, requires_symlinks
from kiro_crew import git_coord
from kiro_crew.providers.base import LLMEvent
from kiro_crew.task_models import TaskStatus
from kiro_crew.task_reporter import PROGRESS_FILE, TASK_STATUS_ICONS
from kiro_crew.taskrunner import Task, TaskRunner
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

_PLAN = {
    "steps": [
        {"title": "Write report.txt", "description": "Collect the figures", "depends_on": []},
        {"title": "Write summary.txt", "description": "Sum up report.txt", "depends_on": [1]},
    ]
}

_IDENT = {
    "GIT_AUTHOR_NAME": "runner",
    "GIT_AUTHOR_EMAIL": "runner@example.invalid",
    "GIT_COMMITTER_NAME": "runner",
    "GIT_COMMITTER_EMAIL": "runner@example.invalid",
}


@pytest.fixture(autouse=True)
def _real_git_unwrapped(tmp_path, _floor_monkeypatch):
    """Git runs without the OS sandbox, and never finds a repository above tmp_path."""
    for name, value in {**_IDENT, "GIT_CEILING_DIRECTORIES": str(tmp_path)}.items():
        _floor_monkeypatch.setenv(name, value)
    _floor_monkeypatch.setattr(
        git_coord,
        "sandboxed_spawn_argv",
        lambda argv, *a, **k: (list(argv), dict(os.environ), None),
    )


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=FALLBACK_TIMEOUT_SECS,
    )
    return done.stdout


class Model:
    """Plans two steps; step 1 writes report.txt, step 2 sums it up into summary.txt."""

    def __init__(self, *, use_git: bool = False) -> None:
        self.outage = False  # step 2 and the re-plan both error while it is on
        self.use_git = use_git  # step 1 also runs git init and commits, as told
        self.steps: list[tuple[str, int]] = []
        self.sessions = _make_mock_sessions()
        self.sessions.open_task_session = self._open

    async def _open(self, _parent, key, *, agent=None, cwd=None, **_kw):
        provider = _make_mock_provider()

        async def _stream(prompt: str):
            yield LLMEvent(kind="text_chunk", text=self._answer(key, prompt, cwd))
            yield LLMEvent(kind="complete")

        provider.stream = _stream
        return provider, True, False

    def _answer(self, key: str, prompt: str, cwd: str | None) -> str:
        if key.endswith(":decompose"):
            if "You are a planning agent. A task in the pipeline failed." in prompt:
                raise RuntimeError("model unavailable")
            return json.dumps(_PLAN)
        if key.endswith(":review"):
            return '{"ok": true}'
        step = re.search(r":task(\d+)$", key)
        if not step:  # the after-run lesson turn
            return "[]"
        number = int(step.group(1))
        project = re.search(r"Project: (\w+)", prompt).group(1)
        if number == 2 and self.outage:
            raise RuntimeError("model unavailable")
        folder = Path(cwd)
        self.steps.append((project, number))
        if number == 1:
            (folder / "report.txt").write_text(f"figures of {project}", encoding="utf-8")
            if self.use_git:
                git(folder, "init", "-q", "-b", "main")
                git(folder, "add", "-A")
                git(folder, "commit", "-q", "-m", f"{project}'s work")
        else:
            report = (folder / "report.txt").read_text(encoding="utf-8")
            (folder / "summary.txt").write_text(f"{project} sums up: {report}", encoding="utf-8")
        return "done"


def _runner(model: Model, base: Path) -> TaskRunner:
    base.mkdir(exist_ok=True)
    return TaskRunner(sessions=model.sessions, auto_test=False, work_dir=base)


def _spec(tmp_path: Path, project: str, name: str = "TASK.md") -> Path:
    (tmp_path / project).mkdir(exist_ok=True)
    spec = tmp_path / project / name
    spec.write_text(f"# Report\nProject: {project}\nWrite a report, then sum it up.\n", "utf-8")
    return spec


async def _run_again(runner, task_id, spec_a, model, base):
    return await _runner(model, base).run(spec_a)


async def _retry_from_step_2(runner, task_id, spec_a, model, base):
    await runner.retry_from_task(task_id, 2)
    await runner._tasks[task_id]
    return runner._runs[task_id]


async def _resume(runner, task_id, spec_a, model, base):
    await runner.execute_plan(task_id)
    await runner._tasks[task_id]
    return runner._runs[task_id]


_WAYS = [_run_again, _retry_from_step_2, _resume]


async def _continue_a(tmp_path, way, *, b_name: str | None):
    """a fails at step 2, b's spec runs (unless *b_name* is None), a is continued."""
    model = Model()
    base = tmp_path / "base"
    runner = _runner(model, base)
    assert not runner._workspace_dir
    spec_a = _spec(tmp_path, "alpha")

    model.outage = True
    async with asyncio.timeout(FALLBACK_TIMEOUT_SECS):
        task_id = await runner.start_background(str(spec_a), source="dashboard")
        await runner._tasks[task_id]
    first = runner._runs[task_id]
    assert (first.status, [t.status.value for t in first.tasks]) == ("failed", ["passed", "failed"])
    assert first.branch_name == ""  # not a git folder: no worktree
    model.outage = False

    if b_name:
        async with asyncio.timeout(FALLBACK_TIMEOUT_SECS):
            run_b = await _runner(model, base).run(_spec(tmp_path, "beta", b_name))
        assert run_b.status == "completed"

    model.steps.clear()
    async with asyncio.timeout(FALLBACK_TIMEOUT_SECS):
        run_a = await way(runner, task_id, spec_a, model, base)
    return run_a, model.steps, (Path(run_a.work_dir) / "summary.txt").read_text("utf-8")


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.asyncio
async def test_continuing_after_another_projects_task_md_uses_its_own_files(tmp_path, way):
    run_a, steps, summary = await _continue_a(tmp_path, way, b_name="TASK.md")
    assert run_a.status == "completed"
    assert steps == [("alpha", 2)]
    assert summary == "alpha sums up: figures of alpha", (
        f"{way.__name__}: ran {steps}, work dir {Path(run_a.work_dir).name}/ held the other "
        f"project's file: {summary!r}"
    )


@pytest.mark.parametrize("way", _WAYS)
@pytest.mark.parametrize("b_name", [None, "b.md"])
@pytest.mark.asyncio
async def test_control_no_shared_spec_name_no_mix_up(tmp_path, way, b_name):
    run_a, steps, summary = await _continue_a(tmp_path, way, b_name=b_name)
    assert run_a.status == "completed"
    assert steps == [("alpha", 2)]
    assert summary == "alpha sums up: figures of alpha"


async def _finish(runner: TaskRunner, spec: Path):
    task_id = await runner.start_background(spec, source="chat")
    task = runner._tasks.get(task_id)
    if task is not None:
        async with asyncio.timeout(FALLBACK_TIMEOUT_SECS):
            await task
    return runner._runs[task_id]


@requires_git
@pytest.mark.parametrize("second", ["project-b", "project-a"], ids=["other-project", "same-spec"])
@pytest.mark.asyncio
async def test_a_repository_a_run_left_is_not_taken_for_the_users(tmp_path, second):
    """A later run's files stay on disk, not only on a branch of an earlier run's repository."""
    model = Model(use_git=True)
    base = tmp_path / "base"
    first = await _finish(_runner(model, base), _spec(tmp_path, "project-a"))
    assert first.status == "completed", first.error
    assert first.branch_name == ""
    assert git(Path(first.work_dir), "rev-parse", "--show-toplevel").strip() == first.work_dir

    model.use_git = False
    spec = _spec(tmp_path, second)
    spec.write_text(spec.read_text("utf-8").replace("project", "again"), "utf-8")
    second_run = await _finish(_runner(model, base), spec)
    assert second_run.status == "completed", second_run.error
    assert second_run.branch_name == ""
    assert (Path(second_run.work_dir) / "summary.txt").is_file()


@pytest.mark.asyncio
async def test_a_spec_whose_runs_used_the_stem_folder_keeps_finding_its_files(tmp_path):
    """An install that ran a spec before each spec path had its own folder."""
    model = Model()
    base = tmp_path / "base"
    spec = _spec(tmp_path, "alpha")
    legacy = base / "TASK"
    legacy.mkdir(parents=True)
    (legacy / "report.txt").write_text("figures of alpha", encoding="utf-8")
    # The checkpoint an earlier run of this spec wrote beside it: step 1 passed.
    passed, failed = TASK_STATUS_ICONS[TaskStatus.PASSED], TASK_STATUS_ICONS[TaskStatus.FAILED]
    (spec.parent / PROGRESS_FILE).write_text(
        f"# Task Progress\n\n**Spec:** `TASK.md`\n\n## Tasks\n\n"
        f"- {passed} **Task 1:** Write report.txt\n- {failed} **Task 2:** Write summary.txt\n",
        encoding="utf-8",
    )

    async with asyncio.timeout(FALLBACK_TIMEOUT_SECS):
        run = await _runner(model, base).run(spec)

    assert run.status == "completed", run.error
    assert model.steps == [("alpha", 2)]
    assert Path(run.work_dir) == legacy
    assert (legacy / "summary.txt").read_text("utf-8") == "alpha sums up: figures of alpha"


@requires_git
@pytest.mark.asyncio
async def test_a_planned_run_resumed_after_its_step_made_a_repository_stays_in_its_folder(
    tmp_path,
):
    """Plan mode's runner-made ``plan_<id>`` folder: a resume must not worktree it."""
    base = tmp_path / "base"
    base.mkdir()
    started = asyncio.Event()
    stopped = False

    async def step1(folder: Path) -> None:
        (folder / "a.txt").write_text("a", encoding="utf-8")
        git(folder, "init", "-q", "-b", "main")
        git(folder, "add", "-A")
        git(folder, "commit", "-q", "-m", "step 1")
        (folder / "untracked.txt").write_text("u", encoding="utf-8")

    async def step2(folder: Path) -> None:
        if not stopped:
            started.set()
            await asyncio.Event().wait()  # until pause() cancels the driver
        (folder / "b.txt").write_text("b", encoding="utf-8")

    sessions = _make_mock_sessions()

    async def open_session(_parent, key, *, agent=None, cwd=None, **_kw):
        provider = _make_mock_provider()

        async def _stream(_prompt):
            if not key.endswith(":review"):
                await {"task1": step1, "task2": step2}[key.rsplit(":", 1)[1]](Path(cwd))
            yield LLMEvent(
                kind="text_chunk", text='{"ok": true}' if key.endswith(":review") else "done"
            )
            yield LLMEvent(kind="complete")

        provider.stream = _stream
        return provider, True, False

    sessions.open_task_session = open_session
    runner = TaskRunner(sessions=sessions, auto_test=False, work_dir=base)
    runner._decompose = AsyncMock(
        side_effect=[
            [
                Task(index=1, title="one", description="d"),
                Task(index=2, title="two", description="d", depends_on=[1]),
            ],
            [],
        ]
    )
    run = await runner.plan("build")
    folder = Path(run.work_dir)

    async def drive(start) -> None:
        async with asyncio.timeout(FALLBACK_TIMEOUT_SECS):
            task_id = await start
            await asyncio.wait({runner._tasks[task_id]})

    first = asyncio.ensure_future(drive(runner.execute_plan(run.task_id)))
    async with asyncio.timeout(FALLBACK_TIMEOUT_SECS):
        await started.wait()
    runner.pause(run.task_id)
    await first
    assert run.status == "paused"
    stopped = True
    await drive(runner.execute_plan(run.task_id))

    assert (run.status, run.branch_name, run.work_dir) == ("completed", "", str(folder))
    assert {p.name for p in folder.iterdir()} >= {"a.txt", "untracked.txt", "b.txt"}


def _folding_same_file(a: Path, b: Path) -> bool:
    """A macOS volume's answer: spellings that differ in case or Unicode form are one file."""
    return _folded(os.path.normpath(a)) == _folded(os.path.normpath(b))


def _folded(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


CAFE_NFC, CAFE_NFD = unicodedata.normalize("NFC", "caf\u00e9"), unicodedata.normalize(
    "NFD", "caf\u00e9"
)


@pytest.mark.parametrize(
    ("listed", "other"),
    [
        ("Proj/TASK.md", "Proj/task.md"),
        ("Proj/TASK.md", "proj/TASK.md"),
        (f"Proj/{CAFE_NFC}.md", f"Proj/{CAFE_NFD}.md"),
    ],
    ids=["file-case", "folder-case", "unicode-form"],
)
def test_two_spellings_of_one_spec_share_a_folder(tmp_path, monkeypatch, listed, other):
    """Simulated macOS volume, which folds case and Unicode form: either spelling opens the spec."""
    from kiro_crew.taskrunner_parts import run_lifecycle

    spec = tmp_path / listed
    spec.parent.mkdir()
    spec.write_text("# Report\n", "utf-8")
    monkeypatch.setattr(run_lifecycle, "_same_file", _folding_same_file)

    first = run_lifecycle._spec_work_dir(tmp_path / "work", spec, [])
    second = run_lifecycle._spec_work_dir(tmp_path / "work", tmp_path / other, [])

    assert second == first


def test_names_that_differ_only_in_case_get_a_folder_per_file(tmp_path):
    """Two specs on a case-sensitive volume, one spec on a case-insensitive one."""
    from kiro_crew.taskrunner_parts import run_lifecycle

    upper, lower = tmp_path / "TASK.md", tmp_path / "task.md"
    upper.write_text("# Upper\n", "utf-8")
    lower.write_text("# Lower\n", "utf-8")
    files = 1 if os.path.samefile(upper, lower) else 2

    folders = {run_lifecycle._spec_work_dir(tmp_path / "work", p, []) for p in (upper, lower)}

    assert len(folders) == files


@requires_symlinks
@pytest.mark.parametrize("earlier_run", ["checkpoint", "registry"])
def test_a_linked_spec_keeps_the_stem_folder_its_earlier_runs_used(tmp_path, earlier_run):
    """``proj/TASK.md`` linked to ``specs/login-fix.md`` ran in ``<work dir>/TASK``."""
    from kiro_crew.taskrunner_parts import run_lifecycle

    target = tmp_path / "specs" / "login-fix.md"
    target.parent.mkdir()
    target.write_text("# Report\n", "utf-8")
    spec = tmp_path / "proj" / "TASK.md"
    spec.parent.mkdir()
    spec.symlink_to(target)
    legacy = tmp_path / "work" / "TASK"
    legacy.mkdir(parents=True)
    earlier: list[tuple[str, str]] = []
    if earlier_run == "checkpoint":
        passed = TASK_STATUS_ICONS[TaskStatus.PASSED]
        (spec.parent / PROGRESS_FILE).write_text(
            f"# Task Progress\n\n## Tasks\n\n- {passed} **Task 1:** One\n", "utf-8"
        )
    else:
        earlier.append((str(spec), str(legacy)))

    assert run_lifecycle._spec_work_dir(tmp_path / "work", spec, earlier) == legacy


def test_a_spec_run_as_another_case_on_main_keeps_its_registry_folder(tmp_path, monkeypatch):
    """Simulated macOS volume: main ran ``task.md`` in ``work/task``; ``TASK.md`` finds it."""
    from kiro_crew.taskrunner_parts import run_lifecycle

    spec = tmp_path / "proj" / "TASK.md"
    spec.parent.mkdir()
    spec.write_text("# Report\n", "utf-8")
    ran_in = tmp_path / "work" / "task"
    ran_in.mkdir(parents=True)
    monkeypatch.setattr(run_lifecycle, "_same_file", _folding_same_file)
    # The volume opens work/TASK for work/task, which this one cannot show.
    monkeypatch.setattr(Path, "is_dir", lambda p: _folded(str(p)) == _folded(str(ran_in)))
    earlier = [(str(tmp_path / "proj" / "task.md"), str(ran_in))]

    assert (
        run_lifecycle._spec_work_dir(tmp_path / "work", spec, earlier) == tmp_path / "work" / "TASK"
    )
