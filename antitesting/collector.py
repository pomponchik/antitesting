import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from threading import Lock
from typing import (
    Dict,
    Generator,
    Iterable,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from antitesting.errors import UndefinedTestNameError
from antitesting.protocols.item import ItemProtocol
from antitesting.specification import Specification


@dataclass(frozen=True)
class HookOwner:
    name: str
    identity: int


@dataclass(frozen=True)
class EntryPointOwner:
    name: str
    identity: int
    # Retain the distribution so later loads cannot reuse its identity.
    distribution: object = field(compare=False, repr=False)


RegistrationName = Union[Path, str, HookOwner, EntryPointOwner]
RegistrationSource = Union[RegistrationName, Tuple[RegistrationName, ...]]
_VARIANT_END = re.compile(r'\](?=\s*(?::(?P<date>[^#\[\]]*))?(?:#|$))')


def registration_owner(source: RegistrationSource, registered_conftests: Set[Path]) -> RegistrationName:
    if isinstance(source, tuple):
        return next((name for name in source if name in registered_conftests), source[-1])
    return source


def _parse_date(text: str) -> date:
    parts = [part.strip() for part in text.split('.')]
    if len(parts) != 3 or not all(part.isdecimal() for part in parts):
        raise ValueError('The date must consist of three numbers in and two dots in the format "DD.MM.YYYY".')
    day, month, year = map(int, parts)
    return date(year, month, day)


def _partition_outside_parameters(line: str, separator: str) -> Tuple[str, str, str]:
    opening = line.find('[')
    if opening < 0 or not line[:opening].strip().isidentifier():
        return line.partition(separator)

    depth = 0
    end = 0
    invalid_suffix_end = 0
    for index, character in enumerate(line[opening:], opening):
        if character == '[':
            depth += 1
        elif character == ']':
            depth = max(0, depth - 1)
            suffix = _VARIANT_END.match(line, index)
            if suffix is None:
                continue
            if suffix['date'] is not None:
                try:
                    _parse_date(suffix['date'])
                except (ValueError, OverflowError):
                    invalid_suffix_end = invalid_suffix_end or index + 1
                    continue
            if depth == 0:
                end = index + 1
                break
            end = end or index + 1

    end = end or invalid_suffix_end
    before, delimiter, after = line[end:].partition(separator)
    return line[:end] + before, delimiter, after


def _is_test_name(name: str) -> bool:
    function_name, opening, parameters = name.partition('[')
    return function_name.isidentifier() and (not opening or parameters.endswith(']'))


def item_names(item: ItemProtocol) -> Iterable[str]:
    yield item.name
    original_name = getattr(item, 'originalname', None)
    if isinstance(original_name, str) and original_name != item.name:
        yield original_name


class DisabledTestsCollector:
    def __init__(self, *args: Union[str, Path, 'DisabledTestsCollector', List[str]]) -> None:
        self.lock = Lock()
        self.tests: Dict[str, Specification] = {}
        self._sources: Dict[str, Set[Optional[RegistrationSource]]] = {}

        for item in args:
            if isinstance(item, str):
                self.read_file(Path(item))
            elif isinstance(item, Path):
                self.read_file(item)
            elif type(item) is type(self):
                self.cannibalize(item)  # type: ignore[arg-type]
            elif isinstance(item, list):
                self.collect(item)
            else:
                raise ValueError(f'"{item}" ({type(item).__name__}) is not supported as an initialization argument for {type(self).__name__}.')

    def __contains__(self, item: Union[str, ItemProtocol]) -> bool:
        names: Iterable[str]
        if isinstance(item, str):
            names = (item,)
        elif isinstance(item, ItemProtocol):
            names = item_names(item)
        else:
            return False

        for name in names:
            test_specification = self.tests.get(name)
            if test_specification is not None and test_specification.disabled:
                return True

        return False

    def __iter__(self) -> Generator[Specification, None, None]:
        yield from self.tests.values()

    def check_unique_test_names(
        self, items: Sequence[ItemProtocol], *, collected_names: Iterable[str] = (),
        inherited_sources: Iterable[RegistrationName] = (), registered_conftests: Iterable[Path] = (),
    ) -> None:
        unique_items_names = {name for item in items for name in item_names(item)}
        unique_items_names.update(collected_names)
        inherited = set(inherited_sources)
        registered = set(registered_conftests)

        for test_specification in self:
            name = test_specification.name
            sources = self._sources.get(name)
            if name not in unique_items_names and (
                sources is None or any(source is None or registration_owner(source, registered) not in inherited for source in sources)
            ):
                raise UndefinedTestNameError(f'There is no test named "{name}". You specified this name in the skip list.')

    def collect(self, tests_names: List[str]) -> None:
        for name in tests_names:
            if not isinstance(name, str):
                raise ValueError(f'Only a string can be passed as the name of the test. You passed "{name}" ({type(name).__name__}).')
            if not _is_test_name(name):
                raise ValueError(f'Invalid test name: "{name}".')

        for name in tests_names:
            self.add_test(
                Specification(
                    name=name,
                    date_before_disabled=date.max,
                ),
            )

    def read_file(self, path: Path) -> None:
        with open(path, 'r', encoding='utf-8') as file:
            for raw_line in file:
                line = self.normalize_line(raw_line)
                if line:
                    test_specification = self.convert_line_to_specification(line)
                    self.add_test(test_specification)

    def normalize_line(self, line: str) -> str:
        return self.cut_line(line).strip()

    def cut_line(self, line: str) -> str:
        return _partition_outside_parameters(line, '#')[0]

    def cannibalize(self, other_collector: 'DisabledTestsCollector', *, source: Optional[RegistrationSource] = None) -> None:
        for test_specification in other_collector.tests.values():
            if source is None:
                self.add_test(test_specification)
            else:
                self._add_test(test_specification, source)

    def convert_line_to_specification(self, line: str) -> Specification:
        name, separator, date_as_string = _partition_outside_parameters(line.strip(), ':')
        name = name.strip()

        if separator:
            if not name or not date_as_string or ':' in date_as_string:
                raise ValueError('You can specify either the name of the test, or the name of the test and the date before which it is disabled, in the format {test_name}:{date}.')
            date_before_disabled = _parse_date(date_as_string)
        else:
            date_before_disabled = date.max

        if not _is_test_name(name):
            raise ValueError(f'Invalid test name: "{name}".')

        return Specification(name=name, date_before_disabled=date_before_disabled)

    def add_test(self, test_specification: Specification) -> None:
        self._add_test(test_specification, None)

    def _add_test(self, test_specification: Specification, source: Optional[RegistrationSource]) -> None:
        with self.lock:
            name = test_specification.name
            self._sources.setdefault(name, set()).add(source)
            existing = self.tests.get(name)
            if (
                existing is None
                or existing.date_before_disabled is None
                or test_specification.date_before_disabled > existing.date_before_disabled
            ):
                self.tests[name] = test_specification
