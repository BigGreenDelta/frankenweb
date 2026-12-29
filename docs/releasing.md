# Releasing

Merging a pull request that adds a new version to [CHANGELOG.md](../CHANGELOG.md) is the
whole release. Nobody creates tags, releases or images by hand.

## In a pull request

A change that people who run the image would notice needs a changelog entry: something
new, fixed or different in what the router does, needs or ships. Docs, tests, CI and
refactoring need none.

1. Look at the top version in `CHANGELOG.md`. If its [release](https://github.com/BigGreenDelta/frankenweb/releases)
   does not exist yet, add your lines to it. If it does, add a new version above it.
2. Pick the number: the last one goes up for fixes (`0.2.0` to `0.2.1`), the middle one
   for something new or a change people have to act on (`0.2.1` to `0.3.0`).
3. Put the same number in `src/frankenweb/__init__.py`. It is the only other place.
4. Write for people who use Frankenweb, in plain words, under `### New`, `### Fixed` or
   `### Changed`. End each entry with its pull request:

   ```
   - Reads the comments of Printables models.
     ([#175](https://github.com/BigGreenDelta/frankenweb/pull/175))
   ```

   The number is known once the pull request is open, so add the link then.

`uv run python scripts/release.py check` finds mistakes. CI runs it too, and fails when
lines are added to a version that is already released.

## After the merge

The [image workflow](../.github/workflows/image.yml) builds the image and tests it. If the
top version has no tag yet and the tests passed, a second job:

1. pushes that same image, not a second build, to `ghcr.io/biggreendelta/frankenweb` as
   the version and as `latest`;
2. creates the tag and the GitHub Release `vX.Y.Z`, with the changelog text, the image
   digest and the pull command;
3. attaches `deploy/compose.yaml` of that commit to the release as `compose.yaml`, unchanged.
   The quick start downloads it from there. It is the same command as step 2: `gh` uploads
   the file to a draft and publishes the release only after that.

Otherwise nothing is published.

- **Several merges in a row give one release.** A newer push replaces an older build. A
  publish that has started always finishes.
- The release text covers every version above the last released one, under the newest
  number.
- Pull requests rehearse the push against a local registry and show the release text in
  the run summary. Only the login to ghcr.io and the release itself are left out.

## When something goes wrong

- **The publish job failed.** Run the failed job again within 7 days, or merge the next
  change: the version still has no tag, so the next run publishes it. Re-run only the
  newest run on `main`. An older one would publish older code under that number.
  A re-run cannot work when `main` has moved on and the failed run's commit changed
  workflow files: GitHub answers 403. The next merge that builds the image then publishes
  the version.
  If a draft of that version was left behind, delete it.
- **Lines were merged into a version that was released a moment before.** The `tests`
  job on `main` turns red. Move the lines to a new version.
- **The image asks for a login.** GitHub makes a new package private. An owner makes it
  public once, after the first release: package page, *Package settings*, *Change
  visibility*. The publish job warns until then.

## What the image may contain

The image is public, so it holds only what may be passed on: Debian packages from `main`,
CPython, uv, mise and this project. The 1Password program `op` is closed source. The
launcher downloads it on the first start with `FW_OP_CONNECT_HOST` set
([sessions](sessions.md#the-1password-program)). To move to another version of it, change the
three pins in `src/frankenweb/optool.py`.

A new version number alone keeps the page cache, and `engines.lock` does not change.
Like any change to the code it makes a new core wheel, so `fw engines sync` builds one new
generation: the core's environment again, while the interpreter, the browsers and the other
engines are reused.
