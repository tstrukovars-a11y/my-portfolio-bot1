# inline_kb.py
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

# Подписи возврата держим здесь, а не переписываем в каждом экране: их два
# десятка, и раньше они были зашиты по-русски — англоязычный посетитель упирался
# в русскую кнопку на каждом шаге вглубь.
BACK_TEXTS = {"ru": "🔙 Назад", "en": "🔙 Back", "fr": "🔙 Retour", "he": "🔙 חזרה"}
BACK_ARROW = {"ru": "⇦ Назад", "en": "⇦ Back", "fr": "⇦ Retour", "he": "⇦ חזרה"}
BACK_SECTORS = {"ru": "🔙 Назад к секторам", "en": "🔙 Back to sectors",
                "fr": "🔙 Retour aux secteurs", "he": "🔙 חזרה למגזרים"}
HOME_TEXTS = {"ru": "⇦ В главное меню", "en": "⇦ Main menu",
              "fr": "⇦ Menu principal", "he": "⇦ לתפריט הראשי"}


def label(mapping: dict, lang: str) -> str:
    return mapping.get(lang, mapping["en"])

# Строка про данные — на самом первом экране, до того как человек начнёт
# пользоваться. Сказанное после первого десятка нажатий звучит как
# оправдание, а не как предупреждение.
language_menu = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang_ru"),
     InlineKeyboardButton(text="🇬🇧 English", callback_data="lang_en")],
    [InlineKeyboardButton(text="🇫🇷 Français", callback_data="lang_fr"),
     InlineKeyboardButton(text="🇮🇱 עברית", callback_data="lang_he")],
    [InlineKeyboardButton(text="🔒 Данные · Data", callback_data="privacy_open")]
])

# Ссылка на канал. Меню собирается синхронно и в базу сходить не может,
# поэтому значение кладётся сюда при старте и обновляется командой
# /channel. Пока пусто — кнопки просто нет.
CHANNEL_URL = ""

# Канал стоит первой строкой не из тщеславия: это единственная кнопка,
# которая уводит человека дальше бота и приводит завтра. Разделы никуда
# не денутся — их откроют и со второй позиции.
#
# Подписчику предлагать подписаться глупо, поэтому подпись меняется. Знать,
# подписан ли человек, бот может — этим занимается вызывающий код.
CHANNEL_TITLES = {
    "ru": "📣 Подписаться на журнал для бизнеса",
    "en": "📣 Subscribe to the business journal",
    "fr": "📣 S'abonner au journal business",
    "he": "📣 להירשם למגזין העסקי",
}
CHANNEL_TITLES_MEMBER = {
    "ru": "📣 Акцент — свежие публикации",
    "en": "📣 Aktsent — latest posts",
    "fr": "📣 Aktsent — dernières publications",
    "he": "📣 Aktsent — פרסומים אחרונים",
}


# Разделы, спрятанные владелицей. Держим в памяти, а не читаем базу на
# каждую отрисовку: меню рисуется на каждое нажатие, а список меняется
# раз в месяц. Значение подтягивается при старте и правится кнопкой
# (owner.py), поэтому в базу ходить незачем.
#
# Набор пустой по умолчанию: пока никто ничего не прятал, меню такое,
# каким было.
HIDDEN = set()

# Что вообще можно спрятать: callback → как называется для владелицы.
# Служебное и язык сюда не входят — их не прячут.
HIDEABLE = {
    "menu_sport": "🏆 Спорт и путешествия",
    "menu_creative": "🎨 Творчество",
    "menu_intellect": "🧠 Интеллект и карьера",
    "menu_claude": "🤖 Чат AI",
    "menu_game": "🎮 Интерактив",
    "menu_vpn": "🔌 Premium VPN",
    "menu_analytics": "📊 Бизнес-аналитика",
    "menu_profiles": "💼 Профили: HH & LinkedIn",
    "subs_open": "🔔 Что присылать лично",
}


def set_hidden(codes) -> None:
    """Заменить набор спрятанных разделов"""
    HIDDEN.clear()
    HIDDEN.update(c for c in codes if c in HIDEABLE)


def _visible(rows):
    """Выбросить строки спрятанных разделов.

    Строка остаётся, если в ней есть хоть одна не спрятанная кнопка:
    прячем раздел, а не ряд целиком.
    """
    out = []
    for row in rows:
        kept = [b for b in row if getattr(b, "callback_data", None) not in HIDDEN]
        if kept:
            out.append(kept)
    return out


def get_main_menu(lang, is_admin=False, subscribed=False):
    titles = {
        "ru": ["🏆 Спорт и путешествия", "🎨 Творчество", "🧠 Интеллект и карьера", "🤖 Чат AI", "💼 Профили: HH & LinkedIn", "🎮 Интерактив"],
        "en": ["🏆 Sports & Travel", "🎨 Creativity", "🧠 Intellect & Career", "🤖 AI Chat", "💼 Profiles: HH & LinkedIn", "🎮 Interactive"],
        "fr": ["🏆 Sport & Voyage", "🎨 Créativité", "🧠 Intellect & Carrière", "🤖 Chat IA", "💼 Profils : HH & LinkedIn", "🎮 Interactif"],
        "he": ["ספורט וטיולים 🏆", "יצירתיות 🎨", "אינטלקט וקריירה 🧠", "צ'אט AI 🤖", "פרופילים: HH & LinkedIn 💼", "אינטראקטיבי 🎮"]
    }
    m = titles.get(lang, titles["en"])
    # Тексты для кнопки VPN на 4 языках
    vpn_titles = {
        "ru": "🔌 Premium VPN",
        "en": "🔌 Premium VPN Service",
        "fr": "🔌 Service VPN Premium",
        "he": "🔌 שירות VPN פרימיום"
    }
    v_title = vpn_titles.get(lang, vpn_titles["en"])

    # Тексты для кнопки аналитики на 4 языках
    analytics_titles = {
        "ru": "📊 Бизнес-аналитика (Real-Time)",
        "en": "📊 Business Analytics (Real-Time)",
        "fr": "📊 Analyses Commerciales",
        "he": "📊 אנליטיקה עסקית"
    }
    a_title = analytics_titles.get(lang, analytics_titles["en"])

    rows = []
    if CHANNEL_URL:
        titles = CHANNEL_TITLES_MEMBER if subscribed else CHANNEL_TITLES
        rows.append([InlineKeyboardButton(
            text=titles.get(lang, titles["en"]), url=CHANNEL_URL)])

    rows += [
        [InlineKeyboardButton(text=m[0], callback_data="menu_sport")],
        [InlineKeyboardButton(text=m[1], callback_data="menu_creative")],
        [InlineKeyboardButton(text=m[2], callback_data="menu_intellect")],
        [InlineKeyboardButton(text=m[3], callback_data="menu_claude")],
        [InlineKeyboardButton(text=m[5], callback_data="menu_game")],
        [InlineKeyboardButton(text=v_title, callback_data="menu_vpn")],
        [InlineKeyboardButton(text=a_title, callback_data="menu_analytics")],
    ]
    # Профили идут последними: это визитная карточка для тех, кто уже
    # заинтересовался, а не то, с чего начинают знакомство с ботом.
    rows.append([InlineKeyboardButton(text=m[4], callback_data="menu_profiles")])
    # Подписка на отдельные блоки: человеку из девяти выпусков в день
    # интересны один-два, и выбирать он должен сам.
    rows.append([InlineKeyboardButton(
        text=("🔔 Что присылать лично" if lang == "ru"
              else "🔔 Personal updates"), callback_data="subs_open")])

    # Спрятанное владелицей убираем здесь, до служебной кнопки: её
    # прятать нельзя, иначе до настроек будет не добраться.
    rows = _visible(rows)

    # Служебная кнопка рисуется только владельцу бота
    if is_admin:
        rows.append([InlineKeyboardButton(text=("🛠 Служебное" if lang == "ru" else "🛠 Admin"), callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def get_sport_menu(lang):
    titles = {
        "ru": ["🌍 Путешествия", "🎾 Большой теннис", "🏇 Конный спорт", "🏌 Гольф", "🥎 Падел", "🏓 Настольный теннис", "📰 Новости", "⇦ В главное меню"],
        "en": ["🌍 Travel", "🎾 Tennis", "🏇 Equestrian", "🏌 Golf", "🥎 Padel", "🏓 Table Tennis", "📰 News", "⇦ Main Menu"],
        "fr": ["🌍 Voyage", "🎾 Tennis", "🏇 Équitation", "🏌 Golf", "🥎 Padel", "🏓 Tennis de Table", "📰 Actualités", "⇦ Menu Principal"],
        "he": ["נסיעות 🌍", "טניס 🎾", "רכיבה על סוסים 🏇", "גולף 🏌", "פאדל 🥎", "טניס שולחן 🏓", "חדשות 📰", "⇦ לתפריט הראשי"]
    }
    m = titles.get(lang, titles["en"])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=m[0], callback_data="sport_travel")],
        [InlineKeyboardButton(text=m[1], callback_data="sport_tennis")],
        [InlineKeyboardButton(text=m[2], callback_data="sport_horse")],
        [InlineKeyboardButton(text=m[3], callback_data="sport_golf")],
        [InlineKeyboardButton(text=m[4], callback_data="sport_padel")],
        [InlineKeyboardButton(text=m[5], callback_data="sport_table_tennis")],
        [InlineKeyboardButton(text=m[6], callback_data="sport_news")],
        [InlineKeyboardButton(text=m[7], callback_data="go_home")]
    ])

def get_music_main_menu(lang):
    titles = {
        "ru": {"perf": "🎹 Мой репертуар", "comp": "📜 Топ-10 композиторов", "back": "🔙 Назад"},
        "en": {"perf": "🎹 My Repertoire", "comp": "📜 Top 10 Composers", "back": "🔙 Back"},
        "fr": {"perf": "🎹 Mon Répertoire", "comp": "📜 Top 10", "back": "🔙 Retour"},
        "he": {"perf": "רפרטואר הביצוע שלי 🎹", "comp": "טופ 10 מלחינים 📜", "back": "חזרה 🔙"}
    }
    t = titles.get(lang, titles["en"])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["perf"], callback_data="music_my_perf")],
        [InlineKeyboardButton(text=t["comp"], callback_data="music_composers_hub")],
        [InlineKeyboardButton(text=t["back"], callback_data="menu_creative")]
    ])

def get_music_back_button(lang, target_callback="creative_music"):
    back_texts = {"ru": "⇦ Назад", "en": "⇦ Back", "fr": "⇦ Retour", "he": "⇦ חזרה"}
    text = back_texts.get(lang, back_texts["en"])
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=target_callback)]])

def get_travel_main_menu(lang):
    # «География визитов» и «Travel Toolkit» были статичными текстами без
    # действия — их место заняли связь и отели: то, что человек ищет
    # перед поездкой и не находит собранным в одном месте.
    sim = "📶 Связь в поездке" if lang == "ru" else "📶 Staying connected"
    hotel = "🏨 Бронирование" if lang == "ru" else "🏨 Booking"
    back = "🔙 Назад" if lang == "ru" else "🔙 Back"
    places = "🌍 Страны и локации" if lang == "ru" else "🌍 Countries & places"
    mymap = "🧭 Моя карта путешествий" if lang == "ru" else "🧭 My travel map"
    # Язык на слух — здесь, а не в «Интеллекте»: он нужен не для развития,
    # а чтобы понять автоответчик и заказать кофе в чужой стране.
    la = "🎧 Язык на слух" if lang == "ru" else "🎧 Language by ear"
    # Помощь со звонком — тоже путешествия: чужой язык в трубке начинается
    # ровно там, где кончается родная страна.
    ca = "📞 Помощь со звонком" if lang == "ru" else "📞 Phone call helper"
    # Сколько дойдёт при переводе: считаем итог, а не курс.
    ex = "💱 Денежные переводы" if lang == "ru" else "💱 Money transfers"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=la, callback_data="lang_open")],
        [InlineKeyboardButton(text=ca, callback_data="lang_call")],
        [InlineKeyboardButton(text=ex, callback_data="xch_open")],
        [InlineKeyboardButton(text=places, callback_data="travel_places")],
        # Своя карта: где человек был — и из канала, и сам по себе.
        [InlineKeyboardButton(text=mymap, callback_data="tmap_open")],
        [InlineKeyboardButton(text=sim, callback_data="sim_open")],
        [InlineKeyboardButton(text=hotel, callback_data="hotel_open")],
        [InlineKeyboardButton(text=back, callback_data="menu_sport")]
    ])

def get_tennis_main_menu(lang, tennis_subscribed=None):
    """Меню тенниса.

    tennis_subscribed — подписан ли человек на теннисные выпуски. Кнопка
    подписки стоит здесь, а не только в общем «Что присылать лично»:
    решение «хочу получать теннис» принимается там, где человек читает
    про теннис, а не в списке из восьми тем, куда он не дойдёт.
    """
    g = "🗺 Мой опыт и база" if lang == "ru" else "🗺 Experience & Clubs"
    l = "🏆 Турниры & Стримы" if lang == "ru" else "🏆 Live Tournaments"
    s = "🛍 Реферальный Pro-Shop" if lang == "ru" else "🛍 Referral Pro-Shop"
    t = "🔒 Теория и Лайфхаки" if lang == "ru" else "🔒 Tennis Theory"
    w = "🎾 WTA: расписание и итоги" if lang == "ru" else "🎾 WTA: schedule & results"
    a = "🎾 ATP: расписание и итоги" if lang == "ru" else "🎾 ATP: schedule & results"
    b = "🔙 Назад" if lang == "ru" else "🔙 Back"
    rows = [
        [InlineKeyboardButton(text=g, callback_data="tennis_geography")],
        [InlineKeyboardButton(text=l, callback_data="tennis_live_matches")],
        [InlineKeyboardButton(text=w, callback_data="tennis_wta")],
        [InlineKeyboardButton(text=a, callback_data="tennis_atp")],
        [InlineKeyboardButton(text=s, callback_data="tennis_shop_referral")],
        [InlineKeyboardButton(text=t, callback_data="tennis_premium_theory")],
    ]
    if tennis_subscribed is not None:
        mark = "✅ Присылаю лично" if tennis_subscribed else "🔔 Присылать лично"
        if lang != "ru":
            mark = "✅ Sent to you" if tennis_subscribed else "🔔 Send to me"
        rows.append([InlineKeyboardButton(text=mark,
                                          callback_data="subs_tennis_here")])
    rows.append([InlineKeyboardButton(text=b, callback_data="menu_sport")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def get_horse_main_menu(lang):
    r = "🌾 Опыт верховой езды" if lang == "ru" else "🌾 Riding Experience"
    a = "📊 Аналитика скачек" if lang == "ru" else "📊 Race Analytics"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=r, callback_data="horse_riding_experience")],
        [InlineKeyboardButton(text=a, callback_data="horse_racing_analytics")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_sport")]
    ])

def get_golf_main_menu(lang):
    ru = "📖 Правила и этикет" if lang == "ru" else "📖 Rules & Etiquette"
    pl = "🏆 Мои игры и поля" if lang == "ru" else "🏆 My Games"
    jo = "👥 Закрытое сообщество" if lang == "ru" else "👥 Private Community"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=ru, callback_data="golf_rules")],
        [InlineKeyboardButton(text=pl, callback_data="golf_places")],
        [InlineKeyboardButton(text=jo, callback_data="golf_join_community")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_sport")]
    ])

def get_news_main_menu(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🇷🇺 РФ" if lang=="ru" else "🇷🇺 Russia", callback_data="news_sub_ru"),
         InlineKeyboardButton(text="🇮🇱 Израиль" if lang=="ru" else "🇮🇱 Israel", callback_data="news_sub_il")],
        [InlineKeyboardButton(text="🇫🇷 Франция" if lang=="ru" else "🇫🇷 France", callback_data="news_sub_fr"),
         InlineKeyboardButton(text="🇺🇸 США" if lang=="ru" else "🇺🇸 USA", callback_data="news_sub_us")],
        [InlineKeyboardButton(text="📊 ROI-Отчеты" if lang=="ru" else "📊 ROI Reports", callback_data="news_sub_analytics")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_sport")]
    ])

def get_profiles_menu(lang):
    b0 = "🎯 Стратегическая архитектура" if lang == "ru" else "🎯 Strategic Architecture"
    b1 = "🏛 Банки" if lang == "ru" else "🏛 Banking"
    b2 = "📦 Логистика" if lang == "ru" else "📦 Logistics"
    b3 = "🚜 АПК" if lang == "ru" else "🚜 Agriculture"
    b4 = "✈ Машиностроение" if lang == "ru" else "✈ Manufacturing"
    short_cv = "📄 Краткая версия резюме" if lang == "ru" else "📄 Resume (Short Version)"
    full_info = "🌐 Подробнее обо мне и проектах" if lang == "ru" else "🌐 Full Portfolio & Projects"

    ck = [
        [InlineKeyboardButton(text=b0, callback_data="p_universal")],
        [InlineKeyboardButton(text=b1, callback_data="sub_bank")],
        [InlineKeyboardButton(text=b2, callback_data="sub_logistics")],
        [InlineKeyboardButton(text=b3, callback_data="sub_agro")],
        [InlineKeyboardButton(text=b4, callback_data="sub_production")],
        [InlineKeyboardButton(text="🌐 LinkedIn", url="https://www.linkedin.com/in/tatiana-malakhova-017a9b256/")],
        [InlineKeyboardButton(text=short_cv, url="https://drive.google.com/file/d/1m8z9MlA8g-NT1yP9KAhGbrKDymY4HpLN/view")],
        [InlineKeyboardButton(text=full_info, url="https://project7216905.tilda.ws/page74075639html")]
    ]
    if lang == "ru":
        ck.append([InlineKeyboardButton(text="💼 HeadHunter", url="https://hh.ru/resume/6d545f57ff100284c10039ed1f4d624f737135")])
    else:
        ck.append([InlineKeyboardButton(text="📄 Download CV", url="https://drive.google.com/file/d/1m8z9MlA8g-NT1yP9KAhGbrKDymY4HpLN/view")])
    ck.append([InlineKeyboardButton(text=label(BACK_ARROW, lang), callback_data="go_home")])
    return InlineKeyboardMarkup(inline_keyboard=ck)

def get_bank_submenu(lang="ru", exclude_prj=None):
    names = {
        "ru": ["🟢 Сбер: Платформа Дистрибуции", "🟢 Сбер: Платформа сложных сделок",
               "🟢 Сбер: Стресс-тестирование CashFlow", "🟢 Сбер: ML-андеррайтинг недвижимости",
               "🔵 Банк Русский Стандарт"],
        "en": ["🟢 Sber: distribution platform", "🟢 Sber: complex deals platform",
               "🟢 Sber: CashFlow stress testing", "🟢 Sber: ML underwriting for real estate",
               "🔵 Russian Standard Bank"],
    }
    codes = ["p_sb_dist", "p_sb_risk", "p_sb_cash", "p_sb_ml", "p_rsb"]
    kb = list(zip(codes, names.get(lang, names["en"])))
    buttons = [[InlineKeyboardButton(text=tx, callback_data=cb)] for cb, tx in kb if cb != exclude_prj]
    buttons.append([InlineKeyboardButton(text=label(BACK_SECTORS, lang), callback_data="menu_profiles")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_logistics_submenu(lang="ru", exclude_prj=None):
    names = {
        "ru": ["📲 SPSR: СМС и Push", "📲 SPSR: Автоматизация таможни",
               "📲 SPSR: Отчетность ФТС", "📲 SPSR: Фулфилмент",
               "📲 SPSR: Мобильный эквайринг", "📲 SPSR: Unit-экономика",
               "📱 Евросеть: Администрирование", "📱 Евросеть: Про-Сервис"],
        "en": ["📲 SPSR: SMS and push", "📲 SPSR: customs automation",
               "📲 SPSR: customs-service reporting", "📲 SPSR: fulfilment",
               "📲 SPSR: mobile acquiring", "📲 SPSR: unit economics",
               "📱 Euroset: administration", "📱 Euroset: Pro-Service"],
    }
    codes = ["p_lg_sms", "p_lg_cust", "p_lg_fts", "p_lg_fulfill",
             "p_lg_acq", "p_lg_unit", "p_ev_adm", "p_ev_pro"]
    kb = list(zip(codes, names.get(lang, names["en"])))
    buttons = [[InlineKeyboardButton(text=tx, callback_data=cb)] for cb, tx in kb if cb != exclude_prj]
    buttons.append([InlineKeyboardButton(text=label(BACK_SECTORS, lang), callback_data="menu_profiles")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_agro_submenu(lang="ru"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("🌾 АГРОЭКО: Инвест-проекты" if lang == "ru" else "🌾 AGROECO: investment projects"), callback_data="p_agroeco")],
        [InlineKeyboardButton(text=label(BACK_SECTORS, lang), callback_data="menu_profiles")]
    ])

def get_production_submenu(lang="ru"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("⚙ ВАСО: Модернизация SAP ERP" if lang == "ru" else "⚙ VASO: SAP ERP modernisation"), callback_data="p_vaso_sap")],
        [InlineKeyboardButton(text=("⚙ ВАСО: Модернизация 1C" if lang == "ru" else "⚙ VASO: 1C modernisation"), callback_data="p_vaso_1c")],
        [InlineKeyboardButton(text=label(BACK_SECTORS, lang), callback_data="menu_profiles")]
    ])

def get_composers_grid_menu(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎹 И.С. Бах" if lang=="ru" else "🎹 J.S. Bach", callback_data="comp_detail_bach")],
        [InlineKeyboardButton(text="✨ В.А. Моцарт" if lang=="ru" else "✨ W.A. Mozart", callback_data="comp_detail_mozart")],
        [InlineKeyboardButton(text="⚡ Л. Бетховен" if lang=="ru" else "⚡ L. Beethoven", callback_data="comp_detail_beethoven")],
        [InlineKeyboardButton(text="🎼 Ф. Шопен" if lang=="ru" else "🎼 F. Chopin", callback_data="comp_detail_chopin")],
        [InlineKeyboardButton(text="🎭 П.И. Чайковский" if lang=="ru" else "🎭 P.I. Tchaikovsky", callback_data="comp_detail_tchaikovsky")],
        [InlineKeyboardButton(text="🔥 С. Рахманинов" if lang=="ru" else "🔥 S. Rachmaninoff", callback_data="comp_detail_rachmaninoff")],
        [InlineKeyboardButton(text="🍃 А. Вивальди" if lang=="ru" else "🍃 A. Vivaldi", callback_data="comp_detail_vivaldi")],
        [InlineKeyboardButton(text="🌊 К. Дебюсси" if lang=="ru" else "🌊 C. Debussy", callback_data="comp_detail_debussy")],
        [InlineKeyboardButton(text="🎯 И. Брамс" if lang=="ru" else "🎯 J. Brahms", callback_data="comp_detail_brahms")],
        [InlineKeyboardButton(text="👑 Г.Ф. Гендель" if lang=="ru" else "👑 G.F. Handel", callback_data="comp_detail_handel")],
        [InlineKeyboardButton(text=label(BACK_ARROW, lang), callback_data="creative_music")]
    ])

def get_travel_back_button(lang, target):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label(BACK_ARROW, lang), callback_data=target)]])

def get_tennis_shop_action_menu(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("🛍 Открыть Pro-Shop" if lang == "ru" else "🛍 Open Pro-Shop"), url="https://t.me")],
        [InlineKeyboardButton(text=label(BACK_ARROW, lang), callback_data="sport_tennis")]
    ])

# Авторский канал о турнирах и трансляциях. Ссылка одна, поэтому держим её
# рядом с кнопкой, а не разбросанной по коду.
REVANCHE_CHANNEL_URL = "https://t.me/playintennisagain"


def get_tennis_live_action_menu(lang):
    channel_text = "📺 Канал «Реванш»" if lang == "ru" else "📺 Revanche channel"
    back_text = "⇦ Назад" if lang == "ru" else "⇦ Back"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=channel_text, url=REVANCHE_CHANNEL_URL)],
        [InlineKeyboardButton(text=back_text, callback_data="sport_tennis")]
    ])

def get_tennis_pay_action_menu(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("💳 Оформить подписку" if lang == "ru" else "💳 Subscribe"), callback_data="tennis_buy_subscription")],
        [InlineKeyboardButton(text=label(BACK_ARROW, lang), callback_data="sport_tennis")]
    ])

def get_horse_channel_action_menu(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("📊 Перейти в канал" if lang == "ru" else "📊 Open the channel"), url="https://t.me")],
        [InlineKeyboardButton(text=("🤖 AI-Робот Маркет" if lang == "ru" else "🤖 AI Robot Market"), callback_data="horse_ai_bot_market")],
        [InlineKeyboardButton(text=label(BACK_ARROW, lang), callback_data="sport_horse")]
    ])

def get_horse_bot_action_menu(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("💳 Купить робота" if lang == "ru" else "💳 Buy the robot"), callback_data="horse_buy_robot_click")],
        [InlineKeyboardButton(text=label(BACK_ARROW, lang), callback_data="sport_horse")]
    ])

def get_golf_join_action_menu(lang):
    join_text = "⛳ Вступить в канал" if lang == "ru" else "⛳ Join the channel"
    back_text = "⇦ Назад" if lang == "ru" else "⇦ Back"
    # Ссылка-приглашение выдаётся не сразу: сначала блок1 спрашивает пароль,
    # поэтому здесь именно callback, а не url.
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=join_text, callback_data="golf_join_request")],
        [InlineKeyboardButton(text=back_text, callback_data="sport_golf")]
    ])

def get_game_menu(lang):
    back_texts = {"ru": "⇦ В главное меню", "en": "⇦ Main Menu", "fr": "⇦ Menu Principal", "he": "⇦ לתפריט הראשי"}
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=back_texts.get(lang, back_texts["en"]), callback_data="go_home")]
    ])

# =======================================================
# ДОПИСАНО: НАБОР МЕНЮ ДЛЯ БЛОКА 2 (ТВОРЧЕСТВО)
# =======================================================
def get_creative_menu(lang):
    p = "🎨 Картины и Арт-Хаб" if lang == "ru" else "🎨 Paintings & Art Hub"
    a = "👗 Ателье и Fashion" if lang == "ru" else "👗 Atelier & Fashion"
    c = "🍳 Кулинария" if lang == "ru" else "🍳 Haute Cuisine"
    mu = {"ru": "🎵 Музыка", "en": "🎵 Music", "fr": "🎵 Musique", "he": "מוזיקה 🎵"}
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=mu.get(lang, mu["en"]), callback_data="creative_music")],
        [InlineKeyboardButton(text=p, callback_data="creative_paintings")],
        [InlineKeyboardButton(text=a, callback_data="creative_atelier")],
        [InlineKeyboardButton(text=c, callback_data="creative_culinary")],
        [InlineKeyboardButton(text="⇦ В главное меню" if lang == "ru" else "⇦ Main Menu", callback_data="go_home")]
    ])

def get_art_hub_main_menu(lang, channel_url: str = ""):
    """Меню раздела картин.

    «Моя галерея» ведёт прямо в канал, а не в список внутри бота.
    Список упирается в длину сообщения на тридцатой работе, а канал не
    упирается ни во что: там каждая работа отдельным постом, с метками,
    поиском и кнопками «примерить» и «запросить цену».

    Без заданного канала кнопка остаётся на внутреннем списке: пустая
    ссылка хуже скромного списка.
    """
    g = "🖼 Моя галерея" if lang == "ru" else "🖼 My Gallery"
    v = "📐 Сколько стоит работа" if lang == "ru" else "📐 What a work costs"
    s = "💰 Подписки и цены" if lang == "ru" else "💰 Subs & Prices"
    c = "📅 Календарь выставок" if lang == "ru" else "📅 Exhibition Calendar"
    f = "📝 Подать анкету автора" if lang == "ru" else "📝 Submit Artwork Form"

    gallery = (InlineKeyboardButton(text=g, url=channel_url) if channel_url
               else InlineKeyboardButton(text=g, callback_data="art_my_portfolio"))
    return InlineKeyboardMarkup(inline_keyboard=[
        [gallery],
        [InlineKeyboardButton(text=v, callback_data="val_start")],
        [InlineKeyboardButton(text=s, callback_data="art_subscriptions_prices")],
        [InlineKeyboardButton(text=c, callback_data="art_exhibitions_calendar")],
        # Ведёт в настоящую форму размещения: старая анкета доходила
        # до «Заявка принята!» и не сохраняла ничего — человеку
        # сообщали об успехе, которого не было.
        [InlineKeyboardButton(text=f, callback_data="mkt_start")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_creative")]
    ])

def get_art_subs_markup(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Купить подписку" if lang == "ru" else "💳 Buy Subscription", callback_data="art_fsm_initiate_flow")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="creative_paintings")]
    ])

def get_art_form_trigger_markup(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Заполнить анкету" if lang == "ru" else "🚀 Fill Form", callback_data="art_fsm_initiate_flow")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="creative_paintings")]
    ])

def get_creative_atelier_menu(lang):
    c = "🧥 Моя капсульная коллекция" if lang == "ru" else "🧥 My Capsule Collection"
    h = "📜 История моды" if lang == "ru" else "📜 Fashion History"
    b = "🤝 B2B Интеграция бренда" if lang == "ru" else "🤝 B2B Brand Integration"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=c, callback_data="atelier_my_collection")],
        [InlineKeyboardButton(text=h, callback_data="atelier_fashion_history")],
        [InlineKeyboardButton(text=b, callback_data="atelier_b2b_integration_form")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_creative")]
    ])

def get_atelier_b2b_action_menu(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Начать подачу заявки" if lang == "ru" else "🚀 Start B2B Form", callback_data="atelier_fsm_b2b_initiate")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="creative_atelier")]
    ])

def get_creative_culinary_menu(lang):
    b = "🎬 Видеорецепты" if lang == "ru" else "🎬 Video Recipes"
    m = "📖 Рецепты" if lang == "ru" else "📖 Recipes"
    d = "💪 Полезное" if lang == "ru" else "💪 Healthy"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=b, callback_data="culinary_cat_video")],
        [InlineKeyboardButton(text=m, callback_data="culinary_cat_recipes")],
        [InlineKeyboardButton(text=d, callback_data="culinary_cat_useful")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_creative")]
    ])

# =======================================================
# ДОПИСАНО: НАБОР МЕНЮ ДЛЯ БЛОКА 3 (ИНТЕЛЛЕКТ И КАРЬЕРА)
# =======================================================
def get_intellect_menu(lang):
    d = "📖 Дневник Директора" if lang == "ru" else "📖 Director's Diary"
    g = "🧬 Генетика и Наука" if lang == "ru" else "🧬 Genetics & Science"
    p = "🧩 Головоломки" if lang == "ru" else "🧩 Puzzles"
    b = "📚 Моя библиотека" if lang == "ru" else "📚 My Library"
    # Календарь. Кнопку видят все: у кого календаря ещё нет, тот попадёт на
    # экран с условиями — это и есть вход в продукт.
    c = "📅 Мой календарь" if lang == "ru" else "📅 My calendar"
    # Подготовка к отбору и программа по ИИ: одна кнопка на оба курса —
    # их станет больше, а меню и так длинное.
    cr = "🎓 Курсы: MBA и ИИ" if lang == "ru" else "🎓 Courses: MBA & AI"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=d, callback_data="menu_diary")],
        [InlineKeyboardButton(text=g, callback_data="intellect_genetics")],
        [InlineKeyboardButton(text=p, callback_data="intellect_puzzle")],
        [InlineKeyboardButton(text=b, callback_data="intellect_books")],
        [InlineKeyboardButton(text=c, callback_data="plan:open")],
        [InlineKeyboardButton(text=cr, callback_data="crs_open")],
        [InlineKeyboardButton(text="⇦ В главное меню" if lang == "ru" else "⇦ Main Menu", callback_data="go_home")]
    ])

def get_diary_menu(lang):
    b = "💼 Бизнес-кейсы (ROI)" if lang == "ru" else "💼 Business Cases"
    e = "🏗 Инженерные лоты" if lang == "ru" else "🏗 Engineering Logs"
    p = "🧩 Перейти к задачам" if lang == "ru" else "🧩 Go to Puzzles"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=b, callback_data="diary_business")],
        [InlineKeyboardButton(text=e, callback_data="diary_engineering")],
        [InlineKeyboardButton(text=p, callback_data="intellect_puzzle")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_intellect")]
    ])

def get_genetics_hub_menu(lang):
    k = "📚 База знаний канала" if lang == "ru" else "📚 Channel knowledge base"
    n = "🌍 Новости генетики" if lang == "ru" else "🌍 Genetics news"
    o = "🧪 Заказать исследование" if lang == "ru" else "🧪 Order research"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=k, callback_data="genetics_channel_base")],
        [InlineKeyboardButton(text=n, callback_data="genetics_news")],
        [InlineKeyboardButton(
            text="🌳 Разбор вопросами" if lang == "ru" else "🌳 Guided answers",
            callback_data="tree_open")],
        [InlineKeyboardButton(text=o, callback_data="genetics_order")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_intellect")]
    ])

def get_books_shelf_menu(lang, counts=None):
    """Полки со счётчиками. Число на кнопке отвечает на вопрос «а есть ли
    там что-нибудь» до нажатия — раньше это выяснялось только внутри."""
    counts = counts or {}
    b = "📈 Бизнес и Лидерство" if lang == "ru" else "📈 Business & Leadership"
    h = "🔭 Кругозор и Наука" if lang == "ru" else "🔭 Horizon & Science"
    t = "🛠 Полезный инструментарий" if lang == "ru" else "🛠 Strategy & Tools"
    mark = lambda text, key: f"{text} · {counts[key]}" if counts.get(key) else text
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=mark(b, "business"), callback_data="books_view_business")],
        [InlineKeyboardButton(text=mark(h, "horizon"), callback_data="books_view_horizon")],
        [InlineKeyboardButton(text=mark(t, "tools"), callback_data="books_view_tools")],
        [InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_intellect")]
    ])

def get_claude_pay_menu(lang):
    """Тарифы подписки. Раньше кнопка «Оформить Premium» вела на
    start_solving_puzzles — то есть запускала головоломки вместо оплаты."""
    import payments
    rows = payments.tariff_rows(lang)
    rows.append([InlineKeyboardButton(text=label(BACK_TEXTS, lang), callback_data="menu_intellect")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# КНОПКИ ВЫХОДА ИЗ ЧАТА CLAUDE (REPLY)
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton

reply_exit_ru = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="🛑 Покинуть чат с ИИ")]], resize_keyboard=True)
reply_exit_en = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="🛑 Exit AI Chat")]], resize_keyboard=True)
reply_exit_fr = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="🛑 Quitter le chat IA")]], resize_keyboard=True)
reply_exit_he = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="🛑 צา מצ'אט AI")]], resize_keyboard=True)

# КНОПКИ ПОДТВЕРЖДЕНИЯ ДВУХЭТАПНОГО ВЫХОДА (REPLY)
confirm_exit_ru = ReplyKeyboardMarkup(keyboard=[
    [KeyboardButton(text="⚠ Да, выйти в главное меню")],
    [KeyboardButton(text="🔙 Продолжить общение с Claude")]
], resize_keyboard=True)

confirm_exit_en = ReplyKeyboardMarkup(keyboard=[
    [KeyboardButton(text="⚠ Yes, return to main menu")],
    [KeyboardButton(text="🔙 Continue chatting with Claude")]
], resize_keyboard=True)

confirm_exit_fr = ReplyKeyboardMarkup(keyboard=[
    [KeyboardButton(text="⚠ Oui, retourner au menu")],
    [KeyboardButton(text="🔙 Continuer à discuter avec Claude")]
], resize_keyboard=True)

confirm_exit_he = ReplyKeyboardMarkup(keyboard=[
    [KeyboardButton(text="⚠ כן, לחזור לתפריט הראשי")],
    [KeyboardButton(text="🔙 המשך לשוחח עם קלוד")]
], resize_keyboard=True)
