from folio_inventory import locations as shared

from adapters.transformers.folio.locations import LOCATION_TYPES
from ingestor.models.display.location_type import LOCATION_LABEL_MAPPING


def test_every_shared_location_type_is_a_pipeline_location_type() -> None:
    shared_types = {
        *shared.LIBRARY_LOCATION_TYPES.values(),
        *shared.CODE_LOCATION_TYPES.values(),
    }
    assert shared_types <= set(LOCATION_TYPES)


def test_the_closed_stores_label_is_the_catalogues() -> None:
    assert LOCATION_LABEL_MAPPING[shared.CLOSED_STORES] == shared.CLOSED_STORES_LABEL
