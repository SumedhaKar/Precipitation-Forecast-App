# Decisions

Choices the code does not explain by itself, each with the reason it was
made. `SPEC.md` says what the project does; this says why the repository is
shaped the way it is. Everything here is checkable in the repository or in
the Actions history.

## Architecture

**The two API functions are Node, `api/health.mjs` and `api/place.mjs`.**
The pipeline is Python and the site is JavaScript, and these two sit on the
site's side of that line: `api/place` has to snap a latitude and longitude to
exactly the square the page's own `snap.js` snaps it to, and a test drives
both and compares them. They import nothing but `fetch` and node's own
`readFileSync`, so there is nothing to install, nothing to pin and no cold
start to pay for a framework.
`vercel.json` gives the pattern `api/*.mjs` a 10-second limit and the two
config files they read, and excludes everything else from their bundle.

**Feature branches, merged with normal merge commits, and history is never
rewritten.** Each group of work is a branch — `g3-map`, `g4-report-card`,
`hc-catchup`, `report-polish`, `dvh-fallback` — merged into `main` with a
real merge commit that says what it brought, so the five merges in
`git log --merges` are the five stages of the build and the branches are all
still there to read. `ux-plain`, the rewritten interface, was the sixth and
was merged on the last day of the build, in `455a0f5`, whose second parent is
still the branch's own tip. Nothing is squashed, nothing is rebased onto `main`,
and `main` has never been force-pushed: the session log and the history have
to agree, and a rewritten history is a report nobody can check.

**`config/regions.json` is committed, not computed at request time.** It maps
every square of the 129 by 121 grid to one of the four IMD regions the track
record is grouped by, derived once from the India Meteorological Department's
own subdivision table and checked by a test. `api/place` reads it to tell a
reader which region their square is in, so the region in an answer and the
region in the report card are the same assignment; its SHA-256 is recorded in
`results/site_details.json`, so a changed file cannot quietly change what a
published score means.

**The workflow files are `forecast.yml` and `tests.yml`.** The names are the
two things they do, and they are the names `CLAUDE.md` fixes. The job inside
`forecast.yml` is called `live`, with its concurrency group also `live`, so
that two forecast runs can never publish at once; the file is named for the
product and the job for the thing it must not do twice.

**`config/features.json` does not exist, and nothing looks for it.** It was
planned as a flag file for work in progress and was never needed: unfinished
features are kept off the site by living on a branch that has not been
merged, which is a stronger guarantee than a flag. A flag that is off in
production is still code in production, and can be switched on by accident;
a branch cannot be. Time Machine is the case this was for, and it is parked
(below).

**`results/site_summary.json` gained `label_colours` after the `results-v1`
tag.** The tag froze the verification output; the key was added in commit
`3bf9f74`, which also added `results/site_details.json`. It carries SPEC
6.7's own table of which colour each of the three label names is drawn in,
so the key on the report card cannot invent a colour for a label no group
has. No score moved: the 60 groups in that file are identical before and
after, and `verification.json`, `verification_meta.json` and `labels.json`
are byte for byte the frozen ones. Display metadata may be added to a frozen
file; a number may not.

**The daily trigger is a cron-job.org dispatch at 13:15, 14:15, 16:15 and
19:15 IST.** A free outside scheduler calls GitHub's API to start
`forecast.yml`, four times in the window the 00 UTC run is ready in.

The alternatives were GitHub's own schedule alone, which is what was built
first; running it by hand; and a Vercel cron inside this repository hitting
a small endpoint that dispatches the workflow. GitHub's schedule stayed, as
a fallback, but it cannot be the daily trigger: of the first 12 runs in the
Actions history 5 were scheduled, they arrived at 00:55, 13:27, 14:29, 17:44
and 19:53 UTC, not one of them inside the midday window, and all three
publishes came from a dispatch. Running it by hand is not a daily trigger at
all. The Vercel cron is the right answer and is listed as future work: it
could not be built in the hours left, and an outside call needs no code in
this repository beyond the `source` input that names it in the run's title.

It is not free of cost. The token is a fine-grained one, limited to this
repository's Actions and to nothing else, and it has to be renewed before
about 12 February 2027 or the daily trigger stops; it is stored only in
cron-job.org and never in this repository, so nothing here can check it and
only its own dashboard can. A call that fails emails the author. The first
call, run #12 on 14 November 2026 at about 8:30 pm IST, was a test, and it
shows as "Manually run" because the token is the author's own.

**Time Machine is parked on the `time-machine` branch and was never
merged.** It would have shown what the runs said on seven chosen past days
beside what the satellite then saw. The branch holds its day-selection rule
and the seven days it chose. It was dropped when the people who tested the
site could not work out where to start on the page that already existed:
a second view of the same data was worth less than making the first one
readable. The branch stays, unmerged, and `README.md` lists it under future
work.

## Post-submission, 23 December 2026

The first changes made after the submission. Everything above this heading was
decided during the build and is not touched here.

**The forecast files moved from the Vercel Blob store to GitHub Pages. The
website and both API functions did not move.** The Blob store was suspended
for exceeding the Hobby plan's limit of 2,000 advanced operations in 30 days.
That was not an accident of one bad day: a publish wrote 60 blobs, so a daily
publish spends about 1,800 of the 2,000 in a month, and the limit was always
going to be reached. Access returns on 9 January 2027.

The alternatives were waiting for 9 January and publishing nothing until
then; paying for the Pro plan; and moving the files. Waiting is the one thing
a site whose whole claim is a published track record cannot do — the page
would have gone on showing a forecast from 20 December and calling it old,
for three weeks, which is honest and useless. Paying is a real answer and was
not taken for a project that has to be reproducible by whoever reads it, with
no account of mine behind it. GitHub Pages has no per-operation limit at all,
a 1 GB site limit against the 10.4 MB three runs need, a 100 GB a month soft
bandwidth limit, and the files are already being produced by a GitHub Actions
job that can deploy them without a token of any kind.

What it costs is written down rather than glossed: Pages serves everything
with `Cache-Control: max-age=600`, so what is published can be read up to ten
minutes out of date, where the Blob store's manifest was one minute. SPEC 8.19
is what that means for a reader and why keeping three runs is what makes it
safe. **It does not reduce to "no limits": it trades a limit I hit for a
staleness I can see.**

**The fifteen count files became one `counts.u8`, and the tiles did not.**
The fifteen are always written together, always read together, and never read
apart, so they were fifteen writes and fifteen requests for no gain; one file
is one request and the same bytes. The tiles were left alone for exactly the
same reasoning run the other way: a tile is read on its own, when a reader
clicks one square, and bundling the 38 of them would make the first click
download 3.2 MB to show one square.

**A publisher that cannot read what is published refuses to publish.** This is
the rule the move turns on, and it is SPEC 8.6's rule carried onto a store
with no API. On the Blob store, "what is published" came from `list`, which is
an API call that cannot be stale. GitHub Pages has no `list`: the only way to
ask is to read `published/index.json` from the site. So a read that fails —
404, a broken deploy, a renamed repository, a dropped connection — has to be a
failure and not an empty site, because every deploy replaces the whole site
and a publisher that believed the site was empty would carry nothing forward
and destroy every run that was live. The single exception is a `--bootstrap`
flag for the first publish, passed only by a hand-typed workflow input that
defaults to false; no schedule and no outside dispatch can set it.

**The cache-busting query on that read does not work, and is kept.** Measured
on 23 December 2026 against a live Pages site: three query nonces never used
before all answered `X-Cache: HIT` with the same `Age`, as did a
`Cache-Control: no-cache` request header. The query string is not part of the
Pages cache key, exactly as SPEC 8.6 and 11.1 found it is not part of Vercel
Blob's. It stays because it does defeat a **browser's** own cache, which is a
different cache, and it is recorded as measured so that nobody reads it as a
safeguard it is not. The real safeguard is the twenty minutes of spacing
between scheduled starts (SPEC 8.20) and the three runs kept on the site.

**Keeping a run went from free to expensive, so eight became three.** On Blob
a kept run was a blob nobody deleted. On Pages a deploy replaces the whole
site, so a kept run has to be fetched back from the live site and written
into the staging folder on every publish: 7 MB of download a day at three
runs. Three is what the three things that need an old run actually need — a
reader handed a ten-minute-old manifest, a hand check against yesterday's
published bytes, and the site's own recent history.

**A run that cannot be carried forward is dropped, and the new run is
published anyway.** A network fault while re-fetching yesterday must not be
able to stop today's forecast reaching the site. Three attempts with a
doubling backoff, then the run is dropped by name, its part-written files are
removed so the deploy never carries half a run, and the index records it under
`not_carried`. A reader losing one day of history is a smaller harm than a
reader losing today's forecast, and that judgement is the reason, not an
implementation detail.

**The daily schedule went from 23 attempts to 4.** GitHub's own schedule asked
for 23 a day because, during the build, nothing about the day was reliable and
the cost of an extra attempt was one `list`. With the four cron-job.org
dispatches that is eight starts a day across the same 12:30 to 19:30 IST
window, and minute 5 was chosen so that every scheduled start is at least
twenty minutes from every dispatched one — not for tidiness, but because two
starts inside ten minutes of each other could both read the index from before
the first one's deploy and the second would deploy the same forecast again.

**`BlobStore` and `blob.mjs` stay in the repository, unused and still
tested.** The store comes back on 9 January 2027 and the choice between the
two is one word, `store` in `config/store.json`, which picks both the class
that publishes and the address the site and the two functions read. What is
honestly *not* one word is the workflow: the Node and `npm ci` steps were
removed, because installing an uploader that is never run spends a minute of
every run on nothing, and `BLOB_READ_WRITE_TOKEN` was removed from every step,
because this workflow now has no business being able to write to that store.
SPEC 8.21 says exactly what to put back.

**`pipeline/publish.py` reads `config/store.json` now, which SPEC 11.5 said it
never would.** That was true while `list` could find the store without being
told where it was. It cannot be true of a store with no API: the publisher has
to know the address to read the index at all. It is the same committed file
the two functions read, it holds no credential, and the publisher still
decides nothing from a fetched body except the one file it has no other way to
read.

**Building and deploying are two jobs, since 23 December 2026, because the
first real run proved they cannot be one.** Run #190 staged the forecast
correctly and uploaded the 518 KB artefact, and then `actions/deploy-pages`
failed in the same job saying no artefact of that name existed. It did exist:
GitHub's artefact listing had not caught up with an upload finalised moments
earlier in the same job, which is that action's own issue 451. A job boundary
is what finalises an upload, so there is one.

Two things came with the split and one of them is a repair rather than a
consequence. `actions: read` had to be added, because reading another job's
artefact listing is an Actions API read the job token does not get unless it
is asked for. And `environment: github-pages` moved onto the deploy job
alone -- it was on the single job before, so **every** run claimed the
environment, including a quiet run that staged nothing and deployed nothing,
and the deployment record said something had happened when nothing had. That
was wrong before this bug and would have stayed wrong without it.

The workflow's name, its run title, both triggers, both inputs, the schedule
and the concurrency group are untouched, so cron-job.org needs to know
nothing about any of it, and nothing in `pipeline/` moved.

The shape is now held by three tests rather than remembered, because putting
the two steps back in one job is a one-line edit and the fault was invisible
until a real run: the deploy must not be in the build job, the four
permissions must be exactly those four, and the trigger must be unchanged.
Both halves were made to fail before being believed. **What is still
unproven is that this fixes it** -- issue 451 is a race and run #190 is one
observation of it, so only a real deploy can confirm the split.

**Three tests were failing before any of this, and are fixed rather than
deleted.** The three browser checks of the day pills ended with `assert
"Today" in tops and "Tomorrow" in tops`, which is true only for a reader whose
own date falls inside the run's five days. They are driven against a run
frozen to 12 November 2026 with the machine's real clock, so the assertion
stopped being true on about 14 November, two days after it was written. The
page was never wrong; the test was asserting what day it was.

Deleting the assertion was the cheap answer and was not taken: the rule it was
reaching for -- "Today", "Tomorrow", or the weekday -- is a real rule and a
reader notices when it breaks. What was wrong was *where* it was asserted. The
measurement now reports the IST date it was taken on, read inside the page so
the existing clock shim moves it too, and the assertion became the whole rule:
all five names and all five dates, derived from the run's own day records and
that date. The "Today" and "Tomorrow" branches cannot be reached by a reader
outside the run's five days at all, so the two clock readings that set the
date deliberately are what cover them, and the test says so instead of leaving
it to be noticed.

Both halves were then shown to bite, by putting each of the two dates one day
out in turn. Moving the reader's date failed the clock readings and left the
three sizes passing; moving the day's own date failed the three sizes. Neither
sabotage failed both, which is exactly the division of labour the fix claims.
**A test that passes is not evidence until it has been made to fail.**
