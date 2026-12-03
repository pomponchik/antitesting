import sys
from types import ModuleType

from antitesting.collector import DisabledTestsCollector
from antitesting.state import collector


class ProxyModule(sys.modules[__name__].__class__):  # type: ignore[misc]
    def __call__(self, *args: str) -> None:
        for file_name in args:
            collector.cannibalize(DisabledTestsCollector(file_name))

    @property
    def antitesting(self) -> ModuleType:
        return self
