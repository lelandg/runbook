import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

import rblib

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
DEMO = ROOT / "tests" / "fixtures" / "demo.json"


class PageTests(unittest.TestCase):
    def test_page_has_no_innerhtml(self):
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
            self.assertNotIn(bad, PAGE)

    def test_page_has_token_placeholder(self):
        self.assertIn('const TOKEN = "{{TOKEN}}"', PAGE)

    def test_page_no_external_assets(self):
        self.assertIsNone(re.search(r"""(?:src|href)\s*=\s*["']?\s*https?://""", PAGE, re.I))

    def test_page_has_dark_theme(self):
        self.assertIn("prefers-color-scheme: dark", PAGE)

    def test_page_guards_unsaved_text_on_unload(self):
        self.assertIn('"beforeunload"', PAGE)
        self.assertIn('"pagehide"', PAGE)
        self.assertIn("keepalive: true", PAGE)

    def test_idempotent_clicks_retry_on_stale(self):
        # Tick, Problem, Back to open and a radio choice resend once after a 409.
        calls = re.findall(r"patchItem\(item\.id, \{ (?:state|chosen): [^}]*\}(, true)?\)", PAGE)
        self.assertGreaterEqual(len(calls), 4)
        self.assertTrue(all(calls), "a state/chosen patch does not retry on stale")
        dismiss = re.search(r'"/dismiss", \{\}(, true)?\)', PAGE)
        self.assertTrue(dismiss and dismiss.group(1), "Dismiss does not retry on stale")
        # Submit is not idempotent, so it never retries.
        self.assertIsNone(re.search(r'"/api/submit", \{[^)]*\}, true\)', PAGE))

    def test_submit_and_ticks_wait_for_every_edit_to_save(self):
        self.assertIn("if (!(await flushAll()))", PAGE)
        # afterFlush is the one caller; every click goes through it.
        self.assertEqual(PAGE.count("flushAll().then("), 1)
        self.assertGreaterEqual(PAGE.count("afterFlush(() =>"), 5)
        # Reopening (Back to open, un-ticking) is a recovery action and is never gated.
        self.assertIn('afterFlush(() => patchItem(item.id, { state: "open" }, true), true)', PAGE)
        self.assertIn('{ state: want }, true), want === "open")', PAGE)

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_failed_autosave_is_retried_before_submit(self):
        start = PAGE.index("// ---------------------------------------------------------------- autosave")
        end = PAGE.index("// ---------------------------------------------------------------- rendering")
        harness = (
            "const drafts = new Map(), timers = new Map(), senders = new Map();\n"
            "let S = { items: [{ id: 'k' }] };\n"
            "let queue = Promise.resolve(); const toasts = [];\n"
            "function toast(m) { toasts.push(m); } function updateHeader() {}\n"
            + PAGE[start:end] +
            "\n(async () => {\n"
            "  const tick = () => new Promise((r) => setTimeout(r, 20));\n"
            "  let ok = false; const sent = [];\n"
            "  const a = autosaveField('k:output', '', async (t) => { sent.push(t); return ok ? {} : null; });\n"
            "  a.onInput('hello'); a.onBlur(); await tick();\n"
            "  const failedTimerGone = !timers.has('k:output') && drafts.has('k:output');\n"
            "  const r1 = await flushAll();\n"
            "  let ran = false; await afterFlush(() => { ran = true; });\n"
            "  let reopened = false; await afterFlush(() => { reopened = true; }, true);\n"
            "  ok = true;\n"
            "  const r2 = await flushAll();\n"
            "  let ran2 = false; await afterFlush(() => { ran2 = true; });\n"
            "  drafts.set('new_note', 'typed but not sent');  // sent by hand: no sender\n"
            "  const r3 = await flushAll();\n"
            "  drafts.delete('new_note');\n"
            "  S = { items: [] };  // the item behind 'k:output' left the list\n"
            "  ok = false; a.onInput('orphaned'); a.onBlur(); await tick();\n"
            "  const r4 = await flushAll();\n"
            "  const keptOrphan = drafts.get('k:output') === 'orphaned';\n"
            "  drafts.delete('k:output');\n"
            "  S = { items: [{ id: 'k' }] };\n"
            "  const b = autosaveField('k:other', '', async () => { throw new Error('bad reply'); });\n"
            "  b.onInput('y'); b.onBlur(); await tick();\n"
            "  const r5 = await flushAll();  // a throwing save is a failed save, not a crash\n"
            "  const keptThrown = drafts.get('k:other') === 'y';\n"
            "  drafts.delete('k:other');\n"
            "  console.log(JSON.stringify({ failedTimerGone, r1, ran, reopened, r2, ran2, r3, r4, keptOrphan, r5, keptThrown, sent, left: drafts.size, toasts: toasts.length }));\n"
            "})();\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertTrue(got["failedTimerGone"])
        self.assertFalse(got["r1"])       # still failing: not saved, so not submitted
        self.assertFalse(got["ran"])
        self.assertTrue(got["reopened"])  # reopening is how a locked item's draft becomes savable
        self.assertTrue(got["r2"])        # the failed draft is resent once the service answers
        self.assertTrue(got["ran2"])
        self.assertEqual(got["left"], 0)
        self.assertTrue(got["r3"])        # an unsent note to Claude never blocks Submit
        self.assertTrue(got["r4"])        # nor does a draft whose item left the list...
        self.assertTrue(got["keptOrphan"])  # ...and its text is kept, not dropped
        self.assertFalse(got["r5"])       # a save that throws counts as unsaved...
        self.assertTrue(got["keptThrown"])  # ...and keeps its draft
        self.assertGreaterEqual(len(got["sent"]), 5)  # initial save + 4 retries

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_idle_poll_redraws_only_on_a_visible_change(self):
        # 2026-11-17: the page jumped while the user read it. An unchanged poll
        # (or one that only moved header fields) must not redraw.
        start = PAGE.index("function textFocused()")
        end = PAGE.index("function updateHeader()")
        harness = (
            "let S = null, draws = 0, active = null;\n"
            "const document = { get activeElement() { return active; } };\n"
            "function localDate() { return '2026-11-17'; }\n"
            + PAGE[start:end] +
            "\nfunction renderAll() { draws++; renderedSig = viewSig(); }\n"
            "S = { version: 1, items: [{ id: 'a' }], last_run: { at: 'x' } }; renderAll();\n"
            "S = { version: 2, items: [{ id: 'a' }], last_run: { at: 'y' }, runs_today: { count: 3 } };\n"
            "renderIfIdle(); const afterHeaderOnly = draws;\n"
            "S = { version: 3, items: [{ id: 'a' }, { id: 'b' }], last_run: { at: 'y' } };\n"
            "active = { tagName: 'TEXTAREA' }; renderIfIdle(); const whileTyping = draws;\n"
            "active = null; renderIfIdle(); const afterChange = draws;\n"
            "console.log(JSON.stringify({ afterHeaderOnly, whileTyping, afterChange }));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(got, {"afterHeaderOnly": 1, "whileTyping": 1, "afterChange": 2})

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_urls_become_links(self):
        # 2026-11-18: a URL in runbook text must be clickable.
        start = PAGE.index("const URL_RE")
        end = PAGE.index("function localDate()")
        harness = (
            "class N { constructor(t, tag) { this.t = t; this.tagName = tag; this.kids = []; this.attrs = {}; }\n"
            "  append(...k) { for (const x of k) x.t === 'frag' ? this.kids.push(...x.kids) : this.kids.push(x); }\n"
            "  replaceChildren(...k) { this.kids = []; this.append(...k); }\n"
            "  set textContent(v) { this.kids = [new N('text')]; this.kids[0].v = String(v); }\n"
            "  setAttribute(k, v) { this.attrs[k] = v; } addEventListener() {} }\n"
            "const document = { createElement: (t) => new N('el', t.toUpperCase()),\n"
            "  createTextNode: (v) => Object.assign(new N('text'), { v, nodeType: 3 }),\n"
            "  createDocumentFragment: () => new N('frag') };\n"
            + PAGE[start:end] +
            "\nconst show = (e) => e.kids.map((k) => k.t === 'text' ? k.v : '<' + k.tagName + ' ' + k.href + ' ' + k.rel + '>').join('|');\n"
            "const p = el('div', { text: 'Open https://example.com/a?b=1. Then (see https://x.io/y).' });\n"
            "const b = el('button', { text: 'https://example.com' });\n"
            "const k = el('li', null, 'go http://h/p, now');\n"
            "const j = el('div', { text: 'javascript:alert(1) and ftp://x' });\n"
            "console.log(JSON.stringify({ p: show(p), b: show(b), k: show(k), j: show(j) }));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        rel = "noopener noreferrer"
        self.assertEqual(got["p"], f"Open |<A https://example.com/a?b=1 {rel}>|. Then (see |<A https://x.io/y {rel}>|).")
        self.assertEqual(got["b"], "https://example.com")  # never a link inside a button
        self.assertEqual(got["k"], f"go |<A http://h/p {rel}>|, now")
        self.assertEqual(got["j"], "javascript:alert(1) and ftp://x")  # only http(s)

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_submit_sends_a_typed_note_first(self):
        # 2026-11-20: notes typed in "new note…" then Submit were never sent.
        start = PAGE.index("async function sendPendingNote()")
        end = PAGE.index("function finishSubmitIfDone()")
        harness = (
            "const drafts = new Map(), calls = [], toasts = []; let fail = false;\n"
            "const st = { textContent: '' }, btn = { disabled: false };\n"
            "const $ = (id) => id === 'submit' ? btn : st;\n"
            "let S = { last_run: null }, submitting = null;\n"
            "function toast(m) { toasts.push(m); } function schedulePoll() {} function unsaved() { return []; }\n"
            "async function flushAll() { calls.push('flush'); return true; }\n"
            "async function write(m, p, b, retry) { calls.push(p + (retry ? ' retry' : ''));\n"
            "  return fail && p.includes('notes') ? null : {}; }\n"
            + PAGE[start:end] +
            "\n(async () => {\n"
            "  drafts.set('new_note', '  please read this  '); await submit();\n"
            "  const sent = calls.slice(); const cleared = !drafts.has('new_note');\n"
            "  calls.length = 0; drafts.set('new_note', 'x'); fail = true; await submit();\n"
            "  const failed = calls.slice(); const kept = drafts.get('new_note') === 'x';\n"
            "  calls.length = 0; fail = false; drafts.set('new_note', '   '); await submit();\n"
            "  console.log(JSON.stringify({ sent, cleared, failed, kept, blank: calls, toasts: toasts.length }));\n"
            "})();\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(got["sent"], ["/api/notes_claude retry", "flush", "/api/submit"])
        self.assertTrue(got["cleared"])
        self.assertEqual(got["failed"], ["/api/notes_claude retry"])  # a lost note stops Submit
        self.assertTrue(got["kept"])
        self.assertEqual(got["blank"], ["flush", "/api/submit"])  # nothing typed, nothing sent
        self.assertEqual(got["toasts"], 2)  # "Note sent" receipt, then the failure

    def test_stale_tab_reloads_itself(self):
        self.assertIn('const BUILD = "{{BUILD}}"', PAGE)
        self.assertIn('"X-Runbook-Page": BUILD', PAGE)
        body = PAGE[PAGE.index("function checkBuild(res)"):PAGE.index("function rawFetch(")]
        self.assertIn("location.reload()", body)
        self.assertIn("!drafts.size", body)  # never reloads over unsaved text
        self.assertNotIn('  banner("");', PAGE)  # a success must not clear the out-of-date banner

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_submit_reports_what_is_missing_per_item(self):
        # 2026-11-20: "When I submit something, it needs to tell me what's missing."
        start = PAGE.index("function snapshotItems()")
        end = PAGE.index("function showReport(")
        harness = (
            "let S = { items: [\n"
            " { id: 'a', state: 'done', agent_note: '', title: 'A' },\n"
            " { id: 'b', state: 'done', agent_note: 'old', title: 'B' },\n"
            " { id: 'c', state: 'open', agent_note: 'same', title: 'C' },\n"
            " { id: 'd', state: 'problem', agent_note: '', title: 'D' },\n"
            " { id: 'e', state: 'done', agent_note: '', title: 'E' } ] };\n"
            + PAGE[start:end] +
            "\nconst before = snapshotItems();\n"
            "S = { items: [\n"
            " { id: 'b', state: 'open', agent_note: 'Missing: the df output.', title: 'B' },\n"
            " { id: 'c', state: 'open', agent_note: 'same', title: 'C' },\n"
            " { id: 'd', state: 'open', agent_note: '', title: 'D' },\n"
            " { id: 'e', state: 'done', agent_note: '', title: 'E' },\n"
            " { id: 'f', state: 'open', agent_note: '', title: 'F' } ] };\n"
            "console.log(JSON.stringify(submitReport(before)));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = {l["id"]: (l["ok"], l["text"]) for l in json.loads(r.stdout.strip().splitlines()[-1])}
        self.assertEqual(got["a"], (True, "verified and closed"))
        self.assertEqual(got["b"], (False, "Missing: the df output."))
        self.assertNotIn("c", got)  # untouched open item: nothing to say
        self.assertEqual(got["d"], (False, "sent back with no reason given"))
        self.assertEqual(got["e"], (False, "not checked yet (still done)"))
        self.assertEqual(got["f"], (False, "new item: F"))

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_pasting_a_copied_file_gives_its_name(self):
        start = PAGE.index("function pastedFileNames(cd)")
        end = PAGE.index("function pasteInto(")  # the function after pastedFileNames
        harness = (
            PAGE[start:end] +
            "\nconst cd = (files, text) => ({ files, getData: () => text });\n"
            "console.log(JSON.stringify([\n"
            " pastedFileNames(cd([{ name: 'Stripe product catalog.png' }, { name: 'b.png' }], '')),\n"
            " pastedFileNames(cd([{ name: 'a.png' }], 'real text')),\n"
            " pastedFileNames(cd([], '')), pastedFileNames(null) ]));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]),
                         ["Stripe product catalog.png\nb.png", "", "", ""])

    def test_paste_writes_to_the_box_that_is_on_the_page_now(self):
        # CodeRabbit on PR #2: a redraw during the clipboard read left a detached box.
        body = PAGE[PAGE.index("function pasteInto("):PAGE.index("function itemEl(")]
        self.assertLess(body.index("await navigator.clipboard.readText()"), body.index("const box = live();"))
        self.assertIn('document.querySelectorAll("[data-fk]")', body)

    def test_copy_chips_are_full_size_targets_and_children_keep_their_repo(self):
        css = PAGE[PAGE.index("button.chip {"):PAGE.index("textarea, input[type=text]")]
        self.assertIn("min-height: 2.75rem", css)
        self.assertIn("itemEl(k, null, item.repo)", PAGE)
        self.assertIn('item.repo !== parentRepo ? " · " + item.repo', PAGE)

    def test_answered_decision_or_handed_off_item_does_not_block(self):
        # rb-0056 showed "waits for rb-0035" long after rb-0035 was answered.
        self.assertIn('if (!i || i.state === "done" || i.waiting_on) return false;', PAGE)
        self.assertIn('return !(i.kind === "decision" && (i.chosen || i.other));', PAGE)
        self.assertIn("filter((a) => stillBlocks(byId.get(a)))", PAGE)
        self.assertIn('"with Claude: nothing for you to do"', PAGE)
        # Handed-off items leave the to-do list, its counts and its controls.
        self.assertIn('const open = tops.filter((i) => !i.waiting_on && !isLater(i));', PAGE)
        self.assertIn('const mine = visibleItems().filter((i) => !i.waiting_on);', PAGE)
        self.assertIn('|| Boolean(item.waiting_on);', PAGE)

    def test_items_run_top_to_bottom_blockers_first(self):
        # 2026-11-23: work the list top to bottom.
        self.assertIn("function precedence(items, kids)", PAGE)
        self.assertIn('[i.priority === "urgent" ? 0 : 1, i.due || "9999-99-99", i.kind === "decision" ? 0 : 1, n]', PAGE)
        self.assertIn("[...x.deps].every((d) => done.has(d))", PAGE)
        self.assertIn("holder.get(a) || (ids.has(a) ? a : null)", PAGE)  # nested blockers count
        self.assertIn("precedence(items, kids)", PAGE)
        self.assertIn('"TO DO, top to bottom"', PAGE)

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_only_open_blockers_hold_an_item_back(self):
        blocks = PAGE[PAGE.index("function stillBlocks(i)"):PAGE.index("function gatedBy(item)")]
        order = PAGE[PAGE.index("function precedence(items, kids)"):PAGE.index("function orderedList(")]
        harness = (
            blocks + order +
            "\nconst ids = (l, kids) => precedence(l, kids).map((i) => i.id);\n"
            "const answered = ids([{ id: 'n' }, { id: 'd', kind: 'decision', chosen: 'A' },\n"
            "  { id: 'u', priority: 'urgent', after: ['d'] }], new Map());\n"
            "const open = ids([{ id: 'n' }, { id: 'd', kind: 'decision' },\n"
            "  { id: 'u', priority: 'urgent', after: ['d'] }], new Map());\n"
            "const kid = { id: 'k', kind: 'decision' }, kidDone = { id: 'k', kind: 'decision', other: 'x' };\n"
            "const nested = ids([{ id: 'u', priority: 'urgent', after: ['k'] }, { id: 'h' }], new Map([['h', [kid]]]));\n"
            "const nestedDone = ids([{ id: 'u', priority: 'urgent', after: ['k'] }, { id: 'h' }], new Map([['h', [kidDone]]]));\n"
            "console.log(JSON.stringify({ answered, open, nested, nestedDone }));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        # An answered decision no longer holds the urgent item below the normal ones.
        self.assertEqual(got["answered"], ["u", "d", "n"])
        self.assertEqual(got["open"], ["d", "u", "n"])
        # A decision drawn inside another card blocks through that card until answered.
        self.assertEqual(got["nested"], ["h", "u"])
        self.assertEqual(got["nestedDone"], ["u", "h"])

    def test_done_box_sits_with_the_output_box(self):
        out = PAGE[PAGE.index('const out = textInput(item, "output"'):PAGE.index('body.append(out);')]
        self.assertIn('id: "cb-" + item.id', out)
        self.assertEqual(PAGE.count('type: "checkbox"'), 1)

    def test_problem_takes_the_captured_output(self):
        fn = PAGE[PAGE.index("async function problemWithOutput"):PAGE.index("function itemEl(")]
        self.assertIn("navigator.clipboard.readText()", fn)
        self.assertIn("live.isConnected && !live.disabled", fn)  # never a detached box
        self.assertIn('patchItem(item.id, { state: "problem" }, true)', fn)
        self.assertIn("onclick: () => problemWithOutput(item, out)", PAGE)

    def test_url_and_code_steps_are_not_commands(self):
        self.assertIn("if (u) return linkStep(o, u[1]);", PAGE)
        self.assertIn("if (f) return fileStep(o, (f[1] || f[2]).trim());", PAGE)
        self.assertIn('rel: "noopener noreferrer"', PAGE)
        self.assertIn('"/api/open-in-ide"', PAGE)

    def test_url_and_code_step_patterns(self):
        import re
        def js_re(name):
            src = PAGE[PAGE.index("const " + name + " = /") + len("const " + name + " = /"):]
            body, flags = src.split(";\n", 1)[0].rsplit("/", 1)
            return re.compile(body, re.I if "i" in flags else 0)  # JS "\/" is valid Python too
        url, code = js_re("URL_STEP"), js_re("CODE_STEP")
        self.assertEqual(url.match("Start-Process https://x.example/a?b=1").group(1), "https://x.example/a?b=1")
        self.assertEqual(url.match("https://x.example").group(1), "https://x.example")
        self.assertIsNone(url.match("curl https://x.example"))
        self.assertIsNone(url.match("https://x.example && rm -rf x"))
        p = r"C:\Code\Web\example-app\Notes\Privacy Readiness.md"
        self.assertEqual(code.match("code " + p).group(2), p)
        self.assertEqual(code.match('code "' + p + '"').group(1), p)
        self.assertIsNone(code.match("code --diff a b"))
        # Codex review: trailing flags or shell operators keep the original command box.
        self.assertIsNone(code.match(r"code D:\Repo\a.md --wait"))
        self.assertIsNone(code.match(r"code D:\Repo\a.md; Write-Output done"))
        self.assertIsNone(code.match(r'code "D:\Repo\a.md" --wait'))
        self.assertEqual(code.match(r"code D:\Repo\my-notes\a-b.md").group(2), r"D:\Repo\my-notes\a-b.md")
        # macOS and Linux paths, and every JetBrains launcher the server knows.
        self.assertEqual(code.match("code /home/alex/code/app/a.md").group(2), "/home/alex/code/app/a.md")
        self.assertEqual(code.match('idea "~/code/my app/a.md"').group(1), "~/code/my app/a.md")
        self.assertEqual(code.match("rider /Users/alex/x.sln").group(2), "/Users/alex/x.sln")
        self.assertIsNone(code.match("code ./relative.md"))
        self.assertIsNone(code.match("code /a.md && rm -rf /"))

    def test_excluded_repos_are_hidden(self):
        self.assertIn("familyOf(visibleItems(), isLater)", PAGE)
        # Same normalisation as rblib.is_excluded: a padded " OnHoldRepo " is hidden too.
        self.assertIn('!excluded.has(String(i.repo || "").trim().toLowerCase())', PAGE)

    def test_decision_says_it_has_no_done_box(self):
        # The user asked why the first card had no Done: a decision is answered, not ticked.
        self.assertIn("Choose one, then press Submit. A decision has no Done box.", PAGE)

    def test_output_box_is_always_shown(self):
        self.assertNotIn('detailsEl(item.id + ":out"', PAGE)
        self.assertIn('"Paste (replace)"', PAGE)

    def test_every_command_box_has_a_copy_button(self):
        # 2026-11-22: "Every command I need to run should be in a box with a copy button."
        # The only <pre>s: cmdBox, and fileStep's path (which has Copy path).
        self.assertEqual(PAGE.count('el("pre"'), 2)
        fs = PAGE[PAGE.index("function fileStep(o, path)"):PAGE.index("function cmdBox(o)")]
        self.assertIn('text: "Copy path"', fs)
        box = PAGE[PAGE.index("function cmdBox(o)"):PAGE.index("function stepsEl(")]
        self.assertIn('text: "Copy"', box)
        self.assertNotIn("copy it by hand", PAGE)  # never "select it and copy it by hand"
        for use in ('stepsEl(item, locked, "steps"', 'stepsEl(item, locked, "agent_steps"',
                    'stepsEl(item, false, "rollback_steps"', "const undo = undoEl(item);"):
            self.assertIn(use, PAGE)
        self.assertNotIn('title: "Undo"', PAGE)  # `rollback` prose is never a command box

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_undo_prose_is_text_and_undo_steps_are_command_boxes(self):
        # `rollback` is free text, mostly prose ("Restore the old value and restart"), and was
        # drawn in a copy box. Now it is text (backticked parts are Copy chips) and the commands
        # that undo an item are `rollback_steps`, each in its own box with a Copy button.
        harness = (
            "class N { constructor(t, tag) { this.t = t; this.tagName = tag; this.kids = []; this.attrs = {}; }\n"
            "  append(...k) { for (const x of k) x.t === 'frag' ? this.kids.push(...x.kids) : this.kids.push(x); }\n"
            "  replaceChildren(...k) { this.kids = []; this.append(...k); }\n"
            "  set textContent(v) { this.kids = [new N('text')]; this.kids[0].v = String(v); }\n"
            "  setAttribute(k, v) { this.attrs[k] = v; } addEventListener() {} }\n"
            "const document = { createElement: (t) => Object.assign(new N('el', t.toUpperCase()), { nodeType: 1 }),\n"
            "  createTextNode: (v) => Object.assign(new N('text'), { v, nodeType: 3 }),\n"
            "  createDocumentFragment: () => new N('frag') };\n"
            "const openKeys = new Set();\n"
            + PAGE[PAGE.index("const URL_RE"):PAGE.index("function localDate()")]
            + PAGE[PAGE.index("function shellLabel(sh)"):PAGE.index("function textInput(")] +
            "\nconst text = (e) => e.t === 'text' ? e.v : e.kids.map(text).join('');\n"
            "const all = (e, tag) => (e.tagName === tag ? [e] : []).concat(...e.kids.map((k) => all(k, tag)));\n"
            "const view = (it) => {\n"
            "  const d = undoEl(Object.assign({ id: 'rb-0001', title: 'T' }, it));\n"
            "  if (!d) return null;\n"
            "  const copies = all(d, 'BUTTON').filter((x) => text(x) === 'Copy');\n"
            "  return { tag: d.tagName, summary: all(d, 'SUMMARY').map(text), pre: all(d, 'PRE').map(text),\n"
            # el() sets `disabled: true` with setAttribute, so the fake DOM keeps it in attrs
            # (council, neon: `x.disabled` was always undefined, and the check could not fail).
            "    copy: copies.length, buttons: all(d, 'BUTTON').length,\n"
            "    disabled: all(d, 'BUTTON').filter((x) => 'disabled' in x.attrs).length,\n"
            "    chips: all(d, 'BUTTON').filter((x) => x.className === 'chip').map(text),\n"
            "    nums: all(d, 'SPAN').filter((s) => s.className === 'num').map(text),\n"
            "    paras: all(d, 'P').map(text) };\n"
            "};\n"
            "const step = { shell: 'powershell', cmd: 'winget uninstall --id Example.Tool --exact', expect: '', prompts: '' };\n"
            "console.log(JSON.stringify({\n"
            " prose: view({ rollback: 'Restore the old value and restart the service' }),\n"
            " chip: view({ rollback: 'None needed; run `sc.exe stop ExampleSvc` only if it misbehaves' }),\n"
            " steps: view({ rollback_steps: [step] }),\n"
            " both: view({ rollback: 'Put 192.0.2.10 back in the allow list', rollback_steps: [step] }),\n"
            " locked: view({ state: 'done', rollback_steps: [step] }),\n"
            " none: view({ rollback: '', rollback_steps: [] }),\n"
            " old: view({}),\n"
            # CodeRabbit (PR #5): an inbox from before this check kept any `rollback_steps`, so a
            # state file may hold a string or null entries. One bad item must not stop the page.
            " str: view({ rollback: 'Put it back', rollback_steps: 'wsl|echo undo|' }),\n"
            " strOnly: view({ rollback_steps: 'wsl|echo undo|' }),\n"
            " holes: view({ rollback_steps: [null, 'echo', step] }),\n"
            "}));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        prose = "Restore the old value and restart the service"
        self.assertEqual(got["prose"]["tag"], "DETAILS")
        self.assertEqual(got["prose"]["summary"], ["To undo it"])
        self.assertEqual((got["prose"]["pre"], got["prose"]["copy"]), ([], 0))  # prose: no copy box
        self.assertEqual(got["prose"]["paras"], [prose])
        self.assertEqual((got["chip"]["pre"], got["chip"]["copy"]), ([], 0))
        self.assertEqual(got["chip"]["chips"], ["sc.exe stop ExampleSvc"])  # a backticked command copies
        cmd = "winget uninstall --id Example.Tool --exact"
        self.assertEqual((got["steps"]["pre"], got["steps"]["copy"]), ([cmd], 1))
        self.assertEqual(got["steps"]["nums"], ["Undo 1"])
        self.assertEqual(got["both"]["paras"][0], "Put 192.0.2.10 back in the allow list")  # prose first
        self.assertEqual(got["both"]["pre"], [cmd])
        # An undo is wanted most once the item is done: Copy and Copy + capture stay usable.
        self.assertEqual((got["locked"]["buttons"], got["locked"]["disabled"]), (2, 0))
        self.assertIsNone(got["none"])
        self.assertIsNone(got["old"])  # an item from before rollback_steps
        self.assertEqual((got["str"]["paras"], got["str"]["pre"]), (["Put it back"], []))
        self.assertIsNone(got["strOnly"])
        self.assertEqual((got["holes"]["pre"], got["holes"]["nums"]), ([cmd], ["Undo 1"]))

    def test_text_is_readable_in_both_themes(self):
        # 2026-11-22: gray text on dark gray was hard to read. Body and secondary
        # text reach WCAG AAA (7:1) on every surface; coloured text reaches AA (4.5:1).
        def lum(h):
            c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
            return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

        def ratio(a, b):
            hi, lo = sorted((lum(a), lum(b)), reverse=True)
            return (hi + 0.05) / (lo + 0.05)

        css = PAGE[PAGE.index("<style>"):PAGE.index("</style>")]
        light, dark = css.split("@media (prefers-color-scheme: dark)")[:2]
        dark = dark[:dark.index("}\n}")]
        for name, block in (("light", light[:light.index("}")]), ("dark", dark)):
            v = dict(re.findall(r"--([a-z-]+):\s*(#[0-9a-fA-F]{6})", block))
            for fg in ("text", "muted"):
                for bg in ("bg", "panel", "sub", "code-bg"):
                    self.assertGreaterEqual(ratio(v[fg], v[bg]), 7, f"{name}: {fg} on {bg}")
            for fg in ("accent", "ok", "warn", "danger"):
                for bg in ("panel", "sub"):
                    self.assertGreaterEqual(ratio(v[fg], v[bg]), 4.5, f"{name}: {fg} on {bg}")
            self.assertGreaterEqual(ratio(v["accent-text"], v["accent"]), 7, f"{name}: button text")
            self.assertGreaterEqual(ratio(v["danger"], v["danger-bg"]), 4.5, f"{name}: danger")
            self.assertGreaterEqual(ratio(v["warn"], v["warn-bg"]), 4.5, f"{name}: warn")
            self.assertGreaterEqual(ratio(v["line"], v["panel"]), 3, f"{name}: borders")
        self.assertNotIn("nowrap", css)  # a long badge wraps instead of widening the page
        self.assertNotIn("opacity: .6", css)  # dimming a whole card halves its contrast

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_decision_is_drawn_inside_the_item_it_goes_with(self):
        start = PAGE.index("function familyOf(items, isLater)")
        end = PAGE.index("// Within a repo:")
        harness = (
            PAGE[start:end] +
            "\nconst f = familyOf([\n"
            " { id: 'a' }, { id: 'b', with: 'a' }, { id: 'c', with: 'gone' }, { id: 'd', with: 'd' },\n"
            " { id: 'e', with: 'f' }, { id: 'f', with: 'e' }, { id: 'g', with: 'b' } ]);\n"
            "const g = familyOf([{ id: 'p', later: 1 }, { id: 'q', with: 'p' }, { id: 'r', with: 'p', later: 1 }],\n"
            "  (i) => !!i.later);\n"
            "const h = familyOf([{ id: 'p' }, { id: 'q', with: 'p', waiting_on: 'agent' },\n"
            "  { id: 's', waiting_on: 'agent' }, { id: 't', with: 's' }, { id: 'u', with: 's', waiting_on: 'agent' }]);\n"
            "console.log(JSON.stringify({ tops: f.tops.map((i) => i.id),\n"
            "  kids: Array.from(f.kids, ([k, v]) => [k, v.map((i) => i.id)]),\n"
            "  due: g.tops.map((i) => i.id), later: Array.from(g.kids, ([k, v]) => [k, v.map((i) => i.id)]),\n"
            "  own: h.tops.map((i) => i.id), handed: Array.from(h.kids, ([k, v]) => [k, v.map((i) => i.id)]) }));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        # b sits inside a. A missing parent, a self-link, a loop and a second level
        # all stay visible as cards of their own: nothing can vanish from the page.
        self.assertEqual(got["tops"], ["a", "c", "d", "e", "f", "g"])
        self.assertEqual(got["kids"], [["a", ["b"]]])
        # q is due now but its parent is filed under LATER: q keeps its own card.
        self.assertEqual(got["due"], ["p", "q"])
        self.assertEqual(got["later"], [["p", ["r"]]])
        # A child whose owner differs from its parent's keeps its own card, so it is
        # drawn in its own section: q (with Claude) leaves p's to-do card, and t
        # (still the user's) is not hidden inside s under WITH CLAUDE.
        self.assertEqual(got["own"], ["p", "q", "s", "t"])
        self.assertEqual(got["handed"], [["s", ["u"]]])

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_capture_wraps_only_local_shells(self):
        start = PAGE.index("function captureCmd(shell, cmd)")
        end = PAGE.index("function detailsEl(")
        harness = (
            PAGE[start:end] +
            "\nconsole.log(JSON.stringify([captureCmd('powershell', 'git status'),\n"
            " captureCmd('powershell', 'a\\nb'), captureCmd('wsl', 'ls'),\n"
            " captureCmd('bash-remote:devbox', 'ls'), captureCmd('bash', 'ls')]));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        ps, multi, wsl, remote, bare = json.loads(r.stdout.strip().splitlines()[-1])
        # Cleared first, so a silent command never re-copies the one before it.
        self.assertTrue(ps.startswith("$rbOut = $null; . { git status } *>&1 | Tee-Object"))
        self.assertTrue(ps.endswith("else { Set-Clipboard '(no output)' }"))
        self.assertIn("if ($null -ne $rbOut -and @($rbOut).Count)", ps)  # CodeRabbit: False and 0 are output, not absence
        self.assertTrue(multi.startswith("$rbOut = $null; . {\na\nb\n} *>&1"))
        # Not `{ ...; } | tee`: a pipeline is a subshell, and `export`/`cd` would be lost.
        self.assertEqual(wsl, "{\nls\n} > >(tee /dev/tty | iconv -f UTF-8 -t UTF-16LE | clip.exe) 2>&1; "
                              "wait $! 2>/dev/null")
        self.assertEqual((remote, bare), ("", ""))  # no clipboard there: plain Copy only
        box = PAGE[PAGE.index("function cmdBox(o)"):PAGE.index("function stepsEl(")]
        self.assertIn('o.prompts ? "" : captureCmd', box)  # never for a command that asks questions

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_hand_steps_are_never_in_a_copy_box(self):
        # rb-0108: a browser step put its URL and its instructions in one copy box. The link
        # holds only the URL; everything else is plain text under it. Old items' cmd shapes
        # are the ones old items used: URL then "(instructions)", no URL at all, a URL mid-sentence.
        harness = (
            "class N { constructor(t, tag) { this.t = t; this.tagName = tag; this.kids = []; this.attrs = {}; }\n"
            "  append(...k) { for (const x of k) x.t === 'frag' ? this.kids.push(...x.kids) : this.kids.push(x); }\n"
            "  replaceChildren(...k) { this.kids = []; this.append(...k); }\n"
            "  set textContent(v) { this.kids = [new N('text')]; this.kids[0].v = String(v); }\n"
            "  setAttribute(k, v) { this.attrs[k] = v; } addEventListener() {} }\n"
            "const document = { createElement: (t) => Object.assign(new N('el', t.toUpperCase()), { nodeType: 1 }),\n"
            "  createTextNode: (v) => Object.assign(new N('text'), { v, nodeType: 3 }),\n"
            "  createDocumentFragment: () => new N('frag') };\n"
            + PAGE[PAGE.index("const URL_RE"):PAGE.index("function localDate()")]
            + PAGE[PAGE.index("function shellLabel(sh)"):PAGE.index("function stepsEl(")] +
            "\nconst text = (e) => e.t === 'text' ? e.v : e.kids.map(text).join('');\n"
            "const all = (e, tag) => (e.tagName === tag ? [e] : []).concat(...e.kids.map((k) => all(k, tag)));\n"
            "const view = (shell, cmd, expect, locked) => {\n"
            "  const b = cmdBox({ key: 'k', title: 'Step 1', shell, cmd, expect: expect || '', prompts: '', locked: !!locked });\n"
            "  return { pre: all(b, 'PRE').length, copy: all(b, 'BUTTON').filter((x) => text(x) === 'Copy').length,\n"
            "    chips: all(b, 'BUTTON').filter((x) => x.className === 'chip').length,\n"
            "    links: all(b, 'A').map((a) => [a.href || a.attrs.href, text(a)]),\n"
            "    label: all(b, 'SPAN').filter((s) => s.className === 'shell').map(text).join(),\n"
            "    paras: all(b, 'P').map(text) };\n"
            "};\n"
            "console.log(JSON.stringify({\n"
            " now: view('browser', 'https://discord.com/developers/applications',\n"
            "   'Open ExampleBot -> Bot -> Reset Token -> Copy the new token'),\n"
            " mixed: view('browser', 'https://discord.com/developers/applications (open ExampleBot, Bot, Reset Token, copy the new token)'),\n"
            " nourl: view('browser', 'github.com > Settings > Developer settings > Fine-grained tokens'),\n"
            " mid: view('browser', 'Open https://console.aws.amazon.com/ec2/home and type 192.0.2.10 in the search box'),\n"
            " js: view('browser', 'javascript:alert(1)'),\n"
            " query: view('browser', 'https://x.example/search?q=why?', 'Read the results'),\n"
            " nohost: view('browser', 'https://. then click Save'),\n"
            " quoted: view('browser', '\"https://x.example/search?q=why?\"'),\n"
            " quotedtext: view('browser', \"'https://x.example/a.' then click Save\"),\n"
            " userhost: view('browser', 'https://a@/ then click Save'),\n"
            " bracket: view('browser', 'https://[ then click Save'),\n"
            " ipv6: view('browser', 'https://[::1]:8765/'),\n"
            " badv6: view('browser', 'https://[a]/ then click Save'),\n"
            " colons: view('browser', 'https://[:::]/ then click Save'),\n"
            " port: view('browser', 'https://x.example:99999/'),\n"
            " slashes: view('browser', 'https://x.example/', 'Open https:///x.example then click Save'),\n"
            " backslash: view('browser', 'Open https://\\\\x.example then click Save'),\n"
            " idn: view('browser', 'https://\\u4f8b\\u5b50.\\u6d4b\\u8bd5/', 'Look'),\n"
            " open: view('editor', 'Add `Environment=A`', 'Then save'),\n"
            " shut: view('editor', 'Add `Environment=A`', 'Then save', true),\n"
            " slow: (() => { const t = Date.now();\n"
            "   view('browser', 'https://x.example/', 'https://' + 'a'.repeat(65536) + '[');\n"
            "   view('browser', 'https://x.example/a' + '.'.repeat(65536) + ' then go');\n"
            "   return Date.now() - t; })(),\n"
            " manual: view('manual', 'Open the licence generator and copy its Public Key'),\n"
            " editor: view('editor', 'Inside [Service], add one line, then save and exit'),\n"
            " ps: view('powershell', 'git status', 'clean'),\n"
            " start: view('powershell', 'Start-Process https://x.example/a', 'the page'),\n"
            "}));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, encoding="utf-8", timeout=60)  # the IDN case prints UTF-8
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        for k in ("now", "mixed", "nourl", "mid", "js", "manual", "editor"):
            self.assertEqual((got[k]["pre"], got[k]["copy"]), (0, 0), k)  # nothing to copy
        discord = "https://discord.com/developers/applications"
        self.assertEqual(got["now"]["label"], "run in browser")
        self.assertEqual(got["now"]["links"], [[discord, discord]])
        self.assertEqual(got["now"]["paras"], [discord, "Open ExampleBot -> Bot -> Reset Token -> Copy the new token"])
        self.assertEqual(got["mixed"]["links"], [[discord, discord]])
        self.assertEqual(got["mixed"]["paras"], [discord, "open ExampleBot, Bot, Reset Token, copy the new token"])
        self.assertEqual(got["nourl"]["links"], [])
        self.assertEqual(got["nourl"]["paras"], ["github.com > Settings > Developer settings > Fine-grained tokens"])
        aws = "https://console.aws.amazon.com/ec2/home"
        self.assertEqual(got["mid"]["links"], [[aws, aws]])  # a link in the sentence, not twice
        self.assertEqual(got["mid"]["paras"], ["Open " + aws + " and type 192.0.2.10 in the search box"])
        self.assertEqual(got["js"]["links"], [])  # only http(s) is ever a link
        # Council (astra): a cmd that is the URL alone keeps its trailing '?'.
        q = "https://x.example/search?q=why?"
        self.assertEqual((got["query"]["links"], got["query"]["paras"]), ([[q, q]], [q, "Read the results"]))
        self.assertEqual(got["nohost"]["links"], [])  # council (neon): never an empty https:// link
        # CodeRabbit (PR #4): a quoted URL alone keeps its '?'; the closing quote is not text.
        self.assertEqual((got["quoted"]["links"], got["quoted"]["paras"]), ([[q, q]], [q]))
        a = "https://x.example/a"
        self.assertEqual((got["quotedtext"]["links"], got["quotedtext"]["paras"]), ([[a, a]], [a, "then click Save"]))
        for k in ("userhost", "bracket"):  # no host: text, never a link
            self.assertEqual(got[k]["links"], [], k)
        self.assertEqual(got["ipv6"]["links"], [["https://[::1]:8765/"] * 2])
        # CodeRabbit (PR #4): the URL parser decides. Malformed hosts and ports are text; an
        # internationalized host is a link holding the URL as written.
        for k in ("badv6", "colons", "port", "backslash"):
            self.assertEqual(got[k]["links"], [], k)
        # An empty authority stays text, though the parser would supply a host for it.
        self.assertEqual(got["slashes"]["links"], [["https://x.example/"] * 2])
        idn = "https://例子.测试/"
        self.assertEqual(got["idn"]["links"], [[idn, idn]])
        # 64 KiB of host or of trailing dots renders in linear time (it took seconds).
        self.assertLess(got["slow"], 1000)
        # A locked item's hand step offers no Copy chips; an open one does.
        self.assertEqual((got["open"]["chips"], got["shut"]["chips"]), (1, 0))
        self.assertEqual(got["shut"]["paras"], ["Add `Environment=A`", "Then save"])
        # CodeRabbit (PR #4): old editor and manual steps keep their line breaks.
        self.assertRegex(PAGE, r"\.cmd p\.handtext \{ white-space: pre-wrap; \}")
        self.assertEqual(got["manual"]["label"], "do by hand")
        self.assertEqual(got["editor"]["label"], "do by hand")
        self.assertEqual(got["manual"]["paras"], ["Open the licence generator and copy its Public Key"])
        # Other shells keep their command box; a lone Start-Process URL stays a link.
        self.assertEqual((got["ps"]["pre"], got["ps"]["copy"], got["ps"]["label"]), (1, 1, "run in PowerShell"))
        self.assertEqual((got["start"]["pre"], got["start"]["links"]), (0, [["https://x.example/a"] * 2]))

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_backticked_text_becomes_a_copy_button(self):
        start = PAGE.index("const URL_RE")
        end = PAGE.index("function localDate()")
        harness = (
            "class N { constructor(t, tag) { this.t = t; this.tagName = tag; this.kids = []; this.attrs = {}; }\n"
            "  append(...k) { for (const x of k) x.t === 'frag' ? this.kids.push(...x.kids) : this.kids.push(x); }\n"
            "  replaceChildren(...k) { this.kids = []; this.append(...k); }\n"
            "  set textContent(v) { this.kids = [new N('text')]; this.kids[0].v = String(v); }\n"
            "  setAttribute(k, v) { this.attrs[k] = v; } addEventListener() {} }\n"
            "const document = { createElement: (t) => new N('el', t.toUpperCase()),\n"
            "  createTextNode: (v) => Object.assign(new N('text'), { v, nodeType: 3 }),\n"
            "  createDocumentFragment: () => new N('frag') };\n"
            "const mk = document.createElement;\n"
            "document.createElement = (t) => Object.assign(mk(t), { nodeType: 1 });\n"
            + PAGE[start:end] +
            "\nconst show = (e) => e.kids.map((k) => k.t === 'text' ? k.v : '<' + k.tagName + ' ' + (k.kids[0] ? k.kids[0].v : k.href) + '>').join('|');\n"
            "console.log(JSON.stringify([show(el('div', { rich: 'Run `df -h /` then see https://x.io/y' })),\n"
            " show(el('div', { rich: 'an unclosed ` tick' })), show(field('Why', 'type `yes`'))]));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        a, b, c = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(a, "Run |<BUTTON df -h />| then see |<A https://x.io/y>")
        self.assertEqual(b, "an unclosed |` tick")
        self.assertEqual(c, "<STRONG Why: >|type |<BUTTON yes>")

    def test_closing_the_page_sends_a_typed_note(self):
        hide = PAGE[PAGE.index('window.addEventListener("pagehide"'):]
        self.assertIn('key === "new_note"', hide)
        self.assertIn('path = "/api/notes_claude"; method = "POST"', hide)

    def test_redraw_keeps_scroll_position(self):
        body = PAGE[PAGE.index("function renderAll()"):PAGE.index("// ---------------------------------------------------------------- submit")]
        self.assertIn("window.scrollTo(sx, sy)", body)
        self.assertIn("focus({ preventScroll: true })", body)

    def test_demo_fixture_loads(self):
        st = rblib.load(DEMO)
        self.assertEqual(st["version"], 1)
        items = st["items"]
        by = lambda f: [i for i in items if f(i)]
        self.assertTrue(by(lambda i: i["priority"] == "urgent" and i["state"] == "open"))
        self.assertTrue(by(lambda i: i["state"] == "done"))
        self.assertTrue(by(lambda i: i["state"] == "problem" and i["output"]))
        self.assertTrue(by(lambda i: i["kind"] == "decision" and i["decision"]["options"]))
        gated = by(lambda i: i.get("after"))
        self.assertTrue(gated)
        ids = {i["id"] for i in items}
        self.assertTrue(any(a in ids for g in gated for a in g["after"]))
        self.assertTrue(by(lambda i: "found-by-sweep" in (i.get("tags") or [])))
        self.assertTrue(by(lambda i: i.get("due")))
        self.assertTrue(st["done_log"])
        self.assertTrue(any(n["status"] == "answered" and n["reply"] for n in st["notes_claude"]))
        for i in items:
            for s in i.get("steps", []):
                self.assertEqual(rblib.find_secrets(s["cmd"]), [])


class HandoffAge(unittest.TestCase):
    # 2026-12-01: "There's nothing in the runbook!" while six items sat with Claude.
    def run_node(self, harness):
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_handed_off_items_say_how_long_they_have_waited(self):
        start = PAGE.index("const STALE_HANDOFF_H")
        end = PAGE.index("\n}\n", PAGE.index("function emptyText(")) + 3
        out = self.run_node(
            'const NOW = Date.parse("2026-12-01T16:00:00Z"); Date.now = () => NOW;\n'
            + PAGE[start:end] +
            "const at = (h) => new Date(NOW - h * 36e5).toISOString();\n"
            "console.log(JSON.stringify({\n"
            "  unknown: withClaudeTag({ waiting_on: 'agent' }),\n"
            "  fresh: withClaudeTag({ handed_at: at(5) }),\n"
            "  one: withClaudeTag({ handed_at: at(1.5) }).text,\n"
            "  stale: withClaudeTag({ handed_at: at(24 * 7 + 3) }),\n"
            "  none: emptyText(withClaudeSummary([])),\n"
            "  some: emptyText(withClaudeSummary([{ handed_at: at(2) }, { handed_at: at(24 * 7 + 3) }, {}])),\n"
            "  legacy: emptyText(withClaudeSummary([{}])),\n"
            "  stuck: withClaudeSummary([{ handed_at: at(30) }]).stale,\n"
            "  notStuck: withClaudeSummary([{ handed_at: at(3) }]).stale,\n"
            "}));\n")
        self.assertEqual(out["unknown"], {"cls": "tag ok", "text": "with Claude: nothing for you to do"})
        self.assertEqual(out["fresh"], {"cls": "tag ok", "text": "with Claude for 5 hours: nothing for you to do"})
        self.assertEqual(out["one"], "with Claude for 1 hour: nothing for you to do")
        self.assertEqual(out["stale"], {"cls": "tag warn", "text": "with Claude for 7 days, not done yet"})
        self.assertEqual(out["none"], "Nothing is waiting on you.")
        self.assertEqual(out["some"], "Nothing for you to do right now. 3 items are with Claude; "
                                      "the oldest has waited 7 days.")
        self.assertEqual(out["legacy"], "Nothing for you to do right now. 1 item is with Claude.")
        self.assertEqual((out["stuck"], out["notStuck"]), (True, False))

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_submit_report_does_not_call_a_handed_off_item_missing(self):
        # 2026-12-01 audit, C17: the agent's work note was shown to the user under "Still missing".
        start = PAGE.index("function snapshotItems()")
        end = PAGE.index("function showReport(")
        out = self.run_node(
            "let S = { items: [\n"
            "  { id: 'a', state: 'open', agent_note: '', title: 'A' },\n"
            "  { id: 'b', state: 'done', agent_note: '', title: 'B' },\n"
            "  { id: 'c', state: 'open', agent_note: 'old', title: 'C', waiting_on: 'agent' }] };\n"
            + PAGE[start:end] +
            "const before = snapshotItems();\n"
            "S = { items: [\n"
            "  { id: 'a', state: 'open', agent_note: 'Approved: do the DNS work', title: 'A', waiting_on: 'agent' },\n"
            "  { id: 'b', state: 'open', agent_note: 'Missing: the output.', title: 'B' },\n"
            "  { id: 'c', state: 'open', agent_note: 'a new note for the agent', title: 'C', waiting_on: 'agent' }] };\n"
            "console.log(JSON.stringify(submitReport(before)));\n")
        self.assertEqual(out, [
            {"id": "a", "ok": True, "handed": True, "text": "handed to Claude"},
            {"id": "b", "ok": False, "text": "Missing: the output."},
        ])

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_submit_report_names_what_the_check_skipped(self):
        # Council (neon): "checked: all good [not acted on: rb-1]" sat above "Nothing is missing."
        start = PAGE.index("function snapshotItems()")
        end = PAGE.index("function showReport(")
        out = self.run_node(
            "let S = { items: [{ id: 'a', state: 'open', agent_note: '', title: 'A', kind: 'decision', chosen: 'Yes' },\n"
            "  { id: 'b', state: 'done', agent_note: '', title: 'B' }] };\n"
            + PAGE[start:end] +
            "const before = snapshotItems();\n"
            "S.leftover = ['a', 'b', 'n-2'];\n"
            "console.log(JSON.stringify(submitReport(before)));\n")
        skipped = "not acted on yet: the check skipped this. It will be tried again."
        self.assertEqual(out, [
            {"id": "b", "ok": False, "text": "not checked yet (still done)"},
            {"id": "a", "ok": False, "text": skipped},
            {"id": "n-2", "ok": False, "text": skipped},
        ])

    def test_summary_counts_every_handed_off_item_like_the_header(self):
        # Council (neon): a decision nested in its handed-off item was left out of the count
        # and of the oldest wait, so the two lines disagreed with the header.
        self.assertIn("const wc = withClaudeSummary(visibleItems().filter((i) => i.waiting_on));", PAGE)
        self.assertIn("const handed = visibleItems().filter((i) => i.waiting_on).length;", PAGE)
        self.assertNotIn("withClaudeSummary(withClaude)", PAGE)
        self.assertIn("+ wc.n\n", PAGE)

    def test_page_wires_the_wait_into_every_place_that_said_nothing_is_waiting(self):
        self.assertIn('text: emptyText(wc)', PAGE)
        self.assertNotIn('text: "Nothing is waiting on you." }', PAGE)
        self.assertIn('const t = withClaudeTag(item);', PAGE)
        self.assertIn('" with Claude" : ""', PAGE)
        self.assertIn('if (wc.stale) w.classList.add("stuck");', PAGE)
        self.assertIn('details.stuck > summary', PAGE)
        self.assertIn('"Now with Claude (nothing more for you to do): "', PAGE)


    def test_page_never_sizes_the_output_box(self):
        # 2026-12-02: "Do not resize or scroll output fields. Let me control that."
        self.assertNotIn("field-sizing", PAGE)
        self.assertNotIn(".style.height =", PAGE.replace("n.style.height = v.h", ""))
        render = PAGE[PAGE.index("function renderAll()"):PAGE.index("// Opening a <details>")]
        self.assertLess(render.index("saveViews(app);"), render.index("app.replaceChildren(frag);"))
        self.assertLess(render.index("app.replaceChildren(frag);"), render.index("restoreViews(app);"))
        # Both paste paths keep the line he was looking at.
        self.assertIn("setKeepingView(box, replace", PAGE)
        self.assertIn("setKeepingView(live, clip);", PAGE)
        self.assertNotIn("live.value = clip", PAGE)

    def test_step_lists_scroll_inside_the_card(self):
        self.assertIn("ol.steps { max-height: max(14rem, 55vh); overflow-y: auto; }", PAGE)
        self.assertIn('"data-sk": item.id + ":" + key', PAGE)

    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_redraw_keeps_box_size_and_scroll(self):
        start = PAGE.index("const boxView = new Map();")
        end = PAGE.index("function pasteInto(")
        harness = (
            "class N { constructor(a) { this.a = a; this.style = {}; this.scrollTop = 0; this.scrollLeft = 0;\n"
            "  this.scrollHeight = 0; this.clientHeight = 0; this.cls = new Set(); this.shown = true;\n"
            "  this.classList = { toggle: (c, on) => on ? this.cls.add(c) : this.cls.delete(c) }; }\n"
            "  getAttribute(k) { return k in this.a ? this.a[k] : null; } hasAttribute(k) { return k in this.a; }\n"
            "  setAttribute(k, v) { this.a[k] = v; } removeAttribute(k) { delete this.a[k]; }\n"
            "  getClientRects() { return this.shown ? [1] : []; }\n"
            "  matches() { return 'data-fk' in this.a || 'data-sk' in this.a; } }\n"
            "const root = (ns) => ({ querySelectorAll: () => ns });\n"
            "const on = { scroll: (e) => saveIfView(e), pointerup: (e) => saveIfView(e) };\n"
            + PAGE[start:end] +
            "\nconst out = new N({ 'data-fk': 'rb-1:output' }); out.style.height = '300px'; out.scrollTop = 80;\n"
            "const steps = new N({ 'data-sk': 'rb-1:steps' }); steps.scrollTop = 40;\n"
            "const hidden = new N({ 'data-sk': 'rb-2:steps' }); hidden.shown = false;\n"
            "boxView.set('rb-2:steps', { top: 25, left: 0 });\n"
            "saveViews(root([out, steps, hidden]));\n"
            "const out2 = new N({ 'data-fk': 'rb-1:output' });\n"
            "const steps2 = new N({ 'data-sk': 'rb-1:steps' }); steps2.scrollHeight = 900; steps2.clientHeight = 400;\n"
            "const fresh = new N({ 'data-fk': 'rb-3:output' });\n"
            "restoreViews(root([out2, steps2, fresh]));\n"
            "// Like a browser: assigning value jumps the box to its top.\n"
            "const t = new N({}); let val = 'a';\n"
            "Object.defineProperty(t, 'value', { get: () => val, set: (x) => { val = x; t.scrollTop = 0; } });\n"
            "t.scrollTop = 55; setKeepingView(t, 'a\\nb\\nc');\n"
            "// CodeRabbit (PR #8): he scrolls and drags after the redraw, then closes and reopens.\n"
            "out2.scrollTop = 140; on.scroll({ target: out2 }); out2.style.height = '400px'; on.pointerup({ target: out2 });\n"
            "out2.shown = false; out2.scrollTop = 0; out2.style.height = ''; out2.shown = true;\n"
            "restoreViews(root([out2]));\n"
            "console.log(JSON.stringify({ h: out2.style.height, top: out2.scrollTop, st: steps2.scrollTop,\n"
            "  scrolls: steps2.cls.has('scrolls'), tab: steps2.getAttribute('tabindex'),\n"
            "  hiddenKept: boxView.get('rb-2:steps').top, freshH: fresh.style.height || null,\n"
            "  kept: t.scrollTop, val: t.value }));\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        self.assertEqual(got["h"], "400px")          # his latest drag survives a redraw or a reopen
        self.assertEqual(got["top"], 140)            # and so does the line he last scrolled to
        self.assertEqual(got["st"], 40)              # a scrolled step list too
        self.assertTrue(got["scrolls"])
        self.assertEqual(got["tab"], "0")            # an overflowing list takes keyboard focus
        self.assertEqual(got["hiddenKept"], 25)      # a closed <details> does not reset it
        self.assertIsNone(got["freshH"])             # a box he never sized is left alone
        self.assertEqual(got["kept"], 55)
        self.assertEqual(got["val"], "a\nb\nc")


class FailedWrites(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not found")
    def test_a_failed_submit_does_not_say_not_saved(self):
        # 2026-12-27: every answer was saved, the check did not start, and the page said
        # "Not saved: internal". It reads as lost work, and it was gone after six seconds.
        # The report panel holds the message: it is fixed above Submit, and no poll or later
        # save clears it, as either would clear the banner (council, astra and neon).
        harness = (
            "let S = { version: 1 }, queue = Promise.resolve(), stale = false, submitting = null, status = 500;\n"
            "const said = { toast: [], banner: [] };\n"
            "const toast = (m) => said.toast.push(m), banner = (m) => said.banner.push(m);\n"
            "const text = (n) => typeof n === 'string' ? n : (n.p.text || '') + n.kids.map(text).join('');\n"
            "const el = (tag, p, ...kids) => ({ tag, p: p || {}, kids });\n"
            "const box = { kids: [], replaceChildren(...k) { this.kids = k; }, set textContent(v) { this.kids = v ? [v] : []; } };\n"
            "const btn = { disabled: false }, $ = (id) => id === 'submit' ? btn : box;\n"
            "const panel = () => box.kids.map(text).join('');\n"
            "const sendPendingNote = async () => true, flushAll = async () => true, snapshotItems = () => new Map(), schedulePoll = () => {};\n"
            "const rawFetch = async () => ({ ok: status < 400, status, json: async () => status < 400 ? {} : { error: 'no Python' } });\n"
            + PAGE[PAGE.index("function write(method, path, extra, retryOnStale)"):PAGE.index("function patchItem(")]
            + PAGE[PAGE.index("function submitFailed(msg)"):PAGE.index("function snapshotItems()")]
            + "\n(async () => {\n"
            "  await submit(); const failed = panel(), enabled = !btn.disabled;\n"
            "  await write('PATCH', '/api/items/rb-0001', {}); const toasts = said.toast.slice();\n"
            "  status = 200; await write('PATCH', '/api/items/rb-0001', {}); const afterSave = panel();\n"
            "  await submit(); const retried = panel();\n"
            "  status = 500; submitting = null; await submit();\n"
            "  const find = (n) => n.tag === 'button' ? n : (n.kids || []).map(find).find(Boolean);\n"
            "  box.kids.map(find).find(Boolean).p.onclick(); const closed = panel();\n"
            "  console.log(JSON.stringify({ failed, enabled, toasts, afterSave, retried, closed })); })();\n"
        )
        r = subprocess.run(["node", "-e", harness], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        said = "Your answers are saved, but the check did not start: "
        self.assertIn(said, got["failed"])
        self.assertIn("no Python", got["failed"])
        self.assertTrue(got["enabled"])                       # Submit can be pressed again
        self.assertEqual(got["toasts"], ["Not saved: no Python"])  # only the real failed save says so
        self.assertEqual(got["afterSave"], got["failed"])     # a later save does not clear it
        self.assertEqual(got["retried"], "checking\u2026")     # a Submit that works does
        self.assertEqual(got["closed"], "")                   # and so does Close


if __name__ == "__main__":
    unittest.main()
