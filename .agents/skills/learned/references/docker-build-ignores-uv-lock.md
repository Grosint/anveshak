# Docker Build Ignores uv.lock

## When to load: editing a service Dockerfile, adding a Python dependency, or an image that worked yesterday failing after a rebuild

---

## The failure

The service Dockerfiles ran `uv pip install --system .`.
That resolves the open ranges in each `pyproject.toml` (`spacy>=3.7`) against PyPI at build time.
It never reads `uv.lock`.

Every rebuild was therefore a fresh resolution.
On 2026-10-25 the analyst image differed from the lock in 61 packages and the api image in 46, so the test suite, which runs on the lock, never ran against what shipped.
The same rebuild pulled `preshed` 3.0.14, a release a few days old.
spaCy 3.8 then failed to load `en_core_web_md` with `OverflowError: Python int too large to convert to C ssize_t` in `Tokenizer._flush_specials`, and the analyse worker crash-looped.
Nothing in the repository had changed that touched spaCy.

## The pattern

Export the lock to a constraints file in the builder stage, and set the constraint in the environment before the first install:

```dockerfile
COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock /workspace/
RUN uv export --project /workspace --frozen --no-dev --all-packages --all-extras \
        --no-emit-workspace --no-hashes --output-file /workspace/constraints.txt
ENV UV_CONSTRAINT=/workspace/constraints.txt \
    PIP_CONSTRAINT=/workspace/constraints.txt
```

- `UV_CONSTRAINT` binds every `uv pip install` in the stage, including lines added later, so nobody has to remember a flag.
- `PIP_CONSTRAINT` binds what still goes through pip, such as `python -m spacy download`.
- `--all-extras` matters: a package only an extra pulls in is otherwise missing from the file, and so unconstrained.
- Pin the uv image to a version. `uv:latest` can read the same lock differently.
- torch comes from the CPU index with `--no-deps`. The lock pins `torch==2.14.1`, and `2.14.1+cpu` satisfies it under PEP 440 local-version rules. Its dependencies then come from PyPI under the constraints, because the CPU index does not carry every version the lock pins.

## Anti-patterns

- Naming a package on the install line (`uv pip install . onnxscript`) instead of declaring it in a `pyproject.toml`. The lock never sees it, so it drifts while everything else is held. Use an optional extra when the host venv must not get it.
- Fixing one breaking release with a pin such as `preshed!=3.0.14`. The next release breaks the next build.
- Letting the lock go stale because images do not read it. torch sat at 2.3.1 in the lock while every image ran 2.14.

## Enforcement

`tests/unit/test_dockerfile_dependency_lock.py` fails when a Python Dockerfile does not copy `uv.lock`, does not export it with extras, sets the constraints after the first install, installs a package by name, or uses an unpinned uv image.
