import sys
from pathlib import Path
from types import CodeType, FrameType, GeneratorType, ModuleType, SimpleNamespace
from typing import Dict, Iterator, Mapping, Optional, Union, cast
from unittest.mock import Mock

import pytest

from antitesting.collector import EntryPointOwner, HookOwner
from antitesting.proxy_module import (
    _entry_point_owner,
    _executing_hook_owner,
    _hook_owner,
    _registration_frame,
    _registration_source,
)


def _frame(
    module: Union[str, ModuleType, Dict[str, object]], code: Union[str, CodeType], back: Optional[FrameType] = None,
    *, locals_: Optional[Mapping[str, object]] = None, filename: str = 'policy.py',
) -> FrameType:
    namespace: Mapping[str, object]
    if isinstance(module, str):
        namespace = {'__name__': module}
    elif isinstance(module, ModuleType):
        namespace = module.__dict__
    else:
        namespace = module
    return cast(FrameType, SimpleNamespace(
        f_globals=namespace, f_locals=locals_ or {}, f_back=back,
        f_code=SimpleNamespace(co_name=code, co_filename=filename) if isinstance(code, str) else code,
    ))


@pytest.fixture
def current_frame(monkeypatch: pytest.MonkeyPatch) -> Mock:
    current = Mock()
    monkeypatch.setattr('antitesting.proxy_module.currentframe', current)
    return current


def test_registration_frame_requires_pytest_registration() -> None:
    """Only attribute a registration to pytest when its register call is on the stack."""
    assert _registration_frame(object()) is None


@pytest.mark.parametrize('same_plugin', [True, False], ids=['same-plugin', 'replayed-plugin'])
def test_registration_frame_checks_the_module_function_and_plugin(current_frame: Mock, same_plugin: bool) -> None:
    """Find pytest's closest register frame and reject a replay for a different plugin."""
    plugin = object()
    original = _frame('_pytest.config', 'register', locals_={'plugin': plugin})
    nearest = _frame('_pytest.config', 'register', original, locals_={'plugin': object()}) if not same_plugin else original
    current_frame.return_value = _frame('helper', 'register', _frame('_pytest.config', 'setup', nearest))

    assert _registration_frame(plugin) is (original if same_plugin else None)


@pytest.mark.parametrize(('filename', 'absolute', 'configuration'), [
    ('conftest.py', True, True),
    ('conftest.py', False, False),
    ('policy.py', True, False),
])
def test_hook_owner_uses_paths_only_for_absolute_conftest_names(
    tmp_path: Path, filename: str, absolute: bool, configuration: bool,
) -> None:
    """Use object identity for ordinary registration names, including relative conftest aliases."""
    path = tmp_path / filename if absolute else Path(filename)
    plugin = object()
    name = str(path)

    assert _hook_owner(name, plugin) == (path if configuration else HookOwner(name, id(plugin)))


@pytest.mark.parametrize('locals_', [
    pytest.param({'dist': object()}, id='missing-entry-point'),
    pytest.param({'ep': SimpleNamespace(name='policy', dist=None)}, id='missing-distribution'),
])
def test_entry_point_owner_requires_entry_and_distribution(locals_: Dict[str, object]) -> None:
    """Attribute an import to an entry point only when the loader identifies both the entry and its distribution."""
    frame = Mock(spec=FrameType, f_locals=locals_)

    assert _entry_point_owner(frame) is None


@pytest.mark.parametrize('explicit_dist', [True, False], ids=['loader-distribution', 'entry-point-distribution'])
def test_entry_point_owner_keeps_the_distribution_reference(explicit_dist: bool) -> None:
    """Prefer the loader's distribution and preserve its identity and object reference."""
    entry_dist = object()
    loader_dist = object()
    expected = loader_dist if explicit_dist else entry_dist
    locals_: Dict[str, object] = {'ep': SimpleNamespace(name='policy', dist=entry_dist)}
    if explicit_dist:
        locals_['dist'] = loader_dist

    owner = _entry_point_owner(_frame('pluggy._manager', 'load_setuptools_entrypoints', locals_=locals_))

    assert owner == EntryPointOwner('policy', id(expected), expected)
    assert owner.distribution is expected


@pytest.mark.parametrize(('field', 'wrapped'), [
    pytest.param('teardown', False, id='generator'),
    pytest.param('gen', True, id='legacy-generator-pair'),
])
def test_executing_hook_owner_matches_the_active_wrapper(field: str, wrapped: bool) -> None:
    """Recover the active wrapper's owner even when another implementation has the same code.

    A regular legacy hook has no wrapper attribute and must not consume a teardown slot.
    """
    def hook() -> Iterator[None]:
        yield

    generator = cast(GeneratorType, hook())
    other = cast(GeneratorType, hook())
    hook_frame = generator.gi_frame
    assert hook_frame is not None
    active = (generator, 'metadata') if wrapped else generator
    plugin = object()
    expected = SimpleNamespace(hookwrapper=True, function=hook, plugin_name='active', plugin=plugin)
    fallback = SimpleNamespace(hookwrapper=True, function=hook, plugin_name='fallback', plugin=object())
    ordinary = SimpleNamespace(hookwrapper=False)
    caller = _frame('pluggy._callers', 'run_hooks', locals_={
        field: active, 'hook_impl': fallback, 'hook_impls': [fallback, expected, ordinary], 'teardowns': [active, other],
    })

    assert _executing_hook_owner(caller, hook_frame) == HookOwner('active', id(plugin))


def test_executing_hook_owner_falls_back_when_no_teardown_matches() -> None:
    """Retain the current hook implementation when the active generator has no matching teardown."""
    def hook() -> Iterator[None]:
        yield

    generator = cast(GeneratorType, hook())
    hook_frame = generator.gi_frame
    assert hook_frame is not None
    plugin = object()
    implementation = SimpleNamespace(function=hook, plugin_name='active', plugin=plugin)
    caller = _frame('pluggy._callers', 'run_hooks', locals_={
        'gen': generator, 'hook_impl': implementation, 'teardowns': [hook()],
    })

    assert _executing_hook_owner(caller, hook_frame) == HookOwner('active', id(plugin))


@pytest.mark.parametrize('loader', ['pluggy', 'pluggy._manager'])
def test_registration_source_recognizes_only_the_entry_point_loader(current_frame: Mock, loader: str) -> None:
    """Find the real entry point even when unrelated frames contain lookalike locals."""
    dist = object()
    entry = SimpleNamespace(name='parent_policy', dist=dist)
    decoy = SimpleNamespace(name='decoy', dist=object())
    actual = _frame(loader, 'load_setuptools_entrypoints', locals_={'ep': entry})
    helper = _frame('policy.helper', 'configure', actual)
    incomplete = _frame(loader, 'load_setuptools_entrypoints', helper)
    unrelated_loader = _frame('helper', 'load_setuptools_entrypoints', incomplete, locals_={'ep': decoy})
    unrelated_hook = _frame('pluggy._manager', 'run_hooks', unrelated_loader, locals_={'ep': decoy})
    current_frame.return_value = SimpleNamespace(f_back=unrelated_hook)

    owner = _registration_source()

    assert isinstance(owner, EntryPointOwner)
    assert owner == EntryPointOwner('parent_policy', id(dist), dist)
    assert owner.distribution is dist


@pytest.mark.parametrize('has_importspec', [True, False], ids=['qualified-import', 'legacy-local'])
def test_registration_source_uses_the_imported_object_for_a_plugin_alias(
    current_frame: Mock, monkeypatch: pytest.MonkeyPatch, has_importspec: bool,
) -> None:
    """Keep the registered name and the actual module identity across pytest's import naming."""
    module = ModuleType('_pytest.pytester')
    alias = 'pytester' if has_importspec else module.__name__
    context = {'modname': alias}
    if has_importspec:
        context['importspec'] = module.__name__
    monkeypatch.setitem(sys.modules, module.__name__, module)
    actual = _frame('_pytest.config', 'import_plugin', locals_=context)
    decoy = _frame('helper', 'import_plugin', actual, locals_={'modname': 'wrong'})
    current_frame.return_value = SimpleNamespace(f_back=decoy)

    assert _registration_source() == HookOwner(alias, id(module))


@pytest.mark.parametrize('alias', ['registered_alias', None], ids=['aliased', 'canonical'])
def test_registration_source_uses_the_declaring_plugins_registration(
    monkeypatch: pytest.MonkeyPatch, alias: Optional[str],
) -> None:
    """Use the manager's name for a module declaring a dependent plugin, with a canonical fallback."""
    module = ModuleType('declaring_plugin')
    manager = SimpleNamespace(get_name=lambda candidate: alias if candidate is module else None)
    declaring = _frame('_pytest.config', 'consider_module', locals_={'mod': module, 'self': manager})
    monkeypatch.setattr('antitesting.proxy_module._registration_frame', Mock(return_value=SimpleNamespace(f_back=declaring)))

    assert _registration_source(object()) == HookOwner(alias or module.__name__, id(module))


@pytest.mark.parametrize('is_module', [True, False], ids=['unnamed-module', 'nonmodule'])
def test_registration_source_ignores_incomplete_declarations(monkeypatch: pytest.MonkeyPatch, is_module: bool) -> None:
    """Keep looking for the source when a declaration supplies no identifiable owner."""
    module = ModuleType('declaring_plugin')
    module.__dict__['__name__'] = None
    manager = SimpleNamespace(get_name=lambda _candidate: None)
    caller = _frame('policy.helper', 'configure')
    declaring = _frame('_pytest.config', 'consider_module', caller, locals_={
        'mod': module if is_module else object(), 'self': manager,
    })
    monkeypatch.setattr('antitesting.proxy_module._registration_frame', Mock(return_value=SimpleNamespace(f_back=declaring)))

    assert _registration_source(object()) == 'policy.helper'


@pytest.mark.parametrize('infra', ['pluggy', 'pluggy._manager', 'pytest.helpers'])
def test_registration_source_falls_back_to_the_nearest_user_helper(current_frame: Mock, infra: str) -> None:
    """Ignore framework frames and keep the closest ordinary caller when no owner is registered."""
    outer = _frame('policy.outer', 'configure')
    helper = _frame('policy.helper', 'install', outer)
    current_frame.return_value = SimpleNamespace(f_back=_frame(infra, 'invoke', helper))

    assert _registration_source() == 'policy.helper'


@pytest.mark.parametrize('entry', ['module', 'replaced-module', 'direct-hook'])
def test_registration_source_prefers_the_first_identified_user_owner(
    current_frame: Mock, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    """Keep the closest identified owner and require the real module globals before using its ID."""
    module = ModuleType('policy.owner')
    monkeypatch.setitem(sys.modules, module.__name__, module)
    outer = _frame('policy.outer', 'pytest_sessionstart')
    if entry == 'direct-hook':
        owner = _frame(module, 'pytest_configure', outer)
    else:
        namespace = module if entry == 'module' else dict(module.__dict__)
        owner = _frame(namespace, '<module>', outer)
    current_frame.return_value = SimpleNamespace(f_back=_frame('policy.helper', 'install', owner))

    assert _registration_source() == (HookOwner(module.__name__, id(module)) if entry == 'module' else module.__name__)


@pytest.mark.parametrize('dispatcher', ['pluggy', 'pluggy._callers', 'unrelated'])
def test_registration_source_checks_the_framework_before_using_hook_impl(current_frame: Mock, dispatcher: str) -> None:
    """Honor Pluggy's executing owner while ignoring equivalent locals in a user function."""
    def implementation() -> None:
        pass

    plugin = object()
    context = {'hook_impl': SimpleNamespace(function=implementation, plugin_name='registered_policy', plugin=plugin)}
    wrapper = _frame(dispatcher, 'multicall', locals_=context)
    caller = _frame('policy.helper', implementation.__code__, wrapper)
    current_frame.return_value = SimpleNamespace(f_back=caller)

    expected = 'policy.helper' if dispatcher == 'unrelated' else HookOwner('registered_policy', id(plugin))
    assert _registration_source() == expected


@pytest.mark.parametrize('with_conftest', [False, True], ids=['framework-only', 'conftest-top-level'])
def test_registration_source_handles_a_framework_frame_without_a_caller(
    current_frame: Mock, tmp_path: Path, with_conftest: bool,
) -> None:
    """Treat framework metadata without a user hook frame as missing source information."""
    def implementation() -> None:
        pass

    context = {'hook_impl': SimpleNamespace(function=implementation, plugin_name='unrelated', plugin=object())}
    framework = _frame('pluggy._manager', 'multicall', locals_=context)
    conftest = tmp_path / 'conftest.py'
    root = _frame('conf', '<module>', framework, filename=str(conftest)) if with_conftest else framework
    current_frame.return_value = SimpleNamespace(f_back=root)

    assert _registration_source() == ((conftest,) if with_conftest else None)


def test_registration_source_keeps_an_imported_conftest_and_its_caller(current_frame: Mock, tmp_path: Path) -> None:
    """Preserve both the candidate conftest path and its fallback caller for later resolution."""
    path = tmp_path / 'helper' / 'conftest.py'
    caller = _frame('policy.caller', 'import_helper')
    current_frame.return_value = SimpleNamespace(f_back=_frame('helper', '<module>', caller, filename=str(path)))

    assert _registration_source() == (path, 'policy.caller')


def test_registration_source_uses_the_file_of_a_conftest_helper(current_frame: Mock, tmp_path: Path) -> None:
    """Attribute a direct call from a conftest helper to its file."""
    path = tmp_path / 'conftest.py'
    current_frame.return_value = SimpleNamespace(f_back=_frame('alias', 'install', filename=str(path)))

    assert _registration_source() == path
