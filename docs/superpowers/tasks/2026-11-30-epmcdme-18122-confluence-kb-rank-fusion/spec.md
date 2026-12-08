# EPMCDME-18122 - Confluence KB search: long page or heading match missing from top_k

Backend repo `codemie` only. Bug, Major.

## Problem

A Confluence search with extra words ("<token> quarterly plan document") misses the target page in the first `top_k` results when the page has more than 20 chunks (title or label match), or when the match is a heading of a short page. Only a filler page comes back.

Measured causes (assignee; the text leg itself returns the target page):
1. `rrf.py:82-83` seeds each chunk with its raw ES `_score`. A text score of about 0.17 loses to a vector score of about 0.9; the rank term adds at most 1/60.
2. The ranking unit is the chunk. Title, tags and header are copied onto every chunk (`_propagate_metadata` in `confluence_datasource_processor.py`), so a filler page with many chunks crowds the top.

Second root cause (part 2, heading case on a short page): a page that starts with intro text before its first heading is indexed with `metadata.header = ""`. `_propagate_metadata` (`confluence_datasource_processor.py:270-278`) sets `header` per section before windowing, so the intro gets `""`. `join_docs_window` then copies the metadata of the first section of each window. A short page with 2 sections is one window and one chunk with `header = ""`, so the header clause (`confluence.py:50`, which matches only that field) finds nothing and the page never enters a search leg. Ranking cannot fix that. Present since the initial commit `afc61fa125`; 9553 only added the search clause.

For these queries the strict `and` clauses return nothing. Only the lenient `or` clause (`LENIENT_FACTOR` 0.25, `confluence.py:30`) gives the target a text hit. The fix depends on it.

## Approach

Confluence only. A new standalone class `LegRRF` in `rrf.py` takes the two legs separately, plus page-cap and guard parameters as constructor arguments. A protected hook `SearchAndRerankKB._fuse(knn, text, doc_paths)` in `kb.py` has a default body equal to today's `extend` plus `_rrf_fusion` (`kb.py:145-148`). Only `SearchAndRerankConfluence` overrides it. Its `_fuse` only passes its ClassVars to `LegRRF`; collapse and guard live inside `LegRRF`. Base KB, Marketplace, `code.py` and `tool.py` are unchanged.

`LegRRF` is not a subclass of `RRF`. The routed-pages sort and the dedup (`_filter_duplicates`) move out of `RRF` into module-level functions in `rrf.py`; `RRF` delegates to them and `LegRRF` calls them. `RRF` behaviour is identical and `test_rrf.py` stays unchanged. One docstring line on `RRF` says the default path is raw-score seeded.

Pipeline of the Confluence path, in this order:
1. **Split routed hits out of both legs.** Routed pages stay first and unbounded, as today.
2. **Collapse the non-routed text leg.** Dedup by `source_field` + chunk number first, then walk the leg in raw-score order. Keep at most `PER_PAGE_CHUNKS=2` chunks per page. The best-ranked page may keep `TOP_PAGE_CHUNKS=5`.
3. **Rank per leg.** Each leg is ranked 0-based by raw score (raw scores only order within a leg; ties go to first appearance). A chunk scores the sum of 1/(60+rank) over the legs it appears in.
4. **Text-leg guard.** The best chunk of each of the first G distinct pages of the collapsed non-routed text leg goes first, counted inside `top_k`, where G = `min(GUARD_PAGES=3, top_k // 3)`. A candidate must score at least `GUARD_MIN_RATIO` of the best raw score of the non-routed text leg. The floor and the distinct pages come from the non-routed leg only: a routed page's path match scores about 13.5 against the target's about 0.16 (ratio 0.012), so a floor taken from a leg that holds a routed page would drop the target whenever routing picks a page. Fewer candidates mean fewer guard hits, with no padding.

The guard differs from routed pages: routed pages are LLM-selected, unbounded and first; guard hits are text-leg-selected, bounded and placed after them. The vector list is never mutated. The Langfuse span `rrf_fusion` is kept, one span per path (the default `_fuse` calls the decorated `_rrf_fusion`; the Confluence override has its own decorated method).

Retirement path: raw-score seeding stays in `RRF` for base KB, Marketplace, code and tool until follow-up (a), owner PO. Follow-up (a) is then a class name and two-list argument change at each call site.

Supported bound: with up to 2 other pages ahead of the target in the non-routed text leg, and the target within the first 100 text hits, the target is in `top_k`. With 3 or more it is not guaranteed.

## Acceptance criteria

Ticket ACs map to AC1-AC6. AC7-AC11 carry the PO story's AC6 and NG1-NG3 and the review settlements. AC12 is part 2 (the heading metadata).

- AC1 (ticket 1): a title-token query with extra words on a page of more than 20 chunks returns that page's URL in `top_k`, with a 30+ chunk filler page in the vector leg.
- AC2 (ticket 2): the same for a label (`tags`) query.
- AC3 (ticket 3): a heading-token query on a short page returns the page in `top_k` for any heading of the window (the value `header` holds). Needs part 2 (below) and a reindex; ranking alone cannot do it.
- AC4 (ticket 4): short pages are still found by plain title and by plain label query, in both fusion modes.
- AC5 (ticket 5): search after a full reindex still works. Verified live: the label query is run once after a reindex. The title case does not need a reindex. The heading case does (part 2 changes what is stored), and existing Confluence data sources need a full reindex for it.
- AC6 (ticket 6): the weights decision is recorded. Code weights 0.6/0.6/0.15 (header lowered from 0.3 by the heading review, see Decisions), lenient 0.25 and the AC-3 wording stay. The 9553 files (`docs/superpowers/tasks/2026-11-24-epmcdme-9553-confluence-data-source-missed-search/`) were read line by line. Lines aligned with the code (title 0.6, tags 0.6, header 0.15, plus a lenient `or` clause at 0.25 per field, `confluence.py:25-39`):
  - `spec.md:30` holds the old values 1.0/1.0/0.5 and the `and`-only shape: numbers and the lenient clause go in.
  - `spec.md:71` holds the old values (title and tags 1.0, header 0.5): numbers go in.
  - `plan.md:28` holds the old values 1.0/1.0/0.5 and the `and`-only shape: numbers and the lenient clause go in.
  - `spec.md:47` holds no values (it says "boost constants above"). It says "three metadata clauses", the old shape (the code builds an `and` and a lenient `or` clause per field): wording only.
  - `spec.md:70` holds no values. It names `operator: and` only, the old shape: wording only.
  - `plan.md:30-36` holds no values, only the ClassVar names. Its snippet shows the `and`-only clause shape: wording only.
  - `plan.md:50` holds no values and no clause shape: not edited.
  Lines 59 and 72 of `spec.md` are marked "superseded by EPMCDME-18122 for Confluence", not rewritten (line 72 is a requester decision on crowding). `spec.md:81` is not edited. Same MR.
- AC7: for a text leg of lenient hits only, at most N pages absent from today's top 10 enter the new top 10 (N from the live comparison). If the guard is dropped after the live run, AC7 is checked on fusion alone.
- AC8: the default `_fuse` output is identical to today's for the same inputs. Base KB, Marketplace, code and tool results are unchanged.
- AC9: routed pages come first and are not displaced. Pages of exactly 20 chunks (routable, `<=` at `kb.py:226`) and 21 chunks (not routable) both work.
- AC10: `top_k`, the routing limit, the title and tags boosts, the 20-chunk cap, summary format and the API do not change. Indexing changes only as AC12 says.
- AC11: the supported bound above holds on the unit fixtures for 1 and 2 other pages. The 4-page case is documented, not asserted.
- AC12 (part 2): `join_docs_window` sets `header` to the distinct non-empty headings of the window's sections, in order, joined by a single space (instead of the first section's heading). A page with no headings gets `header = ""`. No separate `headings` field is stored: one field is enough. `HEADER_BOOST` is 0.15 (was 0.3) because the joined header matches more often. `git_faq_datasource_processor.py` has its own copy of this code and is not changed.

## Test requirements (unit, fixed scores, no ES)

- Long page: text score about 0.17 against 30 filler chunks in the vector leg. Same for the label query and for the heading query on a short page.
- Lenient pin: the text leg returns the target only via the lenient clause. The test fails if the lenient clause is removed.
- Crowding: M=5, 10 and 25 filler chunks above the target in the text leg, with the filler also in the vector leg. 1 and 2 filler pages assert the target in `top_k`. The 4-page case is not asserted.
- Routed page in the text leg with a score about 13.5 and the target at about 0.16: the target still gets its guard slot (floor from the non-routed leg only). Also: a routed page holding the best-page slot does not shrink the bound.
- Guard: a strong text-only hit with heavy leg overlap stays in the top 10 only with the guard. It is counted inside `top_k`. Distinct pages count toward the budget. The floor excludes a page whose only text match is a weak lenient hit. G is tested at `top_k` = 1, 2, 3 and 10 (0, 0, 1, 3 guard pages).
- Mixed query: one non-routed body-phrase hit plus a lenient-only target. Records the result; the outcome feeds the live `GUARD_MIN_RATIO` choice.
- Dedup: a chunk repeated with the same source and chunk number but a different `_id` counts once against `PER_PAGE_CHUNKS`.
- Pages of exactly 20 and 21 chunks. Short page by plain title and by plain label, in both modes.
- Default-mode output equals today's, plus one regression test each for base KB, Marketplace, code and tool.
- Default `_fuse` call shape: it still calls `kb.RRF` once with the flat list `[knn..., text...]`, with no tuple unpacking and no change to the call. The existing mocks at `test_kb.py:264`, `:311` and `:348` depend on it.
- Routed pages first and not displaced. Empty text leg. Vector list not mutated. Only Confluence overrides `_fuse`. One `rrf_fusion` span on each path.
- Existing tests stay unchanged: `test_rrf`, `test_kb` (call pins at `test_kb.py:240-283` and `:920-960`), `test_confluence` (boosts pinned), `test_confluence_es_integration`, `test_code`, `test_search_and_rerank*`.

## Live verification (dev, not CI)

Index `admin@codemie.ai-confl-bug-test` (ES localhost:9200), called through `search_kb` directly. Read the raw Coverage lines, not an assistant's answer, because LLM routing is non-deterministic. Before building, run the three target queries and record the target's rank in the raw text leg and the strict-clause hit counts.
- Target queries: "find Zorblax quarterly plan document", "find quenvarth quarterly plan document", "quenvarth", "find Drimlock quarterly plan document".
- Controls: Zorblax; Zorblax Maintenance Manual; find Zorblax Maintenance Manual quarterly plan document; Velquor; Drimlock rollout checklist.
- Add a second filler page and a filler page matching title words. Run 20-30 descriptive queries including common-word ones ("how to read the reference manual") and body-phrase queries on a page of more than 20 chunks. Compare today's top 10 with the new top 10 (overlap, human relevance, chunks per page before and after, whether the answering chunk stays). This measures lenient noise, gives N for AC7 and sets `GUARD_MIN_RATIO`. Record best text score, target score and shard count per query: BM25 scores depend on index size, so the ratio may not transfer to production. Include a run with 3-5 routed pages to see whether the target survives the 100-hit cap.
- If body-phrase queries lose chunks, apply the 2-chunk cap only to chunks that matched through metadata or lenient clauses, or raise `PER_PAGE_CHUNKS`.
- The chosen ratio and the measurements go in the MR.

## Decisions

- Pipeline order: split routed hits out of both legs, collapse the text leg, rank per leg, then guard, with the floor and distinct pages from the non-routed text leg only, over collapsing before the routed split or taking the floor from the mixed leg: answers where the guard's floor comes from — user, answers AR-1
- Guard budget `min(GUARD_PAGES, top_k // 3)` over a fixed 3: answers what happens at small `top_k` — user, answers AR-1
- Rename "exact-match guard" to "text-leg guard" over keeping the name: it collides with the routed exact-path lane — user, answers AR-1
- AC7 as a cap of N new pages for lenient-only text legs (N measured live), checked on fusion alone if the guard is dropped, over "ranks as before" — user, answers AR-1
- `LegRRF` standalone and leg-taking over a `RRF` subclass: answers how the new fusion relates to `RRF` — user, answers AR-2 (supersedes the earlier subclass decision)
- Extract the routed sort and dedup into module-level functions that `RRF` delegates to over copying the sort: one home for the rule — user, answers AR-2
- Collapse and guard inside `LegRRF`, with the Confluence `_fuse` passing only ClassVars, over putting them in `_fuse` — user, answers AR-2
- Raw-score seeding stays for base KB, Marketplace, code and tool until follow-up (a), owner PO, over ticketing it now — user, answers AR-2
- Supported bound stated as 2 other pages (target within the first 100 text hits), 3 or more not guaranteed, over a looser "roughly 3 pages" — user, answers AR-3
- Keep the text-leg collapse over a page-level model: a page-level model was simulated on synthetic legs and rejected (2 filler pages: 2 target chunks against 1; but 2 chunks fewer on a bare-title query; no change at 4+ pages) — user, answers AR-3
- Per-leg rank fusion on the Confluence path only over raw-score seeding: answers why the target page loses to filler.
- Keep weights 0.6/0.6/0.3, lenient factor 0.25 and the AC-3 wording over the 9553 spec's 1.0/1.0/0.5: answers the ticket's weights-vs-wording question. Commit `a2a59f60f3` lowered them on purpose. Changed later by the heading review (next decision): header boost is now 0.15.
- Any heading of a window is searchable: `header` holds all distinct non-empty headings joined by a space, `HEADER_BOOST` 0.3 to 0.15, no new field and no new clause, over a first-heading-only `header` — answers the automated review comment "First-heading-only metadata narrows required heading coverage" (it was right: the ticket's heading criterion has no first-heading restriction). At 0.3 the case `find Zorblax quarterly plan document` dropped from 5 to 2 chunks of the long page, at 0.15 it keeps 4; finding a rare second-heading token is the same at every boost from 0.3 to 0.02. Strict clauses cannot match extra words, and `or` with `minimum_should_match: 2` misses the one-word case.
- Update numbers in 9553 lines 30, 47, 71 and `plan.md:28`; mark lines 59 and 72 superseded; leave line 81 — user, answers AR-4
- Extend that list after reading the remaining lines: `spec.md:70` and `plan.md:30-36` are listed for clause shape only, and `spec.md:47` and `plan.md:50` are recorded as holding no values (AC6), over leaving them unchecked — user
- A protected `_fuse` hook, overridden only by Confluence, over changing shared fusion: it follows the `_extra_text_clauses` pattern.
- Do not reuse the in-place `extend` at `kb.py:145` on the new path, so the vector list stays unmutated.
- Keep the lenient clause and add no `minimum_should_match` over tightening it now: the fix depends on it. A comment on `LENIENT_FACTOR` and on the Confluence `_fuse` says so.
- Guard counted inside `top_k` over adding it on top, with no padding when candidates are fewer.
- `GUARD_MIN_RATIO` is measured live and recorded over fixing a value now. Measured and set to 0.02 on synthetic indexes (CR-003; basis in the MR description, !5028): below the lenient-only target ratios (0.027, 0.032), above the 0.011 noise case. The guard is dropped if it never changes the top 10 in the live comparison; the floor sweep showed it does change some top 10s, so it stays.
- A chunk limit of 2 per page, 5 for the best page, over a page-score model.
- Follow-ups are not ticketed and the PO decides them: (a) rank-based fusion for base KB, Marketplace, code search and toolkit lookup; (b) flip QA's three strict-xfail tests (codemie-test-harness PR #173).

## Non-goals

- NG1: no change to the routing limit (20 chunks, `kb.py:226`).
- NG2: no change to `top_k`.
- NG3: other data sources keep today's behaviour: base KB, Marketplace, code search and toolkit lookup.
- No change to the title and tags boosts, lenient factor, summary format, REST API or SDKs. `HEADER_BOOST` goes from 0.3 to 0.15. Indexing is unchanged except for the part 2 metadata change in AC12 (`header`); chunk text, chunk count and windowing are the same.
- No guarantee when 3 or more other pages outrank the target in the text leg.
- No change to `RRF` behaviour; only the extraction of shared functions and one docstring line.
- No new settings, flags or migrations.

## Open risks

- The change is built (parts 1 and 2). The numbers come from synthetic indexes of 72 and 188 chunks and are indicative; no real traffic was used. The live QA rows with the final code are not run yet.
- The ticket's "two or more filler pages" clause is partly met (up to 2 pages). The "filler matches the title" clause is not guaranteed past that.
- The bound assumes the target passes the guard floor. A non-routed body-phrase hit that sets the best text score can put a lenient-only target under it. Measured live.
- Lenient noise: rank-only gives lenient hits real weight, seen on one query (2 extra chunks, relevance not judged).
- The text leg is capped at 100 hits before the collapse, and routed-path chunks share that cap. A very long filler page can push the target out. Not measured.
- Routed hits sit outside `top_k`, so the result can exceed `top_k`.
- LLM routing errors silently return `[]`, so results can differ run to run.
- Page authors can influence ranking through title and labels.

## MR notes (required)

- The three QA strict-xfail tests (codemie-test-harness PR #173) will XPASS-fail by design once this lands.
- The lenient clause is load-bearing for this fix. Removing it leaves rank-based fusion with nothing to rank.
- The supported bound is conservative: on the unit fixtures the target is found with 1 and 2 other pages and is missing with 3.
- State the supported bound (2 other pages) and say the ticket's "two or more filler pages" clause is partly met. State the collapse trade-off.
- Follow-up (a) is open, owner PO: raw-score seeding at `rrf.py:82-83` remains for base KB, Marketplace, code and tool.
- Page authors can influence ranking through title and labels.
