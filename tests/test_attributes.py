"""Tests for choosing the output columns with --exclude."""

import pytest

from conftest import DATES
from postprocessing.attributes import (
    DISPLACEMENT_CRLB,
    POINT_ID,
    select_attributes,
)


def _names(excluded=None):
    """Return the selected column names."""
    return [attribute.name for attribute in select_attributes(DATES, excluded)]


def test_default_includes_every_group():
    names = _names()
    assert "mean_velocity" in names
    assert "D20220113" in names
    assert "D20220113_crlb" in names


def test_excluding_a_group_removes_all_its_columns():
    names = _names([DISPLACEMENT_CRLB])
    assert not [name for name in names if name.endswith("_crlb") and name.startswith("D")]
    assert "D20220113" in names


def test_excluding_a_single_column():
    names = _names(["similarity"])
    assert "similarity" not in names
    assert "temporal_coherence" in names


def test_unknown_name_is_an_error():
    with pytest.raises(ValueError, match="not a group or column"):
        _names(["velocity"])


def test_point_id_cannot_be_excluded():
    with pytest.raises(ValueError, match="always written"):
        _names([POINT_ID])
