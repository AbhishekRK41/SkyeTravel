"""Offline tests: the real ADK pipeline with a scripted model. No API key needed."""

import json
from datetime import date, timedelta

import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from openpyxl import load_workbook
from pptx import Presentation
from pydantic import ValidationError

import skyetravel as st

START = date.today() + timedelta(days=30)


def make_trip(days=3, **changes):
    values = dict(
        origin="Bengaluru",
        destination="São Paulo / Rio",
        start_date=START,
        end_date=START + timedelta(days=days - 1),
        travelers=2,
        currency="INR",
    )
    return st.Trip(**{**values, **changes})


def answer(days=3):
    return {
        "flights": [{"airline": "A & B <Air>", "route": "BLR-GRU", "price": "₹90,000", "duration": "24h"}],
        "hotels": [{"name": "=1+1", "area": "Centro", "price": "₹5,000", "rating": "4.2"}],
        "attractions": [],
        "daily_plan": [{"day": n + 1, "activities": ["Walk", "Eat"]} for n in range(days)],
        "estimated_costs": [{"category": "Food", "estimate": "₹2,000 per person"}],
        "tips": ["Carry water"],
    }


class FakeModel(BaseLlm):
    itineraries: list
    requests: list = []

    async def generate_content_async(self, llm_request, stream=False):
        self.requests.append(llm_request)
        config = llm_request.config
        if config.tools:
            web = types.GroundingChunkWeb(title="Example", uri="https://example.com/?a=1&b=2")
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="notes")]),
                grounding_metadata=types.GroundingMetadata(
                    grounding_chunks=[types.GroundingChunk(web=web)]
                ),
            )
        else:
            text = self.itineraries.pop(0)
            text = text if isinstance(text, str) else json.dumps(text)
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part(text="thinking", thought=True), types.Part(text=text)],
                )
            )


def fake(*itineraries):
    return FakeModel(model="gemini-3.8-flash", itineraries=list(itineraries), requests=[])


async def _plan(model, trip):
    return await st.plan_trip(trip, model=model)


def plan(model, trip):
    return st.asyncio.run(_plan(model, trip))


def test_pipeline_uses_user_trip_and_search():
    model = fake(answer())
    result = plan(model, make_trip())
    searches = [r for r in model.requests if r.config.tools]
    assert len(searches) == 2 and all(r.config.tools[0].google_search for r in searches)
    assert all("São Paulo / Rio" in str(r.contents) for r in model.requests)
    assert model.requests[-1].config.response_mime_type == "application/json"
    assert [s.url for s in result.sources] == ["https://example.com/?a=1&b=2"]


@pytest.mark.parametrize("bad", ["not json", answer(days=2)])
def test_bad_answer_is_retried_then_reported(bad):
    assert len(plan(fake(bad, answer()), make_trip()).itinerary.daily_plan) == 3
    with pytest.raises(st.SkyeTravelError, match="usable itinerary"):
        plan(fake(bad, bad), make_trip())


def test_exports(tmp_path):
    files = st.export_all(plan(fake(answer()), make_trip()), tmp_path)
    assert len(files) == 12 and all(f.stat().st_size for f in files)
    book = load_workbook(files[0].parent / "itinerary.xlsx")
    assert book["Hotels"]["A2"].value == "'=1+1"
    assert book["Daily Plan"]["B4"].value == (START + timedelta(days=2)).isoformat()
    slides = Presentation(files[0].parent / "itinerary.pptx").slides
    assert any("Day 3" in s.placeholders[1].text for s in slides)


@pytest.mark.parametrize(
    "changes",
    [
        {"start_date": date.today() - timedelta(days=1)},
        {"end_date": START - timedelta(days=1)},
        {"end_date": START + timedelta(days=90)},
        {"travelers": 0},
        {"destination": "  "},
    ],
)
def test_invalid_trips(changes):
    with pytest.raises(ValidationError):
        make_trip(**changes)


def test_missing_key(monkeypatch, capsys):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    args = ["--from", "A", "--to", "B", "--start", str(START), "--end", str(START)]
    assert st.main(args) == 1
    assert "GOOGLE_API_KEY is not set" in capsys.readouterr().err
