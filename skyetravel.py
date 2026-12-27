"""SkyeTravel: a multi-agent travel planner built on Google ADK and Gemini.

    python skyetravel.py --from Bengaluru --to Tokyo --start 2027-03-10 --end 2027-03-16

Any trip detail left out is asked for interactively.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

import pandas as pd
from google.adk.agents import LlmAgent
from google.adk.models.google_llm import Gemini
from google.adk.runners import InMemoryRunner
from google.adk.tools import google_search
from google.genai import types
from pptx import Presentation
from pptx.util import Pt
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

DEFAULT_MODEL = "gemini-3.8-flash"
MAX_TRIP_DAYS = 30


class SkyeTravelError(Exception):
    """A problem worth showing to the user as a plain message."""


# --------------------------------------------------------------------------
# Data models
# --------------------------------------------------------------------------
class Trip(BaseModel):
    """What the user asks for."""

    origin: str = Field(min_length=1)
    destination: str = Field(min_length=1)
    start_date: date
    end_date: date
    travelers: int = Field(default=1, ge=1)
    preferences: str = "popular sights and local food"
    currency: str = "USD"

    @field_validator("origin", "destination", "preferences", "currency", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check_dates(self):
        if self.start_date < date.today():
            raise ValueError(f"start date {self.start_date} is in the past")
        if self.end_date < self.start_date:
            raise ValueError("end date is before the start date")
        if self.days > MAX_TRIP_DAYS:
            raise ValueError(f"trip is longer than {MAX_TRIP_DAYS} days")
        return self

    @property
    def days(self) -> int:
        return (self.end_date - self.start_date).days + 1

    def describe(self) -> str:
        return (
            f"Origin: {self.origin}\n"
            f"Destination: {self.destination}\n"
            f"Dates: {self.start_date} to {self.end_date} ({self.days} days)\n"
            f"Travelers: {self.travelers}\n"
            f"Interests: {self.preferences}\n"
            f"Currency for all prices: {self.currency}"
        )


class Flight(BaseModel):
    airline: str
    route: str
    price: str
    duration: str


class Hotel(BaseModel):
    name: str
    area: str
    price: str
    rating: str


class Attraction(BaseModel):
    name: str
    type: str
    cost: str


class DayPlan(BaseModel):
    day: int
    activities: list[str]


class Cost(BaseModel):
    category: str
    estimate: str


class Itinerary(BaseModel):
    """What the itinerary agent must return."""

    flights: list[Flight]
    hotels: list[Hotel]
    attractions: list[Attraction]
    daily_plan: list[DayPlan]
    estimated_costs: list[Cost]
    tips: list[str]


class Source(BaseModel):
    title: str
    url: str


class TravelPlan(BaseModel):
    trip: Trip
    itinerary: Itinerary
    sources: list[Source]


# --------------------------------------------------------------------------
# Agents
# --------------------------------------------------------------------------
RESEARCH_RULES = """
Use google_search. Report only what the search results support, and say so
plainly when something could not be found. Never invent names or prices.
Write prices with the currency code, for example "USD 120"."""


def build_agents(model) -> tuple[LlmAgent, LlmAgent, LlmAgent]:
    flight_agent = LlmAgent(
        name="flight_agent",
        model=model,
        instruction="You research flights. Find 3 to 5 options for the trip: "
        "airline, route, approximate return price per person and duration."
        + RESEARCH_RULES,
        tools=[google_search],
    )
    destination_agent = LlmAgent(
        name="destination_agent",
        model=model,
        instruction="You research destinations. Find 3 to 5 hotels (area, price "
        "per night, rating), 5 to 10 attractions matching the traveler's "
        "interests (type, entry cost), typical daily food and transport costs, "
        "and practical local tips." + RESEARCH_RULES,
        tools=[google_search],
    )
    itinerary_agent = LlmAgent(
        name="itinerary_agent",
        model=model,
        instruction="You turn research notes into an itinerary. Use only flights, "
        "hotels, attractions and prices found in the notes. If the notes have "
        "none for a section, return an empty list; if one detail is missing, "
        'write "unknown". Give exactly one daily_plan entry per trip day, '
        "numbered from 1, allowing for arrival and departure. In "
        "estimated_costs, state whether each amount is per person or total. "
        "Write place names in Latin script.",
        output_schema=Itinerary,
    )
    return flight_agent, destination_agent, itinerary_agent


async def run_agent(agent: LlmAgent, prompt: str) -> tuple[str, list[Source]]:
    """Run one agent once; return its final text and the web pages it used."""
    runner = InMemoryRunner(agent=agent, app_name="skyetravel")
    session = await runner.session_service.create_session(
        app_name="skyetravel", user_id="traveler"
    )
    message = types.Content(role="user", parts=[types.Part(text=prompt)])

    text = ""
    sources: list[Source] = []
    async for event in runner.run_async(
        user_id="traveler", session_id=session.id, new_message=message
    ):
        if event.error_code:
            raise SkyeTravelError(
                f"{agent.name} failed: {event.error_message or event.error_code}"
            )
        if event.grounding_metadata:
            for chunk in event.grounding_metadata.grounding_chunks or []:
                if chunk.web and chunk.web.uri:
                    sources.append(
                        Source(title=chunk.web.title or chunk.web.uri, url=chunk.web.uri)
                    )
        if event.is_final_response() and event.content:
            text += "".join(
                part.text
                for part in event.content.parts or []
                if part.text and not part.thought
            )
    if not text.strip():
        raise SkyeTravelError(f"{agent.name} returned an empty answer")
    return text, sources


def parse_itinerary(text: str, trip: Trip) -> Itinerary:
    itinerary = Itinerary.model_validate_json(text)
    numbers = [entry.day for entry in itinerary.daily_plan]
    if numbers != list(range(1, trip.days + 1)):
        raise ValueError(f"daily_plan must cover days 1 to {trip.days}, got {numbers}")
    return itinerary


async def plan_trip(trip: Trip, model=None) -> TravelPlan:
    """Research in parallel, then build a validated itinerary."""
    if model is None:
        model = Gemini(
            model=os.environ.get("SKYETRAVEL_MODEL", DEFAULT_MODEL),
            retry_options=types.HttpRetryOptions(attempts=3),
        )
    flight_agent, destination_agent, itinerary_agent = build_agents(model)
    details = trip.describe()

    (flights, flight_sources), (destination, destination_sources) = await asyncio.gather(
        run_agent(flight_agent, details), run_agent(destination_agent, details)
    )

    prompt = (
        f"TRIP\n{details}\n\nFLIGHT NOTES\n{flights}\n\n"
        f"DESTINATION NOTES\n{destination}"
    )
    text, _ = await run_agent(itinerary_agent, prompt)
    try:
        itinerary = parse_itinerary(text, trip)
    except ValueError as error:  # includes pydantic's ValidationError
        retry = f"{prompt}\n\nYour previous answer was rejected: {error}\nFix it."
        text, _ = await run_agent(itinerary_agent, retry)
        try:
            itinerary = parse_itinerary(text, trip)
        except ValueError as second_error:
            raise SkyeTravelError(
                f"The model did not return a usable itinerary: {second_error}"
            ) from second_error

    unique = {source.url: source for source in flight_sources + destination_sources}
    return TravelPlan(trip=trip, itinerary=itinerary, sources=list(unique.values()))


# --------------------------------------------------------------------------
# Exports
# --------------------------------------------------------------------------
def _safe_cell(value):
    """Stop spreadsheets from running web-sourced text as a formula."""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def build_tables(plan: TravelPlan) -> dict[str, pd.DataFrame]:
    trip, itinerary = plan.trip, plan.itinerary

    def table(model, items):
        return pd.DataFrame(
            [item.model_dump() for item in items], columns=list(model.model_fields)
        )

    daily = pd.DataFrame(
        [
            {
                "day": entry.day,
                "date": (trip.start_date + timedelta(days=entry.day - 1)).isoformat(),
                "activities": "; ".join(entry.activities),
            }
            for entry in itinerary.daily_plan
        ],
        columns=["day", "date", "activities"],
    )
    tables = {
        "Summary": pd.DataFrame([trip.model_dump(mode="json")]),
        "Flights": table(Flight, itinerary.flights),
        "Hotels": table(Hotel, itinerary.hotels),
        "Attractions": table(Attraction, itinerary.attractions),
        "Daily Plan": daily,
        "Costs": table(Cost, itinerary.estimated_costs),
        "Tips": pd.DataFrame({"tip": itinerary.tips}),
        "Sources": table(Source, plan.sources),
    }
    return {name: frame.map(_safe_cell) for name, frame in tables.items()}


def build_sections(plan: TravelPlan) -> dict[str, list[str]]:
    """Readable lines per section, shared by the PDF and the slides."""
    trip, itinerary = plan.trip, plan.itinerary
    sections = {
        "Flights": [
            f"{f.airline}: {f.route}, {f.duration}, {f.price}" for f in itinerary.flights
        ],
        "Hotels": [
            f"{h.name} ({h.area}): {h.price}, rating {h.rating}" for h in itinerary.hotels
        ],
        "Attractions": [
            f"{a.name} ({a.type}): {a.cost}" for a in itinerary.attractions
        ],
        "Daily Plan": [
            f"Day {d.day}, {trip.start_date + timedelta(days=d.day - 1):%a %d %b}: "
            + "; ".join(d.activities)
            for d in itinerary.daily_plan
        ],
        "Estimated Costs": [
            f"{c.category}: {c.estimate}" for c in itinerary.estimated_costs
        ],
        "Tips": itinerary.tips,
    }
    return {name: lines or ["Nothing found."] for name, lines in sections.items()}


def _pdf_font() -> str:
    """Use DejaVu Sans if installed: the built-in PDF fonts lack symbols like ₹."""
    folders = [Path("/usr/share/fonts"), Path.home() / ".fonts"]
    folders += [Path(p) / "matplotlib/mpl-data/fonts/ttf" for p in sys.path if p]
    for folder in folders:
        found = next(folder.rglob("DejaVuSans.ttf"), None) if folder.is_dir() else None
        if found:
            pdfmetrics.registerFont(TTFont("DejaVuSans", str(found)))
            return "DejaVuSans"
    return "Helvetica"


def export_pdf(plan: TravelPlan, path: Path) -> None:
    font = _pdf_font()
    styles = getSampleStyleSheet()
    for name in ("Title", "Heading2", "Normal"):
        styles[name].fontName = font
    trip = plan.trip

    story = [
        Paragraph(escape(f"Trip to {trip.destination}"), styles["Title"]),
        Paragraph(
            escape(
                f"From {trip.origin}, {trip.start_date} to {trip.end_date}, "
                f"travelers: {trip.travelers}"
            ),
            styles["Normal"],
        ),
    ]
    for name, lines in build_sections(plan).items():
        story += [Spacer(1, 10), Paragraph(name, styles["Heading2"])]
        story += [Paragraph(escape(f"- {line}"), styles["Normal"]) for line in lines]
    if plan.sources:
        story += [Spacer(1, 10), Paragraph("Sources", styles["Heading2"])]
        story += [
            Paragraph(
                f'<a href="{escape(s.url, {chr(34): "&quot;"})}" color="blue">'
                f"{escape(s.title)}</a>",
                styles["Normal"],
            )
            for s in plan.sources
        ]
    SimpleDocTemplate(str(path), title=f"Trip to {trip.destination}").build(story)


def export_pptx(plan: TravelPlan, path: Path, max_chars: int = 480) -> None:
    trip = plan.trip
    deck = Presentation()
    cover = deck.slides.add_slide(deck.slide_layouts[0])
    cover.shapes.title.text = f"Trip to {trip.destination}"
    cover.placeholders[1].text = (
        f"{trip.start_date} to {trip.end_date}\nTravelers: {trip.travelers}"
    )

    for name, lines in build_sections(plan).items():
        # Start a new slide whenever the text would run off the current one.
        pages: list[list[str]] = [[]]
        for line in lines:
            used = sum(max(len(item), 60) for item in pages[-1])
            if pages[-1] and used + max(len(line), 60) > max_chars:
                pages.append([])
            pages[-1].append(line)
        for number, page in enumerate(pages):
            slide = deck.slides.add_slide(deck.slide_layouts[1])
            slide.shapes.title.text = name if number == 0 else f"{name} (continued)"
            frame = slide.placeholders[1].text_frame
            frame.text = "\n".join(page)
            for paragraph in frame.paragraphs:
                paragraph.font.size = Pt(18)
    deck.save(str(path))


def export_all(plan: TravelPlan, output_dir: str | Path = "output") -> list[Path]:
    """Write JSON, CSV, Excel, PDF and PowerPoint files; return their paths."""
    slug = re.sub(r"[^\w-]+", "_", plan.trip.destination).strip("_") or "trip"
    folder = Path(output_dir) / f"{slug}_{datetime.now():%Y%m%d_%H%M%S}"
    folder.mkdir(parents=True)

    files = [folder / "itinerary.json"]
    files[0].write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    tables = build_tables(plan)
    for name, frame in tables.items():
        files.append(folder / f"{name.lower().replace(' ', '_')}.csv")
        frame.to_csv(files[-1], index=False, encoding="utf-8-sig")

    files.append(folder / "itinerary.xlsx")
    with pd.ExcelWriter(files[-1], engine="openpyxl") as writer:
        for name, frame in tables.items():
            frame.to_excel(writer, sheet_name=name, index=False)

    files.append(folder / "itinerary.pdf")
    export_pdf(plan, files[-1])
    files.append(folder / "itinerary.pptx")
    export_pptx(plan, files[-1])
    return files


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------
def load_api_key() -> None:
    """Find GOOGLE_API_KEY in the environment, Colab secrets or Kaggle secrets."""
    if os.environ.get("GOOGLE_API_KEY"):
        return
    key = None
    try:
        if "google.colab" in sys.modules:
            from google.colab import userdata

            key = userdata.get("GOOGLE_API_KEY")
        elif "KAGGLE_KERNEL_RUN_TYPE" in os.environ:
            from kaggle_secrets import UserSecretsClient

            key = UserSecretsClient().get_secret("GOOGLE_API_KEY")
    except Exception as error:
        raise SkyeTravelError(f"Could not read the GOOGLE_API_KEY secret: {error}") from error
    if not key:
        raise SkyeTravelError(
            "GOOGLE_API_KEY is not set. Get a key at https://aistudio.google.com/apikey"
        )
    os.environ["GOOGLE_API_KEY"] = key


def read_trip(argv: list[str] | None = None) -> tuple[Trip, str]:
    parser = argparse.ArgumentParser(description="Plan a trip with AI agents.")
    parser.add_argument("--from", dest="origin", help="departure city")
    parser.add_argument("--to", dest="destination", help="destination city")
    parser.add_argument("--start", dest="start_date", help="YYYY-MM-DD")
    parser.add_argument("--end", dest="end_date", help="YYYY-MM-DD")
    parser.add_argument("--travelers", help="number of people (default 1)")
    parser.add_argument("--interests", dest="preferences", help='e.g. "food, museums"')
    parser.add_argument("--currency", help="currency code for prices (default USD)")
    parser.add_argument("--output", default="output", help="output folder")
    values = vars(parser.parse_args(argv))
    output = values.pop("output")

    questions = {
        "origin": "From (city): ",
        "destination": "To (city): ",
        "start_date": "Start date (YYYY-MM-DD): ",
        "end_date": "End date (YYYY-MM-DD): ",
    }
    missing = [name for name in questions if not values[name]]
    if missing and not sys.stdin.isatty():
        parser.error("--from, --to, --start and --end are required")
    for name in missing:
        values[name] = input(questions[name])

    try:
        return Trip(**{k: v for k, v in values.items() if v is not None}), output
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}".removeprefix(": ").replace("Value error, ", "")
            for e in error.errors()
        )
        parser.error(problems)


def main(argv: list[str] | None = None) -> int:
    trip, output = read_trip(argv)
    try:
        load_api_key()
        print(f"Planning {trip.origin} to {trip.destination}, {trip.days} days...")
        plan = asyncio.run(plan_trip(trip))
        files = export_all(plan, output)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    if not plan.sources:
        print("Warning: no web sources were returned, so check every price yourself.")
    print(f"Done. {len(files)} files saved in {files[0].parent}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
