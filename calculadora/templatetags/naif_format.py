from decimal import Decimal, InvalidOperation

from django import template


register = template.Library()


def _whole_number(value):
    try:
        number = Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError):
        number = Decimal("0")
    return int(number.quantize(Decimal("1")))


@register.filter
def ars(value):
    return f"$ {_whole_number(value):,}".replace(",", ".")


@register.filter
def money(value, symbol="$"):
    return f"{symbol} {_whole_number(value):,}".replace(",", ".")


@register.filter
def whole(value):
    return f"{_whole_number(value):,}".replace(",", ".")


@register.filter
def qty(value):
    try:
        number = Decimal(str(value or 0)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        number = Decimal("0.00")
    integer, decimals = f"{number:,.2f}".split(".")
    decimals = decimals.rstrip("0")  # 37,00 -> 37 ; 1,50 -> 1,5
    integer = integer.replace(",", ".")
    return f"{integer},{decimals}" if decimals else integer


@register.filter
def pct(value):
    """Variacion porcentual con signo: +12% / -5%. Sin dato previo: guion."""
    if value is None or value == "":
        return "—"
    number = _whole_number(value)
    return f"+{number}%" if number > 0 else f"{number}%"



@register.filter
def get_item(mapping, key):
    try:
        return mapping.get(key)
    except AttributeError:
        return None


@register.filter
def get_month(months, number):
    """Nombre del mes a partir de la lista [(1, "Enero"), ...]."""
    return dict(months).get(number, "")


@register.filter
def plainqty(value):
    """Cantidad para precargar un input: sin separador de miles y con coma decimal (1500 / 1,2)."""
    try:
        number = Decimal(str(value or 0)).quantize(Decimal("0.001"))
    except (InvalidOperation, TypeError, ValueError):
        return ""
    text = f"{number:f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")
