"""Disabled legacy entrypoint: no MT5 position may be closed in this phase."""


def main() -> None:
    print("CLOSE=BLOCKED")
    print("REASON=MT5 DEMO está em modo somente leitura.")
    print("POSITION_MUTATION=False")
    print("REAL=False")


if __name__ == "__main__":
    main()
