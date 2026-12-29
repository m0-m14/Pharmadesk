"""Single-instance guard tests: Windows mutex and entry-point behaviour."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import pharmadesk.__main__ as main_module
from pharmadesk.bootstrap import single_instance
from pharmadesk.domain.update_handshake import read_update_handshake


@pytest.mark.skipif(sys.platform != "win32", reason="Windows named mutex")
def test_named_mutex_blocks_a_second_instance_until_released() -> None:
    name = f"Local\\PharmaDeskTest-{uuid.uuid4().hex}"

    first = single_instance.acquire(name)
    assert first is not None
    assert first.held is True
    try:
        assert single_instance.acquire(name) is None
    finally:
        first.release()

    assert first.held is False
    second = single_instance.acquire(name)
    assert second is not None
    try:
        assert second.held is True
    finally:
        second.release()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows named mutex")
def test_named_mutex_is_shared_across_processes() -> None:
    name = f"Local\\PharmaDeskTest-{uuid.uuid4().hex}"
    project_root = Path(__file__).resolve().parents[2]
    script = (
        "import sys\n"
        "from pharmadesk.bootstrap import single_instance\n"
        "guard = single_instance.acquire(sys.argv[1])\n"
        "assert guard is not None\n"
        "print('ready', flush=True)\n"
        "sys.stdin.readline()\n"
        "guard.release()\n"
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(project_root / "src")
    process = subprocess.Popen(
        [sys.executable, "-c", script, name],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=project_root,
        env=environment,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        assert single_instance.acquire(name) is None
        _, stderr = process.communicate("\n", timeout=20)
        assert process.returncode == 0, stderr
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)

    recovered = single_instance.acquire(name)
    assert recovered is not None
    recovered.release()


def test_main_version_bypasses_the_instance_guard(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["pharmadesk", "--version"])

    def must_not_acquire(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("--version must not acquire the instance mutex")

    monkeypatch.setattr(single_instance, "acquire", must_not_acquire)

    assert main_module.main() == 0
    assert "MS PharmaDesk 0.1.0" in capsys.readouterr().out


def test_main_reports_duplicate_instance_in_offscreen_and_returns_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["pharmadesk"])
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(single_instance, "acquire", lambda *_args, **_kwargs: None)

    def must_not_build() -> object:
        raise AssertionError("duplicate launch must not initialise the application")

    monkeypatch.setattr(main_module, "build_application", must_not_build)

    assert main_module.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "يعمل بالفعل" in captured.err


def test_main_releases_guard_and_closes_container(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeGuard:
        released = False

        def release(self) -> None:
            self.released = True

    class FakeContainer:
        closed = False

        def close(self) -> None:
            self.closed = True

    class FakeRunner:
        def __init__(self, _app: object, _container: object) -> None:
            pass

        def start(self) -> int:
            return 0

    guard = FakeGuard()
    container = FakeContainer()
    monkeypatch.setattr(sys, "argv", ["pharmadesk"])
    monkeypatch.setattr(single_instance, "acquire", lambda *_args, **_kwargs: guard)
    monkeypatch.setattr(main_module, "build_application", lambda: (object(), container))
    monkeypatch.setattr(main_module, "ApplicationRunner", FakeRunner)

    assert main_module.main() == 0
    assert guard.released is True
    assert container.closed is True


def test_main_releases_guard_when_runner_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeGuard:
        released = False

        def release(self) -> None:
            self.released = True

    class FakeContainer:
        closed = False

        def close(self) -> None:
            self.closed = True

    class FailingRunner:
        def __init__(self, _app: object, _container: object) -> None:
            pass

        def start(self) -> int:
            raise RuntimeError("simulated UI crash")

    guard = FakeGuard()
    container = FakeContainer()
    monkeypatch.setattr(sys, "argv", ["pharmadesk"])
    monkeypatch.setattr(single_instance, "acquire", lambda *_args, **_kwargs: guard)
    monkeypatch.setattr(main_module, "build_application", lambda: (object(), container))
    monkeypatch.setattr(main_module, "ApplicationRunner", FailingRunner)

    with pytest.raises(RuntimeError, match="simulated UI crash"):
        main_module.main()
    assert guard.released is True
    assert container.closed is True


def test_main_rejects_handshake_flag_without_a_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["pharmadesk", "--update-handshake"])

    def must_not_acquire(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("invalid arguments must be rejected before the mutex")

    monkeypatch.setattr(single_instance, "acquire", must_not_acquire)

    assert main_module.main() == 1


def test_main_writes_failed_handshake_when_instance_already_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    handshake = tmp_path / "handshake.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["pharmadesk", "--update-handshake", str(handshake)],
    )
    monkeypatch.setattr(single_instance, "acquire", lambda *_args, **_kwargs: None)

    assert main_module.main() == 1
    payload = read_update_handshake(handshake)
    assert payload is not None
    assert payload["ok"] is False
    assert "يعمل بالفعل" in payload["message"]


def test_main_writes_failed_handshake_when_mutex_acquisition_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    handshake = tmp_path / "handshake.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["pharmadesk", "--update-handshake", str(handshake)],
    )

    def fail_acquire(*_args: object, **_kwargs: object) -> object:
        raise single_instance.SingleInstanceError("mutex denied")

    monkeypatch.setattr(single_instance, "acquire", fail_acquire)

    assert main_module.main() == 1
    payload = read_update_handshake(handshake)
    assert payload is not None
    assert payload["ok"] is False
    assert "mutex denied" in payload["message"]


def test_main_writes_failed_handshake_when_build_application_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    handshake = tmp_path / "handshake.json"

    class FakeGuard:
        released = False

        def release(self) -> None:
            self.released = True

    guard = FakeGuard()
    monkeypatch.setattr(
        sys,
        "argv",
        ["pharmadesk", "--update-handshake", str(handshake)],
    )
    monkeypatch.setattr(single_instance, "acquire", lambda *_args, **_kwargs: guard)

    def fail_build() -> object:
        raise RuntimeError("workspace unavailable")

    monkeypatch.setattr(main_module, "build_application", fail_build)

    assert main_module.main() == 1
    assert guard.released is True
    payload = read_update_handshake(handshake)
    assert payload is not None
    assert payload["ok"] is False
    assert "workspace unavailable" in payload["message"]


def test_main_writes_successful_handshake_after_build_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    handshake = tmp_path / "handshake.json"

    class FakeGuard:
        released = False

        def release(self) -> None:
            self.released = True

    class FakeContainer:
        closed = False

        def close(self) -> None:
            self.closed = True

    class FakeRunner:
        def __init__(self, _app: object, _container: object) -> None:
            pass

        def start(self) -> int:
            return 0

    guard = FakeGuard()
    container = FakeContainer()
    monkeypatch.setattr(
        sys,
        "argv",
        ["pharmadesk", "--update-handshake", str(handshake)],
    )
    monkeypatch.setattr(single_instance, "acquire", lambda *_args, **_kwargs: guard)
    monkeypatch.setattr(main_module, "build_application", lambda: (object(), container))
    monkeypatch.setattr(main_module, "ApplicationRunner", FakeRunner)

    assert main_module.main() == 0
    payload = read_update_handshake(handshake)
    assert payload is not None
    assert payload["ok"] is True
    assert payload["version"] == main_module.APP_VERSION
    assert guard.released is True
    assert container.closed is True


def test_main_logs_unwritable_handshake_and_closes_container(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    handshake = blocker / "startup-handshake.json"

    class FakeGuard:
        released = False

        def release(self) -> None:
            self.released = True

    class FakeContainer:
        closed = False

        def close(self) -> None:
            self.closed = True

    class MustNotRun:
        def __init__(self, _app: object, _container: object) -> None:
            raise AssertionError("startup failure must not open the main window")

    guard = FakeGuard()
    container = FakeContainer()
    monkeypatch.setattr(
        sys,
        "argv",
        ["pharmadesk", "--update-handshake", str(handshake)],
    )
    monkeypatch.setattr(single_instance, "acquire", lambda *_args, **_kwargs: guard)
    monkeypatch.setattr(main_module, "build_application", lambda: (object(), container))
    monkeypatch.setattr(main_module, "ApplicationRunner", MustNotRun)

    with caplog.at_level(logging.ERROR):
        assert main_module.main() == 1
    assert guard.released is True
    assert container.closed is True
    messages = [record.getMessage() for record in caplog.records]
    assert any("handshake" in message.lower() for message in messages)
    assert any(str(handshake) in message for message in messages)
