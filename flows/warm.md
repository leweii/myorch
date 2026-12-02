# warm

Builds a project's shared caches fresh from the latest base branch, so later runs do not download every dependency again. For a Core-NG project that is the Gradle dependency cache, the build cache and the Gradle distribution in `shared/<project>/gradle` on the volume; the steps of every run read them (`gradle-env.sh` in the template). How to warm is the project pack's `warm.sh`; a pack without one has nothing to warm, and the run says so.

```sh
uv run myorch run flows/warm.yaml --project <project>
myorch schedule add weekly-warm-<project> --flow warm --project <project> --cron '0 3 * * 0'
```

Console: choose the project, then the task **Warm caches**. It has no inputs.

<!-- flow-graph -->

## When to run it

- **On a new machine**, once per project, before the first development run. A new machine's shared caches are empty: every CI step then downloads all dependencies itself, and on a small host that alone can take longer than the step's time limit (2026-12-02, cookbook on a 2-CPU server: 2,844 downloads, still resolving after 15 minutes).
- **On a schedule**, weekly. A cache goes stale as the project's dependencies move on. A stale cache is never wrong: released versions do not change, and whatever is missing a build downloads into its own sandbox. It only gets slower, run by run. Each warm replaces the cache with one built from the current base branch, which also drops versions nothing uses any more.

## What each step does

| Step | What it does | Artifacts |
|---|---|---|
| `sync` | Clones the repository, checks out the latest base branch, initialises submodules ([`lib/sync-base.yaml`](lib/sync-base.yaml)) | `repo/` |
| `warm` | Runs `setup.sh` when there is one, then the pack's `warm.sh` from the repository root, with a 90-minute limit. Fails when `warm.sh` fails; the caches in use stay as they were | `docs/warm/warm.log`, `docs/warm/result.json` |

## The warm.sh convention

- Runs from the repository root, in a sandbox with the `dev-write` profile: the project's package registries, no GitHub. The project's `shared:` directories are mounted read-write under `/sandbox/workspace/shared/`.
- Builds the new cache next to the one in use and switches over only at the end, so the steps of other runs that read the cache meanwhile are not disturbed, and a failed warm leaves the old cache in place.
- May write `$WARM_OUT/result.json` with a one-line `summary`. Exit code 0 means warmed.

### Core-NG (`_templates/core-ng/warm.sh`)

- A fresh Gradle user home `shared/gradle/gen-<time>/`, with the sandboxes' Gradle settings but no read-only cache, so nothing stale is carried over: `./gradlew build -x test` resolves and compiles everything (main and test code, plugins, the Checkstyle, PMD and SpotBugs tools) without running tests, and fills the build cache.
- Lock files are removed (a read-only dependency cache must have none), then `shared/gradle/caches` and `shared/gradle/wrapper` are switched to the new generation in one rename each (symlinks). The previous generation is kept for builds that started before the switch; older ones are deleted. A cache that is a plain directory (copied in by hand, or from before generations) becomes the oldest generation.
- Build failures on the base branch do not fail the warm: what was downloaded is kept. No downloaded dependencies at all fails it.
- Space: two generations, each roughly the size of one full build's cache (cookbook: about 2 GB).
