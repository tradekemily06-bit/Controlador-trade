"""Disabled legacy entrypoint: MT5 order_check is outside the current read-only mission.

The previous implementation initialized the terminal, selected a symbol and called
order_check(). Although order_check does not submit an order, it constructs and
validates a trade request. This mission permits no order workflow at all.
"""


def run_order_check(*args, **kwargs):
    raise RuntimeError(
        "MT5 order_check bloqueado: a missão atual permite somente leitura de dados."
    )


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
