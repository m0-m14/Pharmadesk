"""Static contract tests for the Windows packaging inputs.

These do not run an installer.  They protect the data-safety decisions that a
future rebuild could accidentally break (data deletion, console window,
missing templates, wrong install scope).
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"


def _iss() -> str:
    return (PACKAGING / "pharmadesk.iss").read_text(encoding="utf-8")


def _spec(name: str) -> str:
    return (PACKAGING / name).read_text(encoding="utf-8")


def test_installer_uses_programdata_only_for_data() -> None:
    text = _iss()
    assert "{commonappdata}\\PharmaDesk" in text
    assert "{#BuildDir}\\*" in text and 'DestDir: "{app}"' in text
    assert "DefaultDirName={pf}\\PharmaDesk" in text


def test_installer_never_deletes_customer_data() -> None:
    text = _iss().upper()
    assert "[UNINSTALLDELETE]" not in text
    assert "DELETETREE" not in text
    assert "DELETEFILE" not in text
    assert "REMOVEDIR" not in text


def test_installer_metadata_and_scope() -> None:
    text = _iss()
    assert '#define AppVersion "0.1.0"' in text
    assert "PrivilegesRequired=admin" in text
    assert "PrivilegesRequired=lowest" not in text
    assert "PrivilegesRequiredOverridesAllowed" not in text
    assert "AppId={{B8E1D6C2-9F4A-4C1D-8A6E-3D5B7C9E1F42}" in text
    assert "UninstallDisplayIcon={app}\\{#AppExeName}" in text
    assert "UninstallDisplayName=" in text
    assert 'Name: "arabic"; MessagesFile: "compiler:Languages\\Arabic.isl"' in text
    assert "{commonprograms}" in text
    assert "{commondesktop}" in text
    assert "{autoprograms}" not in text
    assert "{localappdata}" not in text


def test_no_elevated_post_install_launch() -> None:
    text = _iss().upper()
    assert "[RUN]" not in text
    # ssPostInstall is used only for the ACL setup callback, never to launch
    # the application from the elevated installer.
    assert "POSTINSTALL" not in text.replace("SSPOSTINSTALL", "")


def test_gui_spec_is_windowed_and_includes_receipt_templates() -> None:
    text = _spec("pharmadesk.spec")
    assert "console=False" in text
    assert 'name="PharmaDesk"' in text
    assert "pharmadesk/printing/templates" in text
    assert "version=str(VERSION_FILE)" in text
    assert "PySide6.QtWebEngineWidgets" in text
    assert "PySide6.QtPdf" in text


def test_acceptance_probe_is_not_the_installed_executable() -> None:
    text = _spec("acceptance.spec")
    assert "console=True" in text
    assert 'name="PharmaDeskAcceptance"' in text
    assert "PharmaDesk.exe" not in text
    entry = _spec("acceptance_entry.py")
    assert "never installed or shipped" in entry


def test_build_dependencies_are_pinned() -> None:
    pinned = (PACKAGING / "requirements-build.txt").read_text(encoding="utf-8")
    assert "pyinstaller==6.22.3" in pinned
    assert "pyinstaller-hooks-contrib==2026.10" in pinned


def test_publisher_trade_name_and_stable_identity() -> None:
    iss = _iss()
    assert '#define AppPublisher "MS PharmaDesk"' in iss
    assert "VersionInfoCompany=MS PharmaDesk" in iss
    assert "VersionInfoProductName=MS PharmaDesk" in iss
    # Identity and paths approved to remain untouched.
    assert "AppId={{B8E1D6C2-9F4A-4C1D-8A6E-3D5B7C9E1F42}" in iss
    assert "AppMutex=Local\\PharmaDeskLauncher" in iss
    assert '#define AppName "PharmaDesk"' in iss
    assert '#define AppExeName "PharmaDesk.exe"' in iss
    assert "DefaultDirName={pf}\\PharmaDesk" in iss
    assert "OutputBaseFilename=PharmaDesk-Setup-{#AppVersion}" in iss
    assert "VersionInfoDescription=PharmaDesk - Arabic pharmacy management" in iss

    version_info = _spec("file_version_info.txt")
    assert "StringStruct('CompanyName', 'MS PharmaDesk')" in version_info
    assert "StringStruct('ProductName', 'MS PharmaDesk')" in version_info
    assert "StringStruct('LegalCopyright', 'PharmaDesk')" in version_info
    assert "StringStruct('OriginalFilename', 'PharmaDesk.exe')" in version_info
    assert (
        "StringStruct('FileDescription', 'PharmaDesk - Arabic pharmacy management')" in version_info
    )


def test_unsigned_build_is_documented() -> None:
    build = _spec("build.ps1")
    assert '"signed": False' in build
    assert '"signature": "none"' in build
    assert "UNSIGNED build" in build
    assert "SignTool" not in build

    readme = (PACKAGING / "README-INSTALL.md").read_text(encoding="utf-8")
    assert "غير موقّعين رقميًا" in readme
    assert "لا تُخفى هذه التحذيرات" in readme
    assert "MS PharmaDesk" in readme


def test_installer_creates_dedicated_pharmadesk_users_group() -> None:
    iss = _iss()
    assert "PharmaDeskUsers" in iss
    assert "localgroup PharmaDeskUsers /add" in iss


def test_installer_prepares_data_folder_acl_for_normal_users() -> None:
    iss = _iss()
    assert "ForceDirectories(Root)" in iss
    assert "icacls.exe" in iss
    assert "/inheritance:r /grant:r" in iss
    assert "S-1-5-32-545:(OI)(CI)M" in iss
    assert "PharmaDeskUsers:(OI)(CI)M" in iss
    assert "S-1-5-32-544:(OI)(CI)F" in iss
    assert "S-1-5-18:(OI)(CI)F" in iss
    assert "S-1-1-0" not in iss
    assert "PreparePharmaDeskDataFolder;" in iss
    assert "if CurStep = ssPostInstall then" in iss
    assert "\\.acl-v2'" in iss
    assert "acl-v2' + #10" in iss


def test_installer_never_combines_inheritance_reset_with_recursive_tree() -> None:
    iss = _iss()
    assert "/inheritance:r" in iss
    assert " /T " in iss
    for line in iss.splitlines():
        if "/inheritance:r" in line and not line.lstrip().startswith(";"):
            assert "/T" not in line, line
        assert not ("/T" in line and "/inheritance:r" in line), line


def test_update_helper_spec_is_windowed_one_file_without_qt_or_database() -> None:
    text = _spec("updater.spec")
    assert "console=False" in text
    assert 'name="PharmaDeskUpdater"' in text
    assert "COLLECT(" not in text
    assert 'ENTRY = ROOT / "packaging" / "updater_entry.py"' in text
    assert 'VERSION_FILE = ROOT / "packaging" / "file_version_info_updater.txt"' in text
    assert "version=str(VERSION_FILE)" in text
    for module in ("PySide6", "shiboken6", "sqlalchemy", "alembic"):
        assert f'"{module}"' in text, module

    entry = _spec("updater_entry.py")
    assert "from pharmadesk.updater.cli import main" in entry
    assert "raise SystemExit(main())" in entry

    info = _spec("file_version_info_updater.txt")
    assert "StringStruct('OriginalFilename', 'PharmaDeskUpdater.exe')" in info
    assert "StringStruct('InternalName', 'PharmaDeskUpdater')" in info
    assert "StringStruct('FileDescription', 'PharmaDesk update helper')" in info
    assert "StringStruct('ProductName', 'MS PharmaDesk')" in info
    assert "PharmaDesk - Arabic pharmacy management" not in info


def test_build_script_compiles_and_manifests_the_update_helper() -> None:
    build = _spec("build.ps1")
    assert '$specUpdater = Join-Path $PSScriptRoot "updater.spec"' in build
    assert "foreach ($file in @($specGui, $specUpdater, $specAcceptance, $iss))" in build
    assert "compiling PharmaDeskUpdater.exe" in build
    assert '--distpath (Join-Path $dist "PharmaDesk")' in build
    assert '$updaterExe = Join-Path $dist "PharmaDesk\\PharmaDeskUpdater.exe"' in build
    assert "if (-not (Test-Path -LiteralPath $updaterExe))" in build
    assert '"updater": {' in build
    assert '"single_file": True' in build
    assert "PharmaDeskUpdater.exe" in build


def test_readme_documents_signed_manual_zip_update_workflow() -> None:
    readme = (PACKAGING / "README-INSTALL.md").read_text(encoding="utf-8")
    assert "## 6.1 التحديث اليدوي الآمن عبر ملف ZIP" in readme
    for fragment in (
        "owner-tools/update_builder/",
        "PharmaDesk-Update-<الإصدار>.zip",
        "update-manifest.json",
        "%PROGRAMDATA%\\PharmaDesk",
        "تحديث البرنامج من ملف ZIP",
        "قبل التأكيد",
        "Ed25519",
        "SHA-256",
        "pre-update-<الإصدار>-<الوقت>.db",
        "PharmaDeskUpdater.exe",
        "rollback",
        "تُستعاد ملفات النسخة",
        "لا تُمس بيانات",
    ):
        assert fragment in readme, fragment


def test_owner_tools_document_update_builder_and_key_isolation() -> None:
    owner_readme = (ROOT / "owner-tools" / "README.md").read_text(encoding="utf-8")
    builder_readme = (ROOT / "owner-tools" / "update_builder" / "README.md").read_text(
        encoding="utf-8"
    )
    for fragment in (
        "update_ed25519_private.key",
        "update_builder/",
        "PharmaDesk-Update-<الإصدار>.zip",
        "ProgramData",
    ):
        assert fragment in owner_readme, fragment
    for fragment in (
        "update_ed25519_private.key",
        "PharmaDesk-Update-<الإصدار>.zip",
        "update-manifest.json",
        "Ed25519",
        "SHA-256",
        "ProgramData",
        "keygen --key-id update-2026",
        "cli.py build",
        "تحديث البرنامج من ملف ZIP",
        "تأكيد التحديث الآن",
        "pre-update-<الإصدار>-<الوقت>.db",
        "PharmaDeskUpdater.exe",
        "rollback",
        "لا يُشحن",
    ):
        assert fragment in builder_readme, fragment


def test_private_update_key_stays_ignored_by_git() -> None:
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "owner-tools/private-keys/" in ignore
    assert "*.key" in ignore
    assert "*.db" in ignore


def test_owner_license_manager_stays_outside_customer_builds() -> None:
    owner_dir = ROOT / "owner-tools"
    gui = owner_dir / "license_manager_gui.py"
    launcher = owner_dir / "Run-License-Manager.bat"
    assert gui.is_file()
    assert launcher.is_file()
    assert ".venv\\Scripts\\python.exe" in launcher.read_text(encoding="utf-8")
    assert "license_manager_gui.py" in launcher.read_text(encoding="utf-8")
    assert list((ROOT / "src").rglob("license_manager_gui.py")) == []
    assert list((ROOT / "src").rglob("*.key")) == []

    build_inputs = (
        "pharmadesk.spec",
        "updater.spec",
        "acceptance.spec",
        "pharmadesk.iss",
        "entrypoint.py",
        "updater_entry.py",
        "acceptance_entry.py",
        "build.ps1",
    )
    for name in build_inputs:
        text = _spec(name)
        for forbidden in (
            "license_manager_gui",
            "Run-License-Manager",
            "owner-tools/private-keys",
            "ed25519_private.key",
            "issued-licenses",
        ):
            assert forbidden not in text, (name, forbidden)

    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "owner-tools/issued-licenses.csv" in ignore

    owner_readme = (owner_dir / "README.md").read_text(encoding="utf-8")
    for fragment in ("license_manager_gui.py", "Run-License-Manager.bat", "issued-licenses.csv"):
        assert fragment in owner_readme
