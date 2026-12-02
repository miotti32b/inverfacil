"""Catalogo sugerido de productos para el asistente de bienvenida del ERP PyMEs.

Rubro: polleria, huevos, pescados, congelados y elaborados caseros (Caseritas y similares).
Cada producto: (nombre, unidad de venta) con unidad "kg" o "u".
La duena tilda lo que vende; lo que falte lo agrega a mano. Los precios los carga ella.
"""

CATALOG = [
    ("Pollo fresco", [
        ("Pollo entero", "kg"),
        ("Pollo trozado", "kg"),
        ("Pechuga fresca", "kg"),
        ("Pechuga deshuesada (filet)", "kg"),
        ("Suprema", "kg"),
        ("Pata muslo", "kg"),
        ("Muslo deshuesado", "kg"),
        ("Patitas (pata sola)", "kg"),
        ("Alitas", "kg"),
        ("Cuarto trasero", "kg"),
        ("Pechuga en cubos", "kg"),
        ("Pollo para wok (tiras)", "kg"),
        ("Carcasa", "kg"),
        ("Higado de pollo", "kg"),
        ("Corazones de pollo", "kg"),
        ("Menudos", "kg"),
    ]),
    ("Huevos", [
        ("Maple de huevos x30", "u"),
        ("Maple de huevos de color x30", "u"),
        ("Maple de huevos grandes x30", "u"),
        ("Docena de huevos", "u"),
        ("Media docena de huevos", "u"),
        ("Huevos de campo (docena)", "u"),
        ("Huevos de codorniz (docena)", "u"),
    ]),
    ("Elaborados de pollo", [
        ("Milanesas de pollo", "kg"),
        ("Milanesas de pollo con avena", "kg"),
        ("Milanesas de pollo sin TACC", "kg"),
        ("Milanesas de pollo rellenas", "u"),
        ("Milanesas napolitanas de pollo", "u"),
        ("Suprema rellena", "u"),
        ("Suprema a la Maryland", "u"),
        ("Nuggets de pollo", "kg"),
        ("Bastoncitos de pollo", "kg"),
        ("Bocaditos de pollo", "kg"),
        ("Hamburguesas de pollo", "u"),
        ("Medallones de pollo", "u"),
        ("Arrollado de pollo", "kg"),
        ("Brochettes de pollo", "u"),
        ("Pollo marinado", "kg"),
        ("Alitas adobadas", "kg"),
        ("Croquetas de pollo", "kg"),
        ("Empanadas de pollo (docena)", "u"),
    ]),
    ("Hamburguesas y medallones de verdura", [
        ("Hamburguesas de espinaca y pechuga", "u"),
        ("Hamburguesas de calabaza, morron y pollo", "u"),
        ("Medallones de espinaca", "u"),
        ("Medallones de calabaza", "u"),
        ("Medallones de brocoli", "u"),
        ("Medallones de acelga", "u"),
        ("Medallones de lentejas", "u"),
        ("Medallones de garbanzos", "u"),
        ("Medallones de quinoa", "u"),
        ("Medallones de zanahoria y queso", "u"),
        ("Bocaditos de acelga", "kg"),
        ("Bunuelos de acelga", "kg"),
        ("Croquetas de papa", "kg"),
        ("Milanesas de berenjena", "kg"),
        ("Milanesas de soja", "kg"),
        ("Milanesas de zapallito", "kg"),
    ]),
    ("Elaborados de carne", [
        ("Milanesas de carne", "kg"),
        ("Milanesas de nalga", "kg"),
        ("Milanesas de cerdo", "kg"),
        ("Hamburguesas caseras de carne", "u"),
        ("Albondigas", "kg"),
        ("Matambre arrollado", "kg"),
        ("Carne picada especial", "kg"),
    ]),
    ("Pescados y mariscos", [
        ("Filet de merluza", "kg"),
        ("Filet de merluza rebozado", "kg"),
        ("Medallones de merluza", "u"),
        ("Bastoncitos de pescado", "kg"),
        ("Hamburguesas de pescado", "u"),
        ("Filet de abadejo", "kg"),
        ("Filet de pollo de mar", "kg"),
        ("Filet de lenguado", "kg"),
        ("Salmon rosado", "kg"),
        ("Rabas", "kg"),
        ("Langostinos", "kg"),
        ("Kanikama", "kg"),
    ]),
    ("Congelados", [
        ("Papas congeladas", "kg"),
        ("Papas baston", "kg"),
        ("Papas noisette", "kg"),
        ("Papas smile", "kg"),
        ("Papas rusticas", "kg"),
        ("Bastones de muzzarella", "kg"),
        ("Aros de cebolla", "kg"),
        ("Vegetales mix congelados", "kg"),
        ("Espinaca congelada", "kg"),
        ("Choclo congelado", "kg"),
        ("Arvejas congeladas", "kg"),
        ("Brocoli congelado", "kg"),
        ("Empanadas congeladas (docena)", "u"),
        ("Tapas de empanadas", "u"),
        ("Tapas de tarta", "u"),
        ("Prepizzas", "u"),
        ("Pizza congelada", "u"),
        ("Noquis caseros", "kg"),
        ("Ravioles caseros", "u"),
    ]),
    ("Combos y otros", [
        ("Combo pata muslo + maple", "u"),
        ("Combo familiar", "u"),
        ("Combo milanesas + papas", "u"),
        ("Pan rallado", "kg"),
        ("Rebozador", "kg"),
    ]),
]


def catalog_names():
    return {name.lower() for _, items in CATALOG for name, _ in items}


def lookup():
    """nombre en minusculas -> unidad."""
    return {name.lower(): unit for _, items in CATALOG for name, unit in items}


# Grupos que normalmente se compran hechos y se revenden (llevan stock y costo por compra).
RESALE_GROUPS = {"Pollo fresco", "Huevos", "Pescados y mariscos", "Congelados"}


def kind_lookup():
    """nombre en minusculas -> 'reventa' o 'propia'."""
    return {
        name.lower(): ("reventa" if group in RESALE_GROUPS else "propia")
        for group, items in CATALOG for name, _ in items
    }
