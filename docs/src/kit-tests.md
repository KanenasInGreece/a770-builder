# The kit tests

The kit in [kit/](https://github.com/KanenasInGreece/a770-builder/tree/main/kit) is the coding rung of the profiling ladder (see [profiling.html](profiling.html)): the same tests for every model and card, shipped so anyone can measure their own combination the same way. It changes on its own schedule, marked by `kit_version`, so its results are described here and not with the profiles on [catalogue.html](catalogue.html).

## What the kit measures and why

A profile should not rest on Python test-writing alone. The kit is one small application, "logstats" (a log-line statistics viewer), built in four stages that depend on each other the way a real project does: a design note, a JavaScript and HTML front end, a Python backend, and a C++ optimisation of the backend's hot path. Each stage has its own brief, run specification and hidden grader. [kit/SUITE.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/SUITE.md) describes each stage and its budget.

Each stage is scored on up to five axes, described beside the stage table below. Beside the four stages, three public exercises check whether a model has memorised public tests (see [Reference exercises](#reference-exercises)).

## The stages

<!-- generated: kit-stages -->

The stages run in the order shown. Each stage starts from the shipped seed in `kit/seat/` and the reference implementations of every earlier stage, which [harness/run_suite.sh](https://github.com/KanenasInGreece/a770-builder/blob/main/harness/run_suite.sh) pastes in, never the model's own earlier output. A stage is therefore judged on its own work, even when the model failed the stage before it.

The five axes, and how each is graded:

- **Working**, pass or fail: the stage's working command, which includes its hidden grader, run through `local-build.sh verify` in a fresh sandbox with no model server, bridge or key. The design stage's result is recorded but does not count toward the pass: a design note is not working code, and the interface it restates is fixed by the product brief.
- **Conformance**, pass or fail: the language's own check (`node --check`, `compileall`, or a C++ build with warnings as errors), run separately and without the hidden grader, so it stands on its own command.
- **Concise**, a number: the lines the patch adds, against the stage's budget.
- **Maintainable** (every stage) and **usable** (design and front end only), 0, 3 or 5: scored only when the run names a reviewer profile (`--reviewer <profile>`). The reviewer receives the rubric and the stage's patch, never the hidden graders, and is refused if it resolves to the builder's own weights. It answers in a fixed two-line format against [kit/REVIEW-rubric.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/REVIEW-rubric.md); the worst rubric line on an axis sets its score, and any other reply is recorded as null. Reviewer scores never count toward the pass.

The C++ stage also records a timing ratio against the Python version. It is never a threshold, because the CPU is the host's.

A stage's outcome is PASS, FAIL or TIMEOUT. A stage that could not run, was interrupted, or could not be verified is kept in the results file but not graded; so is a stage stopped because managed Strata fell below its host-memory floor.

## Hidden graders

Each stage's grader is one pytest file under `kit/hidden/`. It is kept outside the build seat, which is an export of `kit/seat/` and never a clone of the repository, and `verify` supplies it as `tests/_hidden_<name>` after the captured patch applies. The reviewer does not receive it. A main stage's working command names its hidden grader, so it runs as part of that command. For a reference exercise, read the separate public and hidden phase outcomes (see below).

Hidden graders guard against a model that writes tests to its own reading of the brief and then passes them. A person still reviews whether the patch satisfies the brief. What the sandbox protects is on [security.html](security.html).

## Reference exercises

The kit carries three exercises from Aider's public [polyglot benchmark](https://github.com/Aider-AI/polyglot-benchmark), one per language, chosen from each track's harder tier: C++ `binary-search-tree`, JavaScript `forth` (run under Node's built-in test runner through a small shim that enables every case, as Aider grades it), and Python `pov`. [kit/reference/reference.json](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/reference/reference.json) is their machine-readable form.

Each exercise is graded twice in one `verify`: first by its own public tests, run by the language's own runner with nothing installed, then, only if those pass, by a hidden variant with fresh inputs. The exercises run after the four stages and never count toward the pass.

Read the pair as a contamination indicator, not two correctness scores:

- a public pass beside a hidden fail suggests the model solved the public shape without the general one;
- a pass on both carries no information about memorisation either way;
- a public fail says nothing about memorisation.

The public result relates to Aider's own leaderboard only loosely: here it is one exercise per language and a single attempt, where Aider's leaderboard uses many exercises and two attempts.

### Attribution

- The three exercises are copied unmodified from the polyglot benchmark at commit `7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f`, which mirrors the [Exercism](https://github.com/exercism) tracks (MIT, 2021). Each exercise directory keeps its own `LICENSE` and `.meta/config.json`, which name its authors and contributors.
- The C++ exercise vendors [Catch2](https://github.com/catchorg/Catch2) v2.13.6 under the Boost Software License, Version 1.0, with its licence text beside the header.
- The Python exercise is adapted, per its own metadata, from 4clojure ([4ever-clojure](https://github.com/oxalorg/4ever-clojure)).
- [kit/reference/SOURCES.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/reference/SOURCES.md) gives the details per exercise.

The mini-project seeds a few files from [Shared Memory](https://github.com/KanenasInGreece/Shared_Memory) (Apache-2.0) and [Shared Memory Monitor](https://github.com/KanenasInGreece/Shared_Memory_Monitor) (MIT); [kit/SOURCES.md](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/SOURCES.md) lists each with its modifications, and [kit/NOTICE](https://github.com/KanenasInGreece/a770-builder/blob/main/kit/NOTICE) carries the Apache notice. Everything else in the kit is this project's own, MIT.

## Running the kit

`qualify` and the ladder's task rung run the kit for you ([profiling.html](profiling.html#profiling-with-qualify)). To run it directly:

```text
bash harness/run_suite.sh <profile> [<seat>] [--stages s1,s2] [--reviewer <profile>] [--fresh] [--dry-run]
bash harness/run_suite.sh --model <gguf> --ctx <n> [--kv <type>] [--kv-v <type>] [--extra "<flags>"] [--timeout <s>]
bash harness/run_suite.sh --base-url URL --served-model-name NAME [--engine strata] --ctx <n>
```

The second form grades a model with no registry row yet under a temporary profile. The third uses a server that is already up; it refuses `--reviewer`, which would stop that server. `--stages` selects stages and reference exercises by id or by the prefix before the first dash.

- **The seat.** The default seat is `$A770B_DATA/kit-seat`. An existing non-empty seat path is refused. `--fresh` replaces it only when the harness can prove it created that directory itself, from a provenance record kept outside the seat and a matching marker inside the seat's `.git`. Otherwise pick a new path or move the directory aside.
- **The toolchain.** The stages need system `node`, `cmake`, `make` and `g++` on the host, plus Python with the warm `uv` cache (see [running.html](running.html#install)). A Node version manager under your home directory is not what the sandbox sees. Nothing is installed inside the sandbox. Builds reach the served model through the bridge; grading runs offline with the warmed toolchain. The sandbox profile already allows `node --test`, `node --check`, `g++`, `cmake` and `uv run`; the C++ stage's specification adds `make -C cpp`.
- **Self-test.** `A770B_UV_CACHE=<warm cache> bash tests/kit_selftest.sh` proves the kit inside the real sandbox: the toolchain is found, every stage's shipped stub fails its grader, every reference solution passes it, and every reference exercise's public grader passes over its own solution. It skips, and says so, without `bwrap` or the warm cache.
- **Results.** Each run writes `results/<profile>-suite-<date>.json` under `A770B_DATA`. Use the text report, `python3 harness/suite_report.py <results.json>`, to inspect any run, including a selected or interrupted one: it prints a per-stage table and the contamination pairs. For registry totals, use `--json` on a completed full-suite result; it prints the totals a profile's `suite` field takes, plus the delivered speed, and refuses (exit `3`) a run that was selected with `--stages` or did not complete. Keep partial results as diagnostic evidence.
- **Request figures.** A row's `requests` object (largest prompt, largest reply, replies stopped at the length limit, delivered rates) is taken from counted stages only, so a reference exercise can use a larger prompt than the row records. The delivered speed under `speed` covers every stage that ran. A direct run of a registry profile writes `requests` into the profiles file (`A770B_PROFILES_FILE`) when that file is writable; `qualify` works on a copy.

## What a pass does not tell you

- **Passing means every counted stage.** A profile clears the bar at 80% of its counted stages. With three counted stages, that means all three.
- **A pass covers the graders' checks, not every intent of the brief.** The calling agent or a person still reads a patch before trusting it.
- **Reviewer scores are commentary**, from one rubric and one reviewer model. A different reviewer is a different measurement.
- **The suite has no public counterpart.** Its results compare only with other rows measured on the same instrument.
- **Speed during the suite is not a benchmark.** The delivered speed includes a real run's contention and sits beside the llama-benchy number, never in its place.
- **One run is one attempt** on one card, build and engine.

## kit_version and comparability

`kit/suite.json` names the suite (`SUITE-1`) and its `kit_version`. A row measured on the kit records its instrument as `<suite>@<kit_version>`; the current kit is `SUITE-1@2`. `kit_version` changes when the tests or the task texts change, not when the product version does. A stage that every row passes, or every row fails, is replaced at the next revision.

A result keeps the instrument recorded when it ran, and a run that recorded none is not labelled with the current one. Rows measured on `SUITE-1@1` and on `SUITE-1@2` are not compared. Both can sit in one registry. Never relabel a finished row: after a kit change, rerun the profile before submitting it as the current version, and the new measurement replaces that profile's row.

Two results are comparable only when both `instrument` and `measured_on` (card, build, backend and engine) match exactly; `local-build.sh profiles` lists such rows under `comparable_with`. Rows measured on the earlier `seat:` instrument are comparable only with each other.
