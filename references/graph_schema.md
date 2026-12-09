# Building the knowledge graph (`graph.json`)

The knowledge graph drives everything else: which lessons are unlocked, what gets
reviewed, and where to send the student when they struggle. Spend real effort here.
A thin graph (one topic per textbook section) throws away most of the benefit.

## Schema

```json
{
  "title": "Introduction to Probability (Blitzstein & Hwang, 2nd ed.)",
  "source_pdf": "/Users/me/Downloads/probability.pdf",
  "units": [
    {"id": "u1", "title": "Ch 1: Probability and counting"},
    {"id": "u2", "title": "Ch 2: Conditional probability"}
  ],
  "topics": [
    {
      "id": "t003",
      "title": "Counting with the multiplication rule",
      "unit": "u1",
      "order": 3,
      "pages": [14, 16],
      "type": "core",
      "summary": "If an experiment has n1 outcomes then n2 ..., total is n1*n2*...",
      "prereqs": ["t001"],
      "encompasses": {"t001": 0.5},
      "kps": [
        {"title": "Two-stage experiments", "key_prereqs": ["t001"]},
        {"title": "k-stage experiments and tree diagrams", "key_prereqs": []},
        {"title": "Sampling with replacement (n^k)", "key_prereqs": ["t001"]}
      ]
    }
  ]
}
```

Field meanings:

| Field | Meaning |
|---|---|
| `id` | Short stable id (`t001`...). Never renumber after the student has started; append instead. |
| `unit` | Chapter or cluster. Used for interleaving: lessons from different units are mixed. |
| `order` | Position in the book. Tie-breaker when choosing among available lessons. |
| `pages` | `[start, end]` **PDF page numbers** (as in the `=== PAGE n ===` markers, not printed page numbers). Used to pull source text when teaching. |
| `type` | `core` or `supplemental`. Core topics are prioritised. Mark tangents, historical notes and optional starred sections supplemental. |
| `summary` | 1-3 sentences: the essential idea or skill. Helps you teach without re-reading the whole page range. |
| `prereqs` | Topics that must be mastered before this one is unlocked. Use **direct** prerequisites only; transitive ones are implied. |
| `encompasses` | `{topic_id: weight}`. When the student practises this topic, how much does it also exercise that simpler topic? 1.0 = a full component (every problem here fully practises it); 0.5 = substantially; 0.2 = touches it. Only list ancestors. This is what makes implicit review (repetition compression) work. |
| `kps` | Knowledge points: 2-5 increasingly difficult sub-skills within the topic. Each becomes one worked example + practice questions in a lesson. |
| `kps[].key_prereqs` | The earlier topics that this specific KP actually leans on. If the student gets stuck at this KP twice, these are remediated. They can be several steps back in the graph. |

## How to carve a textbook into topics

1. **Read the table of contents and skim each chapter first.** Build the units list from the chapters.
2. **Split finely.** A typical textbook section contains 2-5 topics. A topic should be
   teachable in one sitting of roughly 10-20 minutes: one new idea plus its 2-5 increasingly
   hard cases. If a section introduces a definition, a theorem, and two techniques, that's
   probably three or four topics. The aim is around 10x finer than the book's own
   chapter/section structure. Each step on the staircase should be short enough to climb.
3. **Order KPs from simplest case to full generality.** KP1 is the bare concept on the easiest
   example; later KPs add complications (negative numbers, edge cases, multi-step, word
   problems, the general form).
4. **Add prerequisites from what the topic actually uses**, not just from book order. Two
   adjacent sections are often independent; a chapter-7 topic may depend directly on a
   chapter-2 one. Independent branches are good: they let the student work on several
   things at once and interleave.
5. **Include integration topics.** After a cluster of skills, add topics such as "Applications
   of X to Y", "Choosing between methods A, B, C", or "Multi-step problems combining ...".
   These exercise many earlier topics (high encompassing weights). They make review
   efficient and build the connections that lead to deep understanding.
6. **Prerequisites from outside the book.** If the book assumes background (e.g. calculus,
   linear algebra, basic statistics) that the student may lack, add a small `u0`
   "Foundations" unit with those topics. Base them on standard knowledge, with `pages: null`.
   The diagnostic decides whether they're needed.
7. **Non-math books.** The same structure works. KPs become sub-claims, mechanisms, or
   applications. Practice questions become retrieval prompts ("explain why", "predict what
   happens if", "classify this case", "apply to this scenario"). Prereqs are concepts you
   need to understand first.

## Working in batches

For long books, build the graph chapter by chapter: read a chapter's pages with
`study.py pages`, write its topics, and move on. Run `study.py validate` at the end and fix
every error. Warnings about KP counts or non-ancestor encompassings deserve a look but
aren't fatal. Then run `study.py init`.

If the graph later turns out wrong (a topic too big, a missing prereq), edit `graph.json`
and re-run `init`. It merges new topics into existing progress. Split an overloaded
topic by adding new ids rather than renaming existing ones.
