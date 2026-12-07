---
name: session-sync
description: Move Claude Code sessions between devices using a private Claude artifact (the "session vault") as storage. Use when the user wants to push, upload, save, send or sync the current (or another) Claude Code session so they can continue it on another computer, or to pull, download, restore, import or resume a session that was pushed from another device. Also use to list or show the user's Claude Code sessions or conversations on this machine, and what is in the vault.
---

# Session sync

Claude Code keeps each session at `~/.claude/projects/<cwd-slug>/<session-id>.jsonl`, plus a `<session-id>/` folder of subagent transcripts and tool results. This skill bundles those files, stores them in one private Claude artifact (the **vault**) with the `claude-artifacts` tools, and installs them on another device with the paths rewritten so that `claude --resume <id>` works there.

All local disk work is done by `scripts/sessionsync.py` in this skill's base directory (Python 3, standard library only). Call it as `python3 <base>/scripts/sessionsync.py <command>`. Each command prints one JSON object on stdout; read `ok` and `error` from it.

**Never read a bundle, manifest or transcript into the conversation.** Move bundle files only with `publish_files` (reads from disk) and `read_file` with `paths` (saves to disk). That keeps multi-megabyte transcripts out of context and the bytes exact.

## Vault layout

One artifact, titled "Claude Code session vault":

```
index.html                         human-readable list of sessions
sessions.json                      machine-readable index
s/<session-id>/manifest.json       metadata, original paths, checksums, part list
s/<session-id>/bundle.b64.txt      gzipped tar of the session, base64 text
s/<session-id>/bundle.b64.partNNN.txt   (instead, when over 3.5 MiB)
```

The artifact server serves no archive types, so bundles are base64 text. Each part stays under 3.5 MiB so it fits in one `read_file` call (4 MiB limit).

## Finding the vault

1. `python3 <base>/scripts/sessionsync.py config` and use `config.vault_slug` if set.
2. Otherwise `list_artifacts` with `query: "Claude Code session vault"`. If exactly one artifact of the user's own (`mine`) matches, save it: `config --set-vault <slug>`. If several match, ask which one.
3. If none exists: on push, create it (step 4 of Push publishes without `slug`). On pull, tell the user there is nothing to pull yet.

## Push

1. **Pick the sessions.** One push can carry several sessions.
   - Nothing named: the current session (the script reads `CLAUDE_CODE_SESSION_ID`); pass no `--session`.
   - IDs: pass them all, `--session <id> <id> ...`. Full IDs or the 8-character short IDs from the List table both work.
   - Names, titles or row numbers from a list you showed earlier: run `local` (see List), match them to rows, and pass those rows' IDs. If a description matches several sessions or none, ask.
   - "Let me pick", "choose" or similar: show the List table (step 3 of List), ask which ones, then push those.
   - Before pushing more than one, say which sessions you're about to push (short ID and title) in one line.
2. **Get the current index** (skip if the vault doesn't exist yet): `read_file` on the vault with `paths: ["sessions.json"]`. It is saved to disk; note the saved path from the result. The script reads each session's old parts from it, so parts the new push no longer has get removed.
3. **Pack:**
   ```
   python3 <base>/scripts/sessionsync.py pack --index <saved sessions.json> [--session <id> ...]
   ```
   - Excluded sessions: the user's folder rules stop a session that worked in a denied folder (e.g. a work repo), or, when allow globs are set, one that never worked in an allowed folder. With one session, pack fails with "session is excluded" and says why. With several, it packs the rest and lists the excluded ones in `skipped`, each with `why`; it fails only if all are excluded. Tell the user which were skipped and why, and push them only if they say to, with `--allow-denied`.
   - If it fails because the sessions are too big for one publish (over 250 files or 60 MiB), split them into smaller groups and run Push once per group.
   - Report `redactions` if not empty (counts of secrets replaced with `[REDACTED:<kind>]`). Only pass `--no-redact` if the user asks.
4. **Publish** with `publish_files`, passing the `publish_files` array from the pack output as `files` (each item already has `as` and `path`) and the pack output's `remove` array as `remove`:
   - Existing vault: `slug` and `base_version` (from `list_files` or `get_artifact`). If the artifact's read value isn't `owner`, pass `shared_live` too. On a version conflict, re-read the index and pack again.
   - New vault: no slug, `title: "Claude Code session vault"`, `icon: "archive"`. Then save the slug with `config --set-vault <slug>`.
5. **Confirm** with `list_files`: each path in the pack output's `checksums` must be listed with that `sha256`. Then tell the user, for each entry in `sessions`, the short ID, title and size (`bundle_bytes`), any `skipped` sessions and why, and that they can run `/session-pull` on the other device.

## List

1. If a vault exists (see "Finding the vault"), `read_file` with `paths: ["sessions.json"]` and note the saved path. Skip this if there is no vault.
2. Run:
   ```
   python3 <base>/scripts/sessionsync.py local [--index <saved sessions.json>] [--limit 20] [--cwd <dir> [--below]] [--all]
   ```
   Default to `--limit 20`. For "here" or "this project", pass `--cwd` with the current directory (add `--below` to include subfolders). `--all` also includes sessions with no prompts.
3. Show a compact table, newest first: title, folder (shorten the home folder to `~`), last activity (relative, e.g. "2h ago"), prompts, size, and vault status (`up to date`, `outdated` or `not pushed`, only when an index was passed). Mark the current session. When a row has `excluded`, mark it **excluded** (push refuses it). `excluded.reason` is `denied` (with the `folder` that matched, which can differ from `cwd`, and the `glob`) or `not allowed` (it never worked in a folder matching the allow globs). `cwd` is the folder to resume from (where the session started); when `last_cwd` is set, the session later moved there, so mention it briefly but keep `cwd` as the resume folder. Add the session ID in a short form (first 8 characters) so the user can refer to it. Say how many more there are when `count` is larger than `shown`.
4. If `vault_only` is not empty, list those too: sessions in the vault that are not on this machine, which `/session-pull` can install.
5. Don't read transcripts to describe sessions; the titles come from the script.

## Pull

1. **List** what's in the vault: `read_file` with `paths: ["sessions.json"]`, then `python3 <base>/scripts/sessionsync.py list --index <saved path>`. Show the user a short list (title, directory, source host, pushed time) and let them pick, unless they already named a session or there is only one.
2. **Download** with `read_file` and `paths: ["s/<id>/manifest.json", <each part, s/<id>/<name>>]`. Take part names from the index entry's `parts`. Keep each call under 4 MiB in total: when there are several parts, fetch one part per call.
3. **Locate the saved files.** The client saves each file and reports its path. Usually they land in one folder that keeps the vault's layout (`.../artifact-files/<slug>/s/<id>/`); then pass that folder as `--parts-dir`. If the names were changed, pass each part as `--part <name>=<saved path>` instead.
4. **Unpack:**
   ```
   python3 <base>/scripts/sessionsync.py unpack --manifest <saved manifest.json> --parts-dir <dir>
   ```
   It checks every checksum, then works out the local directory: the same path if it exists here, else the same path relative to the home folder.
   - `error: "need_target_cwd"` (exit 2): no matching folder. The output has `original_cwd` and `git` (remote, branch, commit). Look for a local clone of that remote if one is obvious (e.g. `git -C <candidate> config --get remote.origin.url`), otherwise ask the user where the project lives on this machine. Re-run with `--target-cwd <dir>` (add `--create-cwd` only if they want an empty folder created).
   - `error: "exists"` (exit 3): the session is already installed here. Ask before re-running with `--force`, which replaces the local copy (any local continuation of it is lost).
5. **Report** the `warnings` (different git remote, or the checkout is on another commit or had uncommitted changes when pushed, meaning the code the session talks about may not match) and give the `resume_command` in its own `bash` code block. The user runs it themselves; a session cannot resume itself.

## What doesn't move

Only the conversation moves. The project's files, uncommitted changes, `~/.claude` settings, MCP servers, and memory files stay put. If the manifest shows the source checkout was dirty, tell the user to commit and push it on the other device first.

## Privacy

Transcripts contain raw tool output: file contents, command output, sometimes credentials. Redaction catches common token formats only. The vault is private to the user, but it lives in their claude.ai organization, and **every push adds a version to the artifact's history that removing files later doesn't erase.** If the user is on a work account, mention this the first time they push. To exclude directories permanently: `config --add-deny '<glob>'`, e.g. `config --add-deny '~/Workspace/Work/*'`. A session is excluded if any folder it worked in matches, not only the one it started in. To push only sessions from certain folders instead: `config --add-allow '<glob>'`; a session must have worked in at least one matching folder. Deny globs still win over allow globs.

## Config

`~/.config/claude-session-sync/config.json` (override with `CLAUDE_SESSION_SYNC_CONFIG`):

| key | meaning |
|---|---|
| `vault_slug` | slug of the vault artifact |
| `deny_cwd_globs` | sessions that started in or worked in a matching directory are not pushed without `--allow-denied` |
| `allow_cwd_globs` | when set, only sessions that worked in at least one matching directory are pushed (deny globs still win) |
| `extra_redact_patterns` | extra regexes to redact on push (a named group `v` limits it to that part) |
