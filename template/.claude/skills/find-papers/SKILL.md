---
name: find-papers
description: "Lists the conference abstracts and case reports held here, then searches published papers through the OpenAlex connector. Never paste patient details."
argument-hint: "[the topic, no patient details]"
---

<!-- Generated from src/health_data_registry/helpers.py by `make docs`. Do not edit by hand. -->

# Find papers beyond this collection

Find what has been published on: $ARGUMENTS
(If nothing was typed after the command, ask me for it in one short question first.)

1. Search with find_prior_work, using clinical words only: the organism or condition and what you want to know about it. Search words leave this chat, so never ask for or repeat patient details.
2. Then run the OpenAlex connector call the answer lists, for papers beyond this collection. If the connector isn't on, say once what it adds (a free index of published papers, preprints and meeting abstracts) and that Settings, then Connectors, then OpenAlex turns it on with a free account, and give the answer's openalex.org link instead.
3. List what you found: title, first author, year, journal and link, saying which came from this tool and which from OpenAlex. Say any retraction first. A search with no match doesn't show the topic is unstudied.

Rules for this whole conversation: cite every number to the tool it came from, with its source and date; never fill a number from memory or the news; show uncertainty ranges where GBD gives them and say that observed counts have none; flag provisional, suppressed or partial-geography numbers; when an answer comes in pages, fetch every page and save all the rows to one CSV file or artifact rather than pasting them into the chat; and never ask me for, or accept, patient information.
