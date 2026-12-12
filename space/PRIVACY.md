# Privacy

This connector is for doctors asking about public, population-level data. It has no sign-in and no accounts, and
it sends nothing to an analytics service.

**What this server keeps about you: nothing.** It never writes down what you asked, the words Claude sent to a
tool, or which conditions, places, years or SQL you used.

**What it counts:** so we can see where the tools let doctors down, the server counts each tool call by three
things:

- which tool was used, such as get_rate;
- how it ended: answered, refused (with the kind of reason, such as no population counts), or failed;
- roughly how long it took: under 1 second, 1 to 5 seconds, and so on.

It also counts the size of each answer, so we can see where an answer is too big and the data needs summing up
further before it is served:

- which public data set the tool read, by the project's own short name for it, such as cdc_nndss_weekly (the
  name in our catalog, never your words);
- roughly how many rows it read from that data set: none, 1 to 50, 51 to 500, 501 to 4,999, or the limit of 5,000;
- whether the limit of 5,000 rows cut the answer short;
- roughly how long the answer was: under 1,000 characters, 1,000 to 10,000, 10,000 to 50,000, over 50,000, or too
  long to send.

Once an hour it writes these totals to its own log and starts again from zero: for example, 3 calls to get_rate
in one hour that were refused for lack of population counts and took under a second each, or 2 calls to query_sql
that read 5,000 rows from one data set. None of these counts is tied to you, a session or a question. The counts
never leave the server.

**What it never counts or logs:** your questions, anything a tool was asked for (conditions, places, years or SQL),
the numbers or other values in an answer, your IP address, your browser or app, or connection or session
identifiers. The server's own log gives times only to the hour. Hugging Face, which runs the server, notes the
time each log line arrives, and a few lines (a warning when the server is overloaded, for example) are written at
the moment a call comes; none of them says which tool was called or what it was asked.

**What it stores:** copies of public data files from the project's open data hub, so it doesn't download them
again for every question. Data from WHO is read from WHO when asked, held in memory for a few minutes, and never
written to disk.

**Never send patient information.** The tools take questions about populations: a condition, places and years.
Don't put anything about a patient into a question.

**Who else is involved:** Claude (run by Anthropic) decides when to call a tool and sends the request; Hugging
Face runs this Space and passes each request to it. Hugging Face records some information about every visit,
such as the IP address (see its [privacy policy](https://huggingface.co/privacy)). When you add this connector in
claude.ai or the Claude apps, the address Hugging Face sees is Anthropic's; when you add it to Claude Code, it is
your computer's. This server receives only the tool requests Claude sends, not your conversation.

Questions or concerns: open an issue at <https://github.com/jtouley/health-data-registry/issues>.
