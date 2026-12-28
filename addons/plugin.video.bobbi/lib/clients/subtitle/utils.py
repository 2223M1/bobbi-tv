import re
import unicodedata


def slugify_title(title):
    title = re.sub(r"\.[^.]+$", "", title)  # Remove extension
    title = re.sub(r"[^\w\s.-]", "", title)  # Remove unwanted characters
    return title.strip()


def slugify(value):
    # 1. Normaliza el texto para separar letras acentuadas (ñ → n, á → a, etc.)
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()

    # 3. Reemplaza espacios y guiones múltiples con un solo guion bajo
    return re.sub(r"[-\s]+", "_", value)


def get_deepl_language_code(language_name):
    language_mapping = {
        "None": "None",
        "العربية": "ar",
        "Български": "bg",
        "中文": "zh",
        "繁體中文": "zh-Hant",
        "简体中文": "zh-Hans",
        "Čeština": "cs",
        "Dansk": "da",
        "Nederlands": "nl",
        "English": "en",
        "English (British)": "en-GB",
        "English (American)": "en-US",
        "Eesti": "et",
        "Suomi": "fi",
        "Français": "fr",
        "Deutsch": "de",
        "Ελληνικά": "el",
        "Magyar": "hu",
        "Indonesia": "id",
        "Italiano": "it",
        "日本語": "ja",
        "한국어": "ko",
        "Latviešu": "lv",
        "Lietuvių": "lt",
        "Norsk (Bokmål)": "nb",
        "Polski": "pl",
        "Português": "pt",
        "Português (Brasil)": "pt-BR",
        "Română": "ro",
        "Русский": "ru",
        "Slovenčina": "sk",
        "Slovenščina": "sl",
        "Español": "es",
        "Svenska": "sv",
        "Türkçe": "tr",
        "Українська": "uk",
    }
    return language_mapping.get(language_name)


# Settings store English names. Kodi and containers may use either
# three-letter ISO 639-2 spelling. Keep selection and display in sync.
_CODES = {
    "Arabic": "ara", "Bulgarian": "bul", "Chinese": "zho", "Croatian": "hrv",
    "Czech": "ces", "Danish": "dan", "Dutch": "nld", "English": "eng",
    "Estonian": "est", "Finnish": "fin", "French": "fra", "German": "deu",
    "Greek": "ell", "Hindi": "hin", "Hungarian": "hun", "Indonesian": "ind",
    "Italian": "ita", "Japanese": "jpn", "Korean": "kor", "Kurdish": "kur",
    "Latvian": "lav", "Lithuanian": "lit", "Malayalam": "mal", "Persian": "fas",
    "Polish": "pol", "Portuguese": "por", "Romanian": "ron", "Russian": "rus",
    "Serbian": "srp", "Slovak": "slk", "Slovenian": "slv", "Spanish": "spa",
    "Spanish (Latin)": "spl", "Swedish": "swe", "Turkish": "tur",
    "Ukrainian": "ukr", "Vietnamese": "vie",
}
_NAMES = {code: name for name, code in _CODES.items()}
_ALIASES = {"chi": "zho", "cze": "ces", "dut": "nld", "fre": "fra", "ger": "deu",
            "gre": "ell", "per": "fas", "rum": "ron", "slo": "slk"}
_SAVED = {"None": "None", "Indonesia": "ind", "中文": "zho", "简体中文": "zh-Hans", "繁體中文": "zh-Hant"}


def get_language_code(language_name):
    return _CODES.get(language_name) or _SAVED.get(language_name)


def subtitle_language_matches(language, target):
    """Language aliases nominate candidates; they do not prove sync or release."""
    if not isinstance(language, str) or not isinstance(target, str):
        return False
    language, target = language.strip().casefold().replace('_', '-'), target.strip().casefold().replace('_', '-')
    if not language or not target or target == 'none':
        return False
    from bobbi_core.subtitle_language import CHINESE_CODES
    if target in CHINESE_CODES:
        return language in CHINESE_CODES
    return _ALIASES.get(language, language) == _ALIASES.get(target, target)


def language_code_to_name(code):
    lower = code.lower()
    return _NAMES.get(_ALIASES.get(lower, lower), f"Unknown ({code})")
