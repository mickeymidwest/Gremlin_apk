"""Auto web-research gate: proves it fires on real factual/current
questions and stays silent (instant, offline) on chat, opinions,
greetings, and anything about the local machine or Magic himself."""
import asyncio

import pytest

from magic_core import autoresearch


# --- things Magic SHOULD look up on his own --------------------------------
SEARCH = [
    "how tall is mount fuji?",
    "who won the 2024 world series",
    "what's the latest version of python",
    "did the new pixel come out yet",
    "current price of bitcoin",
    "when was the eiffel tower built",
    "whats the population of japan",
    "who is the current prime minister of canada",
    "what is the capital of australia?",
    "how many moons does jupiter have",
    "who invented the telephone",
    "what's the weather in chicago today",
    # terse topic lookups with no question shape -- a title/topic plus a
    # year or a release signal (the "resident evil 2026" miss)
    "resident evil 2026",
    "new resident evil game 2026",
    "best gpu 2025",
    "latest iphone",
    "gta 6 release date",
    "iphone 17 release date",
    # embedded factual question that also carries an opinion word -- the
    # opinion ("thought"/"awesome") must NOT veto the real "how many" lookup
    # (the real-conversation screenshot bug, 2026-11-08)
    "so i wonder how many ppl liked the new resident evil i thought it was awesome",
    "the movie was top notch do you know the official rating for it or how much it made on opening day?",
    "i loved it but who directed the new dune movie",
    # a factual question addressed to Magic -- "you" must not veto it
    "do you know who won the super bowl this year",
    "can you tell me the current price of gold",
]

# --- things he should NOT (stay instant / offline) ---------------------------
NO_SEARCH = [
    "hey whats up",
    "how are you",
    "what do you think about pizza",
    "write me a poem about rain",
    "tell me a joke",
    "whats your name",
    "what can you do",
    "how much ram does my desktop have",
    "is my disk full",
    "check your own code for bugs",
    "thanks lol",
    "ok cool",
    "should i use tabs or spaces",
    "how do i write a for loop in python",
    "fix my backup script",
    "restart jellyfin",
    "what's your favorite color",
    "hi",
    # casual declaratives that merely contain a time/state word -- must NOT
    # fire a search just because "today"/"yesterday"/"this week" appears
    # (regression guard for the reviewer-caught over-trigger)
    "i had a rough day today",
    "i went to the store yesterday",
    "i'm tired right now",
    "going to bed early tonight",
    "it's not worth the hassle",
    "my car broke down this week",
    "that game was a blowout, we won by 30",
    # casual lines that happen to contain a release/time signal word, but
    # open like a personal statement -- the terse-lookup guard must skip them
    "that's the latest i heard",
    "oh nice the new season is out",
    "i just released my first app today",
    "we came out ahead this year",
    # identity / self questions -- still never web-searched
    "who are you",
    "are you an ai",
    "whats your code written in",
    "what model are you running",
    # basic arithmetic, unit conversions, definitions, check-ins, and textbook concepts
    "what is 2+2",
    "In one sentence, what is 2+2?",
    "what's 17 times 23?",
    "what is two plus two?",
    "what is 100 / 4?",
    "what is 25% of 80?",
    "what is the square root of 144?",
    "how many sides does a hexagon have?",
    "how many cm in an inch?",
    "how many seconds are in an hour?",
    "convert 100 fahrenheit to celsius",
    "define ephemeral",
    "what does ubiquitous mean?",
    "what is the definition of serendipity?",
    "how do you spell definitely?",
    "difference between affect and effect",
    "hey, quick check -- you there?",
    "what is photosynthesis?",
    "why is the sky blue?",
    "how do rainbows form?",
    "at what temperature does water boil?",
    "what is big o notation?",
]


@pytest.mark.parametrize("msg", SEARCH)
def test_should_search_true(msg):
    assert autoresearch.should_search(msg) is True, msg


@pytest.mark.parametrize("msg", NO_SEARCH)
def test_should_search_false(msg):
    assert autoresearch.should_search(msg) is False, msg


def test_time_sensitive_detect():
    assert autoresearch.is_time_sensitive("what's the latest iphone")
    assert autoresearch.is_time_sensitive("bitcoin price today")
    assert not autoresearch.is_time_sensitive("who wrote hamlet")


def test_empty_and_junk_never_search():
    for m in ["", "   ", "?", "lol", "k", "\n\n"]:
        assert autoresearch.should_search(m) is False, repr(m)


def test_evidence_block_shape():
    results = [
        {"title": "Mount Fuji", "url": "https://en.wikipedia.org/wiki/Mount_Fuji",
         "snippet": "3,776 m"},
        {"title": "Fuji facts", "url": "https://example.com/fuji", "snippet": ""},
    ]
    block = autoresearch._evidence_block("how tall is mount fuji", results)
    assert "how tall is mount fuji" in block
    assert "3,776 m" in block
    assert "en.wikipedia.org" in block
    assert block.count("http") == 2


def test_footer_lists_domains_or_empty():
    srcs = [{"title": "x", "url": "https://en.wikipedia.org/wiki/Mount_Fuji"},
            {"title": "y", "url": "https://www.example.com/a"}]
    f = autoresearch.footer(srcs)
    assert "en.wikipedia.org" in f and "example.com" in f
    assert autoresearch.footer([]) == ""
    assert autoresearch.footer([{"title": "n", "url": "not-a-url"}]) == ""


def test_domain_prefix_strip_only_removes_www():
    # regression: lstrip("www.") would mangle any host starting with w/./.
    srcs = [
        {"title": "a", "url": "https://weather.com/today"},
        {"title": "b", "url": "https://who.int/news"},
        {"title": "c", "url": "https://www.wikipedia.org/x"},
    ]
    doms = autoresearch._domains(srcs, limit=3)
    assert "weather.com" in doms          # not "eather.com"
    assert "who.int" in doms              # not "ho.int"
    assert "wikipedia.org" in doms        # the real www. prefix IS removed


def test_declarative_lookup_searches(monkeypatch):
    def _fake_search(q, limit=5, timeout=12):
        ql = q.lower()
        if "bitcoin" in ql:
            return [{
                "title": "Bitcoin Price Live",
                "url": "https://x.com/bitcoin",
                "snippet": "Bitcoin (BTC) is trading at $95,000 USD across major cryptocurrency exchanges today with steady trading volume and institutional demand.",
            }]
        if "chicago" in ql:
            return [{
                "title": "Chicago Weather Forecast",
                "url": "https://x.com/weather-chicago",
                "snippet": "Chicago weather today brings cool lakefront winds, partly cloudy skies, and afternoon temperatures around 48 degrees Fahrenheit.",
            }]
        return [{
            "title": "Tesla Model 3 Pricing and Specs",
            "url": "https://x.com/tesla-model-3",
            "snippet": "The Tesla Model 3 Rear-Wheel Drive sedan starts around $42,490 USD MSRP before tax credits, destination fees, and regional incentives.",
        }]

    monkeypatch.setattr(autoresearch.web_search, "search", _fake_search)
    monkeypatch.setattr(
        autoresearch.web_search,
        "fetch_text",
        lambda url, *a, **k: (
            "Detailed verified report covering Bitcoin price at $95,000 USD on major exchanges, "
            "Chicago weather forecast with 48 degree temperatures, and Tesla Model 3 starting cost of $42,490 USD."
        ),
    )
    for m in ["current price of bitcoin", "weather in chicago today",
              "how much is a tesla model 3"]:
        assert autoresearch.should_search(m) is True, m
        srcs, ev = asyncio.run(autoresearch.gather(m))
        assert srcs, m


def test_gather_skips_when_not_a_question(monkeypatch):
    called = {"n": 0}

    def _spy(q, limit=5, timeout=12):
        called["n"] += 1
        return []
    monkeypatch.setattr(autoresearch.web_search, "search", _spy)
    srcs, ev = asyncio.run(autoresearch.gather("tell me a joke"))
    assert srcs is None and ev == ""
    assert called["n"] == 0  # never hit the network for chat


def test_gather_searches_and_builds_evidence(monkeypatch):
    def _fake(q, limit=5, timeout=12):
        return [{
            "title": "Mount Fuji - Wikipedia",
            "url": "https://en.wikipedia.org/wiki/Mount_Fuji",
            "snippet": (
                "Mount Fuji is an active stratovolcano located on the Japanese island of Honshu and is 3,776 m tall in Japan, "
                "making it the highest peak in the country, one of Japan's Three Holy Mountains, and a famous cultural landmark southwest of Tokyo."
            ),
        }]
    monkeypatch.setattr(autoresearch.web_search, "search", _fake)
    monkeypatch.setattr(
        autoresearch.web_search,
        "fetch_text",
        lambda *a, **k: (
            "Mount Fuji is 3,776 m (12,389 ft) tall on the island of Honshu, Japan. "
            "The symmetrical snow-capped volcanic cone sits southwest of Tokyo and draws hundreds of thousands of hikers every summer climbing season."
        ),
    )
    srcs, ev = asyncio.run(autoresearch.gather("how tall is mount fuji?"))
    assert srcs and srcs[0]["url"].endswith("Mount_Fuji")
    assert "3,776 m tall" in ev


def test_gather_empty_results_is_not_an_error(monkeypatch):
    monkeypatch.setattr(autoresearch.web_search, "search", lambda *a, **k: [])
    srcs, ev = asyncio.run(autoresearch.gather("who won the 2024 world series"))
    assert srcs is None and autoresearch.is_no_source(ev)


def test_unverified_figures_flags_fabrications():
    ev = ('Live web search results for "resident evil box office".\n'
          '1. RE grossed 100 million worldwide — https://x.com\n'
          '   Audience score sits at 70% on aggregate.')
    ans = ("It made $58 million on opening day in 2016, with a 98% score, "
           "on its way past 100 million.")
    figs = autoresearch.unverified_figures(ans, ev)
    # 58, 2016, 98 are NOT in the evidence; 100 IS -> only the first three flag
    joined = " ".join(figs)
    assert "58" in joined and "2016" in joined and "98" in joined
    assert "100" not in joined


def test_unverified_figures_clean_when_supported():
    ev = "The film grossed 100 million in 2016 with a 98% audience score."
    ans = "It made 100 million in 2016 and holds a 98% score."
    assert autoresearch.unverified_figures(ans, ev) == []


def test_unverified_figures_ignores_bare_small_ints_and_empty():
    ev = "some evidence with the number 42 in it"
    assert autoresearch.unverified_figures("there were 3 games and 2 wins", ev) == []
    assert autoresearch.unverified_figures("", ev) == []
    assert autoresearch.unverified_figures("it cost $500", "") == []


def test_figures_caveat_text():
    assert autoresearch.figures_caveat([]) == ""
    c = autoresearch.figures_caveat(["$58 million", "98%", "2016"])
    assert "double-check" in c and "$58 million" in c and "98%" in c


def test_gather_survives_search_raising(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(autoresearch.web_search, "search", _boom)
    srcs, ev = asyncio.run(autoresearch.gather("what is the capital of australia"))
    assert srcs is None and autoresearch.is_no_source(ev)


def test_simple_math_and_definitions_skip_web_and_never_refuse_grounding(monkeypatch, tmp_path):
    from magic_core import guardrails_config
    from magic_core.magic import reply

    guardrails_config.reset_cache()
    # Explicit search, attribution, and live queries still trigger web search as intended
    assert autoresearch.should_search("look up 2+2 online") is True
    assert autoresearch.should_search("who discovered gravity?") is True
    assert autoresearch.should_search("research papers on photosynthesis") is True
    assert autoresearch.should_search("what is big o") is True  # anime 'The Big O'

    # Drafts with percentages/times/dollars on intrinsic math prompts do NOT trigger fact-check retry
    assert autoresearch.needs_fact_check(
        "what's 17 times 23?",
        "17 times 23 equals 391, since 17 times 20 is 340 and 17 times 3 is 51.",
    ) is False
    assert autoresearch.needs_fact_check(
        "what is 25% of $80?",
        "25% of $80 is $20, because one quarter of 80 dollars is 20 dollars.",
    ) is False
    assert autoresearch.can_fallback_search("what is 2+2") is False
    assert autoresearch._correction_followup(
        "wait, what is 2+2?",
        "User: who won the game\nMagic: ...\n(Looked it up just now: espn.com)\n",
    ) is False

    search_calls = []

    def _forbid_search(q, limit=5, timeout=12):
        search_calls.append(q)
        raise AssertionError(f"Unexpected web search for {q!r}")

    monkeypatch.setattr(autoresearch.web_search, "search", _forbid_search)
    monkeypatch.setattr(reply, "_PLAN", False)
    monkeypatch.setattr(reply, "_REVISE", False)
    monkeypatch.setattr(reply.look, "wants", lambda *a, **k: [])
    monkeypatch.setattr(reply.look, "workspace_probe", lambda *a, **k: ([], ""))

    class _MathBackend:
        async def generate(self, prompt, max_tokens=2048, temperature=0.4, history=None):
            assert "Live web search results" not in prompt
            return type("R", (), {
                "ok": True,
                "text": "Two plus two is 4.",
                "model": "magic",
                "meta": {},
            })()

        async def generate_stream(self, prompt, max_tokens=2048, temperature=0.4, history=None):
            assert "Live web search results" not in prompt
            yield "Two plus two is 4."

    be = _MathBackend()
    for prompt in ("what is 2+2", "In one sentence, what is 2+2?"):
        out = asyncio.run(reply.answer(be, prompt, str(tmp_path)))
        assert out["answer"] == "Two plus two is 4."
        assert "cannot verify" not in out["answer"].lower()
        assert "didn't get a usable source" not in out["answer"].lower()
        assert "Looked it up just now" not in out["answer"]
        assert "web" not in out

    async def _collect_stream():
        deltas = []
        done = None
        async for kind, payload in reply.answer_stream(be, "what is 2+2", str(tmp_path)):
            if kind == "delta":
                deltas.append(payload)
            elif kind == "done":
                done = payload
        return "".join(deltas), done

    streamed, done_obj = asyncio.run(_collect_stream())
    assert streamed == "Two plus two is 4."
    assert done_obj and done_obj["answer"] == "Two plus two is 4."
    assert "web" not in done_obj
    assert search_calls == []

