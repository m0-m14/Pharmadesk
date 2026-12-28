# ADR-0004: PySide6 with Qt Widgets and enforced Arabic RTL

- **Status:** Accepted
- **Date:** 2026-10-23
- **Related:** D-03, D-14, OD-07, OD-10

## Context

The UI is the product for pharmacy staff: it must be fast, keyboard-friendly, Arabic-first, and usable
by cashiers under pressure. Two Qt UI technologies are viable: Widgets (mature, dense, quick to build)
and QML/Qt Quick (modern, animated, but heavier for data-entry tables and RTL text fields). The host and
likely customer machines run Windows with an English locale, so RTL must never be inherited from the OS.

## Decision

- Use **PySide6 with Qt Widgets** (LGPL).
- Force `QApplication.setLayoutDirection(Qt.RightToLeft)` for the whole application; individual widgets
  do not opt in per screen.
- All user-facing strings are Arabic and live in one place (`resources/locale/ar.json` plus constants);
  no hard-coded Arabic in widgets.
- Western digits by default; accept Arabic-Indic input and normalize before parsing (D-14).
- Typography: bundle an OFL-licensed Arabic font rather than relying on customer fonts (OD-07).
- Barcode scanners are treated as keyboard-wedge devices; the POS screen has a global scan handler.
- Long operations never run on the UI thread; they use workers with progress signals.
- No business logic in slots or models; screens call one use case and render the result.

## Consequences

**Positive**
- Fast to build dense, keyboard-first screens; predictable behaviour on Windows.
- Mature RTL support and printing integration.
- Easier for a solo developer to maintain than QML + Python hybrids.

**Negative**
- Dated look unless styled; requires a QSS theme.
- Bidi edge cases in inputs need explicit testing.
- Widgets are less flexible for animation-heavy screens (not needed for POS).

## Alternatives considered

1. **QML/Qt Quick** — better visuals, but higher complexity, weaker table/data-entry ergonomics, and
   more RTL uncertainty for Arabic text input.
2. **Tkinter** — insufficient RTL and printing support.
3. **Web UI wrapped in a desktop shell** — contradicts the fully offline, single-process desktop
   requirement and adds attack surface.

## Verification

`pytest-qt` smoke tests assert `layoutDirection() == Qt.RightToLeft`, that every screen constructs with
an empty database, and that the Arabic font is available with all required glyphs.
