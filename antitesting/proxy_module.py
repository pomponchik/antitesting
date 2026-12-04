from inspect import currentframe
from pathlib import Path
from sys import modules
from types import FrameType, ModuleType
from typing import List, Optional

from antitesting.collector import (
    DisabledTestsCollector,
    EntryPointOwner,
    HookOwner,
    RegistrationName,
    RegistrationSource,
)
from antitesting.state import collector


def _executing_hook_owner(pluggy_frame: FrameType, hook_frame: FrameType) -> Optional[RegistrationName]:
    context = pluggy_frame.f_locals
    implementation = context.get('hook_impl')
    active = context.get('teardown') or context.get('gen')
    generator = active[0] if isinstance(active, tuple) and active else active
    if getattr(generator, 'gi_frame', None) is hook_frame:
        wrappers = (
            hook for hook in reversed(context.get('hook_impls', ()))
            if hook.hookwrapper or getattr(hook, 'wrapper', False)
        )
        # Teardowns preserve the order in which Pluggy entered the wrappers.
        for teardown, hook in zip(context.get('teardowns', ()), wrappers):
            if teardown is active:
                implementation = hook
                break
    function = getattr(implementation, 'function', None)
    owner = getattr(implementation, 'plugin_name', None)
    plugin = getattr(implementation, 'plugin', None)
    if plugin is not None and isinstance(owner, str) and getattr(function, '__code__', None) is hook_frame.f_code:
        return _hook_owner(owner, plugin)
    return None


def _registration_frame(plugin: object) -> Optional[FrameType]:
    frame = currentframe()
    while frame is not None:
        if frame.f_globals.get('__name__') == '_pytest.config' and frame.f_code.co_name == 'register':
            # The same hook can replay a different plugin's registration.
            return frame if frame.f_locals.get('plugin') is plugin else None
        frame = frame.f_back
    return None


def _hook_owner(name: str, plugin: object) -> RegistrationName:
    path = Path(name)
    return path if path.is_absolute() and path.name == 'conftest.py' else HookOwner(name, id(plugin))


def _entry_point_owner(frame: FrameType) -> Optional[EntryPointOwner]:
    entry = frame.f_locals.get('ep')
    distribution = frame.f_locals.get('dist', getattr(entry, 'dist', None))
    if entry is not None and distribution is not None:
        return EntryPointOwner(entry.name, id(distribution), distribution)
    return None


def _registration_source(
    registered_plugin: Optional[object] = None, registered_name: Optional[str] = None,
) -> Optional[RegistrationSource]:
    conftests: List[Path] = []
    caller: Optional[RegistrationName] = None
    entry_source: Optional[RegistrationName] = None
    caller_frame: Optional[FrameType] = None
    start = _registration_frame(registered_plugin) if registered_plugin is not None else currentframe()
    frame = start.f_back if start is not None else None
    while frame is not None:
        module = frame.f_globals.get('__name__')
        name = frame.f_code.co_name
        path = Path(frame.f_code.co_filename)
        if path.name == 'conftest.py' and name == '<module>':
            conftests.append(path.absolute())
            frame = frame.f_back
            caller_frame = None
            continue
        if registered_plugin is None and module in ('pluggy', 'pluggy._manager') and name == 'load_setuptools_entrypoints':
            if (entry := _entry_point_owner(frame)) is not None:
                entry_source = entry
                break
        if module == '_pytest.config' and name == 'import_plugin':
            imported = frame.f_locals.get('modname')
            if isinstance(imported, str) and imported != registered_name:
                importing = modules.get(frame.f_locals.get('importspec', imported))
                entry_source = HookOwner(imported, id(importing)) if importing is not None else imported
                break
        if registered_plugin is not None and module == '_pytest.config' and name == 'consider_module':
            declaring = frame.f_locals.get('mod')
            if isinstance(declaring, ModuleType):
                owner_name = frame.f_locals['self'].get_name(declaring) or declaring.__name__
                if isinstance(owner_name, str):
                    entry_source = _hook_owner(owner_name, declaring)
                    break
        # Pluggy knows the registered owner even when a hook is re-exported.
        if isinstance(module, str) and (module == 'pluggy' or module.startswith('pluggy.')) and caller_frame is not None:
            if (owner := _executing_hook_owner(frame, caller_frame)) is not None:
                entry_source = owner
                break
        if isinstance(module, str) and module not in (__name__, 'pluggy') and not module.startswith(('_pytest.', 'pluggy.', 'pytest.')):
            source = path.absolute() if path.name == 'conftest.py' else module
            caller = caller or source
            if entry_source is None and (name == '<module>' or name.startswith('pytest_')):
                importing = modules.get(module) if name == '<module>' else None
                entry_source = (
                    HookOwner(module, id(importing))
                    if importing is not None and importing.__dict__ is frame.f_globals else source
                )
            caller_frame = frame
        else:
            caller_frame = None
        frame = frame.f_back
    fallback = entry_source or caller
    if conftests:
        # An imported module named conftest.py may become a pytest plugin later.
        return (*conftests, fallback) if fallback is not None else tuple(conftests)
    return fallback


class ProxyModule(ModuleType):
    def __call__(self, *args: str) -> None:
        source = _registration_source()
        for file_name in args:
            collector.cannibalize(DisabledTestsCollector(file_name), source=source)

    @property
    def antitesting(self) -> 'ProxyModule':
        return self
