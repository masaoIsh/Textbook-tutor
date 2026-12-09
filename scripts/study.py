#!/usr/bin/env python3
"""State manager for the textbook-tutor skill (Math Academy-style learning).

Keeps the knowledge graph, mastery state, and spaced-repetition schedule for one
textbook in a study directory, so that teaching decisions (what to learn next,
what to review, when to quiz) are computed deterministically instead of guessed.

Study directory layout:
    book.txt        extracted textbook text with "=== PAGE n ===" markers
    graph.json      knowledge graph written by Claude (see references/graph_schema.md)
    progress.json   per-topic mastery + schedule state (managed by this script)
    log.jsonl       append-only history of every recorded task

Commands (all take --dir STUDY_DIR):
    extract PDF         extract text from the PDF into book.txt
    pages START [END]   print PDF pages START..END from book.txt
    validate            check graph.json for errors
    init                create/merge progress.json from graph.json
    status              overall progress summary
    next                recommended tasks right now (reviews, quiz, lessons)
    topic ID            details + state for one topic
    record ...          record the result of a lesson / review / remedial task
    quiz-select         choose topics for a quiz
    quiz-record ...     record quiz results (topic=pass|fail,...)
    diag-next           suggest the next diagnostic topic
    place ID yes|no     record a diagnostic result
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import shutil
import subprocess
import sys

# Review intervals in days, indexed by floor(reps) - 1. A topic with 1 rep is due
# a day later, 2 reps three days later, and so on.
INTERVALS = [1, 3, 7, 14, 30, 60, 120, 240]
MAX_REVIEWS = 3          # reviews offered per `next`; the rest wait (lessons always get a slot)
CLEAN_LESSON_REPS = 2.0  # a lesson passed with score >= 0.9 starts at 2 reps (first review in 3 days)
QUIZ_EVERY = 8           # lessons between quizzes
IMPLICIT_MIN_WEIGHT = 0.1
REMEDIAL_WEIGHT = 0.5    # encompassed topics at/above this weight get remediated on failure
SPEED_MIN, SPEED_MAX = 0.4, 2.5
XP = {"lesson": 12, "review": 4, "remedial": 4, "quiz_per_q": 2}


# ---------------------------------------------------------------- helpers

def today(args):
    return dt.date.fromisoformat(args.today) if getattr(args, "today", None) else dt.date.today()


def d2s(d):
    return d.isoformat() if d else None


def s2d(s):
    return dt.date.fromisoformat(s) if s else None


def die(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def load_json(path, default=None):
    if not os.path.exists(path):
        if default is not None:
            return default
        die(f"{path} not found")
    with open(path) as f:
        return json.load(f)


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def log(sdir, entry):
    with open(os.path.join(sdir, "log.jsonl"), "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


class Study:
    def __init__(self, sdir):
        self.dir = sdir
        self.graph = load_json(os.path.join(sdir, "graph.json"))
        self.topics = {t["id"]: t for t in self.graph["topics"]}
        self.ppath = os.path.join(sdir, "progress.json")
        self.progress = load_json(self.ppath, default={})

    # graph queries
    def prereqs(self, tid):
        return self.topics[tid].get("prereqs", [])

    def encompasses(self, tid):
        return self.topics[tid].get("encompasses", {})

    def ancestors(self, tid):
        seen, stack = set(), list(self.prereqs(tid))
        while stack:
            p = stack.pop()
            if p not in seen:
                seen.add(p)
                stack.extend(self.prereqs(p))
        return seen

    def children(self):
        ch = {t: [] for t in self.topics}
        for t in self.topics:
            for p in self.prereqs(t):
                ch[p].append(t)
        return ch

    def descendants(self, tid, ch=None):
        ch = ch or self.children()
        seen, stack = set(), list(ch[tid])
        while stack:
            c = stack.pop()
            if c not in seen:
                seen.add(c)
                stack.extend(ch[c])
        return seen

    def transitive_encompassed(self, tid):
        """{topic: weight} for everything tid encompasses, multiplying weights along paths."""
        out, stack = {}, [(tid, 1.0)]
        while stack:
            t, w = stack.pop()
            for e, ew in self.encompasses(t).items():
                nw = w * ew
                if nw >= IMPLICIT_MIN_WEIGHT and nw > out.get(e, 0):
                    out[e] = nw
                    stack.append((e, nw))
        return out

    # state
    @property
    def ts(self):
        return self.progress["topics"]

    def st(self, tid):
        return self.ts[tid]

    def mastered(self, tid):
        return self.st(tid)["status"] == "mastered"

    def save(self):
        save_json(self.ppath, self.progress)


def new_topic_state():
    return {"status": "new", "reps": 0.0, "last": None, "due": None, "speed": 1.0,
            "attempts": 0, "cooldown_until": None, "kp_fails": {}, "remedial": False,
            "diag": None}


def interval(reps):
    if reps < 1:
        return 1
    return INTERVALS[min(int(reps) - 1, len(INTERVALS) - 1)]


def exempt(s):
    """Topics passed in the placement diagnostic get no scheduled reviews. They return
    to the normal schedule only after a later failure flags them (quiz miss, stuck lesson)."""
    # Older progress files lack review_needed; a remedial flag or lowered speed means a failure.
    return (s.get("diag") == "known" and not s.get("review_needed")
            and not s.get("remedial") and s.get("speed", 1.0) >= 1)


def reschedule(s):
    if exempt(s):
        s["due"] = None
        return
    last = s2d(s["last"])
    s["due"] = d2s(last + dt.timedelta(days=interval(s["reps"]))) if last else None


def clamp_speed(x):
    return max(SPEED_MIN, min(SPEED_MAX, x))


def get_study(args):
    s = Study(args.dir)
    if "topics" not in s.progress:
        die("progress.json missing; run `init` first")
    for st in s.progress["topics"].values():
        if exempt(st):
            st["due"] = None
    return s


# ---------------------------------------------------------------- spaced repetition core

def give_implicit_credit(study, tid, t0):
    """Fractional implicit repetition: practising tid also counts, fractionally, as
    practice on the simpler topics it encompasses. Credit scales with the encompassing
    weight and with how far through its current interval the encompassed topic is,
    so fresh topics don't get inflated. Topics the student learns slowly receive no
    implicit credit and must be reviewed explicitly."""
    credited = []
    for e, w in study.transitive_encompassed(tid).items():
        s = study.st(e)
        if s["status"] != "mastered" or s["speed"] < 1 or s["remedial"]:
            continue
        last = s2d(s["last"])
        elapsed = (t0 - last).days if last else 0
        frac = min(1.0, max(0.0, elapsed / interval(s["reps"])))
        gain = w * frac
        if gain <= 0:
            continue
        s["reps"] += gain * s["speed"]
        s["last"] = d2s(last + dt.timedelta(days=round(gain * elapsed)))
        reschedule(s)
        credited.append((e, round(gain, 2)))
    return credited


def flag_remedial(study, tids, t0):
    out = []
    for e in tids:
        s = study.st(e)
        if s["status"] == "mastered":
            s["remedial"] = True
            s["review_needed"] = True
            s["due"] = d2s(t0)
            out.append(e)
    return out


def penalize_downward(study, tid, t0):
    """A failed review/quiz on tid suggests weakness in heavily encompassed components."""
    heavy = [e for e, w in study.encompasses(tid).items() if w >= REMEDIAL_WEIGHT]
    return flag_remedial(study, heavy, t0)


# ---------------------------------------------------------------- commands

def cmd_extract(args):
    os.makedirs(args.dir, exist_ok=True)
    out = os.path.join(args.dir, "book.txt")
    text = None
    if shutil.which("pdftotext"):
        r = subprocess.run(["pdftotext", "-layout", args.pdf, "-"], capture_output=True)
        if r.returncode == 0:
            text = r.stdout.decode("utf-8", errors="replace")
    if text is None:
        try:
            from pypdf import PdfReader
        except ImportError:
            die("need either pdftotext (brew install poppler) or pypdf (pip install pypdf)")
        text = "\f".join((p.extract_text() or "") for p in PdfReader(args.pdf).pages)
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    with open(out, "w") as f:
        for i, p in enumerate(pages, 1):
            f.write(f"=== PAGE {i} ===\n{p.rstrip()}\n")
    words = sum(len(p.split()) for p in pages)
    empty = sum(1 for p in pages if len(p.split()) < 5)
    print(json.dumps({"book_txt": out, "pages": len(pages), "words": words,
                      "near_empty_pages": empty,
                      "warning": "many empty pages: PDF may be scanned and need OCR"
                      if pages and empty > 0.3 * len(pages) else None}, indent=2))


def cmd_pages(args):
    path = os.path.join(args.dir, "book.txt")
    if not os.path.exists(path):
        die("book.txt not found; run `extract` first")
    end = args.end or args.start
    printing = False
    with open(path) as f:
        for line in f:
            m = re.match(r"=== PAGE (\d+) ===", line)
            if m:
                n = int(m.group(1))
                printing = args.start <= n <= end
                if n > end:
                    break
            if printing:
                sys.stdout.write(line)


def cmd_validate(args):
    g = load_json(os.path.join(args.dir, "graph.json"))
    errs, warns = [], []
    ids = [t.get("id") for t in g.get("topics", [])]
    if len(ids) != len(set(ids)):
        errs.append("duplicate topic ids")
    idset = set(ids)
    units = {u["id"] for u in g.get("units", [])}
    for t in g.get("topics", []):
        tid = t.get("id")
        for k in ("id", "title", "kps"):
            if not t.get(k):
                errs.append(f"{tid}: missing '{k}'")
        if units and t.get("unit") not in units:
            warns.append(f"{tid}: unit '{t.get('unit')}' not in units")
        for p in t.get("prereqs", []):
            if p not in idset:
                errs.append(f"{tid}: unknown prereq {p}")
        for e, w in t.get("encompasses", {}).items():
            if e not in idset:
                errs.append(f"{tid}: unknown encompassed topic {e}")
            if not (0 < w <= 1):
                errs.append(f"{tid}: encompass weight for {e} must be in (0,1]")
        for i, kp in enumerate(t.get("kps", [])):
            for k in kp.get("key_prereqs", []):
                if k not in idset:
                    errs.append(f"{tid} kp{i}: unknown key prereq {k}")
        if not 2 <= len(t.get("kps", [])) <= 5:
            warns.append(f"{tid}: has {len(t.get('kps', []))} KPs (aim for 2-5)")
    # cycle check
    if not errs:
        pre = {t["id"]: t.get("prereqs", []) for t in g["topics"]}
        state = {}

        def visit(n, path):
            if state.get(n) == 1:
                errs.append("prereq cycle: " + " -> ".join(path + [n]))
                return
            if state.get(n) == 2:
                return
            state[n] = 1
            for p in pre[n]:
                visit(p, path + [n])
            state[n] = 2
        for n in pre:
            visit(n, [])
        s = Study(args.dir)
        for t in g["topics"]:
            anc = s.ancestors(t["id"])
            for e in t.get("encompasses", {}):
                if e not in anc:
                    warns.append(f"{t['id']}: encompasses {e} which is not an ancestor")
    roots = [t["id"] for t in g.get("topics", []) if not t.get("prereqs")]
    print(json.dumps({"ok": not errs, "topics": len(ids), "root_topics": len(roots),
                      "errors": errs, "warnings": warns[:40]}, indent=2))
    sys.exit(0 if not errs else 1)


def cmd_init(args):
    s = Study(args.dir)
    p = s.progress
    p.setdefault("created", d2s(today(args)))
    p.setdefault("xp", 0)
    p.setdefault("lessons_since_quiz", 0)
    p.setdefault("recent_lessons", [])
    p.setdefault("topics", {})
    added = [t for t in s.topics if t not in p["topics"]]
    for t in added:
        p["topics"][t] = new_topic_state()
    removed = [t for t in p["topics"] if t not in s.topics]
    for t in removed:
        del p["topics"][t]
    s.save()
    print(json.dumps({"topics": len(s.topics), "added": len(added), "removed": removed}))


def frontier(s, t0):
    out = []
    for tid, t in s.topics.items():
        st = s.st(tid)
        if st["status"] == "mastered":
            continue
        if st["cooldown_until"] and s2d(st["cooldown_until"]) > t0:
            continue
        if all(s.mastered(p) for p in s.prereqs(tid)):
            out.append(tid)
    return out


def due_list(s, t0):
    return [t for t in s.topics if s.mastered(t) and not exempt(s.st(t))
            and s.st(t)["due"] and s2d(s.st(t)["due"]) <= t0]


def compress_reviews(s, t0, due):
    """Greedy set cover: pick reviews whose implicit coverage knocks out as many due
    reviews as possible (repetition compression)."""
    remaining = set(due)
    picks = []
    trans = {}
    candidates = []
    for c in s.topics:
        st = s.st(c)
        if not s.mastered(c) or exempt(st):
            continue
        last = s2d(st["last"])
        elapsed = (t0 - last).days if last else 0
        ripe = c in remaining or elapsed >= 0.5 * interval(st["reps"])
        if ripe and not st["remedial"]:
            candidates.append(c)
            trans[c] = s.transitive_encompassed(c)
    while remaining:
        best, best_cov = None, set()
        for c in candidates:
            cov = {c} & remaining
            for e, w in trans[c].items():
                es = s.st(e)
                if e in remaining and w >= 0.5 and es["speed"] >= 1 and not es["remedial"]:
                    cov.add(e)
            if len(cov) > len(best_cov) or (len(cov) == len(best_cov) and cov and c in remaining and best not in remaining):
                best, best_cov = c, cov
        if not best_cov:
            for r in sorted(remaining):
                picks.append({"topic": r, "title": s.topics[r]["title"], "covers": [r],
                              "remedial": s.st(r)["remedial"]})
            break
        picks.append({"topic": best, "title": s.topics[best]["title"], "covers": sorted(best_cov),
                      "remedial": False})
        remaining -= best_cov
        candidates.remove(best)
    return picks


def choose_lessons(s, t0, n):
    fr = frontier(s, t0)
    due = set(due_list(s, t0))
    recent_units = {}
    for r in s.progress["recent_lessons"]:
        if (t0 - s2d(r["date"])).days <= 1:
            u = s.topics.get(r["topic"], {}).get("unit")
            recent_units[u] = recent_units.get(u, 0) + 1
    order = {tid: i for i, tid in enumerate(s.topics)}
    picks, used_units = [], {}
    pool = list(fr)
    while pool and len(picks) < n:
        def key(tid):
            t = s.topics[tid]
            u = t.get("unit")
            return (0 if t.get("type", "core") == "core" else 1,
                    used_units.get(u, 0) + recent_units.get(u, 0),   # non-interference / macro-interleaving
                    1 if s.st(tid)["status"] == "failed" else 0,
                    t.get("order", order[tid]))
        pool.sort(key=key)
        tid = pool.pop(0)
        u = s.topics[tid].get("unit")
        used_units[u] = used_units.get(u, 0) + 1
        st = s.st(tid)
        picks.append({"topic": tid, "title": s.topics[tid]["title"], "unit": u,
                      "pages": s.topics[tid].get("pages"),
                      "reattempt": st["status"] == "failed",
                      # due reviews this lesson knocks out via implicit credit
                      "covers_due": sorted(e for e, w in s.transitive_encompassed(tid).items()
                                           if e in due and w >= 0.5)})
    return picks


def cmd_next(args):
    s = get_study(args)
    t0 = today(args)
    due = due_list(s, t0)
    reviews = compress_reviews(s, t0, due)

    def overdue_ratio(tid):
        st = s.st(tid)
        return (t0 - s2d(st["due"])).days / interval(st["reps"]) if st["due"] else 0
    # Remedial first; then the most overdue (relative to interval) so nothing starves;
    # then the reviews that cover the most due topics.
    reviews.sort(key=lambda r: (not r["remedial"], -max(overdue_ratio(c) for c in r["covers"]),
                                -len(r["covers"])))
    shown = reviews[:args.max_reviews]
    covered = {c for r in shown for c in r["covers"]}
    deferred = [t for t in due if t not in covered]
    n_mastered = sum(1 for t in s.topics if s.mastered(t))
    quiz_due = s.progress["lessons_since_quiz"] >= QUIZ_EVERY and n_mastered >= 4
    lessons = choose_lessons(s, t0, args.n)
    if not any(s.st(t)["diag"] for t in s.topics) and n_mastered == 0:
        advice = "No progress yet. Offer a placement diagnostic (diag-next) or start from lessons."
    elif deferred:
        advice = (f"Do the {len(shown)} listed reviews (remedial first), then at least one lesson. "
                  f"{len(deferred)} other due reviews wait for a later session; that is intended.")
    elif quiz_due:
        advice = "Quiz is due: run quiz-select and give a timed, no-reference quiz."
    else:
        advice = "Do remedial reviews, then due reviews, then interleave lessons from different units."
    print(json.dumps({"date": d2s(t0), "due_reviews": len(due),
                      "reviews": shown, "deferred_reviews": len(deferred),
                      "quiz_due": quiz_due, "lessons": lessons,
                      "advice": advice}, indent=2, ensure_ascii=False))


def cmd_status(args):
    s = get_study(args)
    t0 = today(args)
    units = {}
    for tid, t in s.topics.items():
        u = units.setdefault(t.get("unit", "-"), {"total": 0, "mastered": 0})
        u["total"] += 1
        u["mastered"] += s.mastered(tid)
    unit_titles = {u["id"]: u["title"] for u in s.graph.get("units", [])}
    n_m = sum(1 for t in s.topics if s.mastered(t))
    slow = [t for t in s.topics if s.mastered(t) and s.st(t)["speed"] < 0.8]
    print(json.dumps({
        "book": s.graph.get("title"),
        "mastered": f"{n_m}/{len(s.topics)}",
        "percent": round(100 * n_m / max(1, len(s.topics)), 1),
        "xp": s.progress["xp"],
        "due_reviews": len(due_list(s, t0)),
        "remedial_pending": [t for t in s.topics if s.st(t)["remedial"]],
        "frontier_size": len(frontier(s, t0)),
        "lessons_since_quiz": s.progress["lessons_since_quiz"],
        "struggle_topics": [{"id": t, "title": s.topics[t]["title"],
                             "speed": round(s.st(t)["speed"], 2)} for t in slow],
        "units": {unit_titles.get(k, k): f"{v['mastered']}/{v['total']}" for k, v in units.items()},
    }, indent=2, ensure_ascii=False))


def cmd_topic(args):
    s = get_study(args)
    if args.id not in s.topics:
        die(f"unknown topic {args.id}")
    t = s.topics[args.id]
    out = dict(t)
    out["state"] = s.st(args.id)
    out["prereq_titles"] = {p: s.topics[p]["title"] for p in s.prereqs(args.id)}
    out["encompassed_titles"] = {e: s.topics[e]["title"] for e in s.encompasses(args.id)}
    print(json.dumps(out, indent=2, ensure_ascii=False))


def cmd_record(args):
    s = get_study(args)
    t0 = today(args)
    tid = args.topic
    if tid not in s.topics:
        die(f"unknown topic {tid}")
    st = s.st(tid)
    p = s.progress
    res = {"topic": tid, "kind": args.kind, "result": args.result}
    xp = 0
    if args.kind == "lesson":
        st["attempts"] += 1
        if args.result == "pass":
            clean = args.score is None or args.score >= 0.9
            st.update(status="mastered", reps=CLEAN_LESSON_REPS if clean else 1.0, last=d2s(t0),
                      cooldown_until=None, remedial=False)
            if args.score is not None and args.score < 0.8:
                st["speed"] = clamp_speed(st["speed"] * 0.85)
            reschedule(st)
            res["implicit_credit"] = give_implicit_credit(s, tid, t0)
            p["lessons_since_quiz"] += 1
            p["recent_lessons"] = ([r for r in p["recent_lessons"] if (t0 - s2d(r["date"])).days <= 3]
                                   + [{"topic": tid, "date": d2s(t0)}])
            xp = XP["lesson"] if (args.score is None or args.score >= 0.8) else XP["lesson"] // 2
        else:
            st["status"] = "failed"
            st["cooldown_until"] = d2s(t0 + dt.timedelta(days=1))
            st["speed"] = clamp_speed(st["speed"] * 0.85)
            if args.failed_kp is not None:
                k = str(args.failed_kp)
                st["kp_fails"][k] = st["kp_fails"].get(k, 0) + 1
                # Stuck in the same place twice: remediate that KP's key prerequisites.
                if st["kp_fails"][k] >= 2:
                    kps = s.topics[tid]["kps"]
                    keys = kps[args.failed_kp].get("key_prereqs") if args.failed_kp < len(kps) else None
                    res["remedial_flagged"] = flag_remedial(s, keys or s.prereqs(tid), t0)
    elif args.kind in ("review", "remedial"):
        if not s.mastered(tid):
            die(f"{tid} is not mastered yet; teach it as a lesson")
        score = args.score if args.score is not None else {"pass": 1.0, "partial": 0.7, "fail": 0.3}[args.result]
        if args.result == "pass":
            st["reps"] += st["speed"] * (1.0 if score >= 0.9 else 0.75)
            if score >= 0.95 and args.kind == "review":
                st["speed"] = clamp_speed(st["speed"] * 1.05)
            st["last"] = d2s(t0)
            st["remedial"] = False
            reschedule(st)
            res["implicit_credit"] = give_implicit_credit(s, tid, t0)
            xp = XP[args.kind]
        elif args.result == "partial":
            st["reps"] += 0.3 * st["speed"]
            st["last"] = d2s(t0)
            st["remedial"] = False
            reschedule(st)
            xp = XP[args.kind] // 2
        else:
            st["reps"] = max(1.0, st["reps"] / 2)
            st["speed"] = clamp_speed(st["speed"] * 0.85)
            st["last"] = d2s(t0)
            reschedule(st)
            res["remedial_flagged"] = penalize_downward(s, tid, t0)
    xp = args.xp if args.xp is not None else xp
    p["xp"] += xp
    res["xp"] = xp
    res["next_due"] = st["due"]
    s.save()
    log(args.dir, {"date": d2s(t0), **res, "score": args.score, "failed_kp": args.failed_kp})
    print(json.dumps(res, indent=2))


def cmd_quiz_select(args):
    s = get_study(args)
    t0 = today(args)
    m = [t for t in s.topics if s.mastered(t)]
    if not m:
        die("nothing mastered yet")
    # Prefer topics learned since the last quiz, then the ones longest since practice;
    # mix units so the quiz is interleaved.
    last_quiz = s2d(s.progress.get("last_quiz"))

    def key(t):
        last = s2d(s.st(t)["last"])
        fresh = 0 if (last_quiz is None or (last and last > last_quiz)) else 1
        return (fresh, -(t0 - last).days if last else 0)
    m.sort(key=key)
    picks, units = [], {}
    for t in m:
        u = s.topics[t].get("unit")
        if units.get(u, 0) < max(2, args.n // 3):
            picks.append(t)
            units[u] = units.get(u, 0) + 1
        if len(picks) >= args.n:
            break
    for t in m:  # top up if the per-unit cap left the quiz short
        if len(picks) >= args.n:
            break
        if t not in picks:
            picks.append(t)
    import random
    random.shuffle(picks)
    print(json.dumps([{"topic": t, "title": s.topics[t]["title"]} for t in picks],
                     indent=2, ensure_ascii=False))


def cmd_quiz_record(args):
    s = get_study(args)
    t0 = today(args)
    results = dict(item.split("=") for item in args.results.split(","))
    out = {"passed": [], "missed": [], "remedial_flagged": []}
    for tid, r in results.items():
        if tid not in s.topics or not s.mastered(tid):
            continue
        st = s.st(tid)
        if r == "pass":
            st["reps"] += 0.5 * st["speed"]
            st["last"] = d2s(t0)
            reschedule(st)
            out["passed"].append(tid)
        else:
            st["speed"] = clamp_speed(st["speed"] * 0.85)
            out["remedial_flagged"] += flag_remedial(s, [tid], t0)
            out["missed"].append(tid)
    xp = XP["quiz_per_q"] * len(out["passed"])
    s.progress["xp"] += xp
    s.progress["lessons_since_quiz"] = 0
    s.progress["last_quiz"] = d2s(t0)
    s.save()
    out["xp"] = xp
    out["score"] = f"{len(out['passed'])}/{len(results)}"
    log(args.dir, {"date": d2s(t0), "kind": "quiz", **out})
    print(json.dumps(out, indent=2))


def cmd_diag_next(args):
    """Pick the untested topic that best splits the remaining uncertainty: knowing it
    implies its ancestors are known; not knowing it implies its descendants aren't."""
    s = get_study(args)
    ch = s.children()
    untested = [t for t in s.topics if s.st(t)["diag"] is None and not s.mastered(t)]
    if not untested:
        print(json.dumps({"done": True}))
        return
    us = set(untested)
    best = max(untested, key=lambda t: (min(len(s.ancestors(t) & us) + 1,
                                            len(s.descendants(t, ch) & us) + 1), -list(s.topics).index(t)))
    t = s.topics[best]
    print(json.dumps({"done": False, "remaining_untested": len(untested), "topic": best,
                      "title": t["title"], "pages": t.get("pages"),
                      "test_kp": t["kps"][-1]}, indent=2, ensure_ascii=False))


def cmd_place(args):
    s = get_study(args)
    t0 = today(args)
    if args.id not in s.topics:
        die(f"unknown topic {args.id}")
    changed = []
    if args.known == "yes":
        # Placement-passed topics are exempt from scheduled reviews (see exempt()).
        for t in [args.id, *s.ancestors(args.id)]:
            st = s.st(t)
            if not s.mastered(t):
                st.update(status="mastered", reps=1.0, last=d2s(t0), diag="known")
                reschedule(st)
                changed.append(t)
    else:
        for t in [args.id, *s.descendants(args.id)]:
            st = s.st(t)
            if st["diag"] is None and not s.mastered(t):
                st["diag"] = "unknown"
                changed.append(t)
    s.save()
    log(args.dir, {"date": d2s(t0), "kind": "diagnostic", "topic": args.id, "known": args.known})
    print(json.dumps({"topic": args.id, "known": args.known, "updated": len(changed)}))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", required=True, help="study directory for one textbook")
    ap.add_argument("--today", help="override today's date (YYYY-MM-DD), for testing")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("extract").add_argument("pdf")
    pp = sub.add_parser("pages")
    pp.add_argument("start", type=int)
    pp.add_argument("end", type=int, nargs="?")
    sub.add_parser("validate")
    sub.add_parser("init")
    sub.add_parser("status")
    np_ = sub.add_parser("next")
    np_.add_argument("--n", type=int, default=4)
    np_.add_argument("--max-reviews", type=int, default=MAX_REVIEWS)
    sub.add_parser("topic").add_argument("id")
    rp = sub.add_parser("record")
    rp.add_argument("--topic", required=True)
    rp.add_argument("--kind", required=True, choices=["lesson", "review", "remedial"])
    rp.add_argument("--result", required=True, choices=["pass", "partial", "fail"])
    rp.add_argument("--score", type=float, help="fraction of questions correct, 0-1")
    rp.add_argument("--failed-kp", type=int, help="index of the KP where a failed lesson got stuck")
    rp.add_argument("--xp", type=int, help="override XP awarded")
    sub.add_parser("quiz-select").add_argument("--n", type=int, default=8)
    sub.add_parser("quiz-record").add_argument("results", help="t01=pass,t07=fail,...")
    sub.add_parser("diag-next")
    pl = sub.add_parser("place")
    pl.add_argument("id")
    pl.add_argument("known", choices=["yes", "no"])
    args = ap.parse_args()
    args.dir = os.path.expanduser(args.dir)
    {"extract": cmd_extract, "pages": cmd_pages, "validate": cmd_validate, "init": cmd_init,
     "status": cmd_status, "next": cmd_next, "topic": cmd_topic, "record": cmd_record,
     "quiz-select": cmd_quiz_select, "quiz-record": cmd_quiz_record,
     "diag-next": cmd_diag_next, "place": cmd_place}[args.cmd](args)


if __name__ == "__main__":
    main()
