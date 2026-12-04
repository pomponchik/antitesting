import re
from datetime import date, datetime
from pathlib import Path

import pytest

import antitesting
from antitesting.collector import DisabledTestsCollector, HookOwner, registration_owner
from antitesting.errors import UndefinedTestNameError
from antitesting.specification import Specification


class PseudoItem:
    def __init__(self, name: str):
        self.name = name


def test_iter_by_collection():
    test_names = ['kek', 'cheburek']

    assert list(DisabledTestsCollector(test_names)) == [
        Specification(name=name, date_before_disabled=date.max) for name in test_names
    ]


def test_collection_contains():
    test_names = ['kek', 'cheburek']
    collection = DisabledTestsCollector(test_names)

    assert 'kek' in collection
    assert 'lol' not in collection

    assert PseudoItem('kek') in collection
    assert PseudoItem('lol') not in collection


def test_constructor_rejects_an_unsupported_argument() -> None:
    """Reject unsupported values passed as a source for a disabled-test list."""
    with pytest.raises(ValueError, match=r'\(object\) is not supported as an initialization argument'):
        DisabledTestsCollector(object())  # type: ignore[arg-type]


def test_collection_membership_rejects_an_unrelated_object() -> None:
    """An object without a test name must yield false when checked against the list."""
    collection = DisabledTestsCollector(['test_disabled'])

    assert object() not in collection  # type: ignore[operator]


def test_copy_and_merge_preserve_the_original_add_test_method() -> None:
    class CustomCollector(DisabledTestsCollector):
        def add_test(self, test_specification: Specification) -> None:
            super().add_test(test_specification)

    original = CustomCollector(['test_disabled'])
    copied = CustomCollector(original)
    merged = CustomCollector()
    merged.cannibalize(original)

    assert copied.tests == merged.tests == original.tests


def test_check_unique_test_names_bad_way():
    disabled_test_names = ['kek', 'cheburek']
    collection = DisabledTestsCollector(disabled_test_names)

    real_tests = [PseudoItem(item_name) for item_name in ('kek', 'mek')]

    with pytest.raises(
        UndefinedTestNameError,
        match=re.escape('There is no test named "cheburek". You specified this name in the skip list.'),
    ):
        collection.check_unique_test_names(real_tests)


def test_check_unique_test_names_good_way():
    disabled_test_names = ['kek', 'cheburek']
    collection = DisabledTestsCollector(disabled_test_names)

    real_tests = [PseudoItem(item_name) for item_name in ('kek', 'mek', 'cheburek')]

    collection.check_unique_test_names(real_tests)


@pytest.mark.parametrize(('entry', 'message'), [
    ('test_sample:', 'in the format {test_name}:{date}'),
    ('test_sample::01.01.2030', 'in the format {test_name}:{date}'),
    ('test_sample:01.2030', 'in the format "DD.MM.YYYY"'),
    ('test_sample:01..01.2030', 'in the format "DD.MM.YYYY"'),
    ('test_sample:aa.01.2030', 'in the format "DD.MM.YYYY"'),
    ('test_sample:31.02.2030', 'day '),
    ('test_sample!', 'Invalid test name: "test_sample!".'),
    ('test_sample[#]:bad', 'in the format "DD.MM.YYYY"'),
    ('test_sample[]:bad', 'in the format "DD.MM.YYYY"'),
    ('test_sample[broken # comment', 'Invalid test name: "test_sample[broken".'),
])
def test_read_file_rejects_invalid_entries(tmp_path: Path, entry: str, message: str) -> None:
    """Report which part of a malformed rule failed, including dates after a parameter ID."""
    skip_file = tmp_path / 'disabled.txt'
    skip_file.write_text(entry, encoding='utf-8')

    with pytest.raises(ValueError, match=re.escape(message)):
        DisabledTestsCollector(skip_file)


@pytest.mark.parametrize(('entry', 'name', 'deadline'), [
    ('test_case # [ticket]', 'test_case', date.max),
    ('test_case:15.01.2030 # [ticket]', 'test_case', date(2030, 1, 15)),
    ('test_case[[]#]', 'test_case[[]#]', date.max),
])
def test_read_file_preserves_names_and_dates_around_comments(tmp_path: Path, entry: str, name: str, deadline: date) -> None:
    """Ignore brackets in comments and keep a hash inside a parameter ID."""
    skip_file = tmp_path / 'disabled.txt'
    skip_file.write_text(entry, encoding='utf-8')

    assert list(DisabledTestsCollector(skip_file)) == [Specification(name, deadline)]


def test_registration_owner_prefers_a_registered_conftest_to_the_last_source(tmp_path: Path) -> None:
    """Resolve a compound origin to a registered conftest or its last fallback."""
    imported = tmp_path / 'helper' / 'conftest.py'
    registered = tmp_path / 'conftest.py'
    fallback = HookOwner('policy', 1)
    sources = (imported, registered, fallback)

    assert registration_owner(sources, {registered}) == registered
    assert registration_owner(sources, set()) == fallback
    assert registration_owner((imported,), set()) == imported


def test_collect_method_with_list_contains_non_str():
    collection = DisabledTestsCollector()

    with pytest.raises(ValueError, match=re.escape('Only a string can be passed as the name of the test. You passed "1" (int).')):
        collection.collect(['lol', 1])

    assert collection.tests == {}


def test_collect_method_with_list_contains_non_identifier():
    collection = DisabledTestsCollector()

    with pytest.raises(ValueError, match=re.escape('Invalid test name: "   mek!".')):
        collection.collect(['lol', '   mek!'])

    assert collection.tests == {}


def test_collect():
    test_names = ['test_lol', 'test_kek']
    collection = DisabledTestsCollector()

    collection.collect(test_names)

    assert list(collection.tests.keys()) == test_names

    for name, item in zip(test_names, collection.tests.values()):
        assert item.name == name
        assert item.date_before_disabled > datetime.now().date()
        assert item.disabled == True


def test_import_antitesting_from_antitesting(tmp_path: Path) -> None:
    from antitesting import antitesting as second_antitesting  # noqa: PLC0415

    assert antitesting is second_antitesting
    skip_file = tmp_path / 'empty.txt'
    skip_file.write_text('', encoding='utf-8')
    second_antitesting(str(skip_file))
