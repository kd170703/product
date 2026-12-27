"""Named series own separate codes so legacy observations keep their original meaning."""

CARDS_PROFILE = "cbr-issued-moscow-v1"
FNS_PROFILE = "fns-social-simplified-moscow-v1"
DEPOSITS_CODE = "statistics-1b7998ed9bdc00979be2"

CARDS = {
    "total": (
        "cbr_cards_moscow_all",
        "Выпущенные банковские карты, всего",
        "Расчётные и кредитные карты по месту нахождения клиента на отчётную дату. "
        "У одного человека может быть несколько карт. Итог уже включает оба вида карт.",
    ),
    "debit": (
        "cbr_cards_moscow_debit",
        "Расчётные карты в составе выпущенных",
        "Расчётные карты в составе общего числа выпущенных карт на отчётную дату.",
    ),
    "credit": (
        "cbr_cards_moscow_credit",
        "Кредитные карты в составе выпущенных",
        "Кредитные карты в составе общего числа выпущенных карт на отчётную дату.",
    ),
}
FNS = (
    "fns_social_moscow_simplified",
    "Получатели социальных налоговых вычетов в упрощённом порядке",
    "Число налогоплательщиков, которым предоставлен социальный вычет в упрощённом порядке "
    "за налоговый год. Форма 5-ДДК, строка 3050. Учитывается только этот способ получения вычета.",
)

# The breakdown of issued cards is deliberately omitted here. The first
# figure already includes debit and credit cards.
OVERVIEW = {
    CARDS["total"][0]: ("cbr_cards", "Выпущенные карты, всего"),
    DEPOSITS_CODE: ("cbr_deposits", "Вклады физлиц без счетов эскроу"),
    FNS[0]: ("fns_social", "Получатели социальных вычетов в упрощённом порядке"),
}
