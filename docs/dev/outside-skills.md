# Installing the outside skills in a session

CLAUDE.md's skills table names the outside skills this repo uses and where each comes from. They are third-party
text, so a session installs only their markdown, with nothing that grants tools or runs code, and outside the repo
(`~/.claude/skills/`), where they are never committed. These are the steps a new session repeats.

## For each skill in the table

1. **Find the skill's folder in its source repository.** It is the folder that holds a `SKILL.md`. For example,
   `plugins/sharp-edges/skills/sharp-edges/` in trailofbits/skills, `skills/better-writing/` in jakubkrehel/skills,
   or `plugins/cicd-automation/skills/github-actions-templates/` in wshobson/agents. Read its `SKILL.md` on GitHub
   first and list the other files it links to (often a `references/` folder).
2. **Download the markdown files only**, pinned to a specific commit SHA rather than `main`, into a scratch folder
   of their own:
   `curl -sSfL https://raw.githubusercontent.com/<owner>/<repo>/<commit-sha>/<path>/SKILL.md -o <scratch>/SKILL.md`,
   then the same for each linked `.md` file. Never clone the repository, and never download scripts, binaries,
   `package.json`, `requirements.txt` or anything else the skill folder holds.
3. **Check that nothing executable came along.** Every downloaded file must be plain markdown with no shebangs and
   no inline shell-command syntax (bang plus backticks):
   `find <scratch> -type f ! -name '*.md'` prints nothing, `grep -rlE '^#!' <scratch>` prints nothing, and
   ``grep -rn '!\`' <scratch>`` prints nothing. Read each file once, as you would third-party code. A skill whose
   instructions need its scripts, an installer, an API key or a network install is skipped (CLAUDE.md, "Rules for
   every skill").
4. **Replace the front matter with an allowlist (`name` and `description` only)** so neither `allowed-tools:`
   (single-line or YAML list form) nor `hooks:` can survive, and install:

   ```sh
   mkdir -p ~/.claude/skills/<name>/references
   # Keep only the body after the second '---', prefixed with minimal front matter:
   { printf -- '---\nname: <name>\ndescription: <one-line description>\n---\n'; \
     awk 'BEGIN{n=0} /^---$/{n++; next} n>=2{print}' <scratch>/SKILL.md; \
   } > ~/.claude/skills/<name>/SKILL.md
   cp <scratch>/references/*.md ~/.claude/skills/<name>/references/   # only if the skill has references
   grep -rnE '^(allowed-tools|hooks):' ~/.claude/skills/<name>/       # prints nothing
   ```

   `<name>` is the `name:` in the skill's front matter, so `/<name> <PR number>` starts it.
5. **Start review agents after installing.** A fresh agent loads the skills present when it starts, so install a
   skill before the review round that names it.

## The fix-round skill

`fix-round` is this repo's own skill, versioned at [.claude/skills/fix-round/SKILL.md](../../.claude/skills/fix-round/SKILL.md).
A session opened on the repository loads it from there as a project skill, so it is never copied into
`~/.claude/skills/`. That way it can't fall out of step with the repo: a change to it lands through a pull request
like any other file. If `~/.claude/skills/fix-round/` exists from an older session, delete it, so the repo's copy
is the only one.
