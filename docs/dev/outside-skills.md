# Installing the outside skills in a session

CLAUDE.md's skills table names the outside skills this repo uses and where each comes from. They are third-party
text, so a session installs only their markdown, with nothing that grants tools or runs code, and outside the repo
(`~/.claude/skills/`), where they are never committed. These are the steps a new session repeats. The two
[ODCS skills](#the-odcs-skills) are versioned in the repo instead, so these steps don't apply to them.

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

## The repo's own skills

`fix-round` and `add-source` are this repo's own skills, versioned at
[.claude/skills/fix-round/SKILL.md](../../.claude/skills/fix-round/SKILL.md) and
[.claude/skills/add-source/SKILL.md](../../.claude/skills/add-source/SKILL.md).
A session opened on the repository loads them from there as project skills, so they are never copied into
`~/.claude/skills/`. That way they can't fall out of step with the repo: a change to one lands through a pull
request like any other file. If either is in
`~/.claude/skills/` from an older session, delete it there, so the repo's copy is the only one.

## The ODCS skills

`odcs-data-contracts` and `odcs-context` are versioned in `.claude/skills/` at the maintainer's request. They come
from [bitol-io/open-data-contract-standard#390](https://github.com/bitol-io/open-data-contract-standard/pull/390),
commit `5e1292fe8284329a346678a99414d024b4121a42`, under the Apache-2.0 licence, which each `SKILL.md` states. Each
folder holds the upstream `SKILL.md` and `references/`, byte for byte.

- **To update them,** copy those files again from a newer commit, change the commit named here, and land it through
  a pull request. Don't edit the copies.
- **The validator script is left out.** `validate_contract.py` fails this repo's lint, and `selftest.py` needs the
  ODCS repository's examples. Where a skill says to run the script, run `uv run health-data-registry validate`,
  which checks every contract against the official ODCS schema.
- **Delete any copy in `~/.claude/skills/`,** as with fix-round, so the repo's copy is the one used.
