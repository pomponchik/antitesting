import sys
from typing import cast

from antitesting.proxy_module import ProxyModule

sys.modules[__name__].__class__ = ProxyModule
antitesting = cast(ProxyModule, sys.modules[__name__])
