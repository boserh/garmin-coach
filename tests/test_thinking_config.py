"""How each model generation is told to think, or not to (client.thinking_kwargs).

Getting this wrong is a 400 on every call or an empty reply cut off by max_tokens, and the
mocked suite would not notice either — so the request itself is pinned here.
"""
from types import SimpleNamespace

import pytest

from app.analysis import client, plans, reports
from app.core.config import settings


def _final(text="ok"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                           usage=SimpleNamespace(input_tokens=1, output_tokens=1),
                           stop_reason="end_turn")


class _Messages:
    def __init__(self):
        self.sent = []

    def create(self, **kwargs):
        self.sent.append(("create", kwargs))
        return _final()

    def stream(self, **kwargs):
        self.sent.append(("stream", kwargs))
        outer = SimpleNamespace(get_final_message=_final, text_stream=iter(["ok"]))
        return type("S", (), {"__enter__": lambda s: outer, "__exit__": lambda s, *e: False})()


@pytest.fixture
def messages(monkeypatch):
    m = _Messages()
    for mod in (client, reports):
        monkeypatch.setattr(mod, "_get_client", lambda key=None: SimpleNamespace(messages=m))
    return m


@pytest.mark.parametrize("model", [client.OPUS_5_6, client.FABLE_5_2])
def test_always_thinking_models_get_effort_and_no_thinking_switch(model):
    kw = client.thinking_kwargs(model, "high")
    assert kw == {"extra_body": {"output_config": {"effort": "high"}}}


def test_sonnet_5_5_uses_between_tools_and_older_models_disabled():
    assert client.thinking_kwargs(client.SONNET_5_5) == {"thinking": {"type": "between_tools"}}
    assert client.thinking_kwargs("claude-sonnet-5") == {"thinking": {"type": "disabled"}}


def test_every_configured_model_has_a_price():
    models = {v for k, v in vars(client).items() if k.startswith("MODEL_")}
    assert models <= set(client.PRICES)


def test_deep_gets_room_to_think_and_the_daily_report_stays_small(messages):
    reports.analyze_with_stats({}, "q", deep=True, today="2026-12-21")
    reports.analyze_with_stats({}, "q", today="2026-12-21")
    deep, daily = (kw for _, kw in messages.sent)
    assert deep["model"] == client.OPUS_5_6 and "thinking" not in deep
    assert deep["max_tokens"] == client.NARRATIVE_MAX_TOKENS
    assert daily["model"] == client.SONNET_5_6 and "thinking" not in daily
    assert daily["extra_body"] == {"output_config": {"effort": "low"}}
    assert daily["max_tokens"] == 2000 + client.SONNET_THINKING_TOKENS


def test_every_sonnet_path_leaves_room_to_think(messages):
    """A 600-token budget would be spent on thinking and the reply would come back empty."""
    m, room = client.SONNET_5_6, client.SONNET_THINKING_TOKENS
    client._complete(m, "s", {}, "health", "k", 600)
    client._complete_tools(m, "s", [], [], "k", 2000)
    client._complete_vision(m, "s", "ocr", [("image/png", "aGk=")], "k", 4096)
    reports.analyze_activity_with_stats({"type": "running"}, "k")
    sent = [kw["max_tokens"] for _, kw in messages.sent]
    assert sent == [600 + room, 2000 + room, 4096 + room, 1500 + room]
    assert all("thinking" not in kw and kw["extra_body"] for _, kw in messages.sent)


def test_rolling_back_to_sonnet_5_5_needs_only_the_model_name(messages):
    client._complete(client.SONNET_5_5, "s", {}, "health", "k", 600)
    kw = messages.sent[0][1]
    assert kw["thinking"] == {"type": "between_tools"} and kw["max_tokens"] == 600


def test_a_reply_that_opens_with_a_thinking_block_is_still_read(messages, monkeypatch):
    msg = _final("звіт")
    msg.content.insert(0, SimpleNamespace(type="thinking", thinking="", signature="x"))
    monkeypatch.setattr(messages, "create", lambda **kw: msg)
    assert client._complete(client.SONNET_5_6, "s", {}, "health", "k", 600)[0] == "звіт"
    assert reports.analyze_with_stats({}, "q", today="2026-12-21")[0] == "звіт"


def test_a_big_budget_is_streamed_even_with_nobody_watching(messages):
    """The SDK raises on a plain request with this large a max_tokens."""
    client._complete(client.OPUS_5_6, "s", {}, "plan", "k", client.PLAN_GEN_MAX_TOKENS)
    client._complete(client.OPUS_5_6, "s", {}, "race", "k", client.NARRATIVE_MAX_TOKENS)
    assert [how for how, _ in messages.sent] == ["stream", "create"]


@pytest.mark.parametrize("model", sorted(client.PLAN_GEN_MODELS.values()))
def test_plan_generation_fits_the_per_call_ceiling(messages, monkeypatch, model):
    monkeypatch.setattr(settings, "LLM_MAX_CALL_USD", 2.0)
    monkeypatch.setattr(plans, "_coerce_plan", lambda text: text)
    plans.generate_plan_with_stats({"goal": "x" * 60000}, "k", model)
    kw = messages.sent[0][1]
    assert kw["extra_body"]["output_config"]["effort"] == client.EFFORT_PLAN
