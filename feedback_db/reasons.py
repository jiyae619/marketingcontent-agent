"""The words for what is wrong with a post, and what each one teaches."""




# Shared flag taxonomy — ONE source of truth for human flags now and the LLM
# judge's scoring criteria later. Two families: grounding (fix = better facts /
# retrieval) and voice (fix = the learning loop). Extend by adding entries; new
# categories need no migration since they are validated in code, not schema.
FLAG_TAXONOMY = {
    "hallucination":  "grounding",   # fabricated facts about the speaker/event
    "irrelevant":     "grounding",   # generic / off-brief; misses what matters
    "ai_slop":        "voice",       # robotic, generic AI tone; needs humanizing
    "kr_en_register": "voice",       # right facts, wrong Korean/English register
}


VALID_VERDICTS = ("approve", "edit", "reject")


# Why a human changed a draft. SEPARATE from FLAG_TAXONOMY on purpose: the verdict
# schema is derived from FLAG_TAXONOMY (judge.py) and the golden set has its own
# DEFECTS dict, so every chip added here would otherwise force golden-set churn. The
# two vocabularies answer different questions — what a judge DETECTED vs why a human
# CHANGED something — and they share the part that matters, the family.
#
# The family is the routing decision, and it is the whole point of asking:
#   voice      -> the edit teaches style; its diff feeds the voice corpus.
#   grounding  -> the edit fixes a fact; its diff must NEVER feed the voice corpus,
#                 or the loop learns "changed the date to Nov 3" as a style rule and
#                 starts writing Nov 3 into every post.
EDIT_REASONS = {
    "ai_slop":        "voice",      # cliche, hype, template phrasing
    "kr_en_register": "voice",      # wrong language or formality for the channel
    "tone":           "voice",      # right facts, wrong warmth or directness
    "length":         "voice",      # outside the channel's band
    "convention":     "voice",      # emoji/hashtags/line breaks/markdown leak, OR a
                                    # MISSING channel convention (CTA, sign-off)
    "hallucination":  "grounding",  # a fact that is not in the brief
    "wrong_detail":   "grounding",  # the fact is in the brief, transcribed wrong
    "omission":       "grounding",  # dropped a fact the brief DID provide
    "irrelevant":     "grounding",  # generic; missed what is notable about THIS event
}


# `convention` and `omission` exist because the only real edit in the database is an
# ADDITION, not a correction: event 10 inserted "P.S. Register early - seats are
# limited." A vocabulary framed purely as "what was wrong" had nowhere to put it. The
# two kinds of omission route oppositely: a missing CTA is a convention the model
# SHOULD learn, a dropped date from the brief is a prompt failure it must not.
VOICE_REASONS = frozenset(k for k, fam in EDIT_REASONS.items() if fam == "voice")
