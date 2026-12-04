import os
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, Iterator, List, Optional, Tuple, Type, cast
from unittest.mock import Mock

import pytest
from _pytest.doctest import DoctestItem
from _pytest.nodes import Node
from _pytest.python import Package
from pluggy import Result

from antitesting.collector import DisabledTestsCollector
from antitesting.plugin import (
    _can_expand_recursive_glob,
    _can_walk_recursive_glob,
    _collected_text_doctests,
    _discovered,
    _full_collection_root,
    _install_collection_observer,
    _looks_like_module,
    _node_path,
    _ObservedFileCollectors,
    _PythonModules,
    _report_children,
    _reported_collection_path,
    pytest_collection,
    pytest_collection_modifyitems,
    pytest_itemcollected,
    pytest_runtest_setup,
)


@pytest.fixture
def legacy_collection_observer(monkeypatch: pytest.MonkeyPatch) -> Iterator[Tuple[Callable[..., None], Dict[Path, bool]]]:
    """Capture the observer that receives collection hooks from pytest's older file API."""
    manager = Mock(spec=pytest.PytestPluginManager)
    manager.is_registered.return_value = True
    session = Mock(spec=pytest.Session, config=Mock(pluginmanager=manager))
    install = Mock()
    monkeypatch.setattr('antitesting.plugin._install_collection_observer', install)
    collection = pytest_collection(session)
    with monkeypatch.context() as legacy:
        legacy.delattr(pytest, 'Directory', raising=False)
        next(collection)

    try:
        yield install.call_args.args[1], _discovered[session]
    finally:
        collection.close()


def test_legacy_node_uses_fspath_for_collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('antitesting.plugin.Node', object)
    node = cast(Node, SimpleNamespace(path='plugin metadata', fspath=tmp_path))

    assert _node_path(node) == tmp_path


def test_collection_observer_coexists_with_legacy_tracers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Delegate through both legacy monitors and restore the original callable during cleanup."""
    class LegacyTracer:
        def __init__(self, previous: Callable[[], None]) -> None:
            assert not isinstance(previous, LegacyTracer)
            self.previous = previous

        def __call__(self) -> None:
            self.previous()

    monkeypatch.setattr('antitesting.plugin.pluggy._TracedHookExecution', LegacyTracer, raising=False)
    called = Mock()
    original = LegacyTracer(called)
    manager = SimpleNamespace(_inner_hookexec=original)

    def add_monitor(*_callbacks: object) -> Callable[[], None]:
        previous = manager._inner_hookexec
        manager._inner_hookexec = LegacyTracer(previous)

        def undo() -> None:
            manager._inner_hookexec = previous

        return undo

    cleanup: List[Callable[[], None]] = []
    manager.add_hookcall_monitoring = add_monitor
    config = cast(pytest.Config, SimpleNamespace(pluginmanager=manager, add_cleanup=cleanup.append))

    _install_collection_observer(config, Mock())
    undo = add_monitor()
    manager._inner_hookexec()
    called.assert_called_once_with()
    undo()
    cleanup.pop()()

    assert manager._inner_hookexec is original


@pytest.mark.parametrize(('pyargs', 'arguments', 'full'), [
    pytest.param(False, (), True, id='default'),
    pytest.param(True, (), True, id='default-pyargs'),
    pytest.param(True, ('cases',), False, id='module'),
    pytest.param(True, ('./cases',), True, id='path'),
])
def test_collection_scope_with_legacy_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pyargs: bool, arguments: Tuple[str, ...], full: bool) -> None:
    """Return the original root for a full run using the legacy config attributes."""
    (tmp_path / 'cases').mkdir()
    monkeypatch.chdir(tmp_path / 'cases')
    options = {'pyargs': pyargs, 'file_or_dir': arguments}
    config = SimpleNamespace(
        invocation_dir=tmp_path,
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
        rootdir=tmp_path,
        args=list(arguments or ('./cases',)),
        getoption=options.get,
        getini=lambda _name: ['./cases'],
    )

    assert _full_collection_root(cast(pytest.Config, config)) == (tmp_path if full else None)


@pytest.mark.parametrize('from_subdirectory', [False, True], ids=['parent', 'selected-directory'])
def test_legacy_rootdir_can_point_to_the_selected_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, from_subdirectory: bool) -> None:
    (tmp_path / 'pytest.ini').touch()
    for directory in ('selected', 'other'):
        (tmp_path / directory).mkdir()
    monkeypatch.chdir(tmp_path / 'selected' if from_subdirectory else tmp_path)
    args = ['.' if from_subdirectory else 'selected']
    config = SimpleNamespace(
        rootdir=tmp_path / 'selected',
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
        inifile=tmp_path / 'pytest.ini',
        args=args,
        getoption={'file_or_dir': args}.get,
        getini=lambda _name: ['selected', 'other'],
    )

    assert _full_collection_root(cast(pytest.Config, config)) is None


def test_legacy_config_does_not_replace_testpaths_when_rewriting_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests' / 'test_selected.py').touch()
    args = ['tests']
    options = {'file_or_dir': [], '_antitesting_initial_args': tuple(args)}
    config = SimpleNamespace(
        rootdir=tmp_path, args=args, getoption=options.get, getini=lambda _name: args,
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
    )
    args[:] = ['tests/test_selected.py']

    assert _full_collection_root(cast(pytest.Config, config)) is None


@pytest.mark.parametrize(('selection', 'regular_config', 'full'), [
    pytest.param('.', True, True, id='legacy-config-in-subdirectory'),
    pytest.param('selected', True, True, id='legacy-config-beside-suite'),
    pytest.param('.', False, True, id='disabled-config-full'),
    pytest.param('selected', False, False, id='disabled-config-selection'),
])
def test_configuration_path_preserves_collection_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str, regular_config: bool, full: bool) -> None:
    """Use the invocation root when the config path cannot establish a containing root."""
    monkeypatch.chdir(tmp_path)
    ini_path = tmp_path / 'configuration' / 'pytest.ini'
    ini_path.parent.mkdir()
    (tmp_path / 'selected').mkdir()
    if regular_config:
        ini_path.touch()
    config = SimpleNamespace(
        rootdir=tmp_path / selection,
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
        inifile=ini_path if regular_config else None,
        inipath=None if regular_config else ini_path,
        args_source=None if regular_config else SimpleNamespace(name='ARGS'),
        args=[selection],
        getoption={'file_or_dir': [selection]}.get,
        getini=lambda _name: ['selected'] if regular_config else [],
    )

    observed = (tmp_path / 'selected' / 'test_sample.py',)
    assert _full_collection_root(cast(pytest.Config, config), observed) == (tmp_path if full else None)


@pytest.mark.parametrize('root_attribute', ['rootpath', 'rootdir', None], ids=['modern', 'legacy', 'invocation-fallback'])
def test_collection_scope_uses_the_invocation_directory_after_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_attribute: Optional[str],
) -> None:
    """Resolve relative arguments from pytest's invocation directory after a plugin changes cwd.

    Distinct directories also expose a missing modern rootpath or legacy rootdir.
    """
    root = tmp_path / 'suite' if root_attribute else tmp_path
    selected = root / 'cases'
    selected.mkdir(parents=True)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    arguments = [str(selected.relative_to(tmp_path))]
    config = SimpleNamespace(
        invocation_params=SimpleNamespace(dir=tmp_path),
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
        args=arguments,
        args_source=SimpleNamespace(name='ARGS'),
        getoption={}.get,
        getini=lambda _name: ['cases'],
    )
    if root_attribute is not None:
        setattr(config, root_attribute, root)

    assert _full_collection_root(cast(pytest.Config, config)) == root


def test_args_source_takes_precedence_over_rewritten_file_or_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep pytest's default-argument classification when a plugin rewrites a legacy option."""
    monkeypatch.chdir(tmp_path)
    for dirname in ('selected', 'configured'):
        (tmp_path / dirname).mkdir()
    args = ['selected']
    config = SimpleNamespace(
        rootpath=tmp_path, args=args, args_source=SimpleNamespace(name='TESTPATHS'),
        getoption={'file_or_dir': args}.get, getini=lambda _name: ['configured'],
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
    )

    assert _full_collection_root(cast(pytest.Config, config)) == tmp_path


@pytest.mark.parametrize(('arg', 'module'), [('.', False), ('..', False), ('./cases', False), ('cases', True), ('suite.cases', True)])
def test_pyargs_distinguishes_module_names_from_paths(arg: str, module: bool) -> None:
    """Keep relative directory syntax separate from importable module and package names."""
    assert _looks_like_module(arg) is module


@pytest.mark.parametrize('selection', [
    pytest.param(['tests/test_example.py::test_example'], id='nodeid'),
    pytest.param(['tests/test_example.py'], id='file'),
    pytest.param(['tests', 'tests/helper.py::test_case'], id='directory-and-nodeid'),
])
def test_selection_does_not_scan_recursive_testpaths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: List[str]) -> None:
    """Avoid glob expansion for explicit node IDs, including mixed directory selections."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'tests').mkdir()
    monkeypatch.setattr('antitesting.plugin.iglob', lambda *_args, **_kwargs: pytest.fail('Selective runs must not scan recursively'))
    config = SimpleNamespace(
        rootpath=tmp_path,
        args=selection,
        getoption=lambda _option, default: default,
        getini=lambda _name: ['tests/**/test_*.py'],
    )

    assert _full_collection_root(cast(pytest.Config, config)) is None


def test_recursive_glob_rejects_parent_components_before_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decline a recursive pattern that can leave its selected subtree."""
    selected = tmp_path / 'tests'
    selected.mkdir()
    expand = Mock(return_value=())
    monkeypatch.setattr('antitesting.plugin.iglob', expand)

    assert _can_expand_recursive_glob(tmp_path, 'tests/**/../test_*.py', {selected}) is False
    expand.assert_not_called()


def test_recursive_glob_with_unselected_directory_is_not_walked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject recursive expansion before walking when a wildcard also matches an unselected directory."""
    selected = tmp_path / 'tests' / 'unit'
    selected.mkdir(parents=True)
    (selected.parent / 'integration').mkdir()
    walk = Mock(return_value=())
    monkeypatch.setattr('antitesting.plugin.walk', walk)

    assert _can_expand_recursive_glob(tmp_path, 'tests/*/**/test_*.py', {selected}) is False
    walk.assert_not_called()


@pytest.mark.parametrize('leaves_root', [False, True], ids=['back-to-root', 'up-to-parent'])
def test_recursive_walk_rejects_ancestor_links_without_filesystem_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leaves_root: bool,
) -> None:
    """Reject an ancestor link using the identities a filesystem walk would report."""
    root = tmp_path / 'tests'
    root.mkdir()
    link = root / 'link'
    identities = {root: (1, 1), link: (1, 2) if leaves_root else (1, 1), tmp_path: (1, 2)}
    monkeypatch.setattr('antitesting.plugin._directory_identity', lambda path: identities.get(path, (1, 0)))
    monkeypatch.setattr('antitesting.plugin.walk', Mock(return_value=[(root, ['link'], []), (link, [], [])]))

    assert _can_walk_recursive_glob(root, ()) is False


@pytest.mark.parametrize('repeat_parent', [False, True], ids=['shared-child', 'shared-parent-of-shared-child'])
def test_recursive_walk_prunes_shared_subtrees_without_filesystem_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repeat_parent: bool,
) -> None:
    """Prune a duplicate subtree and reject a repeated parent of a shared descendant."""
    root = tmp_path / 'tests'
    root.mkdir()
    parent = root / 'parent'
    original = parent / 'original'
    duplicate = parent / 'duplicate'
    alias = root / 'alias'
    identities = {root: (1, 1), parent: (1, 2), alias: (1, 2), original: (1, 3), duplicate: (1, 3)}
    skipped_subdirs = ['unvisited']
    directories: List[Tuple[Path, List[str], List[str]]] = [
        (root, ['parent', 'alias'] if repeat_parent else ['parent'], []),
        (parent, ['original', 'duplicate'], []),
        (original, [], []),
        (duplicate, skipped_subdirs, []),
    ]
    if repeat_parent:
        directories.append((alias, [], []))
    monkeypatch.setattr('antitesting.plugin._directory_identity', lambda path: identities.get(path, (1, 0)))
    monkeypatch.setattr('antitesting.plugin.walk', Mock(return_value=directories))

    assert _can_walk_recursive_glob(root, ()) is (not repeat_parent)
    assert skipped_subdirs == []


@pytest.mark.parametrize('error', [
    pytest.param(PermissionError, id='permission-error'),
    pytest.param(RuntimeError, id='resolution-error'),
])
def test_recursive_glob_rejects_an_uninspectable_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Type[Exception]) -> None:
    """Decline recursive expansion if a directory identity cannot be read, regardless of filesystem permissions."""
    identity = Mock(side_effect=error('Unable to inspect the directory'))
    monkeypatch.setattr('antitesting.plugin._directory_identity', identity)

    assert _can_walk_recursive_glob(tmp_path, ()) is False


@pytest.mark.parametrize('has_parent', [True, False], ids=['missing-children', 'missing-parent'])
def test_incomplete_doctest_report_cannot_confirm_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_parent: bool,
) -> None:
    """Require child information and a collector parent before using a doctest filename as collection evidence.

    Pytest's filename check is set to accept the file, so each case detects a fallback caused by missing metadata.
    """
    node = Mock(spec=pytest.File, path=tmp_path / 'guide.rst', config=Mock(spec=pytest.Config))
    node.parent = Mock(spec=pytest.Collector) if has_parent else None
    children = None if has_parent else ()
    is_doctest = Mock(return_value=True)
    monkeypatch.setattr('antitesting.plugin.doctest_plugin._is_doctest', is_doctest)

    assert _collected_text_doctests(node, children) is False
    is_doctest.assert_not_called()


@pytest.mark.parametrize('doctest', [True, False], ids=['doctest-item', 'custom-item'])
def test_nonempty_text_report_requires_a_doctest_item(doctest: bool) -> None:
    """Require an actual doctest item when a text collector reports nonempty children."""
    children = [Mock(spec=DoctestItem if doctest else pytest.Item)]

    assert _collected_text_doctests(Mock(spec=pytest.File), children) is doctest


def test_report_observation_preserves_custom_result_iterator() -> None:
    """Leave a custom one-shot report iterator available for pytest to consume."""
    item = Mock(spec=pytest.Item)
    remaining = iter((item,))

    class SinglePassResults(List[Node]):
        def __iter__(self) -> Iterator[Node]:
            return remaining

    results = SinglePassResults([item])

    observed = _report_children(results)

    assert list(results) == [item]
    assert observed is None


def test_legacy_file_collectors_observe_nodes_only_when_read() -> None:
    """Preserve sequence operations while observing indexed and iterated collector nodes."""
    nodes = [Mock(spec=Node), Mock(spec=Node)]
    observe = Mock(side_effect=lambda node: node)
    collectors = _ObservedFileCollectors(nodes, observe)

    assert repr(collectors) == repr(nodes)
    assert len(collectors) == 2
    assert collectors
    assert not collectors[:0]
    assert nodes[1] in collectors
    observe.assert_not_called()

    assert collectors[0] is nodes[0]
    tail = collectors[1:]
    assert isinstance(tail, _ObservedFileCollectors)
    assert list(tail) == nodes[1:]
    assert observe.call_args_list == [((node,), {}) for node in nodes]


@pytest.mark.parametrize('lazy', [False, True], ids=['list', 'iterator'])
def test_legacy_file_observer_tracks_the_requested_path(
    legacy_collection_observer: Tuple[Callable[..., None], Dict[Path, bool]], tmp_path: Path, lazy: bool,
) -> None:
    """Confirm the requested file only after the aliased collector publishes a passing report."""
    after, discovered = legacy_collection_observer
    path = tmp_path / 'tests.check'
    alternate = Mock(spec=pytest.File, path=tmp_path / 'alternate.check')
    nodes = [alternate, Mock(spec=pytest.File, path=path)]
    outcome = Result(iter(nodes) if lazy else nodes, None)
    after(outcome, 'pytest_collect_file', (), {'file_path': path})
    assert list(outcome.get_result()) == nodes

    failed = SimpleNamespace(failed=True, passed=False, result=[])
    after(Result(failed, None), 'pytest_make_collect_report', (), {'collector': alternate})
    after(Result(None, None), 'pytest_collectreport', (), {'report': failed})
    assert discovered == {}

    passed = SimpleNamespace(failed=False, passed=True, result=[])
    after(Result(passed, None), 'pytest_make_collect_report', (), {'collector': alternate})
    assert discovered == {}
    after(Result(None, None), 'pytest_collectreport', (), {'report': passed})
    assert discovered == {path: True}


def test_legacy_observer_leaves_required_file_collectors_alone(
    legacy_collection_observer: Tuple[Callable[..., None], Dict[Path, bool]], tmp_path: Path,
) -> None:
    """Leave Python collectors to provide their own collection evidence."""
    after, discovered = legacy_collection_observer
    collectors = iter((Mock(spec=pytest.Module, path=tmp_path / 'custom.py'),))
    outcome = Result(collectors, None)

    after(outcome, 'pytest_collect_file', (), {'path': tmp_path / 'test_case.py'})

    assert outcome.get_result() is collectors
    assert discovered == {}


def test_legacy_observer_remembers_only_directories_from_the_ignore_hook(
    legacy_collection_observer: Tuple[Callable[..., None], Dict[Path, bool]], tmp_path: Path,
) -> None:
    """Record a permitted directory as discovered pending its collection report."""
    after, discovered = legacy_collection_observer
    directory = tmp_path / 'tests'
    directory.mkdir()
    file_path = directory / 'test_case.py'
    file_path.touch()

    after(Result(False, None), 'pytest_ignore_collect', (), {'path': directory})
    after(Result(False, None), 'pytest_ignore_collect', (), {'collection_path': file_path})
    after(Result(True, None), 'pytest_ignore_collect', (), {'collection_path': tmp_path})

    assert discovered == {directory: False}


def test_virtual_collector_cannot_confirm_a_filesystem_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Require an accessible, real filesystem path before trusting a generic collector."""
    path = tmp_path / 'virtual'
    node = Mock(spec=pytest.Collector, path=path)
    node.parent = Mock(spec=pytest.Session, path=tmp_path)

    assert _reported_collection_path(node, {}, True, False, []) is None

    path.touch()
    assert _reported_collection_path(node, {}, True, False, []) == path

    with monkeypatch.context() as paths:
        paths.setattr(Path, 'is_dir', Mock(side_effect=PermissionError('Cannot inspect collector path')))
        assert _reported_collection_path(node, {}, True, False, []) is None


@pytest.mark.skipif(not issubclass(Package, pytest.Module), reason='requires the pytest 7 package file collector')
def test_legacy_package_report_identifies_its_python_file(pytester: pytest.Pytester) -> None:
    """Recognize pytest 7's built-in package collector for __init__.py without module-hook evidence."""
    init = pytester.makepyfile(__init__='')
    session = pytest.Session.from_config(pytester.parseconfigure())
    package = Package.from_parent(session, path=init)

    assert _reported_collection_path(package, {'.py': pytest.Module}, False, False, []) == init


@pytest.mark.parametrize('keeps_original', [True, False], ids=['original-item', 'replacement-item'])
def test_custom_python_module_requires_the_same_custom_items(keeps_original: bool) -> None:
    """Use object identity when matching a Python module's nonstandard child items."""
    module = Mock(spec=pytest.Module)
    original = Mock(spec=pytest.Item)
    reported = original if keeps_original else Mock(spec=pytest.Item)
    modules = _PythonModules()
    modules.observe(module, [original], created=False)

    assert modules.collected(module, [reported]) is keeps_original


def test_resolved_selection_cannot_prove_parent_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep pytest's resolved initial path from attesting to its parent directory."""
    monkeypatch.chdir(tmp_path)
    target = tmp_path / 'tests' / 'integration' / 'test_target.py'
    kept = tmp_path / 'tests' / 'unit' / 'test_kept.py'
    for path in (target, kept):
        path.parent.mkdir(parents=True)
    session = Mock(spec=pytest.Session, _initialpaths={tmp_path / 'tests', target})
    items = [cast(pytest.Item, SimpleNamespace(session=session, path=path, name=path.stem)) for path in (target, kept)]
    for item in items:
        pytest_itemcollected(item)
    args = ['tests', 'entry.py']
    config = SimpleNamespace(
        rootdir=tmp_path,
        args=args,
        getoption={'file_or_dir': args}.get,
        getini=lambda _name: ['tests/unit', 'tests/integration'],
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
    )
    monkeypatch.setattr('antitesting.plugin.collector', DisabledTestsCollector(['test_banned']))

    pytest_collection_modifyitems(session, cast(pytest.Config, config), items)


@pytest.mark.parametrize('resolved_only', [False, True], ids=['collected-item', 'resolution-report'])
def test_nodeid_does_not_prove_its_parent_was_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved_only: bool,
) -> None:
    """Keep a node-ID resolution report separate from evidence of full directory collection."""
    monkeypatch.chdir(tmp_path)
    tests = tmp_path / 'tests'
    child = tests / 'child'
    other = tests / 'other'
    child.mkdir(parents=True)
    other.mkdir()
    args = ['tests', 'tests/child/test_case.py::test_case']
    reports = {tests: True, other: True}
    observed = () if resolved_only else (child / 'test_case.py',)
    if resolved_only:
        reports[child] = False
    config = SimpleNamespace(
        rootpath=tmp_path, args=args, getoption={'file_or_dir': args}.get,
        getini=lambda _name: ['tests/child'],
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
    )

    assert _full_collection_root(cast(pytest.Config, config), observed, discovered_paths=reports) is None
    config.getini = lambda _name: ['tests/other']
    assert _full_collection_root(cast(pytest.Config, config), observed, discovered_paths=reports) == tmp_path


@pytest.mark.parametrize('directory_reported', [True, False], ids=['directory-reported', 'node-reported-only'])
def test_overlapping_nodeid_preserves_only_reported_directory_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory_reported: bool,
) -> None:
    """Require a directory report when pytest can suppress a broad overlapping argument.

    Enable the directory-report capability in the isolated call on older pytest too.
    """
    monkeypatch.chdir(tmp_path)
    tests = tmp_path / 'tests'
    tests.mkdir()
    target = tests / 'test_case.py'
    args = ['tests', 'tests/test_case.py::test_case']
    config = SimpleNamespace(
        rootpath=tmp_path, args=args, getoption={'file_or_dir': args}.get,
        getini=lambda _name: ['tests'],
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
    )
    reports = {tests: True} if directory_reported else {}

    with monkeypatch.context() as modern:
        modern.setattr(pytest, 'Directory', pytest.Collector, raising=False)
        assert _full_collection_root(cast(pytest.Config, config), (target,), discovered_paths=reports) == (
            tmp_path if directory_reported else None
        )


def test_collected_item_outside_selection_does_not_confirm_the_configured_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep an item reported outside the chosen directory from proving full collection."""
    monkeypatch.chdir(tmp_path)
    expected = tmp_path / 'selected' / 'expected'
    expected.mkdir(parents=True)
    args = ['selected']
    config = SimpleNamespace(
        rootpath=tmp_path, args=args, getoption={'file_or_dir': args}.get,
        getini=lambda _name: ['selected/expected'],
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
    )
    outside = tmp_path / 'elsewhere' / 'test_case.py'

    assert _full_collection_root(cast(pytest.Config, config), [outside]) is None


@pytest.mark.skipif(os.name == 'nt', reason='colon is not a valid Windows path component')
def test_pyargs_testpaths_with_nodeid_keeps_collection_selective(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep configured node-ID syntax selective even when it can spell a filesystem path."""
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / 'tests' / 'module::case'
    directory.mkdir(parents=True)
    config = SimpleNamespace(
        rootpath=tmp_path, args=['./tests'], getoption={'pyargs': True}.get,
        getini=lambda _name: ['./tests/module::case'],
        pluginmanager=Mock(spec=pytest.PytestPluginManager),
    )

    assert _full_collection_root(cast(pytest.Config, config), (directory / 'test_case.py',)) is None


def test_setup_skips_an_item_without_marker_api(monkeypatch: pytest.MonkeyPatch) -> None:
    item = cast(pytest.Item, SimpleNamespace(name='test_disabled', location=('test_file.py', None, 'test_disabled')))
    monkeypatch.setattr('antitesting.plugin.collector', DisabledTestsCollector(['test_disabled']))

    with pytest.raises(pytest.skip.Exception, match='Disabled by antitesting'):
        next(pytest_runtest_setup(item))
