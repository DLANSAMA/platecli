"""Unit tests for the shared file catalog model (bambu_cli.catalog)."""

from __future__ import annotations

import pytest

from bambu_cli.catalog import (
    CatalogEntry,
    FileCatalog,
    format_byte_size,
    format_catalog_entry,
)


def _sample_catalog() -> FileCatalog:
    return FileCatalog(
        source="https://www.printables.com/model/123-box",
        source_kind="printables",
        title="Storage Box",
        entries=(
            CatalogEntry(index=1, name="body.stl", format="stl", size_bytes=2048, is_default=True, file_id="1"),
            CatalogEntry(index=2, name="lid.stl", format="stl", size_bytes=512, is_default=False, file_id="2"),
            CatalogEntry(index=3, name="insert.step", format="step", size_bytes=4096, is_default=False, file_id="3"),
        ),
    )


def _zip_catalog() -> FileCatalog:
    return FileCatalog(
        source="/tmp/parts.zip",
        source_kind="zip",
        entries=(
            CatalogEntry(
                index=1,
                name="part.stl",
                format="stl",
                size_bytes=3000,
                is_default=True,
                archive_path="v1/part.stl",
            ),
            CatalogEntry(
                index=2,
                name="part.stl",
                format="stl",
                size_bytes=1500,
                is_default=False,
                archive_path="v2/part.stl",
            ),
            CatalogEntry(
                index=3,
                name="clip.obj",
                format="obj",
                size_bytes=800,
                is_default=False,
                archive_path="clip.obj",
            ),
        ),
    )


def test_format_byte_size():
    assert format_byte_size(0) == "0 B"
    assert format_byte_size(-5) == "0 B"
    assert format_byte_size(512) == "512 B"
    assert format_byte_size(2048) == "2 KB"
    assert format_byte_size(2 * 1024 * 1024 + 512 * 1024) == "2.5 MB"


def test_format_catalog_entry_marks_default_and_nested_path():
    default_entry = CatalogEntry(index=1, name="body.stl", format="stl", size_bytes=2048, is_default=True)
    assert format_catalog_entry(default_entry) == "body.stl (STL, 2 KB) [default]"

    nested_entry = CatalogEntry(
        index=2,
        name="lid.stl",
        format="stl",
        size_bytes=512,
        is_default=False,
        archive_path="parts/lid.stl",
    )
    assert format_catalog_entry(nested_entry) == "parts/lid.stl (STL, 512 B)"
    assert nested_entry.selector_value() == "parts/lid.stl"
    assert default_entry.selector_value() == "body.stl"
    assert nested_entry.to_dict()["archive_path"] == "parts/lid.stl"
    assert "archive_path" not in default_entry.to_dict()


def test_select_default_when_selector_none_or_blank():
    cat = _sample_catalog()
    assert cat.select(None).name == "body.stl"
    assert cat.select("").name == "body.stl"
    assert cat.select("   ").name == "body.stl"


def test_select_by_1_based_index_int_and_str():
    cat = _sample_catalog()
    assert cat.select(2).name == "lid.stl"
    assert cat.select("3").name == "insert.step"


def test_select_by_name_exact_and_case_insensitive():
    cat = _sample_catalog()
    assert cat.select("lid.stl").index == 2
    assert cat.select("INSERT.STEP").index == 3


def test_select_by_archive_path_disambiguates_duplicate_basenames():
    cat = _zip_catalog()
    assert cat.select("v2/part.stl").index == 2
    assert cat.select("V1\\part.stl").index == 1
    assert cat.select("./v2/part.stl").index == 2
    assert cat.select("clip.obj").index == 3

    with pytest.raises(ValueError, match="matches multiple files"):
        cat.select("part.stl")
    with pytest.raises(ValueError, match="matches multiple files"):
        cat.select("PART.STL")


def test_select_errors_list_available_files():
    cat = _sample_catalog()
    with pytest.raises(ValueError) as exc_missing:
        cat.select("missing.stl")
    msg = str(exc_missing.value)
    assert "missing.stl" in msg
    assert "body.stl" in msg
    assert "lid.stl" in msg
    assert "insert.step" in msg

    with pytest.raises(ValueError, match="out of range"):
        cat.select(0)
    with pytest.raises(ValueError, match="out of range"):
        cat.select("99")
    with pytest.raises(ValueError, match="Invalid file selector"):
        cat.select(True)


def test_select_on_empty_catalog_raises():
    empty = FileCatalog(source="x.zip", source_kind="zip", entries=())
    assert empty.default_entry is None
    with pytest.raises(ValueError, match="No supported model"):
        empty.select(None)
