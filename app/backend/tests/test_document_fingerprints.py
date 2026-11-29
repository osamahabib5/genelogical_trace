from pathlib import Path

from document_fingerprints import document_fingerprints, normalize_fingerprint_text
from document_processor import DocumentProcessor
from idempotency import request_fingerprint


def test_fingerprint_normalization_collapses_whitespace_and_applies_nfc():
    assert normalize_fingerprint_text("  Cafe\u0301\tfamily\r\nhistory  ") == (
        "Café family history"
    )
    assert normalize_fingerprint_text("Smith, Jr. 1901") != normalize_fingerprint_text(
        "smith, Jr. 1901"
    )


def test_text_fingerprint_ignores_layout_but_byte_hash_does_not(tmp_path, monkeypatch):
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("Ada Lovelace\r\nborn\t1815.", encoding="utf-8")
    second.write_text("Ada   Lovelace born 1815.", encoding="utf-8")
    monkeypatch.setattr(
        DocumentProcessor,
        "process_document",
        staticmethod(lambda path: (Path(path).read_text(encoding="utf-8"), [])),
    )

    first_file_hash, first_text_hash = document_fingerprints(str(first))
    second_file_hash, second_text_hash = document_fingerprints(str(second))

    assert first_file_hash != second_file_hash
    assert first_text_hash == second_text_hash


def test_request_fingerprint_is_stable_for_equivalent_json_objects():
    assert request_fingerprint({"query": "Ada", "include_context": True}) == (
        request_fingerprint({"include_context": True, "query": "Ada"})
    )
    assert request_fingerprint({"query": "Ada"}) != request_fingerprint(
        {"query": "Grace"}
    )
