"""
Market Commentary Generator — FastAPI backend (portfolio #9)

──────────────────────────────────────────────────────────────────────
TEACHING: Voice/tone prompt engineering — three techniques applied here
──────────────────────────────────────────────────────────────────────

Technique 1 — Persona instruction with concrete anchors (SYSTEM_PROMPT)
  Vague: "Sound professional."
  Specific: "You are a senior sell-side analyst... lead with the dominant
  price move... cite specific coins and exact percentages from the brief."
  The difference: vague instructions let Claude default to its training
  distribution (chatbot-ish hedging). Concrete anchors lock the register.

Technique 2 — Anti-pattern suppression (SYSTEM_PROMPT)
  AI models default to filler ("It's important to note...", "In conclusion...")
  and hedge words ("potentially", "may", "could"). Explicitly banning
  these phrases in the system prompt removes the default fall-back behaviour.
  You are not adding capability — you are removing trained-in noise.

Technique 3 — Format priming via tool schema (COMMENTARY_TOOL)
  The schema fields imply length and density without stating it:
    "headline" (str) → Claude infers: short, punchy, one clause
    "summary"  (str) → Claude infers: multiple sentences, full narrative
    "themes"   (array of str) → Claude infers: tight bullet phrases, not sentences
  The schema is a hidden format contract. Claude reads it as structure
  before it reads the prompt — so the schema shapes output before any
  instruction is parsed.
──────────────────────────────────────────────────────────────────────
"""

import asyncio
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import truststore
truststore.inject_into_ssl()

from anthropic import Anthropic
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from backend.data import build_brief, fetch_headlines, fetch_prices, top_movers

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env", override=True)

API_KEY = os.getenv("ANTHROPIC_API_KEY")
if not API_KEY:
    raise RuntimeError("ANTHROPIC_API_KEY is not set.")

MODEL  = "claude-haiku-4-5-20251001"
client = Anthropic(api_key=API_KEY, max_retries=3)
app    = FastAPI(title="Market Commentary Generator")
FRONTEND = PROJECT_ROOT / "frontend"

# ── SQLite ────────────────────────────────────────────────────────────────────

DB_PATH = PROJECT_ROOT / "commentary.db"

def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS commentaries (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            generated_at          TEXT NOT NULL,
            headline              TEXT NOT NULL,
            full_payload_json     TEXT NOT NULL,
            prices_snapshot_json  TEXT NOT NULL,
            headlines_snapshot_json TEXT NOT NULL
        )
    """)
    con.commit()
    con.close()

init_db()

def save_commentary(payload: dict, prices: list, headlines: list) -> int:
    con = sqlite3.connect(DB_PATH)
    cur = con.execute(
        "INSERT INTO commentaries (generated_at, headline, full_payload_json, "
        "prices_snapshot_json, headlines_snapshot_json) VALUES (?,?,?,?,?)",
        (
            datetime.now(timezone.utc).isoformat(),
            payload.get("headline", ""),
            json.dumps(payload),
            json.dumps(prices),
            json.dumps(headlines),
        ),
    )
    con.commit()
    row_id = cur.lastrowid
    con.close()
    return row_id

def list_commentaries(limit: int = 10) -> list[dict]:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT id, generated_at, headline FROM commentaries ORDER BY id DESC LIMIT ?",
        (limit,)
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]

def get_commentary(entry_id: int) -> dict | None:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute(
        "SELECT * FROM commentaries WHERE id = ?", (entry_id,)
    ).fetchone()
    con.close()
    if row is None:
        return None
    r = dict(row)
    r["full_payload_json"]      = json.loads(r["full_payload_json"])
    r["prices_snapshot_json"]   = json.loads(r["prices_snapshot_json"])
    r["headlines_snapshot_json"] = json.loads(r["headlines_snapshot_json"])
    return r

# ── Voice/tone system prompt ──────────────────────────────────────────────────
#
# Technique 1 (persona + concrete anchors): the first two sentences define
#   the role and the structural expectation.
# Technique 2 (anti-pattern suppression): the explicit "Do not use..." list
#   removes the hedging and filler that appear without instruction.

SYSTEM_PROMPT = """You are a senior sell-side crypto analyst writing a morning market commentary note.

Your writing style:
- Lead immediately with the dominant price move — name the coin, the exact percentage, and the dollar level.
- Connect price action to specific headlines from the brief where a plausible link exists. Do not fabricate drivers.
- Use precise figures: always state the exact 24h change percentage and price level when referencing a coin.
- Keep sentences direct and active. Write for a reader who has 60 seconds.

Do not use:
- "It's important to note", "it's worth mentioning", "as we can see", "in conclusion", "in summary"
- "potentially", "may suggest", "could indicate", "it appears that"
- Any preamble or greeting — begin directly with the market narrative.
- Opinions about future price direction — stick to what the data and headlines show.

The disclaimer field must always be: "This commentary is AI-generated for educational purposes only and does not constitute financial advice." """

# ── Tool schema ───────────────────────────────────────────────────────────────
#
# Technique 3 (format priming): field names + types imply expected length/density.
# "headline" → short (one clause). "summary" → long (narrative prose).
# "themes" → array of short strings (bullet-phrase density, not sentences).
# "sentiment" → enum forces categorical output, eliminates hedged non-answers.

COMMENTARY_TOOL = {
    "name": "submit_commentary",
    "description": "Submit the completed market commentary for this briefing period.",
    "input_schema": {
        "type": "object",
        "properties": {
            "headline": {
                "type": "string",
                "description": "One punchy headline clause summarising the session. Max 12 words. No full stop.",
            },
            "summary": {
                "type": "string",
                "description": "3–5 paragraph sell-side commentary. Each paragraph is 2–4 sentences. Use exact figures from the brief.",
            },
            "movers_narrative": {
                "type": "string",
                "description": "1–2 sentences on the standout gainer and loser, with exact % moves.",
            },
            "themes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "3–5 short thematic phrases (not sentences) that characterise this session.",
            },
            "sentiment": {
                "type": "string",
                "enum": ["bullish", "bearish", "mixed", "neutral"],
                "description": "Overall market sentiment for this snapshot.",
            },
            "disclaimer": {
                "type": "string",
                "description": "Standard disclaimer. Use exact text from instructions.",
            },
        },
        "required": ["headline", "summary", "movers_narrative", "themes", "sentiment", "disclaimer"],
    },
}

# ── SSE helper ────────────────────────────────────────────────────────────────

def sse(event_type: str, payload: dict) -> str:
    return f"data: {json.dumps({'type': event_type, **payload})}\n\n"

# ── Generation pipeline ───────────────────────────────────────────────────────

async def run_generation():
    """Async generator that streams SSE frames through the generation pipeline.

    Pipeline (fixed, not agentic):
      1. Fetch prices   — your code calls CoinGecko
      2. Fetch headlines — your code parses 3 RSS feeds
      3. Build brief    — your code assembles the prompt document
      4. Call Claude    — single synthesis call, tool_choice forced
      5. Save + stream  — persist to SQLite, yield 'done' event

    This is the architectural contrast with #7 (Research Agent):
      #7: Claude decided WHAT data to fetch (agentic loop, multiple calls)
      #9: Your code decides WHAT data to fetch (fixed pipeline, one call)
    Both produce synthesis; they differ in who orchestrates the gathering.
    """
    # ── Step 1: prices ────────────────────────────────────────────────────────
    yield sse("status", {"message": "Fetching live prices from CoinGecko…"})
    try:
        prices = await asyncio.to_thread(fetch_prices)
    except RuntimeError as e:
        yield sse("error", {"message": str(e)})
        return

    gainers, losers = top_movers(prices)
    yield sse("prices", {
        "coins":   prices,
        "gainers": gainers,
        "losers":  losers,
    })

    # ── Step 2: headlines ─────────────────────────────────────────────────────
    yield sse("status", {"message": "Pulling crypto headlines from RSS feeds…"})
    headlines = await asyncio.to_thread(fetch_headlines)
    yield sse("headlines", {"articles": headlines})

    # ── Step 3: brief assembly ────────────────────────────────────────────────
    yield sse("status", {"message": "Assembling market brief…"})
    brief = build_brief(prices, headlines)

    # ── Step 4: Claude synthesis ──────────────────────────────────────────────
    yield sse("status", {"message": "Claude is writing the commentary…"})
    try:
        response = await asyncio.to_thread(lambda: client.messages.create(
            model=MODEL,
            max_tokens=1500,
            system=SYSTEM_PROMPT,
            tools=[COMMENTARY_TOOL],
            tool_choice={"type": "tool", "name": "submit_commentary"},
            messages=[{"role": "user", "content": brief}],
        ))
    except Exception as e:
        yield sse("error", {"message": f"Claude API error: {e}"})
        return

    tool_block = next((b for b in response.content if b.type == "tool_use"), None)
    if tool_block is None:
        yield sse("error", {"message": "Claude did not return a tool_use block."})
        return

    payload = tool_block.input

    # ── Step 5: persist + done ────────────────────────────────────────────────
    entry_id = await asyncio.to_thread(
        lambda: save_commentary(payload, prices, headlines)
    )
    yield sse("done", {
        "id":       entry_id,
        "payload":  payload,
        "gainers":  gainers,
        "losers":   losers,
        "articles": headlines,
    })

# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.post("/api/generate")
async def api_generate():
    """Stream the generation pipeline as SSE.

    Events emitted in order:
      status    — progress messages
      prices    — live coin data + movers (fires early so UI can show chips)
      headlines — articles used in the brief
      status    — "Claude is writing…"
      done      — full payload + id
      error     — if any step fails
    """
    return StreamingResponse(run_generation(), media_type="text/event-stream")

@app.get("/api/history")
async def api_history():
    rows = await asyncio.to_thread(lambda: list_commentaries(10))
    return JSONResponse(rows)

@app.get("/api/history/{entry_id}")
async def api_history_entry(entry_id: int):
    entry = await asyncio.to_thread(lambda: get_commentary(entry_id))
    if entry is None:
        raise HTTPException(status_code=404, detail="Commentary not found.")
    return JSONResponse(entry)

app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="frontend")
