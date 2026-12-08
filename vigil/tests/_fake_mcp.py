"""A stand-in for FastMCP that records registered tools and custom routes.

Tests call the registered functions directly, so they do not depend on
FastMCP internals (which changed between 2.x and 3.x).
"""


class FakeMCP:
    def __init__(self):
        self.tools = {}
        self.routes = {}

    def tool(self, *args, **kwargs):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        if args and callable(args[0]):
            return deco(args[0])
        return deco

    def custom_route(self, path, methods):
        def deco(fn):
            for m in methods:
                self.routes[(m, path)] = fn
            return fn
        return deco


class FakeRequest:
    def __init__(self, path_params=None):
        self.path_params = path_params or {}
