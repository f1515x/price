from price_monitor.reporting.text import _display_width, _format_order_detail_lines

import argparse
import sys
from pathlib import Path
import requests
from contextlib import redirect_stdout
from decimal import Decimal, InvalidOperation, ROUND_DOWN, localcontext
from io import StringIO

from price_monitor.risk import allocation as amount_module
from price_monitor.clients.gate import get_contract_info


def normalize_contract_name(contract_name):
    """将 BTC、btc_usdt 等输入统一为 Gate.io 使用的 BTC_USDT。"""
    if not isinstance(contract_name, str):
        raise TypeError("交易品种必须是字符串")

    normalized = contract_name.strip().upper()
    if not normalized:
        raise ValueError("交易品种不能为空")
    return normalized if normalized.endswith("_USDT") else f"{normalized}_USDT"


def get_price_step(contract_name):
    """从 Gate 公开接口读取该合约真实的下单价格步长。"""
    return Decimal(get_contract_info(normalize_contract_name(contract_name))["order_price_round"])


def _action_from_structure(final_price, structure):
    if final_price is None:
        return None
    return "Open Short" if str(structure["weak_type"]).lower() == "high" else "Open Long"


def _get_price_and_action(contract_name):
    """获取挂单价格以及开仓方向，保证两者来自同一次行情分析。"""
    from price_monitor.strategy import signals as price_module

    base_asset = contract_name.removesuffix("_USDT")
    final_price, structure, _ = price_module.analyze_details(base_asset, 50)
    return final_price, _action_from_structure(final_price, structure)


def getprice(contract_name=None):
    """获取当前交易品种的 FINAL_PRICE。

    ``price.analyze()`` 在没有潜在交易机会时会返回 ``None``。
    """
    contract_name = normalize_contract_name(contract_name) if contract_name else contract()
    final_price, _ = _get_price_and_action(contract_name)
    return final_price

def contract():
    """请求用户输入币种简称，并返回 Gate.io 的 USDT 合约名称。"""
    default_symbol = amount_module.DEFAULT_CONTRACT.removesuffix("_USDT")
    value = input(
        f"请输入交易品种（默认 {default_symbol}，如 CL/BTC/ETH）: "
    ).strip().upper()
    return normalize_contract_name(value or default_symbol)


def get_max_leverage(session, contract_name):
    """通过公开合约信息接口取得合约最大杠杆。"""
    return amount_module.get_max_leverage(session, contract_name)


def amount(contract_name=None, *, max_leverage=None):
    """计算指定交易品种的建议仓位价值（最大开仓价值的 1%）。"""
    contract_name = normalize_contract_name(contract_name) if contract_name else contract()

    with requests.Session() as session:
        if max_leverage is None:
            max_leverage = get_max_leverage(session, contract_name)
        available_margin = amount_module.get_total_available_margin(session)

    max_open = amount_module.compute_max_open(
        available_margin,
        max_leverage,
        amount_module.FEE_RATE,
    )
    suggested_position = amount_module.amount(max_open)

    return suggested_position

def getquanto_multiplier(contract_name=None, session=None):
    """从 Gate 公开接口读取对应合约乘数。"""
    contract_name = normalize_contract_name(contract_name or contract())
    return get_contract_info(contract_name, session)["quanto_multiplier"]


def getorder_price_round(contract_name=None, session=None):
    """从 Gate 公开接口读取对应合约的订单价格步长。"""
    contract_name = normalize_contract_name(contract_name or contract())
    return get_contract_info(contract_name, session)["order_price_round"]


def size(contract_name=None, *, _analysis=None):
    """计算下单张数；做空返回负整数，做多返回正整数。

    没有潜在交易机会（即未取得 FINAL_PRICE）时返回 ``None``。张数向零
    取整，确保实际仓位价值不会超过建议仓位价值。
    """
    contract_name = normalize_contract_name(contract_name) if contract_name else contract()
    if _analysis is not None:
        final_price, action = _analysis
    else:
        final_price, action = _get_price_and_action(contract_name)
    if final_price is None:
        return None

    contract_info = get_contract_info(contract_name)
    quanto_multiplier = contract_info["quanto_multiplier"]
    order_price_round = contract_info["order_price_round"]
    suggested_amount = amount(
        contract_name, max_leverage=int(Decimal(contract_info["leverage_max"])),
    )

    try:
        amount_value = Decimal(str(suggested_amount))
        multiplier_value = Decimal(str(quanto_multiplier))
        price_value = Decimal(str(final_price))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("amount、quanto_multiplier 和 price 必须是有效数字") from exc

    if not all(
        value.is_finite()
        for value in (amount_value, multiplier_value, price_value)
    ):
        raise ValueError("amount、quanto_multiplier 和 price 必须是有限数字")
    if amount_value < 0:
        raise ValueError("建议仓位价值不能为负数")
    if multiplier_value <= 0 or price_value <= 0:
        raise ValueError("quanto_multiplier 和 price 必须大于 0")

    price_step = Decimal(order_price_round)
    # quantize alone only sets decimal places; division also honors ticks such as 0.25.
    with localcontext() as context:
        inputs = (amount_value, multiplier_value, price_value, price_step)
        context.prec = max(28, sum(len(v.as_tuple().digits) + abs(v.as_tuple().exponent)
                                   for v in inputs) + 10)
        display_price = (price_value / price_step).to_integral_value(rounding=ROUND_DOWN) * price_step
        if display_price <= 0:
            raise ValueError("按下单步长处理后的价格必须大于 0")
        unsigned_size = int(amount_value / (multiplier_value * display_price))
    if unsigned_size == 0:
        print(
            f"跳过 {contract_name}: {action} FINAL_PRICE = {display_price:f}，"
            f"但建议仓位价值 {amount_value} U 小于 1 张合约价值 "
            f"({multiplier_value * display_price:f} U)，计算张数为 0",
            file=sys.stderr,
        )
        return None

    order_size = -unsigned_size if action == "Open Short" else unsigned_size
    amount_valu = -amount_value if action == "Open Short" else amount_value

    direction_icon = "📉" if action == "Open Short" else "📈"
    order_details = (
        ("✨", "contract", contract_name),
        ("💰", "activation_price   ", f"{display_price:f} USDT"),
        (direction_icon, "side      ", action),
        ("📦", "amount    ", f"{order_size} Contracts"),
        ("📦", "value    ", f"{amount_valu} U"),
        ("🔢", "quanto_multiplier", quanto_multiplier),
        ("🔢", "order_price_round", order_price_round),
    )
    print("\n🚀 ====== Order Alert ======")
    for line in _format_order_detail_lines(order_details):
        print(line)
    print("   ======================\n")
    return order_size

def main(argv=None):
    parser = argparse.ArgumentParser(description="计算合约下单张数")
    parser.add_argument(
        "contracts",
        nargs="*",
        help="交易品种，例如 BTC ETH；不传参数时使用交互输入",
    )
    parser.add_argument(
        "--signals-file",
        type=Path,
        default=None,
        help="可选：将同一次分析的信号报告同步写入指定文件（如 reports/signals.txt）",
    )
    parser.add_argument(
        "-s", "--swing-length",
        type=int,
        default=50,
        help="SMC 摆动高低点周期，默认 50",
    )
    args = parser.parse_args(argv)
    if args.swing_length < 1:
        parser.error("--swing-length 必须大于 0")

    contracts = args.contracts or [None]
    failed = False
    signals_blocks = []
    signals_module = None
    if args.signals_file is not None:
        from price_monitor.strategy import signals as signals_module

    for raw_contract in contracts:
        try:
            analysis = None
            if args.signals_file is not None:
                contract_name = normalize_contract_name(raw_contract) if raw_contract else contract()
                base_asset = contract_name.removesuffix("_USDT")
                try:
                    final_price, structure, report_text = signals_module.analyze_details(
                        base_asset, args.swing_length,
                    )
                    signals_blocks.append(f"===== {base_asset} =====\n{report_text}")
                except Exception as exc:
                    failed = True
                    signals_blocks.append(f"===== {base_asset} =====\n处理失败：{exc}")
                    print(f"执行失败: {exc}", file=sys.stderr)
                    continue
                analysis = (final_price, _action_from_structure(final_price, structure))
                order_size = size(contract_name, _analysis=analysis)
            else:
                order_size = size(raw_contract)

            if order_size is None:
                print("none")
        except (requests.RequestException, RuntimeError, TypeError, ValueError) as exc:
            failed = True
            print(f"执行失败: {exc}", file=sys.stderr)

    if args.signals_file is not None:
        args.signals_file.parent.mkdir(parents=True, exist_ok=True)
        content = "\n\n".join(signals_blocks) + ("\n" if signals_blocks else "")
        args.signals_file.write_text(content, encoding="utf-8")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
