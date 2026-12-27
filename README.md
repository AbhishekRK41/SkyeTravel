# SkyeTravel — AI-Powered Multi-Agent Travel Concierge
[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/AbhishekRK41/SkyeTravel/blob/main/skyetravel.ipynb)

SkyeTravel is a multi-agent travel planner built on the Google Agent Development Kit (ADK) and Gemini models. Give it any origin, destination and dates; it researches flights, hotels and attractions with live web search, builds a day-by-day itinerary, and exports it as JSON, CSV, Excel, PDF and PowerPoint.

## Problem

Planning a trip means juggling flight search, hotel comparisons, and attraction research across a dozen tabs, then manually stitching it all into a day-by-day plan. SkyeTravel automates that research-and-assembly loop.

## How it works

- **Flight agent** and **destination agent** research in parallel with `google_search`
- **Itinerary agent** turns their notes into structured data that matches a fixed schema
- `plan_trip()` runs the agents, validates the result and retries a bad answer once

```mermaid
flowchart TD
    A[Trip details] --> B[Flight agent - google_search]
    A --> C[Destination agent - google_search]
    B --> D[Itinerary agent]
    C --> D
    D --> E[Validation]
    E --> F[JSON / CSV / Excel / PDF / PPT]
```

If research or planning fails, you get an error. SkyeTravel never fills gaps with template data.

## Setup

Needs Python 3.11+ and a [Gemini API key](https://aistudio.google.com/apikey).

```bash
pip install -r requirements.txt
export GOOGLE_API_KEY="your-key"
```

## Usage

```bash
python skyetravel.py --from Bengaluru --to Tokyo --start 2027-03-10 --end 2027-03-16 \
    --travelers 2 --interests "food, temples" --currency INR
```

Run `python skyetravel.py` with no options to be asked for the details. Files are saved in `output/`.

To use the notebook, open it with the badge above, add `GOOGLE_API_KEY` to your Colab or Kaggle secrets, fill in the trip cell and run all cells.

The model defaults to `gemini-3.8-flash`. Set `SKYETRAVEL_MODEL` to use another.

Prices come from web search, not a booking system, so check the linked sources before you book.

## Tests

```bash
pip install pytest
pytest
```

The tests use a scripted model, so they need no API key.

## License

See [LICENSE](./LICENSE).
