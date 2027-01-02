#!/usr/bin/env python3
"""Tests for scripts/schema_gen.py — the enum, and the character caps.

Each test names the defect it guards. No live model call: assemble() and
classify_event_type() are pure functions of (facts, prose) / (raw string).
"""
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "testing/core"))
from schema_gen import assemble, classify_event_type, EVENT_TYPES  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
    FAILED.append(f"{name}: {detail}") if not cond else None
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {detail}" if not cond else ""))


BASE_FACTS = {"event_type": "seminar", "person": "박운영", "date": "Oct 2, 2026",
              "time": "6 PM PST", "location": "PKNIC HQ", "price": None,
              "link": None, "topics": ["Networking"], "map_url": None}


def main():
    # --- event type enum, trimmed to 3 -------------------------------------
    check("exactly 3 event types remain",
          set(EVENT_TYPES) == {"seminar", "webinar", "conference"}, set(EVENT_TYPES))
    # Old categories fold onto the closest of the three rather than going null —
    # a demo brief written before the trim should not silently lose its label.
    for old_term, want in [("coaching session", "seminar"), ("workshop", "seminar"),
                           ("info session", "seminar"), ("webinar", "webinar"),
                           ("meetup", "conference"), ("networking", "conference")]:
        got = classify_event_type(old_term)
        check(f"'{old_term}' folds onto '{want}'", got == want, got)
    check("an unmatched term is None, not guessed",
          classify_event_type("underwater basket weaving") is None)

    # --- reader-facing layout ---------------------------------------------
    # Each check is something a person scrolling that channel would notice.
    FULL = {**BASE_FACTS, "price": "Free", "link": "https://pknic.org/e/1",
            "map_url": "https://maps.example/pknic",
            "topics": ["Resume review", "Interview strategy", "Networking"]}
    PROSE = {"hook": "Join us for a practical career seminar.",
             "body": ["Bring your resume and leave with a sharper one.",
                      "Real interview questions, answered live."],
             "cta": "Save your seat today.", "hashtags": ["career", "seminar", "jobs"]}

    for platform in ("linkedin", "circle", "kakaotalk", "whatsapp", "instagram"):
        t = assemble(platform, FULL, PROSE)
        # Topics were "Topics: a / Topics: b / Topics: c" — one heading now.
        check(f"{platform}: topics grouped under one heading",
              t.count("Networking") == 1 and "Topics:" not in t
              and ("What we'll cover:" in t), t)
        # A reader asks "when is it" — date and time belong on one line.
        when_lines = [l for l in t.split("\n") if "Oct 2, 2026" in l]
        check(f"{platform}: date and time share one line",
              len(when_lines) == 1 and "6 PM PST" in when_lines[0], when_lines)
        # Blank lines between blocks are what makes a phone post scannable.
        check(f"{platform}: blocks separated by blank lines", "\n\n" in t, t)

    for platform in ("kakaotalk", "whatsapp"):
        t = assemble(platform, FULL, PROSE)
        # The old chat layout was ONE "Event: … · Date: … · Location: …" line.
        check(f"{platform}: each fact on its own line, not one '·' run-on",
              not any(l.count(":") > 2 for l in t.split("\n") if "http" not in l), t)

    t = assemble("kakaotalk", FULL, PROSE)
    check("kakaotalk uses ▶ markers (Korean notice convention)",
          "▶ When: Oct 2, 2026" in t, t)

    t = assemble("instagram", FULL, PROSE)
    # Caption URLs are dead text on Instagram.
    check("instagram: no raw URLs, 'link in bio' instead",
          "http" not in t and "Link in bio" in t, t)
    check("instagram: logistics lead with emoji, price folded onto the date line",
          "🗓 Oct 2, 2026 · 6 PM PST · Free" in t and "📍 PKNIC HQ" in t, t)

    t = assemble("linkedin", FULL, PROSE)
    check("linkedin: register and map links sit under the cta",
          "Save your seat today.\nRegister: https://pknic.org/e/1\nMap: https://maps.example/pknic" in t, t)

    # --- x: built by priority under 280, never sliced mid-word --------------
    t = assemble("x", FULL, PROSE)
    check("x: fits 280", len(t) <= 280, len(t))
    check("x: shows when and where", "🗓 Oct 2, 2026" in t and "📍 PKNIC HQ" in t, t)
    check("x: carries the link with the ask", "Save your seat today. https://pknic.org/e/1" in t, t)
    long_hook = {**PROSE, "hook": ("An unusually long opening line that keeps going " * 8).strip()}
    t = assemble("x", FULL, long_hook)
    check("x: an over-long draft is trimmed at a word boundary, not 'this val'",
          len(t) <= 280 and "…" in t and "🗓" in t, t)

    # --- prose hygiene ------------------------------------------------------
    dup = {**PROSE, "body": ["Bring your resume.", "Save your seat today and learn more."]}
    t = assemble("linkedin", FULL, dup)
    check("a body paragraph repeating the cta is dropped",
          t.count("Save your seat today") == 1, t)
    debris = {**PROSE, "body": ["clickHere", "A real paragraph here."]}
    check("a single-token body paragraph is dropped",
          "clickHere" not in assemble("linkedin", FULL, debris))

    junk = {**PROSE, "body": ["click here: 링크", "register: 세미나에 참석하세요.", "A real paragraph here."]}
    t = assemble("linkedin", FULL, junk)
    check("field labels written as copy are dropped",
          "click here" not in t and "register: 세미나" not in t and "A real paragraph here." in t, t)
    same = {**PROSE, "cta": PROSE["hook"]}
    t = assemble("kakaotalk", FULL, same)
    check("a cta identical to the hook is replaced", t.count(PROSE["hook"]) == 1, t)

    # Live failure, hyperclovax, instagram, 2026-09-24: the model wrote a SECOND
    # body paragraph that just restates the hashtags array, prefixed with the
    # Korean word for "tags" — "태그 #seminar #GracePark #...". The real
    # hashtags (in prose["hashtags"]) were fine; this was a duplicate.
    tag_dump = {**PROSE, "body": [PROSE["body"][0],
                                  "태그 #seminar #GracePark #KnowledgeEnhancement #ProfessionalDevelopment."]}
    t = assemble("instagram", FULL, tag_dump)
    check("a body paragraph that restates the hashtags (Korean label) is dropped",
          "태그" not in t, t)
    check("the REAL hashtags line still renders", "#career" in t, t)

    for dump in ("Tags: #a #b #c", "#a #b #c #d", "해시태그 #a #b"):
        check(f"hashtag-dump variant dropped: {dump!r}",
              dump not in assemble("linkedin", FULL, {**PROSE, "body": [dump, "A real paragraph here."]}))

    # One inline hashtag inside real prose must survive — only a paragraph
    # that is MOSTLY hashtag tokens counts as a dump.
    inline = {**PROSE, "body": ["This session covers #networking tips for professionals and grads."]}
    t = assemble("linkedin", FULL, inline)
    check("a paragraph with one incidental hashtag is NOT treated as a dump",
          "networking tips" in t, t)

    # --- the 836-char whatsapp regression ------------------------------------
    # "sentences: 4" bounds a COUNT; a run-on sentence sails past it. Simulated
    # without a model call by handing assemble() an oversized body directly.
    runaway = ("This is a very long run-on sentence that just keeps going " * 12).strip()
    for platform in ("whatsapp", "kakaotalk"):
        t = assemble(platform, FULL, {**PROSE, "body": [runaway]})
        check(f"{platform}: a runaway body is cut back (was 836 chars live)",
              runaway not in t and len(t) < 560, f"{len(t)} chars")
        check(f"{platform}: logistics and the ask survive the cut",
              "Where: PKNIC HQ" in t and "Save your seat today." in t, t)

    # Grounded facts are never sacrificed to fit, even when they alone exceed
    # the budget — correctness over cosmetic compliance.
    huge = {**FULL, "location": "A Really Long Venue Name That Goes On For A While, Building 4"}
    t = assemble("kakaotalk", huge, PROSE)
    check("facts are never truncated to fit a length budget", "Building 4" in t, t)

    # --- invented logistics are removed, not flagged-and-shipped ------------
    # Every case below is a sentence that actually shipped during this session.
    from schema_gen import scrub_prose
    KO = {"event_type": "seminar", "person": "박운영", "date": "10월 16일, 2026",
          "time": "오후 7시 PST", "location": "Seattle University", "price": "무료",
          "link": None, "topics": ["커리어 레쥬메", "인터뷰 전략", "네트워킹"]}
    out, fl = scrub_prose({"hook": "박운영의 커리어 레쥬메와 인터뷰 전략, 그리고 네트워킹까지! "
                                   "놓치면 후회할 세미나는 3월 10일 오후 2시, 온라인 플랫폼에서 "
                                   "시작됩니다. 함께해요!",
                           "body": [], "cta": "지금 바로 온라인 플랫폼에서 등록하세요!"}, KO)
    check("a fabricated date/time/venue sentence is removed from the hook",
          "3월 10일" not in out["hook"] and "함께해요" in out["hook"], out)
    check("a cta naming an invented venue falls back to a plain ask",
          out["cta"] == "지금 신청하세요.", out)
    check("each removal is reported to the reviewer",
          len([f for f in fl if f[0] == "invented_logistics"]) == 2, fl)

    out, _ = scrub_prose({"hook": "박운영은 시애틀 대학교에서 진행되는 세미나에서 조언을 합니다.",
                          "body": [], "cta": "신청하세요."}, KO)
    # A translated venue is still a second, competing statement of the place.
    check("an emptied hook is replaced by a code-written one",
          out["hook"] == "박운영님과 함께하는 세미나: 커리어 레쥬메, 인터뷰 전략, 네트워킹", out)

    out, _ = scrub_prose({"hook": "오늘이 박운영 전문가의 세미나 일까요?", "body": [],
                          "cta": "x"}, KO)
    check("'today' in the hook is a false claim about when", "오늘" not in out["hook"], out)

    EN = {**KO, "date": "Oct 15, 2026", "time": "6:30 PM PST", "price": None,
          "topics": ["Resume review", "Interview strategy"]}
    out, _ = scrub_prose({"hook": "Join us for a seminar with 박운영!",
                          "body": ["Expert advice on resumes. The event will take place at our "
                                   "facility in Seoul, South Korea. Learn from the best.",
                                   "Register now and get a free resource book as a gift.",
                                   "With 20 years of experience, 박운영 knows recruiters."],
                          "cta": "Save your seat on LinkedIn today."}, EN)
    body = " ".join(out["body"])
    check("an invented city is removed", "Seoul" not in body and "Learn from the best." in body, out)
    check("an invented freebie is removed when no price was given", "free resource" not in body, out)
    check("an invented credential number is removed", "20 years" not in body, out)
    # "Register today" is about the reader acting, not when the event is.
    check("'today' in the cta survives", out["cta"] == "Save your seat on LinkedIn today.", out)

    out, _ = scrub_prose({"hook": "세미나에 오세요.", "body": [],
                          "cta": "오늘이 박운영 전문가와 함께하는 세미나라, 등록하십니까?"}, KO)
    check("a cta claiming the event IS today is removed", "오늘이" not in out["cta"], out)
    out, _ = scrub_prose({"hook": "세미나에 오세요.", "body": [], "cta": "오늘 바로 신청하세요!"}, KO)
    check("'오늘 신청' in the cta survives", out["cta"] == "오늘 바로 신청하세요!", out)

    withmap = {**KO, "map_url": "https://www.google.com/maps/search/?api=1&query=Seattle+University",
               "link": "https://pknic.org/events/career-1024"}
    out, _ = scrub_prose({"hook": "오직 1가지! 박운영의 전략을 알아보세요.", "body": [], "cta": "x"}, withmap)
    check("a number that only appears inside a URL is not grounded",
          "1가지" not in out["hook"] and "박운영의 전략" in out["hook"], out)

    out, fl = scrub_prose({"hook": "A seminar on resume review with 박운영 at Seattle University.",
                           "body": ["Doors open on Oct 15, 2026."], "cta": "Sign up."}, EN)
    check("prose that repeats a TRUE fact is left alone",
          "Seattle University" in out["hook"] and out["body"] == ["Doors open on Oct 15, 2026."]
          and fl == [], (out, fl))

    # --- invented track records ---------------------------------------------
    DANA = {**EN, "person": "Dana Lee"}
    def body_of(s, facts=DANA):
        return " ".join(scrub_prose({"hook": "Hi.", "body": [s], "cta": "Join."}, facts)[0]["body"])
    for s in ("Dana Lee has proven methods that have helped countless professionals.",
              "She draws on her years of hands-on experience.",
              "Gain insights from industry experts.", "Meet an award-winning mentor.",
              "다년간 채용을 담당한 연사입니다.", "수많은 지원자를 도왔습니다.", "업계 최고의 전문가를 만나보세요.",
              "Join the world's leading research summit.", "Connect with experts who are redefining design.",
              "Hear from someone who has navigated this firsthand.", "전문가들과의 깊은 대화를 나눕니다."):
        check(f"track record removed: {s}", body_of(s) == "", body_of(s))
    for s in ("Leaders of small teams will learn to give feedback.", "Bring years of old notes with you.",
              "Whether you are a beginner or an expert, you will practise.", "Learn from experienced questions.",
              "For professionals who are changing careers.",
              "Made for leaders who are new to managing.",
              "이력서에 경력을 정리하는 방법을 배웁니다.", "여러분의 경험을 이야기해 보세요."):
        check(f"ordinary sentence kept: {s}", body_of(s) == s, body_of(s))
    for s in ("수많은 지원자 속에서 돋보이는 이력서를 만들어 보세요.", "데이터 분야 전문가를 꿈꾸는 분들을 위한 시간입니다.",
              "Stand out among hundreds of candidates with a better resume.", "팀 리더들을 위한 시간입니다.",
              "Made for experienced professionals."):
        check(f"a sentence about the reader is kept: {s}", body_of(s) == s, body_of(s))
    for s in ("She has coached hundreds of candidates.", "수천 명의 합격을 이끈 코치입니다."):
        check(f"a claim about a crowd is still removed: {s}", body_of(s) == "", body_of(s))
    from schema_gen import delete_quoted, compose as _compose, shown_prose
    T = "Join one hundred peers. Bring your address book. Dr. Lee coached the national team. She smiles."
    for q in ("Dr. Lee coached the national team.", "coached the national team", "She ... coached the national team"):
        check(f"only the quoted sentence is deleted: {q}", delete_quoted(T, [q]) ==
              "Join one hundred peers. Bring your address book. She smiles.", delete_quoted(T, [q]))
    check("a Korean quote may stop before the particle",
          delete_quoted("이력서를 가져오세요. 그는 화려한 경력을 가졌습니다.", ["화려한 경력"]) == "이력서를 가져오세요.")
    post, prose, fl = _compose("linkedin", DANA, "Dana Lee", {
        "hook": "Hi there.", "body": ["Bring your resume on Friday for feedback."], "cta": "Sign up at [link].", "hashtags": []})
    check("the judge reads what the reader reads", "Friday" not in shown_prose("linkedin", prose) + post
          and "[link]" not in shown_prose("linkedin", prose), prose)
    check("a stripped placeholder is still reported", any(f[0] == "placeholder" for f in fl), fl)
    out, fl = scrub_prose({"hook": "Get ready for interviews with industry expert Dana Lee.",
                           "body": [], "cta": "x"}, DANA)
    check("an invented title is dropped without losing the hook",
          out["hook"] == "Get ready for interviews with Dana Lee.", out)
    check("a claim that comes from the topics is kept",
          body_of("Hear how award-winning design gets made.", {**DANA, "topics": ["Award-winning design"]}) != "")

    # --- a real Korean brief, with notes typed into the agenda box ------------
    from schema_gen import facts_from_fields, compose
    note = ("25년 미국 커리어 경력을 쌓은 이시안 코치와 함께하는 온라인 웨비나. 1명에게 무료 1:1 상담 "
            "혜택 제공 ($400불 가량) 실제 레쥬메 라이브 첨삭 및 모의 인터뷰 진행예정. 많이 참석")
    f, grounded, err = facts_from_fields(
        {"event_type": "웨비나", "person": "이시안", "date": "2027-01-14", "time": "14:18",
         "timezone": "EST", "location": "온라인 줌", "price_kind": "paid", "price": "50",
         "currency": "USD", "topics": ["2027년 새해를 맞이하여 커리어 코칭 서비스를 시작할 예정.", note,
                                       "모의 인터뷰"]}, ko=True)
    limited = "1명의 참가자에게는 약 400달러 상당의 무료 1:1 상담 혜택이 제공됩니다."
    post, _, fl = compose("instagram", f, grounded, {
        "hook": "이시안 코치의 25년 경력을 만나보세요!", "body": [limited],
        "cta": "지금 등록하고 무료 1:1 상담 혜택을 받으세요.",
        "hashtags": ["커리어코칭", "웨비나", "무료상담", "이시안코치", "커리어성장", "모의인터뷰"]})
    check("sentences typed as agenda are not printed", "많이 참석" not in post and "• 모의 인터뷰" in post, post)
    check("facts in the notes still count as given", "25년 경력" in post, post)
    check("an offer for one person is not promised to everyone",
          "혜택을 받으세요" not in post and "지금 신청하세요." in post, post)
    check("the same offer with its limit is kept", limited in post, post)
    check("no 'free' hashtag on a paid event", "#무료상담" not in post and "#웨비나" in post, post)
    check("no map for an online event", f["map_url"] is None, f)

    # --- restyle guard vs the enum ------------------------------------------
    # After the 9->3 trim the displayed label wasn't in the grounded string, so
    # every channel flagged the event's OWN name as a restyle.
    from schema_gen import facts_from_fields
    _, grounded, _ = facts_from_fields(
        {"ko": True, "event_type": "세미나", "date": "2026-10-15",
         "location": "Seattle University"}, True)
    from evaluators import strip_ungrounded
    check("the event's own label is not flagged as a restyle",
          strip_ungrounded("이번 세미나에 참여하세요", grounded)[1] == [])

    print(f"\n{'FAILED: ' + '; '.join(FAILED) if FAILED else 'all passed'}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
