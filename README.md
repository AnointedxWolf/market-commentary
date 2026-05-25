# Market Commentary Generator

Portfolio project #9 — pulls live crypto prices and recent headlines from three RSS feeds, joins them into a structured briefing document, and asks Claude to write a sell-side analyst morning commentary note.

## Features

- **Generate Commentary** button — fetches 7 live coin prices (CoinGecko) + up to 12 headlines (CoinDesk, Cointelegraph, Decrypt), assembles a market brief, and calls Claude for a single synthesis
- **Movers panel** — top 3 gainers and top 3 losers by 24h % change, shown as color-coded chips before the commentary arrives
- **News brief** — collapsible list of every article that informed the commentary, with source badge and age
- **Structured output** — `headline`, `summary`, `movers_narrative`, `themes[]`, `sentiment`, `disclaimer` rendered as distinct UI sections
- **Commentary history** — every generated piece saved to SQLite; sidebar lets you click any past entry to replay the full commentary + its price and headline snapshots

## Stack

| Layer     | Technology |
|-----------|------------|
| Backend   | Python · FastAPI · Anthropic SDK |
| Prices    | CoinGecko free REST API (no key required) |
| Headlines | `feedparser` — CoinDesk, Cointelegraph, Decrypt RSS |
| Storage   | SQLite (`sqlite3` stdlib) |
| Streaming | SSE (Server-Sent Events) |
| Frontend  | Vanilla JS · marked.js (CDN) |
| AI        | `claude-haiku-4-5-20251001` — single synthesis call, tool_choice forced |

## Setup

```bash
python -m venv venv
venv\Scripts\activate        # Windows
pip install -r requirements.txt
cp .env.example .env         # add your ANTHROPIC_API_KEY
uvicorn backend.main:app --port 8007
```

Open http://localhost:8007

---

## The Core Architecture: Fixed Pipeline vs Agent Loop

Project #7 (Research Agent) used an **agent loop** — Claude decided which tools to call, in what order, and when to stop. The architecture looked like:

```
Claude → "I'll search Wikipedia" → tool result → "I'll fetch this URL" → tool result → ... → done
```

Project #9 uses a **fixed pipeline** — your code decides what data to gather, and Claude's only job is synthesis:

```
Your code → CoinGecko prices → feedparser headlines → build_brief() → one Claude call → commentary
```

Both produce synthesis from multiple sources. The choice depends on whether the data requirements are known upfront:

- **Known upfront** → fixed pipeline. Faster (one Claude call), predictable cost, easier to test.
- **Open-ended** → agent loop. More flexible, but multiple API calls and non-deterministic data paths.

Market commentary always needs the same inputs (prices + headlines), so fixed pipeline is the right call here.

---

## Multi-Source Prompt Composition

The `build_brief()` function in `backend/data.py` is the central teaching moment. It assembles a structured document from two data sources before passing it to Claude.

The key insight: **you are writing a document Claude will use as its only source of truth**. The quality and structure of that document bounds the quality of the commentary.

Four specific choices in the brief:

**1. Section headers act as document structure**
```
=== LIVE PRICES (24-hour window) ===
...
=== RECENT CRYPTO HEADLINES (last 6h) ===
...
=== TASK ===
```
Claude reads these as distinct sections, not continuous data. The separation lets it synthesise across both sources rather than treating them as one blob.

**2. Prices formatted as prose-ready strings**
```
BTC    $65,400.00   +3.10% / +$1,980 24h   [H: $66,200 | L: $64,100]
```
vs the raw dict: `{"price": 65400, "change_pct": 3.1, ...}`

Pre-formatted figures get embedded verbatim into generated prose. Raw floats require Claude to decide formatting mid-generation, which produces inconsistency.

**3. Headlines include source and recency**
```
[CoinDesk · 2h ago] Bitcoin ETF inflows hit $400M on risk-on day
```
The source name signals credibility. The age ("2h ago" vs "5h ago") lets Claude frame events as "breaking" vs "overnight" without guessing.

**4. Explicit task framing at the end**
The `=== TASK ===` section converts the preceding data from "information" into "research to write from." Without it, Claude might summarise the data. With it, Claude treats the sections as a writing brief.

---

## Voice/Tone Prompt Engineering

Getting Claude to write in a specific register — sell-side analyst, not generic chatbot — requires three deliberate techniques applied in `backend/main.py`:

### Technique 1: Persona instruction with concrete anchors

```python
SYSTEM_PROMPT = """You are a senior sell-side crypto analyst writing a morning market commentary note.

Your writing style:
- Lead immediately with the dominant price move — name the coin, the exact percentage, and the dollar level.
- Connect price action to specific headlines from the brief where a plausible link exists.
- Use precise figures: always state the exact 24h change percentage and price level when referencing a coin.
"""
```

**Why**: Vague instructions ("sound professional") let Claude default to its training distribution — hedge-heavy, preamble-laden chatbot prose. Concrete anchors specify the *structure* of sentences, not just a tone adjective.

### Technique 2: Anti-pattern suppression

```python
"""Do not use:
- "It's important to note", "it's worth mentioning", "as we can see", "in conclusion"
- "potentially", "may suggest", "could indicate", "it appears that"
- Any preamble or greeting — begin directly with the market narrative."""
```

**Why**: These phrases are high-probability tokens in Claude's training distribution for "professional writing." Banning them explicitly removes the default fall-back. You're not adding capability — you're removing trained-in noise.

### Technique 3: Format priming via tool schema

```python
"headline":         str   # → Claude infers: one clause, punchy, no full stop
"summary":          str   # → Claude infers: multi-paragraph narrative prose
"themes":           array # → Claude infers: tight bullet phrases, not full sentences
"sentiment":        enum  # → Claude infers: forced categorical choice, no hedging
```

**Why**: The schema is a hidden format contract. Claude reads the field types and names *before* it reads the prompt — so the schema shapes output length and density before any instruction is parsed. An `array` field produces tighter, list-like output than a `str` field with "list 3 themes" in the description.

All three techniques together produce consistent, readable sell-side prose rather than generic AI commentary.

## Project structure

```
market-commentary/
├── backend/
│   ├── __init__.py
│   ├── data.py       # CoinGecko prices, feedparser headlines, brief assembler
│   └── main.py       # SYSTEM_PROMPT, tool schema, SSE pipeline, SQLite, FastAPI
├── frontend/
│   └── index.html    # movers chips, SSE stream, commentary panel, news brief, history
├── requirements.txt
└── .env.example
```
