import pytest
from folio_inventory.decode import decode_records


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            '{"instanceId": "a"}{"instanceId": "b"}',
            [{"instanceId": "a"}, {"instanceId": "b"}],
        ),
        (
            '{"instanceId": "a"}\n{"instanceId": "b"}\n',
            [{"instanceId": "a"}, {"instanceId": "b"}],
        ),
        ('[{"instanceId": "a"}]', [{"instanceId": "a"}]),
        ('{"instanceId": "a"}', [{"instanceId": "a"}]),
        ("", []),
        ("  \n", []),
    ],
    ids=["streamed", "newline-delimited", "array", "single", "empty", "blank"],
)
def test_decodes_every_shape_the_endpoint_sends(
    text: str, expected: list[dict]
) -> None:
    assert decode_records(text) == expected
