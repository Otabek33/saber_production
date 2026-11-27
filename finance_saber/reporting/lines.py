"""The report lines to start from, and a suggested line for each cash-book category.

LINES follows the old workbook: its «Расходы» sheet (the expenses report the ОФР is built from) for
the order and grouping, and its «оборот» code list for the codes. A code missing from the list
(e.g. 13) didn't exist there either. Lines can be changed, added or switched off afterwards.
"""

import re

from .models import Section

S = Section
# (section, group, name, Excel code)
LINES = [
    # Production: in the cost of goods (no payroll here: all salaries are administrative, see S.ADMIN)
    (S.PRODUCTION, "Коммунальные", "Электроэнергия", 3),
    (S.PRODUCTION, "Коммунальные", "Газ", 4),
    (S.PRODUCTION, "Коммунальные", "Вода", 5),
    (S.PRODUCTION, "", "Махсус Транс", 6),
    (S.PRODUCTION, "", "Питание производство", None),
    (S.PRODUCTION, "Общие производственные расходы", "Токарно-фрезерные работы", 8),
    (S.PRODUCTION, "Общие производственные расходы", "Электро-механические работы", 9),
    (S.PRODUCTION, "Общие производственные расходы", "Коммуникационные и сантехнические работы", 10),
    (S.PRODUCTION, "Общие производственные расходы", "Замена масел, заправка кислорода", 11),
    (S.PRODUCTION, "Общие производственные расходы", "Замена комплектующих и запчастей ОС", 12),
    (S.PRODUCTION, "Общие производственные расходы", "Ремонт вспомогательных средств", None),
    (S.PRODUCTION, "Общие производственные расходы", "Вспомогательные принадлежности", 14),
    (S.PRODUCTION, "Общие производственные расходы", "Мелкие малярно-штукатурные работы", 15),
    (S.PRODUCTION, "", "Хозяйственные расходы", 16),
    (S.PRODUCTION, "", "Дорожные расходы, такси (цех)", None),
    (S.PRODUCTION, "", "Перевозка рабочих", 18),
    (S.PRODUCTION, "", "Бензин, солярка (цех)", 19),
    # Selling
    (S.SELLING, "", "Транспортные услуги по доставке", 21),
    (S.SELLING, "", "Бензин, солярка (реализация)", None),
    (S.SELLING, "", "Затаможка и транспортировка экспорт", 20),
    (S.SELLING, "", "Услуга логистики", None),
    (S.SELLING, "", "Гофра картон", None),
    (S.SELLING, "", "Премия конкурс", None),
    (S.SELLING, "", "Акции, промо, прочие расходы реализации", 22),
    # Administrative
    (S.ADMIN, "", "Интернет", 23),
    (S.ADMIN, "", "Телефон", 24),
    # Every salary is administrative here (none counted in the cost of goods): «Фин оборот» codes 1 and 2.
    (S.ADMIN, "Зарплата", "Зарплата", 1),
    (S.ADMIN, "Зарплата", "Налог с зарплаты", 2),
    (S.ADMIN, "", "Расходы на оргтехнику", 26),
    (S.ADMIN, "", "Банковские расходы", 28),
    (S.ADMIN, "", "Питание", 7),
    (S.ADMIN, "", "Расходы на машину", 29),
    (S.ADMIN, "", "Аренда", 30),
    (S.ADMIN, "", "Представительские расходы", 27),
    (S.ADMIN, "", "Услуги дизайнера", None),
    (S.ADMIN, "", "Перевод документов", 32),
    (S.ADMIN, "", "Медикаменты для рабочих", 41),
    (S.ADMIN, "Маркетинг", "Trade marketing (холодильники)", 34),
    (S.ADMIN, "Маркетинг", "Маркетинг", 35),
    (S.ADMIN, "Маркетинг", "Digital marketing", 36),
    (S.ADMIN, "Маркетинг", "Промо акция", None),
    (S.ADMIN, "", "Бухгалтерские услуги", 33),
    (S.ADMIN, "", "Программы (SmartUp и др.)", None),
    (S.ADMIN, "", "Мебель для офиса", 37),
    (S.ADMIN, "", "Сертификат", 31),
    (S.ADMIN, "", "Офисные расходы", 25),
    (S.ADMIN, "", "Дорожные расходы, такси", 17),
    # Other operating
    (S.OTHER, "", "Материальная помощь", 39),
    (S.OTHER, "", "Квартира", 40),
    (S.OTHER, "", "Худойи, байрам, хайрия", 42),
    (S.OTHER, "", "Командировочные расходы", 43),
    (S.OTHER, "", "Премия", 44),
    (S.OTHER, "", "Ретробонус", 45),
    (S.OTHER, "", "Амортизация", None),
    (S.OTHER, "", "Услуги", 46),
    (S.OTHER, "", "Отход, брак", None),
    (S.OTHER, "", "Прочие операционные расходы", 38),
    # Financial
    (S.FINANCIAL, "", "Курсовые разницы", None),
    (S.FINANCIAL, "", "Финансовые потери", 49),
    (S.FINANCIAL, "", "Транзитные расходы", 50),
    (S.FINANCIAL, "", "Прочие потери", None),
    # Taxes
    (S.TAX, "", "НДС", 55),
    (S.TAX, "", "Акциз", 54),
    (S.TAX, "", "Налог на прибыль", 53),
    (S.TAX, "", "Налог на имущество", 51),
    (S.TAX, "", "Налог за воду и землю", 52),
    (S.TAX, "", "Другие налоги", 56),
    # Other income
    (S.OTHER_INCOME, "", "Приход от отходов", 74),
    (S.OTHER_INCOME, "", "Прочие доходы", 75),
    (S.OTHER_INCOME, "", "Сахар (продажа)", 79),
    # Balance movements
    (S.PARTNERS, "", "Поступления от покупателей", 73),
    (S.PARTNERS, "", "Расчёты с компаниями группы", None),
    (S.SUPPLIERS, "Местные", "Предоплата за местное сырьё", 57),
    (S.SUPPLIERS, "Местные", "Приход местного сырья", 66),
    (S.SUPPLIERS, "Местные", "Транспорт местный", 69),
    (S.SUPPLIERS, "Импорт", "Ball Beverage Packaging", 58),
    (S.SUPPLIERS, "Импорт", "Казалпак", 59),
    (S.SUPPLIERS, "Импорт", "Dohler", 60),
    (S.SUPPLIERS, "Импорт", "Логистика Турции", 61),
    (S.SUPPLIERS, "Импорт", "Склад таможни", 62),
    (S.SUPPLIERS, "Импорт", "Декларант", 63),
    (S.SUPPLIERS, "Импорт", "Сертификат (импорт)", 64),
    (S.SUPPLIERS, "Импорт", "Запчасти (колип, станок, оборудование)", 65),
    (S.SUPPLIERS, "Импорт", "Таможенные расходы прочие", 67),
    (S.SUPPLIERS, "Импорт", "Транспорт импорт", 68),
    (S.EQUITY, "", "Сдано учредителям (дивиденд)", 80),
    (S.EQUITY, "", "Инвестиция", 76),
    (S.EQUITY, "", "Снято с нота, добавленный капитал", 78),
    (S.ASSETS, "", "Капитальные расходы, стройка", 47),
    (S.ASSETS, "", "Основные средства", 119),
    (S.LOANS, "", "Кредит", 48),
    (S.TRANSFER, "", "Конвертация", 70),
    (S.TRANSFER, "", "Обмен валюты", 71),
    (S.TRANSFER, "", "Переброска средств", 72),
    (S.TRANSFER, "", "Документы, обналичивание", 77),
    # «Дт-Кт прочие»: money with staff, the state and others that is no income or expense of the month
    (S.SETTLEMENTS, "", "Таможенные платежи по перечислению", 108),
    (S.SETTLEMENTS, "Зарплата", "Выплата зарплаты (ойлик)", 110),
    (S.SETTLEMENTS, "Зарплата", "Налоги с зарплаты (уплата)", 111),
    (S.SETTLEMENTS, "", "Сертификаты (оплата)", 112),
    (S.SETTLEMENTS, "", "Финансовый заём", 113),
    (S.SETTLEMENTS, "", "Биржа / офшор", 114),
    (S.SETTLEMENTS, "", "Долги сотрудников", 115),
    (S.SETTLEMENTS, "", "Другие местные", 122),
]

# A category whose words contain one of these goes to that line (by name). Checked in order.
HINTS = [
    ("дивиденд", "Сдано учредителям (дивиденд)"),
    ("обмен", "Обмен валюты"),
    ("переброск", "Переброска средств"),
    ("инкасс", "Переброска средств"),
    ("начальный остаток", None),
    ("корректировк", None),
    ("не распределено", None),
    ("месный продажа", "Поступления от покупателей"),
    ("местный продажа", "Поступления от покупателей"),
    ("продажа", "Поступления от покупателей"),
    ("приход розница", "Поступления от покупателей"),
    ("экспорт", "Поступления от покупателей"),
    ("взаиморасчеты с офис", "Расчёты с компаниями группы"),
    ("местные поставщики", "Приход местного сырья"),
    ("импорт транспорт", "Транспорт импорт"),
    ("логистика импорт", "Транспорт импорт"),
    ("импорт поставщики", "Поступления от покупателей"),  # by company (105.3 Турция): paid and returned net
    ("комисси", "Банковские расходы"),
    ("банк", "Банковские расходы"),
    ("питание", "Питание"),
    ("аренда", "Аренда"),
    ("командировк", "Командировочные расходы"),
    ("бонус", "Ретробонус"),
    ("маркетинг", "Маркетинг"),
    ("реклам", "Маркетинг"),
    ("зп", "Зарплата"),
    ("зарплат", "Зарплата"),
    ("гос бюджет", "Другие налоги"),
    ("налог", "Другие налоги"),
    ("топливо", "Бензин, солярка (реализация)"),
    ("бензин", "Бензин, солярка (реализация)"),
    ("такси", "Дорожные расходы, такси"),
    ("машин", "Расходы на машину"),
    ("ремонт", "Расходы на машину"),
    ("стоянка", "Транспортные услуги по доставке"),
    ("арава", "Транспортные услуги по доставке"),
    ("транспорт", "Транспортные услуги по доставке"),
    ("картридж", "Офисные расходы"),
    ("офис", "Офисные расходы"),
    ("брак", "Отход, брак"),
    ("финансов", "Финансовые потери"),
    ("click", "Услуги"),
    ("клик", "Услуги"),
    ("услуг", "Услуги"),
    ("карз", "Расчёты с компаниями группы"),
    ("долг", "Расчёты с компаниями группы"),
    ("прочие поступления", "Прочие доходы"),
    ("прочие", "Прочие операционные расходы"),
]


def words(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower().replace("ё", "е")).strip()


def suggest(category, lines_by_name: dict):
    """The suggested report line for a cash-book category, or None (left for a person to choose).

    The category's own name decides first, then its article's: «Дист расход › Стоянка» goes by
    «стоянка», «Питание › Прочие» by «питание».
    """
    for text in (words(category.name), words(category.article.name)):
        for hint, line_name in HINTS:
            if hint in text:
                if line_name is None:  # bookkeeping entries: no report line
                    return None
                if hint == "прочие" and text != words(category.article.name) and category.article.name:
                    break  # «Прочие» under an article: the article decides
                return lines_by_name.get(line_name)
    return None


# Counted as charged for the month, like the old workbook's «ПРОЧИЕ» column: payroll (FIS), taxes
# (Дт-Кт: VAT, excise…), depreciation and exchange differences. Money paid on them settles the charge.
ACCRUAL_LINES = {
    "Зарплата", "Налог с зарплаты",
    "Амортизация", "Курсовые разницы",
    "НДС", "Акциз", "Налог на прибыль", "Налог на имущество", "Налог за воду и землю", "Другие налоги",
}  # fmt: skip
