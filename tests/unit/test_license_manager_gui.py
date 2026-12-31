"""Tests for the owner-only PySide6 license manager GUI."""

from __future__ import annotations

import csv
import importlib
from datetime import date
from pathlib import Path

import license_manager_gui as gui
import pytest
from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import QApplication

from pharmadesk.application.licensing import decode_and_verify_license
from pharmadesk.domain.ed25519 import generate_seed, public_key_from_seed

keygen = importlib.import_module("keygen")
FIXED_TODAY = date(2026, 12, 1)


@pytest.fixture()
def owner_key(tmp_path: Path) -> tuple[Path, str]:
    seed = generate_seed()
    seed_path = tmp_path / "ed25519_private.key"
    seed_path.write_text(seed.hex() + "\n", encoding="utf-8")
    return seed_path, public_key_from_seed(seed).hex()


def _make_window(
    qtbot: object,
    seed_path: Path,
    public_key_hex: str,
    log_path: Path,
    *,
    today: date = FIXED_TODAY,
) -> gui.LicenseManagerWindow:
    window = gui.LicenseManagerWindow(
        seed_path=seed_path,
        issued_log_path=log_path,
        public_key_hex=public_key_hex,
        today_provider=lambda: today,
    )
    qtbot.addWidget(window)  # type: ignore[attr-defined]
    return window


def _select_plan(window: gui.LicenseManagerWindow, plan: str) -> None:
    index = window.plan_combo.findData(plan)
    assert index >= 0
    window.plan_combo.setCurrentIndex(index)


def _generate(
    window: gui.LicenseManagerWindow,
    *,
    customer: str,
    machine_id: str,
    plan: str,
) -> str:
    window.customer_input.setText(customer)
    window.machine_id_input.setText(machine_id)
    _select_plan(window, plan)
    window.generate_button.click()
    assert window.last_key
    return window.last_key


def test_window_is_rtl_and_exposes_required_controls(
    qtbot: object, owner_key: tuple[Path, str], tmp_path: Path
) -> None:
    seed_path, public_key_hex = owner_key
    window = _make_window(qtbot, seed_path, public_key_hex, tmp_path / "issued.csv")
    assert window.layoutDirection() == Qt.LayoutDirection.RightToLeft
    assert window.tabs.count() == 2
    assert window.tabs.tabText(0) == "إصدار ترخيص"
    assert window.tabs.tabText(1) == "سجل التراخيص الصادرة"
    assert window.paste_button.text() == "لصق"
    assert window.generate_button.text() == "توليد المفتاح"
    assert window.copy_key_button.text() == "نسخ المفتاح"
    assert window.copy_whatsapp_button.text() == "نسخ رسالة جاهزة لواتساب"
    assert window.verify_button.text() == "تحقق من مفتاح"
    plan_labels = [window.plan_combo.itemText(i) for i in range(window.plan_combo.count())]
    assert plan_labels == [
        "سنوي (365 يومًا)",
        "مدة مخصصة (أيام أو تاريخ انتهاء)",
        "دائم (مدى الحياة)",
    ]
    assert window.tier_combo.isEditable()
    assert window.copy_key_button.isEnabled() is False
    assert window.copy_whatsapp_button.isEnabled() is False
    assert window.log_table.columnCount() == 6
    headers = [
        window.log_table.horizontalHeaderItem(i).text()
        for i in range(window.log_table.columnCount())
    ]
    assert headers == list(gui.ISSUED_LOG_COLUMNS)
    window.close()


def test_generate_lifetime_key_verify_copy_and_log(
    qtbot: object, owner_key: tuple[Path, str], tmp_path: Path
) -> None:
    seed_path, public_key_hex = owner_key
    log_path = tmp_path / "issued-licenses.csv"
    window = _make_window(qtbot, seed_path, public_key_hex, log_path)
    customer = "صيدلية النور - فرع المنصورة"
    machine_id = "pd-aaaa-bbbb-cccc-dddd"
    key = _generate(window, customer=customer, machine_id=machine_id, plan=gui.PLAN_LIFETIME)

    assert window.last_plan == gui.PLAN_LIFETIME
    assert window.last_customer == customer
    assert window.last_machine_id == "PD-AAAA-BBBB-CCCC-DDDD"
    assert window.last_expires_at is None
    assert window.key_output.toPlainText() == key
    assert window.copy_key_button.isEnabled() is True
    assert window.copy_whatsapp_button.isEnabled() is True
    assert gui.PERPETUAL_LABEL in window.result_label.text()
    assert "الفئة: lifetime" in window.result_label.text()

    payload = decode_and_verify_license(
        key, public_key=bytes.fromhex(public_key_hex)
    )
    assert payload is not None
    assert payload.customer == customer
    assert payload.machine_id == "PD-AAAA-BBBB-CCCC-DDDD"
    assert payload.tier == "lifetime"
    assert payload.issued_at == FIXED_TODAY.isoformat()
    assert payload.expires_at is None

    dialog = gui.VerifyLicenseDialog(
        public_key_hex,
        initial_key=key,
        today_provider=lambda: FIXED_TODAY,
    )
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]
    dialog.verify_button.click()
    assert dialog.verification_result == payload
    assert dialog.is_expired is False
    assert "صالح" in dialog.result_label.text()
    assert customer in dialog.details_label.text()
    assert "PD-AAAA-BBBB-CCCC-DDDD" in dialog.details_label.text()
    assert gui.PERPETUAL_LABEL in dialog.details_label.text()

    window.copy_key_button.click()
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    assert clipboard.text() == key

    window.copy_whatsapp_button.click()
    message = clipboard.text()
    for fragment in (
        customer,
        gui.PLAN_LABELS[gui.PLAN_LIFETIME],
        gui.PERPETUAL_LABEL,
        "PD-AAAA-BBBB-CCCC-DDDD",
        key,
        "خطوات التفعيل السريعة",
    ):
        assert fragment in message

    raw = log_path.read_text(encoding="utf-8-sig")
    assert key not in raw
    with log_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == list(gui.ISSUED_LOG_COLUMNS)
    assert len(rows) == 2
    assert len(rows[1]) == 6
    assert rows[1] == [
        FIXED_TODAY.isoformat(),
        customer,
        "PD-AAAA-BBBB-CCCC-DDDD",
        gui.PLAN_LIFETIME,
        "دائم",
        key[:24],
    ]
    assert window.log_table.rowCount() == 1
    window.close()


def test_generate_annual_key_and_verify_expiry(
    qtbot: object, owner_key: tuple[Path, str], tmp_path: Path
) -> None:
    seed_path, public_key_hex = owner_key
    window = _make_window(qtbot, seed_path, public_key_hex, tmp_path / "issued.csv")
    customer = "صيدلية الشفاء"
    key = _generate(
        window,
        customer=customer,
        machine_id="PD-1111-2222-3333-4444",
        plan=gui.PLAN_ANNUAL,
    )
    assert window.last_expires_at == "2027-12-01"

    payload = decode_and_verify_license(key, public_key=bytes.fromhex(public_key_hex))
    assert payload is not None
    assert payload.tier == "annual"
    assert payload.issued_at == "2026-12-01"
    assert payload.expires_at == "2027-12-01"

    valid_dialog = gui.VerifyLicenseDialog(
        public_key_hex,
        initial_key=key,
        today_provider=lambda: FIXED_TODAY,
    )
    qtbot.addWidget(valid_dialog)  # type: ignore[attr-defined]
    valid_dialog.verify_button.click()
    assert valid_dialog.verification_result is not None
    assert valid_dialog.is_expired is False
    assert "2027-12-01" in valid_dialog.details_label.text()
    assert "متبقي 365 يوم" in valid_dialog.details_label.text()

    expired_dialog = gui.VerifyLicenseDialog(
        public_key_hex,
        initial_key=key,
        today_provider=lambda: date(2028, 1, 1),
    )
    qtbot.addWidget(expired_dialog)  # type: ignore[attr-defined]
    expired_dialog.verify_button.click()
    assert expired_dialog.verification_result is not None
    assert expired_dialog.is_expired is True
    assert "منتهي الصلاحية" in expired_dialog.result_label.text()
    assert "منتهي منذ 31 يوم" in expired_dialog.details_label.text()
    window.close()


def test_custom_duration_days_and_fixed_date(
    qtbot: object, owner_key: tuple[Path, str], tmp_path: Path
) -> None:
    seed_path, public_key_hex = owner_key
    window = _make_window(qtbot, seed_path, public_key_hex, tmp_path / "issued.csv")

    window.customer_input.setText("صيدلية الاختبار")
    window.machine_id_input.setText("PD-1234-5678-9ABC-DEF0")
    _select_plan(window, gui.PLAN_CUSTOM)
    days_index = window.duration_mode_combo.findData(gui.DURATION_DAYS)
    window.duration_mode_combo.setCurrentIndex(days_index)
    window.days_input.setValue(10)
    window.generate_button.click()
    days_key = window.last_key
    assert window.last_expires_at == "2026-12-11"

    date_index = window.duration_mode_combo.findData(gui.DURATION_DATE)
    window.duration_mode_combo.setCurrentIndex(date_index)
    window.expiry_input.setDate(QDate(2027, 3, 15))
    window.generate_button.click()
    date_key = window.last_key
    assert date_key != days_key
    assert window.last_expires_at == "2027-03-15"

    for key, expires in ((days_key, "2026-12-11"), (date_key, "2027-03-15")):
        payload = decode_and_verify_license(key, public_key=bytes.fromhex(public_key_hex))
        assert payload is not None
        assert payload.expires_at == expires
        assert payload.tier == "standard"

    rows = gui.load_issued_licenses(tmp_path / "issued.csv")
    assert [row.expires_at for row in rows] == ["2026-12-11", "2027-03-15"]
    window.close()


def test_issued_log_search_and_newest_first(
    qtbot: object, owner_key: tuple[Path, str], tmp_path: Path
) -> None:
    seed_path, public_key_hex = owner_key
    log_path = tmp_path / "issued.csv"
    window = _make_window(qtbot, seed_path, public_key_hex, log_path)
    first = _generate(
        window,
        customer="صيدلية النور - فرع المنصورة",
        machine_id="PD-AAAA-BBBB-CCCC-DDDD",
        plan=gui.PLAN_LIFETIME,
    )
    second = _generate(
        window,
        customer="صيدلية الشفاء",
        machine_id="PD-1111-2222-3333-4444",
        plan=gui.PLAN_ANNUAL,
    )
    assert window.log_table.rowCount() == 2
    assert window.log_table.item(0, 1).text() == "صيدلية الشفاء"
    assert window.log_table.item(1, 1).text() == "صيدلية النور - فرع المنصورة"
    assert window.log_table.item(0, 5).text() == second[:24]
    assert window.log_table.item(1, 5).text() == first[:24]
    assert window.log_table.item(0, 3).text() == gui.PLAN_LABELS[gui.PLAN_ANNUAL]
    assert window.log_table.item(1, 3).text() == gui.PLAN_LABELS[gui.PLAN_LIFETIME]
    assert window.log_table.item(1, 4).text() == "دائم"

    window.log_search.setText("الشفاء")
    assert window.log_table.rowCount() == 1
    assert window.log_table.item(0, 1).text() == "صيدلية الشفاء"
    assert "عرض 1 من أصل 2" in window.log_count_label.text()

    window.log_search.setText("bbbb")
    assert window.log_table.rowCount() == 1
    assert window.log_table.item(0, 2).text() == "PD-AAAA-BBBB-CCCC-DDDD"

    window.log_search.setText("لا يوجد")
    assert window.log_table.rowCount() == 0

    window.log_search.setText("")
    assert window.log_table.rowCount() == 2

    raw_bytes = log_path.read_bytes()
    assert raw_bytes.startswith(b"\xef\xbb\xbf")
    assert raw_bytes.count(b"\xef\xbb\xbf") == 1
    assert first.encode("utf-8") not in raw_bytes
    assert second.encode("utf-8") not in raw_bytes
    window.close()


def test_paste_machine_id_normalizes_clipboard(
    qtbot: object, owner_key: tuple[Path, str], tmp_path: Path
) -> None:
    seed_path, public_key_hex = owner_key
    window = _make_window(qtbot, seed_path, public_key_hex, tmp_path / "issued.csv")
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    clipboard.setText("  pd-aaaa-1234-bbbb-5678 \n")
    window.paste_button.click()
    assert window.machine_id_input.text() == "PD-AAAA-1234-BBBB-5678"
    clipboard.setText("   ")
    window.paste_button.click()
    assert "الحافظة فارغة" in window.feedback_label.text()
    window.close()


def test_validation_rejects_bad_input_without_writing_log(
    qtbot: object, owner_key: tuple[Path, str], tmp_path: Path
) -> None:
    seed_path, public_key_hex = owner_key
    log_path = tmp_path / "issued.csv"
    window = _make_window(qtbot, seed_path, public_key_hex, log_path)

    window.generate_button.click()
    assert window.last_key == ""
    assert "اسم العميل" in window.feedback_label.text()

    window.customer_input.setText("صيدلية الاختبار")
    window.generate_button.click()
    assert window.last_key == ""
    assert "بصمة جهاز" in window.feedback_label.text()

    window.machine_id_input.setText("PD-1234")
    window.generate_button.click()
    assert window.last_key == ""
    assert "PD-XXXX-XXXX-XXXX-XXXX" in window.feedback_label.text()

    window.machine_id_input.setText("PD-GGGG-1111-2222-3333")
    window.generate_button.click()
    assert window.last_key == ""
    assert "PD-XXXX-XXXX-XXXX-XXXX" in window.feedback_label.text()

    assert not log_path.exists()
    assert window.log_table.rowCount() == 0
    window.close()


def test_verify_dialog_rejects_empty_and_tampered_keys(
    qtbot: object, owner_key: tuple[Path, str], tmp_path: Path
) -> None:
    seed_path, public_key_hex = owner_key
    window = _make_window(qtbot, seed_path, public_key_hex, tmp_path / "issued.csv")
    key = _generate(
        window,
        customer="صيدلية النور",
        machine_id="PD-AAAA-BBBB-CCCC-DDDD",
        plan=gui.PLAN_ANNUAL,
    )
    dialog = gui.VerifyLicenseDialog(
        public_key_hex,
        today_provider=lambda: FIXED_TODAY,
    )
    qtbot.addWidget(dialog)  # type: ignore[attr-defined]

    dialog.verify_button.click()
    assert dialog.verification_result is None
    assert "أدخل مفتاح" in dialog.result_label.text()

    dialog.key_input.setPlainText("not-a-license-key")
    dialog.verify_button.click()
    assert dialog.verification_result is None
    assert "غير صالح" in dialog.result_label.text()
    assert dialog.details_label.text() == ""

    replacement = "A" if key[-10] != "A" else "B"
    tampered = key[:-10] + replacement + key[-9:]
    assert tampered != key
    dialog.key_input.setPlainText(tampered)
    dialog.verify_button.click()
    assert dialog.verification_result is None
    assert "غير صالح" in dialog.result_label.text()

    dialog.key_input.setPlainText(f"  {key[:20]}\n{key[20:]}  ")
    dialog.verify_button.click()
    assert dialog.verification_result is not None
    assert dialog.verification_result.customer == "صيدلية النور"
    window.close()


def test_keygen_helpers_roundtrip_and_validation(tmp_path: Path) -> None:
    seed = generate_seed()
    public_key_hex = public_key_from_seed(seed).hex()
    key, expires_at = keygen.issue_license_key(
        seed,
        customer="صيدلية النور",
        machine_id="PD-AAAA-BBBB-CCCC-DDDD",
        issued=date(2026, 12, 1),
        days=365,
        tier="annual",
    )
    assert expires_at == "2027-12-01"
    payload = keygen.verify_license_key(key, public_key_hex)
    assert payload is not None
    assert payload.customer == "صيدلية النور"
    assert payload.expires_at == "2027-12-01"
    assert payload.tier == "annual"

    other_public = public_key_from_seed(generate_seed()).hex()
    assert keygen.verify_license_key(key, other_public) is None
    assert keygen.verify_license_key(key, "not-hex") is None
    assert keygen.verify_license_key(key, "00" * 31) is None

    seed_path = tmp_path / "seed.key"
    seed_path.write_text(seed.hex() + "\n", encoding="utf-8")
    assert keygen.load_private_seed(seed_path) == seed

    bad_path = tmp_path / "bad.key"
    bad_path.write_text("xyz", encoding="utf-8")
    with pytest.raises(ValueError):
        keygen.load_private_seed(bad_path)
    with pytest.raises(FileNotFoundError):
        keygen.load_private_seed(tmp_path / "missing.key")

    with pytest.raises(ValueError):
        keygen.issue_license_key(
            seed,
            customer="صيدلية",
            machine_id="PD-AAAA-BBBB-CCCC-DDDD",
            issued=date(2026, 12, 1),
            days=0,
        )


def test_load_issued_licenses_handles_missing_and_corrupt_files(tmp_path: Path) -> None:
    assert gui.load_issued_licenses(tmp_path / "missing.csv") == []
    corrupt = tmp_path / "corrupt.csv"
    corrupt.write_bytes(b"\xff\xfe\x00bad")
    assert gui.load_issued_licenses(corrupt) == []
