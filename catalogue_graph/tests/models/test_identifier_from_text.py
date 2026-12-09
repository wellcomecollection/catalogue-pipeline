from models.pipeline.identifier import Identifiable


def test_identifier_from_text_basic() -> None:
    ident = Identifiable.identifier_from_text(
        "History, bananas.", ontology_type="Concept"
    )
    assert ident.source_identifier.value == "history, bananas"
    assert ident.source_identifier.identifier_type.id == "label-derived"
    assert ident.source_identifier.ontology_type == "Concept"


def test_identifier_from_text_unicode_and_case() -> None:
    # Includes accented chars & mixed case; should be lowercased, accents removed.
    label = "Médecine Générale"
    ident = Identifiable.identifier_from_text(label, ontology_type="Concept")
    # Expected: 'medecine generale'
    assert ident.source_identifier.value == "medecine generale"


def test_identifier_from_text_ellipsis_preserved() -> None:
    ident = Identifiable.identifier_from_text("Something...", ontology_type="Concept")
    # Ellipsis is preserved (no trimming inside an ellipsis), matching Scala trimTrailingPeriod
    assert ident.source_identifier.value == "something..."


def test_identifier_from_text_truncation() -> None:
    base = "a" * 300
    ident = Identifiable.identifier_from_text(base, ontology_type="Concept")
    assert len(ident.source_identifier.value) == 255


def test_identifier_from_text_whitespace_and_internal_period() -> None:
    ident = Identifiable.identifier_from_text(
        "  Title. With Period.  ", ontology_type="Concept"
    )
    # Only the final trailing period is trimmed before lower & processing; internal periods remain.
    assert ident.source_identifier.value == "title. with period"


def test_identifier_from_text_removes_whitespace_after_non_ascii_filtered() -> None:
    # Mirrors Scala test: "Miki\u0107, \u017delimir \u0110." -> "mikic, zelimir"
    label = "Miki\u0107, \u017delimir \u0110."
    ident = Identifiable.identifier_from_text(label, ontology_type="Person")
    assert ident.source_identifier.value == "mikic, zelimir"


def test_identifier_from_text_specific_long_truncation_example() -> None:
    # Mirrors Scala truncation test with exact expected truncated output
    label = (
        "National Insurance Act, 1911 : explained, annotated and indexed, with appendices consisting of the Insurance Commissioners' "
        "official explanatory leaflets, Treasury regulations for the joint committee, tables of reserve values and voluntary contributions, "
        "regulations for procedure by the umpire, etc."
    )
    ident = Identifiable.identifier_from_text(label, ontology_type="Organisation")
    expected = (
        "national insurance act, 1911 : explained, annotated and indexed, with appendices consisting of the insurance commissioners' "
        "official explanatory leaflets, treasury regulations for the joint committee, tables of reserve values and voluntary contributions,"
    )
    assert ident.source_identifier.value == expected


def test_identifier_from_text_hashes_a_label_with_no_ascii_characters() -> None:
    # Mirrors the Scala test, so both transformers derive the same value.
    ident = Identifiable.identifier_from_text("測試名字", ontology_type="Person")
    assert (
        ident.source_identifier.value
        == "sha256:24210cee602f64215ab88cd90366fb781bb0659b47074359994958336a5a1fea"
    )


def test_identifier_from_text_keeps_non_ascii_labels_distinct() -> None:
    first = Identifiable.identifier_from_text("測試名字", ontology_type="Person")
    second = Identifiable.identifier_from_text("أسماء تجريبية", ontology_type="Person")
    assert first.source_identifier.value != second.source_identifier.value
    assert second.source_identifier.value.isascii()


def test_identifier_from_text_hash_ignores_unicode_composition() -> None:
    composed = "\u0623\u0633\u0645\u0627\u0621"
    decomposed = "\u0627\u0654\u0633\u0645\u0627\u0621"
    assert composed != decomposed
    assert (
        Identifiable.identifier_from_text(composed, "Person").source_identifier.value
        == Identifiable.identifier_from_text(
            decomposed, "Person"
        ).source_identifier.value
    )


def test_identifier_from_text_hash_ignores_unicode_whitespace() -> None:
    # Java and Python treat these separators differently unless they are normalised.
    expected = Identifiable.identifier_from_text("測試名字", "Person")
    labels = [
        "測試名字.\u00a0",
        "測試名字\u2028",
        "\u200f測試名字",
        "測試名字.\u200f",
    ]
    for label in labels:
        ident = Identifiable.identifier_from_text(label, ontology_type="Person")
        assert ident.source_identifier.value == expected.source_identifier.value


def test_identifier_from_text_hashes_a_lone_surrogate() -> None:
    # Mirrors the Scala test: the surrogate is hashed as "?" in both.
    ident = Identifiable.identifier_from_text("測\ud800", ontology_type="Person")
    assert (
        ident.source_identifier.value
        == "sha256:13299b9ad96dd69047d077393684eea4c405496abe685e017c70ed373d39c01a"
    )


def test_identifier_from_text_blank_label_is_not_hashed() -> None:
    for label in ["", "   ", "."]:
        ident = Identifiable.identifier_from_text(label, ontology_type="Person")
        assert not ident.source_identifier.value.startswith("sha256:")
