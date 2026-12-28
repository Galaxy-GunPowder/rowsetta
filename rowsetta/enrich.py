"""Fill a column you invented, over any table, with a local model.

Nothing here knows what your table holds. You name a file, name a column that does not
exist yet, write one sentence saying what belongs in it, and say which existing columns the model
should read to decide. Every row grows that column.

    python -m rowsetta.enrich --file reviews.csv \\
        --rules '[{"column":"sentiment","instruction":"positive, negative or mixed",
                   "sources":["body"]}]'

NO STARTER RULES SHIP, because a shipped rule is a shipped opinion about what your table holds.

The rules the write path follows are `columns.py`'s, for the same reasons and through the same
code (`columns.Table`), which is why they are not restated at length here:

*Never overwrite the original.* A rule writes only to the new column it names, and refuses a name
that already holds data unless you say `--redo`. The columns the model READ are never touched.

*Never lose a long run.* Progress is flushed every `columns._FLUSH_ROWS` rows and on the way out
of an interrupt, so stopping a 40-minute pass keeps everything already written — and re-running
skips filled cells, so it resumes rather than restarts.

THREE RULES THE PROMPT ENFORCES, each of them a bug that was measured on real data before it was
a rule:

*One field per question.* Each of your rules is its own request, even when several run over the
same row. Asking a 1.5B model for four things at once once returned a
list of a dozen items, one real and eleven blank — the model pads. Four questions cost four
round trips and answer four questions.

*The model never emits a number it had to work out.* It is told to copy characters, never to
calculate, convert or reformat. Asked for a price directly, a small model returns plausible, wrong
digits and nothing downstream can tell. If you need a number, ask for the phrase and convert it
yourself.

*Silence is an answer.* "The row does not say" must come back as empty, not as a guess. A model
that invents a location for every post produces a column that is 100% full and 40% wrong, which is
worse than one that is 60% full and right, because nothing on the row says which kind of cell it
is looking at.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from . import columns, engine

#: The name this pass answers to when something asks it to stop — see `engine.request_stop`.
STOP_JOB = "enrich"

#: How much of one source column is shown to the model. The useful signal is at the top and a 1.5B
#: model's context is not free — `columns._MAX_CHARS` caps translation the same way.
_MAX_SOURCE_CHARS = 4000

#: How long an answer may be before it is cut. This is a table cell: a model that starts explaining
#: itself has already failed the instruction, and storing the essay helps nobody.
_MAX_VALUE_CHARS = 500

#: What every rule is asked for, on top of the user's own instruction. The user writes WHAT the
#: column holds; this says what an answer is. Kept in one place so a rule someone writes in the UI
#: cannot accidentally opt out of the parts that stop a small model inventing things.
_CONTRACT = """You are filling in ONE field of ONE row of a table. The field is called "{column}".

{instruction}

How to answer:
- Reply with JSON and nothing else: {{"value": <the value>}}
- The value is a table cell, not a sentence about one: no preamble, no explanation, no markdown.
- Use ONLY what the row below says. If it does not say, the value is null. Never guess, never
  invent, never fill in what "would usually" be true.
- NEVER calculate, convert, reformat or round a number, price, date or measurement. Copy the
  characters exactly as they appear in the row.
"""

def _clean_rules(rules: list[dict]) -> list[dict]:
    """Validate what the UI or the CLI handed over, and fail loudly on anything unusable.

    Checked here rather than at the call site because there are three call sites (the CLI, the
    viewer, a test) and a rule with no instruction is a pass that silently writes a column of
    nulls — the kind of failure that is only visible an hour later.
    """
    out = []
    for rule in rules:
        column = str(rule.get("column") or "").strip()
        instruction = str(rule.get("instruction") or "").strip()
        sources = [str(s).strip() for s in (rule.get("sources") or []) if str(s).strip()]
        if not column:
            raise ValueError("every rule needs a column name")
        columns._assert_identifier(column)
        if not instruction:
            raise ValueError(f"rule for {column!r} has no instruction — "
                             f"say what belongs in the column")
        if not sources:
            raise ValueError(f"rule for {column!r} names no source columns — "
                             f"say which columns the model should read")
        out.append({"column": column, "instruction": instruction, "sources": sources})
    if not out:
        raise ValueError("no rules given")
    seen = [r["column"] for r in out]
    if len(set(seen)) != len(seen):
        raise ValueError("two rules write to the same column")
    return out


def _row_text(row: dict, sources: list[str]) -> str:
    """The named columns of one row, labelled, as the model sees them.

    Labelled rather than concatenated: an instruction can then say "the price in `body`, not the
    one in `title`", and a blank column is visibly blank instead of silently absent.
    """
    parts = []
    for name in sources:
        value = str(row.get(name) or "").strip()
        if value:
            parts.append(f"{name}: {value[:_MAX_SOURCE_CHARS]}")
    return "\n".join(parts)


def _as_cell(value) -> str:
    """One model answer as something that belongs in a cell."""
    if value is None or value is False:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    text = str(value).strip()
    # A model that says "null"/"none"/"n/a" in prose means the same thing the JSON null meant.
    if text.lower() in {"null", "none", "n/a", "na", "unknown", "not stated", "not specified"}:
        return ""
    return text[:_MAX_VALUE_CHARS]


def ask(model, rule: dict, row: dict) -> tuple[str, str | None]:
    """One cell, from one row. Returns `(value, error)` — never raises for a bad reply.

    `response_format=json_object` rather than parsing prose: it is what makes a 1.5B model's
    output reliably machine-readable.
    """
    text = _row_text(row, rule["sources"])
    if not text:
        return "", None
    try:
        reply = model.create_chat_completion(
            messages=[{"role": "system",
                       "content": _CONTRACT.format(column=rule["column"],
                                                   instruction=rule["instruction"])},
                      {"role": "user", "content": text}],
            temperature=0.1, max_tokens=256, response_format={"type": "json_object"})
        parsed = json.loads(reply["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError, ValueError) as e:
        return "", f"{type(e).__name__}: {e}"
    except Exception as e:  # noqa: BLE001 — one bad row must never end a run of thousands
        return "", f"{type(e).__name__}: {e}"
    if not isinstance(parsed, dict):
        return "", "reply was not an object"
    # `value` is what the contract asks for; a small model sometimes answers with the column name
    # as the key instead, and that is a right answer in the wrong envelope rather than a failure.
    if "value" in parsed:
        return _as_cell(parsed["value"]), None
    if rule["column"] in parsed:
        return _as_cell(parsed[rule["column"]]), None
    if len(parsed) == 1:
        return _as_cell(next(iter(parsed.values()))), None
    return "", f"no 'value' in reply ({', '.join(list(parsed)[:4])})"


def enrich_table(opened: columns.Table, rules: list[dict], model, redo: bool = False,
                 limit: int | None = None, log=print) -> dict:
    """Run every rule over every row of an open table. Returns a summary dict.

    Cells that already hold something are skipped unless `redo`, which is what makes a re-run
    after a stop cheap rather than a restart.
    """
    rules = _clean_rules(rules)
    missing = sorted({s for rule in rules for s in rule["sources"]} - set(opened.columns))
    if missing:
        raise ValueError(f"no such column(s): {', '.join(missing)} — "
                         f"file has {', '.join(opened.columns)}")

    # The count before the rows, so the bar has a denominator without the table being read — see
    # `columns.Table.iter_rows` for why a database is never loaded whole to be written to.
    row_total = opened.row_count(limit)
    for rule in rules:
        opened.add_column(rule["column"])

    total = row_total * len(rules)
    engine.emit_progress(0, total)
    # `already` and `blank` are counted apart on purpose. Both are cells this pass did not write,
    # and they mean opposite things: one is work it did not have to redo, the other is the model
    # saying the row does not say. Reported as one number, a resumed run reads as a run that
    # answered nothing.
    done = filled = already = blank = failed = 0
    since_flush = 0
    started = time.time()

    try:
        for row in opened.iter_rows(limit):
            for rule in rules:
                # Checked here, between cells, because this is the only place a stop is safe: the
                # KeyboardInterrupt unwinds into the `finally` below, which writes what is done.
                if engine.stop_requested(STOP_JOB):
                    raise KeyboardInterrupt
                done += 1
                name = rule["column"]
                if not redo and str(row.get(name) or "").strip():
                    already += 1
                    engine.emit_progress(done, total)
                    continue
                value, error = ask(model, rule, row)
                if error:
                    failed += 1
                    log(f"  row {done // max(1, len(rules))}: {error}")
                    engine.emit_progress(done, total)
                    continue
                if not value:
                    # A legitimate "the row does not say" — left empty and counted apart from a
                    # failure, because it is an answer.
                    blank += 1
                    engine.emit_progress(done, total)
                    continue

                opened.backup_once()
                row[name] = value
                if isinstance(opened, columns._SqliteTable):
                    opened.stage(row, name, value)
                filled += 1
                since_flush += 1
                engine.emit_progress(done, total)

            if since_flush >= columns._FLUSH_ROWS:
                opened.flush()
                since_flush = 0
                rate = done / max(time.time() - started, 1e-9)
                log(f"  {done}/{total} cells, {filled} filled ({rate * 60:.0f}/min)")
    finally:
        # Runs on the way out of an interrupt too — that is the whole point of the try.
        if filled:
            opened.flush()
        # The flag belongs to the run that consumed it. Left behind, it would abort the next pass
        # at its first cell — and from a CLI, where nothing clears it beforehand, for good.
        engine.clear_stop(STOP_JOB)

    return {"filled": filled, "already": already, "blank": blank, "failed": failed,
            "rows": row_total, "columns": [r["column"] for r in rules]}


def enrich_path(path: Path, table: str | None, rules: list[dict], weights: str | None = None,
                redo: bool = False, limit: int | None = None, log=print) -> dict:
    """Open a file, run the rules, close it. The whole pass, without a CLI."""
    from . import addons               # late: importing it probes for a 1 GB model

    opened = columns.open_table(path, table)
    try:
        log("loading the model…")
        model = addons.load_model(n_ctx=4096, weights=weights)
        try:
            return enrich_table(opened, rules, model, redo=redo, limit=limit, log=log)
        finally:
            # llama.cpp holds VRAM until the object goes; a pass that ends without releasing it
            # leaves the next one unable to place its layers on a 4 GB card.
            del model
    finally:
        if isinstance(opened, columns._SqliteTable):
            opened.close()


def main(argv=None) -> int:
    engine.install_stop_handlers()
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--file", required=True, help="CSV, TSV, JSON, JSONL or SQLite file")
    parser.add_argument("--table", help="which SQLite table (default: the one with most rows)")
    parser.add_argument("--rules", help='JSON: [{"column":…,"instruction":…,"sources":[…]}]')
    parser.add_argument("--model", help="path to a .gguf (default: the downloaded one)")
    parser.add_argument("--redo", action="store_true",
                        help="refill cells that already have a value")
    parser.add_argument("--limit", type=int, help="only the first N rows (for a trial run)")
    args = parser.parse_args(argv)

    path = Path(args.file).expanduser()
    if not path.is_file():
        print(f"no such file: {path}", file=sys.stderr)
        return 2
    if not args.rules:
        print("--rules is required", file=sys.stderr)
        return 2

    try:
        rules = _clean_rules(json.loads(args.rules))
    except (ValueError, TypeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    try:
        summary = enrich_path(path, args.table, rules, weights=args.model,
                              redo=args.redo, limit=args.limit)
    except KeyboardInterrupt:
        print("\n[stopped — everything written so far has been saved]")
        return 130
    except (ValueError, RuntimeError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 — addons.AddonError and model load failures vary
        print(f"error: {e}", file=sys.stderr)
        return 1

    print(f"\n{path.name}: {summary['filled']} cells filled · "
          f"{summary['already']} already had a value · "
          f"{summary['blank']} the row did not say · {summary['failed']} failed")
    print(f"  new columns: {', '.join(summary['columns'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
