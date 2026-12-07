# Python API reference

The API reference is generated from Python docstrings with Sphinx. It covers the
`strength_coach` package and the repository's `tools` scripts, including private
modules and members so implementation details remain discoverable for maintainers.

Install the documentation dependencies and build the reference locally:

```bash
.venv/bin/python -m pip install -e '.[docs]'
.venv/bin/python tools/build_api_docs.py
```

The generated HTML is written to `dist/python-api/` and is not committed. The
Sphinx source stubs are regenerated under `docs/api/generated/` and are also
ignored by Git. Run `make api-docs` again after changing modules or docstrings.

Use descriptive docstrings to explain a declaration's purpose, important
inputs and outputs, and any non-obvious invariants or side effects. Keep
training policy and domain thresholds anchored in the canonical rules and
configuration rather than duplicating them in docstrings.
