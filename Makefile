.PHONY: help install install-dev test test-quick test-verbose lint format typecheck clean build docker-build docker-run docker-proxy docker-stop docker-cleanup test-mut test-mut-ci version

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

install:  ## Install tokenade
	pip install -e .

install-dev:  ## Install with dev dependencies
	pip install -e ".[dev]"
	playwright install chromium --with-deps

test:  ## Run all tests
	python -m pytest tokenade/tests tests -q

test-quick:  ## Run tests without slow/network tests
	python -m pytest tokenade/tests tests -q -m "not slow and not network"

test-verbose:  ## Run tests with verbose output
	python -m pytest tokenade/tests tests -v --tb=short

test-mut:  ## Mutation tests (small high-value slice — prefer over coverage chase)
	@echo "Mutating high-value modules only (see pyproject [tool.mutmut])"
	@command -v mutmut >/dev/null || pip install 'mutmut>=2.4.0,<3'
	mutmut run || true
	@echo "---"
	@mutmut results 2>/dev/null || true
	@echo "Surviving mutants: mutmut show <id> | mutmut html"

test-mut-ci:  ## Mutation tests fail if survivors (strict gate for CI later)
	@command -v mutmut >/dev/null || pip install 'mutmut>=2.4.0,<3'
	mutmut run
	@# Exit non-zero if any survived (mutmut results parse)
	@survived=$$(mutmut results 2>/dev/null | grep -c 'survived' || true); \
	 echo "survived_lines=$$survived"; \
	 mutmut results; \
	 if [ "$$survived" -gt 0 ]; then exit 1; fi

lint:  ## Run flake8 linting (matches CI ignore lists; flake8 ignores [tool.flake8] without flake8-pyproject)
	flake8 tokenade --max-line-length=120 --ignore=E501,W503,W293,E203,F541,F841,E306,E402,E226,E128,E127,E731,F401,E401
	flake8 tests --max-line-length=120 --ignore=E501,W503,W293,E203,F541,F841,E306,E402,E226,E128,E127,E731,F401,E401,E704

format:  ## Format code with black
	black tokenade

typecheck:  ## Run mypy type checking
	mypy tokenade --ignore-missing-imports

clean:  ## Clean build artifacts
	rm -rf build dist *.egg-info __pycache__ .pytest_cache .mypy_cache
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true

build:  ## Build distribution packages
	python -m build

docker-build:  ## Build Docker image
	docker build -t tokenade:latest .

docker-run:  ## Run tokenade in Docker
	docker run --rm -it \
		-v "$(CURDIR)/sessions:/home/tokenade/.tokenade/sessions" \
		tokenade:latest $(ARGS)

docker-proxy:  ## Run proxy in Docker (usage: make docker-proxy SESSION=foo.tokenade)
	@test -n "$(SESSION)" || { echo "Usage: make docker-proxy SESSION=foo.tokenade" >&2; exit 2; }
	docker run --rm -d \
		--name tokenade-proxy \
		-p 127.0.0.1:9222:9222 \
		-v "$(CURDIR)/sessions:/home/tokenade/.tokenade/sessions:ro" \
		tokenade:latest proxy --host 0.0.0.0 --port 9222 --no-open-browser -s "/home/tokenade/.tokenade/sessions/$(SESSION)"

docker-stop:  ## Stop Docker proxy container
	docker stop tokenade-proxy 2>/dev/null || true

docker-cleanup:  ## Remove all tokenade containers
	docker ps -a --filter "name=^/?tokenade" -q | xargs -r docker rm -f

version:  ## Show current version
	@python -c "import tokenade; print(tokenade.__version__)"
