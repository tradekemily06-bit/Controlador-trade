"""Disabled legacy entrypoint for the current read-only mission."""


def main() -> int:
    print("ORDER_CHECK=BLOCKED")
    print("REASON=MT5 está em modo somente leitura; nenhum terminal será inicializado.")
    print("MT5_INITIALIZED=False")
    print("ORDER_SUBMISSION=False")
    print("POSITION_MUTATION=False")
    print("REAL=False")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
