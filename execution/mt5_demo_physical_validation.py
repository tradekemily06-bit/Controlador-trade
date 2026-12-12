"""Disabled legacy entrypoint.

The Controlador MT5 integration is read-only in the current safety phase.
This file is retained for compatibility with old operator instructions, but
it cannot initialize MT5, submit, close, or modify orders/positions.
"""


def main() -> int:
    print("VALIDATION=BLOCKED")
    print("REASON=MT5 DEMO está em modo somente leitura.")
    print("ORDER_SUBMISSION=False")
    print("POSITION_MUTATION=False")
    print("REAL=False")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
