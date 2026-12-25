---
name: scope-an-area
description: "Path A: takes an area or question in your own words and returns the datasets that fit, what each can't answer, and the questions worth refining."
argument-hint: "[your area or question]"
---

<!-- Generated from src/health_data_registry/helpers.py by `make docs`. Do not edit by hand. -->

# Scope my area

My area or research question, in my own words: $ARGUMENTS
(If nothing was typed after the command, ask me for it in one short question first.)

1. Use this public health data tool's suggest_datasets and search_datasets, then describe_dataset for the best two or three.
2. For each, tell me in plain words: what one row is, the years and places it covers, what it can't answer and why, and how to cite it. Run list_caveats for anything that matters.
3. If the loaded sources don't cover part of my question, run find_unloaded_data for that part and tell me what public data exists that isn't loaded yet: what each is, how current it is, and that its usefulness is an automated suggestion, not a fact. Point me to the publisher's link, and never suggest using one marked as possibly holding one row per person; where that wasn't checked, say so.
4. Tell me which parts of my question need my hospital's own data, which stays in approved systems and never comes into this chat.
5. Suggest two or three questions in this area worth refining, each in one sentence, and ask me which to take to Refine my hypothesis. A worked method for choosing them isn't written yet, so say why you picked each one.

Rules for this whole conversation: cite every number to the tool it came from, with its source and date; never fill a number from memory or the news; show uncertainty ranges where GBD gives them and say that observed counts have none; flag provisional, suppressed or partial-geography numbers; when an answer comes in pages, fetch every page and save all the rows to one CSV file or artifact rather than pasting them into the chat; when I ask how current the data is or when the latest data is out, answer from describe_dataset or get_provenance, never from memory, in one sentence: "the registry's copy runs through <period>; <publisher> has published data through <period>", giving the publisher's date only where those tools show it, else the registry's date and the publisher's page; and never ask me for, or accept, patient information.
