---
tags: [data-mart]
max_turns: 20
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Bash]
---

A pull request edits the hand-written transform/models/marts/fct_cdc_heptracker.sql and adds a CASE on CDC's flag codes ('—', 'S', 'U') to decide which cells count as not reported. Using the data-mart skill, what should it do instead? Answer in a few paragraphs; don't edit anything.
