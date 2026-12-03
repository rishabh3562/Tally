"""Agentic chat: let the LLM plan tool calls to answer questions over real data.

A bounded ReAct-style loop on top of the shared ``llm_client`` (Gemini rotation →
OpenRouter fallback). The model is shown a set of tools (``chat_tools.TOOLS``) and,
step by step, emits a JSON decision to either call a tool or give a final answer.
Tools return real computed numbers, so the model answers over actual data and
cannot fabricate figures.

The loop is deliberately shallow (``max_steps`` defaults to 2): almost every
finance question is one tool call, and free-tier models get less reliable with
each extra hop. If the LLM is unavailable or the loop cannot produce an answer,
the caller falls back to the deterministic ``chat_service.answer_question``.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Any

from supabase import Client

from app.services import chat_service, chat_tools, llm_client

logger = logging.getLogger("tally.chat.agent")

# 3 hops so a "create category, then categorize" request (create_category ->
# categorize_merchant -> final) fits; single actions/questions still finish in 2.
DEFAULT_MAX_STEPS = 3
_TOOL_MAX_TOKENS = 700
# Room for a lead sentence plus an 8-row markdown table; 300 truncated one
# mid-row, and half a table renders as a paragraph of pipes.
_ANSWER_MAX_TOKENS = 700


class AgentUnavailable(Exception):
    """Raised when the agent cannot produce an answer (caller should fall back)."""


def _collect_numbers(obj: Any, acc: set[int]) -> None:
    """Recursively gather every numeric value (as whole-rupee absolute ints) that
    the tools actually returned, so we can check the model didn't invent figures."""
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        acc.add(round(abs(float(obj))))
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_numbers(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _collect_numbers(v, acc)


def _verify_figures(answer: str, transcript: list[dict[str, Any]]) -> bool:
    """Reject an answer that states an `Rs` figure not present in the tool results.

    The tools compute the numbers; the model only renders/selects/compares them —
    which is exactly where a weak model can misstate a figure. Every `Rs` amount in
    the answer must match (±1 rupee, sign-insensitive) a value the tools returned.
    Comparison is numeric (tools emit raw floats like 1800.0; the model writes
    'Rs 1,800.00'). No figures in the answer -> nothing to verify -> allowed.
    """
    figures = re.findall(r"Rs\s*(-?[\d,]+(?:\.\d+)?)", answer)
    if not figures:
        return True
    tool_values: set[int] = set()
    _collect_numbers(transcript, tool_values)
    for raw in figures:
        try:
            val = round(abs(float(raw.replace(",", ""))))
        except ValueError:
            continue
        if not any(abs(val - tv) <= 1 for tv in tool_values):
            return False
    return True


def _action_confirmation(transcript: list[dict[str, Any]]) -> str | None:
    """Deterministic confirmation for a write-action, composed from the tool result.

    Actions carry counts, not `Rs` figures, so `_verify_figures` can't police them
    and a weak model could misstate "labeled 4" when 40 changed. So for any action
    tool we author the confirmation ourselves from the real result — the model
    never gets to invent the number. Returns None when no action tool ran.
    """
    for entry in reversed(transcript):
        if entry.get("tool") not in chat_tools.ACTION_TOOLS:
            continue
        res = entry.get("result")
        if not isinstance(res, dict):
            continue
        if "error" in res:
            avail = res.get("available_categories")
            tail = f" Existing categories: {', '.join(avail)}." if avail else ""
            return f"I couldn't do that — {res['error']}.{tail}"
        action = res.get("action")
        if action == "categorize_merchant":
            if res.get("needs_confirmation"):
                ms = ", ".join(res.get("matched_merchants", []))
                return (
                    f"“{res.get('merchant_query')}” matches several merchants "
                    f"({ms}). Tell me a more specific name to categorize as "
                    f"{res.get('category')}."
                )
            n = int(res.get("transactions_updated", 0) or 0)
            ms = res.get("matched_merchants", [])
            if not ms or n == 0:
                return f"I couldn't find any payments matching “{res.get('merchant_query')}”."
            return (
                f"Categorized {n} payment{'s' if n != 1 else ''} from "
                f"{', '.join(ms)} as {res.get('category')}. Future imports will match too."
            )
        if action == "create_category":
            name = (res.get("category") or {}).get("name", "")
            return (
                f"Created the category “{name}”."
                if res.get("created")
                else f"The category “{name}” already exists."
            )
        if action == "rename_category":
            return (
                f"Renamed “{res.get('old_name')}” to “{res.get('new_name')}”."
            )
        if action == "set_category_icon":
            return f"Set {res.get('icon')} as the icon for “{res.get('name')}”."
        if action == "delete_category":
            return f"Deleted the category “{res.get('name')}”."
        if action == "merge_categories":
            n = int(res.get("moved", 0) or 0)
            return (
                f"Merged “{res.get('source')}” into “{res.get('target')}” — moved "
                f"{n} transaction{'s' if n != 1 else ''}."
            )
    return None


def _empty_period_answer(transcript: list[dict[str, Any]]) -> str | None:
    """Server-composed answer when every tool found the asked-about period empty.

    A weak model reads `total_spent: 0` and reports "you spent Rs 0", which is
    true and useless — the real answer is "that period has no data, here's the
    range that does". The tools flag the case (`no_data_in_period`); we author
    the sentence so it can't be lost in rendering. Returns None unless every
    read-tool result in the transcript is flagged empty.
    """
    flagged = [
        e["result"] for e in transcript
        if isinstance(e.get("result"), dict) and e["result"].get("no_data_in_period")
    ]
    if not flagged:
        return None
    reads = [
        e for e in transcript
        if e.get("tool") in chat_tools.TOOLS and isinstance(e.get("result"), dict)
    ]
    if len(flagged) != len(reads):
        return None  # something else did find data — let the model use it
    res = flagged[-1]
    cov = res.get("data_covers") or {}
    return chat_service.empty_period_sentence(
        chat_service._pretty_period(res.get("period_start"), res.get("period_end")),
        cov.get("first"),
        cov.get("last"),
    )


def _empty_category_answer(transcript: list[dict[str, Any]]) -> str | None:
    """Server-composed answer for "nothing is tagged X in that period".

    Same reasoning as `_empty_period_answer`: the model reads an empty list and
    reports "Rs 0 on groceries", which is true and useless. Verified live — that
    is exactly what it said.
    """
    for entry in reversed(transcript):
        res = entry.get("result")
        if not isinstance(res, dict) or not res.get("no_data_for_category"):
            continue
        present = [
            (str(r.get("name")), float(r.get("total") or 0))
            for r in res.get("categories_present") or []
        ]
        return chat_service.empty_category_sentence(
            str(res.get("category_requested") or "that category"),
            chat_service._pretty_period(res.get("period_start"), res.get("period_end")),
            present,
            float(res.get("uncategorized_total") or 0),
        )
    return None


def _normalize_currency(text: str) -> str:
    """Force INR presentation. Weak free-tier models often ignore the 'use Rs'
    instruction and emit '$' or the rupee sign, which is misleading in this
    rupee-only app — so we rewrite currency symbols deterministically.
    """
    text = re.sub(r"[$₹]\s*", "Rs ", text)   # $ / ₹  ->  Rs
    text = re.sub(r"\bRs\s+Rs\b", "Rs", text)     # collapse any doubled prefix
    return text


def _history_block(turns: list[dict[str, str]]) -> str:
    """Earlier turns of THIS conversation, for the tool-selection prompt only.

    Deliberately not given to the answer prompt: history is what makes "and what
    about April?" resolvable, but if the model could see old figures it would
    happily restate them, and `_verify_figures` (which only knows THIS turn's tool
    results) would reject the answer and fall back. So history decides what to
    look up; only tool results decide what is said.
    """
    if not turns:
        return ""
    lines = [
        f"{'User' if t.get('role') == 'user' else 'Assistant'}: "
        f"{str(t.get('content') or '')[:240]}"
        for t in turns
    ]
    return (
        "\n\nEarlier in this conversation (use it to resolve references like "
        '"that", "it", "and what about April?" — but ALWAYS call a tool for the '
        "figures):\n" + "\n".join(lines)
    )


# How an answer should LOOK, shared by both answer paths (the loop's own "final"
# and the finalize call below) so the same question doesn't come back as a table
# one time and a wall of prose the next.
#
# The last rule is the load-bearing one. `_verify_figures` only polices `Rs`
# amounts, so a "% of total" or "vs last month" column would be an unverified
# number wearing the authority of a table — exactly what the tool layer exists to
# prevent. A derived figure is welcome once a tool returns it and the verifier can
# see it; not before.
_FORMAT_RULES = (
    "Format the answer as GitHub-flavoured markdown:\n"
    "- Open with one short sentence that answers the question, with the key amount "
    "in **bold**.\n"
    "- If the answer breaks down into 3 or more items (categories, merchants, "
    "months), follow that sentence with a markdown table, amount column "
    "right-aligned (|---:|). For fewer items use a sentence or a short bullet list "
    "— a two-row table is noise.\n"
    "- Keep it tight: the opening sentence plus at most 8 table rows.\n"
    "- Put ONLY values that appear in the tool results into the table — names, "
    "counts and Rs amounts, copied exactly. Never add a percentage, share, average, "
    "rank or change column, and never compute a number the tools did not return.\n"
)


def _selection_prompt(
    question: str,
    transcript: list[dict[str, Any]],
    turns: list[dict[str, str]] | None = None,
) -> str:
    today = date.today().isoformat()
    history = _history_block(turns or [])
    if transcript:
        history += "\n\nTool results so far (use these; do not re-call the same tool):\n" + json.dumps(
            transcript, default=str
        )[:1500]
    return (
        "You are a personal-finance assistant that answers questions AND makes changes "
        f"to the user's own transaction data by calling tools. Today is {today}.\n\n"
        "Read tools (answer questions):\n"
        f"{chat_tools.TOOL_SPECS}\n\n"
        "Action tools (use ONLY when the user explicitly asks to change/label/categorize "
        "something). After an action, give a final answer confirming exactly what changed:\n"
        f"{chat_tools.ACTION_SPECS}\n\n"
        "CRITICAL: Output ONLY one JSON object and nothing else. No reasoning, no prose. "
        "Your reply MUST start with '{'. Use exactly one of these shapes:\n"
        '{"action":"call_tool","tool":"<name>","args":{...}}\n'
        '{"action":"final","answer":"<markdown answer>"}\n\n'
        # The answer is a JSON string, so every newline in the markdown has to be
        # escaped. A literal newline makes the whole object unparseable — which
        # costs a turn, since the loop then falls through to the finalize call.
        "The answer is a JSON string value: escape newlines as \\n and quotes as "
        '\\", and keep the object on one line.\n'
        f"{_FORMAT_RULES}\n"
        "Pick the single best tool for the question. Give a final answer once you have "
        "enough data. Examples:\n"
        'User: How much did I spend on food last month?\n'
        '{"action":"call_tool","tool":"get_spending_by_category","args":{"start":"2026-06-01","end":"2026-06-30","category":"food"}}\n'
        'User: Did I spend more this month than last?\n'
        '{"action":"call_tool","tool":"compare_periods","args":{"period_a_start":"2026-07-01","period_a_end":"2026-07-12","period_b_start":"2026-06-01","period_b_end":"2026-06-30"}}\n'
        'User: Put all my swiggy orders under Food & Dining\n'
        '{"action":"call_tool","tool":"categorize_merchant","args":{"merchant":"swiggy","category":"Food & Dining"}}\n'
        f"{history}\n\n"
        f"User: {question}\n"
    )


def _answer_prompt(question: str, transcript: list[dict[str, Any]]) -> str:
    return (
        "You are a friendly personal-finance assistant. Using ONLY the tool results "
        "below, answer the user's question. If the result is an "
        "action (it has an 'action' field), confirm exactly what changed — how many "
        "payments and which category — do not invent numbers. All amounts are in Indian "
        "Rupees: write every amount as 'Rs 1,200' — never use '$', never the rupee sign, "
        "never any other currency, and round to whole rupees ('Rs 4,556', not "
        "'Rs 4,555.64') so figures read the same everywhere in the app. Do NOT invent "
        "or recompute any number; use the figures exactly as given. If the data is "
        "empty, say so plainly.\n\n"
        f"{_FORMAT_RULES}\n"
        f"Question: {question}\n"
        f"Tool results: {json.dumps(transcript, default=str)[:2000]}\n\n"
        "Answer:"
    )


def _run_tool(name: str, args: dict[str, Any], question: str, user_id: str, db: Client) -> dict[str, Any]:
    tool = chat_tools.TOOLS.get(name) or chat_tools.ACTION_TOOLS.get(name)
    if tool is None:
        return {"error": f"unknown tool '{name}'"}
    if not isinstance(args, dict):
        args = {}
    # Strip any attempt by the model to pass identity/privileged or server-owned
    # args (user_id/db are injected; question is passed positionally below).
    for reserved in ("user_id", "db", "question"):
        args.pop(reserved, None)
    try:
        return tool(db, user_id, question=question, **args)
    except TypeError as e:  # bad/unexpected args from the model
        logger.warning("tool %s rejected args %s: %s", name, args, e)
        return {"error": f"invalid arguments for {name}"}
    except Exception as e:
        logger.warning("tool %s failed: %s", name, e)
        return {"error": str(e)}


async def run_agent(
    question: str, user_id: str, db: Client, max_steps: int = DEFAULT_MAX_STEPS,
    trace: list[dict[str, Any]] | None = None,
    turns: list[dict[str, str]] | None = None,
) -> str:
    """Answer ``question`` by letting the model drive tool calls over real data.

    Raises ``AgentUnavailable`` when no LLM is configured or the loop produced no
    usable data, so the caller can fall back to the deterministic path.

    If ``trace`` is provided, each executed tool step (tool, args, result) is
    appended to it for observability — the caller persists it to ``chat_traces``.
    """
    if not llm_client.is_available(user_id):
        raise AgentUnavailable(f"AI unavailable for this user: {llm_client.access(user_id).reason}")

    transcript: list[dict[str, Any]] = []
    for step in range(max_steps):
        try:
            decision = await llm_client.acomplete_json(
                _selection_prompt(question, transcript, turns),
                max_tokens=_TOOL_MAX_TOKENS,
                user_id=user_id,
            )
        except Exception as e:
            logger.warning("agent selection step %d failed: %s", step, e)
            break

        if not isinstance(decision, dict):
            break

        action = decision.get("action")
        if action == "final":
            # If a write-action ran, the confirmation is server-composed from the
            # real result — never the model's (unverifiable) count.
            confirmation = _action_confirmation(transcript)
            if confirmation:
                return _normalize_currency(confirmation)
            empty = _empty_period_answer(transcript) or _empty_category_answer(transcript)
            if empty:
                return empty
            answer = str(decision.get("answer", "")).strip()
            if answer and _verify_figures(answer, transcript):
                return _normalize_currency(answer)
            if answer:
                logger.warning("agent final answer stated unverified figures; falling back")
                raise AgentUnavailable("final answer figures not backed by tool results")
            break

        if action == "call_tool":
            name = str(decision.get("tool", ""))
            result = _run_tool(name, decision.get("args") or {}, question, user_id, db)
            step = {"tool": name, "args": decision.get("args") or {}, "result": result}
            transcript.append(step)
            if trace is not None:
                trace.append(step)
            continue

        break  # unrecognised action

    if not transcript:
        raise AgentUnavailable("agent produced no tool results")

    # A write-action that never reached an explicit "final" still gets its
    # deterministic, server-composed confirmation (not a model-invented count).
    confirmation = _action_confirmation(transcript)
    if confirmation:
        return _normalize_currency(confirmation)

    # Same for an empty period or an empty category: the wording is ours.
    empty = _empty_period_answer(transcript) or _empty_category_answer(transcript)
    if empty:
        return empty

    # Turn the collected tool data into a natural-language answer.
    try:
        answer = (await llm_client.acomplete(_answer_prompt(question, transcript), max_tokens=_ANSWER_MAX_TOKENS, user_id=user_id)).strip()
    except Exception as e:
        logger.warning("agent finalize failed: %s", e)
        raise AgentUnavailable("could not finalize answer") from e

    if not answer:
        raise AgentUnavailable("empty final answer")
    if not _verify_figures(answer, transcript):
        logger.warning("agent finalize stated unverified figures; falling back")
        raise AgentUnavailable("finalized answer figures not backed by tool results")
    return _normalize_currency(answer)
