import re
from datetime import date

EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}(?![a-z0-9_-])", re.I)
PHONE = re.compile(r"(?<![0-9])(?:\+?86[ -]?)?1[3-9][0-9](?:[ -]?[0-9]{4}){2}(?![0-9])")
IDENTITY = re.compile(r"(?<![0-9])[1-9][0-9]{5}((?:18|19|20)[0-9]{2}[01][0-9][0-3][0-9])[0-9]{3}[0-9Xx](?![0-9])")
LEGACY_ID = re.compile(r"(身份证(?:号(?:码)?)?\s*[:：]?\s*)[1-9][0-9]{14}(?![0-9])")
CARD = re.compile(
    r"(?<![0-9])[0-9]{4}([ -])(?:[0-9]{4}\1){2}[0-9]{1,4}(?:\1[0-9]{1,3})?(?![0-9])"
    r"|(?<![0-9])[0-9]{4}([ -])[0-9]{6}\2[0-9]{5}(?![0-9])"
    r"|(?<![0-9])[0-9]{13,19}(?![0-9])"
)
CARD_LABEL = re.compile(r"(?:银行(?:卡(?:号)?|账号)|信用卡(?:号)?|储蓄卡(?:号)?|借记卡(?:号)?|卡号)\s*[:：]?\s*$")
QQ_LABEL = re.compile(r"qq(?:号(?:码)?)?\s*[:：]?\s*$", re.I)


def _luhn(digits: str) -> bool:
    total = 0
    for index, character in enumerate(reversed(digits)):
        value = int(character) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def _identity(match: re.Match[str]) -> str:
    try:
        date.fromisoformat(match[1])
    except ValueError:
        return match[0]
    return "[身份证号已打码]"


def redact_archive_text(text: str) -> str:
    text = EMAIL.sub("[邮箱已打码]", text)
    text = IDENTITY.sub(_identity, text)
    text = LEGACY_ID.sub(r"\1[身份证号已打码]", text)

    def card(match: re.Match[str]) -> str:
        prefix = text[max(0, match.start() - 24):match.start()]
        digits = match[0].replace("-", "").replace(" ", "")
        if not QQ_LABEL.search(prefix) and (
            CARD_LABEL.search(prefix)
            or (digits.startswith("62") and len(digits) >= 16)
            or (digits[0] in "3456" and _luhn(digits))
        ):
            return "[银行卡号已打码]"
        return match[0]

    text = CARD.sub(card, text)

    def phone(match: re.Match[str]) -> str:
        prefix = text[max(0, match.start() - 24):match.start()]
        return match[0] if QQ_LABEL.search(prefix) else "[手机号已打码]"

    return PHONE.sub(phone, text)
