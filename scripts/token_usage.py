#!/usr/bin/env python3
"""token-usage — attribute Claude Code token usage to the work that consumed it.

Parses Claude Code session transcripts (~/.claude/projects/<project>/<session>.jsonl),
deduplicates streamed usage entries by requestId (taking per-field maxima, since
streamed duplicates may carry partial usage snapshots), segments the session at
slash-command invocations — or Skill tool_use blocks in Cowork (the Claude
desktop app) — where each owns all turns until the next, rolls subagent
transcripts up into the segment that spawned them, and prices the result against
a bundled pricing table. Transcript discovery falls back to the Cowork sandbox
mount when no Claude Code project directory matches the cwd, and then to the
newest transcript under any project on the machine — but only when no project
directory was named: an explicit one never falls through to another project.

Subcommands:
    report [TRANSCRIPT]   Markdown breakdown table (default: latest session in cwd project)
    json   [TRANSCRIPT]   Same data as JSON
    hook                  Read Claude Code hook JSON on stdin, update the session ledger
    cursor-hook           Read Cursor hook JSON on stdin, append to the Cursor hook ledger
    cursor-cloud-sync     Pull Cursor Cloud Agent usage (Admin API) into local ledgers
    history               Cross-session rollup by project/day/command/model
    insights              Rule-based findings for one session or a window
    top_consumers         Costliest sessions or commands in a window
    dashboard             Self-contained HTML dashboard from indexed history
    live [TRANSCRIPT]     Refreshing terminal report for the current session
    export [TRANSCRIPT]   JSONL aggregate export for session or indexed history
(run with --help for each subcommand's flags)

Stdlib only. Python 3.9+.
"""

import argparse
import contextlib
import hashlib
import html
import json
import math
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path

LIVE_CLEAR = "\x1b[2J\x1b[H"

COMMAND_RE = re.compile(r"<command-name>([^<]+)</command-name>")
OTHER_LABEL = "(no command)"

# Per-MTok USD rates live in data/pricing.json (the bundled table is canonical).
# Cache read = 0.1x input unless the entry carries an explicit "cache_read" rate
# (Fable/Mythos 5.1 bill hits at $0.25/MTok, i.e. 0.025x); cache write = 1.25x
# (5m TTL) / 2x (1h TTL). Keys are matched by longest prefix against the model
# ID, so dated IDs resolve too.
CACHE_READ_MULT = 0.1
CACHE_5M_MULT = 1.25
CACHE_1H_MULT = 2.0


def user_pricing_path():
    """User pricing overlay location ($XDG_CONFIG_HOME/token-usage/pricing.json)."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "token-usage" / "pricing.json"


def bundled_pricing_path():
    """Canonical bundled rates: <plugin-root>/data/pricing.json."""
    return Path(__file__).resolve().parent.parent / "data" / "pricing.json"


def _is_rate(x):
    """A usable $/MTok rate: a real, finite, non-negative number.

    NaN/Infinity (json.loads accepts the bare literals, and 1e400 overflows to
    inf) would poison every cost downstream — a `"cost_usd": NaN` is not
    RFC-8259 JSON, and int(cost // limit) raises — and a negative rate silently
    pays the user back. 0 is allowed: free tiers exist."""
    if not isinstance(x, (int, float)) or isinstance(x, bool):
        return False
    try:
        return math.isfinite(x) and x >= 0
    except OverflowError:   # an int too large to be a float rate
        return False


def _valid_rates(v):
    """{"input": $/MTok, "output": $/MTok} plus an optional "cache_read" $/MTok."""
    return (isinstance(v, dict)
            and _is_rate(v.get("input")) and _is_rate(v.get("output"))
            and ("cache_read" not in v or _is_rate(v["cache_read"])))


_WARNED_IN_SCOPE = None       # set() while a deduped_warnings() block is open


def warn(message, warnings=None):
    """Report a non-fatal problem on stderr and, when a list is given, collect
    it. MCP callers never see stderr, so anything that silently changes the
    numbers has to be able to travel in the result too.

    Inside a deduped_warnings() block the same message reaches stderr once;
    the caller's list still receives every occurrence, because counting them
    is the caller's decision, not this function's."""
    if _WARNED_IN_SCOPE is None or message not in _WARNED_IN_SCOPE:
        if _WARNED_IN_SCOPE is not None:
            _WARNED_IN_SCOPE.add(message)
        print(f"token-usage: {message}", file=sys.stderr)
    if warnings is not None:
        warnings.append(message)


@contextlib.contextmanager
def deduped_warnings():
    """Print each distinct warning to stderr once for the duration of the block.

    For a command that deliberately scans one corpus several times — the
    dashboard's four groupings plus its partial-enrichment pass — where a
    single missing root is one problem however many passes trip over it.

    Scoped to the block rather than to the process: a warning that recurs
    legitimately, across two history calls in a long-lived MCP server or
    across live's refreshes, must still be reported each time it happens.
    Nesting reuses the open scope instead of restarting it, and the scope is
    released even when the body raises, so a failed command cannot leave the
    next one silenced."""
    global _WARNED_IN_SCOPE
    if _WARNED_IN_SCOPE is not None:
        yield
        return
    _WARNED_IN_SCOPE = set()
    try:
        yield
    finally:
        _WARNED_IN_SCOPE = None


def _merge_pricing_file(pricing, path, warnings):
    """Merge one JSON pricing file into `pricing`. Returns False if the file
    itself is unusable (malformed / not a dict); invalid entries are skipped."""
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (ValueError, OSError):
        warn(f"ignoring malformed pricing file {path}", warnings)
        return False
    if not isinstance(data, dict):
        warn(f"ignoring malformed pricing file {path}", warnings)
        return False
    for key, rates in data.items():
        if _valid_rates(rates):
            pricing[key] = rates
        else:
            warn(f"ignoring invalid rates for {key} in {path}", warnings)
    return True


def load_pricing(warnings=None):
    """Two-layer per-model-key merge: bundled data/pricing.json <- user overlay.

    Missing or malformed bundled table: warn once and start empty so models
    stay explicitly unpriced rather than falling back to an in-code copy. A
    malformed overlay (or a single invalid entry) is warned about and skipped.
    Never raises — the Stop hook calls this. Pass a list as `warnings` to
    collect the same messages (the MCP server does)."""
    pricing = {}
    bundled = bundled_pricing_path()
    if not bundled.exists():
        warn(f"bundled pricing table missing: {bundled}", warnings)
    else:
        _merge_pricing_file(pricing, bundled, warnings)
    overlay = user_pricing_path()
    if overlay.exists():
        _merge_pricing_file(pricing, overlay, warnings)
    return pricing


# Bedrock-style IDs prepend an optional region and "anthropic." (us.anthropic.claude-...).
PROVIDER_PREFIX_RE = re.compile(r"^(?:[a-z]{2,3}\.)?anthropic\.")


def rates_for(model, pricing):
    if not model:
        return None
    candidates = [model]
    if "/" in model:  # OpenRouter/LiteLLM-style "anthropic/claude-..."
        candidates.append(model.rsplit("/", 1)[1])
    candidates += [s for c in list(candidates)
                   if (s := PROVIDER_PREFIX_RE.sub("", c)) != c]
    best = None
    for cand in candidates:
        for key in pricing:
            # A key only matches at a segment boundary, so "claude-opus-4-10"
            # falls through to "claude-opus-4" instead of hitting "claude-opus-4-1".
            if not cand.startswith(key):
                continue
            if len(cand) > len(key) and cand[len(key)].isalnum():
                continue
            if best is None or len(key) > len(best):
                best = key
    return pricing.get(best) if best else None


def empty_usage():
    return {"input": 0, "output": 0, "cache_read": 0, "cache_5m": 0, "cache_1h": 0, "requests": 0}


def normalize_usage(usage):
    """Flatten an API usage dict to the bucket fields (without the request count)."""
    cc = usage.get("cache_creation") or {}
    five_m = cc.get("ephemeral_5m_input_tokens")
    one_h = cc.get("ephemeral_1h_input_tokens")
    if five_m is None and one_h is None:
        # Older transcripts: only the flat total exists; assume 5m TTL.
        five_m = usage.get("cache_creation_input_tokens") or 0
        one_h = 0
    return {
        "input": usage.get("input_tokens") or 0,
        "output": usage.get("output_tokens") or 0,
        "cache_read": usage.get("cache_read_input_tokens") or 0,
        "cache_5m": five_m or 0,
        "cache_1h": one_h or 0,
    }


def add_flat(bucket, flat):
    for k, v in flat.items():
        bucket[k] += v
    bucket["requests"] += 1


def max_flat(dest, flat):
    # Streamed duplicates of one request may carry partial snapshots; keep the maxima.
    for k, v in flat.items():
        dest[k] = max(dest[k], v)


def cost_usd(by_model, pricing):
    """Estimate USD cost across per-model usage buckets; None if no model is priceable."""
    total, priced = 0.0, False
    for model, bucket in by_model.items():
        rates = rates_for(model, pricing)
        if not rates:
            continue
        priced = True
        inp, out = rates["input"] / 1e6, rates["output"] / 1e6
        total += (
            bucket["input"] * inp
            + bucket["output"] * out
            + bucket["cache_read"] * cache_read_rate(rates) / 1e6
            + bucket["cache_5m"] * inp * CACHE_5M_MULT
            + bucket["cache_1h"] * inp * CACHE_1H_MULT
        )
    return total if priced else None


def cache_read_rate(rates):
    """$/MTok for cache hits: the entry's own rate if given, else 0.1x input."""
    return rates.get("cache_read", rates["input"] * CACHE_READ_MULT)


def cache_savings_usd(by_model, pricing):
    """USD saved by cache reads being billed at the cache-hit rate instead of full input."""
    total, priced = 0.0, False
    for model, bucket in by_model.items():
        rates = rates_for(model, pricing)
        if not rates:
            continue
        priced = True
        total += bucket["cache_read"] * (rates["input"] - cache_read_rate(rates)) / 1e6
    return total if priced else None


def billed_cost(by_model, pricing, charged=None):
    """cost_usd(), unless the runtime reported what was actually charged.

    `charged` maps model -> USD billed by the vendor (Cursor cloud agents carry
    `chargedCents` per call). When present it is the cost: a pricing-table
    estimate of the same tokens would disagree with the invoice."""
    if charged is not None:
        return sum(charged.get(m, 0.0) for m in by_model)
    return cost_usd(by_model, pricing)


def unpriced_models(by_model, pricing, charged=None):
    """Model IDs with recorded usage but no resolvable rates (costs understated)."""
    charged = charged or {}
    return sorted(m for m, b in by_model.items()
                  if m not in charged and rates_for(m, pricing) is None
                  and any(b[k] for k in ("input", "output", "cache_read", "cache_5m", "cache_1h")))


def unpriced_footnote(models):
    if not models:
        return None
    return (f"{len(models)} model(s) unpriced ({', '.join(models)}): "
            f"add rates to {user_pricing_path()}")


MEASUREMENT_NAMES = {"partial": "partial", "activity_only": "activity-only"}

# Least confident last: worst_measurement ranks on this order.
MEASUREMENT_CONFIDENCE = ("exact", "partial", "activity_only")


def worst_measurement(*levels):
    """The least confident of several measurements.

    A comparison is only as trustworthy as its weakest side, so a diff of an
    exact session against an unmeasured one is an unmeasured diff — not an
    exact one that happens to contain zeroes. An unrecognised level is ignored
    rather than guessed at."""
    worst = "exact"
    for level in levels:
        if level in MEASUREMENT_CONFIDENCE and (
                MEASUREMENT_CONFIDENCE.index(level)
                > MEASUREMENT_CONFIDENCE.index(worst)):
            worst = level
    return worst


def measurement_note(measurement, subject="this session"):
    """Disclosure line for a non-exact measurement, else None.

    A runtime that reports no token counts produces zero buckets and (for
    activity-only data) a suppressed cost column — typographically identical
    to a session that genuinely cost nothing. Markdown has to say which.
    `subject` names what was measured: a diff spans two sessions, and calling
    that "this session" would point the reader at the wrong thing."""
    if measurement == "partial":
        return ("Measurement: partial — this runtime reported only some token "
                f"buckets for {subject}, so totals and costs are lower bounds.")
    if measurement == "activity_only":
        return ("Measurement: activity-only — this runtime reported no token counts "
                f"for {subject}, so zero usage means unmeasured, not free.")
    return None


def measurement_scan_note(counts):
    """The same disclosure for a corpus scan, counting the sessions behind it."""
    parts = [f"{counts[key]} {name}" for key, name in MEASUREMENT_NAMES.items()
             if counts.get(key)]
    if not parts:
        return None
    return ("Measurement: " + " and ".join(parts) + " session(s) — zero or missing "
            "token buckets mean unmeasured usage, not free usage.")


def warnings_note(warnings):
    """The warnings behind a measurement disclosure, named rather than counted."""
    if not warnings:
        return None
    return f"{len(warnings)} warning(s): " + "; ".join(warnings)


def _dedupe_warnings_in_place(warnings):
    """Keep warning order stable while dropping repeats.

    Any surface that scans the same corpus more than once over one shared list
    — a live refresh, a dashboard's four groupings — collects the same warning
    once per pass, and a reader counting them sees that many problems."""
    seen = set()
    out = []
    for w in warnings:
        if w in seen:
            continue
        seen.add(w)
        out.append(w)
    warnings[:] = out


def _open_regular_fd(path, flags):
    """os.open() that never blocks on a FIFO or follows a final symlink, and
    refuses what it opened unless that is a regular file. The type is checked
    on the descriptor, so nothing can be swapped in after the check."""
    import stat
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_NOFOLLOW", 0), 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"not a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_regular_file(path, text):
    fd = _open_regular_fd(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    # os.fdopen takes the descriptor. If that handoff itself fails, close fd
    # here; otherwise the file object owns it and must be closed on every path.
    fh = None
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
        fh.write(text)
    finally:
        if fh is None:
            os.close(fd)
        else:
            fh.close()


def atomic_write_text(path, text):
    """Replace `path` with `text` in one step, leaving no temp file behind.

    The temp name carries the pid because concurrent writers — parallel
    SubagentStop hooks, two scans warming the same cache entry — must never
    interleave through one shared temp file. That name is predictable, so a
    FIFO squatting on it must fail the write rather than hang it."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        _write_regular_file(tmp, text)
        tmp.replace(path)
    except OSError:
        # The replace is what makes this atomic, so failing before it leaves
        # any prior content untouched — but also leaves a truncated temp file
        # beside it, in directories (the index, the ledger) written on every
        # run. Clear the debris and raise the real failure; a cleanup problem
        # must not mask the one the caller needs to see.
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def merge_by_model(dest, src):
    for model, bucket in src.items():
        d = dest.setdefault(model, empty_usage())
        for k in d:
            d[k] += bucket[k]


def sum_buckets(by_model):
    total = empty_usage()
    for bucket in by_model.values():
        for k in total:
            total[k] += bucket[k]
    return total


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def is_user_prompt(entry):
    """True if this entry starts a new human turn (not a tool result, meta, or sidechain)."""
    if entry.get("type") != "user" or entry.get("isSidechain") or entry.get("isMeta"):
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return False
        if not any(isinstance(b, dict) and b.get("type") == "text" for b in content):
            return False
    elif not isinstance(content, str):
        return False
    return True


class UnreadableTranscript(ValueError):
    """A .jsonl file that yielded no JSON at all (binary, or wholly
    undecodable). A ValueError so iter_summaries' existing skip-and-disclose
    branch catches it: such a file is a *skipped transcript*, never a
    zero-usage session the corpus scan then counts."""


_UNDECODABLE_WARNED = set()


def iter_jsonl(path):
    """Yield the JSON objects in a .jsonl transcript, one line at a time.

    Decoded per line rather than by the file object: a transcript with a few
    undecodable bytes must still yield its good lines (the affected line is
    replacement-decoded, then usually fails json.loads) rather than turning
    every reader — report, the hook, the corpus scan — into a
    UnicodeDecodeError traceback. Lines lost that way are counted and warned
    about once per file, because a silently vanished turn is a silently wrong
    number."""
    undecodable = 0
    with open(path, "rb") as fh:
        for raw in fh:
            try:
                line = raw.decode("utf-8").strip()
            except UnicodeDecodeError:
                undecodable += 1
                line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except (json.JSONDecodeError, RecursionError):
                continue
    # Once per file: summarize_transcript alone makes two passes, and a
    # long-lived MCP server re-reads the same transcript on every query.
    if undecodable and str(path) not in _UNDECODABLE_WARNED:
        _UNDECODABLE_WARNED.add(str(path))
        warn(f"{path}: {undecodable} line(s) had undecodable bytes")


def _has_entries(path):
    """True if at least one line of `path` parses as JSON. Stops at the first
    one, so the common case reads a single buffer."""
    gen = iter_jsonl(path)
    try:
        return next(gen, None) is not None
    finally:
        gen.close()      # abandoned early: no partial undecodable-line count


def _add_timed(by_model, buckets, key, model, flat):
    """Add one request to its model's bucket and to the time bucket it ran in."""
    add_flat(by_model.setdefault(model, empty_usage()), flat)
    add_flat(buckets.setdefault(key, {}).setdefault(model, empty_usage()), flat)


def sum_transcript(path, buckets=None, key=None):
    """Sum usage in one transcript file, deduped by requestId. Returns (by_model, first_ts).

    A `buckets` dict also collects the usage as {key(timestamp): by_model},
    each request under its first-seen timestamp (`key` defaults to _utc_minute)."""
    by_model, pending, first_ts = {}, {}, None  # pending: requestId -> (bucket, model, flat maxima)
    buckets, key = {} if buckets is None else buckets, key or _utc_minute
    for entry in iter_jsonl(path):
        ts = entry.get("timestamp")
        if first_ts is None and ts:
            first_ts = ts
        if entry.get("type") != "assistant":
            continue
        msg = entry.get("message") or {}
        usage = msg.get("usage")
        if not usage:
            continue
        flat = normalize_usage(usage)
        req = entry.get("requestId")
        if req and req in pending:
            max_flat(pending[req][2], flat)
            continue
        timed = (key(ts), msg.get("model") or "unknown", flat)
        if req:
            pending[req] = timed
        else:
            _add_timed(by_model, buckets, *timed)
    for timed in pending.values():
        _add_timed(by_model, buckets, *timed)
    return by_model, first_ts


def sum_by_day(path):
    """Per-local-day usage for one transcript file, deduped by requestId.

    Returns {local_day: by_model}. A request keeps its first-seen timestamp's
    day; requests with no timestamp fall into the file's first known day
    ('unknown' if the file has no timestamps at all)."""
    by_day, out = {}, {}
    _, first_ts = sum_transcript(path, by_day, lambda ts: _local_day(ts) if ts else None)
    fallback = _local_day(first_ts or _resolve_agent_ts(path))
    for day, models in by_day.items():
        merge_by_model(out.setdefault(day or fallback, {}), models)
    return out


def _resolve_agent_ts(path, ts=None, meta=None):
    """Resolve an agent's start timestamp if missing from its transcript.

    Checks meta dict/file and journal.jsonl in the agent's parent directory."""
    if ts:
        return ts
    path = Path(path)
    ts_keys = ("timestamp", "started_at", "start_ts", "created_at", "start_time", "time", "ts")
    if meta and isinstance(meta, dict):
        for k in ts_keys:
            v = meta.get(k)
            if v:
                if isinstance(v, (int, float)):
                    if v > 1e11:
                        v /= 1000.0
                    from datetime import datetime, timezone
                    return datetime.fromtimestamp(v, tz=timezone.utc).isoformat()
                return str(v)
    meta_path = path.parent / (path.stem + ".meta.json")
    if meta_path.is_file():
        try:
            m = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(m, dict):
                for k in ts_keys:
                    v = m.get(k)
                    if v:
                        if isinstance(v, (int, float)):
                            if v > 1e11:
                                v /= 1000.0
                            from datetime import datetime, timezone
                            return datetime.fromtimestamp(v, tz=timezone.utc).isoformat()
                        return str(v)
        except (ValueError, OSError, RecursionError):
            # Malformed, unreadable, or too-deep meta is optional.
            # Fall through to journal.jsonl.
            pass
    journal_path = path.parent / "journal.jsonl"
    if journal_path.is_file():
        for entry in iter_jsonl(journal_path):
            if isinstance(entry, dict):
                for k in ts_keys:
                    v = entry.get(k)
                    if v:
                        if isinstance(v, (int, float)):
                            if v > 1e11:
                                v /= 1000.0
                            from datetime import datetime, timezone
                            return datetime.fromtimestamp(v, tz=timezone.utc).isoformat()
                        return str(v)
    return None


def parse_session(transcript_path):
    transcript_path = Path(transcript_path)
    segments = []  # chronological: {label, start_ts, usage, models, prompt}

    def new_segment(label, ts, prompt=""):
        segments.append({
            "label": label, "start_ts": ts, "by_model": {}, "by_minute": {},
            "prompt": prompt.strip()[:120], "subagents": [],
        })

    pending = {}  # requestId -> (segment, minute, model, flat maxima); segment = first occurrence's
    seen_skill_uses = set()  # Skill tool_use ids already segmented (Cowork)
    for entry in iter_jsonl(transcript_path):
        if is_user_prompt(entry):
            text = text_of((entry.get("message") or {}).get("content"))
            m = COMMAND_RE.search(text)
            if m:
                # A command always starts a new segment...
                new_segment(m.group(1).strip(), entry.get("timestamp"))
            elif not segments:
                # ...but a plain prompt only starts the one pre-command segment;
                # otherwise the active segment keeps ownership (sticky attribution).
                new_segment(OTHER_LABEL, entry.get("timestamp"), text)
            elif segments[-1]["label"] == OTHER_LABEL and not segments[-1]["prompt"]:
                segments[-1]["prompt"] = text.strip()[:120]
            continue
        if entry.get("type") != "assistant":
            continue
        msg = entry.get("message") or {}
        # Cowork (Claude desktop app): skills are invoked mid-turn via the Skill
        # tool rather than a <command-name> user prompt. Give each skill its own
        # segment (sticky until the next command/skill), deduped by tool-use id
        # so streamed duplicates don't reopen it. Runs before the requestId dedup
        # below because a streamed duplicate may carry the same tool_use block.
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if (isinstance(block, dict) and block.get("type") == "tool_use"
                        and block.get("name") == "Skill"):
                    skill = (block.get("input") or {}).get("skill")
                    use_id = block.get("id") or f"{entry.get('requestId')}:{skill}"
                    if skill and use_id not in seen_skill_uses:
                        seen_skill_uses.add(use_id)
                        new_segment("/" + str(skill), entry.get("timestamp"))
        usage = msg.get("usage")
        if not usage:
            continue
        flat = normalize_usage(usage)
        req = entry.get("requestId")
        if req and req in pending:
            max_flat(pending[req][3], flat)
            continue
        if not segments:
            new_segment(OTHER_LABEL, entry.get("timestamp"))
        seg = segments[-1]
        timed = (_utc_minute(entry.get("timestamp")), msg.get("model") or "unknown", flat)
        if req:
            pending[req] = (seg, *timed)
        else:
            _add_timed(seg["by_model"], seg["by_minute"], *timed)
    for seg, *timed in pending.values():
        _add_timed(seg["by_model"], seg["by_minute"], *timed)

    # Roll up subagent transcripts into the segment active when each agent started.
    subagents_dir = transcript_path.parent / transcript_path.stem / "subagents"
    if subagents_dir.is_dir():
        starts = [(s["start_ts"], i) for i, s in enumerate(segments) if s["start_ts"]]
        starts.sort()
        for agent_file in sorted(subagents_dir.rglob("agent-*.jsonl")):
            a_by_minute = {}
            a_by_model, a_ts = sum_transcript(agent_file, a_by_minute)
            if not a_by_model:
                continue
            meta = {}
            meta_path = agent_file.parent / (agent_file.stem + ".meta.json")
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8",
                                                          errors="replace"))
                except (ValueError, OSError, RecursionError):   # ValueError: malformed JSON
                    pass
            a_ts = _resolve_agent_ts(agent_file, a_ts, meta)
            idx = None
            if a_ts:
                for ts, i in starts:
                    if ts <= a_ts:
                        idx = i
            if idx is None:
                idx = len(segments) - 1 if segments else None
            if idx is None:
                new_segment(OTHER_LABEL, a_ts)
                idx = 0
            seg = segments[idx]
            merge_by_model(seg["by_model"], a_by_model)
            for minute, models in a_by_minute.items():
                minute = minute or _utc_minute(a_ts)
                merge_by_model(seg["by_minute"].setdefault(minute, {}), models)
            seg["subagents"].append({
                "type": (meta.get("agentType") or "agent"),
                "description": meta.get("description", ""),
                "output_tokens": sum_buckets(a_by_model)["output"],
                "by_model": a_by_model,
            })
    return segments


def agents_by_type(subagents, pricing):
    """Group subagent entries by agent type with summed usage and cost."""
    groups = {}
    for a in subagents:
        g = groups.setdefault(a["type"], {"count": 0, "by_model": {}})
        g["count"] += 1
        merge_by_model(g["by_model"], a.get("by_model") or {})
    out = [{"type": t, "count": g["count"],
            "usage": sum_buckets(g["by_model"]),
            "cost_usd": cost_usd(g["by_model"], pricing)}
           for t, g in groups.items()]
    return sorted(out, key=lambda g: -(g["cost_usd"] or g["usage"]["output"] / 1e6))


def models_breakdown(by_model, pricing, charged=None):
    """Per-model rows (subsets of the containing total) with summed usage and cost."""
    out = [{"model": m, "usage": dict(bucket),
            "cost_usd": billed_cost({m: bucket}, pricing, charged)}
           for m, bucket in by_model.items()]
    return sorted(out, key=lambda r: -(r["cost_usd"] or r["usage"]["output"] / 1e6))


def merge_charged(dest, src):
    """Sum vendor-charged USD per model; None (unknown) is contagious."""
    if dest is None or src is None:
        return None
    for model, usd in src.items():
        dest[model] = dest.get(model, 0.0) + usd
    return dest


def aggregate(segments, pricing):
    by_label, total_by_model = {}, {}
    # Charged USD only stands in for the estimate when every segment has it.
    total_charged = {} if segments and all(
        "charged_by_model" in s for s in segments) else None
    for seg in segments:
        agg = by_label.setdefault(seg["label"], {
            "by_model": {}, "invocations": 0, "subagents": 0, "_charged": {},
        })
        agg["invocations"] += 1
        agg["subagents"] += len(seg["subagents"])
        merge_by_model(agg["by_model"], seg["by_model"])
        merge_by_model(total_by_model, seg["by_model"])
        agg["_charged"] = merge_charged(agg["_charged"], seg.get("charged_by_model"))
        total_charged = merge_charged(total_charged, seg.get("charged_by_model"))
        agg.setdefault("_subagents", []).extend(seg["subagents"])
    for agg in by_label.values():
        charged = agg.pop("_charged")
        agg["usage"] = sum_buckets(agg["by_model"])
        agg["cost_usd"] = billed_cost(agg["by_model"], pricing, charged)
        agg["agents"] = agents_by_type(agg.pop("_subagents", []), pricing)
        agg["models"] = models_breakdown(agg["by_model"], pricing, charged)
        if charged is not None:
            agg["charged_by_model"] = charged
    total = {
        "usage": sum_buckets(total_by_model),
        "cost_usd": billed_cost(total_by_model, pricing, total_charged),
        "cache_savings_usd": cache_savings_usd(total_by_model, pricing),
        "models": sorted(total_by_model),
        "by_model": total_by_model,
        "unpriced_models": unpriced_models(total_by_model, pricing, total_charged),
    }
    if total_charged is not None:
        total["charged_by_model"] = total_charged
    return {
        "by_label": by_label,
        "total": total,
        "segments": [
            {**{k: s[k] for k in ("label", "start_ts", "prompt")},
             "subagents": [{k: v for k, v in a.items() if k != "by_model"}
                           for a in s["subagents"]],
             "agents": agents_by_type(s["subagents"], pricing),
             "usage": sum_buckets(s["by_model"]),
             "cost_usd": billed_cost(s["by_model"], pricing, s.get("charged_by_model"))}
            for s in segments
        ],
    }


def fmt_tokens(n):
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def fmt_cost(c):
    return f"${c:.2f}" if c is not None else "—"


def fmt_cost_delta(c):
    if c is None:
        return "—"
    return f"{'-' if c < 0 else '+'}${abs(c):.2f}"


def session_display(path_str):
    """How a report names the session it measured.

    "<project>/<file>" for a transcript path, and the label itself for an
    adapter-supplied name — Path("composer:abc") has no parent, which used to
    render as the nonsense "/composer:abc"."""
    path = Path(path_str)
    return f"{path.parent.name}/{path.name}" if path.parent.name else str(path_str)


def sub_row(label, u, cost):
    """One ↳ breakdown row (a subset of its parent row) for the report table."""
    return (f"| ↳ {label} | | {fmt_tokens(u['output'])} | {fmt_tokens(u['input'])} "
            f"| {fmt_tokens(u['cache_read'])} | {fmt_tokens(u['cache_5m'] + u['cache_1h'])} "
            f"| {fmt_cost(cost)} |")


def render_report(data, show_agents=False, show_models=False):
    lines = [
        "| Activity | Calls | Output | Input | Cache read | Cache write | Est. cost |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    rows = sorted(data["by_label"].items(),
                  key=lambda kv: -(kv[1]["cost_usd"] or kv[1]["usage"]["output"] / 1e6))
    for label, agg in rows:
        u = agg["usage"]
        if u["requests"] == 0:
            continue
        name = label if label == OTHER_LABEL else f"`{label}`"
        if agg["subagents"]:
            name += f" (+{agg['subagents']} agents)"
        lines.append(
            f"| {name} | {agg['invocations']} | {fmt_tokens(u['output'])} | {fmt_tokens(u['input'])} "
            f"| {fmt_tokens(u['cache_read'])} | {fmt_tokens(u['cache_5m'] + u['cache_1h'])} "
            f"| {fmt_cost(agg['cost_usd'])} |"
        )
        if show_models and agg.get("models"):
            lines += [sub_row(m["model"], m["usage"], m["cost_usd"])
                      for m in agg["models"]]
        if show_agents and agg.get("agents"):
            lines += [sub_row(f"{g['type']} ×{g['count']}", g["usage"], g["cost_usd"])
                      for g in agg["agents"]]
    t = data["total"]
    u = t["usage"]
    lines.append(
        f"| **Total** | | **{fmt_tokens(u['output'])}** | **{fmt_tokens(u['input'])}** "
        f"| **{fmt_tokens(u['cache_read'])}** | **{fmt_tokens(u['cache_5m'] + u['cache_1h'])}** "
        f"| **{fmt_cost(t['cost_usd'])}** |"
    )
    models = ", ".join(sorted(t["models"]))
    lines.append("")
    transcript_path = data.get("transcript_path")
    if transcript_path:
        # Resolution can fall back to a transcript in a project other than
        # the caller's (see find_latest_transcript) — always name which one
        # was actually measured, rather than leaving that silent.
        lines.append(f"Session: `{session_display(transcript_path)}`")
    note = measurement_note(data.get("measurement"))
    if note:
        lines.append(note)
        named = warnings_note(data.get("warnings"))
        if named:
            lines.append(named)
    savings = t.get("cache_savings_usd")
    if savings is not None and savings >= 0.01:
        lines.append(f"Prompt caching saved ~{fmt_cost(savings)} vs. full input rates.")
    note = unpriced_footnote(t.get("unpriced_models") or [])
    if note:
        lines.append(note)
    lines.append(f"Models: {models}. Cost is an API-price estimate (cache-aware); "
                 "subscription plans are not billed per token.")
    return "\n".join(lines)


def diff_data(old_path, new_path, pricing):
    """Compare two transcripts label-by-label. Rows ordered by |Δ cost| desc."""
    a = aggregate(parse_session(old_path), pricing)
    b = aggregate(parse_session(new_path), pricing)
    rows = []
    for label in sorted(set(a["by_label"]) | set(b["by_label"])):
        ra, rb = a["by_label"].get(label), b["by_label"].get(label)
        ca = ra["cost_usd"] if ra else None
        cb = rb["cost_usd"] if rb else None
        oa = ra["usage"]["output"] if ra else 0
        ob = rb["usage"]["output"] if rb else 0
        # Absent on a side genuinely means $0 spent there; present-but-unpriceable
        # means unknown — a delta against unknown is itself unknown.
        unpriceable = (ra is not None and ca is None) or (rb is not None and cb is None)
        delta_cost = None if unpriceable else (cb if rb else 0.0) - (ca if ra else 0.0)
        rows.append({"label": label, "a_cost": ca, "b_cost": cb,
                     "a_output": oa, "b_output": ob,
                     "delta_cost": delta_cost,
                     "delta_output": ob - oa})
    rows.sort(key=lambda r: (-abs(r["delta_cost"] or 0.0), r["label"]))
    return {"a_total": a["total"], "b_total": b["total"], "rows": rows}


def render_diff(d):
    lines = ["| Activity | A cost | B cost | Δ cost | Δ output |",
             "|---|---:|---:|---:|---:|"]
    for r in d["rows"]:
        name = r["label"] if r["label"] == OTHER_LABEL else f"`{r['label']}`"
        sign = "+" if r["delta_output"] >= 0 else "-"
        lines.append(f"| {name} | {fmt_cost(r['a_cost'])} | {fmt_cost(r['b_cost'])} "
                     f"| {fmt_cost_delta(r['delta_cost'])} | {sign}{fmt_tokens(abs(r['delta_output']))} |")
    ta, tb = d["a_total"], d["b_total"]
    dt = None
    if ta["cost_usd"] is not None and tb["cost_usd"] is not None:
        dt = tb["cost_usd"] - ta["cost_usd"]
    do = tb["usage"]["output"] - ta["usage"]["output"]
    sign = "+" if do >= 0 else "-"
    lines.append(f"| **Total** | **{fmt_cost(ta['cost_usd'])}** | **{fmt_cost(tb['cost_usd'])}** "
                 f"| **{fmt_cost_delta(dt)}** | **{sign}{fmt_tokens(abs(do))}** |")
    # Reported for the worst of the two sides (see worst_measurement): a Δ
    # against an unmeasured session is not a Δ of $0, and the table alone
    # cannot say so. Claude diffs carry no measurement and print nothing.
    note = measurement_note(d.get("measurement"),
                            subject="at least one side of this comparison")
    if note:
        lines += ["", note]
        named = warnings_note(d.get("warnings"))
        if named:
            lines.append(named)
    return "\n".join(lines)


INDEX_VERSION = 5


def projects_dir():
    return Path(os.environ.get("TOKEN_USAGE_PROJECTS_DIR",
                               Path.home() / ".claude" / "projects"))


def check_projects_root(warnings=None):
    """The projects root as a string when it is not a directory this process
    can list — missing, a regular file, a stale mount, or a directory without
    read+execute permission — else None.

    Path.glob() yields nothing rather than raising for every one of those (it
    swallows the PermissionError too), so a mistyped TOKEN_USAGE_PROJECTS_DIR,
    an MCP server started with a different HOME, an unmounted sandbox or a
    chmod 000 directory made the whole corpus scan report a clean, successful,
    empty result. "There is nothing here to read" is not the same answer as
    "you spent nothing"."""
    root = projects_dir()
    if root.is_dir() and os.access(root, os.R_OK | os.X_OK):
        return None
    warn(f"no readable Claude Code projects directory at {root}", warnings)
    return str(root)


def ledger_dir():
    """Root of the session ledger, summary index and Cursor hook ledgers.

    Read on every call rather than bound at import: the Cursor hook ledger is
    also a session *corpus*, so a process (or a test) that changes
    TOKEN_USAGE_LEDGER_DIR must not keep scanning the previous root."""
    return Path(os.environ.get("TOKEN_USAGE_LEDGER_DIR",
                               Path.home() / ".cache" / "token-usage"))


def index_dir():
    return ledger_dir() / "index"


def pricing_fingerprint(pricing):
    """Stable hash of a pricing table; cached summaries bake costs in, so a rate
    change (bundled update or user overlay edit) must invalidate them."""
    import hashlib
    return hashlib.sha1(json.dumps(pricing, sort_keys=True).encode()).hexdigest()


def _cost_by_minute(segments, pricing, first_ts):
    """{utc_minute: {label: cost_usd}} — when each activity spent its money.

    A segment without per-request times (non-Claude runtimes) counts at its own
    start, and an untimed request at the session's; with neither it is left out."""
    out = {}
    for seg in segments:
        timed = seg.get("by_minute") or {_utc_minute(seg.get("start_ts")): seg["by_model"]}
        for minute, models in timed.items():
            minute = minute or _utc_minute(first_ts)
            if minute:
                costs = out.setdefault(minute, {})
                costs[seg["label"]] = costs.get(seg["label"], 0.0) + (
                    billed_cost(models, pricing, seg.get("charged_by_model")) or 0.0)
    return out


def summarize_transcript(path, pricing, st=None):
    # Stat BEFORE parsing: if the transcript is appended mid-parse, the recorded
    # mtime is then stale and the next run re-parses — never a silently stale cache.
    st = st or path.stat()
    # A non-empty file that parses to nothing (binary, or wholly undecodable)
    # would otherwise become a summary with no usage — which every corpus scan
    # then COUNTS as a real, free session.
    if st.st_size and not _has_entries(path):
        raise UnreadableTranscript("no JSON lines")
    segs = parse_session(path)
    data = aggregate(segs, pricing)
    first_ts = _session_timestamp(next((s["start_ts"] for s in segs if s["start_ts"]), None))
    day_models = sum_by_day(path)
    subagents_dir = path.parent / path.stem / "subagents"
    if subagents_dir.is_dir():
        for agent_file in sorted(subagents_dir.rglob("agent-*.jsonl")):
            for day, models in sum_by_day(agent_file).items():
                merge_by_model(day_models.setdefault(day, {}), models)
    return {
        "version": INDEX_VERSION, "path": str(path),
        "mtime_ns": st.st_mtime_ns, "size": st.st_size,
        "pricing": pricing_fingerprint(pricing),
        "project": path.parent.name,
        "first_ts": first_ts,
        # "unpriced": this label used at least one model with no rates, so
        # its cost_usd covers only part of its usage (v4 of the index; a
        # per-session cost is not enough to spot mixing inside one label).
        "by_label": {label: {"usage": agg["usage"], "cost_usd": agg["cost_usd"],
                             "invocations": agg["invocations"],
                             "unpriced": bool(unpriced_models(
                                 agg["by_model"], pricing, agg.get("charged_by_model")))}
                     for label, agg in data["by_label"].items()},
        "by_model": data["total"]["by_model"],
        **({"charged_by_model": data["total"]["charged_by_model"]}
           if "charged_by_model" in data["total"] else {}),
        "total": {"usage": data["total"]["usage"],
                  "cost_usd": data["total"]["cost_usd"]},
        "by_day": {day: {"usage": sum_buckets(models),
                         "cost_usd": cost_usd(models, pricing)}
                   for day, models in day_models.items()},
        "by_minute": _cost_by_minute(segs, pricing, first_ts),
    }


_CACHE_WRITE_WARNED = False


def cached_summary(path, pricing, warnings=None):
    import hashlib
    global _CACHE_WRITE_WARNED
    cache_file = index_dir() / (hashlib.sha1(str(path).encode()).hexdigest() + ".json")
    st = path.stat()
    if cache_file.exists():
        try:
            c = json.loads(cache_file.read_text(encoding="utf-8", errors="replace"))
            # Valid JSON that isn't an object would blow up on .get() — a
            # corrupt entry must re-parse, never crash the whole scan.
            if (isinstance(c, dict) and c.get("version") == INDEX_VERSION
                    and c.get("mtime_ns") == st.st_mtime_ns and c.get("size") == st.st_size
                    and c.get("pricing") == pricing_fingerprint(pricing)):
                return c, True
        except (ValueError, OSError):
            pass
    s = summarize_transcript(path, pricing, st)
    # An unwritable cache directory costs speed, not correctness: warn once
    # per process and hand back the freshly parsed summary anyway.
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(cache_file, json.dumps(s))
    except OSError as e:
        # Once per process on stderr, but every caller's `warnings` list gets
        # it: an MCP caller never sees stderr, and a long-lived server would
        # otherwise re-parse the whole corpus on every query in silence.
        message = f"cannot write summary cache {index_dir()}: {e}"
        if not _CACHE_WRITE_WARNED:
            _CACHE_WRITE_WARNED = True
            warn(message)
        if warnings is not None and message not in warnings:
            warnings.append(message)
    return s, False


# 100 years. timedelta(days=999999999999) raises OverflowError and
# datetime.now() - timedelta(days=3652058) leaves the date range, so an
# uncapped Nd turned a typo into a traceback (and, through MCP, into an
# isError reading "Python int too large to convert to C int").
MAX_SINCE_DAYS = 36500


def _since_days(arg):
    """Day count of a relative 'Nd' --since value, or None if not that form —
    including a count past MAX_SINCE_DAYS, which since_cutoff then rejects
    with the ordinary 'invalid --since value' message."""
    m = re.fullmatch(r"(\d+)d", arg or "")
    if not m:
        return None
    days = int(m.group(1))
    return days if days <= MAX_SINCE_DAYS else None


def since_cutoff(arg, flag="--since"):
    """'7d' -> ISO instant 7 days ago; ISO dates pass through; junk errors out.

    `flag` names the offending input in the error: callers that aren't the CLI
    (the MCP server) must not tell their users about a "--since" flag they
    never typed."""
    if not arg:
        return None
    days = _since_days(arg)
    if days is not None:
        from datetime import datetime, timedelta, timezone
        return (datetime.now(timezone.utc)
                - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ].*)?", arg) and _is_calendar_date(arg):
        return arg
    # Anything else would string-compare against ISO timestamps and silently
    # filter out every session — reject loudly instead.
    sys.exit(f"token-usage: invalid {flag} value {arg!r} — use Nd (e.g. 7d) or YYYY-MM-DD")


def _is_calendar_date(arg):
    """True when `arg` is a real instant, not just the right shape.

    The shape check alone let 31 September through, and window_halves' call to
    datetime.fromisoformat then turned an insights window into a ValueError
    traceback while `history` took the same value and silently matched
    nothing."""
    from datetime import datetime
    try:
        datetime.strptime(arg[:10], "%Y-%m-%d")  # noqa: DTZ007 — a date, not an instant
        if len(arg) > 10:
            datetime.fromisoformat(arg.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _local_day(ts):
    """ISO day of a session's first timestamp in LOCAL time ('unknown' if absent/unparseable)."""
    if not ts:
        return "unknown"
    from datetime import datetime
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return ts[:10]


def _utc(iso):
    """An ISO instant as an aware UTC datetime; one without an offset is UTC."""
    from datetime import datetime, timezone
    d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _utc_minute(ts):
    """'YYYY-MM-DDTHH:MM' in UTC, or None when `ts` is not an ISO instant."""
    try:
        return _utc(ts).strftime("%Y-%m-%dT%H:%M")
    except (AttributeError, ValueError, OverflowError):
        return None


def _session_timestamp(ts):
    """An ISO timestamp, or None when the value cannot be ordered as one.

    The opening user turn is stored as first_ts. A number or a boolean there
    is not a start time: comparing it with an ISO cutoff raises TypeError
    outside the per-file handler and aborts the corpus scan.
    """
    if isinstance(ts, str) and ts:
        return ts
    return None


def _before_cutoff(ts, cutoff):
    """True when a session starts before an ISO cutoff, or has no ISO start."""
    start = _session_timestamp(ts)
    if start is None:
        return True
    return start < cutoff


def iter_summaries(pricing, cutoff=None, project=None, exclude=None, progress=False,
                   skipped=None, warnings=None):
    """Yield cached_summary() results for every transcript under projects_dir(),
    applying the filters shared by every caller that scans the whole corpus:
    an optional `cutoff` (skip sessions starting before it), an optional
    `exclude` path (skip that one transcript — the session being analysed),
    and an optional `project` substring filter (`project in s["project"]`).

    compute_baseline needs *exact* project equality instead, so it deliberately
    does not pass `project` here and filters the yielded summaries itself —
    don't fold that exact-match rule into this generator.

    `progress` prints run_history's stderr counter for freshly-parsed (not
    cache-hit) transcripts; other callers leave it off.

    A transcript that cannot be read or parsed is skipped with a stderr
    warning and its path appended to `skipped` when a list is given — an
    empty table is otherwise indistinguishable from "you spent nothing".
    `warnings` travels to cached_summary so an unwritable cache dir reaches
    MCP callers too; callers disclose a missing projects root themselves (see
    check_projects_root), since it belongs in the result, not just the log.
    """
    parsed = 0
    for f in sorted(projects_dir().glob("*/*.jsonl")):
        try:
            s, hit = cached_summary(f, pricing, warnings)
        except (OSError, ValueError, AttributeError, RecursionError) as e:
            # OSError: unreadable/a directory. ValueError: UnreadableTranscript
            # (a transcript that parsed to nothing) and a corrupt cache entry's
            # own json.loads. AttributeError: a cache entry of the wrong shape.
            warn(f"skipping unreadable transcript {f}: {e}")
            if skipped is not None:
                skipped.append(str(f))
            continue
        if progress and not hit:
            parsed += 1
            if parsed % 25 == 0:
                print(f"token-usage: parsed {parsed} transcripts…", file=sys.stderr)
        if exclude and s["path"] == exclude:
            continue
        if cutoff and _before_cutoff(s["first_ts"], cutoff):
            continue
        if project and project not in s["project"]:
            continue
        yield s


def run_history(by="project", since=None, project=None, warnings=None, runtime="claude",
                corpus_project_dir=None, corpus_resolution=None):
    data, measurements, runtime_name = _run_history_core(
        by=by, since=since, project=project, warnings=warnings, runtime=runtime,
        corpus_project_dir=corpus_project_dir, corpus_resolution=corpus_resolution)
    out = dict(data)
    if runtime_name != "claude":
        out["runtime"] = runtime_name
        out["measurements"] = measurements
    return out


def _run_history_core(by="project", since=None, project=None, warnings=None, runtime="claude",
                      corpus_project_dir=None, corpus_resolution=None):
    """Scan indexed history; always returns per-session measurement tallies."""
    pricing = load_pricing(warnings)
    cutoff = since_cutoff(since)
    if corpus_resolution is not None:
        adapter, runtime_name = corpus_resolution
    else:
        adapter, runtime_name = resolve_runtime_corpus(
            runtime, project_dir=corpus_project_dir, warnings=warnings)
    skipped = []
    if adapter.name == "claude":
        missing_root = check_projects_root(warnings)
        summary_iter = iter_summaries(pricing, cutoff=cutoff, project=project,
                                      progress=True, skipped=skipped, warnings=warnings)
    else:
        missing_root = check_adapter_root(adapter, warnings)
        summary_iter = iter_adapter_summaries(adapter, pricing, cutoff=cutoff,
                                              project=project, progress=True,
                                              skipped=skipped, warnings=warnings,
                                              project_dir=corpus_project_dir)
    rows = {}
    unpriced = set()
    measurements = {}

    def add_row(key, usage_dict, cost, calls):
        r = rows.setdefault(key, {"key": key, "usage": empty_usage(),
                                  "cost_usd": None, "calls": 0})
        for k in r["usage"]:
            r["usage"][k] += usage_dict.get(k, 0)
        if cost is not None:
            r["cost_usd"] = (r["cost_usd"] or 0.0) + cost
        r["calls"] += calls

    for s in summary_iter:
        unpriced.update(unpriced_models(s.get("by_model", {}), pricing,
                                        s.get("charged_by_model")))
        _count_measurement(measurements, s)
        if by == "project":
            add_row(s["project"], s["total"]["usage"], s["total"]["cost_usd"], 1)
        elif by == "day":
            # Sessions split across the local-time days they actually touched;
            # the calls column counts sessions touching that day.
            for day, b in s.get("by_day", {}).items():
                add_row(day, b["usage"], b["cost_usd"], 1)
        elif by == "model":
            for model, bucket in s.get("by_model", {}).items():
                add_row(model, bucket,
                        billed_cost({model: bucket}, pricing, s.get("charged_by_model")),
                        bucket.get("requests", 0))
        else:  # command
            for label, agg in s["by_label"].items():
                add_row(label, agg["usage"], agg["cost_usd"], agg["invocations"])

    ordered = sorted(rows.values(), key=lambda r: (-(r["cost_usd"] or 0), r["key"]))
    data = {"by": by, "since": since, "project": project, "rows": ordered,
            "unpriced_models": sorted(unpriced), "skipped_transcripts": skipped,
            "projects_dir_missing": missing_root}
    return data, measurements, runtime_name


def history_scan_measurement(counts):
    """Worst measurement level for a corpus scan tally (dashboard + export).

    An empty tally means no session reported a level of its own, which is the
    Claude corpus (exact by construction) and also a scan that matched nothing
    at all. Both come out "exact", and neither is a claim about spend: the
    reader is told the scan was empty by the empty-state banner and the
    missing-root footnote, and a consumer tells the two apart by the tally
    itself, which export ships as `measurement_counts`."""
    if counts:
        return worst_measurement(*counts.keys())
    return "exact"


def history_export_data(by="project", since=None, project=None, warnings=None, runtime="claude",
                        corpus_project_dir=None):
    """History rows for export plus scan measurement tallies for any runtime."""
    warnings = warnings if warnings is not None else []
    data, measurement_counts, runtime_name = _run_history_core(
        by=by, since=since, project=project, warnings=warnings, runtime=runtime,
        corpus_project_dir=corpus_project_dir)
    data = dict(data)
    data["runtime"] = runtime_name
    data["warnings"] = warnings
    return data, measurement_counts


def _count_measurement(counts, summary):
    """Tally one scanned session's measurement level for the scan disclosure."""
    level = summary.get("measurement")
    if level:
        counts[level] = counts.get(level, 0) + 1


def burn_rate_line(total_cost, since):
    """Projection footer for a relative --since window; None when not applicable."""
    if total_cost is None:
        return None
    days = _since_days(since)
    if not days:
        return None
    per_day = total_cost / days
    return (f"Burn rate: ~${per_day:.2f}/day over the last {days}d "
            f"(≈ ${per_day * 7:.2f}/week at this pace).")


def render_history_csv(data):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    calls_col = "requests" if data["by"] == "model" else "calls"
    w.writerow([data["by"], calls_col, "output", "input",
                "cache_read", "cache_5m", "cache_1h", "cost_usd"])
    for r in data["rows"]:
        u = r["usage"]
        w.writerow([r["key"], r["calls"], u["output"], u["input"],
                    u["cache_read"], u["cache_5m"], u["cache_1h"],
                    "" if r["cost_usd"] is None else f"{r['cost_usd']:.4f}"])
    return buf.getvalue()


def scan_footnotes(data, unpriced=True):
    """Every footnote a corpus-scan result carries, in report order and already
    filtered to the ones that apply: unpriced models, transcripts the scan
    could not read, and a projects root it could not read at all (see
    check_projects_root — "nothing here to read" is not "you spent nothing").

    `unpriced=False` for renders with no cost figures to qualify — insights,
    and a top-consumers table with no rows.

    The wording follows the runtime that was scanned: a Cursor root is not a
    Claude Code projects directory, and calling it one sends the reader to
    fix the wrong thing."""
    models = data.get("unpriced_models") or []
    skipped = data.get("skipped_transcripts") or []
    root = data.get("projects_dir_missing")
    cursor = (data.get("runtime") or "claude") == "cursor"
    notes = []
    if unpriced and models:
        notes.append(unpriced_footnote(models))
    if skipped:
        kind = "Cursor session" if cursor else "transcript"
        notes.append(f"{len(skipped)} {kind}(s) skipped (unreadable): {', '.join(skipped)}")
    if root:
        where = ("readable Cursor session data (Desktop SQLite or hook ledger) at"
                 if cursor else f"readable {data['runtime'].title()} sessions at" if data.get("runtime") in ("codex", "gemini", "copilot")
                 else "readable Claude Code projects directory at")
        notes.append(f"No {where} {root} — nothing was scanned.")
    measured = (measurement_scan_note(data.get("measurements") or {})
                or measurement_note(data.get("measurement")))
    if measured:
        notes.append(measured)
        named = warnings_note(data.get("warnings"))
        if named:
            notes.append(named)
    return notes


def _usage_cells(u, cost, partial=False):
    """The output/input/cache-read/cache-write/cost cells shared by every
    history and top-consumers row (leading pipe included).

    `partial` marks a cost that is only a priced subtotal (some of the row's
    usage ran on an unpriced model) with a trailing `*`, so the reader can see
    which figure the footnote is about — an understated number is otherwise
    typographically identical to an honest one, and the rows are ranked on it.
    A row with no cost at all already shows "—" and is never marked."""
    return (f"| {fmt_tokens(u['output'])} | {fmt_tokens(u['input'])} "
            f"| {fmt_tokens(u['cache_read'])} | {fmt_tokens(u['cache_5m'] + u['cache_1h'])} "
            f"| {fmt_cost(cost)}{'*' if partial and cost is not None else ''} |")


def partial_footnote(rows, kind):
    """Footnote for rows whose cost cell is a priced subtotal, or None.

    Counts only the MARKED cells: a row with no cost at all already shows "—",
    so counting it overstates how many of the numbers on screen mislead."""
    n = sum(1 for r in rows if r.get("partial") and r.get("cost_usd") is not None)
    if not n:
        return None
    return (f"{n} {kind}(s) partially priced (marked *): "
            "some of their usage ran on unpriced models.")


def render_history(data):
    head = {"project": "Project", "day": "Day",
            "command": "Command", "model": "Model"}[data["by"]]
    # Per-model counts are API requests, not sessions/invocations.
    calls_head = "Requests" if data["by"] == "model" else "Calls"
    lines = [f"| {head} | {calls_head} | Output | Input | Cache read | Cache write | Est. cost |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    total = empty_usage()
    total_cost, calls = None, 0
    for r in data["rows"]:
        u = r["usage"]
        lines.append(f"| {r['key']} | {r['calls']} " + _usage_cells(u, r["cost_usd"]))
        for k in total:
            total[k] += u[k]
        if r["cost_usd"] is not None:
            total_cost = (total_cost or 0.0) + r["cost_usd"]
        calls += r["calls"]
    lines.append(f"| **Total** | **{calls}** | **{fmt_tokens(total['output'])}** | **{fmt_tokens(total['input'])}** "
                 f"| **{fmt_tokens(total['cache_read'])}** | **{fmt_tokens(total['cache_5m'] + total['cache_1h'])}** "
                 f"| **{fmt_cost(total_cost)}** |")
    burn = burn_rate_line(total_cost, data.get("since"))
    if burn:
        lines += ["", burn]
    for note in scan_footnotes(data):
        lines += ["", note]
    return "\n".join(lines)


def _history_scan_kwargs(since, project, warnings, runtime, project_dir):
    return {
        "since": since,
        "project": project,
        "warnings": warnings,
        "runtime": runtime,
        "corpus_project_dir": project_dir,
    }


def _sum_history_rows(rows):
    total = empty_usage()
    total_cost, sessions = None, 0
    for r in rows:
        u = r["usage"]
        for k in total:
            total[k] += u[k]
        if r["cost_usd"] is not None:
            total_cost = (total_cost or 0.0) + r["cost_usd"]
        sessions += r["calls"]
    return total, total_cost, sessions


def dashboard_data(runtime="claude", since=None, project=None, project_dir=None,
                   warnings=None):
    """Aggregate indexed history for the static HTML dashboard."""
    warnings = warnings if warnings is not None else []
    scan = _history_scan_kwargs(since, project, warnings, runtime, project_dir)
    # Five passes over one corpus. Without a scope around them a single missing
    # root reaches the terminal five times, which reads as five problems — the
    # same repetition the page itself is deduplicated to avoid.
    with deduped_warnings():
        by_project, scan_measurements, runtime_name = _run_history_core(
            by="project", **scan)
        by_day, _, _ = _run_history_core(by="day", **scan)
        by_command, _, _ = _run_history_core(by="command", **scan)
        by_model, _, _ = _run_history_core(by="model", **scan)
        out = _dashboard_payload(
            since, project, by_project, by_day, by_command, by_model,
            scan_measurements, runtime_name, warnings)
        _enrich_dashboard_partials(out, scan, warnings)
    _dedupe_warnings_in_place(warnings)
    return out


def _dashboard_payload(since, project, by_project, by_day, by_command, by_model,
                       scan_measurements, runtime_name, warnings):
    usage_total, cost_total, sessions = _sum_history_rows(by_project["rows"])
    measurement = history_scan_measurement(scan_measurements)
    out = {
        "since": since,
        "project": project,
        "summary": {
            "usage": usage_total,
            "cost_usd": cost_total,
            "sessions": sessions,
            "measurement": measurement,
        },
        "by_day": sorted(by_day["rows"], key=lambda r: r["key"]),
        "top_projects": by_project["rows"][:10],
        "top_commands": by_command["rows"][:10],
        "top_models": by_model["rows"][:10],
        "unpriced_models": by_project.get("unpriced_models"),
        "skipped_transcripts": by_project.get("skipped_transcripts"),
        "projects_dir_missing": by_project.get("projects_dir_missing"),
        "measurements": scan_measurements,
        "warnings": warnings,
    }
    if runtime_name != "claude":
        out["runtime"] = runtime_name
    return out


def _enrich_dashboard_partials(data, scan, warnings):
    """Mark history rows whose cost is a priced subtotal (unpriced model usage)."""
    pricing = load_pricing(warnings)
    cutoff = since_cutoff(scan.get("since"))
    adapter, _ = resolve_runtime_corpus(
        scan["runtime"], project_dir=scan.get("corpus_project_dir"), warnings=warnings)
    skipped = []
    if adapter.name == "claude":
        summary_iter = iter_summaries(
            pricing, cutoff=cutoff, project=scan.get("project"),
            progress=True, skipped=skipped, warnings=warnings)
    else:
        summary_iter = iter_adapter_summaries(
            adapter, pricing, cutoff=cutoff, project=scan.get("project"),
            progress=True, skipped=skipped, warnings=warnings,
            project_dir=scan.get("corpus_project_dir"))
    project_partial = {}
    command_partial = {}
    for s in summary_iter:
        if unpriced_models(s.get("by_model", {}), pricing, s.get("charged_by_model")):
            project_partial[s["project"]] = True
        for label, agg in s["by_label"].items():
            if agg["cost_usd"] is None or agg.get("unpriced"):
                command_partial[label] = True

    def _mark(rows, partial_keys):
        for row in rows:
            if partial_keys.get(row["key"]):
                row["partial"] = True

    _mark(data["top_projects"], project_partial)
    _mark(data["top_commands"], command_partial)


def _dashboard_footnote_source(data):
    return {
        "unpriced_models": data.get("unpriced_models"),
        "skipped_transcripts": data.get("skipped_transcripts"),
        "projects_dir_missing": data.get("projects_dir_missing"),
        "runtime": data.get("runtime", "claude"),
        "measurements": data.get("measurements"),
        "warnings": data.get("warnings"),
    }


def _dashboard_activity_only(data):
    """True only when EVERY scanned session was activity-only.

    Blanking the cards and flattening the chart is the right answer for a
    corpus nobody measured, and the wrong one for a corpus with a single
    unmeasured session in it: the measured sessions really were measured, and
    throwing their totals away to protect the reader from one weak session
    tells them they spent nothing. A mixed scan keeps its numbers and
    discloses the lower bound through the scan footnote, which counts the
    sessions behind each level.

    The tally is the only input. dashboard_data always supplies it, so an
    empty one means nothing was scanned — an empty window, or a corpus like
    Claude's that records no per-session levels — and neither is a corpus of
    unmeasured sessions."""
    counts = data.get("measurements") or {}
    measured = {level for level, n in counts.items() if n}
    return bool(measured) and measured == {"activity_only"}


def _dashboard_measurement_label(level, counts):
    """The Measurement card's text: the worst level, and how much of the scan
    sits at it.

    A bare "activity_only" beside populated cost cards reads as a
    contradiction — the reader cannot tell a lower bound owed to one weak
    session from one owed to the whole corpus. "all N sessions" says there is
    no measured remainder to look for; "M of N sessions" says how little of
    the scan the caveat covers."""
    total = sum(counts.values())
    at_level = counts.get(level, 0)
    if not total or not at_level:
        return level
    unit = "session" if total == 1 else "sessions"
    share = f"all {total} {unit}" if at_level == total else f"{at_level} of {total} {unit}"
    return f"{level} ({share})"


_DASHBOARD_UNMEASURED = "— (unmeasured)"


def _dashboard_fmt_cost(cost, partial=False):
    if cost is None:
        return "—"
    text = fmt_cost(cost)
    return f"{text}*" if partial else text


def _dashboard_metric_display(value, activity_only, token=False):
    if activity_only:
        return _DASHBOARD_UNMEASURED
    return fmt_tokens(value) if token else fmt_cost(value)


_DASHBOARD_AXIS_LABEL_PX = 62


def _dashboard_axis_stride(bar_w):
    """How many bars each printed x-axis label has to cover to stay legible.

    A 30-day window packs bars about 19px apart, and an ISO date needs ~62px,
    so labelling every bar overprinted them into a grey smear. Every bar keeps
    its own <title>, which is where the exact day and cost still live."""
    if bar_w <= 0:
        return 1
    return max(1, math.ceil(_DASHBOARD_AXIS_LABEL_PX / bar_w))


def _dashboard_svg_chart(by_day, activity_only):
    """Inline SVG daily cost bars; deterministic geometry for a given dataset."""
    width, height, pad = 640, 220, 36
    if not by_day:
        inner = (
            f'<text x="{width // 2}" y="{height // 2}" text-anchor="middle" '
            f'class="muted">No daily data in window</text>'
        )
        return f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Daily cost">{inner}</svg>'
    costs = [r["cost_usd"] if r["cost_usd"] is not None else 0.0 for r in by_day]
    peak = max(costs) if costs else 0.0
    max_cost = peak if peak > 0 else 1.0
    plot_w = width - pad * 2
    plot_h = height - pad * 2
    n = len(by_day)
    bar_w = plot_w / max(n, 1)
    stride = _dashboard_axis_stride(bar_w)
    parts = [
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="none"/>',
    ]
    for i, row in enumerate(by_day):
        cost = row["cost_usd"] if row["cost_usd"] is not None else 0.0
        bar_h = (cost / max_cost) * plot_h if not activity_only else 0.0
        x = pad + i * bar_w + bar_w * 0.1
        w = bar_w * 0.8
        y = pad + plot_h - bar_h
        title = html.escape(f"{row['key']}: {fmt_cost(row['cost_usd'])}")
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{bar_h:.1f}" '
            f'class="bar"><title>{title}</title></rect>'
        )
        if i % stride == 0:
            label = html.escape(str(row["key"]))
            parts.append(
                f'<text x="{x + w / 2:.1f}" y="{height - 8}" text-anchor="middle" '
                f'class="axis">{label}</text>'
            )
    # Bars are scaled to the window's own peak, so without this the tallest
    # bar could be five cents or five hundred dollars and read identically.
    if peak > 0 and not activity_only:
        parts.append(
            f'<text x="{pad}" y="{pad - 8}" text-anchor="start" class="scale">'
            f'max {html.escape(fmt_cost(peak))}/day</text>'
        )
    note = ""
    if activity_only:
        note = (
            f'<text x="{width // 2}" y="{pad - 8}" text-anchor="middle" class="muted">'
            "Costs unmeasured (activity-only)</text>"
        )
    return (
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Daily estimated cost">'
        f"{note}{''.join(parts)}</svg>"
    )


def _dashboard_table_rows(rows, calls_col="calls"):
    if not rows:
        return '<tr><td colspan="6" class="muted">No data</td></tr>'
    lines = []
    for r in rows:
        u = r["usage"]
        lines.append(
            "<tr>"
            f"<td>{html.escape(str(r['key']))}</td>"
            f"<td>{r[calls_col]}</td>"
            f"<td>{fmt_tokens(u['output'])}</td>"
            f"<td>{fmt_tokens(u['input'])}</td>"
            f"<td>{fmt_tokens(u['cache_read'])}</td>"
            f"<td>{html.escape(_dashboard_fmt_cost(r['cost_usd'], r.get('partial')))}</td>"
            "</tr>"
        )
    return "\n".join(lines)


def _dashboard_partial_footnotes(data):
    """Priced-subtotal footnotes for the rows that can actually carry one.

    Model rows cannot: a by-model row *is* one model, so its cost is either
    fully priced or None — never a subtotal. Only the project and command
    groupings mix priced and unpriced model usage into a single cell, and
    only they are marked by _enrich_dashboard_partials."""
    notes = []
    for kind, rows in (
        ("project", data.get("top_projects") or []),
        ("command", data.get("top_commands") or []),
    ):
        note = partial_footnote(rows, kind)
        if note:
            notes.append(note)
    return notes


def render_dashboard(data, generated_at=None):
    """Self-contained HTML dashboard (inline CSS/SVG, no external assets)."""
    if generated_at is None:
        from datetime import datetime, timezone
        generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    runtime = data.get("runtime", "claude")
    activity_only = _dashboard_activity_only(data)
    summary = data["summary"]
    u = summary["usage"]
    window = html.escape(data.get("since") or "all time")
    project = data.get("project")
    project_line = (
        f"<p>Project filter: <strong>{html.escape(project)}</strong></p>"
        if project else ""
    )
    footnotes = scan_footnotes(_dashboard_footnote_source(data))
    footnotes.extend(_dashboard_partial_footnotes(data))
    notes_html = "".join(
        f"<p class=\"note\">{html.escape(note)}</p>" for note in footnotes
    )
    missing_root = data.get("projects_dir_missing")
    empty = summary["sessions"] == 0 and not data["top_projects"]
    empty_banner = ""
    if missing_root:
        empty_banner = (
            '<p class="empty">No readable corpus at this path — nothing was scanned.</p>'
        )
    elif empty:
        empty_banner = '<p class="empty">No sessions matched this window.</p>'
    unmeasured = (
        '<p class="note">Token and cost totals are unmeasured for activity-only '
        "sessions; zero means unknown, not free.</p>"
        if activity_only else ""
    )
    cost_card = _dashboard_metric_display(summary["cost_usd"], activity_only, token=False)
    out_card = _dashboard_metric_display(u["output"], activity_only, token=True)
    in_card = _dashboard_metric_display(u["input"], activity_only, token=True)
    cache_card = _dashboard_metric_display(u["cache_read"], activity_only, token=True)
    svg = _dashboard_svg_chart(data.get("by_day") or [], activity_only)
    measurement_card = _dashboard_measurement_label(
        summary.get("measurement") or "exact", data.get("measurements") or {})
    model_rows = _dashboard_table_rows(data.get("top_models") or [], calls_col="calls")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>Token usage dashboard</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 1.5rem; color: #111; }}
h1 {{ font-size: 1.5rem; margin-bottom: 0.25rem; }}
.meta {{ color: #444; font-size: 0.9rem; }}
.cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(10rem, 1fr)); gap: 0.75rem; margin: 1rem 0; }}
.card {{ border: 1px solid #ccc; border-radius: 6px; padding: 0.75rem; }}
.card strong {{ display: block; font-size: 1.25rem; }}
.card span {{ color: #555; font-size: 0.85rem; }}
table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: 0.9rem; }}
th, td {{ border: 1px solid #ddd; padding: 0.35rem 0.5rem; text-align: left; }}
th {{ background: #f4f4f4; }}
.muted {{ color: #666; }}
.note, .empty {{ background: #fff8e6; border-left: 3px solid #e6b800; padding: 0.5rem 0.75rem; }}
svg .bar {{ fill: #3b6ea5; }}
svg .axis {{ font-size: 10px; fill: #333; }}
svg .scale {{ font-size: 10px; fill: #444; }}
</style>
</head>
<body>
<h1>Token usage dashboard</h1>
<p class="meta">Runtime: <strong>{html.escape(runtime)}</strong> · Window: <strong>{window}</strong> · Generated: <strong>{html.escape(generated_at)}</strong></p>
{project_line}
{empty_banner}
{unmeasured}
<section class="cards" aria-label="Summary">
<div class="card"><span>Estimated cost</span><strong>{html.escape(cost_card)}</strong></div>
<div class="card"><span>Output tokens</span><strong>{html.escape(out_card)}</strong></div>
<div class="card"><span>Input tokens</span><strong>{html.escape(in_card)}</strong></div>
<div class="card"><span>Cache reads</span><strong>{html.escape(cache_card)}</strong></div>
<div class="card"><span>Sessions</span><strong>{summary['sessions']}</strong></div>
<div class="card"><span>Measurement</span><strong>{html.escape(measurement_card)}</strong></div>
</section>
<section aria-label="Daily cost chart">
<h2>Daily estimated cost</h2>
{svg}
</section>
<section aria-label="Top projects">
<h2>Top projects</h2>
<table>
<thead><tr><th>Project</th><th>Sessions</th><th>Output</th><th>Input</th><th>Cache read</th><th>Est. cost</th></tr></thead>
<tbody>
{_dashboard_table_rows(data.get('top_projects') or [])}
</tbody>
</table>
</section>
<section aria-label="Top commands">
<h2>Top commands</h2>
<table>
<thead><tr><th>Command</th><th>Calls</th><th>Output</th><th>Input</th><th>Cache read</th><th>Est. cost</th></tr></thead>
<tbody>
{_dashboard_table_rows(data.get('top_commands') or [])}
</tbody>
</table>
</section>
<section aria-label="Top models">
<h2>Top models</h2>
<table>
<thead><tr><th>Model</th><th>Requests</th><th>Output</th><th>Input</th><th>Cache read</th><th>Est. cost</th></tr></thead>
<tbody>
{model_rows}
</tbody>
</table>
</section>
{notes_html}
</body>
</html>
"""


def write_text_output(text, output_path):
    """Write text to a file atomically, or to stdout when output_path is '-'."""
    if output_path == "-" or str(output_path) == "-":
        sys.stdout.write(text)
        return
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, text)


def write_output_or_exit(text, output_path):
    """write_text_output at the CLI boundary.

    A misspelled directory, an --output that names an existing directory, a
    read-only volume: all user mistakes, and all of them used to unwind a
    traceback ending somewhere in pathlib. Diagnose them the way every other
    bad argument is diagnosed — one line naming the path and the reason."""
    try:
        write_text_output(text, output_path)
    except OSError as e:
        sys.exit(f"token-usage: cannot write {output_path}: {e.strerror or e}")


EXPORT_SCHEMA = "token-usage.aggregate.v1"


def _export_timestamp(generated_at=None):
    if generated_at is not None:
        return generated_at
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _export_metrics(usage, cost_usd):
    """Map internal usage buckets to OTel-style metric names (not OTLP wire format)."""
    cache_write = (usage.get("cache_5m") or 0) + (usage.get("cache_1h") or 0)
    cost = cost_usd
    if isinstance(cost, float) and not math.isfinite(cost):
        cost = None
    return {
        "gen_ai.usage.input_tokens": int(usage.get("input") or 0),
        "gen_ai.usage.output_tokens": int(usage.get("output") or 0),
        "gen_ai.usage.cache_read_tokens": int(usage.get("cache_read") or 0),
        "gen_ai.usage.cache_write_tokens": int(cache_write),
        "gen_ai.usage.requests": int(usage.get("requests") or 0),
        "gen_ai.estimated_cost.usd": cost,
    }


def _export_history_counts(data, measurement_counts=None):
    """The scan's per-session measurement tally, defaulting to the scan data."""
    if measurement_counts is not None:
        return dict(measurement_counts)
    return dict(data.get("measurements") or {})


def _export_record(*, runtime, scope, key, dimensions, usage, cost_usd, measurement,
                   warnings, timestamp, group_by=None, measurement_counts=None):
    rec = {
        "schema": EXPORT_SCHEMA,
        "runtime": runtime,
        "scope": scope,
        "key": key,
        "timestamp": timestamp,
        "dimensions": dimensions,
        "metrics": _export_metrics(usage, cost_usd),
        "measurement": measurement,
        "warnings": list(warnings or []),
    }
    if group_by is not None:
        rec["group_by"] = group_by
    # History scope only: `measurement` is the worst level any session in the
    # scan reported, which cannot distinguish one weak session in a hundred
    # from a corpus nobody measured — or either from a scan that matched
    # nothing. The tally can. A session record has one session, so it has
    # nothing to count.
    if measurement_counts is not None:
        rec["measurement_counts"] = measurement_counts
    return rec


def session_export_records(data, generated_at=None):
    """One total row plus one activity row per aggregated command label."""
    ts = _export_timestamp(generated_at)
    runtime = data.get("runtime") or "claude"
    measurement = data.get("measurement") or "exact"
    warnings = data.get("warnings") or []
    records = []
    for label, agg in sorted(data["by_label"].items(), key=lambda kv: kv[0]):
        if agg["usage"]["requests"] == 0:
            continue
        records.append(_export_record(
            runtime=runtime,
            scope="session",
            key=label,
            dimensions={"activity": label},
            usage=agg["usage"],
            cost_usd=agg["cost_usd"],
            measurement=measurement,
            warnings=warnings,
            timestamp=ts,
        ))
    total = data["total"]
    records.append(_export_record(
        runtime=runtime,
        scope="session",
        key="total",
        dimensions={},
        usage=total["usage"],
        cost_usd=total["cost_usd"],
        measurement=measurement,
        warnings=warnings,
        timestamp=ts,
    ))
    return records


def history_export_records(data, generated_at=None, *, measurement_counts=None):
    """One row per history grouping key plus a final total row."""
    ts = _export_timestamp(generated_at)
    runtime = data.get("runtime") or "claude"
    group_by = data["by"]
    counts = _export_history_counts(data, measurement_counts)
    measurement = history_scan_measurement(counts)
    warnings = data.get("warnings") or []
    records = []
    for row in data["rows"]:
        records.append(_export_record(
            runtime=runtime,
            scope="history",
            key=row["key"],
            dimensions={group_by: row["key"]},
            usage=row["usage"],
            cost_usd=row["cost_usd"],
            measurement=measurement,
            warnings=warnings,
            timestamp=ts,
            group_by=group_by,
            measurement_counts=counts,
        ))
    usage_total, cost_total, _sessions = _sum_history_rows(data["rows"])
    records.append(_export_record(
        runtime=runtime,
        scope="history",
        key="total",
        dimensions={},
        usage=usage_total,
        cost_usd=cost_total,
        measurement=measurement,
        warnings=warnings,
        timestamp=ts,
        group_by=group_by,
        measurement_counts=counts,
    ))
    return records


def _json_safe_export(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_safe_export(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe_export(v) for v in value]
    return value


def render_jsonl(records):
    """Serialize export records to newline-delimited RFC-8259 JSON (no NaN/Infinity)."""
    lines = []
    for rec in records or []:
        safe = _json_safe_export(rec)
        lines.append(json.dumps(safe, ensure_ascii=False, allow_nan=False,
                               separators=(",", ":")))
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def run_top_consumers(by="session", since="30d", project=None, limit=10, warnings=None,
                      runtime="claude", corpus_project_dir=None, corpus_resolution=None):
    """Costliest sessions (by="session") or command labels aggregated across
    sessions (by="command") in a window. Unpriced rows sort last."""
    pricing = load_pricing(warnings)
    cutoff = since_cutoff(since)
    if corpus_resolution is not None:
        adapter, runtime_name = corpus_resolution
    else:
        adapter, runtime_name = resolve_runtime_corpus(
            runtime, project_dir=corpus_project_dir, warnings=warnings)
    skipped = []
    if adapter.name == "claude":
        missing_root = check_projects_root(warnings)
        summary_iter = iter_summaries(pricing, cutoff=cutoff, project=project,
                                      skipped=skipped, warnings=warnings)
    else:
        missing_root = check_adapter_root(adapter, warnings)
        summary_iter = iter_adapter_summaries(adapter, pricing, cutoff=cutoff,
                                              project=project, skipped=skipped,
                                              warnings=warnings,
                                              project_dir=corpus_project_dir)
    unpriced = set()
    measurements = {}
    sessions, commands = [], {}
    for s in summary_iter:
        session_unpriced = unpriced_models(s.get("by_model", {}), pricing,
                                           s.get("charged_by_model"))
        unpriced.update(session_unpriced)
        _count_measurement(measurements, s)
        if by == "session":
            # "partial": some of this session's usage ran on an unpriced
            # model, so cost_usd is a priced subtotal — the session ranks on
            # it, and a bare number would hide that.
            sid = s.get("session_id") or Path(s["path"]).stem
            sessions.append({"session_id": sid, "path": s["path"],
                             "project": s["project"], "first_ts": s["first_ts"],
                             "usage": s["total"]["usage"],
                             "cost_usd": s["total"]["cost_usd"],
                             "partial": bool(session_unpriced)})
            continue
        for label, agg in s["by_label"].items():
            c = commands.setdefault(label, {"label": label, "sessions": 0, "invocations": 0,
                                            "usage": empty_usage(), "cost_usd": None,
                                            "partial": False})
            c["sessions"] += 1
            c["invocations"] += agg["invocations"]
            for k in c["usage"]:
                c["usage"][k] += agg["usage"].get(k, 0)
            if agg["cost_usd"] is None or agg.get("unpriced"):
                # The label's usage is complete but its cost is a priced
                # subtotal — say so rather than quietly understating it.
                # Either the whole segment was unpriced (cost_usd None) or it
                # mixed priced and unpriced models inside one session.
                c["partial"] = True
            if agg["cost_usd"] is not None:
                c["cost_usd"] = (c["cost_usd"] or 0.0) + agg["cost_usd"]
    rows = sessions if by == "session" else list(commands.values())
    key = "session_id" if by == "session" else "label"
    rows.sort(key=lambda r: (r["cost_usd"] is None, -(r["cost_usd"] or 0.0), r[key]))
    data = {"by": by, "since": since, "project": project, "limit": limit,
            "rows": rows[:limit], "unpriced_models": sorted(unpriced),
            "skipped_transcripts": skipped, "projects_dir_missing": missing_root}
    if runtime_name != "claude":
        data["runtime"] = runtime_name
        data["measurements"] = measurements
    if by == "session":
        # Counted over the whole window: unpriced sessions rank last, so the
        # limit is exactly what hides them.
        data["unpriced_rows"] = sum(1 for r in rows if r["cost_usd"] is None)
    return data


def render_top_consumers(data):
    if not data["rows"]:
        # Still footnoted: "no rows" is exactly when the reader needs to know
        # whether there was anything to read in the first place.
        empty = ("No commands in window." if data["by"] == "command"
                 else "No sessions in window.")
        return "\n\n".join([empty] + scan_footnotes(data, unpriced=False))
    if data["by"] == "session":
        lines = ["| Session | Project | Started | Output | Input | Cache read | Cache write | Est. cost |",
                 "|---|---|---|---:|---:|---:|---:|---:|"]
        for r in data["rows"]:
            u = r["usage"]
            started = _session_timestamp(r.get("first_ts")) or ""
            lines.append(f"| {r['session_id']} | {r['project']} | {started[:10]} "
                         + _usage_cells(u, r["cost_usd"], r.get("partial")))
    else:
        lines = ["| Command | Sessions | Calls | Output | Input | Cache read | Cache write | Est. cost |",
                 "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for r in data["rows"]:
            u = r["usage"]
            name = r["label"] if r["label"] == OTHER_LABEL else f"`{r['label']}`"
            lines.append(f"| {name} | {r['sessions']} | {r['invocations']} "
                         + _usage_cells(u, r["cost_usd"], r.get("partial")))
    notes = scan_footnotes(data)
    partial = partial_footnote(data["rows"], data["by"])
    if partial:
        notes.append(partial)
    if data["by"] == "session":
        shown = sum(1 for r in data["rows"] if r["cost_usd"] is None)
        cut = (data.get("unpriced_rows") or 0) - shown
        if cut > 0:
            notes.append(f"{cut} unpriced session(s) rank last and were cut by --limit.")
    for note in notes:
        lines += ["", note]
    return "\n".join(lines)


# --- Insights ---------------------------------------------------------------
# Thresholds are maintainer-tunable constants, deliberately not user-config
# (YAGNI until someone asks). Every rule must state an action, not just an
# observation; rules needing a baseline skip silently when it is too thin.
INSIGHT_MIN_BASELINE_SESSIONS = 5   # baseline rules need this many prior sessions
INSIGHT_OUTLIER_WARN = 3.0          # session cost >= 3x project median -> warn
INSIGHT_OUTLIER_INFO = 2.0          # session cost >= 2x project median -> info
INSIGHT_CACHE_DROP_PP = 0.20        # cache-read ratio 20pp below command norm -> warn
INSIGHT_ADHOC_SHARE = 0.50          # (no command) >= 50% of session cost -> info
INSIGHT_AGENT_SHARE = 0.70          # subagents >= 70% of a command's cost -> info
INSIGHT_BUDGET_PACE = 0.75          # >= 75% of TOKEN_USAGE_BUDGET_USD -> info
INSIGHT_TREND_WARN = 0.50           # window spend up >= 50% half-over-half -> warn
INSIGHT_TREND_INFO = 0.25           # window spend +/- 25% half-over-half -> info
INSIGHT_MOVER_SHARE = 0.30          # one label explains >= 30% of the increase -> info


def finding(rule, severity, message, **data):
    return {"rule": rule, "severity": severity, "message": message, "data": data}


def sort_findings(findings):
    """Report order: warnings before info, then by rule name."""
    return sorted(findings, key=lambda f: ({"warn": 0, "info": 1}[f["severity"]], f["rule"]))


def cache_ratio(u):
    """Share of prompt tokens served from cache; None when there were none."""
    denom = u["cache_read"] + u["input"] + u["cache_5m"] + u["cache_1h"]
    return u["cache_read"] / denom if denom else None


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return None
    mid = n // 2
    return xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2


def compute_baseline(pricing, project, days=30, exclude=None, warnings=None,
                     runtime="claude", corpus_project_dir=None):
    """Per-project norms from the history index (median session cost; per-command
    median cost and cache-read ratio) over the trailing `days`, excluding the
    transcript at `exclude` (the session being analysed).

    `skipped_transcripts` lists the paths the scan could not read, and
    `projects_dir_missing` names a projects root that is not a directory at
    all: every baseline rule goes quiet below INSIGHT_MIN_BASELINE_SESSIONS,
    so a thinned corpus and a genuinely unremarkable session look identical
    without them."""
    cutoff = since_cutoff(f"{days}d")
    adapter, _ = resolve_runtime_corpus(runtime, project_dir=corpus_project_dir,
                                        warnings=warnings)
    skipped = []
    if adapter.name == "claude":
        missing_root = check_projects_root(warnings)
        summary_iter = iter_summaries(pricing, cutoff=cutoff, exclude=exclude,
                                        skipped=skipped, warnings=warnings)
    else:
        missing_root = check_adapter_root(adapter, warnings)
        summary_iter = iter_adapter_summaries(adapter, pricing, cutoff=cutoff,
                                              exclude=exclude, skipped=skipped,
                                              warnings=warnings,
                                              project_dir=corpus_project_dir)
    session_costs, commands = [], {}
    for s in summary_iter:
        if s["project"] != project:
            continue
        if s["total"]["cost_usd"] is not None:
            session_costs.append(s["total"]["cost_usd"])
        for label, agg in s["by_label"].items():
            c = commands.setdefault(label, {"costs": [], "ratios": []})
            if agg["cost_usd"] is not None:
                c["costs"].append(agg["cost_usd"])
            r = cache_ratio(agg["usage"])
            if r is not None:
                c["ratios"].append(r)
    return {
        "sessions": len(session_costs),
        "skipped_transcripts": skipped,
        "projects_dir_missing": missing_root,
        "median_session_cost": _median(session_costs),
        "commands": {label: {"sessions": len(c["costs"]),
                             "median_cost": _median(c["costs"]),
                             "median_cache_ratio": _median(c["ratios"])}
                     for label, c in commands.items()},
    }


def session_insights(data, baseline, budget=None):
    """Rule-based findings for one session's aggregate vs its project baseline."""
    out = []
    total_cost = data["total"]["cost_usd"]
    solid = baseline.get("sessions", 0) >= INSIGHT_MIN_BASELINE_SESSIONS

    # 1: cost outlier vs project median
    med = baseline.get("median_session_cost")
    if solid and med and total_cost is not None:
        ratio = total_cost / med
        if ratio >= INSIGHT_OUTLIER_INFO:
            sev = "warn" if ratio >= INSIGHT_OUTLIER_WARN else "info"
            out.append(finding("cost-outlier", sev,
                f"This session ({fmt_cost(total_cost)}) is {ratio:.1f}× your 30-day "
                f"median for this project ({fmt_cost(med)}).",
                session_cost=total_cost, median=med, ratio=round(ratio, 2)))

    # 2: cache hygiene regression per command
    for label, agg in data["by_label"].items():
        norm = baseline.get("commands", {}).get(label) or {}
        if norm.get("sessions", 0) < INSIGHT_MIN_BASELINE_SESSIONS:
            continue
        base_r, cur_r = norm.get("median_cache_ratio"), cache_ratio(agg["usage"])
        if base_r is None or cur_r is None:
            continue
        if base_r - cur_r >= INSIGHT_CACHE_DROP_PP:
            out.append(finding("cache-regression", "warn",
                f"Cache-read ratio for {label} dropped {base_r:.0%} → {cur_r:.0%} — "
                "something is invalidating your prompt cache between turns.",
                label=label, baseline_ratio=round(base_r, 3), ratio=round(cur_r, 3)))

    # 3: ad-hoc dominance
    other = data["by_label"].get(OTHER_LABEL)
    if other and total_cost and other["cost_usd"]:
        share = other["cost_usd"] / total_cost
        if share >= INSIGHT_ADHOC_SHARE:
            out.append(finding("adhoc-dominance", "info",
                f"{share:.0%} of spend was ad-hoc work — wrap repeated workflows "
                "in a command to make them trackable.", share=round(share, 3)))

    # 4: unpriced models (costs understated until the overlay names them)
    up = data["total"].get("unpriced_models") or []
    if up:
        out.append(finding("unpriced-models", "warn",
            f"{', '.join(up)} unpriced — add rates to {user_pricing_path()} "
            "(costs are currently understated).", models=up))

    # 5: agent fan-out concentration
    for label, agg in data["by_label"].items():
        if not agg["subagents"] or not agg["cost_usd"] or not agg["agents"]:
            continue
        agent_cost = sum(g["cost_usd"] or 0.0 for g in agg["agents"])
        share = agent_cost / agg["cost_usd"]
        if share >= INSIGHT_AGENT_SHARE:
            out.append(finding("agent-fanout", "info",
                f"{share:.0%} of {label}'s cost was its {agg['subagents']} "
                f"subagent(s) (top: {agg['agents'][0]['type']}).",
                label=label, share=round(share, 3),
                agents=agg["subagents"], top=agg["agents"][0]["type"]))

    # 6: budget pace (quiet once over budget — the Stop hook owns that nudge)
    if budget and budget > 0 and total_cost is not None:
        pace = total_cost / budget
        if INSIGHT_BUDGET_PACE <= pace < 1.0:
            out.append(finding("budget-pace", "info",
                f"Session at {fmt_cost(total_cost)} of your ${budget:.2f} budget — "
                f"the Stop hook will nudge at ${budget:.2f}.",
                cost=total_cost, budget=budget, share=round(pace, 3)))

    return sort_findings(out)


def window_halves(summaries, cutoff, now=None):
    """(first, second) — the window's spend split at its midpoint, each half as
    {"sessions", "cost", "by_label"}.

    Every request counts in the half it RAN in. Placing a session whole by its
    first_ts booked a chat resumed for weeks on the day it was opened, and
    could report a rising window as falling. Such a session counts in both
    halves' "sessions"; one with no usable timestamp sits the comparison out.

    Shared with run_insights so the result can report how much of the window
    rules 7-8 actually had to compare: they are gated on the FIRST half having
    spend, and a window longer than the project's whole history puts everything
    in the second."""
    from datetime import datetime, timezone
    start, end = _utc(cutoff), _utc(now) if now else datetime.now(timezone.utc)
    mid = (start + (end - start) / 2).strftime("%Y-%m-%dT%H:%M")
    halves = tuple({"sessions": 0, "cost": 0.0, "by_label": {}} for _ in range(2))
    for s in summaries:
        # The opening prompt places a session that has spent nothing yet.
        timed = {_utc_minute(s.get("first_ts")): {}, **s.get("by_minute", {})}
        timed.pop(None, None)
        for i in {minute >= mid for minute in timed}:
            halves[i]["sessions"] += 1
        for minute, costs in timed.items():
            half = halves[minute >= mid]
            for label, cost in costs.items():
                half["cost"] += cost
                half["by_label"][label] = half["by_label"].get(label, 0.0) + cost
    return halves


def window_insights(summaries, cutoff, pricing, now=None, halves=None):
    """Findings for a --since window: trend between the window's halves,
    the top mover behind an increase, and window-wide unpriced models.

    `halves` lets the caller split the window ONCE and share the result: two
    calls to window_halves() take their own datetime.now(), so the midpoints
    could differ by a truncated second and the disclosure could then describe
    a different split from the one the rules ran on."""
    out = []
    first, second = halves if halves is not None else window_halves(summaries, cutoff, now=now)
    c1, c2 = first["cost"], second["cost"]

    # 7: spend trend, half over half
    if c1 > 0:
        change = (c2 - c1) / c1
        if abs(change) >= INSIGHT_TREND_INFO:
            sev = "warn" if change >= INSIGHT_TREND_WARN else "info"
            direction = "up" if change > 0 else "down"
            out.append(finding("spend-trend", sev,
                f"Spend is {direction} {abs(change):.0%} between the two halves of "
                f"this window (${c1:.2f} → ${c2:.2f}).",
                first_half=round(c1, 2), second_half=round(c2, 2),
                change=round(change, 3)))

        # 8: top mover behind an increase
        if c2 > c1:
            l1, l2 = first["by_label"], second["by_label"]
            movers = sorted(((l2.get(k, 0.0) - l1.get(k, 0.0), k)
                             for k in set(l1) | set(l2)), reverse=True)
            if movers and movers[0][0] > 0:
                delta, label = movers[0]
                share = delta / (c2 - c1)
                if share >= INSIGHT_MOVER_SHARE:
                    out.append(finding("top-mover", "info",
                        f"{label} explains {share:.0%} of the increase "
                        f"(+${delta:.2f}) — profile it with report --agents/--models.",
                        label=label, delta=round(delta, 2), share=round(share, 3)))

    # 9: unpriced models anywhere in the window
    up = sorted({m for s in summaries
                 for m in unpriced_models(s.get("by_model", {}), pricing,
                                          s.get("charged_by_model"))})
    if up:
        out.append(finding("unpriced-models", "warn",
            f"{', '.join(up)} unpriced — add rates to {user_pricing_path()} "
            "(window totals are understated).", models=up))

    return sort_findings(out)


def run_insights(transcript=None, since=None, project=None, budget=None, warnings=None,
                 runtime="claude", corpus_project_dir=None, corpus_resolution=None):
    pricing = load_pricing(warnings)
    warnings = warnings if warnings is not None else []
    if since:
        cutoff = since_cutoff(since)
        if corpus_resolution is not None:
            adapter, runtime_name = corpus_resolution
        else:
            adapter, runtime_name = resolve_runtime_corpus(
                runtime, project_dir=corpus_project_dir, warnings=warnings)
        skipped = []
        if adapter.name == "claude":
            missing_root = check_projects_root(warnings)
            summaries = list(iter_summaries(pricing, cutoff=cutoff, project=project,
                                            skipped=skipped, warnings=warnings))
        else:
            missing_root = check_adapter_root(adapter, warnings)
            summaries = list(iter_adapter_summaries(adapter, pricing, cutoff=cutoff,
                                                    project=project, skipped=skipped,
                                                    warnings=warnings,
                                                    project_dir=corpus_project_dir))
        # The trend rules compare the window's halves, so "how many sessions
        # matched" is not the whole story of what could be compared: report
        # the first half too, and let the renderer disclose a dead one.
        halves = window_halves(summaries, cutoff)
        first = halves[0]
        c1 = first["cost"]
        out = {"mode": "window",
               "findings": window_insights(summaries, cutoff, pricing, halves=halves),
               # "first_half_spend" is the rules' own predicate, UNROUNDED:
               # first_half_cost is rounded for the payload, and a first half
               # under $5e-7 rounds to 0.0 while rules 7-8 still run on it.
               "baseline": {"sessions": len(summaries), "since": since,
                            "first_half_sessions": first["sessions"],
                            "first_half_cost": round(c1, 6),
                            "first_half_spend": c1 > 0},
               "skipped_transcripts": skipped,
               "projects_dir_missing": missing_root}
        # See the session branch below: a default Claude run keeps the shape it
        # had before runtimes existed, and its warnings reach a CLI reader on
        # stderr the way they always did.
        if runtime_name != "claude":
            out["runtime"] = runtime_name
            measurements = {}
            for s in summaries:
                _count_measurement(measurements, s)
            out["measurements"] = measurements
            out["warnings"] = warnings
        return out
    if isinstance(transcript, CursorSession):
        _validate_runtime_name(runtime)
        if runtime not in ("cursor", "auto"):
            sys.exit("token-usage: CursorSession requires --runtime cursor "
                     "(got claude)")
        runtime_name = "cursor" if runtime == "auto" else runtime
        adapter = get_runtime_adapter(runtime_name)
    else:
        adapter, runtime_name = resolve_runtime(runtime, transcript_arg=transcript,
                                                warnings=warnings)
    if adapter.name == "claude":
        t = resolve_transcript(transcript)
        parsed = {"segments": parse_session(t), "measurement": "exact", "warnings": []}
        exclude = str(t)
        project_name = t.parent.name
        transcript_path = str(t)
    elif isinstance(transcript, CursorSession):
        source = transcript
        parsed = adapter.parse(source)
        exclude = adapter.describe(source)
        project_name = adapter.project(source)
        transcript_path = exclude
    else:
        try:
            source = adapter.locate(transcript)
        except CursorExplicitSelectorError as e:
            sys.exit(str(e))
        if source is None:
            sys.exit(session_not_found(adapter))
        parsed = adapter.parse(source)
        exclude = adapter.describe(source)
        project_name = adapter.project(source)
        transcript_path = exclude
    for w in parsed.get("warnings") or []:
        if w not in warnings:
            warnings.append(w)
    measurement = measurement_for_adapter(adapter, parsed)
    data = aggregate(parsed["segments"], pricing)
    data = apply_measurement_costs(data, measurement)
    baseline = compute_baseline(pricing, project=project_name, exclude=exclude,
                                warnings=warnings, runtime=runtime_name,
                                corpus_project_dir=corpus_project_dir)
    # One canonical top-level key in both modes: render_insights footnotes it,
    # and a session-mode reader needs it most -- the baseline scan is the only
    # thing that makes session mode say anything at all.
    skipped = baseline.pop("skipped_transcripts")
    missing_root = baseline.pop("projects_dir_missing")
    out = {"mode": "session",
           "findings": session_insights(data, baseline, budget=budget),
           "baseline": baseline,
           "skipped_transcripts": skipped,
           "projects_dir_missing": missing_root,
           "transcript_path": transcript_path}
    # Same rule as the session `json` payload: a default Claude run predates
    # runtimes and keeps the shape it always had. Cursor has to disclose both
    # its runtime and its measurement, and carries the warnings behind them.
    # The MCP envelope adds its own "warnings" key in one place (finish), so
    # neither caller needs per-key cleanup here.
    if runtime_name != "claude":
        out["runtime"] = runtime_name
        out["measurement"] = measurement
        out["warnings"] = warnings
    return out


def insights_caveat(result):
    """The trailing "(baseline: ...)" qualifier naming rules that could not
    run, or "" when everything the mode offers did run.

    It rides on BOTH branches of the render, findings or none. Several rules
    need no baseline at all — ad-hoc dominance and unpriced models fire
    happily on a project with one prior session — so a non-empty findings list
    is not evidence that the comparison rules ran. Qualify only the empty
    branch and the qualifier's absence means nothing, while the skill teaches
    the reader to take it as "everything was checked".

    Two silences to break:
      * session mode — a baseline below INSIGHT_MIN_BASELINE_SESSIONS switches
        rules 1-2 off for every young project;
      * window mode — rules 7-8 are gated on the window's first half holding
        spend, so a window longer than the project's history (or one whose
        sessions all land after its midpoint) switches them off too. This
        keys off `first_half_spend`, the rules' OWN unrounded predicate:
        gating on the rounded `first_half_cost` made the qualifier deny
        trend findings printed two lines above it.

    A count the caller did not supply is left alone: state only what we know."""
    b = result.get("baseline") or {}
    mode = result.get("mode")
    if mode == "session":
        n = b.get("sessions")
        if n is not None and n < INSIGHT_MIN_BASELINE_SESSIONS:
            return (f"(baseline: {n} prior session(s); the comparison rules "
                    f"need {INSIGHT_MIN_BASELINE_SESSIONS})")
    elif mode == "window":
        if not b.get("sessions"):
            return ""
        spent = b.get("first_half_spend")
        if spent is None:                       # a result from before the key
            c1 = b.get("first_half_cost")
            spent = c1 is None or c1 > 0
        if not spent:
            if b.get("first_half_sessions") == 0:
                return ("(baseline: no sessions in the window's first half; "
                        "the trend rules need both halves)")
            return ("(baseline: no spend in the window's first half; "
                    "the trend rules need both halves)")
    return ""


def insights_all_clear(result, session):
    """The empty-findings sentence, qualified by what the scan managed to see.

    An empty `findings` list is also what "the rules could not run" looks
    like, and the commonest cause is silent: a window scan that matched no
    sessions at all (missing/mistyped TOKEN_USAGE_PROJECTS_DIR, a fresh
    machine, a `project` filter matching no slug). That one replaces the
    sentence outright; the narrower "some rules were off" cases are appended
    by insights_caveat() in either branch."""
    n = (result.get("baseline") or {}).get("sessions")
    if result.get("mode") == "window" and n == 0:
        return "No sessions in window — nothing was scanned."
    return ("No notable findings. " + session).strip()


def render_insights(result):
    """Findings as `- [severity] message` lines, or "No notable findings.".

    Session mode names the session in either branch — "nothing to report" is
    exactly when the reader has no other clue which session was measured, and
    discovery may well have guessed it. Both branches also carry the caveat —
    see insights_caveat()."""
    transcript_path = result.get("transcript_path")
    session = ""
    if transcript_path:
        session = f"(session: {session_display(transcript_path)})"
    caveat = insights_caveat(result)
    if result["findings"]:
        lines = [f"- [{f['severity']}] {f['message']}" for f in result["findings"]]
        tail = " ".join(x for x in (session, caveat) if x)
        if tail:
            lines.append(tail)
    else:
        lines = [" ".join(x for x in (insights_all_clear(result, session), caveat) if x)]
    for note in scan_footnotes(result, unpriced=False):
        lines += ["", note]
    return "\n".join(lines)


def project_slug(path_str):
    # Claude Code slugs project paths by replacing every non-alphanumeric
    # character with a dash (not just / . _).
    return re.sub(r"[^A-Za-z0-9]", "-", path_str)


def _resolve_recorded_path(value):
    """A path string read from a transcript or ledger, resolved; None if unusable.

    Recorded paths are untrusted text. pathlib raises ValueError for an
    embedded NUL and RuntimeError for an unknown ~user, neither of which is
    an OSError, and one bad record must not abort a whole corpus scan."""
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    try:
        return Path(value).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def _newest(paths):
    paths = list(paths)
    return max(paths, key=lambda p: p.stat().st_mtime) if paths else None


def _cowork_roots():
    """Cowork sandbox mount roots that might hold the live session's
    transcript, read-only, under <mount>/.claude/projects/<slug>/<id>.jsonl.
    A separate function so tests can neutralise it without depending on
    where this machine's real HOME or /sessions happen to point."""
    roots = [Path.home() / "mnt" / ".claude" / "projects"]
    sessions = Path("/sessions")
    if sessions.is_dir():
        roots.extend(sorted(sessions.glob("*/mnt/.claude/projects")))
    return roots


def _find_latest_with_source(project_dir=None):
    """(transcript, rung) for find_latest_transcript, (None, None) on a miss.

    Rungs: "project_dir" (the caller named a project), "cwd", "cowork",
    "any_project" — the last two only reachable without a project dir."""
    root = projects_dir()
    explicit = project_dir is not None
    target = Path(project_dir).expanduser().resolve() if explicit else Path.cwd()
    # 1) Claude Code: <projects>/<slug>/*.jsonl
    slug_dir = root / project_slug(str(target))
    if slug_dir.is_dir():
        f = _newest(slug_dir.glob("*.jsonl"))
        if f:
            return f, ("project_dir" if explicit else "cwd")
    if explicit:
        return None, None
    # 2) Cowork (Claude desktop app).
    for r in _cowork_roots():
        if r.is_dir():
            f = _newest(r.glob("*/*.jsonl"))
            if f:
                return f, "cowork"
    # 3) No project context at all: newest transcript on the machine.
    f = _newest(root.glob("*/*.jsonl")) if root.is_dir() else None
    return (f, "any_project") if f else (None, None)


def find_latest_transcript(project_dir=None):
    """Newest transcript for a project, or None.

    project_dir=None means "no project context to anchor on" (e.g. Claude
    desktop, or the MCP server with no caller-supplied hint): try cwd's own
    project directory, then the Cowork sandbox mounts (which hold exactly the
    live session), then the newest transcript under any project at all.

    An *explicit* project_dir only ever looks at that project's own
    directory — if it has no transcripts, that's None, not a guess at some
    other project's session."""
    return _find_latest_with_source(project_dir)[0]


def locate_transcript_with_source(arg=None, session_id=None, project_dir=None):
    """(transcript, rung) — the transcript to analyse and which rung produced it.

    Order: "explicit" (arg, must exist) > "session_id" (globbed across every
    project; several matches pick the newest by mtime, and the id is sanitised
    to [A-Za-z0-9_-] so it can never escape the projects dir) >
    "env" (TOKEN_USAGE_TRANSCRIPT, must exist) > discovery
    ("project_dir" / "cwd" / "cowork" / "any_project", see
    find_latest_transcript).

    On a miss the rung names the selector that stopped the search — an
    explicit path, a session id and TOKEN_USAGE_TRANSCRIPT all fail closed
    rather than falling through, so callers can say *which* one was wrong —
    and is None when discovery simply found nothing."""
    if arg:
        p = Path(arg)
        return (p if p.is_file() else None), "explicit"
    if session_id:
        safe = re.sub(r"[^A-Za-z0-9_-]", "", str(session_id))
        return (_newest(projects_dir().glob(f"*/{safe}.jsonl")) if safe else None), "session_id"
    env = os.environ.get("TOKEN_USAGE_TRANSCRIPT")
    if env:
        p = Path(env)
        return (p if p.is_file() else None), "env"
    return _find_latest_with_source(project_dir)


def locate_transcript(arg=None, session_id=None, project_dir=None):
    """Transcript to analyse, or None. locate_transcript_with_source documents
    the (authoritative) resolution order."""
    return locate_transcript_with_source(arg, session_id=session_id,
                                         project_dir=project_dir)[0]


class RuntimeAdapter:
    """Runtime-specific transcript discovery and parsing."""

    name = "runtime"

    def locate(self, arg=None, session_id=None, project_dir=None):
        raise NotImplementedError

    def iter_sessions(self, project_dir=None, warnings=None):
        raise NotImplementedError

    def parse(self, source):
        raise NotImplementedError

    def project(self, source):
        raise NotImplementedError

    def describe(self, source):
        raise NotImplementedError


class ClaudeAdapter(RuntimeAdapter):
    name = "claude"

    def locate(self, arg=None, session_id=None, project_dir=None):
        return locate_transcript(arg, session_id=session_id, project_dir=project_dir)

    def iter_sessions(self, project_dir=None, warnings=None):
        root = projects_dir()
        if project_dir is not None:
            slug_dir = root / project_slug(
                str(Path(project_dir).expanduser().resolve()))
            if slug_dir.is_dir():
                for path in sorted(slug_dir.glob("*.jsonl")):
                    yield path
            return
        if root.is_dir():
            for path in sorted(root.glob("*/*.jsonl")):
                yield path

    def parse(self, source):
        return parse_session(source)

    def project(self, source):
        return Path(source).parent.name

    def session_id(self, source):
        return Path(source).stem

    def describe(self, source):
        path = Path(source)
        return f"{path.parent.name}/{path.name}"


CURSOR_NO_ACTIVITY = "(no activity)"
CURSOR_USER_BUBBLE = 1
CURSOR_ASSISTANT_BUBBLE = 2
CURSOR_CLI_SESSION_NOT_FOUND = (
    "token-usage: no Cursor session found — pass a Cloud Agent export .json path, "
    "or omit the selector for local discovery (hook ledger / Desktop SQLite under "
    "TOKEN_USAGE_CURSOR_DIR). Composer IDs are accepted via MCP session_id only, "
    "not as a CLI positional argument."
)


class CursorExplicitSelectorError(Exception):
    """Non-empty CLI/MCP path selector did not resolve to a Cloud export .json file."""


def _cursor_fail_explicit_selector(message):
    raise CursorExplicitSelectorError(f"token-usage: {message}")


def cursor_user_dir():
    """Cursor Desktop User data root (override with TOKEN_USAGE_CURSOR_DIR)."""
    override = os.environ.get("TOKEN_USAGE_CURSOR_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "Application Support" / "Cursor" / "User").resolve()
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return (Path(appdata) / "Cursor" / "User").resolve()
        return (Path.home() / "AppData" / "Roaming" / "Cursor" / "User").resolve()
    return (Path.home() / ".config" / "Cursor" / "User").resolve()


def open_cursor_db(db_path):
    """Open a Cursor state.vscdb read-only (never mutate Cursor state)."""
    import sqlite3
    path = Path(db_path).expanduser().resolve()
    uri = f"file:{urllib.parse.quote(str(path))}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _cursor_decode_kv(raw):
    """JSON value of one cursorDiskKV blob, or None when it is not JSON."""
    if raw is None:
        return None
    if isinstance(raw, memoryview):
        raw = raw.tobytes()
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _cursor_kv_json(conn, key, warnings=None):
    """One cursorDiskKV value, or None — including when the table is gone.

    Cursor's schema is a private implementation detail: a renamed or dropped
    `cursorDiskKV` is a shape we do not understand, not a crash to hand the
    user, so it degrades to "nothing readable here" with a warning."""
    import sqlite3
    try:
        row = conn.execute(
            "SELECT value FROM cursorDiskKV WHERE key = ?", (key,)
        ).fetchone()
    except sqlite3.Error as exc:
        warn(f"cannot read Cursor cursorDiskKV table ({exc}); "
             "treating this database as empty", warnings)
        return None
    return _cursor_decode_kv(row[0]) if row else None


class CursorSession:
    """One Cursor conversation source (SQLite composer, export, or hook ledger)."""

    __slots__ = (
        "composer_id",
        "db_path",
        "export_path",
        "ledger_path",
        "project_path",
        "source",
    )

    def __init__(self, composer_id, source, db_path=None, export_path=None,
                 ledger_path=None, project_path=None):
        self.composer_id = composer_id
        self.source = source
        self.db_path = Path(db_path).resolve() if db_path else None
        self.export_path = Path(export_path).resolve() if export_path else None
        self.ledger_path = Path(ledger_path).resolve() if ledger_path else None
        self.project_path = (Path(project_path).expanduser().resolve()
                             if project_path else None)


def _cursor_folder_uri_to_path(folder_uri):
    if not folder_uri:
        return None
    parsed = urllib.parse.urlparse(folder_uri)
    if parsed.scheme != "file":
        return None
    path = urllib.parse.unquote(parsed.path)
    if sys.platform == "win32" and path.startswith("/") and len(path) > 2 and path[2] == ":":
        path = path[1:]
    return _resolve_recorded_path(path)


def _cursor_folder_for_workspace(cursor_root, workspace_id):
    """Resolved workspace folder path for a workspaceStorage id, or None."""
    if not workspace_id:
        return None
    ws_json = cursor_root / "workspaceStorage" / workspace_id / "workspace.json"
    if not ws_json.is_file():
        return None
    try:
        data = json.loads(ws_json.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, RecursionError):
        return None
    folder = data.get("folder") or data.get("configuration", {}).get("folder")
    return _cursor_folder_uri_to_path(folder)


def _cursor_composer_record(db_path, composer_id, warnings=None):
    """The composer row for `composer_id`, or None when it does not exist.

    None is the fail-closed answer an explicit id needs: a database that has
    no such composer must not resolve to some other session."""
    import sqlite3
    if not db_path or not Path(db_path).is_file():
        return None
    try:
        conn = open_cursor_db(db_path)
    except sqlite3.Error as exc:
        warn(f"cannot open Cursor database read-only: {exc}", warnings)
        return None
    try:
        data = _cursor_kv_json(conn, f"composerData:{composer_id}", warnings)
        return data if isinstance(data, dict) else None
    finally:
        conn.close()


def _cursor_composer_workspace_folder(cursor_root, composer):
    ws_id = (composer or {}).get("workspaceStorageId") or (composer or {}).get("workspaceId")
    return _cursor_folder_for_workspace(cursor_root, ws_id)


def _cursor_workspace_ids_for_project(cursor_root, project_dir):
    if project_dir is None:
        return None
    target = Path(project_dir).expanduser().resolve()
    matched = []
    ws_root = cursor_root / "workspaceStorage"
    if not ws_root.is_dir():
        return matched
    for ws_json in ws_root.glob("*/workspace.json"):
        try:
            data = json.loads(ws_json.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError, RecursionError):
            continue
        folder = data.get("folder") or data.get("configuration", {}).get("folder")
        ws_path = _cursor_folder_uri_to_path(folder)
        if ws_path == target:
            matched.append(ws_json.parent.name)
    return matched


def _cursor_global_db_path(cursor_root):
    return cursor_root / "globalStorage" / "state.vscdb"


def _cursor_list_composers(conn, workspace_ids=None, warnings=None):
    """(lastUpdated, composer_id, record) rows, newest first.

    Only composerData rows are selected, and each row's value is decoded from
    the result already in hand: scanning every key pulled every bubble blob in
    the database through discovery and then re-queried each composer."""
    import sqlite3
    rows = []
    try:
        fetched = conn.execute(
            "SELECT key, value FROM cursorDiskKV WHERE key LIKE 'composerData:%'"
        ).fetchall()
    except sqlite3.Error as exc:
        warn(f"cannot read Cursor cursorDiskKV table ({exc}); "
             "treating this database as empty", warnings)
        return rows
    for key, value in fetched:
        if not str(key).startswith("composerData:"):
            continue
        composer_id = str(key).split(":", 1)[1]
        data = _cursor_decode_kv(value)
        if not isinstance(data, dict):
            continue
        ws_id = data.get("workspaceStorageId") or data.get("workspaceId")
        if workspace_ids is not None and ws_id not in workspace_ids:
            continue
        updated = data.get("lastUpdatedAt") or data.get("createdAt") or 0
        rows.append((updated, composer_id, data))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return rows


def _cursor_activity_label(title, prompt):
    if title:
        return str(title).strip()
    prompt = (prompt or "").strip()
    if prompt:
        return prompt[:120]
    return CURSOR_NO_ACTIVITY


def _cursor_token_flat(token_count):
    """Conservative normalization of Cursor bubble tokenCount; never infer."""
    if not isinstance(token_count, dict):
        return None
    inp = token_count.get("inputTokens")
    if inp is None:
        inp = token_count.get("input_tokens")
    out = token_count.get("outputTokens")
    if out is None:
        out = token_count.get("output_tokens")
    cache_read = token_count.get("cacheReadTokens")
    if cache_read is None:
        cache_read = token_count.get("cache_read_tokens")
    cache_write = token_count.get("cacheWriteTokens")
    if cache_write is None:
        cache_write = token_count.get("cache_write_tokens")
    flat = {
        "input": int(inp) if isinstance(inp, (int, float)) and inp > 0 else 0,
        "output": int(out) if isinstance(out, (int, float)) and out > 0 else 0,
        "cache_read": (int(cache_read) if isinstance(cache_read, (int, float))
                       and cache_read > 0 else 0),
        "cache_5m": 0,
        "cache_1h": 0,
    }
    if cache_write and isinstance(cache_write, (int, float)) and cache_write > 0:
        flat["cache_5m"] = int(cache_write)
    if any(flat[k] for k in ("input", "output", "cache_read", "cache_5m", "cache_1h")):
        return flat
    return None


_CURSOR_COMPLETION_HOOKS = frozenset({"stop", "afterAgentResponse"})


def cursor_ledger_root():
    """Directory holding the Cursor hook ledgers (one JSONL per conversation)."""
    return ledger_dir() / "cursor"


def _sanitize_cursor_id(value):
    """Alphanumeric Cursor id for in-ledger references (generation/subagent)."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(value or ""))
    return cleaned or "unknown"


def _cursor_ledger_paths():
    """Hook ledgers, most recently written first.

    Recency, not filename order: the basename starts with a truncated
    conversation id, so sorting by name picked "the alphabetically first
    conversation" as the latest session."""
    root = cursor_ledger_root()
    if not root.is_dir():
        return []
    dated = []
    for path in root.glob("*.jsonl"):
        try:
            dated.append((path.stat().st_mtime_ns, path))
        except OSError:      # vanished mid-scan
            continue
    dated.sort(key=lambda item: (-item[0], item[1].name))
    return [path for _mtime, path in dated]


def _cursor_ledger_meta(path):
    """(conversation_id, workspace_roots, first_ts) for one hook ledger.

    Ledgers written before the capture recorded the raw conversation id fall
    back to the hashed filename stem — the only identity such a file has."""
    conversation_id, roots, first_ts = None, [], None
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(ev, dict):
                    continue
                cid = ev.get("conversation_id")
                if conversation_id is None and isinstance(cid, str) and cid:
                    conversation_id = cid
                if not roots and isinstance(ev.get("workspace_roots"), list):
                    roots = [r for r in ev["workspace_roots"] if isinstance(r, str) and r]
                ts = ev.get("ts")
                if first_ts is None and isinstance(ts, str) and ts:
                    first_ts = ts
                if conversation_id and roots and first_ts:
                    break
    except OSError:
        # Missing or unreadable ledgers are expected (fresh install, vanished
        # mid-scan). Fall through with filename-derived identity and whatever
        # metadata we collected before the read failed.
        pass
    return (conversation_id or Path(path).stem), roots, first_ts


def _cursor_project_path_from_roots(roots):
    """The workspace root a hook-captured conversation belongs to, or None."""
    for root in roots or []:
        resolved = _resolve_recorded_path(root)
        if resolved is not None:
            return resolved
    return None


def _cursor_ledger_filename(conversation_id):
    """Deterministic ledger basename: readable prefix plus short hash of the raw id."""
    raw = str(conversation_id or "")
    prefix = re.sub(r"[^A-Za-z0-9_-]", "", raw)[:48] or "unknown"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}_{digest}"


def _cursor_hook_usage_has_tokens(usage):
    if not isinstance(usage, dict):
        return False
    return any(
        usage.get(k) for k in ("input", "output", "cache_read", "cache_5m", "cache_1h")
    )


CURSOR_TOKEN_FIELDS = ("input_tokens", "output_tokens",
                       "cache_read_tokens", "cache_write_tokens")


def _cursor_hook_tokens_from_payload(payload):
    """The token fields a Cursor completion hook carries, stored verbatim.

    Capture stays lossless. Cursor's cumulative `input_tokens` has to have the
    cache buckets subtracted out before it means "uncached input", but doing
    that here clamped a measured input to zero whenever the payload's cache
    fields were larger — with nothing left in the ledger to notice it by.
    _cursor_usage_from_tokens does the arithmetic at parse time, where an
    impossible combination can still be disclosed."""
    if not isinstance(payload, dict):
        return None
    tokens = {}
    for field in CURSOR_TOKEN_FIELDS:
        val = payload.get(field)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            tokens[field] = int(val)
    return tokens or None


def _cursor_usage_from_tokens(tokens, context, warnings=None):
    """(usage buckets, trusted) for one completion event's raw token fields.

    `trusted` is False when the cache buckets exceed the reported input: that
    is a payload shape we do not understand, so the measured input is kept as
    it stands and the session is downgraded to `partial` rather than being
    silently clamped to zero uncached input."""
    if not isinstance(tokens, dict):
        return None, True
    vals = {}
    for field in CURSOR_TOKEN_FIELDS:
        val = tokens.get(field)
        vals[field] = int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0 else 0
    if not any(vals.values()):
        return None, True
    inp = vals["input_tokens"]
    cached = vals["cache_read_tokens"] + vals["cache_write_tokens"]
    trusted = True
    if inp and cached:
        if inp >= cached:
            inp -= cached
        else:
            trusted = False
            warn(f"Cursor hook {context}: input_tokens ({inp}) is below "
                 f"cache_read+cache_write ({cached}); keeping the reported input "
                 "and downgrading this session to partial", warnings)
    return {"input": inp, "output": vals["output_tokens"],
            "cache_read": vals["cache_read_tokens"],
            "cache_5m": vals["cache_write_tokens"], "cache_1h": 0}, trusted


def _cursor_workspace_roots_from_payload(payload):
    """Workspace roots from a hook payload — the ledger's only project identity."""
    roots = payload.get("workspace_roots")
    if isinstance(roots, str):
        roots = [roots]
    if not isinstance(roots, list):
        return None
    cleaned = [r.strip() for r in roots
               if isinstance(r, str) and r.strip() and "\0" not in r]
    return cleaned or None


def _utc_now_iso():
    """Now, as the second-precision UTC ISO instant transcripts already use.

    Same shape as since_cutoff()'s output so the plain string comparisons the
    window filters run on stay meaningful."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cursor_hook_activity_from_payload(payload):
    for key in ("command", "skill_name", "skill"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:120]
    prompt = payload.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return prompt.strip()[:120]
    return ""


def _cursor_hook_record_from_payload(payload):
    hook = str(payload.get("hook_event_name") or "")
    gen = _sanitize_cursor_id(payload.get("generation_id"))
    # The ledger filename hashes the conversation id for path safety, so the
    # raw id travels in the record: it is what deduplicates a hook-captured
    # conversation against Cursor's own composer row for the same one.
    record = {"hook": hook, "generation_id": gen, "ts": _utc_now_iso(),
              "conversation_id": str(payload.get("conversation_id"))}
    roots = _cursor_workspace_roots_from_payload(payload)
    if roots:
        record["workspace_roots"] = roots
    if hook == "beforeSubmitPrompt":
        prompt = payload.get("prompt")
        if isinstance(prompt, str):
            record["prompt"] = prompt.strip()[:120]
        label = _cursor_hook_activity_from_payload(payload)
        if label:
            record["label"] = label
    elif hook == "subagentStart":
        record["subagent_id"] = _sanitize_cursor_id(payload.get("subagent_id"))
        record["subagent_type"] = str(payload.get("subagent_type") or "agent")
        task = payload.get("task")
        if isinstance(task, str) and task.strip():
            record["task"] = task.strip()[:120]
        model = payload.get("subagent_model") or payload.get("model")
        if model:
            record["subagent_model"] = str(model)
    elif hook in _CURSOR_COMPLETION_HOOKS | {"subagentStop"}:
        model = payload.get("model") or payload.get("subagent_model")
        if model:
            record["model"] = str(model)
        tokens = _cursor_hook_tokens_from_payload(payload)
        if tokens:
            record["tokens"] = tokens
        if hook == "subagentStop":
            record["subagent_id"] = _sanitize_cursor_id(payload.get("subagent_id"))
            record["subagent_type"] = str(payload.get("subagent_type") or "agent")
    return record


def _cursor_hook_ledger_path(conversation_id):
    return cursor_ledger_root() / f"{_cursor_ledger_filename(conversation_id)}.jsonl"


def _append_cursor_hook_line(ledger_path, record):
    parent = ledger_path.parent
    fresh = not parent.is_dir()
    parent.mkdir(parents=True, exist_ok=True)
    if fresh:
        # Ledgers hold prompt previews: owner-only where the filesystem
        # supports it, and no worse than the default where it does not.
        try:
            os.chmod(parent, 0o700)
        except OSError:
            # Best-effort permission hardening only; continue on platforms
            # or filesystems where chmod is unsupported or denied.
            pass
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with open(ledger_path, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            # fsync is durability, not correctness: the line is already in
            # the FILE* buffer (and flushed). Fail open so a hook never
            # blocks the session on a filesystem that cannot sync.
            pass


def _run_cursor_hook(payload):
    if not isinstance(payload, dict):
        return 0
    hook = payload.get("hook_event_name")
    if not hook:
        return 0
    conversation_id = payload.get("conversation_id")
    if not conversation_id:
        return 0
    try:
        record = _cursor_hook_record_from_payload(payload)
        _append_cursor_hook_line(_cursor_hook_ledger_path(conversation_id), record)
    except Exception as e:  # noqa: BLE001 — fail-open
        _hook_warn(f"cursor-hook: {type(e).__name__}: {e}")
    return 0


def run_cursor_hook():
    """Cursor hooks entry point: always exit 0, append-only ledger updates."""
    try:
        rc = _run_cursor_hook(_hook_payload())
        print(json.dumps({}))
        _flush_stdout()
        return rc
    except Exception as e:  # noqa: BLE001
        _hook_warn(f"cursor-hook: {type(e).__name__}: {e}")
        print(json.dumps({}))
        _flush_stdout()
        return 0


def _cursor_ledger_event_usage(ev, warnings):
    """(usage buckets, trusted) for one ledger event, new shape or legacy.

    New records carry the hook's raw `tokens`; ledgers written before the
    capture stopped normalizing carry an already-bucketed `usage`, which is
    taken as it stands (its input was subtracted at capture time)."""
    if "tokens" in ev:
        gen = ev.get("generation_id") or "unknown"
        return _cursor_usage_from_tokens(ev.get("tokens"), f"generation {gen}", warnings)
    usage = ev.get("usage")
    if not _cursor_hook_usage_has_tokens(usage):
        return None, True
    return {k: int(usage.get(k) or 0)
            for k in ("input", "output", "cache_read", "cache_5m", "cache_1h")}, True


def _cursor_parse_hook_ledger(session, warnings):
    """(segments, measurement) for one conversation's hook ledger."""
    segments = []
    saw_tokens = False
    trusted = True
    path = session.ledger_path
    if path is None or not path.is_file():
        warn(f"Cursor hook ledger not found for {session.composer_id!r}", warnings)
        return segments, "activity_only"

    events = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        warn(f"cannot read Cursor hook ledger: {exc}", warnings)
        return segments, "activity_only"
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(ev, dict) and ev.get("generation_id"):
            events.append(ev)

    gen_order = []
    gen_meta = {}
    subagents = {}

    def meta_for(gen):
        if gen not in gen_meta:
            gen_meta[gen] = {
                "prompt": "",
                "label": "",
                "model": "unknown",
                "usage": None,
                "start_ts": None,
                "completion_done": False,
                "subagents": [],
            }
            gen_order.append(gen)
        return gen_meta[gen]

    def record_completion(meta, ev):
        usage, ev_trusted = _cursor_ledger_event_usage(ev, warnings)
        if meta["usage"] is not None:
            return None
        if usage:
            if ev.get("model"):
                meta["model"] = str(ev.get("model"))
            meta["usage"] = usage
            meta["completion_done"] = True
            return ev_trusted
        if not meta["completion_done"]:
            if ev.get("model"):
                meta["model"] = str(ev.get("model"))
            meta["completion_done"] = True
        return None

    for ev in events:
        gen = ev.get("generation_id")
        hook = ev.get("hook") or ""
        meta = meta_for(gen)
        # The generation's first event dates the whole turn: every since/day/
        # history/top-consumer window filters on it.
        if meta["start_ts"] is None and isinstance(ev.get("ts"), str) and ev["ts"]:
            meta["start_ts"] = ev["ts"]
        if hook == "beforeSubmitPrompt":
            meta["prompt"] = str(ev.get("prompt") or "").strip()[:120]
            label = ev.get("label") or _cursor_activity_label("", meta["prompt"])
            if label and label != CURSOR_NO_ACTIVITY:
                meta["label"] = label
            elif meta["prompt"]:
                meta["label"] = meta["prompt"]
        elif hook == "subagentStart":
            sid = ev.get("subagent_id") or "unknown"
            subagents[(gen, sid)] = {
                "type": ev.get("subagent_type") or "agent",
                "description": str(ev.get("task") or "").strip()[:120],
                "model": ev.get("subagent_model") or "unknown",
                "parent_gen": gen,
                "stop_recorded": False,
            }
        elif hook == "subagentStop":
            sid = ev.get("subagent_id") or "unknown"
            sub_key = (gen, sid)
            sub = subagents.setdefault(
                sub_key,
                {
                    "type": ev.get("subagent_type") or "agent",
                    "description": "",
                    "model": ev.get("model") or "unknown",
                    "parent_gen": gen,
                    "stop_recorded": False,
                },
            )
            if sub["stop_recorded"]:
                continue
            sub["stop_recorded"] = True
            usage, ev_trusted = _cursor_ledger_event_usage(ev, warnings)
            model = ev.get("model") or sub.get("model") or "unknown"
            parent = sub.get("parent_gen") or gen
            parent_meta = meta_for(parent)
            bucket = empty_usage()
            bucket["requests"] = 1
            if usage:
                saw_tokens = True
                trusted = trusted and ev_trusted
                for key, value in usage.items():
                    bucket[key] = value
            parent_meta["subagents"].append({
                "type": sub.get("type") or "agent",
                "description": sub.get("description") or "",
                "output_tokens": bucket["output"],
                "by_model": {model: bucket},
            })
        elif hook in _CURSOR_COMPLETION_HOOKS:
            ev_trusted = record_completion(meta, ev)
            if ev_trusted is not None:
                saw_tokens = True
                trusted = trusted and ev_trusted

    for gen in gen_order:
        meta = gen_meta[gen]
        label = meta["label"] or _cursor_activity_label("", meta["prompt"])
        seg = {
            "label": label,
            "start_ts": meta["start_ts"],
            "by_model": {},
            "prompt": meta["prompt"],
            "subagents": meta["subagents"],
        }
        model = meta["model"] or "unknown"
        if meta["usage"]:
            add_flat(seg["by_model"].setdefault(model, empty_usage()), meta["usage"])
        elif meta["completion_done"]:
            seg["by_model"].setdefault(model, empty_usage())["requests"] += 1
        # Cursor's parent completion hook reports the parent turn only, so a
        # child's usage is added to the segment total exactly once — the same
        # parent-includes-children shape Claude subagent rollups produce, with
        # the per-agent rows staying subsets of it. Without this, a turn that
        # delegated all its work had no usage at all and the report dropped it.
        for child in meta["subagents"]:
            merge_by_model(seg["by_model"], child["by_model"])
        segments.append(seg)
    if not saw_tokens:
        return segments, "activity_only"
    return segments, ("exact" if trusted else "partial")


def _cursor_bubble_text(bubble):
    if not isinstance(bubble, dict):
        return ""
    text = bubble.get("text")
    if isinstance(text, str):
        return text
    rich = bubble.get("richText")
    if isinstance(rich, str):
        return rich
    return ""


def _cursor_bubble_model(bubble, composer):
    if isinstance(bubble, dict):
        for key in ("modelType", "model", "modelName"):
            val = bubble.get(key)
            if val:
                return str(val)
    cfg = (composer or {}).get("modelConfig") or {}
    return str(cfg.get("modelName") or cfg.get("model") or "unknown")


def _cursor_parse_sqlite(session, warnings):
    segments = []
    saw_tokens = False

    def new_segment(label, ts, prompt=""):
        segments.append({
            "label": label, "start_ts": ts, "by_model": {},
            "prompt": (prompt or "").strip()[:120], "subagents": [],
        })

    import sqlite3
    db_path = session.db_path or _cursor_global_db_path(cursor_user_dir())
    try:
        conn = open_cursor_db(db_path)
    except sqlite3.Error as exc:
        warn(f"cannot open Cursor database read-only: {exc}", warnings)
        return segments, saw_tokens
    try:
        composer = _cursor_kv_json(conn, f"composerData:{session.composer_id}", warnings)
        if not isinstance(composer, dict):
            warn(f"composer {session.composer_id!r} not found in Cursor database",
                 warnings)
            return segments, saw_tokens
        title = composer.get("name") or composer.get("title") or ""
        headers = (composer.get("fullConversationHeadersOnly")
                   or composer.get("conversationHeaders")
                   or [])
        if not isinstance(headers, list):
            headers = []
        for header in headers:
            if not isinstance(header, dict):
                continue
            bubble_id = header.get("bubbleId") or header.get("id")
            if not bubble_id:
                continue
            bubble = _cursor_kv_json(
                conn, f"bubbleId:{session.composer_id}:{bubble_id}", warnings)
            if bubble is None:
                warn(f"missing Cursor bubble {bubble_id!r} for composer "
                     f"{session.composer_id!r}", warnings)
                continue
            # Some Cursor versions leave the header's type null and only the
            # bubble itself knows whether the turn was the user's.
            btype = header.get("type")
            if btype is None:
                btype = bubble.get("type")
            ts = bubble.get("createdAt") or bubble.get("timestamp")
            if btype == CURSOR_USER_BUBBLE:
                prompt = _cursor_bubble_text(bubble)
                label = _cursor_activity_label(
                    title if not segments else "", prompt)
                new_segment(label, ts, prompt)
            elif btype == CURSOR_ASSISTANT_BUBBLE:
                if not segments:
                    new_segment(_cursor_activity_label(title, ""), ts)
                seg = segments[-1]
                model = _cursor_bubble_model(bubble, composer)
                bucket = seg["by_model"].setdefault(model, empty_usage())
                flat = _cursor_token_flat(bubble.get("tokenCount"))
                if flat:
                    saw_tokens = True
                    add_flat(bucket, flat)
                else:
                    bucket["requests"] += 1
    finally:
        conn.close()
    return segments, saw_tokens


def _cursor_parse_cloud_export(session, warnings):
    """(segments, saw_tokens) for a Cloud Agent export JSON.

    Most exports state no usage at all, which is why the measurement default
    for this source is activity_only. But some do carry explicit `usage` /
    `tokenUsage` objects, and those tokens are read verbatim into the buckets —
    so the caller needs to know they are there. Calling such a session
    activity_only nulls its cost while the report still prints the tokens
    behind it, which reads as "these tokens were free"."""
    segments = []
    saw_tokens = False
    try:
        data = json.loads(session.export_path.read_text(encoding="utf-8",
                                                        errors="replace"))
    except (OSError, ValueError, RecursionError) as exc:
        warn(f"cannot read Cursor cloud export: {exc}", warnings)
        return segments, saw_tokens
    title = data.get("title") or data.get("name") or ""
    messages = data.get("messages") or []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        ts = msg.get("timestamp") or msg.get("createdAt")
        text = msg.get("text") or msg.get("content") or ""
        if isinstance(text, list):
            text = text_of(text)
        if role == "user":
            label = _cursor_activity_label(title if not segments else "", text)
            new = {
                "label": label, "start_ts": ts, "by_model": {},
                "prompt": str(text).strip()[:120], "subagents": [],
            }
            segments.append(new)
        elif role == "assistant":
            if not segments:
                segments.append({
                    "label": _cursor_activity_label(title, ""),
                    "start_ts": ts, "by_model": {}, "prompt": "",
                    "subagents": [],
                })
            seg = segments[-1]
            model = str(msg.get("model") or data.get("model") or "unknown")
            bucket = seg["by_model"].setdefault(model, empty_usage())
            usage = msg.get("usage") or msg.get("tokenUsage")
            flat = None
            if isinstance(usage, dict):
                flat = normalize_usage(usage)
                if not any(flat[k] for k in flat):
                    flat = None
            if flat:
                saw_tokens = True
                add_flat(bucket, flat)
            else:
                bucket["requests"] += 1
    return segments, saw_tokens


class CursorAdapter(RuntimeAdapter):
    name = "cursor"

    def locate(self, arg=None, session_id=None, project_dir=None):
        if arg is not None and str(arg).strip():
            explicit = str(arg).strip()
            path = Path(explicit).expanduser()
            if not path.is_file():
                _cursor_fail_explicit_selector(
                    f"Cursor export not found: {explicit!r} — expected an existing "
                    ".json Cloud Agent export file (omit the selector for local "
                    "discovery; composer IDs use MCP session_id only)"
                )
            if path.suffix.lower() != ".json":
                _cursor_fail_explicit_selector(
                    f"Cursor explicit selector must be a .json Cloud Agent export, "
                    f"not {path.suffix!r} ({path})"
                )
            try:
                data = json.loads(path.read_text(encoding="utf-8",
                                                 errors="replace"))
            except (OSError, ValueError, RecursionError):
                _cursor_fail_explicit_selector(
                    f"Cursor export is not readable JSON: {path}"
                )
            if not isinstance(data, dict):
                _cursor_fail_explicit_selector(
                    f"Cursor export must be a JSON object: {path}"
                )
            cid = (data.get("id") or data.get("conversation_id") or path.stem)
            return CursorSession(str(cid), "cloud_export", export_path=path)
        if session_id:
            # An explicit id outranks a project hint, and fails closed: a
            # composer that is not in this database is not "the latest one".
            wanted = str(session_id)
            for session in self._iter_ledger_sessions():
                if session.composer_id == wanted:
                    return session
            root = cursor_user_dir()
            db = _cursor_global_db_path(root)
            composer = _cursor_composer_record(db, wanted)
            if composer is None:
                return None
            return CursorSession(wanted, "sqlite", db_path=db,
                                 project_path=_cursor_composer_workspace_folder(
                                     root, composer))
        for session in self.iter_sessions(project_dir=project_dir):
            return session
        return None

    def _iter_ledger_sessions(self, project_dir=None, warnings=None):
        """Hook-ledger sessions, newest first, keyed by their raw conversation id."""
        target = (Path(project_dir).expanduser().resolve()
                  if project_dir is not None else None)
        for path in _cursor_ledger_paths():
            conversation_id, roots, _first_ts = _cursor_ledger_meta(path)
            project_path = _cursor_project_path_from_roots(roots)
            if target is not None and project_path != target:
                continue
            yield CursorSession(conversation_id, "hook_ledger", ledger_path=path,
                                project_path=project_path)

    def iter_sessions(self, project_dir=None, warnings=None):
        import sqlite3
        cursor_root = cursor_user_dir()
        # Hook ledgers first (they are the higher-confidence read path) and
        # their conversation ids suppress Cursor's own composer row for the
        # same conversation: one session, counted once.
        from_ledger = set()
        for session in self._iter_ledger_sessions(project_dir, warnings):
            from_ledger.add(session.composer_id)
            yield session
        db_path = _cursor_global_db_path(cursor_root)
        if not db_path.is_file():
            return
        workspace_ids = _cursor_workspace_ids_for_project(cursor_root, project_dir)
        try:
            conn = open_cursor_db(db_path)
        except sqlite3.Error as exc:
            warn(f"cannot open Cursor database read-only: {exc}", warnings)
            return
        try:
            composers = _cursor_list_composers(
                conn, workspace_ids if project_dir is not None else None,
                warnings=warnings)
            for _updated, composer_id, data in composers:
                if composer_id in from_ledger:
                    continue
                folder = _cursor_composer_workspace_folder(cursor_root, data)
                yield CursorSession(composer_id, "sqlite", db_path=db_path,
                                    project_path=folder)
        finally:
            conn.close()

    def parse(self, source):
        warnings = []
        if isinstance(source, (str, Path)):
            source = self.locate(str(source))
        if source is None:
            warn("no Cursor session to parse", warnings)
            return {"segments": [], "measurement": "activity_only",
                    "warnings": warnings}
        if source.source == "cloud_export":
            segments, saw_tokens = _cursor_parse_cloud_export(source, warnings)
            measurement = "partial" if saw_tokens else "activity_only"
        elif source.source == "hook_ledger":
            segments, measurement = _cursor_parse_hook_ledger(source, warnings)
        else:
            segments, saw_tokens = _cursor_parse_sqlite(source, warnings)
            measurement = "partial" if saw_tokens else "activity_only"
        return {"segments": segments, "measurement": measurement,
                "warnings": warnings}

    def session_id(self, source):
        if isinstance(source, CursorSession):
            return source.composer_id
        return str(source)

    def project(self, source):
        if isinstance(source, CursorSession):
            if source.project_path is not None:
                return project_slug(str(source.project_path))
            if source.source == "cloud_export" and source.export_path:
                return project_slug(source.export_path.stem)
            if source.source == "hook_ledger":
                # Only reached when the ledger recorded no workspace root:
                # every hook-captured session used to land here, so a whole
                # machine's Cursor work rolled up under one fake project.
                return "cursor-hooks"
            return project_slug(f"cursor:{source.composer_id}")
        return str(source)

    def describe(self, source):
        if isinstance(source, CursorSession):
            if source.source == "cloud_export" and source.export_path:
                return source.export_path.name
            if source.source == "hook_ledger":
                return f"conversation:{source.composer_id}"
            return f"composer:{source.composer_id}"
        return str(source)


def codex_home():
    return Path(os.environ.get("TOKEN_USAGE_CODEX_HOME") or os.environ.get("CODEX_HOME")
                or Path.home() / ".codex").expanduser()


def codex_metadata(path):
    for entry in iter_jsonl(path):
        if entry.get("type") == "session_meta":
            payload = entry.get("payload")
            return payload if isinstance(payload, dict) else {}
    return {}


def codex_cwd_path(meta):
    """Resolved rollout cwd, or None when the rollout's cwd is unusable.

    The shared helper skips a non-string, an embedded NUL, an unknown ~user,
    and a symlink loop (RuntimeError on Python < 3.13). expanduser() runs
    first so a recorded ~/path matches the project filter the same way Cursor
    and Antigravity do.
    """
    return _resolve_recorded_path(meta.get("cwd"))


def is_codex_transcript(path):
    try:
        return bool(codex_metadata(path))
    except (OSError, ValueError):
        return False


class CodexAdapter(RuntimeAdapter):
    """Read local rollout JSONL; never read auth, SQLite, or remote APIs."""

    name = "codex"

    def all_sessions(self, project_dir=None, warnings=None):
        target = Path(project_dir).expanduser().resolve() if project_dir else None
        seen = set()
        for folder in ("sessions", "archived_sessions"):
            for path in sorted((codex_home() / folder).rglob("*.jsonl"), reverse=True):
                try:
                    meta = codex_metadata(path)
                except (OSError, ValueError) as exc:
                    warn(f"skipping unreadable Codex rollout {path}: {exc}", warnings)
                    continue
                sid = meta.get("id") or meta.get("session_id")
                if not sid or sid in seen:
                    continue
                if target is not None and codex_cwd_path(meta) != target:
                    continue
                seen.add(sid)
                yield path

    def iter_sessions(self, project_dir=None, warnings=None):
        # Parent reports own their children. Orphans remain independently visible.
        sources = list(self.all_sessions(project_dir, warnings))
        ids = {self.session_id(p) for p in sources}
        for path in sources:
            if codex_parent(codex_metadata(path)) not in ids:
                yield path

    def locate(self, arg=None, session_id=None, project_dir=None):
        explicit = arg or (os.environ.get("TOKEN_USAGE_TRANSCRIPT") if not session_id else None)
        if explicit:
            path = Path(explicit).expanduser()
            return path if path.is_file() and is_codex_transcript(path) else None
        wanted = session_id or os.environ.get("CODEX_THREAD_ID")
        if wanted:
            return next((p for p in self.all_sessions()
                         if self.session_id(p) == wanted), None)
        candidates = list(self.iter_sessions(project_dir=project_dir or Path.cwd()))
        if not candidates and project_dir is None:
            candidates = list(self.iter_sessions())
        return max(candidates, key=lambda p: p.stat().st_mtime_ns) if candidates else None

    def session_id(self, source):
        meta = codex_metadata(source)
        return meta.get("id") or meta.get("session_id") or Path(source).stem

    def project(self, source):
        cwd = codex_metadata(source).get("cwd")
        return project_slug(cwd if isinstance(cwd, str) and cwd else "codex:unknown")

    def describe(self, source):
        return str(source)

    def parse(self, source):
        parsed = parse_codex_session(source)
        visited = {self.session_id(source)}
        sources = list(self.all_sessions())
        parents = {self.session_id(p): codex_parent(codex_metadata(p)) for p in sources}
        changed = True
        while changed:
            changed = False
            for path in sources:
                sid = self.session_id(path)
                if sid in visited or parents[sid] not in visited:
                    continue
                visited.add(sid)
                changed = True
                child = parse_codex_session(path)
                child_segments = child["segments"]
                if not child_segments:
                    continue
                ts = child_segments[0].get("start_ts")
                candidates = [s for s in parsed["segments"] if not ts or not s["start_ts"] or s["start_ts"] <= ts]
                if not candidates:
                    parsed["segments"].append({"label": OTHER_LABEL, "start_ts": ts,
                                               "prompt": "", "by_model": {}, "subagents": []})
                    candidates = parsed["segments"]
                owner = candidates[-1]
                by_model = {}
                for seg in child_segments:
                    merge_by_model(by_model, seg["by_model"])
                merge_by_model(owner["by_model"], by_model)
                owner["subagents"].append({"type": "codex", "description": sid,
                                           "by_model": by_model,
                                           "output_tokens": sum_buckets(by_model)["output"]})
                parsed["measurement"] = worst_measurement(parsed["measurement"], child["measurement"])
                parsed["warnings"].extend(w for w in child["warnings"] if w not in parsed["warnings"])
        return parsed


def codex_parent(meta):
    source = meta.get("source")
    if isinstance(source, dict):
        subagent = source.get("subagent")
        if isinstance(subagent, dict):
            spawn = subagent.get("thread_spawn")
            if isinstance(spawn, dict):
                return spawn.get("parent_thread_id")
    return meta.get("parent_thread_id")


def _codex_flat(usage):
    """Codex input includes cache hits; reasoning is already inside output."""
    if not all(key in usage for key in ("input_tokens", "output_tokens")):
        raise ValueError("Codex usage is missing input/output counters")

    def count(key):
        value = usage.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"invalid Codex counter {key}")
        return value

    cached = count("cached_input_tokens")
    written = count("cache_write_input_tokens")
    if cached + written > count("input_tokens"):
        raise ValueError("Codex cache counters exceed total input")
    return {"input": count("input_tokens") - cached - written,
            "output": count("output_tokens"), "cache_read": cached,
            "cache_5m": written, "cache_1h": 0}


def parse_codex_session(source):
    # New rollouts contain both per-response records and cumulative token_count
    # notifications. Choose one stream for the entire file to avoid double billing.
    records = any(e.get("type") == "token_usage_record" for e in iter_jsonl(source))
    metadata = codex_metadata(source)
    session_id = metadata.get("id") or metadata.get("session_id")
    segments, warnings, pending = [], [], {}
    model, current_turn, previous = "unknown", None, None
    turn_segments = {}
    seen_usage = False
    partial = False

    def segment(ts, label=OTHER_LABEL, prompt=""):
        s = {"label": label, "start_ts": ts, "prompt": prompt[:120],
             "by_model": {}, "subagents": []}
        segments.append(s)
        return s

    active = None
    for e in iter_jsonl(source):
        p = e.get("payload")
        if not isinstance(p, dict):
            continue
        ts = e.get("timestamp")
        kind = e.get("type")
        if kind == "turn_context":
            model = p.get("model") or model
            current_turn = p.get("turn_id") or current_turn
            if current_turn and current_turn not in turn_segments:
                active = segment(ts)
                turn_segments[current_turn] = active
        elif kind == "event_msg" and p.get("type") == "task_started":
            current_turn = p.get("turn_id") or current_turn
            active = segment(ts)
            if current_turn:
                turn_segments[current_turn] = active
        elif kind == "response_item" and p.get("type") == "message" and p.get("role") == "user":
            # User content is used only for explicit skill/command attribution.
            # Never attribute a shell read of SKILL.md as a skill invocation.
            content = p.get("content") or []
            prompt = "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
            match = re.match(r"\s*([$\/][A-Za-z0-9][A-Za-z0-9_:-]*)\b", prompt)
            if active is None:
                active = segment(ts)
            if match:
                active["label"] = match.group(1)
            if not active["prompt"]:
                active["prompt"] = prompt.strip()[:120]
        usage = None
        req = None
        if records and kind == "token_usage_record":
            if p.get("thread_id") and p["thread_id"] != session_id:
                continue  # inherited/forwarded records belong to their own rollout
            usage = p.get("usage")
            if not isinstance(usage, dict):
                warnings.append("Codex usage record has no usage counters")
                partial = True
                continue
            req = p.get("response_id")
            active = turn_segments.get(p.get("turn_id"), active)
        elif not records and kind == "event_msg" and p.get("type") == "token_count":
            info = p.get("info")
            if not isinstance(info, dict):
                continue  # rate-limit-only notification
            total = info.get("total_token_usage")
            if not isinstance(total, dict):
                continue
            try:
                flat = _codex_flat(total)
            except ValueError as exc:
                warnings.append(str(exc))
                partial = True
                continue
            # Cumulative notifications are duplicated on idle/rate-limit events.
            # A reset cannot be safely interpreted as fresh usage.
            if previous is not None:
                if any(flat[k] < previous[k] for k in flat):
                    partial = True
                    warnings.append("Codex cumulative counters decreased; reset interval omitted")
                    previous = flat
                    continue
                delta = {k: flat[k] - previous[k] for k in flat}
            else:
                delta = flat
            previous = flat
            if not any(delta.values()):
                continue
            seen_usage = True
            if active is None:
                active = segment(ts)
            add_flat(active["by_model"].setdefault(model, empty_usage()), delta)
        if not isinstance(usage, dict):
            continue
        try:
            flat = _codex_flat(usage)
        except ValueError as exc:
            warnings.append(str(exc))
            partial = True
            continue
        seen_usage = True
        if active is None:
            active = segment(ts)
        if req:
            if req in pending:
                max_flat(pending[req][2], flat)
            else:
                pending[req] = (active, model, flat)
        else:
            partial = True
            warnings.append("Codex usage record has no response_id; cannot deduplicate it")
            add_flat(active["by_model"].setdefault(model, empty_usage()), flat)
    for s, m, flat in pending.values():
        add_flat(s["by_model"].setdefault(m, empty_usage()), flat)
    warnings.append("Codex attribution follows turns and explicit skill names. Costs are standard API-equivalent estimates, not subscription charges or tier-adjusted billing.")
    return {"segments": segments,
            "measurement": ("partial" if partial else "exact") if seen_usage else "activity_only",
            "warnings": list(dict.fromkeys(warnings))}


def check_codex_root(warnings=None):
    if any((codex_home() / name).is_dir() for name in ("sessions", "archived_sessions")):
        return None
    warn(f"no readable Codex sessions under {codex_home()}", warnings)
    return str(codex_home())


def gemini_home():
    override = os.environ.get("TOKEN_USAGE_GEMINI_HOME")
    return (Path(override).expanduser() if override else
            Path(os.environ.get("GEMINI_CLI_HOME") or Path.home()).expanduser() / ".gemini")


def gemini_records(path):
    if Path(path).suffix.lower() == ".json":
        # ponytail: legacy snapshots need one JSON load; JSONL recordings stream.
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            yield {k: v for k, v in data.items() if k != "messages"}
            for message in data.get("messages", []):
                if isinstance(message, dict):
                    yield message
    else:
        yield from iter_jsonl(path)


def _is_antigravity_record(record):
    return (isinstance(record, dict)
            and not isinstance(record.get("step_index"), bool)
            and isinstance(record.get("step_index"), int)
            and record.get("type") in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE")
            and isinstance(record.get("source"), str))


def _unquote_arg(val):
    if isinstance(val, str) and len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        try:
            unquoted = json.loads(val)
            if isinstance(unquoted, str):
                return unquoted
        except ValueError:
            return val.strip('"')
    return val


def _antigravity_cwd_from_record(record):
    for key in ("cwd", "workspacePath", "projectDir"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    ws = record.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str) and ws[0].strip():
        return ws[0].strip()
    for tc in record.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        args = tc.get("args")
        if isinstance(args, str) and "Cwd" in args:
            try:
                args = json.loads(args)
            except (ValueError, RecursionError):
                args = None
        if isinstance(args, dict) and isinstance(args.get("Cwd"), str):
            cwd = _unquote_arg(args["Cwd"]).strip()
            if cwd:
                return cwd
    return None


def gemini_metadata(path):
    p = Path(path)
    antigravity_seen = False
    parent_sid = None
    cwd = None
    for idx, record in enumerate(gemini_records(p)):
        if isinstance(record.get("sessionId"), str) and isinstance(record.get("projectHash"), str):
            return record
        if _is_antigravity_record(record):
            antigravity_seen = True
            if idx == 0 and record.get("type") == "SYSTEM_MESSAGE" and isinstance(record.get("content"), str):
                m = re.search(r"\[Message\]\s+timestamp=\S+\s+sender=([A-Za-z0-9_-]+)(?:\s|$)", record["content"])
                if m:
                    parent_sid = m.group(1)
            if cwd is None:
                cwd = _antigravity_cwd_from_record(record)
    if antigravity_seen:
        if len(p.parents) >= 3 and p.parent.name == "logs" and p.parents[1].name == ".system_generated":
            sid = p.parents[2].name
        else:
            sid = p.stem
        resolved_cwd = None
        project_hash = None
        resolved = _resolve_recorded_path(cwd)
        if resolved is not None:
            resolved_cwd = str(resolved)
            project_hash = hashlib.sha256(
                resolved_cwd.encode("utf-8", "surrogatepass")).hexdigest()
        elif cwd and "\0" not in cwd:
            resolved_cwd = cwd
        if parent_sid == sid:
            parent_sid = None
        return {
            "sessionId": sid,
            "projectHash": project_hash,
            "project": resolved_cwd,
            "parentSessionId": parent_sid,
            "format": "antigravity",
        }
    return {}


def is_gemini_transcript(path):
    try:
        return bool(gemini_metadata(path))
    except (OSError, ValueError, TypeError):
        return False


class GeminiAdapter(RuntimeAdapter):
    name = "gemini"

    def all_sessions(self, project_dir=None, warnings=None):
        target = str(Path(project_dir).expanduser().resolve()) if project_dir else None
        project_hash = hashlib.sha256(target.encode()).hexdigest() if target else None
        seen = set()
        home = gemini_home()
        candidates = sorted((home / "tmp").glob("*/chats/**/*.json*"), reverse=True)
        candidates += sorted(home.glob("antigravity*/brain/*/.system_generated/logs/transcript.jsonl"), reverse=True)
        for path in candidates:
            if path.suffix not in (".json", ".jsonl"):
                continue
            try:
                meta = gemini_metadata(path)
            except (OSError, ValueError, TypeError) as exc:
                warn(f"skipping unreadable Gemini session {path}: {exc}", warnings)
                continue
            sid = meta.get("sessionId")
            if not sid or sid in seen or (project_hash and meta.get("projectHash") != project_hash):
                continue
            seen.add(sid)
            yield path

    def iter_sessions(self, project_dir=None, warnings=None):
        sources = list(self.all_sessions(project_dir, warnings))
        ids = {self.session_id(p) for p in sources}
        for path in sources:
            meta = gemini_metadata(path)
            if path.parent.name not in ids and not meta.get("parentSessionId"):
                yield path

    def locate(self, arg=None, session_id=None, project_dir=None):
        explicit = arg or (os.environ.get("TOKEN_USAGE_TRANSCRIPT") if not session_id else None)
        if explicit:
            path = Path(explicit).expanduser()
            return path if path.is_file() and is_gemini_transcript(path) else None
        wanted = session_id or os.environ.get("GEMINI_SESSION_ID")
        if wanted:
            return next((p for p in self.all_sessions() if self.session_id(p) == wanted), None)
        candidates = list(self.iter_sessions(project_dir or Path.cwd()))
        if not candidates and project_dir is None:
            candidates = list(self.iter_sessions())
        return max(candidates, key=lambda p: p.stat().st_mtime_ns) if candidates else None

    def session_id(self, source):
        return gemini_metadata(source).get("sessionId") or Path(source).stem

    def project(self, source):
        meta = gemini_metadata(source)
        # Grouping and `project in name` both require a string. A legacy
        # snapshot can store project as a list, object, or number; that value
        # is not a name. Keep the session under its hash instead of aborting
        # the corpus scan that groups or filters on the name.
        name = meta.get("project")
        if isinstance(name, str) and name:
            return name
        project_hash = meta.get("projectHash")
        if isinstance(project_hash, str) and project_hash:
            return project_hash
        return "gemini:unknown"

    def describe(self, source):
        return str(source)

    def parse(self, source):
        parsed = parse_gemini_session(source)
        meta = gemini_metadata(source)
        parent_id = meta.get("sessionId") or Path(source).stem
        seen = {parent_id}
        if not re.fullmatch(r"[A-Za-z0-9_-]+", parent_id):
            parsed["warnings"].append("Invalid Gemini session id; child discovery omitted.")
            parsed["measurement"] = worst_measurement(parsed["measurement"], "partial")
            return parsed
        if meta.get("format") == "antigravity":
            p = Path(source)
            brain_root = p.parents[3] if len(p.parents) >= 4 and p.parents[2].parent.name == "brain" else None
            by_parent = {}
            if brain_root and brain_root.is_dir():
                for cand in sorted(brain_root.glob("*/.system_generated/logs/transcript.jsonl")):
                    if cand == p:
                        continue
                    cmeta = gemini_metadata(cand)
                    psid = cmeta.get("parentSessionId")
                    if psid:
                        by_parent.setdefault(psid, []).append(cand)
            children = list(by_parent.get(parent_id, []))
        else:
            # Each generation lives beneath chats/<immediate-parent-id>/, so a
            # grandchild can be in a sibling directory rather than below its parent.
            root = next((p for p in Path(source).parents if p.name == "chats"), Path(source).parent)
            children = sorted((root / parent_id).rglob("*.json*"))
            by_parent = None
        for path in children:
            if path.suffix not in (".json", ".jsonl"):
                continue
            if not is_gemini_transcript(path) or self.session_id(path) in seen:
                continue
            sid = self.session_id(path)
            seen.add(sid)
            if re.fullmatch(r"[A-Za-z0-9_-]+", sid):
                if by_parent is not None:
                    children.extend(by_parent.get(sid, []))
                else:
                    children.extend(sorted((root / sid).rglob("*.json*")))
            child = parse_gemini_session(path)
            by_model = {}
            for seg in child["segments"]:
                merge_by_model(by_model, seg["by_model"])
            if child["segments"]:
                ts = child["segments"][0]["start_ts"]
                owners = [s for s in parsed["segments"] if not ts or not s["start_ts"] or s["start_ts"] <= ts]
                if not owners:
                    parsed["segments"].append({"label": OTHER_LABEL, "start_ts": ts,
                                               "prompt": "", "by_model": {}, "subagents": []})
                    owners = parsed["segments"]
                owner = owners[-1]
                merge_by_model(owner["by_model"], by_model)
                owner["subagents"].append({"type": "gemini", "description": sid,
                                           "by_model": by_model,
                                           "output_tokens": sum_buckets(by_model)["output"]})
            parsed["measurement"] = worst_measurement(parsed["measurement"], child["measurement"])
            parsed["warnings"].extend(w for w in child["warnings"] if w not in parsed["warnings"])
        return parsed


def _antigravity_user_prompt(content):
    """Prompt text for one Antigravity USER_INPUT, and whether it may be stripped.

    A closed USER_REQUEST contributes its inner text. An unclosed tag keeps the
    raw record, including the spaces after the tag: stripping those would turn
    the preview into the tag alone, and a regex with overlapping whitespace
    quantifiers backtracks across that run and stalls every scan that shares
    this parser. The close is a literal search, so a missing close cannot
    invent one either.
    """
    open_tag = "<USER_REQUEST>"
    close_tag = "</USER_REQUEST>"
    start = content.find(open_tag)
    if start < 0:
        return content, True
    body = start + len(open_tag)
    end = content.find(close_tag, body)
    if end < 0:
        return content, False
    return content[body:end], True


def _parse_antigravity_session(records):
    segments, pending, users, warnings = [], {}, set(), []
    active = None
    missing = set()
    partial = False
    current_model = "gemini-antigravity"
    for record in records:
        if not _is_antigravity_record(record):
            continue
        kind = record.get("type")
        sid = str(record.get("step_index"))
        ts = record.get("created_at") if isinstance(record.get("created_at"), str) else None
        content = record.get("content") if isinstance(record.get("content"), str) else ""
        if kind == "USER_INPUT" and "<USER_SETTINGS_CHANGE>" in content and "<CONTEXT_SUMMARY>" not in content:
            m_model = re.search(
                r"<USER_SETTINGS_CHANGE>\s*The user changed setting `Model Selection` from .*? to ([A-Za-z0-9][^.\n<]+)",
                content,
            )
            if m_model and m_model.group(1).strip():
                current_model = m_model.group(1).strip()
        if kind == "USER_INPUT":
            if sid in users:
                continue
            users.add(sid)
            if "<CONTEXT_SUMMARY>" in content and "<USER_REQUEST>" not in content:
                continue
            prompt, strip_prompt = _antigravity_user_prompt(content)
            match = re.match(r"\s*([$\/][A-Za-z0-9][A-Za-z0-9_:-]*)\b", prompt)
            preview = prompt.strip()[:120] if strip_prompt else prompt[:120]
            active = {
                "label": match.group(1) if match else OTHER_LABEL,
                "start_ts": ts,
                "prompt": preview,
                "by_model": {},
                "subagents": [],
            }
            segments.append(active)
            continue
        if kind != "PLANNER_RESPONSE":
            continue
        for tc in record.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            args = tc.get("args")
            if isinstance(args, str) and "SKILL.md" in args:
                try:
                    args = json.loads(args)
                except (ValueError, RecursionError):
                    args = {}
            if isinstance(args, dict):
                for raw_val in args.values():
                    val = _unquote_arg(raw_val)
                    if isinstance(val, str):
                        sm = re.search(r"[/\\]skills[/\\]([A-Za-z0-9][A-Za-z0-9_:-]*)[/\\]SKILL\.md$", val)
                        if sm:
                            active = {
                                "label": "$" + sm.group(1),
                                "start_ts": ts or (active["start_ts"] if active else None),
                                "prompt": active["prompt"] if active else "",
                                "by_model": {},
                                "subagents": [],
                            }
                            segments.append(active)
                            break
        if active is None:
            active = {"label": OTHER_LABEL, "start_ts": ts, "prompt": "", "by_model": {}, "subagents": []}
            segments.append(active)
        if "input_tokens" not in record or "output_tokens" not in record:
            missing.add(sid)
            continue
        values = {
            "input": record.get("input_tokens", 0),
            "output": record.get("output_tokens", 0),
            "cached": record.get("cache_read_tokens", 0),
            "cache_write": record.get("cache_write_tokens", 0),
        }
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in values.values()):
            partial = True
            warnings.append("Invalid Gemini token counters omitted.")
            continue
        missing.discard(sid)
        flat = {
            "input": values["input"],
            "output": values["output"],
            "cache_read": values["cached"],
            "cache_5m": values["cache_write"],
            "cache_1h": 0,
        }
        if sid in pending:
            max_flat(pending[sid][2], flat)
        else:
            model = record.get("model") or record.get("modelName") or current_model
            pending[sid] = (active, model if isinstance(model, str) and model else "gemini-antigravity", flat)
    for seg, model, flat in pending.values():
        add_flat(seg["by_model"].setdefault(model, empty_usage()), flat)
    if missing - pending.keys():
        partial = True
        warnings.append("Some Gemini messages have no recorded token counters; totals are incomplete.")
    warnings.append("Gemini reasoning tokens are included in output; cached tokens are included once. Costs are API-equivalent estimates, not subscription charges. Deleted history cannot be reconstructed.")
    return {
        "segments": segments,
        "warnings": list(dict.fromkeys(warnings)),
        "measurement": ("partial" if partial else "exact") if pending else "activity_only",
    }


def parse_gemini_session(source):
    records = list(gemini_records(source))
    if any(_is_antigravity_record(r) for r in records):
        return _parse_antigravity_session(records)
    segments, pending, users, warnings = [], {}, set(), []
    active = None
    missing = set()
    partial = False
    for record in records:
        kind, sid = record.get("type"), record.get("id")
        if "$rewindTo" in record or "$patch" in record or "$set" in record:
            warnings.append("Gemini history edits are present; retained recorded usage includes work before edits.")
            # Context rewinds do not refund API usage. Do not delete spent tokens.
            if isinstance(record.get("$set"), dict) and record["$set"].get("messages"):
                partial = True
                warnings.append("Legacy Gemini history checkpoints are not attributed; usage may be incomplete.")
            continue
        if kind not in ("user", "gemini"):
            continue
        if not isinstance(sid, str) or not sid:
            partial = True
            warnings.append("Gemini message has no id; omitted because it cannot be deduplicated.")
            continue
        if kind == "user" and sid in users:
            continue
        if active is None or kind == "user":
            content = record.get("content", "") if kind == "user" else ""
            prompt = content if isinstance(content, str) else "".join(
                p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)
            ) if isinstance(content, list) else ""
            match = re.match(r"\s*([$\/][A-Za-z0-9][A-Za-z0-9_:-]*)\b", prompt)
            active = {"label": match.group(1) if match else OTHER_LABEL,
                      "start_ts": record.get("timestamp"), "prompt": prompt.strip()[:120],
                      "by_model": {}, "subagents": []}
            segments.append(active)
        if kind == "user":
            users.add(sid)
            continue
        counters = record.get("tokens")
        if not isinstance(counters, dict) or not all(k in counters for k in ("input", "output", "cached")):
            missing.add(sid)
            continue
        values = {k: counters.get(k, 0) for k in ("input", "output", "cached", "thoughts", "tool")}
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in values.values()) or values["cached"] > values["input"]:
            partial = True
            warnings.append("Invalid Gemini token counters omitted.")
            continue
        missing.discard(sid)
        flat = {"input": values["input"] - values["cached"] + values["tool"],
                "output": values["output"] + values["thoughts"],
                "cache_read": values["cached"], "cache_5m": 0, "cache_1h": 0}
        if sid in pending:
            max_flat(pending[sid][2], flat)
        else:
            model = record.get("model")
            pending[sid] = (active, model if isinstance(model, str) and model else "unknown", flat)
    for seg, model, flat in pending.values():
        add_flat(seg["by_model"].setdefault(model, empty_usage()), flat)
    if missing - pending.keys():
        partial = True
        warnings.append("Some Gemini messages have no recorded token counters; totals are incomplete.")
    warnings.append("Gemini reasoning tokens are included in output; cached tokens are included once. Costs are API-equivalent estimates, not subscription charges. Deleted history cannot be reconstructed.")
    return {"segments": segments, "warnings": list(dict.fromkeys(warnings)),
            "measurement": ("partial" if partial else "exact") if pending else "activity_only"}


def copilot_home():
    return Path(os.environ.get("TOKEN_USAGE_COPILOT_HOME") or os.environ.get("COPILOT_HOME")
                or Path.home() / ".copilot").expanduser()


def copilot_metadata(path):
    for record in iter_jsonl(path):
        data = record.get("data")
        if (record.get("type") in ("session.start", "token-usage.capture")
                and isinstance(data, dict) and isinstance(data.get("sessionId"), str)):
            return data
    return {}


def is_copilot_transcript(path):
    try:
        return bool(copilot_metadata(path))
    except (OSError, ValueError, TypeError):
        return False


class CopilotAdapter(RuntimeAdapter):
    name = "copilot"

    def iter_sessions(self, project_dir=None, warnings=None):
        root, seen = copilot_home(), set()
        paths = list((root / "session-state").glob("*/events.jsonl"))
        paths += list((root / "token-usage").glob("*.jsonl"))
        for path in paths:
            try:
                meta = copilot_metadata(path)
                sid = meta.get("sessionId")
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                cwd = (meta.get("context") or {}).get("cwd")
                if project_dir and (not cwd or Path(cwd).resolve() != Path(project_dir).resolve()):
                    continue
                yield path
            except (OSError, ValueError, TypeError) as exc:
                warn(f"skipping unreadable Copilot session {path}: {exc}", warnings)

    def locate(self, arg=None, session_id=None, project_dir=None):
        explicit = arg or (os.environ.get("TOKEN_USAGE_TRANSCRIPT") if not session_id else None)
        if explicit:
            path = Path(explicit).expanduser()
            return path if path.is_file() and is_copilot_transcript(path) else None
        if session_id:
            return next((p for p in self.iter_sessions() if self.session_id(p) == session_id), None)
        candidates = list(self.iter_sessions(project_dir or Path.cwd()))
        if not candidates and project_dir is None:
            candidates = list(self.iter_sessions())
        return max(candidates, key=lambda p: p.stat().st_mtime_ns) if candidates else None

    def session_id(self, source):
        return copilot_metadata(source).get("sessionId") or Path(source).stem

    def project(self, source):
        return (copilot_metadata(source).get("context") or {}).get("cwd") or "copilot:unknown"

    def describe(self, source):
        return str(source)

    def parse(self, source):
        sid = self.session_id(source)
        paths = [Path(source)]
        if re.fullmatch(r"[A-Za-z0-9_-]+", sid):
            for path in (copilot_home() / "token-usage" / f"{sid}.jsonl",
                         copilot_home() / "session-state" / sid / "events.jsonl"):
                if path.is_file() and path.resolve() != Path(source).resolve():
                    paths.append(path)
        import heapq
        # Both native events and the capture ledger are chronological JSONL.
        streams = [(r for r in iter_jsonl(p)
                    if r.get("type") in ("user.message", "skill.invoked", "assistant.usage", "session.shutdown"))
                   for p in paths]
        return parse_copilot_records(heapq.merge(*streams, key=lambda r: str(r.get("timestamp") or "")))


def copilot_usage(data, warnings):
    if not isinstance(data, dict) or not all(k in data for k in ("inputTokens", "outputTokens")):
        return None
    values = {k: data.get(k, 0) for k in ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")}
    if (any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in values.values())
            or values["cacheReadTokens"] + values["cacheWriteTokens"] > values["inputTokens"]):
        warnings.append("Invalid Copilot token counters omitted.")
        return None
    flat = empty_usage()
    flat.update(input=values["inputTokens"] - values["cacheReadTokens"] - values["cacheWriteTokens"],
                output=values["outputTokens"], cache_read=values["cacheReadTokens"], requests=1)
    flat["cache_1h" if data.get("cacheTtlSeconds") == 3600 else "cache_5m"] = values["cacheWriteTokens"]
    if values["cacheWriteTokens"] and data.get("cacheTtlSeconds") not in (300, 3600):
        warnings.append("Copilot cache-write lifetime is absent; API cost estimates assume the standard 5-minute rate.")
    return flat


def parse_copilot_records(records):
    segments, active, seen, warnings = [], {}, set(), []
    measured = partial = False

    def segment(record, label=OTHER_LABEL):
        seg = {"label": label, "start_ts": record.get("timestamp"), "prompt": "",
               "by_model": {}, "subagents": []}
        segments.append(seg)
        return seg

    for record in records:
        rid, kind, data = record.get("id"), record.get("type"), record.get("data")
        if not isinstance(data, dict):
            continue
        if not isinstance(rid, str) or not rid:
            partial = True
            warnings.append("Copilot event has no id; omitted because it cannot be deduplicated.")
            continue
        if rid in seen:
            continue
        seen.add(rid)
        agent = record.get("agentId") or "main"
        if not isinstance(agent, str):
            partial = True
            continue
        if kind == "user.message":
            content = data.get("content") or data.get("label") or ""
            match = re.match(r"\s*([$\/][A-Za-z0-9][A-Za-z0-9_:-]*)\b", content) if isinstance(content, str) else None
            active[agent] = segment(record, match.group(1) if match else OTHER_LABEL)
        elif kind == "skill.invoked":
            name = data.get("name")
            if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_:-]*", name):
                active[agent] = segment(record, "$" + name)
        elif kind == "assistant.usage":
            flat = copilot_usage(data, warnings)
            model = data.get("model")
            if flat is None or not isinstance(model, str) or not model:
                partial = True
                warnings.append("Some Copilot API calls have no usable model/token counters; totals are incomplete.")
                continue
            measured = True
            owner = active.get(agent) or active.get("main")
            if owner is None:
                owner = active.setdefault(agent, segment(record))
            merge_by_model(owner["by_model"], {model: flat})
            if agent != "main":
                child = next((s for s in owner["subagents"] if s["description"] == agent), None)
                if child is None:
                    child = {"type": "copilot", "description": agent, "by_model": {}, "output_tokens": 0}
                    owner["subagents"].append(child)
                merge_by_model(child["by_model"], {model: flat})
                child["output_tokens"] += flat["output"]
        elif kind == "session.shutdown" and isinstance(data.get("modelMetrics"), dict):
            totals = {}
            for seg in segments:
                merge_by_model(totals, seg["by_model"])
            for model, metric in data["modelMetrics"].items():
                if not isinstance(metric, dict):
                    partial = True
                    continue
                flat = copilot_usage(metric.get("usage"), warnings)
                requests = metric.get("requests")
                count = requests.get("count") if isinstance(requests, dict) else None
                if flat is None or isinstance(count, bool) or not isinstance(count, int) or count < 0:
                    partial = True
                    continue
                measured = True
                flat["requests"] = count
                existing = totals.get(model, empty_usage())
                # Shutdown totals survive resume. Add only usage missing from
                # captured calls/earlier shutdowns; never charge the snapshot twice.
                remainder = {k: max(0, flat[k] - existing[k]) for k in flat}
                # Shutdown metrics omit TTL. Preserve the captured split and
                # recover only writes missing from both cache buckets together.
                remainder["cache_5m"] = max(0, flat["cache_5m"] + flat["cache_1h"]
                                            - existing["cache_5m"] - existing["cache_1h"])
                remainder["cache_1h"] = 0
                if any(remainder.values()):
                    merge_by_model(segment(record)["by_model"], {model: remainder})
                    partial = True
                    warnings.append("Copilot shutdown totals recovered uncaptured usage; command, time and subagent attribution for that usage is unavailable.")
    if not measured:
        warnings.append("Copilot has no saved usage counters yet. Enable the plugin with --experimental to capture per-call usage, or finish the session for shutdown totals.")
    warnings.append("Copilot reasoning tokens are already included in output. API cost estimates are not Copilot credits or subscription charges.")
    return {"segments": segments, "warnings": list(dict.fromkeys(warnings)),
            "measurement": ("partial" if partial else "exact") if measured else "activity_only"}


# ---------------------------------------------------------------------------
# Cursor Cloud Agents (bc-… runs): usage from the Cursor Admin API.
#
# Cloud agents write nothing to the local IDE database, so the `cursor`
# runtime cannot see them. Cursor's Admin API does: POST
# /teams/filtered-usage-events returns one row per billed model call with
# `cloudAgentId`, `conversationId`, `model`, `tokenUsage` and `chargedCents`.
# `sync_cursor_cloud` pulls those rows into one local JSONL ledger per agent
# (no emails, no keys), and CursorCloudAdapter reads the ledgers offline like
# any other runtime. Cost is Cursor's own `chargedCents`, not a pricing-table
# estimate, so it reconciles with the team's usage dashboard.
# ---------------------------------------------------------------------------

CURSOR_API_BASE = "https://api.cursor.com"
CURSOR_CLOUD_KEY_ENV = "CURSOR_ADMIN_API_KEY"
CURSOR_CLOUD_USER_KEY_ENV = "CURSOR_API_KEY"
CURSOR_CLOUD_LABEL = "(cloud agent)"
CURSOR_CLOUD_DEFAULT_SINCE_DAYS = 30
CURSOR_CLOUD_OVERLAP_MS = 3 * 3600 * 1000   # events are aggregated hourly upstream
CURSOR_CLOUD_WINDOW_MS = 30 * 86400 * 1000  # stay inside the API's 30-day range
CURSOR_CLOUD_SYNC_INTERVAL_S = 900
# A sync runs inside the exclusive sync lock, so every way it can keep going
# is bounded: requests per sync (1000 events each), wall time between them,
# and the size and read time of each response body.
CURSOR_CLOUD_MAX_PAGES = 500
CURSOR_CLOUD_SYNC_DEADLINE_S = 600
CURSOR_CLOUD_MAX_RESPONSE_BYTES = 32 << 20
_CURSOR_CLOUD_ID_RE = re.compile(r"bc-[A-Za-z0-9-]{8,80}")
# Fields kept from each usage event. userEmail is deliberately dropped: the
# ledger only needs to attribute spend to an agent run, not to a person.
_CURSOR_CLOUD_EVENT_FIELDS = (
    "timestamp", "cloudAgentId", "conversationId", "automationId", "model",
    "kind", "maxMode", "requestsCosts", "isTokenBasedCall", "isChargeable",
    "isHeadless", "tokenUsage", "chargedCents", "cursorTokenFee", "product",
)


def cursor_cloud_dir():
    return Path(os.environ.get("TOKEN_USAGE_CURSOR_CLOUD_DIR")
                or ledger_dir() / "cursor-cloud").expanduser()


def _cursor_cloud_ledger(agent_id):
    if not _CURSOR_CLOUD_ID_RE.fullmatch(str(agent_id or "")):
        raise ValueError(f"not a Cursor cloud agent id: {agent_id!r}")
    return cursor_cloud_dir() / f"{agent_id}.jsonl"


def _cursor_cloud_nonregular(path):
    """The path is present and is not a regular file.

    is_file() follows a symlink, so a link to a real file looks usable.
    Ledger reads open with O_NOFOLLOW and raise; callers that would then
    abort must treat the entry as absent instead."""
    import stat
    try:
        mode = path.lstat().st_mode
    except OSError:
        return False
    return not stat.S_ISREG(mode)


def _cursor_cloud_ledgers(warnings=None):
    """Ledger files on disk, sorted. Anything else matching the glob is not a
    sync output, so it is reported and skipped rather than trusted."""
    import stat
    root = cursor_cloud_dir()
    if not root.is_dir():
        return []
    out = []
    for path in sorted(root.glob("bc-*.jsonl")):
        if not _CURSOR_CLOUD_ID_RE.fullmatch(path.stem):
            warn(f"skipping {path.name!r} in {root}: not a Cursor cloud agent id", warnings)
            continue
        try:
            regular = stat.S_ISREG(path.lstat().st_mode)
        except OSError:
            continue
        if not regular:
            warn(f"skipping {path.name!r} in {root}: not a regular file", warnings)
            continue
        out.append(path)
    return out


def _cursor_cloud_ms_to_iso(ms):
    from datetime import datetime, timezone
    try:
        value = int(str(ms))
    except (TypeError, ValueError):
        return None
    return (datetime.fromtimestamp(value / 1000, tz=timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%S.") + f"{value % 1000:03d}Z")


def _cursor_cloud_opener():
    import urllib.request

    class RefuseRedirects(urllib.request.HTTPRedirectHandler):
        # urllib copies Authorization onto the redirected request, whatever
        # its host. Declining makes every 3xx an HTTPError instead.
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    return urllib.request.build_opener(RefuseRedirects)


def _cursor_cloud_request(method, path, api_key, body=None, timeout=60):
    """One Basic-auth call to the Cursor API. The key never leaves this frame,
    and the request never leaves CURSOR_API_BASE: redirects are refused."""
    import base64
    import urllib.error
    import urllib.request
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(CURSOR_API_BASE + path, data=data, method=method)
    token = base64.b64encode(f"{api_key}:".encode()).decode()
    req.add_header("Authorization", f"Basic {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    deadline = time.monotonic() + 2 * timeout
    try:
        # The opener refuses redirects, so the key stays on CURSOR_API_BASE.
        # The body read is capped in size and time; urlopen's socket timeout
        # restarts on every chunk and would not.
        with _cursor_cloud_opener().open(req, timeout=timeout) as resp:
            return json.loads(_cursor_cloud_read_body(resp, path, deadline))
    except urllib.error.HTTPError as exc:
        detail = exc.read(200).decode("utf-8", "replace")
        raise RuntimeError(f"Cursor API {path} returned HTTP {exc.code}: {detail}") from None


def _cursor_cloud_read_body(resp, path, deadline):
    """The socket timeout restarts on every chunk, so a body trickled slowly
    enough would never time out on its own; cap both its size and read time."""
    chunks, size = [], 0
    while True:
        chunk = resp.read1(65536)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > CURSOR_CLOUD_MAX_RESPONSE_BYTES:
            raise RuntimeError(f"Cursor API {path} response is larger than "
                               f"{CURSOR_CLOUD_MAX_RESPONSE_BYTES} bytes")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Cursor API {path} took too long to send its response")
        chunks.append(chunk)


def _cursor_cloud_clean_event(ev):
    if not isinstance(ev, dict):
        return None
    agent = ev.get("cloudAgentId")
    if not isinstance(agent, str) or not _CURSOR_CLOUD_ID_RE.fullmatch(agent):
        return None
    out = {k: ev[k] for k in _CURSOR_CLOUD_EVENT_FIELDS if k in ev}
    out["type"] = "usage"
    return out


def _cursor_cloud_read_ledger(path):
    """Raises OSError when `path` exists but is not a regular file."""
    meta, events = None, []
    try:
        fd = _open_regular_fd(path, os.O_RDONLY)
    except FileNotFoundError:
        return meta, events
    fh = None
    try:
        fh = os.fdopen(fd, "r", encoding="utf-8", errors="replace")
        lines = fh.read().splitlines()
    finally:
        if fh is None:
            os.close(fd)
        else:
            fh.close()
    for line in lines:
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("type") == "agent":
            meta = rec
        elif rec.get("type") == "usage":
            events.append(rec)
    return meta, events


def _cursor_cloud_ts(ev):
    try:
        return int(str(ev.get("timestamp")))
    except (TypeError, ValueError):
        return 0


def _cursor_cloud_write_ledger(path, meta, events):
    events = sorted(events, key=_cursor_cloud_ts)
    lines = ([json.dumps(meta, sort_keys=True)] if meta else []) + [
        json.dumps(e, sort_keys=True) for e in events]
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""))


def _cursor_cloud_agent_meta(agent_id, user_key, request):
    """Name/repo/createdAt from the Cloud Agents API, when a user key is set."""
    try:
        a = request("GET", f"/v0/agents/{agent_id}", user_key)
    except (RuntimeError, OSError, ValueError):
        return None
    if not isinstance(a, dict):
        return None
    source = a.get("source") if isinstance(a.get("source"), dict) else {}
    return {"type": "agent", "id": agent_id, "name": a.get("name"),
            "repository": source.get("repository"), "createdAt": a.get("createdAt")}


def _cursor_cloud_state_path():
    return cursor_cloud_dir() / ".sync-state.json"


def _cursor_cloud_state():
    try:
        s = json.loads(_cursor_cloud_state_path().read_text(encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def _cursor_cloud_save_state(state, warnings=None):
    try:
        cursor_cloud_dir().mkdir(parents=True, exist_ok=True)
        atomic_write_text(_cursor_cloud_state_path(), json.dumps(state))
    except OSError as exc:
        warn(f"cannot write Cursor cloud sync state: {exc}", warnings)


@contextlib.contextmanager
def _cursor_cloud_lock():
    """Serialise syncs: each one is a read-modify-write of the ledgers and
    the state file. POSIX advisory lock; a no-op where fcntl is missing."""
    root = cursor_cloud_dir()
    root.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:  # Windows
        yield
        return
    with open(root / ".sync.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _cursor_cloud_autosync_enabled():
    return bool(os.environ.get(CURSOR_CLOUD_KEY_ENV)) and os.environ.get(
        "TOKEN_USAGE_CURSOR_CLOUD_AUTOSYNC", "1") not in ("0", "false", "no")


def sync_cursor_cloud(since=None, agent_id=None, api_key=None, user_key=None,
                      warnings=None, request=None, now_ms=None):
    """Pull Cloud Agent usage events into the local ledgers. Returns a summary.

    The API is the source of truth for the window it returns: every ledger
    event inside a fetched window is replaced by what the API now says, so a
    re-sync never double-counts and late hourly aggregation is picked up."""
    api_key = api_key or os.environ.get(CURSOR_CLOUD_KEY_ENV)
    if not api_key:
        raise RuntimeError(f"set {CURSOR_CLOUD_KEY_ENV} to a Cursor Team Admin API key "
                           "(read scope) to sync Cloud Agent usage")
    user_key = user_key if user_key is not None else os.environ.get(CURSOR_CLOUD_USER_KEY_ENV)
    request = request or _cursor_cloud_request
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    with _cursor_cloud_lock():
        return _sync_cursor_cloud_locked(since, agent_id, api_key, user_key,
                                         warnings, request, now_ms)


def _sync_cursor_cloud_locked(since, agent_id, api_key, user_key, warnings,
                              request, now_ms):
    state = _cursor_cloud_state()
    previous_hw = state.get("high_water_ms") if isinstance(
        state.get("high_water_ms"), int) else None
    if since:
        from datetime import datetime
        cutoff = since_cutoff(since)
        start = int(datetime.fromisoformat(
            (cutoff if "T" in cutoff else cutoff + "T00:00:00+00:00").replace("Z", "+00:00"))
            .timestamp() * 1000)
    elif agent_id is None and previous_hw is not None:
        start = previous_hw - CURSOR_CLOUD_OVERLAP_MS
    else:
        start = now_ms - CURSOR_CLOUD_DEFAULT_SINCE_DAYS * 86400 * 1000
    fetched = {}
    windows = []
    sent = 0
    deadline = time.monotonic() + CURSOR_CLOUD_SYNC_DEADLINE_S
    lo = start
    # Any abort below raises before a ledger is touched: a partial fetch would
    # otherwise replace each agent's window with a truncated one.
    while lo <= now_ms:
        hi = min(lo + CURSOR_CLOUD_WINDOW_MS - 1, now_ms)
        windows.append((lo, hi))
        page, previous = 1, None
        while True:
            if sent >= CURSOR_CLOUD_MAX_PAGES:
                raise RuntimeError(
                    f"Cursor API usage sync stopped after {sent} pages; "
                    "use a narrower --since or --agent")
            if sent and time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Cursor API usage sync passed its {CURSOR_CLOUD_SYNC_DEADLINE_S}s "
                    "deadline; use a narrower --since or --agent")
            body = {"startDate": lo, "endDate": hi, "page": page, "pageSize": 1000,
                    "cloudAgentId": agent_id or "*"}
            resp = request("POST", "/teams/filtered-usage-events", api_key, body)
            sent += 1
            resp = resp if isinstance(resp, dict) else {}
            events = resp.get("usageEvents")
            events = events if isinstance(events, list) else []
            for ev in events:
                clean = _cursor_cloud_clean_event(ev)
                if clean is not None and (agent_id is None or clean["cloudAgentId"] == agent_id):
                    fetched.setdefault(clean["cloudAgentId"], []).append(clean)
            pagination = resp.get("pagination")
            if (not isinstance(pagination, dict) or pagination.get("hasNextPage") is not True
                    or not events):
                break
            if events == previous:
                raise RuntimeError(
                    f"Cursor API returned the same page twice (page {page}); "
                    "not trusting its pagination")
            previous = events
            page += 1
        lo = hi + 1

    def in_window(ev):
        ts = _cursor_cloud_ts(ev)
        return any(a <= ts <= b for a, b in windows)

    existing = {p.stem for p in _cursor_cloud_ledgers(warnings)}
    written = 0
    failed = False
    # Only agents the API returned rows for have their window replaced: an
    # empty or truncated answer must never erase usage already on disk.
    for aid in sorted(set(fetched) | existing):
        path = _cursor_cloud_ledger(aid)
        new = fetched.get(aid)
        # One agent's unreadable or unwritable ledger must not stop the rest.
        try:
            meta, events = _cursor_cloud_read_ledger(path)
            if meta is None and user_key:
                meta = _cursor_cloud_agent_meta(aid, user_key, request)
                if meta is not None and not new:
                    _cursor_cloud_write_ledger(path, meta, events)
            if not new:
                continue
            kept = [e for e in events if not in_window(e)]
            _cursor_cloud_write_ledger(path, meta, kept + new)
        except OSError as exc:
            warn(f"skipping Cursor cloud ledger {path.name!r}: {exc}", warnings)
            failed = failed or bool(new)
            continue
        written += len(new)
    if agent_id is None:
        # The incremental cursor only moves when this fetch covered everything
        # since the previous one; a narrower --since must not skip the gap,
        # and neither may an agent whose fetched events were not stored.
        if not failed and (previous_hw is None or start <= previous_hw):
            state["high_water_ms"] = now_ms
        state["last_sync_ms"] = now_ms
    _cursor_cloud_save_state(state, warnings)
    return {"agents": sorted(fetched), "events": written,
            "window": [_cursor_cloud_ms_to_iso(start), _cursor_cloud_ms_to_iso(now_ms)]}


def _cursor_cloud_maybe_autosync(warnings=None):
    """Refresh ledgers before a scan when a key is configured and the last
    sync is stale. Offline (no key, or TOKEN_USAGE_CURSOR_CLOUD_AUTOSYNC=0) the
    adapter just reads whatever ledgers exist."""
    if not _cursor_cloud_autosync_enabled():
        return
    try:
        interval = float(os.environ.get("TOKEN_USAGE_CURSOR_CLOUD_SYNC_INTERVAL",
                                        CURSOR_CLOUD_SYNC_INTERVAL_S))
    except ValueError:
        interval = CURSOR_CLOUD_SYNC_INTERVAL_S
    api_key = os.environ.get(CURSOR_CLOUD_KEY_ENV)
    user_key = os.environ.get(CURSOR_CLOUD_USER_KEY_ENV)
    # The throttle check, last_attempt_ms write, and fetch must share the
    # sync lock: otherwise two reports can both pass the interval and a
    # stale last_attempt write can roll back a newer high_water_ms.
    with _cursor_cloud_lock():
        state = _cursor_cloud_state()
        now_ms = int(time.time() * 1000)
        # A failed attempt counts too, so a bad key or a 429 is not retried on
        # every scan of the same dashboard render.
        last = max((v for v in (state.get("last_sync_ms"), state.get("last_attempt_ms"))
                    if isinstance(v, int)), default=None)
        if last is not None and now_ms - last < interval * 1000:
            return
        state["last_attempt_ms"] = now_ms
        _cursor_cloud_save_state(state, warnings)
        try:
            _sync_cursor_cloud_locked(
                since=None, agent_id=None, api_key=api_key, user_key=user_key,
                warnings=warnings, request=_cursor_cloud_request, now_ms=now_ms)
        except (RuntimeError, OSError, ValueError) as exc:
            warn(f"Cursor cloud usage sync failed; reading cached ledgers: {exc}", warnings)


def _cursor_cloud_flat(token_usage):
    """Flatten Admin API tokenUsage to the shared report buckets.

    cacheWriteTokens is a TTL-less cache write, the same kind of counter
    Codex stores as cache_write_input_tokens and the Cursor IDE adapter
    reads as cacheWriteTokens. Those adapters both put undifferentiated
    writes in cache_5m (cache_1h is only used when a 1-hour TTL is known).
    The Admin API does not expose a TTL, so the write lands in cache_5m.
    Cost for this runtime still comes from chargedCents, not the 5m rate.
    """
    if not isinstance(token_usage, dict):
        return None
    vals = {}
    for src, dst in (("inputTokens", "input"), ("outputTokens", "output"),
                     ("cacheReadTokens", "cache_read"), ("cacheWriteTokens", "cache_5m")):
        v = token_usage.get(src, 0)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            return None
        vals[dst] = int(v)
    vals["cache_1h"] = 0
    return vals


def parse_cursor_cloud_ledger(path):
    """Segments (one per conversation) with tokens and Cursor-charged USD."""
    meta, events = _cursor_cloud_read_ledger(Path(path))
    warnings, segments, by_conv = [], [], {}
    partial = False
    name = (meta or {}).get("name") or ""
    for ev in sorted(events, key=_cursor_cloud_ts):
        iso = _cursor_cloud_ms_to_iso(ev.get("timestamp"))
        # One segment per conversation per local day, so day rollups bill each
        # call on the day it happened.
        conv = (ev.get("conversationId") or "(no conversation)", _local_day(iso))
        seg = by_conv.get(conv)
        if seg is None:
            label = (f"automation:{ev['automationId']}" if ev.get("automationId")
                     else CURSOR_CLOUD_LABEL)
            seg = {"label": label, "start_ts": iso,
                   "prompt": str(name)[:120], "by_model": {}, "subagents": [],
                   "charged_by_model": {}}
            by_conv[conv] = seg
            segments.append(seg)
        model = str(ev.get("model") or "unknown")
        bucket = seg["by_model"].setdefault(model, empty_usage())
        flat = _cursor_cloud_flat(ev.get("tokenUsage"))
        if flat is None:
            partial = True
            bucket["requests"] += 1
        else:
            add_flat(bucket, flat)
        cents = ev.get("chargedCents")
        if isinstance(cents, bool) or not isinstance(cents, (int, float)):
            # Fall back to the model cost Cursor reported, else count it as unknown.
            cents = (ev.get("tokenUsage") or {}).get("totalCents")
            if isinstance(cents, bool) or not isinstance(cents, (int, float)):
                partial = True
                cents = 0
        charged = seg["charged_by_model"]
        charged[model] = charged.get(model, 0.0) + cents / 100.0
    if partial:
        warnings.append("Some Cursor cloud usage events carried no token counts or charge; "
                        "totals for those calls are incomplete.")
    if any(e.get("kind") == "Credit" for e in events):
        warnings.append("Some Cursor cloud usage was paid from a credit grant "
                        "(chargedCents 0); cost shows what was billed, not list price.")
    if not events:
        warnings.append("No usage events recorded for this cloud agent yet "
                        "(the Admin API aggregates hourly; sync again later).")
    return {"segments": segments, "warnings": warnings,
            "measurement": "partial" if partial else "exact", "meta": meta}


class CursorCloudAdapter(RuntimeAdapter):
    """Cursor Cloud Agent runs, from ledgers synced off the Cursor Admin API."""

    name = "cursor-cloud"

    def iter_sessions(self, project_dir=None, warnings=None):
        _cursor_cloud_maybe_autosync(warnings)
        yield from _cursor_cloud_ledgers(warnings)

    def locate(self, arg=None, session_id=None, project_dir=None):
        wanted = (str(session_id).strip() if session_id else
                  str(arg).strip() if arg else None)
        if wanted:
            path = Path(wanted).expanduser()
            if path.suffix == ".jsonl":
                # A symlink, directory or FIFO must not be opened: the reader
                # refuses to follow it and the command would abort on OSError.
                if _cursor_cloud_nonregular(path):
                    return None
                if path.is_file():
                    return path
            match = _CURSOR_CLOUD_ID_RE.search(wanted)
            if not match:
                return None
            path = _cursor_cloud_ledger(match.group(0))
            if _cursor_cloud_nonregular(path):
                return None
            if _cursor_cloud_autosync_enabled():
                if path.is_file():
                    _cursor_cloud_maybe_autosync()
                else:
                    try:
                        sync_cursor_cloud(agent_id=match.group(0))
                    except (RuntimeError, OSError, ValueError) as exc:
                        warn(f"Cursor cloud usage sync failed: {exc}")
            return path if path.is_file() else None
        paths = list(self.iter_sessions())
        return max(paths, key=lambda p: p.stat().st_mtime_ns) if paths else None

    def parse(self, source):
        return parse_cursor_cloud_ledger(source)

    def session_id(self, source):
        return Path(source).stem

    def project(self, source):
        meta, _ = _cursor_cloud_read_ledger(Path(source))
        repo = (meta or {}).get("repository")
        if isinstance(repo, str) and repo.strip():
            parsed = urllib.parse.urlsplit(repo.strip() if "://" in repo else "//" + repo.strip())
            path = re.sub(r"\.git$", "", parsed.path.strip("/"))
            if path:
                return path
        return "cursor-cloud"

    def describe(self, source):
        return Path(source).name


def check_cursor_cloud_root(warnings=None):
    root = cursor_cloud_dir()
    if _cursor_cloud_ledgers(warnings):
        return None
    hint = ("" if os.environ.get(CURSOR_CLOUD_KEY_ENV) else
            f"; set {CURSOR_CLOUD_KEY_ENV} (Cursor Team Admin API key) and run "
            "`token_usage.py cursor-cloud-sync`")
    warn(f"no Cursor cloud agent ledgers under {root}{hint}", warnings)
    return str(root)


def check_adapter_root(adapter, warnings=None):
    if adapter.name == "cursor":
        return check_cursor_root(warnings)
    if adapter.name == "codex":
        return check_codex_root(warnings)
    if adapter.name == "cursor-cloud":
        return check_cursor_cloud_root(warnings)
    if adapter.name == "gemini":
        home = gemini_home()
        if (home / "tmp").is_dir() or any(p.is_dir() for p in home.glob("antigravity*/brain")):
            return None
        root = home / "tmp"
    else:
        root = copilot_home()
    if root.is_dir():
        return None
    warn(f"no readable {adapter.name} sessions under {root}", warnings)
    return str(root)


def session_not_found(adapter):
    if adapter.name == "cursor":
        return CURSOR_CLI_SESSION_NOT_FOUND
    return f"token-usage: no {adapter.name.title()} session found; pass a transcript path"


_RUNTIME_ADAPTERS = {
    "claude": ClaudeAdapter(),
    "cursor": CursorAdapter(),
    "codex": CodexAdapter(),
    "gemini": GeminiAdapter(),
    "copilot": CopilotAdapter(),
    "cursor-cloud": CursorCloudAdapter(),
}

# Runtimes `auto` never picks: cursor-cloud reads a remote billing API, so it
# must be asked for by name rather than chosen (and synced) implicitly.
_AUTO_SKIP = ("claude", "cursor", "cursor-cloud")


def get_runtime_adapter(name):
    """Return the adapter for a runtime name (`claude`, …)."""
    try:
        return _RUNTIME_ADAPTERS[name]
    except KeyError:
        raise ValueError(f"unknown runtime {name!r}") from None


RUNTIME_CHOICES = (*_RUNTIME_ADAPTERS, "auto")

_DEFAULT_MEASUREMENT = {name: "exact" if name == "claude" else "activity_only" for name in _RUNTIME_ADAPTERS}


def measurement_for_adapter(adapter, parsed):
    """Canonical measurement when the adapter parse omits or nulls the field."""
    value = parsed.get("measurement") if isinstance(parsed, dict) else None
    if value:
        return value
    return _DEFAULT_MEASUREMENT[adapter.name]


def _validate_runtime_name(name):
    if name not in RUNTIME_CHOICES:
        sys.exit(f"token-usage: invalid --runtime {name!r} — "
                 f"use one of: {', '.join(RUNTIME_CHOICES)}")


def check_cursor_root(warnings=None):
    """Like check_projects_root, for Cursor's User data directory."""
    root = cursor_user_dir()
    db = root / "globalStorage" / "state.vscdb"
    ledger = cursor_ledger_root()
    if (db.is_file() and os.access(db, os.R_OK)) or (
            ledger.is_dir() and os.access(ledger, os.R_OK | os.X_OK)):
        return None
    warn(f"no readable Cursor session data at {root}", warnings)
    return str(root)


def apply_measurement_costs(data, measurement):
    """Activity-only sessions count turns but never carry priced totals."""
    if measurement != "activity_only":
        return data
    for agg in data["by_label"].values():
        agg["cost_usd"] = None
        for row in agg.get("models", []):
            row["cost_usd"] = None
        for row in agg.get("agents", []):
            row["cost_usd"] = None
    data["total"]["cost_usd"] = None
    data["total"]["cache_savings_usd"] = None
    for seg in data.get("segments", []):
        seg["cost_usd"] = None
    return data


def _adapter_source_cache_key(adapter, source):
    """Stable identity + freshness for adapter summary caches."""
    if isinstance(source, CursorSession):
        if source.source == "hook_ledger" and source.ledger_path:
            p = source.ledger_path
            return f"{adapter.name}:hook:{source.composer_id}:{p}"
        if source.source == "cloud_export" and source.export_path:
            p = source.export_path
            return f"{adapter.name}:export:{p}"
        if source.db_path:
            return f"{adapter.name}:sqlite:{source.composer_id}:{source.db_path}"
        return f"{adapter.name}:{source.composer_id}:{source.source}"
    return f"{adapter.name}:{source}"


def _adapter_source_stat(adapter, source):
    if isinstance(source, CursorSession):
        if source.source == "hook_ledger" and source.ledger_path:
            return source.ledger_path.stat()
        if source.source == "cloud_export" and source.export_path:
            return source.export_path.stat()
        if source.db_path and source.db_path.is_file():
            return source.db_path.stat()
    path = Path(source) if not isinstance(source, Path) else source
    return path.stat()


def _segments_by_day(segments, pricing, measurement):
    by_day, charged_by_day = {}, {}
    for seg in segments:
        day = _local_day(seg.get("start_ts"))
        models = seg["by_model"]
        merge_by_model(by_day.setdefault(day, {}), models)
        charged_by_day[day] = merge_charged(charged_by_day.get(day, {}),
                                            seg.get("charged_by_model"))
    out = {}
    for day, models in by_day.items():
        cost = billed_cost(models, pricing, charged_by_day.get(day))
        if measurement == "activity_only":
            cost = None
        out[day] = {"usage": sum_buckets(models), "cost_usd": cost}
    return out


def summarize_adapter_source(adapter, source, pricing, warnings=None):
    """One adapter session -> the same summary shape corpus scans expect."""
    warnings = warnings if warnings is not None else []
    parsed = adapter.parse(source)
    for w in parsed.get("warnings") or []:
        if w not in warnings:
            warnings.append(w)
    measurement = measurement_for_adapter(adapter, parsed)
    segments = parsed.get("segments") or []
    if not segments:
        raise UnreadableTranscript("no measurable activity")
    data = aggregate(segments, pricing)
    data = apply_measurement_costs(data, measurement)
    st = _adapter_source_stat(adapter, source)
    path = adapter.describe(source)
    sid = adapter.session_id(source) if hasattr(adapter, "session_id") else path
    first_ts = next((s["start_ts"] for s in segments if s.get("start_ts")), None)
    return {
        "version": INDEX_VERSION,
        "path": path,
        "session_id": sid,
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "pricing": pricing_fingerprint(pricing),
        "runtime": adapter.name,
        "measurement": measurement,
        "project": adapter.project(source),
        "first_ts": first_ts,
        "by_label": {label: {"usage": agg["usage"], "cost_usd": agg["cost_usd"],
                             "invocations": agg["invocations"],
                             "unpriced": bool(unpriced_models(
                                 agg["by_model"], pricing, agg.get("charged_by_model")))}
                     for label, agg in data["by_label"].items()},
        "by_model": data["total"]["by_model"],
        **({"charged_by_model": data["total"]["charged_by_model"]}
           if "charged_by_model" in data["total"] else {}),
        "total": {"usage": data["total"]["usage"],
                  "cost_usd": data["total"]["cost_usd"]},
        "by_day": _segments_by_day(segments, pricing, measurement),
        "by_minute": _cost_by_minute(
            segments, {} if measurement == "activity_only" else pricing, first_ts),
    }


def cached_adapter_summary(adapter, source, pricing, warnings=None):
    import hashlib
    global _CACHE_WRITE_WARNED
    key = _adapter_source_cache_key(adapter, source)
    cache_file = (index_dir() / adapter.name
                  / (hashlib.sha1(key.encode()).hexdigest() + ".json"))
    st = _adapter_source_stat(adapter, source)
    # Codex parent reports include independently growing child rollouts. A
    # parent-only stat cannot validate that cache; recompute the family.
    if cache_file.exists() and adapter.name not in ("codex", "gemini", "copilot", "cursor-cloud"):
        try:
            c = json.loads(cache_file.read_text(encoding="utf-8", errors="replace"))
            if (isinstance(c, dict) and c.get("version") == INDEX_VERSION
                    and c.get("mtime_ns") == st.st_mtime_ns
                    and c.get("size") == st.st_size
                    and c.get("pricing") == pricing_fingerprint(pricing)):
                return c, True
        except (ValueError, OSError):
            # Unreadable or malformed cache is a miss: recompute the summary
            # rather than failing the scan.
            pass
    s = summarize_adapter_source(adapter, source, pricing, warnings)
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(cache_file, json.dumps(s))
    except OSError as e:
        message = f"cannot write summary cache {cache_file.parent}: {e}"
        if not _CACHE_WRITE_WARNED:
            _CACHE_WRITE_WARNED = True
            warn(message)
        if warnings is not None and message not in warnings:
            warnings.append(message)
    return s, False


def iter_adapter_summaries(adapter, pricing, cutoff=None, project=None, exclude=None,
                           progress=False, skipped=None, warnings=None,
                           project_dir=None):
    """Yield cached_adapter_summary() for every session the adapter discovers.

    `project` is a substring filter on the project slug — the same rule
    iter_summaries applies for Claude — and `project_dir` is the discovery
    hint, a real filesystem path. They were one argument, so `--project
    my-repo` was handed to the adapter as a path, matched no workspace, and
    every Cursor corpus query with a project filter came back empty."""
    parsed = 0
    saw_any = False
    for source in adapter.iter_sessions(project_dir=project_dir, warnings=warnings):
        saw_any = True
        try:
            s, hit = cached_adapter_summary(adapter, source, pricing, warnings)
        except (OSError, ValueError, AttributeError, RecursionError) as e:
            desc = adapter.describe(source)
            warn(f"skipping unreadable {adapter.name} session {desc}: {e}")
            if skipped is not None:
                skipped.append(desc)
            continue
        if progress and not hit:
            parsed += 1
            if parsed % 25 == 0:
                print(f"token-usage: parsed {parsed} sessions…", file=sys.stderr)
        if exclude and s["path"] == exclude:
            continue
        if cutoff and _before_cutoff(s["first_ts"], cutoff):
            continue
        if project and project not in s["project"]:
            continue
        yield s
    if not saw_any and adapter.name == "cursor":
        root = cursor_user_dir()
        db = root / "globalStorage" / "state.vscdb"
        if not db.is_file():
            warn(f"Cursor database not found at {db}", warnings)


def _corpus_has_claude_sessions():
    root = projects_dir()
    if not root.is_dir() or not os.access(root, os.R_OK | os.X_OK):
        return False
    for path in sorted(root.glob("*/*.jsonl")):
        try:
            if path.stat().st_size and _has_entries(path):
                return True
        except OSError:
            continue
    return False


def _corpus_has_cursor_sessions(project_dir=None, warnings=None):
    """True when the Cursor corpus has anything to read (an `auto` probe)."""
    import sqlite3
    adapter = get_runtime_adapter("cursor")
    try:
        for _ in adapter.iter_sessions(project_dir=project_dir, warnings=warnings):
            return True
    except (OSError, ValueError, sqlite3.Error) as exc:
        # A probe, not a query: an unreadable Cursor corpus must answer
        # "nothing to read here" and leave a valid Claude scan working.
        warn(f"ignoring unreadable Cursor corpus: {exc}", warnings)
    return False


def resolve_runtime(name, transcript_arg=None, project_dir=None, warnings=None):
    """Pick one adapter for a single-session command (report/json/insights)."""
    _validate_runtime_name(name)
    if name == "auto":
        if transcript_arg and is_copilot_transcript(Path(transcript_arg)):
            return get_runtime_adapter("copilot"), "copilot"
        if transcript_arg and is_gemini_transcript(Path(transcript_arg)):
            return get_runtime_adapter("gemini"), "gemini"
        if transcript_arg and is_codex_transcript(Path(transcript_arg)):
            return get_runtime_adapter("codex"), "codex"
        claude = None
        cursor = None
        # A selector the Cursor adapter rejects is an answer ("not a Cursor
        # session"), not a crash: under auto it only becomes the user's error
        # when the Claude side found nothing either — and then as the
        # adapter's own message, never as a traceback.
        selector_error = []

        def locate_cursor():
            try:
                return get_runtime_adapter("cursor").locate(
                    transcript_arg, project_dir=project_dir)
            except CursorExplicitSelectorError as exc:
                selector_error.append(str(exc))
                return None

        if transcript_arg:
            p = Path(transcript_arg)
            if p.suffix.lower() == ".jsonl":
                claude = locate_transcript(transcript_arg, project_dir=project_dir)
            elif p.suffix.lower() == ".json" and p.is_file():
                cursor = locate_cursor()
            else:
                claude = locate_transcript(transcript_arg, project_dir=project_dir)
                cursor = locate_cursor()
        else:
            claude = locate_transcript(transcript_arg, project_dir=project_dir)
            cursor = locate_cursor()
        native = ([a for a in _RUNTIME_ADAPTERS.values()
                   if a.name not in _AUTO_SKIP and a.locate(project_dir=project_dir)]
                  if not transcript_arg else [])
        if native and len(native) + bool(claude) + bool(cursor) > 1:
            sys.exit("token-usage: --runtime auto is ambiguous; pass an explicit --runtime")
        if native:
            return native[0], native[0].name
        if claude and cursor:
            sys.exit("token-usage: --runtime auto is ambiguous — both Claude and "
                     "Cursor sessions match; pass --runtime claude or cursor")
        if cursor:
            return get_runtime_adapter("cursor"), "cursor"
        if not claude and selector_error:
            sys.exit(selector_error[0])
        return get_runtime_adapter("claude"), "claude"
    return get_runtime_adapter(name), name


def resolve_runtime_corpus(name, project_dir=None, warnings=None):
    """Pick one adapter for corpus scans (history/top_consumers/window insights)."""
    _validate_runtime_name(name)
    if name != "auto":
        return get_runtime_adapter(name), name
    has_claude = _corpus_has_claude_sessions()
    has_cursor = _corpus_has_cursor_sessions(project_dir=project_dir,
                                             warnings=warnings)
    native = [a for a in _RUNTIME_ADAPTERS.values() if a.name not in _AUTO_SKIP
              and next(a.iter_sessions(project_dir), None) is not None]
    if native and len(native) + has_claude + has_cursor > 1:
        sys.exit("token-usage: --runtime auto is ambiguous; pass an explicit --runtime")
    if native:
        return native[0], native[0].name
    if has_claude and has_cursor:
        sys.exit("token-usage: --runtime auto is ambiguous — both Claude and "
                 "Cursor corpora have sessions; pass --runtime claude or cursor")
    if has_cursor:
        return get_runtime_adapter("cursor"), "cursor"
    return get_runtime_adapter("claude"), "claude"


def budget_from_env(warnings=None):
    """Session budget from TOKEN_USAGE_BUDGET_USD, or None when unset/unparseable.
    Shared by the CLI, the Stop hook and the MCP server so all three read the
    variable the same way. Unset is silent; a value that isn't a number — or
    isn't greater than zero — is a typo worth reporting (see warn())."""
    raw = os.environ.get("TOKEN_USAGE_BUDGET_USD")
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        warn(f"ignoring TOKEN_USAGE_BUDGET_USD={raw!r} — not a number", warnings)
        return None
    if not math.isfinite(value) or value <= 0:
        # 0, a negative value and NaN all parsed fine and then silently
        # switched the hook's nudge and insights rule 6 off, leaving the user
        # believing budget monitoring was armed.
        warn(f"ignoring TOKEN_USAGE_BUDGET_USD={raw!r} — must be > 0", warnings)
        return None
    return value


def resolve_transcript(arg):
    t, via = locate_transcript_with_source(arg)
    if t:
        return t
    if via == "explicit":
        # A path *was* passed, so "pass a path" is the wrong advice: the file
        # is simply not there (typo, stale path, wrong machine).
        sys.exit(f"token-usage: transcript not found: {arg}")
    if via == "env":
        sys.exit(f"token-usage: TOKEN_USAGE_TRANSCRIPT is set to "
                 f"{os.environ.get('TOKEN_USAGE_TRANSCRIPT')} but that file does not exist")
    sys.exit("token-usage: no transcript found — pass a path to a session .jsonl file")


def _hook_payload():
    """The hook payload as a dict, or None when stdin does not hold one.

    Read as BYTES and decoded here rather than by sys.stdin's locale-dependent
    wrapper. Hook payloads are JSON, i.e. UTF-8 by definition, so a
    POSIX-locale launchd/cron/container run must still understand an accented
    transcript path; and an undecodable byte raises UnicodeDecodeError — a
    ValueError, but NOT a json.JSONDecodeError — which used to escape the
    guard here exactly the way AttributeError/TypeError did.

    Well-formed JSON that isn't a hook payload gets no further either: `null`,
    a list or a bare string all parse, and .get() on them raised outside the
    guarded body below."""
    try:
        raw = sys.stdin.buffer.read()
    except (AttributeError, ValueError, OSError):
        # No binary stdin (a StringIO stand-in) or an unreadable one.
        try:
            raw = sys.stdin.read().encode("utf-8", "replace")
        except (ValueError, OSError):
            return None
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, RecursionError):  # malformed JSON — never block Claude Code on it
        return None
    return payload if isinstance(payload, dict) else None


def _hook_warn(message):
    """warn() that cannot itself raise — stderr may be an ASCII stream, and a
    diagnostic must never become the traceback it was reporting."""
    try:
        warn(message)
    except Exception:  # noqa: BLE001, S110 — nothing left to report it with
        pass


def _prior_budget_multiple(ledger):
    """How many budget multiples this session has already been nudged about."""
    if not ledger.exists():
        return 0
    try:
        prior = json.loads(ledger.read_text(encoding="utf-8", errors="replace"))
    except (ValueError, OSError):
        return 0
    if not isinstance(prior, dict):
        return 0
    pm = prior.get("budget_notified_multiple")
    if isinstance(pm, (int, float)) and not isinstance(pm, bool):
        return int(pm) if math.isfinite(pm) else 0
    return 1 if prior.get("budget_notified") else 0   # 0.2.x ledgers: bool only


def _write_ledger(ledger, data, point_latest=True):
    root = ledger_dir()
    root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(ledger, json.dumps(data, indent=1))
    if not point_latest:
        return
    link_tmp = root / f".latest.{os.getpid()}.tmp"
    try:
        link_tmp.symlink_to(ledger)
        link_tmp.replace(root / "latest.json")
    except OSError:
        link_tmp.unlink(missing_ok=True)


def run_hook(runtime="claude"):
    """Stop/SubagentStop entry point: exit 0 for ANY stdin bytes, and write
    nothing to stdout but the hook protocol's own JSON. A non-zero exit or a
    traceback here breaks the user's session, so no exception class may
    escape — not even from the diagnostics."""
    try:
        rc = _run_hook(_hook_payload(), runtime=runtime)
        _flush_stdout()
        return rc
    except Exception as e:  # noqa: BLE001 — a hook must never break the session
        _hook_warn(f"hook: {type(e).__name__}: {e}")
        return 0


def _flush_stdout():
    """Flush stdout here, where a failure can still be handled.

    print() only buffers; CPython flushes sys.stdout at interpreter shutdown,
    long after `return 0`, and a reader that has closed the pipe turned a
    successful hook into rc=120 plus "Exception ignored on flushing
    sys.stdout". Pointing the fd at /dev/null drops the undeliverable buffer
    so that second flush cannot fail."""
    try:
        sys.stdout.flush()
    except OSError:
        try:
            fd = os.open(os.devnull, os.O_WRONLY)
            os.dup2(fd, sys.stdout.fileno())
            os.close(fd)
            sys.stdout.flush()
        except (OSError, ValueError, AttributeError):
            pass


def _run_hook(payload, runtime="claude"):
    if payload is None:
        return 0
    is_antigravity = (
        ("transcriptPath" in payload or "conversationId" in payload)
        and "transcript_path" not in payload
    )
    if is_antigravity and runtime == "claude":
        runtime = "gemini"
    transcript = payload.get("transcript_path")
    if transcript is None and is_antigravity:
        transcript = payload.get("transcriptPath")
    raw_sid = payload.get("session_id")
    if raw_sid is None and is_antigravity:
        raw_sid = payload.get("conversationId")
    session_id = re.sub(r"[^A-Za-z0-9_-]", "", str(raw_sid if raw_sid is not None else "unknown")) or "unknown"
    # A non-string transcript_path is not a path: Path() would raise TypeError.
    if not isinstance(transcript, str) or not transcript or not Path(transcript).exists():
        if is_antigravity or runtime == "gemini":
            print("{}")
        return 0
    transcript = Path(transcript)
    if runtime == "claude" and "subagents" in transcript.parts and transcript.name != f"{session_id}.jsonl":
        # SubagentStop delivers the subagent's own sidechain transcript; find
        # the owning session transcript and re-aggregate the whole session.
        main = next((p / f"{session_id}.jsonl" for p in transcript.parents
                     if (p / f"{session_id}.jsonl").is_file()), None)
        if main is None:
            return 0  # never ledger sidechain-only data under the session id
        transcript = main
    is_subagent_stop = payload.get("hook_event_name") == "SubagentStop"
    if runtime in ("codex", "gemini"):
        parsed = get_runtime_adapter(runtime).parse(transcript)
        data = apply_measurement_costs(aggregate(parsed["segments"], load_pricing()), parsed["measurement"])
        data.update(runtime=runtime, measurement=parsed["measurement"], warnings=parsed["warnings"])
    else:
        data = aggregate(parse_session(transcript), load_pricing())
    data["session_id"] = session_id
    data["transcript_path"] = str(transcript)
    ledger = ledger_dir() / (f"{runtime}-{session_id}.json" if runtime != "claude" else f"{session_id}.json")

    prior_multiple = _prior_budget_multiple(ledger)
    limit = budget_from_env()
    cost = data["total"]["cost_usd"]
    priced = cost is not None and math.isfinite(cost)
    multiple = int(cost // limit) if (limit and priced) else 0
    # Parallel SubagentStop hooks race the ledger read-modify-write, so
    # only the (serial) Stop hook fires nudges and advances the counter.
    fire = multiple > prior_multiple and not is_subagent_stop
    notified = multiple if fire else prior_multiple
    data["budget_notified"] = notified >= 1
    data["budget_notified_multiple"] = notified

    try:
        # latest.json is the Claude Code statusline fallback, so only Claude
        # ledgers may repoint it (issue #18): a Codex turn must not surface
        # in the Claude statusline.
        _write_ledger(ledger, data, point_latest=runtime == "claude")
    except Exception as e:  # noqa: BLE001 — a broken ledger must not break the session
        # stdout is the hook protocol, so the only channel left is stderr:
        # silence here means the budget nudge is dead with no way to find out.
        _hook_warn(f"hook: ledger update failed: {e}")
    if fire:
        # The nudge is the plugin's headline feature: it is emitted even when
        # the ledger write failed, as long as it could still be computed.
        top = "—"
        if data["by_label"]:
            top = max(data["by_label"].items(),
                      key=lambda kv: kv[1]["cost_usd"] or 0)[0]
        passed = (f"{multiple}× your ${limit:.2f} budget" if multiple >= 2
                  else f"your ${limit:.2f} budget")
        # ensure_ascii (the default) keeps this printable on an ASCII stdout.
        print(json.dumps({"systemMessage":
            f"token-usage: session estimate ${cost:.2f} has passed "
            f"{passed} — top consumer: {top}"}))
    elif is_antigravity or runtime == "gemini":
        print("{}")
    return 0


def _add_runtime_arg(parser):
    parser.add_argument("--runtime", choices=RUNTIME_CHOICES,
                        default=os.environ.get("TOKEN_USAGE_RUNTIME", "claude"),
                        help="which agent runtime to read (default: claude)")


def run_live(transcript=None, runtime="claude", interval=2.0, iterations=None,
             show_agents=False, show_models=False, warnings=None, output=None,
             output_stream=None, flush_fn=None, sleep_fn=None, clock_fn=None,
             isatty_fn=None, project_dir=None):
    """Poll session aggregates and render the report table until iterations or Ctrl-C."""
    if interval <= 0:
        raise ValueError("interval must be > 0")
    if iterations is not None and iterations <= 0:
        raise ValueError("iterations must be positive when supplied")

    if output is None:
        stream = output_stream if output_stream is not None else sys.stdout

        def output(text):
            stream.write(text)
            if flush_fn is not None:
                flush_fn()
            else:
                stream.flush()
    if sleep_fn is None:
        sleep_fn = time.sleep
    if clock_fn is None:
        def clock_fn():
            from datetime import datetime, timezone
            return datetime.now(timezone.utc)
    if isatty_fn is None:
        def isatty_fn():
            return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

    if warnings is None:
        warnings = []
    pricing = load_pricing(warnings)
    adapter, runtime_name = resolve_runtime(
        runtime, transcript_arg=transcript, project_dir=project_dir, warnings=warnings)

    done = 0
    while iterations is None or done < iterations:
        frame_parts = []
        if done > 0:
            if isatty_fn():
                frame_parts.append(LIVE_CLEAR)
            else:
                ts = clock_fn().strftime("%Y-%m-%dT%H:%M:%SZ")
                frame_parts.append(f"\n--- {ts} ---\n")

        data = _session_aggregate(adapter, runtime_name, transcript, pricing, warnings)
        frame_parts.append(
            render_report(data, show_agents=show_agents, show_models=show_models) + "\n"
        )
        output("".join(frame_parts))
        _dedupe_warnings_in_place(warnings)

        done += 1
        if iterations is not None and done >= iterations:
            break
        sleep_fn(interval)


def _session_aggregate(adapter, runtime_name, transcript_arg, pricing, warnings):
    """Parse one session and return (aggregate dict, measurement, path label)."""
    if adapter.name == "claude":
        transcript = resolve_transcript(transcript_arg)
        parsed = {"segments": parse_session(transcript), "measurement": "exact",
                  "warnings": []}
        path_label = str(transcript)
    else:
        try:
            source = adapter.locate(transcript_arg)
        except CursorExplicitSelectorError as e:
            sys.exit(str(e))
        if source is None:
            sys.exit(session_not_found(adapter))
        parsed = adapter.parse(source)
        path_label = adapter.describe(source)
    for w in parsed.get("warnings") or []:
        if w not in warnings:
            warnings.append(w)
    measurement = measurement_for_adapter(adapter, parsed)
    data = aggregate(parsed["segments"], pricing)
    data = apply_measurement_costs(data, measurement)
    data["transcript_path"] = path_label
    # Same rule the MCP session payload follows: a default Claude run predates
    # runtimes and keeps the shape it always had, which is also what the README
    # promises ("the CLI's JSON shapes plus transcript, resolved_via and
    # warnings" — so warnings is the MCP envelope's, not the CLI's). Claude
    # warnings still reach a CLI reader the way they always did, on stderr.
    if runtime_name != "claude":
        data["runtime"] = runtime_name
        data["measurement"] = measurement
        data["warnings"] = warnings
    return data


def main():
    ap = argparse.ArgumentParser(prog="token-usage")
    sub = ap.add_subparsers(dest="cmd")
    for name in ("report", "json"):
        p = sub.add_parser(name)
        p.add_argument("transcript", nargs="?", default=None)
        if name == "report":
            p.add_argument("--agents", action="store_true")
            p.add_argument("--models", action="store_true")
        p.add_argument("--diff", nargs=2, metavar=("OLD", "NEW"), default=None)
        _add_runtime_arg(p)
    sub.add_parser("hook")
    sub.add_parser("cursor-hook")
    sub.add_parser("codex-hook")
    ccs = sub.add_parser("cursor-cloud-sync",
                         help="pull Cursor Cloud Agent usage from the Admin API")
    ccs.add_argument("--since", default=None)
    ccs.add_argument("--agent", default=None)
    ccs.add_argument("--json", action="store_true", dest="as_json")
    h = sub.add_parser("history")
    h.add_argument("--by", choices=("project", "day", "command", "model"), default="project")
    h.add_argument("--since", default=None)
    h.add_argument("--project", default=None)
    h.add_argument("--json", action="store_true", dest="as_json")
    h.add_argument("--csv", action="store_true", dest="as_csv")
    _add_runtime_arg(h)
    i = sub.add_parser("insights")
    i.add_argument("transcript", nargs="?", default=None)
    i.add_argument("--since", default=None)
    i.add_argument("--project", default=None)
    i.add_argument("--json", action="store_true", dest="as_json")
    _add_runtime_arg(i)
    t = sub.add_parser("top_consumers")
    t.add_argument("--by", choices=("session", "command"), default="session")
    t.add_argument("--since", default="30d")
    t.add_argument("--project", default=None)
    t.add_argument("--limit", type=int, default=10)
    t.add_argument("--json", action="store_true", dest="as_json")
    _add_runtime_arg(t)
    dash = sub.add_parser("dashboard")
    dash.add_argument("--since", default="30d")
    dash.add_argument("--project", default=None)
    dash.add_argument("--output", default="token-usage-dashboard.html")
    _add_runtime_arg(dash)
    live = sub.add_parser("live")
    live.add_argument("transcript", nargs="?", default=None)
    live.add_argument("--interval", type=float, default=2.0)
    live.add_argument("--iterations", type=int, default=None)
    live.add_argument("--agents", action="store_true")
    live.add_argument("--models", action="store_true")
    _add_runtime_arg(live)
    exp = sub.add_parser("export")
    exp.add_argument("transcript", nargs="?", default=None)
    exp.add_argument("--scope", choices=("session", "history"), default="history")
    # None rather than "project" so that --scope session can tell an explicit
    # --by from the history default it must not silently accept.
    exp.add_argument("--by", choices=("project", "day", "command", "model"), default=None)
    exp.add_argument("--since", default=None)
    exp.add_argument("--project", default=None)
    exp.add_argument("--output", default="-")
    _add_runtime_arg(exp)
    args = ap.parse_args()

    if args.cmd == "hook":
        sys.exit(run_hook())
    if args.cmd == "codex-hook":
        sys.exit(run_hook(runtime="codex"))
    if args.cmd == "cursor-hook":
        sys.exit(run_cursor_hook())
    if args.cmd == "cursor-cloud-sync":
        warnings = []
        try:
            result = sync_cursor_cloud(since=args.since, agent_id=args.agent,
                                       warnings=warnings)
        except (RuntimeError, OSError, ValueError) as exc:
            sys.exit(f"token-usage: {exc}")
        result["warnings"] = warnings
        if args.as_json:
            print(json.dumps(result, indent=1))
        else:
            print(f"Synced {result['events']} Cursor cloud usage event(s) for "
                  f"{len(result['agents'])} agent(s) into {cursor_cloud_dir()} "
                  f"({result['window'][0]} to {result['window'][1]}).")
        return
    if args.cmd == "history":
        if args.as_json and args.as_csv:
            sys.exit("token-usage: --json and --csv cannot be combined")
        data = run_history(by=args.by, since=args.since, project=args.project,
                           runtime=args.runtime)
        if args.as_json:
            print(json.dumps(data, indent=1))
        elif args.as_csv:
            print(render_history_csv(data), end="")
        else:
            print(render_history(data))
        return
    if args.cmd == "insights":
        if args.transcript and args.since:
            sys.exit("token-usage: pass a transcript OR --since, not both")
        if args.project is not None and not args.since:
            # Session mode has no project filter to apply; accepting one would
            # silently report on whatever session discovery found instead.
            sys.exit("token-usage: --project applies to window mode (use --since)")
        budget = budget_from_env()
        result = run_insights(transcript=args.transcript, since=args.since,
                              project=args.project, budget=budget,
                              runtime=args.runtime)
        print(json.dumps(result, indent=1) if args.as_json else render_insights(result))
        return
    if args.cmd == "top_consumers":
        if args.limit < 1:
            sys.exit("token-usage: --limit must be >= 1")
        data = run_top_consumers(by=args.by, since=args.since,
                                 project=args.project, limit=args.limit,
                                 runtime=args.runtime)
        print(json.dumps(data, indent=1) if args.as_json else render_top_consumers(data))
        return
    if args.cmd == "dashboard":
        warnings = []
        data = dashboard_data(runtime=args.runtime, since=args.since,
                              project=args.project, project_dir=None,
                              warnings=warnings)
        html_text = render_dashboard(data)
        write_output_or_exit(html_text, args.output)
        return
    if args.cmd == "live":
        if args.interval <= 0:
            sys.exit("token-usage: --interval must be > 0")
        if args.iterations is not None and args.iterations <= 0:
            sys.exit("token-usage: --iterations must be > 0")
        try:
            run_live(transcript=args.transcript, runtime=args.runtime,
                     interval=args.interval, iterations=args.iterations,
                     show_agents=args.agents, show_models=args.models)
        except KeyboardInterrupt:
            pass
        return
    if args.cmd == "export":
        warnings = []
        if args.scope == "session":
            # --by/--since/--project only shape a corpus scan. Dropping them
            # here would report the whole session while looking like the
            # filter had been applied.
            ignored = [flag for flag, value in (("--by", args.by),
                                                ("--since", args.since),
                                                ("--project", args.project))
                       if value is not None]
            if ignored:
                sys.exit(f"token-usage: {', '.join(ignored)} "
                         f"appl{'ies' if len(ignored) == 1 else 'y'} to "
                         "--scope history")
            pricing = load_pricing(warnings)
            adapter, runtime_name = resolve_runtime(
                args.runtime, transcript_arg=args.transcript, warnings=warnings)
            data = _session_aggregate(adapter, runtime_name, args.transcript,
                                      pricing, warnings)
            if "runtime" not in data:
                data["runtime"] = runtime_name
            if "measurement" not in data:
                data["measurement"] = "exact"
            data["warnings"] = warnings
            records = session_export_records(data)
        else:
            if args.transcript:
                sys.exit("token-usage: TRANSCRIPT applies only to --scope session")
            export_data, measurement_counts = history_export_data(
                by=args.by or "project", since=args.since, project=args.project,
                runtime=args.runtime, warnings=warnings)
            records = history_export_records(
                export_data, measurement_counts=measurement_counts)
        write_output_or_exit(render_jsonl(records), args.output)
        return
    if getattr(args, "diff", None):
        if getattr(args, "transcript", None):
            sys.exit("token-usage: --diff ignores TRANSCRIPT — pass exactly two paths to --diff")
        if getattr(args, "agents", False) or getattr(args, "models", False):
            sys.exit("token-usage: --diff cannot be combined with --agents or --models")
        if args.runtime != "claude":
            import mcp_server
            d = json.loads(mcp_server.tool_diff({"old": args.diff[0], "new": args.diff[1],
                                               "runtime": args.runtime, "format": "json"}))
        else:
            d = diff_data(Path(args.diff[0]), Path(args.diff[1]), load_pricing())
        print(json.dumps(d, indent=1) if args.cmd == "json" else render_diff(d))
        return
    warnings = []
    pricing = load_pricing(warnings)
    adapter, runtime_name = resolve_runtime(
        args.runtime, transcript_arg=getattr(args, "transcript", None), warnings=warnings)
    data = _session_aggregate(adapter, runtime_name, getattr(args, "transcript", None),
                              pricing, warnings)
    if args.cmd == "json":
        print(json.dumps(data, indent=1))
    else:
        print(render_report(data, show_agents=getattr(args, "agents", False),
                            show_models=getattr(args, "models", False)))


if __name__ == "__main__":
    main()
