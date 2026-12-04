from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Tuple, cast
from unittest.mock import MagicMock, Mock
from weakref import ref

import pytest

from antitesting.collector import EntryPointOwner, HookOwner
from antitesting.plugin import (
    _inherited_sources,
    _plugin_registrations,
    _plugin_sources,
    _PluginRegistration,
    _record_legacy_plugin_registration,
    _record_plugin_registration,
    _startup_plugins,
)


@pytest.fixture
def manager() -> Mock:
    plugin_manager = Mock(spec=pytest.PytestPluginManager)
    plugin_manager.list_name_plugin.return_value = []
    plugin_manager.list_plugin_distinfo.return_value = []
    return plugin_manager


def _config(manager: Mock, *, supplied: Tuple[object, ...] = (), explicit: Tuple[str, ...] = ()) -> pytest.Config:
    return cast(pytest.Config, SimpleNamespace(
        pluginmanager=manager, invocation_params=SimpleNamespace(plugins=supplied),
        getoption={'plugins': explicit}.get,
    ))


def test_plugin_sources_continues_after_a_cycle() -> None:
    """Visit the independent source even when the other dependency leads back to a seen plugin.

    Bound the allowed lookups so that revisiting a cyclic dependency fails promptly.
    """
    first, second, independent = (HookOwner(name, index) for index, name in enumerate(('first', 'second', 'independent')))
    plugins = MagicMock(spec=dict)
    plugins.__getitem__.side_effect = (None, None, None)

    sources = _plugin_sources(
        plugins, [independent, first], {first: [second], second: [first]},
        {owner.name: owner for owner in (first, second, independent)}, {},
    )

    assert sources == {first, second, independent, 'first', 'second', 'independent'}


@pytest.mark.parametrize('registration', ['current', 'historical', 'absolute'])
def test_plugin_module_aliases_follow_the_current_registration(tmp_path: Path, registration: str) -> None:
    """Keep object identities for old registrations and plain aliases for the current module."""
    module = ModuleType('policy_module')
    name = str(tmp_path / 'plugin.py') if registration == 'absolute' else 'policy_alias'
    owner = HookOwner(name, id(module))
    other = ModuleType('replacement')
    latest = HookOwner(name, id(other)) if registration == 'historical' else owner
    sources = _plugin_sources({owner: module}, [owner], {}, {name: latest}, {})
    aliases = {name, module.__name__} if registration == 'current' else ({name} if registration == 'absolute' else set())

    assert sources == {owner, HookOwner(module.__name__, id(module)), *aliases}


def test_plugin_sources_keeps_the_alias_of_an_unnamed_module() -> None:
    """Use the registration alias when the module supplies no usable name."""
    module = ModuleType('policy')
    module.__dict__['__name__'] = None
    owner = HookOwner('policy_alias', id(module))

    assert _plugin_sources({owner: module}, [owner], {}, {owner.name: owner}, {}) == {owner, owner.name}


@pytest.mark.parametrize('absolute', [True, False], ids=['registered-configuration-path', 'ordinary-alias'])
def test_plugin_sources_recognizes_only_absolute_conftest_aliases(tmp_path: Path, absolute: bool) -> None:
    """Recover a conftest's path from its registered name even if its module is gone."""
    path = tmp_path / 'conftest.py'
    owner = HookOwner(str(path) if absolute else path.name, 1)

    sources = _plugin_sources({owner: None}, [owner], {}, {owner.name: owner}, {})

    assert sources == {owner, path if absolute else path.name}


def test_inherited_sources_distinguishes_registered_conftest_paths(
    tmp_path: Path, manager: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recognize conftest paths from both historical names and live module files."""
    monkeypatch.chdir(tmp_path)
    parent = tmp_path / 'conftest.py'
    _plugin_registrations[manager] = {HookOwner(str(parent), 1): _PluginRegistration(None, None)}
    aliased = ModuleType('aliased')
    aliased.__file__ = 'aliased/conftest.py'
    ordinary = ModuleType('ordinary')
    ordinary.__file__ = str(tmp_path / 'ordinary.py')
    manager.list_name_plugin.return_value = [('aliased', aliased), (ordinary.__file__, ordinary),
                                            ('conftest.py', SimpleNamespace(__file__='pretender/conftest.py'))]

    _, registered = _inherited_sources(_config(manager), tmp_path / 'nested')

    assert registered == {parent, tmp_path / 'aliased' / 'conftest.py'}


def test_inherited_sources_uses_the_registered_path_from_a_compound_origin(tmp_path: Path, manager: Mock) -> None:
    """Attach an imported policy to its registered parent when other source paths are unregistered."""
    parent = tmp_path / 'conftest.py'
    imported = tmp_path / 'helper' / 'conftest.py'
    policy = ModuleType('policy')
    policy_owner = HookOwner('policy', id(policy))
    _startup_plugins[manager] = set()
    _plugin_registrations[manager] = {
        HookOwner(str(parent), 1): _PluginRegistration(None, None),
        policy_owner: _PluginRegistration((imported, parent, 'fallback'), ref(policy)),
    }

    inherited, registered = _inherited_sources(_config(manager), tmp_path / 'nested')

    assert policy_owner in inherited
    assert registered == {parent}


def test_inherited_sources_resolves_active_declarations_without_history(tmp_path: Path, manager: Mock) -> None:
    """Follow a parent conftest's active dependency without treating a blocked name as a plugin."""
    parent = ModuleType('parent')
    parent.__dict__['pytest_plugins'] = ('policy', 'blocked')
    parent_name = str(tmp_path / 'conftest.py')
    policy = ModuleType('policy')
    _startup_plugins[manager] = set()
    _plugin_registrations[manager] = {HookOwner(parent_name, id(parent)): _PluginRegistration(None, ref(parent))}
    manager.list_name_plugin.return_value = [('policy', policy), ('blocked', None)]

    inherited, _ = _inherited_sources(_config(manager), tmp_path / 'nested')

    assert HookOwner('policy', id(policy)) in inherited
    assert 'blocked' not in inherited


@pytest.mark.parametrize('activation', ['inherited', 'cli', 'module-name', 'object', 'different-object'])
def test_explicit_activation_takes_precedence_over_an_inherited_declaration(
    tmp_path: Path, manager: Mock, activation: str,
) -> None:
    """Keep explicitly enabled policies local even when a parent conftest also declares them.

    An empty startup snapshot makes each form of explicit activation supply its own evidence.
    """
    parent = ModuleType('parent')
    parent.__dict__['pytest_plugins'] = ('policy_alias',)
    policy = ModuleType('policy_module')
    alias = 'policy_alias'
    manager.list_name_plugin.return_value = [(str(tmp_path / 'conftest.py'), parent), (alias, policy)]
    _startup_plugins[manager] = set()
    supplied = {
        'module-name': (alias,), 'object': (policy,), 'different-object': (ModuleType(policy.__name__),),
    }.get(activation, ())
    config = _config(manager, supplied=supplied, explicit=(alias,) if activation == 'cli' else ())

    inherited, _ = _inherited_sources(config, tmp_path / 'nested')

    assert (HookOwner(alias, id(policy)) in inherited) is (activation in ('inherited', 'different-object'))


def test_reregistered_plugin_moves_after_the_parent_conftest(
    tmp_path: Path, manager: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the latest registration order to recover scope when the startup snapshot is absent."""
    policy = ModuleType('policy')
    parent = ModuleType('parent')
    name = str(tmp_path / 'conftest.py')
    owner = HookOwner('policy', id(policy))
    monkeypatch.setattr('antitesting.plugin._registration_source', lambda _plugin, alias: Path(name) if alias == 'policy' else None)
    _record_plugin_registration(policy, owner.name, manager)
    _record_plugin_registration(parent, name, manager)
    config = _config(manager)
    root = tmp_path / 'nested'

    inherited, _ = _inherited_sources(config, root)
    assert owner not in inherited

    _record_plugin_registration(policy, owner.name, manager)

    inherited, _ = _inherited_sources(config, root)
    assert owner in inherited


@pytest.mark.parametrize('wrapped', [True, False], ids=['distribution-facade', 'raw-distribution'])
def test_inherited_entry_point_preserves_distribution_identity(tmp_path: Path, manager: Mock, wrapped: bool) -> None:
    """Follow dependencies recorded against the entry point's original distribution.

    EntryPointOwner excludes distribution from equality, so also verify its retained reference.
    """
    parent = ModuleType('parent')
    parent.__dict__['pytest_plugins'] = ('policy_entry',)
    policy = ModuleType('policy_module')
    leaf = ModuleType('leaf')
    leaf_owner = HookOwner('leaf', id(leaf))
    dist = object()
    entry = EntryPointOwner('policy_entry', id(dist), dist)
    _startup_plugins[manager] = set()
    _plugin_registrations[manager] = {leaf_owner: _PluginRegistration(entry, ref(leaf))}
    manager.list_name_plugin.return_value = [(str(tmp_path / 'conftest.py'), parent), ('policy_entry', policy)]
    manager.list_plugin_distinfo.return_value = [(policy, SimpleNamespace(_dist=dist) if wrapped else dist)]

    inherited, _ = _inherited_sources(_config(manager), tmp_path / 'nested')

    assert leaf_owner in inherited
    retained = next(source for source in inherited if isinstance(source, EntryPointOwner) and source == entry)
    assert retained.distribution is dist


@pytest.mark.parametrize('name_key', ['plugin_name', 'ret'])
def test_legacy_registration_recovers_a_name_from_the_active_frame(
    name_key: str, manager: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use either legacy frame name when the manager no longer knows the registered name."""
    plugin = object()
    manager.get_name.return_value = None
    frame = SimpleNamespace(f_locals={'self': manager, name_key: 'registered_alias'})
    record = Mock()
    monkeypatch.setattr('antitesting.plugin._registration_frame', Mock(return_value=frame))
    monkeypatch.setattr('antitesting.plugin._record_plugin_registration', record)

    _record_legacy_plugin_registration(plugin, manager)

    record.assert_called_once_with(plugin, 'registered_alias', manager)


@pytest.mark.parametrize('source', ['manager', 'invalid-frame-name', 'unrelated-frame', 'unknown-object'])
def test_legacy_registration_uses_the_next_available_name(
    source: str, manager: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prefer the manager's name, then use the module when trusted frame metadata is unavailable."""
    plugin = object() if source == 'unknown-object' else ModuleType('policy_module')
    manager.get_name.return_value = 'registered_alias' if source == 'manager' else None
    context = {'self': manager, 'ret': 42} if source == 'invalid-frame-name' else {'self': object(), 'ret': 'foreign_alias'}
    frame = None if source == 'unknown-object' else SimpleNamespace(f_locals=context)
    monkeypatch.setattr('antitesting.plugin._registration_frame', Mock(return_value=frame))
    record = Mock()
    monkeypatch.setattr('antitesting.plugin._record_plugin_registration', record)

    _record_legacy_plugin_registration(plugin, manager)

    if source == 'unknown-object':
        record.assert_not_called()
    else:
        expected = 'registered_alias' if source == 'manager' else 'policy_module'
        record.assert_called_once_with(plugin, expected, manager)
