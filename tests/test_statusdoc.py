"""status.json's format: one definition, checked on read so a newer service's file is never guessed at."""

from watchglass.statusdoc import FORMAT, StatusDocument


def test_round_trip():
    document = StatusDocument(service={"pid": 1}, watches={"w": {}}, problems=["p"])
    assert StatusDocument.from_dict(document.to_dict()) == document
    assert document.to_dict()["format"] == FORMAT


def test_a_document_without_a_format_is_the_original_format():
    assert StatusDocument.from_dict({"service": {"pid": 1}}).service == {"pid": 1}
    assert StatusDocument.format_of({"service": {}}) == 1


def test_a_newer_format_is_not_readable():
    assert StatusDocument.from_dict({"format": FORMAT + 1, "service": {}}) is None
    assert StatusDocument.format_of({"format": FORMAT + 1}) == FORMAT + 1


def test_a_non_document_is_not_readable():
    assert StatusDocument.from_dict(["not", "a", "dict"]) is None
    assert StatusDocument.from_dict({"format": "soon"}) is None
    assert StatusDocument.format_of(None) is None
