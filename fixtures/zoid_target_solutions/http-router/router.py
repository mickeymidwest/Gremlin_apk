"""Minimal HTTP router: path params, query decoding, 404 vs 405, middleware.

* add(method, "/users/{id}/posts/{post_id}", handler): a route matches the
  WHOLE path (no prefix matches); params are percent-decoded.
* dispatch(method, url) -> (status, body). Query strings are decoded with
  parse_qs semantics ('+' and %20 are spaces); handlers get req["query"] as
  {name: first_value}.
* No route matches the path -> 404. A route matches the path but not the
  method -> 405 with req-independent body {"allow": sorted methods}.
* Middleware run in registration order as mw(req, next); a middleware may
  short-circuit by returning a response without calling next().
"""
import re
from urllib.parse import parse_qs, unquote, urlsplit

_PARAM = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


class Router:
    def __init__(self):
        self._routes = []        # (method, regex, handler)
        self._mw = []

    def add(self, method, pattern, handler):
        regex = "^" + _PARAM.sub(lambda m: f"(?P<{m.group(1)}>[^/]+)", pattern) + "$"
        self._routes.append((method.upper(), re.compile(regex), handler))

    def use(self, middleware):
        self._mw.append(middleware)

    def _match(self, method, path):
        allowed = set()
        for m, rx, h in self._routes:
            hit = rx.match(path)
            if not hit:
                continue
            if m == method:
                return h, {k: unquote(v) for k, v in hit.groupdict().items()}, allowed
            allowed.add(m)
        return None, None, allowed

    def dispatch(self, method, url):
        parts = urlsplit(url)
        query = {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        req = {"method": method.upper(), "path": parts.path, "query": query, "params": {}}
        handler, params, allowed = self._match(req["method"], parts.path)

        def endpoint(r):
            if handler is None:
                if allowed:
                    return 405, {"allow": sorted(allowed)}
                return 404, {"error": "not found"}
            r["params"] = params
            return handler(r)

        chain = endpoint
        for mw in reversed(self._mw):
            chain = (lambda mw_, nxt: (lambda r: mw_(r, nxt)))(mw, chain)
        return chain(req)
