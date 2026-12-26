# cairosvg needs libcairo. On macOS, Homebrew installs it OUTSIDE the default
# dyld search path AND `uv run` drops DYLD_* (SIP strips it across the exec
# chain), so the docs render fails under `uv run`. Work around it by calling the
# venv python directly with DYLD_FALLBACK_LIBRARY_PATH pointed at Homebrew's
# cairo. On Linux (incl. CI), apt's libcairo2 is on a standard path and
# `uv run python` works. Run `uv sync --group docs` first so `.venv` exists.
UNAME_S := $(shell uname -s)
ifeq ($(UNAME_S),Darwin)
  CAIRO_PREFIX := $(shell brew --prefix cairo 2>/dev/null)
  DOCS_PY := DYLD_FALLBACK_LIBRARY_PATH=$(CAIRO_PREFIX)/lib ./.venv/bin/python
else
  DOCS_PY := uv run python
endif

.PHONY: help docs-hero docs-diagrams docs-opening docs-build docs-serve docs-check docs-test docs-wiki docs-package

help:
	@echo "docs-diagrams  render diagram masters -> SVG (site + committed) + PNG (committed)"
	@echo "docs-hero      render the README/site hero from the Carbon demo golden"
	@echo "docs-opening   stamp docs/opener.yaml into the README and docs/index.md"
	@echo "docs-build     render diagrams + site, then mkdocs --strict"
	@echo "docs-serve     render diagrams + site, then mkdocs serve"
	@echo "docs-check     verify diagrams + check_docs + mkdocs --strict"
	@echo "docs-test      run tests/docs, including the cairo raster tests"
	@echo "docs-wiki      render wiki + push_wiki --check (no network)"
	@echo "docs-package   regenerate PYPI.md from docs/package-readme.md"

docs-hero:
	$(DOCS_PY) -m scripts.docs.render_hero

docs-diagrams:
	$(DOCS_PY) -m scripts.docs.render_diagrams

docs-opening:
	$(DOCS_PY) -m scripts.docs.build_docs --opening

docs-build: docs-opening
	$(DOCS_PY) -m scripts.docs.render_hero
	$(DOCS_PY) -m scripts.docs.render_diagrams
	$(DOCS_PY) -m scripts.docs.build_docs --site
	uv run mkdocs build --strict

docs-serve: docs-opening
	$(DOCS_PY) -m scripts.docs.render_diagrams
	$(DOCS_PY) -m scripts.docs.build_docs --site
	uv run mkdocs serve

docs-check:
	$(DOCS_PY) -m scripts.docs.render_hero --check
	$(DOCS_PY) -m scripts.docs.render_diagrams --check
	$(DOCS_PY) -m scripts.docs.check_docs
	uv run mkdocs build --strict

# Same library path as docs-check: under `uv run` on macOS the cairo raster
# tests in tests/docs skip instead of running.
docs-test:
	$(DOCS_PY) -m pytest tests/docs

docs-package:
	$(DOCS_PY) -m scripts.docs.build_docs --package

docs-wiki: docs-opening
	$(DOCS_PY) -m scripts.docs.render_diagrams
	$(DOCS_PY) -m scripts.docs.build_docs --wiki
	$(DOCS_PY) -m scripts.docs.push_wiki --check
