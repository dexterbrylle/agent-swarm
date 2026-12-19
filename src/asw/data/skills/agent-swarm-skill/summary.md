# Mission summary page

Make one page for the whole piece of work once its last mission has ended, finished or aborted. Skip it for a single small mission, or if the user does not want it.

1. **Collect the facts yourself** in `facts.md`: run `asw status --mission-id ID` for each of your missions. For each one, note its goal, how it ended and which gates passed, outcomes, each worker's job, model, effort, tokens and USD, held-out test results and claims replayed. Add the review result and what is left to do. Add up the totals with a command, not by hand.
2. **Write `missions.md`** from those facts only. The lead may write it, or give it to a cheap model that gets `facts.md` and nothing else from the mission.
   - Frontmatter: `title`, `eyebrow`, `lead`, and `metrics` (total tokens, reported cost, held-out tests passing, claims replayed).
   - Body: a one-line status; an overview table (mission, what it did, state, tokens, cost, held-out tests); a section per mission with two or three outcome bullets and a worker table (job, model, tokens, cost); then "Still to do".
   - Keep overview cells short, so the last column fits on a desktop screen. Use plain words for a reader who did not follow the work.
3. **Render it.** If the `to-html` skill is installed, use its script to turn `missions.md` into `missions.html`, then insert [summary-theme.css](summary-theme.css) in a `<style>` element just before `</head>`. Without that skill, deliver `missions.md`. Never hand-write the HTML.
4. **Check it.** Compare every number with the ledger, and look at the page at desktop and phone width if you can.

Rules:
- Write "not reported" for a missing cost, never $0. Say that tokens include cached re-reads and that the lead's own session is not counted.
- Call a mission done only if `asw finish` passed. Say plainly what was aborted, unreviewed or unchecked.
- Leave out secrets, held-out test paths, and worker logs.
- Save the files outside the repository and outside `.agent-swarm/`, and give the user the full path. Do not publish the page unless asked.
