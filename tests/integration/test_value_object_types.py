"""SQLite in-memory contract tests for Money and Quantity persistence types."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, select
from sqlalchemy.dialects.sqlite import dialect

from pharmadesk.domain import (
    MONEY_MAX_STORAGE,
    MONEY_MIN_STORAGE,
    QTY_MAX_STORAGE,
    QTY_MIN_STORAGE,
    InvalidValueTypeError,
    Money,
    NonFiniteValueError,
    Quantity,
    ValueOutOfRangeError,
)
from pharmadesk.infrastructure.persistence import MoneyType, QuantityType

SQLITE_DIALECT = dialect()


@pytest.fixture
def value_table() -> Table:
    metadata = MetaData()
    return Table(
        "value_objects",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("money", MoneyType(), nullable=False),
        Column("quantity", QuantityType(), nullable=False),
        Column("optional_money", MoneyType(), nullable=True),
        Column("optional_quantity", QuantityType(), nullable=True),
    )


def test_bind_uses_exact_integer_storage_units() -> None:
    assert MoneyType().process_bind_param(Money("12.3456"), SQLITE_DIALECT) == 123_456
    assert QuantityType().process_bind_param(Quantity("12.345"), SQLITE_DIALECT) == 12_345


def test_result_reconstructs_the_matching_value_object() -> None:
    money = MoneyType().process_result_value(123_456, SQLITE_DIALECT)
    quantity = QuantityType().process_result_value(12_345, SQLITE_DIALECT)

    assert money == Money("12.3456")
    assert quantity == Quantity("12.345")
    assert type(money) is Money
    assert type(quantity) is Quantity


def test_sqlite_round_trip_preserves_exact_values_and_types(value_table: Table) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    value_table.metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            connection.execute(
                value_table.insert().values(
                    id=1,
                    money=Money("123.4567"),
                    quantity=Quantity("8.125"),
                    optional_money=None,
                    optional_quantity=None,
                )
            )
            row = connection.execute(select(value_table)).one()
    finally:
        engine.dispose()

    assert row.money == Money("123.4567")
    assert row.quantity == Quantity("8.125")
    assert row.optional_money is None
    assert row.optional_quantity is None
    assert type(row.money) is Money
    assert type(row.quantity) is Quantity


def test_sqlite_round_trip_accepts_storage_boundaries(value_table: Table) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    value_table.metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            connection.execute(
                value_table.insert().values(
                    id=1,
                    money=Money.from_storage(MONEY_MAX_STORAGE),
                    quantity=Quantity.from_storage(QTY_MAX_STORAGE),
                )
            )
            connection.execute(
                value_table.insert().values(
                    id=2,
                    money=Money.from_storage(MONEY_MIN_STORAGE),
                    quantity=Quantity.from_storage(QTY_MIN_STORAGE),
                )
            )
            rows = connection.execute(select(value_table).order_by(value_table.c.id)).all()
    finally:
        engine.dispose()

    assert rows[0].money.to_storage() == MONEY_MAX_STORAGE
    assert rows[0].quantity.to_storage() == QTY_MAX_STORAGE
    assert rows[1].money.to_storage() == MONEY_MIN_STORAGE
    assert rows[1].quantity.to_storage() == QTY_MIN_STORAGE


def test_sqlite_stores_the_exact_integer_units(value_table: Table) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    value_table.metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            connection.execute(
                value_table.insert().values(
                    id=1,
                    money=Money("0.3750"),
                    quantity=Quantity("8.125"),
                )
            )
            raw_row = connection.exec_driver_sql(
                "SELECT money, quantity FROM value_objects WHERE id = 1"
            ).one()
    finally:
        engine.dispose()

    assert raw_row.money == 3_750
    assert raw_row.quantity == 8_125


@pytest.mark.parametrize(
    "value",
    [0.1, True, Decimal("NaN"), Decimal("Infinity"), "1.0000", 1],
)
def test_money_type_rejects_non_money_bind_values(value: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        MoneyType().process_bind_param(value, SQLITE_DIALECT)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    [0.1, False, Decimal("NaN"), Decimal("-Infinity"), "1.000", 1],
)
def test_quantity_type_rejects_non_quantity_bind_values(value: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        QuantityType().process_bind_param(value, SQLITE_DIALECT)  # type: ignore[arg-type]


def test_types_reject_each_other_on_binding() -> None:
    with pytest.raises(InvalidValueTypeError):
        MoneyType().process_bind_param(Quantity("1"), SQLITE_DIALECT)  # type: ignore[arg-type]
    with pytest.raises(InvalidValueTypeError):
        QuantityType().process_bind_param(Money("1"), SQLITE_DIALECT)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [0.1, True, "123", Money("1"), Quantity("1")])
def test_money_type_rejects_non_integer_database_values(value: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        MoneyType().process_result_value(value, SQLITE_DIALECT)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [0.1, False, "123", Money("1"), Quantity("1")])
def test_quantity_type_rejects_non_integer_database_values(value: object) -> None:
    with pytest.raises(InvalidValueTypeError):
        QuantityType().process_result_value(value, SQLITE_DIALECT)  # type: ignore[arg-type]


def test_types_reject_out_of_range_database_values() -> None:
    with pytest.raises(ValueOutOfRangeError):
        MoneyType().process_result_value(MONEY_MAX_STORAGE + 1, SQLITE_DIALECT)
    with pytest.raises(ValueOutOfRangeError):
        QuantityType().process_result_value(QTY_MAX_STORAGE + 1, SQLITE_DIALECT)


def test_non_finite_values_are_rejected_before_binding() -> None:
    with pytest.raises(NonFiniteValueError):
        Money(Decimal("NaN"))
    with pytest.raises(NonFiniteValueError):
        Quantity(Decimal("Infinity"))
