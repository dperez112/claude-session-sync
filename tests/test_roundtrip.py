"""Round-trip tests: pack a synthetic session on "device A", unpack it on
"device B" with a different home folder. Run: python3 -m unittest discover tests
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "session-sync" / "scripts" / "sessionsync.py"
sys.path.insert(0, str(SCRIPT.parent))
import sessionsync  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


def run(args, home, check=True):
    env = dict(os.environ)
    env.update(
        HOME=str(home),
        CLAUDE_CONFIG_DIR=str(home / ".claude"),
        CLAUDE_SESSION_SYNC_CONFIG=str(home / "sync.json"),
    )
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    p = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env)
    out = json.loads(p.stdout)
    if check and not out.get("ok"):
        raise AssertionError(f"{args[0]} failed: {out}\n{p.stderr}")
    return p.returncode, out


class RoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.a = self.tmp / "a" / "home"
        self.b = self.tmp / "b" / "user2"
        self.cwd_a = self.a / "code" / "proj"
        self.cwd_a.mkdir(parents=True)
        (self.b / "src" / "proj").mkdir(parents=True)
        proj = self.a / ".claude" / "projects" / sessionsync.slug_for(str(self.cwd_a))
        (proj / SID / "subagents").mkdir(parents=True)
        lines = [
            {"type": "user", "cwd": str(self.cwd_a), "sessionId": SID, "uuid": "u1",
             "timestamp": "2026-01-01T00:00:00Z",
             "message": {"role": "user", "content": f"read {self.cwd_a}/main.py"}},
            {"type": "assistant", "cwd": str(self.cwd_a), "sessionId": SID, "uuid": "u2",
             "timestamp": "2026-01-01T00:00:05Z",
             "message": {"role": "assistant", "content": [{"type": "text",
                         "text": "token sk-ant-api03-" + "x" * 40 + f" memory at {proj}/memory"}]}},
            {"type": "ai-title", "title": "Test session"},
        ]
        (proj / f"{SID}.jsonl").write_text("".join(json.dumps(l) + "\n" for l in lines))
        (proj / SID / "subagents" / "agent-1.jsonl").write_text(
            json.dumps({"cwd": str(self.cwd_a), "text": "hi"}) + "\n")
        self.big_blob = None

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pack(self, *extra):
        _, out = run(["pack", "--session", SID, "--out", str(self.tmp / "vault"), *extra], self.a)
        return out

    def test_pack_unpack_rewrites_paths_and_redacts(self):
        out = self.pack()
        self.assertEqual(out["redactions"], {"anthropic-key": 1})
        man = self.tmp / "vault" / "s" / SID
        target = self.b / "src" / "proj"
        _, res = run(["unpack", "--manifest", str(man / "manifest.json"),
                      "--parts-dir", str(man), "--target-cwd", str(target)], self.b)
        installed = Path(res["installed_to"])
        self.assertEqual(installed.parent.name, sessionsync.slug_for(str(target)))
        text = installed.read_text() + (installed.parent / SID / "subagents" / "agent-1.jsonl").read_text()
        self.assertNotIn(str(self.a), text)
        self.assertIn(f'"cwd":"{target}"', text.replace('": "', '":"'))
        self.assertIn(str(installed.parent) + "/memory", text)
        self.assertIn("[REDACTED:anthropic-key]", text)
        self.assertIn(f"claude --resume {SID}", res["resume_command"])

    def test_refuses_overwrite_and_needs_target(self):
        self.pack()
        shutil.rmtree(self.a / "code")  # device A's folder must not exist on "device B"
        man = self.tmp / "vault" / "s" / SID
        code, res = run(["unpack", "--manifest", str(man / "manifest.json"), "--parts-dir", str(man)],
                        self.b, check=False)
        self.assertEqual((code, res["error"]), (2, "need_target_cwd"))
        args = ["unpack", "--manifest", str(man / "manifest.json"), "--parts-dir", str(man),
                "--target-cwd", str(self.b / "src" / "proj")]
        run(args, self.b)
        code, res = run(args, self.b, check=False)
        self.assertEqual((code, res["error"]), (3, "exists"))
        run(args + ["--force"], self.b)

    def test_checksum_mismatch(self):
        self.pack()
        man = self.tmp / "vault" / "s" / SID
        part = man / "bundle.b64.txt"
        part.write_bytes(part.read_bytes() + b"QQ==\n")
        code, res = run(["unpack", "--manifest", str(man / "manifest.json"), "--parts-dir", str(man),
                         "--target-cwd", str(self.b / "src" / "proj")], self.b, check=False)
        self.assertFalse(res["ok"])
        self.assertIn("checksum", res["error"])

    def test_deny_glob(self):
        run(["config", "--add-deny", str(self.a / "code") + "/*"], self.a)
        code, res = run(["pack", "--session", SID, "--out", str(self.tmp / "v")], self.a, check=False)
        self.assertIn("deny glob", res["error"])
        run(["pack", "--session", SID, "--out", str(self.tmp / "v"), "--allow-denied"], self.a)
        _, res = run(["local"], self.a)
        self.assertEqual(res["sessions"][0]["excluded"]["folder"], str(self.cwd_a))

    def test_exclusion_covers_folders_visited_later(self):
        # The session starts in home (not excluded) and then works in an excluded repo.
        work = self.a / "work" / "repo"
        work.mkdir(parents=True)
        proj = self.a / ".claude" / "projects" / sessionsync.slug_for(str(self.a))
        proj.mkdir(parents=True)
        sid = "22222222-3333-4444-5555-666666666666"
        (proj / f"{sid}.jsonl").write_text("".join(json.dumps(l) + "\n" for l in [
            {"type": "user", "cwd": str(self.a), "timestamp": "2026-04-01T00:00:00Z",
             "message": {"role": "user", "content": "start at home"}},
            {"type": "user", "cwd": str(work), "timestamp": "2026-04-01T00:01:00Z",
             "message": {"role": "user", "content": "now in the work repo"}},
        ]))
        run(["config", "--add-deny", str(self.a / "work") + "/*"], self.a)

        _, res = run(["local"], self.a)
        rows = {r["session_id"]: r for r in res["sessions"]}
        self.assertEqual(rows[sid]["cwd"], str(self.a))
        self.assertEqual(rows[sid]["excluded"]["folder"], str(work))
        self.assertNotIn("excluded", rows[SID])

        code, res = run(["pack", "--session", sid, "--out", str(self.tmp / "v")], self.a, check=False)
        self.assertFalse(res["ok"])
        self.assertIn(str(work), res["error"])
        run(["pack", "--session", SID, "--out", str(self.tmp / "v")], self.a)  # other session unaffected

    def test_allow_glob_needs_one_allowed_folder_and_deny_wins(self):
        mine = self.a / "personal" / "repo"
        work = self.a / "work" / "repo"
        mine.mkdir(parents=True)
        work.mkdir(parents=True)
        proj = self.a / ".claude" / "projects" / sessionsync.slug_for(str(self.a))
        proj.mkdir(parents=True)

        def session(sid, *folders):
            (proj / f"{sid}.jsonl").write_text("".join(json.dumps(
                {"type": "user", "cwd": str(f), "timestamp": f"2026-05-01T00:0{i}:00Z",
                 "message": {"role": "user", "content": f"step {i}"}}) + "\n"
                for i, f in enumerate(folders)))
            return sid

        visited = session("33333333-0000-0000-0000-000000000001", self.a, mine)  # starts in ~
        mixed = session("33333333-0000-0000-0000-000000000002", self.a, mine, work)
        run(["config", "--add-allow", str(self.a / "personal") + "/*"], self.a)

        _, res = run(["local"], self.a)
        rows = {r["session_id"]: r for r in res["sessions"]}
        self.assertNotIn("excluded", rows[visited])
        self.assertNotIn("excluded", rows[mixed])
        self.assertEqual(rows[SID]["excluded"]["reason"], "not allowed")  # only in ~/code/proj

        code, res = run(["pack", "--session", SID, "--out", str(self.tmp / "v")], self.a, check=False)
        self.assertIn("allow globs", res["error"])
        run(["pack", "--session", visited, "--out", str(self.tmp / "v")], self.a)

        run(["config", "--add-deny", str(self.a / "work") + "/*"], self.a)
        _, res = run(["local"], self.a)
        rows = {r["session_id"]: r for r in res["sessions"]}
        self.assertEqual((rows[mixed]["excluded"]["reason"], rows[mixed]["excluded"]["folder"]),
                         ("denied", str(work)))
        self.assertNotIn("excluded", rows[visited])

    def test_index_merge(self):
        out = self.pack()
        _, out2 = run(["pack", "--session", SID, "--out", str(self.tmp / "v2"),
                       "--index", str(self.tmp / "vault" / "sessions.json")], self.a)
        idx = json.loads((self.tmp / "v2" / "sessions.json").read_text())
        self.assertEqual([s["session_id"] for s in idx["sessions"]], [SID])
        self.assertEqual(idx["sessions"][0]["title"], "Test session")


    def test_local_lists_sessions_with_vault_status(self):
        self.pack()
        index = str(self.tmp / "vault" / "sessions.json")
        proj = self.a / ".claude" / "projects" / sessionsync.slug_for(str(self.cwd_a))

        # A second session with a prompt, never pushed; and one with no prompts.
        other = "99999999-8888-7777-6666-555555555555"
        (proj / f"{other}.jsonl").write_text(json.dumps(
            {"type": "user", "cwd": str(self.cwd_a), "timestamp": "2026-02-01T00:00:00Z",
             "message": {"role": "user", "content": "newer session"}}) + "\n")
        (proj / "00000000-0000-0000-0000-000000000000.jsonl").write_text(
            json.dumps({"type": "system", "timestamp": "2026-03-01T00:00:00Z"}) + "\n")

        _, res = run(["local", "--index", index], self.a)
        self.assertEqual([s["session_id"] for s in res["sessions"]], [other, SID])
        status = {s["session_id"]: s["vault"] for s in res["sessions"]}
        self.assertEqual(status, {other: "not pushed", SID: "up to date"})
        self.assertEqual(res["sessions"][1]["user_messages"], 1)  # tool results don't count
        self.assertEqual(res["vault_only"], [])

        # New activity after the push makes the vault copy outdated.
        with open(proj / f"{SID}.jsonl", "a") as f:
            f.write(json.dumps({"type": "user", "cwd": str(self.cwd_a),
                                "timestamp": "2026-01-02T00:00:00Z",
                                "message": {"role": "user", "content": "more"}}) + "\n")
        _, res = run(["local", "--index", index, "--limit", "1"], self.a)
        self.assertEqual((res["count"], res["shown"]), (2, 1))
        _, res = run(["local", "--index", index], self.a)
        self.assertEqual({s["session_id"]: s["vault"] for s in res["sessions"]}[SID], "outdated")

        # --all includes the prompt-less session; --cwd filters by folder.
        _, res = run(["local", "--all"], self.a)
        self.assertEqual(res["count"], 3)
        _, res = run(["local", "--cwd", str(self.a)], self.a)
        self.assertEqual(res["count"], 0)
        _, res = run(["local", "--cwd", str(self.a), "--below"], self.a)
        self.assertEqual(res["count"], 2)

        # A vault session missing locally shows up in vault_only.
        (proj / f"{SID}.jsonl").unlink()
        _, res = run(["local", "--index", index], self.a)
        self.assertEqual([s["session_id"] for s in res["vault_only"]], [SID])


    def test_session_that_moved_folders_keeps_its_starting_folder(self):
        proj = self.a / ".claude" / "projects" / sessionsync.slug_for(str(self.cwd_a))
        sub = self.cwd_a / "pkg" / "deep"
        sub.mkdir(parents=True)
        # Most events happen after moving into a subfolder.
        with open(proj / f"{SID}.jsonl", "a") as f:
            for i in range(5):
                f.write(json.dumps({"type": "user", "cwd": str(sub),
                                    "timestamp": f"2026-01-01T00:01:0{i}Z",
                                    "message": {"role": "user", "content": f"step {i}"}}) + "\n")

        _, res = run(["local"], self.a)
        row = res["sessions"][0]
        self.assertEqual((row["cwd"], row["last_cwd"]), (str(self.cwd_a), str(sub)))

        self.pack()
        man = self.tmp / "vault" / "s" / SID
        self.assertEqual(json.loads((man / "manifest.json").read_text())["cwd"], str(self.cwd_a))
        target = self.b / "src" / "proj"
        _, res = run(["unpack", "--manifest", str(man / "manifest.json"),
                      "--parts-dir", str(man), "--target-cwd", str(target)], self.b)
        installed = Path(res["installed_to"])
        self.assertEqual(installed.parent.name, sessionsync.slug_for(str(target)))
        text = installed.read_text()
        self.assertIn(f'"cwd":"{target}/pkg/deep"', text)
        self.assertNotIn(str(self.a), text)


class PushSeveral(unittest.TestCase):
    """Pushing several sessions at once, by full or short ID."""

    setUp = RoundTrip.setUp
    tearDown = RoundTrip.tearDown
    pack = RoundTrip.pack

    def add_session(self, sid, folder, when="2026-06-01T00:00:00Z"):
        proj = self.a / ".claude" / "projects" / sessionsync.slug_for(str(folder))
        proj.mkdir(parents=True, exist_ok=True)
        (proj / f"{sid}.jsonl").write_text(json.dumps(
            {"type": "user", "cwd": str(folder), "timestamp": when,
             "message": {"role": "user", "content": f"session {sid[:4]}"}}) + "\n")
        return sid

    def test_short_ids_several_sessions_one_index(self):
        other = self.add_session("abcdef01-0000-0000-0000-000000000000", self.cwd_a)
        _, out = run(["pack", "--session", SID[:8], other[:8], "--out", str(self.tmp / "vault")], self.a)
        self.assertEqual({s["session_id"] for s in out["sessions"]}, {SID, other})
        idx = json.loads((self.tmp / "vault" / "sessions.json").read_text())
        self.assertEqual({s["session_id"] for s in idx["sessions"]}, {SID, other})
        published = {f["as"] for f in out["publish_files"]}
        for sid in (SID, other):
            self.assertIn(f"s/{sid}/manifest.json", published)
            self.assertIn(f"s/{sid}/bundle.b64.txt", out["checksums"])
        self.assertEqual(out["redactions"], {"anthropic-key": 1})

        # Each one unpacks on device B.
        for sid in (SID, other):
            man = self.tmp / "vault" / "s" / sid
            run(["unpack", "--manifest", str(man / "manifest.json"), "--parts-dir", str(man),
                 "--target-cwd", str(self.b / "src" / "proj")], self.b)

    def test_excluded_sessions_are_skipped_not_fatal(self):
        work = self.a / "work" / "repo"
        work.mkdir(parents=True)
        bad = self.add_session("abcdef02-0000-0000-0000-000000000000", work)
        run(["config", "--add-deny", str(self.a / "work") + "/*"], self.a)

        _, out = run(["pack", "--session", SID, bad, "--out", str(self.tmp / "v")], self.a)
        self.assertEqual([s["session_id"] for s in out["sessions"]], [SID])
        self.assertEqual([s["session_id"] for s in out["skipped"]], [bad])
        self.assertNotIn(f"s/{bad}/manifest.json", {f["as"] for f in out["publish_files"]})

        code, res = run(["pack", "--session", bad, "--out", str(self.tmp / "v")], self.a, check=False)
        self.assertIn("session is excluded", res["error"])

    def test_ambiguous_or_unknown_short_id_fails(self):
        self.add_session("abcdef03-0000-0000-0000-000000000000", self.cwd_a)
        self.add_session("abcdef04-0000-0000-0000-000000000000", self.cwd_a)
        _, res = run(["pack", "--session", "abcdef0", "--out", str(self.tmp / "v")], self.a, check=False)
        self.assertIn("several sessions", res["error"])
        _, res = run(["pack", "--session", "ffffffff", "--out", str(self.tmp / "v")], self.a, check=False)
        self.assertIn("not found", res["error"])
        _, res = run(["pack", "--session", "../x", "--out", str(self.tmp / "v")], self.a, check=False)
        self.assertIn("not a session ID", res["error"])

    def test_stale_parts_come_from_the_index(self):
        self.pack()
        idx_path = self.tmp / "vault" / "sessions.json"
        idx = json.loads(idx_path.read_text())
        idx["sessions"][0]["parts"] = ["bundle.b64.part001.txt", "bundle.b64.part002.txt"]
        idx_path.write_text(json.dumps(idx))
        _, out = run(["pack", "--session", SID, "--index", str(idx_path),
                      "--out", str(self.tmp / "v2")], self.a)
        self.assertEqual(out["remove"], [f"s/{SID}/bundle.b64.part001.txt",
                                         f"s/{SID}/bundle.b64.part002.txt"])


class Units(unittest.TestCase):
    def test_path_rewriter_boundaries(self):
        f = sessionsync.make_path_rewriter([("/Users/dan", "/home/d")])
        self.assertEqual(f("/Users/dan/x /Users/danny /Users/dan-x /Users/dan"),
                         "/home/d/x /Users/danny /Users/dan-x /home/d")

    def test_redactor_keeps_prefix(self):
        r = sessionsync.Redactor([])
        self.assertEqual(r('password="hunter2hunter2"'), 'password="[REDACTED:assigned-secret]"')
        self.assertEqual(r("plain text"), "plain text")

    def test_slug(self):
        self.assertEqual(sessionsync.slug_for("/Users/d/repo/.claude/wt"), "-Users-d-repo--claude-wt")


if __name__ == "__main__":
    unittest.main()
