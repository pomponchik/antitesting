from typing import List

import pytest

from antitesting.protocols.item import ItemProtocol
from antitesting.state import collector


@pytest.hookimpl
def pytest_collection_modifyitems(items: List[ItemProtocol]) -> None:
    collector.check_unique_test_names(items)

    forbidden_ids = [index for index, item in enumerate(items) if item in collector]
    forbidden_ids.reverse()

    for item_id in forbidden_ids:
        items.pop(item_id)
