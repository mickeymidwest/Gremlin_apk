from router import Router


def make():
    r = Router()
    r.add("GET", "/users/{id}", lambda q: (200, {"id": q["params"]["id"]}))
    r.add("DELETE", "/users/{id}", lambda q: (204, None))
    r.add("GET", "/users/{id}/posts/{post_id}", lambda q: (200, q["params"]))
    r.add("GET", "/search", lambda q: (200, q["query"]))
    return r


def test_params_and_full_path_match():
    r = make()
    assert r.dispatch("GET", "/users/42") == (200, {"id": "42"})
    assert r.dispatch("GET", "/users/7/posts/9") == (200, {"id": "7", "post_id": "9"})
    assert r.dispatch("GET", "/users/42/extra")[0] == 404


def test_params_are_percent_decoded():
    assert make().dispatch("GET", "/users/jo%20ann") == (200, {"id": "jo ann"})


def test_query_decoding():
    st, q = make().dispatch("GET", "/search?q=hello+world&tag=a%2Fb&tag=c&empty=")
    assert st == 200 and q == {"q": "hello world", "tag": "a/b", "empty": ""}


def test_405_vs_404():
    r = make()
    assert r.dispatch("POST", "/users/1") == (405, {"allow": ["DELETE", "GET"]})
    assert r.dispatch("GET", "/nope") == (404, {"error": "not found"})


def test_middleware_order_and_short_circuit():
    r = make()
    seen = []

    def first(req, nxt):
        seen.append("first")
        return nxt(req)

    def auth(req, nxt):
        seen.append("auth")
        if req["query"].get("token") != "ok":
            return 401, {"error": "auth"}
        return nxt(req)

    r.use(first)
    r.use(auth)
    assert r.dispatch("GET", "/users/1") == (401, {"error": "auth"})
    assert seen == ["first", "auth"]
    assert r.dispatch("GET", "/users/1?token=ok") == (200, {"id": "1"})
