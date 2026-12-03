import re
import subprocess
from datetime import date, datetime

import pytest

import antitesting
from antitesting.collector import DisabledTestsCollector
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


def test_check_unique_test_names_in_real_life(forbidding_file_changer):
    new_test_name = 'test_kek'

    with forbidding_file_changer([new_test_name]):
        running_result = subprocess.run(['pytest'], check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=10000)

        assert running_result.returncode != 0

        stdout = running_result.stdout.decode('utf-8')

        assert f'antitesting.errors.UndefinedTestNameError: There is no test named "{new_test_name}". You specified this name in the skip list.' in stdout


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


def test_import_antitesting_from_antitesting():
    from antitesting import antitesting as second_antitesting  # noqa: PLC0415

    assert antitesting is second_antitesting
