import os
import re
import sys
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import List, Optional, Tuple

import pytest


def _configure(project: pytest.Pytester, **skip_files: str) -> None:
    filenames = tuple(f'{name}.txt' for name in skip_files)
    project.makefile('.txt', **skip_files)
    project.makeconftest(f'''
        from datetime import datetime
        from pathlib import Path
        from unittest.mock import patch

        from antitesting import antitesting

        with patch('antitesting.specification.datetime') as clock:
            clock.now.return_value = datetime(2030, 1, 15, 12)
            antitesting(*(str(Path(__file__).with_name(name)) for name in {filenames!r}))
        ''')


def _native_test_names(project: pytest.Pytester, *selection: str) -> List[str]:
    result = project.runpytest_subprocess('-p', 'no:antitesting.plugin', '--collect-only', '-q', *selection, timeout=30)
    assert result.ret == pytest.ExitCode.OK
    return [line.rsplit('::', 1)[-1] for line in result.stdout.lines if '::' in line]


@pytest.mark.parametrize(('selection', 'skipped'), [
    pytest.param(('test_selected.py',), 1, id='file'),
    pytest.param(('test_selected.py::test_kept',), 0, id='nodeid'),
    pytest.param(('--pyargs', 'test_selected'), 1, id='module'),
    pytest.param(('-k', 'selected'), 1, id='keyword'),
    pytest.param(('-m', 'selected'), 1, id='marker'),
])
def test_selective_run(project: pytest.Pytester, selection: Tuple[str, ...], skipped: int) -> None:
    _configure(project, disabled='test_disabled\ntest_in_other_file\n')
    project.makeini('[pytest]\nmarkers =\n    selected: part of the selected group\n')
    project.makepyfile(
        test_selected='''
            import pytest

            @pytest.mark.selected
            def test_kept():
                pass

            @pytest.mark.selected
            def test_disabled():
                pytest.fail('Disabled test ran')
            ''',
        test_other='''
            def test_in_other_file():
                raise AssertionError('Test outside selection ran')
            ''',
    )

    result = project.runpytest_subprocess('-v', *selection, timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=skipped)
    result.stdout.fnmatch_lines(['test_selected.py::test_kept PASSED*'])


@pytest.mark.parametrize('selection', [
    pytest.param(('-k', 'test_kept'), id='keyword'),
    pytest.param(('-m', 'selected'), id='marker'),
    pytest.param(('--ignore=test_other.py',), id='ignore'),
    pytest.param(('--deselect=test_other.py::test_other',), id='deselect'),
    pytest.param(('--ignore-glob=test_oth*.py',), id='ignore-glob'),
])
def test_pytest_filters_allow_names_missing_from_collection(project: pytest.Pytester, selection: Tuple[str, ...]) -> None:
    """Allow an unresolved ban under a pytest filter and report it on a full run.

    The missing name makes antitesting check the collection scope even if pytest already discovered every real test.
    """
    _configure(project, disabled='test_missing')
    project.makeini('[pytest]\nmarkers = selected: part of the selected group\n')
    project.makepyfile(
        test_selected='import pytest\n@pytest.mark.selected\ndef test_kept(): pass',
        test_other='def test_other(): pass',
    )

    selective = project.runpytest_subprocess(*selection, timeout=30)
    assert selective.ret == pytest.ExitCode.OK
    selective.assert_outcomes(passed=1)

    full = project.runpytest_subprocess(timeout=30)
    assert full.ret == pytest.ExitCode.INTERNAL_ERROR
    full.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


def test_last_failed_allows_names_outside_the_selection(project: pytest.Pytester) -> None:
    """Use pytest's last-failed cache to limit validation to the selected run.

    Seed the cache by failing an explicit node ID, then fix it before rerunning with --lf.
    """
    _configure(project, disabled='test_missing')
    project.makepyfile(
        test_checkpoint='''
            from pathlib import Path

            def test_checkpoint():
                assert Path('ready').exists()
            ''',
        test_other='def test_other(): pass',
    )

    first = project.runpytest_subprocess('test_checkpoint.py::test_checkpoint', timeout=30)
    assert first.ret == pytest.ExitCode.TESTS_FAILED
    first.assert_outcomes(failed=1)
    (project.path / 'ready').touch()

    selective = project.runpytest_subprocess('--lf', '-v', timeout=30)
    assert selective.ret == pytest.ExitCode.OK
    selective.assert_outcomes(passed=1)
    selective.stdout.fnmatch_lines(['test_checkpoint.py::test_checkpoint PASSED*'])

    full = project.runpytest_subprocess(timeout=30)
    assert full.ret == pytest.ExitCode.INTERNAL_ERROR
    full.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize('testpaths', ['', 'tests'], ids=['invocation-root', 'testpaths'])
def test_plugin_can_narrow_default_collection(project: pytest.Pytester, testpaths: str) -> None:
    _configure(project, disabled='test_disabled\ntest_untouched')
    project.makeini(f'[pytest]\ntestpaths = {testpaths}\n')
    project.makepyfile(**{
        'tests/test_selected': 'def test_kept(): pass\ndef test_disabled(): raise AssertionError("Disabled test ran")',
        'tests/test_other': 'def test_untouched(): raise AssertionError("Disabled test ran")',
        'selection_plugin': 'def pytest_configure(config): config.args[:] = ["tests/test_selected.py"]',
    })

    selective = project.runpytest_subprocess('-p', 'selection_plugin', timeout=30)
    assert selective.ret == pytest.ExitCode.OK
    selective.assert_outcomes(passed=1, skipped=1)

    full = project.runpytest_subprocess(timeout=30)
    assert full.ret == pytest.ExitCode.OK
    full.assert_outcomes(passed=1, skipped=2)


@pytest.mark.parametrize('same_file', [False, True], ids=['directory', 'file'])
def test_collection_plugin_can_rerun_one_node(project: pytest.Pytester, same_file: bool) -> None:
    _configure(project, disabled='test_disabled')
    folder = 'tests'
    selected = f'{folder}/test_selected'
    testpaths = f'{selected}.py' if same_file else folder
    project.makeini(f'[pytest]\ntestpaths = {testpaths}\n')
    disabled = 'def test_disabled(): raise AssertionError("Disabled test ran")'
    sources = {selected: 'def test_kept(): pass'}
    if same_file:
        sources[selected] += f'\n{disabled}'
    else:
        sources[f'{folder}/test_other'] = disabled
    project.makepyfile(**sources, selection_plugin='''
        import pytest

        @pytest.hookimpl(tryfirst=True)
        def pytest_collection(session):
            items = session.perform_collect(['tests/test_selected.py::test_kept'])
            session.ihook.pytest_collection_modifyitems(session=session, config=session.config, items=items)
            return True
        ''')

    selective = project.runpytest_subprocess('-p', 'selection_plugin', timeout=30)
    assert selective.ret == pytest.ExitCode.OK
    selective.assert_outcomes(passed=1)

    full = project.runpytest_subprocess(timeout=30)
    assert full.ret == pytest.ExitCode.OK
    full.assert_outcomes(passed=1, skipped=1)


def test_pytester_can_get_file_node_without_collecting_tests(project: pytest.Pytester) -> None:
    project.plugins.remove('antitesting.plugin')
    project.makepyfile(test_consumer='''
        def test_collection_node(pytester):
            pytester.makeini('[pytest]\\ntestpaths = tests/test_project.py\\n')
            pytester.makepyfile(**{
                'tests/test_project': 'def test_banned(): pass',
                'tests/test_auxiliary': 'def test_auxiliary(): pass',
            })
            pytester.makeconftest(\"\"\"
                from pathlib import Path
                from antitesting import antitesting

                antitesting(str(Path(__file__).with_name('disabled.txt')))
                \"\"\")
            pytester.makefile('.txt', disabled='test_banned')

            config = pytester.parseconfigure('-p', 'antitesting.plugin', 'tests/test_auxiliary.py')
            node = pytester.getnode(config, pytester.path / 'tests/test_project.py')
            assert pytester.collect_by_name(node, 'test_banned') is not None
        ''')

    result = project.runpytest_subprocess('-p', 'pytester', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize('mode', ['select-files', 'keep-all', 'selection-off'])
def test_testmon_validates_names_when_no_files_are_filtered(project: pytest.Pytester, mode: str) -> None:
    selective = mode == 'select-files'
    _configure(project, disabled='test_disabled\ntest_stable' if selective else 'test_missing')
    project.makepyfile(
        test_changed='def test_kept(): pass\ndef test_disabled(): raise AssertionError("Disabled test ran")',
        test_stable='def test_stable(): pass',
        selection_plugin=f'''
            from types import SimpleNamespace

            class TestmonSelect:
                deselected_files = {[] if mode == 'keep-all' else ['test_stable.py']!r}

                def pytest_ignore_collect(self, collection_path, config):
                    if config.testmon_config.select and collection_path.name in self.deselected_files:
                        return True

            def pytest_configure(config):
                config.testmon_config = SimpleNamespace(select={mode != 'selection-off'!r})
                config.pluginmanager.register(TestmonSelect(), name='TestmonSelect')
            ''',
    )

    result = project.runpytest_subprocess('-p', 'selection_plugin', timeout=30)
    if selective:
        assert result.ret == pytest.ExitCode.OK
        result.assert_outcomes(passed=1, skipped=1)
    else:
        assert result.ret != pytest.ExitCode.OK
        result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize(('testpaths', 'selection', 'default_passed'), [
    pytest.param('external.suite', '.', 0, id='module'),
    pytest.param('./local external.suite', './local', 2, id='mixed'),
    pytest.param('local', './local', 0, id='shadowed-directory'),
    pytest.param('suite', './local', 0, id='imported-during-discovery'),
])
def test_pyargs_testpaths_can_refer_to_imported_packages(project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, testpaths: str, selection: str, default_passed: int) -> None:
    _configure(project, disabled='test_banned')
    project.makeini(f'[pytest]\naddopts = --pyargs\ntestpaths = {testpaths}\n')
    project.makepyfile(**{
        'local/conftest': '',
        'local/test_selected': 'def test_present(): pass',
        'local/suite/__init__': '',
        'local/suite/test_nested': 'def test_nested(): pass',
        '.modules/external/__init__': '',
        '.modules/external/suite/__init__': '',
        '.modules/external/suite/test_package': 'def test_banned(): raise AssertionError("Disabled test ran")',
        '.modules/local/__init__': '',
        '.modules/local/test_package': 'def test_banned(): raise AssertionError("Disabled test ran")',
        '.modules/suite/__init__': '',
        '.modules/suite/test_package': 'def test_banned(): raise AssertionError("Disabled test ran")',
    })
    monkeypatch.setenv('PYTHONPATH', str(project.path / '.modules'), prepend=os.pathsep)

    default_run = project.runpytest_subprocess(timeout=30)
    assert default_run.ret == pytest.ExitCode.OK
    default_run.assert_outcomes(passed=default_passed, skipped=1)
    selective_run = project.runpytest_subprocess(selection, timeout=30)
    assert selective_run.ret == pytest.ExitCode.OK
    selective_run.assert_outcomes(passed=2)


@pytest.mark.parametrize(('testpaths', 'selection'), [
    pytest.param('tests', (), id='default'),
    pytest.param('tests', ('--rootdir=tests/unit',), id='default-with-rootdir'),
    pytest.param('tests', ('--pyargs',), id='default-pyargs'),
    pytest.param('tests', ('.',), id='project-root'),
    pytest.param('./tests', ('--pyargs', '.'), id='pyargs-root-path'),
    pytest.param('./tests', ('--pyargs', 'tests/'), id='pyargs-directory-path'),
    pytest.param('tests', ('tests',), id='configured-directory'),
    pytest.param('tests/unit/test_*.py', ('tests/unit/test_example.py',), id='configured-glob'),
    pytest.param('tests/**/test_*.py', ('.',), id='recursive-glob'),
    pytest.param('tests/**/test_*.py', ('tests',), id='recursive-glob-parent'),
    pytest.param('tests/u*/**/test_*.py', ('tests/unit',), id='recursive-glob-matched-prefix'),
    pytest.param('tests/unit/**/test_*.py tests/integration/**/test_*.py', ('tests/unit', 'tests/integration'), id='recursive-glob-directories'),
    pytest.param('tests/unit tests/integration', ('tests',), id='configured-ancestor'),
    pytest.param('tests/unit tests/integration', ('tests', 'tests/integration'), id='overlapping-paths'),
    pytest.param('', ('.', 'tests/integration/test_other.py::test_other'), id='project-root-with-extra-node'),
    pytest.param('tests/*/', ('tests/unit', 'tests/integration'), id='directory-only-glob'),
])
def test_full_collection_reports_unknown_name(project: pytest.Pytester, testpaths: str, selection: Tuple[str, ...]) -> None:
    _configure(project, disabled='test_missing\n')
    project.makeini(f'[pytest]\ntestpaths = {testpaths}\n')
    project.makepyfile(**{
        'tests/__init__': '',
        'tests/unit/test_example': 'def test_present(): pass',
        'tests/integration/test_other': 'def test_other(): pass',
    })
    (project.path / 'tests' / 'README.md').touch()

    result = project.runpytest_subprocess(*selection, timeout=30)

    if selection in (('tests', 'tests/integration'), ('.', 'tests/integration/test_other.py::test_other')):
        native_names = _native_test_names(project, *selection)
        if set(native_names) != {'test_present', 'test_other'}:
            assert result.ret == pytest.ExitCode.OK
            result.assert_outcomes(passed=len(native_names))
            return

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines([
        '*UndefinedTestNameError: There is no test named "test_missing". You specified this name in the skip list.',
    ])


@pytest.mark.parametrize('ignored', [False, True], ids=['discovered', 'ignored'])
@pytest.mark.parametrize(('testpath', 'source'), [
    pytest.param('tests/integration', '', id='empty-directory'),
    pytest.param('tests/integration/test_optional.py', '', id='empty-module'),
    pytest.param(
        'tests/integration/test_optional.py',
        'import pytest\npytest.skip("Optional dependency missing", allow_module_level=True)',
        id='skipped-module',
    ),
])
def test_testpath_only_counts_when_discovered(project: pytest.Pytester, ignored: bool, testpath: str, source: str) -> None:
    _configure(project, disabled='test_missing')
    norecursedirs = 'norecursedirs = integration\n' if ignored else ''
    project.makeini(f'[pytest]\ntestpaths = tests/unit {testpath}\n{norecursedirs}')
    project.makepyfile(**{'tests/unit/test_example': 'def test_present(): pass'})
    empty_path = project.path / testpath
    if empty_path.suffix:
        empty_path.parent.mkdir()
        empty_path.write_text(source, encoding='utf-8')
    else:
        empty_path.mkdir()
        (empty_path / 'README').touch()

    result = project.runpytest_subprocess('.', timeout=30)

    if ignored:
        assert result.ret == pytest.ExitCode.OK
        result.assert_outcomes(passed=1)
    else:
        assert result.ret != pytest.ExitCode.OK
        result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize(('hook', 'argument', 'veto'), [
    pytest.param('pytest_ignore_collect', 'collection_path', True, id='ignore-collect'),
    pytest.param('pytest_collect_directory', 'path', None, id='collect-directory', marks=pytest.mark.skipif(
        not hasattr(pytest, 'Directory'), reason='pytest_collect_directory requires pytest 8 or later',
    )),
])
def test_directory_selection_respects_collection_hook_wrappers(project: pytest.Pytester, hook: str, argument: str, veto: object) -> None:
    project.makeini('[pytest]\ntestpaths = tests/unit tests/integration\n')
    project.makefile('.txt', disabled='test_excluded')
    project.makepyfile(**{
        'tests/unit/test_example': 'def test_present(): pass',
        'tests/integration/test_example': 'def test_excluded(): raise AssertionError("Unexpected test")',
    })
    project.makeconftest(f'''
        from pathlib import Path

        import pytest
        from antitesting import antitesting

        antitesting(str(Path(__file__).with_name('disabled.txt')))

        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def {hook}({argument}):
            outcome = yield
            if {argument}.name == 'integration':
                outcome.force_result({veto!r})
        ''')

    result = project.runpytest_subprocess('.', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(('target', 'hook', 'argument', 'legacy_result'), [
    pytest.param('integration.check', 'pytest_collect_file', 'file_path', None, id='file'),
    *(
        pytest.param('integration.check', 'pytest_collect_file', 'file_path', wrapper, id=f'legacy-{wrapper}', marks=pytest.mark.skipif(
            hasattr(pytest, 'Directory'), reason='pytest 8 and later match explicit files to collector paths',
        ))
        for wrapper in ('list', 'UserList', 'filter')
    ),
    pytest.param('integration', 'pytest_collect_directory', 'path', None, id='directory', marks=pytest.mark.skipif(
        not hasattr(pytest, 'Directory'), reason='pytest_collect_directory requires pytest 8 or later',
    )),
])
def test_empty_path_with_a_custom_collector_counts_for_testpaths(
    project: pytest.Pytester, target: str, hook: str, argument: str, legacy_result: Optional[str],
) -> None:
    project.makeini(f'[pytest]\ntestpaths = tests/unit tests/{target}\n')
    project.makefile('.txt', disabled='test_missing')
    project.makepyfile(**{'tests/unit/test_example': 'def test_present(): pass'})
    target_path = project.path / 'tests' / target
    if target_path.suffix:
        target_path.touch()
    else:
        target_path.mkdir()
    path_argument = f', path={argument}' if legacy_result is None else ''
    conftest = f'''
        from pathlib import Path

        import pytest
        from antitesting import antitesting

        antitesting(str(Path(__file__).with_name('disabled.txt')))

        class EmptyCollector(pytest.Collector):
            def collect(self):
                return []

        def {hook}({argument}, parent):
            if {argument}.name == {target!r}:
                return EmptyCollector.from_parent(parent, name={argument}.name{path_argument})
        '''
    if legacy_result in ('UserList', 'filter'):
        expression = 'UserList(nodes)' if legacy_result == 'UserList' else 'filter(None, nodes)'
        conftest += f'''
        from collections import UserList

        @pytest.hookimpl(hookwrapper=True, specname='pytest_collect_file')
        def pytest_wrap_file_collectors(file_path):
            outcome = yield
            if file_path.name == {target!r}:
                nodes = outcome.get_result()
                outcome.force_result({expression})
        '''
    project.makeconftest(conftest)

    result = project.runpytest_subprocess('.', timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize('python_plugin', [(), ('-p', 'no:python', '-p', '_pytest.python')], ids=['default', 'aliased'])
def test_doctest_discovery_can_leave_out_a_configured_python_test_file(project: pytest.Pytester, python_plugin: Tuple[str, ...]) -> None:
    _configure(project, disabled='test_excluded')
    project.makeini('[pytest]\ntestpaths = tests/test_kept.py tests/helper.py\n')
    project.makepyfile(**{
        'tests/test_kept': 'def test_kept(): pass',
        'tests/helper': '''
            """Example.

            >>> 1 + 1
            2
            """

            def test_excluded():
                raise AssertionError("Disabled test ran")
            ''',
    })

    full = project.runpytest_subprocess(*python_plugin, '--doctest-modules', timeout=30)
    selective = project.runpytest_subprocess(*python_plugin, '--doctest-modules', '.', timeout=30)

    assert full.ret == selective.ret == pytest.ExitCode.OK
    full.assert_outcomes(passed=2, skipped=1)
    selective.assert_outcomes(passed=2)

    if not python_plugin:
        doctests_only = project.runpytest_subprocess('-p', 'no:python', '--doctest-modules', '.', timeout=30)
        assert doctests_only.ret != pytest.ExitCode.OK
        doctests_only.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_excluded".*'])


@pytest.mark.parametrize('base', ['File', 'Module'])
def test_custom_file_collector_can_leave_out_a_configured_python_test(project: pytest.Pytester, base: str) -> None:
    _configure(project, disabled='test_excluded')
    project.makeini('[pytest]\ntestpaths = tests/test_kept.py tests/helper.py\n')
    probe = 'tuple(super().collect())' if base == 'Module' else ''
    project.makepyfile(**{
        'tests/test_kept': 'def test_kept(): pass',
        'tests/helper': 'def test_excluded(): raise AssertionError("Disabled test ran")',
        'audit_plugin': f'''
            import pytest

            class Check(pytest.Item):
                def runtest(self):
                    pass

            class Audit(pytest.{base}):
                def collect(self):
                    {probe}
                    yield Check.from_parent(self, name='audit_helper')

            def pytest_collect_file(file_path, parent):
                if file_path.name == 'helper.py':
                    return Audit.from_parent(parent, path=file_path)
            ''',
    })

    full = project.runpytest_subprocess('-p', 'audit_plugin', timeout=30)
    selective = project.runpytest_subprocess('-p', 'audit_plugin', '.', timeout=30)

    assert full.ret == selective.ret == pytest.ExitCode.OK
    full.assert_outcomes(passed=2, skipped=1)
    selective.assert_outcomes(passed=2)


def test_module_hook_file_collector_does_not_count_as_a_python_module(project: pytest.Pytester) -> None:
    """Keep a run selective when the module hook replaces Python collection of a file.

    The replacement reports an empty file collector. A ban names a Python test that the replacement leaves out.
    """
    _configure(project, disabled='test_omitted')
    project.makeini('[pytest]\ntestpaths = tests/test_kept.py tests/test_replaced.py\n')
    project.makepyfile(**{
        'tests/test_kept': 'class TestKept:\n    def test_kept(self): pass',
        'tests/test_replaced': 'def test_omitted(): raise AssertionError("Disabled test ran")',
        'replacement_plugin': '''
            import pytest

            class EmptyFile(pytest.File):
                def collect(self):
                    return []

            def pytest_pycollect_makemodule(module_path, parent):
                if module_path.name == 'test_replaced.py':
                    return EmptyFile.from_parent(parent, path=module_path)
            ''',
    })

    result = project.runpytest_subprocess('-p', 'replacement_plugin', '.', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize('hook', ['makemodule', 'collect_file', 'rebound-function', 'list-subclass', 'report-list-subclass'])
def test_python_module_collector_override_counts_for_testpaths(project: pytest.Pytester, hook: str) -> None:
    project.makeini('[pytest]\ntestpaths = tests/unit tests/test_custom.py\n')
    project.makefile('.txt', disabled='test_missing')
    content = '' if hook == 'makemodule' else 'def test_custom(): pass'
    project.makepyfile(**{'tests/unit/test_kept': 'def test_kept(): pass', 'tests/test_custom': content})
    conftest = '''
        from pathlib import Path

        import pytest
        from antitesting import antitesting

        antitesting(str(Path(__file__).with_name('disabled.txt')))
        '''
    if hook != 'makemodule':
        conftest += f'''
        class InstrumentedFunction(pytest.Function):
            pass

        class InstrumentedModule(pytest.Module):
            def collect(self):
                for node in super().collect():
                    if {hook == 'rebound-function'!r} and isinstance(node, pytest.Function):
                        yield InstrumentedFunction.from_parent(self, name=node.name, callobj=node.obj)
                    else:
                        yield node

        @pytest.hookimpl(hookwrapper=True)
        def pytest_collect_file(file_path, parent):
            outcome = yield
            if file_path.name == 'test_custom.py':
                outcome.force_result([
                    InstrumentedModule.from_parent(parent, path=file_path) if type(node) is pytest.Module else node
                    for node in outcome.get_result()
                ])
        '''
        if hook == 'list-subclass':
            conftest += '''
        class CustomList(list):
            pass

        @pytest.hookimpl(hookwrapper=True)
        def pytest_pycollect_makeitem(collector, name, obj):
            outcome = yield
            result = outcome.get_result()
            if isinstance(result, list):
                outcome.force_result(CustomList(result))
        '''
        if hook == 'report-list-subclass':
            conftest += '''
        class Children(list):
            pass

        @pytest.hookimpl(hookwrapper=True)
        def pytest_make_collect_report(collector):
            outcome = yield
            report = outcome.get_result()
            if isinstance(collector, InstrumentedModule) and report.passed:
                report.result = Children(report.result)
        '''
    else:
        conftest += '''
        class EmptyModule(pytest.Module):
            def collect(self):
                return []

        def pytest_pycollect_makemodule(module_path, parent):
            if module_path.name == 'test_custom.py':
                return EmptyModule.from_parent(parent, path=module_path)
        '''
    project.makeconftest(conftest)

    result = project.runpytest_subprocess('.', timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize('suffix', ['.rst', '.txt'])
@pytest.mark.parametrize('base', ['File', 'DoctestTextfile'])
def test_custom_file_collector_can_leave_out_a_configured_text_doctest(project: pytest.Pytester, base: str, suffix: str) -> None:
    """Require evidence of doctest collection for both supported text suffixes."""
    _configure(project, disabled='test_missing')
    filename = f'guide{suffix}'
    project.makeini(f'[pytest]\ntestpaths = tests {filename}\n')
    project.makefile(suffix, guide='Example\n\n>>> 2 + 2\n4')
    project.makepyfile(**{
        'tests/test_kept': 'def test_kept(): pass',
        'audit_plugin': f'''
            from pytest import File
            from _pytest.doctest import DoctestTextfile

            class Audit({base}):
                def collect(self):
                    return []

            def pytest_collect_file(file_path, parent):
                if file_path.name == {filename!r}:
                    return Audit.from_parent(parent, path=file_path)
            ''',
    })

    selective = project.runpytest_subprocess('-p', 'audit_plugin', '.', timeout=30)
    full = project.runpytest_subprocess('-p', 'audit_plugin', '-p', 'no:doctest', '.', timeout=30)

    assert selective.ret == pytest.ExitCode.OK
    selective.assert_outcomes(passed=1)
    assert full.ret != pytest.ExitCode.OK
    full.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


def test_wrapped_text_doctest_counts_for_testpaths(project: pytest.Pytester) -> None:
    project.makeini("[pytest]\ntestpaths = tests guide.rst\naddopts = --doctest-glob='*.rst'\n")
    project.makefile('.rst', guide='Example\n\n>>> 2 + 2\n4')
    project.makefile('.txt', disabled='test_missing')
    project.makepyfile(**{'tests/test_kept': 'def test_kept(): pass'})
    project.makeconftest('''
        from pathlib import Path

        import pytest
        from _pytest.doctest import DoctestTextfile
        from antitesting import antitesting

        antitesting(str(Path(__file__).with_name('disabled.txt')))

        class InstrumentedDoctest(DoctestTextfile):
            def collect(self):
                yield from super().collect()

        @pytest.hookimpl(hookwrapper=True)
        def pytest_collect_file(file_path, parent):
            outcome = yield
            if file_path.name == 'guide.rst':
                outcome.force_result([
                    InstrumentedDoctest.from_parent(parent, path=file_path) if type(node) is DoctestTextfile else node
                    for node in outcome.get_result()
                ])
        ''')

    result = project.runpytest_subprocess('.', timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize(('expression', 'sequence_base'), [
    pytest.param('filter(None, nodes)', 'list', id='filter'),
    pytest.param('SinglePassResults(nodes)', 'list', id='list-subclass'),
    pytest.param('SinglePassResults(nodes)', 'UserList', id='sequence-operations'),
])
def test_collection_preserves_an_iterator_of_file_collectors(project: pytest.Pytester, expression: str, sequence_base: str) -> None:
    project.makefile('.check', checks='')
    project.makepyfile('def test_kept(): pass')
    conftest = f'''
        from collections import UserList

        import pytest

        class Check(pytest.Item):
            def runtest(self):
                pass

        class FileChecks(pytest.File):
            def collect(self):
                yield Check.from_parent(self, name='test_from_file')

        def pytest_collect_file(file_path, parent):
            if file_path.suffix == '.check':
                return FileChecks.from_parent(parent, path=file_path)

        class SinglePassResults({sequence_base}):
            def __init__(self, nodes):
                super().__init__(nodes)
                self.remaining = super().__iter__()

            def __iter__(self):
                return self.remaining

        @pytest.hookimpl(hookwrapper=True, specname='pytest_collect_file')
        def pytest_filter_file_collectors(file_path):
            outcome = yield
            if file_path.suffix == '.check':
                nodes = outcome.get_result()
                outcome.force_result({expression})
        '''
    if sequence_base == 'UserList':
        conftest += '''
        def pytest_collectstart(collector):
            if isinstance(collector, pytest.Session):
                def after(outcome, hook_name, methods, kwargs):
                    if hook_name == 'pytest_collect_file' and kwargs['file_path'].suffix == '.check':
                        nodes = outcome.get_result()
                        assert len(nodes[:1]) == 1
                        assert nodes[0] in nodes

                undo = collector.config.pluginmanager.add_hookcall_monitoring(lambda *args: None, after)
                collector.config.add_cleanup(undo)
        '''
    project.makeconftest(conftest)

    result = project.runpytest_subprocess(timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)

    if expression == 'SinglePassResults(nodes)' and sequence_base == 'list' and not hasattr(pytest, 'Directory'):
        missing = project.runpytest_subprocess('checks.check::missing', timeout=30)
        assert missing.ret == pytest.ExitCode.USAGE_ERROR
        assert '[<FileChecks checks.check>]' in missing.stderr.str()


@pytest.mark.skipif(not hasattr(pytest, 'Directory'), reason='pytest_collect_directory requires pytest 8 or later')
def test_custom_python_items_count_when_the_builtin_plugin_is_disabled(project: pytest.Pytester) -> None:
    project.makeini('[pytest]\ntestpaths = tests/doc.py\n')
    project.makefile('.txt', disabled='test_missing')
    project.makepyfile(**{'tests/doc': ''})
    project.makeconftest('''
        from pathlib import Path

        import pytest
        from antitesting import antitesting

        antitesting(str(Path(__file__).with_name('disabled.txt')))

        class DocumentTest(pytest.Item):
            def runtest(self):
                pass

        class Documents(pytest.Directory):
            def collect(self):
                yield DocumentTest.from_parent(self, path=self.path / 'doc.py', name='document_case')

        def pytest_collect_directory(path, parent):
            if path.name == 'tests':
                return Documents.from_parent(parent, path=path)
        ''')

    result = project.runpytest_subprocess('-p', 'no:python', '.', timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


def test_custom_items_with_non_string_originalname_use_their_names(project: pytest.Pytester) -> None:
    """Ignore unrelated collector metadata while matching bans against custom item names."""
    _configure(project, disabled='test_disabled')
    project.makefile('.check', cases='')
    project.makepyfile(audit_plugin='''
        import pytest

        class CheckItem(pytest.Item):
            originalname = []

            def runtest(self):
                assert self.name == 'test_kept'

        class Checks(pytest.File):
            def collect(self):
                yield CheckItem.from_parent(self, name='test_kept')
                yield CheckItem.from_parent(self, name='test_disabled')

        def pytest_collect_file(file_path, parent):
            if file_path.suffix == '.check':
                return Checks.from_parent(parent, path=file_path)
        ''')

    result = project.runpytest_subprocess('-p', 'audit_plugin', '-v', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=1)
    result.stdout.fnmatch_lines(['cases.check::test_kept PASSED*', 'cases.check::test_disabled SKIPPED*'])


def test_collection_accepts_unhashable_reports(project: pytest.Pytester) -> None:
    _configure(project, disabled='test_disabled')
    project.makepyfile(
        test_sample='def test_kept(): pass\ndef test_disabled(): raise AssertionError("Disabled test ran")',
        report_plugin='''
            import pytest

            class CustomReport(pytest.CollectReport):
                __hash__ = None

            @pytest.hookimpl(hookwrapper=True)
            def pytest_make_collect_report(collector):
                outcome = yield
                if isinstance(collector, pytest.Module):
                    report = outcome.get_result()
                    outcome.force_result(CustomReport(report.nodeid, report.outcome, report.longrepr, report.result, report.sections))
            ''',
    )

    result = project.runpytest_subprocess('-p', 'report_plugin', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=1)


def test_collection_preserves_hook_monitors_installed_by_other_plugins(project: pytest.Pytester) -> None:
    project.makepyfile('def test_kept(): pass')
    project.makeconftest('''
        observed = []
        undo = None

        def pytest_collectstart(collector):
            global undo
            if undo is None:
                def after(outcome, hook_name, methods, kwargs):
                    observed.append(hook_name)

                undo = collector.config.pluginmanager.add_hookcall_monitoring(lambda *args: None, after)

        def pytest_sessionfinish(session):
            undo()
            assert 'pytest_runtest_call' in observed
        ''')

    result = project.runpytest_subprocess(timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


def test_collection_cleanup_does_not_restore_a_removed_hook_monitor(project: pytest.Pytester) -> None:
    project.makepyfile('def test_kept(): pass')
    project.makeconftest('''
        observed = []
        undo = None

        def pytest_sessionstart(session):
            global undo
            config = session.config

            def after(outcome, hook_name, methods, kwargs):
                observed.append(hook_name)

            undo = config.pluginmanager.add_hookcall_monitoring(lambda *args: None, after)

            def check():
                count = len(observed)
                config.hook.pytest_deselected(items=[])
                assert len(observed) == count

            config.add_cleanup(check)

        def pytest_sessionfinish(session):
            undo()
        ''')

    result = project.runpytest_subprocess(timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize('with_testpaths', [False, True], ids=['no-config', 'configured-testpaths'])
def test_rootdir_does_not_widen_selection(project: pytest.Pytester, with_testpaths: bool) -> None:
    _configure(project, disabled='test_disabled\ntest_banned')
    project.makepyfile(**{
        'tests/unit/test_selected': '''
            def test_selected(): pass
            def test_disabled(): raise AssertionError("Disabled test ran")
            ''',
        'tests/integration/test_other': 'def test_banned(): raise AssertionError("Unexpected test")',
    })
    for filename in ('conftest.py', 'disabled.txt'):
        (project.path / filename).rename(project.path / 'tests' / 'unit' / filename)
    if with_testpaths:
        project.makeini('[pytest]\ntestpaths = tests/unit tests/integration\n')
    else:
        (project.path / 'tox.ini').unlink()

    result = project.runpytest_subprocess('--rootdir=tests/unit', 'tests/unit', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=1)


@pytest.mark.parametrize('selection', [(), ('.',)], ids=['default', 'explicit'])
def test_rootdir_from_a_subdirectory_keeps_selection_limited(project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, selection: Tuple[str, ...]) -> None:
    _configure(project, disabled='test_banned')
    project.makeini('[pytest]\ntestpaths = tests/unit tests/integration\n')
    project.makepyfile(**{
        'tests/unit/test_selected': 'def test_selected(): pass',
        'tests/integration/test_other': 'def test_banned(): raise AssertionError("Unexpected test")',
    })
    monkeypatch.chdir(project.path / 'tests' / 'unit')

    result = project.runpytest_subprocess('--rootdir=../..', *selection, timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


def test_explicit_rootdir_preserves_testpaths_from_a_sibling_config(project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a sibling config's testpaths when the explicit root is the invocation directory."""
    _configure(project, disabled='test_missing')
    project.makepyfile(**{'suite/tests/test_kept': 'def test_kept(): pass'})
    suite = project.path / 'suite'
    for filename in ('conftest.py', 'disabled.txt'):
        (project.path / filename).rename(suite / filename)
    config = project.path / 'config'
    config.mkdir()
    (config / 'pytest.ini').write_text('[pytest]\ntestpaths = tests\n', encoding='utf-8')
    monkeypatch.chdir(suite)

    full = project.runpytest_subprocess('-c', '../config/pytest.ini', '--rootdir=.', 'tests', timeout=30)

    assert full.ret == pytest.ExitCode.INTERNAL_ERROR
    full.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize('nested_config', ['setup.py', 'pytest.ini'])
@pytest.mark.parametrize('from_parent', [True, False], ids=['parent', 'nested'])
def test_nested_selection_can_inherit_an_outer_banlist(project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, nested_config: str, from_parent: bool) -> None:
    _configure(project, disabled='test_banned')
    (project.path / 'tox.ini').unlink()
    project.makepyfile(**{
        'components/sample/test_sample': 'def test_sample(): pass',
        'components/other/test_other': 'def test_banned(): raise AssertionError("Disabled test ran")',
    })
    sample = project.path / 'components' / 'sample'
    (sample / nested_config).write_text('[pytest]\n' if nested_config == 'pytest.ini' else '', encoding='utf-8')
    selection = ('--confcutdir=.', 'components/sample')
    if not from_parent:
        monkeypatch.chdir(sample)
        selection = ('--confcutdir=../..', '.')

    result = project.runpytest_subprocess(*selection, timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(('outer_ban', 'root_override', 'preimport'), [
    pytest.param('', False, False, id='unrelated-conftest'),
    pytest.param('test_elsewhere', False, False, id='shared-ban'),
    pytest.param('test_elsewhere\ntest_missing', False, False, id='duplicate-ban'),
    pytest.param('', True, False, id='nested-config-and-rootdir'),
    pytest.param('', False, True, id='statically-imported-local-conftest'),
])
def test_full_nested_collection_validates_local_bans(
    project: pytest.Pytester, outer_ban: str, root_override: bool, preimport: bool,
) -> None:
    if outer_ban:
        _configure(project, disabled=outer_ban)
    elif preimport:
        project.makepyfile(**{'components/__init__': '', 'components/sample/__init__': ''})
        project.makeconftest('from components.sample import conftest')
    else:
        project.makeconftest('def pytest_report_header(): return "Shared report"')
    (project.path / 'tox.ini').unlink()
    project.makepyfile(**{
        'components/sample/tests/test_sample': 'def test_sample(): pass',
        'components/sample/conftest': '''
            from pathlib import Path
            from antitesting import antitesting

            antitesting(str(Path(__file__).with_name('disabled.txt')))
            ''',
        'components/other/test_other': 'def test_elsewhere(): pass',
    })
    sample = project.path / 'components' / 'sample'
    (sample / 'pytest.ini').write_text('[pytest]\ntestpaths = tests\n', encoding='utf-8')
    (sample / 'disabled.txt').write_text('test_missing\n', encoding='utf-8')

    options = ('-c', 'components/sample/pytest.ini', '--rootdir=components/sample') if root_override else ()
    result = project.runpytest_subprocess('--confcutdir=.', *options, 'components/sample', timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize('selection', [(), ('.',)], ids=['default', 'explicit'])
def test_full_outer_collection_validates_bans_with_a_nested_config(project: pytest.Pytester, selection: Tuple[str, ...]) -> None:
    _configure(project, disabled='test_missing')
    project.makepyfile(**{
        'components/sample/tests/test_sample': 'def test_sample(): pass',
        'components/other/test_other': 'def test_other(): pass',
    })
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\ntestpaths = tests\n', encoding='utf-8')

    result = project.runpytest_subprocess('-c', 'components/sample/pytest.ini', '--confcutdir=.', *selection, timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


def _make_plugin_entry_point(project: pytest.Pytester, module: str, name: str, *, target: Optional[str] = None) -> None:
    metadata = project.path / f'{module}-1.0.dist-info'
    metadata.mkdir()
    (metadata / 'METADATA').write_text(f'Metadata-Version: 2.1\nName: {module}\nVersion: 1.0\n', encoding='utf-8')
    (metadata / 'entry_points.txt').write_text(f'[pytest11]\n{name} = {target or module}\n', encoding='utf-8')


@pytest.mark.parametrize('target', ['shared_policy', 'shared_policy:plugin', 'shared_policy.implementation'])
@pytest.mark.parametrize('late', [False, True], ids=['early', 'late'])
def test_inherited_entry_point_bans_keep_their_scope(project: pytest.Pytester, target: str, late: bool) -> None:
    (project.path / 'tox.ini').unlink()
    plugins: Tuple[str, ...] = ('shared_policy',)
    if late:
        project.plugins.remove('antitesting.plugin')
        plugins = (*plugins, 'antitesting.plugin')
    project.makeconftest(f'pytest_plugins = {plugins!r}')
    project.makefile('.txt', disabled='test_disabled\ntest_elsewhere')
    project.makepyfile(**{
        'shared_policy/__init__': '''
            from pathlib import Path
            from antitesting import antitesting

            antitesting(str(Path(__file__).parents[1] / 'disabled.txt'))
            plugin = object()
            ''',
        'shared_policy/implementation': '',
        'components/sample/test_sample': '''
            def test_kept(): pass
            def test_disabled(): raise AssertionError('Disabled test ran')
            ''',
        'components/other/test_other': 'def test_elsewhere(): pass',
    })
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')
    _make_plugin_entry_point(project, 'shared_policy', 'shared_policy', target=target)

    nested = project.runpytest_subprocess('--confcutdir=.', 'components/sample', timeout=30)
    assert nested.ret == pytest.ExitCode.OK
    nested.assert_outcomes(passed=1, skipped=1)

    explicit = project.runpytest_subprocess('-p', 'shared_policy', '--confcutdir=.', 'components/sample', timeout=30)
    assert explicit.ret != pytest.ExitCode.OK
    explicit.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_elsewhere".*'])


def test_inherits_bans_from_comma_separated_pytest_plugins(project: pytest.Pytester) -> None:
    """Inherit each policy named in a comma-separated pytest_plugins declaration.

    Both policies read their lists before antitesting's pytest plugin is registered. The nested run must recover
    both sources from the parent declaration, because each list also names a test outside the nested project.
    """
    (project.path / 'tox.ini').unlink()
    project.plugins.remove('antitesting.plugin')
    project.makeconftest("pytest_plugins = 'policy_a,policy_b,antitesting.plugin'")
    project.makefile('.txt', policy_a='test_disabled_a\ntest_elsewhere_a', policy_b='test_disabled_b\ntest_elsewhere_b')
    policy = '''
        from pathlib import Path
        from antitesting import antitesting

        antitesting(str(Path(__file__).with_suffix('.txt')))
        '''
    project.makepyfile(policy_a=policy, policy_b=policy, **{
        'components/sample/test_sample': '''
            def test_kept(): pass
            def test_disabled_a(): raise AssertionError('Disabled test ran')
            def test_disabled_b(): raise AssertionError('Disabled test ran')
            ''',
        'components/other/test_other': 'def test_elsewhere_a(): pass\ndef test_elsewhere_b(): pass',
    })
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')

    result = project.runpytest_subprocess('--confcutdir=.', 'components/sample', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=2)


def test_cyclic_plugin_dependencies_preserve_other_inherited_bans(project: pytest.Pytester) -> None:
    """Finish resolving a cyclic policy dependency and still apply the independent policy."""
    (project.path / 'tox.ini').unlink()
    project.makeconftest("pytest_plugins = ('independent_policy', 'cycle_a')")
    project.makefile('.txt', independent_policy='test_independent\ntest_elsewhere', cycle_b='test_cycle\ntest_elsewhere')
    policy = '''
        from pathlib import Path
        from antitesting import antitesting

        antitesting(str(Path(__file__).with_suffix('.txt')))
        '''
    project.makepyfile(
        independent_policy=policy,
        cycle_a="pytest_plugins = ('cycle_b',)",
        cycle_b=policy + "\n        pytest_plugins = ('cycle_a',)",
        **{
            'components/sample/test_sample': '''
                def test_kept(): pass
                def test_cycle(): raise AssertionError('Disabled test ran')
                def test_independent(): raise AssertionError('Disabled test ran')
                ''',
            'components/other/test_other': 'def test_elsewhere(): pass',
        },
    )
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')

    result = project.runpytest_subprocess('--confcutdir=.', 'components/sample', '-v', timeout=15)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=2)
    result.stdout.fnmatch_lines(['*test_cycle SKIPPED*', '*test_independent SKIPPED*'])


def test_entry_point_loaded_by_parent_keeps_its_imported_helpers_in_scope(project: pytest.Pytester) -> None:
    """Distinguish a parent-loaded entry point from explicit activation.

    The entry point name, distribution, module and helper have different names so
    the helper's module name alone cannot identify the source of its bans.
    """
    (project.path / 'tox.ini').unlink()
    project.makeconftest('''
        def pytest_configure(config):
            config.pluginmanager.load_setuptools_entrypoints('pytest11', 'policy_entry')
        ''')
    project.makefile('.txt', disabled='test_disabled\ntest_elsewhere')
    project.makepyfile(
        policy_module='''
            from antitesting.collector import EntryPointOwner
            from antitesting.state import collector
            from policy_helper import install

            install()
            owner, = collector._sources['test_disabled']
            assert isinstance(owner, EntryPointOwner)
            assert owner.name == 'policy_entry'
            assert owner.distribution.metadata['Name'] == 'policy_distribution'
            ''',
        policy_helper='''
            from pathlib import Path
            from antitesting import antitesting

            def install():
                antitesting(str(Path(__file__).with_name('disabled.txt')))
            ''',
        **{
            'components/sample/test_sample': '''
                def test_kept(): pass
                def test_disabled(): raise AssertionError('Disabled test ran')
                ''',
            'components/other/test_other': 'def test_elsewhere(): pass',
        },
    )
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')
    _make_plugin_entry_point(project, 'policy_distribution', 'policy_entry', target='policy_module')

    selection = ('--confcutdir=.', 'components/sample')
    nested = project.runpytest_subprocess(*selection, timeout=30)
    assert nested.ret == pytest.ExitCode.OK
    nested.assert_outcomes(passed=1, skipped=1)

    explicit = project.runpytest_subprocess('-p', 'policy_entry', *selection, timeout=30)
    assert explicit.ret == pytest.ExitCode.INTERNAL_ERROR
    explicit.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_elsewhere".*'])


@pytest.mark.parametrize('activation', [
    'direct', 're-export', 'import-time', 'entry-point', 'entry-point-child-env',
    'module-attribute', 'wrapper-before', 'wrapper-after', 'conftest-as-plugin', 'conftest-helper', 'self-unregistered',
    'unregistered-in-addoption', 'unregistered-before-antitesting', 'unregistered-alias', 'extra-hook',
])
def test_nested_collection_inherits_bans_registered_by_a_shared_plugin(project: pytest.Pytester, activation: str) -> None:
    (project.path / 'tox.ini').unlink()
    packaged = activation in ('conftest-as-plugin', 'conftest-helper')
    module = 'review_package.conftest' if packaged else 'shared_config_plugin'
    conftest = f'import {module}\n' if activation == 'conftest-helper' else f'pytest_plugins = ({module!r},)\n'
    if activation == 'unregistered-before-antitesting':
        project.plugins.remove('antitesting.plugin')
        conftest = f'pytest_plugins = ({module!r}, "antitesting.plugin")\n'
    if activation == 'unregistered-alias':
        conftest = '''
        import shared_config_plugin

        def pytest_configure(config):
            config.pluginmanager.register(shared_config_plugin, name='shared-policy')
        '''
    if activation == 'extra-hook':
        conftest = '''
        import pytest

        from shared_config_hooks import configure

        class PolicyHooks:
            @pytest.hookspec
            def pytest_apply_policy(self):
                pass

        def pytest_addhooks(pluginmanager):
            pluginmanager.add_hookspecs(PolicyHooks)

        def pytest_sessionstart(session):
            session.config.hook.pytest_apply_policy.call_extra([configure], {})
        '''
    if activation == 'entry-point-child-env':
        conftest += 'import os\nos.environ.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)\n'
    project.makeconftest(conftest)
    hooks = '''
        from pathlib import Path
        from antitesting import antitesting

        def configure():
            antitesting(str(Path(__file__).with_name('disabled.txt')))

        pytest_configure = configure
    '''
    implementations = {
        'direct': hooks,
        're-export': 'from shared_config_hooks import configure as pytest_configure',
        'import-time': 'import shared_config_startup',
        'entry-point': hooks,
        'entry-point-child-env': hooks,
        'module-attribute': 'from review_package import pytest_plugins\nfrom shared_config_hooks import pytest_configure',
        'wrapper-before': 'from shared_config_wrapper import pytest_sessionstart',
        'wrapper-after': 'from shared_config_wrapper import pytest_sessionstart',
        'conftest-as-plugin': 'from shared_config_hooks import configure\nconfigure()',
        'conftest-helper': 'from shared_config_hooks import configure\nconfigure()',
        'self-unregistered': hooks + '''
        def pytest_sessionstart(session):
            session.config.pluginmanager.unregister(name='shared_config_plugin')
        ''',
        'extra-hook': '',
    }
    if activation.startswith('unregistered-'):
        implementations[activation] = '''
        import sys

        from shared_config_hooks import configure

        def pytest_addoption(parser, pluginmanager):
            configure()
            pluginmanager.unregister(plugin=sys.modules[__name__])
        '''
    wrapper = 'yield\n    configure()' if activation == 'wrapper-after' else 'configure()\n    yield'
    project.makepyfile(
        shared_config_hooks=hooks,
        shared_config_startup='from shared_config_hooks import configure\nconfigure()',
        shared_config_wrapper=f'import pytest\nfrom shared_config_hooks import configure\n@pytest.hookimpl(hookwrapper=True)\ndef pytest_sessionstart():\n    {wrapper}\n',
        **{
            module.replace('.', '/'): implementations[activation],
            'components/sample/tests/test_sample': 'def test_sample(): pass',
            'components/other/test_other': 'def test_elsewhere(): pass',
        },
    )
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\ntestpaths = tests\n', encoding='utf-8')
    (project.path / 'disabled.txt').write_text('test_elsewhere\n', encoding='utf-8')
    if activation.startswith('entry-point'):
        _make_plugin_entry_point(project, 'shared_config_plugin', 'shared_config_plugin')
    if activation == 'module-attribute':
        project.makepyfile(**{'review_package/__init__': '', 'review_package/pytest_plugins': ''})
    if packaged:
        project.makepyfile(**{'review_package/__init__': ''})

    result = project.runpytest_subprocess('--confcutdir=.', 'components/sample', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)
    if activation in ('conftest-as-plugin', 'self-unregistered'):
        explicit = project.runpytest_subprocess('-p', module, '--confcutdir=.', 'components/sample', timeout=30)
        assert explicit.ret != pytest.ExitCode.OK
        explicit.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_elsewhere".*'])


@pytest.mark.parametrize('startup', ['placeholder', 'previous-ban', 'imported-ban', 'autoloaded-ban', 'explicit'])
def test_reused_startup_plugin_name_keeps_each_registration_scope(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, startup: str,
) -> None:
    (project.path / 'tox.ini').unlink()
    name = {'explicit': 'startup_plugin', 'imported-ban': 'imported_policy', 'autoloaded-ban': 'imported_policy'}.get(startup, 'shared-policy')
    project.makefile('.txt', disabled='test_elsewhere\ntest_shared', startup_disabled='test_missing')
    project.makepyfile(**{
        'components/sample/test_kept': '''
            def test_kept(): pass
            def test_shared(): raise AssertionError("Disabled test ran")
            ''',
        'components/other/test_other': 'def test_elsewhere(): pass',
        'startup_plugin': f'''
            import sys
            from pathlib import Path

            from antitesting import antitesting

            class Temporary:
                def pytest_addoption(self, parser):
                    if {startup == 'previous-ban'!r}:
                        antitesting(str(Path(__file__).with_name('startup_disabled.txt')))

            def pytest_addoption(parser, pluginmanager):
                if {startup == 'explicit'!r}:
                    pluginmanager.unregister(plugin=sys.modules[__name__])
                elif {startup == 'imported-ban'!r}:
                    pluginmanager.import_plugin({name!r})
                    pluginmanager.unregister(name={name!r})
                else:
                    pluginmanager.register(Temporary(), name={name!r})
                    pluginmanager.unregister(name={name!r})
            ''',
        'imported_policy': f'''
            from pathlib import Path
            from antitesting import antitesting

            antitesting(str(Path(__file__).with_name('startup_disabled.txt')))

            def pytest_addoption(parser, pluginmanager):
                if {startup == 'autoloaded-ban'!r}:
                    pluginmanager.unregister(name='imported_policy')
            ''',
        'shared_policy': '''
            from pathlib import Path
            from antitesting import antitesting

            def pytest_sessionstart(session):
                antitesting(str(Path(__file__).with_name('disabled.txt')))
            ''',
    })
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')
    project.makeconftest(f'''
        import shared_policy

        def pytest_configure(config):
            config.pluginmanager.register(shared_policy, name={name!r})
        ''')

    options = ('-p', 'startup_plugin')
    if startup == 'autoloaded-ban':
        _make_plugin_entry_point(project, 'imported_policy', 'imported_policy')
        monkeypatch.delenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD')
        options = ('-p', 'no:antitesting')

    result = project.runpytest_subprocess(*options, '--confcutdir=.', 'components/sample', timeout=30)

    if startup in ('previous-ban', 'imported-ban', 'autoloaded-ban'):
        assert result.ret != pytest.ExitCode.OK
        result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])
    else:
        assert result.ret == pytest.ExitCode.OK
        result.assert_outcomes(passed=1, skipped=1)


@pytest.mark.parametrize('activation', ['registered', 'pytest-plugins', 'local-replacement'])
def test_reused_plugin_name_preserves_each_policy_scope(project: pytest.Pytester, activation: str) -> None:
    (project.path / 'tox.ini').unlink()
    local = activation == 'local-replacement'
    declared = activation != 'registered'
    project.makefile('.txt', first='test_first\ntest_first_peer', second='test_second\ntest_second_peer')
    project.makepyfile(**{
        'components/sample/test_kept': f'''
            pytest_plugins = {('local_activation',) if local else ()!r}

            def test_kept(): pass
            def test_first(): raise AssertionError("Disabled test ran")
            def test_second(): raise AssertionError("Disabled test ran")
            ''',
        'components/other/test_peer': 'def test_first_peer(): pass\ndef test_second_peer(): pass',
        'local_activation': '''
            import second

            def pytest_configure(config):
                config.pluginmanager.register(second, name='first')
            ''',
        **{
            name: f'''
                from pathlib import Path
                from antitesting import antitesting

                def pytest_configure(config):
                    antitesting(str(Path(__file__).with_name('{name}.txt')))
                '''
            for name in ('first', 'second')
        },
    })
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')
    conftest = f'''
        import first
        import second

        pytest_plugins = {('first',) if declared else ()!r}

        def pytest_configure(config):
            manager = config.pluginmanager
            if not {declared!r}:
                manager.register(first, name='first')
            manager.unregister(name='first')
            if not {local!r}:
                manager.register(second, name='first')
        '''
    project.makeconftest(conftest)

    result = project.runpytest_subprocess('--confcutdir=.', 'components/sample', timeout=30)

    if local:
        assert result.ret != pytest.ExitCode.OK
        result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_second_peer".*'])
    else:
        assert result.ret == pytest.ExitCode.OK
        result.assert_outcomes(passed=1, skipped=2)


@pytest.mark.parametrize('activation', [
    'autoload', 'explicit-alias', 'programmatic-name', 'programmatic-module',
    'autoload-child-env', 'env-plugin-child-env',
])
def test_explicit_plugins_keep_strict_validation_in_a_nested_project(project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, activation: str) -> None:
    (project.path / 'tox.ini').unlink()
    entry_point = activation in ('autoload', 'explicit-alias', 'autoload-child-env')
    name = 'review_shared_alias' if entry_point else 'review_shared_config'
    conftest = f'pytest_plugins = ({name!r},)\n'
    if activation == 'autoload-child-env':
        conftest += 'import os\nos.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"\n'
    elif activation == 'env-plugin-child-env':
        conftest += 'import os\nos.environ.pop("PYTEST_PLUGINS", None)\n'
    project.makeconftest(conftest)
    project.makepyfile(
        review_shared_config='''
            from pathlib import Path
            from antitesting import antitesting

            def pytest_configure():
                antitesting(str(Path(__file__).with_name('disabled.txt')))
            ''',
        **{'components/sample/test_sample': 'def test_sample(): pass'},
    )
    (project.path / 'disabled.txt').write_text('test_missing\n', encoding='utf-8')
    sample = project.path / 'components' / 'sample'
    (sample / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')
    monkeypatch.setenv('PYTHONPATH', str(project.path), prepend=os.pathsep)
    monkeypatch.chdir(sample)
    selection = ('--confcutdir=../..', '.')
    if entry_point:
        _make_plugin_entry_point(project, 'review_shared_config', name)
        monkeypatch.delenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', raising=False)
        plugins = ('-p', name) if activation == 'explicit-alias' else ()
        result = project.runpytest_subprocess('-p', 'no:antitesting', *plugins, *selection, timeout=30)
    elif activation == 'env-plugin-child-env':
        monkeypatch.setenv('PYTEST_PLUGINS', name)
        result = project.runpytest_subprocess(*selection, timeout=30)
    else:
        plugin = name if activation == 'programmatic-module' else repr(name)
        args = ['-p', 'antitesting.plugin', *selection]
        script = f'import pytest, {name}\nraise SystemExit(pytest.main({args!r}, plugins=[{plugin}]))'
        result = project.run(sys.executable, '-c', script, timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize(('hook', 'activation'), [
    pytest.param('pytest_configure', 'direct', id='historic-hook'),
    pytest.param('pytest_sessionstart', 'direct', id='later-hook'),
    pytest.param('pytest_sessionstart', 'delegated', id='delegated-registration'),
    pytest.param('pytest_sessionstart', 'import', id='dynamic-import'),
])
def test_nested_collection_inherits_bans_from_a_dynamically_registered_plugin(project: pytest.Pytester, hook: str, activation: str) -> None:
    (project.path / 'tox.ini').unlink()
    registration = '''
        from review_policy import Policy

        def pytest_configure(config):
            config.pluginmanager.register(Policy(), name='review_policy')
        '''
    if activation == 'import':
        project.makeconftest('def pytest_configure(config): config.pluginmanager.import_plugin("review_policy")')
    elif activation == 'delegated':
        project.makeconftest('pytest_plugins = ("review_registration",)')
        project.makepyfile(review_registration=registration)
    else:
        project.makeconftest(registration)
    project.makepyfile(
        review_policy=f'''
            from pathlib import Path
            from antitesting import antitesting

            class Policy:
                def {hook}(self):
                    antitesting(str(Path(__file__).with_name('disabled.txt')))

            {hook} = Policy().{hook}
            ''',
        **{
            'components/sample/tests/test_sample': 'def test_sample(): pass',
            'components/other/test_other': 'def test_elsewhere(): pass',
        },
    )
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\ntestpaths = tests\n', encoding='utf-8')
    (project.path / 'disabled.txt').write_text('test_elsewhere\n', encoding='utf-8')

    result = project.runpytest_subprocess('--confcutdir=.', 'components/sample', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize('kind', ['bound-method', 'closure'])
def test_resumed_wrappers_with_shared_code_keep_distinct_origins(project: pytest.Pytester, kind: str) -> None:
    (project.path / 'tox.ini').unlink()
    project.makepyfile(
        review_wrappers='''
            import pytest
            from antitesting import antitesting

            class Policy:
                def __init__(self, filename):
                    self.filename = filename

                @pytest.hookimpl(wrapper=True)
                def pytest_sessionstart(self):
                    yield
                    antitesting(self.filename)

            def create_policy(filename):
                @pytest.hookimpl(wrapper=True)
                def pytest_sessionstart():
                    yield
                    antitesting(filename)

                plugin = type('PolicyPlugin', (), {})()
                plugin.pytest_sessionstart = pytest_sessionstart
                return plugin
            ''',
        **{
            'components/sample/test_local': 'def test_kept(): pass\ndef test_local(): raise AssertionError("Disabled test ran")',
            'components/other/test_other': 'def test_elsewhere(): pass',
        },
    )
    sample = project.path / 'components' / 'sample'
    (sample / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')
    policy = 'Policy' if kind == 'bound-method' else 'create_policy'
    for root, test in ((project.path, 'test_elsewhere'), (sample, 'test_local')):
        (root / 'disabled.txt').write_text(test, encoding='utf-8')
        (root / 'conftest.py').write_text(
            f'from pathlib import Path\nfrom review_wrappers import {policy}\n'
            'def pytest_configure(config):\n'
            f'    config.pluginmanager.register({policy}(str(Path(__file__).with_name("disabled.txt"))))\n',
            encoding='utf-8',
        )

    result = project.runpytest_subprocess('--confcutdir=.', 'components/sample', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=1)


@pytest.mark.parametrize('attribute', ['pytest_plugins', '__name__'])
def test_plugin_objects_do_not_change_module_scope(project: pytest.Pytester, attribute: str) -> None:
    (project.path / 'tox.ini').unlink()
    project.makeconftest('pytest_plugins = ("review_shared_policy",)')
    project.makepyfile(
        review_shared_policy='''
            from pathlib import Path
            from antitesting import antitesting

            def pytest_configure():
                antitesting(str(Path(__file__).with_name('disabled.txt')))
            ''',
        **{
            'components/sample/test_sample': 'def test_sample(): pass',
            'components/other/test_other': 'def test_elsewhere(): pass',
        },
    )
    (project.path / 'disabled.txt').write_text('test_elsewhere\n', encoding='utf-8')
    (project.path / 'components' / 'sample' / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')
    selection = ('--confcutdir=.', 'components/sample')
    if attribute == 'pytest_plugins':
        args = ['-p', 'antitesting.plugin', *selection]
        script = f'import pytest\nclass Observer: pytest_plugins = ("review_shared_policy",)\nraise SystemExit(pytest.main({args!r}, plugins=[Observer()]))'
        result = project.run(sys.executable, '-c', script, timeout=30)
    else:
        project.makepyfile(**{'components/sample/conftest': '''
            class Observer:
                __name__ = 'review_shared_policy'

            def pytest_configure(config):
                config.pluginmanager.register(Observer(), 'review_observer')
            '''})
        result = project.runpytest_subprocess(*selection, timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize('from_parent', [True, False], ids=['outer-ban', 'local-ban'])
def test_conftest_helper_uses_the_calling_configuration(project: pytest.Pytester, from_parent: bool) -> None:
    (project.path / 'tox.ini').unlink()
    project.makepyfile(**{
        'components/__init__': '',
        'components/sample/__init__': '',
        'components/sample/tests/test_sample': 'def test_sample(): pass',
        'components/other/test_other': 'def test_elsewhere(): pass',
    })
    components = project.path / 'components'
    sample = components / 'sample'
    (sample / 'pytest.ini').write_text('[pytest]\ntestpaths = tests\n', encoding='utf-8')
    caller, helper = (components, sample) if from_parent else (sample, components)
    helper_module = 'components.sample.conftest' if from_parent else 'components.conftest'
    (helper / 'conftest.py').write_text('from antitesting import antitesting\ndef register(path): antitesting(path)\n', encoding='utf-8')
    (caller / 'conftest.py').write_text(
        f'from pathlib import Path\nfrom {helper_module} import register\nregister(str(Path(__file__).with_name("disabled.txt")))\n',
        encoding='utf-8',
    )
    (caller / 'disabled.txt').write_text('test_elsewhere' if from_parent else 'test_missing', encoding='utf-8')

    result = project.runpytest_subprocess('--confcutdir=.', 'components/sample', timeout=30)

    if from_parent:
        assert result.ret == pytest.ExitCode.OK
        result.assert_outcomes(passed=1)
    else:
        assert result.ret != pytest.ExitCode.OK
        result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


@pytest.mark.parametrize('parent_invocation', [True, False], ids=['parent', 'implicit-testpaths'])
def test_full_collection_from_another_directory(project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, parent_invocation: bool) -> None:
    _configure(project, disabled='test_missing')
    project.makeini('[pytest]\ntestpaths = tests\n')
    project.makepyfile(**{'tests/test_example': 'def test_kept(): pass'})
    monkeypatch.chdir(project.path.parent if parent_invocation else project.path / 'tests')
    selection = (str(project.path),) if parent_invocation else ()

    result = project.runpytest_subprocess(*selection, timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


def _link_directory(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip('Directory symlinks are unavailable')


@pytest.mark.parametrize(('dirname', 'testpaths', 'full'), [
    pytest.param('fixtures', 'tests/**/test_*.py', False, id='regular-directory'),
    pytest.param('.fixtures', 'tests/**/.fixtures/test_*.py tests/test_selected.py', False, id='explicit-hidden-directory'),
    pytest.param('.fixtures', 'tests/**/test_*.py', True, id='implicit-hidden-directory'),
])
def test_recursive_testpaths_do_not_follow_directory_cycles(project: pytest.Pytester, dirname: str, testpaths: str, full: bool) -> None:
    """Let only cycles reachable by the recursive glob limit collection scope.

    The missing ban makes pytest validate the collection scope. An implicit
    hidden directory is outside the glob, while an explicitly dotted component
    makes its self-link relevant.
    """
    _configure(project, disabled='test_disabled\ntest_missing')
    project.makeini(f'[pytest]\ntestpaths = {testpaths}\nnorecursedirs = {dirname}\n')
    project.makepyfile(**{
        'tests/test_selected': 'def test_kept(): pass\ndef test_disabled(): raise AssertionError("Disabled test ran")',
    })
    ignored = project.path / 'tests' / dirname
    ignored.mkdir()
    _link_directory(ignored / 'loop', Path())

    result = project.runpytest_subprocess('tests', timeout=15)

    if full:
        assert result.ret == pytest.ExitCode.INTERNAL_ERROR
        result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])
    else:
        assert result.ret == pytest.ExitCode.OK
        result.assert_outcomes(passed=1, skipped=1)


def test_recursive_testpaths_treat_an_ancestor_cycle_as_selective(project: pytest.Pytester) -> None:
    """Keep a recursive run selective when scanning a testpath would revisit an ancestor.

    The missing ban name forces a scope check. A single self-link exercises the ancestor check without producing
    the repeated branches handled separately by the shared directory safeguard.
    """
    _configure(project, disabled='test_disabled\ntest_missing')
    project.makeini('[pytest]\ntestpaths = tests/**/test_*.py\nnorecursedirs = fixtures\n')
    project.makepyfile(**{
        'tests/test_selected': 'def test_kept(): pass\ndef test_disabled(): raise AssertionError("Disabled test ran")',
    })
    ignored = project.path / 'tests' / 'fixtures'
    ignored.mkdir()
    _link_directory(ignored / 'loop', Path())

    result = project.runpytest_subprocess('tests', timeout=15)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=1)


@pytest.mark.parametrize('extra_name', [False, True], ids=['all-names-collected', 'name-outside-collection'])
def test_recursive_testpaths_finish_with_shared_directory_links(project: pytest.Pytester, extra_name: bool) -> None:
    _configure(project, disabled='test_disabled\ntest_uncollected' if extra_name else 'test_disabled')
    project.makeini('[pytest]\ntestpaths = tests/**/test_*.py\nnorecursedirs = fixtures\n')
    project.makepyfile(**{
        'tests/test_selected': 'def test_kept(): pass\ndef test_disabled(): raise AssertionError("Disabled test ran")',
        'tests/fixtures/package_18/test_other': 'def test_uncollected(): raise AssertionError("Test outside selection ran")',
    })
    ignored = project.path / 'tests' / 'fixtures'
    packages = [ignored / f'package_{index}' for index in range(19)]
    for package in packages[:-1]:
        package.mkdir()
    for current, following in zip(packages, packages[1:]):
        for name in ('first', 'second'):
            _link_directory(current / name, following)

    result = project.runpytest_subprocess('tests', timeout=15)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=1)


@pytest.mark.parametrize(('pattern', 'module', 'link_dir'), [
    pytest.param('**/test_*.py', 'test_example', '.venv', id='hidden'),
    pytest.param('tests/unit*/**/test_*.py', 'tests/unit_api/test_example', 'tests/fixture_data', id='unmatched-prefix'),
    pytest.param('tests/**/test_*.py', 'tests/test_example', 'tests/fixture_data', id='acyclic-link'),
])
def test_recursive_testpaths_validate_with_safe_directory_links(project: pytest.Pytester, pattern: str, module: str, link_dir: str) -> None:
    _configure(project, disabled='test_missing')
    project.makeini(f'[pytest]\ntestpaths = {pattern}\n')
    project.makepyfile(**{module: 'def test_kept(): pass'})
    directory = project.path / link_dir
    (directory / 'target').mkdir(parents=True)
    _link_directory(directory / 'link', directory / 'target')

    result = project.run(sys.executable, '-m', 'pytest', '-p', 'antitesting.plugin', '.', timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


def test_full_collection_with_symlinked_testpaths(project: pytest.Pytester) -> None:
    _configure(project, disabled='test_missing')
    target = project.path.parent / f'{project.path.name}-external'
    target.mkdir()
    (target / 'test_example.py').write_text('def test_kept(): pass\n', encoding='utf-8')
    _link_directory(project.path / 'linked_tests', target)
    project.makeini('[pytest]\ntestpaths = linked_tests\n')

    result = project.runpytest_subprocess('.', timeout=30)

    assert result.ret != pytest.ExitCode.OK
    result.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


def test_symlinked_selection_has_its_own_discovery_scope(project: pytest.Pytester) -> None:
    _configure(project, disabled='test_excluded')
    project.makepyfile(**{
        'real_tests/test_kept': 'def test_kept(): pass',
        'real_tests/sub/test_excluded': 'def test_excluded(): raise AssertionError("Unexpected test")',
    })
    alias = project.path / 'alias'
    _link_directory(alias, project.path / 'real_tests')
    project.makeini('[pytest]\ntestpaths = real_tests\nnorecursedirs = alias/sub\n')

    result = project.runpytest_subprocess('alias', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(('testpaths', 'kept', 'excluded', 'target'), [
    pytest.param('tests/*.py', 'tests/test_kept', 'tests/excluded', 'tests', id='filename'),
    pytest.param('tests/unit tests/integration', 'tests/unit/test_kept', 'tests/integration/test_excluded', 'tests', id='directory'),
    pytest.param('tests/**/test_*.py', 'tests/unit/test_kept', 'tests/integration/test_excluded', '.', id='recursive-glob'),
])
def test_ancestor_selection_can_exclude_configured_paths(project: pytest.Pytester, testpaths: str, kept: str, excluded: str, target: str) -> None:
    _configure(project, disabled='test_excluded')
    project.makeini(f'[pytest]\ntestpaths = {testpaths}\nnorecursedirs = integration\n')
    project.makepyfile(**{kept: 'def test_kept(): pass', excluded: 'def test_excluded(): raise AssertionError("Unexpected test")'})

    result = project.runpytest_subprocess(target, timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(('additional_target', 'pyargs'), [
    pytest.param('tests/integration', False, id='configured-dir'),
    pytest.param('tests/integration/narrow', False, id='nested-dir'),
    pytest.param('tests/integration/narrow/test_target.py', False, id='file'),
    pytest.param('tests/integration/narrow/test_target.py::test_target', False, id='nodeid'),
    pytest.param('test_target', True, id='module'),
])
def test_overlapping_selection_can_exclude_configured_tests(project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, additional_target: str, pyargs: bool) -> None:
    _configure(project, disabled='test_banned')
    addopts = 'addopts = --pyargs\n' if pyargs else ''
    project.makeini(f'[pytest]\ntestpaths = ./tests/unit ./tests/integration\nnorecursedirs = integration\n{addopts}')
    project.makepyfile(**{
        'tests/unit/test_kept': 'def test_kept(): pass',
        'tests/integration/narrow/test_target': 'def test_target(): pass',
        'tests/integration/test_banned': 'def test_banned(): raise AssertionError("Disabled test ran")',
    })

    if pyargs:
        monkeypatch.setenv('PYTHONPATH', str(project.path / 'tests' / 'integration' / 'narrow'), prepend=os.pathsep)

    native_names = _native_test_names(project, './tests', additional_target)
    result = project.runpytest_subprocess('./tests', additional_target, timeout=30)

    assert result.ret == pytest.ExitCode.OK
    skipped = native_names.count('test_banned')
    result.assert_outcomes(passed=len(native_names) - skipped, skipped=skipped)


def test_pyargs_nodeid_with_slash_is_a_module_selection(project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a mixed pyargs run selective when a module's parameter ID contains a slash."""
    _configure(project, disabled='test_missing')
    project.makeini('[pytest]\ntestpaths = ./tests\n')
    project.makepyfile(**{
        'tests/test_suite': 'def test_kept(): pass',
        '.modules/outside_policy': '''
            import pytest

            @pytest.mark.parametrize('value', [1, 2], ids=['a/b', 'other'])
            def test_case(value):
                assert value == 1
            ''',
    })
    monkeypatch.setenv('PYTHONPATH', str(project.path / '.modules'), prepend=os.pathsep)

    result = project.runpytest_subprocess('--pyargs', './tests', 'outside_policy::test_case[a/b]', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2)


@pytest.mark.parametrize(('default_path', 'additional_target', 'banned'), [
    pytest.param('tests', 'tests/unit', 'test_integration', id='directory'),
    pytest.param('tests/unit/test_cases.py', 'tests/unit/test_cases.py::test_kept', 'test_peer', id='file'),
])
def test_explicit_default_path_can_be_narrowed_by_another_argument(
    project: pytest.Pytester, default_path: str, additional_target: str, banned: str,
) -> None:
    _configure(project, disabled=banned)
    project.makeini(f'[pytest]\ntestpaths = {default_path}\n')
    project.makepyfile(**{
        'tests/unit/test_cases': 'def test_kept(): pass\ndef test_peer(): pass',
        'tests/integration/test_extra': 'def test_integration(): pass',
    })

    selection = (default_path, additional_target)
    native_names = _native_test_names(project, *selection)
    result = project.runpytest_subprocess(*selection, timeout=30)

    assert result.ret == pytest.ExitCode.OK
    skipped = native_names.count(banned)
    result.assert_outcomes(passed=len(native_names) - skipped, skipped=skipped)


@pytest.mark.parametrize('wrapped', [False, True], ids=['hook', 'wrapper'])
def test_full_collection_validates_discovered_tests(project: pytest.Pytester, wrapped: bool) -> None:
    _configure(project, disabled='test_disabled')
    decorator = '@pytest.hookimpl(hookwrapper=True, tryfirst=True)' if wrapped else ''
    after_deselection = 'yield' if wrapped else ''
    project.makepyfile(
        test_example='def test_disabled(): raise AssertionError("Disabled test ran")\ndef test_kept(): pass',
        selection_plugin=f'''
            import pytest

            {decorator}
            def pytest_collection_modifyitems(config, items):
                deselected = [item for item in items if item.name == 'test_disabled']
                items[:] = [item for item in items if item.name != 'test_disabled']
                config.hook.pytest_deselected(items=deselected)
                {after_deselection}
            ''',
    )

    result = project.runpytest_subprocess('-p', 'selection_plugin', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, deselected=1)


def test_stepwise_resume(project: pytest.Pytester) -> None:
    """Resume from pytest's stepwise checkpoint without validating bans outside the selection."""
    _configure(project, disabled='test_disabled\ntest_missing')
    project.makepyfile(test_example='''
        from pathlib import Path

        def test_disabled():
            raise AssertionError('Disabled test ran')

        def test_checkpoint():
            assert Path('ready').exists()
        ''')

    first = project.runpytest_subprocess('--sw', timeout=30)
    assert first.ret == pytest.ExitCode.INTERRUPTED
    first.assert_outcomes(failed=1, skipped=1)
    (project.path / 'ready').touch()

    result = project.runpytest_subprocess('--sw', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, deselected=1)

    full = project.runpytest_subprocess(timeout=30)
    assert full.ret == pytest.ExitCode.INTERNAL_ERROR
    full.stdout.fnmatch_lines(['*UndefinedTestNameError: There is no test named "test_missing".*'])


def test_expiration_at_the_end_of_the_configured_date(project: pytest.Pytester) -> None:
    _configure(project, disabled='''
        # Disable tests through the listed date.
        test_yesterday:14.01.2030

        test_today : 15.01.2030
        test_tomorrow: 16.01.2030 # still disabled
        ''')
    project.makepyfile(test_expiration='''
        def test_yesterday():
            pass

        def test_today():
            raise AssertionError('Test ran on the last day of its ban')

        def test_tomorrow():
            raise AssertionError('Test ran before its ban expired')

        def test_unlisted():
            pass
        ''')

    result = project.runpytest_subprocess('-v', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=2, skipped=2)
    result.stdout.fnmatch_lines([
        'test_expiration.py::test_yesterday PASSED*',
        'test_expiration.py::test_today SKIPPED*',
        'test_expiration.py::test_tomorrow SKIPPED*',
        'test_expiration.py::test_unlisted PASSED*',
    ])


_PARAMETER_IDS = (
    'plain', 'a', 'a#', 'b', 'b:', 'a[:b#c', 'a[:b#', 'a:[b]#c', '[', 'a]:b', 'a]b', 'a]:note#fragment', 'a]:31.02.2030#fragment',
    '[pack]:13.01.999999999999#fragment',
)


@pytest.mark.parametrize(('entry', 'skipped_ids'), [
    pytest.param('test_case', _PARAMETER_IDS, id='function'),
    pytest.param('test_case[plain]', ('plain',), id='case'),
    pytest.param('test_case[a#]:15.01.2030 # comment', ('a#',), id='case-with-trailing-hash'),
    pytest.param('test_case[b:]:15.01.2030 # comment', ('b:',), id='case-with-trailing-colon'),
    pytest.param('test_case[a[:b#c]:15.01.2030 # comment', ('a[:b#c',), id='case-with-unmatched-bracket-and-delimiters'),
    pytest.param('test_case[a[:b#]:15.01.2030 # comment', ('a[:b#',), id='case-with-unmatched-bracket-and-trailing-hash'),
    pytest.param('test_case[a:[b]#c]:15.01.2030 # comment has a ]', ('a:[b]#c',), id='case-with-delimiters'),
    pytest.param('test_case[[]:15.01.2030 # comment', ('[',), id='case-with-unmatched-opening-bracket'),
    pytest.param('test_case[a]:b]', ('a]:b',), id='case-with-unmatched-closing-bracket'),
    pytest.param('test_case[a]b] # note [[1]', ('a]b',), id='case-with-brackets-in-comment'),
    pytest.param('test_case[a]:note#fragment]:15.01.2030 # comment', ('a]:note#fragment',), id='case-with-colon-and-hash'),
    pytest.param('test_case[a]:31.02.2030#fragment]', ('a]:31.02.2030#fragment',), id='case-with-invalid-date-in-id'),
    pytest.param('test_case[[pack]:13.01.999999999999#fragment]', ('[pack]:13.01.999999999999#fragment',), id='case-with-overflowing-date-in-id'),
    pytest.param('test_case:14.01.2030\ntest_case[plain]', ('plain',), id='expired-function'),
    pytest.param('test_case\ntest_case[plain]:14.01.2030', _PARAMETER_IDS, id='expired-case'),
])
def test_parameterized_names(project: pytest.Pytester, entry: str, skipped_ids: Tuple[str, ...]) -> None:
    """Skip exactly the parameter IDs named by the ban, including punctuation inside IDs."""
    _configure(project, disabled=entry)
    project.makepyfile(test_parameters=f'''
        import pytest

        @pytest.mark.parametrize('number', range(1, {len(_PARAMETER_IDS) + 1}), ids={_PARAMETER_IDS!r})
        def test_case(number):
            assert number > 0

        def test_unlisted():
            pass
        ''')

    result = project.runpytest_subprocess('-v', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=len(_PARAMETER_IDS) + 1 - len(skipped_ids), skipped=len(skipped_ids))
    result.stdout.re_match_lines([
        re.escape(f"test_parameters.py::test_case[{variant}] {'SKIPPED' if variant in skipped_ids else 'PASSED'}")
        for variant in _PARAMETER_IDS
    ])


def test_same_name_in_multiple_files(project: pytest.Pytester) -> None:
    _configure(project, disabled='test_shared')
    project.makepyfile(
        test_left='def test_shared(): raise AssertionError("Left test ran")',
        test_right='def test_shared(): raise AssertionError("Right test ran")',
    )

    result = project.runpytest_subprocess('-v', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(skipped=2)
    result.stdout.fnmatch_lines(['test_left.py::test_shared SKIPPED*', 'test_right.py::test_shared SKIPPED*'])


@pytest.mark.parametrize('active_entry', ['test_disabled:16.01.2030', 'test_disabled'], ids=['later', 'permanent'])
@pytest.mark.parametrize('active_first', [False, True], ids=['expired-first', 'active-first'])
def test_multiple_files_keep_longest_ban(project: pytest.Pytester, active_entry: str, active_first: bool) -> None:
    expired_entry = 'test_disabled:14.01.2030'
    entries = (active_entry, expired_entry) if active_first else (expired_entry, active_entry)
    _configure(project, first=entries[0], second=entries[1] + '\ntest_also_disabled\n')
    project.makepyfile(test_example='''
        def test_disabled():
            raise AssertionError('Conflicting ban was ignored')

        def test_also_disabled():
            raise AssertionError('Second file was ignored')
        ''')

    result = project.runpytest_subprocess(timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(skipped=2)


@pytest.mark.parametrize(('autoload', 'builtin_skipping', 'options'), [
    pytest.param(False, True, (), id='explicit-plugin'),
    pytest.param(True, True, (), id='entry-point'),
    pytest.param(False, False, ('-p', 'no:skipping', '--strict-markers'), id='without-builtin-skipping'),
    pytest.param(False, True, ('-p', 'no:skipping', '-p', '_pytest.skipping'), id='aliased-builtin-skipping'),
])
def test_all_selected_tests_are_skipped(
    project: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, autoload: bool, builtin_skipping: bool, options: Tuple[str, ...],
) -> None:
    if autoload:
        try:
            distribution('antitesting')
        except PackageNotFoundError:
            pytest.skip('Install antitesting to test its pytest entry point')

        project.plugins.clear()
        monkeypatch.delenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', raising=False)

    _configure(project, disabled='test_disabled')
    skipif_marker = "@pytest.mark.skipif('undefined_condition', reason='Test conditions must not be evaluated')" if builtin_skipping else ''
    project.makepyfile(test_only=f'''
        import pytest

        @pytest.fixture(autouse=True)
        def setup_must_not_run():
            pytest.fail('Fixture for disabled test ran')

        {skipif_marker}
        def test_disabled():
            pytest.fail('Disabled test ran')
        ''')

    result = project.runpytest_subprocess('test_only.py::test_disabled', '-rs', *options, timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(skipped=1)
    result.stdout.fnmatch_lines(['SKIPPED*test_only.py:*Disabled by antitesting'])


@pytest.mark.parametrize('has_line', [True, False], ids=['with-location', 'without-line-number'])
def test_disabled_item_stays_skipped_after_collection_replacement(project: pytest.Pytester, has_line: bool) -> None:
    _configure(project, disabled='test_disabled')
    project.makepyfile(
        test_example='def test_disabled(): raise AssertionError("Disabled test ran")\ndef test_kept(): pass',
        replacement_plugin=f'''
            import pytest

            class InstrumentedFunction(pytest.Function):
                def reportinfo(self):
                    path, line, name = super().reportinfo()
                    return path, line if {has_line!r} else None, name

            @pytest.hookimpl(hookwrapper=True)
            def pytest_collection_modifyitems(items):
                yield
                items[:] = [
                    InstrumentedFunction.from_parent(item.parent, name=item.name, callobj=item.obj)
                    for item in items
                ]
            ''',
    )

    result = project.runpytest_subprocess('-p', 'replacement_plugin', '-rs', timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1, skipped=1)
    result.stdout.fnmatch_lines(['SKIPPED*Disabled by antitesting'])


@pytest.mark.parametrize('configured', [False, True], ids=['unconfigured', 'comments-only'])
def test_run_without_bans(project: pytest.Pytester, configured: bool) -> None:
    if configured:
        _configure(project, disabled='# No disabled tests\n\n')
    project.makepyfile(test_example='def test_present(): pass')

    result = project.runpytest_subprocess(timeout=30)

    assert result.ret == pytest.ExitCode.OK
    result.assert_outcomes(passed=1)
