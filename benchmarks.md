# Benchmarks

Measured on 24 December 2026 on one Windows 11 computer with Python 3.13. These
are results for these cases on this machine, not a guarantee for other projects.

## How often `/oss plan` finds the right files

Each case is a real closed issue and the merged pull request that fixed it. The
plan runs on the code as it was just before the fix, using only the issue's title
and description. A file counts as found if the pull request changed it and the
plan lists it.

There are 80 cases from nine projects in Python, JavaScript, and TypeScript.
Weights were chosen on the 32 development cases only. The 48 held-out cases come
from six other projects and were run once, after the weights were fixed.

| Held-out cases (48) | Found in top 5 | Average share found per issue | Issues with at least one hit | Found in top 10 |
| --- | ---: | ---: | ---: | ---: |
| **Current ranking** | **78 of 141** | **66.1%** | **42 of 48** | **92 of 141** |
| Previous ranking | 37 of 141 | 30.0% | 27 of 48 | 55 of 141 |
| Simple baseline | 25 of 141 | 20.1% | 21 of 48 | 47 of 141 |
| Highest possible | 127 of 141 | | | 141 of 141 |

The simple baseline ignores the issue and lists the project's most frequently
changed files. The highest possible score is below 141 because some fixes changed
more than five files. Files the fix created are not counted, because they did not
exist yet.

Compared with the previous ranking, the current one found more files in the top
five for 30 held-out issues, fewer for 2, and the same number for 16.

| Project | Cases | Current, top 5 | Previous, top 5 | Baseline, top 5 | Highest possible |
| --- | ---: | ---: | ---: | ---: | ---: |
| *Held out* | | | | | |
| pallets/flask | 8 | 16 of 34 | 12 | 6 | 30 |
| Kludex/starlette | 8 | 14 of 16 | 2 | 0 | 16 |
| axios/axios | 8 | 11 of 40 | 3 | 10 | 30 |
| expressjs/express | 8 | 6 of 10 | 4 | 6 | 10 |
| honojs/hono | 8 | 16 of 22 | 7 | 0 | 22 |
| colinhacks/zod | 8 | 15 of 19 | 9 | 3 | 19 |
| *Development* | | | | | |
| encode/httpx | 16 | 27 of 68 | | 13 | 49 |
| pallets/click | 8 | 13 of 27 | | 9 | 26 |
| sindresorhus/got | 8 | 14 of 23 | | 9 | 22 |

On all 32 development cases the current ranking found 54 of 118 files in the top
five, the previous ranking 48, and the baseline 31.

### Weak spots

- **Documentation is rarely found.** On held-out cases the top five included 45 of
  55 source files, 27 of 53 test files, 4 of 8 config files, and 2 of 13 docs files.
- **Changelogs and lock files are never suggested.** They match almost any issue,
  so they are left out on purpose. They were 12 of the 141 held-out files and count
  as misses.
- **The baseline sometimes wins.** For axios it found more files in the top ten
  (18 against 14). For Express it tied at five and ten, with a hit on one more issue.
- **Tuning helped little.** The final weights found the same 54 development files
  in the top five as the initial ones, and 66 instead of 64 in the top ten, while the
  average share found in the top five slipped from 55.6% to 54.8%. The gain comes from the new method, not from the exact weights.
- **Eight cases per held-out project is few.** Read the per-project rows as
  indications only.

## How long commands take

| What was measured | Time |
| --- | ---: |
| `/oss plan`, first run in a fresh checkout | 3.2 s median, 17.6 s slowest |
| `/oss plan`, later runs | 0.3 s median |
| `/oss map` on Django, first run after cloning | 50.8 s |
| `/oss map` on Django, index rebuilt | 6.5 s |
| `/oss map` on Django, index reused | 1.4 s |
| `/oss plan` on Django, first run | 31.0 s |
| `/oss plan` on Django, later runs | 4.1 s |
| Listing files beside 10,000 `node_modules` files, outside Git | 0.1 s (was 1.3 s) |

The two general `/oss plan` rows cover 18 cases, two per project, run one at a time
and three times each. Creating the branch and downloading the issue are not
included. First runs are much slower because Windows is reading the files for the
first time.

Django has 3,054 source files. `/oss map` indexes only the first 2,000 source files,
and says how many it left out. `/oss plan` is not limited by this and searches up to
20,000 files.

## What `/oss summarize` costs

One full run over HTTPX (60 source files) with Gemini on the free tier:

| | |
| --- | ---: |
| Model calls | 67 |
| Tokens | about 196,000 (178,000 in, 18,000 out) |
| Time | about 5 minutes 20 seconds |

That is about 3,300 tokens per source file. The run was done in two parts, the
second reusing the first part's saved summaries. Three of the 67 calls returned no
answer. At the same rate, the default maximum of
500 files would use roughly 1.6 million tokens; that figure is an estimate. Use
`/oss summarize <count>` to limit it.

## Run it again

```powershell
python -m pip install -e .
python scripts/benchmark_oss_plan.py --repos-dir C:\path\to\clones --clone --jobs 3
```

`--clone` downloads the nine projects, and any starting commit that a normal clone
lacks is fetched automatically. Use `--split development` while changing the
ranking, and run `--split holdout` only to check a finished change. Use
`--jobs 1 --repeat 3` when timing matters: the times inside the accuracy result files
come from parallel runs and should not be quoted.

Cases and raw results are kept out of the repository. Collect cases first with
`scripts/collect_benchmark_cases.py`, which needs a `GITHUB_TOKEN` and writes the file
the benchmark reads:

```powershell
python scripts/collect_benchmark_cases.py --repos-dir C:\path\to\clones --cutoff 2026-12-01 --development pallets/click sindresorhus/got --holdout pallets/flask Kludex/starlette axios/axios expressjs/express honojs/hono colinhacks/zod --output benchmarks/cases.json
```

It takes the most recently merged pull requests before the cutoff that close exactly
one issue and change one to ten files. The 16 HTTPX cases came from an earlier
benchmark instead, and one of them changed 18 files, so the command above does not
recreate those.

## Earlier results

The first benchmark used 16 HTTPX cases and found 26 of 71 files (36.6%) in the top
five, when 50 was the highest possible. Six cases it called held out now belong to
the development set. Its counts are not directly comparable with those above, because
it also counted files that the fix created.

These single measurements on HTTPX come from that round and were not repeated:

| Command | Time |
| --- | ---: |
| `/oss analyze` | 0.29 s |
| `/oss history` (100 commits) | 0.37 s |
| `/oss issues` (100 open issues) | 2.27 s |
