.PHONY: test test-unit test-failure check-config preflight

test:
	uv run pytest

test-unit:
	uv run pytest tests/unit

test-failure:
	uv run pytest tests/failure

check-config:
	uv run vdh check-config

# Targets added in later phases (plan P1 task 6): serve (P2), simulate (P16), evidence (P14), image (P15).

serve:
	uv run vdh serve

preflight:
	./scripts/preflight.sh
