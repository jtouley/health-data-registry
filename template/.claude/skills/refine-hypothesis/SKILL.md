---
name: refine-hypothesis
description: "The refining loop: states the hypothesis, checks the data and whether it's new, names the confounders and what the data can't say, and revises until it's test-ready, needs revising, or should be dropped."
argument-hint: "[your idea in a sentence]"
---

<!-- Generated from src/health_data_registry/helpers.py by `make docs`. Do not edit by hand. -->

# Refine my hypothesis

My idea: $ARGUMENTS. Help me turn it into a hypothesis I can test, one round at a time.
(If nothing was typed after the command, ask me for it in one short question first.)

1. State it as one testable sentence: who, where, when, and what changed. Check it with me.
2. Check the data: the IHME GBD connector for the modelled trend (with uncertainty ranges) up to 2023; this public health data tool's get_series for what was actually reported, including years after 2023 if available, and get_aligned_with_gbd to line the two up. Show one small table side by side and say whether the change is bigger than GBD's uncertainty range. If an answer says 'Page 1 of N', fetch every page and save the rows to one CSV file or artifact first, then build the small table from that file.
3. Check it's new: search PubMed (and OpenEvidence if I have it), then this public health data tool's find_prior_work for conference abstracts PubMed misses (IDWeek, SHEA, APIC, ICID). List what has been done (title, year, venue, link) and say where the gap is. If a tool isn't connected, or a conference or year isn't indexed, say so plainly instead of guessing. Say which conferences and years find_prior_work searched, as its answer lists them. A search with no match doesn't prove a question is new. If find_prior_work says part of the index wasn't searched, name the conferences and years it didn't search, and don't call the question new.
4. Keep a search log as you go, as a table in the same artifact as the card: one row per search, including any that failed or whose tool isn't connected. Give the tool, the date, the exact search words and filters, which databases, conferences and years it searched (for find_prior_work, as its answer lists them), how many results it gave, and which records you read and which you kept, and why. Name each record by its DOI or PMID, or, where it has neither, by its conference, year and abstract number, and list it only once. A conference abstract and a later paper may be the same study: link them for me to check rather than merging them. A review that summarises a study isn't another study. Put no patient information, passwords or abstract text the publisher doesn't let us share in the log.
5. Lay out the closest studies in a short table, one row each: its population, place and setting, its case definition, its reporting period, its units, how cases were found, whether its figures are observed or modelled, and the primary source. Where two sources seem to disagree, add a second table that checks each of those for both, notes when they may share the same inputs, and labels each pair comparable, background only or unresolved. A different case definition or reporting period makes a pair unresolved, never wrong. Keep a count from hospitals or other facilities apart from a count for a whole reporting area: never add them or read one as the other. A broader GBD cause (Candida for a C. auris question) is background only: show it beside the count, never as its equal. Give any reason for a difference as a possibility, citing the primary source, never as the answer.
6. Name the confounders and what the data can't say (case definition changes, provisional years, missing places); run list_caveats and include anything that matters.
7. Revise the sentence and go round again until we agree it is test-ready, needs another revision, or should be dropped.

What we end with: a hypothesis card. The hypothesis in one sentence, the data that supports it (each number with its source and date), what's already published, the confounders, what the data can't say, and a verdict: test-ready, revise or drop. Save the search log as a table in the same artifact, so I can repeat the check and cite it in an abstract.

Rules for this whole conversation: cite every number to the tool it came from, with its source and date; never fill a number from memory or the news; show uncertainty ranges where GBD gives them and say that observed counts have none; flag provisional, suppressed or partial-geography numbers; when an answer comes in pages, fetch every page and save all the rows to one CSV file or artifact rather than pasting them into the chat; and never ask me for, or accept, patient information.
