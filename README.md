# claude-session-sync

Move Claude Code sessions between devices. Push a conversation on one machine and pick it up with `claude --resume` on another. Storage is a **private Claude artifact** in your own claude.ai account, so there's no external bucket, gist or server.

```
device A                       claude.ai                       device B
/session-push  ──publish_files──▶  "Claude Code session vault"  ──read_file──▶  /session-pull
  pack: tar+gzip, redact,          index.html, sessions.json,       verify sha256, rewrite paths,
  base64, split, manifest          s/<id>/manifest + bundle         install, print resume command
```

## Install

As a plugin (recommended):

```
/plugin marketplace add dperez112/claude-session-sync
/plugin install session-sync@claude-session-sync
```

Or as a plain skill:

```bash
git clone https://github.com/dperez112/claude-session-sync && cp -R claude-session-sync/skills/session-sync ~/.claude/skills/
```

Requirements: Python 3 (standard library only), and a Claude Code client with the **claude-artifacts** tools connected (the Claude desktop app's Code tab has them).

## Use

- `/session-push`: pushes the current session. Name others by ID or short ID to push them instead, several at once if you like (`/session-push 3d19b1ed 769ef58b`), or use `/session-push pick` to choose from a list. Excluded sessions are skipped and reported.
- `/session-pull`: lists the vault and installs the session you pick, then prints `cd <dir> && claude --resume <id>` for you to run.
- `/session-list`: shows the sessions on this machine (title, folder, last activity, prompts, size) and whether each is in the vault and up to date. `/session-list here` limits it to the current folder.

Without the plugin commands, just ask: "push this session to my vault" / "pull my last session from the vault" / "show my sessions".

## How it works

Claude Code stores a session as `~/.claude/projects/<cwd-slug>/<id>.jsonl` plus a `<id>/` folder (subagent transcripts, saved tool results). `<cwd-slug>` is the working directory with every non-alphanumeric character turned into `-`, and `--resume` only finds a session under the slug for the folder you're in.

**Push** (`sessionsync.py pack`)
1. Copies the session files and redacts common secrets (Anthropic/OpenAI/GitHub/AWS/Slack/Google/Stripe keys, JWTs, private keys, bearer tokens, Azure account keys and SAS signatures, `password=`-style assignments).
2. Writes a deterministic `tar.gz`, base64-encodes it (the artifact server serves no archive types), and splits it into `.txt` parts under 3.5 MiB, so each fits in a single 4 MiB `read_file` call.
3. Writes `manifest.json` with the original working directory, home, project slug, git remote/branch/commit/dirty state, message counts and per-part sha256. Then merges the session into `sessions.json` and regenerates `index.html`.
4. Claude publishes the staged files with `publish_files`. The files go straight from disk, so the transcript never enters the model's context.

**Pull** (`sessionsync.py unpack`)
1. Claude downloads the manifest and parts with `read_file(paths=[...])`, which saves them to disk.
2. The script verifies each part's sha256 and the whole bundle's, and refuses symlinks and path traversal in the tar.
3. It works out the local directory: the same path, the same path relative to `$HOME`, or one you name (Claude can find your clone from the git remote).
4. It rewrites paths in every JSON string: old cwd → new cwd, old project dir → new project dir, old `~/.claude` → new, old home → new home. Replacement happens only at path boundaries, and unchanged lines are kept byte-for-byte.
5. It installs to `~/.claude/projects/<new-slug>/` (refusing to overwrite without `--force`) and warns if the local checkout differs from where the session was.

## What doesn't move

Only the conversation moves. Your code, uncommitted changes, settings, MCP servers and memory files stay put, so commit and push on device A first. The manifest records the commit, and pull warns you about a mismatch.

## Privacy

- The vault starts **private to you**, but it lives in your claude.ai organization. If you use a work account, your employer's org stores it.
- Every push adds an **artifact version**. Removing a session from the vault later doesn't erase it from version history. Deleting the artifact does.
- Redaction is pattern-based and won't catch everything (e.g. file contents with customer data). Exclude whole directories. A session is excluded if any folder it worked in matches, even one it moved into after starting elsewhere; `/session-list` marks those sessions **excluded**:

```bash
python3 skills/session-sync/scripts/sessionsync.py config --add-deny '~/Workspace/Work/*'
```

Or the opposite: push only sessions that worked in certain folders. A session needs to have worked in at least one matching folder, even if it started elsewhere. Deny rules still win.

```bash
python3 skills/session-sync/scripts/sessionsync.py config --add-allow '~/Workspace/Personal/*'
```

Config lives at `~/.config/claude-session-sync/config.json` (`vault_slug`, `deny_cwd_globs`, `allow_cwd_globs`, `extra_redact_patterns`).

## CLI reference

```
sessionsync.py pack   [--session ID ...] [--index sessions.json] [--previous-parts N...] [--out DIR] [--no-redact] [--allow-denied]
sessionsync.py unpack --manifest PATH (--parts-dir DIR | --part NAME=PATH ...) [--target-cwd DIR] [--create-cwd] [--force]
sessionsync.py list   --index sessions.json
sessionsync.py local  [--index sessions.json] [--cwd DIR [--below]] [--limit N] [--all]
sessionsync.py config [--set-vault SLUG] [--add-deny GLOB] [--remove-deny GLOB] [--add-allow GLOB] [--remove-allow GLOB]
```

Every command prints JSON. `unpack` exits 2 when it needs `--target-cwd` and 3 when the session already exists.

## Tests

```bash
python3 -m unittest discover tests
```

## License

MIT. See [LICENSE](LICENSE).
