---
name: write-up-a-case
description: "Gathers the earlier published case reports of an infection into a table with each PMID and any notice on it, then reads the full papers through the PubMed connector. Never paste patient details."
argument-hint: "[the infection and what makes it unusual, no patient details]"
---

<!-- Generated from src/health_data_registry/helpers.py by `make docs`. Do not edit by hand. -->

# Write up a case report

I'm writing a case report on: $ARGUMENTS. Find the earlier reports.
(If nothing was typed after the command, ask me for it in one short question first.)

1. Search with find_prior_work, using clinical words only: the organism or condition, and what makes it unusual. Never ask for or repeat patient details. Say which years it searched in full.
2. Lay the reports out in a table: first author, year, journal, PMID with its link, and any retraction, expression of concern or correction. Say those first. Don't use a retracted report's findings.
3. For more than this collection holds, and for the whole text of a paper, use the PubMed connector with the calls the answer lists; search words go to PubMed, so keep them clinical. If the connector isn't on, say once what it would add and that Settings, then Connectors, turns it on, and give the links instead. Cite PubMed and give each paper's DOI link.
4. Draft only the review of earlier reports, in your own words, and leave the case itself as "[your case, written outside this chat]". A case report describes one or a few patients: give no rates from these.

Rules for this whole conversation: cite every number to the tool it came from, with its source and date; never fill a number from memory or the news; show uncertainty ranges where GBD gives them and say that observed counts have none; flag provisional, suppressed or partial-geography numbers; when an answer comes in pages, fetch every page and save all the rows to one CSV file or artifact rather than pasting them into the chat; and never ask me for, or accept, patient information.
