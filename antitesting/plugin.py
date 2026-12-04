from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from fnmatch import fnmatch
from functools import partial
from glob import escape, iglob
from inspect import currentframe, signature
from os import walk
from os.path import abspath, join
from pathlib import Path
from types import ModuleType
from typing import (
    Any,
    Callable,
    Dict,
    Generator,
    Iterable,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    Type,
    Union,
)
from weakref import ReferenceType, WeakKeyDictionary, WeakSet, ref

import pluggy
import pytest
from _pytest import doctest as doctest_plugin, python as python_plugin
from _pytest.hookspec import pytest_plugin_registered as plugin_registered_spec
from _pytest.nodes import Node

from antitesting.collector import (
    EntryPointOwner,
    HookOwner,
    RegistrationName,
    RegistrationSource,
    item_names,
    registration_owner,
)
from antitesting.proxy_module import _registration_frame, _registration_source
from antitesting.state import collector


class _PluginRegistration(NamedTuple):
    source: Optional[RegistrationSource]
    module: Optional[ReferenceType[ModuleType]]


_collected: WeakKeyDictionary[pytest.Session, Dict[Path, Set[str]]] = WeakKeyDictionary()
_discovered: WeakKeyDictionary[pytest.Session, Dict[Path, bool]] = WeakKeyDictionary()
_handled_collections: WeakSet[pytest.Session] = WeakSet()
_plugin_registrations: WeakKeyDictionary[pytest.PytestPluginManager, Dict[HookOwner, _PluginRegistration]] = WeakKeyDictionary()
_startup_plugins: WeakKeyDictionary[pytest.PytestPluginManager, Set[HookOwner]] = WeakKeyDictionary()
_PYTHON_COLLECTORS = (pytest.Module, getattr(python_plugin, 'Package', None))
_DISABLED_REASON = 'Disabled by antitesting'


def _collection_path(path: Union[str, Path]) -> Path:
    return Path(abspath(path))  # noqa: PTH100 - pytest preserves symlinks in collection paths


def _looks_like_module(arg: str) -> bool:
    return arg not in ('.', '..') and Path(arg).name == arg


def _required_file_collectors(manager: pytest.PytestPluginManager) -> Dict[str, Type[pytest.File]]:
    required: Dict[str, Type[pytest.File]] = {}
    if manager.is_registered(python_plugin):
        required['.py'] = pytest.Module
    if manager.is_registered(doctest_plugin):
        required.update({'.txt': doctest_plugin.DoctestTextfile, '.rst': doctest_plugin.DoctestTextfile})
    return required


def _selection_filters_active(config: pytest.Config) -> bool:
    options = ('keyword', 'markexpr', 'lf', 'stepwise', 'deselect', 'ignore', 'ignore_glob')
    if any(config.getoption(option, False) for option in options):
        return True

    # Testmon can omit entire files before pytest generates their test items.
    if getattr(getattr(config, 'testmon_config', None), 'select', False):
        selector = config.pluginmanager.get_plugin('TestmonSelect')
        return bool(getattr(selector, 'deselected_files', ()))
    return False


def _directory_identity(path: Path) -> Tuple[int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino


def _can_walk_recursive_glob(root: Path, hidden_patterns: Sequence[str]) -> bool:
    depth = len(root.parts)
    ancestors: List[Tuple[int, int]] = []
    seen: Set[Tuple[int, int]] = set()
    shared_parents: Set[Tuple[int, int]] = set()
    try:
        higher = {_directory_identity(parent) for parent in root.resolve().parents}
        for directory, subdirs, _ in walk(root, followlinks=True):
            path = Path(directory)
            del ancestors[len(path.parts) - depth:]
            identity = _directory_identity(path)
            if identity in ancestors or identity in higher:
                return False
            if identity in seen:
                # Expanding a shared subtree with its own shared descendants multiplies the paths.
                if identity in shared_parents:
                    return False
                shared_parents.update(ancestors)
                subdirs.clear()
                continue
            seen.add(identity)
            ancestors.append(identity)
            # Globs expand hidden directories only for explicitly dotted components.
            subdirs[:] = [name for name in subdirs if not name.startswith('.') or any(fnmatch(name, part) for part in hidden_patterns)]
    except (OSError, RuntimeError):
        return False
    return True


def _can_expand_recursive_glob(root: Path, pattern: str, selected: Set[Path]) -> bool:
    parts = Path(pattern).parts
    recursive_at = parts.index('**')
    if '..' in parts[recursive_at:] or not any(path.is_dir() for path in selected):
        return False
    stem = join(escape(str(root)), str(Path(*parts[:recursive_at])))
    paths = (_collection_path(path) for path in iglob(stem))  # noqa: PTH207 - match pytest's glob expansion
    directories = [path for path in paths if path.is_dir()]
    if any(selected.isdisjoint((path, *path.parents)) for path in directories):
        return False
    hidden_patterns = [part for part in parts[recursive_at:-1] if part.startswith('.')]
    return all(_can_walk_recursive_glob(path, hidden_patterns) for path in directories)


def _full_collection_root(
    config: pytest.Config,
    collected_paths: Iterable[Path] = (),
    initial_paths: Iterable[Path] = (),
    discovered_paths: Optional[Mapping[Path, bool]] = None,
    collection_args: Optional[Tuple[str, ...]] = None,
) -> Optional[Path]:
    if _selection_filters_active(config):
        return None

    invocation = getattr(config, 'invocation_params', None)
    cwd = invocation.dir if invocation is not None else Path(getattr(config, 'invocation_dir', None) or Path.cwd())
    root = getattr(config, 'rootpath', None) or Path(getattr(config, 'rootdir', cwd))
    testpaths = config.getini('testpaths')
    ini_path = getattr(config, 'inipath', None) or getattr(config, 'inifile', None)
    ini_file = _collection_path(cwd / str(ini_path)) if ini_path is not None else None
    if ini_file is not None and ini_file.is_file() and (ini_file.parent == root or ini_file.parent in root.parents):
        root = ini_file.parent
    elif config.getoption('rootdir', False):
        if cwd != root and root not in cwd.parents:
            root, testpaths = cwd, ()  # Pytest uses the invocation directory outside rootdir.
    elif ini_file is not None:
        root = cwd
    args = tuple(config.args) if collection_args is None else collection_args
    initial_args = config.getoption('_antitesting_initial_args', tuple(config.args))
    args_source = getattr(config, 'args_source', None)
    uses_default_paths = args_source.name != 'ARGS' if args_source is not None else not config.getoption('file_or_dir', config.args)
    if uses_default_paths and testpaths is config.args:
        testpaths = initial_args  # Older pytest shares the lists until a plugin rewrites the arguments.
    uses_default_paths = uses_default_paths and args == initial_args
    if uses_default_paths and args and cwd == root:
        return root

    pyargs = config.getoption('pyargs', False)
    has_module_args = pyargs and not uses_default_paths and any(_looks_like_module(arg.partition('::')[0]) for arg in args)
    selected = {_collection_path(cwd / arg) for arg in args if '::' not in arg}
    if not selected or has_module_args:
        return None
    if pyargs:
        if any(_looks_like_module(path) or '::' in path for path in testpaths):
            return None
        defaults = {_collection_path(root / path) for path in testpaths} or {root}
    elif any(
        '**' in Path(pattern).parts and (len(args) != len(selected) or not _can_expand_recursive_glob(root, pattern, selected))
        for pattern in testpaths
    ):
        return None
    else:
        escaped_root = escape(str(root))
        defaults = {
            _collection_path(path)
            for pattern in testpaths
            for path in iglob(join(escaped_root, pattern), recursive=True)  # noqa: PTH207 - match pytest's glob expansion
        } or {root}

    node_paths = {_collection_path(cwd / arg.partition('::')[0]) for arg in args if '::' in arg}
    boundaries = (node_paths | set(initial_paths)) - selected  # Some pytest versions resolve positional symlinks.
    observed: Set[Path] = set()
    required_collectors = _required_file_collectors(config.pluginmanager)
    for path in collected_paths:
        for parent in (path, *path.parents):
            if parent in boundaries:
                break
            if parent != path or path.suffix not in required_collectors:
                observed.add(parent)
            if parent in selected:
                break  # Items from an explicit path only attest to that path and its descendants.
    resolution_paths = {parent for path in selected | boundaries for parent in (path, *path.parents)}
    # A skip or a legacy ignore check can also occur during argument resolution.
    observed.update(path for path, reported in (discovered_paths or {}).items() if reported or path not in resolution_paths)
    if hasattr(pytest, 'Directory') and discovered_paths is not None:
        # Overlapping arguments can suppress the broader collection in pytest 8.
        overlapping = node_paths | {parent for path in selected | boundaries for parent in path.parents}
        selected -= overlapping.difference(discovered_paths)
    full_root = next((parent for parent in reversed(root.parents) if parent in selected), root)
    return full_root if all(
        path in selected if selected.isdisjoint(path.parents) else path in observed
        for path in defaults
    ) else None


def _conftest_file(plugin: object) -> Optional[Path]:
    filename = getattr(plugin, '__file__', None) if isinstance(plugin, ModuleType) else None
    if isinstance(filename, str) and Path(filename).name == 'conftest.py':
        return Path(filename).absolute()
    return None


def _plugin_sources(
    plugins: Mapping[HookOwner, Optional[object]], owners: Iterable[HookOwner],
    registrations: Dict[RegistrationName, List[HookOwner]], latest: Mapping[str, HookOwner],
    entry_points: Mapping[int, List[object]],
) -> Set[RegistrationName]:
    pending = list(owners)
    seen: Set[HookOwner] = set()
    sources: Set[RegistrationName] = set()
    while pending:
        owner = pending.pop()
        if owner in seen:
            continue
        plugin = plugins[owner]
        seen.add(owner)
        current = latest.get(owner.name) == owner
        aliases: Set[RegistrationName] = {owner}
        aliases.update(EntryPointOwner(owner.name, id(dist), dist) for dist in entry_points.get(owner.identity, ()))
        path = Path(owner.name)
        if path.is_absolute() and path.name == 'conftest.py':
            aliases.add(path)
        elif current:
            aliases.add(owner.name)
        declared: Sequence[str] = ()
        if isinstance(plugin, ModuleType):
            if isinstance(plugin.__name__, str):
                aliases.add(HookOwner(plugin.__name__, owner.identity))
                if current and not path.is_absolute():
                    aliases.add(plugin.__name__)
            conftest = _conftest_file(plugin)
            if conftest is not None:
                aliases.add(conftest)
            specs = getattr(plugin, 'pytest_plugins', None)
            if isinstance(specs, str):
                declared = specs.split(',')
            elif isinstance(specs, Sequence) and not isinstance(specs, ModuleType):
                declared = specs
        sources.update(aliases)
        children = [child for alias in aliases for child in registrations.get(alias, ())]
        pending.extend(children)
        known_names = {child.name for child in children}
        pending.extend(latest[name] for name in declared if name not in known_names and name in latest)
    return sources


def _inherited_sources(config: pytest.Config, root: Path) -> Tuple[Set[RegistrationName], Set[Path]]:
    ancestors: Set[HookOwner] = set()
    local: Set[HookOwner] = set()
    registered: Set[Path] = set()
    manager = config.pluginmanager
    startup = _startup_plugins.get(manager)
    history = _plugin_registrations.get(manager, {})
    plugins: Dict[HookOwner, Optional[object]] = {
        owner: registration.module() if registration.module is not None else None
        for owner, registration in history.items()
    }
    active = {HookOwner(name, id(plugin)): plugin for name, plugin in manager.list_name_plugin() if plugin is not None}
    plugins.update(active)
    latest = {owner.name: owner for owner in (*plugins, *active)}
    seen_conftest = False
    for owner, plugin in plugins.items():
        path = Path(owner.name)
        conftest = _conftest_file(plugin)
        if conftest is not None:
            registered.add(conftest)
        if path.is_absolute() and path.name == 'conftest.py':
            seen_conftest = True
            registered.add(path)
            if path.parent in root.parents:
                ancestors.add(owner)
            else:
                local.add(owner)
        elif startup is None and not seen_conftest:
            local.add(owner)
    if not ancestors:
        return set(), registered

    local.update(startup or ())
    supplied = getattr(getattr(config, 'invocation_params', None), 'plugins', None) or ()
    explicit = set(config.getoption('plugins', ()) or ())
    explicit.update(plugin for plugin in supplied if isinstance(plugin, str))
    startup_names = {owner.name for owner in startup or ()}
    local.update(latest[name] for name in explicit if name not in startup_names and name in latest)
    direct = {id(plugin) for plugin in supplied if not isinstance(plugin, str)}
    local.update(owner for owner in plugins if owner.identity in direct)

    registrations: Dict[RegistrationName, List[HookOwner]] = {}
    for owner, registration in history.items():
        if registration.source is not None:
            registrations.setdefault(registration_owner(registration.source, registered), []).append(owner)
    # Pluggy retains the distributions even if their plugin registrations are replayed later.
    entry_points: Dict[int, List[object]] = {}
    for plugin, dist in manager.list_plugin_distinfo():
        entry_points.setdefault(id(plugin), []).append(getattr(dist, '_dist', dist))
    inherited = _plugin_sources(plugins, ancestors, registrations, latest, entry_points) - _plugin_sources(plugins, local, registrations, latest, entry_points)
    return inherited, registered


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> Generator[None, None, None]:
    # Selection plugins can replace config.args without changing its recorded source.
    config.option._antitesting_initial_args = tuple(config.args)
    yield


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    manager = early_config.pluginmanager
    snapshot = set(_plugin_registrations.get(manager, {}))
    snapshot.update(HookOwner(name, id(plugin)) for name, plugin in manager.list_name_plugin() if plugin is not None)
    _startup_plugins.setdefault(manager, snapshot)


def _record_plugin_registration(plugin: object, plugin_name: str, manager: pytest.PytestPluginManager) -> None:
    source = _registration_source(plugin, plugin_name)
    history = _plugin_registrations.setdefault(manager, {})
    owner = HookOwner(plugin_name, id(plugin))
    history.pop(owner, None)
    history[owner] = _PluginRegistration(
        source if source != plugin_name else None, ref(plugin) if isinstance(plugin, ModuleType) else None,
    )


def _record_legacy_plugin_registration(plugin: object, manager: pytest.PytestPluginManager) -> None:
    name = manager.get_name(plugin)
    if name is None:
        frame = _registration_frame(plugin)
        if frame is not None and frame.f_locals.get('self') is manager:
            recorded = frame.f_locals.get('plugin_name') or frame.f_locals.get('ret')
            if isinstance(recorded, str):
                name = recorded
    if name is None and isinstance(plugin, ModuleType) and isinstance(plugin.__name__, str):
        name = plugin.__name__
    if name is not None:
        _record_plugin_registration(plugin, name, manager)


pytest_plugin_registered = (
    _record_plugin_registration if 'plugin_name' in signature(plugin_registered_spec).parameters
    else _record_legacy_plugin_registration
)


class _ObservedFileCollectors:
    def __init__(self, nodes: Any, observe: Callable[[Node], Node]) -> None:
        self._nodes = nodes
        self._observe = observe

    def __repr__(self) -> str:
        return repr(self._nodes)

    def __iter__(self) -> Iterator[Node]:
        return map(self._observe, self._nodes)

    def __len__(self) -> int:
        return len(self._nodes)

    def __bool__(self) -> bool:
        return bool(self._nodes)

    def __contains__(self, node: object) -> bool:
        return node in self._nodes

    def __getitem__(self, index: Union[int, slice]) -> Union[Node, _ObservedFileCollectors]:
        value = self._nodes[index]
        return _ObservedFileCollectors(value, self._observe) if isinstance(index, slice) else self._observe(value)


def _node_path(node: Node) -> Path:
    return node.path if hasattr(Node, 'path') else Path(str(node.fspath))


def _python_child_key(child: Node) -> Union[int, Tuple[Type[Node], str]]:
    for kind in (pytest.Function, pytest.Class):
        if isinstance(child, kind):
            return kind, child.nodeid
    return id(child)


class _PythonModules:
    def __init__(self) -> None:
        self._created: Dict[int, pytest.Module] = {}
        self._paths: Set[Path] = set()
        self._parsed: Dict[int, Tuple[pytest.Module, List[Node]]] = {}

    def observe(self, node: object, result: Any, created: bool) -> None:
        if not isinstance(node, pytest.Module):
            return
        if created:
            self._paths.add(_node_path(node))
            self._created[id(node)] = node
        elif result is not None and type(node) not in _PYTHON_COLLECTORS:
            items = list.__iter__(result) if isinstance(result, list) else (result,)
            self._parsed.setdefault(id(node), (node, []))[1].extend(items)

    def collected(self, node: pytest.Collector, children: Optional[Sequence[Node]]) -> bool:
        if id(node) in self._created:
            return True
        if not isinstance(node, pytest.Module) or type(node) in _PYTHON_COLLECTORS or children is None:
            return False
        _, parsed = self._parsed.pop(id(node), (node, []))
        if parsed:
            kept = {_python_child_key(child) for child in children}
            return all(_python_child_key(child) in kept for child in parsed)
        return not children and _node_path(node) in self._paths and hasattr(node, '_obj')


def _collected_text_doctests(node: pytest.File, children: Optional[Sequence[Node]]) -> bool:
    if children:
        return any(isinstance(child, doctest_plugin.DoctestItem) for child in children)
    if children is None or not isinstance(node.parent, pytest.Collector):
        return False
    input_path: Any = node.path if hasattr(Node, 'path') else node.fspath
    return doctest_plugin._is_doctest(node.config, input_path, node.parent)


def _report_children(result: Optional[Sequence[Node]]) -> Optional[Sequence[Node]]:
    if type(result) in (list, tuple):
        return result
    iterator = getattr(type(result), '__iter__', None)
    if iterator in (list.__iter__, tuple.__iter__):
        return tuple(iterator(result))
    return None


def _reported_collection_path(
    node: pytest.Collector, required_collectors: Mapping[str, Type[pytest.File]], supports_directories: bool,
    python_module: bool, children: Optional[Sequence[Node]],
) -> Optional[Path]:
    path = _node_path(node)
    required = required_collectors.get(path.suffix)
    if isinstance(node, pytest.File):
        if required is None or (isinstance(node, required) and type(node).collect is required.collect):
            return path
        if required is pytest.Module:
            return path if type(node) in _PYTHON_COLLECTORS or python_module else None
        return path if isinstance(node, required) and _collected_text_doctests(node, children) else None

    parent = node.parent
    if parent is None or (path == _node_path(parent) and not isinstance(parent, pytest.Session)):
        return None
    with suppress(OSError):
        if (supports_directories and path.is_dir()) or (required is None and path.is_file()):
            return path
    return None


def _install_collection_observer(config: pytest.Config, after: Callable[..., None]) -> None:
    manager = config.pluginmanager
    previous = manager._inner_hookexec
    legacy_tracer = getattr(pluggy, '_TracedHookExecution', ())
    # Pluggy 0.6 permits a delegating callable between tracers.
    if isinstance(previous, legacy_tracer):
        manager._inner_hookexec = partial(previous)
    undo = manager.add_hookcall_monitoring(lambda *_args: None, after)
    if isinstance(manager._inner_hookexec, legacy_tracer):
        manager._inner_hookexec = partial(manager._inner_hookexec)
    installed = manager._inner_hookexec

    def cleanup() -> None:
        if manager._inner_hookexec is installed:
            undo()
            manager._inner_hookexec = previous

    config.add_cleanup(cleanup)


@pytest.hookimpl(hookwrapper=True)
def pytest_collection(session: pytest.Session) -> Generator[None, Any, None]:
    required_collectors = _required_file_collectors(session.config.pluginmanager)
    supports_directories = hasattr(pytest, 'Directory')
    discovered: Optional[Dict[Path, bool]] = _discovered.setdefault(session, {})
    legacy_files: Dict[int, Tuple[Node, Path]] = {}
    python_modules: Optional[_PythonModules] = _PythonModules()
    reports: Dict[int, Tuple[object, Path, bool]] = {}

    def observe_file(node: Node, path: Path) -> Node:
        if _node_path(node) != path:
            legacy_files[id(node)] = node, path
        return node

    def after(outcome: Any, hook_name: str, _methods: object, kwargs: Mapping[str, Any]) -> None:
        if discovered is None or python_modules is None or outcome.excinfo is not None:
            return
        if hook_name in ('pytest_pycollect_makemodule', 'pytest_pycollect_makeitem'):
            result = outcome.get_result()
            created = hook_name == 'pytest_pycollect_makemodule'
            python_modules.observe(result if created else kwargs['collector'], result, created)
        elif hook_name == 'pytest_make_collect_report':
            report = outcome.get_result()
            if not report.failed:
                node = kwargs['collector']
                legacy = legacy_files.get(id(node))
                children = _report_children(report.result)
                python_module = python_modules.collected(node, children)
                path = legacy[1] if legacy else _reported_collection_path(node, required_collectors, supports_directories, python_module, children)
                if path is not None:
                    # Retain the object so its identity cannot be recycled before dispatch.
                    reports[id(report)] = report, path, report.passed
        elif hook_name == 'pytest_collectreport':
            # Pytest can build reports while resolving arguments and never emit them.
            if (match := reports.pop(id(kwargs['report']), None)) is not None:
                _, path, passed = match
                discovered[path] = passed or discovered.get(path, False)
        elif not supports_directories and hook_name == 'pytest_collect_file':
            file_path: Path = kwargs.get('file_path') or Path(str(kwargs['path']))
            if file_path.suffix not in required_collectors:
                nodes = outcome.get_result()
                if type(nodes) in (list, tuple):
                    for node in nodes:
                        observe_file(node, file_path)
                else:
                    outcome.force_result(_ObservedFileCollectors(nodes, lambda node: observe_file(node, file_path)))
        elif not supports_directories and hook_name == 'pytest_ignore_collect' and not outcome.get_result():
            path = kwargs.get('collection_path') or Path(str(kwargs['path']))
            if path.is_dir():
                discovered.setdefault(path, False)

    _install_collection_observer(session.config, after)
    try:
        yield
    finally:
        discovered = None
        python_modules = None
        legacy_files.clear()
        reports.clear()


def pytest_itemcollected(item: pytest.Item) -> None:
    _collected.setdefault(item.session, {}).setdefault(_node_path(item), set()).update(item_names(item))


def _perform_collect_args(session: pytest.Session) -> Optional[Tuple[str, ...]]:
    frame = currentframe()
    while frame is not None:
        if frame.f_globals.get('__name__') == '_pytest.main' and frame.f_code.co_name == 'perform_collect' and frame.f_locals.get('self') is session:
            if not frame.f_locals['genitems']:
                return ()  # This call collects nodes without generating test items.
            args = frame.f_locals['args']
            return tuple(session.config.args if args is None else args)
        frame = frame.f_back
    return None


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session: pytest.Session, config: pytest.Config, items: List[pytest.Item]) -> None:
    collected = _collected.pop(session, {})
    discovered = _discovered.pop(session, {})
    if not collector.tests:
        return
    args = _perform_collect_args(session)
    if args:
        _handled_collections.add(session)
    elif args == () or session in _handled_collections:
        return  # A plugin can dispatch the hook again after perform_collect returns.
    collected_names = {name for names in collected.values() for name in names}
    collected_names.update(name for item in items for name in item_names(item))
    if collector.tests.keys() <= collected_names:
        return
    initial_paths = (_collection_path(str(path)) for path in getattr(session, '_initialpaths', ()))
    root = _full_collection_root(config, collected, initial_paths, discovered, collection_args=args)
    if root is not None:
        inherited, registered = _inherited_sources(config, root)
        collector.check_unique_test_names(
            items,
            collected_names=collected_names,
            inherited_sources=inherited,
            registered_conftests=registered,
        )


@pytest.hookimpl(hookwrapper=True, trylast=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, None, None]:
    # Let capture and logging start before skipping the final item.
    if item in collector:
        skipped = pytest.skip.Exception(_DISABLED_REASON)
        skipped._use_item_location = item.location[1] is not None
        raise skipped
    yield
