"""The learned writing voice for each platform."""

import json
import os
import re

import feedback_db
import providers

VOICE_EXAMPLES_LIMIT = 3

# Voice synthesis runs on a LOCAL model. It used to call providers.call_gemini, which
# is refused outright under LOCAL_ONLY=true — so on this project's own default config
# the learning loop's synthesis half never ran, and the only trace was one print line.
#
# It defaults to the GENERATOR's model rather than the judge's, and that is a memory
# decision, not a quality one: CLAUDE.md rule 1 says two models cannot co-reside on an
# 8GB box, and providers._evict_others enforces it by unloading whatever else is
# resident. Pointing synthesis at a second model would therefore evict the generator
# on every approve — ~3.3GB reloaded, seconds of latency, on the hot path. Same model
# = no eviction. judge != generator does not apply here: summarizing your own posts
# produces no verdict, so there is nothing to grade itself.
VOICE_MODEL = os.getenv('VOICE_MODEL') or os.getenv('LOCAL_LLM_MODEL')

# A synthesized profile is injected into EVERY later generation for that platform, so
# a bad one degrades everything downstream silently — and the voice_version bump
# invalidates the cache, removing the rows you would have compared against. The old
# code accepted any non-empty string. That was survivable behind gemini-2.5-flash and
# is not behind a 4B: small models pad, preface, and sometimes just hand a sample back.
VOICE_MIN_WORDS = 20
VOICE_MAX_WORDS = 200
_VOICE_ECHO_NGRAM = 8


def _clean_voice_profile(text, samples_text):
    """Return (profile, None) if usable, else (None, reason).

    Rejecting is the safe outcome: no profile means the loop falls back to raw
    few-shot, which is a weaker prompt but a correct one.
    """
    if not text:
        return None, "empty response"
    t = text.strip()
    # Small models like to wrap prose in fences and announce themselves first.
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", t).strip()
    first, _, rest = t.partition("\n")
    if rest and len(first) < 60 and first.rstrip().endswith(":"):
        t = rest.strip()
    t = re.sub(r"^[#*\s]+", "", t).strip()

    words = t.split()
    if len(words) < VOICE_MIN_WORDS:
        return None, f"too short ({len(words)} words)"
    if len(words) > VOICE_MAX_WORDS:
        return None, f"too long ({len(words)} words)"

    # Echo guard: a small model asked to summarize sometimes returns one of the inputs.
    # That would install a single past post as the style rule for every future one.
    hay = " ".join(samples_text.split()).lower()
    for i in range(len(words) - _VOICE_ECHO_NGRAM + 1):
        if " ".join(words[i:i + _VOICE_ECHO_NGRAM]).lower() in hay:
            return None, "echoes the input samples verbatim"
    return t, None


def with_examples(platform: str, base_prompt: str) -> str:
    """Inject voice context — synthesized style profile if available, else raw few-shot.

    Synthesized profile: one LLM call compresses N samples into ~120 tokens.
    Raw few-shot: last 3 copied examples appended verbatim (~600 tokens).
    Falls back to base prompt if no copies exist yet.
    """
    try:
        # Try synthesized first (cheapest at inference time)
        style = feedback_db.get_voice_profile(platform)
        if style:
            block = (
                "\n\n## Your Voice Style\n"
                "Write in this user's established voice and style:\n\n"
                f"{style}"
            )
            return base_prompt + block

        # Fall back to raw few-shot
        examples = feedback_db.recent_copies(platform, limit=VOICE_EXAMPLES_LIMIT)
        if not examples:
            return base_prompt

        block = ["", "", "## User's Recent Approved Voice"]
        block.append("Match the tone, rhythm, and voice of these approved samples. Do not copy verbatim.")
        for i, ex in enumerate(examples, 1):
            block.append(f"\n### Example {i}\n```\n{ex['final_content']}\n```")
        return base_prompt + "\n".join(block)

    except Exception:
        return base_prompt


def synthesize(platform: str) -> None:
    """Triggered after a copy is logged. If enough new copies exist, synthesize.

    Runs on a LOCAL model (see VOICE_MODEL) and learns from two signals rather
    than one: posts the human accepted, and — new — the voice-family changes the
    human MADE. The second is the stronger signal and was captured but unread:
    feedback_events has stored original_content and final_content all along while
    this loop looked only at final_content. Accepted posts show what good output
    looks like; edits show what this person reliably fixes, which is the thing a
    style profile is actually for.

    Grounding edits are filtered out upstream by feedback_db.voice_edits(), not
    here: "changed Friday to Thursday" is a fact fix, and feeding it in as style
    teaches the model to write Thursday.
    """
    try:
        count = feedback_db.copy_count(platform)
        existing = feedback_db.get_voice_profile(platform)
        # Synthesize on the first copy, then again once get_voice_profile reports
        # the active version stale (3+ new approvals/edits since it was built).
        if count == 0 or (existing is not None):
            return
        examples = feedback_db.recent_copies(platform, limit=6)
        if not examples:
            return

        samples_text = "\n\n---\n".join(
            f"Sample {i+1}:\n{ex['final_content']}"
            for i, ex in enumerate(examples)
        )

        edits_block = ""
        edits = feedback_db.voice_edits(platform, limit=6)
        lines = []
        for e in edits:
            try:
                ops = json.loads(e.get("edit_ops") or "[]")
            except (ValueError, TypeError):
                continue
            for op in ops[:3]:
                frm = (op.get("from") or "").strip()
                to = (op.get("to") or "").strip()
                if not (frm or to):
                    continue
                lines.append(f'- [{e.get("flag_category")}] "{frm[:120]}" -> "{to[:120]}"')
        if lines:
            edits_block = ("\n\nEdits this person MADE to drafts — each shows text "
                           "they rejected and what they replaced it with. These are "
                           "the strongest signal of their taste:\n"
                           + "\n".join(lines[:12]))

        system = (
            "You extract a writing-voice profile from a marketer's own posts. "
            "You describe HOW they write, never WHAT any individual post said. "
            "Never quote a sample back. Output the profile only, with no preamble, "
            "no heading and no markdown."
        )
        user = (
            f"Platform: {platform}\n\n"
            f"Posts they accepted:\n{samples_text}{edits_block}\n\n"
            "Write a voice profile of 3-5 sentences, under 120 words, covering:\n"
            "- Sentence length and rhythm\n"
            "- Tone (formal/casual, direct/warm)\n"
            "- Language and formality register, if the samples show one\n"
            "- Characteristic words or patterns, and what they avoid\n"
        )

        res = providers.call_local(user, model=VOICE_MODEL, system=system)
        if not res.get("ok"):
            print(f"[voice] SYNTHESIS FAILED {platform} model={VOICE_MODEL!r}: "
                  f"{res.get('error')} — falling back to raw few-shot")
            return
        style, reason = _clean_voice_profile(res.get("text"), samples_text + edits_block)
        if style is None:
            # Refusing is the safe outcome. No profile means raw few-shot, which is
            # a weaker prompt; a bad profile is a wrong one, applied to everything.
            print(f"[voice] SYNTHESIS REJECTED {platform} model={VOICE_MODEL!r}: "
                  f"{reason} — keeping raw few-shot rather than installing it")
            return
        feedback_db.save_voice_profile(platform, style)
        print(f"[voice] synthesized {platform} on {VOICE_MODEL} "
              f"({count} copies, {len(lines)} voice edits -> {len(style.split())} words)")
    except Exception as e:
        print(f"[voice] synthesis failed for {platform}: {e}")
