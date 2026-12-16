"""Deterministic tests for the structured-output LLM service."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.services.llm_service import (
    LLMConfig,
    LLMError,
    LLMParsedQuery,
    LLMService,
)


def parsed_query(**overrides) -> LLMParsedQuery:
    fields = {
        "player_name": None,
        "team_name": None,
        "game_count": None,
        "date_range": None,
        "location": None,
        "minutes_filter": None,
        "self_filters": [],
        "opponent_filters": [],
        "opponent_team": None,
        "players_on": [],
        "players_off": [],
        "season": None,
        "intent": "game_logs",
        "time_period": None,
        "confidence": 0.9,
    }
    fields.update(overrides)
    return LLMParsedQuery(**fields)


class FakeCompletions:
    """Stand-in for ``client.chat.completions`` with the structured parse API.

    Each queued outcome is a message (parsed/refusal) or an exception.
    """

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(choices=[SimpleNamespace(message=outcome)])


def message(parsed=None, refusal=None):
    return SimpleNamespace(parsed=parsed, refusal=refusal)


FIXED_NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)


def make_service(*outcomes, model="gpt-4.1-mini", max_retries=1, now=FIXED_NOW) -> LLMService:
    service = LLMService.__new__(LLMService)
    service.clock = lambda: now
    service.config = SimpleNamespace(
        model=model,
        temperature=0,
        max_tokens=512,
        timeout=10.0,
        max_retries=max_retries,
    )
    service.client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions(*outcomes)))
    service.system_prompt = "Parse NBA queries."
    return service


def test_config_validation_requires_api_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    config = LLMConfig()

    assert config.validate() is False


def test_load_system_prompt_falls_back_for_missing_file():
    service = LLMService.__new__(LLMService)

    prompt = service._load_system_prompt_from_file("missing-prompt-file.txt")

    assert "NBA statistics queries" in prompt


def test_the_service_loads_the_production_prompt(monkeypatch):
    from app.config.settings import load_settings

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    client = SimpleNamespace()

    service = LLMService(settings=load_settings(), client=client)

    assert service.client is client
    assert "opponent_filters" in service.system_prompt


def test_parse_query_requests_the_strict_schema_and_returns_the_parse():
    expected = parsed_query(player_name="LeBron James", game_count=10)
    service = make_service(message(parsed=expected))

    result = service.parse_query("LeBron last 10 games")
    request = service.client.chat.completions.calls[0]

    assert result is expected
    assert request["response_format"] is LLMParsedQuery
    assert request["messages"][-1] == {"role": "user", "content": "LeBron last 10 games"}
    assert request["max_tokens"] == 512
    assert request["temperature"] == 0
    assert "max_completion_tokens" not in request


def test_resolved_players_are_added_to_the_system_prompt():
    service = make_service(message(parsed=parsed_query()))

    service.parse_query(
        "steph without klay",
        {"player_name": "Stephen Curry", "players_off": ["Klay Thompson"]},
    )
    system = service.client.chat.completions.calls[0]["messages"][0]["content"]

    assert system.startswith("Parse NBA queries.")
    assert "RESOLVED PLAYERS" in system
    assert "Main player: Stephen Curry" in system
    assert "Players off court: Klay Thompson" in system


def test_no_player_context_adds_only_the_date_and_season():
    service = make_service(message(parsed=parsed_query()))

    service.parse_query("top 5 defenses", {})
    system = service.client.chat.completions.calls[0]["messages"][0]["content"]

    assert system == (
        "Parse NBA queries.\n\n"
        'TODAY: 2026-12-16. The current NBA season is 2026-27; read "this season" as that season.'
    )


@pytest.mark.parametrize(
    ("now", "today", "season"),
    [
        (datetime(2026, 12, 16, 15, 0, tzinfo=UTC), "2026-12-16", "2026-27"),
        # 02:00 UTC on Oct 1 is still Sep 30 in New York: the old season.
        (datetime(2026, 10, 1, 2, 0, tzinfo=UTC), "2026-09-30", "2025-26"),
        (datetime(2027, 3, 1, 12, 0, tzinfo=UTC), "2027-03-01", "2026-27"),
    ],
)
def test_the_system_prompt_names_today_and_the_current_season(now, today, season):
    service = make_service(message(parsed=parsed_query()), now=now)

    service.parse_query("Jokic this season")
    system = service.client.chat.completions.calls[0]["messages"][0]["content"]

    assert f"TODAY: {today}." in system
    assert f"The current NBA season is {season};" in system


@pytest.mark.parametrize(
    ("model", "effort"),
    [
        ("gpt-5.4-mini", "none"),
        ("gpt-5.4-nano", "none"),
        ("gpt-5.5", "none"),
        ("gpt-5.1", "none"),
        ("gpt-5-nano", "minimal"),
        ("gpt-5-mini", "minimal"),
        ("gpt-5", "minimal"),
    ],
)
def test_gpt5_models_send_the_reasoning_effort_their_family_accepts(model, effort):
    service = make_service(message(parsed=parsed_query()), model=model)

    service.parse_query("Giannis against stingy perimeter defenses")
    request = service.client.chat.completions.calls[0]

    assert request["model"] == model
    assert request["max_completion_tokens"] == 512
    assert request["reasoning_effort"] == effort
    assert "max_tokens" not in request
    assert "temperature" not in request


@pytest.mark.parametrize("model", ["gpt-4.1-mini", "gpt-4o-mini"])
def test_non_reasoning_models_send_max_tokens_and_temperature(model):
    service = make_service(message(parsed=parsed_query()), model=model)

    service.parse_query("Giannis against stingy perimeter defenses")
    request = service.client.chat.completions.calls[0]

    assert request["max_tokens"] == 512
    assert request["temperature"] == 0
    assert "max_completion_tokens" not in request
    assert "reasoning_effort" not in request


def test_the_default_model_is_gpt_5_4_mini(monkeypatch):
    from app.config.settings import load_settings

    monkeypatch.delenv("LLM_MODEL", raising=False)

    assert load_settings().llm.model == "gpt-5.4-mini"


def test_a_refusal_is_an_error():
    service = make_service(message(refusal="I can't help with that."))

    with pytest.raises(LLMError, match="refused"):
        service.parse_query("anything")


def test_a_missing_parse_is_an_error():
    service = make_service(message(parsed=None))

    with pytest.raises(LLMError, match="no structured output"):
        service.parse_query("anything")


def test_a_transport_failure_is_retried_within_the_budget(monkeypatch):
    monkeypatch.setattr("app.services.llm_service.time.sleep", lambda _: None)
    expected = parsed_query(player_name="Stephen Curry")
    service = make_service(RuntimeError("timeout"), message(parsed=expected), max_retries=2)

    assert service.parse_query("curry") is expected
    assert len(service.client.chat.completions.calls) == 2


def test_exhausted_attempts_raise_with_the_last_error():
    service = make_service(RuntimeError("openai unreachable"))

    with pytest.raises(LLMError, match="openai unreachable"):
        service.parse_query("curry")


def test_the_schema_rejects_an_unknown_opponent_filter():
    with pytest.raises(ValueError):
        parsed_query(opponent_filters=[{"filter_type": "Vibes", "rank": 5}])


def test_the_schema_accepts_defensive_rating():
    parsed = parsed_query(opponent_filters=[{"filter_type": "DRTG", "rank": -10}])

    assert parsed.opponent_filters[0].filter_type == "DRTG"
