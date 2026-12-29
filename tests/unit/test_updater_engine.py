"""Tests for the external update helper engine and CLI (no elevation needed)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from tests.support import (
    DEFAULT_UPDATE_FILES,
    UPDATE_KEY_ID,
    signed_update_package,
    update_keyring,
)

from pharmadesk.application.update_keys import UpdateKeyring
from pharmadesk.domain.update_handshake import (
    HANDSHAKE_FLAG,
    write_update_handshake,
)
from pharmadesk.updater import cli as updater_cli
from pharmadesk.updater.engine import (
    UpdateApplyResult,
    UpdaterExtractionError,
    UpdaterRollbackError,
    UpdaterStartupError,
    UpdaterVerificationError,
    apply_update,
)
from pharmadesk.updater.process import PopenHandle

OLD_FILES: dict[str, bytes] = {
    "PharmaDesk.exe": b"MZ old app",
    "PharmaDeskUpdater.exe": b"MZ old updater",
    "_internal/old.dll": b"old library",
    "_internal/keep.txt": b"old data",
}
UNINSTALLER_FILES: dict[str, bytes] = {
    "unins000.exe": b"MZ uninstaller",
    "unins000.dat": b"uninstaller data",
    "unins000.msg": b"uninstaller messages",
}


@dataclass
class FakeProcess:
    exit_code: int | None = None
    killed: bool = False
    waits: list[float | None] = field(default_factory=list)

    def poll(self) -> int | None:
        return self.exit_code

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.exit_code is not None:
            return self.exit_code
        return 1


def _install(tmp_path: Path) -> Path:
    install = tmp_path / "ProgramFiles" / "PharmaDesk"
    for relative, content in {**OLD_FILES, **UNINSTALLER_FILES}.items():
        target = install / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return install


def _programdata(tmp_path: Path) -> Path:
    root = tmp_path / "ProgramData" / "PharmaDesk"
    for relative, content in {
        "data/pharmadesk.db": b"SQLite format 3\x00 live database",
        "data/pharmadesk.db-wal": b"wal bytes",
        "logs/pharmadesk.log": b"log",
        "backups/pre-update-0.1.0-20261229-101010.db": b"previous backup",
        "tmp/scratch.bin": b"temp",
        ".acl-v2": b"acl-v2\n",
    }.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return root


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _install_snapshot(install: Path) -> dict[str, bytes]:
    return {
        path.relative_to(install).as_posix(): path.read_bytes()
        for path in sorted(install.rglob("*"))
        if path.is_file() and "rollback" not in path.relative_to(install).parts
    }


def test_successful_update_swaps_files_preserves_uninstaller_and_programdata(
    tmp_path: Path,
) -> None:
    install = _install(tmp_path)
    programdata = _programdata(tmp_path)
    programdata_before = _snapshot(programdata)
    package = signed_update_package(tmp_path / "PharmaDesk-Update-0.2.0.zip")
    handshake_root = tmp_path / "handshake"
    handshake_root.mkdir()
    launches: list[tuple[str, list[str], str]] = []
    process = FakeProcess()
    waited: list[tuple[int, float]] = []

    def launcher(exe: Path, args: Any, cwd: Path) -> FakeProcess:
        launches.append((str(exe), list(args), str(cwd)))
        write_update_handshake(Path(args[1]), ok=True, version="0.2.0")
        return process

    result = apply_update(
        package,
        install,
        keyring=update_keyring(),
        expected_sha256=_sha(package),
        expected_version="0.2.0",
        parent_pid=4242,
        wait_for_process=lambda pid, timeout: waited.append((pid, timeout)),
        launch_process=launcher,
        handshake_dir=handshake_root,
    )
    assert result.version == "0.2.0"
    assert result.file_count == len(DEFAULT_UPDATE_FILES)
    assert result.package_sha256 == _sha(package)
    assert result.rollback_removed is True
    assert waited == [(4242, 60.0)]
    assert len(launches) == 1
    assert launches[0][0] == str(install / "PharmaDesk.exe")
    assert launches[0][1][0] == HANDSHAKE_FLAG
    assert Path(launches[0][1][1]).parent == handshake_root
    assert launches[0][2] == str(install)
    assert process.killed is False
    assert not (handshake_root / "startup-handshake.json").exists()

    after = _install_snapshot(install)
    expected = {**DEFAULT_UPDATE_FILES, **UNINSTALLER_FILES}
    assert after == expected
    assert not (install / "_internal" / "old.dll").exists()
    assert not (install / "rollback").exists()
    assert _snapshot(programdata) == programdata_before
    # The helper never touches the signed package or any data folder.
    assert not any("ProgramData" in str(path) for path in install.rglob("*"))


def test_parent_wait_uses_default_wait_timeout_and_custom_timeout(tmp_path: Path) -> None:
    install = _install(tmp_path)
    package = signed_update_package(tmp_path / "pkg.zip")
    handshake_root = tmp_path / "handshake"
    handshake_root.mkdir()
    calls: list[tuple[int, float]] = []

    def launcher(exe: Path, args: Any, cwd: Path) -> FakeProcess:
        write_update_handshake(handshake_root / "startup-handshake.json", ok=True, version="0.2.0")
        return FakeProcess()

    apply_update(
        package,
        install,
        keyring=update_keyring(),
        parent_pid=99,
        wait_timeout=12.5,
        wait_for_process=lambda pid, timeout: calls.append((pid, timeout)),
        launch_process=launcher,
        handshake_dir=handshake_root,
        sleep=lambda _s: None,
    )
    assert calls == [(99, 12.5)]


def test_parent_wait_timeout_and_failure_leave_install_untouched(tmp_path: Path) -> None:
    install = _install(tmp_path)
    before = _install_snapshot(install)
    package = signed_update_package(tmp_path / "pkg.zip")

    def timeout_waiter(pid: int, timeout: float) -> None:
        raise TimeoutError("still running")

    with pytest.raises(UpdaterExtractionError, match="ما زال يعمل"):
        apply_update(
            package,
            install,
            keyring=update_keyring(),
            parent_pid=10,
            wait_for_process=timeout_waiter,
            launch_process=lambda *_a: FakeProcess(),
        )
    assert _install_snapshot(install) == before
    assert not (install / "rollback").exists()

    def failing_waiter(pid: int, timeout: float) -> None:
        raise RuntimeError("access denied")

    with pytest.raises(UpdaterExtractionError, match="انتظار إغلاق"):
        apply_update(
            package,
            install,
            keyring=update_keyring(),
            parent_pid=10,
            wait_for_process=failing_waiter,
            launch_process=lambda *_a: FakeProcess(),
        )
    assert _install_snapshot(install) == before


def test_invalid_install_directory_or_exe_is_rejected(tmp_path: Path) -> None:
    package = signed_update_package(tmp_path / "pkg.zip")
    with pytest.raises(UpdaterExtractionError, match="غير موجود"):
        apply_update(package, tmp_path / "missing", keyring=update_keyring())
    empty_install = tmp_path / "empty-install"
    empty_install.mkdir()
    with pytest.raises(UpdaterExtractionError, match=r"PharmaDesk\.exe"):
        apply_update(package, empty_install, keyring=update_keyring())
    assert list(empty_install.iterdir()) == []


@pytest.mark.parametrize(
    ("expected_sha", "expected_version", "keyring", "match", "exc_type"),
    [
        ("0" * 64, None, update_keyring(), "تعذر التحقق", UpdaterVerificationError),
        (None, "bad", update_keyring(), "المتوقع", UpdaterVerificationError),
        (None, "0.9.0", update_keyring(), "لا يطابق", UpdaterVerificationError),
        (None, None, UpdateKeyring.empty(), "تعذر التحقق", UpdaterVerificationError),
    ],
)
def test_verification_failures_do_not_touch_install(
    tmp_path: Path,
    expected_sha: str | None,
    expected_version: str | None,
    keyring: UpdateKeyring,
    match: str,
    exc_type: type[Exception],
) -> None:
    install = _install(tmp_path)
    before = _install_snapshot(install)
    package = signed_update_package(tmp_path / "pkg.zip")
    with pytest.raises(exc_type, match=match):
        apply_update(
            package,
            install,
            keyring=keyring,
            expected_sha256=expected_sha,
            expected_version=expected_version,
        )
    assert _install_snapshot(install) == before
    assert not (install / "rollback").exists()


def test_existing_rollback_folder_refuses_update_without_changes(tmp_path: Path) -> None:
    install = _install(tmp_path)
    (install / "rollback").mkdir()
    (install / "rollback" / "marker.txt").write_text("old rollback", encoding="utf-8")
    before = _install_snapshot(install)
    package = signed_update_package(tmp_path / "pkg.zip")
    with pytest.raises(UpdaterExtractionError, match="استرجاع سابق"):
        apply_update(package, install, keyring=update_keyring())
    assert _install_snapshot(install) == before
    assert (install / "rollback" / "marker.txt").exists()


def test_real_extraction_failure_rolls_back_previous_files(tmp_path: Path) -> None:
    install = _install(tmp_path)
    before = _install_snapshot(install)
    programdata = _programdata(tmp_path)
    programdata_before = _snapshot(programdata)
    # A package trying to overwrite the preserved uninstaller fails during
    # extraction, which must trigger automatic rollback.
    files = {
        "PharmaDesk.exe": b"MZ new app",
        "PharmaDeskUpdater.exe": b"MZ new updater",
        "unins000.exe": b"colliding new file",
    }
    package = signed_update_package(tmp_path / "collision.zip", files=files)

    with pytest.raises(UpdaterExtractionError, match="تمت استعادة النسخة السابقة"):
        apply_update(package, install, keyring=update_keyring())

    assert _install_snapshot(install) == before
    assert not (install / "rollback").exists()
    assert _snapshot(programdata) == programdata_before


def test_extractor_failure_rolls_back_partial_files(tmp_path: Path) -> None:
    install = _install(tmp_path)
    before = _install_snapshot(install)
    package = signed_update_package(tmp_path / "pkg.zip")

    def failing_extractor(*args: Any, **kwargs: Any) -> Any:
        (install / "PharmaDesk.exe").write_bytes(b"partial new app")
        (install / "stray.dll").write_bytes(b"stray")
        raise RuntimeError("disk full")

    with pytest.raises(UpdaterExtractionError, match="disk full"):
        apply_update(
            package,
            install,
            keyring=update_keyring(),
            extractor=failing_extractor,
        )
    assert _install_snapshot(install) == before
    assert not (install / "stray.dll").exists()
    assert not (install / "rollback").exists()


def test_rollback_failure_preserves_rollback_folder_and_reports_path(tmp_path: Path) -> None:
    install = _install(tmp_path)
    package = signed_update_package(tmp_path / "pkg.zip")

    def destructive_extractor(*args: Any, **kwargs: Any) -> Any:
        import shutil

        shutil.rmtree(install / "rollback")
        (install / "PharmaDesk.exe").write_bytes(b"partial")
        raise RuntimeError("boom")

    with pytest.raises(UpdaterRollbackError, match="مجلد الاسترجاع محفوظ"):
        apply_update(
            package,
            install,
            keyring=update_keyring(),
            extractor=destructive_extractor,
        )


def _run_startup_failure(
    tmp_path: Path,
    *,
    exit_code: int | None = None,
    marker_ok: bool | None = None,
    marker_message: str = "",
    timeout: float = 45.0,
    monotonic_values: list[float] | None = None,
    relaunch_old: bool = True,
    launcher_error: Exception | None = None,
) -> tuple[
    UpdaterStartupError,
    FakeProcess | None,
    list[tuple[str, list[str]]],
    list[float],
    Path,
    dict[str, bytes],
]:
    install = _install(tmp_path)
    before = _install_snapshot(install)
    package = signed_update_package(tmp_path / "pkg.zip")
    handshake_root = tmp_path / "handshake"
    handshake_root.mkdir()
    process = FakeProcess(exit_code=exit_code)
    launches: list[tuple[str, list[str]]] = []
    sleeps: list[float] = []
    values = iter(monotonic_values or [0.0] * 10)

    def launcher(exe: Path, args: Any, cwd: Path) -> FakeProcess:
        launches.append((str(exe), list(args)))
        if len(launches) == 1 and launcher_error is not None:
            raise launcher_error
        if len(launches) == 1 and marker_ok is not None:
            write_update_handshake(
                handshake_root / "startup-handshake.json",
                ok=marker_ok,
                version="0.2.0",
                message=marker_message,
            )
        return process

    with pytest.raises(UpdaterStartupError) as caught:
        apply_update(
            package,
            install,
            keyring=update_keyring(),
            launch_process=launcher,
            handshake_dir=handshake_root,
            startup_timeout=timeout,
            relaunch_old=relaunch_old,
            sleep=sleeps.append,
            monotonic=lambda: next(values, 1000.0),
        )
    return caught.value, process, launches, sleeps, handshake_root, before


def test_startup_handshake_false_kills_process_rolls_back_and_relaunches_old(
    tmp_path: Path,
) -> None:
    install = _install(tmp_path)
    programdata = _programdata(tmp_path)
    programdata_before = _snapshot(programdata)
    error, process, launches, _sleeps, handshake_root, before = _run_startup_failure(
        tmp_path, marker_ok=False, marker_message="قاعدة البيانات تالفة"
    )
    message = str(error)
    assert "فشل بدء تشغيل الإصدار الجديد" in message
    assert "قاعدة البيانات تالفة" in message
    assert "تمت استعادة النسخة السابقة" in message
    assert error.exit_code == 4
    assert process is not None and process.killed is True
    assert process.waits == [5.0]
    assert len(launches) == 2
    assert launches[1] == (str(install / "PharmaDesk.exe"), [])
    assert _install_snapshot(install) == before
    assert not (install / "rollback").exists()
    assert not (handshake_root / "startup-handshake.json").exists()
    assert _snapshot(programdata) == programdata_before


def test_new_process_exiting_without_handshake_rolls_back(tmp_path: Path) -> None:
    install = _install(tmp_path)
    error, process, launches, _sleeps, _hs, before = _run_startup_failure(
        tmp_path, exit_code=7
    )
    assert "رمز الخروج 7" in str(error)
    assert "تمت استعادة النسخة السابقة" in str(error)
    assert process is not None and process.killed is False
    assert len(launches) == 2
    assert _install_snapshot(install) == before
    assert not (install / "rollback").exists()


def test_new_process_timeout_rolls_back_and_does_not_relaunch_when_disabled(
    tmp_path: Path,
) -> None:
    install = _install(tmp_path)
    error, process, launches, sleeps, _hs, before = _run_startup_failure(
        tmp_path,
        timeout=5.0,
        monotonic_values=[0.0, 0.0, 6.0],
        relaunch_old=False,
    )
    assert "المهلة المحددة" in str(error)
    assert "(5 ثانية)" in str(error)
    assert process is not None and process.killed is True
    assert len(launches) == 1
    assert sleeps and sleeps[0] <= 5.0
    assert _install_snapshot(install) == before
    assert not (install / "rollback").exists()


def test_launcher_exception_rolls_back_and_still_tries_old_relaunch(tmp_path: Path) -> None:
    install = _install(tmp_path)
    error, _process, launches, _sleeps, _hs, before = _run_startup_failure(
        tmp_path,
        launcher_error=OSError("cannot start exe"),
        relaunch_old=True,
    )
    assert "تعذر تشغيل إصدار البرنامج الجديد" in str(error)
    assert "cannot start exe" in str(error)
    assert len(launches) == 2  # second launch is the old version after rollback
    assert _install_snapshot(install) == before
    assert not (install / "rollback").exists()


def test_default_temp_handshake_root_is_owned_and_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = _install(tmp_path)
    package = signed_update_package(tmp_path / "pkg.zip")
    created_root = tmp_path / "owned-handshake"
    created_root.mkdir()

    def fake_mkdtemp(prefix: str = "") -> str:
        assert prefix.startswith("pharmadesk-update-")
        return str(created_root)

    monkeypatch.setattr("pharmadesk.updater.engine.tempfile.mkdtemp", fake_mkdtemp)

    def launcher(exe: Path, args: Any, cwd: Path) -> FakeProcess:
        write_update_handshake(
            Path(args[1]), ok=True, version="0.2.0"
        )
        return FakeProcess()

    result = apply_update(
        package,
        install,
        keyring=update_keyring(),
        launch_process=launcher,
        monotonic=lambda: 0.0,
    )
    assert result.rollback_removed is True
    assert not created_root.exists()


def test_missing_handshake_dir_creation_failure_rolls_back(
    tmp_path: Path,
) -> None:
    install = _install(tmp_path)
    before = _install_snapshot(install)
    package = signed_update_package(tmp_path / "pkg.zip")
    # Point handshake_dir at an existing *file* so the directory check fails.
    bad_handshake = tmp_path / "not-a-directory"
    bad_handshake.write_text("file", encoding="utf-8")
    with pytest.raises(UpdaterStartupError, match="مجلد مصافحة"):
        apply_update(
            package,
            install,
            keyring=update_keyring(),
            handshake_dir=bad_handshake,
        )
    assert _install_snapshot(install) == before
    assert not (install / "rollback").exists()

    # A missing handshake directory is rejected too; the elevated helper must
    # never create it on behalf of the de-elevated app.
    missing_handshake = tmp_path / "missing-handshake"
    with pytest.raises(UpdaterStartupError, match="مجلد مصافحة"):
        apply_update(
            package,
            install,
            keyring=update_keyring(),
            handshake_dir=missing_handshake,
        )
    assert not missing_handshake.exists()
    assert _install_snapshot(install) == before
    assert not (install / "rollback").exists()


def test_launch_desktop_process_hides_helper_pyinstaller_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from pharmadesk.updater import windows as updater_windows

    captured: dict[str, Any] = {}

    class FakePopen:
        def __init__(self, argv: list[str], *, cwd: str) -> None:
            captured["argv"] = argv
            captured["cwd"] = cwd
            captured["env"] = dict(os.environ)

    def fake_popen(argv: Any, *, cwd: str) -> FakePopen:
        return FakePopen(list(argv), cwd=cwd)

    monkeypatch.setattr(updater_windows.sys, "platform", "win32")
    monkeypatch.setattr(updater_windows, "is_admin", lambda: False)
    monkeypatch.setattr(updater_windows.subprocess, "Popen", fake_popen)
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", r"C:\Temp\_MEI123")
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", r"C:\Temp\PharmaDeskUpdater.exe")
    monkeypatch.setenv("_PYI_PARENT_PROCESS_LEVEL", "1")
    monkeypatch.delenv("PYINSTALLER_RESET_ENVIRONMENT", raising=False)

    exe = tmp_path / "PharmaDesk.exe"
    updater_windows.launch_desktop_process(
        exe, ["--update-handshake", str(tmp_path / "hs.json")], tmp_path
    )

    child_env = captured["env"]
    assert captured["argv"] == [
        str(exe),
        "--update-handshake",
        str(tmp_path / "hs.json"),
    ]
    assert captured["cwd"] == str(tmp_path)
    assert "_PYI_APPLICATION_HOME_DIR" not in child_env
    assert "_PYI_ARCHIVE_FILE" not in child_env
    assert "_PYI_PARENT_PROCESS_LEVEL" not in child_env
    assert child_env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    # The helper's own process environment is restored after launching.
    assert os.environ["_PYI_ARCHIVE_FILE"] == r"C:\Temp\PharmaDeskUpdater.exe"
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in os.environ


def test_popen_handle_wraps_real_process() -> None:
    import subprocess
    import sys

    proc = subprocess.Popen(
        [sys.executable, "-c", "raise SystemExit(3)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    handle = PopenHandle(proc)
    assert handle.pid == proc.pid
    assert handle.wait(timeout=10.0) == 3
    assert handle.poll() == 3
    handle.kill()  # already exited: safe no-op


# ------------------------------------------------------------------------- CLI
def test_cli_main_passes_arguments_and_returns_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    shown: list[tuple[str, str]] = []

    def fake_apply(package: Path, install: Path, **kwargs: Any) -> UpdateApplyResult:
        calls.append({"package": package, "install": install, **kwargs})
        return UpdateApplyResult(
            version="0.2.0", file_count=3, package_sha256="a" * 64, rollback_removed=True
        )

    code = updater_cli.main(
        [
            "--package",
            str(tmp_path / "p.zip"),
            "--sha256",
            "a" * 64,
            "--version",
            "0.2.0",
            "--install-dir",
            str(tmp_path / "install"),
            "--parent-pid",
            "123",
            "--wait-timeout",
            "2.5",
            "--startup-timeout",
            "3.5",
            "--handshake-dir",
            str(tmp_path / "handshake"),
        ],
        apply_fn=fake_apply,
        shower=lambda title, message: shown.append((title, message)),
        keyring=update_keyring(),
    )
    assert code == 0
    assert shown == []
    assert len(calls) == 1
    call = calls[0]
    assert call["package"] == tmp_path / "p.zip"
    assert call["install"] == tmp_path / "install"
    assert call["expected_sha256"] == "a" * 64
    assert call["expected_version"] == "0.2.0"
    assert call["parent_pid"] == 123
    assert call["wait_timeout"] == 2.5
    assert call["startup_timeout"] == 3.5
    assert call["handshake_dir"] == str(tmp_path / "handshake")
    assert call["keyring"].key_ids == (UPDATE_KEY_ID,)

    calls.clear()
    updater_cli.main(
        [
            "--package",
            "p.zip",
            "--sha256",
            "b" * 64,
            "--version",
            "0.2.0",
            "--install-dir",
            "install",
            "--parent-pid",
            "0",
        ],
        apply_fn=fake_apply,
        shower=lambda title, message: shown.append((title, message)),
        keyring=update_keyring(),
    )
    assert calls[0]["parent_pid"] is None
    assert calls[0]["handshake_dir"] is None


def test_cli_main_reports_updater_errors_and_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shown: list[tuple[str, str]] = []
    argv = [
        "--package",
        "p.zip",
        "--sha256",
        "a" * 64,
        "--version",
        "0.2.0",
        "--install-dir",
        "install",
    ]

    def fail_verification(*args: Any, **kwargs: Any) -> Any:
        raise UpdaterVerificationError("توقيع غير صالح")

    code = updater_cli.main(
        argv,
        apply_fn=fail_verification,
        shower=lambda t, m: shown.append((t, m)),
        keyring=update_keyring(),
    )
    assert code == 2
    assert shown[-1] == (updater_cli.PROGRAM_TITLE, "توقيع غير صالح")

    def fail_startup(*args: Any, **kwargs: Any) -> Any:
        raise UpdaterStartupError("فشل البدء")

    code = updater_cli.main(
        argv,
        apply_fn=fail_startup,
        shower=lambda t, m: shown.append((t, m)),
        keyring=update_keyring(),
    )
    assert code == 4

    def fail_unexpected(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    code = updater_cli.main(
        argv,
        apply_fn=fail_unexpected,
        shower=lambda t, m: shown.append((t, m)),
        keyring=update_keyring(),
    )
    assert code == 1
    assert "حدث خطأ غير متوقع" in shown[-1][1]
    assert "boom" in shown[-1][1]


def test_cli_main_handles_keyring_load_failure_and_bad_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shown: list[tuple[str, str]] = []

    def broken_from_env(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("bad env")

    monkeypatch.setattr(UpdateKeyring, "from_env", classmethod(broken_from_env))
    code = updater_cli.main(
        [
            "--package",
            "p.zip",
            "--sha256",
            "a" * 64,
            "--version",
            "0.2.0",
            "--install-dir",
            "install",
        ],
        shower=lambda t, m: shown.append((t, m)),
    )
    assert code == 3
    assert "تعذر تحميل مفاتيح التحقق" in shown[-1][1]

    assert updater_cli.main([]) == 2


def test_launch_elevated_updater_rejects_missing_helper(tmp_path: Path) -> None:
    from pharmadesk.updater.windows import UpdaterLaunchError, launch_elevated_updater

    with pytest.raises(UpdaterLaunchError, match="غير موجود"):
        launch_elevated_updater(tmp_path / "missing.exe", [], working_dir=tmp_path)


def _sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()
