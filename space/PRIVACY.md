# Privacy

This connector is for doctors asking about public, population-level data. It has no sign-in and no accounts, and
it sends nothing to an analytics service.

**What this server keeps about you: nothing.** It never writes down what you asked, the words Claude sent to a
tool, or which places, years or SQL you used. It does count which public dataset each tool read, and a dataset's
name can say which condition or place it covers (see below).

**What it counts:** so we can see where the tools let doctors down, the server counts each tool call by three
things:

- which tool was used, such as get_rate;
- how it ended: answered, refused (with the kind of reason, such as no population counts), or failed;
- roughly how long it took: under 1 second, 1 to 5 seconds, and so on.

So we can see which datasets give answers too big to read easily and need to be grouped into fewer rows before
they are served, it also counts, for each dataset a tool read:

- which dataset it was, by the project's own short name for it, such as cdc_nndss_weekly (the name in our
  catalog, never your words). Some names say which condition or place a dataset covers, such as cdc_lyme_county
  or mdhhs_measles_county, so in an hour with only one or two questions the count can show which dataset was used;
- roughly how many rows the tool read from it: none, 1 to 50, 51 to 500, 501 to 4,999, or 5,000 or more, or only
  that reading it failed (it took too long, for example);
- roughly how long the answer was: under 1,000 characters, 1,000 to 10,000, 10,000 to 50,000, over 50,000, or
  very large.

It also counts, by source name only, how often a source was asked for before its figures were loaded.

Once an hour it writes these totals to its own log and starts again from zero: for example, 3 calls to get_rate
in one hour that were refused for lack of population counts and took under a second each, or 2 calls to query_sql
that read 5,000 rows or more from one dataset. None of these counts is tied to you, a session or a question. The
counts never leave the server.

**What it never counts or logs:** your questions, the words or values a tool was given (places, years, SQL, or a
condition as you wrote it), the numbers or other values in an answer, your IP address, your browser or app, or
connection or session identifiers. The server's own log gives times only to the hour. Hugging Face, which runs
the server, notes the time each log line arrives, and a few lines (a warning when the server is overloaded, for
example) are written at the moment a call comes; none of them says which tool was called or what it was asked.

**What it stores:** copies of public data files from the project's open data hub, and of the project's private
saved tables of restricted sources such as WHO, so it doesn't download them again for every question. It reads no
publisher when you ask.

**Never send patient information.** The tools take questions about populations: a condition, places and years.
Don't put anything about a patient into a question.

**Who else is involved:** Claude (run by Anthropic) decides when to call a tool and sends the request; Hugging
Face runs this Space and passes each request to it. Hugging Face records some information about every visit,
such as the IP address (see its [privacy policy](https://huggingface.co/privacy)). When you add this connector in
claude.ai or the Claude apps, the address Hugging Face sees is Anthropic's; when you add it to Claude Code, it is
your computer's. This server receives only the tool requests Claude sends, not your conversation.

Questions or concerns: open an issue at <https://github.com/jtouley/health-data-registry/issues>.
